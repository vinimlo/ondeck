"""`ondeck setup` and `ondeck uninstall`, on a temporary HOME with the fake runner: finding the logged-in folders,
writing or growing the config, the service, the launcher and its line, and taking it all back out."""

from __future__ import annotations

import json
import socket

import pytest

import ondeck
from conftest import PROBES, FakeRunner, logged_in, probe
from wsfake import codex_home

VERSIONS = {("claude", "--version"): (0, ondeck.TESTED["claude"]),
            ("codex", "--version"): (0, ondeck.TESTED["codex"]), **PROBES}


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def folders(isolated):
    """The main folders, two Claude reserves, one Codex reserve, and look-alikes that must stay out."""
    logged_in(isolated / ".claude")
    logged_in(isolated / ".claude-c")
    logged_in(isolated / ".claude-b")
    (isolated / ".claude-x").mkdir()  # no login
    (isolated / ".claude.json").write_text("{}")  # a file, not a folder
    codex_home(isolated / ".codex")
    codex_home(isolated / ".codex-b")
    return isolated


def host_for(make_host, shell="zsh", tty=False, answers=None, env=None, system="linux"):
    return make_host(system=system, env={"SHELL": f"/bin/{shell}", **(env or {})}, tty=tty,
                     answers={**VERSIONS, **(answers or {})})


# --- finding the folders ----------------------------------------------------------------------------------------


def test_discovery_finds_the_logged_in_siblings_in_name_order_and_leaves_the_main_out(make_host, folders):
    found = ondeck.discover(make_host())
    assert found == {"claude": [folders / ".claude-b", folders / ".claude-c"], "codex": [folders / ".codex-b"]}


def test_discovery_adds_the_folders_the_environment_names(make_host, folders, tmp_path):
    elsewhere = logged_in(tmp_path / "elsewhere" / "claude-w")
    host = make_host(env={"CLAUDE_CONFIG_DIR": str(elsewhere), "CODEX_HOME": "~/.codex"})
    found = ondeck.discover(host)
    assert found["claude"] == [folders / ".claude-b", folders / ".claude-c", elsewhere]
    assert found["codex"] == [folders / ".codex-b"]


def test_discovery_asks_each_adapter_whether_a_folder_is_logged_in(make_host, isolated):
    class Fake:
        name, home_dir, config_env = "fake", ".fake", "FAKE_HOME"

        def logged_in(self, folder):
            return folder.name.endswith("-b")

    for name in (".fake", ".fake-b", ".fake-c"):
        (isolated / name).mkdir()
    assert ondeck.discover(make_host(), adapters=[Fake()]) == {"fake": [isolated / ".fake-b"]}


# --- setup --yes on a fresh home --------------------------------------------------------------------------------


def test_setup_yes_writes_everything_and_ends_with_the_doctor(make_host, folders, capsys):
    host = host_for(make_host)
    port = free_port()
    assert ondeck.setup(host, yes=True, port=port) == 0
    path = host.config_path()
    assert json.loads(path.read_text()) == {"port": port, "claude": {"queue": [{"dir": "~/.claude-b"},
                                                                             {"dir": "~/.claude-c"}]},
                                            "codex": {"queue": [{"dir": "~/.codex-b"}]}}
    assert path.stat().st_mode & 0o777 == 0o600
    assert (folders / ".config" / "systemd" / "user" / "ondeck.service").exists()
    assert ["systemctl", "--user", "enable", "--now", "ondeck.service"] in host.runner.lines
    for name in ("shell.zsh", "shell.bash", "shell.ps1"):
        assert (host.config_dir() / name).exists()
    assert (host.config_dir() / "shell.zsh").read_text() == ondeck.launcher_text("zsh", port)
    rc = (folders / ".zshrc").read_text().splitlines()
    assert rc == [ondeck.source_line(host, "zsh")] and rc[0].endswith(ondeck.LINE_MARK)
    out = capsys.readouterr().out
    assert "ok   config" in out and "warn nothing answers" in out  # the doctor ran; the service is a fake


def test_setup_writes_absolute_folders_for_a_home_that_is_not_its_own(make_host, folders, tmp_path):
    other = tmp_path / "other"
    logged_in(other / ".claude-b")
    host = ondeck.Host(home=other, env={"SHELL": "/bin/zsh"}, system="linux", run=FakeRunner(VERSIONS), tty=False,
                       uid=1000)
    ondeck.setup(host, yes=True, port=free_port())
    data = json.loads(host.config_path().read_text())
    assert data["claude"]["queue"] == [{"dir": str(other / ".claude-b")}]


