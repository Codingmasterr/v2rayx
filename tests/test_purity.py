import http.server
import json
import threading

import pytest

from v2rayx import daemon, purity


def entry(risk=0, kind="Residential", **flags):
    return {
        "network": {"type": kind, "provider": "Example ISP"},
        "location": {"country_name": "Germany"},
        "detections": {"risk": risk, "vpn": False} | flags,
    }


@pytest.fixture
def service(monkeypatch):
    """A stand-in for proxycheck.io: the test sets the reply, and reads the requested paths."""

    class Handler(http.server.BaseHTTPRequestHandler):
        code, reply = 200, {}

        def do_GET(self):
            self.paths.append(self.path)
            self.send_response(self.code)
            self.end_headers()
            self.wfile.write(json.dumps(self.reply).encode())

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(purity, "URL", f"http://127.0.0.1:{server.server_port}/v3/")
    Handler.port, Handler.paths = server.server_port, []
    yield Handler
    server.shutdown()


def test_score_is_higher_for_cleaner_addresses():
    assert purity.parse(entry()) == {
        "score": 100,
        "flags": ["residential"],
        "about": ["Germany", "Example ISP"],
    }
    bad = purity.parse(entry(66, "Hosting", vpn=True, hosting=True))
    assert (bad["score"], bad["flags"]) == (34, ["vpn", "hosting"])
    for broken in (None, {}, {"error": "Invalid"}, "x", entry(None), entry() | {"location": None}):
        assert purity.parse(broken) is None


def test_batches_and_answers_about_other_addresses(service):
    ips = [f"192.0.2.{i}" for i in range(purity.BATCH + 1)]
    # 198.51.100.1 was not asked about: the real service can answer about the sender's own address.
    service.reply = {"status": "ok", ips[0]: entry(10), "198.51.100.1": entry(50)}
    result = dict(purity.check(ips, "a&b"))
    assert list(result) == ips
    assert result.pop(ips[0])["score"] == 90
    assert set(result.values()) == {None}
    assert service.paths == [f"/v3/{','.join(ips[:-1])}?key=a%26b", f"/v3/{ips[-1]}?key=a%26b"]


def test_refusal_is_shown_and_not_retried_through_the_proxy(service):
    service.code, service.reply = 429, {"status": "denied", "message": "100 queries exhausted"}
    with pytest.raises(ValueError, match="100 queries exhausted"):
        list(purity.check(["192.0.2.1"], proxy_port=service.port))
    assert len(service.paths) == 1


def test_system_proxy_is_bypassed(service, monkeypatch):
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{service.port}")
    service.reply = {"status": "ok"}
    list(purity.check(["192.0.2.1"]))
    assert service.paths == ["/v3/192.0.2.1"]  # a proxied request would show the full URL


def test_unreachable_and_nonsense(service, monkeypatch):
    service.reply = ["not", "an", "object"]
    with pytest.raises(ValueError, match="unexpected"):
        list(purity.check(["192.0.2.1"]))
    monkeypatch.setattr(purity, "URL", f"http://127.0.0.1:{daemon.free_ports(1)[0]}/")
    with pytest.raises(ValueError, match="Could not reach"):
        list(purity.check(["192.0.2.1"]))
