"""Real delay and speed tests through a separate, short-lived xray."""

import http.client
import ipaddress
import json
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from . import config
from .core import CoreError, environment
from .daemon import ARGS, free_ports, last_line, validate
from .links import Server

BATCH = 50
IP_URL = "https://www.cloudflare.com/cdn-cgi/trace"
SPEED_URL = "https://speed.cloudflare.com/__down?bytes="

_active: set[subprocess.Popen] = set()
_cancelled = threading.Event()


class Stopped(CoreError):
    def __init__(self) -> None:
        super().__init__("Stopped")


class CannotRun(CoreError):
    """The xray binary itself is unusable, whatever the servers are."""


def cancel() -> None:
    """Stop all tests until reset(), so quitting never waits for them or leaves an xray behind."""
    _cancelled.set()
    for process in list(_active):
        process.kill()


def cancelled() -> bool:
    return _cancelled.is_set()


def reset() -> None:
    _cancelled.clear()


@contextmanager
def _test_xray(home: Path, xray: Path, servers: list[Server], hops: list[Server]) -> Iterator[list[int]]:
    ports = free_ports(len(servers))
    with tempfile.TemporaryFile() as output:
        try:
            process = subprocess.Popen(
                [xray, *ARGS],
                stdin=subprocess.PIPE,
                stdout=output,
                stderr=subprocess.STDOUT,
                env=environment(home, xray),
            )
        except OSError as e:
            raise CannotRun(f"Could not run xray: {e}") from e
        _active.add(process)
        try:
            if _cancelled.is_set():  # checked after add(), so cancel() can't miss this process
                raise Stopped
            process.stdin.write(json.dumps(config.build_test(servers, ports, hops)).encode())
            process.stdin.close()
            deadline = time.monotonic() + 10
            while not all(map(_listening, ports)):  # xray opens them in no fixed order
                if process.poll() is not None:
                    output.seek(0)
                    raise CoreError(last_line(output.read()))
                if time.monotonic() > deadline:
                    raise CoreError("The test xray did not start")
                time.sleep(0.05)
            yield ports
        finally:
            process.kill()
            process.wait()
            _active.discard(process)


