"""The Textual UI. It only starts, stops and watches the background xray (see daemon.py)."""

import logging
import re
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, wait
from pathlib import Path
from urllib.parse import urlsplit

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Input,
    Label,
    Log,
    Select,
    Static,
    Switch,
    TabbedContent,
    TabPane,
    TextArea,
)

from . import config, core, daemon, keeper, links, probe, purity, stats, store, subs
from .links import Server

log = logging.getLogger("v2rayx")

SAVE_EVERY = 10  # seconds between writes of the traffic totals
LOG_FILES = {
    "xray": "error.log",
    "Connections": "access.log",
    "xray startup": "stdout.log",
    "v2rayx": "v2rayx.log",
    "Always-connect": "keeper.log",
}
LEVELS = ["debug", "info", "warning", "error"]


def size(count: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if count < 1000:
            return f"{count:.0f} {unit}" if unit == "B" else f"{count:.1f} {unit}"
        count /= 1000
    return f"{count:.1f} TB"


def local_address(state: dict) -> str:
    hosts = state.get("listen", config.LOCAL).split(", ")  # missing if an older version started xray
    return ", ".join(f"[{h}]:{state['port']}" if ":" in h else f"{h}:{state['port']}" for h in hosts)


def filter_log(text: str, level: str, search: str) -> list[str]:
    """Keep lines at or above the level that contain the search text. Lines without a level always pass."""
    allowed, search = LEVELS[LEVELS.index(level) :], search.lower()
    lines = []
    for line in text.splitlines():
        found = re.search(r"\[(debug|info|warning|error)\]", line, re.IGNORECASE)
        if (not found or found[1].lower() in allowed) and search in line.lower():
            lines.append("".join(c for c in line if c.isprintable()))
    return lines


def read_tail(path: Path, limit: int = 256_000) -> str:
    try:
        with path.open("rb") as f:
            start = max(0, f.seek(0, 2) - limit)
            f.seek(start)
            text = f.read().decode("utf-8", "replace")
    except FileNotFoundError:
        return ""
    return text.partition("\n")[2] if start else text  # drop the first, cut-off line


class AddScreen(ModalScreen[str | None]):
    BINDINGS = [("escape", "dismiss(None)", "Cancel")]

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label("Paste a subscription URL or share links, one per line")
            yield TextArea(id="links")
            with Horizontal(classes="buttons"):
                yield Button("Add", variant="primary", id="ok")
                yield Button("Cancel", id="cancel")

    @on(Button.Pressed)
    def close(self, event: Button.Pressed) -> None:
        self.dismiss(self.query_one(TextArea).text if event.button.id == "ok" else None)


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "dismiss(False)", "Cancel")]

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.question, markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Delete", variant="error", id="ok")
                yield Button("Cancel", id="cancel")

    @on(Button.Pressed)
    def close(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "ok")


