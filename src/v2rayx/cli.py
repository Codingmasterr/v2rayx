"""The command line. Without arguments it opens the TUI; --daemon runs as a service, without Textual.

Daemon mode stays in the foreground and logs to stderr, as service managers expect. Everything comes from arguments,
and it has its own data directory, so it never changes the servers, settings or connection of the TUI.
"""

import argparse
import logging
import re
import signal
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import config, core, daemon, keeper, links, probe, store, subs
from .links import Server

log = logging.getLogger("v2rayx")

HOME = store.HOME.with_name("v2rayx-daemon")
RETRY_AFTER = 10  # seconds


class Parser(argparse.ArgumentParser):
    def convert_arg_line_to_args(self, line: str) -> list[str]:
        """A line of an @FILE: '--option value' or '--option=value'. The value may contain spaces."""
        line = line.strip()
        return re.split(r"[\s=]+", line, maxsplit=1) if line and not line.startswith("#") else []


def parse_args(argv: list[str]) -> tuple[argparse.Namespace, dict, list[Server]]:
    """-> (arguments, settings, servers from --link). Exits with a message if something is wrong."""
    parser = Parser(
        prog="v2rayx",
        usage="%(prog)s [--always | --daemon (--sub URL | --link LINK) [options]] [@FILE]",
        description="Without arguments, v2rayx opens its terminal UI.",
        epilog="@FILE reads options from a file, one per line. Use it for --sub and --link: other users of this "
        "computer can see the command line, and these contain passwords.",
        fromfile_prefix_chars="@",
        allow_abbrev=False,
    )
    add = parser.add_argument
    add("--always", action="store_true", help="resume the UI's auto-always-connect without opening the UI")
    add("--daemon", action="store_true", help="run as a service. All options below need this one")
    add("--sub", metavar="URL", action="append", default=[], help="subscription, downloaded at every start")
    add("--link", action="append", default=[], help="share link of a server")
    add(
        "--mode",
        choices=config.MODES,
        default="always",
        help="always (default): switch when the server goes down. fastest: keep using the fastest server. "
        "balanced: spread over the fastest ten. manual: use one server",
    )
    add("--server", metavar="NAME", help="the server for --mode manual (default: the first)")
    add("--chain", metavar="LINK", action="append", default=[], help="server to pass through first, in order")
    add("--port", type=int, default=10808, help="local SOCKS5 and HTTP port (default: 10808)")
    add(
        "--listen",
        metavar="IP",
        action="append",
        default=[],
        help="address to listen on besides 127.0.0.1. 0.0.0.0 lets other devices connect, without a password",
    )
    add("--rule", action="append", default=[], help="routing rule, for example 'direct geosite:google'")
    add("--direct-country", choices=config.COUNTRIES, default="", help="connect directly to sites in it")
    add("--block-ads", action="store_true")
    add("--no-bypass-lan", action="store_true", help="send local network addresses through the proxy too")
    add(
        "--log-level",
        choices=["debug", "info", "warning", "error"],
        default="warning",
        help="detail of xray's own log files (default: warning). info and debug also log every connection",
    )
    add("--xray", metavar="PATH", default="", help="use this xray, with its geo files beside it")

    args, unknown = parser.parse_known_args(argv)
    if unknown:  # don't repeat values, which may be private links
        names = [
            arg.partition("=")[0] if arg.startswith("-") else "a value without an option" for arg in unknown
        ]
        parser.error(f"not recognized: {', '.join(names)}")
    if not args.daemon:
        parser.error("these options need --daemon")
    if args.always:
        parser.error("--always is for the UI's connection. With --daemon, use --mode always")
    if not args.sub and not args.link:
        parser.error("add servers with --sub or --link")
    if args.server and args.mode != "manual":
        parser.error("--server needs --mode manual")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    option = "--listen"
    try:
        listen = config.parse_listen(",".join(args.listen or [config.LOCAL]))
        option = "--rule"
        config.parse_rules("\n".join(args.rule))
        option = "--link"
        servers = [links.parse(link) for link in args.link]
        option = "--chain"
        hops = [links.parse(link) for link in args.chain]
        option = "--xray"
        core.binary(HOME, {"xray_path": args.xray})
    except (ValueError, core.CoreError) as e:
        parser.error(f"{option}: {e}")
    settings = store.DEFAULT_SETTINGS | {
        "listen": listen,
        "port": args.port,
        "xray_path": args.xray,
        "bypass_lan": not args.no_bypass_lan,
        "block_ads": args.block_ads,
        "direct_country": args.direct_country,
        "rules": "\n".join(args.rule),
        "chain": [{"id": hop.id, "name": hop.name, "link": hop.link} for hop in hops],
        "log_level": args.log_level,
        "access_log": args.log_level in ("debug", "info"),  # it grows until the next start
    }
    return args, settings, servers


