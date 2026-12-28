"""The user service on each system: the file it writes, the system commands it would run (through the fake runner,
never for real) and the uninstall undoing it. The system is a parameter, so every system is tested on any machine."""

from __future__ import annotations

import json
import os
import plistlib
import sys
from pathlib import Path

import pytest

import ondeck
from conftest import ROOT, FakeRunner

RUN_KEY = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run"


def stable(isolated, name="ondeck"):
    """The executable `uv tool install` leaves in ~/.local/bin."""
    path = isolated / ".local" / "bin" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def config(host, data=None):
    path = host.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data or {"claude": {"queue": []}}))
    return path


# --- the executable the service runs ----------------------------------------------------------------------------


def test_the_service_runs_the_stable_executable_in_local_bin(make_host, isolated):
    exe = stable(isolated)
    host = make_host()
    assert ondeck.service_command(host, host.config_path()) == (
        [str(exe), "run", "--config", str(host.config_path())], False)


def test_without_local_bin_the_one_on_the_path(make_host, tmp_path):
    bin_dir = tmp_path / "elsewhere"
    bin_dir.mkdir()
    exe = bin_dir / ("ondeck.exe" if os.name == "nt" else "ondeck")  # Windows finds a command by its extension
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    host = make_host(env={"PATH": str(bin_dir)})
    argv, fallback = ondeck.service_command(host, host.config_path())
    assert Path(argv[0]) == exe and not fallback


def test_with_no_executable_this_python_runs_the_module_and_says_so(make_host):
    host = make_host()
    argv, fallback = ondeck.service_command(host, host.config_path())
    assert argv[:2] == [sys.executable, str(ROOT / "ondeck.py")] and fallback
    assert argv[2:] == ["run", "--config", str(host.config_path())]


def test_on_windows_the_windowless_executable(make_host, isolated):
    exe = stable(isolated, "ondeckw.exe")
    host = make_host(system="windows")
    assert ondeck.service_command(host, host.config_path())[0][0] == str(exe)


# --- macOS ------------------------------------------------------------------------------------------------------


def test_macos_install_writes_a_launch_agent_and_bootstraps_it(make_host, isolated):
    exe = stable(isolated)
    host = make_host(system="darwin")
    path = config(host)
    assert ondeck.service(host, "install", path) == 0
    plist = isolated / "Library" / "LaunchAgents" / "io.github.ondeck.plist"
    data = plistlib.loads(plist.read_bytes())
    log = str(path.parent / "ondeck.log")
    assert data == {"Label": "io.github.ondeck", "ProgramArguments": [str(exe), "run", "--config", str(path)],
                    "RunAtLoad": True, "KeepAlive": True, "StandardOutPath": log, "StandardErrorPath": log}
    assert host.runner.lines == [["launchctl", "bootout", "gui/1000/io.github.ondeck"],
                                 ["launchctl", "bootstrap", "gui/1000", str(plist)]]


def test_macos_the_label_is_configurable_and_the_log_goes_to_the_state_folder(make_host, isolated):
    host = make_host(system="darwin")
    path = config(host, {"claude": {"queue": []}, "state_dir": str(isolated / "state")})
    assert ondeck.service(host, "install", path, label="org.example.proxy") == 0
    plist = isolated / "Library" / "LaunchAgents" / "org.example.proxy.plist"
    data = plistlib.loads(plist.read_bytes())
    assert data["Label"] == "org.example.proxy" and data["StandardOutPath"] == str(isolated / "state" / "ondeck.log")


def test_macos_uninstall_boots_it_out_and_removes_the_file(make_host, isolated):
    host = make_host(system="darwin")
    path = config(host)
    ondeck.service(host, "install", path)
    host.runner.lines.clear()
    assert ondeck.service(host, "uninstall", path) == 0
    assert host.runner.lines == [["launchctl", "bootout", "gui/1000/io.github.ondeck"]]
    assert not (isolated / "Library" / "LaunchAgents" / "io.github.ondeck.plist").exists()


