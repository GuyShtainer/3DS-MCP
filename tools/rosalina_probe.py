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
  rosalina_probe.py --host HOST am-retest|am-retest-2-3|am-after-boot [LOGFILE]
                                               H1a-11: tell Guy which page entry to pick, wait for it, fetch the log,
                                               print PASS / FAIL / NOT RUN per pass line (LOGFILE: a probe.log copy
                                               fetched by FTP while the server is down; no host and no wait then)
  rosalina_probe.py --host HOST net-levers [LOGFILE]
                                               H1a-12: the 8 MB sender per run (cut at 60 s) on port 4962, the gate prompt
                                               before (d0) and the stop prompt after (d), the clock triples and the rate table with the 20 % rule

  rosalina_probe.py --host HOST sense-hold|sense-cam|sense-mic|sense-motion|sense-steps|sense-light|sense-ir|sense-nfc|sense-scan|sense-cecd [LOGFILE]
                                               H1b-15 to H1b-20 (debug set h1b-sense): tell Guy which page entry to pick, wait for it,
                                               print PASS / FAIL / NOT RUN per pass line; numbers only, nothing else is kept;
                                               sense-scan also pings the link every 100 ms and reports the longest silence

The host comes from --host or the PROBE_HOST environment variable; nothing is stored. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import socket
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

PORT = 4961
MB4 = 4 * 1024 * 1024
MB16 = 16 * 1024 * 1024
CONNECT_TIMEOUT_S = 5.0
IO_TIMEOUT_S = 60.0
FILE_TIMEOUT_S = 180.0  # F: after the last byte the console still finishes the SD write, reads 16 MB back and hashes it
STALL_HOLD_S = 12.0
ROW_RE = re.compile(r"^H\d[a-z]?-\d+b?$")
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


# ---------------------------------------------------------------------------------------------------------------
# H1a probes (PLAN section 12.1, M1s-2; rows H1a-9, H1a-11, H1a-12). ONE TABLE of log-line patterns, copied from the
# format strings of rosalina-mcp/src/glue/mcp_probe.c (the C source wins over PROBE-LOG-FORMAT.md). Each regex matches
# one whole line; named groups are the fields. A line that matches nothing is ignored, so a renamed line shows as
# NOT RUN, never as a false PASS.
# ---------------------------------------------------------------------------------------------------------------
HEX = r"0x[0-9a-fA-F]+"
NL = "H1a-12 net-levers"
PATTERNS: dict[str, re.Pattern[str]] = {
    # any probe: "<row> probe <name> start" / "... done" (McpProbe_ThreadMain)
    "marker": re.compile(r"^(?P<row>H\d[a-z]?-\d+b?) probe (?P<name>\S+) (?P<edge>start|done)\b"),
    # H1a-11, the AM re-test. am_init: amInit's code; am_cannot: the CIA is missing; am_read: the read set
    # (T is 1, 0 or -1 when its read failed); am_step: one AM call (tag p1, p2, p3a, p3b, boot) and its result;
    # am_second: part 3's measurement; am_p2_result: part 2's install code; am_refused / am_stop: the refusals
    "am_init": re.compile(rf"^H1a-11 am (?P<probe>\S+) amInit res=(?P<res>{HEX})"),
    "am_cannot": re.compile(r"^H1a-11 am (?P<probe>\S+) cannot run: (?P<why>.*)$"),
    "am_read": re.compile(rf"^H1a-11 am reads when=(?P<when>\w+) pending=(?P<pending>\d+) pend_res=(?P<pend_res>{HEX}) "
                          rf"title_pending=(?P<title_pending>-?\d+) tickets=(?P<tickets>\d+) tk_res=(?P<tk_res>{HEX}) "
                          rf"title_ticket=(?P<title_ticket>-?\d+) tkl_res=(?P<tkl_res>{HEX}) installed=(?P<installed>-?\d+) "
                          rf"tl_res=(?P<tl_res>{HEX})"),
    "am_step": re.compile(rf"^H1a-11 am (?P<tag>\w+) step=(?P<step>\w+) res=(?P<res>{HEX})(?: invalid_state=(?P<inv>[01]))?"),
    "am_second": re.compile(rf"^H1a-11 am p3 second_start res=(?P<res>{HEX})"),
    "am_p2_result": re.compile(rf"^H1a-11 am p2 result install=(?P<res>{HEX})"),
    "am_refused": re.compile(r"^H1a-11 am refused why=(?P<why>[^:\s]+)"),
    "am_stop": re.compile(rf"^H1a-11 am stop part=1 why=(?P<why>\w+) res=(?P<res>{HEX}) invalid_state=(?P<inv>[01])"),
    "am_p3_refused": re.compile(r"^H1a-11 am p3 AM refused before the test\b"),
    # H1a-12, net-levers. run: one 8 MB run; run_failed: a run that did not happen; run_detail: its codes;
    # step_skipped / sess2_dead: a step that did not run; clock: the svcGetSystemInfo(0x10001, 0..2) triple;
    # arena_kept: the arena that was kept; gate: the (d0) gate; sess2: the second soc:U session of step (d)
    "net_run": re.compile(rf"^{NL} run step=(?P<step>\w+) n=(?P<run>\d+) bytes=(?P<bytes>\d+) ms=(?P<ms>\d+) kibps=(?P<kibps>\d+) "
                          r"recv=(?P<recv>\d+) dropped=(?P<dropped>\d+) cut=(?P<cut>[01])"),
    "net_run_failed": re.compile(rf"^{NL} run step=(?P<step>\w+) n=(?P<run>\d+) failed (?P<why>.*)$"),
    "net_run_detail": re.compile(rf"^{NL} run_detail step=(?P<step>\w+) n=(?P<run>\d+) recv_rc=(?P<recv_rc>-?\d+) "
                                 rf"write_res=(?P<write_res>{HEX}) .*\bsess2_err=(?P<sess2_err>-?\d+)"),
    "net_step_skipped": re.compile(rf"^{NL} step=(?P<step>\w+) skipped: (?P<why>.*)$"),
    "net_sess2_dead": re.compile(rf"^{NL} step=(?P<step>\w+): (?P<why>the second session did not open.*)$"),
    "net_clock": re.compile(rf"^{NL} clock when=(?P<when>\w+) clk=(?P<s0>-?\d+) higher=(?P<s1>-?\d+) l2=(?P<s2>-?\d+) res=(?P<res>{HEX})"),
    "net_triple_equal": re.compile(rf"^{NL} clock triple_equal=(?P<equal>[01])"),
    "net_clock_restore_skipped": re.compile(rf"^{NL} clock restore skipped: (?P<why>.*)$"),
    "net_arena_map": re.compile(rf"^{NL} arena map addr=(?P<addr>{HEX}) size=(?P<size>{HEX}) res=(?P<res>{HEX}) got=(?P<got>{HEX})"),
    "net_arena_refused": re.compile(rf"^{NL} arena size=(?P<size>{HEX}) refused_by_floor"),
    "net_arena_kept": re.compile(rf"^{NL} arena kept=(?P<kept>{HEX}) big=(?P<big>[01])"),
    "net_gate": re.compile(rf"^{NL} gate step=(?P<step>\w+) go=(?P<go>[01]) menu_shut=(?P<shut>[01]) soc_refs=(?P<refs>-?\d+) "
                           r"soc_enabled=(?P<enabled>[01]) buffers_set_socket_alive=(?P<alive>[01])"),
    "net_sess2": re.compile(rf"^{NL} sess2 srvGetServiceHandle res=(?P<res>{HEX}) handle=(?P<handle>[01])"),
    # H1a-9: the H0-6 mem line, taken by probe `mem` (free SYSTEM bytes: SYS free=; the first APP/SYS/BASE words)
    "mem": re.compile(r"^H0-6 mem when=(?P<when>\w+) .*\bSYS free=(?P<sys_free>\d+)\b"),
}
# The console's receive protocol (mcp_probe.c nl_accept, nl_run_go, nl_gate): the Mac sends NO command byte. Per run it
# connects to NET_PORT (retrying: a listener exists only while the console waits for that connection), reads the text
# line `NL1 step=<name> run=<n> go\n`, then sends the 8 MB. The gate before step d0 is a connection of its own: the
# console sends `NL1 gate=d0\n`, and the Mac sends one byte (GATE_GO) when Guy is done.
GO_LINE = re.compile(r"^NL1 step=(?P<step>\w+) run=(?P<run>\d+) go$")
GATE_LINE = re.compile(r"^NL1 gate=(?P<step>\w+)$")
GATE_GO = b"g"
NET_PORT = 4962  # NL_PORT: the probe's own port; the 4961 server is paused while net-levers runs
MB8 = 8 * 1024 * 1024
RUN_CUT_S = 60.0
SEND_CHUNK = 64 * 1024
NET_STEPS = ("a0", "a", "b", "c", "d0", "d")
NET_RUNS_PER_STEP = 2
NET_REFERENCE = {"b": "a", "c": "b", "d": "d0"}  # the 20 % rule's comparison, row H1a-12
AS_BUILT_STEPS = ("c", "d0", "d")  # measured over (b) as built, whether or not (b) is kept
KEEP_GAIN = 1.20
H0_KIBPS = {"a0": 44, "d0": 29}  # H0-9's rates, for the two comparisons the row names
PASS, FAIL, NOT_RUN = "PASS", "FAIL", "NOT RUN"
PICK_WAIT_S = 600.0
POLL_S = 3.0

