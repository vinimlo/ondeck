#!/usr/bin/env python3
"""ondeck: your next account is on deck.

A small local proxy for coding agents. Everything passes untouched while the main account has quota; when it runs
out, the same request goes out again on the next account of that provider's queue, and the open session goes on
without reopening and without seeing the error.

    ondeck run [--config PATH]

Three rules hold everything up:

- The body never changes, not one byte. The prefix is what the prompt cache keys on, and a provider may check
  what the body carries (Claude checks an attribution in `system`); a changed body is refused.
- Only the credential changes, only on a turn (the requests the adapter says may change account), and only while
  the main account is out. The main account's credential is never read: it comes in with the session's request
  and leaves as it came.
- Whatever cannot be swapped passes through as it came. When in doubt the client sees what it would have seen
  with no proxy.

The core knows no provider. Each provider is an adapter (`ClaudeAdapter` here) that says which requests are turns,
where the session id is, how a quota limit looks next to a passing one, and how to read the login of a queue folder.
A queue account's token is read from where the agent keeps it for that folder, held in memory only, and never
refreshed here: the agent refreshes it, because two programs refreshing the same refresh token log it out.

Each session stays on the account that served it while it keeps asking (a pin, `PIN_LIVE` seconds), so a session
that moved to a reserve does not move back at the main account's reset and cool its cache a second time. Pins and
the main account's state are written to the state folder and read back at start.

Standard library only, Python 3.9 or newer.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import getpass
import hashlib
import http.client
import importlib.util
import json
import ntpath
import os
import plistlib
import random
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

__version__ = "0.1.0.dev0"
# What `uv tool install` takes until ondeck is on PyPI, where the name is not ours yet.
INSTALL_SOURCE = "git+https://github.com/vinimlo/ondeck"
EXTENSION_API = 2  # the newest; a module declares the one it was written for (`ONDECK_API`)
EXTENSION_APIS = (1, 2)  # the ones still served: a module that declares none is API 1

_run = subprocess.run  # every subprocess ondeck starts goes through here (the tests replace it)
_popen = subprocess.Popen  # and every one it leaves running on its own (the service on Windows)
_killpg = getattr(os, "killpg", None)  # ends a whole session the runner started (absent on Windows)

DEFAULT_PORT = 4130
DEFAULT_ORIGIN_HEADER = "x-ondeck-origin"
PROVIDERS = ("claude", "codex")  # the adapters this release serves
RESERVED: tuple = ()  # sections for providers still to come: accepted, not served


# --- configuration --------------------------------------------------------------------------------------------


class ConfigError(Exception):
    """The config cannot be used; the message says why."""


class Seat(NamedTuple):
    """One account of a provider's queue: its agent config folder, and the % of its week after which it leaves the
    queue until the main account comes back (None: until its quota runs out)."""
    dir: Path
    ceiling: int | None = None


class ProviderConfig(NamedTuple):
    queue: list  # of Seat, in order
    command: str  # the agent's executable, run in a queue folder to refresh its login
    upstream: str | None = None  # None: the adapter's own
    return_max_tokens: int | None = None  # a session pinned to a reserve goes back to the main up to this context


class ExtensionSource(NamedTuple):
    """An extension the config names: its module's path, and the options its `configure` gets (API 2)."""
    path: Path
    options: dict


class Config(NamedTuple):
    path: Path
    port: int
    providers: dict  # provider name -> ProviderConfig
    origin_header: str
    origins: dict  # origin name -> frozenset of folders it never uses
    unknown_origin: str  # "all" or "none"
    state_dir: Path
    extensions: list  # of ExtensionSource
    dropped: list  # (provider, index) of the queue items left out
    no_main: frozenset = frozenset()  # the origins whose own credential is never used: the queue answers them


def default_config_path(windows: bool | None = None) -> Path:
    if os.name == "nt" if windows is None else windows:
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "ondeck" / "config.json"
    return Path.home() / ".config" / "ondeck" / "config.json"


def normal(folder) -> Path:
    """A folder as two spellings of it compare: `~` expanded and the path normalized, links not resolved."""
    return Path(os.path.normpath(os.path.expanduser(str(folder))))


def _seat(item) -> Seat | None:
    ceiling = None
    if isinstance(item, dict):
        ceiling = item.get("ceiling")
        if ceiling is not None and (isinstance(ceiling, bool) or not isinstance(ceiling, int)
                                    or not 1 <= ceiling <= 100):
            return None
        item = item.get("dir")
    return Seat(normal(item), ceiling) if isinstance(item, str) and item else None


def _provider(name: str, section, dropped: list) -> ProviderConfig:
    if not isinstance(section, dict):
        raise ConfigError(f"`{name}` must be an object with a `queue`")
    extra = set(section) - {"queue", "command", "upstream", "return_max_tokens"}
    if extra:
        raise ConfigError(f"`{name}` has an unknown key: {sorted(extra)[0]}")
    queue = section.get("queue")
    if not isinstance(queue, list):
        raise ConfigError(f"`{name}.queue` must be a list of {{\"dir\": ..., \"ceiling\": ...}}")
    seats = []
    for index, item in enumerate(queue):
        seat = _seat(item)
        if seat is None:
            dropped.append((name, index))
        else:
            seats.append(seat)
    command = section.get("command", "~/.local/bin/" + name)
    if not isinstance(command, str) or not command:
        raise ConfigError(f"`{name}.command` must be the path of the agent's executable")
    upstream = section.get("upstream")
    if upstream is not None and not (isinstance(upstream, str) and urlsplit(upstream).scheme in ("http", "https")
                                     and urlsplit(upstream).netloc):
        raise ConfigError(f"`{name}.upstream` must be an http or https URL")
    back = section.get("return_max_tokens")
    if back is not None and (isinstance(back, bool) or not isinstance(back, int) or back < 1):
        raise ConfigError(f"`{name}.return_max_tokens` must be a number of tokens, 1 or more")
    return ProviderConfig(seats, os.path.expanduser(command), upstream, back)


def load_config(path) -> Config:
    """The config at `path`. A queue item that cannot be read leaves the queue (`dropped` says which); anything else
    that cannot be read raises ConfigError with a phrase for the person."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ConfigError(f"cannot read {path}: {error.strerror or type(error).__name__}") from None
    except ValueError as error:
        raise ConfigError(f"{path} is not valid JSON: {error}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must hold a JSON object")
    known = {"port", "origin_header", "origins", "unknown_origin", "state_dir", "extensions", *PROVIDERS, *RESERVED}
    extra = set(data) - known
    if extra:
        raise ConfigError(f"unknown key in {path}: {sorted(extra)[0]}")
    dropped: list = []
    providers = {name: _provider(name, data[name], dropped) for name in PROVIDERS if name in data}
    if not providers:
        raise ConfigError(f"{path} needs a `queue` in the section of at least one provider ({', '.join(PROVIDERS)})")
    port = data.get("port", DEFAULT_PORT)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ConfigError("`port` must be a number from 1 to 65535")
    header = data.get("origin_header", DEFAULT_ORIGIN_HEADER)
    if not isinstance(header, str) or not header.strip():
        raise ConfigError("`origin_header` must be a header name")
    origins = data.get("origins", {})
    if not isinstance(origins, dict):
        raise ConfigError("`origins` must be an object of {name: {\"skip\": [folders], \"main\": true}}")
    table, no_main = {}, set()
    for name, entry in origins.items():
        skip = entry.get("skip", []) if isinstance(entry, dict) else None
        main = entry.get("main", True) if isinstance(entry, dict) else None
        if not isinstance(skip, list) or set(entry) - {"skip", "main"} or not isinstance(main, bool) \
                or not all(isinstance(f, str) and f for f in skip):
            raise ConfigError(f"`origins.{name}` must be {{\"skip\": [folders], \"main\": true}}")
        table[name] = frozenset(normal(f) for f in skip)
        if not main:
            no_main.add(name)
    unknown = data.get("unknown_origin", "all")
    if unknown not in ("all", "none"):
        raise ConfigError("`unknown_origin` must be \"all\" or \"none\"")
    state_dir = data.get("state_dir")
    if state_dir is not None and not (isinstance(state_dir, str) and state_dir):
        raise ConfigError("`state_dir` must be a folder")
    extensions = data.get("extensions", [])
    if not isinstance(extensions, list):
        raise ConfigError("`extensions` must be a list of module paths")
    sources = [_extension_source(item) for item in extensions]
    return Config(path=path, port=port, providers=providers, origin_header=header.strip().lower(), origins=table,
                  unknown_origin=unknown, state_dir=normal(state_dir) if state_dir else path.parent,
                  extensions=sources, dropped=dropped, no_main=frozenset(no_main))


def _extension_source(item) -> ExtensionSource:
    """A module path, or {"path": ..., "options": {...}}."""
    if isinstance(item, str) and item:
        return ExtensionSource(normal(item), {})
    if isinstance(item, dict) and not set(item) - {"path", "options"}:
        path, options = item.get("path"), item.get("options", {})
        if isinstance(path, str) and path and isinstance(options, dict):
            return ExtensionSource(normal(path), options)
    raise ConfigError("each of `extensions` must be a module path or {\"path\": ..., \"options\": {...}}")



# --- small helpers --------------------------------------------------------------------------------------------

PIN_LIVE = 3600  # a session with no request for this long has no pin: its cache is cold anyway
PIN_REWRITE = 600  # how old the saved `seen` of a pin may get before the file is written again
PIN_KEEP = 7200  # pins older than this leave the file
CHARS_PER_TOKEN = 2.5  # a turn's text per token, measured on Claude Code turns of Portuguese and code (2.3 to 3.1)
IMAGE_TOKENS = 1600  # what an image or a document of a turn counts in an estimate
USAGE_SCAN = 65536  # bytes of a response, uncompressed, searched for the usage that counts its context
RETURN_DELAY = (1, 30)  # seconds: each session's own delay when its account comes back from a reset
MODEL_WAIT = 3600  # a model's limit with no reset given waits this long
NO_RESET_HOLD = 6 * 3600  # how long an account stays out when its quota limit gives no reset
UPSTREAM_TIMEOUT = 900  # above the agents' own timeouts: theirs is the one that counts
HEAD = 300  # bytes of a request body an adapter may look at, and of an error response's body
HOP = frozenset({"connection", "content-length", "host", "keep-alive", "proxy-authenticate", "proxy-authorization",
                 "proxy-connection", "te", "trailers", "transfer-encoding", "upgrade"})
NO_BODY = (204, 304)
# a request that brings its own credential carries one of these; a browser cannot set them on a cross-site request
# without a CORS preflight, which ondeck never answers (an adapter may name its own in `credential_headers`)
CREDENTIAL_HEADERS = ("authorization", "x-api-key")
BROWSER_SITES = ("none", "same-origin")  # the Sec-Fetch-Site values of a request no other site started
MAIN = "main"  # the main account's name in the diary and the status
REFUSED_EVERY = 60  # seconds: at most one `refused` line per reason in this time
EXTENSION_ERROR_EVERY = 60  # seconds: at most one `extension_error` line per (extension, hook) in this time


def account_name(folder) -> str:
    """An account's name from its config folder: `~/.claude-b` is `claude-b`. A pin target of an extension is its
    own name."""
    if folder is None:
        return MAIN
    if isinstance(folder, str):
        return folder
    return folder.name.lstrip(".") or str(folder)


def session_mark(session: str) -> str:
    """A session as the diary names it: the first 8 digits of its sha256, never the id itself."""
    return hashlib.sha256(session.encode()).hexdigest()[:8]


def estimate_tokens(body: bytes) -> int | None:
    """A turn's context estimated from its request, when no usage counted it: its text by CHARS_PER_TOKEN, and
    IMAGE_TOKENS for each image or document. Signatures and base64 data are not text. None when the body is not
    JSON."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    chars, media, stack = 0, 0, [data]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            if value.get("type") in ("image", "document") and isinstance(value.get("source"), dict):
                media += 1
                continue
            stack.extend(v for k, v in value.items() if k not in ("signature", "data"))
        elif isinstance(value, list):
            stack.extend(value)
        elif isinstance(value, str):
            chars += len(value)
    return int(chars / CHARS_PER_TOKEN) + media * IMAGE_TOKENS


_USAGE = re.compile(rb'"usage"\s*:\s*\{')
_USAGE_FIELD = re.compile(rb'"(input_tokens|cache_creation_input_tokens|cache_read_input_tokens)"\s*:\s*(\d+)')


def usage_tokens(text: bytes) -> int | None:
    """The context the first usage of a response counts (input, cache written and cache read), once the line that
    holds it is whole: a stream's `message_start` carries it. None while there is none."""
    found = _USAGE.search(text)
    if not found:
        return None
    end = text.find(b"\n", found.end())
    if end < 0:
        return None
    fields: dict = {}
    for name, value in _USAGE_FIELD.findall(text[found.end():end]):
        fields.setdefault(name, int(value))
    return sum(fields.values()) if b"input_tokens" in fields else None


class UsageReader:
    """Reads, in the first USAGE_SCAN bytes of a response, the context its usage counts. The body may come as gzip
    or deflate (the agent asks for it compressed); another encoding is not read. It never raises: what cannot be
    read is no measure."""

    def __init__(self, encoding: str | None):
        encoding = (encoding or "identity").strip().lower()
        self.inflate = (zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip"
                        else zlib.decompressobj() if encoding == "deflate" else None)
        self.done = encoding not in ("identity", "gzip", "deflate")
        self.text = b""

    def feed(self, block: bytes) -> int | None:
        if self.done:
            return None
        try:
            self.text += self.inflate.decompress(block, USAGE_SCAN) if self.inflate else block[:USAGE_SCAN]
        except zlib.error:
            self.done = True
            return None
        tokens = usage_tokens(self.text)
        if tokens is not None or len(self.text) >= USAGE_SCAN:
            self.done = True
        return tokens

    def finish(self) -> int | None:
        """At the end of the response: a usage on its last line, which no newline closed."""
        return None if self.done else usage_tokens(self.text + b"\n")


