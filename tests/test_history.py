import sqlite3
import time
from contextlib import closing

from test_process import get_through
from textual.widgets import Input, Select, Static

from v2rayx import analytics, daemon, history, keeper, stats, store
from v2rayx.app import V2rayxApp
from v2rayx.links import parse

NOON = int(time.mktime((2027, 1, 5, 12, 0, 0, 0, 0, -1)))  # a Tuesday
RUN = {"run": "a", "mode": "balanced", "started": NOON, "servers": {"1": "One", "2": "Zwei"}}


def reading(up, down, **outbounds):
    counts = {tag.replace("_", "-"): {"up": u, "down": d} for tag, (u, d) in outbounds.items()}
    return {"up": up, "down": down, "outbounds": counts, "observatory": {}}


def show(home, seconds=0, mode="", search="", columns=10, now=NOON + 3600):
    return history.summary(home, seconds, mode, search, columns, now)


def test_traffic_is_divided_between_servers_and_never_counted_twice(tmp_path):
    first = reading(10, 101, proxy_1=(8, 300), proxy_2=(8, 100), direct=(0, 0), hop_9=(99, 999))
    for _ in range(2):  # the TUI and the keeper can save the same reading
        history.record(tmp_path, RUN, first, NOON + 10)
    second = reading(10, 201, proxy_1=(8, 300), proxy_2=(8, 100), direct=(0, 50), hop_9=(99, 999))
    history.record(tmp_path, RUN, second, NOON + 20)
    history.record(tmp_path, RUN, first, NOON + 21)  # late, from the other process
    data = show(tmp_path)
    assert (data["up"], data["down"]) == (10, 201)
    assert {name: (up, down) for _, name, up, down in data["servers"]} == {
        "One": (5, 75),
        "Zwei": (5, 26),
        "Direct": (0, 100),
    }
    assert (data["connections"], data["connected"]) == (1, 20)


def test_time_without_records_is_filled_evenly(tmp_path):
    history.record(tmp_path, RUN, reading(0, 0), NOON)
    history.record(tmp_path, RUN, reading(0, 3600, proxy_1=(0, 1)), NOON + 3600)
    data = show(tmp_path, columns=13, now=NOON + 3599)
    assert data["step"] == 300 and [total for _, total in data["steps"]] == [300] * 12
    assert data["hours"][2][12] == 3600 and data["days"] == {"2027-01-05": 3600}
    assert data["peak"] == 1


def test_filters(tmp_path):
    history.record(tmp_path, RUN, reading(0, 10, proxy_1=(0, 1)), NOON + 10)
    other = RUN | {
        "run": "b",
        "mode": "manual",
        "started": NOON - 2 * history.DAY,
        "servers": {"3": "СЕРВЕР"},
    }
    history.record(tmp_path, other, reading(0, 5, proxy_3=(0, 1)), NOON - 2 * history.DAY + 10)
    assert show(tmp_path)["modes"] == {"balanced": 10, "manual": 5}
    assert show(tmp_path, seconds=history.DAY)["down"] == 10
    assert show(tmp_path, mode="manual")["down"] == show(tmp_path, search="сервер")["down"] == 5
    assert show(tmp_path, search="' OR 1=1 --")["servers"] == []


def test_traffic_from_before_an_update_is_not_dated(tmp_path):
    old = {key: value for key, value in RUN.items() if key != "started"}
    history.record(tmp_path, old, reading(7, 7), NOON)
    history.record(tmp_path, old, reading(7, 9), NOON + 10)
    assert show(tmp_path)["servers"] == [(history.OTHER, history.OTHER, 0, 2)]