class V2rayxApp(App):
    TITLE = "v2rayx"
    ENABLE_COMMAND_PALETTE = False  # leaves room for our own keys in the footer
    CSS = """
    #status { height: auto; padding: 0 2; border-left: thick $error; background: $panel; }
    #status.on { border-left: thick $success; }
    #status Static { height: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    #state { text-style: bold; }
    #chain { display: none; }
    #status Horizontal { height: 1; }
    #speed { width: 1fr; }
    #status Button { margin-left: 1; }
    #tabs { height: 1fr; }
    #tools { height: 3; padding: 0 1; }
    #tools Horizontal { height: 1; }
    #tools Button { margin-right: 1; min-width: 0; }
    DataTable { height: 1fr; }
    #empty { padding: 1 2; color: $text-muted; }
    .field { height: 3; }
    .field Label { width: 36; padding: 1 2; }
    .field .note { width: 1fr; color: $text-muted; }
    .field Input, .field Select { width: 1fr; max-width: 50; }
    #rules { height: 8; margin: 0 2; }
    .hint { width: 100%; padding: 0 2; color: $text-muted; }
    #settings { height: 1fr; }
    #settings-tab .buttons { padding: 0 2; }
    #log-tools { height: 3; }
    #log-tools Select { width: 24; }
    #log-tools Input { width: 1fr; }
    ModalScreen { align: center middle; }
    .dialog { width: 80; max-width: 95%; height: auto; padding: 1 2; border: round $primary; background: $surface; }
    .dialog TextArea { height: 10; margin: 1 0; }
    .buttons { height: 3; margin-top: 1; }
    .buttons Button { margin-right: 2; }
    """
    BINDINGS = [
        Binding("c", "connect('manual')", "Connect"),
        Binding("f", "connect('fastest')", "Fastest"),
        Binding("b", "connect('balanced')", "Balanced"),
        Binding("d", "disconnect", "Disconnect"),
        Binding("a", "add", "Add"),
        Binding("u", "update_subs", "Update"),
        Binding("x", "delete", "Delete"),
        # These have buttons on screen, which leaves room for the rest in an 80-column footer.
        Binding("A", "connect('always')", show=False),
        Binding("t", "test_delay", show=False),
        Binding("s", "test_speed", show=False),
        Binding("S", "test_all_speeds", show=False),
        Binding("h", "chain", show=False),
        Binding("H", "clear_chain", show=False),
        Binding("p", "check_purity", show=False),
        Binding("P", "check_all_purity", show=False),
        Binding("escape", "stop_tests", show=False),
        Binding("z", "background", show=False),
        Binding("q", "quit", show=False),
    ]

    def __init__(self, home: Path = store.HOME) -> None:
        super().__init__()
        self.home = home
        self.data = store.load_data(home)
        self.settings = self.data["settings"]
        self.servers = store.servers(self.data)
        self.delays: dict[str, int | None] = {}
        self.speeds: dict[str, float | None] = {}
        self.purity: dict[str, dict | None] = {}
        self.busy = ""
        self.closing = threading.Event()
        self.quitting = False
        self.state: dict | None = None  # the running connection, if any
        self.sample: tuple[str, float, int, int] | None = None  # run, time, up, down
        self.saved_at = 0.0
        self.log_shown: object = None

    # Layout

    def compose(self) -> ComposeResult:
        with Vertical(id="status"):
            yield Static("Checking…", id="state", markup=False)
            yield Static("", id="chain", markup=False)
            with Horizontal():
                yield Static("", id="speed", markup=False)
                yield Button(
                    "Background (z)",
                    action="app.background",
                    compact=True,
                    tooltip="Close v2rayx and stay connected",
                )
                yield Button("Disconnect & quit (q)", action="app.quit", compact=True, variant="error")
            yield Static("", id="total", markup=False)
            yield Static("", id="busy", markup=False)
        with TabbedContent(id="tabs"):
            with TabPane("Servers", id="servers-tab"):
                yield Static("No servers yet. Press a to add a subscription or share link.", id="empty")
                with Vertical(id="tools"):
                    with Horizontal():
                        yield Button("Test all delays (t)", action="app.test_delay", compact=True)
                        yield Button("Test all speeds (S)", action="app.test_all_speeds", compact=True)
                        yield Button("Check all IPs (P)", action="app.check_all_purity", compact=True)
                        yield Button(
                            "Chain (h)",
                            action="app.chain",
                            compact=True,
                            tooltip="Pass through this server before the one you connect to. H clears the chain",
                        )
                    with Horizontal():
                        yield Button("Test speed (s)", action="app.test_speed", compact=True)
                        yield Button("Check IP purity (p)", action="app.check_purity", compact=True)
                        yield Button(
                            "Stop (Esc)", action="app.stop_tests", compact=True, id="stop", disabled=True
                        )
                        yield Button(
                            "Always-connect (A)",
                            action="app.connect('always')",
                            compact=True,
                            tooltip="Check the connection all the time, and switch when a server is down",
                        )
                yield DataTable(id="servers", cursor_type="row", zebra_stripes=True)
            with TabPane("Subscriptions", id="subs-tab"):
                yield DataTable(id="subs", cursor_type="row", zebra_stripes=True)
            with TabPane("Settings", id="settings-tab"):
                with VerticalScroll(id="settings"):
                    yield from self.compose_settings()
                with Horizontal(classes="buttons"):
                    yield Button("Save", variant="primary", id="save")
                    yield Button("Update xray and geo files", id="update-xray")
            with TabPane("Logs", id="logs-tab"):
                with Horizontal(id="log-tools"):
                    yield Select([(n, f) for n, f in LOG_FILES.items()], allow_blank=False, id="log-file")
                    yield Select(
                        [(x.title(), x) for x in LEVELS], value="info", allow_blank=False, id="log-min"
                    )
                    yield Input(placeholder="Search", id="log-search")
                yield Log(id="log", max_lines=5000)
        yield Footer()

    def compose_settings(self) -> ComposeResult:
        def field(label: str, widget, note: str = ""):
            notes = [Label(note, classes="note")] if note else []
            return Horizontal(Label(label), widget, *notes, classes="field")

        s = self.settings
        countries = [("None", "")] + [(name, code) for code, (name, _, _) in config.COUNTRIES.items()]
        levels = [(x.title(), x) for x in LEVELS]
        yield field("Connect to fastest on start", Switch(s["auto_connect"], id="auto_connect"))
        yield field("Local port (SOCKS5 + HTTP)", Input(str(s["port"]), type="integer", id="port"))
        yield field(
            "Listen addresses (use commas)",
            Input(s["listen"], id="listen"),
            "0.0.0.0: network, no password",
        )
        yield field("Bypass local network", Switch(s["bypass_lan"], id="bypass_lan"))
        yield field("Block ads", Switch(s["block_ads"], id="block_ads"))
        yield field(
            "Connect directly to sites in",
            Select(countries, value=s["direct_country"], allow_blank=False, id="direct_country"),
        )
        yield field("xray log level", Select(levels, value=s["log_level"], allow_blank=False, id="log_level"))
        yield field("Custom xray path", Input(s["xray_path"], placeholder="Automatic", id="xray_path"))
        yield field(
            "Test speeds in parallel",
            Switch(s["parallel_speed"], id="parallel_speed"),
            "Readings may be inaccurate",
        )
        yield field("Check IP purity in parallel", Switch(s["parallel_purity"], id="parallel_purity"))
        yield field(
            "proxycheck.io key (IP purity)",
            Input(s["purity_key"], placeholder="Optional, free", password=True, id="purity_key"),
        )
        yield Label(
            "Routing rules, checked first. One per line, for example: direct geosite:google", classes="hint"
        )
        yield Label("Use proxy, direct or block, then a domain, IP range, geosite: or geoip:", classes="hint")
        yield TextArea(s["rules"], id="rules")

    def on_mount(self) -> None:
        self.query_one("#servers", DataTable).add_columns(
            "",
            "Name",
            "Protocol",
            "Transport",
            "Address",
            ("Delay", "delay"),
            ("Speed", "speed"),
            ("Purity", "purity"),
            "Source",
        )
        self.query_one("#subs", DataTable).add_columns("Subscription", "Servers", "Updated")
        self.show_servers()
        self.show_subs()
        self.query_one("#servers").focus()
        self.watch_xray()
        self.set_interval(1, self.refresh_log)
        connected = daemon.running(self.home) or keeper.wanted(self.home)
        if self.settings["auto_connect"] and self.servers and not connected:
            self.action_connect("fastest")

    def on_unmount(self) -> None:
        self.closing.set()
        probe.cancel()

    # Helpers

    def call_from_thread(self, callback, *args, **kwargs):
        """Skip updates once the app is closing, because its widgets are already being removed."""
        return super().call_from_thread(lambda: callback(*args, **kwargs) if self.is_running else None)

    def say(self, text: str, error: bool = False) -> None:
        """Log and show a message. Safe to call from any thread."""
        log.log(logging.ERROR if error else logging.INFO, text)
        self.notify(text, severity="error" if error else "information", markup=False)

    def set_busy(self, text: str) -> None:
        self.busy = text
        if self.is_running:
            self.query_one("#busy", Static).update(text)
            self.query_one("#stop").disabled = not text

    def begin(self, text: str) -> bool:
        """Only one operation runs at a time."""
        if self.busy:
            self.notify(f"Still working: {self.busy}", severity="warning", markup=False)
            return False
        probe.reset()
        self.set_busy(text)
        return True

    def progress(self, text: str) -> None:
        self.call_from_thread(self.set_busy, text)

    def download(self, job: Callable):
        """Run job(report) in a daemon thread, so Esc and quitting never wait for the network."""
        future, stopped, latest = Future(), threading.Event(), [""]

        def report(text: str) -> None:
            if stopped.is_set():
                raise probe.Stopped
            latest[0] = text

        def run() -> None:
            try:
                future.set_result(job(report))
            except BaseException as e:  # noqa: BLE001
                future.set_exception(e)

        threading.Thread(target=run, daemon=True).start()
        while not wait([future], 0.1).done:
            if probe.cancelled():
                stopped.set()
                raise probe.Stopped
            if latest[0]:
                self.progress(latest[0])
        return future.result()

    def save(self) -> None:
        self.data["links"] = [{"link": s.link, "sub": s.sub} for s in self.servers]
        store.save(self.home / "data.json", self.data)

    def selected(self) -> Server | None:
        table = self.query_one("#servers", DataTable)
        if not table.row_count:
            return None
        key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        return next(s for s in self.servers if s.id == key)

    # Tables

    def show_servers(self) -> None:
        table = self.query_one("#servers", DataTable)
        current = self.selected_key(table)
        # Fastest first, then untested, then failed.
        self.servers.sort(
            key=lambda s: self.delays.get(s.id, 1e8) if self.delays.get(s.id, 0) is not None else 1e9
        )
        active = self.state["servers"] if self.state else []
        hops = {hop["id"]: str(i) for i, hop in enumerate(self.settings["chain"], 1)}
        names = {sub["url"]: sub["name"] for sub in self.data["subs"]}
        table.clear()
        for s in self.servers:
            cells = [
                ("●" if s.id in active else "") + hops.get(s.id, ""),
                s.name,
                s.outbound["protocol"],
                s.transport,
                s.address,
                self.result_text("delay", s.id),
                self.result_text("speed", s.id),
                self.result_text("purity", s.id),
                names.get(s.sub, "Added by hand"),
            ]
            # Text, not str: DataTable parses strings as markup, and names come from subscriptions.
            table.add_row(*(Text(str(c)) for c in cells), key=s.id)
        if current in table.rows:
            table.move_cursor(row=table.get_row_index(current))
        self.query_one("#empty").display = not self.servers

    def results(self, column: str) -> dict:
        return {"delay": self.delays, "speed": self.speeds, "purity": self.purity}[column]

    def result_text(self, column: str, server_id: str) -> str:
        results = self.results(column)
        if server_id not in results:
            return ""
        if (value := results[server_id]) is None:
            return "failed"
        if column == "purity":
            return f"{value['score']} {', '.join(value['flags'])}"
        return f"{value} ms" if column == "delay" else f"{size(value)}/s"

    def show_result(self, column: str, server_id: str, value: float | dict | None) -> None:
        """Fill in one cell, without the re-sort and scrolling that show_servers() causes."""
        self.results(column)[server_id] = value
        table = self.query_one("#servers", DataTable)
        if server_id in table.rows:  # it may have been deleted during the test
            text = Text(self.result_text(column, server_id))
            table.update_cell(server_id, column, text, update_width=True)

    def show_subs(self) -> None:
        table = self.query_one("#subs", DataTable)
        table.clear()
        for sub in self.data["subs"]:
            count = sum(s.sub == sub["url"] for s in self.servers)
            table.add_row(Text(sub["name"]), str(count), sub["updated"], key=sub["url"])

    @staticmethod
    def selected_key(table: DataTable) -> str | None:
        if not table.row_count:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    # Connection

    def get_xray(self) -> Path:
        """The xray binary, downloaded on first use. Runs in a worker thread."""
        path = core.binary(self.home, self.settings)
        if path is None:
            self.progress("Downloading xray…")
            version = self.download(lambda report: core.install(self.home, report))
            self.say(f"Installed xray {version}")
            path = core.binary(self.home, self.settings)
        return path

    def action_connect(self, mode: str) -> None:
        server = self.selected()
        if not server:
            self.say("Add a server first", error=True)
        elif self.begin("Connecting…"):
            self.connect_xray(mode, server, list(self.servers))

    @work(thread=True)
    def connect_xray(self, mode: str, server: Server, servers: list[Server]) -> None:
        try:
            xray = self.get_xray()
            if mode == "manual":
                pool = [server]
            else:
                hops = [hop["id"] for hop in self.settings["chain"]]
                servers = [s for s in servers if s.id not in hops]
                pool = self.measure(xray, servers)[: 1 if mode == "always" else config.POOL_SIZE]
                if not pool:
                    raise core.CoreError("No server responded" + (" through the chain" if hops else ""))
            if mode == "always":
                self.call_from_thread(self.save)  # the keeper tries servers in this order, now fastest first
            self.progress("Starting xray…")
            with keeper.switching(self.home):  # so quitting can't miss an xray that is just starting
                if self.quitting:
                    raise probe.Stopped
                keeper.connect(self.home, xray, pool, self.settings, mode)
            keeper.ensure(self.home)
            self.say(f"Connected: {config.MODES[mode]}, {len(pool)} server{'s' if len(pool) > 1 else ''}")
        except (core.CoreError, ValueError, OSError, daemon.psutil.Error) as e:
            self.say(str(e), error=not isinstance(e, probe.Stopped))
        finally:
            self.progress("")

    def measure(self, xray: Path, servers: list[Server]) -> list[Server]:
        """Test every server's delay and return the working ones, fastest first."""
        results = {}
        try:
            for server, delay in probe.delays(self.home, xray, servers, self.settings["chain"]):
                results[server.id] = delay
                self.call_from_thread(self.show_result, "delay", server.id, delay)
                self.progress(f"Testing delay: {len(results)}/{len(servers)} (Esc to stop)")
        finally:
            self.call_from_thread(self.show_servers)
        working = [s for s in servers if results.get(s.id) is not None]
        return sorted(working, key=lambda s: results[s.id])

    def action_chain(self) -> None:
        """Add the selected server to the end of the chain, or remove it."""
        if server := self.selected():
            chain = self.settings["chain"]
            others = [hop for hop in chain if hop["id"] != server.id]
            new = {"id": server.id, "name": server.name, "link": server.link}
            self.set_chain(others if len(others) < len(chain) else [*chain, new])

    def action_clear_chain(self) -> None:
        self.set_chain([])

    def set_chain(self, chain: list[dict]) -> None:
        if self.busy:  # a running test would mix results from both chains
            self.notify(f"Still working: {self.busy}", severity="warning", markup=False)
            return
        self.settings["chain"] = chain
        self.delays.clear()  # measured through the old chain
        self.speeds.clear()
        self.save()
        self.show_servers()
        text = f"Chain: {' → '.join([*(hop['name'] for hop in chain), 'the server you connect to'])}"
        self.say((text if chain else "Chain cleared") + (". Reconnect to apply." if self.state else ""))

    def action_disconnect(self) -> None:
        if self.begin("Disconnecting…"):
            self.disconnect_xray()

    @work(thread=True)
    def disconnect_xray(self) -> None:
        try:
            was_on = daemon.running(self.home) or keeper.wanted(self.home)
            keeper.disconnect(self.home)
            self.say("Disconnected" if was_on else "Not connected")
        except (OSError, daemon.psutil.Error) as e:
            self.say(f"Could not stop xray: {e}", error=True)
        finally:
            self.progress("")

    def action_background(self) -> None:
        if self.begin("Closing…"):  # not while connecting, which closing would interrupt
            where = local_address(self.state) if self.state else ""
            self.exit(
                message=f"Still connected in the background on {where}. Run v2rayx to manage it."
                if where
                else "v2rayx closed. It was not connected."
            )

    async def action_quit(self) -> None:
        self.quitting = True
        probe.cancel()
        self.set_busy("Disconnecting…")
        self.quit_completely()

    @work(thread=True)
    def quit_completely(self) -> None:
        try:
            keeper.disconnect(self.home)
        except (OSError, daemon.psutil.Error) as e:
            self.quitting = False
            self.say(f"Could not stop xray: {e}", error=True)
            self.progress("")
            return
        self.call_from_thread(self.exit)

    @work(thread=True)
    def watch_xray(self) -> None:
        """Poll the background xray once a second. This is also how a new TUI finds a running one."""
        while not self.closing.is_set():
            try:
                state = daemon.running(self.home)
                now = total = None
                if state:
                    save = time.monotonic() - self.saved_at > SAVE_EVERY
                    if save:
                        self.saved_at = time.monotonic()  # also after a failure, to keep showing the status
                    now, total = stats.record(self.home, state, save)
                else:
                    total = store.load(self.home / "totals.json", {"up": 0, "down": 0})
            except OSError as e:
                log.warning("Could not update the traffic totals: %s", e)
                self.closing.wait(1)
                continue
            try:
                self.call_from_thread(self.show_status, state, now, total)
            except RuntimeError:  # the app is closing
                return
            try:  # after showing the status, because starting it can take seconds
                keeper.ensure(self.home)
            except (OSError, core.CoreError) as e:
                log.warning("%s", e)
            self.closing.wait(1)

    def show_status(self, state: dict | None, now: dict | None, total: dict) -> None:
        # daemon.stop() deletes the PID file, so one that is left means xray died by itself.
        died = self.state and not state and (self.home / "xray.pid").exists()
        if died and not self.busy and not self.quitting:
            self.say("xray stopped unexpectedly. See the Logs tab.", error=True)
        changed = (self.state or {}).get("run") != (state or {}).get("run")
        self.state = state
        if changed:
            self.show_servers()
        self.query_one("#status").set_class(bool(state), "on")
        speed = ""
        if state:
            title = f"Connected · {config.MODES[state['mode']]} · {self.describe(state, now)}"
            title += f" · {local_address(state)}"
            if now:
                clock = time.monotonic()
                if self.sample and self.sample[0] == state["run"]:
                    _, before, up, down = self.sample
                    seconds = clock - before
                    speed = (
                        f"↑ {size((now['up'] - up) / seconds)}/s   ↓ {size((now['down'] - down) / seconds)}/s"
                    )
                self.sample = (state["run"], clock, now["up"], now["down"])
                session = f"Session ↑ {size(now['up'])} ↓ {size(now['down'])}   "
            else:
                session = ""
        else:
            title, session = "Not connected", ""
            if keeper.wanted(self.home):
                title += " · looking for a server that works"
        # A running connection keeps the chain it was started with.
        chain = state.get("chain") if state else [hop["name"] for hop in self.settings["chain"]]
        line = self.query_one("#chain", Static)
        line.display = bool(chain)
        line.update(f"via {' → '.join(chain or [])}")
        self.query_one("#state", Static).update(title)
        self.query_one("#speed", Static).update(speed)
        self.query_one("#total", Static).update(
            f"{session}All time ↑ {size(total['up'])} ↓ {size(total['down'])}"
        )

    @staticmethod
    def describe(state: dict, now: dict | None) -> str:
        names = state["servers"]
        if state["mode"] in config.ONE_SERVER:
            return next(iter(names.values()))
        seen = now["observatory"] if now else {}
        alive = {tag: s["delay"] for tag, s in seen.items() if s.get("alive")}
        if state["mode"] == "balanced":
            return f"{len(alive)} of {len(names)} servers up"
        if not alive:
            return "choosing a server"
        best = min(alive, key=alive.get)
        return f"{names.get(best.removeprefix('proxy-'), '?')} ({alive[best]} ms)"

    # Tests

    def action_test_delay(self) -> None:
        if self.servers and self.begin("Testing delay…"):
            self.test_delay(list(self.servers))

    @work(thread=True)
    def test_delay(self, servers: list[Server]) -> None:
        try:
            working = self.measure(self.get_xray(), servers)
            self.say(f"{len(working)} of {len(servers)} servers responded")
        except (core.CoreError, OSError) as e:
            self.say(str(e), error=not isinstance(e, probe.Stopped))
        finally:
            self.progress("")

    def action_test_speed(self) -> None:
        if (server := self.selected()) and self.begin(f"Testing the speed of {server.name}…"):
            self.test_speed(server)

    @work(thread=True)
    def test_speed(self, server: Server) -> None:
        try:
            speed = probe.speed(self.home, self.get_xray(), server, self.settings["chain"])
            self.call_from_thread(self.show_result, "speed", server.id, speed)
            self.say(f"{server.name}: {size(speed)}/s")
        except (core.CoreError, OSError) as e:
            self.say(str(e), error=not isinstance(e, probe.Stopped))
        finally:
            self.progress("")

    def action_test_all_speeds(self) -> None:
        if self.servers and self.begin("Testing delay…"):
            self.speeds.clear()
            self.show_servers()
            self.test_all_speeds(list(self.servers))

    @work(thread=True)
    def test_all_speeds(self, servers: list[Server]) -> None:
        try:
            xray = self.get_xray()
            working = self.measure(xray, servers)
            self.progress(f"Testing speed: 0/{len(working)} (Esc to stop)")
            s = self.settings
            results = probe.speeds(self.home, xray, working, s["chain"], s["parallel_speed"])
            for i, (server, speed) in enumerate(results, 1):
                self.call_from_thread(self.show_result, "speed", server.id, speed)
                log.info("Speed of %s: %s", server.name, self.result_text("speed", server.id))
                self.progress(f"Testing speed: {i}/{len(working)} (Esc to stop)")
            done = sum(self.speeds.get(s.id) is not None for s in working)
            self.say(f"Speed tested: {done} of {len(servers)} servers worked")
        except (core.CoreError, OSError) as e:
            self.say(str(e), error=not isinstance(e, probe.Stopped))
        finally:
            self.progress("")

    def action_check_purity(self) -> None:
        if (server := self.selected()) and self.begin(f"Checking the IP of {server.name}…"):
            self.check_purity([server])

    def action_check_all_purity(self) -> None:
        if self.servers and self.begin("Checking IPs…"):
            self.check_purity(list(self.servers))

    @work(thread=True)
    def check_purity(self, servers: list[Server]) -> None:
        try:
            port = self.state["port"] if self.state else None
            users: dict[str, list[Server]] = {}  # servers often share an exit IP, and each check costs quota
            s = self.settings
            found = probe.exit_ips(self.home, self.get_xray(), servers, s["chain"], s["parallel_purity"])
            for i, (server, ip) in enumerate(found, 1):
                self.progress(f"Finding exit IPs: {i}/{len(servers)} (Esc to stop)")
                if ip:
                    users.setdefault(ip, []).append(server)
                else:
                    self.call_from_thread(self.show_result, "purity", server.id, None)
            if not users:
                raise core.CoreError("No server responded")
            self.progress("Asking proxycheck.io…")
            details = ""
            results = purity.check(list(users), self.settings["purity_key"], port)
            while found := self.download(lambda _: next(results, None)):
                ip, result = found
                if result:
                    about = " · ".join([", ".join(result["flags"]), *result["about"]])
                    details = f"{ip}: purity {result['score']}/100 · {about}"
                    log.info("%s (%s)", details, ", ".join(s.name for s in users[ip]))
                for server in users[ip]:
                    self.call_from_thread(self.show_result, "purity", server.id, result)
            done = sum(self.purity.get(s.id) is not None for s in servers)
            if len(servers) == 1 and details:
                self.notify(details, markup=False)
            else:
                self.say(f"IP purity checked: {done} of {len(servers)} servers. Details are in the Logs tab.")
        except (core.CoreError, ValueError, OSError) as e:
            self.say(str(e), error=not isinstance(e, probe.Stopped))
        finally:
            self.progress("")

    def action_stop_tests(self) -> None:
        if self.busy:
            probe.cancel()

    # Subscriptions

    def action_add(self) -> None:
        self.push_screen(AddScreen(), self.add_links)

    def add_links(self, text: str | None) -> None:
        if not text or not text.strip():
            return
        lines = [line.strip() for line in text.splitlines()]
        urls = [line for line in lines if line.lower().startswith(("http://", "https://"))]
        rest = "\n".join(line for line in lines if line not in urls)
        if rest.strip():
            found, errors = links.parse_many(rest)
            known = {s.id for s in self.servers}
            new = [s for s in found if s.id not in known]
            self.servers += new
            self.save()
            self.show_servers()
            self.say(f"Added {len(new)} servers" + (f". Skipped: {'; '.join(errors[:3])}" if errors else ""))
        if urls and self.begin("Downloading subscriptions…"):
            self.update_subs(urls)

    def action_update_subs(self) -> None:
        urls = [sub["url"] for sub in self.data["subs"]]
        if not urls:
            self.say("No subscriptions to update", error=True)
        elif self.begin("Updating subscriptions…"):
            self.update_subs(urls)

    @work(thread=True)
    def update_subs(self, urls: list[str]) -> None:
        port = self.state["port"] if self.state else None
        try:
            for url in urls:
                name = "subscription"
                try:
                    # Show only the host: the rest of the URL usually contains a private token.
                    name = urlsplit(url).hostname or name
                    servers, errors = self.download(lambda _, url=url: subs.fetch(url, port))
                except ValueError as e:
                    self.say(f"{name}: {e}. Its saved servers are unchanged.", error=True)
                    continue
                self.call_from_thread(self.finish_sub, url, name, servers)
                self.say(f"{name}: {len(servers)} servers" + (f", {len(errors)} skipped" if errors else ""))
                for error in errors:
                    log.warning("%s: skipped %s", name, error)
        except probe.Stopped as e:
            self.say(str(e))
        finally:
            self.progress("")

    def finish_sub(self, url: str, name: str, servers: list[Server]) -> None:
        others = [s for s in self.servers if s.sub != url]
        known = {s.id for s in others}
        self.servers = others + [s for s in servers if s.id not in known]
        sub = next((s for s in self.data["subs"] if s["url"] == url), None)
        if sub is None:
            sub = {"url": url, "name": name}
            self.data["subs"].append(sub)
        sub["updated"] = time.strftime("%Y-%m-%d %H:%M")
        self.show_servers()  # also sorts them, so save() must come after it
        self.save()
        self.show_subs()

    @work
    async def action_delete(self) -> None:
        if self.query_one("#tabs", TabbedContent).active == "subs-tab":
            url = self.selected_key(self.query_one("#subs", DataTable))
            if not url:
                return
            if self.busy:  # an update that is running would add it again
                self.notify(f"Still working: {self.busy}", severity="warning", markup=False)
                return
            name = next(s["name"] for s in self.data["subs"] if s["url"] == url)
            if await self.push_screen_wait(ConfirmScreen(f"Delete {name} and all its servers?")):
                self.data["subs"] = [s for s in self.data["subs"] if s["url"] != url]
                self.servers = [s for s in self.servers if s.sub != url]
        elif server := self.selected():
            if server.sub:
                self.say(
                    "This server belongs to a subscription. Delete it in the Subscriptions tab.", error=True
                )
                return
            if await self.push_screen_wait(ConfirmScreen(f"Delete {server.name}?")):
                self.servers.remove(server)
        self.save()
        self.show_servers()
        self.show_subs()

    # Settings

    @on(Button.Pressed, "#save")
    def save_settings(self) -> None:
        new = {
            name: self.query_one(f"#{name}", Switch).value
            for name in ("auto_connect", "bypass_lan", "block_ads", "parallel_speed", "parallel_purity")
        }
        new |= {name: self.query_one(f"#{name}", Select).value for name in ("direct_country", "log_level")}
        new |= {"rules": self.query_one("#rules", TextArea).text}
        new |= {name: self.query_one(f"#{name}", Input).value.strip() for name in ("xray_path", "purity_key")}
        try:
            new["listen"] = config.parse_listen(self.query_one("#listen", Input).value.strip())
            new["port"] = int(self.query_one("#port", Input).value or 0)
            if not 1 <= new["port"] <= 65535:
                raise ValueError("The port must be between 1 and 65535")
            config.parse_rules(new["rules"])
            core.binary(self.home, new)
        except (ValueError, core.CoreError) as e:
            self.say(str(e), error=True)
            return
        self.settings.update(new)
        self.save()
        self.say("Saved. Reconnect to apply." if self.state else "Saved")

    @on(Button.Pressed, "#update-xray")
    def update_xray(self) -> None:
        if self.state or keeper.wanted(self.home):
            self.say("Disconnect before updating xray", error=True)
        elif self.begin("Updating xray…"):
            self.install_xray()

    @work(thread=True)
    def install_xray(self) -> None:
        try:
            version = self.download(lambda report: core.install(self.home, report))
            self.say(f"Installed xray {version}")
        except (core.CoreError, OSError) as e:
            self.say(str(e), error=not isinstance(e, probe.Stopped))
        finally:
            self.progress("")

    # Logs

    @on(Select.Changed, "#log-file, #log-min")
    @on(Input.Changed, "#log-search")
    def refresh_log(self) -> None:
        # While closing, the widgets may already be removed.
        if not self.is_running or self.query_one("#tabs", TabbedContent).active != "logs-tab":
            return
        view = self.query_one("#log", Log)
        name = self.query_one("#log-file", Select).value
        level, search = self.query_one("#log-min", Select).value, self.query_one("#log-search", Input).value
        same_filter = self.log_shown is not None and self.log_shown[0] == (name, level, search)
        if same_filter and not view.is_vertical_scroll_end:
            return  # the user is reading older lines
        lines = filter_log(read_tail(self.home / name), level, search)
        shown = ((name, level, search), lines)
        if shown != self.log_shown:
            self.log_shown = shown
            view.clear()
            view.write_lines(lines)

    @on(TabbedContent.TabActivated)
    def focus_tab(self, event: TabbedContent.TabActivated) -> None:
        if self.is_running and event.pane.id in ("servers-tab", "subs-tab"):
            event.pane.query_one(DataTable).focus()
        self.refresh_log()


def main() -> None:
    store.set_up_logging(store.HOME, "v2rayx.log")
    try:
        lock = store.lock(store.HOME)
    except OSError:  # two windows would overwrite each other's data.json
        sys.exit("v2rayx is already open in another window.")
    with lock:
        V2rayxApp().run()
