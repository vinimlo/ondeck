"""The proxy with the Claude adapter: everything passes untouched until the main account's quota runs out."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time

import pytest

import ondeck
from conftest import (
    CLAIM,
    OTHER,
    QUOTA,
    RESET,
    RESET_HEADER,
    SID,
    WEEKLY,
    FakeCredential,
    ask,
    diary,
    events,
    logged_in,
    mark_of,
    only_ours,
    put_mark,
    status_of,
)

# --- passing through ------------------------------------------------------------------------------------------


def test_the_body_goes_byte_for_byte(upstream, start):
    body = '{"system":[{"text":"x-attribution: abc;"}],  "n":1.50, "t":"ação"}'.encode()
    status, _, answer = ask(start(), body=body)
    assert (status, answer) == (200, b"ok")
    assert upstream.requests[0]["body"] == body


def test_the_path_and_headers_go_as_they_came(upstream, start):
    ask(start(), headers={"anthropic-beta": "some-beta-1", "x-app": "cli"})
    request = upstream.requests[0]
    assert request["path"] == "/v1/messages?beta=true" and request["token"] == "main"
    assert request["headers"]["anthropic-beta"] == "some-beta-1"
    assert request["headers"]["x-app"] == "cli"
    assert request["headers"]["Host"] == upstream.url[len("http://"):]


def test_status_and_headers_come_back_as_the_upstream_sent_them(upstream, start):
    upstream.answers["main"] = (400, {"x-request-id": "r1"}, b"bad")
    status, headers, answer = ask(start())
    assert (status, answer) == (400, b"bad")
    assert headers["x-request-id"] == "r1"


def test_a_stream_arrives_in_pieces_while_the_upstream_writes(upstream, start):
    upstream.answers["main"] = ("stream", {}, b"")
    c = http.client.HTTPConnection("127.0.0.1", start(), timeout=10)
    c.request("POST", "/v1/messages", body=b"{}", headers={"authorization": "Bearer main"})
    r = c.getresponse()
    assert r.read1(1024) == b"first.."  # with the second piece still held back by the upstream
    upstream.release.set()
    assert r.read() == b"second."


def test_many_requests_on_one_connection(upstream, start):
    c = http.client.HTTPConnection("127.0.0.1", start(), timeout=10)
    assert ask(0, conn=c)[0] == 200
    assert ask(0, conn=c)[0] == 200
    assert len(upstream.requests) == 2


def test_a_chunked_body_from_the_client(upstream, start):
    c = http.client.HTTPConnection("127.0.0.1", start(), timeout=10)
    c.request("POST", "/v1/messages", body=iter([b'{"a"', b":1}"]), encode_chunked=True,
              headers={"authorization": "Bearer main", "transfer-encoding": "chunked"})
    assert c.getresponse().read() == b"ok"
    assert upstream.requests[0]["body"] == b'{"a":1}'


def test_a_get_passes_through(upstream, start):
    status, _, answer = ask(start(), path="/v1/models", body=None, method="GET")
    assert (status, answer) == (200, b"ok")
    assert upstream.requests[0]["method"] == "GET" and upstream.requests[0]["token"] == "main"


def test_the_upstream_down_is_a_502_and_the_diary_says_the_class(start, state):
    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()
    assert ask(start(url=f"http://127.0.0.1:{port}"))[0] == 502
    assert [x.get("reason") for x in events(state, "unreachable")] == ["ConnectionRefusedError"]


# --- the switch -----------------------------------------------------------------------------------------------


def test_quota_switches_account_without_the_client_seeing_it(upstream, start):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    body = b'{"message":"the same"}'
    status, _, answer = ask(start(), body=body)
    assert (status, answer) == (200, b"ok")
    assert upstream.tokens() == ["main", "reserve-1"]
    assert upstream.requests[1]["body"] == body


def test_the_switch_holds_until_the_reset(upstream, start, b):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    ask(start())
    assert mark_of(start.proxy) == (RESET, b)


def test_with_no_reset_it_holds_six_hours(upstream, start):
    upstream.answers["main"] = (429, {"anthropic-ratelimit-unified-status": "rejected"}, b"")
    ask(start())
    until, _ = mark_of(start.proxy)
    assert abs(until - (time.time() + 6 * 3600)) < 30


def test_after_the_switch_the_request_goes_out_on_the_reserve(upstream, start):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    port = start()
    ask(port)
    ask(port)
    assert upstream.tokens() == ["main", "reserve-1", "reserve-1"]


def test_a_passing_limit_goes_to_the_client(upstream, start):
    upstream.answers["main"] = (429, {"retry-after": "3"}, b"slow down")
    status, headers, answer = ask(start())
    assert (status, answer) == (429, b"slow down")
    assert headers["retry-after"] == "3"
    assert upstream.tokens() == ["main"]
    assert mark_of(start.proxy) is None


def test_a_429_with_the_limiter_allowing_does_not_switch(upstream, start):
    upstream.answers["main"] = (429, {"anthropic-ratelimit-unified-status": "allowed"}, b"")
    assert ask(start())[0] == 429
    assert upstream.tokens() == ["main"]


def test_with_the_reserve_out_too_the_client_gets_the_main_s_429(upstream, start, state):
    upstream.answers["main"] = (429, {**QUOTA, "x-from": "main"}, b"limit")
    upstream.answers["reserve-1"] = (429, {**QUOTA, RESET_HEADER: "4000000123", "x-from": "reserve"}, b"both")
    status, headers, answer = ask(start(), headers=of(SID))
    assert (status, answer) == (429, b"limit")
    assert headers["x-from"] == "main" and headers[RESET_HEADER] == str(RESET)
    assert not (state / "pins.json").exists()  # never pinned to the reserve that ran out
    assert events(state, "pinned") == [] and events(state, "account") == []


def test_a_turn_that_started_on_a_reserve_ends_with_the_main_s_own_answer(upstream, start, b):
    """The reserve runs out mid-request and no account is left: the request goes as it came, with the session's
    own login, and the client sees the main account's real answer."""
    upstream.answers["main"] = (429, {**QUOTA, "x-from": "main"}, b"from the main")
    upstream.answers["reserve-1"] = (429, QUOTA, b"the reserve ran out")
    port = start()
    put_mark(start.proxy, b, RESET)
    status, headers, answer = ask(port)
    assert (status, answer, headers["x-from"]) == (429, b"from the main", "main")
    assert upstream.tokens() == ["reserve-1", "main"]


