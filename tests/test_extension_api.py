"""Extensions, API 2: the version a module declares, the core registered as `ondeck` for the extensions it loads,
`configure(options)` and `attach(proxy)`."""

from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

import ondeck
from conftest import events


def module_file(tmp_path, name, text):
    path = tmp_path / f"{name}.py"
    path.write_text(text)
    return path


def load(start, items):
    start()
    start.proxy.config = start.proxy.config._replace(extensions=list(items))
    start.proxy.load_extensions()
    return start.proxy.extensions


def test_the_newest_api_is_2():
    assert ondeck.EXTENSION_API == 2


def test_a_module_declares_api_1_or_2_and_one_that_declares_nothing_is_api_1(start, state, tmp_path):
    loaded = load(start, [module_file(tmp_path, "plain_ext", "X = 1\n"),
                          module_file(tmp_path, "one_ext", "ONDECK_API = 1\n"),
                          module_file(tmp_path, "two_ext", "ONDECK_API = 2\n"),
                          module_file(tmp_path, "three_ext", "ONDECK_API = 3\n"),
                          module_file(tmp_path, "text_ext", "ONDECK_API = '2'\n")])
    assert [(e.name, e.api) for e in loaded] == [("plain_ext", 1), ("one_ext", 1), ("two_ext", 2)]
    assert [(x["extension"], x["hook"]) for x in events(state, "extension_error")] == \
        [("three_ext", "load"), ("text_ext", "load")]


# --- the core registered, and attach ------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_an_extension_under_python_dash_i_imports_the_running_core(tmp_path):
    """`python3 -I ondeck.py run` puts no folder on sys.path, and the core runs as `__main__`: the extension's
    `import ondeck` must find the running core, and its Response must be the core's own."""
    extension = module_file(tmp_path, "uses_core", (
        "import ondeck\n"
        "ONDECK_API = 2\n"
        "SEEN = {}\n"
        "def attach(proxy):\n"
        "    SEEN['proxy'] = isinstance(proxy, ondeck.Proxy)\n"
        "def routes():\n"
        "    return {'/_ondeck/hello': lambda request: ondeck.Response(\n"
        "        200, [('content-type', 'application/json')], ondeck.json.dumps(SEEN).encode())}\n"))
    port = free_port()
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"port": port, "state_dir": str(tmp_path / "state"), "claude": {"queue": []},
                                  "extensions": [str(extension)]}))
    process = subprocess.Popen([sys.executable, "-I", str(ROOT / "ondeck.py"), "run", "--config", str(config)],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        for _ in range(100):
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                c.request("GET", "/_ondeck/hello")
                answer = c.getresponse()
                break
            except OSError:
                time.sleep(0.1)
        else:
            raise AssertionError("ondeck run never answered")
        assert (answer.status, json.loads(answer.read())) == (200, {"proxy": True})
    finally:
        process.terminate()
        output = process.communicate(timeout=10)[0]
    assert b"Traceback" not in output
    lines = [json.loads(x) for x in (tmp_path / "state" / "diary.jsonl").read_text().splitlines()]
    assert [x["event"] for x in lines] == ["started"]


def recorder(api=2, fail=None):
    calls = []
    module = types.ModuleType("rec")
    module.ONDECK_API = api

    def hook(name, value=None):
        def call(*args):
            calls.append(name)
            if name == fail:
                raise RuntimeError(name)
            return value
        return call

    module.attach = hook("attach")
    module.routes = hook("routes", {"/_ondeck/rec": lambda r: ondeck.Response(200, [], b"rec")})
    module.background = hook("background")
    return ondeck.Extension("rec", module), calls


def test_attach_comes_before_routes_and_background(start):
    extension, calls = recorder()
    start(extensions=[extension])
    assert calls == ["attach", "routes"]
    for thread in start.proxy.start_background():
        thread.join(5)
    assert calls == ["attach", "routes", "background"]


def test_attach_hands_over_the_proxy(start):
    seen = []
    module = types.ModuleType("m")
    module.ONDECK_API = 2
    module.attach = seen.append
    start(extensions=[ondeck.Extension("m", module)])
    assert seen == [start.proxy]


def test_an_extension_whose_attach_fails_is_left_out(start, state):
    extension, calls = recorder(fail="attach")
    start(extensions=[extension])
    assert calls == ["attach"]
    assert start.proxy.extensions == [] and start.proxy.routes == {}
    assert [(x["extension"], x["hook"], x["error"]) for x in events(state, "extension_error")] == \
        [("rec", "attach", "RuntimeError")]


def test_an_api_1_module_is_never_attached(start):
    extension, calls = recorder(api=1)
    start(extensions=[extension])
    assert calls == ["routes"]


def test_extensions_loaded_by_path_are_attached_once(start, tmp_path):
    path = module_file(tmp_path, "counted_ext", "ONDECK_API = 2\nATTACHED = []\ndef attach(proxy):\n"
                                                "    ATTACHED.append(proxy)\n")
    loaded = load(start, [path])
    assert loaded[0].module.ATTACHED == [start.proxy]


# --- options ------------------------------------------------------------------------------------------------


def write_config(tmp_path, extensions):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"claude": {"queue": []}, "extensions": extensions}))
    return path


