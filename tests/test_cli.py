"""The command line."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

import ondeck
from conftest import ROOT, only_ours


def test_version_prints_the_version(capsys):
    assert ondeck.main(["version"]) == 0
    assert capsys.readouterr().out.strip() == ondeck.__version__


def test_version_runs_as_a_script_in_isolated_mode():
    out = subprocess.run([sys.executable, "-I", str(ROOT / "ondeck.py"), "version"], capture_output=True, text=True,
                         timeout=30)
    assert (out.returncode, out.stdout.strip()) == (0, ondeck.__version__)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_a_config_that_cannot_be_read_exits_2(tmp_path, capsys):
    (tmp_path / "config.json").write_text("{")
    assert ondeck.main(["run", "--config", str(tmp_path / "config.json")]) == 2
    assert "not valid JSON" in capsys.readouterr().err
    assert ondeck.main(["status", "--config", str(tmp_path / "missing.json")]) == 2


def test_status_with_nothing_running(tmp_path, capsys):
    (tmp_path / "config.json").write_text(json.dumps({"port": free_port(), "claude": {"queue": []}}))
    assert ondeck.main(["status", "--config", str(tmp_path / "config.json")]) == 1
    assert "not running" in capsys.readouterr().err


def test_run_serves_and_status_reads_it(tmp_path, isolated, capsys):
    """The real `ondeck run`, in its own process, on loopback; nothing reaches the upstream."""
    port = free_port()
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"port": port, "claude": {"queue": [{"dir": "~/.claude-b"}, {"dir": "~/.c",
                                                                                           "ceiling": 0}],
                                                           "upstream": "http://127.0.0.1:9"}}))
    env = {**os.environ, "HOME": str(isolated)}
    # on Windows a virtual environment's python.exe only starts the real one, which has another pid
    python = sys._base_executable if os.name == "nt" else sys.executable
    process = subprocess.Popen([python, str(ROOT / "ondeck.py"), "run", "--config", str(config)], env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/_ondeck", timeout=1) as answer:
                    status = json.loads(answer.read())
                break
            except OSError:
                time.sleep(0.1)
        else:
            raise AssertionError(process.stderr.read1(4096) if process.poll() is not None else "no answer")
        assert status["version"] == ondeck.__version__ and list(status["providers"]) == ["claude"]
        pid = tmp_path / "ondeck.pid"
        assert pid.read_text().strip() == str(process.pid)
        assert only_ours(pid)
        assert ondeck.main(["status", "--config", str(config)]) == 0
        assert json.loads(capsys.readouterr().out)["version"] == ondeck.__version__
    finally:
        process.terminate()
        process.wait(10)
    if os.name != "nt":  # a stop takes its pidfile along; Windows kills at once, and `service stop` removes it there
        assert not (tmp_path / "ondeck.pid").exists()
    lines = [json.loads(x) for x in (tmp_path / "diary.jsonl").read_text().splitlines()]
    assert [x["event"] for x in lines] == ["queue_item_dropped", "started"]
    assert lines[0] == {**lines[0], "provider": "claude", "index": 1}
    assert lines[1]["port"] == port and lines[1]["version"] == ondeck.__version__
