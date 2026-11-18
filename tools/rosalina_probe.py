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
                                               H1a-12: the 8 MB sender per run (cut at 60 s), the prompts before (d0)
                                               and after (d), the clock triples and the rate table with the 20 % rule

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
# H1a probes (PLAN section 12.1, M1s-2; rows H1a-9, H1a-11, H1a-12). ONE TABLE of log-line patterns: the main loop
# aligns it with rosalina-mcp/PROBE-LOG-FORMAT.md at merge. The console lines were not final when this was written;
# every pattern below is this driver's assumption of them. Each regex matches one whole line; named groups are the
# fields. A line that matches nothing is ignored, so a renamed line shows as NOT RUN, never as a false PASS.
# ---------------------------------------------------------------------------------------------------------------
HEX = r"0x[0-9a-fA-F]+"
PATTERNS: dict[str, re.Pattern[str]] = {
    # any probe: "<row> probe <name> start" / "... done" (as mcp_probe.c writes them for the H0 probes)
    "marker": re.compile(r"^(?P<row>H\d[a-z]?-\d+b?) probe (?P<name>\S+) (?P<edge>start|done)\b"),
    # H1a-11, the AM re-test. read: the three reads; call: one AM call and its result code;
    # titles: whether the probe's title is in the AM title list; refused/stop: the refusals and the stop rule
    "am_read": re.compile(rf"^H1a-11 am read when=(?P<when>\w+) pending=(?P<pending>\d+) tickets=(?P<tickets>\d+) title_ticket=(?P<title_ticket>[01])\b"),
    "am_call": re.compile(rf"^H1a-11 am call=(?P<call>\w+) res=(?P<res>{HEX})"),
    "am_titles": re.compile(r"^H1a-11 am titles when=(?P<when>\w+) present=(?P<present>[01])\b"),
    "am_refused": re.compile(r"^H1a-11 am refused (?P<why>.*)$"),
    "am_stop": re.compile(r"^H1a-11 am stop (?P<why>.*)$"),
    "am_p3_refused": re.compile(r"^H1a-11 am AM refused before the test\b"),
    # H1a-12, net-levers. run: one 8 MB run; step_failed / step_skipped: a step that did not run; clock: the
    # svcGetSystemInfo(0x10001, 0..2) triple; map512: the 512 KB mapping; d0_started: input and debugger started
    # with the buffers set; second_session: the soc:U second session of step (d)
    "net_run": re.compile(r"^H1a-12 net step=(?P<step>\w+) run=(?P<run>\d+) bytes=(?P<bytes>\d+) ms=(?P<ms>\d+) kBps=(?P<kbps>\d+)\b"),
    "net_step_failed": re.compile(rf"^H1a-12 net step=(?P<step>\w+) failed res=(?P<res>{HEX})"),
    "net_step_skipped": re.compile(r"^H1a-12 net step=(?P<step>\w+) skipped (?P<why>.*)$"),
    "net_clock": re.compile(r"^H1a-12 net clock when=(?P<when>\w+) sys0=(?P<s0>\d+) sys1=(?P<s1>\d+) sys2=(?P<s2>\d+)\b"),
    "net_map512": re.compile(rf"^H1a-12 net map512 res=(?P<res>{HEX}) mapped=(?P<mapped>[01])\b"),
    "net_d0_started": re.compile(r"^H1a-12 net step=d0 started input=(?P<input>[01]) debugger=(?P<debugger>[01])\b"),
    "net_second_session": re.compile(rf"^H1a-12 net step=d second_session res=(?P<res>{HEX})"),
    # H1a-9: the H0-6 mem line, taken by probe `mem` (free SYSTEM bytes: sys.free in parse_log)
    "mem": re.compile(r"^H0-6 mem when=(?P<when>\w+) .*\bSYS free=(?P<sys_free>\d+)\b"),
}
NET_COMMAND = b"N"  # first byte of the net-levers receive connection (assumption; console side not final)
NET_PORT = PORT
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


def _reads(events: list[tuple[str, dict[str, str]]]) -> dict[str, dict[str, str]]:
    return {g["when"]: g for n, g in events if n == "am_read"}


def _calls(events: list[tuple[str, dict[str, str]]], prefix: str) -> dict[str, str]:
    return {g["call"]: g["res"] for n, g in events if n == "am_call" and g["call"].startswith(prefix)}


