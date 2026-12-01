"""Extensions, API 2: read_mark, on_pin, pin_target with the request, the pin of an extension in the diary, and
routes on any path under `/_`."""

from __future__ import annotations

import http.client
import json
import types
import uuid

import ondeck
from conftest import QUOTA, RESET, SID, ask, events, put_mark  # noqa: F401


def v2(name="ext", **hooks) -> ondeck.Extension:
    module = types.ModuleType(name)
    module.ONDECK_API = 2
    for hook, function in hooks.items():
        setattr(module, hook, function)
    return ondeck.Extension(name, module)


def boom(*_args):
    raise RuntimeError("boom")


# --- read_mark ----------------------------------------------------------------------------------------------


def test_a_mark_written_outside_moves_the_turns_and_one_removed_brings_them_back(upstream, start, b):
    marks = {}
    port = start(extensions=[v2(read_mark=marks.get)])
    marks["claude"] = (RESET, str(b))
    assert ask(port)[2] == b"ok"
    del marks["claude"]
    assert ask(port)[2] == b"ok"
    assert upstream.tokens() == ["reserve-1", "main"]


def test_read_mark_wins_over_the_mark_in_memory(upstream, start, b):
    port = start(extensions=[v2(read_mark=lambda provider: None)])
    put_mark(start.proxy, b, RESET)
    assert ask(port)[2] == b"ok"
    assert upstream.tokens() == ["main"]


def test_a_mark_that_ended_is_no_mark(upstream, start, b):
    port = start(extensions=[v2(read_mark=lambda provider: (1000, str(b)))])
    assert ask(port)[2] == b"ok"
    assert upstream.tokens() == ["main"]


def test_read_mark_that_fails_falls_back_on_the_memory(upstream, start, state, b):
    port = start(extensions=[v2("broken", read_mark=boom)])
    put_mark(start.proxy, b, RESET)
    assert ask(port)[2] == b"ok"
    assert upstream.tokens() == ["reserve-1"]
    errors = events(state, "extension_error")
    assert errors and {(x["extension"], x["hook"], x["error"]) for x in errors} == \
        {("broken", "read_mark", "RuntimeError")}


def test_read_mark_out_of_shape_falls_back_on_the_memory(upstream, start, state, b):
    port = start(extensions=[v2(read_mark=lambda provider: ("soon", str(b)))])
    put_mark(start.proxy, b, RESET)
    assert ask(port)[2] == b"ok"
    assert upstream.tokens() == ["reserve-1"]
    assert {x["error"] for x in events(state, "extension_error")} == {"TypeError"}


def test_an_api_1_read_mark_is_never_asked(upstream, start, b):
    module = types.ModuleType("old")
    module.read_mark = boom
    port = start(extensions=[ondeck.Extension("old", module)])
    put_mark(start.proxy, b, RESET)
    assert ask(port)[2] == b"ok"
    assert upstream.tokens() == ["reserve-1"]


def test_the_core_s_own_mark_reaches_the_state_and_on_event_with_its_folder(upstream, start, state, b):
    """The extension that reads the mark keeps it from the `switch` line: the turn that ran out on the main goes
    on the reserve at once, and the next one goes there straight."""
    upstream.answers["main"] = (429, QUOTA, b"limit")
    marks = {}

    def on_event(line):
        if line["event"] == "switch":
            marks[line["provider"]] = (line["until"], line["dir"])

    port = start(extensions=[v2(read_mark=marks.get, on_event=on_event)])
    assert ask(port)[2] == b"ok"
    assert ask(port)[2] == b"ok"
    assert upstream.tokens() == ["main", "reserve-1", "reserve-1"]
    assert marks == {"claude": (RESET, str(b))}
    switch, = events(state, "switch")
    assert (switch["account"], switch["until"]) == ("claude-b", RESET) and "dir" not in switch  # the file: a name
    saved = json.loads((state / "state.json").read_text())["claude"]
    assert saved == {"main_out_until": RESET, "answering": str(b)}


# --- on_pin -------------------------------------------------------------------------------------------------


