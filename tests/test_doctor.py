"""`ondeck doctor`: one line per check, ok, warn or fail, and exit 1 only with a fail. A fake ondeck answers on
loopback, the agents' `--version` comes from the fake runner, and nothing touches the real HOME."""

from __future__ import annotations

import json
import time

import pytest

import ondeck
from conftest import PROBES, logged_in, probe
from wsfake import codex_home, jwt

VERSIONS = {("claude", "--version"): (0, f"{ondeck.TESTED['claude']} (Claude Code)\n"),
            ("codex", "--version"): (0, f"codex-cli {ondeck.TESTED['codex']}\n"), **PROBES}


def healthy(make_host, isolated, server, answers=None, shell="zsh", data=None):
    """A home where every check passes: two logged-in queue folders, the config, the service, the launcher and its
    line, the tested agents, and ondeck answering on the config's port."""
    logged_in(isolated / ".claude-b")
    codex_home(isolated / ".codex-b", exp=int(time.time()) + 10 * 86400)
    host = make_host(env={"SHELL": f"/bin/{shell}"}, answers={**VERSIONS, **(answers or {})})
    path = host.config_path()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(data or {"port": server.port, "claude": {"queue": [{"dir": "~/.claude-b"}]},
                                        "codex": {"queue": [{"dir": "~/.codex-b"}]}}))
    exe = isolated / ".local" / "bin" / "ondeck"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    ondeck.service(host, "install", path)
    ondeck.write_launchers(host, server.port)
    ondeck.add_source_line(host, shell)
    host.runner.lines.clear()
    return host, path


def checks(host, path):
    return ondeck.doctor_checks(host, path)


def levels(found):
    return [level for level, _ in found]


def line(found, word):
    hits = [(level, text) for level, text in found if word in text]
    assert hits, f"no line with {word!r} in {found}"
    return hits[0]


def test_everything_in_place_is_all_ok(make_host, isolated, running, capsys):
    server = running()
    host, path = healthy(make_host, isolated, server)
    found = checks(host, path)
    assert set(levels(found)) == {"ok"}, found
    capsys.readouterr()
    assert ondeck.doctor(host, path) == 0
    out = capsys.readouterr().out.splitlines()
    assert out and all(x.startswith("ok ") for x in out)
    assert any("~/.claude-b" in x for x in out) and any("~/.codex-b" in x for x in out)


def test_it_never_prints_a_token_or_an_email(make_host, isolated, running, capsys):
    server = running()
    host, path = healthy(make_host, isolated, server)
    token = json.loads((isolated / ".codex-b" / "auth.json").read_text())["tokens"]["access_token"]
    ondeck.doctor(host, path)
    out = capsys.readouterr().out
    assert token not in out and token.split(".")[1] not in out and "example.com" not in out


def test_a_config_that_cannot_be_read_is_a_fail_and_exit_1(make_host, capsys):
    host = make_host(answers=VERSIONS)
    assert line(checks(host, host.config_path()), "config")[0] == "fail"
    assert ondeck.doctor(host, host.config_path()) == 1
    assert "ondeck setup" in capsys.readouterr().out


def test_a_queue_folder_missing_is_a_fail_and_without_login_a_warn(make_host, isolated, running):
    server = running()
    (isolated / ".claude-c").mkdir()
    host, path = healthy(make_host, isolated, server, data={
        "port": server.port, "claude": {"queue": [{"dir": "~/.claude-b"}, {"dir": "~/.claude-c"},
                                                  {"dir": "~/.claude-gone"}, {"dir": "~/.claude-x", "ceiling": 0}]}})
    found = checks(host, path)
    assert line(found, "~/.claude-b")[0] == "ok"
    level, text = line(found, "~/.claude-c")
    assert level == "warn" and "CLAUDE_CONFIG_DIR=~/.claude-c claude" in text
    assert line(found, "~/.claude-gone")[0] == "fail"
    assert line(found, "item 4")[0] == "warn"
    assert ondeck.doctor(host, path) == 1


def test_an_empty_queue_is_a_warn(make_host, isolated, running):
    server = running()
    host, path = healthy(make_host, isolated, server, data={"port": server.port, "claude": {"queue": []}})
    assert line(checks(host, path), "queue is empty")[0] == "warn"


def test_nothing_on_the_port_is_a_warn_with_the_start_line(make_host, isolated, running):
    server = running()
    host, path = healthy(make_host, isolated, server)
    server.close()
    level, text = line(checks(host, path), "127.0.0.1")
    assert level == "warn" and "ondeck service start" in text


def test_an_older_running_ondeck_is_a_warn_with_the_restart_line(make_host, isolated, running):
    server = running(version="0.0.1")
    host, path = healthy(make_host, isolated, server)
    level, text = line(checks(host, path), "127.0.0.1")
    assert level == "warn" and "0.0.1" in text and "ondeck service restart" in text


def test_a_newer_running_ondeck_is_ok(make_host, isolated, running):
    server = running(version="99.0.0")
    host, path = healthy(make_host, isolated, server)
    assert line(checks(host, path), "127.0.0.1")[0] == "ok"