Check = tuple[str, str, str]  # (pass line, PASS / FAIL / NOT RUN, detail)


def scan(text: str) -> list[tuple[str, dict[str, str]]]:
    """Every line that matches a PATTERNS entry, in order, as (pattern name, its named groups)."""
    found: list[tuple[str, dict[str, str]]] = []
    for line in text.splitlines():
        for name, pat in PATTERNS.items():
            match = pat.match(line.strip())
            if match:
                found.append((name, match.groupdict()))
                break
    return found


def count_markers(text: str, probe: str, edge: str) -> int:
    """How many `probe <name> start|done` lines the log has."""
    return sum(1 for n, g in scan(text) if n == "marker" and g["name"] == probe and g["edge"] == edge)


def last_run(text: str, probe: str) -> str:
    """The log text from the last `probe <name> start` line to the end (the whole text if there is none)."""
    lines = text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        match = PATTERNS["marker"].match(lines[index].strip())
        if match and match["name"] == probe and match["edge"] == "start":
            return "\n".join(lines[index:])
    return text


def is_ok(code: str) -> bool:
    return int(code, 16) == 0


def pick_then_wait(fetch: Callable[[], str], probe: str, say: Callable[[str], None], page_entry: str, *,
                   timeout_s: float = PICK_WAIT_S, poll_s: float = POLL_S, sleep: Callable[[float], None] = time.sleep,
                   clock: Callable[[], float] = time.monotonic) -> str:
    """Tell Guy which page entry to pick, then wait until the log shows that probe done; returns the log text.
    A fetch that fails (the server is not up yet) is retried. Raises TimeoutError when the probe never finishes."""
    try:
        before = count_markers(fetch(), probe, "done")
    except OSError:
        before = 0
    say(f"Pick '{page_entry}' on the console's MCP page now (one probe at a time); waiting for it to finish.")
    deadline = clock() + timeout_s
    while clock() < deadline:
        try:
            text = fetch()
        except OSError:
            text = ""
        if count_markers(text, probe, "done") > before:
            return text
        sleep(poll_s)
    raise TimeoutError(f"probe {probe} did not finish in {timeout_s:.0f} s; if the 4961 server is down, have the main loop "
                       "fetch /3ds-mcp/link/probe.log by FTP and pass it as LOGFILE")


Events = list[tuple[str, dict[str, str]]]
READ_RES = ("pend_res", "tk_res", "tkl_res", "tl_res")


def _reads(events: Events) -> dict[str, dict[str, str]]:
    return {g["when"]: g for n, g in events if n == "am_read"}


def _calls(events: Events, prefix: str) -> dict[str, str]:
    """`am <tag> step=<S> res=R` lines as {"<tag>_<S>": R}; prefix filters by tag (p1, p2, p3a, p3b, boot)."""
    return {f"{g['tag']}_{g['step']}": g["res"] for n, g in events if n == "am_step" and g["tag"].startswith(prefix)}


def _count_check(name: str, got: dict[str, str] | None, baseline: str | None, extra: str = "") -> Check:
    """No pending title (title_pending=0) and the ticket count as at the start; a read that failed is a FAIL."""
    if got is None or baseline is None:
        return name, NOT_RUN, "reads missing"
    detail = f"title_pending={got['title_pending']} tickets={got['tickets']} (at start {baseline})"
    failed = [f"{k}={got[k]}" for k in READ_RES if not is_ok(got[k])]
    if failed:
        return name, FAIL, "a read failed: " + ", ".join(failed)
    return name, PASS if got["title_pending"] == "0" and got["tickets"] == baseline else FAIL, detail + extra