def test_setup_with_nothing_logged_in_writes_nothing(make_host, isolated, capsys):
    host = host_for(make_host)
    assert ondeck.setup(host, yes=True) == 1
    assert not host.config_path().exists() and not (isolated / ".zshrc").exists()
    assert "CLAUDE_CONFIG_DIR=~/.claude-b claude" in capsys.readouterr().out
    assert host.runner.lines == []


# --- an existing config -----------------------------------------------------------------------------------------


def test_an_existing_config_is_kept_and_only_grows(make_host, folders, capsys):
    host = host_for(make_host)
    path = host.config_path()
    path.parent.mkdir(parents=True)
    before = {"port": free_port(), "claude": {"queue": [{"dir": "~/.claude-c", "ceiling": 50}], "command": "/x/claude"},
              "origins": {"work": {"skip": ["~/.claude-c"]}}, "unknown_origin": "none"}
    path.write_text(json.dumps(before))
    ondeck.setup(host, yes=True)
    after = json.loads(path.read_text())
    assert after["claude"] == {"queue": [{"dir": "~/.claude-c", "ceiling": 50}, {"dir": "~/.claude-b"}],
                               "command": "/x/claude"}
    assert after["codex"] == {"queue": [{"dir": "~/.codex-b"}]}
    assert {k: after[k] for k in ("port", "origins", "unknown_origin")} == \
        {k: before[k] for k in ("port", "origins", "unknown_origin")}
    backups = list(path.parent.glob("config.json.bak-*"))
    assert len(backups) == 1 and json.loads(backups[0].read_text()) == before
    out = capsys.readouterr().out
    assert "claude: ~/.claude-c, ~/.claude-b (new)" in out and "codex: ~/.codex-b (new)" in out


def test_an_existing_config_with_nothing_new_is_not_rewritten(make_host, folders):
    host = host_for(make_host)
    path = host.config_path()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"port": free_port(), "claude": {"queue": ["~/.claude-b", {"dir": "~/.claude-c"}]},
                                "codex": {"queue": [{"dir": "~/.codex-b"}]}}))
    text = path.read_text()
    ondeck.setup(host, yes=True)
    assert path.read_text() == text and not list(path.parent.glob("config.json.bak-*"))


def test_a_config_that_cannot_be_read_is_never_touched(make_host, folders, capsys):
    host = host_for(make_host)
    path = host.config_path()
    path.parent.mkdir(parents=True)
    path.write_text("{ not json")
    assert ondeck.setup(host, yes=True) == 1
    assert path.read_text() == "{ not json"
    assert host.runner.lines == [] and not (folders / ".zshrc").exists()
    assert "cannot read" in capsys.readouterr().out


# --- asking -----------------------------------------------------------------------------------------------------


def test_with_no_terminal_and_no_yes_nothing_is_written(make_host, folders, capsys):
    host = host_for(make_host, tty=False)
    ondeck.setup(host, port=free_port())
    assert not host.config_path().exists() and not host.config_dir().exists()
    assert not (folders / ".zshrc").exists()
    assert not (folders / ".config" / "systemd").exists()
    assert [x for x in host.runner.lines if x[0] not in ("claude", "codex", "zsh")] == []  # versions, the probe
    out = capsys.readouterr().out
    assert out.count("would ") >= 3 and "--yes" in out


def test_on_a_terminal_each_write_is_asked(make_host, folders):
    questions = []
    replies = iter(["y", "n", "yes"])

    def ask(question):
        questions.append(question)
        return next(replies)

    host = host_for(make_host, tty=True)
    host._ask = ask
    ondeck.setup(host, port=free_port())
    assert len(questions) == 3 and all(q.endswith("[y/N] ") for q in questions)
    assert host.config_path().exists()
    assert not (folders / ".config" / "systemd").exists()
    assert (folders / ".zshrc").exists()


def test_the_source_line_is_never_added_twice(make_host, folders):
    host = host_for(make_host)
    (folders / ".zshrc").write_text("export EDITOR=vi")
    ondeck.setup(host, yes=True, port=free_port())
    ondeck.setup(host, yes=True)
    lines = (folders / ".zshrc").read_text().splitlines()
    assert lines[0] == "export EDITOR=vi" and lines.count(ondeck.source_line(host, "zsh")) == 1
    assert list(folders.glob(".zshrc.bak-*"))


def test_bash_gets_its_line_in_bashrc_and_macos_bash_in_bash_profile(make_host, folders):
    host = host_for(make_host, shell="bash")
    ondeck.setup(host, yes=True, port=free_port())
    assert (folders / ".bashrc").read_text().strip() == ondeck.source_line(host, "bash")
    ondeck.setup(host_for(make_host, shell="bash", system="darwin"), yes=True)
    assert (folders / ".bash_profile").read_text().strip() == ondeck.source_line(host, "bash")


