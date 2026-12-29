"""JSON files in the user data directory. They hold credentials, so only the user may read them."""

import json
import os
import tempfile
from pathlib import Path

import platformdirs

HOME = Path(platformdirs.user_data_dir("v2rayx", appauthor=False))

DEFAULT_SETTINGS = {
    "port": 10808,
    "xray_path": "",
    "auto_connect": False,
    "bypass_lan": True,
    "block_ads": False,
    "direct_country": "",
    "rules": "",
    "log_level": "info",
    "purity_key": "",
    "parallel_speed": False,
    "parallel_purity": True,
}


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
