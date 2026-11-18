#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Drive the Rosalina-MCP probe server (port 4961) from the Mac and print one table per row of PLAN section 14.

The console side is rosalina-mcp/src/glue/mcp_probe.c (debug builds only). Guy picks a probe on the console's MCP
page; the probe runs with the menu shut and appends lines to /3ds-mcp/link/probe.log; the same text is served here.
One command byte per connection: H hello, L log, S console sends 4 MB, R console receives 4 MB, F console receives
16 MB into probe.bin, hashes it and sends the hash back on the same connection, T<1|2|3> send to a peer that stopped
reading by line 1 (socFcntl, patch P10), 2 or 3 of PLAN section 2.5, U unguarded MSG_DONTWAIT sends to that peer.

  rosalina_probe.py --host HOST log            print the tables for everything logged so far
  rosalina_probe.py --host HOST net            run S, R, F, T2, T3, U, T1 in turn (the tests that may block come last), then
                                               print the H0-9 table
  rosalina_probe.py --host HOST send|recv|file|stall1|stall2|stall3|unguarded

The host comes from --host or the PROBE_HOST environment variable; nothing is stored. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import socket
import sys
import time
from dataclasses import dataclass, field

PORT = 4961
MB4 = 4 * 1024 * 1024
MB16 = 16 * 1024 * 1024
CONNECT_TIMEOUT_S = 5.0
IO_TIMEOUT_S = 60.0
FILE_TIMEOUT_S = 180.0  # F: after the last byte the console still finishes the SD write, reads 16 MB back and hashes it
STALL_HOLD_S = 12.0
ROW_RE = re.compile(r"^H\d-\d+b?$")
REPLY_RE = re.compile(r"sha256=([0-9a-f]*) bytes=(\d+)")
NET_ORDER = ("send", "recv", "file", "stall2", "stall3", "unguarded", "stall1")
LOG_FULL_NOTE = "log full: the console dropped its oldest lines; read /3ds-mcp/link/probe.log from the card"
H0_NOTICE = (
    "H0 notes: (1) a 'not held' mem reading is only valid first after a boot: reboot the console before each one.\n"
    "(2) Run T3, U and T1 last in each pass; they can block input redirection and the debugger while they run.\n"
    "(3) After a T or U test a power-off may need a long press of POWER."
)
PATTERN_BLOCK = bytes((i * 7 + 3) & 0xFF for i in range(65536))


@dataclass
class Record:
    """One log line: the row id, the words before the first key=value, and the key=value fields."""

    row: str
    words: list[str]
    fields: dict[str, str] = field(default_factory=dict)


def parse_log(text: str) -> list[Record]:
    """Parse probe.log text. A bare CAPITAL word (APP, SYS, BASE) prefixes the keys that follow it, so the three
    regions of a `mem` line stay apart. Lines that do not start with a row id are skipped."""
    records: list[Record] = []
    for line in text.splitlines():
        tokens = line.split()
        if not tokens or not ROW_RE.match(tokens[0]):
            continue
        record = Record(tokens[0], [])
        prefix = ""
        for token in tokens[1:]:
            if "=" in token:
                key, _, value = token.partition("=")
                record.fields[prefix + key] = value
            elif token.isupper() and token.isalpha():
                prefix = token.lower() + "."
            elif not record.fields:
                record.words.append(token)
        records.append(record)
    return records


def log_is_truncated(text: str) -> bool:
    """True when the console's log begins with its `truncated=1` line (it dropped the oldest lines)."""
    return text.startswith("truncated=1")


def render_tables(records: list[Record]) -> str:
    """One text table per row id, in row order; columns are the union of that row's keys."""
    rows = sorted({r.row for r in records}, key=lambda row: [int(n) if n.isdigit() else n for n in re.split(r"[-b]", row)])
    out: list[str] = []
    for row in rows:
        mine = [r for r in records if r.row == row]
        keys = ["what"] + sorted({k for r in mine for k in r.fields})
        table = [keys] + [[" ".join(r.words)] + [r.fields.get(k, "") for k in keys[1:]] for r in mine]
        widths = [max(len(line[i]) for line in table) for i in range(len(keys))]
        out.append(f"== {row}")
        for line in table:
            out.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(line)).rstrip())
        out.append("")
    return "\n".join(out)


def connect(host: str, port: int, timeout: float = IO_TIMEOUT_S) -> socket.socket:
    sock = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S)
    sock.settimeout(timeout)
    return sock


