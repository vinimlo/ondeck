"""The config read again while ondeck runs: when the file's mtime, size or inode change, the next request takes
the new queues (with their ceilings) and origins. A config that cannot be read keeps the one before. The port and
the extensions change only with a restart."""

from __future__ import annotations

import json
import os

import ondeck
from conftest import QUOTA, WEEKLY, ask, events

TICK = [1_000_000_000_000_000_000]


def rewrite(state, data) -> None:
    """The config file as another program writes it; each write gets an mtime of its own."""
    path = state / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    TICK[0] += 1_000_000_000
    os.utime(path, ns=(TICK[0], TICK[0]))


def test_a_queue_written_while_running_is_used_on_the_next_request(upstream, start, state, b):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    port = start(queue=[])
    assert ask(port)[::2] == (429, b"limit")
    rewrite(state, {"claude": {"queue": [{"dir": str(b)}]}})
    assert ask(port)[::2] == (200, b"ok")
    assert upstream.tokens() == ["main", "main", "reserve-1"]
    assert len(events(state, "config_reloaded")) == 1


def test_origins_written_while_running_count(upstream, start, state, b):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    port = start()
    rewrite(state, {"claude": {"queue": [{"dir": str(b)}]}, "origins": {"work": {"skip": [str(b)]}}})
    assert ask(port, headers={"x-ondeck-origin": "work"})[::2] == (429, b"limit")
    rewrite(state, {"claude": {"queue": [{"dir": str(b)}]}, "unknown_origin": "none"})
    assert ask(port, headers={"x-ondeck-origin": "work"})[::2] == (429, b"limit")
    assert ask(port)[::2] == (200, b"ok")


def test_a_ceiling_written_while_running_counts(upstream, start, state, b):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    upstream.answers["reserve-1"] = (200, {WEEKLY: "0.6"}, b"ok")
    port = start()
    assert ask(port)[2] == b"ok"
    assert events(state, "ceiling") == []
    rewrite(state, {"claude": {"queue": [{"dir": str(b), "ceiling": 50}]}})
    assert ask(port)[2] == b"ok"
    assert [x["account"] for x in events(state, "ceiling")] == ["claude-b"]


def test_a_config_that_cannot_be_read_keeps_the_one_before_with_one_line_per_change(upstream, start, state, b):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    port = start()
    rewrite(state, "{not json")
    assert ask(port)[2] == b"ok"
    assert ask(port)[2] == b"ok"
    rewrite(state, {"claude": {"queue": "not a list"}})
    assert ask(port)[2] == b"ok"
    assert upstream.tokens() == ["main", "reserve-1", "reserve-1", "reserve-1"]
    errors = events(state, "config_error")
    assert len(errors) == 2 and all(x["reason"] for x in errors)
    assert events(state, "config_reloaded") == []


def test_the_port_and_the_extensions_wait_for_a_restart(upstream, start, state, b, tmp_path):
    port = start()
    before = start.proxy.config
    rewrite(state, {"port": 1, "claude": {"queue": [{"dir": str(b)}]}, "extensions": [str(tmp_path / "x.py")],
                    "state_dir": str(tmp_path / "elsewhere")})
    assert ask(port)[2] == b"ok"
    after = start.proxy.config
    assert (after.port, after.extensions, after.state_dir) == (before.port, before.extensions, before.state_dir)
    assert len(events(state, "config_reloaded")) == 1


def test_an_unchanged_file_is_not_read_again(upstream, start, state, b, monkeypatch):
    rewrite(state, {"claude": {"queue": [{"dir": str(b)}]}})
    port = start()
    reads = []
    real = ondeck.load_config
    monkeypatch.setattr(ondeck, "load_config", lambda path: reads.append(path) or real(path))
    ask(port)
    ask(port)
    assert reads == []
