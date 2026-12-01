"""Proxy.adopt_pins: an extension seeds pins at start, from attach, in the core's own shape."""

from __future__ import annotations

import json
import types

import ondeck
from conftest import SID, ask


def v2(name="ext", **hooks) -> ondeck.Extension:
    module = types.ModuleType(name)
    module.ONDECK_API = 2
    for hook, function in hooks.items():
        setattr(module, hook, function)
    return ondeck.Extension(name, module)


def test_an_extension_seeds_pins_from_attach(upstream, start, state, b, monkeypatch):
    now = 1_800_000_000.0
    other = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    state.mkdir(parents=True, exist_ok=True)
    (state / "pins.json").write_text(json.dumps({f"claude:{other}": {"account": None, "seen": now - 10}}))
    writes, adopted = [], []
    real = ondeck._write_atomic
    monkeypatch.setattr(ondeck, "_write_atomic", lambda path, text: writes.append(path.name) or real(path, text))

    def attach(proxy):
        adopted.append(proxy.adopt_pins({
            f"claude:{SID}": {"account": str(b), "seen": now - 100},  # live: adopted
            f"claude:{other}": {"account": str(b), "seen": now - 5},  # the core holds it: kept as it is
            "claude:dead": {"account": str(b), "seen": now - ondeck.PIN_LIVE},  # dead
            "claude:bad": {"account": 3, "seen": now},  # malformed
            "no-provider": {"account": None, "seen": now},  # malformed
            "claude:also-bad": "x",
        }))

    port = start(clock=lambda: now, extensions=[v2(attach=attach)])
    assert adopted == [1] and writes == ["pins.json"]
    saved = json.loads((state / "pins.json").read_text())
    assert saved == {f"claude:{SID}": {"account": str(b), "seen": now - 100},
                     f"claude:{other}": {"account": None, "seen": now - 10}}
    assert ask(port, headers={"X-Claude-Code-Session-Id": SID})[2] == b"ok"
    assert upstream.tokens() == ["reserve-1"]  # the seeded pin holds the session on its reserve


def test_adopt_pins_with_nothing_to_adopt_writes_nothing(start, state):
    start()
    assert start.proxy.adopt_pins({}) == 0 and start.proxy.adopt_pins("not a table") == 0
    assert not (state / "pins.json").exists()