def judge_am(text: str, entry: str) -> list[Check]:
    """The pass lines of row H1a-11 for one page entry (am-retest, am-retest-2-3 or am-after-boot), from the log text."""
    seg = last_run(text, entry)
    events = scan(seg)
    reads = _reads(events)
    refused = [g["why"] for n, g in events if n == "am_refused"]
    stops = [g["why"] + f" res={g['res']} invalid_state={g['inv']}" for n, g in events if n == "am_stop"]
    if entry == "am-after-boot":
        return _judge_after_boot(text, events, reads)
    broken = [f"amInit res={g['res']}" for n, g in events if n == "am_init" and not is_ok(g["res"])]
    broken += [g["why"] for n, g in events if n == "am_cannot"]
    if refused or broken:
        return [("probe ran (no refusal)", FAIL, ("refused: " + refused[0]) if refused else ("cannot run: " + broken[0]))]
    checks: list[Check] = [("probe ran (no refusal)", PASS if reads else NOT_RUN, "" if reads else "no H1a-11 reads in the log")]
    base = reads.get("p1_start", {}).get("tickets")
    stopped = bool(stops)
    if entry == "am-retest":
        checks.append(_part1(events, reads, base, stops))
    if entry == "am-retest-2-3" or base is None:
        base = reads.get("p2_start", {}).get("tickets", base)
    checks.append(_part2(events, reads, base, stopped))
    checks.append(_part3(events, stopped))
    return checks


def _part1(events: Events, reads: dict[str, dict[str, str]], base: str | None, stops: list[str]) -> Check:
    name = "part 1: start, write, cancel OK; no pending title; ticket count as at start (before clean-up)"
    calls = _calls(events, "p1")
    needed = ("p1_start", "p1_write16k", "p1_cancel")
    bad = [f"{c}={calls[c]}" for c in needed if c in calls and not is_ok(calls[c])]
    if bad:
        return name, FAIL, "refused: " + ", ".join(bad) + (" | stop rule: " + stops[0] if stops else "")
    if any(c not in calls for c in needed):
        return name, (FAIL if stops else NOT_RUN), ("stop rule: " + stops[0]) if stops else "part 1 calls not in the log"
    got = reads.get("p1_after_cancel")
    note = ""
    if got is not None and got["title_ticket"] == "1":
        note = "; a ticket was left (recorded: the step-6 ticket rule of section 7.2 has work to do)"
    return _count_check(name, got, base, note)


def _part2(events: Events, reads: dict[str, dict[str, str]], base: str | None, stopped: bool) -> Check:
    name = "part 2: title appears then is gone; no pending title; ticket count as at start"
    calls = _calls(events, "p2")
    results = [g["res"] for n, g in events if n == "am_p2_result"]
    if not calls and not results:
        return name, NOT_RUN, "stopped before part 2 (stop rule)" if stopped else "part 2 not in the log"
    bad = [f"{c}={r}" for c, r in calls.items() if not is_ok(r) and c != "p2_title_db"]
    if results and not is_ok(results[-1]):
        bad.insert(0, f"install={results[-1]}")
    if bad:
        return name, FAIL, "failed calls: " + ", ".join(bad) + " (a part 2 failure in a clean boot cuts M7, section 7.1)"
    installed = reads.get("p2_after_install", {}).get("installed")
    deleted = reads.get("p2_after_delete")
    if installed != "1" or deleted is None or deleted["installed"] != "0" or base is None:
        return name, (FAIL if installed else NOT_RUN), f"installed after install={installed} after delete={deleted['installed'] if deleted else None}"
    return _count_check(name, deleted, base, f"; title present {installed} then {deleted['installed']}")


def _part3(events: Events, stopped: bool) -> Check:
    name = "part 3: the second start's code recorded (OK or InvalidState)"
    if any(n == "am_p3_refused" for n, _ in events):
        return name, PASS, "recorded: AM refused before the test"
    second = [g["res"] for n, g in events if n == "am_second"]
    if second:
        return name, PASS, f"second start answered {second[0]}" + (" (OK)" if is_ok(second[0]) else " (refused: AM locked until a reboot, section 7.2 am_refused)")
    return name, NOT_RUN, "stopped before part 3" if stopped else "part 3 not in the log"


def _judge_after_boot(text: str, events: Events, reads: dict[str, dict[str, str]]) -> list[Check]:
    earlier = _reads(scan(text))
    base = earlier.get("p1_start", earlier.get("p2_start", {})).get("tickets")
    first = reads.get("boot_start")
    name = "after boot: no pending title; ticket count as at start (read before the removal)"
    if first is None:
        checks: list[Check] = [(name, NOT_RUN, "no after-boot read in the log")]
    elif base is None:
        checks = [(name, NOT_RUN, f"title_pending={first['title_pending']} tickets={first['tickets']}; no p1_start or p2_start read of an am-retest in this log to compare with")]
    else:
        checks = [_count_check(name, first, base)]
    removals = _calls(events, "boot")
    checks.append(("removals recorded with their codes", PASS if "boot_end" in reads else NOT_RUN,
                   ("title installed: refused, nothing deleted; " if "am boot step=refused installed=1" in text else "")
                   + (", ".join(f"{c}={r}" for c, r in removals.items()) or "none needed")))
    checks.append(judge_h1a9(text))
    return checks


def judge_h1a9(text: str) -> Check:
    """Row H1a-9: free SYSTEM bytes recorded (the dual-emulator half is the probe `mem` line in the SD log)."""
    name = "H1a-9: free SYSTEM bytes recorded by probe mem"
    mems = [g for n, g in scan(text) if n == "mem"]
    if not mems:
        return name, NOT_RUN, "no H0-6 mem line in the log"
    return name, PASS, "; ".join(f"{m['when']}: sys.free={m['sys_free']}" for m in mems)


def net_rates(events: Events) -> dict[str, list[int]]:
    """step -> the KiB/s of its runs, in log order (the last two runs of a step if it was logged twice)."""
    rates: dict[str, list[int]] = {}
    for n, g in events:
        if n == "net_run":
            rates.setdefault(g["step"], []).append(int(g["kibps"]))
    return {step: runs[-NET_RUNS_PER_STEP:] for step, runs in rates.items()}


