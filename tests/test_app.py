import asyncio
import base64
import http.server
import io
import json
import threading
import time
from types import SimpleNamespace

import psutil
import pytest
from textual.widgets import Button, DataTable, Input, Static, Switch, TabbedContent, TextArea

from v2rayx import core, daemon, keeper, probe, purity, store, subs
from v2rayx.app import V2rayxApp, filter_log
from v2rayx.links import parse


@pytest.fixture
def app(home, xray, settings):
    store.save(home / "data.json", {"settings": settings | {"xray_path": str(xray)}})
    return lambda: V2rayxApp(home)


@pytest.fixture
def sub_url(links):
    """A subscription server whose body the test can change."""

    class Handler(http.server.BaseHTTPRequestHandler):
        body = "\n".join([*links, "bad://link"])

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(self.body.encode())

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/secret-token", Handler
    server.shutdown()


async def until(pilot, condition, timeout=20):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out; busy: {pilot.app.busy!r}, {messages(pilot.app)}"
        await pilot.pause(0.05)


def text(app, selector):
    return str(app.query_one(selector, Static).content)


def button(app, label):
    return next(b for b in app.query(Button) if label in str(b.label))


async def add(pilot, content):
    await pilot.press("a")
    pilot.app.screen.query_one(TextArea).text = content
    await pilot.click("#ok")


async def test_full_session(app, home, sub_url):
    url, handler = sub_url
    first = app()
    async with first.run_test(size=(130, 32)) as pilot:
        await add(pilot, url)
        await until(pilot, lambda: len(first.servers) == 3 and not first.busy)
        await pilot.press("f")
        await until(pilot, lambda: "Fastest" in text(first, "#state") and " ms)" in text(first, "#state"))
        assert all(first.delays.values())
        assert "secret-token" not in first.export_screenshot()
        assert first.screen.max_scroll_y == 0, "the status bar must stay visible"

    # Closing left xray running; a new TUI finds it, updates the subscription and disconnects.
    assert daemon.running(home)
    second = app()
    async with second.run_test(size=(130, 32)) as pilot:
        await until(pilot, lambda: "Connected" in text(second, "#state"))
        handler.body = "<html>expired</html>"
        await pilot.press("u")
        await until(pilot, lambda: not second.busy)
        assert len(second.servers) == 3, "a broken download must not delete servers"
        handler.body = "ss://YWVzLTI1Ni1nY206cHc@127.0.0.1:1#only"
        await pilot.press("u")
        await until(pilot, lambda: [s.name for s in second.servers] == ["only"])
        await pilot.press("d")
        await until(pilot, lambda: text(second, "#state") == "Not connected")
    assert daemon.running(home) is None


async def test_manual_connect_and_names_are_not_markup(app, links):
    a = app()
    async with a.run_test(size=(130, 32)) as pilot:
        await add(pilot, links[0].partition("#")[0] + "#[red]x[/red][/]")
        await pilot.press("c")
        await until(pilot, lambda: "Manual · [red]x[/red][/]" in text(a, "#state"))
        assert a.query_one("#servers", DataTable).get_row_at(0)[1].plain == "[red]x[/red][/]"
        await add(pilot, links[1])
        await pilot.press("x")
        await pilot.pause()
        await pilot.click("#ok")
        await until(pilot, lambda: len(a.servers) == 1)


async def test_settings_are_checked_and_saved(app, home):
    a = app()
    async with a.run_test(size=(130, 50)) as pilot:
        a.query_one(TabbedContent).active = "settings-tab"
        await pilot.pause()
        a.query_one("#rules", TextArea).text = "nonsense"
        a.query_one("#save").press()
        await pilot.pause()
        assert store.load_data(home)["settings"]["rules"] == ""
        a.query_one("#rules", TextArea).text = "direct geosite:google"
        a.query_one("#listen", Input).value = "lan"
        a.query_one("#save").press()
        await pilot.pause()
        assert store.load_data(home)["settings"]["rules"] == ""
        a.query_one("#listen", Input).value = "127.0.0.1,172.17.0.1"
        a.query_one("#port", Input).value = "12345"
        a.query_one("#parallel_speed", Switch).value = True
        a.query_one("#parallel_purity", Switch).value = False
        a.query_one("#save").press()
        await pilot.pause()
    saved = store.load_data(home)["settings"]
    assert saved["listen"] == "127.0.0.1, 172.17.0.1"
    assert (saved["rules"], saved["port"]) == ("direct geosite:google", 12345)
    assert (saved["parallel_speed"], saved["parallel_purity"]) == (True, False)


