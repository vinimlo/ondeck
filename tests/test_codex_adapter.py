"""The Codex adapter on its own: turns, sessions, verdicts (HTTP and inside the WebSocket) and the queue folder's
login. The tokens are fake JWTs built at run time."""

from __future__ import annotations

import json
import os
import time
from email.message import Message

import pytest

import ondeck
from wsfake import RESET, codex_home, jwt, rate_limits

codex = ondeck.CodexAdapter()


def headers(pairs) -> Message:
    message = Message()
    for name, value in pairs:
        message[name] = value
    return message


def test_the_adapter_says_its_place():
    assert (codex.name, codex.prefix, codex.upstream, codex.swap) == \
        ("codex", "/codex", "https://chatgpt.com", "reconnect")
    assert set(codex.credential_headers) == {"authorization", "chatgpt-account-id", "x-api-key"}


@pytest.mark.parametrize("method, path, turn", [
    ("GET", "/backend-api/codex/responses", True), ("POST", "/backend-api/codex/responses", True),
    ("POST", "/backend-api/codex/responses?x=1", True), ("GET", "/backend-api/codex/models", False),
    ("POST", "/backend-api/codex/other", False), ("GET", "/backend-api/wham/usage", False),
])
def test_a_turn_is_the_responses_route(method, path, turn):
    assert codex.is_turn(method, path) is turn


def test_the_websocket_turn_swaps_by_reconnection_and_the_post_by_replay():
    upgrade = headers([("Upgrade", "websocket"), ("Connection", "Upgrade")])
    assert codex.swap_for("GET", upgrade) == "reconnect"
    assert codex.swap_for("POST", headers([("content-type", "application/json")])) == "replay"


def test_the_session_is_the_session_id_header():
    assert codex.session(headers([("session-id", "0e0e0e0e-1111-4222-8333-444444444444")])) == \
        "0e0e0e0e-1111-4222-8333-444444444444"


@pytest.mark.parametrize("pairs", [[], [("session-id", "")], [("session-id", "a"), ("session-id", "b")],
                                   [("session-id", "has space")], [("session-id", "x" * 200)]])
def test_no_session_without_one_readable_id(pairs):
    assert codex.session(headers(pairs)) is None


def test_no_model_family_in_this_release():
    assert codex.model_family(b'{"model":"gpt-x"}') is None


# --- verdicts over HTTP ----------------------------------------------------------------------------------------


def test_a_200_is_ok_with_the_week_s_use():
    assert codex.classify(200, headers([("x-codex-primary-used-percent", "13")])) == ondeck.ok(0.13)
    assert codex.classify(200, headers([])) == ondeck.ok(None)


def test_the_week_is_the_window_of_10080_minutes():
    pairs = [("x-codex-primary-used-percent", "40"), ("x-codex-primary-window-minutes", "300"),
             ("x-codex-secondary-used-percent", "22"), ("x-codex-secondary-window-minutes", "10080")]
    assert codex.classify(200, headers(pairs)).weekly_use == pytest.approx(0.22)


def test_a_429_with_the_plan_s_end_is_quota():
    body = json.dumps({"error": {"type": "usage_limit_reached", "resets_at": RESET}}).encode()
    verdict = codex.classify(429, headers([("x-codex-primary-used-percent", "100")]), body)
    assert verdict == ondeck.quota(RESET, 1.0)


def test_a_429_whose_headers_say_the_end_is_quota():
    assert codex.classify(429, headers([("x-codex-primary-used-percent", "100")]), b"").kind == ondeck.QUOTA


def test_another_429_is_passing():
    assert codex.classify(429, headers([("x-codex-primary-used-percent", "20")]), b'{"error":{"type":"x"}}') == \
        ondeck.passing()


# --- verdicts inside the WebSocket -----------------------------------------------------------------------------


def test_rate_limits_with_room_are_ok_with_the_week_s_use():
    assert codex.classify_message(rate_limits(13)) == ondeck.ok(0.13)


def test_rate_limits_at_the_limit_are_quota_with_the_window_s_reset():
    assert codex.classify_message(rate_limits(100, limit_reached=True)) == ondeck.quota(RESET, 1.0)


def test_not_allowed_is_quota():
    message = rate_limits(50)
    message["rate_limits"]["allowed"] = False
    assert codex.classify_message(message).kind == ondeck.QUOTA


def test_the_window_that_ended_gives_the_reset_and_the_week_gives_the_use():
    message = {"type": "codex.rate_limits", "rate_limits": {
        "allowed": False, "limit_reached": True,
        "primary": {"used_percent": 100, "window_minutes": 300, "reset_at": 3_000_000_000},
        "secondary": {"used_percent": 40, "window_minutes": 10080, "reset_at": RESET}}}
    assert codex.classify_message(message) == ondeck.quota(3_000_000_000, 0.4)


def test_the_limits_may_come_at_the_top_of_the_message():
    message = {"type": "codex.rate_limits", "allowed": True, "limit_reached": False,
               "primary": {"used_percent": 7, "window_minutes": 10080, "reset_at": RESET}, "secondary": None}
    assert codex.classify_message(message) == ondeck.ok(0.07)


def test_a_reset_after_seconds_is_a_reset_from_now():
    message = rate_limits(100, limit_reached=True)
    del message["rate_limits"]["primary"]["reset_at"]
    reset = codex.classify_message(message).reset
    assert abs(reset - (time.time() + 3600)) < 5


def test_an_error_of_status_429_is_quota():
    message = {"type": "error", "status": 429, "error": {"type": "usage_limit_reached", "resets_at": RESET}}
    assert codex.classify_message(message) == ondeck.quota(RESET, None)


