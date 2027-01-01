"""The Analytics tab: charts of the traffic history, drawn with text."""

import math
import sqlite3
import time
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path

from rich.cells import set_cell_size
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.widgets import Input, Select, Static, TabbedContent
from textual.worker import get_current_worker

from . import access, config, history
from .stats import size

PERIODS = {"Last hour": 3600, "Last 6 hours": 6 * 3600, "Last 24 hours": history.DAY}
PERIODS |= {"Last 7 days": 7 * history.DAY, "Last 30 days": 30 * history.DAY, "All time": 0}
RELOAD_EVERY = 10  # seconds
# Checked for contrast and colour blindness on dark backgrounds, in this order.
PALETTE = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef"]
DOWN, UP, REST = PALETTE[0], PALETTE[1], "#8a8a8a"
FAILED = "#dc3c3d"
ROUTE_COLORS = PALETTE[2:5]
MODE_COLORS = dict(zip(config.MODES, PALETTE, strict=False))
HEAT = ["#3a3f46", "#0e5a32", "#138a44", "#26b04f", "#5fe07a"]
WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
COLUMN = 7  # width of a bar in the timeline, for labels such as "1.2 GB"
TICKS = " ▁▂▃▄▅▆▇█"
EMPTY = Text("No traffic recorded for this selection", "dim")
NO_CHECKS = Text("No checks recorded. Fastest, Balanced and Auto-always-connect check their servers.", "dim")
NO_LOG = Text("No connections in the log for this selection", "dim")
NOT_PER_SERVER = Text("Clear the server name to see this", "dim")
CARDS = {
    "by-server": "Traffic by server",
    "by-mode": "Traffic by mode",
    "timeline": "Traffic over time",
    "online": "Time connected",
    "delays": "Average delay of server checks",
    "failed": "Failed server checks",
    "servers-chart": "Top servers",
    "bandwidth": "Bandwidth while connected, in 5-minute averages",
    "health": "Server health, worst first",
    "devices": "Connections by device",
    "sites": "Top destinations",
    "calendar": "Traffic per day",
    "hours": "Traffic by weekday and hour",
}


def duration(seconds: float) -> str:
    for unit, length in (("d", history.DAY), ("h", 3600)):
        if seconds >= length:
            return f"{round(seconds / length, 1):g} {unit}"
    return f"{seconds / 60:.0f} min"


def milliseconds(value: float) -> str:
    return f"{value:.0f} ms" if value < 999.5 else f"{value / 1000:.1f} s"


def percent(value: float) -> str:
    return "<1%" if 0 < value < 1 else ">99%" if 99 < value < 100 else f"{value:.0f}%"


def donut(parts: list[tuple[str, int, str]], width: int, radius: int = 6) -> Text:
    """parts: (label, value, color). Two characters are about as wide as a line is high."""
    total = sum(value for _, value, _ in parts)
    bounds, passed = [], 0
    for _, value, color in parts:
        passed += value / total
        bounds.append((passed, color))
    label_width = max(8, width - 4 * radius - 2 - 21)
    first = radius - len(parts) // 2
    out = Text(no_wrap=True)
    for y in range(-radius, radius + 1):
        for x in range(-radius, radius + 1):
            inside = radius * 0.5 <= math.hypot(x, y) <= radius + 0.3
            angle = math.atan2(x, -y) / (2 * math.pi) % 1
            out.append("██" if inside else "  ", next((c for b, c in bounds if angle <= b), bounds[-1][1]))
        if 0 <= (i := y + radius - first) < len(parts):
            label, value, color = parts[i]
            out.append("  ● ", color).append(set_cell_size(label, label_width))
            out.append(f"{size(value):>9} {value / total:6.1%}")
        out.append("\n")
    return out


