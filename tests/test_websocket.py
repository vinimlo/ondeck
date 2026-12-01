"""The WebSocket tunnel in the core, with a fake adapter whose `swap` is "reconnect": nothing in the tunnel depends
on Codex. The upstream and the client are raw loopback sockets (tests/wsfake.py)."""

from __future__ import annotations

import json
import socket
import time

import pytest

import ondeck
from conftest import RESET, events, put_mark
from wsfake import (
    B_ACCOUNT,
    B_TOKEN,
    BINARY,
    CLOSE,
    CONTINUATION,
    MAIN_ACCOUNT,
    MAIN_TOKEN,
    PING,
    PONG,
    TEXT,
    FakeCodexCredential,
    FakeWSClient,
    FakeWSUpstream,
    answer,
    frame,
    limit_mode,
    rate_limits,
    text,
)

SID = "0e0e0e0e-1111-4222-8333-444444444444"
HELLO = {"type": "response.create", "model": "some-model", "input": [{"role": "user", "content": "hello"}]}


class FakeTunnelAdapter:
    """A provider that is not Codex: turns are /turn, the session is in session-id, and a server message
    {"type": "codex.rate_limits"} (the fake upstream's) says the quota. No login check."""
    name = "fake"
    prefix = "/fake"
    upstream = "http://upstream.invalid"
    swap = "reconnect"
    credential_headers = ("authorization", "chatgpt-account-id")

    def is_turn(self, method, path):
        return path.split("?")[0].endswith("/turn")

    def session(self, headers):
        return headers.get("session-id")

    def model_family(self, body_head):
        return None

    def classify(self, status, headers, body_head=b""):
        return ondeck.passing() if status == 429 else ondeck.ok()

    def classify_message(self, message):
        if message.get("type") != "codex.rate_limits":
            return ondeck.passing()
        limits = message["rate_limits"]
        if limits["limit_reached"]:
            return ondeck.quota(limits["primary"]["reset_at"], 1.0)
        return ondeck.ok(limits["primary"]["used_percent"] / 100)

    def credential(self, folder):
        raise AssertionError("the tests inject the credentials")


class ReplayAdapter(FakeTunnelAdapter):
    swap = "replay"


@pytest.fixture
def ws():
    upstream = FakeWSUpstream()
    yield upstream
    upstream.stop()


@pytest.fixture
def folder(isolated):
    path = isolated / ".fake-b"
    path.mkdir()
    return path


@pytest.fixture
def tunnel(start, state, ws, folder):
    """A proxy with the fake adapter in front of the fake WebSocket upstream; the queue is [folder] (B)."""
    def go(adapter=None, queue=None, credentials=None):
        seats = queue if queue is not None else [ondeck.Seat(folder)]
        port = start(providers={"fake": ondeck.ProviderConfig(seats, "unused", ws.url)},
                     adapters={"fake": adapter or FakeTunnelAdapter()},
                     credentials=credentials or {folder: FakeCodexCredential()})
        go.provider = start.proxy.providers["fake"]
        return port
    return go


def client(port, **kwargs):
    return FakeWSClient(port, path="/fake/turn", **kwargs)


def wait_for(condition, seconds=5):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


# --- the tunnel ----------------------------------------------------------------------------------------------


def test_a_turn_with_quota_passes_through_the_tunnel(tunnel, ws, state):
    port = tunnel()
    c = client(port)
    seen = c.turn(HELLO)
    assert seen == [rate_limits(13)] + answer()
    conn, = ws.connections
    assert conn.path == "/turn" and conn.header("authorization") == f"Bearer {MAIN_TOKEN}"
    assert conn.account == MAIN_ACCOUNT and conn.header("session-id") == SID
    assert conn.messages == [HELLO]
    assert wait_for(lambda: bytes(conn.raw) == bytes(c.sent[0]))  # the client's bytes, unmasked by no one
    assert [(x["event"], x["account"]) for x in events(state, "pinned")] == [("pinned", "main")]
    c.close()


