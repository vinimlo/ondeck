"""Shared fixtures. No test touches the network outside loopback, the real HOME, the Keychain or a real
credential file: HOME points into tmp_path, and every subprocess ondeck would start fails the test."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ondeck  # noqa: E402

REAL_HOME = Path(os.path.expanduser("~")).resolve()


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    for var in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "ANTHROPIC_BASE_URL", "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL",
                "XDG_CONFIG_HOME", "ZDOTDIR"):
        monkeypatch.delenv(var, raising=False)

    def no_subprocess(*args, **kwargs):
        raise AssertionError("a test must never start a real subprocess from ondeck")

    monkeypatch.setattr(ondeck, "_run", no_subprocess)
    monkeypatch.setattr(ondeck, "_popen", no_subprocess)
    assert Path.home() == home and Path.home().resolve() != REAL_HOME
    return home


def only_ours(path) -> bool:
    """Whether a file is 0600. Windows has no such mode (`st_mode` there only says read-only or not): the person's
    profile folder is what keeps others out, and there is nothing to check."""
    return os.name == "nt" or path.stat().st_mode & 0o777 == 0o600


# --- a stand-in for the provider's API ----------------------------------------------------------------------

import http.client  # noqa: E402
import json  # noqa: E402
import threading  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

RESET = 4_000_000_000
QUOTA = {"anthropic-ratelimit-unified-status": "rejected", "anthropic-ratelimit-unified-reset": str(RESET)}
WEEKLY = "anthropic-ratelimit-unified-7d-utilization"
CLAIM = "anthropic-ratelimit-unified-representative-claim"
RESET_HEADER = "anthropic-ratelimit-unified-reset"
SID = "11111111-2222-4333-8444-555555555555"
OTHER = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


class FakeUpstream:
    """What stands where the provider's API stands, on loopback: answers by token and records every request.
    `answers[token]` is (status, headers, body), or ("stream", ...) for a stream held until `release` is set."""

    def __init__(self):
        self.requests = []
        self.answers = {}
        self.release = threading.Event()
        upstream = self

        class Serve(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def serve(self):
                size = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(size)
                auth = self.headers.get("authorization") or ""
                token = auth[len("Bearer "):] if auth.startswith("Bearer ") else auth
                upstream.requests.append({"method": self.command, "path": self.path, "token": token, "body": body,
                                          "headers": dict(self.headers.items()),
                                          "raw_headers": list(self.headers.items())})
                status, headers, answer = upstream.answers.get(token, (200, {}, b"ok"))
                if status == "stream":
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.send_header("transfer-encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(b"7\r\nfirst..\r\n")
                    self.wfile.flush()
                    upstream.release.wait(5)
                    self.wfile.write(b"7\r\nsecond.\r\n0\r\n\r\n")
                    return
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("content-length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            do_GET = do_POST = do_PUT = do_DELETE = serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Serve)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tokens(self):
        return [r["token"] for r in self.requests]


class FakeCredential:
    """A queue folder's login, injected: never the Keychain nor a file."""

    def __init__(self, tokens=("reserve-1",), error=None):
        self.tokens = list(tokens)
        self.error = error
        self.refreshed = 0

    def headers(self):
        if self.error:
            raise self.error
        return {"authorization": f"Bearer {self.tokens[0]}"}

    def refresh(self, seen=None):
        self.refreshed += 1
        self.tokens.pop(0)


def logged_in(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "someone@example.com"}}))
    return folder


@pytest.fixture
def upstream():
    u = FakeUpstream()
    yield u
    u.release.set()
    u.server.shutdown()
    u.server.server_close()


@pytest.fixture
def b(isolated):
    """One queue folder, logged in."""
    return logged_in(isolated / ".claude-b")


@pytest.fixture
def state(tmp_path):
    return tmp_path / "state"


def make_config(state, queue, url=None, origins=None, unknown_origin="all", providers=None, extensions=(),
                no_main=()):
    providers = providers or {"claude": ondeck.ProviderConfig(list(queue), "claude-is-never-run", url)}
    return ondeck.Config(path=state / "config.json", port=0, providers=providers, origin_header="x-ondeck-origin",
                         origins=dict(origins or {}), unknown_origin=unknown_origin, state_dir=state,
                         extensions=list(extensions), dropped=[], no_main=frozenset(no_main))


