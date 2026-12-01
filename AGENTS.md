# AGENTS.md

Guidance for anyone, human or agent, changing ondeck.

## What this is

`ondeck.py` is the whole program: one module, standard library only, Python 3.9 or newer. A core that knows no
provider, and adapters (Claude Code, and Codex as an experiment) that know one. Keep it one file: people vendor it.

## The three rules

Every change keeps these. A test guards each one.

1. The request body never changes, not one byte.
2. Only the credential changes, only on a turn (`adapter.is_turn`), and only while the main account is out or a
   pin says so. The main account's credential is never read.
3. Whatever cannot be swapped passes through as it came. When in doubt, the client sees what it would have seen
   with no proxy.

Before any of that, a request must be addressed to ondeck's own loopback host and port, carry no `Origin` and no
cross-site `Sec-Fetch-Site`, and, to be swapped, bring its own credential: a web page in the person's browser must
never be able to spend a reserve account. `tests/test_guards.py` holds these.

And: a queue account's token stays in memory and is never refreshed by ondeck itself (the agent refreshes it).
The diary never holds a header, a body, a token or a session id.

## Code

- Python 3.9: `from __future__ import annotations` at the top; no `match`, no `X | Y` outside annotations.
- No dependency, ever. If you need one, the answer is a smaller design.
- English everywhere: code, comments, diary events, tests, commit messages.
- A new provider is an adapter class with `name`, `prefix`, `upstream`, `swap`, `is_turn`, `session`,
  `model_family`, `classify`, `classify_message`, `credential` and, optionally, `swap_for`, `credential_headers`,
  `logged_in` and `launcher`. For `setup` and `doctor` it also says `title`, `home_dir` (its main folder in the
  home, whose siblings `setup` looks at), `config_env` (the variable that points the agent at another folder) and,
  when it can, `token_end(folder)`. The shell launcher is built from `launcher(port)` alone: a new adapter enters it
  without touching it. `swap` is "replay" (a turn is one whole request, resent on the next account) or
  "reconnect" (a turn is a WebSocket: the core tunnels it, reads the server's messages with `classify_message`, and
  on a quota limit closes the agent's socket so it reconnects); `swap_for(method, headers)` says it per request. The
  core must not learn anything about it; `tests/test_core.py` and `tests/test_websocket.py` run the core with fake
  adapters to prove that.
- The state files (`state.json`, `pins.json`) and the diary's event names are a contract other tools read. A
  change to them is a change in README.md and CHANGELOG.md too.

## Extensions (API 2)

The hooks, the `Request` and the `Response` are in README.md, "Extensions". A module declares the API it was
written for in `ONDECK_API` (`EXTENSION_APIS` lists the ones served; none declared is API 1), and an API 1 module
gets exactly the API 1 surface: the hooks API 2 added are never called on it, and its routes stay under
`/_ondeck/`. Any exception is an `extension_error` line (through `Proxy.extension_error`, which keeps a failing
hook to one line a minute) and the request goes on as if the extension were not there. Do not grow this surface,
`Proxy.adopt_pins` included, without bumping `EXTENSION_API`.

## Tests

Test first: one behaviour, a failing test, then the code. Tests never touch the network outside loopback, the
real HOME, the Keychain or a real credential file: use `tmp_path`, the in-process fake upstreams in
`tests/conftest.py` (HTTP) and `tests/wsfake.py` (WebSocket, with a client that reconnects as Codex does), and
injected fake credentials. A fake JWT is built at run time, never pasted as text. `conftest.py` fails any test where ondeck would start a
subprocess on its own.

The install commands (`setup`, `service`, `doctor`, `uninstall`) act on a `Host`: a home folder, an environment, a
system ("darwin", "linux" or "windows") and the one runner of system commands (launchctl, systemctl, reg, taskkill,
the agents' `--version`). Tests build one over the temporary home with `make_host`, whose fake runner only writes
each line down, so every system is tested on any machine and nothing runs for real. A pid is only ever taken from
the pidfile `ondeck run` writes, never from the network.

    make test      # pytest, on Python 3.9 and on a current Python
    make lint      # py_compile and ruff
    make e2e       # the real `ondeck run` against a fake upstream (not on macOS)
    make rehearse  # uv tool install into a temporary HOME, setup, doctor, uninstall (Linux, fake systemctl)

## Commits

Small steps, English messages, one behaviour each. Never commit a login (`.credentials.json`, `auth.json`), a
real token, a personal path or a real account name; use `~/.claude-b`, `fake-token-*` and `example.com`.
