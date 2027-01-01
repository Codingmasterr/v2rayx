"""Servers and settings -> xray JSON config."""

import ipaddress
from pathlib import Path
from urllib.parse import urlsplit

from .core import CoreError
from .links import Server, parse

PROBE_URL = "https://www.gstatic.com/generate_204"
# Always-connect mode tests the connection with these. Each replies with only the IP address it sees.
CHECK_URLS = ("https://ifconfig.rest/", "https://icanhazip.com/")
MODES = {
    "manual": "Manual",
    "fastest": "Fastest",
    "balanced": "Balanced",
    "always": "Auto-always-connect",
}
POOL_SIZE = 10  # Fastest and Balanced use this many of the quickest servers
ONE_SERVER = ("manual", "always")
LOCAL = "127.0.0.1"
# Without this, other devices could reach services that only listen on this computer, through the direct outbound.
NOT_FROM_NETWORK = [
    {"sourceIP": ["!127.0.0.0/8", "!::1/128"], **match, "outboundTag": "block"}
    for match in (
        {"ip": ["127.0.0.0/8", "0.0.0.0/8", "::1/128", "::/128"]},
        {"domain": [r"regexp:(^|\.)localhost(\.|$)"]},
    )
]
# Only countries present in the geo files shipped with xray.
COUNTRIES = {
    "ir": ("Iran", ["geosite:category-ir"], ["geoip:ir"]),
    "cn": ("China", ["geosite:cn"], ["geoip:cn"]),
    "ru": ("Russia", ["geosite:category-ru"], ["geoip:ru"]),
}


def parse_listen(text: str) -> str:
    """One or more IP addresses, separated by commas."""
    try:
        if "%" not in text:  # xray can't listen on an IPv6 address with a zone
            return ", ".join(str(ipaddress.ip_address(part.strip())) for part in text.split(","))
    except ValueError:
        pass
    raise ValueError("Listen addresses must be IP addresses separated by commas: 127.0.0.1, 172.17.0.1")


def _listen_on(listen: str) -> list[str]:
    """Always also this computer itself, because v2rayx uses its own port too."""
    addresses = listen.split(", ")
    for address in addresses:
        if ipaddress.ip_address(address).is_unspecified:  # all addresses, so also the others
            return [address]
    return list(dict.fromkeys([*addresses, LOCAL]))


def parse_chain(chain: list[dict]) -> list[Server]:
    """The saved chain -> the servers traffic passes through first, starting with the one nearest to the user."""
    try:
        return [parse(hop["link"]) for hop in chain]
    except ValueError as e:  # never skip a hop: the next server would see who is connecting
        raise CoreError(f"A server in the chain can't be used: {e}. Press H to clear the chain.") from e


def _outbounds(servers: list[Server], hops: list[Server]) -> list[dict]:
    """Servers are reached through all hops, and a hop through the ones before it."""

    def outbound(server: Server, tag: str) -> dict:
        before = hops[: ids.index(server.id)] if server.id in ids else hops
        if not before:
            return {"tag": tag, **server.outbound}
        # Without penetrate, a separate XHTTP download connection goes around the chain.
        sockopt = {"dialerProxy": f"hop-{before[-1].id}", "penetrate": True}
        stream = server.outbound["streamSettings"] | {"sockopt": sockopt}
        # shortcut: not set for ECH inside XHTTP downloadSettings; add it there if links start to use that.
        if "tlsSettings" in stream:  # the DNS lookup of ECH keys would go around it too
            stream["tlsSettings"] = stream["tlsSettings"] | {"echSockopt": sockopt}
        return {"tag": tag, **server.outbound, "streamSettings": stream}

    ids = [h.id for h in hops]
    # Not the proxy- prefix for hops, or balancers would pick them as the last server.
    return [*(outbound(s, s.tag) for s in servers), *(outbound(h, f"hop-{h.id}") for h in hops)]