def test_with_no_reserve_token_the_limit_reaches_the_client(upstream, start, state):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    status, _, answer = ask(start(FakeCredential(error=ondeck.NoToken("no entry"))))
    assert (status, answer) == (429, b"limit")
    assert mark_of(start.proxy) is None
    assert [(x["account"], x["reason"]) for x in events(state, "no_token")] == [("claude-b", "NoToken")]


def test_a_reserve_with_no_login_does_not_switch(upstream, start, b, state):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    (b / ".claude.json").write_text("{}")
    assert ask(start())[0] == 429
    assert upstream.tokens() == ["main"]
    assert len(events(state, "no_reserve")) == 1


def test_an_expired_token_is_refreshed_and_the_request_repeated(upstream, start, b, state):
    upstream.answers["reserve-1"] = (401, {}, b"expired")
    credential = FakeCredential(tokens=("reserve-1", "reserve-2"))
    port = start(credential)
    put_mark(start.proxy, b, RESET)
    status, _, answer = ask(port)
    assert (status, answer) == (200, b"ok")
    assert upstream.tokens() == ["reserve-1", "reserve-2"] and credential.refreshed == 1
    assert len(events(state, "token_refreshed")) == 1


def test_a_401_on_the_main_is_the_session_s_own(upstream, start):
    upstream.answers["main"] = (401, {}, b"log in again")
    credential = FakeCredential()
    assert ask(start(credential))[0] == 401
    assert credential.refreshed == 0


def test_an_expired_mark_goes_back_to_the_main(upstream, start, b):
    port = start()
    put_mark(start.proxy, b, time.time() - 1)
    ask(port)
    assert upstream.tokens() == ["main"]


def test_only_turns_use_the_reserve(upstream, start, b):
    port = start()
    put_mark(start.proxy, b, RESET)
    ask(port, path="/api/oauth/usage")
    ask(port, path="/v1/messages", method="GET", body=None)
    assert upstream.tokens() == ["main", "main"]


def test_other_paths_are_no_answer_in_the_diary(upstream, start, state):
    ask(start(), path="/api/hello")
    assert not (state / "diary.jsonl").exists()


def test_the_diary_never_holds_a_token_or_a_body(upstream, start, state):
    upstream.answers["secret-of-the-main"] = (429, QUOTA, b"limit")
    credential = FakeCredential(tokens=("secret-of-the-reserve",))
    port = start(credential)
    ask(port, token="secret-of-the-main", body=b'{"text":"private"}')
    text = (state / "diary.jsonl").read_text()
    assert "switch" in text
    assert "secret" not in text and "private" not in text
    assert only_ours(state / "diary.jsonl")


