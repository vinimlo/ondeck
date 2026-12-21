"""A session pinned to a reserve goes back to the main when the main comes back, while its context is within
`return_max_tokens`; a larger one stays on the reserve until it ends. The context is the one the API counted in the
usage of the session's last response, or, with none known, an estimate from the request."""

from __future__ import annotations

import gzip
import json
import time

import pytest

import ondeck
from conftest import OTHER, QUOTA, RESET_HEADER, SID, ask, diary, events

LIMIT = 100_000


def sse(input_tokens=2, written=0, read=0):
    """The start of a stream as the API sends it: `message_start` carries the usage."""
    usage = {"input_tokens": input_tokens, "cache_creation_input_tokens": written, "cache_read_input_tokens": read,
             "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": written}}
    start = {"type": "message_start", "message": {"id": "msg_1", "role": "assistant", "content": [], "usage": usage}}
    return (b"event: message_start\ndata: " + json.dumps(start).encode() + b"\n\n"
            b"event: content_block_delta\ndata: {\"type\":\"content_block_delta\"}\n\n")


def of(session):
    return {"X-Claude-Code-Session-Id": session}


@pytest.fixture
def back(upstream, start, b):
    """SID moved to the reserve when the main ran out (reset in 60 s), with `return_max_tokens`; `come_back()` moves
    the clock past the reset."""
    now = [time.time()]
    upstream.answers["main"] = (429, {**QUOTA, RESET_HEADER: str(int(now[0]) + 60)}, b"limit")

    def run(reserve_answer, limit=LIMIT, body=b'{"a":1}'):
        upstream.answers["reserve-1"] = reserve_answer
        section = ondeck.ProviderConfig([ondeck.Seat(b)], "claude-is-never-run", upstream.url, limit)
        port = start(clock=lambda: now[0], providers={"claude": section})
        ask(port, headers=of(SID), body=body)
        return port

    def come_back():
        now[0] += 120
        upstream.answers["main"] = (200, {}, b"from the main")

    run.come_back = come_back
    return run


# --- the turn on the proxy --------------------------------------------------------------------------------------


def test_a_small_session_goes_back_to_the_main(upstream, back, state):
    port = back((200, {}, sse(written=3_000, read=2_000)))
    back.come_back()
    assert ask(port, headers=of(SID))[2] == b"from the main"
    assert upstream.tokens() == ["main", "reserve-1", "main"]
    [line] = events(state, "return")
    assert (line["tokens"], line["by"], line["limit"]) == (5_002, "usage", LIMIT)
    assert line["session"] == ondeck.session_mark(SID)


def test_a_large_session_stays_on_the_reserve_and_a_new_one_goes_to_the_main(upstream, back, state):
    port = back((200, {}, sse(written=20_000, read=130_000)))
    back.come_back()
    assert ask(port, headers=of(SID))[2] == sse(written=20_000, read=130_000)
    assert ask(port, headers=of(OTHER))[2] == b"from the main"
    assert upstream.tokens() == ["main", "reserve-1", "reserve-1", "main"]
    [line] = events(state, "stay")
    assert (line["tokens"], line["by"]) == (150_002, "usage")


def test_the_diary_says_the_answer_once(upstream, back, state):
    port = back((200, {}, sse(read=150_000)))
    back.come_back()
    for _ in range(3):
        ask(port, headers=of(SID))
    assert len(events(state, "stay")) == 1 and events(state, "return") == []


def test_a_session_that_shrank_goes_back(upstream, back, state):
    """A compacted conversation is small again: the next turn goes back."""
    port = back((200, {}, sse(read=150_000)))
    back.come_back()
    upstream.answers["reserve-1"] = (200, {}, sse(read=20_000))
    ask(port, headers=of(SID))  # stays, and the reserve counts 20 000
    assert ask(port, headers=of(SID))[2] == b"from the main"
    assert [x["event"] for x in diary(state) if x["event"] in ("return", "stay")] == ["stay", "return"]


def test_with_no_usage_the_request_is_estimated(upstream, back, state):
    port = back((200, {}, b"ok"))  # no usage in the answer
    back.come_back()
    assert ask(port, headers=of(SID))[2] == b"from the main"
    [line] = events(state, "return")
    assert line["by"] == "estimate"


