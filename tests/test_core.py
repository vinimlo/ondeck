"""The core with a fake adapter: nothing in it depends on Claude."""

from __future__ import annotations

import json
import time

import ondeck
from conftest import FakeCredential, ask, events, logged_in, status_of


class FakeAdapter:
    """A provider that is not Claude: turns are POST /turn, the session is in x-fake-session, and a quota limit
    is a 429 with x-fake-quota (its reset). It has no login check."""
    name = "fake"
    prefix = "/fake"
    upstream = "http://upstream.invalid"
    swap = "replay"

    def is_turn(self, method, path):
        return method == "POST" and path.split("?")[0].endswith("/turn")

    def session(self, headers):
        return headers.get("x-fake-session")

    def model_family(self, body_head):
        return None

    def classify(self, status, headers, body_head=b""):
        if status == 429 and headers.get("x-fake-quota"):
            return ondeck.quota(int(headers["x-fake-quota"]), None)
        return ondeck.passing() if status == 429 else ondeck.ok()

    def classify_message(self, message):
        return ondeck.ok()

    def credential(self, folder):
        raise AssertionError("the tests inject the credentials")


def fake_only(state, folder, url):
    return {"fake": ondeck.ProviderConfig([ondeck.Seat(folder)], "unused", url)}


def test_a_fake_provider_switches_on_its_own_quota(upstream, start, state, isolated):
    folder = isolated / ".fake-b"
    folder.mkdir()
    upstream.answers["main"] = (429, {"x-fake-quota": "4000000000"}, b"limit")
    port = start(providers=fake_only(state, folder, upstream.url), adapters={"fake": FakeAdapter()},
                 credentials={folder: FakeCredential(("fake-b",))})
    status, _, answer = ask(port, path="/fake/turn", headers={"x-fake-session": "s1"})
    assert (status, answer) == (200, b"ok")
    assert [(r["path"], r["token"]) for r in upstream.requests] == [("/turn", "main"), ("/turn", "fake-b")]
    assert start.proxy.providers["fake"].mark() == (4_000_000_000, folder)
    assert [x["provider"] for x in events(state, "switch")] == ["fake"]
    pins = json.loads((state / "pins.json").read_text())
    assert list(pins) == ["fake:s1"]
    assert status_of(port)["providers"]["fake"]["answering"] == "fake-b"


def test_a_fake_provider_passes_what_is_not_a_turn(upstream, start, state, isolated):
    folder = isolated / ".fake-b"
    port = start(providers=fake_only(state, folder, upstream.url), adapters={"fake": FakeAdapter()},
                 credentials={folder: FakeCredential(("fake-b",))})
    start.proxy.providers["fake"].mark_ = (4_000_000_000, folder)
    ask(port, path="/fake/other")
    ask(port, path="/fake/turn")
    assert [(r["path"], r["token"]) for r in upstream.requests] == [("/other", "main"), ("/turn", "fake-b")]


def test_a_path_no_provider_serves_is_a_404(upstream, start, state, isolated):
    port = start(providers=fake_only(state, isolated / ".fake-b", upstream.url), adapters={"fake": FakeAdapter()})
    assert ask(port, path="/v1/messages")[0] == 404
    assert ask(port, path="/fakeish/turn")[0] == 404
    assert upstream.requests == []


def test_the_longest_prefix_wins_and_claude_keeps_the_root(upstream, start, state, isolated, b):
    folder = isolated / ".fake-b"
    providers = {"claude": ondeck.ProviderConfig([ondeck.Seat(b)], "unused", upstream.url),
                 **fake_only(state, folder, upstream.url)}
    port = start(providers=providers, adapters={"fake": FakeAdapter()},
                 credentials={b: FakeCredential(("claude-b",)), folder: FakeCredential(("fake-b",))})
    start.proxy.providers["fake"].mark_ = (4_000_000_000, folder)
    ask(port, path="/fake/turn")
    ask(port, path="/fakeish/turn")
    ask(port, path="/v1/messages")
    assert [(r["path"], r["token"]) for r in upstream.requests] == \
        [("/turn", "fake-b"), ("/fakeish/turn", "main"), ("/v1/messages", "main")]


def test_the_upstream_s_own_path_comes_first(upstream, start, state, isolated):
    folder = isolated / ".fake-b"
    port = start(providers=fake_only(state, folder, upstream.url + "/base/"), adapters={"fake": FakeAdapter()})
    ask(port, path="/fake/turn?x=1")
    assert upstream.requests[0]["path"] == "/base/turn?x=1"


def test_the_providers_do_not_share_their_state(upstream, start, state, isolated, b):
    folder = logged_in(isolated / ".fake-b")
    providers = {"claude": ondeck.ProviderConfig([ondeck.Seat(b)], "unused", upstream.url),
                 **fake_only(state, folder, upstream.url)}
    upstream.answers["main"] = (429, {"x-fake-quota": "4000000000"}, b"limit")
    port = start(providers=providers, adapters={"fake": FakeAdapter()},
                 credentials={b: FakeCredential(("claude-b",)), folder: FakeCredential(("fake-b",))})
    ask(port, path="/fake/turn")
    assert start.proxy.providers["claude"].mark() is None
    assert ask(port, path="/v1/messages")[0] == 429  # the fake's quota header is nothing to Claude
    saved = json.loads((state / "state.json").read_text())
    assert saved["fake"]["main_out_until"] == 4_000_000_000 and saved["claude"]["main_out_until"] is None


def test_a_pin_is_keyed_by_provider(upstream, start, state, isolated):
    folder = isolated / ".fake-b"
    port = start(providers=fake_only(state, folder, upstream.url), adapters={"fake": FakeAdapter()},
                 credentials={folder: FakeCredential(("fake-b",))})
    now = time.time()
    start.proxy.pins["claude:s1"] = ondeck.Pin(folder, now, now)  # another provider's pin with the same id
    ask(port, path="/fake/turn", headers={"x-fake-session": "s1"})
    assert upstream.tokens() == ["main"]
