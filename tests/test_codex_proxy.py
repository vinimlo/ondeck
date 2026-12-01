"""The Codex adapter in the proxy, against the fake WebSocket upstream: the turn's tunnel, the swap by reconnection,
the ceiling, the pin, the HTTP turn swapped by replay and the status."""

from __future__ import annotations

import http.client
import json
import threading

import pytest

import ondeck
from conftest import RESET, events, status_of
from wsfake import (
    B_ACCOUNT,
    B_TOKEN,
    C_ACCOUNT,
    C_TOKEN,
    MAIN_ACCOUNT,
    MAIN_TOKEN,
    FakeCodexCredential,
    FakeWSClient,
    FakeWSUpstream,
    answer,
    codex_home,
    error_mode,
    limit_mode,
    ok_mode,
    rate_limits,
)

SID = "0e0e0e0e-1111-4222-8333-444444444444"
OTHER_SID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
HELLO = {"type": "response.create", "model": "some-model", "input": [{"role": "user", "content": "hello"}]}
PLAN_END = json.dumps({"error": {"type": "usage_limit_reached", "message": "The usage limit has been reached",
                                 "resets_at": RESET}}).encode()


@pytest.fixture
def ws():
    upstream = FakeWSUpstream()
    yield upstream
    upstream.stop()


@pytest.fixture
def cb(isolated):
    return codex_home(isolated / ".codex-b", account=B_ACCOUNT)


@pytest.fixture
def cc(isolated):
    return codex_home(isolated / ".codex-c", account=C_ACCOUNT)


@pytest.fixture
def codex(start, ws, cb):
    """A proxy with the Codex adapter in front of the fake upstream; the queue is [cb] by default."""
    def go(queue=None, credentials=None, also_claude=False):
        seats = queue if queue is not None else [ondeck.Seat(cb)]
        providers = {"codex": ondeck.ProviderConfig(seats, "unused", ws.url)}
        if also_claude:
            providers["claude"] = ondeck.ProviderConfig([], "unused", ws.url)
        port = start(providers=providers, credentials=credentials or {cb: FakeCodexCredential()})
        go.provider = start.proxy.providers["codex"]
        return port
    return go


def client(port, **kwargs):
    return FakeWSClient(port, **kwargs)


def test_the_turn_tunnels_to_the_backend_route(codex, ws, state):
    port = codex()
    c = client(port)
    assert c.turn(HELLO) == [rate_limits(13)] + answer()
    conn, = ws.connections
    assert conn.path == "/backend-api/codex/responses" and conn.account == MAIN_ACCOUNT
    assert "sec-websocket-extensions" not in conn.names()
    weekly = events(state, "pinned")[0]["weekly"]
    assert weekly == pytest.approx(0.13)
    c.close()


def test_limit_reached_moves_the_session_to_the_next_account(codex, ws, state, cb):
    ws.modes[MAIN_ACCOUNT] = limit_mode
    port = codex()
    c = client(port)
    assert c.turn(HELLO) == [rate_limits(13)] + answer()
    assert [x.account for x in ws.connections] == [MAIN_ACCOUNT, B_ACCOUNT]
    assert ws.connections[1].header("authorization") == f"Bearer {B_TOKEN}"
    assert ws.connections[0].messages == ws.connections[1].messages == [HELLO]
    switch, = events(state, "switch")
    assert (switch["provider"], switch["account"], switch["swap"]) == ("codex", "codex-b", "reconnect")
    assert codex.provider.mark() == (RESET, cb)
    pins = json.loads((state / "pins.json").read_text())
    assert pins == {f"codex:{SID}": {"account": str(cb), "seen": pins[f"codex:{SID}"]["seen"]}}
    c.close()


def test_an_error_429_moves_the_session_too(codex, ws, state, cb):
    ws.modes[MAIN_ACCOUNT] = error_mode
    port = codex()
    c = client(port)
    assert c.turn(HELLO) == [rate_limits(13)] + answer()
    assert not any(m.get("type") == "error" for m in c.messages)
    assert [x.account for x in ws.connections] == [MAIN_ACCOUNT, B_ACCOUNT]
    assert events(state, "switch")[0]["swap"] == "reconnect"
    c.close()


def test_with_the_whole_queue_out_the_limit_reaches_the_client(codex, ws, state):
    ws.modes[MAIN_ACCOUNT] = limit_mode
    ws.modes[B_ACCOUNT] = error_mode
    port = codex()
    c = client(port)
    seen = c.turn(HELLO)
    assert seen[-1]["type"] == "error" and seen[-1]["status"] == 429
    assert not events(state, "pinned")
    c.close()


def test_the_ceiling_reads_the_week_s_used_percent(codex, ws, state, cb, cc):
    ws.modes[MAIN_ACCOUNT] = limit_mode
    ws.modes[B_ACCOUNT] = ok_mode(60)
    port = codex(queue=[ondeck.Seat(cb, 50), ondeck.Seat(cc)],
                 credentials={cb: FakeCodexCredential(), cc: FakeCodexCredential(C_TOKEN, C_ACCOUNT)})
    c = client(port)
    c.turn(HELLO)
    ceiling, = events(state, "ceiling")
    assert (ceiling["account"], ceiling["weekly"]) == ("codex-b", pytest.approx(0.6))
    c.close()
    other = client(port, session=OTHER_SID)
    other.turn(HELLO)
    assert ws.connections[-1].account == C_ACCOUNT  # b is out from the next request on
    other.close()


