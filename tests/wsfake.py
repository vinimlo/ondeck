"""A WebSocket upstream and a WebSocket client on raw loopback sockets, for the tunnel tests. No library: the
handshake carries a real Sec-WebSocket-Accept, and frames are built and read by hand."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
TEXT, BINARY, CONTINUATION, CLOSE, PING, PONG = 1, 2, 0, 8, 9, 10
RESET = 4_000_000_000
MAIN_TOKEN, MAIN_ACCOUNT = "fake-token-main", "acc-fake-main"
B_TOKEN, B_ACCOUNT = "fake-token-b", "acc-fake-b"
C_TOKEN, C_ACCOUNT = "fake-token-c", "acc-fake-c"


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1(key.encode() + GUID).digest()).decode()


def _xor(data: bytes, key: bytes) -> bytes:
    if not data:
        return data
    repeated = (key * (len(data) // 4 + 1))[:len(data)]
    return (int.from_bytes(data, "big") ^ int.from_bytes(repeated, "big")).to_bytes(len(data), "big")


def frame(opcode: int, payload: bytes = b"", fin: bool = True, mask: bool = False, rsv1: bool = False) -> bytes:
    first = (0x80 if fin else 0) | (0x40 if rsv1 else 0) | opcode
    bit = 0x80 if mask else 0
    n = len(payload)
    if n < 126:
        head = bytes([first, bit | n])
    elif n < 65536:
        head = bytes([first, bit | 126]) + struct.pack(">H", n)
    else:
        head = bytes([first, bit | 127]) + struct.pack(">Q", n)
    if not mask:
        return head + payload
    key = os.urandom(4)
    return head + key + _xor(payload, key)


def text(message, mask: bool = False) -> bytes:
    return frame(TEXT, json.dumps(message).encode(), mask=mask)


class Wire:
    """A socket read by HTTP head and by frame, keeping every byte read after the head."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buf = b""
        self.raw = bytearray()  # every byte of frames read so far

    def _more(self) -> bool:
        try:
            data = self.sock.recv(65536)
        except OSError:
            return False
        if not data:
            return False
        self.buf += data
        return True

    def head(self):
        while b"\r\n\r\n" not in self.buf:
            if not self._more():
                return None
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        headers = []
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers.append((name.strip(), value.strip()))
        return lines[0], headers

    def exactly(self, n: int):
        while len(self.buf) < n:
            if not self._more():
                return None
        data, self.buf = self.buf[:n], self.buf[n:]
        self.raw += data
        return data

    def frame(self):
        """(fin, rsv1, opcode, payload unmasked, the frame's raw bytes), or None at the end of the stream."""
        start = len(self.raw)
        head = self.exactly(2)
        if head is None:
            return None
        n = head[1] & 0x7F
        if n == 126:
            ext = self.exactly(2)
            n = None if ext is None else struct.unpack(">H", ext)[0]
        elif n == 127:
            ext = self.exactly(8)
            n = None if ext is None else struct.unpack(">Q", ext)[0]
        if n is None:
            return None
        key = self.exactly(4) if head[1] & 0x80 else None
        payload = self.exactly(n)
        if payload is None or (head[1] & 0x80 and key is None):
            return None
        if key:
            payload = _xor(payload, key)
        return bool(head[0] & 0x80), bool(head[0] & 0x40), head[0] & 0x0F, payload, bytes(self.raw[start:])


def rate_limits(used: float = 13, limit_reached: bool = False, reset_at: int = RESET, window: int = 10080):
    return {"type": "codex.rate_limits",
            "rate_limits": {"allowed": not limit_reached, "limit_reached": limit_reached,
                            "primary": {"used_percent": used, "window_minutes": window, "reset_at": reset_at,
                                        "reset_after_seconds": 3600},
                            "secondary": None}}


def answer(word: str = "ok"):
    """The messages of one small response, as the Responses API streams them."""
    item = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": word, "annotations": []}]}
    usage = {"input_tokens": 10, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 1,
             "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 11}
    return [{"type": "response.created", "response": {"id": "resp_1", "status": "in_progress"}},
            {"type": "response.output_item.added", "output_index": 0,
             "item": {**item, "status": "in_progress", "content": []}},
            {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0, "content_index": 0,
             "delta": word},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": {"id": "resp_1", "status": "completed", "output": [item],
                                                        "usage": usage}}]