def test_a_large_request_with_no_usage_stays(upstream, back, state):
    large = json.dumps({"messages": [{"role": "user", "content": "x" * 300_000}]}).encode()
    port = back((200, {}, b"ok"), body=large)
    back.come_back()
    assert ask(port, headers=of(SID), body=large)[2] == b"ok"
    [line] = events(state, "stay")
    assert (line["tokens"], line["by"]) == (int(len("user" + "x" * 300_000) / ondeck.CHARS_PER_TOKEN), "estimate")


def test_a_compressed_answer_is_measured_and_passes_as_it_came(upstream, back, state):
    packed = gzip.compress(sse(written=1_000, read=500))
    port = back((200, {"content-encoding": "gzip"}, packed))
    back.come_back()
    assert ask(port, headers=of(SID))[2] == b"from the main"
    [line] = events(state, "return")
    assert line["tokens"] == 1_502


def test_the_reserve_s_own_answer_comes_back_untouched(upstream, back):
    packed = gzip.compress(sse(read=150_000))
    port = back((200, {"content-encoding": "gzip"}, packed))
    back.come_back()
    status, headers, body = ask(port, headers=of(SID))
    assert (status, body, headers.get("content-encoding")) == (200, packed, "gzip")


def test_without_the_key_the_pin_holds_as_before(upstream, back):
    port = back((200, {}, sse(read=10)), limit=None)
    back.come_back()
    ask(port, headers=of(SID))
    assert upstream.tokens() == ["main", "reserve-1", "reserve-1"]


def test_while_the_main_is_out_nothing_is_decided(upstream, back, state):
    port = back((200, {}, sse(read=10)))
    assert ask(port, headers=of(SID))[2] == sse(read=10)
    assert events(state, "return") == [] and events(state, "stay") == []


# --- the config -------------------------------------------------------------------------------------------------


def write(tmp_path, section):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"claude": {"queue": [{"dir": "~/.claude-b"}], **section}}))
    return path


def test_the_config_reads_the_key(tmp_path):
    config = ondeck.load_config(write(tmp_path, {"return_max_tokens": 100_000}))
    assert config.providers["claude"].return_max_tokens == 100_000
    assert ondeck.load_config(write(tmp_path, {})).providers["claude"].return_max_tokens is None


@pytest.mark.parametrize("value", [0, -1, True, "100000", 1.5])
def test_the_config_refuses_a_key_that_is_no_count(tmp_path, value):
    with pytest.raises(ondeck.ConfigError, match="return_max_tokens"):
        ondeck.load_config(write(tmp_path, {"return_max_tokens": value}))


# --- the measures -----------------------------------------------------------------------------------------------


def test_the_estimate_counts_text_and_media():
    body = json.dumps({"system": "a" * 250, "messages": [
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "b" * 250, "signature": "s" * 9_000}]},
        {"role": "user", "content": [{"type": "image", "source": {"type": "base64", "data": "d" * 90_000}}]},
    ]}).encode()
    chars = len("".join(["a" * 250, "b" * 250, "assistant", "thinking", "user"]))
    assert ondeck.estimate_tokens(body) == int(chars / ondeck.CHARS_PER_TOKEN) + ondeck.IMAGE_TOKENS
    assert ondeck.estimate_tokens(b"not json") is None


def test_the_usage_is_read_once_its_line_is_whole():
    whole = sse(input_tokens=3, written=40, read=500)
    cut = whole.index(b"cache_read_input_tokens") + 30
    assert ondeck.usage_tokens(whole[:cut]) is None
    assert ondeck.usage_tokens(whole) == 543
    assert ondeck.usage_tokens(b'{"usage":{"output_tokens":9}}\n') is None


def test_the_reader_follows_a_compressed_stream_block_by_block():
    packed = gzip.compress(sse(written=7, read=8))
    reader = ondeck.UsageReader("gzip")
    found = [reader.feed(packed[i:i + 16]) for i in range(0, len(packed), 16)]
    assert [x for x in found if x is not None] == [17] and reader.done


@pytest.mark.parametrize("encoding,block", [("gzip", b"not gzip at all"), ("br", b"anything")])
def test_the_reader_never_raises(encoding, block):
    reader = ondeck.UsageReader(encoding)
    assert reader.feed(block) is None and reader.done
