"""A web page in the person's browser can reach the loopback port (a cross-site POST, or DNS rebinding). ondeck
answers only requests addressed to itself, refuses what a browser sends, and swaps the credential only of a request
that brought its own."""

from __future__ import annotations

import socket

import pytest

from conftest import QUOTA, RESET, ask, events, put_mark


def raw(port, lines, body=b"{}"):
    """One request with exactly these header lines; (status, the reply)."""
    head = "".join(f"{line}\r\n" for line in lines)
    c = socket.create_connection(("127.0.0.1", port), timeout=10)
    c.sendall(f"POST /v1/messages HTTP/1.1\r\n{head}Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
              .encode() + body)
    reply = b""
    while True:
        chunk = c.recv(65536)
        if not chunk:
            break
        reply += chunk
    c.close()
    return int(reply.split(b" ", 2)[1]), reply


@pytest.mark.parametrize("host", ["evil.example:{port}", "127.0.0.1:1", "127.0.0.1", "localhost", "{port}",
                                  "127.0.0.1:{port}.evil.example", None])
def test_a_request_not_addressed_to_ondeck_is_refused(upstream, start, state, b, host):
    port = start()
    put_mark(start.proxy, b, RESET)
    lines = ["Authorization: Bearer main"] + ([f"Host: {host.format(port=port)}"] if host is not None else [])
    status, reply = raw(port, lines)
    assert status == 421
    assert upstream.requests == []
    assert [x["reason"] for x in events(state, "refused")] == ["host"]
    assert "evil" not in (state / "diary.jsonl").read_text()


@pytest.mark.parametrize("host", ["127.0.0.1:{port}", "localhost:{port}", "LOCALHOST:{port}", "[::1]:{port}"])
def test_loopback_names_are_ondeck(upstream, start, host):
    port = start()
    status, _ = raw(port, [f"Host: {host.format(port=port)}", "Authorization: Bearer main"])
    assert status == 200 and upstream.tokens() == ["main"]


def test_the_status_route_answers_only_to_its_own_host(upstream, start):
    port = start()
    c = socket.create_connection(("127.0.0.1", port), timeout=10)
    c.sendall(b"GET /_ondeck HTTP/1.1\r\nHost: evil.example\r\nConnection: close\r\n\r\n")
    assert c.recv(65536).startswith(b"HTTP/1.1 421")
    c.close()


@pytest.mark.parametrize("header", ["Origin: https://evil.example", "Origin: null", "Sec-Fetch-Site: cross-site",
                                    "Sec-Fetch-Site: same-site"])
def test_what_a_browser_sends_is_refused(upstream, start, state, b, header):
    port = start()
    put_mark(start.proxy, b, RESET)
    status, _ = raw(port, [f"Host: 127.0.0.1:{port}", "Authorization: Bearer main", header])
    assert status == 403
    assert upstream.requests == []
    assert [x["reason"] for x in events(state, "refused")] == ["browser"]
    assert "evil" not in (state / "diary.jsonl").read_text()


@pytest.mark.parametrize("value", ["none", "same-origin"])
def test_a_fetch_site_of_none_or_same_origin_passes(upstream, start, value):
    port = start()
    status, _ = raw(port, [f"Host: 127.0.0.1:{port}", "Authorization: Bearer main", f"Sec-Fetch-Site: {value}"])
    assert status == 200


@pytest.mark.parametrize("lines", [[], ["Authorization: "], ["x-api-key: "]], ids=["none", "empty", "empty-key"])
def test_a_turn_without_its_own_credential_never_gets_a_reserve(upstream, start, state, b, lines):
    port = start()
    put_mark(start.proxy, b, RESET)
    upstream.answers[""] = (429, QUOTA, b"no credential")
    status, reply = raw(port, [f"Host: 127.0.0.1:{port}"] + lines)
    assert status == 429 and reply.endswith(b"no credential")
    assert upstream.tokens() == [""]  # as it came: nothing added, and no second try
    assert [x["reason"] for x in events(state, "refused")] == ["no_credential"]
    assert events(state, "switch") == [] and not (state / "pins.json").exists()


def test_an_api_key_counts_as_its_own_credential(upstream, start, b):
    port = start()
    put_mark(start.proxy, b, RESET)
    status, _ = raw(port, [f"Host: 127.0.0.1:{port}", "x-api-key: some-key"])
    assert status == 200 and upstream.tokens() == ["reserve-1"]


def test_a_claude_code_request_still_swaps(upstream, start, state):
    """What Claude Code sends through ANTHROPIC_BASE_URL=http://127.0.0.1:<port>: no Origin, no Sec-Fetch-Site."""
    upstream.answers["main"] = (429, QUOTA, b"limit")
    port = start()
    status, _, answer = ask(port, headers={"x-app": "cli", "user-agent": "claude-cli/1 (external, cli)",
                                           "anthropic-beta": "some-beta-1",
                                           "X-Claude-Code-Session-Id": "11111111-2222-4333-8444-555555555555"})
    assert (status, answer) == (200, b"ok")
    assert upstream.tokens() == ["main", "reserve-1"]
    assert events(state, "refused") == []


def test_a_post_to_the_status_route_reads_its_body_first(upstream, start):
    port = start()
    c = socket.create_connection(("127.0.0.1", port), timeout=10)
    c.sendall(f"POST /_ondeck HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: 5\r\n\r\nhello"
              f"GET /_ondeck HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode())
    reply = b""
    while True:
        chunk = c.recv(65536)
        if not chunk:
            break
        reply += chunk
    c.close()
    assert reply.count(b"HTTP/1.1 200") == 2  # the body was not read as a second request


@pytest.mark.parametrize("length", ["abc", "-1", "1, 2"])
def test_a_bad_content_length_is_a_400(upstream, start, length):
    port = start()
    for path in ("/v1/messages", "/_ondeck"):
        status, _ = raw_with(port, path, [f"Host: 127.0.0.1:{port}", "Authorization: Bearer main",
                                          f"Content-Length: {length}"])
        assert status == 400
    assert upstream.requests == []


def raw_with(port, path, lines):
    c = socket.create_connection(("127.0.0.1", port), timeout=10)
    c.sendall(f"POST {path} HTTP/1.1\r\n{''.join(line + chr(13) + chr(10) for line in lines)}"
              "Connection: close\r\n\r\n".encode())
    reply = b""
    while True:
        chunk = c.recv(65536)
        if not chunk:
            break
        reply += chunk
    c.close()
    return int(reply.split(b" ", 2)[1]), reply


def test_refused_lines_come_once_per_reason_a_minute(upstream, start, state):
    now = [1_800_000_000.0]
    port = start(clock=lambda: now[0])
    browser = [f"Host: 127.0.0.1:{port}", "Authorization: Bearer main", "Origin: https://evil.example"]
    for _ in range(3):
        assert raw(port, browser)[0] == 403
        assert raw(port, ["Host: elsewhere.example", "Authorization: Bearer main"])[0] == 421
        assert raw(port, [f"Host: 127.0.0.1:{port}"])[0] == 200
    now[0] += 59
    assert raw(port, browser)[0] == 403
    now[0] += 1
    assert raw(port, browser)[0] == 403
    reasons = [x["reason"] for x in events(state, "refused")]
    assert reasons == ["browser", "host", "no_credential", "browser"]
