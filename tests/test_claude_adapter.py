"""The Claude adapter on its own: turns, sessions, models, verdicts and the queue folder's login."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from email.message import Message
from pathlib import Path

import pytest

import ondeck
from conftest import CLAIM, OTHER, QUOTA, RESET, SID, WEEKLY, ask, make_config, put_mark

claude = ondeck.ClaudeAdapter("claude")


def headers(**values) -> Message:
    message = Message()
    for name, value in values.items():
        message[name.replace("_", "-")] = value
    return message


def raw_headers(pairs) -> Message:
    message = Message()
    for name, value in pairs:
        message[name] = value
    return message


@pytest.mark.parametrize("method, path, turn", [
    ("POST", "/v1/messages", True), ("POST", "/v1/messages?beta=true", True),
    ("POST", "/v1/messages/count_tokens", True), ("GET", "/v1/messages", False), ("POST", "/v1/models", False),
    ("POST", "/api/oauth/usage", False),
])
def test_a_turn_is_a_post_to_messages(method, path, turn):
    assert claude.is_turn(method, path) is turn


def test_the_session_is_the_claude_code_header():
    assert claude.session(raw_headers([("X-Claude-Code-Session-Id", SID)])) == SID
    assert claude.session(raw_headers([("x-claude-code-session-id", f" {SID} ")])) == SID


@pytest.mark.parametrize("pairs", [[], [("X-Claude-Code-Session-Id", "x")],
                                   [("X-Claude-Code-Session-Id", OTHER.upper())],
                                   [("X-Claude-Code-Session-Id", SID), ("X-Claude-Code-Session-Id", SID)]])
def test_no_session_without_one_id(pairs):
    assert claude.session(raw_headers(pairs)) is None


def test_the_model_comes_from_the_start_of_the_body():
    assert claude.model_family(b'{"model":"claude-opus-5-5","messages":[]}') == "opus"
    assert claude.model_family(b' { "model" : "claude-haiku-5-5", "x": 1}') == "haiku"
    assert claude.model_family(b'{"model":"claude-3-5-sonnet"}') is None
    assert claude.model_family(b'{"x":1,"model":"claude-opus-5-5"}') is None


def test_a_200_is_ok_with_the_week_s_use():
    assert claude.classify(200, headers(**{WEEKLY: "0.41"})) == ondeck.ok(0.41)
    assert claude.classify(200, headers()) == ondeck.ok(None)


@pytest.mark.parametrize("values", [{}, {"retry-after": "3"}, {"anthropic-ratelimit-unified-status": "allowed"},
                                    {"anthropic-ratelimit-unified-status": "allowed_warning"}])
def test_a_429_without_the_limiter_saying_no_is_passing(values):
    assert claude.classify(429, headers(**values)).kind == ondeck.PASSING


def test_a_quota_429_says_its_reset_and_week():
    assert claude.classify(429, headers(**QUOTA, **{WEEKLY: "1.0"})) == ondeck.quota(RESET, 1.0)
    assert claude.classify(429, headers(**{"anthropic-ratelimit-unified-status": "rejected",
                                           "anthropic-ratelimit-unified-reset": "soon"})) == ondeck.quota(None)


@pytest.mark.parametrize("claim", sorted(ondeck.CLAUDE_MODEL_CLAIMS))
def test_a_model_claim_is_a_model_s_limit(claim):
    verdict = claude.classify(429, headers(**QUOTA, **{CLAIM: claim}))
    assert (verdict.kind, verdict.reset, verdict.family) == (ondeck.MODEL_QUOTA, RESET, None)


def test_a_folder_is_logged_in_when_claude_code_left_its_account(tmp_path):
    assert not claude.logged_in(tmp_path)
    (tmp_path / ".claude.json").write_text("{}")
    assert not claude.logged_in(tmp_path)
    (tmp_path / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "a@example.com"}}))
    assert claude.logged_in(tmp_path)


def test_the_launcher_points_claude_code_here():
    assert claude.launcher(4130)["env"] == {"ANTHROPIC_BASE_URL": "http://127.0.0.1:4130",
                                            "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL": "1"}


def test_the_adapter_says_its_place():
    assert (claude.name, claude.prefix, claude.upstream, claude.swap) == \
        ("claude", "", "https://api.anthropic.com", "replay")


# --- the queue folder's login -----------------------------------------------------------------------------------


def test_the_keychain_entry_comes_from_the_folder():
    folder = Path("/opt/agents/.claude-b")
    assert ondeck.keychain_service(folder) == \
        "Claude Code-credentials-" + hashlib.sha256(str(folder).encode()).hexdigest()[:8]


def test_the_token_comes_from_the_stored_json():
    raw = json.dumps({"claudeAiOauth": {"accessToken": "t1", "expiresAt": 5_000_000_000_000}})
    assert ondeck.read_claude_token(raw, now=1_000) == "t1"


def test_an_expired_token_asks_for_a_refresh():
    raw = json.dumps({"claudeAiOauth": {"accessToken": "t1", "expiresAt": 1_000_000}})
    with pytest.raises(ondeck.TokenExpired):
        ondeck.read_claude_token(raw, now=2_000)
    raw = json.dumps({"claudeAiOauth": {"accessToken": "t1", "expiresAt": 2_030_000}})
    with pytest.raises(ondeck.TokenExpired):  # within the 60 s margin
        ondeck.read_claude_token(raw, now=2_000)


@pytest.mark.parametrize("raw", ["{}", "[]", "x", '{"claudeAiOauth": {"accessToken": ""}}'])
def test_no_token(raw):
    with pytest.raises(ondeck.NoToken):
        ondeck.read_claude_token(raw, now=1)


def store(folder: Path, token: str, expires: int) -> None:
    (folder / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": token,
                                                                            "expiresAt": expires}}))


def test_off_macos_it_reads_the_folder_s_file(tmp_path):
    store(tmp_path, "from-the-file", 5_000_000_000_000)
    credential = ondeck.ClaudeCredential(tmp_path, "claude", platform="linux")
    assert credential.headers() == {"authorization": "Bearer from-the-file"}


def test_off_macos_with_no_file_there_is_no_token(tmp_path):
    with pytest.raises(ondeck.NoToken):
        ondeck.ClaudeCredential(tmp_path, "claude", platform="linux").token()


def test_an_expired_token_is_refreshed_by_claude_code_in_the_folder(tmp_path, monkeypatch):
    store(tmp_path, "old", 1_000)
    runs = []

    def fake_run(args, **kwargs):
        runs.append((args, kwargs))
        store(tmp_path, "new", 5_000_000_000_000)

    monkeypatch.setattr(ondeck, "_run", fake_run)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:4130")
    monkeypatch.setenv("_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL", "1")
    credential = ondeck.ClaudeCredential(tmp_path, "/opt/bin/claude", platform="linux")
    assert credential.token() == "new"
    (args, kwargs), = runs
    assert args == ["/opt/bin/claude", "-p", "ok", "--model", "haiku", "--no-session-persistence"]
    assert kwargs["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path)
    assert "ANTHROPIC_BASE_URL" not in kwargs["env"]
    assert "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL" not in kwargs["env"]
    assert kwargs["cwd"] == str(tmp_path)


def test_a_read_is_trusted_for_a_minute(tmp_path):
    store(tmp_path, "first", 5_000_000_000_000)
    credential = ondeck.ClaudeCredential(tmp_path, "claude", platform="linux")
    assert credential.token() == "first"
    store(tmp_path, "second", 5_000_000_000_000)
    assert credential.token() == "first"
    credential.read = ("first", time.time() - 61)
    assert credential.token() == "second"


def test_on_macos_it_reads_the_keychain(tmp_path, monkeypatch):
    store(tmp_path, "from-the-file", 5_000_000_000_000)
    calls = []

    class Done:
        returncode = 0
        stdout = json.dumps({"claudeAiOauth": {"accessToken": "from-the-keychain", "expiresAt": 5_000_000_000_000}})

    def fake_run(args, **kwargs):
        calls.append(args)
        return Done()

    monkeypatch.setattr(ondeck, "_run", fake_run)
    credential = ondeck.ClaudeCredential(tmp_path, "claude", platform="darwin")
    assert credential.token() == "from-the-keychain"
    assert calls[0][:4] == ["/usr/bin/security", "find-generic-password", "-s", ondeck.keychain_service(tmp_path)]


def test_on_macos_with_no_entry_there_is_no_token(tmp_path, monkeypatch):
    class Missing:
        returncode = 44
        stdout = ""

    monkeypatch.setattr(ondeck, "_run", lambda *a, **k: Missing())
    with pytest.raises(ondeck.NoToken):
        ondeck.ClaudeCredential(tmp_path, "claude", platform="darwin").token()


def test_a_401_refreshes_once_for_all_threads(tmp_path, monkeypatch):
    credential = ondeck.ClaudeCredential(tmp_path, "claude", platform="linux")
    credential.read = ("old", time.time())
    refreshes = []
    monkeypatch.setattr(credential, "_refresh", lambda: refreshes.append(1))
    credential.lock.acquire()  # both threads see the old read before either refreshes
    seen = credential.generation
    threads = [threading.Thread(target=credential.refresh, args=(seen,)) for _ in range(2)]
    for thread in threads:
        thread.start()
    time.sleep(0.3)
    credential.lock.release()
    for thread in threads:
        thread.join(5)
    assert refreshes == [1]


def test_a_refresh_that_starts_while_another_runs_does_not_rotate_again(tmp_path, monkeypatch):
    """B got the same 401 as A and asks for a refresh while A's is still running: one rotation, not two."""
    store(tmp_path, "old", 5_000_000_000_000)
    credential = ondeck.ClaudeCredential(tmp_path, "claude", platform="linux")
    seen = credential.generation
    credential.headers()
    inside, release, refreshes = threading.Event(), threading.Event(), []

    def slow_refresh():
        refreshes.append(1)
        inside.set()
        release.wait(5)
        store(tmp_path, "new", 5_000_000_000_000)

    monkeypatch.setattr(credential, "_refresh", slow_refresh)
    a = threading.Thread(target=credential.refresh, args=(seen,))
    a.start()
    assert inside.wait(5)  # A is inside _refresh now
    b = threading.Thread(target=credential.refresh, args=(seen,))
    b.start()
    time.sleep(0.2)
    release.set()
    a.join(5)
    b.join(5)
    assert refreshes == [1]
    assert credential.headers() == {"authorization": "Bearer new"}
    credential.refresh(credential.generation)  # a 401 on the new token refreshes again
    assert refreshes == [1, 1]


