"""Extensions, API 1: after_queue, pin_target, on_event, routes and background. An extension's exception is an
`extension_error` line, and the request goes on as if the extension were not there."""

from __future__ import annotations

import http.client
import json
import threading
import types

import ondeck
from conftest import QUOTA, SID, ask, events


def extension(name="ext", **hooks) -> ondeck.Extension:
    module = types.ModuleType(name)
    for hook, function in hooks.items():
        setattr(module, hook, function)
    return ondeck.Extension(name, module)


def boom(*_args):
    raise RuntimeError("boom")


def all_out(upstream):
    upstream.answers["main"] = (429, QUOTA, b"from the main")
    upstream.answers["reserve-1"] = (429, QUOTA, b"the reserve too")


def test_after_queue_answers_when_the_whole_queue_is_out(upstream, start):
    all_out(upstream)
    seen = []

    def after_queue(provider, request, origin):
        seen.append((provider, request.method, request.path, request.body, request.session, origin))
        return ondeck.Response(200, [("content-type", "text/plain")], b"from the extension")

    port = start(extensions=[extension(after_queue=after_queue)])
    status, headers, answer = ask(port, body=b'{"x":1}', headers={"X-Claude-Code-Session-Id": SID})
    assert (status, answer) == (200, b"from the extension") and headers["content-type"] == "text/plain"
    assert seen == [("claude", "POST", "/v1/messages?beta=true", b'{"x":1}', SID, None)]


def test_after_queue_with_none_or_an_error_leaves_the_429(upstream, start, state):
    all_out(upstream)
    port = start(extensions=[extension("quiet", after_queue=lambda *a: None), extension("loud", after_queue=boom)])
    status, _, answer = ask(port)
    assert (status, answer) == (429, b"from the main")
    assert [(x["extension"], x["hook"], x["error"]) for x in events(state, "extension_error")] == \
        [("loud", "after_queue", "RuntimeError")]


def test_after_queue_is_not_asked_while_an_account_answers(upstream, start):
    upstream.answers["main"] = (429, QUOTA, b"from the main")
    port = start(extensions=[extension(after_queue=boom)])
    assert ask(port)[2] == b"ok"


def test_a_streamed_answer_goes_out_as_it_comes(upstream, start):
    all_out(upstream)
    port = start(extensions=[extension(after_queue=lambda *a: ondeck.Response(200, [], iter([b"one ", b"two"])))])
    assert ask(port)[2] == b"one two"


def test_a_pin_target_takes_the_session_to_its_extension(upstream, start, state):
    all_out(upstream)
    calls = []

    def after_queue(provider, request, origin):
        calls.append(request.session)
        return ondeck.Response(200, [], b"from the step", pin="step:0")

    def pin_target(provider, session):
        pin = start.proxy.pin_live(provider, session, start.proxy.clock())
        return pin.account if pin is not None and pin.account == "step:0" else None

    port = start(extensions=[extension(after_queue=after_queue, pin_target=pin_target)])
    assert ask(port, headers={"X-Claude-Code-Session-Id": SID})[2] == b"from the step"
    assert json.loads((state / "pins.json").read_text())[f"claude:{SID}"]["account"] == "step:0"
    tried = len(upstream.requests)
    assert ask(port, headers={"X-Claude-Code-Session-Id": SID})[2] == b"from the step"
    assert len(upstream.requests) == tried  # straight to the extension, no account asked
    assert calls == [SID, SID]
    assert ondeck.Proxy.sessions(start.proxy, "claude") == {"step:0": 1}


def test_a_pin_target_that_fails_is_no_pin(upstream, start, state):
    port = start(extensions=[extension(pin_target=boom)])
    assert ask(port, headers={"X-Claude-Code-Session-Id": SID})[2] == b"ok"
    assert [x["hook"] for x in events(state, "extension_error")] == ["pin_target"]


def test_on_event_sees_every_line_and_its_errors_change_nothing(upstream, start, state):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    lines = []
    port = start(extensions=[extension("listen", on_event=lines.append), extension("broken", on_event=boom)])
    assert ask(port)[2] == b"ok"
    assert [x["event"] for x in lines] == ["switch", "account"]
    errors = events(state, "extension_error")
    assert [(x["extension"], x["hook"]) for x in errors] == [("broken", "on_event")]  # the second kept back
    assert all(x["event"] != "extension_error" for x in lines)


