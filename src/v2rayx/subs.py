"""Download subscriptions."""

import http.client
import string
import urllib.error
import urllib.request
from urllib.parse import quote, urlsplit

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
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):  # urllib would also open file:// URLs
        raise ValueError("subscription URL must start with http:// or https://")
    path, query = (quote(part, safe=string.punctuation) for part in (parts.path, parts.query))
    request_url = parts._replace(path=path, query=query).geturl()
    for opener in openers(proxy_port):
        try:
            request = urllib.request.Request(request_url, headers={"User-Agent": "v2rayx"})
            with opener.open(request, timeout=20) as r:
                body = r.read(MAX_BYTES + 1)
        except http.client.InvalidURL:  # its message contains parts of the URL, which are private
            raise ValueError("the URL is not valid") from None
        except urllib.error.HTTPError as e:  # its message can contain the URL of a redirect
            error = f"download failed: HTTP error {e.code}"
            continue
        except (OSError, http.client.HTTPException) as e:
            error = f"download failed: {e}"
            continue
        if len(body) > MAX_BYTES:
            error = "subscription is too large"
            continue
        servers, errors = parse_many(body.decode("utf-8-sig", "replace"), url)
        if servers:
            return servers, errors
        error = errors[0] if errors else "subscription is empty"  # maybe a page saying the site is blocked
    raise ValueError(error)