def test_what_cannot_be_swapped_passes_as_it_came(upstream, start, b, state, monkeypatch):
    """Rule 3: a failure choosing the account is no dropped request: it goes with the client's own login."""
    port = start()
    put_mark(start.proxy, b, RESET)

    def broken(*_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(start.claude, "free", broken)
    status, _, answer = ask(port)
    assert (status, answer) == (200, b"ok")
    assert upstream.tokens() == ["main"]
    assert [x["reason"] for x in events(state, "no_switch")] == ["OSError"]


# --- the status route -----------------------------------------------------------------------------------------


def test_the_status_says_what_it_knows(upstream, start, b):
    port = start()
    assert status_of(port) == {"version": ondeck.__version__, "providers": {"claude": {
        "answering": "main", "main_out_until": None, "last": None, "out": [], "model_waits": [], "sessions": {},
        "switches": 0, "held": 0}}}
    assert upstream.requests == []
    put_mark(start.proxy, b, RESET)
    claude = status_of(port)["providers"]["claude"]
    assert (claude["answering"], claude["main_out_until"]) == ("claude-b", RESET)


def test_the_status_says_the_last_account(upstream, start):
    port = start()
    ask(port)
    assert status_of(port)["providers"]["claude"]["last"] == "main"


def test_the_diary_says_who_answered_when_it_changes(upstream, start, b, state):
    upstream.answers["main"] = (200, {WEEKLY: "0.89"}, b"ok")
    upstream.answers["reserve-1"] = (200, {WEEKLY: "0.41"}, b"ok")
    port = start()
    ask(port)
    ask(port)
    put_mark(start.proxy, b, RESET)
    ask(port)
    start.claude.mark_ = None
    ask(port)
    assert [(x["account"], x["weekly"]) for x in events(state, "account")] == \
        [("main", 0.89), ("claude-b", 0.41), ("main", 0.89)]


# --- the queue --------------------------------------------------------------------------------------------------


@pytest.fixture
def two(isolated, b):
    """A queue of two reserves, b (no ceiling) and c (ceiling 50), both logged in."""
    c = logged_in(isolated / ".claude-c")
    return {"b": b, "c": c, "queue": [ondeck.Seat(b), ondeck.Seat(c, 50)],
            "credentials": {b: FakeCredential(("b",)), c: FakeCredential(("c",))}}


def go(start, two, **kw):
    return start(queue=two["queue"], credentials=two["credentials"], **kw)


def test_a_reserve_out_passes_the_turn_to_the_next(upstream, start, two, state):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    upstream.answers["b"] = (429, QUOTA, b"b ran out")
    upstream.answers["c"] = (200, {WEEKLY: "0.10"}, b"from c")
    status, _, answer = ask(go(start, two))
    assert (status, answer) == (200, b"from c")
    assert upstream.tokens() == ["main", "b", "c"]
    assert mark_of(start.proxy) == (RESET, two["c"])
    assert [(x["account"], x["weekly"]) for x in events(state, "account")][-1] == ("claude-c", 0.10)


def test_with_the_whole_queue_out_the_client_gets_the_main_s_429(upstream, start, two, state):
    upstream.answers["main"] = (429, QUOTA, b"from the main")
    upstream.answers["b"] = (429, QUOTA, b"b ran out")
    upstream.answers["c"] = (429, QUOTA, b"c ran out")
    port = go(start, two)
    assert ask(port)[::2] == (429, b"from the main")
    status, _, answer = ask(port)
    assert (status, answer) == (429, b"from the main")
    assert upstream.tokens() == ["main", "b", "c", "main"]
    assert len(events(state, "queue_exhausted")) == 1


def test_an_account_out_comes_back_at_its_own_reset(upstream, start, two):
    now = [time.time()]
    upstream.answers["main"] = (429, QUOTA, b"limit")
    upstream.answers["b"] = (429, {**QUOTA, RESET_HEADER: str(int(now[0]) + 60)}, b"b ran out")
    port = go(start, two, clock=lambda: now[0])
    assert ask(port)[2] == b"ok"
    now[0] += 120
    upstream.answers["b"] = (200, {}, b"b is back")
    assert ask(port)[2] == b"b is back"
    assert upstream.tokens() == ["main", "b", "c", "b"]
    assert mark_of(start.proxy)[1] == two["b"]


def test_a_ceiling_takes_the_account_out_from_the_next_request(upstream, start, two, state):
    upstream.answers["main"] = (429, QUOTA, b"from the main")
    upstream.answers["b"] = (429, QUOTA, b"b ran out")
    upstream.answers["c"] = (200, {WEEKLY: "0.51"}, b"from c")
    port = go(start, two)
    assert ask(port)[2] == b"from c"  # the response that crosses the ceiling is still delivered
    assert ask(port)[2] == b"from the main"
    assert upstream.tokens() == ["main", "b", "c", "main"]
    assert [x["account"] for x in events(state, "ceiling")] == ["claude-c"]


def test_below_the_ceiling_the_account_stays(upstream, start, two):
    upstream.answers["b"] = (429, QUOTA, b"b ran out")
    upstream.answers["c"] = (200, {WEEKLY: "0.49"}, b"from c")
    port = go(start, two)
    put_mark(start.proxy, two["c"], RESET)
    ask(port)
    assert ask(port)[2] == b"from c"
    assert upstream.tokens() == ["b", "c", "c"]


def test_with_no_weekly_header_the_ceiling_notes_once(upstream, start, two, state):
    upstream.answers["b"] = (429, QUOTA, b"b ran out")
    port = go(start, two)
    put_mark(start.proxy, two["c"], RESET)
    ask(port)
    ask(port)
    assert upstream.tokens() == ["b", "c", "c"]
    assert [x["account"] for x in events(state, "no_weekly")] == ["claude-c"]


def test_a_restart_reads_the_state_back(upstream, start, two, state):
    state.mkdir(parents=True, exist_ok=True)
    (state / "state.json").write_text(json.dumps({"claude": {"main_out_until": RESET, "answering": str(two["c"])}}))
    upstream.answers["b"] = (429, QUOTA, b"b ran out")
    status, _, answer = ask(go(start, two))
    assert (status, answer) == (200, b"ok")
    assert upstream.tokens() == ["b", "c"]
    assert mark_of(start.proxy) == (RESET, two["c"])


@pytest.mark.parametrize("text", ["", "[]", "{", '{"claude": 3}', '{"claude": {"main_out_until": "1"}}'])
def test_a_state_file_out_of_shape_is_no_state(upstream, start, state, text):
    state.mkdir(parents=True, exist_ok=True)
    (state / "state.json").write_text(text)
    ask(start())
    assert upstream.tokens() == ["main"]


def test_the_state_file_is_0600_and_holds_no_token(upstream, start, b, state):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    ask(start(FakeCredential(("secret-token",))))
    path = state / "state.json"
    assert only_ours(path)
    assert json.loads(path.read_text()) == {"claude": {"main_out_until": RESET, "answering": str(b)}}
    assert "secret" not in path.read_text()


def test_a_mark_on_a_folder_out_of_the_queue_uses_the_first(upstream, start, two, isolated):
    port = go(start, two)
    put_mark(start.proxy, isolated / ".claude-old", RESET)
    ask(port)
    assert upstream.tokens() == ["b"]
    assert mark_of(start.proxy) == (RESET, two["b"])


def test_the_status_says_the_folder_that_answers(upstream, start, two):
    port = go(start, two)
    put_mark(start.proxy, two["c"], RESET)
    assert status_of(port)["providers"]["claude"]["answering"] == "claude-c"


# --- the sessions -----------------------------------------------------------------------------------------------
# Each session stays on the account that served it, until it is idle for an hour: the one that moved to a reserve
# does not come back to the main at the reset (a second cache rewrite).


def of(session):
    return {"X-Claude-Code-Session-Id": session}


@pytest.fixture
def stuck(upstream, start):
    """SID moved to the reserve when the main ran out (reset in 60 s); then the main came back."""
    now = [time.time()]
    upstream.answers["main"] = (429, {**QUOTA, RESET_HEADER: str(int(now[0]) + 60)}, b"limit")
    port = start(clock=lambda: now[0])
    assert ask(port, headers=of(SID))[2] == b"ok"
    now[0] += 120
    upstream.answers["main"] = (200, {}, b"from the main")
    return {"port": port, "now": now}


def test_a_session_stuck_on_the_reserve_stays_after_the_reset(upstream, stuck):
    ask(stuck["port"], headers=of(SID))
    assert ask(stuck["port"], headers=of(OTHER))[2] == b"from the main"
    assert ask(stuck["port"])[2] == b"from the main"  # no session: as before
    assert upstream.tokens() == ["main", "reserve-1", "reserve-1", "main", "main"]


def test_a_session_idle_for_an_hour_goes_back_to_the_normal_choice(upstream, stuck):
    stuck["now"][0] += 3601
    assert ask(stuck["port"], headers=of(SID))[2] == b"from the main"


def test_a_stuck_reserve_running_out_goes_back_to_the_main_without_a_mark(upstream, stuck, start):
    upstream.answers["reserve-1"] = (429, QUOTA, b"the reserve ran out")
    assert ask(stuck["port"], headers=of(SID))[2] == b"from the main"
    assert mark_of(start.proxy) is None
    upstream.answers["reserve-1"] = (200, {}, b"ok")
    assert ask(stuck["port"], headers=of(SID))[2] == b"from the main"
    assert upstream.tokens()[1:] == ["reserve-1", "reserve-1", "main", "main"]


def test_the_pins_survive_a_restart(upstream, stuck, start):
    port = start(clock=lambda: stuck["now"][0])
    assert ask(port, headers=of(SID))[2] == b"ok"
    assert upstream.tokens()[-1] == "reserve-1"


def test_the_pins_file_is_0600_and_keyed_by_provider(upstream, stuck, b, state):
    path = state / "pins.json"
    assert only_ours(path)
    pins = json.loads(path.read_text())
    assert list(pins) == [f"claude:{SID}"] and pins[f"claude:{SID}"]["account"] == str(b)
    assert ondeck.read_pins(path)[f"claude:{SID}"]["account"] == str(b)


@pytest.mark.parametrize("value", ["x", OTHER.upper(), SID + "0", ""])
def test_a_session_id_out_of_shape_pins_nothing(upstream, start, state, value):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    ask(start(), headers=of(value))
    assert not (state / "pins.json").exists()


def test_the_status_counts_the_sessions_per_account(upstream, stuck):
    ask(stuck["port"], headers=of(OTHER))
    assert status_of(stuck["port"])["providers"]["claude"]["sessions"] == {"main": 1, "claude-b": 1}


def test_the_diary_says_each_session_s_account_when_it_changes(upstream, stuck, state):
    """A session's first account is `pinned`; `account` is only a running session that moved."""
    ask(stuck["port"], headers=of(SID))
    ask(stuck["port"], headers=of(OTHER))
    ask(stuck["port"], headers=of(OTHER))
    sid, other = ondeck.session_mark(SID), ondeck.session_mark(OTHER)
    assert [(x["account"], x.get("session")) for x in events(state, "pinned")] == [("claude-b", sid), ("main", other)]
    assert [x for x in events(state, "account") if "session" in x] == []
    upstream.answers["reserve-1"] = (429, QUOTA, b"the reserve ran out")
    ask(stuck["port"], headers=of(SID))
    assert [(x["account"], x.get("session")) for x in events(state, "account") if "session" in x] == [("main", sid)]
    assert SID not in (state / "diary.jsonl").read_text()


def test_what_a_session_left_behind_goes_with_its_old_pin(upstream, stuck, start, state):
    """Past PIN_KEEP a session's pin, delay and diary entry leave memory and the file at the next write."""
    stuck["now"][0] += 7300
    ask(stuck["port"], headers=of(OTHER))
    key = f"claude:{SID}"
    assert key not in start.proxy.pins and key not in start.proxy.session_account
    assert key not in json.loads((state / "pins.json").read_text())


# --- a model's own limit ----------------------------------------------------------------------------------------
# A limit that holds for one model only (the representative claim) takes out that model of that account, not the
# account: no mark, and the other models stay where they were.

FABLE = b'{"model":"claude-fable-5-2","messages":[]}'
OPUS = b'{"model":"claude-opus-5-5","messages":[]}'


def test_a_model_limit_on_the_main_writes_no_mark(upstream, start, state):
    upstream.answers["main"] = (429, {**QUOTA, CLAIM: "seven_day_overage_included"}, b"fable ran out")
    port = start()
    assert ask(port, body=FABLE)[2] == b"ok"
    assert mark_of(start.proxy) is None
    upstream.answers["main"] = (200, {}, b"from the main")
    assert ask(port, body=OPUS)[2] == b"from the main"
    assert ask(port, body=FABLE)[2] == b"ok"
    assert upstream.tokens() == ["main", "reserve-1", "main", "reserve-1"]
    assert status_of(port)["providers"]["claude"]["model_waits"] == [{"account": "main", "model": "fable",
                                                                      "until": RESET}]
    assert [(x["account"], x["model"]) for x in events(state, "model_wait")] == [("main", "fable")]


def test_a_model_wait_ends_at_its_reset(upstream, start):
    now = [time.time()]
    upstream.answers["main"] = (429, {**QUOTA, CLAIM: "seven_day_opus", RESET_HEADER: str(int(now[0]) + 60)}, b"")
    port = start(clock=lambda: now[0])
    ask(port, body=OPUS)
    now[0] += 120
    upstream.answers["main"] = (200, {}, b"from the main")
    assert ask(port, body=OPUS)[2] == b"from the main"
    assert status_of(port)["providers"]["claude"]["model_waits"] == []


def test_a_model_limit_with_no_reset_waits_an_hour(upstream, start):
    upstream.answers["main"] = (429, {"anthropic-ratelimit-unified-status": "rejected", CLAIM: "overage"}, b"")
    port = start()
    ask(port, body=OPUS)
    (wait,) = status_of(port)["providers"]["claude"]["model_waits"]
    assert abs(wait["until"] - (time.time() + 3600)) < 30


@pytest.mark.parametrize("claim", ["seven_day", "five_hour", "something_new"])
def test_an_account_claim_still_takes_the_whole_account(upstream, start, b, claim):
    upstream.answers["main"] = (429, {**QUOTA, CLAIM: claim}, b"limit")
    port = start()
    ask(port, body=FABLE)
    assert mark_of(start.proxy) == (RESET, b)
    ask(port, body=OPUS)
    assert upstream.tokens() == ["main", "reserve-1", "reserve-1"]


@pytest.mark.parametrize("body", [b'{"a":1}', b'{"messages":[{"model":"claude-fable-5-2"}]}', b""])
def test_a_body_with_no_readable_model_counts_as_the_account(upstream, start, b, body):
    upstream.answers["main"] = (429, {**QUOTA, CLAIM: "overage"}, b"limit")
    ask(start(), body=body)
    assert mark_of(start.proxy) == (RESET, b)


def test_a_model_wait_on_a_reserve_passes_to_the_next_without_moving_the_mark(upstream, start, two, state):
    upstream.answers["b"] = (429, {**QUOTA, CLAIM: "overage"}, b"b without fable")
    upstream.answers["c"] = (200, {WEEKLY: "0.10"}, b"from c")
    port = go(start, two)
    put_mark(start.proxy, two["b"], RESET)
    assert ask(port, body=FABLE)[2] == b"from c"
    upstream.answers["b"] = (200, {}, b"from b")
    assert ask(port, body=OPUS)[2] == b"from b"
    assert ask(port, body=FABLE)[2] == b"from c"
    assert mark_of(start.proxy) == (RESET, two["b"])
    assert events(state, "switch") == []


# --- the delay at a reset ---------------------------------------------------------------------------------------
# At a reset each session comes back 1-30 s after it, by its own draw, so they do not all come in the same second.


@pytest.fixture
def at_reset(upstream, start):
    """The main ran out until T and came back; the clock is at T + 2, and sleeping moves it."""
    now = [time.time()]
    t = int(now[0]) + 60
    upstream.answers["main"] = (429, {**QUOTA, RESET_HEADER: str(t)}, b"limit")
    port = start(clock=lambda: now[0])
    draws, sleeps = [], []

    def draw(low, high):
        draws.append((low, high))
        return 7

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    start.proxy.draw, start.proxy.sleep = draw, sleep
    assert ask(port, headers=of(SID))[2] == b"ok"
    upstream.answers["main"] = (200, {}, b"from the main")
    now[0] = t + 2
    return {"port": port, "now": now, "t": t, "draws": draws, "sleeps": sleeps}


def test_who_comes_back_right_after_the_reset_waits_its_delay(upstream, at_reset):
    assert ask(at_reset["port"], headers=of(OTHER))[2] == b"from the main"
    assert at_reset["sleeps"] == [5]
    assert status_of(at_reset["port"])["providers"]["claude"]["held"] == 1


def test_after_30_s_nobody_waits(upstream, at_reset):
    at_reset["now"][0] = at_reset["t"] + 31
    ask(at_reset["port"], headers=of(OTHER))
    ask(at_reset["port"])
    assert at_reset["sleeps"] == []


def test_the_session_that_stays_on_its_account_does_not_wait(upstream, at_reset):
    assert ask(at_reset["port"], headers=of(SID))[2] == b"ok"  # stays on the reserve
    assert at_reset["sleeps"] == []


def test_each_session_draws_once(upstream, at_reset):
    ask(at_reset["port"], headers=of(OTHER))
    ask(at_reset["port"], headers=of(OTHER))
    assert at_reset["sleeps"] == [5]
    assert at_reset["draws"] == [(1, 30)]  # OTHER's, once; SID never had to wait, and never drew


def test_with_no_session_each_request_draws(upstream, at_reset):
    ask(at_reset["port"])
    assert at_reset["sleeps"] == [5]


# --- origins ----------------------------------------------------------------------------------------------------
# The origin `work` skips the seat c; a request with no origin header uses the whole queue.

WORK = {"x-ondeck-origin": "work"}


@pytest.fixture
def skip_c(start, two):
    def go_(**kw):
        return start(queue=two["queue"], credentials=two["credentials"], origins={"work": frozenset({two["c"]})},
                     **kw)
    return go_


def test_the_origin_header_never_reaches_the_upstream(upstream, skip_c, start, two):
    port = skip_c()
    ask(port, headers={**WORK, "x-app": "cli"})
    ask(port, path="/api/oauth/usage", headers=WORK)
    put_mark(start.proxy, two["b"], RESET)
    ask(port, headers=WORK)
    assert upstream.tokens() == ["main", "main", "b"]
    for request in upstream.requests:
        assert "x-ondeck-origin" not in {k.lower() for k in request["headers"]}
    assert upstream.requests[0]["headers"]["x-app"] == "cli"


def test_a_skipped_folder_never_answers_and_the_mark_stays(upstream, skip_c, start, two):
    port = skip_c()
    put_mark(start.proxy, two["c"], RESET)
    assert ask(port, headers=WORK)[2] == b"ok"
    assert upstream.tokens() == ["b"] and mark_of(start.proxy) == (RESET, two["c"])
    ask(port)
    assert upstream.tokens() == ["b", "b"] and mark_of(start.proxy) == (RESET, two["b"])


def test_after_a_429_the_skipped_folder_does_not_answer(upstream, skip_c, start, two):
    upstream.answers["main"] = (429, QUOTA, b"from the main")
    upstream.answers["b"] = (429, QUOTA, b"b ran out")
    upstream.answers["c"] = (200, {WEEKLY: "0.10"}, b"from c")
    port = skip_c()
    status, _, answer = ask(port, headers=WORK)
    assert (status, answer) == (429, b"from the main")
    assert upstream.tokens() == ["main", "b"] and mark_of(start.proxy) == (RESET, two["b"])
    assert ask(port, headers=WORK)[::2] == (429, b"from the main")
    assert upstream.tokens() == ["main", "b", "main"] and mark_of(start.proxy) == (RESET, two["b"])
    assert ask(port)[2] == b"from c"  # no origin: the seat, and the mark follows
    assert upstream.tokens()[-1] == "c" and mark_of(start.proxy) == (RESET, two["c"])


def test_with_no_folder_that_serves_the_request_goes_with_the_session_s_login(upstream, skip_c, start, two, state):
    (two["b"] / ".claude.json").write_text("{}")
    upstream.answers["main"] = (429, QUOTA, b"from the main")
    port = skip_c()
    put_mark(start.proxy, two["c"], RESET)
    status, _, answer = ask(port, headers=WORK)
    assert (status, answer) == (429, b"from the main")
    assert upstream.tokens() == ["main"] and mark_of(start.proxy) == (RESET, two["c"])
    assert [x.get("origin") for x in events(state, "no_reserve")] == ["work"]


def test_with_no_mark_the_main_s_429_marks_the_folder_of_the_whole_queue(upstream, skip_c, start, two, state):
    """The main account's limit is the provider's: with no mark the restricted request writes the folder the whole
    queue gives, and still does not use it."""
    (two["b"] / ".claude.json").write_text("{}")
    upstream.answers["main"] = (429, QUOTA, b"from the main")
    status, _, answer = ask(skip_c(), headers=WORK)
    assert (status, answer) == (429, b"from the main")
    assert upstream.tokens() == ["main"] and mark_of(start.proxy) == (RESET, two["c"])
    assert [(x["account"], x.get("origin")) for x in events(state, "switch")] == [("claude-c", "work")]


def test_a_429_of_a_folder_used_does_not_move_the_mark(upstream, start, two, isolated, state):
    """Queue b, d, c; the mark on c. The work request takes b, b runs out and d answers: b is out, and the mark
    stays on c."""
    d = logged_in(isolated / ".claude-d")
    port = start(queue=[ondeck.Seat(two["b"]), ondeck.Seat(d), ondeck.Seat(two["c"], 50)],
                 credentials={**two["credentials"], d: FakeCredential(("d",))},
                 origins={"work": frozenset({two["c"]})})
    put_mark(start.proxy, two["c"], RESET)
    upstream.answers["b"] = (429, QUOTA, b"b ran out")
    upstream.answers["d"] = (200, {}, b"from d")
    assert ask(port, headers=WORK)[2] == b"from d"
    assert upstream.tokens() == ["b", "d"] and mark_of(start.proxy) == (RESET, two["c"])
    assert [(x["account"], x["origin"]) for x in events(state, "exhausted")] == [("claude-b", "work")]
    assert ask(port)[2] == b"from d"  # no origin: b is out for it too, and the mark moves to d
    assert mark_of(start.proxy) == (RESET, d)


def test_a_request_with_no_origin_uses_the_whole_queue(upstream, skip_c, start, two, state):
    upstream.answers["main"] = (429, QUOTA, b"from the main")
    upstream.answers["b"] = (429, QUOTA, b"b ran out")
    upstream.answers["c"] = (200, {WEEKLY: "0.10"}, b"from c")
    assert ask(skip_c())[2] == b"from c"
    assert upstream.tokens() == ["main", "b", "c"] and mark_of(start.proxy) == (RESET, two["c"])
    assert all("origin" not in x for x in events(state, "switch") + events(state, "exhausted"))


def test_the_diary_says_who_answered_each_origin(upstream, skip_c, start, two, state):
    port = skip_c()
    put_mark(start.proxy, two["c"], RESET)
    for _ in range(2):
        ask(port)
        ask(port, headers=WORK)
    assert [(x["account"], x.get("origin")) for x in events(state, "account")] == \
        [("claude-b", None), ("claude-b", "work")]  # the request with no origin moved the mark to b
    put_mark(start.proxy, two["c"], RESET)
    two["credentials"][two["b"]].error = ondeck.NoToken("no entry")
    ask(port)
    ask(port, headers=WORK)
    assert [(x["account"], x.get("origin")) for x in events(state, "account")][2:] == \
        [("claude-c", None), ("main", "work")]


@pytest.mark.parametrize("unknown, tokens", [("all", ["b"]), ("none", ["main"])])
def test_an_unknown_origin_follows_the_config(upstream, skip_c, start, two, state, unknown, tokens):
    port = skip_c(unknown_origin=unknown)
    put_mark(start.proxy, two["b"], RESET)
    ask(port, headers={"x-ondeck-origin": "stranger; rm"})
    assert upstream.tokens() == tokens
    assert "stranger" not in (state / "diary.jsonl").read_text()


def test_an_origin_sent_twice_uses_no_reserve(upstream, skip_c, start, two):
    port = skip_c()
    put_mark(start.proxy, two["b"], RESET)
    c = socket.create_connection(("127.0.0.1", port), timeout=10)
    c.sendall(f"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer main\r\n".encode() +
              b"x-ondeck-origin: work\r\nx-ondeck-origin: other\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
    reply = b""
    while True:
        chunk = c.recv(65536)
        if not chunk:
            break
        reply += chunk
    c.close()
    assert reply.startswith(b"HTTP/1.1 200")
    assert upstream.tokens() == ["main"]


# --- an origin with no login of its own -------------------------------------------------------------------------
# The origin `agents` has `"main": false`: the credential it brings is never used, and the queue answers it from its
# first request on. A request with no origin header still starts on its own login.

AGENTS = {"x-ondeck-origin": "agents"}


@pytest.fixture
def no_login(start, two):
    def go_(**kw):
        return start(queue=two["queue"], credentials=two["credentials"], origins={"agents": frozenset()},
                     no_main={"agents"}, **kw)
    return go_


def test_an_origin_with_no_login_starts_on_the_queue(upstream, no_login, start, two, state):
    port = no_login()
    assert ask(port, headers=AGENTS, token="placeholder")[2] == b"ok"
    assert ask(port)[2] == b"ok"  # no origin: its own login, as always
    assert upstream.tokens() == ["b", "main"]
    assert mark_of(start.proxy) is None
    assert [(x["account"], x.get("origin")) for x in events(state, "account")][:1] == [("claude-b", "agents")]


def test_an_origin_with_no_login_never_falls_back_to_the_main(upstream, no_login, start, two, state):
    upstream.answers["b"] = (429, QUOTA, b"b ran out")
    upstream.answers["c"] = (200, {WEEKLY: "0.10"}, b"from c")
    port = no_login()
    assert ask(port, headers=AGENTS, token="placeholder")[2] == b"from c"
    assert ask(port, headers=AGENTS, token="placeholder")[2] == b"from c"  # b is out until its reset
    assert upstream.tokens() == ["b", "c", "c"]
    assert mark_of(start.proxy) is None  # only the main running out writes the mark
    assert [(x["account"], x.get("origin")) for x in events(state, "exhausted")] == [("claude-b", "agents")]
    assert ask(port)[2] == b"ok" and upstream.tokens()[-1] == "main"


def test_an_origin_with_no_login_follows_no_mark(upstream, no_login, start, two):
    port = no_login()
    put_mark(start.proxy, two["c"], RESET)
    assert ask(port, headers=AGENTS, token="placeholder")[2] == b"ok"
    assert upstream.tokens() == ["b"] and mark_of(start.proxy) == (RESET, two["c"])


def test_an_origin_with_no_login_waits_for_a_model_on_the_queue(upstream, no_login, start, two, state):
    upstream.answers["b"] = (429, {**QUOTA, CLAIM: "seven_day_opus"}, b"b: no opus")
    upstream.answers["c"] = (200, {}, b"from c")
    port = no_login()
    assert ask(port, body=OPUS, headers=AGENTS, token="placeholder")[2] == b"from c"
    assert upstream.tokens() == ["b", "c"]
    assert [(x["account"], x["model"]) for x in events(state, "model_wait")] == [("claude-b", "opus")]
    assert mark_of(start.proxy) is None
    assert [w["account"] for w in status_of(port)["providers"]["claude"]["model_waits"]] == ["claude-b"]


def test_with_the_whole_queue_out_the_last_429_then_one_from_here(upstream, no_login, start, two, state):
    upstream.answers["b"] = (429, QUOTA, b"b ran out")
    upstream.answers["c"] = (429, QUOTA, b"c ran out")
    port = no_login()
    assert ask(port, headers=AGENTS, token="placeholder")[::2] == (429, b"c ran out")
    assert upstream.tokens() == ["b", "c"]  # the last account's 429, never the stand-in's answer
    status, headers, body = ask(port, headers=AGENTS, token="placeholder")  # both out until their reset
    assert status == 429 and json.loads(body)["error"]["type"] == "rate_limit_error"
    assert abs(int(headers["retry-after"]) - (RESET - time.time())) < 30  # until the first reset
    assert upstream.tokens() == ["b", "c"]  # the stand-in never goes upstream
    assert [x.get("origin") for x in events(state, "queue_exhausted")] == ["agents"]


def test_with_no_login_in_the_queue_the_stand_in_stays_here(upstream, no_login, start, two, state):
    for folder in (two["b"], two["c"]):
        (folder / ".claude.json").write_text("{}")
    status, headers, _ = ask(no_login(), headers=AGENTS, token="placeholder")
    assert status == 429 and "retry-after" in headers and upstream.tokens() == []
    assert [x.get("origin") for x in events(state, "no_reserve")] == ["agents"]


def test_a_pin_on_the_main_does_not_hold_an_origin_with_no_login(upstream, no_login, start, two):
    port = no_login()
    ask(port, headers={**AGENTS, **of(SID)}, token="placeholder")
    start.proxy.set_pin("claude", SID, None)
    assert ask(port, headers={**AGENTS, **of(SID)}, token="placeholder")[2] == b"ok"
    assert upstream.tokens() == ["b", "b"]


def test_with_the_queue_out_the_session_keeps_its_pin(upstream, no_login, start, two):
    port = no_login()
    ask(port, headers={**AGENTS, **of(SID)}, token="placeholder")
    upstream.answers["b"] = (429, QUOTA, b"b ran out")
    upstream.answers["c"] = (429, QUOTA, b"c ran out")
    ask(port, headers={**AGENTS, **of(SID)}, token="placeholder")
    assert ask(port, headers={**AGENTS, **of(SID)}, token="placeholder")[0] == 429
    assert start.proxy.pin_live("claude", SID, time.time()).account == two["b"]  # never moved to the main


# --- the diary's names ------------------------------------------------------------------------------------------


def test_every_line_says_the_provider_and_never_a_session_id(upstream, stuck, state):
    for line in diary(state):
        assert line["provider"] == "claude"
        assert SID not in json.dumps(line)


def test_an_error_with_a_body_is_classified_and_delivered_whole(upstream, start):
    upstream.answers["main"] = (429, {"retry-after": "1"}, b"x" * 5000)
    status, _, answer = ask(start())
    assert (status, answer) == (429, b"x" * 5000)


def test_with_no_injected_credential_the_folder_s_own_login_is_read(upstream, start, b):
    """The adapter reads the queue folder's login itself (here the file Claude Code keeps off macOS); the switch
    asks for it while the provider's state is locked."""
    (b / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "from-the-folder",
                                                                       "expiresAt": 9_000_000_000_000}}))
    upstream.answers["main"] = (429, QUOTA, b"limit")
    port = start(credentials={}, adapters={"claude": ondeck.ClaudeAdapter("claude", platform="linux")})
    start.proxy.credential_of = None
    assert ask(port)[2] == b"ok"
    assert upstream.tokens() == ["main", "from-the-folder"]