class Connection:
    """One upgraded connection the upstream accepted: what came in, and a way to send."""

    def __init__(self, sock, path, headers):
        self.sock, self.path, self.headers = sock, path, headers
        self.messages = []  # the client's text messages, decoded
        self.frames = []  # (opcode, payload) of every frame the client sent
        self.wire = None
        self.closed = threading.Event()

    def header(self, name):
        values = [v for k, v in self.headers if k.lower() == name.lower()]
        return values[0] if values else None

    def names(self):
        return [k.lower() for k, _ in self.headers]

    @property
    def account(self):
        return self.header("chatgpt-account-id")

    @property
    def raw(self) -> bytes:
        return bytes(self.wire.raw) if self.wire else b""

    def send(self, data: bytes) -> None:
        self.sock.sendall(data)

    def send_messages(self, messages) -> None:
        for message in messages:
            self.send(text(message))


def ok_mode(used: float = 13):
    def respond(conn, message):
        conn.send_messages([rate_limits(used)] + answer())
    return respond


def limit_mode(conn, message):
    conn.send_messages([rate_limits(100, limit_reached=True)])


def error_mode(conn, message):
    conn.send_messages([{"type": "error", "status": 429,
                         "error": {"type": "usage_limit_reached", "message": "The usage limit has been reached",
                                   "resets_at": RESET}}])