def net_table(rates: dict[str, list[int]]) -> str:
    """The rate table with the 20 % rule: a lever is kept only if both its runs beat the mean of the step before it by
    20 % or more ((b) over (a), (c) over (b), (d) over (d0)). (c), (d0) and (d) are marked 'over (b) as built'."""
    out = ["step  run1  run2  mean  vs      rule (20 %)", ]
    for step in NET_STEPS:
        runs = rates.get(step, [])
        cells = [str(runs[i]) if i < len(runs) else "-" for i in range(NET_RUNS_PER_STEP)]
        mean = f"{sum(runs) / len(runs):.0f}" if runs else "-"
        ref = NET_REFERENCE.get(step)
        verdict = ""
        if ref:
            base = rates.get(ref, [])
            if len(runs) == NET_RUNS_PER_STEP and base:
                limit = KEEP_GAIN * sum(base) / len(base)
                verdict = "KEEP" if all(r >= limit for r in runs) else "not kept"
            else:
                verdict = "NOT RUN"
            verdict += f" (vs ({ref}) mean {sum(base) / len(base):.0f})" if base else ""
        extra = f" over (b) as built" if step in AS_BUILT_STEPS else ""
        h0 = f" [H0-9: {H0_KIBPS[step]} KiB/s]" if step in H0_KIBPS else ""
        out.append(f"({step:<2}) {cells[0]:>5} {cells[1]:>5} {mean:>5}  {verdict}{extra}{h0}".rstrip())
    return "\n".join(out)


def judge_net(text: str) -> list[Check]:
    """The pass lines of row H1a-12 from the log text of one net-levers run."""
    events = scan(last_run(text, "net-levers"))
    rates = net_rates(events)
    failed = {g["step"]: g["why"] for n, g in events if n == "net_run_failed"}
    failed.update({g["step"]: g["why"] for n, g in events if n == "net_sess2_dead"})
    skipped = {g["step"]: g["why"] for n, g in events if n == "net_step_skipped"}
    if not events:
        return [("net-levers ran", NOT_RUN, "no H1a-12 lines in the log")]
    missing = [s for s in NET_STEPS if len(rates.get(s, [])) < NET_RUNS_PER_STEP and s not in failed and s not in skipped]
    checks: list[Check] = [("every rate recorded (a failed or skipped step has its code or reason)", FAIL if missing else PASS,
                            ("no rate and no code for: " + ", ".join(missing)) if missing else
                            ", ".join(f"({s}) " + ("/".join(map(str, rates[s])) if s in rates else f"{failed.get(s) or skipped.get(s)}") for s in NET_STEPS) + " KiB/s")]
    kept = [g for n, g in events if n == "net_arena_kept"]
    maps = [g for n, g in events if n == "net_arena_map"]
    if kept:
        checks.append(("512 KB arena mapping recorded (else the 256 KB fallback)", PASS,
                       f"kept={kept[0]['kept']} big={kept[0]['big']}" + (f" map res={maps[0]['res']}" if maps else "")))
    else:
        refused = any(n == "net_arena_refused" for n, _ in events)
        checks.append(("512 KB arena mapping recorded (else the 256 KB fallback)", FAIL if refused else NOT_RUN,
                       "both sizes refused by the floor" if refused else "no arena line"))
    clocks = {g["when"]: (g["s0"], g["s1"], g["s2"]) for n, g in events if n == "net_clock"}
    equal = [g["equal"] for n, g in events if n == "net_triple_equal"]
    name = "clock triples before (c) and after its restore are equal"
    if "c" in skipped:
        checks.append((name, NOT_RUN, "step (c) skipped: " + skipped["c"]))
    elif "before_c" in clocks and "after_restore" in clocks:
        same = clocks["before_c"] == clocks["after_restore"] and equal[-1:] != ["0"]
        checks.append((name, PASS if same else FAIL, f"before {clocks['before_c']} after {clocks['after_restore']}"))
    else:
        why = next((g["why"] for n, g in events if n == "net_clock_restore_skipped"), "triples not both in the log")
        checks.append((name, NOT_RUN, why))
    gates = [g for n, g in events if n == "net_gate" and g["step"] == "d0"]
    d0_ok = bool(gates) and gates[0]["go"] == "1" and gates[0]["shut"] == "1" and gates[0]["alive"] == "1"
    checks.append(("(d0): input and the debugger both start with the buffers set", PASS if d0_ok else (FAIL if gates else NOT_RUN),
                   f"go={gates[0]['go']} menu_shut={gates[0]['shut']} soc_refs={gates[0]['refs']} buffers_set_socket_alive={gates[0]['alive']}"
                   if gates else skipped.get("d0", "no d0 gate line")))
    second = [g for n, g in events if n == "net_sess2"]
    d_err = [g["sess2_err"] for n, g in events if n == "net_run_detail" and g["step"] == "d"]
    works = bool(second) and is_ok(second[0]["res"]) and second[0]["handle"] == "1" and bool(d_err) and all(e == "0" for e in d_err)
    detail = ""
    if second:
        detail = f"res={second[0]['res']} handle={second[0]['handle']} sess2_err={'/'.join(d_err) or '-'}" + (" (works)" if works else " (lever dead)")
    checks.append(("(d): the second session works, or its code is recorded", PASS if second else NOT_RUN, detail or "no sess2 line"))
    return checks


def format_checks(title: str, checks: list[Check]) -> str:
    return "\n".join([f"== {title}"] + [f"{verdict:<7} {name}" + (f": {detail}" if detail else "") for name, verdict, detail in checks])


def connect_retry(host: str, port: int, wait_s: float, sleep: Callable[[float], None] = time.sleep,
                  clock: Callable[[], float] = time.monotonic) -> socket.socket:
    """connect(), retried once a second for up to wait_s (the probe listens only while it waits for that connection)."""
    deadline = clock() + wait_s
    while True:
        try:
            return connect(host, port, 2.0)
        except OSError:
            if clock() >= deadline:
                raise
            sleep(1.0)


def read_line(sock: socket.socket, limit: int = 96) -> str:
    """One text line from the console (up to the newline, which is dropped); stops at EOF or the limit."""
    data = b""
    while len(data) < limit:
        byte = sock.recv(1)
        if not byte or byte == b"\n":
            break
        data += byte
    return data.decode("ascii", errors="replace")


def send_run(sock: socket.socket, cut_s: float = RUN_CUT_S, total: int = MB8, clock: Callable[[], float] = time.monotonic) -> tuple[int, float, bool]:
    """Send up to `total` pattern bytes (no command byte: the console already said `go`); stop at the cut or when the
    console closes the connection. Returns (bytes sent, seconds, cut_hit). The console counts only what it wrote to the
    SD by its own 60 s mark; this side only keeps its send honest."""
    data = pattern(total)
    start = clock()
    sock.settimeout(1.0)
    sent = 0
    cut = False
    while sent < total:
        if clock() - start >= cut_s:
            cut = True
            break
        try:
            sent += sock.send(data[sent:sent + SEND_CHUNK])
        except TimeoutError:
            continue
        except OSError:  # the console closed at its own 60 s mark
            break
    return sent, clock() - start, cut


