import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request

import psutil
import pytest

from v2rayx import config, core, daemon, probe, stats, store
from v2rayx.links import parse, parse_many

START = """
import json, sys
from pathlib import Path
from v2rayx import daemon
home, xray, config = Path(sys.argv[1]), Path(sys.argv[2]), json.loads(sys.stdin.read())
daemon.start(home, xray, config, {"mode": "manual"})
"""


def start(home, xray, settings, servers, mode="manual"):
    metrics = daemon.free_ports(1)[0]
    return daemon.start(home, xray, config.build(servers, settings, mode, metrics, home), {"mode": mode})


def get_through(port):
    proxy = urllib.request.ProxyHandler({"https": f"http://127.0.0.1:{port}"})
    with urllib.request.build_opener(proxy).open(config.PROBE_URL, timeout=15) as r:
        return r.status


def test_outlives_its_parent_then_reattach_and_stop(home, xray, settings, links):
    cfg = config.build([parse(links[0])], settings, "manual", daemon.free_ports(1)[0], home)
    subprocess.run(
        [sys.executable, "-c", START, home, xray], input=json.dumps(cfg), text=True, check=True, timeout=30
    )
    state = daemon.running(home)
    assert state["mode"] == "manual"
    assert get_through(state["port"]) == 204
    now, total = stats.record(home, state)
    assert now["down"] > 0 and total["down"] == now["down"]

    process = psutil.Process(int((home / "xray.pid").read_text()))
    daemon.stop(home)
    assert not process.is_running()
    assert daemon.running(home) is None
    assert store.load(home / "totals.json", {})["down"] >= now["down"]


def test_stale_pid_never_kills_another_process(home, xray):
    store.save(home / "state.json", {"exe": str(xray), "metrics_port": 1, "run": "x"})
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as other:
        (home / "xray.pid").write_text(str(other.pid))
        assert daemon.running(home) is None
        daemon.stop(home)
        assert other.poll() is None
        assert not (home / "xray.pid").exists()


def test_users_own_xray_is_not_ours(home, xray, settings, links):
    """Same binary, different arguments."""
    path = home / "own.json"
    store.save(path, config.build([parse(links[0])], settings, "manual", daemon.free_ports(1)[0], home))
    own = subprocess.Popen([xray, "run", "-c", path], stdout=subprocess.DEVNULL)
    try:
        store.save(home / "state.json", {"exe": str(xray), "metrics_port": 1, "run": "x"})
        (home / "xray.pid").write_text(str(own.pid))
        daemon.stop(home)
        assert own.poll() is None
    finally:
        own.kill()
        own.wait()


def test_port_held_by_another_xray_is_reported(home, tmp_path_factory, xray, settings, links):
    other = tmp_path_factory.mktemp("other")
    for name in ("geoip.dat", "geosite.dat"):
        os.link(home / name, other / name)
    start(other, xray, settings, [parse(links[0])])
    try:
        with pytest.raises(core.CoreError, match="already in use"):
            start(home, xray, settings, [parse(links[0])])
    finally:
        daemon.stop(other)


def test_bad_config_leaves_the_current_connection_alone(home, xray, settings, links):
    state = start(home, xray, settings, [parse(links[0])])
    bad = parse(links[1].replace("security=none", "security=reality"))
    with pytest.raises(core.CoreError):
        start(home, xray, settings, [bad])
    assert daemon.running(home) == state


def test_busy_new_port_leaves_the_current_connection_alone(home, xray, settings, links):
    state = start(home, xray, settings, [parse(links[0])])
    with socket.create_server(("127.0.0.1", 0)) as other:
        busy = settings | {"port": other.getsockname()[1]}
        with pytest.raises(core.CoreError, match="already in use"):
            start(home, xray, busy, [parse(links[0])])
    assert daemon.running(home) == state


@pytest.mark.skipif(os.name == "nt", reason="needs a shell script")
@pytest.mark.parametrize("command", ["exec", ""])
def test_xray_behind_a_script_is_never_left_running(home, xray, settings, links, command):
    script = home / "wrapper"
    script.write_text(f'#!/bin/sh\n{command} "{xray}" "$@"\nexit $?\n')
    script.chmod(0o755)
    if command:
        state = start(home, script, settings, [parse(links[0])])
        assert daemon.running(home) == state
        daemon.stop(home)
    else:
        with pytest.raises(core.CoreError, match="script"):
            start(home, script, settings, [parse(links[0])])
    deadline = time.monotonic() + 5
    while probe._listening(settings["port"]):
        assert time.monotonic() < deadline
        time.sleep(0.05)