class FakeWSUpstream:
    """Where the provider's backend stands, on loopback. An upgrade gets a 101 and then, for each text message of
    the client, what `modes[account]` sends (by chatgpt-account-id; default: rate limits and a short answer). A
    plain request gets `http_answer` (status, headers, body) and the connection closes."""

    def __init__(self):
        self.connections = []
        self.http = []  # (method, path, headers, body) of plain requests
        self.modes = {}
        self.handshakes = {}  # account -> (status, headers, body) answered instead of the 101
        self.http_answer = (200, {"content-type": "application/json"}, b'{"models": []}')
        self.server = socket.socket()
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(32)
        self.port = self.server.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.stopped = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.stopped:
            try:
                sock, _ = self.server.accept()
            except OSError:
                return
            sock.settimeout(20)
            threading.Thread(target=self._serve, args=(sock,), daemon=True).start()

    def _serve(self, sock):
        try:
            self._serve_one(sock)
        except OSError:
            pass
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _serve_one(self, sock):
        wire = Wire(sock)
        got = wire.head()
        if got is None:
            return
        line, headers = got
        method, path = line.split(" ")[:2]
        lower = {k.lower(): v for k, v in headers}
        if "websocket" not in lower.get("upgrade", "").lower():
            size = int(lower.get("content-length") or 0)
            body = wire.exactly(size) if size else b""
            self.http.append((method, path, headers, body))
            status, extra, payload = self.http_answer
            if callable(payload):
                status, extra, payload = payload(method, path, headers, body)
            head = f"HTTP/1.1 {status} X\r\n" + "".join(f"{k}: {v}\r\n" for k, v in extra.items())
            sock.sendall((head + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n").encode() + payload)
            return
        conn = Connection(sock, path, headers)
        conn.wire = Wire(sock)
        conn.wire.buf, wire.buf = wire.buf, b""
        self.connections.append(conn)
        refused = self.handshakes.get(conn.account)
        if refused:
            status, extra, payload = refused
            head = f"HTTP/1.1 {status} X\r\n" + "".join(f"{k}: {v}\r\n" for k, v in extra.items())
            sock.sendall((head + f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n").encode() + payload)
            conn.closed.set()
            return
        sock.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept_key(lower.get('sec-websocket-key', ''))}\r\n"
                      "x-codex-turn-state: fake\r\n\r\n").encode())
        try:
            while True:
                got = conn.wire.frame()
                if got is None:
                    return
                fin, _, opcode, payload, _ = got
                conn.frames.append((opcode, payload))
                if opcode == CLOSE:
                    conn.send(frame(CLOSE, payload))
                    return
                if opcode == PING:
                    conn.send(frame(PONG, payload))
                    continue
                if opcode == TEXT and fin:
                    message = json.loads(payload)
                    conn.messages.append(message)
                    mode = self.modes.get(conn.account, ok_mode())
                    mode(conn, message)
        finally:
            conn.closed.set()

    def stop(self):
        self.stopped = True
        try:
            self.server.close()
        except OSError:
            pass
        for conn in self.connections:
            try:
                conn.sock.close()
            except OSError:
                pass


class FakeWSClient:
    """A client that behaves as Codex does: one socket for the session's turns, and when the socket closes with no
    answer, a new connection that sends the whole request again."""

    def __init__(self, port, path="/codex/backend-api/codex/responses", token=MAIN_TOKEN, account=MAIN_ACCOUNT,
                 session="0e0e0e0e-1111-4222-8333-444444444444", headers=None):
        self.port, self.path = port, path
        self.headers = [("Host", f"127.0.0.1:{port}"), ("Upgrade", "websocket"), ("Connection", "Upgrade"),
                        ("Sec-WebSocket-Version", "13"),
                        ("Sec-WebSocket-Extensions", "permessage-deflate; client_max_window_bits"),
                        ("openai-beta", "responses_websockets=test-value")]
        if token is not None:
            self.headers.append(("Authorization", f"Bearer {token}"))
        if account is not None:
            self.headers.append(("chatgpt-account-id", account))
        if session is not None:
            self.headers.append(("session-id", session))
        self.headers += list(headers or [])
        self.sock = None
        self.wire = None
        self.connections = 0
        self.sent = []  # the raw bytes sent on each connection after its handshake
        self.statuses = []
        self.frames = []  # (fin, rsv1, opcode, payload, raw) of every frame received
        self.messages = []

    def connect(self):
        self.close()
        self.sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        head = f"GET {self.path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in self.headers)
        self.sock.sendall((head + f"Sec-WebSocket-Key: {key}\r\n\r\n").encode())
        self.wire = Wire(self.sock)
        got = self.wire.head()
        self.connections += 1
        self.sent.append(bytearray())
        if got is None:
            self.statuses.append(None)
            return None, []
        line, headers = got
        status = int(line.split(" ")[1])
        self.statuses.append(status)
        self.response_headers = headers
        if status == 101:
            expected = accept_key(key)
            assert dict((k.lower(), v) for k, v in headers).get("sec-websocket-accept") == expected
        return status, headers

    def send(self, data: bytes) -> None:
        self.sent[-1] += data
        self.sock.sendall(data)

    def read(self):
        got = self.wire.frame()
        if got is not None:
            self.frames.append(got)
        return got

    def turn(self, message, until="response.completed", tries=3):
        """Sends `message` and reads until a message of type `until`; on a socket closed before it, reconnects and
        sends the whole message again. The messages of this turn."""
        seen = []
        for _ in range(tries):
            if self.sock is None:
                status, _ = self.connect()
                if status != 101:
                    return seen
            self.send(text(message, mask=True))
            while True:
                got = self.read()
                if got is None:
                    self.close()
                    break
                fin, rsv1, opcode, payload, _ = got
                if opcode == TEXT and fin and not rsv1:
                    try:
                        decoded = json.loads(payload)
                    except ValueError:
                        continue
                    if not isinstance(decoded, dict):
                        continue
                    seen.append(decoded)
                    self.messages.append(decoded)
                    if decoded.get("type") in (until, "error"):
                        return seen
            time.sleep(0.05)
        return seen

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None


class FakeCodexCredential:
    """A queue folder's Codex login, injected."""

    def __init__(self, token=B_TOKEN, account=B_ACCOUNT):
        self.token, self.account = token, account
        self.refreshed = 0

    def headers(self):
        return {"authorization": f"Bearer {self.token}", "chatgpt-account-id": self.account}

    def refresh(self, seen=None):
        self.refreshed += 1


def jwt(claims: dict) -> str:
    """A token shaped like a JWT, built at run time; its signature is no signature."""
    def part(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'none'})}.{part(claims)}.fake-signature"


def codex_home(folder, token=None, account=B_ACCOUNT, exp=None):
    """A CODEX_HOME with a fake login: auth.json with an access token (a fake JWT) and an account id."""
    folder.mkdir(parents=True, exist_ok=True)
    access = token if token is not None else jwt({"exp": exp if exp is not None else int(time.time()) + 86400})
    (folder / "auth.json").write_text(json.dumps({"tokens": {"access_token": access, "account_id": account}}))
    return folder
