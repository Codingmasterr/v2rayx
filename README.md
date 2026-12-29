# v2rayx

A V2Ray client for the terminal, powered by [xray-core](https://github.com/XTLS/Xray-core) and
[Textual](https://textual.textualize.io). For Linux, macOS and Windows.

- Subscriptions and share links: VLESS (including REALITY), VMess, Trojan and Shadowsocks
- Connect to one server, to the fastest, or balance across the fastest ten
- Auto-always-connect: checks the connection all the time and replaces a server that goes down
- Real delay and download speed tests, for one server or all of them
- IP purity check: how clean each server's address looks to websites
- Live speed, session and all-time traffic
- Routing by domain, IP, `geosite:` and `geoip:`
- Searchable logs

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

**You can close v2rayx and stay connected.** Press `z` (or the Background button): xray keeps running, and v2rayx
finds it again the next time you open it. Only one v2rayx window can be open at a time. Closing the terminal window does the same. Press `q` to disconnect and quit.

| Key | Action |
|---|---|
| `c` | Connect to the selected server |
| `f` | Connect to the fastest server, and keep switching to the fastest |
| `b` | Balance across the fastest ten servers |
| `A` | Auto-always-connect: stay connected, and switch when the server goes down |
| `d` | Disconnect |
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