def _write_atomic(path: Path, text: str) -> None:
    """Atomic and 0600: the state names the folders that hold logins."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        os.chmod(temporary, 0o600)
        os.replace(temporary, str(path))
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _stat_key(path: Path) -> tuple | None:
    """What tells one version of a file from the next: mtime, size and inode (a coarse clock can give two writes
    one mtime). None when the file cannot be seen."""
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size, info.st_ino)


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# --- the verdict an adapter gives ----------------------------------------------------------------------------

OK, PASSING, QUOTA, MODEL_QUOTA = "ok", "passing", "quota", "model_quota"


class Verdict(NamedTuple):
    """What a response says about the account that sent it. `ok` and `passing` (a limit that is not the quota's: the
    client sees it as it came) change nothing; `quota` takes the account out until `reset`; `model_quota` takes out
    only one model (`family`, or the request's own) of that account. `weekly_use` is the fraction of the account's
    week already used, when the response says it (0.51 is 51%)."""
    kind: str
    reset: int | None = None
    weekly_use: float | None = None
    family: str | None = None


def ok(weekly_use: float | None = None) -> Verdict:
    return Verdict(OK, weekly_use=weekly_use)


def passing() -> Verdict:
    return Verdict(PASSING)


def quota(reset: int | None = None, weekly_use: float | None = None) -> Verdict:
    return Verdict(QUOTA, reset, weekly_use)


def model_quota(family: str | None = None, reset: int | None = None) -> Verdict:
    return Verdict(MODEL_QUOTA, reset, None, family)


class NoToken(Exception):
    """A queue folder has no token to use."""


class TokenExpired(NoToken):
    """The stored token has expired, and the agent has to refresh it."""


# --- the Claude Code adapter ---------------------------------------------------------------------------------

CLAUDE_STATUS = "anthropic-ratelimit-unified-status"
CLAUDE_RESET = "anthropic-ratelimit-unified-reset"
CLAUDE_WEEKLY = "anthropic-ratelimit-unified-7d-utilization"
# the limit that refused the request; Claude Code names these as one model's ("Opus limit", "Sonnet limit", the
# included-usage limit, "usage credit limit"), and `five_hour`/`seven_day` as the account's
CLAUDE_CLAIM = "anthropic-ratelimit-unified-representative-claim"
CLAUDE_MODEL_CLAIMS = frozenset({"seven_day_opus", "seven_day_sonnet", "seven_day_overage_included", "overage"})
CLAUDE_FREE = ("allowed", "allowed_warning")
# the model is the body's first key, as Claude Code sends it: read from the start, never by decoding the body
_CLAUDE_MODEL = re.compile(rb'\s*\{\s*"model"\s*:\s*"claude-([a-z]+)-')
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TOKEN_MARGIN = 60  # a token this close to expiring counts as expired
TOKEN_READ_TTL = 60  # how long a read of the stored login is trusted before reading again
REFRESH_TIMEOUT = 90
LOGIN_TTL = 30  # how long a folder's login check is kept while its .claude.json is unchanged


def keychain_service(folder: Path) -> str:
    """The macOS Keychain entry Claude Code uses for a config folder."""
    return "Claude Code-credentials-" + hashlib.sha256(str(folder).encode()).hexdigest()[:8]


def read_claude_token(raw: str, now: float) -> str:
    try:
        oauth = json.loads(raw)["claudeAiOauth"]
        token, expires = oauth["accessToken"], oauth.get("expiresAt")
    except (ValueError, KeyError, TypeError):
        raise NoToken("the stored login has no access token") from None
    if not isinstance(token, str) or not token:
        raise NoToken("the stored login has no access token")
    if isinstance(expires, (int, float)) and expires / 1000 < now + TOKEN_MARGIN:
        raise TokenExpired("the stored access token has expired")
    return token


class ClaudeCredential:
    """A queue folder's token, read where Claude Code keeps it for that folder (the Keychain on macOS,
    `<folder>/.credentials.json` elsewhere) and refreshed by running Claude Code there."""

    def __init__(self, folder: Path, command: str, platform: str = sys.platform):
        self.folder, self.command, self.platform = folder, command, platform
        self.lock = threading.Lock()
        self.read: tuple | None = None  # (token, when)
        self.generation = 0  # how many refreshes ran; a caller passes the one it saw to `refresh`

    def _keychain(self) -> str:
        out = _run(["/usr/bin/security", "find-generic-password", "-s", keychain_service(self.folder),
                    "-a", getpass.getuser(), "-w"], capture_output=True, text=True, timeout=5)
        if out.returncode != 0:
            raise NoToken("the Keychain has no entry for this folder")
        return out.stdout.strip()

    def _stored(self) -> str:
        if self.platform == "darwin":
            return self._keychain()
        try:
            return (self.folder / ".credentials.json").read_text(encoding="utf-8")
        except OSError:
            raise NoToken("the folder has no .credentials.json") from None

    def _refresh(self) -> None:
        """Any request of Claude Code refreshes its own token, and this is the smallest one."""
        env = {k: v for k, v in os.environ.items()
               if k not in ("ANTHROPIC_BASE_URL", "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL")}
        env["CLAUDE_CONFIG_DIR"] = str(self.folder)
        _run([self.command, "-p", "ok", "--model", "haiku", "--no-session-persistence"], env=env,
             cwd=str(self.folder), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
             timeout=REFRESH_TIMEOUT)

    def _read(self) -> str:
        now = time.time()
        token = read_claude_token(self._stored(), now)
        self.read = (token, now)
        return token

    def stamped(self) -> tuple:
        """(token, the refresh generation it belongs to), both under one lock: reading an expired token refreshes
        it, and a generation taken before the read would already be stale."""
        with self.lock:
            if self.read and time.time() - self.read[1] < TOKEN_READ_TTL:
                return self.read[0], self.generation
            try:
                token = self._read()
            except TokenExpired:
                try:
                    self._refresh()
                finally:
                    self.generation += 1
                token = self._read()
            return token, self.generation

    def token(self) -> str:
        return self.stamped()[0]

    def headers_stamped(self) -> tuple:
        """(headers, the stamp of the token in them: its refresh generation and the token): what a caller passes to
        `refresh` on a 401."""
        token, generation = self.stamped()
        return {"authorization": f"Bearer {token}"}, (generation, token)

    def headers(self) -> dict:
        return self.headers_stamped()[0]

    def refresh(self, seen=None) -> None:
        """A 401: the token read is no good, whatever its date says. `seen` is the stamp the caller got with the
        token (`headers_stamped`: the refresh generation and the token; a bare generation also works). When another
        thread refreshed since, the caller only reads again, so one 401 seen by many threads rotates the refresh
        token once. When the stored token is already another than the refused one (Claude Code renewed it by
        itself), reading it again is enough, and nothing runs."""
        generation, refused = seen if isinstance(seen, tuple) else (seen, None)
        with self.lock:
            if generation is not None and generation != self.generation:
                self.read = None
                return
            self.read = None
            if refused is not None:
                try:
                    if self._read() != refused:
                        return
                except TokenExpired:
                    pass
                self.read = None
            try:
                self._refresh()
            finally:
                self.generation += 1


class LoginCache:
    """Whether a folder holds a login, by one file in it: the answer is kept for LOGIN_TTL seconds while the file's
    mtime, size and inode stay the same (a coarse clock can give two writes one mtime)."""

    def __init__(self):
        self._kept: dict = {}  # path -> (stat key, when read, answer)
        self._lock = threading.Lock()

    def check(self, path: Path, test) -> bool:
        key = _stat_key(path)
        now = time.monotonic()
        with self._lock:
            kept = self._kept.get(path)
            if kept is not None and kept[0] == key and now - kept[1] < LOGIN_TTL:
                return kept[2]
        answer = bool(test(_read_json(path))) if key is not None else False
        with self._lock:
            self._kept[path] = (key, now, answer)
        return answer


class ClaudeAdapter:
    name = "claude"
    title = "Claude Code"
    home_dir = ".claude"  # the main account's folder in the home; `setup` looks for its siblings
    config_env = "CLAUDE_CONFIG_DIR"  # the variable that points the agent at another folder
    prefix = ""  # at the root
    upstream = "https://api.anthropic.com"
    swap = "replay"  # a turn is one whole request: resending it on the next account works
    session_header = "x-claude-code-session-id"
    turn_path = "/v1/messages"

    def __init__(self, command: str = "~/.local/bin/claude", platform: str = sys.platform):
        self.command, self.platform = os.path.expanduser(command), platform
        self._logins = LoginCache()

    def is_turn(self, method: str, path: str) -> bool:
        # every POST under /v1/messages, /v1/messages/count_tokens included: while the main account is out, its
        # token counting goes on the account that answers the turns
        return method == "POST" and urlsplit(path).path.startswith(self.turn_path)

    def session(self, headers) -> str | None:
        """The id of X-Claude-Code-Session-Id: None without it, sent twice, or not one id."""
        values = headers.get_all(self.session_header) or []
        if len(values) != 1:
            return None
        value = values[0].strip()
        return value if _UUID.fullmatch(value) else None

    def model_family(self, body_head: bytes) -> str | None:
        """`claude-opus-5-5` is `opus`; None when the body does not start with the model."""
        found = _CLAUDE_MODEL.match(body_head[:HEAD])
        return found.group(1).decode() if found else None

    def classify(self, status: int, headers, body_head: bytes = b"") -> Verdict:
        """A quota 429 carries the unified limiter's status; a 429 without it is passing, because the limiter did
        not run."""
        weekly = _number(headers.get(CLAUDE_WEEKLY))
        limiter = headers.get(CLAUDE_STATUS)
        if status != 429:
            return ok(weekly)
        if limiter is None or limiter in CLAUDE_FREE:
            return passing()
        reset = _integer(headers.get(CLAUDE_RESET))
        if headers.get(CLAUDE_CLAIM) in CLAUDE_MODEL_CLAIMS:
            return model_quota(None, reset)
        return quota(reset, weekly)

    def classify_message(self, message: dict) -> Verdict:  # for a turn inside a WebSocket (not Claude's case)
        return ok()

    def credential(self, folder: Path) -> ClaudeCredential:
        return ClaudeCredential(folder, self.command, self.platform)

    def logged_in(self, folder: Path) -> bool:
        """Claude Code left a login in the folder (the account it keeps in `.claude.json`). The answer is kept for
        LOGIN_TTL seconds while the file's mtime stays the same."""
        return self._logins.check(folder / ".claude.json",
                                  lambda data: isinstance(data, dict) and isinstance(data.get("oauthAccount"), dict))

    def launcher(self, port: int) -> dict:
        return {"env": {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
                        "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL": "1"}, "args": []}


# --- the Codex adapter (experimental) ------------------------------------------------------------------------

CODEX_WEEK = 10080  # minutes: the window that is the week
CODEX_PLAN_END = "usage_limit_reached"  # the plan's window ran out; any other 429 over HTTP is a passing one
_CODEX_SESSION = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_CODEX_RESETS_AT = re.compile(rb'"resets_at"\s*:\s*(\d+)')
_CODEX_RESETS_IN = re.compile(rb'"resets_in_seconds"\s*:\s*(\d+)')


def jwt_exp(token: str) -> int | None:
    """The `exp` of a JWT's payload, read without checking the signature (the server checks it); None when the
    token is not a JWT or carries no `exp`."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except ValueError:
        return None
    exp = claims.get("exp") if isinstance(claims, dict) else None
    return int(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) else None


class CodexCredential:
    """A queue folder's Codex login, read from `<folder>/auth.json` (the folder is a CODEX_HOME), read again
    whenever the file changes, and never renewed here: Codex renews it when it runs in that folder."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.lock = threading.Lock()
        self.read: tuple | None = None  # (stat key of auth.json, token, account id)
        self.used: str | None = None  # the token handed out last

    def _load(self) -> tuple:
        path = self.folder / "auth.json"
        try:
            info = path.stat()
        except OSError:
            raise NoToken("the folder has no auth.json") from None
        key = (info.st_mtime_ns, info.st_size, info.st_ino)
        if self.read is None or self.read[0] != key:
            data = _read_json(path)
            tokens = data.get("tokens") if isinstance(data, dict) else None
            tokens = tokens if isinstance(tokens, dict) else {}
            token, account = tokens.get("access_token"), tokens.get("account_id")
            if not isinstance(token, str) or not token:
                raise NoToken("auth.json has no access token")
            self.read = (key, token, account if isinstance(account, str) and account else None)
        return self.read[1], self.read[2]

    def headers_stamped(self) -> tuple:
        """(headers, the token in them): what a caller passes to `refresh` on a 401, so the refusal is compared with
        the token that request carried, not with whatever another thread was handed since."""
        with self.lock:
            token, account = self._load()
            exp = jwt_exp(token)
            if exp is not None and exp < time.time() + TOKEN_MARGIN:
                raise TokenExpired("the stored access token has expired: run `codex` once in this folder")
            self.used = token
        out = {"authorization": f"Bearer {token}"}
        if account:
            out["chatgpt-account-id"] = account
        return out, token

    def headers(self) -> dict:
        return self.headers_stamped()[0]

    def refresh(self, seen=None) -> None:
        """A 401. Never renews (two programs renewing one refresh token log it out): reads the file again, and when it
        still holds the token that was refused (`seen`, the token the refused request carried; without it, the last
        one handed out), there is nothing new to try."""
        with self.lock:
            self.read = None
            token, _ = self._load()
            refused = seen if isinstance(seen, str) else self.used
            if token == refused:
                raise NoToken("the stored access token was refused: run `codex` once in this folder")


def _codex_week(windows: list) -> float | None:
    """The week's use as a fraction, from (used %, window minutes, reset) windows: the window of CODEX_WEEK minutes,
    else the first one."""
    known = [w for w in windows if w[0] is not None]
    if not known:
        return None
    week = next((w for w in known if w[1] == CODEX_WEEK), known[0])
    return week[0] / 100


def _codex_ended(windows: list) -> int | None:
    """The reset of the window that ran out: the most used one that says its reset (the later reset on a tie)."""
    known = [w for w in windows if w[2] is not None]
    if not known:
        return None
    return max(known, key=lambda w: (w[0] if w[0] is not None else -1, w[2]))[2]


def _codex_error_reset(error) -> int | None:
    if not isinstance(error, dict):
        return None
    at, after = error.get("resets_at"), error.get("resets_in_seconds")
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        return int(at)
    if isinstance(after, (int, float)) and not isinstance(after, bool):
        return int(time.time() + after)
    return None


def _codex_window(window) -> tuple:
    """(used %, window minutes, reset) of one window of a codex.rate_limits message."""
    if not isinstance(window, dict):
        return (None, None, None)
    reset = _integer(window.get("reset_at"))
    after = _number(window.get("reset_after_seconds"))
    if reset is None and after is not None:
        reset = int(time.time() + after)
    return (_number(window.get("used_percent")), _integer(window.get("window_minutes")), reset)


class CodexAdapter:
    """Codex CLI with a ChatGPT login (experimental). A turn is a WebSocket on `.../codex/responses`, and the turns of
    a session are chained to the open connection, so the account changes by closing the client's socket: Codex
    reconnects and sends the whole request again (`swap = "reconnect"`). A POST on the same route is a turn over
    HTTP, swapped by replay. Usage and limits come inside the socket (`codex.rate_limits`, error messages)."""
    name = "codex"
    title = "Codex"
    home_dir = ".codex"
    config_env = "CODEX_HOME"
    prefix = "/codex"
    upstream = "https://chatgpt.com"
    swap = "reconnect"
    session_header = "session-id"
    turn_path = "/backend-api/codex/responses"
    credential_headers = ("authorization", "chatgpt-account-id", "x-api-key")

    def __init__(self):
        self._logins = LoginCache()

    def is_turn(self, method: str, path: str) -> bool:
        return method in ("GET", "POST") and urlsplit(path).path.endswith(self.turn_path)

    def swap_for(self, method: str, headers) -> str:
        """The WebSocket turn swaps by reconnection; the HTTP turn by replay, as Claude's."""
        return "reconnect" if "websocket" in (headers.get("upgrade") or "").lower() else "replay"

    def session(self, headers) -> str | None:
        values = headers.get_all(self.session_header) or []
        if len(values) != 1:
            return None
        value = values[0].strip()
        return value if _CODEX_SESSION.fullmatch(value) else None

    def model_family(self, body_head: bytes) -> str | None:
        return None  # the model is in a message of the client, which the tunnel does not read

    def classify(self, status: int, headers, body_head: bytes = b"") -> Verdict:
        windows = [(_number(headers.get(f"x-codex-{w}-used-percent")),
                    _integer(headers.get(f"x-codex-{w}-window-minutes")),
                    _integer(headers.get(f"x-codex-{w}-reset-at"))) for w in ("primary", "secondary")]
        weekly = _codex_week(windows)
        if status != 429:
            return ok(weekly)
        head = body_head or b""
        if CODEX_PLAN_END.encode() not in head and not any(w[0] is not None and w[0] >= 100 for w in windows):
            return passing()
        reset = None
        found = _CODEX_RESETS_AT.search(head)
        if found:
            reset = int(found.group(1))
        else:
            found = _CODEX_RESETS_IN.search(head)
            reset = int(time.time() + int(found.group(1))) if found else _codex_ended(windows)
        return quota(reset, weekly)

    def classify_message(self, message: dict) -> Verdict:
        kind = message.get("type")
        if kind == "codex.rate_limits":
            limits = message.get("rate_limits")
            limits = limits if isinstance(limits, dict) else message
            windows = [_codex_window(limits.get(w, message.get(w))) for w in ("primary", "secondary")]
            weekly = _codex_week(windows)
            reached = limits.get("limit_reached", message.get("limit_reached"))
            allowed = limits.get("allowed", message.get("allowed"))
            if reached is True or allowed is False:
                return quota(_codex_ended(windows), weekly)
            return ok(weekly)
        if kind == "error":
            error = message.get("error")
            error = error if isinstance(error, dict) else {}
            # only the plan's end is quota; any other 429 is a passing limit, as over HTTP
            if CODEX_PLAN_END in (error.get("code"), error.get("type")):
                return quota(_codex_error_reset(error), None)
        return passing()

    def credential(self, folder: Path) -> CodexCredential:
        return CodexCredential(folder)

    def logged_in(self, folder: Path) -> bool:
        """Codex left a ChatGPT login in the folder: auth.json with an access token."""
        def test(data):
            tokens = data.get("tokens") if isinstance(data, dict) else None
            token = tokens.get("access_token") if isinstance(tokens, dict) else None
            return isinstance(token, str) and bool(token)
        return self._logins.check(folder / "auth.json", test)

    def token_end(self, folder: Path) -> int | None:
        """When the folder's stored token ends (a Unix time), or None when it cannot be told."""
        data = _read_json(folder / "auth.json")
        tokens = data.get("tokens") if isinstance(data, dict) else None
        token = tokens.get("access_token") if isinstance(tokens, dict) else None
        return jwt_exp(token) if isinstance(token, str) else None

    def launcher(self, port: int) -> dict:
        """One flag. `chatgpt_base_url` stays where it is: Codex wants HTTPS there."""
        return {"env": {}, "args": ["-c", f'openai_base_url="http://127.0.0.1:{port}{self.prefix}/backend-api/codex"']}


ADAPTERS = {"claude": ClaudeAdapter, "codex": CodexAdapter}


def _number(text) -> float | None:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _integer(text) -> int | None:
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def make_adapter(name: str, section: ProviderConfig):
    if name == "claude":
        return ClaudeAdapter(section.command)
    return ADAPTERS[name]()


# --- origins --------------------------------------------------------------------------------------------------


class Origin(NamedTuple):
    """Whose request it is: the origin header's name (None without the header; "?" for one that is not in the
    table or cannot be read), the folders it never uses, and `none` when it uses no queue account at all. A request
    that skips any folder is `restricted`: its choice is its own and never moves the provider's state. With `main`
    false the credential the request brings is never used: the queue answers it from its first request on, and its
    choice is its own too."""
    name: str | None = None
    skip: frozenset = frozenset()
    none: bool = False
    main: bool = True

    @property
    def restricted(self) -> bool:
        return self.none or bool(self.skip) or not self.main

    def skips(self, folder: Path) -> bool:
        return self.none or normal(folder) in self.skip

    @property
    def diary(self) -> dict:
        return {"origin": self.name} if self.name else {}


OWN = Origin()


# --- extensions -----------------------------------------------------------------------------------------------


class Request(NamedTuple):
    """A request as an extension sees it."""
    provider: str
    method: str
    path: str
    headers: list  # (name, value), as the client sent them
    body: bytes
    session: str | None = None
    family: str | None = None
    stage: str | None = None  # "pinned": before any account is tried; "queue_out": the whole queue is out


class Response(NamedTuple):
    """An answer an extension gives: `body` is bytes, or an iterable of bytes that goes out as it comes. With
    `pin`, the session is pinned to that target (an extension's own name for where it sent the session)."""
    status: int
    headers: list = []
    body: object = b""
    pin: str | None = None


HOOKS = ("after_queue", "pin_target", "on_event", "routes", "background")  # API 1
HOOKS_2 = HOOKS + ("configure", "attach", "read_mark", "on_pin")  # API 2 adds these


def declared_api(module) -> int | None:
    """The extension API a module was written for: its `ONDECK_API`, 1 when it declares none, None when what it
    declares is not an API this ondeck serves."""
    api = getattr(module, "ONDECK_API", 1)
    return api if isinstance(api, int) and not isinstance(api, bool) and api in EXTENSION_APIS else None


class Extension(NamedTuple):
    name: str
    module: object
    options: dict | None = None  # what `configure` gets (API 2); None is {}

    @property
    def api(self) -> int:
        return declared_api(self.module) or 1

    def has(self, hook: str) -> bool:
        return callable(getattr(self.module, hook, None))


