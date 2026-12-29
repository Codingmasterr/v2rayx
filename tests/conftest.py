import base64
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from v2rayx import core, daemon, keeper, probe, store

CACHE = Path(__file__).parent.parent / ".xray"
UUID = "b831381d-6324-4d53-ad4f-8cda48b30811"


@pytest.fixture(scope="session")
def xray():
    """The real binary: its behaviour is what most of these tests are about."""
    if not (CACHE / core.EXE).exists():
        core.install(CACHE)
    return CACHE / core.EXE


@pytest.fixture
def home(tmp_path, xray):
    probe._cancelled.clear()  # closing an app in an earlier test sets it
    for name in ("geoip.dat", "geosite.dat"):
        shutil.copy(xray.parent / name, tmp_path)
    yield tmp_path
    keeper.disconnect(tmp_path)


@pytest.fixture
def settings():
    return store.DEFAULT_SETTINGS | {"port": daemon.free_ports(1)[0]}


@pytest.fixture(scope="session")
def links(xray):
    """Share links to real servers: one local xray serving three protocols."""
    ss, vless, vmess = daemon.free_ports(3)
    inbounds = [
        ("shadowsocks", ss, {"method": "aes-256-gcm", "password": "pw", "network": "tcp,udp"}, {}),
        ("vless", vless, {"clients": [{"id": UUID}], "decryption": "none"}, {"network": "raw"}),
        ("vmess", vmess, {"clients": [{"id": UUID}]}, {"network": "ws", "wsSettings": {"path": "/a"}}),
    ]
    config = {
        "inbounds": [
            {"listen": "127.0.0.1", "port": p, "protocol": n, "settings": s, "streamSettings": t}
            for n, p, s, t in inbounds
        ],
        "outbounds": [{"protocol": "freedom"}],
    }
    server = subprocess.Popen([xray, *daemon.ARGS], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
    server.stdin.write(json.dumps(config).encode())
    server.stdin.close()
    deadline = time.monotonic() + 10
    while not probe._listening(vmess):
        assert server.poll() is None and time.monotonic() < deadline
        time.sleep(0.1)
    vmess_json = json.dumps(
        {"add": "127.0.0.1", "port": vmess, "id": UUID, "net": "ws", "path": "/a", "ps": "vm"}
    )
    yield [
        f"ss://{base64.b64encode(b'aes-256-gcm:pw').decode()}@127.0.0.1:{ss}#ss",
        f"vless://{UUID}@127.0.0.1:{vless}?type=tcp&security=none#vl",
        "vmess://" + base64.b64encode(vmess_json.encode()).decode(),
    ]
    server.kill()
    server.wait()
