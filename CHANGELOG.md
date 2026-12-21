# Changelog

## 0.1.0.dev0 (unreleased)

- `claude.return_max_tokens`: once the main account may answer again, a session pinned to a queue account goes
  back to the main while its context is at most that many tokens, and stays pinned when it is larger. The context
  is the usage the API counted on the session's last turn, read from the response as it streams (gzip and deflate
  included) without holding a byte back, or an estimate from the request when no turn was counted yet. Diary:
  `return` and `stay`, with `tokens`, `by` (`usage` or `estimate`) and `limit`. Without the key nothing changes.
- A kept upstream connection is checked before it carries a turn: when its socket is readable between requests
  (the upstream closed or reset it), it is dropped and the turn goes on a fresh one. On BSD a reset could let the
  write succeed and surface only in the read, and the turn ended in a 502 the upstream never read.
- The core: a loopback proxy with per-provider queues, routing by prefix, the main account's state, ceilings,
  one model's own limit, session pins that survive a restart, a staggered return after a reset, origins, the
  diary, `GET /_ondeck`, and extensions (API 1).
- The Claude Code adapter: turns on `POST /v1/messages`, the unified rate-limit headers, the session header, the
  model family from the start of the body, and the queue folder's login from the Keychain (macOS) or
  `.credentials.json`.
- Guards against web pages: a request must be addressed to ondeck's own loopback host and port and carry no
  browser headers (`Origin`, a cross-site `Sec-Fetch-Site`); only a request that brought its own credential is
  ever swapped.
- The Codex adapter, experimental: the WebSocket turn tunneled by the core without compression, `codex.rate_limits`
  and error messages read inside it, the account switched by closing the agent's socket so it reconnects onto the
  next account (`swap: "reconnect"`), the `POST` turn switched by resending it, the queue folder's `auth.json`, and
  `tools/codex-two-accounts.sh` for a two-account report. Tested with Codex CLI 0.156.1 on one account.
- A token read that refreshes an expired Claude token hands back the refresh generation of the fresh token, so a
  401 on it refreshes again instead of only reading again.
- A Codex 401 is compared with the token the refused request carried, not with the last token handed out to any
  thread, so a login Codex renewed meanwhile is tried instead of reported as refused.
- Known in the experimental Codex adapter: `allowed: false` alone counts as the limit, and a `limit_reached` that
  comes before a turn the server would still serve switches anyway, so at worst one turn runs again on the next
  account.
- Extensions, API 2: a module declares `ONDECK_API = 2` (API 1 still loads, unchanged). The core registers itself
  as `ondeck` before loading extensions, so `import ondeck` works under `python3 -I`; `configure(options)` gets an
  item's options (`{"path": ..., "options": {...}}`) and `attach(proxy)` comes before `routes` and `background`;
  `read_mark(provider)` reads the main account's mark from outside and wins over the one in memory; `on_pin` hears
  every pin with the whole session id; `pin_target` gets the whole request, and a request says its `stage`
  (`pinned`, `queue_out`); an extension's pin is the account that answered in the diary; routes may be any exact
  path under `/_` but `/_ondeck`. Extensions hear the `switch` line with the folder (`dir`).
- The config is read again when the file changes: queues, ceilings and origins, with `config_reloaded` or, for a
  file that cannot be read, `config_error`.
- A Claude 401 compares the stored token with the refused one first: a login Claude Code renewed by itself is
  read, not refreshed again.
- At most one `refused` line per reason a minute, and at most one `extension_error` line per extension and hook
  a minute, the next one saying how many were kept back (`suppressed`).
- `Proxy.adopt_pins(pins)`: an extension seeds pins from `attach`, in the shape of `pins.json`; dead or malformed
  entries are left out, a pin ondeck holds is never replaced, and `pins.json` is written once.
- `ondeck run`, `ondeck status`, `ondeck version`.
- Installing and keeping it: `ondeck setup` (finds the logged-in folders, writes or only grows the config, installs
  the service, writes the shell launcher and its `# ondeck` line, ends with the doctor; asks before each write,
  `--yes` for all), `ondeck service install|uninstall|start|stop|restart|status` (a LaunchAgent, a `systemd --user`
  unit, or the HKCU `Run` value with the windowless `ondeckw`), `ondeck doctor` (one line per check, ok, warn or
  fail; tested with Claude Code 2.1.332 and Codex CLI 0.156.1), `ondeck shell zsh|bash|powershell` (the launcher:
  the agents go through ondeck only while its port answers), and `ondeck uninstall` (the config and the state stay).
  `ondeck run` writes `ondeck.pid` in the state folder; the Windows stop kills only the process that file names, and
  only after checking it is this user's ondeck running with this config (its command line read as Windows splits
  it). The startup-file line carries a marker of ondeck's own, is written and removed in the file a link points to,
  keeps the file's mode, and `uninstall` removes only that exact line. `setup` prints the proposed queue before
  writing it, and neither adds its line over a `claude` or `codex` function or alias the person's shell already
  has (`doctor` warns about one); a shell that gives no answer in 5 s gets no line either, even with `--yes`, and
  the line is printed to add by hand. The shell is asked in a session of its own, killed whole at the timeout. `--label` takes letters, digits, `.`, `_` and `-` only.
