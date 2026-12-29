"""The background xray process. It outlives the TUI and is controlled through xray.pid."""

import json
import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

import psutil

from . import stats, store
from .core import CoreError, environment

ARGS = ["run", "-c", "stdin:"]
LOGS = ("error.log", "access.log", "stdout.log")

if os.name == "nt":
    DETACH = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
else:
    DETACH = {"start_new_session": True}


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _find(home: Path) -> tuple[psutil.Process, dict] | None:
    """Our xray, or None. PIDs are reused, so the binary and arguments must match what we started."""
    state = store.load(home / "state.json", None)
    try:
        process = psutil.Process(int((home / "xray.pid").read_text()))
        if state and _same_path(process.exe(), state["exe"]) and process.cmdline()[1:] == ARGS:
            return process, state
    except (OSError, ValueError, psutil.Error):
        pass
    return None


def running(home: Path) -> dict | None:
    found = _find(home)
    return found[1] if found else None


def stop(home: Path) -> None:
    if found := _find(home):
        process, state = found
        stats.record(home, state)  # before terminate(): the counters die with the process
        try:
            process.terminate()
            process.wait(5)
        except psutil.TimeoutExpired:
            process.kill()
            process.wait(5)
        except psutil.NoSuchProcess:
            pass
    (home / "xray.pid").unlink(missing_ok=True)
    (home / "state.json").unlink(missing_ok=True)


def free_ports(count: int) -> list[int]:
    sockets = [socket.create_server(("127.0.0.1", 0)) for _ in range(count)]
    ports = [s.getsockname()[1] for s in sockets]
    for s in sockets:
        s.close()
    return ports


def _check_port(port: int) -> None:
    # xray listens with SO_REUSEPORT on Linux, so it would silently share the port instead of failing.
    try:
        socket.create_server(("127.0.0.1", port)).close()
    except OSError:
        raise CoreError(f"Port {port} is already in use. Change it in Settings.") from None


def validate(home: Path, xray: Path, config: dict) -> None:
    try:
        result = subprocess.run(
            [xray, "run", "-test", "-c", "stdin:"],
            input=json.dumps(config).encode(),
            capture_output=True,
            env=environment(home, xray),
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CoreError(f"Could not run xray: {e}") from e
    if result.returncode:
        raise CoreError(last_line(result.stdout + result.stderr))


def last_line(output: bytes) -> str:
    lines = output.decode("utf-8", "replace").strip().splitlines()
    # xray chains errors with " > "; the last part is the actual cause.
    return "xray: " + (lines[-1].rsplit(" > ", 1)[-1] if lines else "exited without an error message")


def start(home: Path, xray: Path, config: dict, info: dict) -> dict:
    """Validate the config, replace any running xray, and return the new state once it is ready."""
    validate(home, xray, config)
    stop(home)
    port = config["inbounds"][0]["port"]
    metrics_port = int(config["metrics"]["listen"].rpartition(":")[2])
    _check_port(port)
    _check_port(metrics_port)
    # shortcut: logs rotate only here, because Windows can't rename open files; a very long run grows them.
    for name in LOGS:
        if (home / name).exists():
            (home / name).replace(home / f"{name}.1")

    with open(os.open(home / "stdout.log", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
        process = subprocess.Popen(
            [xray, *ARGS],
            stdin=subprocess.PIPE,
            stdout=out,
            stderr=subprocess.STDOUT,
            cwd=home,
            env=environment(home, xray),
            **DETACH,
        )
    state = info | {"exe": str(xray), "port": port, "metrics_port": metrics_port, "run": uuid.uuid4().hex}
    try:
        store.save(home / "state.json", state)
        (home / "xray.pid").write_text(str(process.pid))
        with process.stdin as pipe:
            pipe.write(json.dumps(config).encode())
        deadline = time.monotonic() + 10
        while stats.fetch(metrics_port) is None:
            if process.poll() is not None:
                raise CoreError(last_line((home / "stdout.log").read_bytes()))
            if time.monotonic() > deadline:
                raise CoreError("xray did not start within 10 seconds")
            time.sleep(0.1)
    except BaseException as e:
        process.kill()
        process.wait()
        stop(home)
        if isinstance(e, OSError):
            raise CoreError(f"Could not start xray: {e}") from e
        raise
    return state