def bars(
    rows: list[tuple[str, list[float], str]],
    width: int,
    colors: list[str],
    legend: tuple = (),
    largest: float = 0,
) -> Text:
    """rows: (label, values stacked in one bar, text after it)."""
    largest = largest or max(sum(values) for _, values, _ in rows) or 1
    label_width = min(26, width // 3)
    room = max(5, width - label_width - 2 - max(len(text) for *_, text in rows))
    out = Text(no_wrap=True)
    for label, values, text in rows:
        out.append(set_cell_size(label, label_width) + " ")
        passed = drawn = 0
        for value, color in zip(values, colors, strict=False):
            passed += value
            end = round(passed / largest * room)
            out.append("█" * (end - drawn), color)
            drawn = end
        out.append(" " * (room - drawn) + f" {text}\n")
    for name, color in zip(legend, colors, strict=False):
        out.append("█", color).append(f" {name}   ")
    return out


def server_bars(servers: list[tuple], width: int) -> Text:
    rows = [(name, [down, up], f"↓ {size(down):>8}  ↑ {size(up):>8}") for _, name, up, down in servers]
    return bars(rows, width, [DOWN, UP], ("download", "upload"))


def bandwidth(down: tuple, up: tuple, width: int) -> Text:
    out = Text(no_wrap=True)
    for way, rates, color in (("↓", down, DOWN), ("↑", up, UP)):
        named = zip(("average", "95th percentile", "peak"), rates, strict=True)
        rows = [(f"{way} {name}", [rate], f"{size(rate) + '/s':>10}") for name, rate in named]
        out.append_text(bars(rows, width, [color], largest=max(down[2], up[2])))
    return out


def health(servers: list[tuple], width: int) -> Text:
    rows = []
    for name, checks, failed, delay, slowest in servers:
        ok = 100 * (checks - failed) / checks
        times = (
            "never answered" if delay is None else f"{milliseconds(delay):>6}, max {milliseconds(slowest):>6}"
        )
        rows.append((name, [ok], f"{percent(ok):>4} ok {times:>18}"))
    return bars(rows, width, [PALETTE[2]], largest=100)


def routes(rows: list[tuple[str, list[int]]], width: int) -> Text:
    shown = [(name, counts, f"{sum(counts):>6,}") for name, counts in rows]
    return bars(shown, width, ROUTE_COLORS, ("through a server", "direct", "blocked"))


def timeline(
    steps: list[tuple[int, float | None]],
    step: int,
    height: int = 8,
    unit: Callable[[float], str] = size,
    color: str = DOWN,
    largest: float = 0,
) -> Text:
    """One bar for each step. None means there is no data, which is not the same as zero."""
    largest = largest or max(total or 0 for _, total in steps) or 1
    out = Text(no_wrap=True)
    for level in range(height):
        for _, total in steps:
            eighths = math.ceil((total or 0) / largest * height * 8) - (height - 1 - level) * 8
            out.append(TICKS[max(0, min(8, eighths))] * (COLUMN - 1) + " ", color)
        out.append("\n")
    for _, total in steps:
        text = "–" if total is None else unit(total)
        out.append(f"{text if len(text) < COLUMN else text.replace(' ', ''):<{COLUMN}}")
    out.append("\n")
    hourly = step < history.DAY
    for i, (ts, _) in enumerate(steps):
        at = time.localtime(ts)
        new_day = not hourly or (i and at.tm_mday != time.localtime(steps[i - 1][0]).tm_mday)
        label = time.strftime("%b %d" if new_day else "%H:%M", at)
        out.append(f"{label:<{COLUMN}}", "dim")
    return out


def heatmap(rows: list[list[int | None]], header: str) -> Text:
    """rows: one for each weekday from Sunday. None leaves a gap."""
    largest = max(value or 0 for row in rows for value in row)
    out = Text(no_wrap=True).append(f"     {header}\n", "dim")
    for day, row in zip(WEEKDAYS, rows, strict=True):
        out.append(f"{day:<5}", "dim")
        for value in row:
            color = HEAT[math.ceil(value / largest * 4)] if value else HEAT[0]
            out.append("  " if value is None else "■ ", color)
        out.append(f"{size(sum(value or 0 for value in row)):>9}\n")
    out.append("     less ", "dim")
    for color in HEAT:
        out.append("■ ", color)
    return out.append(f"more (up to {size(largest)})", "dim")


def calendar(days: dict[str, int], weeks: int) -> Text:
    """Like GitHub's contributions: one column for each week, and the newest on the right."""
    today = date.today()
    start = today - timedelta((today.weekday() + 1) % 7 + 7 * (weeks - 1))  # a Sunday
    rows: list[list[int | None]] = []
    for weekday in range(7):
        row = [start + timedelta(7 * week + weekday) for week in range(weeks)]
        rows.append([None if day > today else days.get(day.isoformat(), 0) for day in row])
    months = ""
    for week in range(weeks):
        sunday = start + timedelta(7 * week)
        if sunday.day <= 7 and len(months) <= 2 * week:
            months = months.ljust(2 * week) + sunday.strftime("%b ")
    return heatmap(rows, months)


class Analytics(Vertical):
    DEFAULT_CSS = """
    #analytics-tools { height: 3; }
    #analytics-tools Select { width: 24; }
    #analytics-tools Input { width: 1fr; }
    #analytics-note { padding: 0 2; color: $text-muted; }
    #analytics Grid { height: auto; grid-rows: auto; grid-size: 1; }
    #analytics.wide .pair { grid-size: 2; }
    #analytics #numbers { grid-size: 4; }
    .number, .card { height: auto; border: round $primary; padding: 0 1; }
    .number { height: 5; text-align: center; text-wrap: nowrap; }
    """

    def __init__(self, home: Path) -> None:
        super().__init__()
        self.home = home

    def compose(self) -> ComposeResult:
        with Horizontal(id="analytics-tools"):
            yield Select(list(PERIODS.items()), value=30 * history.DAY, allow_blank=False, id="period")
            modes = [("All modes", ""), *((name, mode) for mode, name in config.MODES.items())]
            yield Select(modes, value="", allow_blank=False, id="mode")
            yield Input(placeholder="Server name", id="server-search")
        with VerticalScroll(id="analytics"):
            with Grid(id="numbers"):
                for i in range(8):
                    yield Static(id=f"number-{i}", classes="number")
            cards = []
            for name, title in CARDS.items():
                cards.append(Static(id=name, classes="card"))
                cards[-1].border_title = title
            yield Grid(*cards[:2], classes="pair")
            yield from cards[2:7]  # the timelines share one time axis, so they can be compared
            yield Grid(*cards[7:9], classes="pair")
            yield Grid(*cards[9:11], classes="pair")
            yield Grid(*cards[11:], classes="pair")
            yield Static(
                "Traffic used while v2rayx was closed is spread evenly over that time.", id="analytics-note"
            )

    def on_mount(self) -> None:
        self.set_interval(RELOAD_EVERY, self.reload)

    def on_resize(self) -> None:
        self.reload()

    @on(Select.Changed)
    @on(Input.Changed)
    def reload(self) -> None:
        # While closing, the widgets may already be removed.
        if not self.app.is_running or not self.size.width:
            return
        if self.screen.query_one("#tabs", TabbedContent).active != "analytics-tab":
            return
        view = self.query_one("#analytics")
        wide = self.size.width >= 130
        view.set_class(wide, "wide")
        full = self.size.width - 2 - 4  # the scrollbar, then borders and padding
        half = (self.size.width - 2) // 2 - 4 if wide else full
        period, mode = self.query_one("#period", Select).value, self.query_one("#mode", Select).value
        self.load(period, mode, self.query_one("#server-search", Input).value.strip(), full, half)

    @work(thread=True, exclusive=True)
    def load(self, period: int, mode: str, search: str, full: int, half: int) -> None:
        try:
            data = history.summary(self.home, period, mode, search, full // COLUMN)
            shown = {server for server, *_ in data["servers"]} if search else None
            if mode and mode != data["last_mode"]:  # the log is only about the latest connection
                shown = set()
            data["log"] = access.connections(self.home, period, shown)
        except (sqlite3.Error, OSError) as e:
            data = f"Could not read the traffic history: {e}"
        if not get_current_worker().is_cancelled:  # a newer selection is loading
            weeks = min(53, (half - 14) // 2, period // (7 * history.DAY) + 2 if period else 53)
            self.app.call_from_thread(self.show, data, bool(search), full, half, weeks)

    def show(self, data: dict | str, searching: bool, full: int, half: int, weeks: int) -> None:
        if isinstance(data, str):
            for name in CARDS:
                self.query_one(f"#{name}", Static).update(Text(data))
            return
        self.show_numbers(data, searching)
        servers = data["servers"]
        step, log = data["step"], data["log"]
        charts = dict.fromkeys(CARDS, EMPTY)
        charts |= {
            "online": NOT_PER_SERVER
            if searching
            else timeline(data["online"], step, 4, percent, PALETTE[2], 100),
            "delays": NO_CHECKS,
            "failed": NO_CHECKS,
            "health": NO_CHECKS,
            "devices": routes(log["devices"], half) if log["devices"] else NO_LOG,
            "sites": routes(log["sites"], half) if log["sites"] else NO_LOG,
        }
        if not data["connections"]:
            charts["online"] = EMPTY
        if data["health"]:
            charts["delays"] = timeline(data["delays"], step, 4, milliseconds, PALETTE[6])
            charts["failed"] = timeline(data["failed"], step, 4, percent, FAILED, 100)
            charts["health"] = health(data["health"][:10], half)
        if data["up"] + data["down"]:
            top = [(name, up + down, PALETTE[i]) for i, (_, name, up, down) in enumerate(servers[:7])]
            if rest := sum(up + down for _, _, up, down in servers[7:]):
                top.append((f"{len(servers) - 7} more", rest, REST))
            modes = sorted(data["modes"].items(), key=lambda item: -item[1])
            hours = "".join(f"{hour:02}    " for hour in range(0, 24, 3))
            charts |= {
                "by-server": donut(top, half),
                "by-mode": donut([(config.MODES[m], total, MODE_COLORS[m]) for m, total in modes], half),
                "timeline": timeline(data["steps"], step),
                "servers-chart": server_bars(servers[:10], full),
                "bandwidth": bandwidth(data["down_rates"], data["up_rates"], half),
                "calendar": calendar(data["days"], weeks),
                "hours": heatmap(data["hours"], hours),
            }
        for name, chart in charts.items():
            self.query_one(f"#{name}", Static).update(chart)
        self.query_one("#timeline").border_title = f"Traffic over time, per {duration(step)}"
        online = (
            ""
            if searching or not data["connections"]
            else f": {percent(100 * data['uptime'])} of this period"
        )
        self.query_one("#online").border_title = CARDS["online"] + online
        since = f", since {log['first'][5:16]}" if log["first"] else ""
        for name, count in (("devices", log["device_count"]), ("sites", log["site_count"])):
            self.query_one(f"#{name}").border_title = (
                f"{CARDS[name]} ({count} in total{since})" if count else CARDS[name]
            )

    def show_numbers(self, data: dict, searching: bool) -> None:
        up, down, days = data["up"], data["down"], data["days"]
        total = up + down
        direct = sum(u + d for server, _, u, d in data["servers"] if server == history.DIRECT)

        def part(value: int) -> str:
            return f"{value / total:.1%}" if total else ""

        busiest = max(days, key=days.get, default=None)
        known = not searching  # a connection can have many servers, so its time has no single one
        numbers = [
            (size(total), "Total", f"on {len(days)} day{'' if len(days) == 1 else 's'}"),
            (size(down), "Download", part(down)),
            (size(up), "Upload", part(up)),
            (size(direct), "Direct", part(direct) and f"{part(direct)}, no server"),
            (
                duration(data["connected"]) if known else "–",
                "Connected",
                f"{data['connections']} times" if known else "",
            ),
            (size(total / len(days)) if days else "–", "Average day", "when used"),
            (size(days[busiest]) if busiest else "–", "Busiest day", busiest or ""),
            (f"{size(data['peak'])}/s", "Peak speed", "over 5 minutes"),
        ]
        for i, (value, label, note) in enumerate(numbers):
            text = Text.assemble((value, "bold"), f"\n{label}\n", (note, "dim"))
            self.query_one(f"#number-{i}", Static).update(text)