def build(servers: list[Server], settings: dict, mode: str, metrics_port: int, log_dir: Path) -> dict:
    """The main config. Put the preferred server first: xray falls back to the first outbound."""
    hops = parse_chain(settings["chain"])
    for server in servers:
        if server.id in [h.id for h in hops]:
            raise CoreError(
                f"{server.name} is part of the chain. Connect to another server, or press h on it."
            )
    config = {
        "log": {
            "loglevel": settings["log_level"],
            "access": str(log_dir / "access.log") if settings["access_log"] else "none",
            "error": str(log_dir / "error.log"),
        },
        "stats": {},
        "metrics": {"listen": f"127.0.0.1:{metrics_port}"},
        "policy": {
            "system": {
                f"stats{side}{way}": True
                for side in ("Inbound", "Outbound")
                for way in ("Uplink", "Downlink")
            }
        },
        "inbounds": [
            {
                "tag": f"in-{address}",
                "listen": address,
                "port": settings["port"],
                "protocol": "mixed",  # SOCKS5 and HTTP on one port
                "settings": {"udp": True},
                "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"], "routeOnly": True},
            }
            for address in _listen_on(settings["listen"])
        ],
        "outbounds": [
            *_outbounds(servers, hops),
            {"tag": "direct", "protocol": "freedom"},
            {"tag": "block", "protocol": "freedom", "settings": {"firewall": [{"action": "block"}]}},
        ],
    }
    if mode in ONE_SERVER:
        target = {"outboundTag": servers[0].tag}
    else:
        target = {"balancerTag": "auto"}
        config["observatory"] = {
            "subjectSelector": ["proxy-"],
            "probeURL": PROBE_URL,
            "probeInterval": "30s",
            "enableConcurrency": True,
        }
    config["routing"] = {
        # shortcut: AsIs never resolves domains locally, so geoip rules only match raw IPs. Resolving would
        # leak names to the local DNS; upgrade by adding a DNS server reached through the proxy.
        "domainStrategy": "AsIs",
        "rules": [*NOT_FROM_NETWORK, *_rules(settings, target), {"network": "tcp,udp", **target}],
    }
    if mode == "always":
        # Before the user's rules: one that sends these sites around the server would hide that it is down.
        sites = [f"full:{urlsplit(url).hostname}" for url in CHECK_URLS]
        config["routing"]["rules"].insert(0, {"domain": sites, **target})
    if mode not in ONE_SERVER:
        strategy = "leastPing" if mode == "fastest" else "roundRobin"
        config["routing"]["balancers"] = [
            {
                "tag": "auto",
                "selector": ["proxy-"],
                "strategy": {"type": strategy},
                # Required: without it roundRobin ignores the observatory and keeps using dead servers.
                "fallbackTag": servers[0].tag,
            }
        ]
    return config


def _rules(settings: dict, proxy: dict) -> list[dict]:
    direct, block = {"outboundTag": "direct"}, {"outboundTag": "block"}
    targets = {"proxy": proxy, "direct": direct, "block": block}
    rules = [{kind: [match], **targets[action]} for action, kind, match in parse_rules(settings["rules"])]
    if settings["bypass_lan"]:
        rules += [{"ip": ["geoip:private"], **direct}, {"domain": ["geosite:private"], **direct}]
    if settings["block_ads"]:
        rules.append({"domain": ["geosite:category-ads-all"], **block})
    if settings["direct_country"]:
        _, domains, ips = COUNTRIES[settings["direct_country"]]
        rules += [{"domain": domains, **direct}, {"ip": ips, **direct}]
    return rules


def parse_rules(text: str) -> list[tuple[str, str, str]]:
    """'direct geoip:ir' per line -> (action, 'ip' or 'domain', match)."""
    rules = []
    for number, line in enumerate(text.splitlines(), 1):
        words = line.partition("#")[0].split()
        if not words:
            continue
        if len(words) != 2 or words[0] not in ("proxy", "direct", "block"):
            raise ValueError(f"Rule {number}: expected 'proxy|direct|block <match>'")
        action, match = words
        if _is_ip(match):
            rules.append((action, "ip", match))
        else:
            # xray matches a bare name anywhere in the domain, so "x.com" would also catch netflix.com.
            rules.append((action, "domain", match if ":" in match else "domain:" + match.lstrip("*.")))
    return rules


def _is_ip(match: str) -> bool:
    if match.startswith("geoip:"):
        return True
    try:
        ipaddress.ip_network(match, strict=False)
        return True
    except ValueError:
        return False


def build_test(servers: list[Server], ports: list[int], hops: list[Server]) -> dict:
    """One local HTTP proxy port per server, for delay and speed tests."""
    return {
        "log": {"loglevel": "error", "access": "none"},
        "inbounds": [
            {"tag": f"in-{s.id}", "listen": "127.0.0.1", "port": port, "protocol": "http"}
            for s, port in zip(servers, ports, strict=True)
        ],
        "outbounds": _outbounds(servers, hops),
        "routing": {"rules": [{"inboundTag": [f"in-{s.id}"], "outboundTag": s.tag} for s in servers]},
    }