def test_logged_in_reads_the_file_again_only_when_it_changes(tmp_path, monkeypatch):
    adapter = ondeck.ClaudeAdapter("claude")
    path = tmp_path / ".claude.json"
    path.write_text(json.dumps({"oauthAccount": {}}))
    reads = []
    real = ondeck._read_json
    monkeypatch.setattr(ondeck, "_read_json", lambda p: reads.append(p) or real(p))
    assert adapter.logged_in(tmp_path) and adapter.logged_in(tmp_path)
    assert len(reads) == 1
    path.write_text("{}")
    os.utime(path, ns=(1, 1))
    assert not adapter.logged_in(tmp_path)
    assert len(reads) == 2


def test_the_generation_handed_back_is_the_one_of_the_token_read(tmp_path, monkeypatch):
    """Reading an expired token refreshes it inside the read. The generation that comes with the headers must be
    the one after that refresh, so a genuine 401 on the fresh token refreshes again instead of only reading again."""
    folder = tmp_path / ".claude-b"
    folder.mkdir()
    store(folder, "old", 1_000)
    credential = ondeck.ClaudeCredential(folder, "claude", platform="linux")
    refreshes = []

    def fake_refresh():
        refreshes.append(1)
        store(folder, f"new-{len(refreshes)}", 5_000_000_000_000)

    monkeypatch.setattr(credential, "_refresh", fake_refresh)
    config = make_config(tmp_path / "state", [ondeck.Seat(folder)])
    proxy = ondeck.Proxy(config, credential_of={folder: credential}.get)
    headers, seen = proxy.providers["claude"].headers(ondeck.Seat(folder))
    assert headers == {"authorization": "Bearer new-1"} and refreshes == [1]
    assert seen == (credential.generation, "new-1")  # the stamp: the generation and the token, read together
    credential.refresh(seen)  # the 401 on the fresh token
    assert refreshes == [1, 1]


