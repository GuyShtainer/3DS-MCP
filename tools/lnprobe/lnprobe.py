#!/usr/bin/env python3
"""Can a program that macOS starts by itself reach the console? (unattended plan §3.1, risk 5).

``render`` writes the launchd job file; ``probe`` opens one TCP connection to the link port (not one byte is sent) and
sends one neutral input packet, then appends one line per console to ``<state dir>/lnprobe.log``. The line never holds
the console's address. See README.md beside this file for the run order.
"""
from __future__ import annotations

import argparse
import errno
import ipaddress
import plistlib
import socket
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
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
MODES = ("launchd", "terminal")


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
) -> str:
    """Probe one console and return its log line (no newline, never the host).

    ``host`` None means it could not be read. A host that is not a private, non-loopback IPv4 literal is refused.
    No socket is opened in either case. Network errors are named in the line, not raised.
    """
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    head = f"{clock():%Y-%m-%dT%H:%M:%SZ} console={console_id} mode={mode} py={version}"
    if host is None:
        return f"{head} host=unreadable"
    if not _is_console_address(host):
        return f"{head} host=refused"

    def tcp_link() -> None:
        # Nothing is sent: a login would push a live server off the link.
        tcp_connect((host, LINK_PORT), CONNECT_TIMEOUT_S).close()

    def udp_ir() -> None:
        with udp_socket() as sock:
            sock.sendto(NEUTRAL_PACKET, (host, IR_PORT))

    return f"{head} tcp_link={_result(tcp_link)} udp_ir={_result(udp_ir)}"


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


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local Network probe for a program that launchd starts.")
    commands = parser.add_subparsers(dest="command", required=True)
    render_args = commands.add_parser("render", help="write the launchd job file")
    render_args.add_argument("--out", type=Path, required=True)
    probe_args = commands.add_parser("probe", help="try to reach each console once")
    probe_args.add_argument("--mode", choices=MODES, required=True)
    probe_args.add_argument("--console", type=_console_id, help="one console id; default: every enabled one")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    tcp_connect: Callable[[tuple[str, int], float], socket.socket] = socket.create_connection,
    udp_socket: Callable[[], socket.socket] = _udp_socket,
    clock: Callable[[], datetime] = _utc_now,
) -> int:
    """Run ``render`` or ``probe``. Exit 0 whatever the probe found; 1 when ``render`` would overwrite a file."""
    args = _parser().parse_args(argv)
    if args.command == "render":
        try:
            render(args.out)
        except FileExistsError:
            print("lnprobe: the --out file already exists; nothing written", file=sys.stderr)
            return 1
        return 0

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
        line = probe(host, console_id=console_id, mode=args.mode, tcp_connect=tcp_connect, udp_socket=udp_socket, clock=clock)
        with log.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        print(line, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