def _ticket_count_check(name: str, reads: dict[str, dict[str, str]], when: str, baseline: str | None) -> Check | None:
    got = reads.get(when)
    if got is None or baseline is None:
        return None
    ok = got["pending"] == "0" and got["tickets"] == baseline
    detail = f"pending={got['pending']} tickets={got['tickets']} (at start {baseline})"
    return name, PASS if ok else FAIL, detail


def judge_am(text: str, entry: str) -> list[Check]:
    """The pass lines of row H1a-11 for one page entry (am-retest, am-retest-2-3 or am-after-boot), from the log text."""
    seg = last_run(text, entry)
    events = scan(seg)
    reads = _reads(events)
    refused = [g["why"] for n, g in events if n == "am_refused"]
    stops = [g["why"] for n, g in events if n == "am_stop"]
    if entry == "am-after-boot":
        return _judge_after_boot(text, events, reads)
    if refused:
        return [("probe ran (no refusal)", FAIL, "refused: " + refused[0])]
    checks: list[Check] = [("probe ran (no refusal)", PASS if events else NOT_RUN, "" if events else "no H1a-11 lines in the log")]
    base = reads.get("start", {}).get("tickets")
    stopped = bool(stops)
    if entry == "am-retest":
        checks.append(_part1(events, reads, base, stops))
    if entry == "am-retest-2-3" and base is None:
        base = reads.get("p2_start", {}).get("tickets")
    checks.append(_part2(events, reads, base, stopped))
    checks.append(_part3(events, stopped))
    return checks


def _part1(events: list[tuple[str, dict[str, str]]], reads: dict[str, dict[str, str]], base: str | None, stops: list[str]) -> Check:
    name = "part 1: start, write, cancel OK; no pending title; ticket count as at start (before clean-up)"
    calls = _calls(events, "p1_")
    needed = ("p1_start", "p1_write", "p1_cancel")
    if any(c not in calls for c in needed):
        return name, (FAIL if stops else NOT_RUN), ("stop rule: " + stops[0]) if stops else "part 1 calls not in the log"
    bad = [f"{c}={calls[c]}" for c in needed if not is_ok(calls[c])]
    if bad:
        return name, FAIL, "refused: " + ", ".join(bad) + (" | stop rule: " + stops[0] if stops else "")
    got = reads.get("p1")
    if got is None or base is None:
        return name, NOT_RUN, "reads missing"
    note = ""
    if got["title_ticket"] == "1":
        note = "; a ticket was left (recorded: the step-6 ticket rule of section 7.2 has work to do)"
    ok = got["pending"] == "0" and got["tickets"] == base
    return name, PASS if ok else FAIL, f"pending={got['pending']} tickets={got['tickets']} (at start {base}){note}"


def _part2(events: list[tuple[str, dict[str, str]]], reads: dict[str, dict[str, str]], base: str | None, stopped: bool) -> Check:
    name = "part 2: title appears then is gone; no pending title; ticket count as at start"
    calls = _calls(events, "p2_")
    titles = {g["when"]: g["present"] for n, g in events if n == "am_titles"}
    if not calls and not titles:
        return name, NOT_RUN, "stopped before part 2 (stop rule)" if stopped else "part 2 not in the log"
    bad = [f"{c}={r}" for c, r in calls.items() if not is_ok(r)]
    if bad:
        return name, FAIL, "failed calls: " + ", ".join(bad) + " (a part 2 failure in a clean boot cuts M7, section 7.1)"
    got = reads.get("p2")
    if titles.get("p2_installed") != "1" or titles.get("p2_deleted") != "0" or got is None or base is None:
        return name, (FAIL if titles else NOT_RUN), f"titles={titles} reads={'p2' if got else 'missing'}"
    ok = got["pending"] == "0" and got["tickets"] == base
    return name, PASS if ok else FAIL, f"title present {titles['p2_installed']} then {titles['p2_deleted']}; pending={got['pending']} tickets={got['tickets']} (at start {base})"


def _part3(events: list[tuple[str, dict[str, str]]], stopped: bool) -> Check:
    name = "part 3: the second start's code recorded (OK or InvalidState)"
    calls = _calls(events, "p3_")
    if any(n == "am_p3_refused" for n, _ in events):
        return name, PASS, "recorded: AM refused before the test"
    if "p3_start2" in calls:
        return name, PASS, f"second start answered {calls['p3_start2']}" + (" (OK)" if is_ok(calls["p3_start2"]) else " (refused: AM locked until a reboot, section 7.2 am_refused)")
    return name, NOT_RUN, "stopped before part 3" if stopped else "part 3 not in the log"


