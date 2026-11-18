#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Drive the Rosalina-MCP probe server (port 4961) from the Mac and print one table per row of PLAN section 14.

The console side is rosalina-mcp/src/glue/mcp_probe.c (debug builds only). Guy picks a probe on the console's MCP
page; the probe runs with the menu shut and appends lines to /3ds-mcp/link/probe.log; the same text is served here.
One command byte per connection: H hello, L log, S console sends 4 MB, R console receives 4 MB, F console receives
16 MB into probe.bin and hashes it, T<2|3> send to a peer that stopped reading, U one unguarded MSG_DONTWAIT send.

  rosalina_probe.py --host HOST log            print the tables for everything logged so far
  rosalina_probe.py --host HOST net            run S, R, F, T2, T3 in turn, then print the H0-9 table
  rosalina_probe.py --host HOST send|recv|file|stall2|stall3|unguarded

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
STALL_HOLD_S = 12.0
ROW_RE = re.compile(r"^H\d-\d+b?$")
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


def connect(host: str, port: int) -> socket.socket:
    sock = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S)
    sock.settimeout(IO_TIMEOUT_S)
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


def run_file(host: str, port: int = PORT) -> str:
    data = pattern(MB16)
    want = hashlib.sha256(data).hexdigest()
    start = time.monotonic()
    with connect(host, port) as sock:
        sock.sendall(b"F" + data)
        sock.shutdown(socket.SHUT_WR)
        read_to_eof(sock)
    elapsed = time.monotonic() - start
    time.sleep(1.0)
    logged = [r for r in parse_log(fetch_log(host, port)) if r.words[:2] == ["net", "readback"]]
    got = logged[-1].fields.get("sha256", "") if logged else ""
    verdict = "EQUAL" if got == want else "DIFFERENT"
    return f"F: Mac sent {MB16} bytes in {elapsed:.2f} s; console read-back sha256 {verdict} (want {want[:12]}.., got {got[:12]}..)"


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
    """Only after stall2/stall3: the console makes one MSG_DONTWAIT send to a peer that is not reading."""
    with connect(host, port) as sock:
        sock.sendall(b"U")
        time.sleep(STALL_HOLD_S / 2)
    return "U: sent; read the log for 'unguarded send returned' (no such line means the call blocked)"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--host", default=os.environ.get("PROBE_HOST", ""))
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("command", choices=("log", "net", "send", "recv", "file", "stall2", "stall3", "unguarded"))
    args = parser.parse_args(argv)
    if not args.host:
        parser.error("give --host or set PROBE_HOST")
    steps = {
        "send": lambda: run_send(args.host, args.port), "recv": lambda: run_recv(args.host, args.port),
        "file": lambda: run_file(args.host, args.port), "stall2": lambda: run_stall(args.host, "2", args.port),
        "stall3": lambda: run_stall(args.host, "3", args.port), "unguarded": lambda: run_unguarded(args.host, args.port),
    }
    names = ["send", "recv", "file", "stall2", "stall3"] if args.command == "net" else [args.command]
    try:
        for name in names:
            if name != "log":
                print(steps[name](), flush=True)
                time.sleep(1.0)
        print(render_tables(parse_log(fetch_log(args.host, args.port))))
    except OSError as err:
        print(f"rosalina_probe: FAIL: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