def test_something_else_on_the_port_is_a_fail(make_host, isolated, running):
    server = running(body=b"<html>hello</html>")
    host, path = healthy(make_host, isolated, server)
    level, text = line(checks(host, path), "127.0.0.1")
    assert level == "fail" and "not ondeck" in text


@pytest.mark.parametrize("older, newer", [("0.1.0.dev0", "0.1.0"), ("0.1.0", "0.1.1"), ("0.1.0rc1", "0.1.0"),
                                          ("0.9.9", "0.10.0"), ("0.1.0a1", "0.1.0b1")])
def test_versions_compare_as_releases_do(older, newer):
    assert ondeck.version_key(older) < ondeck.version_key(newer)


def test_the_service_not_installed_is_a_warn(make_host, isolated, running):
    server = running()
    host, path = healthy(make_host, isolated, server)
    (isolated / ".config" / "systemd" / "user" / "ondeck.service").unlink()
    level, text = line(checks(host, path), "service")
    assert level == "warn" and "ondeck service install" in text


def test_a_service_with_no_stable_executable_is_a_warn(make_host, isolated, running):
    server = running()
    host, path = healthy(make_host, isolated, server)
    (isolated / ".local" / "bin" / "ondeck").unlink()
    level, text = line(checks(host, path), "executable")
    assert level == "warn" and "uv tool install git+https://github.com/vinimlo/ondeck" in text


def test_the_launcher_missing_or_out_of_date_and_the_line_missing_are_warns(make_host, isolated, running):
    server = running()
    host, path = healthy(make_host, isolated, server)
    launcher = host.config_dir() / "shell.zsh"
    launcher.write_text("# an older one\n")
    assert line(checks(host, path), "shell.zsh") == ("warn", line(checks(host, path), "shell.zsh")[1])
    assert "ondeck setup" in line(checks(host, path), "shell.zsh")[1]
    launcher.unlink()
    assert line(checks(host, path), "shell.zsh")[0] == "warn"
    (isolated / ".zshrc").write_text("# nothing of ondeck\n")
    level, text = line(checks(host, path), ".zshrc")
    assert level == "warn"


def test_bash_reads_its_own_launcher_and_startup_file(make_host, isolated, running):
    server = running()
    host, path = healthy(make_host, isolated, server, shell="bash")
    found = checks(host, path)
    assert line(found, "shell.bash")[0] == "ok" and line(found, ".bashrc")[0] == "ok"


def test_an_agent_version_other_than_the_tested_is_a_warn(make_host, isolated, running):
    server = running()
    host, path = healthy(make_host, isolated, server, answers={("claude", "--version"): (0, "9.9.9 (Claude Code)")})
    level, text = line(checks(host, path), "Claude Code")
    assert level == "warn" and "9.9.9" in text and ondeck.TESTED["claude"] in text
    assert ["claude", "--version"] in host.runner.lines


def test_an_agent_not_installed_is_a_warn_only_when_its_queue_is_there(make_host, isolated, running):
    server = running()
    host, path = healthy(make_host, isolated, server, answers={("claude", "--version"): (127, ""),
                                                              ("codex", "--version"): (127, "")},
                         data={"port": server.port, "claude": {"queue": [{"dir": "~/.claude-b"}]}})
    found = checks(host, path)
    assert line(found, "Claude Code")[0] == "warn" and line(found, "Codex")[0] == "ok"


def test_an_agent_that_does_not_answer_in_time_is_a_warn(make_host, isolated, running):
    server = running()
    host, path = healthy(make_host, isolated, server, answers={("codex", "--version"): (124, "")})
    assert line(checks(host, path), "Codex")[0] == "warn"


@pytest.mark.parametrize("left", [3600, -3600])
def test_a_codex_token_near_its_end_is_a_warn_to_run_codex_there(make_host, isolated, running, left):
    server = running()
    host, path = healthy(make_host, isolated, server)
    codex_home(isolated / ".codex-b", token=jwt({"exp": int(time.time()) + left}))
    level, text = line(checks(host, path), "token")
    assert level == "warn" and "run `codex` once in this folder" in text and "~/.codex-b" in text


def test_the_command_line_doctor(isolated, monkeypatch, capsys):
    from conftest import FakeRunner
    monkeypatch.setattr(ondeck, "system_run", FakeRunner(VERSIONS))
    assert ondeck.main(["doctor", "--home", str(isolated)]) == 1
    assert "fail" in capsys.readouterr().out


def test_another_launcher_in_the_shell_is_a_warn(make_host, isolated, running):
    server = running()
    host, path = healthy(make_host, isolated, server, answers={("zsh", "-ic"): probe(codex="alias")})
    level, text = line(checks(host, path), "codex is already")
    assert level == "warn" and "alias" in text and "zsh" in text


def test_ondecks_own_functions_in_the_shell_are_ok(make_host, isolated, running):
    server = running()
    host, path = healthy(make_host, isolated, server,
                         answers={("zsh", "-ic"): probe("function", "function", ours=True)})
    assert set(levels(checks(host, path))) == {"ok"}


def test_a_shell_that_cannot_be_asked_is_a_warn(make_host, isolated, running):
    server = running()
    host, path = healthy(make_host, isolated, server, answers={("zsh", "-ic"): (124, "")})
    assert line(checks(host, path), "could not ask zsh")[0] == "warn"