def load_extension(path: Path, index: int, options: dict | None = None) -> Extension:
    spec = importlib.util.spec_from_file_location(f"ondeck_extension_{index}", str(path))
    if spec is None or spec.loader is None:
        raise ImportError(str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if declared_api(module) is None:
        raise ImportError("extension API mismatch")
    return Extension(path.stem, module, options)


# --- one provider's state -------------------------------------------------------------------------------------


class Pin(NamedTuple):
    """The account a session answers from (None: the main; a Path: a queue folder; a str: an extension's target),
    when it last asked, and the `seen` last written to the pins file."""
    account: object
    seen: float
    written: float


class Provider:
    """One provider's state: its queue, the main account's mark (until when it is out, and which folder answers),
    the accounts known to be out, the ceilings and the model waits."""

    def __init__(self, proxy: "Proxy", adapter, section: ProviderConfig):
        self.proxy, self.adapter, self.name = proxy, adapter, adapter.name
        self.queue: list = list(section.queue)
        self.return_max_tokens = section.return_max_tokens
        self.target = urlsplit(section.upstream or adapter.upstream)
        self.lock = threading.Lock()
        self.mark_: tuple | None = None  # (until, folder) as last set or read back
        self.switches = 0
        self.last: str | None = None  # who answered last, for requests with no session and no origin
        self.last_of: dict = {}  # the same, per origin name
        self.out: dict = {}  # folder -> until when it is out (its reset, or the main's)
        self.no_weekly: set = set()
        self.queue_exhausted: dict = {}  # origin name -> the mark's until when the whole queue was out under it
        self.wait: dict = {}  # (folder or None for the main, model family) -> until when it waits
        self.returns: dict = {}  # (folder or None, family or None) -> when it came or comes back
        self.held = 0  # requests held at a reset
        self.compressed_seen: set = set()  # accounts whose server compressed a WebSocket message anyway
        self._credentials: dict = {}
        self._credentials_lock = threading.Lock()  # never `lock`, which `exhausted` holds while it asks for one

    def note(self, **line) -> None:
        self.proxy.note(provider=self.name, **line)

    def clock(self) -> float:
        return self.proxy.clock()

    # the mark ---------------------------------------------------------------------------------------------

    def mark(self) -> tuple | None:
        """(until, folder) while the main account is out: an extension's `read_mark` when one answers, else the
        mark in memory."""
        found, mark = self.proxy.read_mark(self.name)
        if not found:
            mark = self.mark_
        if mark is None or mark[0] <= self.clock():
            return None
        self.returns[(None, None)] = mark[0]  # the main comes back when the mark ends
        return mark

    def until(self) -> int | None:
        mark = self.mark()
        return mark[0] if mark else None

    def set_mark(self, folder: Path, until: int, origin: Origin = OWN, swap: str | None = None) -> None:
        self.mark_ = (int(until), folder)
        self.returns[(None, None)] = int(until)  # the main comes back when the mark ends
        self.switches += 1
        self.proxy.save_state()
        # extensions hear the folder too (one that reads the mark keeps it from here); the diary only its name
        self.note(event="switch", account=account_name(folder), until=int(until), **({"swap": swap} if swap else {}),
                  **origin.diary, _heard={"dir": str(folder)})

    # who may answer ---------------------------------------------------------------------------------------

    def credential(self, folder: Path):
        if self.proxy.credential_of is not None:
            return self.proxy.credential_of(folder)
        with self._credentials_lock:
            if folder not in self._credentials:
                self._credentials[folder] = self.adapter.credential(folder)
            return self._credentials[folder]

    def headers(self, seat: Seat) -> tuple | None:
        """(headers, the credential's stamp of the token in them, which `refresh` gets on a 401), or None."""
        credential = self.credential(seat.dir)
        if credential is None:
            return None
        try:
            stamped = getattr(credential, "headers_stamped", None)
            if callable(stamped):  # the headers and the generation of the token in them, read together
                headers, seen = stamped()
            else:
                seen = getattr(credential, "generation", None)
                headers = credential.headers()
            return (headers, seen) if headers else None
        except (NoToken, OSError, subprocess.SubprocessError) as error:
            self.note(event="no_token", account=account_name(seat.dir), reason=type(error).__name__)
            return None

    def logged_in(self, folder: Path) -> bool:
        check = getattr(self.adapter, "logged_in", None)
        return True if check is None else bool(check(folder))

    def waiting(self, account, family: str | None, now: float) -> bool:
        return family is not None and self.wait.get((account, family), 0) > now

    def free(self, seat: Seat, origin: Origin, family: str | None, now: float) -> bool:
        """A queue folder may answer this request: the origin does not skip it, it is not out, it has a login and
        no wait for the request's model."""
        return not (origin.skips(seat.dir) or self.out.get(seat.dir, 0) > now
                    or self.waiting(seat.dir, family, now) or not self.logged_in(seat.dir))

    def main_free(self, family: str | None, now: float) -> bool:
        return self.mark() is None and not self.waiting(None, family, now)

    def serve(self, origin: Origin = OWN, family: str | None = None) -> tuple | None:
        """(seat, headers, seen) of the first queue account that may answer and has a token."""
        now = self.clock()
        for seat in self.queue:
            if not self.free(seat, origin, family, now):
                continue
            found = self.headers(seat)
            if found:
                return (seat, *found)
        return None

    def choose(self, origin: Origin = OWN, session: str | None = None, family: str | None = None,
               body: bytes = b"") -> tuple | None:
        """The account of a turn: (seat, headers), or None for the session's own login (also when no account can
        answer, and the request goes as it came). A live pin wins while its account may answer, unless it is a
        reserve and the session goes back to the main (`goes_back`); otherwise the main first, then the queue."""
        now = self.clock()
        pin = self.proxy.pin_live(self.name, session, now)
        if pin is not None:
            if pin.account is None:
                if origin.main and self.main_free(family, now):
                    return None
            elif isinstance(pin.account, Path):
                seat = next((s for s in self.queue if s.dir == pin.account), None)
                if seat is not None and self.free(seat, origin, family, now):
                    if self.goes_back(origin, session, family, body, now):
                        return None
                    found = self.headers(seat)
                    if found:
                        return (seat, *found)
        if not origin.main:  # no login of its own: the queue is all it has, and the mark is not its
            return self.serve(origin, family)
        if self.main_free(family, now):
            return None
        if self.mark() is None:  # out only for this model: the mark is the account's, and stays as it is
            return self.serve(origin, family)
        return self.follow(origin, family)

    def goes_back(self, origin: Origin, session: str | None, family: str | None, body: bytes, now: float) -> bool:
        """A session pinned to a reserve goes back to the main once the main may answer again, while its context is
        within `return_max_tokens`: rereading a small conversation on the main costs little, and a large one stays
        where its cache is until the session ends. The context is the one the API counted on the session's last
        turn; with none known, an estimate from the request. Without `return_max_tokens` the pin holds, as ever.
        The diary says `return` or `stay` once for each time the main comes back."""
        limit = self.return_max_tokens
        if limit is None or session is None or not origin.main or not self.main_free(family, now):
            return False
        tokens, by = self.proxy.context_of(self.name, session), "usage"
        if tokens is None:
            tokens, by = estimate_tokens(body), "estimate"
        back = tokens is not None and tokens <= limit
        if self.proxy.decide_return(self.name, session, (self.returns.get((None, None)), back)):
            self.note(event="return" if back else "stay", session=session_mark(session), tokens=tokens, by=by,
                      limit=limit, **origin.diary)
        return back

    def follow(self, origin: Origin = OWN, family: str | None = None) -> tuple | None:
        """The account to use while the mark holds; it moves the mark when that is another folder, unless the
        request is restricted: its choice is its own, and the mark is the provider's."""
        mark = self.mark()
        if mark is None:
            return None
        chosen = self.serve(origin, family)
        # a folder chosen only because another one waits for this model does not move the mark
        own = self.serve(origin) if chosen and self.waiting(mark[1], family, self.clock()) else chosen
        if own and own[0].dir != mark[1] and not origin.restricted:
            self.set_mark(own[0].dir, mark[0], origin)
        return chosen

    # what a response says ---------------------------------------------------------------------------------

    def exhausted(self, folder: Path | None, reset: int | None, origin: Origin = OWN, family: str | None = None,
                  swap: str | None = None):
        """After a quota limit from `folder` (None: the main account): the next account to try, as (seat, headers)
        or MAIN, or None when no account can answer the request.

        With `family` the limit is one model's: only that model of that account waits, and neither the mark nor
        `out` moves. Otherwise the account is out. Only the main account running out writes the mark; a reserve that
        a pinned session kept after the main came back runs out alone, and the main answers next. A restricted
        request takes out only the folder it used and never moves the mark; with no mark yet, the main's limit is
        the provider's, and the mark gets the folder the whole queue gives. `swap` goes on the `switch` line
        ("reconnect": the client's socket is closed and the agent reconnects onto the next account)."""
        now = self.clock()
        reset_until = reset if reset and reset > now else None
        with self.proxy.events_after(), self.lock:  # extensions hear these lines once the lock is released
            if not origin.main:
                return self.exhausted_queue_only(folder, reset_until, origin, now, family)
            if family is not None:
                self.wait[(folder, family)] = reset_until or int(now + MODEL_WAIT)
                self.returns[(folder, family)] = self.wait[(folder, family)]
                self.note(event="model_wait", account=account_name(folder), model=family,
                          until=self.wait[(folder, family)], **origin.diary)
                if origin.main and self.main_free(family, now):
                    return MAIN
                nxt = self.serve(origin, family)
                if nxt is None:
                    self.note(event="model_exhausted", model=family, **origin.diary)
                return nxt
            mark = self.mark()
            if folder is not None:
                until = mark[0] if mark else int(now + NO_RESET_HOLD)
                self.out[folder] = min(reset_until or until, until)
                self.returns[(folder, None)] = self.out[folder]
                self.note(event="exhausted", account=account_name(folder), until=self.out[folder], **origin.diary)
                if mark is None:
                    return MAIN
            nxt = self.serve(origin)
            if mark is None:
                own = self.serve() if origin.restricted else nxt
                if own is not None:
                    until = reset_until or int(now + NO_RESET_HOLD)
                    self.set_mark(own[0].dir, until, origin, swap)
                    mark = (until, own[0].dir)  # an extension's read_mark hears of it only after the lock
            elif nxt is not None and nxt[0].dir != mark[1] and not origin.restricted:
                self.set_mark(nxt[0].dir, mark[0], origin, swap)
            if nxt is None:
                if not any(self.logged_in(s.dir) for s in self.queue if not origin.skips(s.dir)):
                    self.note(event="no_reserve", **origin.diary)
                elif mark and self.queue_exhausted.get(origin.name) != mark[0]:
                    self.queue_exhausted[origin.name] = mark[0]
                    self.note(event="queue_exhausted", until=mark[0], **origin.diary)
            return nxt

    def exhausted_queue_only(self, folder: Path | None, reset_until: int | None, origin: Origin, now: float,
                             family: str | None = None):
        """`exhausted` for an origin with no login of its own (called under the lock): the folder (or, for one
        model, that model of the folder) waits until its reset, the main account's state and the mark never move
        (only the main running out writes the mark), and the next queue account answers."""
        if folder is not None and family is not None:
            self.wait[(folder, family)] = reset_until or int(now + MODEL_WAIT)
            self.returns[(folder, family)] = self.wait[(folder, family)]
            self.note(event="model_wait", account=account_name(folder), model=family,
                      until=self.wait[(folder, family)], **origin.diary)
        elif folder is not None:
            self.out[folder] = reset_until or int(now + NO_RESET_HOLD)
            self.returns[(folder, None)] = self.out[folder]
            self.note(event="exhausted", account=account_name(folder), until=self.out[folder], **origin.diary)
        nxt = self.serve(origin, family)
        if nxt is None:
            self.queue_out(origin, family, now)
        return nxt

    def queue_out(self, origin: Origin, family: str | None, now: float) -> int:
        """When the first account of the queue that `origin` may use comes back (called under the lock), with a
        `no_reserve` or a `queue_exhausted` line once per return."""
        usable = [s for s in self.queue if not origin.skips(s.dir) and self.logged_in(s.dir)]
        if not usable:
            if self.queue_exhausted.get(origin.name) != 0:
                self.queue_exhausted[origin.name] = 0
                self.note(event="no_reserve", **origin.diary)
            return int(now + MODEL_WAIT)
        back = int(min(max(self.out.get(s.dir, 0), self.wait.get((s.dir, family), 0) if family else 0)
                       for s in usable))
        back = back if back > now else int(now + 60)  # free now, yet no token: try again in a minute
        if self.queue_exhausted.get(origin.name) != back:
            self.queue_exhausted[origin.name] = back
            self.note(event="queue_exhausted", until=back, **origin.diary)
        return back

    def queue_out_answer(self, origin: Origin, family: str | None = None) -> tuple:
        """The answer to a request of an origin with no login of its own when no account of the queue can take it:
        a quota 429 with Retry-After, as (status, reason, headers, body). Its own credential is a stand-in, which
        never goes upstream."""
        now = self.clock()
        with self.proxy.events_after(), self.lock:
            back = self.queue_out(origin, family, now)
        body = json.dumps({"type": "error", "error": {
            "type": "rate_limit_error", "message": "ondeck: every account in the queue is out until its reset"}})
        return (429, "Too Many Requests", [("content-type", "application/json"),
                                           ("retry-after", str(max(1, back - int(now))))], body.encode())

    def check_ceiling(self, seat: Seat, verdict: Verdict, origin: Origin = OWN) -> None:
        """A ceiling takes the account out from the next request on, until the main account comes back. The response
        that crosses it is still delivered."""
        if not seat.ceiling:
            return
        if verdict.weekly_use is None:
            if seat.dir not in self.no_weekly:
                self.no_weekly.add(seat.dir)
                self.note(event="no_weekly", account=account_name(seat.dir), **origin.diary)
            return
        if verdict.weekly_use * 100 >= seat.ceiling:
            until = self.until() or int(self.clock() + NO_RESET_HOLD)
            if self.out.get(seat.dir) != until:
                self.out[seat.dir] = until
                self.returns[(seat.dir, None)] = until
                self.note(event="ceiling", account=account_name(seat.dir), weekly=verdict.weekly_use, until=until,
                          **origin.diary)

    def refresh(self, seat: Seat, seen=None) -> tuple | None:  # seen: the credential's stamp (see headers_stamped)
        credential = self.credential(seat.dir)
        try:
            credential.refresh(seen)
        except (NoToken, OSError, subprocess.SubprocessError) as error:
            self.note(event="no_refresh", account=account_name(seat.dir), reason=type(error).__name__)
            return None
        self.note(event="token_refreshed", account=account_name(seat.dir))
        return self.headers(seat)

    def responded(self, account: str, weekly: float | None, origin: Origin = OWN, session: str | None = None) -> None:
        """Who answered, each time that changes: per session when the request names one (its first account is
        `pinned`, and `account` is a running session that moved), else per origin. The week's use tells the accounts
        apart, which is the only outside proof of which one a response really came from."""
        proxy = self.proxy
        if session is not None:
            key = proxy.pin_key(self.name, session)
            with proxy.pin_lock:  # `_write_pins` prunes this table under the same lock
                before = proxy.session_account.get(key)
                if before != account:
                    proxy.session_account[key] = account
            if before != account:
                self.note(event="pinned" if before is None else "account", account=account, weekly=weekly,
                          session=session_mark(session), **origin.diary)
            return
        if origin.name is None:
            if account != self.last:
                self.last = account
                self.note(event="account", account=account, weekly=weekly)
        elif self.last_of.get(origin.name) != account:
            self.last_of[origin.name] = account
            self.note(event="account", account=account, weekly=weekly, **origin.diary)

    def compressed(self, account: str) -> None:
        """A server compressed a WebSocket message although the upgrade offered no compression: it passes unread, and
        the diary says so once per account."""
        with self.lock:
            if account in self.compressed_seen:
                return
            self.compressed_seen.add(account)
        self.note(event="ws_compressed", account=account)

    # the delay at a reset ---------------------------------------------------------------------------------

    def hold_return(self, account, family: str | None, session: str | None) -> float:
        """Holds a request whose account came back from a reset less than RETURN_DELAY[1] seconds ago until its
        session's own delay after that moment, so the sessions do not all come back in the same second. Never turns
        it away. The seconds slept."""
        now = self.clock()
        moments = (self.returns.get((account, None)), self.returns.get((account, family)) if family else None)
        recent = [v for v in moments if v is not None and v <= now < v + RETURN_DELAY[1]]
        if not recent:
            return 0.0
        wait = max(recent) + self.proxy.delay(self.name, session) - now
        if wait <= 0:
            return 0.0
        self.held += 1
        self.proxy.sleep(wait)
        return wait

    # status -----------------------------------------------------------------------------------------------

    def status(self) -> dict:
        now = self.clock()
        mark = self.mark()
        return {
            "answering": account_name(mark[1]) if mark else MAIN,
            "main_out_until": mark[0] if mark else None,
            "last": self.last,
            "out": [{"account": account_name(f), "until": u} for f, u in sorted(self.out.items(), key=lambda x: x[1])
                    if u > now],
            "model_waits": [{"account": account_name(a), "model": fam, "until": u}
                            for (a, fam), u in sorted(self.wait.items(), key=lambda x: x[1]) if u > now],
            "sessions": self.proxy.sessions(self.name),
            "switches": self.switches,
            "held": self.held,
        }


# --- the proxy ------------------------------------------------------------------------------------------------


class Proxy:
    """What the threads share: the providers, the pins, the diary and the extensions."""

    def __init__(self, config: Config, adapters: dict | None = None, credential_of=None, clock=None,
                 extensions: list | None = None):
        self.config = config
        self.clock = clock or time.time
        self.draw = random.randint
        self.sleep = time.sleep
        self.credential_of = credential_of
        self.diary_path = config.state_dir / "diary.jsonl"
        self.state_path = config.state_dir / "state.json"
        self.pins_path = config.state_dir / "pins.json"
        self.extensions: list = list(extensions or [])
        self.routes: dict = {}
        self.stop = threading.Event()
        self._held = threading.local()  # diary lines waiting for a lock to be released before on_event
        adapters = adapters or {}
        self.providers: dict = {}
        for name, section in config.providers.items():
            adapter = adapters.get(name) or make_adapter(name, section)
            self.providers[name] = Provider(self, adapter, section)
        self.pin_lock = threading.Lock()
        self.pins: dict = self._load_pins()
        self.delays: dict = {}  # pin key -> the session's own delay at a reset, drawn once
        self.session_account: dict = {}  # pin key -> the diary's last account of the session
        self.contexts: dict = {}  # pin key -> the context of the session's last turn, as the API counted it
        self.returning: dict = {}  # pin key -> (the main's comeback, whether the session goes back) last decided
        self._extension_errors: dict = {}  # (extension, hook) -> (when its last line was written, lines kept back)
        self._extension_errors_lock = threading.Lock()
        self._refused: dict = {}  # reason -> when its last `refused` line was written
        self._refused_lock = threading.Lock()
        self._config_key = _stat_key(config.path)
        self._config_lock = threading.Lock()
        self._load_state()

    # the diary --------------------------------------------------------------------------------------------

    def note(self, _dispatch: bool = True, _heard: dict | None = None, **line) -> None:
        """One line per event; never raises and never holds a header, a body or a token. `_heard` goes only to the
        extensions' on_event, never to the file."""
        line = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"), **line}
        try:
            self.diary_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.diary_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as out:
                out.write(json.dumps(line, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass
        if not _dispatch:
            return
        if _heard:
            line = {**line, **_heard}
        held = getattr(self._held, "lines", None)
        if held is not None:
            held.append(line)
            return
        self.dispatch(line)

    def refused(self, reason: str, **line) -> None:
        """A `refused` line, at most one per reason every REFUSED_EVERY seconds: a page that keeps knocking must
        not fill the diary."""
        now = self.clock()
        with self._refused_lock:
            last = self._refused.get(reason)
            if last is not None and 0 <= now - last < REFUSED_EVERY:
                return
            self._refused[reason] = now
        self.note(event="refused", reason=reason, **line)

    def extension_error(self, extension: str, hook: str, error: str, _dispatch: bool = False) -> None:
        """An `extension_error` line, at most one per (extension, hook) every EXTENSION_ERROR_EVERY seconds: a hook
        that fails on every request (read_mark is asked several times in one) must not fill the diary. The first
        line is written at once; the next one let through says how many were kept back (`suppressed`)."""
        now = self.clock()
        key = (extension, hook)
        with self._extension_errors_lock:
            last, kept = self._extension_errors.get(key, (None, 0))
            if last is not None and 0 <= now - last < EXTENSION_ERROR_EVERY:
                self._extension_errors[key] = (last, kept + 1)
                return
            self._extension_errors[key] = (now, 0)
        self.note(_dispatch, event="extension_error", extension=extension, hook=hook, error=error,
                  **({"suppressed": kept} if kept else {}))

    def dispatch(self, line: dict) -> None:
        for extension in self.extensions:
            if extension.has("on_event"):
                self.call(extension, "on_event", dict(line))

    @contextlib.contextmanager
    def events_after(self):
        """Holds this thread's diary lines back from on_event until the block ends (a lock is held inside it)."""
        if getattr(self._held, "lines", None) is not None:
            yield
            return
        self._held.lines = []
        try:
            yield
        finally:
            lines, self._held.lines = self._held.lines, None
            for line in lines:
                self.dispatch(line)

    def read_mark(self, provider: str) -> tuple:
        """(True, (until, folder) or None) from the first API 2 extension with `read_mark`, or (False, None) when
        none answers: the mark in memory counts then. An answer out of shape is an extension_error."""
        for extension in self.extensions:
            if extension.api < 2 or not extension.has("read_mark"):
                continue
            ok_, value = self.call(extension, "read_mark", provider)
            if not ok_:
                return False, None
            if value is None:
                return True, None
            if isinstance(value, (tuple, list)) and len(value) == 2:
                until, folder = value
                if isinstance(until, (int, float)) and not isinstance(until, bool) \
                        and isinstance(folder, (str, Path)) and str(folder):
                    return True, (int(until), normal(folder))
            self.extension_error(extension.name, "read_mark", "TypeError")
            return False, None
        return False, None

    def call(self, extension: Extension, hook: str, *args):
        """An extension's hook; an exception is an `extension_error` line, and the request goes on as if the
        extension were not there. (ok, value)."""
        try:
            return True, getattr(extension.module, hook)(*args)
        except KeyboardInterrupt:
            raise
        except BaseException as error:  # noqa: BLE001 - SystemExit included: an extension never ends ondeck
            self.extension_error(extension.name, hook, type(error).__name__)
            return False, None

    # the state file ---------------------------------------------------------------------------------------

    def save_state(self) -> None:
        data = {}
        for name, provider in self.providers.items():
            mark = provider.mark_
            data[name] = {"main_out_until": mark[0] if mark else None, "answering": str(mark[1]) if mark else None}
        try:
            _write_atomic(self.state_path, json.dumps(data, sort_keys=True, indent=1))
        except OSError as error:
            self.note(event="no_state", reason=type(error).__name__)

    def _load_state(self) -> None:
        data = _read_json(self.state_path)
        if not isinstance(data, dict):
            return
        for name, provider in self.providers.items():
            entry = data.get(name)
            if not isinstance(entry, dict):
                continue
            until, folder = entry.get("main_out_until"), entry.get("answering")
            if isinstance(until, int) and not isinstance(until, bool) and isinstance(folder, str) and folder:
                provider.mark_ = (until, Path(folder))

    # pins -------------------------------------------------------------------------------------------------

    @staticmethod
    def pin_key(provider: str, session: str) -> str:
        return f"{provider}:{session}"

    def _load_pins(self) -> dict:
        """The pins a former run wrote: a restart keeps each session on its account."""
        return self._live_pins(read_pins(self.pins_path))

    def _live_pins(self, table: dict) -> dict:
        now = self.clock()
        pins = {}
        for key, entry in table.items():
            if now - entry["seen"] < PIN_LIVE:
                account = entry["account"]
                if account is not None and os.path.isabs(account):
                    account = Path(account)
                pins[key] = Pin(account, entry["seen"], entry["seen"])
        return pins

    def adopt_pins(self, pins) -> int:
        """Seeds pins at start, for an extension's `attach`: `{"<provider>:<session>": {"account": folder, target or
        None, "seen": ts}}`, the pins file's own shape. Entries out of that shape or no longer live are left out, and
        a pin the core already holds is never replaced. pins.json is written once, when any was taken. How many were
        taken."""
        fresh = self._live_pins(pins_in_shape(pins))
        with self.pin_lock:
            taken = {k: p for k, p in fresh.items() if k not in self.pins}
            if taken:
                self.pins.update(taken)
                self._write_pins(self.clock())
        return len(taken)

    def pin_live(self, provider: str, session: str | None, now: float) -> Pin | None:
        pin = self.pins.get(self.pin_key(provider, session)) if session else None
        return pin if pin is not None and now - pin.seen < PIN_LIVE else None

    def set_pin(self, provider: str, session: str | None, account) -> None:
        """The session's pin follows the account that answered; the file is written before the response goes back,
        on a change or when the saved `seen` is PIN_REWRITE old. Each API 2 extension's `on_pin` hears every pin,
        in order, under the same lock: the only hook that gets the session's whole id."""
        if session is None:
            return
        now = self.clock()
        key = self.pin_key(provider, session)
        with self.pin_lock:
            old = self.pin_live(provider, session, now)
            written = old.written if old else 0
            self.pins[key] = Pin(account, now, written)
            if old is None or old.account != account or now - written >= PIN_REWRITE:
                self.pins[key] = Pin(account, now, now)
                self._write_pins(now)
            for extension in self.extensions:
                if extension.api >= 2 and extension.has("on_pin"):
                    self.call(extension, "on_pin", provider, session, None if account is None else str(account), now)

    def pin_turn(self, provider: Provider, session: str | None, current, family: str | None,
                 origin: Origin = OWN) -> None:
        """After a turn went out on `current` ((seat, headers), or None for the session's own login). The own login
        while the main may not answer is the request going as it came, which moves no pin; so is the own login of an
        origin with no login of its own."""
        if session is None or (current is None and not origin.main):
            return
        now = self.clock()
        if current is not None:
            account = current[0].dir
        elif provider.main_free(family, now):
            account = None
        else:
            old = self.pin_live(provider.name, session, now)
            if old is None:
                return
            account = old.account
        self.set_pin(provider.name, session, account)

    def _write_pins(self, now: float) -> None:
        for key in [k for k, p in self.pins.items() if now - p.seen >= PIN_KEEP]:
            del self.pins[key]
        # what a session left behind goes with its pin
        for table in (self.delays, self.session_account, self.contexts, self.returning):
            for key in [k for k in table if k not in self.pins]:
                del table[key]
        data = {k: {"account": str(p.account) if p.account is not None else None, "seen": p.seen}
                for k, p in self.pins.items()}
        try:
            _write_atomic(self.pins_path, json.dumps(data, sort_keys=True))
        except OSError as error:
            self.note(event="no_pins", reason=type(error).__name__)

    def sessions(self, provider: str) -> dict:
        """How many live sessions each account of a provider answers."""
        now = self.clock()
        count: dict = {}
        prefix = provider + ":"
        for key, pin in list(self.pins.items()):
            if key.startswith(prefix) and now - pin.seen < PIN_LIVE:
                name = account_name(pin.account)
                count[name] = count.get(name, 0) + 1
        return count

    def context_of(self, provider: str, session: str) -> int | None:
        return self.contexts.get(self.pin_key(provider, session))

    def note_context(self, provider: str, session: str | None, tokens: int) -> None:
        """The context of a session's turn, in tokens, as the API counted it in the response's usage."""
        if session is None:
            return
        with self.pin_lock:  # `_write_pins` prunes this table under the same lock
            self.contexts[self.pin_key(provider, session)] = tokens

    def decide_return(self, provider: str, session: str, decision: tuple) -> bool:
        """Keeps the session's answer to the main's comeback; True when it is new (the diary says it once)."""
        key = self.pin_key(provider, session)
        with self.pin_lock:
            new = self.returning.get(key) != decision
            self.returning[key] = decision
            return new

    def delay(self, provider: str, session: str | None) -> int:
        """A session's delay at a reset, the same for its whole life; a request with no session draws its own."""
        if session is None:
            return self.draw(*RETURN_DELAY)
        key = self.pin_key(provider, session)
        with self.pin_lock:  # `_write_pins` prunes this table under the same lock
            if key not in self.delays:
                self.delays[key] = self.draw(*RETURN_DELAY)
            return self.delays[key]

    # the config, read again -------------------------------------------------------------------------------

    def reload_config(self) -> None:
        """When the config file changed (mtime, size or inode), the queues (with their ceilings), the origins and
        `unknown_origin` are read again; the port, the extensions and the rest wait for a restart. A config that
        cannot be read keeps the one before, with one `config_error` line per change."""
        if _stat_key(self.config.path) == self._config_key:
            return
        with self._config_lock:
            key = _stat_key(self.config.path)
            if key == self._config_key:
                return
            self._config_key = key
            try:
                fresh = load_config(self.config.path)
            except ConfigError as error:
                self.note(event="config_error", reason=str(error))
                return
            except Exception as error:  # noqa: BLE001 - a config that cannot be read keeps the one before
                self.note(event="config_error", reason=type(error).__name__)
                return
            for name, provider in self.providers.items():
                section = fresh.providers.get(name)
                provider.queue = list(section.queue) if section else []
                provider.return_max_tokens = section.return_max_tokens if section else None
            self.config = self.config._replace(origins=fresh.origins, unknown_origin=fresh.unknown_origin,
                                               no_main=fresh.no_main)
            for provider, index in fresh.dropped:
                self.note(event="queue_item_dropped", provider=provider, index=index)
            self.note(event="config_reloaded")

    # origins and routing ----------------------------------------------------------------------------------

    def origin_of(self, headers) -> Origin:
        """The request's origin from its origin header. A name in the table skips its folders; one that is not
        there follows `unknown_origin`; a header sent with two values cannot be read and uses no queue account."""
        values = {v.strip() for v in headers.get_all(self.config.origin_header) or []}
        if not values:
            return OWN
        if len(values) > 1:
            return Origin("?", none=True)
        value = values.pop()
        if value in self.config.origins:
            return Origin(value, self.config.origins[value], main=value not in self.config.no_main)
        return Origin("?", none=self.config.unknown_origin == "none")

    def route(self, path: str) -> tuple | None:
        """(provider, the path upstream) of the provider whose prefix is the longest that holds the path."""
        only = urlsplit(path).path
        for provider in sorted(self.providers.values(), key=lambda p: len(p.adapter.prefix), reverse=True):
            prefix = provider.adapter.prefix
            if not prefix or only == prefix or only.startswith(prefix + "/"):
                rest = path[len(prefix):] or "/"
                return provider, provider.target.path.rstrip("/") + rest
        return None

    def status(self) -> dict:
        return {"version": __version__, "providers": {n: p.status() for n, p in self.providers.items()}}

    # extensions -------------------------------------------------------------------------------------------

    def load_extensions(self) -> None:
        """Loads the config's extensions by path, then prepares them. The core registers itself as `ondeck` first:
        run as a script (`python3 -I ondeck.py run`) it is `__main__`, and an extension's `import ondeck` would find
        nothing, or load a second copy whose Response the core does not know."""
        sys.modules.setdefault("ondeck", sys.modules[__name__])
        loaded = []
        for index, item in enumerate(self.config.extensions):
            source = item if isinstance(item, ExtensionSource) else ExtensionSource(Path(item), {})
            try:
                loaded.append(load_extension(source.path, index, source.options))
            except KeyboardInterrupt:
                raise
            except BaseException as error:  # noqa: BLE001 - SystemExit included
                self.extension_error(source.path.stem, "load", type(error).__name__, True)
        self.extensions += loaded
        self.prepare_extensions(loaded)

    def prepare_extensions(self, extensions: list) -> None:
        """API 2: `configure(options)`, then `attach(proxy)`; an extension whose `configure` or `attach` fails is
        left out. Then the routes of those that stay. Runs once per extension, before `background`."""
        for extension in extensions:
            if extension.api < 2:
                continue
            for hook, args in (("configure", (dict(extension.options or {}),)), ("attach", (self,))):
                if extension.has(hook) and not self.call(extension, hook, *args)[0]:
                    self.extensions.remove(extension)
                    break
        self.collect_routes([e for e in extensions if e in self.extensions])

    def collect_routes(self, extensions: list | None = None) -> None:
        for extension in self.extensions if extensions is None else extensions:
            if not extension.has("routes"):
                continue
            ok_, table = self.call(extension, "routes")
            if not ok_:
                continue
            if not isinstance(table, dict):
                self.extension_error(extension.name, "routes", "TypeError", True)
                continue
            for path, handler in table.items():
                if callable(handler) and route_allowed(path, extension.api):
                    self.routes[path] = (extension, handler)

    def start_background(self) -> list:
        threads = []
        for extension in self.extensions:
            if extension.has("background"):
                thread = threading.Thread(target=self.call, args=(extension, "background", self, self.stop),
                                          name=f"ondeck-{extension.name}", daemon=True)
                thread.start()
                threads.append(thread)
        return threads


def route_allowed(path, api: int) -> bool:
    """The exact paths an extension's routes() may claim: under `/_ondeck/` (API 1), or any path under `/_` but the
    core's own `/_ondeck` (API 2)."""
    if not isinstance(path, str) or "?" in path or "#" in path:
        return False
    if api >= 2:
        return path.startswith("/_") and path != "/_ondeck"
    return path.startswith("/_ondeck/")


def read_pins(path: Path) -> dict:
    """{"<provider>:<session>": {"account": folder, target or None, "seen": ts}} from a pins file; entries out of
    that shape are left out, and a missing or broken file is {}."""
    return pins_in_shape(_read_json(path))


def pins_in_shape(raw) -> dict:
    """The entries of a pins table that have the pins file's shape; anything else is {}."""
    if not isinstance(raw, dict):
        return {}
    pins = {}
    for key, entry in raw.items():
        if not (isinstance(key, str) and ":" in key and key.split(":", 1)[1] and isinstance(entry, dict)):
            continue
        account, seen = entry.get("account"), entry.get("seen")
        if (account is None or isinstance(account, str) and account) and isinstance(seen, (int, float)) \
                and not isinstance(seen, bool):
            pins[key] = {"account": account, "seen": seen}
    return pins


# --- WebSocket frames from the server ----------------------------------------------------------------------------

WS_CAP = 16 * 1024 * 1024  # a server message larger than this passes unread


class ServerFrames:
    """Reads a WebSocket server's stream frame by frame, as the bytes arrive (RFC 6455: 7, 16 or 64-bit lengths; a
    server sends unmasked). A control frame passes at once, also between the fragments of a message. A text message is
    held until its FIN and handed back whole, raw bytes and payload, for the caller to pass or hold. What is not read
    passes as it comes: binary, compressed (RSV1) or masked messages, a message that grows past WS_CAP (what was held
    passes, and the rest after it), a continuation with no message open."""

    def __init__(self):
        self.buf = bytearray()
        self.held = bytearray()  # the raw frames of the text message being read
        self.parts: list = []  # their payloads
        self.size = 0
        self.open = False  # a data message started and has not reached its FIN
        self.unread = False  # the open message passes unread, up to its FIN
        self.stream = 0  # bytes of the current frame still to pass as they come

    def _take(self, n: int) -> bytes:
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    def _header(self):
        """(fin, rsv1, opcode, masked, header length, payload length), or None until the header is complete."""
        buf = self.buf
        if len(buf) < 2:
            return None
        length, at = buf[1] & 0x7F, 2
        if length == 126:
            if len(buf) < 4:
                return None
            length, at = int.from_bytes(buf[2:4], "big"), 4
        elif length == 127:
            if len(buf) < 10:
                return None
            length, at = int.from_bytes(buf[2:10], "big"), 10
        masked = bool(buf[1] & 0x80)
        at += 4 if masked else 0
        if len(buf) < at:
            return None
        return bool(buf[0] & 0x80), bool(buf[0] & 0x40), buf[0] & 0x0F, masked, at, length

    def _flush(self, out: list) -> None:
        if self.held:
            out.append(("pass", bytes(self.held)))
        self.held, self.parts, self.size = bytearray(), [], 0

    def feed(self, data: bytes) -> list:
        """What to do with the bytes seen so far, in order: ("pass", bytes), ("message", raw, payload) for a whole
        text message, and ("compressed",) when a message came with RSV1."""
        out: list = []
        self.buf += data
        while True:
            if self.stream:
                n = min(self.stream, len(self.buf))
                if not n:
                    return out
                out.append(("pass", self._take(n)))
                self.stream -= n
                continue
            header = self._header()
            if header is None:
                return out
            fin, rsv1, opcode, masked, at, length = header
            if opcode >= 8 or (opcode == 0 and not self.open):  # control, or a continuation of nothing
                out.append(("pass", self._take(at)))
                self.stream = length
                continue
            if opcode != 0:  # a new message
                if self.open:  # the server never finished the last one: what was held passes
                    self._flush(out)
                self.open, self.unread = True, opcode != 1 or rsv1 or masked
                if rsv1:
                    out.append(("compressed",))
            if not self.unread and self.size + length > WS_CAP:
                self._flush(out)
                self.unread = True
            if self.unread:
                out.append(("pass", self._take(at)))
                self.stream = length
                if fin:
                    self.open = self.unread = False
                continue
            if len(self.buf) < at + length:
                return out
            raw = self._take(at + length)
            self.held += raw
            self.parts.append(raw[at:])
            self.size += length
            if fin:
                out.append(("message", bytes(self.held), b"".join(self.parts)))
                self.held, self.parts, self.size, self.open = bytearray(), [], 0, False


# --- the server -----------------------------------------------------------------------------------------------


def _stale(conn: http.client.HTTPConnection) -> bool:
    """A kept connection is stale when its socket is readable between requests: the upstream sent nothing we asked
    for, so it is a close (EOF) or a reset waiting to surface. On BSD a reset may let the next write succeed and only
    show in the read, as ECONNRESET, after the turn went out."""
    sock = conn.sock
    if sock is None:
        return False
    try:
        readable, _, _ = select.select([sock], [], [], 0)
    except (OSError, ValueError):
        return True
    return bool(readable)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    upstream_conn: http.client.HTTPConnection | None = None
    upstream_at: tuple | None = None

    def log_message(self, *_):
        pass

    def finish(self):
        try:
            super().finish()
        finally:
            self.close_upstream()

    def close_upstream(self) -> None:
        if self.upstream_conn is not None:
            self.upstream_conn.close()
            self.upstream_conn = None

    def connect(self, target) -> http.client.HTTPConnection:
        if self.upstream_conn is not None and _stale(self.upstream_conn):
            self.close_upstream()  # the upstream closed or reset it between requests: never write a turn into it
        if self.upstream_conn is None or self.upstream_at != (target.scheme, target.netloc):
            self.close_upstream()
            kind = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
            self.upstream_conn = kind(target.netloc, timeout=UPSTREAM_TIMEOUT)
            self.upstream_at = (target.scheme, target.netloc)
        return self.upstream_conn

    def read_body(self) -> bytes:
        """The request's body; ValueError when its framing cannot be read (the caller answers 400)."""
        if "chunked" not in (self.headers.get("transfer-encoding") or "").lower():
            lengths = {v.strip() for v in self.headers.get_all("content-length") or []}
            if not lengths:
                return b""
            if len(lengths) != 1 or not next(iter(lengths)).isdigit():
                raise ValueError("bad Content-Length")
            return self.rfile.read(int(lengths.pop()))
        parts = []
        while True:
            size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
            if size == 0:
                while self.rfile.readline().strip():  # trailers, which no agent sends
                    pass
                return b"".join(parts)
            parts.append(self.rfile.read(size))
            self.rfile.readline()

    def send_upstream(self, provider: Provider, path: str, body: bytes, credential: dict | None,
                      upgrade: bool = False):
        """One request upstream, its headers in the order and number the client sent them. On a swap the client's
        own credential headers go (`credential_headers`: Authorization and x-api-key) and the account's come in. A
        kept connection the upstream closed meanwhile gets one second chance, and only when it failed before any
        byte of an answer: a fresh connection, or a timeout, may have reached an upstream that processed the turn.

        With `upgrade` it is a WebSocket upgrade, on a fresh connection that becomes the tunnel, with no
        Sec-WebSocket-Extensions: neither side compresses, so the server's frames come in clear."""
        skip = {self.server.proxy.config.origin_header, *HOP}
        if upgrade:
            skip.add("sec-websocket-extensions")
            self.close_upstream()
        if credential:
            skip |= {n.lower() for n in credential}
            skip |= {n.lower() for n in getattr(provider.adapter, "credential_headers", CREDENTIAL_HEADERS)}
        pairs = [("Host", provider.target.netloc)]
        pairs += [(k, v) for k, v in self.headers.items() if k.lower() not in skip]
        pairs += list((credential or {}).items())
        if upgrade:
            pairs += [("Connection", "Upgrade"), ("Upgrade", self.headers.get("upgrade") or "websocket")]
        payload = body if body or self.command in ("POST", "PUT", "PATCH") else None
        if payload is not None:
            pairs.append(("Content-Length", str(len(payload))))
        for attempt in (1, 2):
            kept = self.upstream_conn
            conn = self.connect(provider.target)
            # decided after connect(): a stale kept connection it replaced makes this one fresh, and a fresh
            # connection may have reached an upstream that ran the turn
            again = attempt == 1 and conn is kept and conn.sock is not None
            try:
                conn.putrequest(self.command, path, skip_host=True, skip_accept_encoding=True)
                for name, value in pairs:
                    conn.putheader(name, value)
                conn.endheaders(payload)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_upstream()
                if again:
                    continue
                raise
            except (http.client.HTTPException, OSError):
                self.close_upstream()
                raise
            try:
                return conn.getresponse()
            except http.client.RemoteDisconnected:  # closed before the status line: nothing was answered
                self.close_upstream()
                if again:
                    continue
                raise
            except (http.client.HTTPException, OSError):
                self.close_upstream()
                raise
        raise AssertionError("unreachable")

    def answer(self, status: int, body: bytes, kind: str = "application/json") -> None:
        self.send_response_only(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def error(self, status: int, message: str) -> None:
        kinds = {502: "api_error", 404: "not_found_error", 500: "api_error", 403: "permission_error",
                 421: "invalid_request_error"}
        self.answer(status, json.dumps({"type": "error", "error": {"type": kinds.get(status, "api_error"),
                                                                   "message": f"ondeck: {message}"}}).encode())

    def deliver(self, response: http.client.HTTPResponse, measure=None) -> None:
        """The upstream's response as it comes: a stream goes on as a stream. `measure`, for a turn, hears the
        context the response's usage counts; reading it never holds a block back."""
        self.send_response_only(response.status, response.reason)
        for name, value in response.getheaders():
            if name.lower() not in HOP:
                self.send_header(name, value)
        bodyless = self.command == "HEAD" or response.status in NO_BODY
        chunked = not bodyless and response.length is None
        if chunked:
            self.send_header("transfer-encoding", "chunked")
        elif not bodyless:
            self.send_header("content-length", str(response.length))
        self.end_headers()
        if bodyless:
            response.read()
            return
        reader = UsageReader(response.getheader("content-encoding")) if measure else None
        while True:
            block = response.read1(65536)
            if not block:
                break
            self.wfile.write(f"{len(block):x}\r\n".encode() + block + b"\r\n" if chunked else block)
            if reader is not None:
                tokens = reader.feed(block)
                if tokens is not None:
                    measure(tokens)
                if reader.done:
                    reader = None
        if reader is not None:
            tokens = reader.finish()
            if tokens is not None:
                measure(tokens)
        if chunked:
            self.wfile.write(b"0\r\n\r\n")
        response.read()  # closes the response at its end, so the upstream connection can be used again

    def deliver_kept(self, status: int, reason: str, headers: list, body: bytes) -> None:
        self.send_response_only(status, reason)
        for name, value in headers:
            if name.lower() not in HOP:
                self.send_header(name, value)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def deliver_extension(self, response: Response, extension: Extension | None = None, hook: str = "") -> None:
        """An extension's Response. A streamed body that raises ends the stream cleanly, with an extension_error."""
        self.send_response_only(int(response.status))
        for name, value in response.headers:
            if name.lower() not in HOP:
                self.send_header(name, value)
        if isinstance(response.body, (bytes, bytearray)):
            self.send_header("content-length", str(len(response.body)))
            self.end_headers()
            self.wfile.write(bytes(response.body))
            return
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        try:
            for block in response.body:
                if block:
                    self.wfile.write(f"{len(block):x}\r\n".encode() + bytes(block) + b"\r\n")
        except OSError:
            raise  # the client went away: nothing to end
        except Exception as error:  # noqa: BLE001 - the extension's body failed mid-stream
            self.server.proxy.extension_error(extension.name if extension else "?", hook, type(error).__name__)
            self.close_connection = True
        self.wfile.write(b"0\r\n\r\n")

    def classify(self, provider: Provider, response: http.client.HTTPResponse) -> Verdict:
        head = b""
        if response.status >= 400 and response.length != 0:  # peeking at an empty body would wait for more
            try:
                head = response.peek(HEAD)[:min(HEAD, response.length or HEAD)]
            except Exception:  # noqa: BLE001
                head = b""
        try:
            verdict = provider.adapter.classify(response.status, response.msg, head)
        except Exception:  # noqa: BLE001 - an answer the adapter cannot read passes as it came
            return passing()
        return verdict if isinstance(verdict, Verdict) else passing()

    def extension_answer(self, provider: Provider, request: Request, origin: Origin, only=None) -> bool:
        """after_queue of each extension (or of `only`), in order; the first Response goes to the client."""
        proxy = self.server.proxy
        request = request._replace(stage="pinned" if only else "queue_out")
        for extension in [only] if only else proxy.extensions:
            if not extension.has("after_queue"):
                continue
            ok_, response = proxy.call(extension, "after_queue", provider.name, request, origin.name)
            if not ok_ or not isinstance(response, Response):
                continue
            if response.pin:
                try:
                    proxy.set_pin(provider.name, request.session, str(response.pin))
                except Exception as error:  # noqa: BLE001 - a pin not kept never holds the response back
                    proxy.note(event="no_pins", reason=type(error).__name__)
                # the extension's target answered: so the turn that comes back to an account writes its line
                provider.responded(str(response.pin), None, origin, request.session)
            try:
                self.deliver_extension(response, extension, "after_queue")
            except Exception as error:  # noqa: BLE001
                proxy.extension_error(extension.name, "after_queue", type(error).__name__)
                self.close_connection = True
            return True
        return False

    def pinned_to_extension(self, provider: Provider, request: Request, origin: Origin) -> bool:
        """API 2's pin_target gets the whole request (stage "pinned"), so it may let a session go by its body."""
        proxy = self.server.proxy
        if request.session is None:
            return False
        for extension in proxy.extensions:
            if not extension.has("pin_target"):
                continue
            args = (provider.name, request.session) + ((request._replace(stage="pinned"),) if extension.api >= 2
                                                       else ())
            ok_, target = proxy.call(extension, "pin_target", *args)
            if ok_ and target:
                return self.extension_answer(provider, request, origin, only=extension)
        return False

    def tell_status(self) -> None:
        self.answer(200, json.dumps(self.server.proxy.status()).encode())

    def extension_route(self, path: str) -> None:
        proxy = self.server.proxy
        found = proxy.routes.get(path)
        if found is None or self.command not in ("GET", "HEAD"):
            self.error(404, "no such route")
            return
        extension, handler = found
        request = Request("", self.command, self.path, list(self.headers.items()), b"")
        try:
            response = handler(request)
            if not isinstance(response, Response):
                raise TypeError("not a Response")
        except Exception as error:  # noqa: BLE001
            proxy.extension_error(extension.name, "routes", type(error).__name__)
            self.error(500, "extension route failed")
            return
        try:
            self.deliver_extension(response, extension, "routes")
        except Exception as error:  # noqa: BLE001
            proxy.extension_error(extension.name, "routes", type(error).__name__)
            self.close_connection = True

    def refusal(self) -> tuple | None:
        """(status, reason) for a request that is not for ondeck: addressed to another host (DNS rebinding points a
        page's own name at loopback), or sent by a browser (an agent sends no Origin and no Sec-Fetch-Site)."""
        port = self.server.server_port
        hosts = self.headers.get_all("host") or []
        if len(hosts) != 1 or hosts[0].strip().lower() not in (f"127.0.0.1:{port}", f"localhost:{port}",
                                                                f"[::1]:{port}"):
            return 421, "host"
        if self.headers.get_all("origin"):
            return 403, "browser"
        if any(v.strip().lower() not in BROWSER_SITES for v in self.headers.get_all("sec-fetch-site") or []):
            return 403, "browser"
        return None

    def wants_tunnel(self, adapter) -> bool:
        """A WebSocket upgrade to a provider that swaps by reconnection becomes a tunnel. With "replay" the upgrade goes
        as a plain request, as it always did."""
        if "websocket" not in (self.headers.get("upgrade") or "").lower():
            return False
        try:
            swap_for = getattr(adapter, "swap_for", None)
            mode = swap_for(self.command, self.headers) if callable(swap_for) else getattr(adapter, "swap", "replay")
        except Exception:  # noqa: BLE001 - an adapter that cannot say: the upgrade goes as it always did
            return False
        return mode == "reconnect"

    def tunnel(self, provider: Provider, response: http.client.HTTPResponse, current, origin: Origin,
               session: str | None, turn: bool) -> None:
        """A WebSocket after the upstream's 101. The client's bytes go up as they came, never unmasked nor reframed.
        The server's frames are read (ServerFrames), and each whole text message that is JSON goes to the adapter's
        `classify_message`: `ok` pins the session and checks the ceiling as a turn over HTTP does; a quota limit takes
        the account out and is not passed: the upstream socket closes and the client's TCP closes with no closing
        frame, so the agent reconnects and sends its whole request again, which the choice of account sends to the
        next one. With no account left the limit passes, as the main's real 429 does over HTTP, and nothing is pinned.
        Only a turn with its own credential is classified; any other tunnel only passes."""
        conn, self.upstream_conn = self.upstream_conn, None  # the socket is the tunnel's: nothing reuses it
        upstream, reader, client = conn.sock, response.fp, self.connection
        self.close_connection = True
        account = account_name(current[0].dir) if current else MAIN
        self.send_response_only(101, response.reason)
        for name, value in response.getheaders():
            if name.lower() not in HOP:
                self.send_header(name, value)
        self.send_header("Connection", "Upgrade")
        self.send_header("Upgrade", response.getheader("upgrade") or "websocket")
        self.end_headers()
        ended = threading.Event()

        def end() -> None:
            ended.set()
            for sock in (upstream, client):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        def climb() -> None:  # the client's bytes, up as they came
            try:
                while True:
                    data = self.rfile.read1(65536)
                    if not data:
                        break
                    upstream.sendall(data)
            except (OSError, ValueError):
                pass
            finally:
                end()

        upstream.settimeout(None)  # a session's socket may stay quiet for long between turns
        threading.Thread(target=climb, name="ondeck-ws", daemon=True).start()
        frames, spent = ServerFrames(), not turn
        try:
            while not ended.is_set():
                data = reader.read1(65536)
                if not data:
                    break
                for action in frames.feed(data):
                    if action[0] == "compressed":
                        provider.compressed(account)
                        continue
                    if action[0] == "message" and not spent:
                        verdict = self.tunnel_message(provider, action[2], current, origin, session)
                        if verdict == "hold":
                            return
                        spent = verdict == "spent"
                    self.wfile.write(action[1])
        except (OSError, ValueError):
            pass
        finally:
            end()
            try:
                conn.close()  # the socket, and the response with its reader
            except (OSError, ValueError):
                pass

    def tunnel_message(self, provider: Provider, payload: bytes, current, origin: Origin,
                       session: str | None) -> str:
        """What one server message inside a tunnel does: "pass", "hold" (the account is out and another may answer:
        the tunnel ends without passing it) or "spent" (no account is left: it passes, and so does what follows)."""
        try:
            message = json.loads(payload)
        except ValueError:
            return "pass"
        if not isinstance(message, dict):
            return "pass"
        try:
            verdict = provider.adapter.classify_message(message)
        except Exception:  # noqa: BLE001 - a message the adapter cannot read passes as it came
            return "pass"
        if not isinstance(verdict, Verdict):
            return "pass"
        if verdict.kind == OK:
            try:
                self.server.proxy.pin_turn(provider, session, current, None, origin)
            except Exception as error:  # noqa: BLE001 - a pin not kept never holds the message back
                provider.note(event="no_pins", reason=type(error).__name__)
            provider.responded(account_name(current[0].dir) if current else MAIN, verdict.weekly_use, origin,
                               session)
            if current:
                provider.check_ceiling(current[0], verdict, origin)
            return "pass"
        if verdict.kind not in (QUOTA, MODEL_QUOTA):
            return "pass"
        limited = verdict.family if verdict.kind == MODEL_QUOTA else None
        try:
            nxt = provider.exhausted(current[0].dir if current else None, verdict.reset, origin, limited,
                                     swap="reconnect")
        except Exception as error:  # noqa: BLE001 - what cannot be swapped passes as it came
            provider.note(event="no_switch", reason=type(error).__name__, **origin.diary)
            return "spent"
        return "spent" if nxt is None else "hold"

    def brings_credential(self, adapter) -> bool:
        names = getattr(adapter, "credential_headers", CREDENTIAL_HEADERS)
        return any(value.strip() for name in names for value in self.headers.get_all(name) or [])

    def forward(self) -> None:
        refused = self.refusal()
        if refused is not None:
            self.server.proxy.refused(refused[1])  # never a header's value
            self.close_connection = True
            self.error(refused[0], "this request is not for ondeck" if refused[1] == "host"
                       else "requests from a browser are refused")
            return
        try:
            body = self.read_body()
        except ValueError:
            self.close_connection = True
            self.error(400, "the request's body cannot be read")
            return
        self.server.proxy.reload_config()
        only = urlsplit(self.path).path
        if only == "/_ondeck":
            self.tell_status()
            return
        if only in self.server.proxy.routes or only.startswith("/_ondeck/"):  # before any provider's routing
            self.extension_route(only)
            return
        proxy = self.server.proxy
        routed = proxy.route(self.path)
        if routed is None:
            self.error(404, "no provider serves this path")
            return
        provider, path = routed
        adapter = provider.adapter
        turn = bool(adapter.is_turn(self.command, path))
        if turn and not self.brings_credential(adapter):  # never a reserve's token on a request with none
            proxy.refused("no_credential", provider=provider.name)
            turn = False
        upgrade = self.wants_tunnel(adapter)
        session = adapter.session(self.headers) if turn else None
        family = adapter.model_family(body[:HEAD]) if turn else None
        try:
            origin = proxy.origin_of(self.headers)
        except Exception:  # noqa: BLE001 - an origin that cannot be read uses no queue account
            origin = Origin("?", none=True)
        request = Request(provider.name, self.command, path, list(self.headers.items()), body, session, family)
        current = None  # (seat, headers, seen), or None for the session's own login
        if turn:
            # an extension answers with an HTTP response, which a WebSocket cannot take
            if proxy.extensions and not upgrade and self.pinned_to_extension(provider, request, origin):
                return
            try:
                current = provider.choose(origin, session, family, body)
            except Exception as error:  # noqa: BLE001 - what cannot be swapped passes as it came
                provider.note(event="no_switch", reason=type(error).__name__, **origin.diary)
                current = None
            try:
                if current is not None or origin.main:  # a 429 from here needs no account to have come back
                    provider.hold_return(current[0].dir if current else None, family, session)
            except Exception:  # noqa: BLE001 - the delay is a courtesy: without it the request goes now
                pass
        if turn and current is None and not origin.main:
            # no queue account can take it, and its own credential is a stand-in: an extension, else a 429 here
            kept = provider.queue_out_answer(origin, family)
            try:
                if not upgrade and self.extension_answer(provider, request, origin):
                    return
            except (http.client.HTTPException, OSError):
                self.close_connection = True
                return
            if upgrade:
                self.close_connection = True
            self.deliver_kept(*kept)
            return
        main_kept = None  # the main account's own quota answer, when this turn got one
        out_of_accounts = None  # with no account left: the answer the client gets (the main's real 429)
        try:
            response = self.send_upstream(provider, path, body, current[1] if current else None, upgrade)
            for _ in range(len(provider.queue) + 1):
                if not turn:
                    break
                verdict = self.classify(provider, response)
                if verdict.kind not in (QUOTA, MODEL_QUOTA):
                    break
                kept = (response.status, response.reason, response.getheaders(), response.read())
                if current is None and main_kept is None:
                    main_kept = kept
                limited = (verdict.family or family) if verdict.kind == MODEL_QUOTA else None
                nxt = provider.exhausted(current[0].dir if current else None, verdict.reset, origin, limited)
                if nxt is None:
                    # an origin with no login of its own gets the last account's 429: its own is a stand-in
                    out_of_accounts = kept if current is None or not origin.main else main_kept
                    if out_of_accounts is None:  # it started on a reserve: the main's own answer, as it came
                        current = None
                        response = self.send_upstream(provider, path, body, None, upgrade)
                    break
                current = None if nxt is MAIN else nxt
                response = self.send_upstream(provider, path, body, current[1] if current else None, upgrade)
            if turn and current and out_of_accounts is None and response.status == 401:
                fresh = provider.refresh(current[0], current[2])
                if fresh:
                    response.read()
                    current = (current[0], *fresh)
                    response = self.send_upstream(provider, path, body, current[1], upgrade)
        except (http.client.HTTPException, OSError) as error:
            provider.note(event="unreachable", reason=type(error).__name__)  # the class, never the message
            self.error(502, "upstream unreachable")
            return
        if upgrade:
            if response.status == 101:
                self.tunnel(provider, response, current if turn else None, origin, session, turn)
                return
            self.close_connection = True  # an upgrade the upstream refused: its answer, and the connection ends
        if turn:
            verdict = self.classify(provider, response) if out_of_accounts is None else quota()
            if verdict.kind in (QUOTA, MODEL_QUOTA) and (out_of_accounts or
                                                         any(e.has("after_queue") for e in proxy.extensions)):
                # no account is left: an extension may answer, else the main's real 429; no pin, no account line
                kept = out_of_accounts or (response.status, response.reason, response.getheaders(), response.read())
                try:
                    if not upgrade and self.extension_answer(provider, request, origin):
                        return
                except (http.client.HTTPException, OSError):
                    self.close_connection = True
                    return
                self.deliver_kept(*kept)
                return
            try:
                proxy.pin_turn(provider, session, current, family, origin)
            except Exception as error:  # noqa: BLE001 - a pin not kept never holds the response back
                provider.note(event="no_pins", reason=type(error).__name__)
            provider.responded(account_name(current[0].dir) if current else MAIN, verdict.weekly_use, origin,
                               session)
            if current:
                provider.check_ceiling(current[0], verdict, origin)
        measure = None
        if turn and session is not None and response.status == 200:
            measure = lambda tokens: proxy.note_context(provider.name, session, tokens)  # noqa: E731
        try:
            self.deliver(response, measure)
        except (http.client.HTTPException, OSError):  # one of the two ends fell mid-stream
            self.close_upstream()
            self.close_connection = True

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = forward


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def handle_error(self, request, client_address):
        """A client that hung up is no error worth a traceback; anything else is printed as usual."""
        if isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)

    def __init__(self, proxy: Proxy, port: int | None = None):
        self.proxy = proxy
        super().__init__(("127.0.0.1", proxy.config.port if port is None else port), Handler)


def create_server(config: Config, adapters: dict | None = None, credential_of=None, clock=None,
                  port: int | None = None, extensions: list | None = None) -> Server:
    """A server on loopback. `credential_of(folder)` gives a queue folder's credential (headers(), refresh()), or
    None; without it each adapter reads the folder's own login."""
    proxy = Proxy(config, adapters, credential_of, clock, extensions)
    proxy.prepare_extensions(list(proxy.extensions))
    return Server(proxy, port)


# --- installing: the host, and the shell launcher ---------------------------------------------------------------


def this_system() -> str:
    if sys.platform == "darwin":
        return "darwin"
    if os.name == "nt":
        return "windows"
    return "linux"


def _in_new_session(argv: list, timeout: float) -> tuple:
    """Runs a command in a session of its own, away from the terminal's process group (an interactive shell that
    hangs must never take the terminal), and kills that whole session when it runs past `timeout`."""
    if os.name == "nt":
        options = {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    else:
        options = {"start_new_session": True}
    process = _popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                     **options)
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if _killpg is not None and os.name != "nt":
            with contextlib.suppress(OSError):
                _killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            process.communicate(timeout=5)
        return 124, ""
    return process.returncode, (out or "") + (err or "")


def system_run(argv: list, timeout: float = 10.0, detach: bool = False, new_session: bool = False) -> tuple:
    """The one runner of system commands (launchctl, systemctl, reg, taskkill, the agents' `--version`, the
    person's shell): (exit code, output). A command that is not there is 127 and one that runs past `timeout` is
    124, never an exception. `detach` leaves the command running on its own, with no window, and answers (0, "");
    `new_session` runs it away from the terminal and kills its whole session on the timeout."""
    try:
        if new_session:
            return _in_new_session(argv, timeout)
        if detach:
            flags = 0
            for name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
                flags |= getattr(subprocess, name, 0)
            options = {"creationflags": flags} if os.name == "nt" else {"start_new_session": True}
            _popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   close_fds=True, **options)
            return 0, ""
        done = _run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        return done.returncode, (done.stdout or "") + (done.stderr or "")
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, ""
    except OSError:
        return 126, ""


class Host:
    """Where the install commands act: a home folder, an environment (APPDATA, XDG_CONFIG_HOME, SHELL, PATH), a
    system ("darwin", "linux" or "windows"), and the runner of system commands. The command line builds the real
    one; tests build one over a temporary home with a fake runner, on any system."""

    def __init__(self, home=None, env=None, system=None, run=None, ask=None, tty=None, uid=None):
        self.home = Path(home) if home is not None else Path.home()
        self.env = dict(os.environ if env is None else env)
        self.system = system or this_system()
        self._run = run
        self._ask = ask
        self.tty = sys.stdin.isatty() if tty is None else tty
        self.uid = uid if uid is not None else (os.getuid() if hasattr(os, "getuid") else 0)

    def run(self, argv, timeout: float = 10.0, detach: bool = False, new_session: bool = False) -> tuple:
        runner = self._run or system_run
        if new_session:
            return runner([str(a) for a in argv], timeout=timeout, detach=detach, new_session=True)
        return runner([str(a) for a in argv], timeout=timeout, detach=detach)

    def ask(self, question: str) -> str:
        return (self._ask or input)(question)

    def config_dir(self) -> Path:
        if self.system == "windows":
            return Path(self.env.get("APPDATA") or self.home / "AppData" / "Roaming") / "ondeck"
        return Path(self.env.get("XDG_CONFIG_HOME") or self.home / ".config") / "ondeck"

    def config_path(self) -> Path:
        return self.config_dir() / "config.json"

    def user(self) -> tuple:
        """(domain, user name) of the person running this, as Windows names a process's owner."""
        return (self.env.get("USERDOMAIN") or "", self.env.get("USERNAME") or self.env.get("USER") or getpass.getuser())

    def which(self, name: str) -> str | None:
        return shutil.which(name, path=self.env.get("PATH", ""))

    def expand(self, folder) -> Path:
        """A folder as written in a config, `~` meaning this host's home."""
        text = str(folder)
        if text == "~" or text.startswith("~/") or text.startswith("~\\"):
            text = str(self.home) + text[1:]
        return Path(os.path.normpath(text))

    def show(self, path) -> str:
        """A path as the person reads it: under the home, with `~`."""
        try:
            rest = Path(path).relative_to(self.home)
        except ValueError:
            return str(path)
        return "~" if str(rest) == "." else "~/" + rest.as_posix()

    def own_home(self) -> bool:
        """This host's home is the one `~` means to ondeck run (the service runs as this user, with this HOME)."""
        return normal("~") == normal(self.home)


SHELLS = ("zsh", "bash", "powershell")
SHELL_FILES = {"zsh": "shell.zsh", "bash": "shell.bash", "powershell": "shell.ps1"}
MARK = "# ondeck"  # the start of the launcher files ondeck writes
# the end of the one line ondeck adds to a shell's startup file: uninstall removes only that exact line
LINE_MARK = "# added by ondeck setup; ondeck uninstall removes it"


def default_adapters() -> list:
    return [cls() for cls in ADAPTERS.values()]


def _pointing(adapter, port: int) -> tuple:
    """What an adapter's launcher sets, and what the person may already have set instead: (env, env names that
    already set mean "leave it", args, the config keys in args that already given mean "leave it")."""
    plan = adapter.launcher(port)
    env, args = dict(plan.get("env") or {}), list(plan.get("args") or [])
    guards = [k for k, v in env.items() if str(v).startswith(("http://", "https://"))] or list(env)
    keys = [a.split("=", 1)[0] for a in args if "=" in a and not a.startswith("-")]
    return env, guards, args, keys


def _ps(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def _posix_launcher(shell: str, port: int, adapters: list) -> str:
    if shell == "zsh":
        probe = [
            "_ondeck_up() {",
            "  zmodload zsh/net/tcp 2>/dev/null || return 1",
            f"  ztcp 127.0.0.1 {port} 2>/dev/null || return 1",
            '  ztcp -c "$REPLY" 2>/dev/null',
            "  return 0",
            "}",
        ]
    else:
        probe = [
            "_ondeck_up() {",
            "  if command -v timeout >/dev/null 2>&1; then",
            f"    timeout 1 \"${{BASH:-bash}}\" -c ': </dev/tcp/127.0.0.1/{port}' 2>/dev/null",
            "  else",
            f"    (: </dev/tcp/127.0.0.1/{port}) 2>/dev/null",
            "  fi",
            "}",
        ]
    lines = probe + [
        "_ondeck_has() {",
        "  local key=\"$1\" arg",
        "  shift",
        "  for arg in \"$@\"; do",
        "    case $arg in *\"$key=\"*) return 0 ;; esac",
        "  done",
        "  return 1",
        "}",
    ]
    for adapter in adapters:
        env, guards, args, keys = _pointing(adapter, port)
        if not env and not args:
            continue
        tests = [f'[ -z "${{{name}:-}}" ]' for name in guards]
        tests += [f'! _ondeck_has {shlex.quote(key)} "$@"' for key in keys]
        tests.append("_ondeck_up")
        assign = "".join(f"{name}={shlex.quote(str(value))} " for name, value in env.items())
        flags = "".join(shlex.quote(a) + " " for a in args)
        lines += [
            f"function {adapter.name} {{",
            f"  if {' && '.join(tests)}; then",
            f'    {assign}command {adapter.name} {flags}"$@"',
            "  else",
            f'    command {adapter.name} "$@"',
            "  fi",
            "}",
        ]
    return "\n".join(lines) + "\n"


def _powershell_launcher(port: int, adapters: list) -> str:
    lines = [
        "function _OndeckUp {",
        "  $client = New-Object System.Net.Sockets.TcpClient",
        f"  try {{ return ($client.ConnectAsync('127.0.0.1', {port}).Wait(200) -and $client.Connected) }}",
        "  catch { return $false }",
        "  finally { $client.Dispose() }",
        "}",
        "function _OndeckHas([string]$Key, [object[]]$Arguments) {",
        "  foreach ($a in $Arguments) { if (\"$a\" -like \"*$Key=*\") { return $true } }",
        "  return $false",
        "}",
        "function _OndeckExe([string]$Name) {",
        "  (Get-Command $Name -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source",
        "}",
    ]
    for adapter in adapters:
        env, guards, args, keys = _pointing(adapter, port)
        if not env and not args:
            continue
        tests = [f"-not $env:{name}" for name in guards]
        tests += [f"-not (_OndeckHas {_ps(key)} $args)" for key in keys]
        tests.append("(_OndeckUp)")
        flags = "".join(_ps(a) + " " for a in args)
        names = ", ".join(_ps(name) for name in env)
        lines += [
            f"function {adapter.name} {{",
            f"  $exe = _OndeckExe {_ps(adapter.name)}",
            f"  if ({' -and '.join(tests)}) {{",
        ]
        if env:
            lines += [
                "    $saved = @{}",
                f"    foreach ($n in @({names})) {{ $saved[$n] = [Environment]::GetEnvironmentVariable($n) }}",
                "    try {",
            ]
            lines += [f"      $env:{name} = {_ps(value)}" for name, value in env.items()]
            lines += [
                f"      & $exe {flags}@args",
                "    } finally {",
                "      foreach ($n in $saved.Keys) { [Environment]::SetEnvironmentVariable($n, $saved[$n]) }",
                "    }",
            ]
        else:
            lines.append(f"    & $exe {flags}@args")
        lines += [
            "  } else {",
            "    & $exe @args",
            "  }",
            "}",
        ]
    return "\n".join(lines) + "\n"


def launcher_text(shell: str, port: int, adapters: list | None = None) -> str:
    """The shell launcher: a function per adapter (`claude`, `codex`) that points the agent at ondeck only while
    127.0.0.1:<port> answers, and otherwise opens it directly. What each sets comes from the adapter's `launcher`;
    what the person already set wins. The agent runs by its real binary, never by the function again."""
    if shell not in SHELLS:
        raise ValueError(f"no launcher for {shell!r}: one of {', '.join(SHELLS)}")
    adapters = default_adapters() if adapters is None else adapters
    head = [
        f"{MARK} {__version__}: the shell launcher for {shell}, written by `ondeck setup` (which rewrites it).",
        f"# The agents go through ondeck only while it answers on 127.0.0.1:{port}; otherwise they open directly.",
    ]
    body = _powershell_launcher(port, adapters) if shell == "powershell" else _posix_launcher(shell, port, adapters)
    return "\n".join(head) + "\n" + body


def _config_port(path: Path) -> int:
    try:
        return load_config(path).port
    except ConfigError:
        return DEFAULT_PORT


# --- installing: the user service --------------------------------------------------------------------------------

SERVICE_LABEL = "io.github.ondeck"  # the LaunchAgent's label on macOS
SERVICE_NAME = "ondeck"  # the systemd user unit on Linux, the Run value on Windows
RUN_KEY = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run"  # a user's own: no administrator needed
SERVICE_ACTIONS = ("install", "uninstall", "start", "stop", "restart", "status")


def service_command(host: Host, config_path: Path) -> tuple:
    """(the command the service runs, whether it is the fallback). Always a stable executable, never the path inside
    the virtual environment of `uv tool` or pipx, so an upgrade does not break the service: ~/.local/bin first, then
    the PATH; with neither, this Python running this very file (and `doctor` says so). On Windows the windowless
    `ondeckw`, so no console stays open."""
    names = ("ondeckw.exe", "ondeck.exe") if host.system == "windows" else ("ondeck",)
    tail = ["run", "--config", str(config_path)]
    for name in names:
        candidate = host.home / ".local" / "bin" / name
        if candidate.is_file():
            return [str(candidate)] + tail, False
    for name in names:
        found = host.which(name[:-4] if name.endswith(".exe") else name)
        if found:
            return [found] + tail, False
    python = Path(sys.executable)
    if host.system == "windows" and (python.parent / "pythonw.exe").is_file():
        python = python.parent / "pythonw.exe"
    return [str(python), str(Path(__file__).resolve())] + tail, True


_LABEL = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]*")


def check_label(label: str) -> str:
    """A service label becomes a file name, a launchctl target, a systemd unit and a registry value: letters,
    digits, dots, underscores and hyphens, not starting with a hyphen and not only dots."""
    if not _LABEL.fullmatch(label) or not label.strip("."):
        raise ValueError(f"a service label is letters, digits, dots, underscores and hyphens: {label!r}")
    return label


def service_label(host: Host, label: str | None = None) -> str:
    return check_label(label) if label else (SERVICE_LABEL if host.system == "darwin" else SERVICE_NAME)


def service_file(host: Host, label: str | None = None) -> Path | None:
    """Where the service is written: a LaunchAgent, a systemd user unit, or None (a registry value on Windows)."""
    name = service_label(host, label)
    if host.system == "darwin":
        return host.home / "Library" / "LaunchAgents" / f"{name}.plist"
    if host.system == "linux":
        base = Path(host.env.get("XDG_CONFIG_HOME") or host.home / ".config")
        return base / "systemd" / "user" / f"{name}.service"
    return None


def service_installed(host: Host, label: str | None = None) -> bool:
    if host.system == "windows":
        return host.run(["reg", "query", RUN_KEY, "/v", service_label(host, label)])[0] == 0
    return service_file(host, label).is_file()


def _systemd_quote(arg: str) -> str:
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def service_text(host: Host, argv: list, state_dir: Path, label: str | None = None) -> str:
    """The LaunchAgent, the systemd unit, or (Windows) the command line of the Run value."""
    if host.system == "darwin":
        log = str(state_dir / "ondeck.log")
        return plistlib.dumps({"Label": service_label(host, label), "ProgramArguments": argv, "RunAtLoad": True,
                               "KeepAlive": True, "StandardOutPath": log, "StandardErrorPath": log}).decode()
    if host.system == "linux":
        return ("[Unit]\n"
                "Description=ondeck, a local account proxy for coding agents\n"
                "\n"
                "[Service]\n"
                f"ExecStart={' '.join(_systemd_quote(a) for a in argv)}\n"
                "Restart=on-failure\n"
                "RestartSec=5\n"
                "\n"
                "[Install]\n"
                "WantedBy=default.target\n")
    return subprocess.list2cmdline(argv)


def running_ondeck(port: int, timeout: float = 2.0) -> dict | None:
    """What answers /_ondeck on 127.0.0.1:<port>: None when nothing does, {} when something that is not ondeck does,
    and ondeck's status otherwise. Straight to loopback, never through an HTTP proxy of the environment."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", "/_ondeck")
        answer = connection.getresponse()
        body = answer.read(1 << 20)
    except (OSError, http.client.HTTPException):
        return None
    finally:
        connection.close()
    try:
        data = json.loads(body)
    except ValueError:
        return {}
    return data if answer.status == 200 and isinstance(data, dict) and isinstance(data.get("version"), str) else {}


def _config_state(path: Path) -> tuple:
    """(port, state folder) of a config, with the defaults when it cannot be read."""
    try:
        config = load_config(path)
    except ConfigError:
        return DEFAULT_PORT, path.parent
    return config.port, config.state_dir


def _system(host: Host, argv: list, quiet: bool = False) -> bool:
    code, out = host.run(argv)
    if code != 0 and not quiet:
        print(f"{' '.join(argv[:2])} failed ({code}){': ' + out.strip() if out.strip() else ''}")
    return code == 0


def _windows_start(host: Host, argv: list, port: int) -> bool:
    if running_ondeck(port):
        print(f"ondeck already answers on 127.0.0.1:{port}")
        return True
    host.run(argv, detach=True)
    print("started ondeck in the background")
    return True


PIDFILE = "ondeck.pid"  # in the state folder, written by `ondeck run`: the only place a stop takes a pid from
_IMAGES = re.compile(r"(ondeckw?|pythonw?[0-9.]*)\.exe", re.IGNORECASE)


def _windows_process(host: Host, pid: int) -> list:
    """[owner, image name, command line] of a process, or [] when there is none."""
    script = (f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}'; if ($p) {{ "
              "$o = Invoke-CimMethod -InputObject $p -MethodName GetOwner; "
              "($o.Domain + '\\' + $o.User); $p.Name; $p.CommandLine }")
    code, out = host.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script])
    lines = [x.strip() for x in out.splitlines() if x.strip()]
    return lines[:3] if code == 0 and len(lines) >= 3 else []


def windows_argv(line: str) -> list:
    """A command line split as Windows programs split it (CommandLineToArgvW): the program name up to the first
    blank or between quotes, with no escapes; after it, backslashes escape only a quote (2n+1 of them before a quote
    are n and a literal quote, 2n are n and the quote opens or closes), and "" inside quotes is one quote."""
    args, i, n = [], 0, len(line)
    while i < n and line[i] in " \t":
        i += 1
    if i >= n:
        return args
    if line[i] == '"':
        end = line.find('"', i + 1)
        end = n if end < 0 else end
        args.append(line[i + 1:end])
        i = end + 1
    else:
        end = i
        while end < n and line[end] not in " \t":
            end += 1
        args.append(line[i:end])
        i = end
    while True:
        while i < n and line[i] in " \t":
            i += 1
        if i >= n:
            return args
        arg, quoted = [], False
        while i < n and (quoted or line[i] not in " \t"):
            c = line[i]
            if c == "\\":
                end = i
                while end < n and line[end] == "\\":
                    end += 1
                count = end - i
                if end < n and line[end] == '"':
                    arg.append("\\" * (count // 2))
                    if count % 2:
                        arg.append('"')
                        end += 1
                else:
                    arg.append("\\" * count)
                i = end
            elif c == '"':
                if quoted and i + 1 < n and line[i + 1] == '"':
                    arg.append('"')
                    i += 2
                else:
                    quoted = not quoted
                    i += 1
            else:
                arg.append(c)
                i += 1
        args.append("".join(arg))


_ONDECK_SCRIPTS = frozenset({"ondeck", "ondeckw", "ondeck.exe", "ondeckw.exe", "ondeck.py"})
_PYTHON = re.compile(r"pythonw?[0-9.]*(\.exe)?", re.IGNORECASE)


def _ondeck_arguments(argv: list) -> list | None:
    """The arguments ondeck itself got, from a process's argv: after `ondeck(w)`, or after Python's script (an
    ondeck executable or ondeck.py) or `-m ondeck`; None when the process is not ondeck."""
    if not argv:
        return None
    first = ntpath.basename(argv[0]).lower()
    if first in _ONDECK_SCRIPTS - {"ondeck.py"}:
        return argv[1:]
    if _PYTHON.fullmatch(first):
        rest = argv[1:]
        if rest[:2] == ["-m", "ondeck"]:
            return rest[2:]
        if rest and ntpath.basename(rest[0]).lower() in _ONDECK_SCRIPTS:
            return rest[1:]
    return None


def _serves(arguments: list, config_path: Path) -> bool:
    """`run` is the subcommand and `--config` names this very config."""
    if not arguments or arguments[0] != "run":
        return False
    named, i = None, 1
    while i < len(arguments):
        if arguments[i] == "--config" and i + 1 < len(arguments):
            named = arguments[i + 1]
            i += 2
            continue
        if arguments[i].startswith("--config="):
            named = arguments[i][len("--config="):]
        i += 1
    def same(path):
        return ntpath.normcase(ntpath.normpath(str(path)))
    return named is not None and same(named) == same(config_path)


def _not_this_ondeck(host: Host, found: list, config_path: Path) -> str | None:
    """Why a process is not this user's ondeck serving this config, or None when it is."""
    owner, image, command = found
    domain, user = owner.rpartition("\\")[0], owner.rpartition("\\")[2]
    my_domain, my_user = host.user()
    if user.lower() != my_user.lower() or (domain and my_domain and domain.lower() != my_domain.lower()):
        return "another user's process"
    if not _IMAGES.fullmatch(image):
        return f"the program is {image}"
    if not _serves(_ondeck_arguments(windows_argv(command)) or [], config_path):
        return "not ondeck running with this config"
    return None


def _windows_stop(host: Host, config_path: Path, state_dir: Path) -> bool:
    """Stops this ondeck by the pid in its pidfile, and only after checking that the pid is this user's ondeck
    serving this config. A pid from anywhere else (the network included) is never used."""
    pidfile = state_dir / PIDFILE
    try:
        text = pidfile.read_text(encoding="utf-8").strip()
    except OSError:
        print(f"ondeck is not running (no {host.show(pidfile)})")
        return True
    if not re.fullmatch(r"[0-9]{1,10}", text):
        print(f"{host.show(pidfile)} does not hold a pid; nothing killed")
        return False
    pid = int(text)
    found = _windows_process(host, pid)
    if not found:
        print(f"pid {pid} in {host.show(pidfile)} is no longer running; nothing killed")
        with contextlib.suppress(OSError):
            pidfile.unlink()
        return True
    why = _not_this_ondeck(host, found, config_path)
    if why:
        print(f"pid {pid} in {host.show(pidfile)} is not this ondeck ({why}); nothing killed")
        return False
    if not _system(host, ["taskkill", "/PID", str(pid), "/F"]):
        return False
    with contextlib.suppress(OSError):
        pidfile.unlink()
    return True


def _wait_closed(port: int, seconds: float = 5.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end and running_ondeck(port, timeout=0.2) is not None:
        time.sleep(0.1)


def _status(host: Host, label: str | None, port: int) -> int:
    name = service_label(host, label)
    path = service_file(host, label)
    if service_installed(host, label):
        print(f"service: installed ({host.show(path) if path else RUN_KEY + chr(92) + name})")
    else:
        print("service: not installed (`ondeck service install`)")
    if host.system == "darwin":
        print("launchd: " + ("loaded" if _system(host, ["launchctl", "print", f"gui/{host.uid}/{name}"], quiet=True)
                             else "not loaded"))
    elif host.system == "linux":
        out = host.run(["systemctl", "--user", "is-active", f"{name}.service"])[1].strip()
        print(f"systemd: {out or 'unknown'}")
    found = running_ondeck(port)
    if found:
        print(f"ondeck {found['version']} answers on 127.0.0.1:{port}")
        return 0
    print(f"nothing answers on 127.0.0.1:{port}" if found is None
          else f"something that is not ondeck answers on 127.0.0.1:{port}")
    return 1


def service(host: Host, action: str, config_path: Path, label: str | None = None) -> int:
    """Installs, removes, starts, stops, restarts or shows the user service; 0 when every system command did its
    part. Every system command goes through `host.run`."""
    if action not in SERVICE_ACTIONS:
        raise ValueError(f"no service action {action!r}")
    port, state_dir = _config_state(config_path)
    name = service_label(host, label)
    path = service_file(host, label)
    argv, _ = service_command(host, config_path)
    if action == "status":
        return _status(host, label, port)
    if action == "install":
        text = service_text(host, argv, state_dir, label)
        if host.system == "windows":
            done = _system(host, ["reg", "add", RUN_KEY, "/v", name, "/t", "REG_SZ", "/d", text, "/f"])
            done = done and _windows_start(host, argv, port)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            state_dir.mkdir(parents=True, exist_ok=True)
            _write_atomic(path, text)
            os.chmod(str(path), 0o644)
            if host.system == "darwin":
                host.run(["launchctl", "bootout", f"gui/{host.uid}/{name}"])  # a former one, if any
                done = _system(host, ["launchctl", "bootstrap", f"gui/{host.uid}", str(path)])
            else:
                done = (_system(host, ["systemctl", "--user", "daemon-reload"])
                        and _system(host, ["systemctl", "--user", "enable", "--now", f"{name}.service"]))
        print(f"service: {'installed' if done else 'written, not started'} "
              f"({host.show(path) if path else RUN_KEY + chr(92) + name})")
        return 0 if done else 1
    if not service_installed(host, label):
        if action == "uninstall":
            print("service: not installed, nothing to remove")
            return 0
        print("service: not installed; run `ondeck service install` first")
        return 1
    if host.system == "darwin":
        target = f"gui/{host.uid}/{name}"
        if action == "uninstall":
            host.run(["launchctl", "bootout", target])  # fails when it is not loaded, and that is fine
            path.unlink()
            done = True
        else:
            done = _system(host, {"start": ["launchctl", "bootstrap", f"gui/{host.uid}", str(path)],
                                  "stop": ["launchctl", "bootout", target],
                                  "restart": ["launchctl", "kickstart", "-k", target]}[action])
    elif host.system == "linux":
        unit = f"{name}.service"
        if action == "uninstall":
            host.run(["systemctl", "--user", "disable", "--now", unit])
            path.unlink()
            done = _system(host, ["systemctl", "--user", "daemon-reload"])
        else:
            done = _system(host, ["systemctl", "--user", action, unit])
    else:
        if action == "uninstall":
            stopped = _windows_stop(host, config_path, state_dir)
            done = _system(host, ["reg", "delete", RUN_KEY, "/v", name, "/f"]) and stopped
        elif action == "start":
            done = _windows_start(host, argv, port)
        elif action == "stop":
            done = _windows_stop(host, config_path, state_dir)
        else:
            done = _windows_stop(host, config_path, state_dir)
            _wait_closed(port)
            done = done and _windows_start(host, argv, port)
    print(f"service: {action} {'done' if done else 'failed'}")
    return 0 if done else 1


# --- installing: the launcher's files and the shell's startup line -------------------------------------------------


def detect_shell(host: Host) -> str | None:
    if host.system == "windows":
        return "powershell"
    name = Path(host.env.get("SHELL") or "").name
    return name if name in ("zsh", "bash") else None


def startup_file(host: Host, shell: str) -> Path:
    """The file each shell reads when it starts: ~/.zshrc, ~/.bashrc (~/.bash_profile on macOS, whose terminals
    open login shells), or the PowerShell profile."""
    if shell == "zsh":
        return Path(host.env.get("ZDOTDIR") or host.home) / ".zshrc"
    if shell == "bash":
        return host.home / (".bash_profile" if host.system == "darwin" else ".bashrc")
    folder = "PowerShell" if host.which("pwsh") else "WindowsPowerShell"
    return host.home / "Documents" / folder / "Microsoft.PowerShell_profile.ps1"


def startup_files(host: Host) -> list:
    """Every startup file a line of ondeck may be in."""
    return [Path(host.env.get("ZDOTDIR") or host.home) / ".zshrc", host.home / ".bashrc", host.home / ".bash_profile",
            host.home / "Documents" / "PowerShell" / "Microsoft.PowerShell_profile.ps1",
            host.home / "Documents" / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1"]


def launcher_file(host: Host, shell: str) -> Path:
    return host.config_dir() / SHELL_FILES[shell]


def source_line(host: Host, shell: str) -> str:
    path = str(launcher_file(host, shell))
    if shell == "powershell":
        return f"if (Test-Path {_ps(path)}) {{ . {_ps(path)} }}  {LINE_MARK}"
    return f"[ -f {shlex.quote(path)} ] && . {shlex.quote(path)}  {LINE_MARK}"


def _ours(host: Host, line: str) -> bool:
    """A line ondeck wrote: exactly the source line of one of the shells, nothing that only looks like it."""
    return line.rstrip() in {source_line(host, shell) for shell in SHELLS}


def _real(path: Path) -> Path:
    """The file a startup file is, through any links: ondeck edits that file and never replaces a link."""
    return Path(os.path.realpath(str(path)))


def has_source_line(host: Host, shell: str) -> bool:
    try:
        text = startup_file(host, shell).read_text(encoding="utf-8")
    except OSError:
        return False
    return any(x.rstrip() == source_line(host, shell) for x in text.splitlines())


PROBE = "ondeck-probe"  # the start of each line the shell answers with, among whatever its startup files print


def _probe_script(shell: str, names: list) -> str:
    words = " ".join(names)
    if shell == "zsh":
        return (f"for n in {words}; do k=$(whence -w $n); k=${{k##*: }}; o=0; "
                f"if [[ $k == function && \"$(functions $n)\" == *_ondeck_up* ]]; then o=1; fi; "
                f"print -r -- \"{PROBE} $n $k $o\"; done")
    return (f"for n in {words}; do k=$(type -t $n); o=0; "
            f"if [ \"$k\" = function ] && [[ \"$(declare -f $n)\" == *_ondeck_up* ]]; then o=1; fi; "
            f"echo \"{PROBE} $n ${{k:-none}} $o\"; done")


def other_launchers(host: Host, shell: str) -> dict | None:
    """{agent: "alias" or "function"} for each agent the person's interactive shell already defines by something
    that is not ondeck's own launcher; None when the shell could not be asked. Loaded after another launcher,
    ondeck's function would replace it with the bare command, so setup must not add its line then."""
    names = [a.name for a in default_adapters()]
    code, out = host.run([shell, "-ic", _probe_script(shell, names)], timeout=5, new_session=True)
    seen = {}
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[0] == PROBE and parts[1] in names:
            seen[parts[1]] = (parts[2], parts[3] == "1")
    if not seen:
        return None
    return {name: kind for name, (kind, ours) in seen.items() if kind in ("alias", "function") and not ours}


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def backup(path: Path) -> Path | None:
    """A copy next to the file, `<name>.bak-<date>`, before ondeck changes it; never over another backup."""
    if not path.exists():
        return None
    base = path.with_name(f"{path.name}.bak-{_stamp()}")
    target, n = base, 1
    while target.exists():
        n += 1
        target = base.with_name(f"{base.name}-{n}")
    shutil.copy2(str(path), str(target))
    return target


def write_launchers(host: Host, port: int) -> list:
    """Writes the launcher of every shell to the config folder; gives the files it changed."""
    changed = []
    for shell in SHELLS:
        path = launcher_file(host, shell)
        text = launcher_text(shell, port)
        try:
            if path.read_text(encoding="utf-8") == text:
                continue
        except OSError:
            pass
        _write_atomic(path, text)
        os.chmod(str(path), 0o644)
        changed.append(path)
    return changed


def add_source_line(host: Host, shell: str) -> bool:
    """Adds the marked `source` line to the shell's startup file, once; True when it added it."""
    if has_source_line(host, shell):
        return False
    path = startup_file(host, shell)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        text = ""
    backup(path)
    real = _real(path)
    real.parent.mkdir(parents=True, exist_ok=True)
    with real.open("a", encoding="utf-8") as out:  # appends in place: the link, the mode and the owner stay
        out.write(("" if not text or text.endswith("\n") else "\n") + source_line(host, shell) + "\n")
    return True


# --- installing: the doctor ---------------------------------------------------------------------------------------

TESTED = {"claude": "2.1.332", "codex": "0.156.1"}  # the agent versions this release was tested with
TOKEN_SOON = 86400  # a queue token that ends within this many seconds is worth a line
_VERSION = re.compile(r"(\d+(?:\.\d+)*)(?:[.-]?(dev|a|b|rc)(\d*))?")
_PHASES = {"dev": 0, "a": 1, "b": 2, "rc": 3}


def version_key(text: str) -> tuple | None:
    """A version as releases order: 0.1.0.dev0 < 0.1.0a1 < 0.1.0rc1 < 0.1.0 < 0.1.1."""
    found = _VERSION.match(text or "")
    if not found:
        return None
    release = tuple(int(x) for x in found.group(1).split("."))
    release += (0,) * (6 - len(release))
    phase = _PHASES[found.group(2)] if found.group(2) else 4
    return release + (phase, int(found.group(3) or 0))


def _agent_version(host: Host, adapter, command: str | None) -> tuple:
    """(exit code, version or None) of `<agent> --version`, with a short time limit."""
    code, out = host.run([command or adapter.name, "--version"], timeout=5)
    found = re.search(r"\d+\.\d+\.\d+", out or "")
    return code, found.group(0) if found else None


def doctor_checks(host: Host, config_path: Path, label: str | None = None) -> list:
    """[(level, text)], level "ok", "warn" or "fail". Never a token, a header or an e-mail."""
    found = []
    say = found.append
    try:
        config = load_config(config_path)
    except ConfigError as error:
        config = None
        say(("fail", f"config: {error}; `ondeck setup` writes one"))
    port = config.port if config else DEFAULT_PORT
    if config:
        say(("ok", f"config: {host.show(config_path)} reads"))
        for provider, index in config.dropped:
            say(("warn", f"{provider} queue: item {index + 1} cannot be read and is left out"))
        for name, section in config.providers.items():
            adapter = make_adapter(name, section)
            if not section.queue:
                say(("warn", f"{name} queue is empty: ondeck has no account to move to"))
            for seat in section.queue:
                shown = host.show(seat.dir)
                if not seat.dir.is_dir():
                    say(("fail", f"{name} queue: {shown} does not exist"))
                elif not adapter.logged_in(seat.dir):
                    say(("warn", f"{name} queue: {shown} has no login; log in with "
                                 f"`{adapter.config_env}={shown} {adapter.name}`"))
                else:
                    say(("ok", f"{name} queue: {shown} is logged in"))
                    end = adapter.token_end(seat.dir) if hasattr(adapter, "token_end") else None
                    if end is not None and end < time.time() + TOKEN_SOON:
                        state = "has ended" if end <= time.time() else f"ends in {int(end - time.time()) // 3600} h"
                        say(("warn", f"{name} queue: the token in {shown} {state}; "
                                     f"run `{adapter.name}` once in this folder"))
    running = running_ondeck(port) if config else False  # with no config, no port worth asking
    if running is False:
        pass
    elif running is None:
        say(("warn", f"nothing answers on 127.0.0.1:{port}; `ondeck service start`"))
    elif not running:
        say(("fail", f"something that is not ondeck answers on 127.0.0.1:{port}"))
    else:
        theirs, mine = version_key(running["version"]), version_key(__version__)
        if theirs is not None and mine is not None and theirs < mine:
            say(("warn", f"ondeck {running['version']} answers on 127.0.0.1:{port}, older than the installed "
                         f"{__version__}; `ondeck service restart`"))
        else:
            say(("ok", f"ondeck {running['version']} answers on 127.0.0.1:{port}"))
    if service_installed(host, label):
        path = service_file(host, label)
        say(("ok", f"service installed ({host.show(path) if path else RUN_KEY})"))
    else:
        say(("warn", "service not installed; `ondeck service install`"))
    if service_command(host, config_path)[1]:
        say(("warn", "no stable `ondeck` executable: the service runs this Python and this file; "
                     f"`uv tool install {INSTALL_SOURCE}` gives it one"))
    shell = detect_shell(host)
    if shell is None:
        say(("warn", f"shell {host.env.get('SHELL') or '(unknown)'}: add the launcher by hand "
                     "(`ondeck shell zsh|bash|powershell`)"))
    else:
        path = launcher_file(host, shell)
        try:
            current = path.read_text(encoding="utf-8") == launcher_text(shell, port)
            say(("ok", f"launcher {host.show(path)} is up to date") if current
                else ("warn", f"launcher {host.show(path)} is out of date; `ondeck setup` rewrites it"))
        except OSError:
            say(("warn", f"launcher {host.show(path)} is not written; `ondeck setup` writes it"))
        rc = startup_file(host, shell)
        say(("ok", f"{host.show(rc)} sources the launcher") if has_source_line(host, shell)
            else ("warn", f"{host.show(rc)} does not source the launcher; `ondeck setup` adds the line"))
        if shell in ("zsh", "bash"):
            others = other_launchers(host, shell)
            if others is None:
                say(("warn", f"could not ask {shell} whether claude or codex are already defined"))
            elif not others:
                say(("ok", f"{shell} has no other claude or codex launcher"))
            for name, kind in sorted((others or {}).items()):
                say(("warn", f"{name} is already defined in {shell} ({kind}); loaded after it, ondeck's launcher "
                             "replaces it with the bare command"))
    configured = config.providers if config else {}
    for adapter in default_adapters():
        tested = TESTED.get(adapter.name)
        section = configured.get(adapter.name)
        command = section.command if section and os.path.isfile(section.command) else None
        code, version = _agent_version(host, adapter, command)
        title = getattr(adapter, "title", adapter.name)
        if code == 127:
            say(("warn" if section else "ok", f"{title}: not installed"))
        elif code == 124:
            say(("warn", f"{title}: `{adapter.name} --version` did not answer in 5 s"))
        elif version is None:
            say(("warn", f"{title}: cannot read its version"))
        elif tested and version != tested:
            say(("warn", f"{title} {version}: this ondeck was tested with {tested}"))
        else:
            say(("ok", f"{title} {version}"))
    return found


def doctor(host: Host, config_path: Path, label: str | None = None) -> int:
    found = doctor_checks(host, config_path, label)
    for level, text in found:
        print(f"{level:<5}{text}")
    return 1 if any(level == "fail" for level, _ in found) else 0


# --- installing: setup and uninstall ------------------------------------------------------------------------------


def discover(host: Host, adapters: list | None = None) -> dict:
    """{provider: [queue folders]}: the siblings of each agent's main folder in the home (`~/.claude*`,
    `~/.codex*`) and the folder its variable names (CLAUDE_CONFIG_DIR, CODEX_HOME), each kept only when the adapter
    sees a login in it, in name order. The main folder is the session's own login and never enters a queue."""
    adapters = default_adapters() if adapters is None else adapters
    try:
        entries = list(host.home.iterdir())
    except OSError:
        entries = []
    found = {}
    for adapter in adapters:
        main = host.home / adapter.home_dir
        seen = [e for e in entries if e.name.startswith(adapter.home_dir) and e != main and e.is_dir()]
        named = host.env.get(adapter.config_env)
        if named:
            folder = host.expand(named)
            if folder != main and folder not in seen:
                seen.append(folder)
        keep = sorted((f for f in seen if f.is_dir() and adapter.logged_in(f)), key=lambda f: (f.name, str(f)))
        if keep:
            found[adapter.name] = keep
    return found


def _queue_dirs(host: Host, queue: list) -> set:
    dirs = set()
    for item in queue:
        folder = item.get("dir") if isinstance(item, dict) else item
        if isinstance(folder, str) and folder:
            dirs.add(host.expand(folder))
    return dirs


def setup(host: Host, config_path: Path | None = None, yes: bool = False, port: int | None = None,
          label: str | None = None) -> int:
    """Finds the logged-in folders, writes or grows the config, installs the service, writes the launcher and its
    line, and ends with the doctor. Asks before each write; `yes` answers yes to all, and with no terminal and no
    `yes` nothing is written, only said."""
    path = Path(config_path) if config_path else host.config_path()

    def confirm(what: str) -> bool:
        if yes:
            print(f"{what}: yes")
            return True
        if not host.tty:
            print(f"would {what} (no terminal and no --yes: nothing written)")
            return False
        return host.ask(f"{what[0].upper()}{what[1:]}? [y/N] ").strip().lower() in ("y", "yes")

    found = discover(host)
    for name, folders in found.items():
        print(f"found {name}: {', '.join(host.show(f) for f in folders)}")
    existed = path.exists()
    data: dict = {}
    if existed:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            print(f"cannot read {host.show(path)} as a JSON object; fix it or move it away (setup leaves it as it is)")
            return 1
    elif not found:
        print("no logged-in reserve folder found; log one in first, for example:")
        for adapter in default_adapters():
            print(f"  {adapter.config_env}=~/{adapter.home_dir}-b {adapter.name}")
        return 1
    added = []
    for name, folders in found.items():
        section = data.get(name, {"queue": []})
        if not isinstance(section, dict) or not isinstance(section.get("queue", []), list):
            print(f"config: `{name}` is not a section setup can grow; left as it is")
            continue
        queue = section.setdefault("queue", [])
        present = _queue_dirs(host, queue)
        for folder in folders:
            if folder not in present:
                queue.append({"dir": host.show(folder) if host.own_home() else str(folder)})
                added.append((name, folder))
        data[name] = section
    if not existed and port is not None:
        data = {"port": port, **data}
    elif existed and port is not None and data.get("port", DEFAULT_PORT) != port:
        print(f"config: keeps its port {data.get('port', DEFAULT_PORT)} (--port is only for a new config)")
    if added or not existed:
        new = {(name, folder) for name, folder in added}
        print("proposed queue: every folder in it becomes a reserve account. Check that each one is a reserve "
              "account of yours, and not a folder another tool uses for a different profile:")
        for name in PROVIDERS:
            section = data.get(name)
            queue = section.get("queue") if isinstance(section, dict) else None
            if not isinstance(queue, list):
                continue
            shown = []
            for item in queue:
                folder = item.get("dir") if isinstance(item, dict) else item
                if isinstance(folder, str) and folder:
                    full = host.expand(folder)
                    shown.append(host.show(full) + (" (new)" if (name, full) in new else ""))
            print(f"  {name}: {', '.join(shown) or '(empty)'}")
        if confirm(f"write this queue to {host.show(path)}"):
            kept = backup(path) if existed else None
            if kept:
                print(f"config: the former one is in {host.show(kept)}")
            _write_atomic(path, json.dumps(data, indent=2) + "\n")
    else:
        print(f"config: {host.show(path)} already has every folder found")
    port_now = data.get("port", DEFAULT_PORT)
    port_now = port_now if isinstance(port_now, int) and not isinstance(port_now, bool) else DEFAULT_PORT

    unit = service_file(host, label)
    argv, _ = service_command(host, path)
    _, state_dir = _config_state(path)
    current = (unit is not None and unit.is_file()
               and unit.read_text(encoding="utf-8") == service_text(host, argv, state_dir, label))
    if current:
        print(f"service: installed ({host.show(unit)})")
    else:
        where = host.show(unit) if unit else RUN_KEY + chr(92) + service_label(host, label)
        if confirm(f"install the service ({where})"):
            service(host, "install", path, label)

    shell = detect_shell(host)
    stale = [launcher_file(host, s) for s in SHELLS if not _same(launcher_file(host, s), launcher_text(s, port_now))]
    line = shell is not None and not has_source_line(host, shell)
    if line and shell in ("zsh", "bash"):
        others = other_launchers(host, shell)
        if others is None:
            print(f"launcher: could not ask {shell} whether claude or codex are already defined (it gave no answer "
                  f"in 5 s), so not adding the line to {host.show(startup_file(host, shell))}: it would replace a "
                  "launcher of yours. Once you have checked that `claude` and `codex` are not functions or aliases "
                  "of yours, add this line to it yourself:")
            print(f"  {source_line(host, shell)}")
            line = False
        elif others:
            for name, kind in sorted(others.items()):
                print(f"launcher: {name} is already defined in {shell} ({kind}); ondeck's launcher, loaded after "
                      "it, would replace it with the bare command")
            print(f"launcher: not adding the line to {host.show(startup_file(host, shell))}. Make your own launcher "
                  f"point the agent at 127.0.0.1:{port_now} only while ondeck answers (`ondeck shell {shell}` "
                  "shows how), or remove it and run `ondeck setup` again")
            line = False
    if stale or line:
        what = "write the shell launcher (" + ", ".join(host.show(f) for f in stale) + ")" if stale else ""
        if line:
            what += (" and " if what else "") + f"add a line to {host.show(startup_file(host, shell))}"
        if confirm(what):
            write_launchers(host, port_now)
            if line:
                add_source_line(host, shell)
                print(f"launcher: open a new shell, or run `. {host.show(launcher_file(host, shell))}`")
    else:
        print("launcher: up to date")
    if shell is None:
        print(f"launcher: your shell ({host.env.get('SHELL') or 'unknown'}) is not zsh or bash; source "
              f"{host.show(launcher_file(host, 'bash'))} or {host.show(launcher_file(host, 'zsh'))} from its "
              "startup file, if it reads them")
    print("doctor:")
    return doctor(host, path, label)


def _same(path: Path, text: str) -> bool:
    try:
        return path.read_text(encoding="utf-8") == text
    except OSError:
        return False


def _aside(path: Path) -> Path:
    """Moves a file to `<name>.bak-<date>` next to it, never over another one."""
    base = path.with_name(f"{path.name}.bak-{_stamp()}")
    target, n = base, 1
    while target.exists():
        n += 1
        target = base.with_name(f"{base.name}-{n}")
    path.replace(target)
    return target


def uninstall(host: Host, config_path: Path | None = None, label: str | None = None) -> int:
    """Takes out the service, the marked lines of the shells' startup files and the launcher files, each with a
    backup. The config and the state stay, and the output says where."""
    path = Path(config_path) if config_path else host.config_path()
    code = service(host, "uninstall", path, label)
    for rc in startup_files(host):
        try:
            text = rc.read_text(encoding="utf-8")
        except OSError:
            continue
        lines = text.splitlines(keepends=True)
        if not any(_ours(host, x) for x in lines):
            continue
        kept = backup(rc)
        with _real(rc).open("w", encoding="utf-8") as out:  # in place: the link, the mode and the owner stay
            out.write("".join(x for x in lines if not _ours(host, x)))
        print(f"removed the ondeck line from {host.show(rc)} (the former file is in {host.show(kept)})")
    for shell in SHELLS:
        launcher = launcher_file(host, shell)
        if launcher.exists():
            print(f"removed {host.show(launcher)} (kept as {host.show(_aside(launcher))})")
    _, state_dir = _config_state(path)
    print(f"kept: the config {host.show(path)} and the state in {host.show(state_dir)}; remove them by hand if you "
          "want them gone")
    return code


# --- the command line -----------------------------------------------------------------------------------------

def run(config_path: Path) -> int:
    try:
        config = load_config(config_path)
    except ConfigError as error:
        print(f"ondeck: {error}", file=sys.stderr)
        return 2
    try:
        server = create_server(config)
    except OSError as error:
        print(f"ondeck: cannot listen on 127.0.0.1:{config.port}: {error.strerror or type(error).__name__}",
              file=sys.stderr)
        return 1
    proxy = server.proxy
    for provider, index in config.dropped:
        proxy.note(event="queue_item_dropped", provider=provider, index=index)
    proxy.load_extensions()
    proxy.note(event="started", port=server.server_port, version=__version__, providers=sorted(proxy.providers))
    proxy.start_background()
    pidfile = config.state_dir / PIDFILE
    try:
        _write_atomic(pidfile, f"{os.getpid()}\n")
    except OSError:
        pidfile = None
    with contextlib.suppress(ValueError, OSError, AttributeError):
        signal.signal(signal.SIGTERM, _interrupt)  # a service stop: end as Ctrl-C does, pidfile and all
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        proxy.stop.set()
        server.server_close()
        if pidfile is not None:
            with contextlib.suppress(OSError):
                if pidfile.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    pidfile.unlink()
    return 0


def _interrupt(*_):
    raise KeyboardInterrupt


def status(config_path: Path) -> int:
    try:
        config = load_config(config_path)
    except ConfigError as error:
        print(f"ondeck: {error}", file=sys.stderr)
        return 2
    url = f"http://127.0.0.1:{config.port}/_ondeck"
    try:
        with urllib.request.urlopen(url, timeout=5) as answer:
            data = json.loads(answer.read())
    except (OSError, ValueError, urllib.error.URLError):
        print(f"ondeck is not running on 127.0.0.1:{config.port}", file=sys.stderr)
        return 1
    print(json.dumps(data, indent=2, sort_keys=True))
    return 0


def _label_argument(text: str) -> str:
    try:
        return check_label(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ondeck", description="a local account proxy for coding agents")
    sub = parser.add_subparsers(dest="command")
    for name, text in (("run", "run the proxy"), ("status", "show what the running proxy knows")):
        command = sub.add_parser(name, help=text)
        command.add_argument("--config", type=Path, default=None, help="the config file (default: %(default)s)")
    sub.add_parser("version", help="print the version")
    shell = sub.add_parser("shell", help="print the shell launcher")
    shell.add_argument("shell", choices=SHELLS)
    service_ = sub.add_parser("service", help="install, remove, start, stop, restart or show the user service")
    service_.add_argument("action", choices=SERVICE_ACTIONS)
    service_.add_argument("--label", type=_label_argument, default=None,
                          help="the service's name (default: io.github.ondeck on macOS, ondeck elsewhere)")
    doctor_ = sub.add_parser("doctor", help="check the install: one line per check")
    setup_ = sub.add_parser("setup", help="find your logged-in folders and install ondeck for them")
    setup_.add_argument("--yes", action="store_true", help="answer yes to every question")
    setup_.add_argument("--port", type=int, default=None, help="the port of a new config (default: 4130)")
    uninstall_ = sub.add_parser("uninstall", help="take out the service and the launcher (the config stays)")
    for command in (setup_, uninstall_):
        command.add_argument("--label", type=_label_argument, default=None, help="the service's name")
    for command in (shell, service_, doctor_, setup_, uninstall_):
        command.add_argument("--config", type=Path, default=None, help="the config file")
        command.add_argument("--home", type=Path, default=None, help="act on this home folder (default: yours)")
    args, _ = parser.parse_known_args(sys.argv[1:] if argv is None else argv)
    if args.command == "version":
        print(__version__)
        return 0
    if args.command in ("run", "status"):
        path = args.config or default_config_path()
        return run(path) if args.command == "run" else status(path)
    host = Host(home=getattr(args, "home", None))
    path = getattr(args, "config", None) or host.config_path()
    if args.command == "shell":
        sys.stdout.write(launcher_text(args.shell, _config_port(path)))
        return 0
    if args.command == "service":
        return service(host, args.action, path, args.label)
    if args.command == "doctor":
        return doctor(host, path)
    if args.command == "setup":
        return setup(host, path, yes=args.yes, port=args.port, label=args.label)
    if args.command == "uninstall":
        return uninstall(host, path, args.label)
    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
