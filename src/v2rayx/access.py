"""Who connects to what, from xray's access log."""

import re
import time
from collections import Counter
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from . import config

# Plain HTTP requests are logged with their whole URL. Take only the host: the rest can hold passwords.
HOST = r"(?:(?:tcp|udp|https?):)?(?://)?(?:[^/@\s]*@)?(\[[^\]\s]+\]|[^:/\s]+)\S*"
LINE = re.compile(rf"^(\S+ \d\d):\S* from {HOST} accepted {HOST} \[.*(?:->|>>) (\S+)\]", re.MULTILINE)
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


def connections(text: str) -> Counter:
    """(hour as a timestamp, device, site, outbound tag) -> how many connections."""
    hour = lru_cache(lambda at: int(time.mktime(time.strptime(at, "%Y/%m/%d %H"))))
    found = Counter()
    for (at, device, site, tag), count in Counter(LINE.findall(text)).items():
        if site not in OWN_CHECKS:
            device, site = ("".join(c for c in x.strip("[]") if c.isprintable()) for x in (device, site))
            found[hour(at), device, site, tag] += count
    return found
