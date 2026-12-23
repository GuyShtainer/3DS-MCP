#!/usr/bin/env python3
"""Can a program that macOS starts by itself reach the console? (unattended plan §3.1, risk 5).

``render`` writes the launchd job file; ``probe`` opens one TCP connection to the link port (not one byte is sent) and
sends one neutral input packet, then appends one line per console and try to ``<state dir>/lnprobe.log``. The line never
holds the console's address. ``detach`` starts ``probe`` again in a session of its own. More than one try and a wait
before the exit matter: macOS may fail a first try while its question is still up, and asks nothing for a program that
exits at once (Apple TN3179). See README.md beside this file for the run order.
"""
from __future__ import annotations

import argparse
import errno
import ipaddress
import plistlib
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple
from xml.sax.saxutils import escape

SCRIPT = Path(__file__).resolve()
sys.path.insert(0, str(SCRIPT.parents[2]))  # launchd runs this file by path: import the package of this checkout

from threeds_mcp.config import ConfigError, resolve_host, state_dir, validate_console_id  # noqa: E402
from threeds_mcp.consoles import enabled_ids  # noqa: E402
from threeds_mcp.ir import IR_PORT, NEUTRAL_PACKET  # noqa: E402

LINK_PORT = 4960  # link.client.DEFAULT_PORT, not imported: that module pulls in far more than a probe should
CONNECT_TIMEOUT_S = 3.0
TEMPLATE = SCRIPT.with_name("lnprobe.plist.template")
LOG_NAME = "lnprobe.log"
STDERR_NAME = "lnprobe.stderr"
MODES = ("launchd", "terminal", "detached")
TRIES_BOUNDS = (1, 10)
GAP_BOUNDS = (0, 60)  # seconds
DELAY_BOUNDS = (0, 600)  # seconds
DETACHED_TRIES, DETACHED_GAP_S, DETACHED_DELAY_S = 4, 5, 60  # the template passes the same tries and gap


class Probed(NamedTuple):
    line: str  # the log line, without the newline
    retry: bool  # the link port was tried and the console was not reached


def _udp_socket() -> socket.socket:
    return socket.socket(socket.AF_INET, socket.SOCK_DGRAM)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _is_console_address(host: str) -> bool:
    try:
        address = ipaddress.IPv4Address(host)
    except ValueError:
        return False
    return address.is_private and not address.is_loopback


def _result(action: Callable[[], None]) -> str:
    """Run one network action and name what happened: ``ok``, ``timeout`` or ``errno=<n> <NAME>``."""
    try:
        action()
    except TimeoutError:
        return "timeout"
    except OSError as exc:
        return f"errno={exc.errno} {errno.errorcode.get(exc.errno, '?')}"
    return "ok"


def probe(
    host: str | None,
    *,
    console_id: str,
    mode: str,
    tcp_connect: Callable[[tuple[str, int], float], socket.socket],
    udp_socket: Callable[[], socket.socket],
    clock: Callable[[], datetime],
    attempt: int = 1,
    tries: int = 1,
) -> Probed:
    """Probe one console once and return its log line (never the host) and whether another try is worth it.

    ``host`` None means it could not be read. A host that is not a private, non-loopback IPv4 literal is refused.
    No socket is opened in either case, and neither is retried. Network errors are named in the line, not raised.
    A link result other than ``ok`` or ECONNREFUSED (both mean the console answered) asks for a retry.
    """
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    head = f"{clock():%Y-%m-%dT%H:%M:%SZ} console={console_id} mode={mode} py={version} try={attempt}/{tries}"
    if host is None:
        return Probed(f"{head} host=unreadable", False)
    if not _is_console_address(host):
        return Probed(f"{head} host=refused", False)

    def tcp_link() -> None:
        # Nothing is sent: a login would push a live server off the link.
        tcp_connect((host, LINK_PORT), CONNECT_TIMEOUT_S).close()

    def udp_ir() -> None:
        with udp_socket() as sock:
            sock.sendto(NEUTRAL_PACKET, (host, IR_PORT))

    tcp = _result(tcp_link)
    reached = tcp in ("ok", f"errno={errno.ECONNREFUSED} ECONNREFUSED")
    return Probed(f"{head} tcp_link={tcp} udp_ir={_result(udp_ir)}", not reached)