def test_an_unknown_shell_gets_the_files_and_the_line_to_add_by_hand(make_host, folders, capsys):
    host = host_for(make_host, shell="fish")
    ondeck.setup(host, yes=True, port=free_port())
    assert (host.config_dir() / "shell.bash").exists()
    assert not (folders / ".zshrc").exists() and not (folders / ".bashrc").exists()
    assert "shell.bash" in capsys.readouterr().out


def test_the_command_line_setup(isolated, folders, monkeypatch):
    monkeypatch.setattr(ondeck, "system_run", FakeRunner(VERSIONS))
    monkeypatch.setattr(ondeck, "this_system", lambda: "linux")
    monkeypatch.setenv("SHELL", "/bin/zsh")
    port = free_port()
    assert ondeck.main(["setup", "--yes", "--home", str(isolated), "--port", str(port)]) == 0
    assert json.loads((isolated / ".config" / "ondeck" / "config.json").read_text())["port"] == port


# --- uninstall --------------------------------------------------------------------------------------------------


def test_uninstall_takes_out_the_service_the_lines_and_the_launcher_and_keeps_the_config(make_host, folders, capsys):
    host = host_for(make_host)
    (folders / ".zshrc").write_text("export EDITOR=vi\n")
    (folders / ".bashrc").write_text(f"alias ll='ls -l'\n{ondeck.source_line(host, 'bash')}\n")
    ondeck.setup(host, yes=True, port=free_port())
    host.runner.lines.clear()
    capsys.readouterr()
    assert ondeck.uninstall(host, host.config_path()) == 0
    assert ["systemctl", "--user", "disable", "--now", "ondeck.service"] in host.runner.lines
    assert not (folders / ".config" / "systemd" / "user" / "ondeck.service").exists()
    assert (folders / ".zshrc").read_text() == "export EDITOR=vi\n"
    assert (folders / ".bashrc").read_text() == "alias ll='ls -l'\n"
    assert len(list(folders.glob(".zshrc.bak-*"))) >= 1 and list(folders.glob(".bashrc.bak-*"))
    for name in ("shell.zsh", "shell.bash", "shell.ps1"):
        assert not (host.config_dir() / name).exists()
        assert list(host.config_dir().glob(f"{name}.bak-*"))
    assert host.config_path().exists()
    out = capsys.readouterr().out
    assert "~/.config/ondeck/config.json" in out


def test_uninstall_with_nothing_installed_is_fine(make_host, capsys):
    host = host_for(make_host)
    assert ondeck.uninstall(host, host.config_path()) == 0
    assert "not installed" in capsys.readouterr().out


def test_the_command_line_uninstall(isolated, monkeypatch):
    monkeypatch.setattr(ondeck, "system_run", FakeRunner())
    monkeypatch.setattr(ondeck, "this_system", lambda: "linux")
    assert ondeck.main(["uninstall", "--home", str(isolated)]) == 0


# --- the proposed queue is shown and asked about ----------------------------------------------------------------


def test_setup_shows_the_whole_proposed_queue_and_asks_to_check_it(make_host, folders, capsys):
    questions = []
    host = host_for(make_host, tty=True)
    host._ask = lambda q: questions.append(q) or "n"
    ondeck.setup(host, port=free_port())
    out = capsys.readouterr().out
    assert "claude: ~/.claude-b (new), ~/.claude-c (new)" in out and "codex: ~/.codex-b (new)" in out
    assert "reserve" in out and "another tool" in out
    assert len(questions) >= 1 and "queue" in questions[0]
    assert not host.config_path().exists()


# --- the shell's startup file: through links, with its mode, and only ondeck's own line --------------------------


def dotfiles(folders, text="export EDITOR=vi\n", mode=0o600):
    """~/.zshrc as a link into a dotfiles folder, with a mode of its own."""
    real = folders / "dotfiles" / "zshrc"
    real.parent.mkdir()
    real.write_text(text)
    real.chmod(mode)
    (folders / ".zshrc").symlink_to(real)
    return real


def test_setup_writes_through_a_linked_startup_file(make_host, folders):
    real = dotfiles(folders)
    host = host_for(make_host)
    ondeck.setup(host, yes=True, port=free_port())
    assert (folders / ".zshrc").is_symlink() and (folders / ".zshrc").resolve() == real.resolve()
    assert real.read_text() == "export EDITOR=vi\n" + ondeck.source_line(host, "zsh") + "\n"
    assert real.stat().st_mode & 0o777 == 0o600


