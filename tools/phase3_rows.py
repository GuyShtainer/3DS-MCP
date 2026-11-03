#!/usr/bin/env python3
"""Phase 3 lane R: the sitting script (docs/phase3/PLAN.md section 9 lane R, section 11, section 12).

One resumable script runs the hardware rows PM0 to PM9 and writes ``docs/phase3/RESULTS.md``: one row each with
``PASS`` / ``FAIL`` / ``NOT RUN``, the raw numbers kept, the note, the UTC time.  Guy's steps are in
``docs/phase3/RUNBOOK.md``.  Nothing here runs on a console in a cloud session: every row is tested against a fake.

What the script touches, and only through one injected object (``Rig``, below): the probe's own service layer
(``appprobe``), the fenced files service (stat, ranged read, Phase 1's fenced put), the fenced GDB reads.  The script
itself opens no socket.  ``tools/phase3_rig.py`` holds the adapter over the real ``ProbeService`` and the console port over the
real files service; ``main()`` without ``deps`` connects them (``_real_rig`` -> ``real_rig_factory``).  A console that is not set
up, or a calibration that is inert or not accepted, is a refusal (exit 2) before anything is sent.

Outside the gate the script keeps the gate's rules (plan review 2 M5, lane R pre-review B1 to B3):

* it takes the **machine lock** (refuses to start while another server holds it);
* it writes the **run transcript**: one signed line per console call, also for a call that raised;
* it refuses to start while the **persisted UNKNOWN ledger** holds an entry or a **latch record** is on disk, and it reads
  both again before every sending call;
* **anything that escapes a sending call is UNKNOWN**: a call that raised after its first byte (the ``Effect`` mark is
  set), a ``KeyboardInterrupt``, an exception the rig did not map, a verdict wait that never cleared its mark.  It is
  recorded (so the ledger counts it), the latch is written, and the sitting stops.  Ctrl-C is held until a sending call
  has ended;
* the hush window is **H2's own** (``appprobe.hush.HushWindows``): the script only checks it and waits for it; the
  pre-write, the extension to the real expiry and the narrowing are ``ProbeService.hush`` (the rig's ``hush``);
* it needs **no guard lease** because it sends no input: no IR, no ``play()``, no menu combo and no shot macro.  The
  Rosalina shots of PM4 are taken by Guy by hand.

Stop rules (plan section 11 / 12.2):

* PM0: any unexpected cell, a hang, a directory-level refusal, an incomplete matrix or a wrong end size stops the matrix;
  PM1 onwards then do not run (``NOT RUN``, "PM0 failed").
* The first server-side vFile open error, in any row, stops the whole sitting (m14, m15).
* PM1 and PM2 stop at the first answer that is not OK.
* Any UNKNOWN outcome stops the whole sitting (the ledger is written first).
* ``stop`` at any prompt ends the sitting; the row in progress stays ``NOT RUN`` with the step it reached.

Exit codes: 0 every row PASS; 1 some row FAIL or NOT RUN; 2 refused to start; 3 internal error.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import io
import json
import math
import os
import re
import signal
import statistics
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from threeds_mcp.appprobe.hush import FILE_NAME as HUSH_FILE
from threeds_mcp.appprobe.hush import HushWindows
from threeds_mcp.appprobe.transport_files import Effect
from threeds_mcp.config import state_dir as default_state_dir
from threeds_mcp.run import RecordError, RunRefused, RunStore
from threeds_mcp.run.unknowns import CLEAR_COMMAND, UnknownLedger
from threeds_mcp.screens.image import ImageError, Pixels, encode_png
from threeds_mcp.server.latchfiles import read_latch, write_pending
from threeds_mcp.server.machinelock import MachineLock

PASS, FAIL, NOT_RUN = "PASS", "FAIL", "NOT RUN"
OK, REFUSED, FAILED, UNKNOWN = "OK", "REFUSED", "FAILED", "UNKNOWN"

# ---- paths, names, constants ---------------------------------------------------------------------
PROC8 = "0MCPTEST"
APP_DIR = "sdmc:/3ds-mcp/testapp"
FRAMES_CSV = f"{APP_DIR}/frames.csv"
BOOT_TXT = f"{APP_DIR}/boot.txt"
MATRIX_CSV = f"{APP_DIR}/fsmatrix.csv"                 # lane T's file (testapp/fsmatrix/CSV.md); ".prev" is ignored
FSMATRIX_DIR = "sdmc:/3ds-mcp/fsmatrix"
ARM_FILE = f"{FSMATRIX_DIR}/arm.txt"
STOP_FILE = f"{FSMATRIX_DIR}/stop.txt"
PROBE_ROOT = "sdmc:/3ds-mcp/probe"
STATE_FILE = "phase3-rows-state.json"
RUN_LABEL = "phase3-rows"
DEFAULT_RESULTS = Path(__file__).resolve().parents[1] / "docs" / "phase3" / "RESULTS.md"

FRAMES_HEADER = ("ms,frames,lt15ms,lt17_5ms,lt20ms,lt25ms,lt33_5ms,lt50ms,ge50ms,max_us,"
                 "ring_dropped,hist_dropped,io_errors,scan_truncated,resumes,event")
BUCKETS = ("lt15ms", "lt17_5ms", "lt20ms", "lt25ms", "lt33_5ms", "lt50ms", "ge50ms")
HIST_READ_MAX = 600_000               # bytes read from the end of frames.csv (about 100 minutes of rows)

# The script's own bounds, not the plan's (RUNBOOK lists them): they are sanity floors and a safety finding.
HIST_WINDOW_S = 300.0                 # PM3a / PM3b: 5 minutes each
PM3A_MARGIN_S = 30.0                  # the release app runs this long beyond the window; the window ends at its last row
HIST_TOLERANCE = 0.01                 # H4 / H7: a bucket's share of frames may differ by < 1 point
POLL_FRACTION_MAX = 0.01              # H4: poll_wall_ms_total / elapsed < 1 %
MIN_FRAME_RATE = 53.0                 # the script's floor: frames per second the release app must have shown (x 0.9)
MIN_ROW_FRACTION = 0.9                # frames.csv has one row a second: at least this share of them must be in a window
PM4_MIN_MASK_FRACTION = 0.5           # the script's floor: a static mask smaller than this proves too little
PM5_MIN_THROUGHPUT_FRACTION = 0.5     # the script's floor: bytes/s over the whole call vs the calibrated vfile throughput
PM2_REQUESTS = 200                    # H2
PM1_REQUESTS = 6
PM1_CLEANUP_NAMES = 20                # older answers looked for (bounded)
PM5_FRAMES = 3
PM6_HALTED_READS = 5
PM6_CONTINUED_READS = 100
PM7_FRAMES = 20
PM8_HUSH_S = 60
PM8_WINDOW_S = 40
PM8_WINDOW_OFFSET_S = 5
PM9_BIN_S = 60                        # samples are grouped in bins of this many seconds
PM9_MIN_SAMPLES = 10
PM9_MIN_SPAN_S = 600                  # a tick-rate claim needs at least ten minutes between the first and last bin
APP_CLOSE_WAIT_S = 120.0
SHOT_WAIT_S = 20.0
STABLE_PUB_FIELDS = ("abi_major", "abi_minor", "header_bytes", "total_bytes", "boot_nonce", "poll_ms", "pub_ms",
                     "build_id", "proc8", "counters_off", "counters_bytes", "pub_off", "pub_bytes", "log_off",
                     "log_bytes", "frame_off", "frame_bytes")
STATE_BIT_READY, STATE_BIT_HUSHED, STATE_BIT_FILES_OK, STATE_BIT_INIT_ERROR = 0, 1, 3, 4
PROBE_TOOLS = frozenset({"hello", "state", "reset", "frame", "hush", "submit_raw", "mem_pub"})
SENDING = PROBE_TOOLS | {"put"}
PUT_DEADLINE_S = 60.0

# Row table: id -> (title, hypotheses, stop rule).  Execution order is ``EXEC_ORDER``; RESULTS.md lists ``TABLE_ORDER``.
ROWS: dict[str, tuple[str, str, str]] = {
    "PM0": ("The app's FS sharing matrix, armed once", "H0",
            "any unexpected cell, hang, directory-level refusal, incomplete matrix or wrong end size stops the matrix; "
            "PM1 onwards do not run"),
    "PM1": ("Folder and file operations while the vFile server is connected", "H1",
            "stops at the first server-side vFile open error, or the first answer that is not OK"),
    "PM2": ("200 requests at the default poll", "H2, H3",
            "stops at the first server-side vFile open error, or the first answer that is not OK"),
    "PM3a": ("Release histogram, 5 minutes", "H4",
             "stops if the release app is not running; FAIL if frames.csv has too few rows or frames in the window"),
    "PM3b": ("Probe-idle histogram, 5 minutes, and the poll cost", "H4",
             "none beyond UNKNOWN; the verdict needs PM3a's histogram"),
    "PM4": ("Bottom and top frame against Rosalina on the static mask; right eye gives NO_EYE", "H5",
            "stops at the first frame answer that is not OK (NO_EYE is the expected answer for the right eye only)"),
    "PM5": ("A frame's transfer time", "H6", "a refused frame (PROBE_FRAME_TOO_SLOW) leaves the row NOT RUN"),
    "PM6": ("The memory source: halted and continued pub reads", "H8, H9",
            "needs gdb_attach cleared; continued reads need gdb_read_running"),
    "PM7": ("Histogram while 20 frames are taken; copy, chunk and op maxima", "H7",
            "stops at the first frame answer that is not OK"),
    "PM8": ("Restart: old nonce, expired request, hush with its after-the-fact proof", "H10, H11, H12",
            "no probe traffic while the hush window is open"),
    "PM9": ("The clock fit over PM2 to PM8 and the tick rate against the Mac", "H13",
            "needs PM2 PASS and PM8 run"),
}
EXEC_ORDER = ("PM3a", "PM0", "PM1", "PM2", "PM3b", "PM4", "PM5", "PM6", "PM7", "PM8", "PM9")
TABLE_ORDER = ("PM0", "PM1", "PM2", "PM3a", "PM3b", "PM4", "PM5", "PM6", "PM7", "PM8", "PM9")
NEEDS: dict[str, tuple[str, ...]] = {
    "PM1": ("PM0",), "PM2": ("PM1",), "PM3b": ("PM2",), "PM4": ("PM2",), "PM5": ("PM2",), "PM6": ("PM2",),
    "PM7": ("PM2",), "PM8": ("PM2",), "PM9": ("PM2",),
}
FLAG_ROWS = {
    "probe_files": ("PM0", "PM1", "PM2", "PM3a", "PM3b", "PM8", "PM9"),
    "probe_frame": ("PM4", "PM5", "PM7"),
    "probe_memory": ("PM6",),
}


# ---- the [Mac] gates (review m10) -----------------------------------------------------------------------
# One dated yes each, asked before the FIRST console byte of a sitting, written into RESULTS.md. ``daily`` gates must be dated
# today (the build of the day); the others keep their earlier date. docs/phase3/reviews/INTEGRATED-REVIEW.md section 5 has the list.
MAC_GATES: tuple[tuple[str, str, bool], ...] = (
    ("G1", "The public check WITH the private denylist passed over the branch (tools/public_check.sh --tree: plan, reviews, code).", False),
    ("G2", "The Phase 0 status is recorded, and RESULTS.md says whether n3ds_ir_health ever ran while the test app held edges.csv.", False),
    ("G3", "The toolchain precheck passed: arm-none-eabi-gcc -march=armv6k -mtune=mpcore -mfloat-abi=hard -mtp=soft -dM -E shows no "
           "__thumb__, LDREX 15 and CAS_8 1.", False),
    ("G4", "`sh debugprobe/tests/mac_gates.sh` passed (ctr/ with -Werror, no __atomic libcalls, ldrexd/strexd, the CP15 barriers, an "
           "8-aligned .bss mailbox) and the new ctr/ code was read by eye.", False),
    ("G5", "The test app's release build and its FSMATRIX=1 build compile with -Wall -Wextra -Werror against the real libctru, and "
           "build_id.c is as the plan says (T A1 to A3).", False),
    ("G6", "release_compare.py run ... --with-fsmatrix said IDENTICAL and the positive control passed (toolchain lines recorded).", False),
    ("G7", "The libctru source check of FSFILE_Close / FSDIR_Close on a failed close is in the sitting notes (T A5).", False),
    ("G8", "The Azahar smoke of FSMATRIX=1 passed (no arm.txt: empty folders only; armed: one run, the CSV, .prev; a stop: stop.txt).", False),
    ("G9", "P0.5 (and P0.3 if it came) are in RESULTS.md and calibration.toml, and probe_frame_max_s is decided (>= 118 s, or the "
           "app's frame capacity brought down) or the E-min exit is accepted.", False),
    ("G10", "The armed FSMATRIX=1 run happened BEFORE the first n3ds_ir_health, fsck_msdos -n was clean after it, and every refused "
            "row's rc is copied into RESULTS.", False),
    ("G11", "The MCPPROBE=1 build was made TODAY: build_id.c holds both ids ending in +probe, release_compare run passed (base "
            "reproducible, positive control), lane D's disassembly check passed, testapp_probe.c builds with -Werror.", True),
    ("G12", "The recipe's mailbox address comes from nm on the ELF of the .cia that is installed, and nm's size = the recipe's size = "
            "the header's total_bytes.", True),
    ("G13", "The Azahar functional gate passed on today's MCPPROBE=1 build: tools/azahar_probe.py, every step PASS.", True),
)

# ---- the injected interface ----------------------------------------------------------------------------
class RigError(Exception):
    """The rig could not do something it was asked **and wrote nothing** (a fenced read failed, the link is down, a
    precheck refused).  A sending method must never raise it after its first written byte: after that point it returns an
    ``Outcome`` (OK, REFUSED, FAILED, UNKNOWN) or lets the exception escape, and the script treats an escape as UNKNOWN."""


class RigUnavailable(RigError):
    """The rig cannot do this here (no memory transport, or a default ``Deps`` without a rig)."""


@dataclass(frozen=True)
class Outcome:
    """What one probe, files or GDB call came back with.  ``kind`` is OK, REFUSED, FAILED or UNKNOWN.

    ``data`` for the calls the rows use (all times in ms; ``t_go_ms`` / ``t_seen_ms`` are ``Rig.server_ms()``):

    * ``hello`` / ``state`` OK: ``app_ms``, ``t_go_ms``, ``t_seen_ms``, ``pid``, ``nonce``, ``session``, ``seq``,
      ``header`` (plan 4.2 field names -> ints/str: ``state``, ``poll_ms``, ``polls``, ``poll_errors``,
      ``poll_wall_ms_total``, ``fs_calls``, ``req_rejected``, ``req_expired``, ``req_superseded``, ``names_overflow``,
      ``hush_*``, ``clock_epoch``, ``chunk_us_max``, ``op_us_max``, ``frame_copy_us_max``, ``boot_nonce``, ...),
      ``counters`` (``frames``, ``frame_us_max``, ``max_epoch``, ...).
    * ``reset`` OK: the same keys as ``state``.
    * ``frame`` OK: ``width``, ``height``, ``format``, ``layout``, ``rgb`` (row-major RGB888, channels expanded as
      Rosalina does), ``app_frame``, ``answer_bytes`` (the size of the raw answer); FAILED with ``reason`` PROBE_NO_EYE /
      PROBE_NO_FRAME / ...
    * ``hush`` OK: ``hush_until_ms``, ``clock_epoch`` (+ whatever the service returns).
    * ``mem_pub`` OK: ``halted`` and ``pub`` (``header`` and ``counters`` as above; ``pub_done`` / ``pub_begin`` when the
      source shows them); FAILED PROBE_TORN when the bracket never matched.
    * ``put`` OK: nothing needed; REFUSED/FAILED carry ``text``.

    ``reason`` is the upper-case reason name (PROBE_NO_ANSWER, PROBE_FRAME_TOO_SLOW, ...).
    """

    kind: str
    reason: str = ""
    text: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.kind == OK


@dataclass(frozen=True)
class StatInfo:
    """Existence only: Luma's vFile stat has no size and no mode (tio.c); a size comes from ``size`` (a read probe)."""

    exists: bool


