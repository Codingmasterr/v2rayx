import base64
import json

import pytest

from v2rayx import config, daemon, store
from v2rayx.links import parse, parse_many

UUID = "b831381d-6324-4d53-ad4f-8cda48b30811"
PBK = "Z84J2IelR9ch3k8VtlVhhs5ycBUlXA7wHBWcBrjqnAw"


def b64(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value)
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


VMESS = {
    "v": "2",
    "ps": "vm",
    "add": "a.com",
    "port": "443",
    "id": UUID,
    "aid": "0",
    "net": "ws",
    "tls": "tls",
}
LINKS = [
    (
        f"vless://{UUID}@a.com:443?type=tcp&security=reality&sni=b.com&fp=chrome&pbk={PBK}&sid=6ba85179&spx=%2F"
        "&flow=xtls-rprx-vision#%F0%9F%87%A9%F0%9F%87%AA%20DE"
    ),
    (
        f"vless://{UUID}@[2001:db8::1]:443?type=xhttp&security=tls&sni=b.com&path=%2Fx&mode=packet-up&alpn=h2,http/1.1"
        "&extra=%7B%22xPaddingBytes%22%3A%22100-1000%22%7D#xhttp"
    ),
    f"vless://{UUID}@a.com:443?type=grpc&security=tls&serviceName=svc&mode=gun#grpc",
    f"vless://{UUID}@192.168.1.1:80?type=httpupgrade&host=b.com&path=%2Fu#upgrade",
    f"vless://{UUID}@192.168.1.1:80?type=tcp&headerType=http&host=b.com&path=%2F#http-header",
    f"vless://{UUID}@192.168.1.1:80?type=kcp#kcp",
    "trojan://p%40ss%3Aword@a.com:443?sni=b.com&type=ws&path=%2Ft%3Fed%3D2048&allowInsecure=1#trojan",
    "vmess://" + b64(VMESS),
    "vmess://" + b64(VMESS | {"net": "tcp", "type": "none", "port": 80, "tls": ""}),
    f"ss://{b64('aes-256-gcm:pa/ss')}@a.com:8388#sip002",
    f"ss://{b64('chacha20-ietf-poly1305:p@ss@a.com:8388')}#legacy",
    f"ss://2022-blake3-aes-128-gcm:{'MTIzNDU2Nzg5MDEyMzQ1Ng%3D%3D'}@a.com:8388#ss2022",
]


def test_xray_accepts_every_link_type(home, xray, settings):
    servers, errors = parse_many("\n".join(LINKS))
    assert errors == []
    assert len({s.id for s in servers}) == len(LINKS)
    daemon.validate(home, xray, config.build(servers, settings, "fastest", 1, home))


def test_field_details():
    reality, xhttp, *_ = (parse(link) for link in LINKS)
    assert reality.name == "🇩🇪 DE"
    assert reality.transport == "raw+reality"
    assert xhttp.address == "2001:db8::1:443"
    trojan = parse(LINKS[6])
    assert trojan.outbound["settings"]["password"] == "p@ss:word"
    assert trojan.outbound["streamSettings"]["wsSettings"]["path"] == "/t?ed=2048"
    assert "allowInsecure" not in trojan.outbound["streamSettings"]["tlsSettings"]
    assert parse(LINKS[10]).outbound["settings"]["password"] == "p@ss"


def test_one_bad_link_does_not_discard_the_rest():
    text = "\n".join([LINKS[0], "vmess://!!!", "hysteria2://x@y:1", "vless://x@y:99999", "", LINKS[9]])
    for body in (text, base64.b64encode(text.encode()).decode()):
        servers, errors = parse_many(body)
        assert [s.name for s in servers] == ["🇩🇪 DE", "sip002"]
        assert len(errors) == 3
    assert parse_many("<html>") == ([], ["not a list of share links"])


def test_renaming_keeps_identity():
    assert parse(LINKS[0]).id == parse(LINKS[0].partition("#")[0] + "#other").id
    renamed = [parse("vmess://" + b64(VMESS | change)).id for change in ({}, {"ps": "x"}, {"add": "b.com"})]
    assert renamed[0] == renamed[1] != renamed[2]


def test_address_cannot_carry_control_characters():
    with pytest.raises(ValueError, match="address"):
        parse("vmess://" + b64(VMESS | {"add": "\x1b]0;title\x1b\\"}))


def test_subscription_cannot_reach_local_files():
    extra = {
        "downloadSettings": {
            "tlsSettings": {"masterKeyLog": "/x", "MASTER\u212aEYLOG": "/x", "serverName": "s"}
        }
    }
    link = f"vless://{UUID}@a.com:443?type=xhttp&security=tls&extra=" + json.dumps(extra).replace("&", "%26")
    settings = parse(link).outbound["streamSettings"]["xhttpSettings"]
    assert settings["extra"] == {"downloadSettings": {"tlsSettings": {"serverName": "s"}}}


def test_names_lose_control_characters():
    assert parse(LINKS[9].partition("#")[0] + "#a%1B%5B31m%0Ab").name == "a[31mb"


@pytest.mark.parametrize("country", ["", *config.COUNTRIES])
def test_xray_accepts_routing_options(home, xray, settings, country):
    rules = "direct geosite:google\nblock 10.0.0.0/8  # comment\n\nproxy domain:example.com\ndirect geoip:ir"
    options = settings | {"direct_country": country, "block_ads": True, "rules": rules}
    for mode in config.MODES:
        daemon.validate(home, xray, config.build([parse(LINKS[0])], options, mode, 1, home))


def test_bad_rule_names_its_line():
    with pytest.raises(ValueError, match="Rule 2"):
        config.parse_rules("direct a.com\nallow b.com")


def test_plain_domains_do_not_match_parts_of_other_names():
    rules = config.parse_rules("direct x.com\nblock *.y.com\nproxy full:z.com\ndirect 2001:db8::/32")
    assert [match for _, _, match in rules] == ["domain:x.com", "domain:y.com", "full:z.com", "2001:db8::/32"]


def test_damaged_data_file_is_kept(tmp_path):
    (tmp_path / "data.json").write_text("{broken")
    assert store.load_data(tmp_path)["links"] == []
    assert (tmp_path / "data.bad").read_text() == "{broken"