def test_a_401_on_a_token_claude_code_already_renewed_only_reads_again(tmp_path, monkeypatch):
    """Claude Code renewed the folder's login by itself after ondeck read it: the stored token is no longer the one
    refused, so reading it again is enough, and a refresh would rotate the new login for nothing."""
    store(tmp_path, "t1", 5_000_000_000_000)
    credential = ondeck.ClaudeCredential(tmp_path, "claude", platform="linux")
    refreshes = []
    monkeypatch.setattr(credential, "_refresh", lambda: refreshes.append(1))
    headers, seen = credential.headers_stamped()
    assert headers == {"authorization": "Bearer t1"} and seen == (credential.generation, "t1")
    store(tmp_path, "t2", 5_000_000_000_000)
    credential.refresh(seen)
    assert refreshes == []
    assert credential.headers() == {"authorization": "Bearer t2"}


def test_a_401_on_the_token_still_stored_refreshes(tmp_path, monkeypatch):
    store(tmp_path, "t1", 5_000_000_000_000)
    credential = ondeck.ClaudeCredential(tmp_path, "claude", platform="linux")
    refreshes = []

    def fake_refresh():
        refreshes.append(1)
        store(tmp_path, "t2", 5_000_000_000_000)

    monkeypatch.setattr(credential, "_refresh", fake_refresh)
    _, seen = credential.headers_stamped()
    credential.refresh(seen)
    assert refreshes == [1]
    assert credential.headers() == {"authorization": "Bearer t2"}


def test_the_proxy_takes_a_login_renewed_outside_after_a_401(upstream, start, b, monkeypatch):
    store(b, "t1", 5_000_000_000_000)
    credential = ondeck.ClaudeCredential(b, "claude", platform="linux")
    refreshes = []
    monkeypatch.setattr(credential, "_refresh", lambda: refreshes.append(1))
    upstream.answers["t1"] = (401, {}, b"expired")
    port = start(credentials={b: credential})
    assert credential.token() == "t1"  # read, and trusted for a minute
    store(b, "t2", 5_000_000_000_000)  # Claude Code renews it meanwhile
    put_mark(start.proxy, b, RESET)
    assert ask(port)[::2] == (200, b"ok")
    assert upstream.tokens() == ["t1", "t2"] and refreshes == []