@pytest.fixture
def start(upstream, state, b):
    """Starts a proxy against the fake upstream; by default the queue is [b] with the token `reserve-1`."""
    servers = []

    def go(credential=None, queue=None, credentials=None, clock=None, url=None, origins=None, unknown_origin="all",
           adapters=None, providers=None, extensions=None, no_main=()):
        seats = queue if queue is not None else [ondeck.Seat(b)]
        table = credentials or {b: credential or FakeCredential()}
        config = make_config(state, seats, url or upstream.url, origins, unknown_origin, providers, no_main=no_main)
        server = ondeck.create_server(config, adapters=adapters, credential_of=table.get, clock=clock, port=0,
                                      extensions=extensions)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        servers.append(server)
        go.proxy = server.proxy
        go.claude = server.proxy.providers.get("claude")
        return server.server_port

    yield go
    for server in servers:
        server.shutdown()
        server.server_close()


def ask(port, path="/v1/messages?beta=true", body=b'{"a":1}', token="main", headers=None, conn=None,
        method="POST"):
    c = conn or http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path, body=body, headers={"authorization": f"Bearer {token}", **(headers or {})})
    r = c.getresponse()
    return r.status, dict(r.getheaders()), r.read()


def status_of(port):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", "/_ondeck")
    return json.loads(c.getresponse().read())


def diary(state):
    path = state / "diary.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def events(state, name):
    return [x for x in diary(state) if x["event"] == name]


def put_mark(proxy, folder, until, provider="claude"):
    """The main account's mark as a former run left it, with no `switch` line."""
    proxy.providers[provider].mark_ = (int(until), folder)


def mark_of(proxy, provider="claude"):
    return proxy.providers[provider].mark()


# --- installing: a fake runner of system commands, and a host over the temporary HOME ----------------------------


def probe(claude="none", codex="none", ours=False):
    """What the person's interactive shell answers when ondeck asks what `claude` and `codex` are."""
    mine = "1" if ours else "0"
    return (0, f"some greeting from an rc file\nondeck-probe claude {claude} {mine}\n"
               f"ondeck-probe codex {codex} {mine}\n")


PROBES = {("zsh", "-ic"): probe(), ("bash", "-ic"): probe()}


class FakeRunner:
    """Stands where launchctl, systemctl, reg and the agents' `--version` stand: it only writes the line down.
    `answers` maps the start of a line (the command's own name, then arguments) to (exit code, output)."""

    def __init__(self, answers=None):
        self.lines = []
        self.sessions = []  # the lines run in a session of their own
        self.answers = dict(answers or {})

    def __call__(self, argv, timeout=10.0, detach=False, new_session=False):
        argv = [str(a) for a in argv]
        self.lines.append((["detach"] if detach else []) + argv)
        if new_session:
            self.sessions.append(argv)
        named = [Path(argv[0]).name] + argv[1:]
        for start, answer in self.answers.items():
            if tuple(named[:len(start)]) == tuple(start):
                return answer
        return (0, "")


@pytest.fixture
def make_host(isolated):
    """A Host over the temporary HOME, with a fake runner and an environment the test gives (no PATH by default)."""
    def go(system="linux", env=None, tty=False, answers=None, ask=None):
        runner = FakeRunner(answers)
        host = ondeck.Host(home=isolated, env=dict(env or {}), system=system, run=runner, tty=tty, ask=ask,
                           uid=1000)
        host.runner = runner
        return host
    return go


class Running:
    """A stand-in for a running ondeck on loopback: answers /_ondeck with a version and a pid."""

    def __init__(self, version=ondeck.__version__, pid=4242, body=None):
        answer = body if body is not None else json.dumps({"version": version, "pid": pid}).encode()

        class Serve(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("content-length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Serve)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.port = self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def running():
    servers = []

    def go(**kwargs):
        servers.append(Running(**kwargs))
        return servers[-1]
    yield go
    for s in servers:
        s.close()