def _listening(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


@contextmanager
def _get(port: int, url: str, timeout: float) -> Iterator[http.client.HTTPResponse]:
    target = urlsplit(url)
    connection = http.client.HTTPSConnection("127.0.0.1", port, timeout=timeout)
    connection.set_tunnel(target.hostname, target.port or 443)
    try:
        # Cloudflare rejects Python's default user agent.
        connection.request("GET", f"{target.path}?{target.query}", headers={"User-Agent": "v2rayx"})
        response = connection.getresponse()
        if response.status >= 300:
            raise http.client.HTTPException(f"HTTP {response.status}")
        yield response
    finally:
        connection.close()


def _delay(port: int) -> int | None:
    start = time.perf_counter()
    try:
        with _get(port, config.PROBE_URL, 8):
            return round((time.perf_counter() - start) * 1000)
    except (OSError, http.client.HTTPException):
        return None


def _exit_ip(port: int) -> str | None:
    try:
        with _get(port, IP_URL, 8) as response:
            fields = dict(line.split("=", 1) for line in response.read(10_000).decode().splitlines())
            return str(ipaddress.ip_address(fields["ip"]))
    except (OSError, http.client.HTTPException, ValueError, KeyError):
        return None


def online(port: int) -> str | None:
    """The exit IP according to the first check site that answers through this port, or None if neither does."""
    found = timed_check(port)
    return found[0] if found else None


def timed_check(port: int) -> tuple[str, int] | None:
    """The same, with the milliseconds that the site which answered took."""
    for url in config.CHECK_URLS:
        started = time.monotonic()
        try:
            with _get(port, url, 8) as response:
                ip = str(ipaddress.ip_address(response.read(100).decode().strip()))
                return ip, round((time.monotonic() - started) * 1000)
        except (OSError, http.client.HTTPException, ValueError):
            pass
    return None


def delays(
    home: Path, xray: Path, servers: list[Server], chain: list[dict]
) -> Iterator[tuple[Server, int | None]]:
    """Yield (server, milliseconds or None) as results arrive. Raises Stopped after cancel()."""
    return _each(home, xray, servers, chain, _delay)


def exit_ips(
    home: Path, xray: Path, servers: list[Server], chain: list[dict], parallel: bool
) -> Iterator[tuple[Server, str | None]]:
    """Yield (server, the IP address websites see or None), like delays()."""
    return _each(home, xray, servers, chain, _exit_ip, workers=16 if parallel else 1)


def checks(
    home: Path, xray: Path, servers: list[Server], chain: list[dict]
) -> Iterator[tuple[Server, str | None]]:
    """Yield (server, exit IP or None if it is down), like delays()."""
    return _each(home, xray, servers, chain, online, workers=BATCH)


def _each(
    home: Path, xray: Path, servers: list[Server], chain: list[dict], test: Callable, workers: int = 16
) -> Iterator[tuple[Server, object]]:
    hops = config.parse_chain(chain)
    if hops:  # otherwise a hop that xray rejects would make every server look broken
        validate(home, xray, config.build_test([], [], hops))
    for i in range(0, len(servers), BATCH):
        yield from _batch(home, xray, servers[i : i + BATCH], hops, test, workers)
        if _cancelled.is_set():
            raise Stopped


def _batch(
    home: Path, xray: Path, servers: list[Server], hops: list[Server], test: Callable, workers: int
) -> Iterator[tuple[Server, object]]:
    try:
        with _test_xray(home, xray, servers, hops) as ports, ThreadPoolExecutor(workers) as pool:
            jobs = {pool.submit(test, port): s for s, port in zip(servers, ports, strict=True)}
            for job in as_completed(jobs):
                if _cancelled.is_set():
                    return  # the server didn't fail, its test was stopped
                yield jobs[job], job.result()
    except CannotRun:
        raise
    except CoreError:
        # One server with settings xray rejects stops the whole batch: split to isolate it.
        if _cancelled.is_set():
            return
        if len(servers) == 1:
            yield servers[0], None
            return
        half = len(servers) // 2
        yield from _batch(home, xray, servers[:half], hops, test, workers)
        yield from _batch(home, xray, servers[half:], hops, test, workers)


def speed(home: Path, xray: Path, server: Server, chain: list[dict]) -> float:
    """Download speed in bytes per second."""
    with _test_xray(home, xray, [server], config.parse_chain(chain)) as [port]:
        return _download(port, seconds=8, megabytes=50)


def speeds(
    home: Path, xray: Path, servers: list[Server], chain: list[dict], parallel: bool
) -> Iterator[tuple[Server, float | None]]:
    """Shorter speed tests of many servers, like delays(). Parallel ones compete for the same connection."""
    return _each(home, xray, servers, chain, _quick_speed, workers=5 if parallel else 1)


def _quick_speed(port: int) -> float | None:
    try:
        return _download(port, seconds=4, megabytes=10)
    except CoreError:
        return None


def _download(port: int, seconds: int, megabytes: int) -> float:
    """Bytes per second, measured until either limit is reached."""
    start, received = time.perf_counter(), 0
    try:
        with _get(port, f"{SPEED_URL}{megabytes * 1_000_000}", 8) as response:
            start = time.perf_counter()
            while time.perf_counter() - start < seconds and (chunk := response.read1(1 << 16)):
                received += len(chunk)
    except (OSError, http.client.HTTPException) as e:
        if not received and not _cancelled.is_set():  # a stall part way through is still a measurement
            raise CoreError(f"Speed test failed: {e}") from e
    if _cancelled.is_set():
        raise Stopped
    return received / (time.perf_counter() - start)
