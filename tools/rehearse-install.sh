#!/usr/bin/env bash
# Install rehearsal, Linux only: `uv tool install` of this tree into a temporary HOME, `ondeck setup --yes` with two
# fake logged-in queue folders, the doctor, and `ondeck uninstall`. systemctl is a fake first on the PATH that only
# writes its line down, so the real systemd is never touched; neither is the real HOME. The fake Codex token is
# built at run time. Everything is removed at the end.
#
#     tools/rehearse-install.sh
set -euo pipefail

if [ "$(uname -s)" != Linux ]; then
  echo "rehearse-install: Linux only (the service here is a systemd user unit)"
  exit 0
fi
ROOT=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
H="$T/home"
mkdir -p "$H" "$T/fakebin"

cat > "$T/fakebin/systemctl" <<EOF
#!/bin/sh
echo "systemctl \$*" >> "$T/systemctl.log"
if [ "\$2" = is-active ]; then echo inactive; exit 3; fi
exit 0
EOF
chmod +x "$T/fakebin/systemctl"

export UV_CACHE_DIR="${UV_CACHE_DIR:-$HOME/.cache/uv}"
export PATH="$T/fakebin:$PATH"
export HOME="$H" SHELL=/bin/bash
unset XDG_CONFIG_HOME ZDOTDIR CLAUDE_CONFIG_DIR CODEX_HOME ANTHROPIC_BASE_URL _CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL
if [ "$(command -v systemctl)" != "$T/fakebin/systemctl" ]; then
  echo "rehearse-install: the fake systemctl is not first on the PATH; stopping"
  exit 1
fi

python3 - "$H" <<'EOF'
import base64, json, sys, time
from pathlib import Path
home = Path(sys.argv[1])
for name in (".claude", ".claude-b"):
    (home / name).mkdir()
    (home / name / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "b@example.com"}}))
def part(data):
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()
token = f"{part({'alg': 'none'})}.{part({'exp': int(time.time()) + 10 * 86400})}.fake-signature"
(home / ".codex-b").mkdir()
(home / ".codex-b" / "auth.json").write_text(json.dumps({"tokens": {"access_token": token, "account_id": "acc-fake"}}))
EOF
# ~/.bashrc is a link into a dotfiles folder, 0600, with a line of the person's own that ends in "# ondeck"
mkdir -p "$H/dotfiles"
echo "alias od='ondeck status'  # ondeck" > "$H/dotfiles/bashrc"
chmod 600 "$H/dotfiles/bashrc"
ln -s "$H/dotfiles/bashrc" "$H/.bashrc"
PORT=$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')

UV_TOOL_DIR="$T/uv-tools" UV_TOOL_BIN_DIR="$H/.local/bin" uv tool install --quiet "$ROOT"
echo "== installed: $(ls "$H/.local/bin" | tr '\n' ' ')"

show() { sed "s#$H#<home>#g"; }
echo "== ondeck setup --yes --port $PORT"
set +e
"$H/.local/bin/ondeck" setup --yes --home "$H" --port "$PORT" 2>&1 | show
setup_code=${PIPESTATUS[0]}
set -e
echo "== setup exit: $setup_code"
echo "== ~/.config/systemd/user/ondeck.service"; show < "$H/.config/systemd/user/ondeck.service"
echo "== ~/.config/ondeck/config.json ($(stat -c %a "$H/.config/ondeck/config.json"))"; show < "$H/.config/ondeck/config.json"
echo "== ~/.config/ondeck/shell.bash"; show < "$H/.config/ondeck/shell.bash"
echo "== ~/.bashrc ($([ -L "$H/.bashrc" ] && echo "a link" || echo "NOT a link"), mode $(stat -L -c %a "$H/.bashrc"))"; show < "$H/.bashrc"
echo "== the system commands"; show < "$T/systemctl.log"
echo "== ondeck doctor"
set +e
"$H/.local/bin/ondeck" doctor --home "$H" 2>&1 | show
doctor_code=${PIPESTATUS[0]}
set -e
echo "== doctor exit: $doctor_code"
echo "== ondeck uninstall"
"$H/.local/bin/ondeck" uninstall --home "$H" 2>&1 | show
echo "== ~/.bashrc after uninstall: $([ -L "$H/.bashrc" ] && echo "still a link" || echo "NOT a link"), mode $(stat -L -c %a "$H/.bashrc"), $(wc -l < "$H/.bashrc") line(s); unit file: $([ -e "$H/.config/systemd/user/ondeck.service" ] && echo present || echo gone)"
show < "$H/dotfiles/bashrc"
if [ ! -L "$H/.bashrc" ] || [ "$(stat -L -c %a "$H/.bashrc")" != 600 ] \
   || [ "$(cat "$H/dotfiles/bashrc")" != "alias od='ondeck status'  # ondeck" ]; then
  echo "rehearse-install: FAIL (the startup file was not given back as it was)"
  exit 1
fi
if [ "$setup_code" != 0 ] || [ "$doctor_code" != 0 ]; then
  echo "rehearse-install: FAIL (a check failed)"
  exit 1
fi
echo "rehearse-install: ok"