# --- headers, retries and the swapped credential ----------------------------------------------------------------


def test_repeated_headers_pass_as_they_came(upstream, start):
    port = start()
    c = socket.create_connection(("127.0.0.1", port), timeout=10)
    c.sendall(f"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer main\r\n"
              "anthropic-beta: one\r\nanthropic-beta: two\r\nCookie: a=1\r\nCookie: b=2\r\n"
              "Content-Length: 2\r\nConnection: close\r\n\r\n{}".encode())
    while c.recv(65536):
        pass
    c.close()
    raw = upstream.requests[0]["raw_headers"]
    assert [v for k, v in raw if k.lower() == "anthropic-beta"] == ["one", "two"]
    assert [v for k, v in raw if k.lower() == "cookie"] == ["a=1", "b=2"]
    assert [v for k, v in raw if k.lower() == "authorization"] == ["Bearer main"]


def test_a_swap_drops_the_client_s_api_key_too(upstream, start, b):
    port = start()
    put_mark(start.proxy, b, RESET)
    ask(port, headers={"x-api-key": "the-session-s-key"})
    raw = upstream.requests[0]["raw_headers"]
    assert [v for k, v in raw if k.lower() in ("authorization", "x-api-key")] == ["Bearer reserve-1"]


def test_with_no_swap_the_api_key_passes(upstream, start):
    ask(start(), headers={"x-api-key": "the-session-s-key"})
    raw = upstream.requests[0]["raw_headers"]
    assert [v for k, v in raw if k.lower() == "x-api-key"] == ["the-session-s-key"]


