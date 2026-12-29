"""Download subscriptions."""

import http.client
import urllib.request
from urllib.parse import urlsplit

from .links import Server, parse_many

MAX_BYTES = 5_000_000


def openers(proxy_port: int | None) -> list[urllib.request.OpenerDirector]:
    """Ways to reach the internet, in the order to try them: directly, then through our own proxy if connected."""
    found = [urllib.request.build_opener()]
    if proxy_port:
        proxy = f"http://127.0.0.1:{proxy_port}"
        found.append(
            urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        )
    return found


def fetch(url: str, proxy_port: int | None = None) -> tuple[list[Server], list[str]]:
    """Fetch directly, then through our own proxy if connected. Raises ValueError with a readable reason."""
    if urlsplit(url).scheme not in ("http", "https"):  # urllib would also open file:// URLs
        raise ValueError("subscription URL must start with http:// or https://")
    for opener in openers(proxy_port):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "v2rayx"})
            with opener.open(request, timeout=20) as r:
                body = r.read(MAX_BYTES + 1)
            break
        except (OSError, http.client.HTTPException) as e:
            error = e
    else:
        raise ValueError(f"download failed: {error}")
    if len(body) > MAX_BYTES:
        raise ValueError("subscription is too large")
    servers, errors = parse_many(body.decode("utf-8", "replace"), url)
    if not servers:
        raise ValueError(errors[0] if errors else "subscription is empty")
    return servers, errors