def render(out: Path) -> None:
    """Write the launchd job file to ``out``.

    Raises FileExistsError when ``out`` exists, and plistlib's error (nothing written) when the result does not parse.
    """
    text = TEMPLATE.read_text(encoding="utf-8")
    values = {"@PYTHON@": sys.executable, "@SCRIPT@": str(SCRIPT), "@STDERR@": str(state_dir() / STDERR_NAME)}
    for placeholder, value in values.items():
        text = text.replace(placeholder, escape(value))
    data = text.encode("utf-8")
    plistlib.loads(data)
    with out.open("xb") as handle:
        handle.write(data)


def _console_id(value: str) -> str:
    try:
        return validate_console_id(value)
    except ConfigError as exc:  # its message never repeats the value
        raise argparse.ArgumentTypeError(str(exc)) from None


def _within(bounds: tuple[int, int]) -> Callable[[str], int]:
    low, high = bounds

    def parse(value: str) -> int:
        if not value.isdecimal() or not low <= int(value) <= high:
            raise argparse.ArgumentTypeError(f"a whole number from {low} to {high}")
        return int(value)

    return parse


def detach(delay: int) -> None:
    """Start this script again as a detached probe that waits ``delay`` seconds first, and return at once."""
    argv = [sys.executable, str(SCRIPT), "probe", "--mode", "detached", "--tries", str(DETACHED_TRIES),
            "--gap", str(DETACHED_GAP_S), "--delay", str(delay)]  # fmt: skip
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local Network probe for a program that launchd starts.")
    commands = parser.add_subparsers(dest="command", required=True)
    render_args = commands.add_parser("render", help="write the launchd job file")
    render_args.add_argument("--out", type=Path, required=True)
    probe_args = commands.add_parser("probe", help="try to reach each console once")
    probe_args.add_argument("--mode", choices=MODES, required=True)
    probe_args.add_argument("--console", type=_console_id, help="one console id; default: every enabled one")
    probe_args.add_argument("--tries", type=_within(TRIES_BOUNDS), default=1, help="tries per console until it is reached")
    probe_args.add_argument("--gap", type=_within(GAP_BOUNDS), default=0, help="seconds to stay alive after a failed try")
    probe_args.add_argument("--delay", type=_within(DELAY_BOUNDS), default=0, help="seconds to wait before the first try")
    detach_args = commands.add_parser("detach", help="start a detached probe and return")
    detach_args.add_argument("--delay", type=_within(DELAY_BOUNDS), default=DETACHED_DELAY_S)
    return parser


def main(
    argv: list[str] | None = None,
    *,
    tcp_connect: Callable[[tuple[str, int], float], socket.socket] = socket.create_connection,
    udp_socket: Callable[[], socket.socket] = _udp_socket,
    clock: Callable[[], datetime] = _utc_now,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run ``render``, ``detach`` or ``probe``. Exit 0 whatever the probe found; 1 when ``render`` would overwrite a file."""
    args = _parser().parse_args(argv)
    if args.command == "render":
        try:
            render(args.out)
        except FileExistsError:
            print("lnprobe: the --out file already exists; nothing written", file=sys.stderr)
            return 1
        return 0
    if args.command == "detach":
        detach(args.delay)
        print(f"lnprobe: detached probe started; its first try is in {args.delay} s")
        return 0

    if args.delay:
        sleep(args.delay)
    console_ids = [args.console] if args.console else enabled_ids()
    if not console_ids:
        print("lnprobe: no enabled console; nothing probed", file=sys.stderr)
    log = state_dir() / LOG_NAME
    log.parent.mkdir(parents=True, exist_ok=True)
    for console_id in console_ids:
        try:
            host = resolve_host(None, console_id)
        except ConfigError:  # the message holds the address or a path: never logged
            host = None
        for attempt in range(1, args.tries + 1):
            probed = probe(host, console_id=console_id, mode=args.mode, tcp_connect=tcp_connect, udp_socket=udp_socket,
                           clock=clock, attempt=attempt, tries=args.tries)  # fmt: skip
            with log.open("a", encoding="utf-8") as handle:
                handle.write(probed.line + "\n")
            print(probed.line, flush=True)
            if not probed.retry:
                break
            sleep(args.gap)  # after the last try too: a question needs a program that is still running
    return 0


if __name__ == "__main__":
    sys.exit(main())