class RawUpstream:
    """An upstream that runs `serve(connection, index)` for each connection it accepts, and counts requests."""

    def __init__(self, serve):
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(8)
        self.url = f"http://127.0.0.1:{self.server.getsockname()[1]}"
        self.requests = 0
        self.serve = serve
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        index = 0
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(self, connection, index), daemon=True).start()
            index += 1

    def read_request(self, connection, buffer=b""):
        while b"\r\n\r\n" not in buffer:
            chunk = connection.recv(65536)
            if not chunk:
                return None
            buffer += chunk
        head, rest = buffer.split(b"\r\n\r\n", 1)
        size = next((int(line.split(b":")[1]) for line in head.split(b"\r\n")
                     if line.lower().startswith(b"content-length:")), 0)
        while len(rest) < size:
            rest += connection.recv(65536)
        self.requests += 1
        return rest[size:]


OK_REPLY = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"


def test_a_kept_connection_the_upstream_closed_gets_a_second_chance(start):
    def serve(upstream, connection, index):
        if upstream.read_request(connection) is not None:
            connection.sendall(OK_REPLY)
        connection.close()  # keep-alive promised, then closed: the next request on it fails before any byte

    upstream = RawUpstream(serve)
    c = http.client.HTTPConnection("127.0.0.1", start(url=upstream.url), timeout=10)
    assert ask(0, conn=c)[::2] == (200, b"ok")
    time.sleep(0.2)
    assert ask(0, conn=c)[::2] == (200, b"ok")
    assert upstream.requests == 2