async def test_background_keeps_xray_and_quit_stops_it(app, home, links):
    a = app()
    async with a.run_test(size=(80, 24)) as pilot:
        await add(pilot, links[0])
        await pilot.press("c")
        await until(pilot, lambda: a.state and not a.busy)
        await pilot.click(button(a, "Background"))
        await until(pilot, lambda: a._exit)
    assert daemon.running(home)
    a = app()
    async with a.run_test(size=(80, 24)) as pilot:
        await until(pilot, lambda: a.state)
        await pilot.click(button(a, "quit"))
        await until(pilot, lambda: a._exit)
    assert daemon.running(home) is None


async def test_always_connect_works_without_the_tui(app, home, links):
    a = app()
    async with a.run_test(size=(80, 24)) as pilot:
        await add(pilot, "\n".join(["ss://YWVzLTI1Ni1nY206cHc@127.0.0.1:1#dead", *links]))
        await pilot.click(button(a, "Always-connect"))
        # Windows needs seconds to notice each closed port, and to start the keeper.
        await until(pilot, lambda: a.state and not a.busy, timeout=60)
        assert text(a, "#state").startswith("Connected · Auto-always-connect · ")
        assert len(a.state["servers"]) == 1 and keeper.running(home)
        assert store.servers(store.load_data(home))[-1].name == "dead", "the fastest are tried first"
        await pilot.press("z")
        await until(pilot, lambda: a._exit)

    before = daemon.running(home)["run"]
    psutil.Process(int((home / "xray.pid").read_text())).kill()
    deadline = time.monotonic() + 20
    while (daemon.running(home) or {"run": before})["run"] == before:
        assert time.monotonic() < deadline, (home / "keeper.log").read_text()
        await asyncio.sleep(0.1)

    a = app()
    async with a.run_test(size=(130, 32)) as pilot:
        await until(pilot, lambda: a.state)
        await pilot.press("d")
        await until(pilot, lambda: not a.busy and a.state is None)
        await until(pilot, lambda: messages(a) == ["Disconnected"], 3)
        await until(pilot, lambda: not keeper.running(home))
    assert daemon.running(home) is None


async def test_status_does_not_wait_for_the_keeper(app, links, monkeypatch):
    starting, go = threading.Event(), threading.Event()

    def ensure(home):
        if keeper.wanted(home):
            starting.set()
            go.wait(20)

    monkeypatch.setattr(keeper, "ensure", ensure)
    a = app()
    async with a.run_test(size=(130, 32)) as pilot:
        await add(pilot, links[0])
        await pilot.press("A")
        await until(pilot, starting.is_set)
        await until(pilot, lambda: a.state, timeout=5)
        go.set()
        await until(pilot, lambda: not a.busy)


async def test_always_connect_resumes_after_a_reboot(app, home, links):
    data = store.load_data(home)
    data["settings"]["auto_connect"] = True  # must not replace the mode with Fastest
    data["links"] = [{"link": links[0], "sub": ""}]
    store.save(home / "data.json", data)
    (home / "always").touch()
    a = app()
    async with a.run_test(size=(130, 32)) as pilot:
        await until(pilot, lambda: "looking for a server" in text(a, "#state"))
        await until(pilot, lambda: a.state)
        assert a.state["mode"] == "always"
        await pilot.press("q")
        await until(pilot, lambda: a._exit)
    assert not daemon.running(home) and not keeper.wanted(home)


async def test_quitting_while_connecting_does_not_leave_xray(app, home, links, monkeypatch):
    starting, go, real = threading.Event(), threading.Event(), daemon.start

    def slow_start(*args):
        starting.set()
        go.wait(10)
        return real(*args)

    monkeypatch.setattr(daemon, "start", slow_start)
    a = app()
    async with a.run_test(size=(80, 24)) as pilot:
        await add(pilot, links[0])
        await pilot.press("c")
        await until(pilot, starting.is_set)
        await pilot.press("q")
        await pilot.pause(0.2)
        go.set()
        await until(pilot, lambda: a._exit)
    assert daemon.running(home) is None