@dataclass(frozen=True)
class Fit:
    """The server's clock fit for the current (pid, nonce), ppm-widened as of now: offset = app_ms - server_ms."""

    lo: float
    hi: float
    crossed: bool = False


@dataclass(frozen=True)
class Image:
    width: int
    height: int
    rgb: bytes


@dataclass
class Params:
    """Calibration values the rows need (plan 8.1 defaults) plus the vFile throughput.  The real rig builds it from the
    one source, ``FilesTransport.timing()``."""

    probe_answer_ms: int = 3000
    probe_frame_answer_ms: int = 5000
    probe_check_ms: int = 250
    probe_put_s: int = 5
    probe_chunk_ms: int = 1000
    probe_op_ms: int = 1000
    probe_clock_margin_ms: int = 500
    probe_clock_ppm: int = 200
    probe_frame_max_s: int = 60
    probe_hush_max_s: int = 600
    vfile_throughput_bps: int = 8192


class Rig(Protocol):
    """Everything the rows need from the outside world.  The real one is ``tools/phase3_rig.py``; a test passes a fake.

    **Local** methods (``server_ms``, ``params``, ``has_flag``, ``open_error_count``, ``fit``, ``deadline_s``) send
    nothing.  **Console reads** (``pid_of``, ``stat``, ``read_range``, ``shot_names``, ``read_shot``) are fenced reads that
    write nothing.  All of these may raise ``RigError``.  **Sending** methods (``hello``, ``state``, ``reset``, ``frame``,
    ``hush``, ``submit_raw``, ``mem_pub``, ``put``) take ``effect=`` (an ``Effect``: ``mark()`` before the first written
    byte of a marker or an open packet, ``clear()`` once the verdict is known, ``time_left_s()`` the time the call has
    left) and return an ``Outcome``.  An exception that escapes one of them after ``mark()`` is UNKNOWN for the script.
    """

    def server_ms(self) -> float:
        """The server's monotonic clock in ms (the base of the fit and of every window)."""

    def params(self) -> Params: ...

    def has_flag(self, name: str) -> bool:
        """``gdb_attach`` / ``gdb_read_running``: is it cleared in calibration.toml?"""

    def open_error_count(self) -> int:
        """Server-side vFile open failures so far in this process (not a stat of a missing name)."""

    def fit(self) -> Fit | None:
        """H2's ``link.fit`` for the current app, ppm-widened to now."""

    def deadline_s(self, tool: str, *args: Any) -> float:
        """The gate-like deadline for a sending call: H2's ``files_deadline_s`` (a ``put``: its transfer cap)."""

    # fenced reads (never a raw socket, never an input)
    def pid_of(self, proc8: str) -> int | None:
        """osdata: the running pid of ``proc8``, or None."""

    def stat(self, path: str) -> StatInfo:
        """Stat only (no read): existence, nothing else."""

    def size(self, path: str) -> int:
        """The size of an existing FILE, learned by a bounded read probe (never call it on a folder)."""

    def read_range(self, path: str, offset: int, length: int) -> bytes:
        """A fenced ranged read.  The rows call it only on files nobody holds open."""

    def shot_names(self, screen: int) -> list[str]:
        """The Rosalina screenshot files of a screen (0 top, 1 bottom) now on the card (a listing, no read)."""

    def read_shot(self, name: str) -> Image:
        """A fenced read of one of those files, decoded to RGB."""

    # sending
    def put(self, path: str, data: bytes, *, effect: Effect) -> Outcome:
        """Phase 1's fenced ``put`` (rule 7).  Used for ``arm.txt`` only."""

    def hello(self, *, effect: Effect) -> Outcome: ...
    def state(self, *, effect: Effect) -> Outcome: ...
    def reset(self, *, effect: Effect) -> Outcome: ...
    def frame(self, screen: int, eye: int, *, effect: Effect) -> Outcome: ...

    def hush(self, seconds: int, *, effect: Effect) -> Outcome:
        """``ProbeService.hush``: it pre-writes ``hush.json``, extends it to the real expiry, narrows on a sane,
        uncrossed answer and returns UNKNOWN PROBE_HUSH_UNREADABLE otherwise."""

    def submit_raw(self, cmd: str, *, stale_nonce: int | None, expired: bool, effect: Effect) -> Outcome:
        """PM8's two hostile requests: ``stale_nonce`` puts that nonce in the record; ``expired`` puts an
        already-past expiry in the marker.  The verdict wait is the transport's (it must go through ``E + S``)."""

    def mem_pub(self, *, halted: bool, effect: Effect) -> Outcome: ...

    def close(self) -> None: ...


# ---- stops and small helpers ----------------------------------------------------------------------------
class RowStop(Exception):
    """The row ends here with ``status`` and a note (a stop rule, an unmet precondition)."""

    def __init__(self, status: str, note: str) -> None:
        super().__init__(note)
        self.status, self.note = status, note


class SittingStop(Exception):
    """The whole sitting ends (UNKNOWN, ``stop`` at a prompt, a transcript that cannot be written)."""

    def __init__(self, note: str, *, row_status: str = NOT_RUN, unknown: bool = False) -> None:
        super().__init__(note)
        self.note, self.row_status, self.unknown = note, row_status, unknown


def _atomic_write(path: Path, text: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text if isinstance(text, bytes) else text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile (0 for an empty list)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100.0 * len(ordered)) - 1)]


def probe_folder(proc8: str) -> str:
    return f"{PROBE_ROOT}/{proc8}"


def rsp_name(proc8: str, session: int, seq: int) -> str:
    return f"{probe_folder(proc8)}/rsp-{session:08x}-{seq:08x}.bin"


def last_block(text: str) -> dict[str, str]:
    """``key -> value`` of the LAST complete block of ``boot.txt`` (blocks end with a blank line)."""
    text = text.replace("\r\n", "\n")
    complete = text[: text.rfind("\n\n") + 2] if "\n\n" in text else ""
    blocks = [b for b in re.split(r"\n\s*\n", complete) if b.strip()]
    fields: dict[str, str] = {}
    for line in (blocks[-1].splitlines() if blocks else ()):
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value.strip()
    return fields


def whole_lines(data: bytes, *, from_start: bool) -> str:
    """Decode ``data`` and cut a partial last line (and, unless it starts at byte 0, a partial first one)."""
    text = data.decode("ascii", errors="replace")
    if not from_start and text[:1] != "\n":
        text = text[text.find("\n") + 1:] if "\n" in text else ""
    if text and not text.endswith("\n"):
        text = text[: text.rfind("\n") + 1]
    return text


def _hist_rows(text: str):
    """Yield ``(ms, row)`` for every data row of ``text`` (the file's own header lines skipped); ``(None, None)`` for a row
    whose ``ms`` does not parse."""
    for row in csv.DictReader(io.StringIO(FRAMES_HEADER + "\n" + text)):
        if row.get("ms") == "ms":
            continue
        try:
            ms = int(row["ms"])
        except (KeyError, TypeError, ValueError):
            yield None, None
            continue
        yield ms, row


def last_row_ms(text: str, since_ms: int) -> int | None:
    """The newest row's ``ms`` at or after ``since_ms`` (None: no such row)."""
    best = None
    for ms, _row in _hist_rows(text):
        if ms is not None and ms >= since_ms and (best is None or ms > best):
            best = ms
    return best


def parse_hist(text: str, lo_ms: int, hi_ms: int) -> dict[str, Any]:
    """Sum the frames.csv rows whose ``ms`` lies in ``(lo_ms, hi_ms]``; ``text`` is whole lines.

    The loss columns are cumulative in the file, so the row reports their growth inside the window.  ``kept`` is the
    rows used, as CSV lines, for the run folder."""
    buckets = [0] * len(BUCKETS)
    frames = bad = rows = resumes = 0
    first_ms = last_ms = None
    loss_first: dict[str, int] = {}
    loss_last: dict[str, int] = {}
    kept: list[str] = []
    for ms, row in _hist_rows(text):
        if ms is None or row is None:
            bad += 1
            continue
        if not lo_ms < ms <= hi_ms:
            continue
        try:
            counts = [int(row[name]) for name in BUCKETS]
            frames_row = int(row["frames"])
            loss = {k: int(row[k]) for k in ("ring_dropped", "hist_dropped", "io_errors", "scan_truncated")}
        except (KeyError, TypeError, ValueError):
            bad += 1
            continue
        rows += 1
        if (row.get("event") or "tick") == "resume":
            resumes += 1
        frames += frames_row
        buckets = [a + b for a, b in zip(buckets, counts, strict=True)]
        loss_first = loss_first or loss
        loss_last = loss
        first_ms = ms if first_ms is None else first_ms
        last_ms = ms
        kept.append(",".join(str(row.get(k, "")) for k in FRAMES_HEADER.split(",")))
    lost = {k: loss_last[k] - loss_first[k] for k in loss_last} if loss_last else {}
    return {"rows": rows, "bad_rows": bad, "frames": frames, "buckets": buckets, "resumes": resumes,
            "first_ms": first_ms, "last_ms": last_ms,
            "lost": sum(v for k, v in lost.items() if k in ("ring_dropped", "hist_dropped")), "kept": kept}


def hist_valid(h: dict[str, Any], window_s: float) -> str:
    """Why a histogram cannot be judged ('' when it can): it must hold frames, its buckets must add up to them, and it
    must hold a plausible number of rows and frames for its window (the script's floors)."""
    if not h.get("frames"):
        return "no frames in the window"
    if sum(h["buckets"]) != h["frames"]:
        return f"the buckets add up to {sum(h['buckets'])}, not to the {h['frames']} frames"
    if h["rows"] < MIN_ROW_FRACTION * window_s:
        return f"{h['rows']} rows in a {window_s:.0f} s window (need {MIN_ROW_FRACTION * window_s:.0f})"
    need = MIN_FRAME_RATE * window_s * 0.9
    if h["frames"] < need:
        return f"{h['frames']} frames in {window_s:.0f} s, fewer than the {need:.0f} expected"
    return ""


def hist_diff(a: dict[str, Any], b: dict[str, Any]) -> float:
    """Largest difference of a bucket's share of frames between two histograms (1.0 when one cannot be judged)."""
    if not a["frames"] or not b["frames"] or not sum(a["buckets"]) or not sum(b["buckets"]):
        return 1.0
    sa = [x / sum(a["buckets"]) for x in a["buckets"]]
    sb = [x / sum(b["buckets"]) for x in b["buckets"]]
    return max(abs(x - y) for x, y in zip(sa, sb, strict=True))


def compare_on_mask(probe: bytes, w: int, h: int, shot_a: Image, shot_b: Image) -> dict[str, Any]:
    """Compare a probe frame with Rosalina shot A on the pixels where shots A and B agree (the static mask)."""
    if (shot_a.width, shot_a.height) != (w, h) or (shot_b.width, shot_b.height) != (w, h) or len(probe) != w * h * 3:
        return {"size_match": False, "mask_pixels": 0, "mismatch": -1, "mask_fraction": 0.0}
    a, b = shot_a.rgb, shot_b.rgb
    mask = mismatch = 0
    for i in range(0, w * h * 3, 3):
        if a[i:i + 3] == b[i:i + 3]:
            mask += 1
            if probe[i:i + 3] != a[i:i + 3]:
                mismatch += 1
    return {"size_match": True, "mask_pixels": mask, "mismatch": mismatch, "mask_fraction": mask / (w * h)}


# ---- lane T's matrix file (testapp/fsmatrix/CSV.md is the contract) -------------------------------------
MATRIX_HEADER = "cell,mode,step,op,rc,val,outcome"
MATRIX_MODES = ("same", "two_archives", "session2")
SUM_OUTCOMES = frozenset({"none", "allowed", "refused", "stop_unexpected", "stop_size", "stop_close", "stop_mode"})
END_OUTCOMES = frozenset({"pass", "stop_unexpected", "stop_size", "stop_dir_refused", "stop_arm", "stop_csv", "stop_close",
                          "stop_mode"})
STEP_OUTCOMES = frozenset({"ok", "fail", "skip", "unexpected", "close_failed"})
VERIFY_OUTCOMES = frozenset({"ok", "missing", "present", "size", "size_unreadable", "read_failed", "content", "close_failed"})
STEP_FAIL = frozenset({"fail", "unexpected", "close_failed"})
RWHILE_CELL = "f_rw_while"