def test_a_kept_connection_the_upstream_reset_is_dropped_before_it_is_used(start, monkeypatch):
    # the upstream answers, then resets the kept connection (RST, not FIN). On BSD the next send may still succeed
    # and the reset only shows in getresponse, as ECONNRESET: the turn would end in a 502 the upstream never read.
    # The kept connection is checked before reuse, so the turn goes on a fresh one.
    import struct

    answered = threading.Event()

    def serve(upstream, connection, index):
        if upstream.read_request(connection) is not None:
            connection.sendall(OK_REPLY)
        if index:  # only the kept connection is reset
            return
        answered.wait(10)  # on Windows a reset also throws away an answer that was not read yet
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        connection.close()

    real = http.client.HTTPConnection.getresponse

    def bsd_getresponse(self):  # the proxy's connection upstream, used again after it answered: the reset shows here
        if self.port == upstream_port:
            if getattr(self, "answered_once", False):
                raise ConnectionResetError(54, "Connection reset by peer")
            self.answered_once = True  # on the object: an id() can be reused by the next connection
        return real(self)

    real_send = http.client.HTTPConnection.send

    def bsd_send(self, data):  # on BSD the write after the reset may still succeed: it goes nowhere
        if self.port == upstream_port and getattr(self, "answered_once", False):
            try:
                return real_send(self, data)
            except OSError:
                return None
        return real_send(self, data)

    monkeypatch.setattr(http.client.HTTPConnection, "getresponse", bsd_getresponse)
    monkeypatch.setattr(http.client.HTTPConnection, "send", bsd_send)
    upstream = RawUpstream(serve)
    upstream_port = int(upstream.url.rsplit(":", 1)[1].strip("/"))
    c = http.client.HTTPConnection("127.0.0.1", start(url=upstream.url), timeout=10)
    assert ask(0, conn=c)[::2] == (200, b"ok")
    answered.set()
    time.sleep(0.2)
    assert ask(0, conn=c)[::2] == (200, b"ok")
    assert upstream.requests == 2


