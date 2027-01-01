"""Traffic counters from xray's metrics endpoint."""

import http.client
import json
from pathlib import Path

from . import history, store


def size(count: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if count < 1000:
            return f"{count:.0f} {unit}" if unit == "B" else f"{count:.1f} {unit}"
        count /= 1000
    return f"{count:.1f} TB"


def fetch(port: int) -> dict | None:
    # http.client, not urllib: it ignores the proxy environment variables.
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", "/debug/vars")
        raw = json.loads(connection.getresponse().read())
        counters = raw["stats"]["inbound"].values()  # one for each listen address
        return {
            "up": sum(c.get("uplink", 0) for c in counters),
            "down": sum(c.get("downlink", 0) for c in counters),
            "outbounds": {
                tag: {"up": c.get("uplink", 0), "down": c.get("downlink", 0)}
                for tag, c in (raw["stats"].get("outbound") or {}).items()
            },
            "observatory": raw.get("observatory") or {},
        }
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        return None
    finally:
        connection.close()


def totals(saved: dict, run: str, up: int, down: int) -> dict:
    """Add only what is new since the last save. Counters restart at zero in every xray run."""
    last = saved.get("last", {})
    if last.get("run") != run:
        last = {"up": 0, "down": 0}
    return {
        "up": saved.get("up", 0) + up - last["up"],
        "down": saved.get("down", 0) + down - last["down"],
        "last": {"run": run, "up": up, "down": down},
    }


def record(home: Path, state: dict, save: bool = True) -> tuple[dict | None, dict]:
    """-> (current counters or None, all-time totals)."""
    path = home / "totals.json"
    saved = store.load(path, {"up": 0, "down": 0})
    now = fetch(state["metrics_port"])
    if now is None:
        return None, saved
    result = totals(saved, state["run"], now["up"], now["down"])
    if save:
        store.save(path, result)
        history.record(home, state, now)
        history.record_connections(home, state)
    return now, result
