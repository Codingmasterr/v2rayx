"""Always-connect mode: a background process that checks the connection and replaces a server that is down.

Like xray, it outlives the TUI. The mode is on while the file `always` exists, and the keeper exits once it is gone,
so nothing ever has to kill it. The TUI and the keeper both start and stop xray, so both hold switching() meanwhile.
"""

import contextlib
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

from . import config, core, daemon, history, probe, stats, store
from .links import Server

log = logging.getLogger("v2rayx")

CHECK_EVERY = 30  # seconds
RETRY_AFTER = 3

if os.name == "nt":
    # Not DETACHED_PROCESS: without a console to inherit, every xray used for tests would open a window.
    DETACH = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
else:
    DETACH = {"start_new_session": True}


def wanted(home: Path) -> bool:
    return (home / "always").exists()


def switching(home: Path):
    """The lock to hold while starting or stopping xray. Starting takes 50 seconds at the very most."""
    return store.lock(home, "switch.lock", wait=60)


def connect(home: Path, xray: Path, servers: list[Server], settings: dict, mode: str) -> None:
    """Start xray and turn always-connect on or off to match the mode. The caller holds switching()."""
    cfg = config.build(servers, settings, mode, daemon.free_ports(1)[0], home)
    chain = [hop["name"] for hop in settings["chain"]]
    daemon.start(home, xray, cfg, {"mode": mode, "servers": {s.id: s.name for s in servers}, "chain": chain})
    if mode == "always":
        (home / "always").touch()
    else:
        (home / "always").unlink(missing_ok=True)


def disconnect(home: Path) -> None:
    with switching(home):
        daemon.stop(home)
        (home / "always").unlink(missing_ok=True)


def running(home: Path) -> bool:
    try:
        store.lock(home, "keeper.lock").close()
    except OSError:
        return True
    return False


def ensure(home: Path) -> None:
    """Start the keeper if the mode is on but none is running, which is also the case after a reboot or crash."""
    if not wanted(home) or running(home):
        return
    nowhere = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
    process = subprocess.Popen(
        [sys.executable, "-m", "v2rayx.keeper", str(home)],
        cwd=home,  # -m imports from the current directory first, so it must be one of ours
        **nowhere,
        **DETACH,
    )
    while not running(home):
        if process.poll() is not None:
            if wanted(home):
                raise core.CoreError("The always-connect process did not start")
            return
        time.sleep(0.1)


def check(state: dict | None) -> tuple[str, int] | None:
    """The exit IP and how many milliseconds the check took, or None if the connection is down."""
    if not state:
        return None
    if found := probe.timed_check(state["port"]):
        return found
    time.sleep(RETRY_AFTER)  # switching breaks open connections, so don't do it for a short interruption
    return probe.timed_check(state["port"])


def switch(home: Path, down: dict | None) -> None:
    """Connect to the first server that passes the check, trying the ones after the current server first."""
    data = store.load_data(home)
    chain = data["settings"]["chain"]
    hops = [hop["id"] for hop in chain]
    servers = [s for s in store.servers(data) if s.id not in hops]
    old = (down or store.load(home / "state.json", {})).get("servers", {})
    after = next((i for i, s in enumerate(servers, 1) if s.id in old), 0)
    xray = core.binary(home, data["settings"])
    if not xray:
        raise core.CoreError("xray is not installed. Connect once in v2rayx to download it.")
    results = probe.checks(home, xray, servers[after:] + servers[:after], chain)
    try:
        # A long list takes minutes if every server is down, so also stop when the mode is turned off.
        server, ip = next((r for r in results if r[1] or not wanted(home)), (None, None))
    finally:
        probe.cancel()  # otherwise close() waits for the servers that have not answered yet
        results.close()
        probe.reset()
    if not ip:
        log.warning("None of the %d servers passed the check", len(servers))
        return
    with switching(home):
        current = daemon.running(home)
        replaced = current and not (down and current["run"] == down["run"])  # by the user, during the search
        if wanted(home) and not replaced:
            connect(home, xray, [server], data["settings"], "always")
            log.info("Connected to %s, exit IP %s", server.name, ip)


def wait(home: Path) -> None:
    """Sleep until the next check is due, or until xray dies or the mode is turned off."""
    connected = daemon.running(home)
    for _ in range(CHECK_EVERY):
        time.sleep(1)
        if not wanted(home) or (connected and not daemon.running(home)):
            return


def run(home: Path) -> None:
    """Keep the connection up until the mode is turned off."""
    last_ip = None
    while wanted(home):
        try:
            state = daemon.running(home)
            if state:
                with contextlib.suppress(OSError):  # a full disk must not stop the checks
                    stats.record(home, state)  # the TUI, which also does this, may be closed
            found = check(state)
            ip = found[0] if found else None
            if state:
                history.record_check(home, state, found[1] if found else None)
            if not ip:
                log.warning("The connection is down" if state else "xray is not running")
                switch(home, state)
            elif ip != last_ip:
                log.info("The connection works, exit IP %s", ip)
            last_ip = ip
            wait(home)
        except Exception as e:  # whatever went wrong, keep trying
            log.error("Could not restore the connection: %s", e, exc_info=not isinstance(e, core.CoreError))
            time.sleep(RETRY_AFTER)


def main(home: Path) -> None:
    store.set_up_logging(home, "keeper.log")
    try:
        lock = store.lock(home, "keeper.lock", wait=5)  # an earlier one may be about to exit
    except OSError:
        return
    with lock:
        if not wanted(home):
            print("Auto-always-connect is off. Open v2rayx and press A to turn it on.")
            return
        log.info("Auto-always-connect started")
        run(home)
        log.info("Auto-always-connect turned off")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