def test_the_extension_header_and_the_origin_header_never_go_up(tunnel, ws):
    port = tunnel()
    c = client(port, headers=[("x-ondeck-origin", "someone")])
    c.turn(HELLO)
    conn, = ws.connections
    assert "sec-websocket-extensions" not in conn.names()
    assert "x-ondeck-origin" not in conn.names()
    assert conn.header("upgrade").lower() == "websocket" and "upgrade" in conn.header("connection").lower()
    assert conn.header("sec-websocket-key") and conn.header("sec-websocket-version") == "13"
    assert conn.header("openai-beta") == "responses_websockets=test-value"
    c.close()


def test_a_quota_message_is_held_and_the_reconnection_goes_to_the_next_account(tunnel, ws, state, folder):
    ws.modes[MAIN_ACCOUNT] = limit_mode
    port = tunnel()
    c = client(port)
    seen = c.turn(HELLO)
    assert seen == [rate_limits(13)] + answer()
    assert c.connections == 2 and c.statuses == [101, 101]
    assert not any(m.get("rate_limits", {}).get("limit_reached") for m in c.messages)  # never saw A's limit
    assert not any(opcode == CLOSE for _, _, opcode, _, _ in c.frames)  # closed with no closing frame
    first, second = ws.connections
    assert (first.account, second.account) == (MAIN_ACCOUNT, B_ACCOUNT)
    assert second.header("authorization") == f"Bearer {B_TOKEN}"
    assert [k for k in second.names() if k in ("authorization", "chatgpt-account-id")] == \
        ["authorization", "chatgpt-account-id"]  # the client's own went, the account's came, once each
    assert first.messages == second.messages == [HELLO]
    assert bytes(c.sent[1]) == bytes(second.raw)
    assert wait_for(first.closed.is_set)  # the upstream socket of the spent account was closed
    switch, = events(state, "switch")
    assert (switch["account"], switch["until"], switch["swap"]) == ("fake-b", RESET, "reconnect")
    assert tunnel.provider.mark() == (RESET, folder)
    pins = json.loads((state / "pins.json").read_text())
    assert pins[f"fake:{SID}"]["account"] == str(folder)
    c.close()


def test_with_the_whole_queue_out_the_quota_message_passes_and_nothing_is_pinned(tunnel, ws, state):
    ws.modes[MAIN_ACCOUNT] = limit_mode
    ws.modes[B_ACCOUNT] = limit_mode
    port = tunnel()
    c = client(port)
    seen = c.turn(HELLO, until="codex.rate_limits")
    assert seen == [rate_limits(100, limit_reached=True)]  # B's, after A's was held
    assert [x.account for x in ws.connections] == [MAIN_ACCOUNT, B_ACCOUNT]
    assert [x["account"] for x in events(state, "exhausted")] == ["fake-b"]
    assert events(state, "queue_exhausted")
    assert not (state / "pins.json").exists() or f"fake:{SID}" not in json.loads((state / "pins.json").read_text())
    assert not events(state, "pinned")
    c.close()


def test_with_no_queue_the_main_s_quota_message_passes(tunnel, ws, state):
    ws.modes[MAIN_ACCOUNT] = limit_mode
    port = tunnel(queue=[])
    c = client(port)
    seen = c.turn(HELLO, until="codex.rate_limits")
    assert seen == [rate_limits(100, limit_reached=True)] and c.connections == 1
    assert not events(state, "pinned") and not events(state, "switch")
    c.close()


def test_a_replay_adapter_never_gets_a_tunnel(tunnel, ws):
    port = tunnel(adapter=ReplayAdapter())
    c = client(port)
    status, _ = c.connect()
    assert status == 200
    assert ws.connections == []
    (method, path, headers, _), = ws.http
    assert (method, path) == ("GET", "/turn") and "upgrade" not in [k.lower() for k, _ in headers]
    c.close()


