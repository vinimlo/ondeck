"""The config file: one JSON object, one section per provider."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import ondeck


def write(tmp_path, data, name="config.json") -> Path:
    path = tmp_path / name
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return path


def test_the_smallest_config(tmp_path, isolated):
    config = ondeck.load_config(write(tmp_path, {"claude": {"queue": [{"dir": "~/.claude-b"}]}}))
    assert config.port == 4130
    assert config.providers["claude"].queue == [ondeck.Seat(isolated / ".claude-b", None)]
    assert config.origin_header == "x-ondeck-origin"
    assert config.origins == {} and config.unknown_origin == "all"
    assert config.state_dir == tmp_path
    assert Path(config.providers["claude"].command) == isolated / ".local" / "bin" / "claude"
    assert config.providers["claude"].upstream is None
    assert config.extensions == [] and config.dropped == []


def test_every_key(tmp_path, isolated):
    config = ondeck.load_config(write(tmp_path, {
        "port": 4200,
        "claude": {"queue": [{"dir": "~/.claude-b"}, {"dir": "~/.claude-c", "ceiling": 50}],
                   "command": "/opt/agent/claude", "upstream": "http://127.0.0.1:9"},
        "origin_header": "X-Team",
        "origins": {"work": {"skip": ["~/.claude-c"]}},
        "unknown_origin": "none",
        "state_dir": "~/state",
        "extensions": ["~/ext.py"],
    }))
    assert config.port == 4200
    assert config.providers["claude"].queue == [ondeck.Seat(isolated / ".claude-b", None),
                                                ondeck.Seat(isolated / ".claude-c", 50)]
    assert config.providers["claude"].command == "/opt/agent/claude"
    assert config.providers["claude"].upstream == "http://127.0.0.1:9"
    assert config.origin_header == "x-team"
    assert config.origins == {"work": frozenset({isolated / ".claude-c"})}
    assert config.unknown_origin == "none"
    assert config.state_dir == isolated / "state"
    assert config.extensions == [ondeck.ExtensionSource(isolated / "ext.py", {})]


def test_an_origin_may_have_no_login_of_its_own(tmp_path, isolated):
    config = ondeck.load_config(write(tmp_path, {"claude": {"queue": []},
                                                 "origins": {"agents": {"main": False}, "work": {"main": True}}}))
    assert config.origins == {"agents": frozenset(), "work": frozenset()}
    assert config.no_main == frozenset({"agents"})
    assert ondeck.load_config(write(tmp_path, {"claude": {"queue": []}})).no_main == frozenset()


def test_a_folder_is_normalized(tmp_path, isolated):
    config = ondeck.load_config(write(tmp_path, {"claude": {"queue": ["~/a/../.claude-b/"]},
                                                 "origins": {"w": {"skip": ["~/./.claude-b"]}}}))
    assert config.providers["claude"].queue == [ondeck.Seat(isolated / ".claude-b", None)]
    assert config.origins["w"] == frozenset({isolated / ".claude-b"})


def test_a_malformed_item_leaves_the_queue_and_is_remembered(tmp_path, isolated):
    """A ceiling that cannot be read drops its folder: running it without the ceiling would spend what the ceiling
    keeps for someone else."""
    config = ondeck.load_config(write(tmp_path, {"claude": {"queue": [
        "", 3, {"ceiling": 50}, {"dir": "~/.b", "ceiling": "50"}, {"dir": "~/.c", "ceiling": 0},
        {"dir": "~/.d", "ceiling": True}, {"dir": "~/.e", "ceiling": 101}, {"dir": "~/.a"}]}}))
    assert config.providers["claude"].queue == [ondeck.Seat(isolated / ".a", None)]
    assert config.dropped == [("claude", i) for i in range(7)]


def test_codex_is_served(tmp_path, isolated):
    config = ondeck.load_config(write(tmp_path, {"codex": {"queue": [{"dir": "~/.codex-b", "ceiling": 40}],
                                                           "upstream": "http://127.0.0.1:9"}}))
    assert list(config.providers) == ["codex"]
    codex = config.providers["codex"]
    assert codex.queue == [ondeck.Seat(isolated / ".codex-b", 40)] and codex.upstream == "http://127.0.0.1:9"


def test_both_providers(tmp_path):
    config = ondeck.load_config(write(tmp_path, {"claude": {"queue": []}, "codex": {"queue": [{"dir": "/x"}]}}))
    assert sorted(config.providers) == ["claude", "codex"]


@pytest.mark.parametrize("data, phrase", [
    ("{", "not valid JSON"),
    ("[]", "a JSON object"),
    ({}, "queue"),
    ({"codex": {"queue": "~/.codex-b"}}, "queue"),
    ({"codex": {"queue": [], "extra": 1}}, "extra"),
    ({"codex": {"queue": [], "upstream": "chatgpt.com"}}, "upstream"),
    ({"claude": {}}, "queue"),
    ({"claude": {"queue": "~/.b"}}, "queue"),
    ({"claude": []}, "claude"),
    ({"claude": {"queue": [], "command": 3}}, "command"),
    ({"claude": {"queue": [], "upstream": "ftp://x"}}, "upstream"),
    ({"claude": {"queue": [], "extra": 1}}, "extra"),
    ({"claude": {"queue": []}, "port": "4130"}, "port"),
    ({"claude": {"queue": []}, "port": 70000}, "port"),
    ({"claude": {"queue": []}, "port": True}, "port"),
    ({"claude": {"queue": []}, "origin_header": ""}, "origin_header"),
    ({"claude": {"queue": []}, "origins": []}, "origins"),
    ({"claude": {"queue": []}, "origins": {"w": {"skip": "x"}}}, "origins"),
    ({"claude": {"queue": []}, "origins": {"w": {"skip": [], "x": 1}}}, "origins"),
    ({"claude": {"queue": []}, "origins": {"w": {"main": "no"}}}, "origins"),
    ({"claude": {"queue": []}, "unknown_origin": "some"}, "unknown_origin"),
    ({"claude": {"queue": []}, "state_dir": 1}, "state_dir"),
    ({"claude": {"queue": []}, "extensions": "x.py"}, "extensions"),
    ({"claude": {"queue": []}, "typo": 1}, "typo"),
])
def test_a_config_that_cannot_be_read_says_why(tmp_path, data, phrase):
    with pytest.raises(ondeck.ConfigError) as error:
        ondeck.load_config(write(tmp_path, data))
    assert phrase in str(error.value)


def test_a_missing_file_says_where(tmp_path):
    with pytest.raises(ondeck.ConfigError) as error:
        ondeck.load_config(tmp_path / "nope.json")
    assert "nope.json" in str(error.value)


def test_the_default_path(isolated):
    assert ondeck.default_config_path(windows=False) == isolated / ".config" / "ondeck" / "config.json"
    assert ondeck.default_config_path(windows=True) == isolated / "AppData" / "Roaming" / "ondeck" / "config.json"