def test_on_pin_hears_every_pin_with_the_whole_session_id(upstream, start, b):
    now = [1_800_000_000.0]
    heard = []
    port = start(clock=lambda: now[0], extensions=[v2(on_pin=lambda *args: heard.append(args))])
    assert ask(port, headers={"X-Claude-Code-Session-Id": SID})[2] == b"ok"
    put_mark(start.proxy, b, RESET)
    now[0] += 5
    assert ask(port, headers={"X-Claude-Code-Session-Id": SID})[2] == b"ok"
    now[0] += 5
    assert ask(port, headers={"X-Claude-Code-Session-Id": SID})[2] == b"ok"
    assert heard == [("claude", SID, None, 1_800_000_000.0), ("claude", SID, str(b), 1_800_000_005.0),
                     ("claude", SID, str(b), 1_800_000_010.0)]


def test_on_pin_hears_an_extension_s_pin(upstream, start):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    upstream.answers["reserve-1"] = (429, QUOTA, b"limit")
    heard = []
    port = start(extensions=[v2(on_pin=lambda *args: heard.append(args[:3]),
                                after_queue=lambda *a: ondeck.Response(200, [], b"step", pin="step:0"))])
    assert ask(port, headers={"X-Claude-Code-Session-Id": SID})[2] == b"step"
    assert heard == [("claude", SID, "step:0")]


def test_on_pin_that_fails_holds_nothing_back(upstream, start, state):
    port = start(extensions=[v2("broken", on_pin=boom)])
    assert ask(port, headers={"X-Claude-Code-Session-Id": SID})[2] == b"ok"
    assert json.loads((state / "pins.json").read_text())[f"claude:{SID}"]["account"] is None
    assert [(x["extension"], x["hook"]) for x in events(state, "extension_error")] == [("broken", "on_pin")]


def test_an_api_1_on_pin_is_never_called(upstream, start):
    module = types.ModuleType("old")
    module.on_pin = boom
    port = start(extensions=[ondeck.Extension("old", module)])
    assert ask(port, headers={"X-Claude-Code-Session-Id": SID})[2] == b"ok"
    assert not events(start.proxy.config.state_dir, "extension_error")


# --- pin_target with the request, and the stage -------------------------------------------------------------


def stepping(upstream, seen):
    """An extension that takes sessions to its own step while their body says `"step"`."""
    upstream.answers["main"] = (429, QUOTA, b"limit")
    upstream.answers["reserve-1"] = (429, QUOTA, b"limit")

    def pin_target(provider, session, request):
        seen.append(("pin_target", request.stage, request.session, request.body))
        return "step:0" if b'"step"' in request.body else None

    def after_queue(provider, request, origin):
        seen.append(("after_queue", request.stage, request.session, request.body))
        return ondeck.Response(200, [], b"from the step", pin="step:0")

    return v2(pin_target=pin_target, after_queue=after_queue)


def test_pin_target_gets_the_whole_request_before_any_account(upstream, start):
    seen = []
    port = start(extensions=[stepping(upstream, seen)])
    sid = {"X-Claude-Code-Session-Id": SID}
    assert ask(port, body=b'{"step":1}', headers=sid)[2] == b"from the step"
    assert upstream.tokens() == []
    assert seen == [("pin_target", "pinned", SID, b'{"step":1}'), ("after_queue", "pinned", SID, b'{"step":1}')]


def test_pin_target_that_lets_go_sends_the_turn_to_the_accounts(upstream, start):
    seen = []
    port = start(extensions=[stepping(upstream, seen)])
    assert ask(port, body=b'{"back":1}', headers={"X-Claude-Code-Session-Id": SID})[2] == b"from the step"
    assert upstream.tokens() == ["main", "reserve-1"]
    assert [x[:2] for x in seen] == [("pin_target", "pinned"), ("after_queue", "queue_out")]


def test_an_api_1_pin_target_gets_two_arguments(upstream, start):
    seen = []
    module = types.ModuleType("old")
    module.pin_target = lambda provider, session: seen.append((provider, session))
    port = start(extensions=[ondeck.Extension("old", module)])
    assert ask(port, headers={"X-Claude-Code-Session-Id": SID})[2] == b"ok"
    assert seen == [("claude", SID)]


def test_a_request_has_no_stage_by_default():
    assert ondeck.Request("claude", "POST", "/", [], b"").stage is None


# --- an extension's pin in the diary -------------------------------------------------------------------------


