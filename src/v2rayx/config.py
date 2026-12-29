"""Servers and settings -> xray JSON config."""

import ipaddress
from pathlib import Path
from urllib.parse import urlsplit

from .links import Server

PROBE_URL = "https://www.gstatic.com/generate_204"
# Always-connect mode tests the connection with these. Each replies with only the IP address it sees.
CHECK_URLS = ("https://ifconfig.rest/", "https://icanhazip.com/")
MODES = {
    "manual": "Manual",
    "fastest": "Fastest",
    "balanced": "Balanced",
    "always": "Auto-always-connect",
}
ONE_SERVER = ("manual", "always")
# Only countries present in the geo files shipped with xray.
COUNTRIES = {
    "ir": ("Iran", ["geosite:category-ir"], ["geoip:ir"]),
    "cn": ("China", ["geosite:cn"], ["geoip:cn"]),
    "ru": ("Russia", ["geosite:category-ru"], ["geoip:ru"]),
}


def build(servers: list[Server], settings: dict, mode: str, metrics_port: int, log_dir: Path) -> dict:
    """The main config. Put the preferred server first: xray falls back to the first outbound."""
    config = {
        "log": {
            "loglevel": settings["log_level"],
            "access": str(log_dir / "access.log"),
            "error": str(log_dir / "error.log"),
        },
        "stats": {},
        "metrics": {"listen": f"127.0.0.1:{metrics_port}"},
        "policy": {"system": {"statsInboundUplink": True, "statsInboundDownlink": True}},
        "inbounds": [
            {
                "tag": "in",
                "listen": "127.0.0.1",
                "port": settings["port"],
                "protocol": "mixed",  # SOCKS5 and HTTP on one port
                "settings": {"udp": True},
                "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"], "routeOnly": True},
            }
        ],
        "outbounds": [
            *({"tag": s.tag, **s.outbound} for s in servers),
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
        "rules": [*_rules(settings, target), {"network": "tcp,udp", **target}],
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


def build_test(servers: list[Server], ports: list[int]) -> dict:
    """One local HTTP proxy port per server, for delay and speed tests."""
    return {
        "log": {"loglevel": "error", "access": "none"},
        "inbounds": [
            {"tag": f"in-{s.id}", "listen": "127.0.0.1", "port": port, "protocol": "http"}
            for s, port in zip(servers, ports, strict=True)
        ],
        "outbounds": [{"tag": s.tag, **s.outbound} for s in servers],
        "routing": {"rules": [{"inboundTag": [f"in-{s.id}"], "outboundTag": s.tag} for s in servers]},
    }
