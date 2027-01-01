"""The last server here can only be reached through both hops, in the right order."""

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import pytest
from textual.widgets import DataTable, Static

from v2rayx import config, core, daemon, keeper, probe, store
from v2rayx.app import V2rayxApp
from v2rayx.links import parse

USER = "YWVzLTI1Ni1nY206cHc"  # aes-256-gcm:pw
DEAD = f"ss://{USER}@127.0.0.1:1#dead"


def hop(link):
    server = parse(link)
    return {"id": server.id, "name": server.name, "link": link}


@pytest.fixture(scope="module")
def chained(xray):
    """Links to hop 1, hop 2, and a server whose downloads use a separate connection."""
    ports = daemon.free_ports(3)
    ss = {"method": "aes-256-gcm", "password": "pw", "network": "tcp,udp"}
    streams = [{}, {}, {"network": "xhttp", "xhttpSettings": {"path": "/x"}}]

    def forward(tag, port):
        allow = {"firewall": [{"action": "allow"}]}
        return {"tag": tag, "protocol": "freedom", "settings": {"redirect": f"127.0.0.1:{port}", **allow}}

    relay = {
        "inbounds": [
            {"tag": f"in{i}", "listen": "127.0.0.1", "port": port, "protocol": "shadowsocks"}
            | {"settings": ss, "streamSettings": stream}
            for i, (port, stream) in enumerate(zip(ports, streams, strict=True))
        ],
        "outbounds": [
            {"tag": "block", "protocol": "freedom", "settings": {"firewall": [{"action": "block"}]}},
            {"tag": "internet", "protocol": "freedom"},
            forward("to1", ports[1]),
            forward("to2", ports[2]),
        ],
        "routing": {
            "rules": [
                {"inboundTag": ["in0"], "domain": ["full:hop2.invalid"], "outboundTag": "to1"},
                {"inboundTag": ["in1"], "domain": ["full:last.invalid"], "outboundTag": "to2"},
                {"inboundTag": ["in2"], "outboundTag": "internet"},
            ]
        },
    }
    process = subprocess.Popen([xray, *daemon.ARGS], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
    process.stdin.write(json.dumps(relay).encode())
    process.stdin.close()
    deadline = time.monotonic() + 10
    while not all(map(probe._listening, ports)):
        assert process.poll() is None and time.monotonic() < deadline
        time.sleep(0.1)
    download = {"address": "last.invalid", "port": 443, "network": "xhttp", "xhttpSettings": {"path": "/x"}}
    extra = quote(json.dumps({"downloadSettings": download}))
    yield [
        f"ss://{USER}@127.0.0.1:{ports[0]}#first",
        f"ss://{USER}@hop2.invalid:443#second",
        f"ss://{USER}@last.invalid:443?type=xhttp&path=/x&mode=packet-up&extra={extra}#last",
    ]
    process.kill()
    process.wait()


def test_tests_go_through_the_chain_in_order(home, xray, chained):
    first, second, last = map(parse, chained)
    chain = [hop(x) for x in chained[:2]]

    def working(servers, chain):
        return [s.name for s, ms in probe.delays(home, xray, servers, chain) if ms is not None]

    # The relay refuses websites on the hops, so only the last server can answer.
    chains = [chain, chain[:1], chain[::-1], []]
    with ThreadPoolExecutor() as pool:  # failures take seconds
        results = list(pool.map(working, [[first, second, last], [last], [last], [last]], chains))
    assert results == [["last"], [], [], []]
    assert probe.speed(home, xray, last, chain) > 0


@pytest.mark.parametrize("mode", config.MODES)
def test_every_mode_uses_the_chain(home, xray, settings, chained, mode):
    settings = settings | {"chain": [hop(x) for x in chained[:2]]}
    keeper.connect(home, xray, [parse(chained[2])], settings, mode)
    state = daemon.running(home)
    assert state["chain"] == ["first", "second"]
    assert probe.online(state["port"])


def test_a_broken_chain_never_connects_without_it(home, xray, settings, links):
    server = parse(links[0])
    for link, error in (("gone://x", "chain"), ("ss://bm9wZTpwdw@127.0.0.1:1#bad", "xray")):
        chain = [{"id": "x", "name": "bad", "link": link}]
        with pytest.raises(core.CoreError, match=error):
            keeper.connect(home, xray, [server], settings | {"chain": chain}, "manual")
        with pytest.raises(core.CoreError, match=error):
            list(probe.delays(home, xray, [server], chain))
    with pytest.raises(core.CoreError, match="part of the chain"):
        keeper.connect(home, xray, [server], settings | {"chain": [hop(links[0])]}, "manual")
    assert daemon.running(home) is None


def test_ech_lookups_go_through_the_chain(settings, tmp_path):
    last = parse("trojan://pw@a.com:443?ech=a.com%2Budp://1.1.1.1")
    first = parse(DEAD)
    cfg = config.build([last], settings | {"chain": [hop(DEAD)]}, "manual", 1, tmp_path)
    assert (
        cfg["outbounds"][0]["streamSettings"]["tlsSettings"]["echSockopt"]["dialerProxy"] == f"hop-{first.id}"
    )
    assert "echSockopt" not in last.outbound["streamSettings"]["tlsSettings"]


def test_keeper_switches_through_the_chain_and_never_to_a_hop(home, xray, settings, chained, monkeypatch):
    settings = settings | {"xray_path": str(xray), "chain": [hop(x) for x in chained[:2]]}
    saved = [{"link": x, "sub": ""} for x in [DEAD, *chained]]
    store.save(home / "data.json", {"settings": settings, "links": saved})
    keeper.connect(home, xray, [parse(DEAD)], settings, "always")
    tried, real = [], probe.checks

    def checks(home, xray, servers, chain):
        tried.extend(s.name for s in servers)
        return real(home, xray, servers, chain)

    monkeypatch.setattr(probe, "checks", checks)
    keeper.switch(home, daemon.running(home))
    assert tried == ["last", "dead"]
    assert list(daemon.running(home)["servers"].values()) == ["last"]


async def test_choosing_a_chain(home, xray, settings, chained):
    saved = [{"link": x, "sub": ""} for x in chained]
    store.save(home / "data.json", {"settings": settings | {"xray_path": str(xray)}, "links": saved})

    async def until(pilot, condition):
        deadline = time.monotonic() + 30
        while not condition():
            assert time.monotonic() < deadline, [n.message for n in pilot.app._notifications]
            await pilot.pause(0.05)

    def title(app):
        return str(app.query_one("#state", Static).content)

    def via(app):
        line = app.query_one("#chain", Static)
        assert not line.display or line.region.width >= len(str(line.content)), "cut off"
        return str(line.content) if line.display else ""

    def marks(app):
        table = app.query_one("#servers", DataTable)
        return {row[1].plain: row[0].plain for row in map(table.get_row_at, range(3))}

    a = V2rayxApp(home)
    async with a.run_test(size=(130, 32)) as pilot:
        await pilot.press("h", "down", "h")
        assert marks(a) == {"first": "1", "second": "2", "last": ""}
        await pilot.press("c")  # the cursor is on a hop
        await until(pilot, lambda: any("part of the chain" in n.message for n in a._notifications))
        await until(pilot, lambda: not a.busy)
        await pilot.press("f")
        await until(pilot, lambda: a.state and not a.busy)
        assert list(a.state["servers"].values()) == ["last"]
        await until(pilot, lambda: via(a) == "via first → second")

    a = V2rayxApp(home)
    async with a.run_test(size=(80, 24)) as pilot:
        await until(pilot, lambda: a.state)
        await pilot.press("h")  # the cursor is on the first row
        assert "1" in marks(a).values() and "2" not in marks(a).values()
        assert via(a) == "via first → second", "the connection still uses the old chain"
        await pilot.press("H")
        assert store.load_data(home)["settings"]["chain"] == []
        await pilot.press("d")
        await until(pilot, lambda: title(a) == "Not connected" and not via(a))