def test_a_turn_with_no_credential_of_its_own_tunnels_as_it_came(tunnel, ws, state, folder):
    port = tunnel()
    put_mark(tunnel.provider.proxy, folder, RESET, provider="fake")
    c = client(port, token=None, account=None)
    c.turn(HELLO)
    conn, = ws.connections
    assert conn.header("authorization") is None and conn.account is None
    assert [x["reason"] for x in events(state, "refused")] == ["no_credential"]
    c.close()


def test_while_the_main_is_out_the_tunnel_opens_on_the_reserve(tunnel, ws, state, folder):
    port = tunnel()
    put_mark(tunnel.provider.proxy, folder, RESET, provider="fake")
    c = client(port)
    c.turn(HELLO)
    conn, = ws.connections
    assert conn.account == B_ACCOUNT and c.connections == 1
    c.close()


def test_a_handshake_the_upstream_refuses_reaches_the_client_as_it_came(tunnel, ws):
    ws.handshakes[MAIN_ACCOUNT] = (403, {"content-type": "application/json"}, b'{"detail":"no"}')
    port = tunnel()
    c = client(port)
    status, headers = c.connect()
    assert status == 403
    assert c.wire.exactly(15) == b'{"detail":"no"}'
    c.close()


# --- the frames, from the server to the client -------------------------------------------------------------


def scripted(*frames_):
    """A mode that answers the client's message with exactly these raw frames."""
    def respond(conn, message):
        for data in frames_:
            conn.send(data)
    return respond


def test_ping_pong_and_close_pass_both_ways(tunnel, ws):
    sent = [frame(PING, b"p1"), frame(PONG, b"p2"), text({"type": "response.completed"})]
    ws.modes[MAIN_ACCOUNT] = scripted(*sent)
    port = tunnel()
    c = client(port)
    c.turn(HELLO)
    assert [raw for _, _, _, _, raw in c.frames] == sent
    c.send(frame(PING, b"from-client", mask=True))
    _, _, opcode, payload, _ = c.read()
    assert (opcode, payload) == (PONG, b"from-client")  # the upstream's answer to the client's ping
    c.send(frame(CLOSE, b"\x03\xe8", mask=True))
    _, _, opcode, payload, _ = c.read()
    assert (opcode, payload) == (CLOSE, b"\x03\xe8")
    conn, = ws.connections
    assert [op for op, _ in conn.frames] == [TEXT, PING, CLOSE]
    assert c.read() is None  # the tunnel ends with the close
    c.close()


def test_a_fragmented_message_is_joined_and_passes_as_it_came(tunnel, ws):
    body = json.dumps({"type": "response.output_text.delta", "delta": "abcdef"}).encode()
    parts = [frame(TEXT, body[:10], fin=False), frame(CONTINUATION, body[10:20], fin=False),
             frame(PING, b"in-between"), frame(CONTINUATION, body[20:], fin=True)]
    done = text({"type": "response.completed"})
    ws.modes[MAIN_ACCOUNT] = scripted(*parts, done)
    port = tunnel()
    c = client(port)
    c.turn(HELLO)
    raws = [raw for _, _, _, _, raw in c.frames]
    assert raws == [parts[2], parts[0], parts[1], parts[3], done]  # the ping is not held behind the message
    c.close()


def test_a_fragmented_quota_message_is_held_whole(tunnel, ws, state):
    body = json.dumps(rate_limits(100, limit_reached=True)).encode()

    def fragmented(conn, message):
        conn.send(frame(TEXT, body[:20], fin=False))
        conn.send(frame(CONTINUATION, body[20:], fin=True))
    ws.modes[MAIN_ACCOUNT] = fragmented
    port = tunnel()
    c = client(port)
    seen = c.turn(HELLO)
    assert seen == [rate_limits(13)] + answer() and c.connections == 2
    assert not any(raw.startswith(frame(TEXT, body[:20], fin=False)) for _, _, _, _, raw in c.frames)
    assert events(state, "switch")[0]["swap"] == "reconnect"
    c.close()


