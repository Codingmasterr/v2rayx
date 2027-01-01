import os
import subprocess
import sys
import time

import psutil
import pytest

from v2rayx import cli, config, daemon, links, probe, store, subs

RUN = """
import sys
from pathlib import Path
from v2rayx import cli
cli.HOME = Path(sys.argv.pop(1))
try:
    cli.main()
finally:
    assert "textual" not in sys.modules
"""
LINK = "ss://YWVzLTI1Ni1nY206cHc@127.0.0.1:1#dead"
SUB = "https://example.com/private-token"


def until(condition, timeout=30):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.1)


@pytest.mark.parametrize("mode", ["always", "fastest", "balanced", "manual"])
def test_daemon_connects_recovers_and_stops(home, xray, settings, links, mode):
    port = settings["port"]
    args = [f"--mode={mode}", f"--port={port}", f"--xray={xray}", *(f"--link={link}" for link in links)]
    command = [sys.executable, "-c", RUN, home, "--daemon", *args]
    with open(home / "output", "wb") as output:
        process = subprocess.Popen(command, stdout=output, stderr=output)
    try:
        until(lambda: daemon.running(home) and probe._delay(port))
        assert daemon.running(home)["mode"] == mode
        assert not (home / "access.log").exists()
        assert b"already running" in subprocess.run(command, capture_output=True, check=False).stderr

        first = daemon.running(home)["run"]
        psutil.Process(int((home / "xray.pid").read_text())).kill()
        until(lambda: (daemon.running(home) or {"run": first})["run"] != first and probe._delay(port))
    finally:
        process.terminate()
        code = process.wait(20)
    if os.name != "nt":  # there, terminate() gives it no chance to clean up
        assert code == 0
        assert not daemon.running(home) and not probe._listening(port)
        assert "Stopped" in (home / "output").read_text()


def test_stops_quickly_during_a_test(home, xray, settings):
    if os.name == "nt":
        pytest.skip("no SIGTERM")
    # Accepts connections but never answers, so every test runs into its timeout.
    import socket

    with socket.create_server(("127.0.0.1", 0)) as silent:
        link = f"ss://YWVzLTI1Ni1nY206cHc@127.0.0.1:{silent.getsockname()[1]}#silent"
        args = ["--mode=fastest", f"--port={settings['port']}", f"--xray={xray}", f"--link={link}"]
        process = subprocess.Popen([sys.executable, "-c", RUN, home, "--daemon", *args])
        until(lambda: psutil.Process(process.pid).children())
        time.sleep(1)
        children = psutil.Process(process.pid).children()
        process.terminate()
        assert process.wait(4) == 0
        assert not any(child.is_running() for child in children)


def test_options_become_settings(tmp_path):
    file = tmp_path / "options"
    file.write_text(
        f"# comment\n\n--daemon\n--sub {SUB}?a=b\n--link={LINK}\n--rule direct geosite:google\n--rule=block x.com\n"
    )
    chain = LINK.replace(":1#dead", ":2#hop")
    args, settings, servers = cli.parse_args(
        [f"@{file}", "--chain", chain, "--no-bypass-lan", "--port=99", "--listen=127.0.0.1", "--listen=::1"]
    )
    assert args.sub == [f"{SUB}?a=b"] and args.mode == "always"
    assert [s.name for s in servers] == ["dead"]
    assert settings["rules"] == "direct geosite:google\nblock x.com"
    assert (settings["listen"], settings["port"]) == ("127.0.0.1, ::1", 99)
    assert not settings["bypass_lan"] and not settings["access_log"]
    assert [hop.name for hop in config.parse_chain(settings["chain"])] == ["hop"]
    assert settings.keys() == store.DEFAULT_SETTINGS.keys()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--link", LINK], "need --daemon"),
        (["--daemon"], "--sub or --link"),
        (["--daemon", "--link=nope"], "--link: unsupported"),
        (["--daemon", "--link", LINK, "--chain=nope"], "--chain: unsupported"),
        (["--daemon", "--link", LINK, "--rule=nope"], "--rule: Rule 1"),
        (["--daemon", "--link", LINK, "--port=0"], "--port"),
        (["--daemon", "--link", LINK, "--listen=lan"], "--listen: "),
        (["--daemon", "--link", LINK, "--listen=::1", "--listen=lan"], "--listen: "),
        (["--daemon", "--link", LINK, "--server=x"], "--mode manual"),
        (["--daemon", "--link", LINK, "--xray=/missing"], "--xray: "),
        (["--daemon", "--subs", SUB], "--subs"),
        (["--daemon", f"--subs={SUB}"], "--subs"),
    ],
)
def test_wrong_options_are_explained_without_private_values(args, message, capsys):
    with pytest.raises(SystemExit) as e:
        cli.parse_args(args)
    error = capsys.readouterr().err
    assert e.value.code == 2 and message in error and "private-token" not in error


def test_failed_download_keeps_the_servers_of_the_last_start(tmp_path, monkeypatch, caplog):
    def fail(_):
        raise ValueError("download failed")

    monkeypatch.setattr(subs, "fetch", fail)
    store.save(
        tmp_path / "data.json", {"links": [{"link": LINK, "sub": SUB}, {"link": LINK, "sub": "other"}]}
    )
    own = links.parse(LINK.replace(":1#", ":3#"))
    found = cli.find_servers(tmp_path, [SUB], [own, own], [])
    assert [s.id for s in found] == [own.id, links.parse(LINK).id]
    assert cli.find_servers(tmp_path, [SUB], [own], [own.id])[0].sub == SUB, "a hop is never the last server"
    assert "private-token" not in caplog.text