def read_to_eof(sock: socket.socket) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def fetch_log(host: str, port: int = PORT) -> str:
    """The console's log text (command L)."""
    with connect(host, port) as sock:
        sock.sendall(b"L")
        return read_to_eof(sock).decode("utf-8", errors="replace")


def pattern(total: int) -> bytes:
    """The fixed test bytes the console receives (PATTERN_BLOCK repeated)."""
    return (PATTERN_BLOCK * (total // len(PATTERN_BLOCK) + 1))[:total]


def run_send(host: str, port: int = PORT) -> str:
    start = time.monotonic()
    with connect(host, port) as sock:
        sock.sendall(b"S")
        total = len(read_to_eof(sock))
    return f"S: Mac received {total} bytes in {time.monotonic() - start:.2f} s"


def run_recv(host: str, port: int = PORT) -> str:
    start = time.monotonic()
    with connect(host, port) as sock:
        sock.sendall(b"R" + pattern(MB4))
        sock.shutdown(socket.SHUT_WR)
        read_to_eof(sock)
    return f"R: Mac sent {MB4} bytes in {time.monotonic() - start:.2f} s"


def parse_file_reply(text: str) -> tuple[str, int]:
    """The console's reply on the F connection, `sha256=<hex> bytes=<n>`; ("", 0) when it is missing or has no hash."""
    match = REPLY_RE.search(text)
    return (match.group(1), int(match.group(2))) if match else ("", 0)


def run_file(host: str, port: int = PORT) -> str:
    data = pattern(MB16)
    want = hashlib.sha256(data).hexdigest()
    start = time.monotonic()
    with connect(host, port, FILE_TIMEOUT_S) as sock:
        sock.sendall(b"F" + data)
        sock.shutdown(socket.SHUT_WR)
        reply = read_to_eof(sock).decode("ascii", errors="replace")
    elapsed = time.monotonic() - start
    got, size = parse_file_reply(reply)
    verdict = "EQUAL" if got == want and size == len(data) else "DIFFERENT"
    return f"F: Mac sent {MB16} bytes in {elapsed:.2f} s; console read-back {size} bytes, sha256 {verdict} (want {want[:12]}.., got {got[:12]}..)"


def run_stall(host: str, line: str, port: int = PORT) -> str:
    """Ask for the stall test and read nothing for STALL_HOLD_S, so the console's send buffer fills."""
    with connect(host, port) as sock:
        sock.sendall(b"T" + line.encode("ascii"))
        time.sleep(STALL_HOLD_S)
        sock.settimeout(2.0)
        drained = 0
        try:
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                drained += len(chunk)
        except TimeoutError:
            pass
    return f"T{line}: held {STALL_HOLD_S:.0f} s without reading, then drained {drained} bytes"


def run_unguarded(host: str, port: int = PORT) -> str:
    """The console sends MSG_DONTWAIT chunks to a peer that is not reading; the Mac holds 6 s, then closes."""
    with connect(host, port) as sock:
        sock.sendall(b"U")
        time.sleep(STALL_HOLD_S / 2)
    return "U: held 6 s without reading, then closed; read the log for the 'unguarded sent=' line (max_send_call_us is the longest call)"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--host", default=os.environ.get("PROBE_HOST", ""))
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("command", choices=("log", "net", "send", "recv", "file", "stall1", "stall2", "stall3", "unguarded"))
    args = parser.parse_args(argv)
    if not args.host:
        parser.error("give --host or set PROBE_HOST")
    steps = {
        "send": lambda: run_send(args.host, args.port), "recv": lambda: run_recv(args.host, args.port),
        "file": lambda: run_file(args.host, args.port), "stall1": lambda: run_stall(args.host, "1", args.port),
        "stall2": lambda: run_stall(args.host, "2", args.port),
        "stall3": lambda: run_stall(args.host, "3", args.port), "unguarded": lambda: run_unguarded(args.host, args.port),
    }
    names = list(NET_ORDER) if args.command == "net" else [args.command]
    try:
        if args.command == "net":
            print(H0_NOTICE, flush=True)
        for name in names:
            if name != "log":
                print(steps[name](), flush=True)
                time.sleep(1.0)
        text = fetch_log(args.host, args.port)
        if log_is_truncated(text):
            print(LOG_FULL_NOTE)
        print(render_tables(parse_log(text)))
    except OSError as err:
        print(f"rosalina_probe: FAIL: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