def test_uninstall_edits_the_file_behind_the_link_and_keeps_its_mode(make_host, folders):
    real = dotfiles(folders)
    host = host_for(make_host)
    ondeck.setup(host, yes=True, port=free_port())
    ondeck.uninstall(host, host.config_path())
    assert (folders / ".zshrc").is_symlink() and (folders / ".zshrc").resolve() == real.resolve()
    assert real.read_text() == "export EDITOR=vi\n"
    assert real.stat().st_mode & 0o777 == 0o600


def test_uninstall_keeps_the_mode_of_a_plain_startup_file(make_host, folders):
    rc = folders / ".zshrc"
    rc.write_text("export EDITOR=vi\n")
    rc.chmod(0o600)
    host = host_for(make_host)
    ondeck.setup(host, yes=True, port=free_port())
    ondeck.uninstall(host, host.config_path())
    assert rc.read_text() == "export EDITOR=vi\n" and rc.stat().st_mode & 0o777 == 0o600


def test_a_line_of_the_persons_own_that_ends_in_ondeck_is_neither_taken_as_installed_nor_removed(make_host,
                                                                                                folders):
    own = "alias od='ondeck status'  # ondeck"
    rc = folders / ".zshrc"
    rc.write_text(own + "\n")
    host = host_for(make_host)
    assert not ondeck.has_source_line(host, "zsh")
    ondeck.setup(host, yes=True, port=free_port())
    assert rc.read_text() == own + "\n" + ondeck.source_line(host, "zsh") + "\n"
    ondeck.uninstall(host, host.config_path())
    assert rc.read_text() == own + "\n"


# --- another claude or codex already defined in the person's shell ------------------------------------------------


@pytest.mark.parametrize("kind", ["function", "alias"])
def test_setup_will_not_shadow_another_launcher_in_zsh(make_host, folders, capsys, kind):
    host = host_for(make_host, answers={("zsh", "-ic"): probe(claude=kind)})
    ondeck.setup(host, yes=True, port=free_port())
    assert not (folders / ".zshrc").exists()
    assert (host.config_dir() / "shell.zsh").exists()
    out = capsys.readouterr().out
    assert f"claude is already defined in zsh ({kind})" in out and "not adding" in out
    asked = [x for x in host.runner.lines if x[:2] == ["zsh", "-ic"]]
    assert asked and "whence -w" in asked[0][2]


def test_setup_asks_bash_with_type(make_host, folders, capsys):
    host = host_for(make_host, shell="bash", answers={("bash", "-ic"): probe(codex="alias")})
    ondeck.setup(host, yes=True, port=free_port())
    assert not (folders / ".bashrc").exists()
    assert "codex is already defined in bash (alias)" in capsys.readouterr().out
    asked = [x for x in host.runner.lines if x[:2] == ["bash", "-ic"]]
    assert asked and "type -t" in asked[0][2]


def test_ondecks_own_functions_are_not_another_launcher(make_host, folders):
    host = host_for(make_host, answers={("zsh", "-ic"): probe("function", "function", ours=True)})
    ondeck.setup(host, yes=True, port=free_port())
    assert (folders / ".zshrc").read_text().strip() == ondeck.source_line(host, "zsh")


@pytest.mark.parametrize("answer", [(124, ""), (0, "a greeting, and no answer to the probe\n"), (127, "")])
def test_a_shell_that_cannot_be_asked_gets_no_line_even_with_yes(make_host, folders, capsys, answer):
    host = host_for(make_host, answers={("zsh", "-ic"): answer})
    ondeck.setup(host, yes=True, port=free_port())
    assert not (folders / ".zshrc").exists()
    assert (host.config_dir() / "shell.zsh").exists()
    out = capsys.readouterr().out
    assert "could not ask zsh" in out and "not adding" in out
    assert ondeck.source_line(host, "zsh") in out  # the exact line, for the person to add once they checked


def test_the_shell_is_asked_in_a_session_of_its_own(make_host, folders):
    host = host_for(make_host)
    ondeck.setup(host, yes=True, port=free_port())
    asked = [x for x in host.runner.lines if x[:2] == ["zsh", "-ic"]]
    assert asked and host.runner.sessions == asked


@pytest.mark.parametrize("label", ["../x", "a/b", "-x", "a b", "x;y"])
def test_setup_and_uninstall_refuse_a_label_outside_the_safe_letters(isolated, monkeypatch, label):
    monkeypatch.setattr(ondeck, "system_run", FakeRunner(VERSIONS))
    for command in ("setup", "uninstall"):
        with pytest.raises(SystemExit) as error:
            ondeck.main([command, "--home", str(isolated), "--label", label])
        assert error.value.code == 2
