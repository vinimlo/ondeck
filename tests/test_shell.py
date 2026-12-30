"""The shell launcher: `claude` and `codex` go through ondeck only while its port answers. The text of each shell,
and the bash and zsh launchers run for real against fake agents on the PATH."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

import ondeck

CODEX_FLAG = 'openai_base_url="http://127.0.0.1:{port}/codex/backend-api/codex"'


class FakeAdapter:
    name = "fake"

    def launcher(self, port):
        return {"env": {"FAKE_URL": f"http://127.0.0.1:{port}/fake"}, "args": ["--via", f"fake_base={port}"]}


@pytest.mark.parametrize("shell", ["zsh", "bash", "powershell"])
def test_the_launcher_names_the_port_and_both_agents(shell):
    text = ondeck.launcher_text(shell, 4999)
    assert text.startswith("# ondeck ") and ondeck.__version__ in text.splitlines()[0]
    assert "4999" in text and "http://127.0.0.1:4999" in text
    assert "_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL" in text
    assert CODEX_FLAG.format(port=4999) in text
    assert "4130" not in text


@pytest.mark.parametrize("shell", ["zsh", "bash"])
def test_the_posix_launchers_call_the_real_binary(shell):
    text = ondeck.launcher_text(shell, 4999)
    assert "function claude {" in text and "function codex {" in text
    assert 'command claude "$@"' in text and 'command codex "$@"' in text


def test_zsh_probes_with_ztcp_and_bash_with_dev_tcp():
    assert "ztcp 127.0.0.1 4999" in ondeck.launcher_text("zsh", 4999)
    bash = ondeck.launcher_text("bash", 4999)
    assert "/dev/tcp/127.0.0.1/4999" in bash and "timeout" in bash


def test_powershell_probes_with_a_tcp_client_and_a_short_wait():
    text = ondeck.launcher_text("powershell", 4999)
    assert "System.Net.Sockets.TcpClient" in text and "Wait(200)" in text
    assert "function claude" in text and "function codex" in text
    assert "-CommandType Application" in text


@pytest.mark.parametrize("shell", ["zsh", "bash", "powershell"])
def test_a_new_adapter_enters_the_launcher_without_touching_it(shell):
    text = ondeck.launcher_text(shell, 4999, adapters=[FakeAdapter()])
    assert "function fake" in text and "FAKE_URL" in text and "http://127.0.0.1:4999/fake" in text
    assert "fake_base" in text and "claude" not in text


def test_an_unknown_shell_is_refused():
    with pytest.raises(ValueError):
        ondeck.launcher_text("fish", 4999)


def test_ondeck_shell_prints_the_launcher_with_the_config_port(tmp_path, isolated, capsys):
    config = tmp_path / "config.json"
    config.write_text('{"port": 4777, "claude": {"queue": []}}')
    assert ondeck.main(["shell", "bash", "--config", str(config), "--home", str(isolated)]) == 0
    assert capsys.readouterr().out == ondeck.launcher_text("bash", 4777)


def test_ondeck_shell_without_a_config_uses_the_default_port(isolated, capsys):
    assert ondeck.main(["shell", "zsh", "--home", str(isolated)]) == 0
    assert capsys.readouterr().out == ondeck.launcher_text("zsh", ondeck.DEFAULT_PORT)


# --- the launchers, run for real ------------------------------------------------------------------------------

AGENT = """#!/bin/sh
{
  printf 'ANTHROPIC_BASE_URL=%s\\n' "${ANTHROPIC_BASE_URL-}"
  printf 'ASSUME=%s\\n' "${_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL-}"
  for a in "$@"; do printf 'ARG=%s\\n' "$a"; done
} > "$AGENT_OUT/$(basename "$0")"
"""


# What `claude.cmd` is on Windows, where a file with no extension is found on the PATH but cannot run.
AGENT_CMD = """@echo off
(
echo ANTHROPIC_BASE_URL=%ANTHROPIC_BASE_URL%
echo ARG=%1
) > "%AGENT_OUT%\\claude"
"""


def find_shell(name):
    """The shell a person sources the launcher in, or None. On Windows `bash` by name is System32's, which opens WSL:
    the one meant here comes with Git."""
    if os.name != "nt" or name != "bash":
        return shutil.which(name)
    git = shutil.which("git")
    return next((str(p / "bin" / "bash.exe") for p in Path(git).parents if (p / "bin" / "bash.exe").is_file()),
                None) if git else None


FOUND = {name: find_shell(name) for name in ("bash", "zsh")}
ARGV = {"bash": [FOUND["bash"], "--norc", "--noprofile", "-c"], "zsh": [FOUND["zsh"], "-f", "-c"]}


def write_script(path, text):
    """In bytes: text mode ends each line in CRLF on Windows, and a shell reads the CR as part of the line."""
    path.write_bytes(text.encode("utf-8"))


def open_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(8)
    return s, s.getsockname()[1]


def closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def run_launcher(tmp_path, shell, port, line, env=None):
    """Sources the launcher of `shell` and runs `line` in it, with fake `claude` and `codex` first on the PATH;
    gives what each fake agent received, and the shell's own output."""
    bin_dir, out = tmp_path / "bin", tmp_path / "out"
    bin_dir.mkdir(exist_ok=True)
    out.mkdir(exist_ok=True)
    for name in ("claude", "codex"):
        write_script(bin_dir / name, AGENT)
        (bin_dir / name).chmod(0o755)
    launcher = tmp_path / f"launcher.{shell}"
    write_script(launcher, ondeck.launcher_text(shell, port))
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "_CLAUDE_CODE_"))}
    clean.update(PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", AGENT_OUT=out.as_posix(),
                 HOME=str(tmp_path), **(env or {}))
    done = subprocess.run(ARGV[shell] + [f". '{launcher.as_posix()}'; {line}"], env=clean, capture_output=True,
                          text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    seen = {}
    for name in ("claude", "codex"):
        path = out / name
        if path.exists():
            lines = path.read_text().splitlines()
            seen[name] = {"env": dict(x.split("=", 1) for x in lines if not x.startswith("ARG=")),
                          "args": [x[4:] for x in lines if x.startswith("ARG=")]}
    return seen, done.stdout


SHELLS = [pytest.param(s, marks=pytest.mark.skipif(FOUND[s] is None, reason=f"no {s} here"))
          for s in ("bash", "zsh")]


@pytest.mark.parametrize("shell", SHELLS)
def test_with_the_port_open_both_agents_go_through_ondeck(tmp_path, shell):
    listener, port = open_port()
    try:
        seen, out = run_launcher(tmp_path, shell, port,
                                 'claude a "b c"; codex exec hi; echo "after=${ANTHROPIC_BASE_URL-}"')
    finally:
        listener.close()
    assert seen["claude"] == {"env": {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}", "ASSUME": "1"},
                              "args": ["a", "b c"]}
    assert seen["codex"]["args"] == ["-c", CODEX_FLAG.format(port=port), "exec", "hi"]
    assert seen["codex"]["env"]["ANTHROPIC_BASE_URL"] == ""
    assert out.strip() == "after="  # only for the agent's process


@pytest.mark.parametrize("shell", SHELLS)
def test_with_the_port_closed_both_agents_open_directly(tmp_path, shell):
    seen, _ = run_launcher(tmp_path, shell, closed_port(), 'claude a "b c"; codex exec hi')
    assert seen["claude"] == {"env": {"ANTHROPIC_BASE_URL": "", "ASSUME": ""}, "args": ["a", "b c"]}
    assert seen["codex"]["args"] == ["exec", "hi"]


@pytest.mark.parametrize("shell", SHELLS)
def test_what_the_person_already_set_wins(tmp_path, shell):
    listener, port = open_port()
    try:
        seen, _ = run_launcher(tmp_path, shell, port,
                               "claude x; codex -c 'openai_base_url=\"https://example.com\"' exec hi",
                               env={"ANTHROPIC_BASE_URL": "https://example.com"})
    finally:
        listener.close()
    assert seen["claude"] == {"env": {"ANTHROPIC_BASE_URL": "https://example.com", "ASSUME": ""}, "args": ["x"]}
    assert seen["codex"]["args"] == ["-c", 'openai_base_url="https://example.com"', "exec", "hi"]


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="no pwsh here")
def test_the_powershell_launcher_runs(tmp_path):
    listener, port = open_port()
    try:
        bin_dir, out = tmp_path / "bin", tmp_path / "out"
        bin_dir.mkdir()
        out.mkdir()
        if os.name == "nt":
            (bin_dir / "claude.cmd").write_text(AGENT_CMD)
        else:
            (bin_dir / "claude").write_text(AGENT)
            (bin_dir / "claude").chmod(0o755)
        launcher = tmp_path / "launcher.ps1"
        launcher.write_text(ondeck.launcher_text("powershell", port))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "_CLAUDE_CODE_"))}
        env.update(PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", AGENT_OUT=str(out), HOME=str(tmp_path))
        done = subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command",
                               f". '{launcher}'; claude a; \"after=$env:ANTHROPIC_BASE_URL\""],
                              env=env, capture_output=True, text=True, timeout=60)
    finally:
        listener.close()
    assert done.returncode == 0, done.stderr
    assert (out / "claude").exists(), done.stderr or done.stdout  # pwsh gives 0 for a command that never ran
    lines = (out / "claude").read_text().splitlines()
    assert f"ANTHROPIC_BASE_URL=http://127.0.0.1:{port}" in lines and "ARG=a" in lines
    assert done.stdout.strip().endswith("after=")