@pytest.mark.parametrize("size", [300, 70_000], ids=["16-bit", "64-bit"])
def test_long_frames_are_read(tunnel, ws, state, folder, size):
    big = text({"type": "response.output_text.delta", "delta": "x" * size})
    limit = json.dumps(rate_limits(100, limit_reached=True)).encode()
    padded = limit[:-1] + b', "pad": "' + b"y" * size + b'"}'
    ws.modes[MAIN_ACCOUNT] = scripted(big, frame(TEXT, padded))
    port = tunnel()
    c = client(port)
    seen = c.turn(HELLO)
    assert c.frames[0][4] == big
    assert seen[-1]["type"] == "response.completed" and c.connections == 2  # the long quota message was read
    assert tunnel.provider.mark() == (RESET, folder)
    c.close()


def test_a_compressed_frame_passes_unread_with_one_line_per_account(tunnel, ws, state):
    limit = json.dumps(rate_limits(100, limit_reached=True)).encode()
    squeezed = frame(TEXT, limit, rsv1=True)
    ws.modes[MAIN_ACCOUNT] = scripted(squeezed, squeezed, text({"type": "response.completed"}))
    port = tunnel()
    c = client(port)
    c.turn(HELLO)
    assert [raw for _, _, _, _, raw in c.frames][:2] == [squeezed, squeezed]
    assert c.connections == 1 and not events(state, "switch")
    assert [(x["account"]) for x in events(state, "ws_compressed")] == ["main"]
    c.close()


def test_a_message_above_the_ceiling_passes_unread(tunnel, ws, state, monkeypatch):
    monkeypatch.setattr(ondeck, "WS_CAP", 1000)
    limit = json.dumps(rate_limits(100, limit_reached=True)).encode()
    padded = limit[:-1] + b', "pad": "' + b"y" * 2000 + b'"}'
    parts = [frame(TEXT, padded[:600], fin=False), frame(CONTINUATION, padded[600:], fin=True)]
    done = text({"type": "response.completed"})
    ws.modes[MAIN_ACCOUNT] = scripted(*parts, done)
    port = tunnel()
    c = client(port)
    c.turn(HELLO)
    assert [raw for _, _, _, _, raw in c.frames] == parts + [done]
    assert c.connections == 1 and not events(state, "switch")
    c.close()


def test_what_is_not_json_and_binary_messages_pass(tunnel, ws):
    sent = [frame(TEXT, b"not json"), frame(BINARY, b"\x00\x01"), frame(TEXT, b"[1, 2]"),
            text({"type": "response.completed"})]
    ws.modes[MAIN_ACCOUNT] = scripted(*sent)
    port = tunnel()
    c = client(port)
    c.turn(HELLO)
    assert [raw for _, _, _, _, raw in c.frames] == sent
    c.close()


# --- the guards hold on an upgrade too -----------------------------------------------------------------------


def upgrade(port, lines):
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    head = "".join(f"{line}\r\n" for line in lines)
    # the key is the RFC 6455 sample nonce ("the sample nonce" in base64), not a secret
    s.sendall(("GET /fake/turn HTTP/1.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"  # gitleaks:allow
               f"Authorization: Bearer {MAIN_TOKEN}\r\n{head}\r\n").encode())
    reply = s.recv(65536)
    s.close()
    return int(reply.split(b" ", 2)[1])


@pytest.mark.parametrize("lines, status, reason", [
    (["Host: evil.example"], 421, "host"),
    (["Host: 127.0.0.1:{port}", "Origin: https://evil.example"], 403, "browser"),
    (["Host: 127.0.0.1:{port}", "Sec-Fetch-Site: cross-site"], 403, "browser"),
], ids=["host", "origin", "fetch-site"])
def test_the_guards_hold_on_an_upgrade(tunnel, ws, state, folder, lines, status, reason):
    port = tunnel()
    put_mark(tunnel.provider.proxy, folder, RESET, provider="fake")
    assert upgrade(port, [line.format(port=port) for line in lines]) == status
    assert ws.connections == [] and ws.http == []
    assert [x["reason"] for x in events(state, "refused")] == [reason]
