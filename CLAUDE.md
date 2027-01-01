# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

v2rayx is a terminal UI V2Ray client: a [Textual](https://textual.textualize.io) front end that drives an [`XTLS/Xray-core`](https://github.com/XTLS/Xray-core) process running in the background. It must work on Linux, macOS and Windows, and will be published to PyPI as `v2rayx`.

Required features: subscription management, upload/download speed and totals, load balancing, auto-connect to the fastest server, auto-always-connect, speed test, real delay, IP purity check, extensive logging, and routing with `geoip.dat`/`geosite.dat`.

## Commands

```bash
uv run v2rayx                              # run the app
uv run v2rayx --daemon --link LINK         # run as a service, without the TUI
uv run textual console                     # devtools: shows print() and log output, run in a second terminal
uv run textual run --dev -c v2rayx         # run the app attached to that console
uv run pytest                              # all tests
uv run pytest tests/test_links.py::test_field_details  # one test
uv run ruff check . && uv run ruff format .
uv build                                   # wheel + sdist
uv publish                                 # release to PyPI
```

Tests drive a real xray, need internet access, and download the binary to `.xray/` on first run. App tests drive the real TUI with Textual's pilot.

## Architecture

Data flows one way: subscription URL → share links (`vless://`, `vmess://`, `trojan://`, `ss://`) → server records → generated xray JSON config → xray process → stats and logs back to the UI.

- **Keep the core free of Textual.** Link parsing and config generation are pure functions, testable without a terminal, network, or xray. Only the UI layer imports `textual`.
- **One main xray process** (`daemon.py`) carries user traffic and outlives the TUI. Delay and speed tests (`probe.py`) use a separate short-lived xray with one local port per server, killed when the test ends or the TUI exits.
- **Every change restarts xray** with a newly generated config. The config is validated first, so a bad one leaves the current connection alone. xray's control API is not used.
- **Fastest and Balanced use a pool of the 10 quickest servers** from a delay test, not the whole list.
- **Auto-always-connect** (`keeper.py`) is a second background process, because the check must go on without the TUI. It requests `config.CHECK_URLS` through the user's port and, when neither answers twice in a row, connects to the first server that passes the same check. It never replaces a connection unless it has found a server that works. It reads servers and settings from `data.json` at every switch, so changed settings also apply then. A rule placed before the user's sends the check sites through the server; otherwise a `direct` rule could hide that it is down.
- **Daemon mode** (`cli.py`, `v2rayx --daemon`) stays in the foreground for service managers, and stops xray on SIGTERM. All configuration comes from arguments. It has its own data directory (`cli.HOME`), so it never touches the TUI's servers or connection. For `always` it writes the servers and settings to `data.json` there and runs `keeper.run()` in its own process. `cli.main` is the entry point and imports `app` only for the TUI, so a service never loads Textual.
- **Proxy chain:** `settings["chain"]` lists the hops before the connected server, as `id`, `name` and `link`. It is a copy, so updating a subscription can't change it. Everything that builds a config must pass the chain on, and an unusable hop must be an error: skipping it would show the user's address to the next server. Hops are never used as the last server.
- **Listen address:** `settings["listen"]` is one or more IPs joined with `", "`, one inbound each, and may open the port to the network. `127.0.0.1` always stays open too, as another inbound if needed, because the keeper and `subs.py` use it; traffic is the sum of all inbounds. `config.NOT_FROM_NETWORK` comes before the user's rules and stops other devices from reaching this computer's loopback services.
- **Traffic history** (`history.py`, SQLite) is written by `stats.record()` whenever it saves the totals, also by the keeper. Each run's last counters are in the database, so recording from two processes never counts twice. Inbound traffic is divided between servers in proportion to their outbound counters, because only those know the server. Recording must never raise: it may not affect the connection. It also holds server checks: the observatory's, once for each `last_try_time`, and the keeper's.
- **The Analytics tab** (`analytics.py`) draws charts as Rich `Text`. Queries run in a thread worker.
- **Connections by device and site** are added to the history from `access.log` (`access.py`), by the hour. The position in each run's log is saved in the same transaction, so nothing counts twice. `daemon.stop()` adds the rest before `start()` rotates the log, also after a crash. Plain HTTP lines contain whole URLs, so only the host may be taken from them.
- **Share links are the stored form** of a server (`data.json`); they are parsed again at startup, so parser fixes apply to saved servers. A server's ID is a hash of its link without the name (for VMess, of the decoded data without `ps`).
- **In `app.py`, blocking work runs in thread workers** and touches widgets only through `call_from_thread`. Wrap network requests in `download()`, so Esc and quitting don't wait for them. `begin()` and `progress("")` guard against two operations running at once.
- **Speed tests of all servers run one at a time by default**, because parallel downloads share the connection and make every server look slow. Tests of several servers share one xray (`_each`), so their ports can't clash. `probe.cancel()` stops tests, and `begin()` resets it.
- **IP purity** (`purity.py`): find each server's exit IP through that server, then ask proxycheck.io about all distinct IPs directly. It refuses keyless requests that come through a proxy, so bypass the system proxy too, which users are told to point at v2rayx. Put the IPs in the URL path: a keyless POST with `ips=` silently checks the sender's own IP instead, so accept only answers about IPs that were asked for. Its terms require apps to query it directly and let users enter their own key.
- **Real delay** is the time of an HTTP request made through the proxy (e.g. `https://www.gstatic.com/generate_204`), not an ICMP or TCP ping to the server.
- **The xray binary is not in the wheel** (about 37 MB, one per platform). Download it from GitHub releases into the user data directory and check it against the SHA2-256 in the matching `.dgst` file. The release zip also contains `geoip.dat` and `geosite.dat`.
- **Subscription content is untrusted.** Parse it defensively: one bad link must not discard the rest, and a failed update must not delete saved servers. XHTTP `extra` can carry raw xray settings, including ones that write files, so `links.py` strips `UNSAFE_KEYS`. Render names with `Text` or `markup=False`. Never show or log subscription URLs, because they contain tokens.

## Background process and PID file

The TUI and xray have independent lifetimes. Sending the TUI to the background (`z`), closing the terminal or a crash leaves xray running, and the next launch reattaches to it. Only disconnect (`d`) and quit (`q`) stop it.

- **Files:** `xray.pid` holds only the PID. `state.json` beside it holds what a new TUI needs to reattach: binary path, ports, mode and servers. Everything lives in the `platformdirs` data directory; functions take it as `home` so tests can use a temporary one.
- **Starting or stopping xray needs `keeper.switching()`**, a lock file shared by the TUI and the keeper. It also keeps quitting from missing an xray that is just starting.
- **The keeper has no PID file.** The file `always` means the mode is on, and the keeper exits when it is gone. While it runs it holds `keeper.lock`, so `ensure()` can tell when to start one, also after a reboot or crash.
- **The process that started xray must reap it** (the thread at the end of `daemon.start()`). Otherwise it becomes a zombie when the other process stops it, and `psutil` waits for it until the timeout.
- **Verify the PID before trusting or killing it.** PIDs are reused, and users may run their own xray. The process must have both the recorded binary path and our exact arguments (`daemon.ARGS`). Otherwise the PID file is stale: delete it and kill nothing.
- **Never use `os.kill(pid, 0)` to check liveness.** On Windows it does not probe the process: 0 is `CTRL_C_EVENT`, and most other values kill it. Use `psutil`.
- **Launching detached:** `start_new_session=True` on Linux and macOS; `creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP` on Windows.
- **No pipes for output.** They break when the TUI exits. Set `log.access` and `log.error` to files, redirect stdout/stderr to a file, and have the TUI tail those files. Writing the config to stdin and closing it is fine.
- **Stopping:** `terminate()`, wait, then `kill()`. On Windows `terminate()` is already a hard kill, so read the final traffic counters first.
- **Traffic totals:** xray keeps counting while the TUI is closed. On reattach, add only the difference from the last saved counters. Traffic since the last save is lost if xray dies while the TUI is closed.
- **Server choice must not depend on the TUI.** xray's own `observatory` and balancer, or the keeper, keep choosing while it is closed.

## Platform differences

- Release assets are named `Xray-{linux,macos,windows}-{64,arm64-v8a}.zip`. The binary is `xray.exe` on Windows, `xray` elsewhere.
- Python's `zipfile` drops the executable bit, so `chmod` the binary on Linux and macOS.
- Windows can't replace a running `xray.exe`, so stop xray before updating it.

## Xray behaviour to know

Checked against Xray 26.12.22:

- **Stats without gRPC:** with top-level `stats: {}`, `metrics: {"listen": "127.0.0.1:PORT"}` and the `policy.system.stats{Inbound,Outbound}{Uplink,Downlink}` flags, `GET /debug/vars` returns JSON with cumulative byte counts under `stats` and per-server delay and liveness under `observatory`. Speed is the difference between two polls.
- **Use inbound counters for the user's traffic.** Outbound counters also include observatory probes. All counters start at zero in each new process, so persist totals across restarts.
- **Balancing:** a balancer's `selector` matches outbound tags by prefix, so give all servers a common one (e.g. `proxy-`). `leastPing` fails at startup unless an `observatory` is configured.
- **`fallbackTag` is required on balancers:** without it, `roundRobin` and `random` ignore the observatory and keep using dead servers.
- **Chaining:** `streamSettings.sockopt.dialerProxy` names the outbound to dial through. Two connections ignore it: XHTTP `downloadSettings`, unless `sockopt.penetrate` is true, and the DNS lookup for `echConfigList`, unless `tlsSettings.echSockopt` has its own `dialerProxy`.
- **Removed config formats:** `vnext` and `servers` (settings are now flat), and `allowInsecure`. Most examples online still use them. Unencrypted VLESS to a public address is refused.
- **Port conflicts can be silent on Linux:** a second xray on the same port starts normally and shares it with the first. Check that the port is free before launching, and reattach to a running instance instead of starting another. A port held by a program other than xray does make startup fail.
- **Blocking:** the `blackhole` outbound is deprecated. Use `freedom` with `"settings": {"firewall": [{"action": "block"}]}`.
- **Geo files:** set `XRAY_LOCATION_ASSET` to their directory. A `geoip:` or `geosite:` rule stops xray from starting if its file is missing.
- **Validate before launching:** `xray run -test -c FILE` exits non-zero and prints the reason. `-c stdin:` reads the config from stdin, which keeps credentials off disk.
- **Log rotation:** xray does not rotate its own logs, and Windows can't rename open files, so `daemon.start()` rotates them before launching.
