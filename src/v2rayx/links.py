"""Share links -> servers. Everything here handles untrusted input and raises ValueError on bad links."""

import base64
import hashlib
import json
from dataclasses import dataclass
from functools import cached_property
from urllib.parse import unquote, urlsplit

# xray settings that read or write local files or change how sockets are opened.
UNSAFE_KEYS = {"masterkeylog", "certificates", "sockopt", "echsockopt"}


@dataclass
class Server:
    name: str
    link: str
    outbound: dict
    sub: str = ""

    @cached_property
    def id(self) -> str:
        key = self.link.partition("#")[0]
        if self.outbound["protocol"] == "vmess":  # keeps its name inside the encoded part
            raw = json.loads(_b64(key.partition("://")[2]))
            raw.pop("ps", None)
            key = json.dumps(raw, sort_keys=True)
        return hashlib.sha256(key.encode()).hexdigest()[:12]

    @property
    def tag(self) -> str:
        return f"proxy-{self.id}"

    @property
    def address(self) -> str:
        return f"{self.outbound['settings']['address']}:{self.outbound['settings']['port']}"

    @property
    def transport(self) -> str:
        stream = self.outbound["streamSettings"]
        return stream["network"] + ("" if stream["security"] == "none" else f"+{stream['security']}")


def parse(link: str, sub: str = "") -> Server:
    link = link.strip()
    scheme = link.partition("://")[0].lower()
    if scheme not in PARSERS:
        raise ValueError("unsupported link type")
    name, outbound = PARSERS[scheme](link)
    settings = outbound["settings"]
    address = settings["address"]
    # Addresses are shown on screen, where control characters would reach the terminal.
    if not address or not address.isprintable() or not 0 < settings["port"] < 65536:
        raise ValueError("missing or invalid address or port")
    name = "".join(c for c in name if c.isprintable()).strip()
    return Server(name or f"{address}:{settings['port']}", link, outbound, sub)


def parse_many(text: str, sub: str = "") -> tuple[list[Server], list[str]]:
    """Parse a subscription body (plain or base64). Bad links are reported, not fatal."""
    if "://" not in text:
        try:
            text = _b64(text)
        except ValueError:
            return [], ["not a list of share links"]
    servers, errors = {}, []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith(("#", "//")):
            continue
        try:
            server = parse(line, sub)
            servers.setdefault(server.id, server)
        except (ValueError, RecursionError) as e:
            errors.append(f"line {number}: {e}")
    return list(servers.values()), errors


def _b64(text: str) -> str:
    text = "".join(text.split()).replace("-", "+").replace("_", "/").rstrip("=")
    return base64.b64decode(text + "=" * (-len(text) % 4), validate=True).decode("utf-8-sig")


def _host_port(text: str) -> tuple[str, int]:
    url = urlsplit("//" + text.rstrip("/"))
    return url.hostname or "", url.port or 0


def _split(link: str) -> tuple[str, str, dict, str]:
    """-> (user info, host:port, query, name). Not urlsplit: base64 user info may contain '/'."""
    body, _, name = link.partition("://")[2].partition("#")
    body, _, query = body.partition("?")
    user, _, host = body.rpartition("@")
    # Not parse_qsl: it turns '+' into a space.
    pairs = (p.partition("=") for p in query.split("&") if p)
    return user, host, {k: unquote(v) for k, _, v in pairs}, unquote(name)


def _vless(link: str) -> tuple[str, dict]:
    user, host, q, name = _split(link)
    address, port = _host_port(host)
    settings = {
        "address": address,
        "port": port,
        "id": unquote(user),
        "encryption": q.get("encryption") or "none",
        "flow": q.get("flow", ""),
    }
    return name, _outbound("vless", settings, q)


def _trojan(link: str) -> tuple[str, dict]:
    user, host, q, name = _split(link)
    address, port = _host_port(host)
    settings = {"address": address, "port": port, "password": unquote(user)}
    return name, _outbound("trojan", settings, {"security": "tls"} | q)


def _shadowsocks(link: str) -> tuple[str, dict]:
    user, host, q, name = _split(link)
    if q.get("plugin"):
        raise ValueError("Shadowsocks plugins are not supported")
    if not user:  # legacy form: everything is base64
        user, _, host = _b64(host.rstrip("/")).rpartition("@")
    elif ":" not in unquote(user):
        user = _b64(unquote(user))
    else:
        user = unquote(user)
    method, _, password = user.partition(":")
    address, port = _host_port(host)
    settings = {"address": address, "port": port, "method": method.lower(), "password": password}
    return name, _outbound("shadowsocks", settings, q)