def test_a_pinned_session_reconnects_to_its_account_after_the_main_comes_back(codex, ws, state, cb):
    ws.modes[MAIN_ACCOUNT] = limit_mode
    port = codex()
    c = client(port)
    c.turn(HELLO)
    c.close()
    ws.modes.pop(MAIN_ACCOUNT)
    codex.provider.mark_ = None  # the main account came back
    again = client(port)
    again.turn(HELLO)
    other = client(port, session=OTHER_SID)
    other.turn(HELLO)
    assert [x.account for x in ws.connections] == [MAIN_ACCOUNT, B_ACCOUNT, B_ACCOUNT, MAIN_ACCOUNT]
    again.close()
    other.close()


def test_a_handshake_refused_with_the_plan_s_end_goes_again_on_the_next_account(codex, ws, state, cb):
    ws.handshakes[MAIN_ACCOUNT] = (429, {"content-type": "application/json"}, PLAN_END)
    port = codex()
    c = client(port)
    assert c.turn(HELLO) == [rate_limits(13)] + answer()
    assert c.connections == 1 and c.statuses == [101]
    assert [x.account for x in ws.connections] == [MAIN_ACCOUNT, B_ACCOUNT]
    assert "swap" not in events(state, "switch")[0]
    c.close()


def post(port, path="/codex/backend-api/codex/responses", body=b'{"model":"x","input":[]}', token=MAIN_TOKEN,
         account=MAIN_ACCOUNT, method="POST"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=body if method == "POST" else None,
                 headers={"authorization": f"Bearer {token}", "chatgpt-account-id": account,
                          "session-id": SID, "content-type": "application/json"})
    response = conn.getresponse()
    return response.status, response.read()


def test_the_http_turn_swaps_by_replay(codex, ws, state, cb):
    def by_token(method, path, headers, body):
        auth = dict((k.lower(), v) for k, v in headers).get("authorization")
        if auth == f"Bearer {MAIN_TOKEN}":
            return 429, {"content-type": "application/json"}, PLAN_END
        return 200, {"content-type": "text/event-stream", "x-codex-primary-used-percent": "5"}, b"data: ok\n\n"
    ws.http_answer = (0, {}, by_token)
    port = codex()
    body = b'{"model":"x","input":[{"role":"user","content":"hello"}]}'
    assert post(port, body=body) == (200, b"data: ok\n\n")
    assert [(m, p, b) for m, p, _, b in ws.http] == [("POST", "/backend-api/codex/responses", body)] * 2
    accounts = [dict((k.lower(), v) for k, v in h)["chatgpt-account-id"] for _, _, h, _ in ws.http]
    assert accounts == [MAIN_ACCOUNT, B_ACCOUNT]
    switch, = events(state, "switch")
    assert switch["account"] == "codex-b" and "swap" not in switch
    assert codex.provider.mark() == (RESET, cb)


def test_what_is_not_a_turn_passes_with_the_session_s_own_login(codex, ws, cb):
    port = codex()
    codex.provider.mark_ = (RESET, cb)
    assert post(port, path="/codex/backend-api/codex/models?client_version=1", method="GET")[0] == 200
    (method, path, headers, _), = ws.http
    assert (method, path) == ("GET", "/backend-api/codex/models?client_version=1")
    assert dict((k.lower(), v) for k, v in headers)["authorization"] == f"Bearer {MAIN_TOKEN}"


def test_the_status_shows_codex_as_it_shows_claude(codex, ws, cb):
    ws.modes[MAIN_ACCOUNT] = limit_mode
    port = codex(also_claude=True)
    c = client(port)
    c.turn(HELLO)
    providers = status_of(port)["providers"]
    assert set(providers) == {"claude", "codex"}
    assert providers["codex"]["answering"] == "codex-b" and providers["codex"]["main_out_until"] == RESET
    assert providers["codex"]["sessions"] == {"codex-b": 1}
    assert providers["claude"]["answering"] == "main"
    c.close()


def test_a_queue_folder_with_no_login_is_skipped(codex, ws, state, isolated, cb):
    empty = isolated / ".codex-empty"
    empty.mkdir()
    ws.modes[MAIN_ACCOUNT] = limit_mode
    port = codex(queue=[ondeck.Seat(empty), ondeck.Seat(cb)],
                 credentials={cb: FakeCodexCredential(), empty: FakeCodexCredential("never", "never")})
    c = client(port)
    c.turn(HELLO)
    assert [x.account for x in ws.connections] == [MAIN_ACCOUNT, B_ACCOUNT]
    c.close()


def test_the_real_credential_is_read_from_the_queue_folder(start, ws, isolated, state):
    """No injected credential: the adapter reads the folder's auth.json, and its token goes up."""
    folder = codex_home(isolated / ".codex-b", token="fake-token-file", account="acc-fake-file")
    ws.modes[MAIN_ACCOUNT] = limit_mode
    config_providers = {"codex": ondeck.ProviderConfig([ondeck.Seat(folder)], "unused", ws.url)}
    config = ondeck.Config(path=state / "config.json", port=0, providers=config_providers,
                           origin_header="x-ondeck-origin", origins={}, unknown_origin="all", state_dir=state,
                           extensions=[], dropped=[])
    server = ondeck.create_server(config, port=0)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        c = client(server.server_port)
        c.turn(HELLO)
        assert ws.connections[1].header("authorization") == "Bearer fake-token-file"
        assert ws.connections[1].account == "acc-fake-file"
        c.close()
    finally:
        server.shutdown()
        server.server_close()
    assert "fake-token-file" not in "".join(p.read_text() for p in state.iterdir() if p.is_file())
