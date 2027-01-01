import contextlib
import io
import json
import subprocess
import threading
import time

import psutil
import pytest

from v2rayx import config, core, daemon, history, keeper, probe, store
from v2rayx.links import parse

DEAD = "ss://YWVzLTI1Ni1nY206cHc@127.0.0.1:1#dead"


@pytest.fixture
def fragile(xray):
    """A server the test can kill, and its link."""
    port = daemon.free_ports(1)[0]
    ss = {"method": "aes-256-gcm", "password": "pw", "network": "tcp,udp"}
    cfg = {
        "inbounds": [{"listen": "127.0.0.1", "port": port, "protocol": "shadowsocks", "settings": ss}],
        "outbounds": [{"protocol": "freedom"}],
    }
    process = subprocess.Popen([xray, *daemon.ARGS], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
    process.stdin.write(json.dumps(cfg).encode())
    process.stdin.close()
    until(lambda: probe._listening(port))
    yield process, f"ss://YWVzLTI1Ni1nY206cHc@127.0.0.1:{port}#fragile"
    process.kill()
    process.wait()


def until(condition, timeout=20):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def connect(home, xray, settings, links):
    """Save the servers and connect to the first one in always-connect mode."""
    settings = settings | {"xray_path": str(xray)}
    store.save(home / "data.json", {"settings": settings, "links": [{"link": x, "sub": ""} for x in links]})
    with keeper.switching(home):
        keeper.connect(home, xray, [parse(links[0])], settings, "always")
    return daemon.running(home)


def active(home):
    return list((daemon.running(home) or {"servers": {}})["servers"].values())


def test_switches_when_the_server_goes_down_and_stops_when_turned_off(
    home, xray, settings, links, fragile, monkeypatch
):
    monkeypatch.setattr(keeper, "CHECK_EVERY", 1)
    monkeypatch.setattr(keeper, "RETRY_AFTER", 0.1)
    server, link = fragile
    first = connect(home, xray, settings, [link, DEAD, links[0]])
    thread = threading.Thread(target=keeper.run, args=[home], daemon=True)
    thread.start()
    time.sleep(3)
    assert daemon.running(home) == first, "a working connection must be left alone"

    server.kill()
    until(lambda: active(home) == ["ss"] and probe.online(settings["port"]))

    psutil.Process(int((home / "xray.pid").read_text())).kill()
    until(lambda: active(home) == ["ss"] and probe.online(settings["port"]))

    def checks():
        found = history.summary(home, 0, "", "", 9)["health"]
        return {name: (count - failed, failed) for name, count, failed, *_ in found}

    until(lambda: checks().get("ss", (0, 0))[0])
    assert sum(failed for _, failed in checks().values()) >= 1, "the server that went down"

    keeper.disconnect(home)
    thread.join(20)
    assert not thread.is_alive() and not daemon.running(home) and not keeper.wanted(home)


def test_never_makes_things_worse(home, xray, settings, links, fragile):
    server, link = fragile
    state = connect(home, xray, settings, [link, links[0]])
    keeper.switch(home, state | {"run": "older"})
    assert daemon.running(home) == state, "the user connected during the search"
    (home / "always").unlink()
    keeper.switch(home, state)
    assert daemon.running(home) == state, "the mode was turned off"

    state = connect(home, xray, settings, [link, DEAD])
    server.kill()
    server.wait()
    keeper.switch(home, state)
    assert daemon.running(home) == state, "no other server works"


def test_other_modes_turn_it_off_unless_they_fail(home, xray, settings, links):
    connect(home, xray, settings, [links[0]])
    bad = parse(links[1].replace("security=none", "security=reality"))
    with pytest.raises(core.CoreError):
        keeper.connect(home, xray, [bad], settings, "manual")
    assert keeper.wanted(home)
    keeper.connect(home, xray, [parse(links[1])], settings, "manual")
    assert not keeper.wanted(home)


def test_errors_do_not_end_the_keeper(home, monkeypatch):
    calls = []

    def broken(_):
        calls.append(1)
        if len(calls) == 3:
            (home / "always").unlink()
        raise PermissionError("state.json is being replaced")

    monkeypatch.setattr(daemon, "running", broken)
    monkeypatch.setattr(keeper, "RETRY_AFTER", 0)
    (home / "always").touch()
    keeper.run(home)
    monkeypatch.undo()
    assert len(calls) == 3


def test_rules_can_not_divert_the_check(home, xray, settings):
    """Without the server, a direct connection would answer and hide that it is down."""
    rules = "direct domain:ifconfig.rest\ndirect domain:icanhazip.com"
    connect(home, xray, settings | {"rules": rules}, [DEAD])
    assert probe.online(settings["port"]) is None


def test_check_tries_both_sites_and_only_accepts_an_ip(monkeypatch):
    replies = {}

    @contextlib.contextmanager
    def get(_, url, __):
        if url not in replies:
            raise OSError("down")
        yield io.BytesIO(replies[url])

    monkeypatch.setattr(probe, "_get", get)
    first, second = config.CHECK_URLS
    assert probe.online(1) is None
    replies[second] = b"192.0.2.7\n"
    assert probe.online(1) == "192.0.2.7"
    replies[first] = b"2001:db8::1"
    assert probe.online(1) == "2001:db8::1"
    replies.update({first: b"<html>Log in to this network</html>", second: b"\xff"})
    assert probe.online(1) is None
