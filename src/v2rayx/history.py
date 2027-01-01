"""Traffic history for the Analytics tab: how much went through each server, in steps of five minutes.

It also holds how often each device connected to each site, in steps of an hour.
"""

import json
import logging
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from . import access

log = logging.getLogger("v2rayx")

BUCKET = 300  # seconds
HOUR = 3600
DAY = 86400
LOG_CHUNK = 5_000_000  # bytes of the access log to add at once, about 40,000 connections
DIRECT = "Direct"
OTHER = "Other"  # blocked, or sent before xray counted it for a server
STEPS = (
    BUCKET,
    600,
    900,
    1800,
    3600,
    7200,
    10800,
    21600,
    43200,
    *(DAY * n for n in (1, 2, 3, 4, 7, 14, 30, 90, 365)),
)
# shortcut: nothing is ever deleted. Heavy use adds tens of MB a year, a busy network hundreds; merge old rows into hours if that matters.
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(run TEXT PRIMARY KEY, mode TEXT, started INTEGER, seen INTEGER, counters TEXT);
CREATE TABLE IF NOT EXISTS traffic(
    ts INTEGER, server TEXT, mode TEXT, name TEXT,
    up INTEGER DEFAULT 0, down INTEGER DEFAULT 0, PRIMARY KEY(ts, server, mode)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS health(
    ts INTEGER, server TEXT, mode TEXT, name TEXT,
    checks INTEGER, failed INTEGER, delay INTEGER, slowest INTEGER, PRIMARY KEY(ts, server, mode)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS connections(
    ts INTEGER, server TEXT, mode TEXT, name TEXT, device TEXT, site TEXT,
    count INTEGER, PRIMARY KEY(ts, server, mode, device, site)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS logs(run TEXT PRIMARY KEY, position INTEGER);
"""


def _open(home: Path) -> sqlite3.Connection:
    path = home / "history.sqlite3"
    path.touch(0o600)
    db = sqlite3.connect(path, isolation_level=None)  # transactions are started by hand
    try:
        db.executescript(SCHEMA)
    except BaseException:
        db.close()
        raise
    return db


def share(total: int, weights: dict) -> dict:
    """Divide a whole number in proportion to whole-number weights, without losing a byte to rounding."""
    parts, passed, given = {}, 0, 0
    whole = sum(weights.values())
    for key, weight in weights.items():
        passed += weight
        parts[key] = total * passed // whole - given
        given += parts[key]
    return parts


def _buckets(start: int, end: int) -> dict[int, int]:
    """The five-minute steps between two times, and how many seconds of each are in between."""
    if end <= start:
        return {end // BUCKET * BUCKET: 1}
    steps = range(start // BUCKET * BUCKET, end, BUCKET)
    return {step: min(end, step + BUCKET) - max(start, step) for step in steps}


def record(home: Path, state: dict, now: dict, at: float | None = None) -> None:
    """Add what is new in the counters. Safe to call from several processes, and never fails."""
    try:
        with closing(_open(home)) as db, db:
            db.execute("BEGIN IMMEDIATE")  # the TUI and the keeper must not add the same traffic twice
            _record(db, state, now, int(at or time.time()))
    except (sqlite3.Error, OSError) as e:  # history matters less than the connection
        log.warning("Could not save the traffic history: %s", e)


def record_connections(home: Path, state: dict, chunks: int = 1) -> None:
    """Add what is new in the access log. Like record(), safe from several processes, and never fails."""
    try:
        while chunks and _add_log_chunk(home, state):
            chunks -= 1
    except (sqlite3.Error, OSError, ValueError) as e:
        log.warning("Could not save the connections in the history: %s", e)


def _add_log_chunk(home: Path, state: dict) -> bool:
    """-> whether there may be more."""
    path = home / "access.log"
    if not path.exists():
        return False
    with closing(_open(home)) as db, db:
        db.execute("BEGIN IMMEDIATE")  # the position must change together with the counts
        row = db.execute("SELECT position FROM logs WHERE run=?", [state["run"]]).fetchone()
        position = row[0] if row else 0
        with path.open("rb") as f:
            f.seek(position)
            chunk = f.read(LOG_CHUNK)
        new = chunk[: chunk.rfind(b"\n") + 1]  # xray may still be writing the last line
        if not new:
            return False
        names = _names(state)
        db.executemany(
            "INSERT INTO connections VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT DO UPDATE SET name=excluded.name, count=count+excluded.count",
            [
                (ts, server, state.get("mode", ""), name, device, site, count)
                for (ts, device, site, tag), count in access.connections(
                    new.decode("utf-8", "replace")
                ).items()
                for server, name in [names.get(tag, (OTHER, OTHER))]
            ],
        )
        db.execute("INSERT OR REPLACE INTO logs VALUES(?,?)", [state["run"], position + len(new)])
        return len(chunk) == LOG_CHUNK


def _names(state: dict) -> dict[str, tuple[str, str]]:
    """Outbound tag -> ID and name. Not the chain's hops: they carry the same traffic again."""
    return {f"proxy-{i}": (i, name) for i, name in state.get("servers", {}).items()} | {
        "direct": (DIRECT, DIRECT)
    }


def record_check(home: Path, state: dict, delay: int | None, at: float | None = None) -> None:
    """Add a check of the only server in use: milliseconds, or None if it failed. Never fails itself."""
    try:
        with closing(_open(home)) as db:
            for server, name in state["servers"].items():
                _add_check(db, server, state["mode"], name, delay, int(at or time.time()))
    except (sqlite3.Error, OSError) as e:
        log.warning("Could not save the check in the history: %s", e)


def _add_check(db: sqlite3.Connection, server: str, mode: str, name: str, delay: int | None, at: int) -> None:
    db.execute(
        "INSERT INTO health VALUES(?,?,?,?,1,?,?,?) ON CONFLICT DO UPDATE SET name=excluded.name, "
        "checks=checks+1, failed=failed+excluded.failed, delay=delay+excluded.delay, "
        "slowest=max(slowest, excluded.slowest)",
        [at // BUCKET * BUCKET, server, mode, name, delay is None, delay or 0, delay or 0],
    )


def _record(db: sqlite3.Connection, state: dict, now: dict, at: int) -> None:
    row = db.execute("SELECT seen, counters FROM runs WHERE run=?", [state["run"]]).fetchone()
    if row:
        since, last = row[0], json.loads(row[1])
    elif "started" in state:
        since, last = int(state["started"]), {"up": 0, "down": 0, "outbounds": {}}
    else:  # an older version started xray, so when its traffic so far was used is unknown
        since, last = at, now
    if now["up"] < last["up"] or now["down"] < last["down"]:
        return  # another process has already saved a newer reading
    names = _names(state)
    for way in ("up", "down"):
        # Inbound counters are exact but don't know the server. Outbound ones do, but include xray's own checks.
        weights = {
            tag: max(0, counts[way] - last["outbounds"].get(tag, {}).get(way, 0))
            for tag, counts in now["outbounds"].items()
            if tag in names
        }
        if not any(weights.values()):
            weights = {OTHER: 1}
        for tag, amount in share(now[way] - last[way], weights).items():
            server, name = names.get(tag, (OTHER, OTHER))
            # Nothing is recorded while v2rayx is closed, so spread what was used meanwhile.
            parts = share(amount, _buckets(since, at)) if amount else {}
            db.executemany(
                f"INSERT INTO traffic(ts, server, mode, name, {way}) VALUES(?,?,?,?,?) "
                f"ON CONFLICT DO UPDATE SET name=excluded.name, {way}={way}+excluded.{way}",
                [(ts, server, state["mode"], name, part) for ts, part in parts.items() if part],
            )
    tried = last.get("tried", {})
    for tag, seen in now["observatory"].items():
        if tag in names and seen.get("last_try_time", 0) > tried.get(tag, 0):  # not the same check again
            tried[tag] = seen["last_try_time"]
            _add_check(
                db,
                names[tag][0],
                state["mode"],
                names[tag][1],
                seen["delay"] if seen.get("alive") else None,
                at,
            )
    saved = json.dumps({key: now[key] for key in ("up", "down", "outbounds")} | {"tried": tried})
    db.execute(
        "INSERT INTO runs VALUES(?,?,?,?,?) "
        "ON CONFLICT(run) DO UPDATE SET seen=excluded.seen, counters=excluded.counters",
        [state["run"], state["mode"], since, at, saved],
    )


def _average(checks: int, failed: int, delay: int) -> float | None:
    return delay / (checks - failed) if checks > failed else None


def _rates(samples: list[int], connected: int) -> tuple[float, float, float]:
    """Average, 95th percentile and peak in bytes per second, while connected. Idle time counts as zero."""
    samples = sorted(samples, reverse=True)
    above = max(len(samples), connected // BUCKET) // 20  # the busiest 5% of the time
    percentile = samples[above] if above < len(samples) else 0
    average = sum(samples) / max(connected, BUCKET)
    return average, percentile / BUCKET, max(samples, default=0) / BUCKET


def summary(home: Path, seconds: int, mode: str, search: str, columns: int, now: float | None = None) -> dict:
    """Everything the Analytics tab shows. seconds=0 means all time, mode="" all modes."""
    now = int(now or time.time())
    since = (now - seconds) // BUCKET * BUCKET if seconds else 0
    where, args = "ts>=:since", {"since": since, "mode": mode, "search": search.casefold()}
    if mode:
        where += " AND mode=:mode"
    if search:
        where += " AND instr(fold(name), :search)"

    def top(key: str) -> list[tuple[str, list[int]]]:
        routes = f"sum(count * (server NOT IN ('{DIRECT}', '{OTHER}')))"
        routes += "".join(f", sum(count * (server='{server}'))" for server in (DIRECT, OTHER))
        group = f"GROUP BY {key} ORDER BY sum(count) DESC, {key} LIMIT 10"
        return [(name, counts) for name, *counts in query(f"{key}, {routes}", group, "connections")]

    def query(what: str, group: str = "", table: str = "traffic") -> list[tuple]:
        return db.execute(f"SELECT {what} FROM {table} WHERE {where} {group}", args).fetchall()

    with closing(_open(home)) as db:
        db.create_function("fold", 1, str.casefold)
        db.execute("BEGIN")  # so all numbers are from the same moment
        # With max(ts), SQLite takes the other columns from the newest row, and so the newest name.
        servers = query("server, name, sum(up), sum(down), max(ts)", "GROUP BY server")
        # Grouped by time first, because working out the local date of every row is slow.
        samples = query("ts, sum(up), sum(down)", "GROUP BY ts")
        modes = dict(query("mode, sum(up + down)", "GROUP BY mode"))
        samples_of_checks = query("ts, sum(checks), sum(failed), sum(delay)", "GROUP BY ts", "health")
        health = query(
            "name, sum(checks), sum(failed), sum(delay), max(slowest), max(ts)", "GROUP BY server", "health"
        )
        runs = db.execute(
            "SELECT max(started, :since), seen FROM runs WHERE seen>=:since AND (:mode='' OR mode=:mode)",
            args,
        ).fetchall()
        oldest = db.execute("SELECT min(started) FROM runs").fetchone()[0] or now
        args["since"] = since - HOUR + 1 if since else 0  # connections are counted by the hour
        device_count, site_count, connections_since = query(
            "count(DISTINCT device), count(DISTINCT site), min(ts)", "", "connections"
        )[0]
        devices, sites = top("device"), top("site")

    begun = max(since, oldest)
    offset = time.localtime(now).tm_gmtoff
    start = {s: ((since or oldest) + offset) // s * s - offset for s in STEPS}
    step = next((s for s in STEPS if (now - start[s]) // s < columns), STEPS[-1])
    steps = range(start[step], now + 1, step)[-columns:]

    hours = [[0] * 24 for _ in range(7)]  # from Sunday
    days, totals = Counter(), Counter()
    for ts, up, down in samples:
        local = time.localtime(ts)
        hours[(local.tm_wday + 1) % 7][local.tm_hour] += up + down
        days[time.strftime("%Y-%m-%d", local)] += up + down
        totals[(ts + offset) // step * step - offset] += up + down
    checks: dict[int, list[int]] = {}
    for ts, *counts in samples_of_checks:
        known = checks.setdefault((ts + offset) // step * step - offset, [0, 0, 0])
        known[:] = map(sum, zip(known, counts, strict=True))
    online = dict.fromkeys(steps, 0)
    for begin, end in runs:
        for ts in steps[max(0, (begin - steps[0]) // step) : max(0, (end - steps[0]) // step + 1)]:
            online[ts] += max(0, min(end, ts + step) - max(begin, ts))
    connected = sum(end - begin for begin, end in runs)

    return {
        "up": sum(up for _, up, _ in samples),
        "down": sum(down for *_, down in samples),
        "servers": sorted(((*s[:4],) for s in servers), key=lambda s: -s[2] - s[3]),
        "modes": modes,
        "days": dict(days),
        "hours": hours,
        "step": step,
        "steps": [(ts, totals[ts]) for ts in steps],
        "peak": max((up + down for _, up, down in samples), default=0) / BUCKET,
        "down_rates": _rates([down for *_, down in samples], connected),
        "up_rates": _rates([up for _, up, _ in samples], connected),
        "connections": len(runs),
        "connected": connected,
        "uptime": connected / max(1, now - begun),
        # (name, connections through a server, direct and blocked)
        "devices": devices,
        "sites": sites,
        "device_count": device_count,
        "site_count": site_count,
        "connections_since": connections_since,
        # Percent of each step, or None before the first connection ever.
        "online": [
            (ts, 100 * part / max(1, min(now, ts + step) - max(begun, ts)) if ts + step > begun else None)
            for ts, part in online.items()
        ],
        "failed": [(ts, 100 * checks[ts][1] / checks[ts][0] if ts in checks else None) for ts in steps],
        "delays": [(ts, _average(*checks.get(ts, (0, 0, 0)))) for ts in steps],
        "health": [
            (name, checks, failed, _average(checks, failed, delay), slowest)
            for name, checks, failed, delay, slowest, _ in sorted(
                health, key=lambda h: (-h[2] / h[1], -(_average(*h[1:4]) or 0))
            )
        ],
    }