def test_checks_are_counted_once_and_worst_servers_come_first(tmp_path):
    def seen(at, **more):
        return {"proxy-1": {"alive": True, "delay": 100 * at, "last_try_time": at}, **more}

    dead = {"proxy-2": {"delay": 99999999, "last_try_time": 1}}
    for at, observatory in ((1, seen(1)), (2, seen(1)), (3, seen(3, **dead))):
        history.record(tmp_path, RUN, reading(0, 0) | {"observatory": observatory}, NOON + at)
    history.record_check(tmp_path, {"mode": "always", "servers": {"1": "One"}}, None, NOON + 4)
    data = show(tmp_path, columns=13)
    assert data["health"] == [("Zwei", 1, 1, None, 0), ("One", 3, 1, 200, 300)]
    assert data["failed"][0] == (NOON, 50) and data["failed"][1] == (NOON + 300, None)
    assert data["delays"][0] == (NOON, 200)


def test_uptime_and_bandwidth(tmp_path):
    for i, down in enumerate([300, 600, 900], 1):
        history.record(tmp_path, RUN, reading(0, down, proxy_1=(0, down)), NOON + 300 * i - 1)
    later = RUN | {"run": "b", "started": NOON + 2700}
    history.record(tmp_path, later, reading(0, 0), NOON + 3600)
    data = show(tmp_path, columns=13)
    assert data["connections"] == 2 and round(data["uptime"], 2) == 0.5
    assert [round(part) for _, part in data["online"]] == [100] * 3 + [0] * 6 + [100] * 3 + [0]
    assert show(tmp_path, seconds=7200, columns=24)["online"][0][1] is None, (
        "not offline: nothing was recorded"
    )
    assert round(show(tmp_path, seconds=1800, columns=24)["uptime"], 2) == 0.5
    average, percentile, peak = data["down_rates"]
    assert round(average, 2) == 0.5 and round(percentile) == round(peak) == 1


def test_percentile_ignores_the_busiest_twentieth():
    assert history._rates([300 * 50] * 5 + [300 * 2] * 95, 100 * 300)[1:] == (2, 50)
    assert history._rates([300 * 50] * 5, 100 * 300)[1:] == (0, 50), "idle time counts"


LOG = """\
2027/01/05 12:11:25.418258 from 127.0.0.1:52188 accepted //a.example:443 [in-0.0.0.0 -> proxy-1]
2027/01/05 12:11:25.748974 from tcp:192.168.1.7:52190 accepted tcp:a.example:443 [in-0.0.0.0 -> proxy-2]
2027/01/05 12:11:26.042855 from 192.168.1.7:52202 accepted http://me:pw@b.example/secret?x=1 [in-0.0.0.0 -> direct]
2027/01/05 12:11:27.042855 from udp:192.168.1.7:5 accepted udp:[2001:db8::1]:53 [in-0.0.0.0 >> block]
2027/01/05 12:11:28.406934 from 127.0.0.1:49952 accepted //ifconfig.rest:443 [in-0.0.0.0 -> proxy-1]
2027/01/05 12:11:29.406934 from 127.0.0.1:49952 rejected proxy/http: something
"""


def test_connections_are_stored_once_without_whole_urls(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "LOG_CHUNK", 250)  # so lines are cut between chunks
    path = tmp_path / "access.log"
    path.write_text(LOG + LOG[:60])  # xray is still writing the last line
    for _ in range(9):
        history.record_connections(tmp_path, RUN)
    data = show(tmp_path)
    assert data["devices"] == [("192.168.1.7", [1, 1, 1]), ("127.0.0.1", [1, 0, 0])]
    assert data["sites"] == [("a.example", [2, 0, 0]), ("2001:db8::1", [0, 0, 1]), ("b.example", [0, 1, 0])]
    assert (data["device_count"], data["site_count"], data["connections_since"]) == (2, 3, NOON)
    assert b"secret" not in (tmp_path / "history.sqlite3").read_bytes()

    path.write_text(LOG + LOG[:97])
    history.record_connections(tmp_path, RUN, chunks=10)
    assert show(tmp_path)["sites"][0] == ("a.example", [3, 0, 0])
    path.write_text(LOG)  # a new connection starts a new log
    history.record_connections(tmp_path, RUN | {"run": "b", "mode": "manual"}, chunks=10)
    assert show(tmp_path)["sites"][0] == ("a.example", [5, 0, 0])
    assert show(tmp_path, mode="manual")["sites"][0] == ("a.example", [2, 0, 0])
    assert show(tmp_path, search="zwei")["devices"] == [("192.168.1.7", [2, 0, 0])]
    assert show(tmp_path, seconds=600)["site_count"] == 3, "the hour is counted as a whole"
    assert show(tmp_path, seconds=600, now=NOON + 7200)["site_count"] == 0