def test_an_extension_item_is_a_path_or_a_path_with_options(tmp_path, isolated):
    config = ondeck.load_config(write_config(tmp_path, [
        "~/a.py", {"path": "~/b.py", "options": {"name": "x", "limit": 3}}, {"path": "~/c.py"}]))
    assert config.extensions == [ondeck.ExtensionSource(isolated / "a.py", {}),
                                 ondeck.ExtensionSource(isolated / "b.py", {"name": "x", "limit": 3}),
                                 ondeck.ExtensionSource(isolated / "c.py", {})]


@pytest.mark.parametrize("item", [3, "", {"options": {}}, {"path": ""}, {"path": "a.py", "options": []},
                                  {"path": "a.py", "options": None}, {"path": "a.py", "other": 1}])
def test_an_extension_item_out_of_shape_is_a_config_error(tmp_path, item):
    with pytest.raises(ondeck.ConfigError, match="extensions"):
        ondeck.load_config(write_config(tmp_path, [item]))


def configurable(api=2, fail=None):
    calls = []
    module = types.ModuleType("conf")
    module.ONDECK_API = api

    def configure(options):
        calls.append(("configure", options))
        if fail == "configure":
            raise ValueError("bad options")

    module.configure = configure
    module.attach = lambda proxy: calls.append(("attach",))
    return module, calls


def test_configure_gets_the_options_before_attach(start, tmp_path):
    path = module_file(tmp_path, "conf_ext", "ONDECK_API = 2\nCALLS = []\n"
                                             "def configure(options):\n    CALLS.append(('configure', options))\n"
                                             "def attach(proxy):\n    CALLS.append(('attach',))\n")
    plain = module_file(tmp_path, "plain_conf_ext", "ONDECK_API = 2\nCALLS = []\n"
                                                    "def configure(options):\n    CALLS.append(options)\n")
    loaded = load(start, [ondeck.ExtensionSource(path, {"name": "x"}), plain])
    assert loaded[0].module.CALLS == [("configure", {"name": "x"}), ("attach",)]
    assert loaded[1].module.CALLS == [{}]


def test_an_extension_whose_configure_fails_is_left_out(start, state):
    module, calls = configurable(fail="configure")
    start(extensions=[ondeck.Extension("conf", module, {"a": 1})])
    assert calls == [("configure", {"a": 1})]
    assert start.proxy.extensions == []
    assert [(x["hook"], x["error"]) for x in events(state, "extension_error")] == [("configure", "ValueError")]


def test_an_api_1_module_is_never_configured(start):
    module, calls = configurable(api=1)
    start(extensions=[ondeck.Extension("conf", module, {"a": 1})])
    assert calls == []