def _judge_after_boot(text: str, events: list[tuple[str, dict[str, str]]], reads: dict[str, dict[str, str]]) -> list[Check]:
    base = _reads(scan(text)).get("start", {}).get("tickets")
    first = reads.get("boot_start")
    name = "after boot: no pending title; ticket count as at start (read before the removal)"
    if first is None:
        checks: list[Check] = [(name, NOT_RUN, "no after-boot read in the log")]
    elif base is None:
        checks = [(name, NOT_RUN, f"pending={first['pending']} tickets={first['tickets']}; no 'start' read of an am-retest in this log to compare with")]
    else:
        checks = [_ticket_count_check(name, reads, "boot_start", base)]  # type: ignore[list-item]
    removals = _calls(events, "boot_")
    checks.append(("removals recorded with their codes", PASS if "boot_end" in reads else NOT_RUN,
                   ", ".join(f"{c}={r}" for c, r in removals.items()) or "none needed"))
    checks.append(judge_h1a9(text))
    return checks


def judge_h1a9(text: str) -> Check:
    """Row H1a-9: free SYSTEM bytes recorded (the dual-emulator half is the probe `mem` line in the SD log)."""
    name = "H1a-9: free SYSTEM bytes recorded by probe mem"
    mems = [g for n, g in scan(text) if n == "mem"]
    if not mems:
        return name, NOT_RUN, "no H0-6 mem line in the log"
    return name, PASS, "; ".join(f"{m['when']}: sys.free={m['sys_free']}" for m in mems)


def net_rates(events: list[tuple[str, dict[str, str]]]) -> dict[str, list[int]]:
    """step -> the kB/s of its runs, in log order (the last two runs of a step if it was logged twice)."""
    rates: dict[str, list[int]] = {}
    for n, g in events:
        if n == "net_run":
            rates.setdefault(g["step"], []).append(int(g["kbps"]))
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
    failed = {g["step"]: g["res"] for n, g in events if n == "net_step_failed"}
    skipped = {g["step"]: g["why"] for n, g in events if n == "net_step_skipped"}
    if not events:
        return [("net-levers ran", NOT_RUN, "no H1a-12 lines in the log")]
    missing = [s for s in NET_STEPS if len(rates.get(s, [])) < NET_RUNS_PER_STEP and s not in failed and s not in skipped]
    checks: list[Check] = [("every rate recorded (a failed or skipped step has its code or reason)", FAIL if missing else PASS,
                            ("no rate and no code for: " + ", ".join(missing)) if missing else
                            ", ".join(f"({s}) " + ("/".join(map(str, rates[s])) if s in rates else f"{failed.get(s) or skipped.get(s)}") for s in NET_STEPS) + " KiB/s")]
    maps = [g for n, g in events if n == "net_map512"]
    checks.append(("512 KB arena mapping recorded (else the 256 KB fallback)", PASS if maps else NOT_RUN,
                   f"res={maps[0]['res']} mapped={maps[0]['mapped']}" if maps else "no map512 line"))
    clocks = {g["when"]: (g["s0"], g["s1"], g["s2"]) for n, g in events if n == "net_clock"}
    if "c" in skipped:
        checks.append(("clock triples before (c) and after its restore are equal", NOT_RUN, "step (c) skipped: " + skipped["c"]))
    elif "before_c" in clocks and "after_c" in clocks:
        same = clocks["before_c"] == clocks["after_c"]
        checks.append(("clock triples before (c) and after its restore are equal", PASS if same else FAIL,
                       f"before {clocks['before_c']} after {clocks['after_c']}"))
    else:
        checks.append(("clock triples before (c) and after its restore are equal", NOT_RUN, "triples not both in the log"))
    started = [g for n, g in events if n == "net_d0_started"]
    d0_ok = bool(started) and started[0]["input"] == "1" and started[0]["debugger"] == "1"
    checks.append(("(d0): input and the debugger both start with the buffers set", PASS if d0_ok else (FAIL if started else NOT_RUN),
                   f"input={started[0]['input']} debugger={started[0]['debugger']}" if started else "no d0 started line"))
    second = [g for n, g in events if n == "net_second_session"]
    checks.append(("(d): the second session works, or its code is recorded", PASS if second else NOT_RUN,
                   f"res={second[0]['res']}" + (" (works)" if is_ok(second[0]["res"]) else " (lever dead)") if second else "no second_session line"))
    return checks