def test_a_session_that_goes_to_an_extension_and_back_has_both_lines(upstream, start, state):
    seen = []
    port = start(extensions=[stepping(upstream, seen)])
    sid = {"X-Claude-Code-Session-Id": SID}
    assert ask(port, body=b'{"back":1}', headers=sid)[2] == b"from the step"
    upstream.answers["main"] = (200, {}, b"the main again")
    assert ask(port, body=b'{"back":2}', headers=sid)[2] == b"the main again"
    lines = [(x["event"], x["account"]) for x in events(state, "pinned") + events(state, "account")]
    assert lines == [("pinned", "step:0"), ("account", "main")]


def test_an_extension_s_answer_with_a_pin_and_no_session_is_who_answered(upstream, start, state):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    upstream.answers["reserve-1"] = (429, QUOTA, b"limit")
    port = start(extensions=[v2(after_queue=lambda *a: ondeck.Response(200, [], b"step", pin="step:0"))])
    assert ask(port)[2] == b"step"
    assert [x["account"] for x in events(state, "account")] == ["step:0"]


# --- routes under /_ ----------------------------------------------------------------------------------------


def get(port, path):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", path)
    answer = c.getresponse()
    return answer.status, answer.read()


def answering(text):
    return lambda request: ondeck.Response(200, [("content-type", "text/plain")], text)


def test_an_api_2_route_may_be_any_path_under_an_underscore(upstream, start):
    table = {"/_status": answering(b"status"), "/_status/more": answering(b"more"), "/_ondeck/x": answering(b"x"),
             "/_ondeck": answering(b"taken"), "/elsewhere": answering(b"no")}
    port = start(extensions=[v2(routes=lambda: table)])
    assert get(port, "/_status") == (200, b"status")
    assert get(port, "/_status?full=1") == (200, b"status")
    assert get(port, "/_status/more") == (200, b"more")
    assert get(port, "/_ondeck/x") == (200, b"x")
    status, body = get(port, "/_ondeck")
    assert status == 200 and json.loads(body)["version"] == ondeck.__version__  # the core's, never an extension's
    assert get(port, "/elsewhere") == (200, b"ok")  # upstream
    assert get(port, "/_unclaimed") == (200, b"ok")  # upstream, as before
    assert get(port, "/_ondeck/nothing")[0] == 404
    assert [r["path"] for r in upstream.requests] == ["/elsewhere", "/_unclaimed"]


def test_an_api_1_route_stays_under_ondeck(upstream, start):
    module = types.ModuleType("old")
    module.routes = lambda: {"/_status": answering(b"status"), "/_ondeck/old": answering(b"old")}
    port = start(extensions=[ondeck.Extension("old", module)])
    assert get(port, "/_status") == (200, b"ok")  # upstream
    assert get(port, "/_ondeck/old") == (200, b"old")


# --- extension_error lines, at most one per (extension, hook) a minute --------------------------------------


def test_a_broken_hook_writes_one_line_a_minute_and_then_says_how_many_it_kept_back(upstream, start, state, b):
    now = [1_800_000_000.0]
    port = start(clock=lambda: now[0], extensions=[v2("broken", read_mark=boom, on_pin=boom)])
    put_mark(start.proxy, b, RESET)

    def turn():  # a new session each time: no pin, so the mark (and read_mark) is looked at several times
        return ask(port, headers={"X-Claude-Code-Session-Id": str(uuid.uuid4())})[2]

    assert turn() == b"ok"
    first = events(state, "extension_error")
    assert [(x["hook"], x.get("suppressed")) for x in first] == [("read_mark", None), ("on_pin", None)]
    assert turn() == b"ok"
    now[0] += 59
    assert turn() == b"ok"
    assert len(events(state, "extension_error")) == 2
    now[0] += 1
    assert turn() == b"ok"
    later = events(state, "extension_error")[2:]
    assert [x["hook"] for x in later] == ["read_mark", "on_pin"]
    assert later[0]["suppressed"] > 2 and later[1]["suppressed"] == 2  # on_pin: once per request


def test_each_extension_and_hook_has_its_own_minute(upstream, start, state):
    upstream.answers["main"] = (429, QUOTA, b"limit")
    port = start(extensions=[v2("one", on_event=boom), v2("two", on_event=boom)])
    assert ask(port)[2] == b"ok"
    assert ask(port)[2] == b"ok"
    assert [(x["extension"], x["hook"]) for x in events(state, "extension_error")] == \
        [("one", "on_event"), ("two", "on_event")]