async def test_all_speeds_and_stop(app, links, monkeypatch):
    tested, block = [], threading.Event()

    def download(port, **_):
        if probe._cancelled.is_set():
            raise probe.Stopped
        tested.append(port)
        if block.is_set():
            while not probe._cancelled.wait(0.05):
                pass
            raise probe.Stopped
        if len(tested) == 2:
            raise core.CoreError("stalled")
        return 2_000_000.0

    monkeypatch.setattr(probe, "_download", download)
    a = app()
    async with a.run_test(size=(80, 24)) as pilot:
        await add(pilot, "\n".join([*links, "ss://YWVzLTI1Ni1nY206cHc@127.0.0.1:1#dead"]))
        await pilot.click(button(a, "all speeds"))
        await until(pilot, lambda: len(tested) == 3 and not a.busy)
        table = a.query_one("#servers", DataTable)
        shown = {row[1].plain: row[6].plain for row in map(table.get_row_at, range(4))}
        assert shown.pop("dead") == ""
        assert sorted(shown.values()) == ["2.0 MB/s", "2.0 MB/s", "failed"]

        block.set()
        await pilot.press("S")
        await until(pilot, lambda: len(tested) == 4)
        await pilot.press("escape")
        await until(pilot, lambda: not a.busy)
        assert len(tested) == 4 and not a.speeds
        await pilot.press("t")  # stopping must not break the next test
        await until(pilot, lambda: not a.busy)
        assert sum(ms is not None for ms in a.delays.values()) == 3


async def test_purity_asks_once_per_exit_ip(app, links, monkeypatch):
    asked = []

    def check(ips, key, port):
        asked.append((ips, key, port))
        for ip in ips:
            yield ip, {"score": 34, "flags": ["vpn", "hosting"], "about": ["Germany"]}

    monkeypatch.setattr(purity, "check", check)
    a = app()
    async with a.run_test(size=(130, 32)) as pilot:
        await add(pilot, "\n".join([*links, "ss://YWVzLTI1Ni1nY206cHc@127.0.0.1:1#dead"]))
        a.query_one("#purity_key", Input).value = " my-key "
        a.query_one("#save").press()
        await pilot.pause()
        await pilot.click(button(a, "all IPs"))
        await until(pilot, lambda: asked and not a.busy)
        table = a.query_one("#servers", DataTable)
        shown = {row[1].plain: row[7].plain for row in map(table.get_row_at, range(4))}
        good = "34 vpn, hosting"
        assert shown == {"ss": good, "vl": good, "vm": good, "dead": "failed"}
        [(ips, key, port)] = asked
        assert len(ips) == 1 and key == "my-key" and port is None
        assert "my-key" not in a.export_screenshot()


async def test_stopped_servers_are_not_marked_failed(app):
    a = app()
    async with a.run_test(size=(80, 24)) as pilot:
        await add(pilot, "ss://YWVzLTI1Ni1nY206cHc@192.0.2.1:9#never-answers")
        await pilot.press("t")
        await until(pilot, lambda: probe._active)
        await pilot.press("escape")
        await until(pilot, lambda: not a.busy)
        assert a.delays == {}


@pytest.mark.parametrize("size", [(80, 24), (130, 40)])
async def test_nothing_is_cut_off(app, links, size):
    a = app()
    async with a.run_test(size=size) as pilot:
        await add(pilot, links[0])
        for tab in ("servers-tab", "settings-tab"):
            a.query_one(TabbedContent).active = tab
            await pilot.pause()
            await pilot.pause()
            shown = [w for w in a.query("Button, .field Input, .field Select, .hint") if w.region]
            assert len(shown) > 4
            for w in shown:
                area = w.parent.region
                assert area.x <= w.region.x and w.region.right <= area.right, w
                if isinstance(w, Button):
                    assert area.contains_region(w.region) and a.screen.region.contains_region(w.region), w
            assert a.query_one(f"#{tab}").max_scroll_y == 0
        assert a.query_one("#xray_path").region.width >= 40


async def test_quitting_during_a_test_is_quick_and_leaves_nothing(app):
    a = app()
    async with a.run_test() as pilot:
        await add(pilot, "ss://YWVzLTI1Ni1nY206cHc@192.0.2.1:9#never-answers")
        await pilot.press("t")
        await until(pilot, lambda: probe._active)
        start = time.monotonic()
    while probe._active:
        assert time.monotonic() - start < 4
        await asyncio.sleep(0.05)  # not time.sleep: the worker needs the event loop to finish


async def test_updates_while_closing_are_ignored(app):
    a = app()
    async with a.run_test():
        pane = a.query_one("#subs-tab")
    a.focus_tab(SimpleNamespace(pane=pane))
    a.refresh_log()
    a._loop = asyncio.get_running_loop()
    await asyncio.to_thread(a.call_from_thread, a.show_status, None, None, {"up": 0, "down": 0})


def messages(app):
    return [n.message for n in app._notifications]