def format_checks(title: str, checks: list[Check]) -> str:
    return "\n".join([f"== {title}"] + [f"{verdict:<7} {name}" + (f": {detail}" if detail else "") for name, verdict, detail in checks])


def connect_retry(host: str, port: int, wait_s: float, sleep: Callable[[float], None] = time.sleep,
                  clock: Callable[[], float] = time.monotonic) -> socket.socket:
    """connect(), retried once a second for up to wait_s (the probe listens only when its step starts)."""
    deadline = clock() + wait_s
    while True:
        try:
            return connect(host, port, 2.0)
        except OSError:
            if clock() >= deadline:
                raise
            sleep(1.0)


def send_run(sock: socket.socket, cut_s: float = RUN_CUT_S, total: int = MB8, clock: Callable[[], float] = time.monotonic) -> tuple[int, float, bool]:
    """Send NET_COMMAND then up to `total` pattern bytes; stop at the cut. Returns (bytes sent, seconds, cut_hit).
    The console counts only what it wrote to the SD by its own 60 s mark; this side only keeps its send honest."""
    data = pattern(total)
    start = clock()
    sock.settimeout(1.0)
    sock.sendall(NET_COMMAND)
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
    return sent, clock() - start, cut


def one_net_run(host: str, port: int, cut_s: float, connect_wait_s: float) -> str:
    """One run: connect (waiting for the probe's listener), send, close. The result as one line."""
    try:
        sock = connect_retry(host, port, connect_wait_s)
    except OSError as err:
        return f"no connection ({err})"
    with sock:
        sent, secs, cut = send_run(sock, cut_s)
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
    return f"sent {sent} bytes in {secs:.1f} s" + (" (cut)" if cut else "")


def drive_net_levers(host: str, port: int, say: Callable[[str], None], ask: Callable[[str], str], *, cut_s: float = RUN_CUT_S,
                     connect_wait_s: float = 90.0, skip: tuple[str, ...] = (), pick_timeout_s: float = PICK_WAIT_S,
                     poll_s: float = POLL_S, sleep: Callable[[float], None] = time.sleep) -> str:
    """H1a-12 driver: wait for Guy to pick net-levers, send each run, prompt before (d0) and after (d), return the log."""
    fetch = lambda: fetch_log(host, port)  # noqa: E731
    try:
        before = count_markers(fetch(), "net-levers", "start")
    except OSError:
        before = 0
    say("Pick 'net-levers' on the console's MCP page at HOME, no app running; waiting for it to start.")
    deadline = time.monotonic() + pick_timeout_s
    while True:
        try:
            if count_markers(fetch(), "net-levers", "start") > before:
                break
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError("net-levers never started; pass a LOGFILE copy if the 4961 server is down")
        sleep(poll_s)
    for step in NET_STEPS:
        if step in skip:
            say(f"step ({step}) skipped by --skip")
            continue
        if step == "d0":
            ask("Open the Rosalina menu, start input and the debugger, close the menu, then press Enter here.")
        for run in range(1, NET_RUNS_PER_STEP + 1):
            say(f"({step}) run {run}: " + one_net_run(host, port, cut_s, connect_wait_s))
        if step == "d":
            ask("Stop input and the debugger now (menu), then press Enter here.")
    deadline = time.monotonic() + 120.0
    while time.monotonic() < deadline:
        try:
            text = fetch()
            if count_markers(text, "net-levers", "done") > 0:
                return text
        except OSError:
            pass
        sleep(poll_s)
    raise TimeoutError("net-levers did not finish; read the log copy from the card")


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
            text = drive_net_levers(args.host, args.port, print, input, cut_s=args.cut,
                                    skip=tuple(s for s in args.skip.split(",") if s))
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--host", default=os.environ.get("PROBE_HOST", ""))
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("command", choices=("log", "net", "send", "recv", "file", "stall1", "stall2", "stall3", "unguarded",
                                            *AM_ENTRIES, "net-levers"))
    parser.add_argument("logfile", nargs="?", help="am-* and net-levers: a probe.log copy to judge instead of the live server")
    parser.add_argument("--skip", default="", help="net-levers: comma list of steps to skip (for example c when an app runs)")
    parser.add_argument("--cut", type=float, default=RUN_CUT_S, help="net-levers: seconds before a run's sender stops")
    args = parser.parse_args(argv)
    if args.command in AM_ENTRIES or args.command == "net-levers":
        return run_h1a(args, parser)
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
