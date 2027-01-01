"""Find, download and update the xray binary and its geo files."""

import hashlib
import os
import platform
import re
import tempfile
import urllib.request
import zipfile
from pathlib import Path

RELEASES = "https://github.com/XTLS/Xray-core/releases"
EXE = "xray.exe" if os.name == "nt" else "xray"
SYSTEMS = {"Linux": "linux", "Darwin": "macos", "Windows": "windows"}
MACHINES = {"x86_64": "64", "amd64": "64", "arm64": "arm64-v8a", "aarch64": "arm64-v8a"}


class CoreError(Exception):
    """A problem with xray that the user should see."""


def asset_name() -> str:
    try:
        return f"Xray-{SYSTEMS[platform.system()]}-{MACHINES[platform.machine().lower()]}.zip"
    except KeyError:
        raise CoreError(
            f"No automatic download for {platform.system()} {platform.machine()}. "
            "Set the path to xray in Settings or with --xray."
        ) from None


def binary(home: Path, settings: dict) -> Path | None:
    if settings["xray_path"]:
        path = Path(settings["xray_path"]).expanduser().absolute()
        if not path.is_file():
            raise CoreError(f"xray not found at {path}")
        return path
    path = home / EXE
    return path if path.is_file() else None


def environment(home: Path, xray: Path) -> dict:
    assets = home if (home / "geoip.dat").exists() else xray.parent
    return os.environ | {"XRAY_LOCATION_ASSET": str(assets)}


def install(home: Path, progress=lambda text: None) -> str:
    """Download the latest release and return its version. The caller must stop a running xray first."""
    asset = asset_name()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with urllib.request.urlopen(f"{RELEASES}/latest", timeout=20) as r:
            version = r.geturl().rsplit("/", 1)[-1]
        url = f"{RELEASES}/download/{version}/{asset}"
        with urllib.request.urlopen(url + ".dgst", timeout=20) as r:
            digest = re.search(r"SHA2-256=\s*([0-9a-f]{64})", r.read(10_000).decode())
        if not digest:
            raise CoreError("The xray release has no SHA2-256 checksum")
        with tempfile.TemporaryFile() as f:
            sha = hashlib.sha256()
            with urllib.request.urlopen(url, timeout=30) as r:
                total = int(r.headers.get("Content-Length") or 0)
                while chunk := r.read(1 << 16):
                    f.write(chunk)
                    sha.update(chunk)
                    if total:
                        progress(f"Downloading xray {version}: {f.tell() * 100 // total}%")
            if sha.hexdigest() != digest[1]:
                raise CoreError("The xray download is corrupted: checksum mismatch")
            progress(f"Installing xray {version}")
            _extract(f, home)
    except OSError as e:
        raise CoreError(f"Could not install xray: {e}") from e
    return version


def _extract(archive, home: Path) -> None:
    with zipfile.ZipFile(archive) as z:
        for name in ("geoip.dat", "geosite.dat", EXE):
            tmp = home / f"{name}.new"
            tmp.write_bytes(z.read(name))
            tmp.chmod(0o755 if name == EXE else 0o644)
            tmp.replace(home / name)