def test_a_route_answers_under_ondeck(upstream, start, state):
    def hello(request):
        return ondeck.Response(200, [("content-type", "application/json")], b'{"hello":1}')

    port = start(extensions=[extension(routes=lambda: {"/_ondeck/hello": hello, "/_ondeck/fails": boom,
                                                        "/elsewhere": hello})])
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", "/_ondeck/hello")
    assert c.getresponse().read() == b'{"hello":1}'
    c.request("GET", "/_ondeck/fails")
    answer = c.getresponse()
    assert answer.status == 500 and b"extension" in answer.read()
    c.request("GET", "/_ondeck/nothing")
    answer = c.getresponse()
    assert answer.status == 404 and answer.read()
    c.request("GET", "/_ondeck")
    assert c.getresponse().status == 200
    assert ask(port, path="/elsewhere", method="GET", body=None)[2] == b"ok"  # not the extension's: upstream
    assert [x["hook"] for x in events(state, "extension_error")] == ["routes"]


def test_background_runs_in_its_own_thread(start, state):
    ran = threading.Event()

    def background(proxy, stop):
        assert isinstance(proxy, ondeck.Proxy) and isinstance(stop, threading.Event)
        ran.set()

    start(extensions=[extension("works", background=background), extension("fails", background=boom)])
    threads = start.proxy.start_background()
    for thread in threads:
        thread.join(5)
    assert ran.is_set()
    assert [(x["extension"], x["hook"]) for x in events(state, "extension_error")] == [("fails", "background")]


def test_extensions_load_by_path(start, state, tmp_path):
    good = tmp_path / "good_ext.py"
    good.write_text("ONDECK_API = 1\nSEEN = []\ndef on_event(line):\n    SEEN.append(line['event'])\n")
    broken = tmp_path / "broken_ext.py"
    broken.write_text("def on_event(:\n")
    newer = tmp_path / "newer_ext.py"
    newer.write_text("ONDECK_API = 3\n")
    start()
    start.proxy.config = start.proxy.config._replace(extensions=[good, broken, tmp_path / "missing.py", newer])
    start.proxy.load_extensions()
    assert [e.name for e in start.proxy.extensions] == ["good_ext"]
    assert [(x["extension"], x["hook"]) for x in events(state, "extension_error")] == \
        [("broken_ext", "load"), ("missing", "load"), ("newer_ext", "load")]
    start.proxy.note(event="started")
    assert start.proxy.extensions[0].module.SEEN[-1] == "started"


def test_a_streamed_body_that_fails_ends_the_stream_cleanly(upstream, start, state):
    all_out(upstream)

    def body():
        yield b"part one"
        raise LookupError("broken generator")

    port = start(extensions=[extension(after_queue=lambda *a: ondeck.Response(200, [], body()))])
    assert ask(port)[::2] == (200, b"part one")
    assert [(x["hook"], x["error"]) for x in events(state, "extension_error")] == [("after_queue", "LookupError")]


def test_a_route_whose_stream_fails_ends_cleanly(upstream, start, state):
    def body():
        yield b"{"
        raise LookupError("broken generator")

    port = start(extensions=[extension(routes=lambda: {"/_ondeck/x": lambda r: ondeck.Response(200, [], body())})])
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", "/_ondeck/x")
    assert c.getresponse().read() == b"{"
    assert [(x["hook"], x["error"]) for x in events(state, "extension_error")] == [("routes", "LookupError")]


def test_an_extension_that_exits_while_loading_is_left_out(start, state, tmp_path):
    leaving = tmp_path / "leaving_ext.py"
    leaving.write_text("import sys\nsys.exit(3)\n")
    start()
    start.proxy.config = start.proxy.config._replace(extensions=[leaving])
    start.proxy.load_extensions()
    assert start.proxy.extensions == []
    assert [(x["hook"], x["error"]) for x in events(state, "extension_error")] == [("load", "SystemExit")]


def test_on_event_never_runs_while_the_provider_is_locked(upstream, start):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    free = []

    def on_event(line):
        lock = start.proxy.providers["claude"].lock
        got = lock.acquire(blocking=False)
        if got:
            lock.release()
        free.append((line["event"], got))

    port = start(extensions=[extension(on_event=on_event)])
    assert ask(port)[2] == b"ok"
    assert free == [("switch", True), ("account", True)]