def test_a_fresh_connection_that_replaced_a_stale_one_is_never_retried(start, state):
    # the kept connection went stale (the upstream closed it while idle), so the turn goes on a fresh one; the
    # upstream reads it there and falls before the status line. It may have run the turn: no second send.
    def serve(upstream, connection, index):
        if index == 0:
            if upstream.read_request(connection) is not None:
                connection.sendall(OK_REPLY)
        elif index == 1:
            upstream.read_request(connection)
        else:
            if upstream.read_request(connection) is not None:
                connection.sendall(OK_REPLY)
        connection.close()

    upstream = RawUpstream(serve)
    c = http.client.HTTPConnection("127.0.0.1", start(url=upstream.url), timeout=10)
    assert ask(0, conn=c)[::2] == (200, b"ok")
    time.sleep(0.2)
    assert ask(0, conn=c)[0] == 502
    assert upstream.requests == 2
    assert [x["reason"] for x in events(state, "unreachable")] == ["RemoteDisconnected"]


def test_a_kept_connection_that_closes_after_the_check_still_gets_its_second_chance(start, monkeypatch):
    # the upstream may close between the check and the write: the kept connection still gets one more try
    monkeypatch.setattr(ondeck, "_stale", lambda conn: False)

    def serve(upstream, connection, index):
        if upstream.read_request(connection) is not None:
            connection.sendall(OK_REPLY)
        connection.close()

    upstream = RawUpstream(serve)
    c = http.client.HTTPConnection("127.0.0.1", start(url=upstream.url), timeout=10)
    assert ask(0, conn=c)[::2] == (200, b"ok")
    time.sleep(0.2)
    assert ask(0, conn=c)[::2] == (200, b"ok")
    assert upstream.requests == 2