def evaluate_matrix(text: str) -> dict[str, Any]:
    """Read ``fsmatrix.csv`` as lane T writes it and decide whether PM0 may PASS.

    PASS needs (``problems`` empty): the header; every row well formed with a known outcome; an ``end`` row with outcome
    ``pass``; the ``begin`` row's ``val`` equal to the number of ``sum`` rows and to the ``end`` row's ``val``; at least
    one ``d_*`` cell and every ``d_*`` cell with a ``sum`` row of outcome ``allowed`` in all three modes; ``f_rw_while``
    with a ``sum`` row in all three modes; no ``verify``/``final`` row that is not ``ok``; no ``mode`` or ``setup`` row.
    A per-file ``refused`` is a finding, not a problem.  ``live_read_ok`` needs the R-while-W cell ``allowed`` in all three
    modes.  A file with no ``end`` row hung (the last ``begin`` without a ``sum`` names the cell) or lost power.
    """
    problems: list[str] = []
    lines = text.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] != "":
        problems.append("the last line is cut off (no line end)")
    lines = [ln for ln in lines if ln != ""]
    if not lines or lines[0].strip() != MATRIX_HEADER:
        problems.append(f"the header is not '{MATRIX_HEADER}'")
        lines = lines[1:] if lines and lines[0].startswith("cell,") else lines
    else:
        lines = lines[1:]
    sums: dict[tuple[str, str], str] = {}
    first_fail_rc: dict[tuple[str, str], str] = {}
    starts: list[tuple[str, str]] = []
    cells_seen: set[str] = set()
    planned: int | None = None
    end = "missing"
    done: int | None = None
    bad_rows = 0
    for number, line in enumerate(lines, start=2):
        parts = line.split(",")
        if len(parts) != 7:
            bad_rows += 1
            if bad_rows <= 3:
                problems.append(f"line {number} does not have 7 fields")
            continue
        cell, mode, step_s, op, rc, val_s, outcome = (p.strip() for p in parts)
        try:
            step, val = int(step_s), int(val_s)
            if not re.fullmatch(r"0x[0-9a-fA-F]{8}", rc):
                raise ValueError(rc)
        except ValueError:
            bad_rows += 1
            if bad_rows <= 3:
                problems.append(f"line {number} has a number that does not parse")
            continue
        key = (cell, mode)
        if cell == "matrix":
            if op == "begin":
                planned = val
            elif op == "end":
                end, done = outcome, val
                if outcome not in END_OUTCOMES:
                    problems.append(f"unknown end outcome '{outcome}'")
            elif op == "mode":
                problems.append(f"the final pass could not set up a mode ({outcome}, rc {rc})")
            continue
        if not cell.startswith(("f_", "d_")):
            problems.append(f"cell '{cell}' is neither f_ nor d_")
            continue
        if mode not in MATRIX_MODES:
            problems.append(f"{cell}: unknown mode '{mode}'")
            continue
        cells_seen.add(cell)
        if op == "begin" and step == -1:
            starts.append(key)
        elif op == "sum" and step == -1:
            if outcome not in SUM_OUTCOMES:
                problems.append(f"{cell}/{mode}: unknown verdict '{outcome}'")
            if key in sums:
                problems.append(f"{cell}/{mode}: two verdict rows")
            sums[key] = outcome
        elif op == "mode":
            problems.append(f"{cell}/{mode}: the mode could not be set up ({outcome}, rc {rc}): the Rosalina model is missing")
        elif op == "setup":
            problems.append(f"{cell}/{mode}: a file could not be set up ({outcome}, rc {rc})")
        elif step in (-2,) or op in ("verify", "final"):
            if outcome not in VERIFY_OUTCOMES:
                problems.append(f"{cell}/{mode}: unknown {op} outcome '{outcome}'")
            elif outcome != "ok":
                problems.append(f"{cell}/{mode}: {op} found '{outcome}'")
        elif step >= 0:
            if outcome not in STEP_OUTCOMES:
                problems.append(f"{cell}/{mode}: unknown step outcome '{outcome}'")
            elif outcome in STEP_FAIL and key not in first_fail_rc:
                first_fail_rc[key] = rc
    # ---- the end of the file: stop, hang, or pass
    hang = ""
    if end == "missing":
        open_cells = [k for k in starts if k not in sums]
        hang = f"{open_cells[-1][0]}/{open_cells[-1][1]}" if open_cells else "(final pass or clean-up)"
        problems.append(f"no end row: the app hung or lost power at {hang}")
    elif end.startswith("stop_"):
        at = next((f"{c}/{m}" for (c, m), o in sums.items() if o.startswith("stop_")), "")
        problems.append(f"the matrix stopped: {end}" + (f" at {at}" if at else ""))
    elif end != "pass" and end in END_OUTCOMES:
        problems.append(f"the matrix ended with '{end}'")
    for key, outcome in sums.items():
        if outcome.startswith("stop_") and not end.startswith("stop_"):
            problems.append(f"{key[0]}/{key[1]}: verdict {outcome} but the end row does not say stop")
    # ---- completeness
    if planned is None:
        problems.append("no 'matrix begin' row")
    elif planned != len(sums):
        problems.append(f"the begin row planned {planned} runs, the file has {len(sums)} verdict rows")
    if end == "pass" and done is not None and done != len(sums):
        problems.append(f"the end row says {done} runs passed, the file has {len(sums)} verdict rows")
    dir_cells = sorted(c for c in cells_seen if c.startswith("d_"))
    if not dir_cells:
        problems.append("no directory-level (d_) cell in the file")
    for cell in dir_cells:
        for mode in MATRIX_MODES:
            outcome = sums.get((cell, mode))
            if outcome is None:
                problems.append(f"{cell}/{mode}: no verdict row")
            elif outcome == "refused":
                problems.append(f"directory-level refusal: {cell}/{mode} (rc {first_fail_rc.get((cell, mode), '?')})")
            elif outcome == "none":
                problems.append(f"{cell}/{mode}: 'none' (no probe step ran): the directory model is missing")
    rwhile = {mode: sums.get((RWHILE_CELL, mode), "missing") for mode in MATRIX_MODES}
    for mode, outcome in rwhile.items():
        if outcome == "missing":
            problems.append(f"{RWHILE_CELL}/{mode}: no verdict row (the R-while-W cell must run in all three modes)")
        elif outcome == "none":
            problems.append(f"{RWHILE_CELL}/{mode}: 'none' (no probe step ran)")
    refused = [(k, o) for k, o in sums.items() if o == "refused"]
    allowed = sum(1 for o in sums.values() if o == "allowed")
    refused_cells = ", ".join(f"{c}/{m}({first_fail_rc.get((c, m), '?')})" for (c, m), _ in refused)
    return {
        "cells": len(sums), "allowed": allowed, "refused": len(refused), "refused_cells": refused_cells, "dir_cells": len(dir_cells),
        "planned": planned, "done": done, "end": end, "hang": hang,
        "rwhile_w": rwhile["session2"], "rwhile_modes": "/".join(f"{m}={o}" for m, o in rwhile.items()),
        "live_read_ok": all(o == "allowed" for o in rwhile.values()), "problems": problems,
    }