def _vmess(link: str) -> tuple[str, dict]:
    raw = json.loads(_b64(link.partition("://")[2].partition("#")[0]))
    if not isinstance(raw, dict):
        raise ValueError("invalid VMess link")  # noqa: TRY004
    v = {k: str(x) for k, x in raw.items() if x is not None}
    get = v.get
    settings = {
        "address": get("add", ""),
        "port": int(get("port", "0")),
        "id": get("id", ""),
        "security": get("scy") or "auto",
    }
    q = {
        "type": get("net", ""),
        "security": get("tls", ""),
        "headerType": get("type", ""),
        "mode": get("type", ""),
        "serviceName": get("path", ""),
        "seed": get("path", ""),
    } | {k: get(k, "") for k in ("host", "path", "sni", "alpn", "fp")}
    return get("ps", ""), _outbound("vmess", settings, q)


PARSERS = {"vless": _vless, "vmess": _vmess, "trojan": _trojan, "ss": _shadowsocks}


def _outbound(protocol: str, settings: dict, q: dict) -> dict:
    return {"protocol": protocol, "settings": settings, "streamSettings": _stream(q)}


def _drop_empty(d: dict) -> dict:
    return {k: v for k, v in d.items() if v}


def _safe(value):
    """Drop unsafe keys at any depth. casefold() because Go matches JSON keys case-insensitively."""
    if isinstance(value, dict):
        return {k: _safe(v) for k, v in value.items() if k.casefold() not in UNSAFE_KEYS}
    return [_safe(v) for v in value] if isinstance(value, list) else value


def _stream(q: dict) -> dict:
    network = q.get("type") or "raw"
    network = {"tcp": "raw", "splithttp": "xhttp", "websocket": "ws", "mkcp": "kcp"}.get(network, network)
    security = q.get("security") or "none"
    host, path = q.get("host", ""), q.get("path", "")
    stream = {"network": network, "security": security}

    if network == "raw":
        if q.get("headerType") == "http":
            request = {"path": [path or "/"], "headers": {"Host": host.split(",")} if host else {}}
            stream["rawSettings"] = {"header": {"type": "http", "request": request}}
    elif network in ("ws", "httpupgrade"):
        stream[f"{network}Settings"] = {"host": host, "path": path or "/"}
    elif network == "grpc":
        stream["grpcSettings"] = {
            "serviceName": q.get("serviceName", ""),
            "authority": q.get("authority", ""),
            "multiMode": q.get("mode") == "multi",
        }
    elif network == "xhttp":
        # VMess links reuse "type" for the mode and often say "none".
        mode = q.get("mode", "")
        settings = {"host": host, "path": path or "/", "mode": "auto" if mode in ("", "none") else mode}
        if q.get("extra"):
            settings["extra"] = _safe(json.loads(q["extra"]))
        stream["xhttpSettings"] = settings
    elif network == "kcp":
        if q.get("seed") or q.get("headerType", "none") not in ("", "none"):
            raise ValueError("mKCP seed and header types are not supported")
    else:
        raise ValueError(f"unsupported transport {network[:20]!r}")

    if security == "tls":
        stream["tlsSettings"] = _drop_empty(
            {
                "serverName": q.get("sni") or host.split(",")[0],
                "fingerprint": q.get("fp") or "chrome",
                "alpn": [a for a in q.get("alpn", "").split(",") if a],
                "pinnedPeerCertSha256": q.get("pcs"),
                "verifyPeerCertByName": q.get("vcn"),
                "echConfigList": q.get("ech"),
            }
        )
    elif security == "reality":
        stream["realitySettings"] = _drop_empty(
            {
                "serverName": q.get("sni"),
                "fingerprint": q.get("fp") or "chrome",
                "publicKey": q.get("pbk"),
                "shortId": q.get("sid"),
                "spiderX": q.get("spx"),
                "mldsa65Verify": q.get("pqv"),
            }
        )
    elif security != "none":
        raise ValueError(f"unsupported security {security[:20]!r}")
    return stream
