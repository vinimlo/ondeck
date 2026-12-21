# ondeck

> **Pre-release.** Nothing is on PyPI yet: until it is, install from GitHub (below). Claude Code is supported;
> Codex is an experiment.

*Your next account is on deck.*

You are deep in a session with your coding agent, the context is warm, the plan is half done, and
then: quota. ondeck is a small local proxy that sees that coming. When the account at bat runs out,
the same request goes out again on the next account in your queue, and your session never notices
the change at the plate.

    uv tool install git+https://github.com/vinimlo/ondeck && ondeck setup

That's it. `setup` finds the agent folders you are logged into, writes one config file, starts
ondeck when you log in, and teaches your shell to send `claude` and `codex` through it, but only
while it is actually running.

| Agent | Status |
|---|---|
| Claude Code | supported |
| Codex | experimental: tested on one account; [two-account reports wanted](#codex-is-experimental) |

## The three rules

Every change to ondeck keeps these, and a test guards each one.

1. The request body never changes, not one byte.
2. Only the credential changes, only on a turn, and only while your main account is out of quota (or a session is
   pinned to a reserve account). Your main account's credential is never read.
3. Whatever cannot be swapped passes through as it came. When in doubt, your agent sees what it would have seen
   with no proxy.

## What it does, and what it won't do

- It listens on loopback only. Nothing leaves your machine that your agent wasn't already sending.
- It answers only requests addressed to `127.0.0.1`, `localhost` or `[::1]` on its own port, refuses anything a
  web browser sends, and only ever swaps the credential of a request that brought its own. A web page you visit
  cannot borrow your reserve accounts.
- It never touches a request body. On a turn, while your main account is out, it swaps the
  credential headers, and that's all.
- It never reads your main account's credentials: they come in with each request and leave as
  they came. Your reserve accounts' tokens are read from where your agent keeps them, held in
  memory, and never refreshed here. Your agent does the refreshing, as it always did.
- One module, standard library only, Python 3.9 or newer. macOS, Linux and Windows.
- If ondeck isn't running, your agent opens directly. Nobody gets left on the bench.

## Before you play

- Using several subscription accounts and switching between them when one runs out of quota is a
  use that the providers' terms may restrict. Check the terms that apply to your accounts.
- With `ANTHROPIC_BASE_URL` pointing anywhere but `api.anthropic.com`, Claude Code turns Remote
  Control off.
- ondeck relies on headers and routes that the agents and their APIs send today but do not
  document. A new agent release can change them. Each ondeck release lists the versions it was
  tested with, and `ondeck doctor` tells you when yours differs.

## Installing

You need [uv](https://docs.astral.sh/uv/) (or pipx), git, and Python 3.9 or newer, which uv fetches if you have none.

    uv tool install git+https://github.com/vinimlo/ondeck && ondeck setup

(`pipx install git+https://github.com/vinimlo/ondeck && ondeck setup` does the same. Once ondeck is on PyPI, this
becomes `uv tool install ondeck`.) First log your reserve accounts into their own agent folders:
`CLAUDE_CONFIG_DIR=~/.claude-b claude`, then `/login`; for Codex, `CODEX_HOME=~/.codex-b codex`, then log in.
`setup` asks before every write, and does this:

1. It finds the folders you are logged into: `~/.claude*` and `~/.codex*`, plus the ones `CLAUDE_CONFIG_DIR` and
   `CODEX_HOME` name. `~/.claude` and `~/.codex` are your main accounts and never enter a queue. Each provider's
   queue is proposed in name order, and printed in full before anything is written.

   **Check the proposed queue.** Every logged-in sibling folder is taken as a reserve account, and ondeck cannot
   tell a reserve from a folder another tool keeps for a different profile (a `~/.claude-work` that a profile
   switcher uses, say): put in the queue only the accounts you want spent when your main one runs out. With
   `--yes` nobody is asked, so read the queue `setup` printed, and edit the config if it holds a folder that is not
   a reserve.
2. It writes `~/.config/ondeck/config.json` (on Windows, `%APPDATA%\ondeck\config.json`). A config you already
   have is only added to: new folders go at the end of the queue, nothing is removed or reordered, and the former
   file is kept as `config.json.bak-<date>`. `--port` picks the port of a new config.
3. It installs the user service, which starts ondeck when you log in: a LaunchAgent on macOS
   (`~/Library/LaunchAgents/io.github.ondeck.plist`; `--label` changes the name, in letters, digits, `.`, `_` and
   `-`), a `systemd --user` unit on Linux,
   and the `Run` value of `HKCU` on Windows, which needs no administrator. The service runs the stable `ondeck` in
   `~/.local/bin` (`ondeckw` on Windows, with no console window), never a path inside the tool's environment, so an
   upgrade does not break it.
4. It writes the shell launcher (`shell.zsh`, `shell.bash` and `shell.ps1` next to the config) and adds one line
   to your shell's startup file (`~/.zshrc`, `~/.bashrc`, `~/.bash_profile` on macOS, or the PowerShell profile)
   to source it. The line ends in `# added by ondeck setup; ondeck uninstall removes it`, and it is added only once.
   A startup file that is a link (into a dotfiles repository, say) stays a link: the file it points to gets the
   line, and keeps its mode. Before adding the line, `setup` asks your shell whether `claude` or `codex` is already
   a function or an alias of yours. If one is, it does not add the line, because ondeck's launcher, loaded after
   yours, would replace it; it tells you what to do instead. If your shell gives no answer within 5 seconds (a
   startup file that attaches tmux or runs `exec`, say), `setup` does not add the line either, even with `--yes`:
   it prints the exact line for you to add once you have checked, and `ondeck doctor` keeps warning until then.
   The shell is asked in a session of its own, so a shell that hangs never takes your terminal; it is killed
   at the 5 seconds.
5. It ends with `ondeck doctor`.

`setup --yes` answers yes to everything. With no terminal and no `--yes`, `setup` writes nothing and only says what
it would do. `ondeck shell zsh|bash|powershell` prints the launcher, if you would rather place it yourself.

The launcher defines a `claude` and a `codex` function. Each one checks that ondeck answers on its port and only
then points the agent at it: `ANTHROPIC_BASE_URL` and `_CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL` for Claude Code,
just for that process, and `-c openai_base_url=...` for Codex. If ondeck is not running, the agent opens directly.
A variable or a flag you set yourself wins.

**Do not export `ANTHROPIC_BASE_URL` (or pass the Codex flag) globally.** With ondeck stopped, the agent would have
nowhere to connect. The launcher exists so that this never happens.

`ondeck service install|uninstall|start|stop|restart|status` manages the service by itself, and `ondeck status`
shows what the running proxy knows: who is at bat, who is out and until when, and how many sessions each account
is carrying.

### Checking the install

`ondeck doctor` prints one line per check, `ok`, `warn` or `fail`, and exits 1 only on a `fail`. It checks that the
config reads; that each queue folder exists and is logged in; that ondeck answers on its port, and is not older
than the installed one (if it is, `ondeck service restart`); that the service is installed; that the launcher is
written and up to date and your shell sources it; that your shell has no other `claude` or `codex` launcher; that
the installed Claude Code and Codex are the versions this
release was tested with; and that no Codex queue token is about to end (if one is, run `codex` once in that
folder). It never prints a token, a header or an e-mail.

### By hand

Without `setup`: write the config (`{"claude": {"queue": [{"dir": "~/.claude-b"}]}}` is enough), run `ondeck run`,
and start the agent through it only while it runs:
`ANTHROPIC_BASE_URL=http://127.0.0.1:4130 _CLAUDE_CODE_ASSUME_FIRST_PARTY_BASE_URL=1 claude`, or
`codex -c 'openai_base_url="http://127.0.0.1:4130/codex/backend-api/codex"'`.

## Configuration

One JSON file. The only key you need is the `queue` of one provider; the main account never appears,
because it is whatever your session is logged into.

```json
{
  "port": 4130,
  "claude": {"queue": [{"dir": "~/.claude-b"}, {"dir": "~/.claude-c", "ceiling": 50}]},
  "codex": {"queue": [{"dir": "~/.codex-b"}]},
  "origin_header": "x-ondeck-origin",
  "origins": {"work": {"skip": ["~/.claude-c"]}},
  "unknown_origin": "all",
  "state_dir": "~/.config/ondeck",
  "extensions": []
}
```

| Key | Default | What it does |
|---|---|---|
| `port` | `4130` | The loopback port. |
| `claude.queue` | | The reserve accounts, in order. Each is an agent config folder with its own login. `ceiling` (1 to 100, optional) takes the account out of the queue once the week's use its responses report reaches that %, until the main account comes back. An item that cannot be read leaves the queue, with a `queue_item_dropped` line in the diary. |
| `claude.command` | `~/.local/bin/claude` | The Claude Code executable. ondeck runs it in a queue folder (`claude -p ok --model haiku`) only when that folder's token has expired, so Claude Code refreshes its own login. |
| `claude.upstream` | `https://api.anthropic.com` | Where requests go. Change it only to test against a stand-in. |
| `claude.return_max_tokens` | none | Once the main account may answer again, a session pinned to a queue account goes back to the main if its context is at most this many tokens, and stays where it is if larger ([below](#going-back-to-the-main-account)). Without it, every pinned session stays. |
| `codex.queue` | | The same as `claude.queue`, for Codex: each folder is a `CODEX_HOME` with its own ChatGPT login. ondeck reads its `auth.json` again whenever it changes, and never renews the token: when it expires, run `codex` once in that folder. |
| `codex.upstream` | `https://chatgpt.com` | Where Codex's requests go. Change it only to test against a stand-in. |
| `origin_header` | `x-ondeck-origin` | A request header naming who sent the request. It never goes upstream. |
| `origins` | `{}` | Per origin, the queue folders it must never use (`skip`), and `"main": false` for an origin with no login of its own (below). |
| `unknown_origin` | `all` | For an origin not in the table: `all` (the whole queue) or `none` (only the session's own login). A header sent with two values uses no queue account. |
| `state_dir` | the config file's folder | Where `state.json`, `pins.json` and `diary.jsonl` live. |
| `extensions` | `[]` | Python files loaded at start, each a path or `{"path": ..., "options": {...}}`; see [Extensions](#extensions). |

ondeck reads the file again when it changes (its mtime, size or inode): the queues, with their ceilings,
`origins` and `unknown_origin` count from the next request on, with a `config_reloaded` line. `port`,
`extensions` and the rest wait for a restart. A file that cannot be read keeps the config before it, with one
`config_error` line per change.

### Going back to the main account

A session that a queue account answered is pinned to it: when the main account comes back, the session stays on
the queue account until it has been quiet for an hour. Its prompt cache lives there, and moving would send the
whole conversation again, uncached, to the main account. That is the right call for a long session, and a waste
of the reserve for a short one.

With `return_max_tokens`, a pinned session decides on its first turn after the main account may answer again: a
context of at most that many tokens goes back to the main account (`return` in the diary), a larger one stays
(`stay`) until its pin ends, as it would without the key. The check runs on each of its turns while the main
account may answer, so a session compacted below the limit goes back on its next turn; the return is staggered
like any other. The context is the one the API counted on the session's last turn (the input, cache written and
cache read tokens of its usage), read from the response as it streams, gzip or deflate included, without holding
a byte back. A session with no turn counted yet is estimated from its request: its text at 2.5 characters a
token, and 1600 tokens for each image or document. The key is read again when the file changes.

```json
{"claude": {"queue": [{"dir": "~/.claude-b"}], "return_max_tokens": 100000}}
```

### An origin with no login of its own

An agent on a machine that runs all night should not stop because its own login expired. Give its origin
`"main": false` and start it with a fixed stand-in token, for Claude Code `CLAUDE_CODE_OAUTH_TOKEN=ondeck` and the
origin header in `ANTHROPIC_CUSTOM_HEADERS`. The token it brings is then never used: the queue answers it from its
first request on, a quota limit passes it down the queue, and the mark that the main account writes is not its to
move. With every account in the queue out, the agent gets the last account's 429, and from then on a 429 from
ondeck with `Retry-After` until the first account comes back: the stand-in never goes upstream. A `ceiling` crossed
by such an origin, with no mark to end it, holds the account out for 6 hours, and the next response checks again.
The logins left are the queue's, which ondeck refreshes by itself.

The stand-in is no secret, so any program on the machine that reaches the port can spend the queue's accounts
through it. That is already true of a program that holds a login of its own; the browser guards above still hold.

For Claude Code, a turn is any `POST` under `/v1/messages`, `/v1/messages/count_tokens` included: while the main
account is out, token counting goes on the account that answers the turns. Everything else passes untouched. On a
swap the session's own `Authorization` and `x-api-key` are dropped and the reserve's `Authorization` takes their
place; nothing else in the request changes.

For Codex, everything lives under `/codex`, and a turn is the WebSocket that Codex opens on
`/codex/backend-api/codex/responses` (a `POST` there is a turn too, swapped by resending it, as Claude's). ondeck
tunnels the WebSocket, without compression on either side so it can read the server's messages, and swaps
`Authorization` and `chatgpt-account-id`. When the server says the account ran out, ondeck keeps that message from
Codex and closes Codex's socket; Codex reconnects on its own and sends its whole request again, and the
reconnection goes out on the next account. Everything else, the model list included, passes with the session's own
login.

### The state files

These are a contract: other tools may read them. All three are `0600`, and none ever holds a token, a
header or a body. `state.json` and `pins.json` are rewritten atomically.

`state.json`, per provider, the main account's state: until when it is out (a Unix time; the state
holds only while that is in the future) and which queue folder answers meanwhile.

```json
{"claude": {"main_out_until": 1767225600, "answering": "<your home>/.claude-b"}}
```

`pins.json`, per session, the account that answered it last: a queue folder, `null` for the main
account, or an extension's own target name. The key is `<provider>:<session id>`. A pin counts while
its `seen` (a Unix time) is less than an hour old, and leaves the file after two.

```json
{"claude:<session id>": {"account": "<your home>/.claude-b", "seen": 1767225600.0}}
```

`diary.jsonl`, one line per event, with `ts`, `event` and, for a provider's events, `provider`.
Accounts are named by their folder without the dot (`claude-b`), the main one is `main`, and a session
is the first 8 hex digits of its id's sha256. The events: `started`, `switch` (the main account is out
and another folder answers; with `swap: "reconnect"` when it closed the agent's WebSocket so the agent reconnects), `exhausted` (a queue account ran out), `model_wait` and `model_exhausted`
(one model's own limit), `ceiling`, `no_weekly` (a ceiling with no weekly use to read), `queue_exhausted`,
`no_reserve` (no queue folder is logged in), `no_token`, `token_refreshed`, `no_refresh`, `pinned` (a
session's first account), `account` (who answered, each time that changes, with the week's use), `return` and
`stay` (with `return_max_tokens`: a session pinned to a queue account goes back to the main account or stays, with
its `tokens`, `by` (`usage` or `estimate`) and the `limit`; once each time the main account comes back, and again
when the answer changes),
`no_switch`, `unreachable`, `no_state`, `no_pins`, `queue_item_dropped`, `config_reloaded`, `config_error`,
`extension_error`, `ws_compressed` (a server compressed a WebSocket message anyway, and it passed unread; once per
account) and `refused` (`host`: not addressed to ondeck; `browser`: an `Origin` or a cross-site `Sec-Fetch-Site`;
`no_credential`: a turn that brought no credential of its own, passed through as it came; at most one line per
reason a minute).

### Extensions

An extension is a Python file named in `extensions`, loaded at start. It says which extension API it was written
for with `ONDECK_API = 2` (the newest); a file that says nothing is API 1, and keeps exactly what API 1 had. Each
item of `extensions` is a path, or `{"path": "~/ext.py", "options": {"name": "work"}}`. ondeck registers itself as
the module `ondeck` before loading them, so `import ondeck` in an extension gets the running core, also under
`python3 -I ondeck.py run`, and `ondeck.Response` is the core's own.

An extension defines any of these. An exception in one is an `extension_error` line, and the request goes on as
if the extension were not there; an extension whose `configure` or `attach` fails is left out. A hook that keeps
failing writes its first line at once and then at most one a minute, per extension and hook; the next line let
through says how many were kept back (`suppressed`).

| Hook | API | When |
|---|---|---|
| `configure(options)` | 2 | Once, at start, with the item's `options` (`{}` for a plain path). |
| `attach(proxy)` | 2 | Once, after `configure` and before `routes` and `background`: the running proxy. |
| `routes() -> {path: handler}` | 1, 2 | Once. A handler gets a `Request` and returns a `Response`, for `GET` and `HEAD`. API 1 paths are under `/_ondeck/`; an API 2 path is any exact path under `/_` but `/_ondeck`, answered before any provider sees the request. |
| `background(proxy, stop)` | 1, 2 | In a thread of its own, until `stop` (a `threading.Event`) is set. |
| `read_mark(provider) -> (until, folder) \| None` | 2 | Whenever a provider looks at its main account's mark; the answer wins over the mark in memory. An extension that defines it owns the mark: the core's own moves still go to `state.json`, and reach it as `switch` lines, which extensions hear with the folder in `dir`. It may run while the provider's lock is held: read, and never call back into ondeck. |
| `on_pin(provider, session, account, seen)` | 2 | Every time a session's pin is set, under the pins lock, before its response goes back. `account` is what `pins.json` holds; this is the only hook that gets the whole session id. It runs while the pins lock is held: write what you keep, and never call back into ondeck. |
| `pin_target(provider, session, request) -> str \| None` | 1, 2 | Before any account is tried, for a turn with a session. A target sends the turn to the same extension's `after_queue`. API 1 gets no `request`; API 2 gets the whole request, body included, so it may let a session go back to the accounts by what the turn carries. |
| `after_queue(provider, request, origin) -> Response \| None` | 1, 2 | The whole queue is out, or a pin sent the turn here. A `Response` with `pin` pins the session to that target, and the diary names the target as the account that answered. |
| `on_event(line)` | 1, 2 | Every diary line, once no lock is held. |

From `attach`, an extension may seed pins with `proxy.adopt_pins(pins)`: a table in the shape of `pins.json`
(`{"<provider>:<session id>": {"account": folder, target or null, "seen": unix time}}`), say the pins another
program kept before ondeck ran. Entries out of that shape or no longer live (`seen` an hour old) are left out,
a pin ondeck already holds is never replaced, and `pins.json` is written once. It returns how many it took. Pins
adopted by an `attach` that then fails stay: the extension is left out, and its pins last until they are an
hour old, like any other.

A `Request` has `provider`, `method`, `path`, `headers` (the client's, as pairs), `body`, `session`, `family` and
`stage`: `"pinned"` for `pin_target` and for the `after_queue` a pin led to, `"queue_out"` when the whole queue
is out. A `Response` has `status`, `headers`, `body` (bytes, or an iterable of bytes that goes out as it comes)
and `pin`.

## Keeping it fresh

    uv tool upgrade ondeck && ondeck service restart

The service keeps working across an upgrade, because it runs the stable executable. Run `ondeck setup` again after
an upgrade to rewrite the launcher when it changed; `ondeck doctor` tells you when it is out of date.

## Uninstalling

    ondeck uninstall && uv tool uninstall ondeck

`uninstall` takes out the service, the line `setup` added to your shells' startup files (that exact line only, in
the file itself: a link stays a link, and the mode stays) and the launcher files, each with a backup next to it
(`<name>.bak-<date>`). Your config and ondeck's state stay where they are, and it tells you
where, in case you want them gone too.

## Codex is experimental

Here is what we know about Codex, measured with Codex CLI 0.156.1 and one ChatGPT account:

- ondeck sits in front of the model provider with one flag, `-c openai_base_url=…`. The
  `chatgpt_base_url` stays where it is, because Codex wants HTTPS there.
- A Codex turn travels over a WebSocket, and usage and limits arrive inside it.
- Codex chains the turns of a session to the open connection. So ondeck switches accounts by
  closing your Codex's socket; Codex reconnects on its own and sends the whole request again, and
  that request goes out on the next account.

Two things we chose on the safe side, without having seen the end of a plan:

- A `codex.rate_limits` message with `allowed: false` counts as the account's limit on its own, even without
  `limit_reached`.
- A `limit_reached` may arrive before a turn the server would still have served. ondeck switches anyway, so at
  worst one turn runs again on the next account.

What we have not seen yet is a second account picking up that reconnection. If you have two
ChatGPT accounts, `tools/codex-two-accounts.sh` runs exactly that check in a minute, and we would
love the output in [the two-account issue](../../issues/1).

## Running the tests

The tests use only the standard library and pytest, and never leave loopback, your home folder or your real
logins: every account, upstream and system command in them is a stand-in.

    git clone https://github.com/vinimlo/ondeck && cd ondeck
    uv run --python 3.9 --with pytest python -m pytest -q
    uvx ruff check ondeck.py tests tools

`python3 tools/e2e.py` runs the real `ondeck run` against a fake upstream, and `tools/rehearse-install.sh` installs,
sets up, checks and uninstalls into a temporary home with a fake `systemctl` (both on Linux). The CI runs the suite
on Linux, macOS and Windows with Python 3.9 and 3.13. Read [AGENTS.md](AGENTS.md) before you change anything.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