@pytest.mark.parametrize("action, line", [
    ("start", ["launchctl", "bootstrap", "gui/1000", "PLIST"]),
    ("stop", ["launchctl", "bootout", "gui/1000/io.github.ondeck"]),
    ("restart", ["launchctl", "kickstart", "-k", "gui/1000/io.github.ondeck"]),
    ("status", ["launchctl", "print", "gui/1000/io.github.ondeck"]),
])
def test_macos_start_stop_restart_status(make_host, isolated, action, line):
    host = make_host(system="darwin")
    path = config(host)
    ondeck.service(host, "install", path)
    host.runner.lines.clear()
    ondeck.service(host, action, path)
    plist = str(isolated / "Library" / "LaunchAgents" / "io.github.ondeck.plist")
    assert host.runner.lines == [[plist if x == "PLIST" else x for x in line]]


def test_a_failing_system_command_is_exit_1_with_its_words(make_host, capsys):
    host = make_host(system="darwin", answers={("launchctl", "bootstrap"): (5, "Bootstrap failed: 5")})
    assert ondeck.service(host, "install", config(host)) == 1
    assert "Bootstrap failed: 5" in capsys.readouterr().out


# --- Linux ------------------------------------------------------------------------------------------------------


def in_unit(path) -> str:
    """A path as a unit holds it: systemd reads a backslash as an escape, so each one is written twice."""
    return str(path).replace("\\", "\\\\")


def unit_text(exe, path):
    return ("[Unit]\n"
            "Description=ondeck, a local account proxy for coding agents\n"
            "\n"
            "[Service]\n"
            f'ExecStart="{in_unit(exe)}" "run" "--config" "{in_unit(path)}"\n'
            "Restart=on-failure\n"
            "RestartSec=5\n"
            "\n"
            "[Install]\n"
            "WantedBy=default.target\n")


def test_linux_install_writes_a_user_unit_and_enables_it(make_host, isolated):
    exe = stable(isolated)
    host = make_host()
    path = config(host)
    assert ondeck.service(host, "install", path) == 0
    unit = isolated / ".config" / "systemd" / "user" / "ondeck.service"
    assert unit.read_text() == unit_text(exe, path)
    assert host.runner.lines == [["systemctl", "--user", "daemon-reload"],
                                 ["systemctl", "--user", "enable", "--now", "ondeck.service"]]


def test_linux_the_unit_follows_xdg_config_home(make_host, isolated):
    host = make_host(env={"XDG_CONFIG_HOME": str(isolated / "xdg")})
    ondeck.service(host, "install", config(host))
    assert (isolated / "xdg" / "systemd" / "user" / "ondeck.service").exists()


def test_linux_quotes_what_systemd_would_read_otherwise(make_host, isolated):
    host = make_host()
    path = isolated / "my 100% $config" / "config.json"
    path.parent.mkdir()
    path.write_text('{"claude": {"queue": []}}')
    ondeck.service(host, "install", path)
    text = (isolated / ".config" / "systemd" / "user" / "ondeck.service").read_text()
    assert f'"{in_unit(isolated / "my 100%% $$config" / "config.json")}"' in text


def test_linux_uninstall_disables_it_and_removes_the_unit(make_host, isolated):
    host = make_host()
    path = config(host)
    ondeck.service(host, "install", path)
    host.runner.lines.clear()
    assert ondeck.service(host, "uninstall", path) == 0
    assert host.runner.lines == [["systemctl", "--user", "disable", "--now", "ondeck.service"],
                                 ["systemctl", "--user", "daemon-reload"]]
    assert not (isolated / ".config" / "systemd" / "user" / "ondeck.service").exists()


@pytest.mark.parametrize("action, line", [
    ("start", ["systemctl", "--user", "start", "ondeck.service"]),
    ("stop", ["systemctl", "--user", "stop", "ondeck.service"]),
    ("restart", ["systemctl", "--user", "restart", "ondeck.service"]),
    ("status", ["systemctl", "--user", "is-active", "ondeck.service"]),
])
def test_linux_start_stop_restart_status(make_host, action, line):
    host = make_host()
    path = config(host)
    ondeck.service(host, "install", path)
    host.runner.lines.clear()
    ondeck.service(host, action, path)
    assert host.runner.lines == [line]