def net_connection(host: str, port: int, cut_s: float, connect_wait_s: float, ask: Callable[[str], str]) -> tuple[str, str, int, str]:
    """One connection, led by the console: connect (waiting for the probe's listener), read its first line and branch.
    `NL1 gate=<step>`: have Guy start input and the debugger, send GATE_GO. `NL1 step=<name> run=<n> go`: send the run.
    Returns (kind, step, run, result line); kind is "gate", "run", "error" (a connection with no usable first line) or "noconn"
    (the console is no longer listening); step "" and run 0 for the last two."""
    try:
        sock = connect_retry(host, port, connect_wait_s)
    except OSError as err:
        return "noconn", "", 0, f"no connection ({err})"
    with sock:
        sock.settimeout(IO_TIMEOUT_S)
        try:
            line = read_line(sock)
        except OSError as err:
            return "error", "", 0, f"no first line ({err})"
        gate = GATE_LINE.match(line)
        if gate:
            ask("Open the Rosalina menu, start input and the debugger, close the menu, then press Enter here.")
            sock.sendall(GATE_GO)
            return "gate", gate["step"], 0, "gate passed"
        match = GO_LINE.match(line)
        if not match:
            return "error", "", 0, f"unexpected first line {line!r} (wanted 'NL1 step=<name> run=<n> go' or 'NL1 gate=<step>')"
        sent, secs, cut = send_run(sock, cut_s)
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
    return "run", match["step"], int(match["run"]), f"sent {sent} bytes in {secs:.1f} s" + (" (cut)" if cut else "")


def drive_net_levers(host: str, port: int, say: Callable[[str], None], ask: Callable[[str], str], *, cut_s: float = RUN_CUT_S,
                     connect_wait_s: float = 130.0, skip: tuple[str, ...] = (), pick_timeout_s: float = PICK_WAIT_S,
                     poll_s: float = POLL_S, sleep: Callable[[float], None] = time.sleep, log_port: int = PORT,
                     neutral: Callable[[], None] | None = None) -> str:
    """H1a-12 driver: the probe pauses the 4961 server while it runs, so it is driven from its own port 4962 and the log
    is fetched from 4961 afterwards. The console leads: each connection's first line says whether it is a gate or which
    step and run it is, so a step the console skips (for example (c) when an app runs) cannot desync the Mac.
    `skip` is only a warning now. The first connection (retried until Guy has picked net-levers) is run 1 of (a0)."""
    try:
        before = count_markers(fetch_log(host, log_port), "net-levers", "done")
    except OSError:
        before = 0
    if skip:
        say("--skip is ignored: the console decides which steps to run (" + ",".join(skip) + ")")
    say("Pick 'net-levers' on the console's MCP page at HOME, no app running; waiting for it to start.")
    wait = pick_timeout_s
    gate_passed = False
    for _ in range(len(NET_STEPS) * NET_RUNS_PER_STEP + 1):  # a bound: every run plus the gate
        kind, step, run, result = net_connection(host, port, cut_s, wait, ask)
        wait = connect_wait_s
        say((f"({step}) run {run}: " if kind == "run" else f"gate ({step}): " if kind == "gate" else "") + result)
        gate_passed = gate_passed or kind == "gate"
        if kind == "noconn":  # the only break: the console is no longer listening; an "error" is reported and the loop goes on
            break
        if kind == "run" and step == "d" and run >= NET_RUNS_PER_STEP:
            break
    if gate_passed:  # input and the debugger are on: always ask for the stop before leaving the loop
        try:
            if neutral is not None:
                neutral()  # PLAN 4.3: three neutral packets, the wait, and only then the line that turns input off
        finally:
            ask("Stop input and the debugger now (menu), then press Enter here.")
    deadline = time.monotonic() + 180.0
    while time.monotonic() < deadline:
        try:
            text = fetch_log(host, log_port)
            if count_markers(text, "net-levers", "done") > before:
                return text
        except OSError:
            pass
        sleep(poll_s)
    raise TimeoutError("net-levers did not finish; read the log copy from the card")


def neutral_sender(host: str, say: Callable[[str], None]) -> Callable[[], None]:
    """The neutral step of PLAN 4.3 for this host (the project's own packet builder; imported late so the rest of the
    tool stays standard-library only). A failure is said, never raised: the stop prompt must still come."""
    def send() -> None:
        try:
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            from threeds_mcp.config import ir_port
            from threeds_mcp.ir import send_neutral_udp

            sent = send_neutral_udp(host, ir_port(host))
            say(f"neutral step done ({sent} packets, 50 ms waited); now turn input off")
        except (ImportError, OSError) as err:
            say(f"neutral step FAILED ({err}); run `3ds-mcp neutral` before you turn input off")
    return send


def report_net(text: str) -> str:
    events = scan(last_run(text, "net-levers"))
    return "\n".join([net_table(net_rates(events)), "", format_checks("H1a-12 pass lines", judge_net(text)),
                      "(c), (d0) and (d) were measured over (b) as built, whether or not (b) is kept."])


AM_ENTRIES = {"am-retest": "H1a-11 part 1 to 3", "am-retest-2-3": "H1a-11 parts 2 and 3", "am-after-boot": "H1a-11 after boot"}