def test_the_launcher_files_are_named_per_shell():
    assert ondeck.SHELL_FILES == {"zsh": "shell.zsh", "bash": "shell.bash", "powershell": "shell.ps1"}


def test_the_launcher_folder_follows_the_config_folder(make_host, isolated):
    assert make_host().config_dir() == isolated / ".config" / "ondeck"
    assert make_host(env={"XDG_CONFIG_HOME": str(isolated / "xdg")}).config_dir() == isolated / "xdg" / "ondeck"
    windows = make_host(system="windows", env={"APPDATA": str(isolated / "Roaming")})
    assert windows.config_dir() == isolated / "Roaming" / "ondeck"
    assert make_host(system="windows").config_dir() == isolated / "AppData" / "Roaming" / "ondeck"
    assert make_host().config_path() == isolated / ".config" / "ondeck" / "config.json"
    assert Path(make_host().config_path()).parent == make_host().config_dir()


# --- asking a shell what claude and codex already are ---------------------------------------------------------


@pytest.mark.parametrize("shell", SHELLS)
def test_the_probe_tells_another_launcher_from_ondecks_own(tmp_path, shell):
    """The probe script, run by the real shell (no startup files): an alias and a function of the person's own
    are reported, ondeck's own functions are not."""
    launcher = tmp_path / f"launcher.{shell}"
    write_script(launcher, ondeck.launcher_text(shell, closed_port()))
    script = ondeck._probe_script(shell, ["claude", "codex"])
    interactive = "shopt -s expand_aliases\n" if shell == "bash" else ""  # what -i turns on, without reading rc files

    def ask(prelude):
        done = subprocess.run(ARGV[shell] + [interactive + prelude + "\n" + script], capture_output=True, text=True,
                              timeout=30, env={**os.environ, "HOME": str(tmp_path)})
        host = ondeck.Host(home=tmp_path, env={}, system="linux", run=lambda *a, **k: (done.returncode, done.stdout),
                           tty=False, uid=1000)
        return ondeck.other_launchers(host, shell)

    assert ask("true") == {}
    assert ask("alias codex='echo x'\nfunction claude { echo mine; }") == {"claude": "function", "codex": "alias"}
    assert ask(f". '{launcher.as_posix()}'") == {}