def estimate_clock(samples: list[list[float]], answer_ms: float, margin_ms: float, ppm: float) -> dict[str, Any]:
    """The fit's width, drift and tick rate from samples ``[app_ms, t_go, t_seen]`` of one boot (plan H13).

    Per sample the offset (app_ms - server_ms) lies in [app_ms - t_seen, app_ms - t_go].  Samples are grouped in
    bins of ``PM9_BIN_S`` seconds; a bin's offset is in [max lo, min hi].  The drift is the move of the midpoint of
    the first bin to the last bin over the time between them (bins are short, so their own drift is negligible).
    Bounds *cross* when a bin is empty of any offset (lo > hi + margin) or two neighbouring bins are further apart
    than the margin plus the ppm bound allows (a clock jump).
    """
    if len(samples) < PM9_MIN_SAMPLES:
        return {"enough": False, "samples": len(samples), "span_s": 0.0}
    ordered = sorted(samples, key=lambda s: s[1] + s[2])
    bins: dict[int, list[tuple[float, float, float]]] = {}
    for app, t_go, t_seen in ordered:
        bins.setdefault(int((t_go + t_seen) / 2000.0 // PM9_BIN_S), []).append((app - t_seen, app - t_go, (t_go + t_seen) / 2.0))
    cells = [(max(c[0] for c in group), min(c[1] for c in group), statistics.fmean(c[2] for c in group))
             for _, group in sorted(bins.items())]
    span_ms = cells[-1][2] - cells[0][2]
    if span_ms < PM9_MIN_SPAN_S * 1000.0:
        return {"enough": False, "samples": len(samples), "span_s": span_ms / 1000.0}
    crossed = any(lo > hi + margin_ms for lo, hi, _ in cells)
    for (lo1, hi1, t1), (lo2, hi2, t2) in zip(cells, cells[1:], strict=False):
        allowed = margin_ms + ppm * 1e-6 * (t2 - t1)
        crossed = crossed or max(lo2 - hi1, lo1 - hi2) > allowed
    (lo1, hi1, t1), (lo2, hi2, t2) = cells[0], cells[-1]
    drift = ((lo2 + hi2) / 2.0 - (lo1 + hi1) / 2.0) / span_ms
    resolution = ((hi1 - lo1) + (hi2 - lo2)) / 2.0 / span_ms
    return {"enough": True, "samples": len(samples), "span_s": span_ms / 1000.0,
            "max_width_ms": max(hi - lo for lo, hi, _ in cells), "crossed": crossed, "drift_ppm": drift * 1e6,
            "resolution_ppm": abs(resolution) * 1e6, "rate_hz": 268_111_856 * (1.0 + drift),
            "answer_half_ms": answer_ms / 2.0}


# ---- one console call's Effect ---------------------------------------------------------------------------
class CallScope:
    """The ``Effect`` of ONE sending call: ``mark`` / ``clear`` set a flag, ``time_left_s`` counts down from the deadline
    the rig named (H2's ``files_deadline_s``).  ``marked`` is True from the first byte of a marker or open packet until the
    verdict is known: while it is True, any exit of the call is UNKNOWN."""

    def __init__(self, clock: Any, deadline_s: float) -> None:
        self._clock, self._t0, self._deadline = clock, clock.mono(), float(deadline_s)
        self.marked, self.text = False, ""
        self.effect = Effect(self._mark, self._clear, self.time_left_s)

    def _mark(self, text: str) -> None:
        self.marked, self.text = True, text

    def _clear(self) -> None:
        self.marked = False

    def time_left_s(self) -> float:
        return self._deadline - (self._clock.mono() - self._t0)


# ---- dependencies -------------------------------------------------------------------------------------
class _RealClock:
    """Real time for the script and for ``RunStore`` (it only calls ``wall``)."""

    def wall(self) -> float:
        return time.time()

    def mono(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(max(0.0, seconds))

    def console_time(self) -> None:
        return None

    def add_sample(self, sample: object) -> None:
        return None


def _no_rig(_args: argparse.Namespace, _directory: Path) -> Rig:
    raise RigUnavailable("this build has no connected rig: the main loop wires tools/phase3_rig.py (ProbeService, the files "
                         "service and the GDB client) into deps.rig_factory at merge")


def _real_rig(args: argparse.Namespace, directory: Path) -> Rig:
    """The real console (review B1): the server's own services, wired in ``tools/phase3_rig.py``.  Imported late, so the rows and
    their tests need neither the GDB client nor the files service."""
    from tools.phase3_rig import real_rig_factory  # noqa: PLC0415

    return real_rig_factory(args, directory)


@dataclass
class Deps:
    """Everything the script touches outside itself; tests override pieces.  ``main()`` with no ``deps`` uses the real rig."""

    clock: Any = field(default_factory=_RealClock)
    say: Callable[[str], None] = print
    ask: Callable[[str], str] = input
    rig_factory: Callable[[argparse.Namespace, Path], Rig] = _no_rig
    latch_reader: Callable[[Path], str | None] = read_latch
    latch_writer: Callable[[str, Path], Any] = write_pending
    lock_factory: Callable[[Path], MachineLock] = MachineLock


# ---- the sitting ----------------------------------------------------------------------------------------
class Sitting:
    """One run of the script: state, transcript, rig, and the rows."""

    def __init__(self, args: argparse.Namespace, deps: Deps, rig: Rig, run: RunStore, directory: Path,
                 state: dict[str, Any]) -> None:
        self.args, self.deps, self.rig, self.run, self.dir, self.state = args, deps, rig, run, directory, state
        self.clock = deps.clock
        self.proc8: str = args.proc8
        self.app: str = args.app                        # the manifest name: the key of H2's hush windows
        self.params = rig.params()
        self.hush = HushWindows(directory, self.clock.wall, self.clock.mono)
        self.rows: dict[str, dict[str, Any]] = state["rows"]
        self.ctx: dict[str, Any] = state["ctx"]
        self.results_path = Path(args.results)
        self.state_path = Path(args.state_file) if args.state_file else directory / STATE_FILE
        self.current = ""
        self.sigint_seen = False
        self.open_error_seen = False
        try:
            self.open_base = int(rig.open_error_count())     # per process: every start takes its own base (M4)
        except RigError:
            self.open_base = 0

    # -- output and prompts --
    def say(self, text: str) -> None:
        self.deps.say(text)

    def attended(self, text: str) -> str:
        """Print what Guy must do and wait for Enter; ``stop`` ends the sitting.  Returns what he typed."""
        self.say(f"\n>>> {text}")
        reply = self.deps.ask("    [Enter when done, 'stop' to stop] ").strip()
        if reply.lower() in {"stop", "s"}:
            raise SittingStop(f"stopped by Guy at: {self.rows[self.current].get('step', '')}" if self.current else "stopped by Guy")
        return reply

    def yes(self, text: str) -> bool:
        reply = self.deps.ask(f"    ? {text} [y/n] ").strip().lower()
        if reply in {"stop", "s"}:
            raise SittingStop("stopped by Guy")
        return reply.startswith("y")

    def sleep(self, seconds: float) -> None:
        self.clock.sleep(seconds)

    # -- state and results --
    def now_utc(self) -> str:
        return datetime.fromtimestamp(self.clock.wall(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def today_utc(self) -> str:
        return datetime.fromtimestamp(self.clock.wall(), UTC).strftime("%Y-%m-%d")

    def preflight(self) -> None:
        """The [Mac] gates (review m10): a dated yes each before the first console byte. A "no", or a stop, ends the sitting with
        nothing sent. An answer of an earlier day stands unless the gate is ``daily`` (the build of the day)."""
        today, done = self.today_utc(), self.ctx.setdefault("mac_gates", {})
        todo = [(gid, text, daily) for gid, text, daily in MAC_GATES if done.get(gid) is None or (daily and done[gid] != today)]
        if not todo:
            return
        self.say("\nBefore the first console byte: the [Mac] gates (docs/phase3/reviews/INTEGRATED-REVIEW.md section 5). One dated yes each; "
                 "the answers are written into RESULTS.md.")
        for gid, text, _daily in todo:
            if not self.yes(f"[gate {gid}] {text}"):
                raise SittingStop(f"[Mac] gate {gid} has not passed ({text}). Nothing was sent; do it, then run again")
            done[gid] = today
            self.save()

    def save(self) -> None:
        _atomic_write(self.state_path, json.dumps(self.state, sort_keys=True))

    def begin(self, rid: str, *, keep: bool = False) -> dict[str, Any]:
        row = self.rows.setdefault(rid, {"status": NOT_RUN, "numbers": {}, "note": "", "utc": "", "step": ""})
        if not keep:
            row.update(numbers={}, note="", step="")
        self.current = rid
        return row

    def step(self, text: str) -> None:
        self.rows[self.current]["step"] = text
        self.save()

    def num(self, key: str, value: Any) -> None:
        self.rows[self.current]["numbers"][key] = value

    def finish(self, rid: str, status: str, note: str) -> None:
        row = self.rows.setdefault(rid, {"status": NOT_RUN, "numbers": {}, "note": "", "utc": "", "step": ""})
        row.update(status=status, note=note, utc=self.now_utc(), step="")
        self.save()
        self.write_results()
        self.say(f"[{rid}] {status}: {note}")

    def rowstate(self, rid: str) -> dict[str, Any]:
        return self.state["rowstate"].setdefault(rid, {})

    def evidence(self, name: str, data: str | bytes) -> str:
        """Keep raw evidence in the run folder; returns the file name (empty when there is no run folder)."""
        info = self.run.current()
        if info is None:
            return ""
        try:
            _atomic_write(Path(info.folder) / name, data)
        except OSError as exc:
            self.say(f"warning: the evidence file {name} could not be written ({exc})")
            return ""
        return name

    def exit_level(self) -> str:
        """The exit level the rows reached (plan 12.1/12.2): E-full, E-files or E-min; Part B adds the exit run."""
        status = {r: self.rows.get(r, {}).get("status", NOT_RUN) for r in TABLE_ORDER}
        slow = any("PROBE_FRAME_TOO_SLOW" in self.rows.get(r, {}).get("note", "") for r in ("PM4", "PM5", "PM7"))
        if slow:
            return "E-min (frames do not fit probe_frame_max_s; this does not close Phase 3)"
        if all(s == PASS for s in status.values()):
            return "E-full (all rows PASS; Part B decides the exit)"
        if all(status[r] == PASS for r in TABLE_ORDER if r != "PM6") and status["PM6"] == NOT_RUN:
            return "E-files (PM6 and peek move to a later sitting)"
        return "not reached (a row is FAIL or NOT RUN)"

    def write_results(self) -> None:
        lines = ["| Row | Hypothesis | Result | Raw numbers | Note | When (UTC) |", "|---|---|---|---|---|---|"]
        for rid in TABLE_ORDER:
            row = self.rows.get(rid, {"status": NOT_RUN, "numbers": {}, "note": "not yet run", "utc": ""})
            numbers = "; ".join(f"{k}={_fmt(v)}" for k, v in row["numbers"].items()) or "-"
            lines.append(f"| {rid} {ROWS[rid][0]} | {ROWS[rid][1]} | {row['status']} | {_cell(numbers)} | "
                         f"{_cell(row['note'] or '-')} | {row['utc'] or '-'} |")
        flags = []
        for flag, needed in FLAG_ROWS.items():
            done = [r for r in needed if self.rows.get(r, {}).get("status") == PASS]
            verdict = "all rows PASS" if len(done) == len(needed) else f"not yet: {', '.join(r for r in needed if r not in done)}"
            flags.append(f"- `{flag}`: {verdict} (rows {', '.join(needed)}). Guy clears the flag in `calibration.toml`; this script never does.")
        finding = self.rows.get("PM0", {}).get("numbers", {}).get("finding") or "none"
        gates = [f"- {gid} ({self.ctx.get('mac_gates', {}).get(gid) or 'not answered'}): {text}" for gid, text, _d in MAC_GATES]
        block = "\n".join(["<!-- phase3-rows:begin -->", *lines, "", f"Exit level reached: {self.exit_level()}",
                           f"PM0 finding: {finding}", "", "Flags the rows would justify:", *flags,
                           "", "[Mac] gates answered before the first console byte (a dated yes each):", *gates,
                           "<!-- phase3-rows:end -->"])
        existing = ""
        with contextlib.suppress(OSError):
            existing = self.results_path.read_text(encoding="utf-8")
        pattern = re.compile(r"<!-- phase3-rows:begin -->.*?<!-- phase3-rows:end -->", re.DOTALL)
        if pattern.search(existing):
            text = pattern.sub(lambda _m: block, existing)
        else:
            text = (existing.rstrip() + "\n\n" if existing.strip() else "# Phase 3 results\n\n"
                    "Written by `tools/phase3_rows.py`. A row is `PASS`, `FAIL` or `NOT RUN`; the raw numbers are kept.\n\n") + block + "\n"
        _atomic_write(self.results_path, text)

    # ===================================================================== the console calls, all through here
    def local(self, name: str, *args: Any) -> Any:
        """A rig call that touches nothing (clock, counters, flags, the fit, a deadline): a ``RigError`` ends the row."""
        try:
            return getattr(self.rig, name)(*args)
        except RigError as exc:
            raise RowStop(FAIL, f"{name}: {exc}") from exc

    def server_ms(self) -> float:
        return float(self.local("server_ms"))

    def fit(self) -> Fit | None:
        return self.local("fit")

    def has_flag(self, name: str) -> bool:
        return bool(self.local("has_flag", name))

    def _hush_gate(self) -> None:
        """H2's own record, ``*`` entry (a damaged file) included: no probe packet while a window is open."""
        window = self.hush.active(self.app)
        if window is not None:
            left = max(0.0, self.hush.remaining_s(window))
            raise RowStop(NOT_RUN, f"PROBE_HUSHED: a hush window for {window.app} is open for another {left:.0f} s"
                                   f"{' (the hush file is unreadable: delete it by hand once the app is quiet)' if window.app == '*' else ''}; "
                                   "no probe request is sent")

    def _guard_ready(self) -> None:
        """Before every sending call: the ledger and the latch records are read again (the guard may have set one)."""
        pending = UnknownLedger(self.dir).state()
        if pending.blocks:
            raise SittingStop(f"the UNKNOWN list is not empty ({pending.describe()}); nothing more is sent")
        latch = self.deps.latch_reader(self.dir)
        if latch:
            raise SittingStop(f"a latch is on record ({latch}); nothing more is sent")

    def _open_check(self) -> None:
        """The first server-side vFile open error, in ANY row, stops the sitting (m14, m15): one leaked handle is a finding."""
        errors = int(self.local("open_error_count")) - self.open_base
        if errors > 0 and not self.open_error_seen:
            self.open_error_seen = True
            if self.current:
                self.num("open_errors", errors)
            raise SittingStop(f"stop rule (m14): {errors} server-side vFile open error(s); nothing more is sent. "
                              "One leaked handle is a finding; the request design goes back to review", row_status=FAIL)

    def _on_sigint(self, _signum: int, _frame: Any) -> None:
        self.sigint_seen = True

    @contextlib.contextmanager
    def _sigint_held(self):
        """Ctrl-C does not cut a sending call: the flag is set and the sitting stops between calls."""
        self.sigint_seen = False
        previous = None
        if threading.current_thread() is threading.main_thread():
            with contextlib.suppress(ValueError, OSError):
                previous = signal.signal(signal.SIGINT, self._on_sigint)
        try:
            yield
        finally:
            if previous is not None:
                with contextlib.suppress(ValueError, OSError, TypeError):
                    signal.signal(signal.SIGINT, previous)

    def call(self, name: str, *args: Any, **kwargs: Any) -> Outcome:
        """One SENDING rig call: guards, hush check, the call with its ``Effect``, its transcript line, the UNKNOWN rule.

        Every exit is recorded.  What escapes the call (an exception after the first written byte, a ``KeyboardInterrupt``,
        an unmapped exception, a mark that was never cleared) is UNKNOWN: the ledger entry, the latch, and the sitting stops.
        Only a typed ``RigError`` raised before ``mark()`` means nothing was sent."""
        if name not in SENDING:
            raise ValueError(f"{name} is not a sending rig method")
        self._guard_ready()
        if name in PROBE_TOOLS:
            self._hush_gate()
        deadline = float(PUT_DEADLINE_S if name == "put" else self.local("deadline_s", name, *args))
        scope = CallScope(self.clock, deadline)
        with self._sigint_held():
            out: Outcome
            try:
                out = getattr(self.rig, name)(*args, effect=scope.effect, **kwargs)
            except RigError as exc:
                if not scope.marked:                                 # nothing was written: a typed "no packet" exit
                    self.record_line(name, args, kwargs, FAILED, "RIG_ERROR", str(exc))
                    raise RowStop(NOT_RUN if isinstance(exc, RigUnavailable) else FAIL, f"{name}: {exc}") from exc
                out = Outcome(UNKNOWN, "RIG_ERROR_AFTER_SEND", f"{exc}; {scope.text}")
            except BaseException as exc:  # noqa: BLE001 - a KeyboardInterrupt and a bug count too: something may be on the wire
                out = Outcome(UNKNOWN, "CALL_ESCAPED", f"{type(exc).__name__}: {exc}; {scope.text}".strip("; "))
            else:
                if not isinstance(out, Outcome):
                    out = Outcome(UNKNOWN, "BAD_RIG_RETURN", f"{name} returned {type(out).__name__}, not an Outcome")
                elif scope.marked and out.kind != UNKNOWN:
                    out = Outcome(UNKNOWN, "MARK_NOT_CLEARED", f"the call ended {out.kind} {out.reason} with its pending mark "
                                                              f"still set: {scope.text}")
            self.record(name, args, kwargs, out)
        if out.kind == UNKNOWN:
            raise SittingStop(f"{name} came back UNKNOWN ({out.reason}): {out.text}", row_status=FAIL, unknown=True)
        if self.sigint_seen:
            raise SittingStop(f"Ctrl-C during {name}: the call was finished and recorded first; nothing more is sent")
        self._open_check()
        self._sample(out)
        return out

    def _sample(self, out: Outcome) -> None:
        """Keep the answer's timing for PM9, and the fit's width after it (H13: judged on its maximum)."""
        data = out.data
        if not (out.ok and all(k in data for k in ("app_ms", "t_go_ms", "t_seen_ms", "nonce"))):
            return
        self.ctx.setdefault("samples", []).append(
            [data.get("pid", 0), data["nonce"], data["app_ms"], data["t_go_ms"], data["t_seen_ms"]])
        try:
            fit = self.rig.fit()
        except RigError:
            return
        if fit is not None:
            widths = self.ctx.setdefault("fit_width_ms", {})
            key = f"{data.get('pid', 0)}:{data['nonce']}"
            widths[key] = max(float(widths.get(key, 0.0)), max(0.0, fit.hi - fit.lo))

    def record_line(self, name: str, args: tuple, kwargs: dict, kind: str, reason: str, text: str) -> None:
        """One signed transcript line for one console call, whatever its exit."""
        shown = {"row": self.current, "args": [str(a)[:60] for a in args], **{k: str(v)[:60] for k, v in kwargs.items()}}
        entry = {"tool": f"phase3_rows:{name}", "args": shown,
                 "class": kind, "reason": reason, "latch": "", "text": text[:200], "console": True}
        try:
            self.run.record(entry)
        except RecordError as exc:
            self.latch(f"phase3_rows: transcript write failed: {exc}")
            raise SittingStop(f"the transcript line could not be written ({exc}); a latch is set",
                              row_status=FAIL, unknown=True) from exc

    def record(self, name: str, args: tuple, kwargs: dict, out: Outcome) -> None:
        self.record_line(name, args, kwargs, out.kind, out.reason, out.text)

    def latch(self, reason: str) -> None:
        with contextlib.suppress(Exception):
            self.deps.latch_writer(reason, self.dir)

    def read(self, name: str, *args: Any, status: str = FAIL) -> Any:
        """A fenced console READ (stat, ranged read, osdata, a screenshot listing or file): one transcript line for every
        exit.  A ``RigError`` ends the row with ``status``; anything else is a bug and propagates after its line."""
        try:
            result = getattr(self.rig, name)(*args)
        except RigError as exc:
            self.record_line(name, args, {}, FAILED, "RIG_ERROR", str(exc))
            raise RowStop(status, f"{name} {' '.join(str(a)[:80] for a in args)}: {exc}") from exc
        except BaseException as exc:
            with contextlib.suppress(SittingStop):
                self.record_line(name, args, {}, FAILED, "ESCAPED", f"{type(exc).__name__}: {exc}")
            raise
        summary = (f"{len(result)} bytes" if isinstance(result, (bytes, bytearray)) else
                   f"{len(result)} names" if isinstance(result, list) else str(result)[:80])
        self.record_line(name, args, {}, OK, "", summary)
        self._open_check()
        return result

    def stat(self, path: str) -> StatInfo:
        return self.read("stat", path)

    def size(self, path: str) -> int:
        return self.read("size", path)

    def read_range(self, path: str, offset: int, length: int) -> bytes:
        return self.read("read_range", path, offset, length)

    def pid(self) -> int | None:
        return self.read("pid_of", self.proc8, status=NOT_RUN)

    def read_all(self, path: str, size: int) -> bytes:
        """The whole of a file nobody holds open, in the rig's pieces."""
        return self.read_all_from(path, 0, size)

    def shot(self, screen: int, label: str) -> Image:
        """A Rosalina screenshot, taken by Guy by hand (no input is ever sent by this script): list, ask, list, read."""
        before = set(self.read("shot_names", screen, status=NOT_RUN))
        self.attended(f"Take a Rosalina screenshot BY HAND now ({label} screen is the one that counts): open the Rosalina menu "
                      "and take the screenshot, then close the menu. Press Enter when the console is back on the app.")
        waited = 0.0
        while True:
            new = sorted(set(self.read("shot_names", screen, status=NOT_RUN)) - before)
            if new:
                return self.read("read_shot", new[-1], status=NOT_RUN)
            if waited >= SHOT_WAIT_S:
                raise RowStop(NOT_RUN, f"no new Rosalina screenshot of the {label} screen appeared on the card")
            self.sleep(2.0)
            waited += 2.0

    def png(self, name: str, image: Image) -> str:
        try:
            return self.evidence(name, encode_png(Pixels(image.width, image.height, image.rgb)))
        except ImageError:
            return ""

    def wait_closed(self) -> None:
        """Wait until the test app is gone (osdata), up to ``APP_CLOSE_WAIT_S``."""
        waited = 0.0
        while self.pid() is not None:
            if waited >= APP_CLOSE_WAIT_S:
                raise RowStop(NOT_RUN, "the test app is still running")
            self.sleep(2.0)
            waited += 2.0

    def wait_running(self, *, not_pid: int | None = None) -> int:
        waited = 0.0
        while True:
            pid = self.pid()
            if pid is not None and pid != not_pid:
                return pid
            if waited >= APP_CLOSE_WAIT_S:
                raise RowStop(NOT_RUN, "the test app did not start")
            self.sleep(2.0)
            waited += 2.0

    def wait_hush_over(self) -> None:
        while True:
            window = self.hush.active(self.app)
            if window is None:
                return
            self.sleep(min(5.0, max(0.5, self.hush.remaining_s(window) + 0.5)))

    def sit_out(self, seconds: float) -> None:
        """Wait ``seconds`` with osdata only (no file is opened, no probe request is sent)."""
        waited = 0.0
        while waited < seconds:
            chunk = min(30.0, seconds - waited)
            self.sleep(chunk)
            waited += chunk
            if self.pid() is None:
                raise RowStop(FAIL, f"the test app stopped running {waited:.0f} s into the window")

    # -- histograms: windows are chosen by frames.csv's own ms column, and the file is read only after the app closed --
    def frames_text(self) -> str:
        info = self.stat(FRAMES_CSV)
        if not info.exists:
            raise RowStop(FAIL, "frames.csv does not exist")
        size = self.size(FRAMES_CSV)
        offset = max(0, size - HIST_READ_MAX)
        return whole_lines(self.read_all_from(FRAMES_CSV, offset, size - offset), from_start=offset == 0)

    def read_all_from(self, path: str, offset: int, length: int) -> bytes:
        out = bytearray()
        while len(out) < length:
            piece = self.read_range(path, offset + len(out), length - len(out))
            if not piece:
                break
            out += piece
        return bytes(out)

    def boot_block(self) -> dict[str, str]:
        info = self.stat(BOOT_TXT)
        if not info.exists:
            raise RowStop(FAIL, "boot.txt does not exist")
        block = last_block(self.read_all(BOOT_TXT, self.size(BOOT_TXT)).decode("utf-8", errors="replace"))
        if "start_ms" not in block or "build_id" not in block:
            raise RowStop(FAIL, "boot.txt's last block has no start_ms or build_id")
        return block

    def finalize(self) -> None:
        """The app is closed: read every histogram window still waiting and settle PM3a, PM3b, PM7."""
        pending = self.state["pending_hist"]
        if not pending:
            return
        try:
            block, text = self.boot_block(), self.frames_text()
        except RowStop as stop:
            self.say(f"histograms still waiting: {stop.note}")
            return
        for rid in [r for r in ("PM3a", "PM3b", "PM7") if r in pending]:
            window = pending.pop(rid)
            self.state["hist"][rid] = self._read_window(rid, window, block, text)
        self.save()
        for rid in ("PM3a", "PM3b", "PM7"):
            if rid in self.state["hist"] and self.rows.get(rid, {}).get("status") == NOT_RUN and rid not in pending:
                self.judge_hist(rid)

    def _read_window(self, rid: str, win: dict[str, Any], block: dict[str, str], text: str) -> dict[str, Any]:
        start_ms = int(block["start_ms"])
        probe_build = "+probe" in block["build_id"]
        result: dict[str, Any] = {"window_s": 0.0, "problem": ""}
        if win["kind"] == "release" and probe_build:
            result["problem"] = f"the last boot is a probe build ({block['build_id']}), not the release app"
        elif win["kind"] == "probe" and not probe_build:
            result["problem"] = f"the last boot is not a probe build ({block['build_id']})"
        elif win["kind"] == "probe" and block.get("mcpprobe_nonce") and int(block["mcpprobe_nonce"], 16) != int(win["nonce"]):
            result["problem"] = "the last boot is another boot than the window's (the nonce differs)"
        if result["problem"]:
            return result
        if win["kind"] == "release":
            last = last_row_ms(text, start_ms)
            if last is None:
                result["problem"] = "frames.csv has no row of the release run"
                return result
            lo, hi, result["window_s"] = last - int(win["window_s"] * 1000), last, float(win["window_s"])
        else:
            span = (int(win["app_ms1"]) - int(win["app_ms0"])) % (1 << 32)
            lo, hi, result["window_s"] = start_ms + int(win["app_ms0"]), start_ms + int(win["app_ms0"]) + span, span / 1000.0
        parsed = parse_hist(text, lo, hi)
        kept = parsed.pop("kept")
        parsed.update(window_s=result["window_s"], problem="", lo_ms=lo, hi_ms=hi, start_ms=start_ms, build_id=block["build_id"])
        self.evidence(f"{rid.lower()}_window.csv", FRAMES_HEADER + "\n" + "\n".join(kept) + "\n")
        return parsed

    def judge_hist(self, rid: str) -> None:
        """Settle PM3a, PM3b or PM7 from its histogram (PM3b and PM7 compare with a baseline)."""
        hist, row = self.state["hist"][rid], self.rows[rid]
        if hist.get("problem"):
            self.finish(rid, FAIL if rid == "PM3a" else NOT_RUN, f"histogram window cannot be read: {hist['problem']}")
            return
        row["numbers"].update(frames=hist["frames"], rows=hist["rows"], lost=hist["lost"], window_s=round(hist["window_s"], 1),
                              buckets="/".join(str(b) for b in hist["buckets"]), csv_window=f"{rid.lower()}_window.csv")
        why = hist_valid(hist, hist["window_s"])
        if hist["lost"] or hist["bad_rows"]:
            self.finish(rid, FAIL, f"frames.csv shows lost data or unreadable rows (lost={hist['lost']}, bad_rows={hist['bad_rows']})")
            return
        if why:
            self.finish(rid, FAIL, f"the histogram is not usable: {why} (the {MIN_FRAME_RATE:.0f} fps and the row floor are the script's, not the plan's)")
            return
        if rid == "PM3a":
            self.finish(rid, PASS, f"{hist['frames']} frames in {hist['window_s']:.0f} s; release baseline kept "
                                   f"({MIN_FRAME_RATE:.0f} fps floor is the script's, not the plan's)")
            return
        base_id = "PM3b" if rid == "PM7" and "PM3b" in self.state["hist"] else "PM3a"
        if base_id not in self.state["hist"] or self.state["hist"][base_id].get("problem"):
            row["note"] = f"waiting for a usable {base_id} histogram"
            return
        diff = hist_diff(hist, self.state["hist"][base_id])
        row["numbers"].update(baseline=base_id, max_bucket_diff_pct=round(diff * 100, 3))
        if diff >= HIST_TOLERANCE:
            self.finish(rid, FAIL, f"a bucket's share of frames differs by {diff * 100:.2f} points from {base_id} (limit {HIST_TOLERANCE * 100:.0f})")
        else:
            self.finish(rid, PASS, f"largest bucket share difference {diff * 100:.2f} points vs {base_id}")

    # =================================================================== rows
    def _need(self, data: dict[str, Any], *keys: str) -> list[int]:
        """The named integer fields of an answer; a missing one is NOT RUN (a row never PASSes on missing data)."""
        missing = [k for k in keys if k not in data or data[k] is None]
        if missing:
            raise RowStop(NOT_RUN, f"the answer has no {', '.join(missing)}: the row cannot be judged")
        return [int(data[k]) for k in keys]

    def row_pm3a(self) -> tuple[str | None, str]:
        self.begin("PM3a")
        self.step("release app check")
        if self.pid() is None:
            self.attended("Start the RELEASE test app (the build without the probe) and leave it running. "
                          "3D slider at 0. Press Enter when it shows its counters.")
        if self.pid() is None:
            raise RowStop(NOT_RUN, "the release test app is not running")
        self.step("5 minute window (osdata only; no file is touched)")
        self.say(f"PM3a: the release app runs {HIST_WINDOW_S + PM3A_MARGIN_S:.0f} s; frames.csv is read after it is closed.")
        self.num("window_s", HIST_WINDOW_S)
        self.sit_out(HIST_WINDOW_S + PM3A_MARGIN_S)
        self.step("close the release app, then read frames.csv")
        self.attended("Close the release test app (HOME, then Close). The script then reads frames.csv with no one holding it.")
        self.wait_closed()
        self.state["pending_hist"]["PM3a"] = {"kind": "release", "window_s": HIST_WINDOW_S}
        self.save()
        self.finalize()
        return None, "histogram not read yet"          # None: judge_hist settled the row, or it stays NOT RUN

    # ---- PM0: lane T's matrix, armed once; no probe packet before the verdict (R pre-review M2, M3) ----
    def _pm0_preconditions(self) -> None:
        today = self.today_utc()
        if self.ctx.get("phase0_matrix_ok_on") != today:
            self.say("PM0 first asks about the earlier matrix run (Phase 0, the FSMATRIX=1 build in its first sitting).")
            if not self.yes("Does Phase 0's RESULTS.md show the FS matrix ran and was NOT a stop, and was the FAT check "
                            "(fsck_msdos -n) after that first armed run clean?"):
                raise RowStop(NOT_RUN, "no passing Phase 0 matrix result: a directory-level stop there sends the design back to review; "
                                       "PM0 does not run")
            self.ctx["phase0_matrix_ok_on"] = today
            self.save()
        if self.ctx.get("sd_copy_on") != today:
            self.say("PM0 tests what the file system permits, on the card that holds your saves. Make a FRESH copy of the SD card first "
                     "(the Phase 0 copy is older than the saves on the card).")
            if not self.yes("Is a fresh copy of the SD card (made today, before this matrix run) on the Mac, finished and checked?"):
                raise RowStop(NOT_RUN, "no fresh copy of the SD card yet; PM0 does not run without it")
            self.ctx["sd_copy_on"] = today
            self.save()

    def _pm0_arm(self, rs: dict[str, Any]) -> None:
        self.step("install the MCPPROBE=1 build")
        self.attended("Install the MCPPROBE=1 build of the test app with FBI. Do NOT start it. Close the test app if it is running.")
        if self.pid() is not None:
            raise RowStop(NOT_RUN, "the test app is running: arm.txt is written only while it is not")
        folder = self.stat(FSMATRIX_DIR)
        if not folder.exists:  # existence only: Luma's stat cannot tell a folder from a file
            raise RowStop(NOT_RUN, f"{FSMATRIX_DIR} does not exist: make the empty folder on the card (RUNBOOK step 1), then run again")
        if self.stat(STOP_FILE).exists:
            raise RowStop(NOT_RUN, f"{STOP_FILE} exists: an earlier matrix stopped. Check the card on the Mac (fsck_msdos -n), "
                                   "then delete stop.txt by hand. The script never arms while it exists")
        # the CSV on the card now (a Phase 0 run left one): remember its hash, so a stale file is never read as this run's result
        before = self.stat(MATRIX_CSV)
        rs["before_sha"] = hashlib.sha1(self.read_all(MATRIX_CSV, self.size(MATRIX_CSV))).hexdigest() if before.exists else ""
        self.step("write arm.txt")
        if not self.stat(ARM_FILE).exists:
            out = self.call("put", ARM_FILE, b"arm\n")
            if not out.ok:
                raise RowStop(NOT_RUN, f"arm.txt not written: {out.kind} {out.reason} {out.text}")
        if not self.stat(ARM_FILE).exists:
            raise RowStop(NOT_RUN, "arm.txt is not on the card after the put")
        rs["armed"] = True
        self.save()

    def row_pm0(self) -> tuple[str, str]:
        self.begin("PM0")                                    # a restart after an arm keeps no numbers of the earlier attempt
        rs = self.rowstate("PM0")
        self._pm0_preconditions()
        if not rs.get("armed"):
            self._pm0_arm(rs)
        self.step("run the matrix, then close the app")
        reply = self.attended(
            "Start the MCPPROBE=1 build now. The matrix runs once and takes seconds (30 runs). Wait until its screen shows "
            "'FSMATRIX pass: the probe may start' or 'FSMATRIX STOP: <name>'. Then close the app (HOME, then Close) and press Enter. "
            "If the screen has not changed for 60 seconds, hold POWER to turn the console off, and type 'hung' instead.")
        if reply.lower().startswith("hung"):
            rs["armed"] = False
            self.save()
            raise RowStop(FAIL, "the app hung and the console was powered off. Check the SD card on the Mac (fsck_msdos -n) before "
                                "anything else; the last 'begin' row of fsmatrix.csv names the cell. PM1 onwards do not run")
        self.wait_closed()
        self.step("read fsmatrix.csv")
        rs["armed"] = False                                  # the flag is spent whatever the verdict
        self.save()
        if self.stat(ARM_FILE).exists:
            raise RowStop(FAIL, "arm.txt is still on the card: the matrix did not run this time (the wrong build, or it was never started)")
        info = self.stat(MATRIX_CSV)
        if not info.exists:
            raise RowStop(FAIL, "fsmatrix.csv does not exist after the matrix: the matrix did not run this time")
        raw = self.read_all(MATRIX_CSV, self.size(MATRIX_CSV))
        self.num("csv_bytes", len(raw))
        self.num("csv_sha1", hashlib.sha1(raw).hexdigest()[:12])
        self.num("csv_file", self.evidence("fsmatrix.csv", raw))
        if hashlib.sha1(raw).hexdigest() == rs.get("before_sha"):
            raise RowStop(FAIL, "fsmatrix.csv is the same file as before the arm: the matrix did not run this time")
        verdict = evaluate_matrix(raw.decode("utf-8", errors="replace"))
        problems = verdict.pop("problems")
        for key, value in verdict.items():
            if key != "hang":
                self.num(key, value)
        stopped = self.stat(STOP_FILE).exists
        self.num("stop_txt", stopped)
        if stopped:
            problems.append("stop.txt is on the card: check the card on the Mac (fsck_msdos -n) and delete stop.txt by hand")
        if problems:
            raise RowStop(FAIL, "stop rule: " + "; ".join(problems) + ". PM1 onwards do not run; the request design goes back to review")
        block = self.boot_block()
        if "+probe" not in block["build_id"]:
            raise RowStop(FAIL, f"the app that ran is not the MCPPROBE=1 build (build id {block['build_id']})")
        finding = ""
        if not verdict["live_read_ok"]:
            finding = (f"R-while-W is not allowed in all three modes ({verdict['rwhile_modes']}), so Phase 1 reads of a held log "
                       "can leak a handle (HO-2, a Phase 1 erratum)")
        elif verdict["allowed"]:
            finding = "sharing is not enforced: apps must not rely on FS sharing (INTEGRATION.md)"
        self.num("finding", finding or "none")
        self.step("start the app again")
        self.attended("The matrix passed. Start the MCPPROBE=1 build again. Wait until the screen shows its counters running "
                      "(the probe is up), then press Enter.")
        self.wait_running()
        if not self.yes("Does the screen show the counters running?"):
            raise RowStop(NOT_RUN, "the app is not up after the matrix; PM1 needs it")
        note = (f"{verdict['cells']} runs planned and done, {verdict['allowed']} allowed, {verdict['refused']} refused"
                f"{' (' + verdict['refused_cells'] + ')' if verdict['refused_cells'] else ''}; R-while-W {verdict['rwhile_modes']}; "
                "note: session2 has the app's own process id, so if the file system keys sharing by process the matrix "
                "under-models Rosalina")
        if finding:
            note += ". FINDING: " + finding
        return PASS, note

    # ---- PM1, PM2 ----
    def row_pm1(self) -> tuple[str, str]:
        self.begin("PM1")
        self.step("hello")
        hello = self.call("hello")
        if not hello.ok:
            raise RowStop(FAIL, f"hello: {hello.kind} {hello.reason} {hello.text}")
        header = hello.data.get("header", {})
        bits = int(header.get("state", 0))
        self.num("folder_exists", self._folder_exists())
        self.num("files_ok", bool(bits >> STATE_BIT_FILES_OK & 1))
        self.num("init_error", bool(bits >> STATE_BIT_INIT_ERROR & 1))
        self.num("poll_ms", header.get("poll_ms"))
        last = hello.data
        for i in range(PM1_REQUESTS):
            self.step(f"state request {i + 1}")
            out = self.call("state")
            if not out.ok:
                raise RowStop(FAIL, f"state request {i + 1}: {out.kind} {out.reason} {out.text}")
            last = out.data
        session, seq = self._need(last, "session", "seq")
        poll_errors, = self._need(last["header"], "poll_errors")
        self.sleep(2 * self.params.probe_check_ms / 1000.0 + 2 * float(header.get("poll_ms", 250)) / 1000.0)
        newest = [self.stat(rsp_name(self.proc8, session, q)).exists for q in (seq, seq - 1)]
        # the app keeps the newest two answers: every older one of this session must be gone (bounded look)
        old = [self.stat(rsp_name(self.proc8, session, q)).exists for q in range(max(1, seq - 1 - PM1_CLEANUP_NAMES), seq - 1)]
        self.num("requests", PM1_REQUESTS)
        self.num("last_seq", seq)
        self.num("newest_two_present", all(newest))
        self.num("older_answers_checked", len(old))
        self.num("older_answers_left", sum(old))
        self.num("poll_errors", poll_errors)
        self.num("open_errors", int(self.local("open_error_count")) - self.open_base)
        numbers = self.rows["PM1"]["numbers"]
        problems = []
        if not numbers["folder_exists"]:
            problems.append("the probe folder is missing")
        if not numbers["files_ok"] or numbers["init_error"]:
            problems.append("state bits: files_ok clear or init_error set")
        if numbers["poll_errors"]:
            problems.append(f"{numbers['poll_errors']} app-side poll errors")
        if not numbers["newest_two_present"]:
            problems.append("the newest two answers are not both in the folder")
        if numbers["older_answers_left"]:
            problems.append("answers older than the clean-up rule allows are still there")
        if problems:
            return FAIL, "; ".join(problems)
        return PASS, "folder, listing, answers and clean-up as designed; no server-side open error"

    def _folder_exists(self) -> bool:
        info = self.stat(probe_folder(self.proc8))
        return info.exists  # existence only (Luma's stat cannot tell a folder)

    def row_pm2(self) -> tuple[str, str]:
        rs = self.rowstate("PM2")
        row = self.begin("PM2", keep=bool(rs.get("done")))
        hello = self.call("hello")
        if not hello.ok:
            raise RowStop(FAIL, f"hello: {hello.kind} {hello.reason} {hello.text}")
        ident = [int(hello.data["pid"]), int(hello.data["nonce"])]
        if rs.get("ident") != ident or "baseline" not in rs:
            if rs.get("done"):                                # another boot than the earlier attempt: its numbers mean nothing
                self.say("PM2: the app restarted since the last attempt; the 200 requests start again from zero")
                row.update(numbers={})
                self.num("restarted_from_zero", True)
            rs.clear()
            rs.update(ident=ident, baseline=hello.data["header"], lat_ms=[], done=0)
            self.save()
        lat: list[float] = rs["lat_ms"]
        while len(lat) < PM2_REQUESTS:
            self.step(f"request {len(lat) + 1} of {PM2_REQUESTS}")
            t0 = self.server_ms()
            out = self.call("state")
            t1 = self.server_ms()
            if not out.ok:
                self.num("answered", len(lat))
                raise RowStop(FAIL, f"request {len(lat) + 1}: {out.kind} {out.reason} {out.text}. Stopped at the first failure")
            lat.append(round(t1 - t0, 1))
            rs["done"] = len(lat)
            rs["last_header"] = out.data["header"]
            if len(lat) % 20 == 0:
                self.save()
        header, base = rs["last_header"], rs["baseline"]
        keys = ("poll_errors", "req_rejected", "req_expired", "req_superseded", "names_overflow")
        now_v, base_v = self._need(header, *keys), self._need(base, *keys)
        delta = {k: a - b for k, a, b in zip(keys, now_v, base_v, strict=True)}
        op_us, chunk_us = self._need(header, "op_us_max", "chunk_us_max")
        row["numbers"].update(requests=len(lat), p50_ms=percentile(lat, 50), p99_ms=percentile(lat, 99), max_ms=max(lat),
                              mean_ms=round(statistics.fmean(lat), 1), poll_ms=header.get("poll_ms"),
                              op_us_max=op_us, chunk_us_max=chunk_us,
                              open_errors=int(self.local("open_error_count")) - self.open_base,
                              latency_file=self.evidence("pm2_latency_ms.json", json.dumps({"ident": ident, "latency_ms": lat})),
                              **delta)
        bad = {k: v for k, v in delta.items() if v}
        if bad or row["numbers"]["open_errors"]:
            return FAIL, f"counters moved during the 200 requests: {bad or 'open errors'}"
        return PASS, f"{len(lat)} answers, p50 {row['numbers']['p50_ms']} ms, p99 {row['numbers']['p99_ms']} ms; no rejects, no open errors"

    def row_pm3b(self) -> tuple[str | None, str]:
        self.begin("PM3b")
        first = self.call("state")
        if not first.ok:
            raise RowStop(FAIL, f"state: {first.kind} {first.reason} {first.text}")
        self.say("PM3b: 5 minutes with the probe idle. No request is sent in the window and no file is touched.")
        self.num("window_s", HIST_WINDOW_S)
        self.sit_out(HIST_WINDOW_S)
        last = self.call("state")
        if not last.ok:
            raise RowStop(FAIL, f"state: {last.kind} {last.reason} {last.text}")
        a0, p0 = self._need(first.data, "app_ms")[0], self._need(first.data["header"], "poll_wall_ms_total")[0]
        a1, p1 = self._need(last.data, "app_ms")[0], self._need(last.data["header"], "poll_wall_ms_total")[0]
        d_poll, d_app = p1 - p0, float((a1 - a0) % (1 << 32))
        frac = 100.0 * d_poll / d_app if d_app > 0 else 100.0
        self.num("poll_wall_ms", d_poll)
        self.num("app_elapsed_ms", d_app)
        self.num("poll_fraction_pct", round(frac, 4))
        self.state["pending_hist"]["PM3b"] = {"kind": "probe", "app_ms0": a0, "app_ms1": a1,
                                              "pid": int(last.data["pid"]), "nonce": int(last.data["nonce"])}
        self.save()
        if frac >= POLL_FRACTION_MAX * 100:
            raise RowStop(FAIL, f"poll cost {frac:.3f} % of elapsed time is not below {POLL_FRACTION_MAX * 100:.0f} %")
        return None, "histogram is read when the app is closed (the no-leak rule)"

    def row_pm4(self) -> tuple[str, str]:
        self.begin("PM4")
        problems = []
        self.attended("3D slider all the way down (2D). Keep the test app in front. This row asks you for four Rosalina screenshots "
                      "BY HAND (the script sends no input).")
        for screen, name in ((1, "bottom"), (0, "top")):
            self.step(f"{name}: Rosalina shot A")
            shot_a = self.shot(screen, name)
            self.step(f"{name}: probe frame")
            out = self.call("frame", screen, 0)
            if out.kind == REFUSED:
                raise RowStop(NOT_RUN, f"frame refused: {out.reason} {out.text}")
            if not out.ok:
                raise RowStop(FAIL, f"{name} frame: {out.kind} {out.reason} {out.text}")
            self.step(f"{name}: Rosalina shot B")
            shot_b = self.shot(screen, name)
            d = out.data
            result = compare_on_mask(d["rgb"], int(d["width"]), int(d["height"]), shot_a, shot_b)
            probe_image = Image(int(d["width"]), int(d["height"]), d["rgb"])
            self.num(f"{name}_png", ",".join(f for f in (self.png(f"pm4_{name}_probe.png", probe_image), self.png(f"pm4_{name}_shot_a.png", shot_a),
                                                          self.png(f"pm4_{name}_shot_b.png", shot_b)) if f))
            self.num(f"{name}_size", f"{d['width']}x{d['height']}")
            self.num(f"{name}_format", d.get("format"))
            self.num(f"{name}_layout", d.get("layout"))
            self.num(f"{name}_mask_pixels", result["mask_pixels"])
            self.num(f"{name}_mismatch", result["mismatch"])
            self.num(f"{name}_mask_pct", round(100 * result["mask_fraction"], 1))
            self.num(f"{name}_app_frame", d.get("app_frame"))
            if not result["size_match"]:
                problems.append(f"{name}: probe frame and Rosalina shot differ in size")
            elif result["mismatch"] != 0:
                problems.append(f"{name}: {result['mismatch']} pixels differ on the static mask")
            elif result["mask_fraction"] < PM4_MIN_MASK_FRACTION:
                problems.append(f"{name}: the static mask covers only {100 * result['mask_fraction']:.0f} % of the screen "
                                f"(the {PM4_MIN_MASK_FRACTION:.0%} floor is the script's)")
        self.step("right eye")
        eye = self.call("frame", 0, 1)
        self.num("right_eye", f"{eye.kind} {eye.reason}".strip())
        if not (eye.kind == FAILED and eye.reason == "PROBE_NO_EYE"):
            problems.append(f"the right eye in 2D gave {eye.kind} {eye.reason}, not FAILED PROBE_NO_EYE")
        if problems:
            return FAIL, "; ".join(problems)
        return PASS, "both screens match Rosalina on the static mask (CPU single-buffer path only); right eye gives NO_EYE"

    def row_pm5(self) -> tuple[str, str]:
        self.begin("PM5")
        times, sizes = [], []
        for i in range(PM5_FRAMES):
            self.step(f"bottom frame {i + 1}")
            t0 = self.server_ms()
            out = self.call("frame", 1, 0)
            t1 = self.server_ms()
            if out.kind == REFUSED:
                raise RowStop(NOT_RUN, f"frame refused: {out.reason} {out.text}")
            if not out.ok:
                raise RowStop(FAIL, f"frame {i + 1}: {out.kind} {out.reason} {out.text}")
            times.append((t1 - t0) / 1000.0)
            sizes.append(self._need(out.data, "answer_bytes")[0])
        bps = [s / t for s, t in zip(sizes, times, strict=True)]
        limit = self.params.probe_frame_max_s
        want = self.params.vfile_throughput_bps * PM5_MIN_THROUGHPUT_FRACTION
        self.num("frames", PM5_FRAMES)
        self.num("seconds", "/".join(f"{t:.2f}" for t in times))
        self.num("answer_bytes", sizes[0])
        self.num("min_bytes_per_s", round(min(bps)))
        self.num("frame_max_s", limit)
        self.num("calibrated_bps", self.params.vfile_throughput_bps)
        problems = []
        if max(times) > limit:
            problems.append(f"{max(times):.1f} s is over probe_frame_max_s ({limit} s)")
        if min(bps) < want:
            problems.append(f"{min(bps):.0f} B/s is below {PM5_MIN_THROUGHPUT_FRACTION:.0%} of the calibrated "
                            f"{self.params.vfile_throughput_bps} B/s (the fraction is the script's floor)")
        return (FAIL, "; ".join(problems)) if problems else (PASS, f"slowest frame {max(times):.1f} s, slowest rate {min(bps):.0f} B/s")

    def row_pm6(self) -> tuple[str, str]:
        """H8, H9: the memory source.  One process runs in ONE read mode (RECHECK RM1): the client's mode comes only from the
        ``gdb_read_running`` flag, and the rig reports what the client really did (``out.data["halted"]``).  So PM6 gets its two
        modes from two invocations with the flag toggled by Guy between them (the rig reloads the calibration at start):

        * flag NOT cleared: every read halts the process.  This invocation runs the HALTED phase (``PM6_HALTED_READS`` reads,
          each of which must report ``halted`` True) and skips the continued one;
        * flag cleared: every read leaves the process running.  This invocation runs the CONTINUED phase
          (``PM6_CONTINUED_READS`` reads, each of which must report ``halted`` False); no read of it can be a halted one.

        A read is counted by what the client did, never by what the row asked for: a mismatch makes the phase NOT RUN.  A phase
        that passed is kept in the resume file (``ctx["pm6_phases"]``, which ``--redo`` does not wipe), so the second invocation
        can say PASS for both.  PASS with the halted phase alone is the plan's fallback when ``gdb_read_running`` cannot be
        cleared; flag on with no halted phase on record is NOT RUN, because H8 compares a *halted* pub with ``state``."""
        self.begin("PM6")
        if not self.has_flag("gdb_attach"):
            raise RowStop(NOT_RUN, "gdb_attach is not cleared (Phase 0 P0.3); the memory source moves to a later sitting")
        ref = self.call("state")
        if not ref.ok:
            raise RowStop(FAIL, f"state: {ref.kind} {ref.reason} {ref.text}")
        ref_header = ref.data["header"]
        phases: dict[str, Any] = self.ctx.setdefault("pm6_phases", {})
        running_mode = self.has_flag("gdb_read_running")
        self.num("client_mode", "continued (gdb_read_running cleared)" if running_mode else "halted (gdb_read_running not cleared)")
        problems: list[str] = []
        if not running_mode:
            frames_seen = []
            for i in range(PM6_HALTED_READS):
                self.step(f"halted read {i + 1}")
                out = self.call("mem_pub", halted=True)
                if not out.ok:
                    phases.pop("halted", None)
                    raise RowStop(FAIL, f"halted read {i + 1}: {out.kind} {out.reason} {out.text}")
                if out.data.get("halted") is not True:
                    raise RowStop(NOT_RUN, f"halted read {i + 1}: the GDB client reported halted={out.data.get('halted')!r}, so the read "
                                           "is not counted as a halted one; the halted phase is NOT RUN")
                pub = out.data["pub"]
                if "pub_done" in pub and pub["pub_done"] != pub.get("pub_begin"):
                    problems.append("a halted read accepted a torn pub")
                absent = [n for n in STABLE_PUB_FIELDS if n not in pub["header"] or n not in ref_header]
                if absent:
                    raise RowStop(NOT_RUN, f"the pub or the state answer lacks stable field(s) {', '.join(absent)}: nothing to compare")
                for name in STABLE_PUB_FIELDS:
                    if pub["header"][name] != ref_header[name]:
                        problems.append(f"{name} differs between pub and state")
                frames_seen.append(self._need(pub["counters"], "frames")[0])
            if any(b < a or b - a > 2**31 for a, b in zip(frames_seen, frames_seen[1:], strict=False)):
                problems.append("the 64-bit frame counter went backwards or jumped (torn halted read)")
            self.num("halted_reads", PM6_HALTED_READS)
            self.num("continued_reads", "skipped: gdb_read_running not cleared in this invocation")
            if problems:
                phases.pop("halted", None)
                return FAIL, "; ".join(sorted(set(problems)))
            phases["halted"] = {"reads": PM6_HALTED_READS, "utc": self.now_utc()}
            self.save()
            earlier = phases.get("continued")
            tail = (f"the continued phase passed in an earlier invocation ({earlier['torn']} torn after retry in {earlier['reads']})"
                    if earlier else "continued reads skipped: gdb_read_running is not cleared (halted only, the plan's fallback)")
            return PASS, f"halted pub agrees with state on every stable field; {tail}"
        # the continued phase: the process is attached and left running by the client, so no read here is a halted one
        torn = 0
        for i in range(PM6_CONTINUED_READS):
            self.step(f"continued read {i + 1}")
            out = self.call("mem_pub", halted=False)
            if out.kind == FAILED and out.reason == "PROBE_TORN":
                if out.data.get("halted") is not False:
                    raise RowStop(NOT_RUN, f"continued read {i + 1}: a torn read whose client mode is unknown "
                                           f"(halted={out.data.get('halted')!r}) is not counted as continued; the continued phase is NOT RUN")
                torn += 1
                continue
            if not out.ok:
                phases.pop("continued", None)
                raise RowStop(FAIL, f"continued read {i + 1}: {out.kind} {out.reason} {out.text}")
            if out.data.get("halted") is not False:
                raise RowStop(NOT_RUN, f"continued read {i + 1}: the GDB client reported halted={out.data.get('halted')!r}, so the read "
                                       "is not a continued one; the continued phase is NOT RUN")
            pub = out.data["pub"]
            if "pub_done" in pub and pub["pub_done"] != pub.get("pub_begin"):
                problems.append("a continued read accepted a torn pub")
                break
        self.num("halted_reads", "none in this invocation: the client leaves the process running")
        self.num("continued_reads", PM6_CONTINUED_READS)
        self.num("torn_after_retry", torn)
        self.num("torn_after_retry_pct", round(100.0 * torn / PM6_CONTINUED_READS, 2))
        self.num("expected_before_retry_pct", "5-15 (plan 3.5)")
        if problems:
            phases.pop("continued", None)
            return FAIL, "; ".join(sorted(set(problems)))
        phases["continued"] = {"reads": PM6_CONTINUED_READS, "torn": torn, "utc": self.now_utc()}
        self.save()
        tail = f"{torn} torn after retry in {PM6_CONTINUED_READS} continued reads"
        if "halted" not in phases:
            return NOT_RUN, (f"the continued phase passed ({tail}), but H8 compares a HALTED pub with state and no halted phase is on record: "
                             "with gdb_read_running cleared every read leaves the process running. Guy sets it back to off, then "
                             "`--rows PM6` (the rig reloads the calibration at start) runs the halted phase")
        return PASS, f"halted pub agreed with state in an earlier invocation; {tail}"

    def row_pm7(self) -> tuple[str | None, str]:
        self.begin("PM7")
        start = self.call("reset")
        if not start.ok:
            raise RowStop(FAIL, f"reset: {start.kind} {start.reason} {start.text}")
        for i in range(PM7_FRAMES):
            self.step(f"frame {i + 1} of {PM7_FRAMES}")
            frame = self.call("frame", i % 2, 0)             # top (screen 0), bottom (screen 1), top, ...
            if frame.kind == REFUSED:
                raise RowStop(NOT_RUN, f"frame refused: {frame.reason} {frame.text}")
            if not frame.ok:
                raise RowStop(FAIL, f"frame {i + 1}: {frame.kind} {frame.reason} {frame.text}")
        counters = self.call("state")
        if not counters.ok:
            raise RowStop(FAIL, f"state: {counters.kind} {counters.reason} {counters.text}")
        header = counters.data["header"]
        copy_us, chunk_us, op_us = self._need(header, "frame_copy_us_max", "chunk_us_max", "op_us_max")
        self.num("frames_taken", PM7_FRAMES)
        self.num("frame_copy_us_max", copy_us)
        self.num("chunk_us_max", chunk_us)
        self.num("op_us_max", op_us)
        self.num("max_epoch", counters.data.get("counters", {}).get("max_epoch"))
        a0, a1 = self._need(start.data, "app_ms")[0], self._need(counters.data, "app_ms")[0]
        self.state["pending_hist"]["PM7"] = {"kind": "probe", "app_ms0": a0, "app_ms1": a1,
                                             "pid": int(counters.data["pid"]), "nonce": int(counters.data["nonce"])}
        self.save()
        problems = []
        if chunk_us / 1000.0 >= self.params.probe_chunk_ms:
            problems.append(f"chunk_us_max {chunk_us} us is not below probe_chunk_ms ({self.params.probe_chunk_ms})")
        if op_us / 1000.0 >= self.params.probe_op_ms:
            problems.append(f"op_us_max {op_us} us is not below probe_op_ms ({self.params.probe_op_ms})")
        if problems:
            raise RowStop(FAIL, "; ".join(problems))
        return None, "histogram is read when the app is closed (the no-leak rule)"

    def row_pm8(self) -> tuple[str, str]:
        rs = self.rowstate("PM8")
        self.begin("PM8", keep=bool(rs.get("old_nonce")))
        if not rs.get("old_nonce"):
            self.step("hello before the restart")
            hello = self.call("hello")
            if not hello.ok:
                raise RowStop(FAIL, f"hello: {hello.kind} {hello.reason} {hello.text}")
            rs.update(old_nonce=hello.data["nonce"], old_pid=hello.data["pid"])
            self.save()
        old_nonce, old_pid = int(rs["old_nonce"]), int(rs["old_pid"])
        if not rs.get("restarted"):
            self.step("restart the app")
            self.attended("Close the test app (HOME, then Close). The script reads the histograms while nothing holds the files.")
            self.wait_closed()
            self.finalize()
            if self.stat(ARM_FILE).exists:
                raise RowStop(NOT_RUN, "arm.txt is still on the card: the matrix would run again; stopped before the restart")
            self.attended("Start the MCPPROBE=1 build again. Wait until the screen shows its counters running (the probe is up), "
                          "then press Enter.")
            self.wait_running(not_pid=old_pid)
            if not self.yes("Does the screen show the counters running?"):
                raise RowStop(NOT_RUN, "the app is not up after the restart; nothing was sent")
            rs["restarted"] = True
            self.save()
        self.step("hello after the restart")
        h1 = self.call("hello")
        if not h1.ok:
            raise RowStop(FAIL, f"hello after the restart: {h1.kind} {h1.reason} {h1.text}")
        new_nonce = int(h1.data["nonce"])
        base_h = h1.data["header"]
        self.num("old_nonce", old_nonce)
        self.num("new_nonce", new_nonce)
        self.num("nonce_changed", new_nonce != old_nonce)
        problems = [] if new_nonce != old_nonce else ["the nonce did not change across the restart (H10)"]
        # H10: a request with the old nonce is ignored and counted.  "Ignored" is proven only by FAILED PROBE_NO_ANSWER
        # (the verdict wait ran to E + S): a REFUSED or a pre-marker FAILED proves nothing reached the app.
        self.step("old-nonce request")
        stale = self.call("submit_raw", "state", stale_nonce=old_nonce, expired=False)
        self.num("old_nonce_answer", f"{stale.kind} {stale.reason}".strip())
        if stale.ok:
            problems.append("the app answered a request with the old nonce (H10)")
        elif not (stale.kind == FAILED and stale.reason == "PROBE_NO_ANSWER"):
            problems.append(f"the old-nonce request was not proven ignored: {stale.kind} {stale.reason} (not a FAILED PROBE_NO_ANSWER)")
        h2 = self.call("hello")
        if not h2.ok:
            raise RowStop(FAIL, f"hello after the old-nonce request: {h2.kind} {h2.reason} {h2.text}")
        rejected = self._need(h2.data["header"], "req_rejected")[0] - self._need(base_h, "req_rejected")[0]
        self.num("req_rejected_delta", rejected)
        if rejected != 1:        # exactly one: no count is a miss, two is a double count (a probe finding, RECHECK Rm4)
            problems.append(f"req_rejected rose by {rejected} for one old-nonce request (it must rise by exactly one)")
        # H12: an expired request is never acted on
        self.step("expired request")
        expired = self.call("submit_raw", "state", stale_nonce=None, expired=True)
        self.num("expired_answer", f"{expired.kind} {expired.reason}".strip())
        if expired.ok:
            problems.append("the app answered an expired request (H12)")
        elif not (expired.kind == FAILED and expired.reason == "PROBE_NO_ANSWER"):
            problems.append(f"the expired request was not proven ignored: {expired.kind} {expired.reason} (not a FAILED PROBE_NO_ANSWER)")
        h3 = self.call("hello")
        if not h3.ok:
            raise RowStop(FAIL, f"hello after the expired request: {h3.kind} {h3.reason} {h3.text}")
        exp_delta = self._need(h3.data["header"], "req_expired")[0] - self._need(h2.data["header"], "req_expired")[0]
        self.num("req_expired_delta", exp_delta)
        if exp_delta != 1:
            problems.append(f"req_expired rose by {exp_delta} for one expired request (it must rise by exactly one)")
        # H11: hush (H2's own: ProbeService.hush writes hush.json first), a window timed inside it, the proof after the fact
        self.step("hush")
        pre = self.call("state")
        if not pre.ok:
            raise RowStop(FAIL, f"state before the hush: {pre.kind} {pre.reason} {pre.text}")
        pre_header = pre.data["header"]
        out = self.call("hush", PM8_HUSH_S)
        if out.kind == REFUSED:
            raise RowStop(NOT_RUN, f"hush refused before any packet: {out.reason} {out.text}")
        if not out.ok:
            raise RowStop(FAIL, f"hush: {out.kind} {out.reason} {out.text}. The server's window in hush.json stays until it ends")
        hush_until_ms = float(out.data["hush_until_ms"])
        win_start = self.server_ms() + PM8_WINDOW_OFFSET_S * 1000.0
        win_end = win_start + PM8_WINDOW_S * 1000.0
        self.step("timed window inside the hush (no probe traffic)")
        self.say(f"PM8: timing a {PM8_WINDOW_S} s window inside the {PM8_HUSH_S} s hush; no request is sent.")
        self.sleep((win_end - self.server_ms()) / 1000.0)
        self.step("waiting for the hush to end")
        self.wait_hush_over()
        proof = self.call("state")
        if not proof.ok:
            raise RowStop(FAIL, f"state after the hush: {proof.kind} {proof.reason} {proof.text}")
        ph = proof.data["header"]
        fit = self.fit()
        if fit is None:
            raise RowStop(FAIL, "no clock fit to check the hush coverage with")
        if fit.crossed:
            raise RowStop(FAIL, "the clock fit crossed: the hush coverage cannot be placed in server time")
        needed = ("hush_started_ms", "hush_until_ms", "hush_polls_at_start", "hush_polls_at_end", "hush_fs_calls_at_start",
                  "hush_fs_calls_at_end", "hush_count", "state")
        missing = [k for k in needed if k not in ph]
        if missing or "hush_count" not in pre_header:
            raise RowStop(NOT_RUN, f"the proof answer lacks {', '.join(missing) or 'the earlier hush_count'}: the hush cannot be judged")
        started_ms = float(ph["hush_started_ms"])
        covers_start = win_start >= started_ms - fit.lo
        covers_end = win_end <= float(ph["hush_until_ms"]) - fit.hi
        same_polls = ph["hush_polls_at_start"] == ph["hush_polls_at_end"]
        same_fs = ph["hush_fs_calls_at_start"] == ph["hush_fs_calls_at_end"]
        count_up = int(ph["hush_count"]) - int(pre_header["hush_count"]) == 1
        not_hushed = not (int(ph["state"]) >> STATE_BIT_HUSHED & 1)
        epoch_same = ph.get("clock_epoch") == pre_header.get("clock_epoch")
        self.num("hush_polls_equal", same_polls)
        self.num("hush_fs_calls_equal", same_fs)
        self.num("hush_count_delta", int(ph["hush_count"]) - int(pre_header["hush_count"]))
        self.num("covers_window_start", covers_start)
        self.num("covers_window_end", covers_end)
        self.num("hush_until_ms", hush_until_ms)
        self.num("hush_started_ms", started_ms)
        self.num("window_start_ms", round(win_start))
        self.num("window_end_ms", round(win_end))
        self.num("fit_lo_ms", round(fit.lo, 1))
        self.num("fit_hi_ms", round(fit.hi, 1))
        self.num("clock_epoch_same", epoch_same)
        for ok, text in ((same_polls, "polls changed during the hush"), (same_fs, "FS calls changed during the hush"),
                         (count_up, "hush_count did not advance by one"), (covers_start, "the hush started after the timed window began"),
                         (covers_end, "the hush ended before the timed window ended"), (not_hushed, "the state still says hushed"),
                         (epoch_same, "clock_epoch changed inside the hush: the coverage bounds are void")):
            if not ok:
                problems.append(text)
        if problems:
            return FAIL, "; ".join(problems)
        return PASS, "nonce changed; old-nonce and expired requests ignored and counted; hush proven silent and covering the 40 s window"

    def row_pm9(self) -> tuple[str, str]:
        self.begin("PM9")
        if self.rows.get("PM8", {}).get("status", NOT_RUN) == NOT_RUN:
            raise RowStop(NOT_RUN, "PM8 has not run: the span ends at the restart")
        try:
            result = self._pm9_clock()
        except RowStop:
            self._pm9_lid_sample()                           # a separate measurement: asked whatever the clock verdict is
            raise
        self._pm9_lid_sample()
        return result

    def _pm9_lid_sample(self) -> None:
        """The lid-close tick sample ([FC] (h) sleep, review m7): does the system tick count while the console sleeps?  A state answer
        before, the lid shut for about a minute, a hello after the wake (the app answers only a hello then).  RECORDED, NEVER GATING:
        the design survives either answer through the clock epoch.  A call that does not come back OK is noted, not a failure."""
        self.step("lid-close tick sample (recorded, not gating)")
        if self.pid() is None:
            self.num("lid_sample", "skipped: the app is not running")
            return
        before = self.call("state")
        if not before.ok:
            self.num("lid_sample", f"skipped: the state before the lid was {before.kind} {before.reason}")
            return
        reply = self.attended(
            "OPTIONAL, recorded but not gating: close the console's LID for about 60 seconds, then open it, wait until the screen shows the "
            "counters running again, and press Enter. Type 'skip' (then Enter) to leave this measurement out.")
        if reply.lower().startswith("skip"):
            self.num("lid_sample", "skipped by Guy")
            return
        after = self.call("hello")
        if not after.ok:
            self.num("lid_sample", f"the hello after the wake was {after.kind} {after.reason}: no sample")
            return
        app_s = ((after.data["app_ms"] - before.data["app_ms"]) % 2**32) / 1000.0
        server_s = (after.data["t_seen_ms"] - before.data["t_seen_ms"]) / 1000.0
        epochs = (before.data["header"].get("clock_epoch"), after.data["header"].get("clock_epoch"))
        self.num("lid_server_s", round(server_s, 1))
        self.num("lid_app_s", round(app_s, 1))
        self.num("lid_clock_epoch", f"{epochs[0]} -> {epochs[1]}")
        if server_s < 30.0:
            verdict = f"too short to say ({server_s:.1f} s between the two answers)"
        elif app_s >= 0.9 * server_s:
            verdict = "the tick counts in sleep"
        else:
            verdict = f"the tick does NOT count in sleep (the app clock advanced {app_s:.1f} s of {server_s:.1f} s)"
        self.num("lid_sample", verdict)

    def _pm9_clock(self) -> tuple[str, str]:
        boots: dict[tuple[int, int], list[list[float]]] = {}
        for pid, nonce, app_ms, t_go, t_seen in self.ctx.get("samples", []):
            boots.setdefault((int(pid), int(nonce)), []).append([app_ms, t_go, t_seen])
        if not boots:
            raise RowStop(NOT_RUN, "no timed answers were kept")
        key = max(boots, key=lambda k: boots[k][-1][2] - boots[k][0][2])
        est = estimate_clock(boots[key], self.params.probe_answer_ms, self.params.probe_clock_margin_ms,
                             self.params.probe_clock_ppm)
        self.num("samples", est["samples"])
        self.num("samples_file", self.evidence("pm9_samples.json", json.dumps({"pid": key[0], "nonce": key[1], "samples": boots[key]})))
        if not est["enough"]:
            raise RowStop(NOT_RUN, f"the longest boot has {est['samples']} samples over {est['span_s']:.0f} s; need "
                                   f"{PM9_MIN_SAMPLES} samples over {PM9_MIN_SPAN_S} s")
        fit = self.fit()
        for k in ("span_s", "max_width_ms", "drift_ppm", "resolution_ppm", "rate_hz"):
            self.num(k, round(est[k], 3))
        widths = self.ctx.get("fit_width_ms", {})
        live_width = widths.get(f"{key[0]}:{key[1]}")
        self.num("ppm_bound", self.params.probe_clock_ppm)
        self.num("width_bound_ms", est["answer_half_ms"])
        self.num("fit_width_max_ms", None if live_width is None else round(live_width, 1))
        self.num("bounds_crossed", est["crossed"] or bool(fit and fit.crossed))
        if est["resolution_ppm"] > self.params.probe_clock_ppm:
            raise RowStop(NOT_RUN, f"the samples resolve {est['resolution_ppm']:.0f} ppm, coarser than the {self.params.probe_clock_ppm} ppm "
                                   f"bound: the span or the samples are too thin to say anything about the tick rate (drift {est['drift_ppm']:.0f} ppm)")
        if live_width is None:
            raise RowStop(NOT_RUN, "no fit width was sampled after the calls of this boot: the fit's uncertainty cannot be judged")
        problems = []
        if est["crossed"] or (fit and fit.crossed):
            problems.append("the fit's bounds crossed (PROBE_CLOCK)")
        if live_width >= est["answer_half_ms"]:
            problems.append(f"the fit's uncertainty reached {live_width:.0f} ms, not below probe_answer_ms/2 ({est['answer_half_ms']:.0f} ms)")
        if abs(est["drift_ppm"]) > self.params.probe_clock_ppm:
            problems.append(f"drift {est['drift_ppm']:.0f} ppm is over the {self.params.probe_clock_ppm} ppm bound")
        if problems:
            return FAIL, "; ".join(problems)
        return PASS, f"tick rate {est['rate_hz']:.0f} Hz over {est['span_s']:.0f} s, drift {est['drift_ppm']:.0f} ppm, fit width at most {live_width:.0f} ms"

    # =================================================================== driver
    def unmet(self, rid: str) -> str:
        for need in NEEDS.get(rid, ()):
            status = self.rows.get(need, {}).get("status", NOT_RUN)
            if status != PASS:
                return f"needs {need} PASS (it is {status})"
        return ""

    def run_rows(self, wanted: list[str], redo: set[str]) -> None:
        for rid in EXEC_ORDER:
            if rid not in wanted:
                continue
            row = self.rows.get(rid)
            if row and row["status"] == PASS and rid not in redo:
                self.say(f"[{rid}] already PASS: skipped")
                continue
            if row and row["status"] == FAIL and rid not in redo:
                self.say(f"[{rid}] FAIL on record: skipped (it is a finding; --redo {rid} runs it again)")
                continue
            if rid in redo:
                for table in ("rowstate", "pending_hist", "hist"):
                    self.state[table].pop(rid, None)
                self.rows.pop(rid, None)
                if rid == "PM0":
                    self.ctx.pop("sd_copy_on", None)         # a repeated matrix run asks for a fresh copy again
            reason = self.unmet(rid)
            if reason:
                self.begin(rid)
                self.finish(rid, NOT_RUN, reason)
                continue
            self.preflight()                                  # before the first row that can send anything (osdata included)
            self.say(f"\n=== {rid}: {ROWS[rid][0]}  (stop rule: {ROWS[rid][2]})")
            try:
                status, note = getattr(self, f"row_{rid.lower()}")()
            except RowStop as stop:
                status, note = stop.status, stop.note
            except SittingStop as stop:
                self.finish(rid, stop.row_status, stop.note)
                raise
            if status is not None:
                self.finish(rid, status, note)
            elif self.rows[rid]["status"] == NOT_RUN:      # waiting for a histogram that is read after the app closes
                self.finish(rid, NOT_RUN, self.rows[rid]["note"] or note)
        self.current = ""

    def close_out(self) -> None:
        """At the end: read what still waits for the app to close."""
        if not self.state["pending_hist"]:
            return
        self.preflight()               # close_out can be the first thing that touches the console in an invocation (RECHECK Rm7)
        if self.pid() is not None:
            self.attended("Last step: close the test app (HOME, then Close) so the script can read the histograms still waiting.")
        try:
            self.wait_closed()
        except RowStop as stop:
            self.say(f"histograms still waiting: {stop.note}")
            return
        self.finalize()
        for rid in ("PM3b", "PM7"):
            row = self.rows.get(rid)
            if row and row["status"] == NOT_RUN:
                self.finish(rid, NOT_RUN, row["note"] or "no histogram could be judged")


def _fmt(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(value)


def _cell(text: str) -> str:
    return text.replace("|", "/").replace("\n", " ")


# ---- entry point -------------------------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Phase 3 sitting script: rows PM0 to PM9 (docs/phase3/RUNBOOK.md)")
    parser.add_argument("--results", default=str(DEFAULT_RESULTS), help="RESULTS.md to write (default: docs/phase3/RESULTS.md)")
    parser.add_argument("--state-dir", help="state dir (default: THREEDS_MCP_STATE_DIR or ~/.local/state/3ds-mcp)")
    parser.add_argument("--state-file", help="resume file (default: <state dir>/phase3-rows-state.json)")
    parser.add_argument("--proc8", default=PROC8, help="the app's 8-character process name")
    parser.add_argument("--app", default="testapp", help="the app's manifest name (the key of the hush windows)")
    parser.add_argument("--rows", help="comma list of rows to run (default: all, in the plan's order)")
    parser.add_argument("--redo", help="comma list of rows to run again although they are on record")
    parser.add_argument("--fresh", action="store_true", help="forget the resume file and start over")
    parser.add_argument("--list", action="store_true", help="print the rows and exit")
    return parser


def _new_state() -> dict[str, Any]:
    return {"schema": 1, "rows": {}, "ctx": {}, "rowstate": {}, "pending_hist": {}, "hist": {}}


def _load_state(path: Path) -> dict[str, Any]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("schema") != 1:
            raise ValueError("schema")
        for key, empty in _new_state().items():
            state.setdefault(key, empty)
        return state
    except FileNotFoundError:
        return _new_state()
    except (OSError, ValueError) as exc:
        raise RigError(f"the resume file {path} is unreadable ({exc}); move it away or pass --fresh") from exc


def _split(text: str | None, allowed: tuple[str, ...]) -> list[str]:
    if not text:
        return list(allowed)
    names = [part.strip() for part in text.split(",") if part.strip()]
    unknown = [n for n in names if n not in allowed]
    if unknown:
        raise ValueError(f"unknown row(s): {', '.join(unknown)}")
    return names


def main(argv: list[str] | None = None, deps: Deps | None = None) -> int:
    args = build_parser().parse_args(argv)
    deps = deps or Deps(rig_factory=_real_rig)
    say = deps.say
    if args.list:
        for rid in TABLE_ORDER:
            say(f"{rid:5} {ROWS[rid][1]:12} {ROWS[rid][0]}\n      stop rule: {ROWS[rid][2]}")
        return 0
    try:
        wanted = _split(args.rows, EXEC_ORDER)
        redo = set(_split(args.redo, EXEC_ORDER)) if args.redo else set()
    except ValueError as exc:
        say(str(exc))
        return 2
    directory = Path(args.state_dir) if args.state_dir else default_state_dir()
    directory.mkdir(parents=True, exist_ok=True)

    # 1. the machine lock: refuse while another server holds it
    lock = deps.lock_factory(directory)
    holder = lock.acquire()
    if holder is not None:
        say(f"refused: the console lock is held by pid {holder.pid} ({holder.session_dir}); stop that server first. Nothing was sent.")
        return 2
    try:
        # 2. the persisted UNKNOWN ledger and the latch records
        pending = UnknownLedger(directory).state()
        if pending.blocks:
            say(f"refused: {pending.describe()}. Nothing was sent.")
            return 2
        latch = deps.latch_reader(directory)
        if latch:
            say(f"refused: a latch is on record ({latch}); clear it in the guard window first. Nothing was sent.")
            return 2
        return _run_locked(args, deps, directory, wanted, redo)
    finally:
        lock.release()


def _report_unknown(deps: Deps, directory: Path, sitting: Sitting, note: str) -> None:
    """Write the latch, then READ BACK what is on disk and say exactly that (R pre-review m6)."""
    sitting.latch(f"phase3_rows: {note}")
    count = UnknownLedger(directory).state()
    latch = deps.latch_reader(directory)
    ledger_line = (f"the UNKNOWN list holds {count.count} entr{'y' if count.count == 1 else 'ies'}" if count.blocks
                   else "WARNING: the UNKNOWN list has NO entry (it could not be written)")
    latch_line = f"the latch record is on disk ({latch})" if latch else "WARNING: no latch record is on disk (it could not be written)"
    deps.say(f"\nUNKNOWN: {note}\nOn disk: {ledger_line}; {latch_line}.\nCheck the console, then a human clears them: "
             f"`{CLEAR_COMMAND}` and the guard's clear key. The sitting stops here.")


def _run_locked(args: argparse.Namespace, deps: Deps, directory: Path, wanted: list[str], redo: set[str]) -> int:
    say = deps.say
    state_path = Path(args.state_file) if args.state_file else directory / STATE_FILE
    try:
        state = _new_state() if args.fresh else _load_state(state_path)
    except RigError as exc:
        say(f"refused: {exc}")
        return 2
    try:
        rig = deps.rig_factory(args, directory)
    except RigError as exc:
        say(f"refused: {exc}")
        return 2
    run = RunStore(directory, deps.clock, inflight=lambda: 0)
    try:
        run.start(RUN_LABEL)
    except (RunRefused, RecordError) as exc:
        say(f"refused: the run transcript cannot be started ({exc}). Nothing was sent.")
        rig.close()
        return 2
    bind_run = getattr(rig, "bind_run", None)
    if bind_run is not None:
        bind_run(run)                 # the real rig's services write their transcript lines into THIS run (review B1)
    sitting = Sitting(args, deps, rig, run, directory, state)
    code, verdict, note = 1, "UNPROVEN", ""
    try:
        sitting.run_rows(wanted, redo)
        sitting.close_out()
        all_rows = [state["rows"].get(r, {}).get("status", NOT_RUN) for r in TABLE_ORDER]
        mine = [state["rows"].get(r, {}).get("status", NOT_RUN) for r in wanted if r in TABLE_ORDER]
        code = 0 if all(s == PASS for s in mine) else 1
        verdict = "PASS" if all(s == PASS for s in all_rows) else "FAIL" if FAIL in all_rows else "UNPROVEN"
    except SittingStop as stop:
        note = stop.note
        if stop.unknown:
            _report_unknown(deps, directory, sitting, stop.note)
            verdict = "FAIL"
        else:
            say(f"\nstopped: {stop.note}")
    except KeyboardInterrupt:
        # only reachable between sending calls (a sending call holds Ctrl-C): nothing is on the wire
        note = "interrupted"
        if sitting.current and state["rows"].get(sitting.current, {}).get("status", NOT_RUN) == NOT_RUN:
            sitting.finish(sitting.current, NOT_RUN, f"interrupted at: {state['rows'][sitting.current].get('step', '')}")
    except Exception as exc:  # the sitting never dies silently: state is saved first
        note = f"internal error: {exc!r}"
        say(f"internal error: {exc!r}\n{traceback.format_exc()}")
        with contextlib.suppress(Exception):
            sitting.save()
        code = 3
    finally:
        with contextlib.suppress(Exception):
            sitting.write_results()
        try:
            run.end(verdict, note)                               # type: ignore[arg-type]
        except RunRefused:
            with contextlib.suppress(RunRefused, RecordError):
                run.end("UNPROVEN", note)
        except RecordError:
            pass
        with contextlib.suppress(Exception):
            rig.close()
    say(f"\nresults: {sitting.results_path}\nresume file: {sitting.state_path}")
    return code


if __name__ == "__main__":
    # `python -m tools.phase3_rows` runs this file as __main__ while tools/phase3_rig.py imports `tools.phase3_rows`: one module,
    # one set of classes (Outcome, RigError, ...), so run the imported copy.
    from tools.phase3_rows import main as _main  # noqa: PLC0415

    sys.exit(_main())
