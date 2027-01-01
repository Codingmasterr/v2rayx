# v2rayx

A V2Ray client for the terminal, powered by [xray-core](https://github.com/XTLS/Xray-core) and
[Textual](https://textual.textualize.io). For Linux, macOS and Windows.

- Subscriptions and share links: VLESS (including REALITY), VMess, Trojan and Shadowsocks
- Connect to one server, to the fastest, or balance across the fastest ten
- Auto-always-connect: checks the connection all the time and replaces a server that goes down
- Proxy chaining: pass through one or more servers before the one you connect to
- Real delay and download speed tests, for one server or all of them
- IP purity check: how clean each server's address looks to websites
- Live speed, session and all-time traffic
- Analytics: charts of your traffic by server, mode, day and hour
- Routing by domain, IP, `geosite:` and `geoip:`
- Searchable logs
- Daemon mode: runs as a service, without the terminal UI

## Use

With [uv](https://docs.astral.sh/uv/) installed:

```bash
git clone https://github.com/codingmasterr/v2rayx
cd v2rayx
uv run v2rayx
```

Press `a` and paste a subscription URL or share links, then press `f` to connect to the fastest server.
xray is downloaded the first time it is needed.

Then set your browser or system proxy to `127.0.0.1:10808`. The port accepts both SOCKS5 and HTTP. v2rayx does
not change your system's proxy settings.

To let phones and other devices on your network use it, see [Sharing with your network](#sharing-with-your-network).

**You can close v2rayx and stay connected.** Press `z` (or the Background button): xray keeps running, and v2rayx
finds it again the next time you open it. Only one v2rayx window can be open at a time. Closing the terminal window does the same. Press `q` to disconnect and quit.

| Key | Action |
|---|---|
| `c` | Connect to the selected server |
| `f` | Connect to the fastest server, and keep switching to the fastest |
| `b` | Balance across the fastest ten servers |
| `A` | Auto-always-connect: stay connected, and switch when the server goes down |
| `d` | Disconnect |
| `h` / `H` | Add the selected server to the chain, or remove it / clear the chain |
| `t` | Test the delay of all servers |
| `s` / `S` | Test the speed of the selected server / of all servers |
| `p` / `P` | Check the IP purity of the selected server / of all servers |
| `Esc` | Stop testing or downloading |
| `a` / `u` / `x` | Add / update subscriptions / delete |
| `z` | Close v2rayx, but stay connected in the background |
| `q` | Disconnect and quit |

Testing all speeds checks delays first, then downloads from each working server in turn, for up to about 4 seconds
or 10 MB each. This uses your data allowance: 100 working servers can use up to 1 GB.

Two options in Settings trade accuracy for time:

- **Test speeds in parallel** (off): tests five servers at once. They share your connection, so readings may be too low.
- **Check IP purity in parallel** (on): looks up 16 servers' addresses at once. Scores are the same either way.

## Auto-always-connect

For servers and other machines that must stay connected. Press `A`: v2rayx connects to the fastest server, then
requests `https://ifconfig.rest` through it every 30 seconds, or `https://icanhazip.com` if that does not answer. If
neither answers in two attempts, v2rayx tests your other servers the same way and switches to the first that works.
If none works, it keeps the current one and tries again. It also restarts xray if it stops.

This runs in the background, also after you close v2rayx with `z`. It ends when you disconnect, quit with `q` or
connect in another way. Switching interrupts open connections. What happened is in the Logs tab, under Always-connect.

After a reboot, it resumes when you open v2rayx. To resume without opening it, run `v2rayx --always` at startup as the
same user, for example with `crontab -e`:

```
@reboot /path/to/v2rayx/.venv/bin/v2rayx --always
```

## Daemon mode

`v2rayx --daemon` runs without the terminal UI, for servers and service managers such as systemd. It stays in the
foreground, logs to stderr, and disconnects when it receives SIGTERM or `Ctrl+C`. All configuration comes from options:

```bash
v2rayx --daemon --sub https://example.com/subscription --port 10808 --rule "direct geosite:category-ir"
```

| Option | Meaning |
|---|---|
| `--sub URL`, `--link LINK` | Where the servers come from. Can be repeated |
| `--mode MODE` | `always` (default, see above), `fastest`, `balanced` or `manual` |
| `--server NAME` | The server for `--mode manual`. Default: the first |
| `--chain LINK` | Pass through this server first. Repeat it for more hops, in order |
| `--port PORT` | Local SOCKS5 and HTTP port. Default: 10808 |
| `--listen IP` | Address to listen on besides 127.0.0.1. Can be repeated. See [Sharing with your network](#sharing-with-your-network) |
| `--rule RULE` | A routing rule. Can be repeated |
| `--direct-country ir\|cn\|ru` | Connect directly to sites in this country |
| `--block-ads`, `--no-bypass-lan` | Block ads; send local network addresses through the proxy too |
| `--log-level LEVEL` | Detail of xray's own logs. Default: `warning`. `info` and `debug` also log every connection |
| `--xray PATH` | Use this xray instead of downloading one. Its geo files must be beside it |

Other users of the computer can see a command line, and subscription URLs and share links contain passwords. So put the
options in a file that only the service's user can read (`chmod 600`), one per line, without quotes:

```
# /home/me/v2rayx.conf
--sub https://example.com/subscription
--mode always
--rule direct geosite:category-ir
```

Then create `/etc/systemd/system/v2rayx.service`, and run `sudo systemctl enable --now v2rayx`:

```ini
[Unit]
Description=v2rayx
Wants=network-online.target
After=network-online.target

[Service]
User=me
ExecStart=/path/to/v2rayx/.venv/bin/v2rayx --daemon @/home/me/v2rayx.conf
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

- Read the log with `journalctl -u v2rayx`.
- Subscriptions are downloaded only at startup, so restart the service to update them. If a download fails, v2rayx uses
  the servers from the last start.
- `fastest` and `balanced` choose their ten servers once, when they connect. Only `always` looks for a working server
  among all of them later.
- The service is separate from the terminal UI: it has its own servers, settings, xray and files (on Linux in
  `~/.local/share/v2rayx-daemon`, including xray's `error.log`). To use both at once, give them different ports.

## Sharing with your network

By default only your own computer can connect to v2rayx. To let other devices use it, set **Listen addresses** in Settings
to `0.0.0.0` and reconnect. Then set the proxy on those devices to this computer's IP address and port 10808. Your
firewall may have to allow the port.

`0.0.0.0` means every network this computer is in, including IPv6. To use only one of them, enter this computer's
address in it, such as `192.168.1.5`. To use several, separate them with commas. `127.0.0.1` always works too, for the
computer itself.

For Docker, enter `127.0.0.1, 172.17.0.1` (the computer's usual address in Docker's default network), and use
`172.17.0.1:10808` as the proxy in containers. v2rayx can't connect while one of the addresses doesn't exist, so
Docker must be running first. For a systemd service, add `docker.service` to `After=`.

**There is no password.** Everyone who can reach the port can use your servers, and reach your local network through
this computer. Don't do this on public Wi-Fi, or on a server with a public address unless a firewall protects the port.
Other devices can't use it to reach programs that only listen on this computer itself (`localhost`).

## Proxy chaining

Select a server and press `h` to pass through it before the server you connect to. Press `h` on more servers to add
more hops: the first column shows their order. Then connect as usual, in any mode:

```
you → hop 1 → hop 2 → the server you connect to → website
```

Websites see the address of the last server. Only hop 1 sees yours. Delay, speed and purity tests go through the
chain too, so Fastest finds the server that is fastest behind it. A hop itself is tested through the hops before it.

- Changes apply when you reconnect. The status line shows the chain in use after `via`.
- Every hop must work. Auto-always-connect replaces the last server, never a hop.
- The chain keeps its own copy of each server, so a hop stays in use after you delete it or an update removes it.
  Press `H` to clear the chain.
- Each hop adds delay.

## Analytics

The Analytics tab shows how much you download and upload, through which servers and in which modes, and when. The
numbers and charts cover the period, mode and server name you choose at the top.

Besides traffic, it has charts for running a shared or always-on connection:

- **Time connected, server check delay and failed checks**, on the same time axis as the traffic, to see what happened
  when.
- **Server health:** how many checks each server answered, and its average and slowest delay. Fastest and Balanced check
  their servers while v2rayx is open, and Auto-always-connect always. Manual connections are not checked.
- **Bandwidth:** average, 95th percentile (what many providers bill by) and peak, in 5-minute averages.
- **Connections by device and top destinations**, divided into through a server, direct and blocked. They cover the
  latest connection only, and at most its last 40,000 or so connections, because they are read from xray's log.

Good to know:

- It starts with the traffic after you connect with this version: earlier all-time totals can't be divided.
- **Direct** is traffic that your routing rules send around the servers.
- With Fastest and Balanced, xray's own checks slightly blur how traffic is divided between servers. Totals are exact.
- While v2rayx is closed, only Auto-always-connect keeps recording. In the other modes, traffic used meanwhile is
  spread evenly over that time when you open v2rayx again.
- Traffic of [daemon mode](#daemon-mode) is not included.

The history stays on your computer, in `history.sqlite3` in v2rayx's data directory (on Linux `~/.local/share/v2rayx`).
It holds server names, amounts and check results, never the sites you visit: top destinations come from xray's
`access.log`, which the Logs tab also shows. To erase the history, quit v2rayx and delete the file.

## IP purity

Websites see your server's IP address, and may block it or show captchas if it has a bad reputation. The Purity
column scores that address from 0 to 100, **higher is cleaner**, followed by what it was recognised as: `residential`,
`business`, `wireless`, `hosting`, `vpn`, `proxy`, `tor`, `scraper` or `compromised`. An ordinary data centre address
with no bad history scores about 67. Country and provider are in the Logs tab, under v2rayx.

The score is 100 minus the risk score of [proxycheck.io](https://proxycheck.io), so it will not match other checkers.
It allows 100 checks a day, or 1,000 with a free key, which you can enter in Settings. Servers that share an address
count once.

**Privacy:** a check sends your servers' addresses to proxycheck.io from your own connection, so it sees your real IP
address too. It refuses anonymous requests that come through a proxy. Nothing is sent unless you start a check.

## Routing rules

One rule per line in Settings, checked from top to bottom and before the built-in options:

```
direct geosite:category-ir
block  domain:example.com
proxy  geoip:cn
```

A plain domain such as `example.com` also covers its subdomains, like `domain:example.com`.

`geoip:` rules only match connections made to an IP address, because v2rayx never looks up domains locally.

## License

Copyright (C) 2026 [codingmasterr](https://github.com/codingmasterr)

v2rayx is free software under the [GNU General Public License](LICENSE), version 3 or later, the same license as
v2rayN. You may use, change and share it. If you distribute v2rayx or a modified version, you must make its source
code available under the same license.

Contributions are welcome and are accepted under this license.