def test_a_good_kept_connection_is_used_again(start):
    accepted = []

    def serve(upstream, connection, index):
        accepted.append(index)
        rest = b""
        while True:
            rest = upstream.read_request(connection, rest)
            if rest is None:
                break
            connection.sendall(OK_REPLY)
        connection.close()

    upstream = RawUpstream(serve)
    c = http.client.HTTPConnection("127.0.0.1", start(url=upstream.url), timeout=10)
    for _ in range(3):
        assert ask(0, conn=c)[::2] == (200, b"ok")
        time.sleep(0.05)
    assert upstream.requests == 3
    assert accepted == [0]


def test_a_fresh_connection_that_fails_is_never_retried(start, state):
    def serve(upstream, connection, index):
        upstream.read_request(connection)
        connection.close()  # the request was read, maybe processed: no answer at all

    upstream = RawUpstream(serve)
    assert ask(start(url=upstream.url))[0] == 502
    assert upstream.requests == 1
    assert [x["reason"] for x in events(state, "unreachable")] == ["RemoteDisconnected"]


def test_a_read_timeout_is_never_retried(start, state, monkeypatch):
    monkeypatch.setattr(ondeck, "UPSTREAM_TIMEOUT", 0.5)
    release = threading.Event()

    def serve(upstream, connection, index):
        upstream.read_request(connection)
        release.wait(5)
        connection.close()

    upstream = RawUpstream(serve)
    try:
        assert ask(start(url=upstream.url))[0] == 502
    finally:
        release.set()
    assert upstream.requests == 1