def test_connections_before_a_crash_are_kept(tmp_path):
    store.save(tmp_path / "state.json", RUN | {"exe": "xray", "metrics_port": 1})
    (tmp_path / "access.log").write_text(LOG)
    daemon.stop(tmp_path)  # what the next connection does first
    assert show(tmp_path)["device_count"] == 2


def test_damaged_history_is_harmless(tmp_path, caplog):
    (tmp_path / "history.sqlite3").write_text("not a database, and long enough to be noticed" * 20)
    history.record(tmp_path, RUN, reading(1, 1), NOON)
    assert "Could not save the traffic history" in caplog.text


def test_charts_fit_and_handle_tiny_values():
    parts = [("🇩🇪 a very long server name that goes on", 1, "red"), ("b", 10**13, "blue")]
    servers = [("1", "🇩🇪 a very long server name that goes on", 0, 1), ("2", "b", 10**12, 10**13)]
    steps = [(NOON + i * 300, i) for i in range(10)]
    for chart in (
        analytics.donut(parts, 72),
        analytics.server_bars(servers, 72),
        analytics.timeline(steps, 300),
        analytics.timeline([(ts, None) for ts, _ in steps], 300),
        analytics.bandwidth((1, 2, 10**13), (0, 0, 0), 72),
        analytics.health([(parts[0][0], 10**6, 1, 99_999, 99_999), ("b", 1, 1, None, 0)], 72),
        analytics.routes([(parts[0][0], [10**6, 0, 1])], 72),
        analytics.calendar({}, 29),
    ):
        assert max(line.cell_len for line in chart.split()) <= 72


async def test_tab_shows_real_traffic(home, xray, settings, links):
    server = parse(links[0])
    saved = {"settings": settings | {"xray_path": str(xray)}, "links": [{"link": server.link, "sub": ""}]}
    store.save(home / "data.json", saved)
    keeper.connect(home, xray, [server], settings, "manual")
    assert get_through(settings["port"]) == 204
    state = daemon.running(home)
    down = stats.record(home, state)[0]["down"]
    with closing(sqlite3.connect(home / "history.sqlite3")) as db:
        rows = db.execute("SELECT name, mode, sum(down) FROM traffic GROUP BY 1, 2").fetchall()
    assert rows == [("ss", "manual", down)] and down > 0

    app = V2rayxApp(home)
    async with app.run_test(size=(80, 24)) as pilot:

        def content(selector):
            return str(app.query_one(selector, Static).content)

        async def until(condition):
            deadline = time.monotonic() + 10
            while not condition():
                assert time.monotonic() < deadline, content("#by-server")
                await pilot.pause(0.05)

        app.query_one("#tabs").active = "analytics-tab"
        await until(lambda: "● ss" in content("#by-server"))
        assert "Manual" in content("#by-mode") and "100.0%" in content("#by-mode")
        assert "127.0.0.1" in content("#devices") and "www.gstatic.com" in content("#sites")
        assert "No checks" in content("#health") and "%" in content("#online") and "–" in content("#online")
        assert app.query_one("#analytics").max_scroll_x == 0
        app.query_one("#server-search", Input).value = "nothing like it"
        await until(lambda: "No traffic" in content("#by-server"))
        app.query_one("#server-search", Input).value = ""
        await until(lambda: "● ss" in content("#by-server"))
        app.query_one("#mode", Select).value = "balanced"
        await until(lambda: "No traffic" in content("#by-server"))