def test_an_action_on_a_service_not_installed_says_install_first(make_host, capsys):
    host = make_host()
    assert ondeck.service(host, "start", config(host)) == 1
    assert "ondeck service install" in capsys.readouterr().out
    assert host.runner.lines == []


# --- Windows ----------------------------------------------------------------------------------------------------


def test_windows_install_adds_the_run_value_and_starts_it_detached(make_host, isolated):
    exe = stable(isolated, "ondeckw.exe")
    host = make_host(system="windows")
    path = config(host, {"port": 1, "claude": {"queue": []}})
    assert ondeck.service(host, "install", path) == 0
    command = ondeck.subprocess.list2cmdline([str(exe), "run", "--config", str(path)])
    assert host.runner.lines == [["reg", "add", RUN_KEY, "/v", "ondeck", "/t", "REG_SZ", "/d", command, "/f"],
                                 ["detach", str(exe), "run", "--config", str(path)]]


WHO = {"USERNAME": "someone", "USERDOMAIN": "BOX"}


def process(path, owner="BOX\\someone", image="ondeckw.exe", command=None):
    """What the process query answers for one pid: owner, image name and command line."""
    if command is None:
        command = ondeck.subprocess.list2cmdline([r"C:\Users\someone\.local\bin\ondeckw.exe", "run",
                                                  "--config", str(path)])
    return {("powershell",): (0, f"{owner}\n{image}\n{command}\n"), ("reg", "query"): (0, "")}


def pidfile(path, pid):
    (path.parent / "ondeck.pid").write_text(f"{pid}\n")


def kills(host):
    return [x for x in host.runner.lines if x[0] == "taskkill"]


def test_windows_stop_kills_the_pid_of_the_pidfile_after_checking_it_is_ondeck(make_host, isolated):
    path = make_host(system="windows").config_path()
    host = make_host(system="windows", env=dict(WHO), answers=process(path))
    config(host, {"port": 1, "claude": {"queue": []}})
    pidfile(path, 4242)
    assert ondeck.service(host, "stop", path) == 0
    assert kills(host) == [["taskkill", "/PID", "4242", "/F"]]  # never /T: only that process
    query = [x for x in host.runner.lines if x[0] == "powershell"]
    assert len(query) == 1 and "4242" in query[0][-1]


def test_windows_stop_never_takes_a_pid_from_the_network(make_host, running, capsys):
    server = running(pid=4242)  # whoever holds the port could name any process
    path = make_host(system="windows").config_path()
    host = make_host(system="windows", env=dict(WHO), answers=process(path))
    config(host, {"port": server.port, "claude": {"queue": []}})
    assert ondeck.service(host, "stop", path) == 0
    assert kills(host) == [] and not [x for x in host.runner.lines if x[0] == "powershell"]
    assert "not running" in capsys.readouterr().out


def test_windows_a_stale_pidfile_kills_nothing(make_host, capsys):
    path = make_host(system="windows").config_path()
    host = make_host(system="windows", env=dict(WHO), answers={("powershell",): (0, ""), ("reg", "query"): (0, "")})
    config(host, {"port": 1, "claude": {"queue": []}})
    pidfile(path, 4242)
    assert ondeck.service(host, "stop", path) == 0
    assert kills(host) == []
    assert "no longer running" in capsys.readouterr().out
    assert not (path.parent / "ondeck.pid").exists()


@pytest.mark.parametrize("change", [
    {"image": "notepad.exe", "command": "notepad.exe"},
    {"image": "python.exe", "command": "python.exe -m http.server"},
    {"owner": "BOX\\someone-else"},
    {"command": "ondeckw.exe run --config C:\\elsewhere\\config.json"},
])
def test_windows_a_pidfile_naming_another_program_kills_nothing(make_host, capsys, change):
    path = make_host(system="windows").config_path()
    host = make_host(system="windows", env=dict(WHO), answers=process(path, **change))
    config(host, {"port": 1, "claude": {"queue": []}})
    pidfile(path, 4242)
    assert ondeck.service(host, "stop", path) == 1
    assert kills(host) == []
    assert "nothing killed" in capsys.readouterr().out