def run_h1a(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """The am-* and net-levers commands: a LOGFILE only judges; a host waits for Guy's pick and fetches the log."""
    try:
        if args.logfile:
            text = open(args.logfile, encoding="utf-8", errors="replace").read()
        elif not args.host:
            parser.error("give --host, set PROBE_HOST, or pass a LOGFILE")
        elif args.command == "net-levers":
            text = drive_net_levers(args.host, NET_PORT, print, input, cut_s=args.cut, log_port=args.port,
                                    skip=tuple(s for s in args.skip.split(",") if s), neutral=neutral_sender(args.host, print))
        else:
            text = pick_then_wait(lambda: fetch_log(args.host, args.port), args.command, print, args.command)
    except (OSError, TimeoutError) as err:
        print(f"rosalina_probe: FAIL: {err}", file=sys.stderr)
        return 1
    if log_is_truncated(text):
        print(LOG_FULL_NOTE)
    if args.command == "net-levers":
        print(report_net(text))
    else:
        print(format_checks(f"{AM_ENTRIES[args.command]} pass lines", judge_am(text, args.command)))
    return 0


# ---- SN-1: the sensor probes (rows H1b-15 to H1b-20; SENSORS.md 25.9a). Debug set h1b-sense only. ----
# The console writes numbers and codes only; this side refuses to judge a line that holds anything else, so a name, a
# picture byte or a tag field in a log is a FAIL, not a result. Nothing here keeps a picture, a sound or a count of steps.
SENSE_ENTRIES = {
    "sense-hold": "H1b-15", "sense-cam": "H1b-16", "sense-mic": "H1b-17", "sense-motion": "H1b-17", "sense-steps": "H1b-18",
    "sense-light": "H1b-18", "sense-ir": "H1b-18", "sense-nfc": "H1b-19", "sense-scan": "H1b-20", "sense-cecd": "H1b-20",
}
SENSE_VALUE = r"(?:-?\d{1,10}|0x[0-9a-fA-F]{1,8})"
SENSE_LINE_RE = re.compile(
    rf"^(?P<row>H1b-\d+) (?P<name>sense-[a-z]+) (?P<kind>[A-Za-z0-9-]+)(?P<fields>(?: [a-z0-9_]+={SENSE_VALUE})*)$")
SENSE_KEYS = frozenset((
    "accel_changes", "accel_per_s", "accel_still", "accel_was_on", "act", "act_ms", "after", "amiibo", "bad",
    "before", "bit", "blk", "boxes", "busy1", "busy2", "bytes", "cache_same", "cam", "canary", "class",
    "detail", "dis_accel", "dis_gyro", "en_accel", "en_gyro", "entries", "first", "flush", "free_kb", "getpow", "got",
    "gyro_changes", "gyro_per_s", "gyro_still", "gyro_was_on", "hid_mem", "hist", "hist_nonzero", "holder",
    "home_idle", "i", "init", "kept", "layout_verified", "load", "lux_max_x100", "lux_min_x100", "lux_x100", "map",
    "mean_first_x100", "mean_last_x100", "moved", "ms", "nonzero", "ok", "open", "opened", "p", "pages", "pages_ok",
    "peak", "polls", "powback", "prot", "rate_hz", "read", "reads", "recv", "recv_port", "reliable", "res", "rms",
    "samples", "sampling_after_stop", "sampling_before_stop", "scan", "sent", "setpow", "settle", "signaled", "size",
    "start", "steal", "stop", "sum", "tag_seen", "title_known", "total", "total_nonzero", "tries", "unmap", "up", "verdict",
    "wait", "was_power",
))
PING_INTERVAL_S = 0.1
SCAN_SILENCE_LIMIT_S = 2.0  # H1b-20 (b): the link's longest silence during the scan must stay under this


def sense_number(text: str) -> int:
    return int(text, 16) if text.startswith("0x") else int(text)


def sense_lines(text: str, name: str) -> tuple[list[tuple[str, dict[str, int]]], list[str]]:
    """The result lines of one sense probe as (kind, {key: number}), and the lines of that probe that break the
    numbers-only rule (a field whose value is not a number, a repeated key, a key the console's writer does not use). Plain word lines (end, skipped) are neither."""
    records: list[tuple[str, dict[str, int]]] = []
    bad: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        tokens = line.split()
        if len(tokens) < 2 or not ROW_RE.match(tokens[0]) or tokens[1] != name:
            continue
        if "=" not in line:
            continue
        match = SENSE_LINE_RE.match(line)
        if not match:
            bad.append(line[:60])
            continue
        values: dict[str, int] = {}
        repeated = False
        for field_text in match["fields"].split():
            key, _, value = field_text.partition("=")
            repeated = repeated or key in values or key not in SENSE_KEYS  # a key the console never writes is a leak, too
            values[key] = sense_number(value)
        if repeated:
            bad.append(line[:60])
            continue
        records.append((match["kind"], values))
    return records, bad


def _kinds(records: list[tuple[str, dict[str, int]]], kind: str) -> list[dict[str, int]]:
    return [v for k, v in records if k == kind]


def _text_has(text: str, name: str, word: str) -> bool:
    return any(len(t) > 2 and t[1] == name and word in line for line in text.splitlines() for t in [line.split()])


def judge_sense(name: str, text: str, silence_s: float | None = None, silence_note: str = "") -> list[Check]:
    """PASS / FAIL / NOT RUN per pass line of the named sense probe, from its log text (the last run only)."""
    checks: list[Check] = []
    run = last_run(text, name)
    records, bad = sense_lines(run, name)
    done = count_markers(run, name, "done") > 0
    checks.append(("the probe ran to its done line", PASS if done else FAIL, "" if done else "no done line"))
    checks.append(("every result line holds numbers only", PASS if not bad else FAIL, "; ".join(bad[:2])))
    skipped = _text_has(run, name, "skipped")
    arenas = _kinds(records, "arena")
    frees = _kinds(records, "arena-free")
    if arenas and any(a.get("up") == 1 for a in arenas):
        freed = bool(frees) and all(f["res"] == 0 for f in frees)
        checks.append(("the arena was zeroed and given back", PASS if freed else FAIL,
                       "" if freed else "no arena_free line, or its code is not 0"))
    judge = {
        "sense-hold": _judge_hold, "sense-cam": _judge_cam, "sense-mic": _judge_mic, "sense-motion": _judge_motion,
        "sense-steps": _judge_steps, "sense-light": _judge_light, "sense-ir": _judge_ir, "sense-nfc": _judge_nfc,
        "sense-scan": _judge_scan, "sense-cecd": _judge_cecd,
    }[name]
    checks.extend(judge(records, skipped))
    if name == "sense-scan":
        # (b) needs a scan that was really sent (review S7): with sent=0, or no result line, there is nothing to measure
        sent = [r.get("sent") for k, r in records if k == "result"]
        if not sent or sent[0] != 1:
            checks.append(("(b) the link's longest silence during the scan", NOT_RUN, "no scan sent"))
        elif silence_note:
            checks.append(("(b) the link's longest silence during the scan", NOT_RUN, silence_note))
        elif silence_s is None:
            checks.append(("(b) the link's longest silence during the scan", NOT_RUN, "no ping record (run with a host)"))
        else:
            ok = silence_s < SCAN_SILENCE_LIMIT_S
            checks.append(("(b) the link's longest silence during the scan is under 2 s", PASS if ok else FAIL, f"{silence_s:.2f} s"))
    return checks


def _judge_hold(records: list[tuple[str, dict[str, int]]], skipped: bool) -> list[Check]:
    ports, fills = _kinds(records, "port"), _kinds(records, "fill")
    canary = _kinds(records, "canary-end")
    test = _kinds(records, "arena-test")
    held = [f"p{p['p']}:v{p['verdict']}:0x{p['detail']:x}" for p in ports if p["verdict"] != 0]
    return [
        ("(b) the steal-detect code and verdict of each of the five ports", PASS if len(ports) == 5 else FAIL,
         "held: " + (", ".join(held) or "none")),
        ("(a) the session count of each port (the open that ends the count)", PASS if len(fills) == 5 else FAIL,
         " ".join(f"p{f['p']}={f['opened']}@0x{f['res']:x}" for f in fills)),
        ("(f) the canary: fs:USER found and a fresh session found", PASS if canary and canary[0]["reliable"] == 1 else FAIL,
         f"detail=0x{canary[0]['detail']:x}" if canary else "no canary_result"),
        ("(e) the arena: every page wrote and read back", PASS if test and test[0]["pages_ok"] == test[0]["pages"] else FAIL, ""),
    ]


def _judge_cam(records: list[tuple[str, dict[str, int]]], skipped: bool) -> list[Check]:
    if skipped:
        check = _kinds(records, "check")
        return [("the cameras ran", NOT_RUN, f"holder=0x{check[0]['holder']:x} canary=0x{check[0]['canary']:x}" if check else "")]
    shots, frames = _kinds(records, "shot"), _kinds(records, "frames")
    out: list[Check] = [("(a/b) one QVGA run per camera and the pair", PASS if len(frames) == 4 else FAIL, f"{len(frames)} of 4")]
    for shot, fr in zip(shots, frames):
        ok = fr["got"] == 8 and fr["bytes"] == 153600
        out.append((f"camera {shot['cam']}: 8 frames of 153600 bytes", PASS if ok else FAIL,
                    f"port1_busy={shot['busy1']} port2_busy={shot['busy2']} settle={fr['settle']} act_ms={shot['act_ms']} "
                    f"cache_same={fr['cache_same']}"))
    return out


def _judge_mic(records: list[tuple[str, dict[str, int]]], skipped: bool) -> list[Check]:
    if skipped:
        check = _kinds(records, "check")
        return [("(b) the holder check", PASS, f"verdict={check[0]['verdict']} detail=0x{check[0]['detail']:x}" if check else "")]
    mic, res = _kinds(records, "mic"), _kinds(records, "result")
    if not mic or not res:
        return [("the mic lines are there", FAIL, "")]
    m, r = mic[0], res[0]
    codes_ok = all(m[k] == 0 for k in ("blk", "open", "getpow", "map", "start", "stop", "unmap"))
    return [
        ("(a) the open, block, map, start, stop and unmap codes are 0", PASS if codes_ok else FAIL,
         " ".join(f"{k}=0x{m[k]:x}" for k in ("blk", "open", "getpow", "map", "start", "stop", "unmap"))),
        ("the power was put back as found", PASS if m["was_power"] == 1 or m["powback"] == 0 else FAIL, f"was_power={m['was_power']}"),
        ("(a) a second of samples with RMS and peak", PASS if r["samples"] > 10000 else FAIL,
         f"samples={r['samples']} rms={r['rms']} peak={r['peak']}"),
    ]


def _judge_motion(records: list[tuple[str, dict[str, int]]], skipped: bool) -> list[Check]:
    before, during, after = _kinds(records, "before"), _kinds(records, "during"), _kinds(records, "after")
    if not before or not during:
        return [("(c) the rings' rates", FAIL, "no before/during line")]
    d = during[0]
    if not after:
        back = ("the enables are back as found", NOT_RUN, "no after line")
    else:  # N-C: per ring, the ring moved after the probe exactly when it moved before
        bad = [r for r in ("accel", "gyro") if (before[0][f"{r}_changes"] > 2) != (after[0][f"{r}_changes"] > 2)]
        back = ("the enables are back as found", FAIL if bad else PASS,
                f"changed after the restore: {', '.join(bad)}" if bad else
                f"accel {before[0]['accel_changes']}/{after[0]['accel_changes']} gyro {before[0]['gyro_changes']}/{after[0]['gyro_changes']}")
    return [
        ("(c) whether each ring moved before our enable", PASS, f"accel_was_on={d['accel_was_on']} gyro_was_on={d['gyro_was_on']}"),
        ("(c) each ring's changes a second", PASS if d["accel_per_s"] > 0 or d["gyro_per_s"] > 0 else FAIL,
         f"accel={d['accel_per_s']} gyro={d['gyro_per_s']}"),
        back,
    ]


def _judge_steps(records: list[tuple[str, dict[str, int]]], skipped: bool) -> list[Check]:
    # N2 (settled SN-1b): only ptm:u has command 0xC (GetTotalStepCount); the five other ports are not probed
    u = _kinds(records, "ptm-u")
    return [
        ("(a) ptm:u total and history codes, and whether non-zero", PASS if u else FAIL,
         f"total=0x{u[0]['total']:x} nonzero={u[0]['total_nonzero']} hist_nonzero={u[0]['hist_nonzero']}" if u else ""),
    ]


def _judge_light(records: list[tuple[str, dict[str, int]]], skipped: bool) -> list[Check]:
    res = _kinds(records, "result")
    return [("(b) ten reads of the light value: codes and whether it moved", PASS if res and res[0]["ok"] > 0 else FAIL,
            f"ok={res[0]['ok']} moved={res[0]['moved']} first=0x{res[0]['first']:x}" if res else "")]


def _judge_ir(records: list[tuple[str, dict[str, int]]], skipped: bool) -> list[Check]:
    ports, fills, recv = _kinds(records, "port"), _kinds(records, "fill"), _kinds(records, "recv")
    out: list[Check] = [("(a) steal-detect on ir:u, ir:USER, ir:rst", PASS if len(ports) == 3 else FAIL,
                         " ".join(f"i{p['i']}=v{p['verdict']}" for p in ports))]
    if ports and ports[0]["home_idle"] == 0:
        out.append(("the multi-open and the receive (idle HOME only)", NOT_RUN, "not idle HOME: steal-detect only, as designed"))
        return out
    out.append(("(a) the ir:u session count", PASS if fills else FAIL, f"opened={fills[0]['opened']} res=0x{fills[0]['res']:x}" if fills else ""))
    out.append(("(a) a 2 s receive: the codes and the bytes seen", PASS if recv else FAIL,
                f"init=0x{recv[0]['init']:x} signaled={recv[0]['signaled']} bytes={recv[0]['bytes']}" if recv else ""))
    return out


def _judge_nfc(records: list[tuple[str, dict[str, int]]], skipped: bool) -> list[Check]:
    ports, scan_lines = _kinds(records, "port"), _kinds(records, "scan")
    out: list[Check] = [("(b) presence on the six nfc: ports", PASS if len(ports) == 6 else FAIL,
                         " ".join(f"i{p['i']}=v{p['verdict']}" for p in ports))]
    if not scan_lines:
        out.append(("(a) the 5 s scan", NOT_RUN, "skipped: a port was held"))
    else:
        s = scan_lines[0]
        out.append(("(a) the 5 s scan: codes, tag seen, amiibo yes or no", PASS, f"init=0x{s['init']:x} tag_seen={s['tag_seen']} amiibo={s['amiibo']}"))
    return out


def _judge_scan(records: list[tuple[str, dict[str, int]]], skipped: bool) -> list[Check]:
    res = _kinds(records, "result")
    if not res:
        return [("(a) the scan's code and entry count", FAIL, "no result line")]
    r = res[0]
    if r["sent"] == 0:
        return [("(a) the scan's code and entry count", NOT_RUN,
                 f"open=0x{r['open']:x}; no scan sent (layout_verified={r['layout_verified']}, UNVERIFIED until the line review)")]
    return [("(a) the scan's code and entry count", PASS if r["scan"] == 0 else FAIL, f"scan=0x{r['scan']:x} entries={r['entries']}")]


def _judge_cecd(records: list[tuple[str, dict[str, int]]], skipped: bool) -> list[Check]:
    res = _kinds(records, "result")
    return [("(c) the box list: the code and the box count", PASS if res and res[0]["read"] == 0 else FAIL,
             f"open=0x{res[0]['open']:x} read=0x{res[0]['read']:x} boxes={res[0]['boxes']}" if res else "")]


def longest_silence(times: list[float], start: float, end: float) -> float:
    """The longest gap between replies (and from `start` to the first, and from the last to `end`), in seconds."""
    marks = [start, *sorted(t for t in times if start <= t <= end), end]
    return max(b - a for a, b in zip(marks, marks[1:]))


def count_scan_marks(text: str, word: str) -> int:
    """How many plain `<row> sense-scan <word>` lines (scan-start, scan-end) the log has."""
    return sum(1 for line in text.splitlines() for t in [line.split()] if len(t) == 3 and t[1] == "sense-scan" and t[2] == word)


class ScanMarks:
    """Watches the log polls for the console's scan-start and scan-end lines and keeps, in the Mac's clock, the last poll
    that did not yet show the start and the first poll that showed the end (the scan lies between them; review S7)."""

    def __init__(self) -> None:
        self.base_start = self.base_end = -1
        self.before_start: float | None = None  # the last poll time that did not yet show scan-start
        self.start_seen = False
        self.end_at: float | None = None

    def observe(self, text: str, now: float) -> None:
        starts, ends = count_scan_marks(text, "scan-start"), count_scan_marks(text, "scan-end")
        if self.base_start < 0:
            self.base_start, self.base_end = starts, ends
        if not self.start_seen:
            if starts > self.base_start:
                self.start_seen = True
            else:
                self.before_start = now
        if self.end_at is None and ends > self.base_end:
            self.end_at = now


def scan_silence(times: list[float], marks: ScanMarks, watch_end: float) -> tuple[float | None, str]:
    """The longest silence between the last reply before the scan started and the first reply after it ended, or
    (None, why) when the window cannot be found."""
    if not marks.start_seen or marks.end_at is None or marks.before_start is None:
        return None, "no scan-start / scan-end lines in the log"
    before = [t for t in times if t <= marks.before_start]
    if not before:
        return None, "no ping reply before the scan: the server is not up, run sense-hold first"
    after = [t for t in times if t >= marks.end_at]
    start = max(before)
    return longest_silence(times, start, min(after) if after else watch_end), ""


def ping_hello(host: str, port: int) -> bool:
    """One H hello to the probe server; True when it answered."""
    try:
        with connect(host, port, timeout=1.0) as sock:
            sock.sendall(b"H")
            return bool(sock.recv(64))
    except OSError:
        return False


class PingWatch:
    """Pings the link every 100 ms on a thread (H1b-20: the Mac pings while the console scans) and keeps the reply times."""

    def __init__(self, ping: Callable[[], bool], clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep, interval_s: float = PING_INTERVAL_S) -> None:
        self.ping, self.clock, self.sleep, self.interval_s = ping, clock, sleep, interval_s
        self.times: list[float] = []
        self.start = 0.0
        self.end = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            if self.ping():
                self.times.append(self.clock())
            self.sleep(self.interval_s)

    def begin(self) -> None:
        self.start = self.clock()
        self._thread.start()

    def finish(self) -> float:
        self._stop.set()
        self._thread.join(timeout=5.0)
        self.end = self.clock()
        return longest_silence(self.times, self.start, self.end)


def run_sense(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """sense-*: a LOGFILE only judges; a host waits for Guy's pick, (for sense-scan) pings the link and judges the log."""
    name = args.command
    silence: float | None = None
    note = ""
    try:
        if args.logfile:
            text = open(args.logfile, encoding="utf-8", errors="replace").read()
        elif not args.host:
            parser.error("give --host, set PROBE_HOST, or pass a LOGFILE")
        else:
            watch = marks = None
            if name == "sense-scan":
                if not ping_hello(args.host, args.port):  # the 4961 server starts only after a probe has finished
                    note = "server not up: run sense-hold first"
                    print(f"rosalina_probe: {note}; the scan's silence will be NOT RUN")
                else:
                    watch, marks = PingWatch(lambda: ping_hello(args.host, args.port)), ScanMarks()
                    watch.begin()

            def fetch() -> str:
                got = fetch_log(args.host, args.port)
                if marks is not None:
                    marks.observe(got, time.monotonic())
                return got

            try:
                text = pick_then_wait(fetch, name, print, name)
            finally:
                if watch is not None and marks is not None:
                    watch.finish()
                    silence, note = scan_silence(watch.times, marks, watch.end)
    except (OSError, TimeoutError) as err:
        print(f"rosalina_probe: FAIL: {err}", file=sys.stderr)
        return 1
    if log_is_truncated(text):
        print(LOG_FULL_NOTE)
    print(format_checks(f"{SENSE_ENTRIES[name]} {name} pass lines", judge_sense(name, text, silence, note)))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--host", default=os.environ.get("PROBE_HOST", ""))
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("command", choices=("log", "net", "send", "recv", "file", "stall1", "stall2", "stall3", "unguarded",
                                            *AM_ENTRIES, "net-levers", *SENSE_ENTRIES))
    parser.add_argument("logfile", nargs="?", help="am-* and net-levers: a probe.log copy to judge instead of the live server")
    parser.add_argument("--skip", default="", help="net-levers: comma list of steps to skip (for example c when an app runs)")
    parser.add_argument("--cut", type=float, default=RUN_CUT_S, help="net-levers: seconds before a run's sender stops")
    args = parser.parse_args(argv)
    if args.command in AM_ENTRIES or args.command == "net-levers":
        return run_h1a(args, parser)
    if args.command in SENSE_ENTRIES:
        return run_sense(args, parser)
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
