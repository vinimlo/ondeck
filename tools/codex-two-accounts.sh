#!/usr/bin/env bash
# The two-account check of ondeck's Codex adapter, for the report the README asks for.
#
#     tools/codex-two-accounts.sh <CODEX_HOME of account B> [<CODEX_HOME of account A>]
#
# Account A is the session's own login (default: $CODEX_HOME, else ~/.codex); B is a second CODEX_HOME logged into
# another ChatGPT account. The script checks that the two accounts differ, starts the real `ondeck run` on a free
# loopback port with the queue [B], and runs one one-word `codex exec --ephemeral` on A through it. Between ondeck
# and the backend sits a small relay that plays "account A runs out": on A's first socket, after Codex's warm-up,
# it answers the next message with a limit_reached of its own instead of passing it on. ondeck then closes Codex's
# socket, Codex reconnects and sends the whole request again, and that request goes out on account B.
#
# It prints routes, statuses, counts and account hashes, never a token or an account id. Everything it starts lives
# in a temporary folder and stops at the end. Environment: CODEX (the codex executable, default `codex`), PYTHON
# (default `python3`), ONDECK_CHECK_UPSTREAM (default https://chatgpt.com; only to dry-run against a stand-in).
set -euo pipefail

if [ $# -lt 1 ] || [ $# -gt 2 ]; then
  echo "usage: $0 <CODEX_HOME of account B> [<CODEX_HOME of account A>]" >&2
  exit 2
fi
B=$1
A=${2:-${CODEX_HOME:-$HOME/.codex}}
here=$(cd "$(dirname "$0")" && pwd)
repo=$(dirname "$here")
codex=${CODEX:-codex}
python=${PYTHON:-python3}
upstream=${ONDECK_CHECK_UPSTREAM:-https://chatgpt.com}
work=$(mktemp -d "${TMPDIR:-/tmp}/ondeck-two-accounts.XXXXXX")
pids=""
cleanup() {
  for pid in $pids; do kill "$pid" 2>/dev/null || true; done
  wait 2>/dev/null || true
  rm -rf "$work"
}
trap cleanup EXIT

echo "== the accounts"
"$python" -I - "$A" "$B" <<'PY'
import base64, hashlib, json, sys, time
def login(folder):
    try:
        tokens = json.load(open(folder + "/auth.json"))["tokens"]
        return tokens["account_id"], tokens["access_token"]
    except (OSError, ValueError, KeyError, TypeError):
        sys.exit(f"no ChatGPT login in {folder}/auth.json (run `codex` there and log in)")
def hours(token):
    try:
        part = token.split(".")[1]
        return round((json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["exp"] - time.time()) / 3600, 1)
    except (IndexError, ValueError, KeyError, TypeError):
        return "?"
mark = lambda value: hashlib.sha256(value.encode()).hexdigest()[:8]
(a, ta), (b, tb) = login(sys.argv[1]), login(sys.argv[2])
print(f"A #{mark(a)} (token: {hours(ta)} h left)   B #{mark(b)} (token: {hours(tb)} h left)")
if a == b:
    sys.exit("A and B are the same account: log B into another ChatGPT account")
PY

cat > "$work/relay.py" <<'PY'
"""Between ondeck and the backend: passes everything, and plays 'account A runs out' once."""
import hashlib, http.client, json, socket, ssl, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

work, upstream, home_a = sys.argv[1], urlsplit(sys.argv[2]), sys.argv[3]
ACCOUNT_A = json.load(open(home_a + "/auth.json"))["tokens"]["account_id"]
HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "te", "trailer", "upgrade", "host",
       "content-length"}
LOCK, CUT = threading.Lock(), []
LIMIT = {"type": "codex.rate_limits", "rate_limits": {
    "allowed": False, "limit_reached": True, "secondary": None,
    "primary": {"used_percent": 100, "window_minutes": 10080, "reset_at": int(time.time()) + 3600,
                "reset_after_seconds": 3600}}}

def mark(value):
    return "#" + hashlib.sha256(value.encode()).hexdigest()[:8] if value else "-"

def log(**line):
    with LOCK, open(work + "/relay.jsonl", "a") as out:
        out.write(json.dumps(line) + "\n")

def connect():
    port = upstream.port or (443 if upstream.scheme == "https" else 80)
    sock = socket.create_connection((upstream.hostname, port), timeout=60)
    if upstream.scheme == "https":
        sock = ssl.create_default_context().wrap_socket(sock, server_hostname=upstream.hostname)
    return sock

def text_frame(message):
    data = json.dumps(message).encode()
    head = bytes([0x81, len(data)]) if len(data) < 126 else bytes([0x81, 126]) + len(data).to_bytes(2, "big")
    return head + data

class Relay(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def pairs(self):
        return [(k, v) for k, v in self.headers.items() if k.lower() not in HOP]

    def serve(self):
        if "websocket" in (self.headers.get("upgrade") or "").lower():
            return self.tunnel()
        size = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(size) if size else None
        kind = http.client.HTTPSConnection if upstream.scheme == "https" else http.client.HTTPConnection
        conn = kind(upstream.netloc, timeout=120)
        conn.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", upstream.netloc)
        for k, v in self.pairs():
            conn.putheader(k, v)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        answer = conn.getresponse()
        data = answer.read()
        log(kind="http", method=self.command, path=self.path.split("?")[0], status=answer.status,
            account=mark(self.headers.get("chatgpt-account-id")))
        self.send_response(answer.status)
        for k, v in answer.getheaders():
            if k.lower() not in HOP:
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        conn.close()

    def tunnel(self):
        account = self.headers.get("chatgpt-account-id") or ""
        with LOCK:
            cut_here = account == ACCOUNT_A and not CUT
            if cut_here:
                CUT.append(False)
        up = connect()
        lines = [f"GET {self.path} HTTP/1.1", f"Host: {upstream.netloc}", "Connection: Upgrade",
                 "Upgrade: " + self.headers.get("upgrade", "websocket")] + [f"{k}: {v}" for k, v in self.pairs()]
        up.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = up.recv(65536)
            if not chunk:
                break
            head += chunk
        status = head.split(b" ", 2)[1].decode() if head.count(b" ") >= 2 else "?"
        client = self.connection
        client.sendall(head)
        line = {"kind": "ws", "path": self.path.split("?")[0], "status": status, "account": mark(account),
                "client_messages": 0, "cut": False}
        self.close_connection = True
        if status != "101":
            log(**line)
            up.close()
            return
        def down():
            try:
                while True:
                    data = up.recv(65536)
                    if not data:
                        break
                    client.sendall(data)
            except OSError:
                pass
        threading.Thread(target=down, daemon=True).start()
        buf = b""
        try:
            while True:
                data = client.recv(65536)
                if not data:
                    break
                buf += data
                while len(buf) >= 2:
                    n, at = buf[1] & 0x7F, 2
                    if n == 126:
                        if len(buf) < 4:
                            break
                        n, at = int.from_bytes(buf[2:4], "big"), 4
                    elif n == 127:
                        if len(buf) < 10:
                            break
                        n, at = int.from_bytes(buf[2:10], "big"), 10
                    at += 4 if buf[1] & 0x80 else 0
                    if len(buf) < at + n:
                        break
                    frame, buf = buf[:at + n], buf[at + n:]
                    if frame[0] & 0x0F in (1, 2):
                        line["client_messages"] += 1
                        if cut_here and line["client_messages"] == 2:  # after the warm-up: A "runs out"
                            line["cut"] = True
                            CUT[0] = True
                            client.sendall(text_frame(LIMIT))
                            raise ConnectionAbortedError
                    up.sendall(frame)
        except OSError:
            pass
        finally:
            log(**line)
            up.close()

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = serve

server = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
open(work + "/relay.port", "w").write(str(server.server_port))
server.serve_forever()
PY

"$python" -I "$work/relay.py" "$work" "$upstream" "$A" 2>"$work/relay.err" &
pids="$pids $!"
port=$("$python" -I - <<'PY'
import socket
s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()
PY
)
for _ in $(seq 50); do [ -s "$work/relay.port" ] && break; sleep 0.1; done
relay=$(cat "$work/relay.port")
"$python" -I - "$work/config.json" "$port" "$work/state" "$B" "http://127.0.0.1:$relay" <<'PY'
import json, sys
path, port, state, b, upstream = sys.argv[1:]
json.dump({"port": int(port), "state_dir": state, "codex": {"queue": [{"dir": b}], "upstream": upstream}},
          open(path, "w"))
PY
"$python" -I "$repo/ondeck.py" run --config "$work/config.json" 2>"$work/ondeck.err" &
pids="$pids $!"
"$python" -I - "$port" <<'PY'
import sys, time, urllib.request
for _ in range(100):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/_ondeck", timeout=1).read()
        break
    except OSError:
        time.sleep(0.1)
else:
    sys.exit("ondeck did not start")
PY

echo "== codex: $("$codex" --version 2>/dev/null || echo '?'), ondeck: $("$python" -I "$repo/ondeck.py" version)"
set +e
CODEX_HOME="$A" "$codex" exec --ephemeral --skip-git-repo-check \
  -c "openai_base_url=\"http://127.0.0.1:$port/codex/backend-api/codex\"" "Reply with the single word: ok." \
  </dev/null >"$work/codex.out" 2>"$work/codex.err"
status=$?
set -e
echo "exit: $status"
echo "answer: $(tail -n 1 "$work/codex.out" | cut -c1-80)"
grep -E '^(ERROR|warning):' "$work/codex.err" | sort | uniq -c | cut -c1-160 || true

echo "== what crossed the relay (A #hash first)"
"$python" -I - "$work" <<'PY'
import json, os, sys
work = sys.argv[1]
lines = [json.loads(x) for x in open(work + "/relay.jsonl")] if os.path.exists(work + "/relay.jsonl") else []
for x in lines:
    extra = f" client messages {x['client_messages']}" + (" (cut here: A ran out)" if x["cut"] else "") \
        if x["kind"] == "ws" else ""
    print(f"{x['kind']:4} {x.get('method', 'GET'):4} {x['path']} -> {x['status']} account {x['account']}{extra}")
diary = [json.loads(x) for x in open(work + "/state/diary.jsonl")] if os.path.exists(work + "/state/diary.jsonl") else []
print("ondeck diary:", ", ".join(x["event"] + (f"({x['swap']})" if x.get("swap") else "") for x in diary) or "(empty)")
ws = [x for x in lines if x["kind"] == "ws"]
cut = any(x["cut"] for x in ws)
after = ws[[x["cut"] for x in ws].index(True) + 1:] if cut else []
picked = any(x["status"] == "101" and x["account"] != ws[0]["account"] for x in after)
print("verdict:", "B picked up the reconnection" if cut and picked else
      "the cut happened but B did not answer a reconnection" if cut else "no cut happened (no warm-up on A?)")
PY
