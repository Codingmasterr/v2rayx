"""How clean an IP address looks to websites, according to proxycheck.io."""

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from urllib.parse import urlencode

from .subs import openers

URL = "https://proxycheck.io/v3/"
BATCH = 50
FLAGS = ("tor", "vpn", "proxy", "compromised", "scraper", "hosting")


def check(ips: list[str], key: str = "", proxy_port: int | None = None) -> Iterator[tuple[str, dict | None]]:
    """Yield (IP, result or None). Raises ValueError with a readable reason, such as a used-up allowance."""
    for i in range(0, len(ips), BATCH):
        batch = ips[i : i + BATCH]
        reply = _ask(batch, key, proxy_port)
        for ip in batch:
            yield ip, parse(reply.get(ip))


def _ask(ips: list[str], key: str, proxy_port: int | None) -> dict:
    # In the path, not as POST data: without other parameters, that checks the sender's own IP instead.
    url = URL + ",".join(ips) + ("?" + urlencode({"key": key}) if key else "")
    ways = openers(proxy_port)
    if urllib.request.getproxies():
        # The system proxy is probably v2rayx, and proxycheck.io refuses proxied requests without a key.
        ways.insert(0, urllib.request.build_opener(urllib.request.ProxyHandler({})))
    for opener in ways:
        try:
            try:
                response = opener.open(url, timeout=10)
            except urllib.error.HTTPError as e:
                response = e  # a refusal, with the reason in the same JSON format
            with response:
                body = response.read(5_000_000)
            break
        except (OSError, http.client.HTTPException) as e:
            error = e
    else:
        raise ValueError(f"Could not reach proxycheck.io: {error}")
    try:
        reply = json.loads(body)
        status = reply["status"]
    except (ValueError, KeyError, TypeError):
        raise ValueError("proxycheck.io sent an unexpected reply") from None
    if status not in ("ok", "warning"):
        raise ValueError(f"proxycheck.io: {reply.get('message', status)}")
    return reply


def parse(entry: dict | None) -> dict | None:
    try:
        found, network = entry["detections"], entry["network"]
        flags = [flag for flag in FLAGS if found.get(flag) is True]
        kind = str(network.get("type") or "unknown").lower()
        return {
            "score": 100 - min(100, max(0, int(found["risk"]))),
            "flags": flags or [kind],
            "about": [str(x) for x in (entry["location"].get("country_name"), network.get("provider")) if x],
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