def find_servers(home: Path, urls: list[str], servers: list[Server], hops: list[str]) -> list[Server]:
    """Add the servers of all subscriptions. One that can't be downloaded keeps those of the last start."""
    saved = store.servers(store.load_data(home))
    found = list(servers)
    for url in urls:
        name = "subscription"
        try:
            name = urlsplit(url).hostname or name  # only the host, because the rest usually contains a token
            new, errors = subs.fetch(url)
            log.info("%s: %d servers, %d skipped", name, len(new), len(errors))
        except ValueError as e:
            new = [s for s in saved if s.sub == url]
            log.warning("%s: %s. Using %d servers from the last start", name, e, len(new))
        found += new
    unique = {s.id: s for s in reversed(found) if s.id not in hops}
    return list(reversed(unique.values()))


def connect(home: Path, xray: Path, servers: list[Server], settings: dict, mode: str) -> None:
    if mode != "manual":
        tested = [r for r in probe.delays(home, xray, servers, settings["chain"]) if r[1] is not None]
        servers = [s for s, _ in sorted(tested, key=lambda r: r[1])][: config.POOL_SIZE]
        if not servers:
            raise core.CoreError("No server responded")
    with keeper.switching(home):
        keeper.connect(home, xray, servers, settings, mode)
    log.info("Connected: %s", ", ".join(s.name for s in servers))


def run(home: Path, args: argparse.Namespace, settings: dict, servers: list[Server]) -> None:
    """Stay connected until a signal arrives."""
    servers = find_servers(home, args.sub, servers, [hop["id"] for hop in settings["chain"]])
    if args.server:
        servers = [s for s in servers if s.name == args.server]
    if not servers:
        raise core.CoreError("No server has that name" if args.server else "No servers to connect to")
    if args.mode == "manual":
        servers = servers[:1]
    else:  # the saved servers are for the next start and for the keeper
        saved = [{"link": s.link, "sub": s.sub} for s in servers]
        store.save(home / "data.json", {"links": saved, "settings": settings})

    xray = core.binary(home, settings)
    if not xray:
        log.info("Downloading xray")
        log.info("Installed xray %s", core.install(home))
        xray = core.binary(home, settings)

    log.info("%s, %d servers, port %d", config.MODES[args.mode], len(servers), args.port)
    if args.mode == "always":
        (home / "always").touch()
        keeper.run(home)
        return
    while True:
        try:
            connect(home, xray, servers, settings, args.mode)
        except (core.CoreError, OSError, daemon.psutil.Error) as e:
            log.error("Could not connect: %s", e)
            time.sleep(RETRY_AFTER)
            continue
        while daemon.running(home):
            time.sleep(1)
        log.warning("xray stopped unexpectedly")


def exit_on_signals() -> None:
    names = [name for name in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, name)]
    signals = [s for s in (getattr(signal, name) for name in names) if signal.getsignal(s) != signal.SIG_IGN]

    def stop(*_) -> None:
        for s in signals:  # a second one must not interrupt the cleanup
            signal.signal(s, signal.SIG_IGN)
        # Not probe.cancel(): its lock may be held by the very code this handler interrupted.
        for process in list(probe._active):
            process.kill()  # otherwise leaving a test waits for every server to answer
        sys.exit(0)

    for s in signals:
        signal.signal(s, stop)


def serve(home: Path, args: argparse.Namespace, settings: dict, servers: list[Server]) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        lock = store.lock(home)
    except OSError:
        sys.exit("v2rayx --daemon is already running.")
    exit_on_signals()
    with lock:
        try:
            keeper.disconnect(home)  # an xray left by a daemon that was killed
            run(home, args, settings, servers)
        except (core.CoreError, OSError, daemon.psutil.Error) as e:
            log.error("%s", e)
            sys.exit(1)
        finally:
            keeper.disconnect(home)
            log.info("Stopped")


def main() -> None:
    argv = sys.argv[1:]
    if not argv:
        from .app import main as open_tui  # here, so a service doesn't load Textual

        open_tui()
    elif argv == ["--always"]:
        keeper.main(store.HOME)
    else:
        serve(HOME, *parse_args(argv))
