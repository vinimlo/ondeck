#!/usr/bin/env python3
"""End-to-end check: the real `ondeck run`, in its own process, against a fake upstream on loopback, with a fake
queue folder. The main account's quota runs out on the first turn, and the same request goes out on the reserve.

    python3 tools/e2e.py

Everything lives in a temporary folder (HOME included) and is removed at the end. No real login, token or network
is touched. It needs a host where Claude Code keeps the login in `<folder>/.credentials.json` (Linux or Windows): on
macOS ondeck reads the Keychain, and this check does not touch the Keychain.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAIN, RESERVE = "fake-token-main", "fake-token-b"
SESSION = "0e0e0e0e-1111-4222-8333-444444444444"
RESET = 4_000_000_000


class Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list = []

    def log_message(self, *_):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        token = (self.headers.get("authorization") or "")[len("Bearer "):]
        Upstream.seen.append((self.path, token, body))
        if token == MAIN:
            self.send_response(429)
            self.send_header("anthropic-ratelimit-unified-status", "rejected")
            self.send_header("anthropic-ratelimit-unified-reset", str(RESET))
            answer = b'{"type":"error","error":{"type":"rate_limit_error"}}'
        else:
            self.send_response(200)
            self.send_header("anthropic-ratelimit-unified-7d-utilization", "0.25")
            answer = b'{"type":"message","from":"the reserve"}'
        self.send_header("content-length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def check(condition: bool, what: str) -> None:
    print(("ok    " if condition else "FAIL  ") + what)
    if not condition:
        raise SystemExit(1)


def main() -> int:
    if sys.platform == "darwin":
        print("e2e: skipped on macOS (ondeck reads queue logins from the Keychain there)")
        return 0
    base = Path(tempfile.mkdtemp(prefix="ondeck-e2e-"))
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    process = None
    try:
        home = base / "home"
        folder = home / ".claude-b"
        folder.mkdir(parents=True)
        (folder / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "b@example.com"}}))
        (folder / ".credentials.json").write_text(json.dumps(
            {"claudeAiOauth": {"accessToken": RESERVE, "expiresAt": 9_000_000_000_000}}))
        state = base / "state"
        port = free_port()
        config = base / "config.json"
        config.write_text(json.dumps({"port": port, "state_dir": str(state),
                                      "claude": {"queue": [{"dir": "~/.claude-b"}],
                                                 "upstream": f"http://127.0.0.1:{upstream.server_port}"}}))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "CLAUDE_"))}
        env.update(HOME=str(home), USERPROFILE=str(home))
        process = subprocess.Popen([sys.executable, str(ROOT / "ondeck.py"), "run", "--config", str(config)],
                                   env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/_ondeck", timeout=1):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            check(False, "ondeck run answers /_ondeck")
        check(True, "ondeck run answers /_ondeck")
        body = b'{"model":"claude-opus-5-5","messages":[{"role":"user","content":"hello"}]}'
        request = urllib.request.Request(f"http://127.0.0.1:{port}/v1/messages?beta=true", data=body, method="POST",
                                         headers={"authorization": f"Bearer {MAIN}", "content-type": "application/json",
                                                  "x-claude-code-session-id": SESSION})
        with urllib.request.urlopen(request, timeout=10) as answer:
            status, text = answer.status, answer.read()
        check(status == 200 and b"the reserve" in text, f"the client got a 200 from the reserve ({status})")
        check([t for _, t, _ in Upstream.seen] == [MAIN, RESERVE], "the upstream saw the main, then the reserve")
        check(all(b == body for _, _, b in Upstream.seen), "the body went byte for byte, both times")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/_ondeck", timeout=5) as answer:
            claude = json.loads(answer.read())["providers"]["claude"]
        check(claude["answering"] == "claude-b" and claude["main_out_until"] == RESET, "the status says claude-b")
        out = subprocess.run([sys.executable, str(ROOT / "ondeck.py"), "status", "--config", str(config)], env=env,
                             capture_output=True, text=True, timeout=30)
        check(out.returncode == 0 and '"answering": "claude-b"' in out.stdout, "ondeck status reads it")
        lines = [json.loads(x) for x in (state / "diary.jsonl").read_text().splitlines()]
        print("diary: " + ", ".join(f"{x['event']}({x.get('account', '')})" for x in lines))
        check([x["event"] for x in lines] == ["started", "switch", "pinned"], "the diary shows the switch")
        check(SESSION not in (state / "diary.jsonl").read_text(), "the diary names the session by a hash only")
        pins = json.loads((state / "pins.json").read_text())
        check(list(pins) == [f"claude:{SESSION}"] and pins[f"claude:{SESSION}"]["account"] == str(folder),
              "pins.json pins the session to the reserve")
        for name in ("diary.jsonl", "state.json", "pins.json"):
            text = (state / name).read_text()
            check("fake-token" not in text, f"{name} holds no token")
            check((state / name).stat().st_mode & 0o777 == 0o600 or os.name == "nt", f"{name} is 0600")
        print("e2e: ok")
        return 0
    except BaseException:
        if process is not None:
            process.terminate()
            output = process.communicate(timeout=10)[0].decode(errors="replace")
            print("ondeck said:\n" + (output or "(nothing)"))
        raise
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
        upstream.shutdown()
        upstream.server_close()
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