async def test_only_an_unexpected_stop_is_an_error(app, home, links):
    a = app()
    async with a.run_test(size=(130, 32)) as pilot:
        await add(pilot, links[0])
        for unexpected in (False, True):
            await pilot.press("c")
            await until(pilot, lambda: a.state and not a.busy)
            if unexpected:
                psutil.Process(int((home / "xray.pid").read_text())).kill()
            else:
                await pilot.press("d")
            await until(pilot, lambda: a.state is None and not a.busy)
            await pilot.pause()  # messages appear a moment after the status changes
            await until(pilot, lambda x=unexpected: any("unexpectedly" in m for m in messages(a)) == x, 3)


async def test_bad_subscription_urls_do_not_crash_or_leak(app):
    a = app()
    async with a.run_test(size=(130, 32)) as pilot:
        for url in (
            "http://[::1/SECRET",
            "http://user:SECRET@127.0.0.1/",
            "http://127.0.0.1:1/?t=SECRET&n=a b",
        ):
            before = len(messages(a))
            await add(pilot, url)
            await until(pilot, lambda n=before: len(messages(a)) > n and not a.busy)
        assert "SECRET" not in " ".join(messages(a))


async def test_downloads_stop_and_block_deleting(app, home, links, monkeypatch):
    started, go = threading.Event(), threading.Event()

    def fetch(url, port):
        started.set()
        go.wait(30)
        return [parse(links[0], url)], []

    monkeypatch.setattr(subs, "fetch", fetch)
    data = store.load_data(home)
    data["subs"] = [{"url": "http://a/", "name": "a", "updated": ""}]
    store.save(home / "data.json", data)
    a = app()
    async with a.run_test(size=(130, 32)) as pilot:
        a.query_one(TabbedContent).active = "subs-tab"
        await pilot.pause()
        await pilot.press("u")
        await until(pilot, started.is_set)
        await pilot.press("x")
        await pilot.pause()
        assert len(a.screen_stack) == 1 and a.data["subs"]
        await pilot.press("escape")
        await until(pilot, lambda: not a.busy, timeout=3)
    go.set()
    assert not a.servers


async def test_saved_servers_that_differ_only_in_name_load_once(app, home):
    def link(name):
        raw = {"add": "a.com", "port": 1, "id": "x", "ps": name}
        return "vmess://" + base64.b64encode(json.dumps(raw).encode()).decode()

    data = store.load_data(home) | {"links": [{"link": link(n), "sub": ""} for n in "ab"]}
    store.save(home / "data.json", data)
    a = app()
    async with a.run_test():
        assert [s.name for s in a.servers] == ["a"]


async def test_full_disk_does_not_close_the_app(app, home, links, monkeypatch):
    a, calls, real = app(), [], store.save

    def full(path, data):
        if path.name == "totals.json":
            calls.append(path)
            raise OSError("No space left on device")
        real(path, data)

    monkeypatch.setattr(store, "save", full)
    async with a.run_test(size=(130, 32)) as pilot:
        await add(pilot, links[0])
        await pilot.press("c")
        await until(pilot, lambda: calls and a.state and not a.busy)
        await pilot.press("d")
        await until(pilot, lambda: a.state is None and not a.busy)


async def test_failure_to_stop_the_old_xray_is_shown(app, links, monkeypatch):
    def start(*_):
        raise psutil.AccessDenied(1)

    monkeypatch.setattr(daemon, "start", start)
    a = app()
    async with a.run_test(size=(130, 32)) as pilot:
        await add(pilot, links[0])
        await pilot.press("c")
        await until(pilot, lambda: len(messages(a)) == 2 and not a.busy)


def test_block_page_is_retried_through_the_proxy(links, monkeypatch):
    class Opener:
        def __init__(self, body):
            self.body = body

        def open(self, *_, **__):
            return io.BytesIO(self.body)

    bodies = [b"<html>blocked</html>", b"\xef\xbb\xbf" + links[0].encode()]  # with a byte order mark
    monkeypatch.setattr(subs, "openers", lambda _: map(Opener, bodies))
    servers, errors = subs.fetch("http://a/", 1)
    assert [s.name for s in servers] == ["ss"] and not errors


def test_log_filter():
    lines = "x [Info] a\nx [Warning] b\nx [ERROR] c\nplain a"
    assert filter_log(lines, "warning", "") == ["x [Warning] b", "x [ERROR] c", "plain a"]
    assert filter_log(lines, "debug", "A") == ["x [Info] a", "x [Warning] b", "plain a"]


def test_only_web_subscriptions():
    with pytest.raises(ValueError, match="http"):
        subs.fetch("file:///etc/passwd")