def test_windows_python_running_ondeck_counts_as_ondeck(make_host):
    path = make_host(system="windows").config_path()
    command = ondeck.subprocess.list2cmdline([r"C:\Python\pythonw.exe", r"C:\x\ondeck.py", "run", "--config",
                                              str(path)])
    host = make_host(system="windows", env=dict(WHO), answers=process(path, image="pythonw.exe", command=command))
    config(host, {"port": 1, "claude": {"queue": []}})
    pidfile(path, 99)
    assert ondeck.service(host, "stop", path) == 0
    assert kills(host) == [["taskkill", "/PID", "99", "/F"]]


def test_windows_a_pidfile_that_is_not_a_number_kills_nothing(make_host):
    path = make_host(system="windows").config_path()
    host = make_host(system="windows", env=dict(WHO), answers=process(path))
    config(host, {"port": 1, "claude": {"queue": []}})
    (path.parent / "ondeck.pid").write_text("4242; calc.exe\n")
    ondeck.service(host, "stop", path)
    assert kills(host) == [] and not [x for x in host.runner.lines if x[0] == "powershell"]


def test_windows_stop_with_nothing_running_kills_nothing(make_host, capsys):
    host = make_host(system="windows", env=dict(WHO), answers={("reg", "query"): (0, "")})
    path = config(host, {"port": 1, "claude": {"queue": []}})
    assert ondeck.service(host, "stop", path) == 0
    assert kills(host) == []
    assert "not running" in capsys.readouterr().out


def test_windows_start_with_ondeck_already_up_starts_nothing(make_host, running):
    server = running()
    host = make_host(system="windows", answers={("reg", "query"): (0, "")})
    path = config(host, {"port": server.port, "claude": {"queue": []}})
    assert ondeck.service(host, "start", path) == 0
    assert not [x for x in host.runner.lines if x[0] == "detach"]


def test_windows_uninstall_stops_it_and_deletes_the_value(make_host):
    path = make_host(system="windows").config_path()
    host = make_host(system="windows", env=dict(WHO), answers=process(path))
    config(host, {"port": 1, "claude": {"queue": []}})
    pidfile(path, 77)
    assert ondeck.service(host, "uninstall", path) == 0
    assert host.runner.lines[-2:] == [["taskkill", "/PID", "77", "/F"],
                                      ["reg", "delete", RUN_KEY, "/v", "ondeck", "/f"]]


def test_windows_installed_is_what_reg_query_says(make_host):
    host = make_host(system="windows", answers={("reg", "query"): (1, "")})
    assert not ondeck.service_installed(host)
    host = make_host(system="windows", answers={("reg", "query"): (0, "")})
    assert ondeck.service_installed(host)
    assert host.runner.lines == [["reg", "query", RUN_KEY, "/v", "ondeck"]]


# --- status, and the command line -------------------------------------------------------------------------------


def test_status_says_installed_and_running(make_host, running, capsys):
    server = running()
    host = make_host()
    path = config(host, {"port": server.port, "claude": {"queue": []}})
    ondeck.service(host, "install", path)
    assert ondeck.service(host, "status", path) == 0
    out = capsys.readouterr().out
    assert "installed" in out and f"ondeck {ondeck.__version__} answers on 127.0.0.1:{server.port}" in out


def test_status_with_nothing_answering_is_exit_1(make_host, capsys):
    host = make_host()
    path = config(host, {"port": 1, "claude": {"queue": []}})
    ondeck.service(host, "install", path)
    assert ondeck.service(host, "status", path) == 1
    assert "nothing answers" in capsys.readouterr().out


