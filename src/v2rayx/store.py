"""JSON files in the user data directory. They hold credentials, so only the user may read them."""

import json
import logging
import logging.handlers
import os
import tempfile
import time
from pathlib import Path

import platformdirs

from . import links

log = logging.getLogger("v2rayx")

HOME = Path(platformdirs.user_data_dir("v2rayx", appauthor=False))

DEFAULT_SETTINGS = {
    "listen": "127.0.0.1",
    "port": 10808,
    "xray_path": "",
    "auto_connect": False,
    "bypass_lan": True,
    "block_ads": False,
    "direct_country": "",
    "rules": "",
    "chain": [],  # id, name and link of each server that traffic passes through first
    "log_level": "info",
    "access_log": True,  # only daemon mode turns it off
    "purity_key": "",
    "parallel_speed": False,
    "parallel_purity": True,
}


def set_up_logging(home: Path, name: str) -> None:
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = logging.handlers.RotatingFileHandler(
        home / name, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def lock(home: Path, name: str = "v2rayx.lock", wait: float = 0):
    """Return a file that holds a lock until it is closed. Raises OSError if it stays taken for `wait` seconds."""
    deadline = time.monotonic() + wait
    file = open(home / name, "a")  # noqa: SIM115
    while True:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return file
        except OSError:
            if time.monotonic() >= deadline:
                file.close()
                raise
        time.sleep(0.1)


def load(path: Path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return default
    except ValueError:
        # Keep the damaged file so the user can recover it instead of overwriting it on the next save.
        path.replace(path.with_suffix(".bad"))
        return default


def save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent)  # created with mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def load_data(home: Path) -> dict:
    data = {"subs": [], "links": [], "settings": {}} | load(home / "data.json", {})
    data["settings"] = DEFAULT_SETTINGS | data["settings"]
    return data


def servers(data: dict) -> list[links.Server]:
    saved: dict[str, links.Server] = {}  # by ID, because the table can't show the same ID twice
    for item in data["links"]:
        try:
            server = links.parse(item["link"], item["sub"])
            saved.setdefault(server.id, server)
        except ValueError as e:
            log.warning("Skipping a saved server: %s", e)
    return list(saved.values())