def test_an_error_with_the_plan_s_end_in_its_code_is_quota():
    message = {"type": "error", "error": {"code": "usage_limit_reached", "resets_in_seconds": 60}}
    verdict = codex.classify_message(message)
    assert verdict.kind == ondeck.QUOTA and abs(verdict.reset - (time.time() + 60)) < 5


def test_an_error_of_status_429_without_the_plan_s_end_is_passing():
    # a passing rate limit inside the socket must not take the account out of the queue
    message = {"type": "error", "status": 429, "error": {"type": "rate_limit_exceeded", "message": "slow down"}}
    assert codex.classify_message(message).kind == ondeck.PASSING


@pytest.mark.parametrize("message", [
    {"type": "error", "status": 400, "error": {"type": "invalid_request_error"}},
    {"type": "error"},
    {"type": "response.completed"},
    {"no": "type"},
    {"type": "codex.rate_limits", "rate_limits": "?"},
])
def test_anything_else_is_passing(message):
    assert codex.classify_message(message).kind in (ondeck.PASSING, ondeck.OK)
    assert codex.classify_message(message).kind != ondeck.QUOTA


# --- the queue folder's login ----------------------------------------------------------------------------------


def test_the_credential_reads_auth_json(tmp_path):
    token = jwt({"exp": int(time.time()) + 3600})
    codex_home(tmp_path, token=token, account="acc-fake-b")
    credential = codex.credential(tmp_path)
    assert credential.headers() == {"authorization": f"Bearer {token}", "chatgpt-account-id": "acc-fake-b"}


def test_the_credential_reads_the_file_again_when_it_changes(tmp_path):
    first, second = jwt({"exp": int(time.time()) + 3600, "n": 1}), jwt({"exp": int(time.time()) + 3600, "n": 22})
    codex_home(tmp_path, token=first)
    credential = codex.credential(tmp_path)
    assert credential.headers()["authorization"] == f"Bearer {first}"
    codex_home(tmp_path, token=second)
    assert credential.headers()["authorization"] == f"Bearer {second}"


def test_an_expired_token_says_to_run_codex_once(tmp_path):
    codex_home(tmp_path, exp=int(time.time()) + 30)  # inside the 60 s margin
    with pytest.raises(ondeck.TokenExpired) as error:
        codex.credential(tmp_path).headers()
    assert "run `codex` once in this folder" in str(error.value)


@pytest.mark.parametrize("data", [None, "{", {}, {"tokens": {}}, {"tokens": {"access_token": ""}}])
def test_no_token(tmp_path, data):
    if data is not None:
        (tmp_path / "auth.json").write_text(data if isinstance(data, str) else json.dumps(data))
    with pytest.raises(ondeck.NoToken):
        codex.credential(tmp_path).headers()


def test_a_token_that_is_not_a_jwt_is_used_as_it_is(tmp_path):
    codex_home(tmp_path, token="fake-token-b")
    assert codex.credential(tmp_path).headers()["authorization"] == "Bearer fake-token-b"


def test_refresh_never_renews_it_only_reads_again(tmp_path, monkeypatch):
    first, second = jwt({"exp": int(time.time()) + 3600, "n": 1}), jwt({"exp": int(time.time()) + 3600, "n": 22})
    codex_home(tmp_path, token=first)
    credential = codex.credential(tmp_path)
    credential.headers()
    with pytest.raises(ondeck.NoToken):  # the same token as before: nothing new to try
        credential.refresh()
    codex_home(tmp_path, token=second)
    credential.refresh()
    assert credential.headers()["authorization"] == f"Bearer {second}"


def test_refresh_compares_with_the_token_that_was_refused_not_the_last_one_handed_out(tmp_path):
    # thread A gets T1 and a 401; Codex renews the file to T2 and thread B reads T2 meanwhile: A's refresh must try T2
    first, second = jwt({"exp": int(time.time()) + 3600, "n": 1}), jwt({"exp": int(time.time()) + 3600, "n": 22})
    codex_home(tmp_path, token=first)
    credential = codex.credential(tmp_path)
    _, seen_by_a = credential.headers_stamped()
    codex_home(tmp_path, token=second)
    assert credential.headers()["authorization"] == f"Bearer {second}"  # thread B
    credential.refresh(seen_by_a)  # T2 is new to A: no NoToken
    headers, seen_now = credential.headers_stamped()
    assert headers["authorization"] == f"Bearer {second}"
    with pytest.raises(ondeck.NoToken):  # T2 refused too, and the file still holds it
        credential.refresh(seen_now)


def test_a_folder_is_logged_in_with_an_access_token(tmp_path):
    assert not codex.logged_in(tmp_path)
    codex_home(tmp_path / "a")
    assert codex.logged_in(tmp_path / "a")
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": "x", "tokens": None}))
    assert not codex.logged_in(tmp_path / "b")


def test_logged_in_reads_the_file_again_only_when_it_changes(tmp_path, monkeypatch):
    adapter = ondeck.CodexAdapter()
    codex_home(tmp_path)
    reads = []
    real = ondeck._read_json
    monkeypatch.setattr(ondeck, "_read_json", lambda p: reads.append(p) or real(p))
    assert adapter.logged_in(tmp_path) and adapter.logged_in(tmp_path)
    assert len(reads) == 1
    (tmp_path / "auth.json").write_text("{}")
    os.utime(tmp_path / "auth.json", ns=(1, 1))
    assert not adapter.logged_in(tmp_path)
    assert len(reads) == 2


def test_the_launcher_points_codex_here_with_one_flag():
    assert codex.launcher(4130) == {"env": {}, "args": [
        "-c", 'openai_base_url="http://127.0.0.1:4130/codex/backend-api/codex"']}