def test_the_command_line_goes_through_the_one_runner(isolated, monkeypatch):
    runner = FakeRunner()
    monkeypatch.setattr(ondeck, "system_run", runner)
    monkeypatch.setattr(ondeck, "this_system", lambda: "linux")
    assert ondeck.main(["service", "install", "--home", str(isolated)]) == 0
    assert runner.lines[-1] == ["systemctl", "--user", "enable", "--now", "ondeck.service"]
    assert (isolated / ".config" / "systemd" / "user" / "ondeck.service").exists()


def test_the_running_ondeck_does_not_hand_out_its_pid(start):
    from conftest import status_of
    assert "pid" not in status_of(start())


def test_the_real_runner_answers_127_for_a_missing_command(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError(2, "missing")
    monkeypatch.setattr(ondeck, "_run", missing)
    assert ondeck.system_run(["no-such-command"]) == (127, "")


def test_the_real_runner_detaches_with_no_window(monkeypatch):
    seen = {}

    def popen(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
    monkeypatch.setattr(ondeck, "_popen", popen)
    assert ondeck.system_run(["ondeckw.exe", "run"], detach=True) == (0, "")
    assert seen["argv"] == ["ondeckw.exe", "run"] and seen["stdin"] == ondeck.subprocess.DEVNULL
    assert ("creationflags" in seen) if os.name == "nt" else seen["start_new_session"]


def test_nothing_here_touches_the_real_home(isolated):
    assert Path.home() == isolated


def test_the_package_gives_a_windowless_executable_for_the_windows_service():
    text = (ROOT / "pyproject.toml").read_text()
    assert '[project.gui-scripts]\nondeckw = "ondeck:main"' in text



# --- the label, and the Windows command line read as arguments ---------------------------------------------------


@pytest.mark.parametrize("label", ["../x", "a/b", "-x", "a b", "x;y", "a\\b"])
def test_a_label_outside_the_safe_letters_is_refused(make_host, isolated, label):
    host = make_host(system="darwin")
    with pytest.raises(ValueError):
        ondeck.service(host, "install", config(host), label=label)
    assert not (isolated / "Library").exists() and host.runner.lines == []


@pytest.mark.parametrize("label", ["org.example.proxy", "ondeck_2", "A-b.c"])
def test_a_label_of_safe_letters_is_taken(make_host, label):
    assert ondeck.service_label(make_host(), label) == label


def test_the_command_line_refuses_a_bad_label(isolated, monkeypatch):
    monkeypatch.setattr(ondeck, "system_run", FakeRunner())
    with pytest.raises(SystemExit) as error:
        ondeck.main(["service", "install", "--home", str(isolated), "--label", "../x"])
    assert error.value.code == 2


def test_windows_command_lines_are_read_by_the_windows_rules():
    line = r'"C:\Program Files\x\ondeckw.exe" run --config "C:\a b\config.json"'
    assert ondeck.windows_argv(line) == [r"C:\Program Files\x\ondeckw.exe", "run", "--config", r"C:\a b\config.json"]
    assert ondeck.windows_argv(r'x a\\\"b "c""d" e\\f') == ["x", 'a\\"b', 'c"d', "e\\\\f"]


@pytest.mark.parametrize("args", [["C:\\a b\\x.exe", "run"], ["x", 'say "hi"', "tail\\", "two\\\\", 'q\\"'],
                                  ["x", "", "a\tb"]])
def test_windows_argv_reads_back_what_list2cmdline_wrote(args):
    assert ondeck.windows_argv(ondeck.subprocess.list2cmdline(args)) == args


@pytest.mark.parametrize("command", [
    "{py} C:\\x\\ondeck.py doctor --config {cfg} --note \" run\"",
    "{exe} run --config {cfg}.bak",
    "{exe} status --config {cfg} run",
    "{exe} run --config C:\\other\\config.json --note {cfg}",
])
def test_windows_a_command_line_that_only_contains_the_words_kills_nothing(make_host, command):
    path = make_host(system="windows").config_path()
    line = command.format(py=r"C:\Python\python.exe", exe=r"C:\Users\someone\.local\bin\ondeckw.exe",
                          cfg=ondeck.subprocess.list2cmdline([str(path)]))
    image = "python.exe" if line.startswith("C:\\Python") else "ondeckw.exe"
    host = make_host(system="windows", env=dict(WHO), answers=process(path, image=image, command=line))
    config(host, {"port": 1, "claude": {"queue": []}})
    pidfile(path, 4242)
    assert ondeck.service(host, "stop", path) == 1
    assert kills(host) == []


@pytest.mark.parametrize("argv", [
    [r"C:\Users\someone\.local\bin\ondeckw.exe", "run", "--config=CFG"],
    [r"C:\Python\python.exe", r"C:\Users\someone\.local\bin\ondeckw.exe", "run", "--config", "CFG"],
    [r"C:\Python\pythonw.exe", "-m", "ondeck", "run", "--config", "CFG"],
])
def test_windows_the_ways_ondeck_runs_are_recognized(make_host, argv):
    path = make_host(system="windows").config_path()
    line = ondeck.subprocess.list2cmdline([a.replace("CFG", str(path)) for a in argv])
    image = "pythonw.exe" if "pythonw" in argv[0] else ("python.exe" if "python" in argv[0] else "ondeckw.exe")
    host = make_host(system="windows", env=dict(WHO), answers=process(path, image=image, command=line))
    config(host, {"port": 1, "claude": {"queue": []}})
    pidfile(path, 31)
    assert ondeck.service(host, "stop", path) == 0
    assert kills(host) == [["taskkill", "/PID", "31", "/F"]]



class FakeProcess:
    """Stands for a Popen: answers communicate() with `out`, or hangs (TimeoutExpired) the first time."""

    def __init__(self, hang=False, code=0, out=("out\n", "err\n")):
        self.pid, self.returncode, self.hang, self.out, self.calls = 4321, code, hang, out, []

    def communicate(self, timeout=None):
        self.calls.append(timeout)
        if self.hang and len(self.calls) == 1:
            raise ondeck.subprocess.TimeoutExpired("zsh", timeout)
        return self.out

    def kill(self):
        self.calls.append("kill")


def test_the_runner_starts_a_new_session_and_reads_its_answer(monkeypatch):
    seen = {}

    def popen(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        return FakeProcess()
    monkeypatch.setattr(ondeck, "_popen", popen)
    assert ondeck.system_run(["zsh", "-ic", "x"], timeout=5, new_session=True) == (0, "out\nerr\n")
    assert seen["stdin"] == ondeck.subprocess.DEVNULL
    assert ("creationflags" in seen) if os.name == "nt" else seen["start_new_session"]


def test_the_runner_kills_the_whole_session_when_it_hangs(monkeypatch):
    process, killed = FakeProcess(hang=True), []
    monkeypatch.setattr(ondeck, "_popen", lambda argv, **kwargs: process)
    monkeypatch.setattr(ondeck, "_killpg", lambda pid, sig: killed.append((pid, sig)))
    assert ondeck.system_run(["zsh", "-ic", "x"], timeout=5, new_session=True) == (124, "")
    if os.name != "nt":
        assert killed == [(4321, ondeck.signal.SIGKILL)]
    assert process.calls[0] == 5 and len(process.calls) >= 2  # waited for it after the kill


@pytest.mark.skipif(os.name == "nt", reason="process groups are POSIX")
def test_a_real_hung_session_is_killed_whole(monkeypatch, tmp_path):
    """A real shell that leaves a child behind: at the timeout nothing of its session is left."""
    import subprocess
    import time
    monkeypatch.setattr(ondeck, "_popen", subprocess.Popen)
    leader = tmp_path / "leader"
    code, _ = ondeck.system_run(["sh", "-c", f"echo $$ > '{leader}'; sleep 30 & sleep 30"], timeout=1,
                                new_session=True)
    assert code == 124
    group = int(leader.read_text())
    for _ in range(40):
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("something of the hung session is still running")