def test_full_disk_does_not_prevent_stopping(home, xray, settings, links, monkeypatch):
    start(home, xray, settings, [parse(links[0])])

    def full(*_):
        raise OSError("No space left on device")

    monkeypatch.setattr(stats, "record", full)
    daemon.stop(home)
    assert not probe._listening(settings["port"])


def test_unusable_xray_is_reported_not_blamed_on_servers(home, links):
    broken = home / "broken"
    broken.write_bytes(b"junk")
    with pytest.raises(core.CoreError, match="Could not run xray"):
        list(probe.delays(home, broken, parse_many("\n".join(links))[0]))


def test_waits_for_every_test_port(home, xray, links, monkeypatch):
    checked, real = set(), probe._listening
    monkeypatch.setattr(probe, "_listening", lambda port: real(port) and not checked.add(port))
    with probe._test_xray(home, xray, parse_many("\n".join(links))[0]) as ports:
        assert checked == set(ports)


def test_only_one_window(tmp_path):
    with store.lock(tmp_path), pytest.raises(OSError):
        store.lock(tmp_path)
    store.lock(tmp_path).close()


def test_restart_replaces_and_rotates_logs(home, xray, settings, links):
    first = start(home, xray, settings, [parse(links[0])])
    second = start(home, xray, settings, [parse(links[1])])
    assert daemon.running(home) == second != first
    assert (home / "error.log.1").exists()


@pytest.mark.parametrize("mode", ["fastest", "balanced"])
def test_balancing_uses_working_servers(home, xray, settings, links, mode):
    dead = parse("ss://YWVzLTI1Ni1nY206cHc@127.0.0.1:1#dead")
    servers = [*parse_many("\n".join(links))[0], dead]
    state = start(home, xray, settings, servers, mode)
    deadline = time.monotonic() + 15
    while len(seen := stats.fetch(state["metrics_port"])["observatory"]) < 4 and time.monotonic() < deadline:
        time.sleep(0.3)
    assert {tag for tag, s in seen.items() if s.get("alive")} == {s.tag for s in servers[:3]}
    assert [get_through(state["port"]) for _ in range(4)] == [204] * 4


def test_delay_isolates_dead_and_invalid_servers(home, xray, links):
    good = parse_many("\n".join(links))[0]
    dead = parse("ss://YWVzLTI1Ni1nY206cHc@127.0.0.1:1#dead")
    invalid = parse("ss://bm9wZTpwdw@127.0.0.1:1#invalid-cipher")
    result = {s.name: ms for s, ms in probe.delays(home, xray, [*good, dead, invalid])}
    assert result.pop("dead") is None
    assert result.pop("invalid-cipher") is None
    assert len(result) == 3 and all(ms > 0 for ms in result.values())


def test_speed(home, xray, links):
    assert probe.speed(home, xray, parse(links[0])) > 0
    assert not probe._active


@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize(("run", "worker"), [("speeds", "_download"), ("exit_ips", "_exit_ip")])
def test_parallel_options(home, xray, links, monkeypatch, run, worker, parallel):
    running, peak, lock = 0, 0, threading.Lock()

    def fake(port, **_):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.3)
        with lock:
            running -= 1
        return port

    monkeypatch.setattr(probe, worker, fake)
    servers = parse_many("\n".join(links))[0]
    results = {s.id: port for s, port in getattr(probe, run)(home, xray, servers, parallel)}
    assert peak == (3 if parallel else 1)
    assert set(results) == {s.id for s in servers} and len(set(results.values())) == 3


def test_totals_survive_restarts_and_never_double_count():
    t = stats.totals({}, "a", 10, 100)
    t = stats.totals(t, "a", 15, 150)
    t = stats.totals(t, "a", 15, 150)
    t = stats.totals(t, "b", 1, 2)
    assert (t["up"], t["down"]) == (16, 152)
