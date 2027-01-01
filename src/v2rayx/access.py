"""Who connects to what, from xray's access log of the current connection. Read when shown, and never stored."""

import re
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from . import config, history

LIMIT = 5_000_000  # bytes, about 40,000 connections
ROUTES = ("server", "direct", "blocked")
# Plain HTTP requests are logged with their whole URL. Take only the host: the rest can hold passwords.
HOST = r"(?:(?:tcp|udp|https?):)?(?://)?(?:[^/@\s]*@)?(\[[^\]\s]+\]|[^:/\s]+)\S*"
LINE = re.compile(rf"(\S+ [\d:]+)\S* from {HOST} accepted {HOST} \[.*(?:->|>>) (\S+)\]")
OWN_CHECKS = {urlsplit(url).hostname for url in config.CHECK_URLS}


def read_tail(path: Path, limit: int = 256_000) -> str:
    try:
        with path.open("rb") as f:
            start = max(0, f.seek(0, 2) - limit)
            f.seek(start)
            text = f.read().decode("utf-8", "replace")
    except FileNotFoundError:
        return ""
    return text.partition("\n")[2] if start else text  # drop the first, cut-off line


def connections(home: Path, seconds: int, servers: set[str] | None) -> dict:
    """Connections by device and by destination, each divided by route. servers=None means all of them."""
    since = time.strftime("%Y/%m/%d %H:%M:%S", time.localtime(time.time() - seconds)) if seconds else ""
    devices: dict[str, Counter] = {}
    sites: dict[str, Counter] = {}
    first = None
    for at, device, site, tag in LINE.findall(read_tail(home / "access.log", LIMIT)):
        if at < since or site in OWN_CHECKS:
            continue
        server = tag.removeprefix("proxy-") if tag.startswith("proxy-") else None
        route = "server" if server else "direct" if tag == "direct" else "blocked"
        known = server or (history.DIRECT if tag == "direct" else history.OTHER)
        if servers is not None and known not in servers:
            continue
        first = first or at
        for table, key in ((devices, device), (sites, site)):
            table.setdefault(key.strip("[]"), Counter())[route] += 1
    return {
        "first": first,
        "devices": _top(devices),
        "sites": _top(sites),
        "device_count": len(devices),
        "site_count": len(sites),
    }


def _top(table: dict[str, Counter]) -> list[tuple[str, list[int]]]:
    rows = sorted(table.items(), key=lambda row: -row[1].total())[:10]
    return [("".join(c for c in key if c.isprintable()), [count[r] for r in ROUTES]) for key, count in rows]
