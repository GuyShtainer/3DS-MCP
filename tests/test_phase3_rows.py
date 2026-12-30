"""Phase 3 lane R: the sitting script ``tools/phase3_rows.py`` rehearsed end to end against a fake console.

The fake (``FakeConsole`` + ``FakeRig``) is a small model of the test app with a virtual clock: nothing really waits.  It
implements the script's ``Rig`` protocol.  Where the pre-review asked for the real thing, the tests use it: lane T's six
golden matrix files, H2's ``HushWindows`` (the fake rig's hush writes and narrows the real ``hush.json``) and, in the last
section, the real ``ProbeService`` on H2's fake app through ``tools/phase3_rig.ServiceRig``.  Every stop rule, the lock, the
transcript, the UNKNOWN ledger, ``hush.json`` and a resume are driven.
"""
from __future__ import annotations

import ast
import json
import os
import re
import signal
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

import tests.appprobe_support  # noqa: F401 - adds the probe reason codes
from threeds_mcp.appprobe.hush import HushWindows
from threeds_mcp.run.unknowns import UnknownLedger
from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE
from threeds_mcp.server.machinelock import MachineLock
from tools import phase3_rows as rows
from tools.phase3_rows import (
    FAIL,
    FAILED,
    NOT_RUN,
    OK,
    PASS,
    REFUSED,
    UNKNOWN,
    Deps,
    Fit,
    Image,
    Outcome,
    Params,
    RigError,
    StatInfo,
)

from tests.fakes.clock import FakeClock

W, H = 10, 6
GOLDEN = Path(__file__).resolve().parents[1] / "testapp" / "fsmatrix" / "golden"
PROBE_DIR = rows.probe_folder(rows.PROC8)
WALL_MS0 = 1_800_000_000_000
SHOT_DIR = "sdmc:/luma/screenshots"


def golden(name: str) -> str:
    return (GOLDEN / name).read_text()


def good_matrix(*, rwhile_allowed: bool = True) -> str:
    """Lane T's real clean run; with ``rwhile_allowed`` the R-while-W cell's session2 row is the two_archives row."""
    text = golden("fsmatrix-clean.csv")
    if not rwhile_allowed:
        return text
    lines = [ln for ln in text.splitlines() if not ln.startswith("f_rw_while,session2,")]
    extra = [ln.replace("f_rw_while,two_archives,", "f_rw_while,session2,") for ln in lines if ln.startswith("f_rw_while,two_archives,")]
    at = max(i for i, ln in enumerate(lines) if ln.startswith("f_rw_while,two_archives,")) + 1
    return "\n".join(lines[:at] + extra + lines[at:]) + "\n"


@dataclass
class App:
    build: str
    pid: int
    nonce: int
    start: float                     # server seconds
    start_ms: int                    # osGetTime at start (what boot.txt and frames.csv's ms are based on)
    ready_at: float                  # server seconds at which the probe answers (inf: never / release build)
    logging: bool = True             # False: the app is on a matrix STOP screen (it never opened its logs)
    stopped: bool = False
    rows_done: int = 0
    hushes: list[tuple[float, float, float]] = field(default_factory=list)   # (start s, end s, polls frozen at)
    rejected: int = 0
    expired: int = 0


class FakeConsole:
    """The console: files, the running app, virtual time.  Options are plain attributes tests flip."""

    def __init__(self, clock: FakeClock, state_dir: Path) -> None:
        self.clock, self.state_dir = clock, state_dir
        self.files: dict[str, bytes] = {
            rows.FRAMES_CSV: (rows.FRAMES_HEADER + "\n" + "".join(
                f"{WALL_MS0 - 100_000 + i * 1000},60,59,1,0,0,0,0,0,9000,0,0,0,0,0,tick\n" for i in range(5))).encode(),
            rows.BOOT_TXT: b"build_id=OLDBUILD\nstart_ms=1\n\n",
        }
        self.dirs = {rows.FSMATRIX_DIR, rows.APP_DIR, SHOT_DIR}
        self.app: App | None = None
        self.pid_counter = 100
        self.matrix_csv = good_matrix()
        self.matrix_stops = False
        self.matrix_hangs = False
        self.ignores_arm = False                 # a build that does not look at arm.txt
        self.violations: list[str] = []          # a stat or read of a log the app holds open
        self.requests: list[tuple[str, float]] = []
        self.open_errors = 0
        self.state_calls = 0
        self.disturb_d = 1                       # late frames per second in the probe build
        self.disturb_frames = 1                  # late frames per second while a frame is taken
        self.disturb_spans: list[tuple[float, float]] = []
        self.shot_count = 0
        self.shots: dict[str, Image] = {}
        self.rig: FakeRig

    def now_s(self) -> float:
        return self.clock.mono()

    def start_app(self, build: str) -> None:
        self.pid_counter += 1
        now = self.now_s()
        start_ms = WALL_MS0 + int(now * 1000)
        nonce = 1000 + self.pid_counter
        ready = float("inf")
        if build == "probe" and rows.ARM_FILE in self.files and not self.ignores_arm:
            del self.files[rows.ARM_FILE]
            if rows.MATRIX_CSV in self.files:
                self.files[rows.MATRIX_CSV + ".prev"] = self.files[rows.MATRIX_CSV]
            self.files[rows.MATRIX_CSV] = self.matrix_csv.encode()
            if self.matrix_stops:
                self.files[rows.STOP_FILE] = b"stop\n"
                self.app = App(build, self.pid_counter, nonce, now, start_ms, ready, logging=False, stopped=True)
                return
            ready = now + 10
        elif build == "probe":
            ready = now + 3
        self.dirs.add("sdmc:/3ds-mcp")
        block = (f"mcpprobe_nonce={nonce:08x}\nmcpprobe_abi=1.0\n" if build == "probe" else "")
        block += f"build_id=TESTBUILD{'+probe' if build == 'probe' else ''}\nstart_ms={start_ms}\ng_frame_addr=0x100000\n\n"
        self.files[rows.BOOT_TXT] += block.encode()
        self.app = App(build, self.pid_counter, nonce, now, start_ms, ready)

    def close_app(self) -> None:
        self.sync_csv()
        self.app = None

    def ready(self) -> bool:
        """True once the probe answers; the probe folder appears with it (mcpprobe_init creates it)."""
        up = self.app is not None and not self.app.stopped and self.now_s() >= self.app.ready_at
        if up:
            self.dirs.add(PROBE_DIR)
        return up

    def app_ms(self) -> float:
        assert self.app
        return (self.now_s() - self.app.start) * 1000.0 * (1 + self.rig.drift_ppm * 1e-6)

    def polls(self, t: float) -> int:
        assert self.app
        silent = sum(max(0.0, min(t, end) - start) for start, end, _ in self.app.hushes)
        return int(4 * (t - self.app.start - silent))

    def sync_csv(self) -> None:
        """frames.csv: one row per whole virtual second the app has run (written when the app closes: nobody reads it before)."""
        app = self.app
        if app is None or not app.logging:
            return
        cur = self.files[rows.FRAMES_CSV]
        for k in range(app.rows_done + 1, int(self.now_s() - app.start) + 1):
            t = app.start + k
            d = 1 if app.build == "release" else self.disturb_d
            if app.build == "probe" and any(a <= t <= b for a, b in self.disturb_spans):
                d = self.disturb_frames
            cur += f"{app.start_ms + k * 1000},60,{60 - d},{d},0,0,0,0,0,9000,0,0,0,0,0,tick\n".encode()
        app.rows_done = max(app.rows_done, int(self.now_s() - app.start))
        self.files[rows.FRAMES_CSV] = cur

    def take_shot(self) -> None:
        self.shot_count += 1
        stamp = f"2026-11-02_10-00-{self.shot_count:02d}.000"
        for screen, tag in ((0, "top"), (1, "bot")):
            self.shots[f"{SHOT_DIR}/{stamp}_{tag}.bmp"] = Image(W, H, self.pixels(screen, 1000 + self.shot_count))

    def pixels(self, screen: int, strip: int, corrupt: bool = False) -> bytes:
        """Static background plus one dynamic strip (row 0)."""
        out = bytearray()
        for y in range(H):
            for x in range(W):
                v = (x * 7 + y * 13 + screen * 50) % 251
                if y == 0:
                    v = (strip * 37 + x) % 251
                if corrupt and (x, y) == (3, 3):
                    v ^= 0x55
                out += bytes([v, v // 2, 255 - v])
        return bytes(out)

    def holds_logs(self) -> bool:
        return self.app is not None and self.app.logging


class FakeRig:
    """Implements the script's ``Rig`` protocol over a ``FakeConsole``."""

    BRACKET_S = 20.0

    def __init__(self, console: FakeConsole, **opts: Any) -> None:
        self.c = console
        self.params_value = Params()
        self.flags = {"gdb_attach": True, "gdb_read_running": False}
        self.latency_s = 0.1
        self.session = 0xAB
        self.seq = 0
        self.fit_samples: dict[int, list[tuple[float, float]]] = {}
        self.closed = False
        self.hush_calls = 0
        self.deadline = 120.0
        self.frame_seconds = 15.0
        self.frame_refused = False
        self.corrupt_pixel = False
        self.right_eye_ok = False
        self.stale_answered = False
        self.expired_answered = False
        self.raw_outcome: Outcome | None = None
        self.hush_until_shrink_s = 0.0
        self.hush_result: Outcome | None = None
        self.hush_write_fails = False
        self.skip_cleanup = False
        self.unknown_at_state = 0
        self.fail_at_state = 0
        self.open_error_at_state = 0
        self.torn_every = 7
        self.halted_mismatch = False
        self.count_per_request = 1                         # how much a probe counts one hostile request (2 = a double count)
        self.report_mode = True                          # mem_pub reports the client's real mode (the flag), not the caller's
        self.chunk_us_max = 1500
        self.poll_cost_ms = 2
        self.crossed = False
        self.drift_ppm = 0.0
        self.max_epoch = 0
        self.epoch_bump_in_hush = False
        self.drop_header_keys: set[str] = set()
        self.no_answer_bytes = False
        self.open_error_base = 0
        self.after_call: Any = None
        for key, value in opts.items():
            setattr(self, key, value)
        console.rig = self

    # ---- local ----
    def server_ms(self) -> float:
        return self.c.now_s() * 1000.0

    def params(self) -> Params:
        return self.params_value

    def has_flag(self, name: str) -> bool:
        return self.flags.get(name, False)

    def open_error_count(self) -> int:
        return self.c.open_errors + self.open_error_base

    def deadline_s(self, tool: str, *args: Any) -> float:
        return self.deadline

    def fit(self) -> Fit | None:
        if not self.c.app:
            return None
        samples = self.fit_samples.get(self.c.app.nonce)
        if not samples:
            return None
        lo, hi = max(s[0] for s in samples), min(s[1] for s in samples)
        return Fit(lo, hi, self.crossed or lo > hi)

    def close(self) -> None:
        self.closed = True

    # ---- fenced reads ----
    def pid_of(self, proc8: str) -> int | None:
        return self.c.app.pid if self.c.app else None

    def _guard_log(self, path: str, what: str) -> None:
        if path in (rows.FRAMES_CSV, rows.BOOT_TXT, rows.MATRIX_CSV) and self.c.holds_logs():
            self.c.violations.append(f"{what} of {path} while the app runs")

    def stat(self, path: str) -> StatInfo:
        self.c.ready()
        self._guard_log(path, "stat")
        return StatInfo(path in self.c.dirs or path in self.c.files)

    def size(self, path: str) -> int:
        self.c.ready()
        self._guard_log(path, "size")
        if path not in self.c.files:
            raise RigError(f"{path} not found")
        return len(self.c.files[path])

    def read_range(self, path: str, offset: int, length: int) -> bytes:
        self._guard_log(path, "read")
        if path not in self.c.files:
            raise RigError(f"{path} not found")
        return self.c.files[path][offset:offset + length]

    def shot_names(self, screen: int) -> list[str]:
        tag = "top" if screen == 0 else "bot"
        return sorted(n for n in self.c.shots if n.endswith(f"_{tag}.bmp"))

    def read_shot(self, name: str) -> Image:
        return self.c.shots[name]

    # ---- sending ----
    def put(self, path: str, data: bytes, *, effect: Any) -> Outcome:
        parent = path.rsplit("/", 1)[0]
        if parent not in self.c.dirs:
            return Outcome(REFUSED, "BAD_ARGUMENT", "parent folder missing")
        effect.mark("put: open packet sent")
        self.c.files[path] = data
        effect.clear()
        return Outcome(OK)

    def _wire(self, name: str) -> tuple[float, float, float]:
        """One request: time passes, the app (if ready) answers in the middle.  Returns (t_go, app_ms, t_seen)."""
        c = self.c
        c.requests.append((name, self.server_ms()))
        t_go = self.server_ms()
        c.clock.advance(self.latency_s / 2)
        app_ms = c.app_ms()
        c.clock.advance(self.latency_s / 2)
        t_seen = self.server_ms()
        self.seq += 1
        app = c.app
        assert app is not None
        self.fit_samples.setdefault(app.nonce, []).append((app_ms - t_seen, app_ms - t_go))
        for q in range(1, self.seq - 1):
            if not self.skip_cleanup:
                c.files.pop(rows.rsp_name(rows.PROC8, self.session, q), None)
        c.files[rows.rsp_name(rows.PROC8, self.session, self.seq)] = b"x"
        return t_go, app_ms, t_seen

    def header(self, app_ms: float) -> dict[str, Any]:
        c, app = self.c, self.c.app
        assert app is not None
        t = app.start + app_ms / 1000.0
        hushed = any(s <= t < e for s, e, _ in app.hushes)
        hush = app.hushes[-1] if app.hushes else None
        done = hush is not None and t >= hush[1]
        polls = c.polls(t)
        head = {
            "state": 1 | (2 if hushed else 0) | 8, "poll_ms": 250, "polls": polls, "poll_errors": 0,
            "poll_wall_ms_total": polls * self.poll_cost_ms, "fs_calls": polls + self.seq, "req_rejected": app.rejected,
            "req_expired": app.expired, "req_superseded": 0, "names_overflow": 0,
            "hush_until_ms": (hush[1] - app.start) * 1000 - self.hush_until_shrink_s * 1000 if hush else 0,
            "hush_started_ms": (hush[0] - app.start) * 1000 if hush else 0,
            "hush_polls_at_start": hush[2] if hush else 0, "hush_polls_at_end": hush[2] if done else 0,
            "hush_fs_calls_at_start": hush[2] if hush else 0, "hush_fs_calls_at_end": hush[2] if done else 0,
            "hush_count": sum(1 for s, e, _ in app.hushes if t >= e),
            "clock_epoch": 1 if (self.epoch_bump_in_hush and done) else 0, "chunk_us_max": self.chunk_us_max, "op_us_max": 2000,
            "frame_copy_us_max": 900, "boot_nonce": app.nonce, "build_id": "TESTBUILD+probe", "proc8": rows.PROC8,
            "pub_ms": 2000, "abi_major": 1, "abi_minor": 0, "header_bytes": 256, "total_bytes": 300000,
            "counters_off": 256, "counters_bytes": 2048, "pub_off": 2304, "pub_bytes": 2336, "log_off": 4640,
            "log_bytes": 16400, "frame_off": 21040, "frame_bytes": 288032,
        }
        for key in self.drop_header_keys:
            head.pop(key, None)
        return head

    def _answer(self, name: str, effect: Any) -> Outcome:
        c = self.c
        up = c.ready()
        if c.app is None or c.app.build != "probe" or c.app.stopped:
            return Outcome(REFUSED, "APP_NOT_RUNNING", "no probe build is running")
        if PROBE_DIR not in c.dirs:
            return Outcome(REFUSED, "PROBE_ABSENT", "no probe folder")
        if effect.time_left_s() < self.BRACKET_S + 2:
            return Outcome(FAILED, "DEADLINE", "nothing live: only an inert req- was written")
        effect.mark(f"the verdict wait for the {name}")
        if not up:
            c.clock.advance(20.0)
            effect.clear()
            return Outcome(UNKNOWN, "PROBE_HELLO_UNANSWERED", "hello without an answer")
        t_go, app_ms, t_seen = self._wire(name)
        effect.clear()
        counters = {"frames": int(app_ms / 1000 * 60), "frame_us_max": 20000, "max_epoch": self.max_epoch}
        return Outcome(OK, data={
            "app_ms": app_ms, "t_go_ms": t_go, "t_seen_ms": t_seen, "pid": c.app.pid, "nonce": c.app.nonce,
            "session": self.session, "seq": self.seq, "header": self.header(app_ms), "counters": counters})

    def hello(self, *, effect: Any) -> Outcome:
        return self._answer("hello", effect)

    def state(self, *, effect: Any) -> Outcome:
        self.c.state_calls += 1
        n = self.c.state_calls
        if self.unknown_at_state == n:
            effect.mark("verdict wait")
            return Outcome(UNKNOWN, "PROBE_MARKER_UNSURE", "the verdict wait was cut")
        if self.fail_at_state == n:
            effect.mark("verdict wait")
            self.c.clock.advance(10)
            effect.clear()
            return Outcome(FAILED, "PROBE_NO_ANSWER", "no answer")
        if self.open_error_at_state == n:
            self.c.open_errors += 1
        return self._answer("state", effect)

    def reset(self, *, effect: Any) -> Outcome:
        out = self._answer("reset", effect)
        if out.ok:
            self.max_epoch += 1
            out.data["counters"]["max_epoch"] = self.max_epoch
        return out

    def frame(self, screen: int, eye: int, *, effect: Any) -> Outcome:
        c = self.c
        if eye == 1 and not self.right_eye_ok:
            out = self._answer("frame", effect)
            return out if not out.ok else Outcome(FAILED, "PROBE_NO_EYE", "2D mode")
        if self.frame_refused:
            return Outcome(REFUSED, "PROBE_FRAME_TOO_SLOW", "over probe_frame_max_s")
        t0 = c.now_s()
        c.clock.advance(self.frame_seconds)
        out = self._answer("frame", effect)
        if not out.ok:
            return out
        c.disturb_spans.append((t0, c.now_s()))
        data = {"width": W, "height": H, "format": 2, "layout": 0, "app_frame": 4242,
                "rgb": c.pixels(screen, 1000 + c.shot_count + len(c.disturb_spans), self.corrupt_pixel)}
        if not self.no_answer_bytes:
            data["answer_bytes"] = 153632
        return Outcome(OK, data=data)

    def hush(self, *, effect: Any, seconds: int = 0) -> Outcome:  # pragma: no cover - replaced below (positional seconds)
        raise NotImplementedError

    def submit_raw(self, cmd: str, *, stale_nonce: int | None, expired: bool, effect: Any) -> Outcome:
        app = self.c.app
        assert app is not None
        if self.raw_outcome is not None:
            return self.raw_outcome
        self.c.requests.append(("raw", self.server_ms()))
        effect.mark("verdict wait for the hostile request")
        self.c.clock.advance(11.0)                       # the verdict wait: E + S
        effect.clear()
        if stale_nonce is not None:
            if self.stale_answered:
                return Outcome(OK)
            app.rejected += self.count_per_request
        if expired:
            if self.expired_answered:
                return Outcome(OK)
            app.expired += self.count_per_request
        return Outcome(FAILED, "PROBE_NO_ANSWER", "no answer after E + S")

    def mem_pub(self, *, halted: bool, effect: Any) -> Outcome:
        c = self.c
        effect.mark("gdb read")
        c.clock.advance(0.2)
        n = len(c.requests)
        c.requests.append(("mem", self.server_ms()))
        effect.clear()
        # what the real client does (RECHECK RM1): the mode comes from the flag alone, never from the caller's ``halted``
        halted = not self.flags.get("gdb_read_running", False) if self.report_mode else halted
        if not halted and self.torn_every and n % self.torn_every == 0:
            return Outcome(FAILED, "PROBE_TORN", "bracket never matched", {"halted": False})
        app_ms = c.app_ms()
        header = self.header(app_ms)
        if self.halted_mismatch:
            header["poll_ms"] = 999
        return Outcome(OK, data={"halted": halted, "pub": {"pub_done": 7, "pub_begin": 7, "header": header,
                                                            "counters": {"frames": int(app_ms / 1000 * 60)}}})


def _fake_hush(self: FakeRig, seconds: int, *, effect: Any) -> Outcome:
    """Like ``ProbeService.hush``: the real ``HushWindows`` is written BEFORE the request, then narrowed."""
    self.hush_calls += 1
    c, app = self.c, self.c.app
    assert app is not None
    windows = HushWindows(c.state_dir, c.clock.wall, c.clock.mono)
    if self.hush_write_fails:
        return Outcome(REFUSED, "STATE_DIR_UNUSABLE", "hush.json cannot be written; nothing was sent")
    pessimistic = c.clock.wall() + 2 * 5 + 3 + seconds + 2.5 + 0.5 + 1.0
    windows.begin("testapp", app.pid, app.nonce, pessimistic)
    effect.mark("the verdict wait for the hush")
    if self.hush_result is not None:
        c.clock.advance(10)
        effect.clear()
        return self.hush_result
    t_go, app_ms, t_seen = self._wire("hush")
    mid = app.start + app_ms / 1000.0
    app.hushes.append((mid, mid + seconds, c.polls(mid)))
    effect.clear()
    windows.narrow("testapp", app.pid, app.nonce, c.clock.wall() + seconds + 3.0)
    return Outcome(OK, data={"hush_until_ms": app_ms + seconds * 1000, "clock_epoch": 0, "app_ms": app_ms,
                             "t_go_ms": t_go, "t_seen_ms": t_seen, "nonce": app.nonce, "pid": app.pid})


FakeRig.hush = _fake_hush  # type: ignore[method-assign,assignment]


class Operator:
    """Guy: answers prompts and acts on the console when the script says what to do."""

    def __init__(self, console: FakeConsole) -> None:
        self.c = console
        self.last = ""
        self.said: list[str] = []
        self.prompts: list[str] = []
        self.sd_copy = True
        self.phase0_ok = True
        self.counters_ok = True
        self.hangs = False
        self.stop_at = ""
        self.on_prompt: Any = None
        self.gate_no = ""                      # the id of a [Mac] gate Guy answers "n" to
        self.lid_skip, self.lid_s = False, 60.0  # PM9's optional lid sample

    def say(self, text: str) -> None:
        self.said.append(text)
        if text.lstrip().startswith(">>>"):
            self.last = text

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if self.on_prompt is not None:
            self.on_prompt(prompt)
        if "[y/n]" in prompt:
            if "[gate " in prompt:
                return "n" if self.gate_no and f"[gate {self.gate_no}]" in prompt else "y"
            if "copy of the SD card" in prompt:
                return "y" if self.sd_copy else "n"
            if "Phase 0" in prompt:
                return "y" if self.phase0_ok else "n"
            if "counters running" in prompt:
                return "y" if self.counters_ok else "n"
            return "y"
        if self.stop_at and self.stop_at in self.last:
            self.stop_at = ""
            return "stop"
        text, c = self.last, self.c
        low = text.lower()
        if "FSMATRIX" in text:
            if self.hangs:
                return "hung"
            c.start_app("probe")
            c.clock.advance(30.0)                              # the matrix takes seconds; Guy waits for the screen text
            c.close_app()
        elif "Start the RELEASE" in text:
            c.start_app("release")
        elif "Install the MCPPROBE=1" in text:
            pass
        elif "Start the MCPPROBE=1 build again" in text:
            c.start_app("probe")
            c.clock.advance(4.0)                               # Guy presses Enter when the counters show
        elif "LID" in text:
            if self.lid_skip:
                return "skip"
            c.clock.advance(self.lid_s)                        # the lid is shut that long
        elif "Rosalina screenshot BY HAND" in text:
            c.take_shot()
        elif "close the" in low:
            c.close_app()
        return ""


@dataclass
class Rehearsal:
    tmp: Path
    clock: FakeClock
    console: FakeConsole
    rig: FakeRig
    op: Operator
    rigs: list[FakeRig] = field(default_factory=list)

    @property
    def state_dir(self) -> Path:
        return self.tmp / "state"

    @property
    def results(self) -> Path:
        return self.tmp / "RESULTS.md"

    def deps(self, **overrides: Any) -> Deps:
        def factory(_args: Any, _dir: Path) -> FakeRig:
            self.rigs.append(self.rig)
            return self.rig
        deps = Deps(clock=self.clock, say=self.op.say, ask=self.op.ask, rig_factory=factory)
        for key, value in overrides.items():
            setattr(deps, key, value)
        return deps

    def run(self, *argv: str, **overrides: Any) -> int:
        args = ["--state-dir", str(self.state_dir), "--results", str(self.results), *argv]
        return rows.main(args, self.deps(**overrides))

    def state(self) -> dict[str, Any]:
        return json.loads((self.state_dir / rows.STATE_FILE).read_text())

    def row(self, rid: str) -> dict[str, Any]:
        return self.state()["rows"][rid]

    def status(self, rid: str) -> str:
        return self.state()["rows"].get(rid, {}).get("status", NOT_RUN)

    def run_folder(self) -> Path:
        return sorted((self.state_dir / "runs").glob("*/"))[-1]

    def transcript(self) -> list[dict[str, Any]]:
        runs = sorted((self.state_dir / "runs").glob("*/transcript.jsonl"))
        return [json.loads(line) for line in runs[-1].read_text().splitlines()]

    def calls(self, tool: str) -> list[dict[str, Any]]:
        return [line for line in self.transcript() if line.get("tool") == f"phase3_rows:{tool}"]


@pytest.fixture
def rig_env(tmp_path: Path) -> Rehearsal:
    clock = FakeClock()
    console = FakeConsole(clock, tmp_path / "state")
    return Rehearsal(tmp_path, clock, console, FakeRig(console), Operator(console))


def raiser(exc: BaseException, *, mark: bool = True, log: list[int] | None = None, console: FakeConsole | None = None):
    """A sending rig method that raises ``exc`` (after ``effect.mark()`` when ``mark``): the "packet" was sent."""
    def fn(*_a: Any, effect: Any, **_k: Any) -> Outcome:
        if log is not None and console is not None:
            log.append(len(console.requests))
        if mark:
            effect.mark("the packet was sent")
        raise exc
    return fn


# ============================================================================ units
def test_parse_hist_picks_rows_by_the_ms_column_and_counts_loss():
    header = rows.FRAMES_HEADER + "\n"
    body = "".join(f"{1000 * i},60,58,2,0,0,0,0,0,9,{i // 2},0,0,0,0,tick\n" for i in range(1, 11))
    got = rows.parse_hist(header + body, 3000, 8000)               # rows with ms 4000 .. 8000
    assert got["rows"] == 5 and got["frames"] == 300 and got["buckets"][0] == 290 and got["first_ms"] == 4000
    assert got["lost"] == 8 // 2 - 4 // 2 and len(got["kept"]) == 5
    assert rows.parse_hist("garbage,x\nmore\n", 0, 10**12)["bad_rows"] == 2
    resume = "9000,0,0,0,0,0,0,0,0,0,0,0,0,0,1,resume\n"
    assert rows.parse_hist(body + resume, 0, 10**12)["resumes"] == 1


def test_whole_lines_cuts_partial_lines():
    assert rows.whole_lines(b"1,2\n3,4\n5,", from_start=True) == "1,2\n3,4\n"
    assert rows.whole_lines(b"2\n3,4\n5,6\n", from_start=False) == "3,4\n5,6\n"


def test_hist_valid_and_diff():
    ok = {"frames": 100, "buckets": [98, 2, 0, 0, 0, 0, 0], "rows": 300}
    assert rows.hist_valid({**ok, "frames": 18000, "buckets": [17900, 100, 0, 0, 0, 0, 0]}, 300) == ""
    assert "no frames" in rows.hist_valid({"frames": 0, "buckets": [0] * 7, "rows": 300}, 300)
    # frames > 0 but every bucket 0 is NOT a pass (it used to give a 0.0 difference)
    assert "buckets add up" in rows.hist_valid({"frames": 18000, "buckets": [0] * 7, "rows": 300}, 300)
    assert "rows in a" in rows.hist_valid({"frames": 18000, "buckets": [18000, 0, 0, 0, 0, 0, 0], "rows": 10}, 300)
    assert "fewer than" in rows.hist_valid({"frames": 100, "buckets": [100, 0, 0, 0, 0, 0, 0], "rows": 300}, 300)
    b = {"frames": 100, "buckets": [97, 3, 0, 0, 0, 0, 0]}
    assert rows.hist_diff(ok, b) == pytest.approx(0.01)
    assert rows.hist_diff({"frames": 100, "buckets": [0] * 7}, b) == 1.0
    assert rows.hist_diff(ok, {"frames": 0, "buckets": [0] * 7}) == 1.0


def test_percentile_nearest_rank():
    assert rows.percentile([5, 1, 3, 2, 4], 50) == 3
    assert rows.percentile(list(range(1, 101)), 99) == 99
    assert rows.percentile([], 99) == 0.0


# ---- lane T's real files (R pre-review M1) ----
def test_the_clean_golden_file_passes_with_the_findings_listed():
    got = rows.evaluate_matrix(golden("fsmatrix-clean.csv"))
    assert got["problems"] == [] and got["cells"] == 30 and got["planned"] == 30 and got["done"] == 30
    assert got["refused"] == 2 and "f_rw_while/session2(0xdead0001)" in got["refused_cells"]
    assert got["rwhile_w"] == "refused" and got["live_read_ok"] is False         # a finding, not a stop
    assert got["dir_cells"] == 7


@pytest.mark.parametrize(("name", "needle"), [
    ("fsmatrix-stop.csv", "stop_unexpected at f_r_then_w/same"),
    ("fsmatrix-stop-close.csv", "stop_close at f_rw_while/two_archives"),
    ("fsmatrix-stop-mode.csv", "the Rosalina model is missing"),
    ("fsmatrix-stop-dir.csv", "directory-level refusal: d_create_while_list/session2 (rc 0xdead0008)"),
    ("fsmatrix-stop-size.csv", "stop_size at f_w_then_r/same"),
])
def test_every_stop_golden_file_is_a_problem_with_its_cell_named(name, needle):
    problems = rows.evaluate_matrix(golden(name))["problems"]
    assert any(needle in p for p in problems), problems


def test_the_stop_dir_golden_ran_to_the_end_but_is_still_a_stop():
    got = rows.evaluate_matrix(golden("fsmatrix-stop-dir.csv"))
    assert got["end"] == "stop_dir_refused" and got["live_read_ok"] is True and any("stop_dir_refused" in p for p in got["problems"])


def test_a_matrix_with_the_rwhile_cell_allowed_in_all_modes_has_live_read_ok():
    got = rows.evaluate_matrix(good_matrix())
    assert got["problems"] == [] and got["live_read_ok"] is True and got["rwhile_modes"] == "same=allowed/two_archives=allowed/session2=allowed"


def _drop(text: str, prefix: str) -> str:
    return "".join(ln + "\n" for ln in text.splitlines() if not ln.startswith(prefix))


@pytest.mark.parametrize(("mutate", "needle"), [
    # a file with only an R-while-W row and an end row can no longer PASS
    (lambda t: "\n".join(ln for ln in t.splitlines() if ln.startswith(("cell,", "matrix,", "f_rw_while,"))) + "\n", "planned 30 runs"),
    (lambda t: _drop(t, "d_stat_while_list,session2,-1,sum"), "d_stat_while_list/session2: no verdict row"),
    (lambda t: t.replace("d_stat_while_list,same,-1,sum,0x00000000,0,allowed", "d_stat_while_list,same,-1,sum,0x00000000,0,none"), "'none'"),
    (lambda t: t.replace("d_stat_while_list,same,-1,sum,0x00000000,0,allowed", "d_stat_while_list,same,-1,sum,0x00000000,0,refused"), "directory-level refusal: d_stat_while_list/same"),
    (lambda t: _drop(t, "f_rw_while,session2,-1,sum"), "f_rw_while/session2: no verdict row"),
    (lambda t: _drop(t, "matrix,same,-1,end"), "no end row"),
    (lambda t: t.replace("matrix,same,-1,end,0x00000000,30,pass", "matrix,same,-1,end,0x00000000,29,pass"), "the end row says 29"),
    (lambda t: t.replace("matrix,same,-1,begin,0x00000000,30,armed", "matrix,same,-1,begin,0x00000000,31,armed"), "planned 31"),
    (lambda t: t.replace("f_rr,same,-2,verify,0x00000000,16,ok", "f_rr,same,-2,verify,0x00000000,16,size"), "verify found 'size'"),
    (lambda t: t.replace("cell,mode,step,op,rc,val,outcome", "cell,mode,outcome,code,note"), "the header is not"),
    (lambda t: t.rstrip("\n"), "cut off"),
    (lambda t: t.replace("f_rr,same,-1,sum,0x00000000,0,allowed", "f_rr,same,-1,sum,0x00000000,0,maybe"), "unknown verdict 'maybe'"),
    (lambda t: t + "f_rr,same,-1,mode,0x00000000,0,not_run\n", "could not be set up"),
])
def test_evaluate_matrix_mutations_are_all_problems(mutate, needle):
    problems = rows.evaluate_matrix(mutate(golden("fsmatrix-clean.csv")))["problems"]
    assert any(needle in p for p in problems), problems


def test_a_hang_names_the_last_cell_that_began():
    lines = golden("fsmatrix-clean.csv").splitlines()
    cut = next(i for i, ln in enumerate(lines) if ln.startswith("d_dir_open_while_list,session2,-1,begin"))
    got = rows.evaluate_matrix("\n".join(lines[:cut + 1]) + "\n")
    assert got["hang"] == "d_dir_open_while_list/session2" and any("hung or lost power at d_dir_open_while_list/session2" in p for p in got["problems"])


def test_estimate_clock_no_drift_and_known_drift():
    def samples(n, offset=5000.0, width=500.0, drift_ppm=0.0, step_s=5.0):
        out = []
        for i in range(n):
            t = 100_000.0 + i * step_s * 1000
            out.append([t + offset + (t - 100_000.0) * drift_ppm * 1e-6 + width / 2, t, t + width])
        return out

    flat = rows.estimate_clock(samples(300), 3000, 500, 200)
    assert flat["enough"] and abs(flat["drift_ppm"]) < 1 and flat["max_width_ms"] == pytest.approx(500)
    assert not flat["crossed"] and flat["rate_hz"] == pytest.approx(268_111_856, rel=1e-6)
    assert rows.estimate_clock(samples(300, drift_ppm=100), 3000, 500, 200)["drift_ppm"] == pytest.approx(100, abs=15)
    bad = samples(300)
    for s in bad[100:200]:
        s[0] += 5000
    assert rows.estimate_clock(bad, 3000, 500, 200)["crossed"]
    assert not rows.estimate_clock(samples(5), 3000, 500, 200)["enough"]
    assert not rows.estimate_clock(samples(50), 3000, 500, 200)["enough"]


def test_compare_on_mask_ignores_the_dynamic_strip():
    c = FakeConsole(FakeClock(), Path("."))
    a, b = Image(W, H, c.pixels(1, 1)), Image(W, H, c.pixels(1, 2))
    good = rows.compare_on_mask(c.pixels(1, 3), W, H, a, b)
    assert good["mismatch"] == 0 and 0.5 < good["mask_fraction"] < 1.0
    assert rows.compare_on_mask(c.pixels(1, 3, corrupt=True), W, H, a, b)["mismatch"] == 1
    assert not rows.compare_on_mask(b"\0", W, H, a, b)["size_match"]


def test_call_scope_counts_down_from_the_rigs_deadline_and_tracks_the_mark():
    clock = FakeClock()
    scope = rows.CallScope(clock, 86.0)
    assert scope.effect.time_left_s() == pytest.approx(86.0) and not scope.marked
    clock.advance(30)
    assert scope.effect.time_left_s() == pytest.approx(56.0)
    scope.effect.mark("sent")
    assert scope.marked and scope.text == "sent"
    scope.effect.clear()
    assert not scope.marked


def _imports(path: str) -> set[str]:
    tree = ast.parse(Path(path).read_text())
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_the_script_opens_no_socket():
    imported = {m.split(".")[0] for m in _imports(rows.__file__)}
    assert not imported & {"socket", "ftplib", "urllib", "http", "requests", "asyncio"}


def test_the_script_and_its_rig_import_nothing_that_sends_input():
    """B3: no guard lease is needed only because nothing here can press a button, send IR or run the shot macro."""
    banned = ("threeds_mcp.input", "threeds_mcp.ir", "threeds_mcp.buttons", "threeds_mcp.script", "threeds_mcp.guard",
              "threeds_mcp.guardclient", "threeds_mcp.screens.macro", "threeds_mcp.screens.menuscripts", "threeds_mcp.screens.camera")
    for path in (rows.__file__, str(Path(rows.__file__).with_name("phase3_rig.py"))):
        bad = [m for m in _imports(path) if any(m == b or m.startswith(b + ".") for b in banned)]
        assert not bad, (path, bad)


def test_the_rig_contract_has_no_input_or_shot_macro_method():
    names = set(dir(rows.Rig)) | set(dir(FakeRig))
    assert not names & {"play", "press", "ir_send", "neutral", "rosalina_shot", "shot_macro", "combo"}
    assert {"shot_names", "read_shot"} <= set(dir(rows.Rig))


def test_the_script_has_no_hush_store_of_its_own():
    """B2: hush.json is H2's HushWindows; the script's own store, precaution and narrowing are gone."""
    for name in ("FileHushStore", "HushStore", "HushStoreError", "precaution_s", "_narrow_hush"):
        assert not hasattr(rows, name) and not hasattr(rows.Sitting, name), name
    assert rows.HUSH_FILE == "hush.json"


def test_h2s_exceptions_map_to_outcomes_and_nothing_else_does():
    from threeds_mcp.appprobe.transport_files import ProbeFailed
    from threeds_mcp.server.results import Reason, Refused, Unknown
    from tools.phase3_rig import outcome_of_exception

    assert outcome_of_exception(Refused(Reason.PROBE_HUSHED, "t")) == Outcome(REFUSED, "PROBE_HUSHED", "t")
    failed = outcome_of_exception(ProbeFailed(Reason.PROBE_NO_ANSWER, "none", extra=1))
    assert failed is not None and (failed.kind, failed.reason, failed.data) == (FAILED, "PROBE_NO_ANSWER", {"extra": 1})
    assert outcome_of_exception(Unknown(Reason.PROBE_HUSH_UNREADABLE, "t")).kind == UNKNOWN
    assert outcome_of_exception(KeyError("x")) is None and outcome_of_exception(KeyboardInterrupt()) is None


# ============================================================================ the full rehearsal
def test_full_sitting_passes_every_row(rig_env: Rehearsal):
    r = rig_env
    assert r.run() == 0
    state = r.state()
    for rid in rows.TABLE_ORDER:
        assert state["rows"][rid]["status"] == PASS, (rid, state["rows"][rid])
    text = r.results.read_text()
    for rid in rows.TABLE_ORDER:
        assert f"| {rid} " in text
    assert text.count("| PASS |") == 11 and "| NOT RUN |" not in text and "| FAIL |" not in text
    assert "p99_ms=" in text and "drift_ppm=" in text and "nonce_changed=True" in text      # raw numbers kept
    assert r.console.violations == []                                                       # no held log was touched
    assert r.rig.closed
    said = "\n".join(r.op.said)
    assert said.index("=== PM3a") < said.index("=== PM0") < said.index("=== PM1") < said.index("=== PM9")


def test_results_md_names_the_exit_level_and_the_pm0_finding(rig_env: Rehearsal):
    r = rig_env
    r.console.matrix_csv = good_matrix(rwhile_allowed=False)
    assert r.run() == 0
    text = r.results.read_text()
    assert "Exit level reached: E-full" in text
    assert "PM0 finding: R-while-W is not allowed in all three modes" in text and "same=allowed/two_archives=allowed/session2=refused" in text


def test_results_md_exit_level_is_e_min_when_frames_do_not_fit(rig_env: Rehearsal):
    r = rig_env
    r.rig.frame_refused = True
    r.run()
    assert "Exit level reached: E-min" in r.results.read_text()


def test_raw_evidence_is_kept_in_the_run_folder(rig_env: Rehearsal):
    r = rig_env
    assert r.run() == 0
    folder = r.run_folder()
    names = {p.name for p in folder.iterdir()}
    assert {"fsmatrix.csv", "pm2_latency_ms.json", "pm9_samples.json", "pm3a_window.csv", "pm3b_window.csv", "pm7_window.csv"} <= names
    assert {f"pm4_{s}_{k}.png" for s in ("bottom", "top") for k in ("probe", "shot_a", "shot_b")} <= names
    assert (folder / "fsmatrix.csv").read_text() == good_matrix()
    assert len(json.loads((folder / "pm2_latency_ms.json").read_text())["latency_ms"]) == 200
    assert len(json.loads((folder / "pm9_samples.json").read_text())["samples"]) > 200
    assert (folder / "pm4_top_probe.png").read_bytes().startswith(b"\x89PNG")
    assert r.row("PM0")["numbers"]["csv_file"] == "fsmatrix.csv" and r.row("PM2")["numbers"]["latency_file"] == "pm2_latency_ms.json"


def test_transcript_has_a_signed_line_per_console_call_and_the_run_ends_pass(rig_env: Rehearsal):
    r = rig_env
    assert r.run() == 0
    lines = r.transcript()
    tools = {line.get("tool") for line in lines}
    assert {f"phase3_rows:{t}" for t in ("hello", "state", "frame", "hush", "put", "stat", "read_range", "pid_of", "shot_names", "read_shot")} <= tools
    assert all("_hmac" in line for line in lines)
    assert lines[-1]["event"] == "end" and lines[-1]["verdict"] == "PASS"


def test_a_read_that_raised_still_has_its_transcript_line(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a")                                         # on record; now break stat for PM0
    def broken(path: str) -> StatInfo:
        raise RigError("the link is down")
    r.rig.stat = broken                                              # type: ignore[method-assign]
    r.run("--rows", "PM0")
    failed = [ln for ln in r.calls("stat") if ln["class"] == "FAILED"]
    assert failed and failed[0]["reason"] == "RIG_ERROR" and "link is down" in failed[0]["text"]
    assert r.status("PM0") == NOT_RUN or r.status("PM0") == FAIL


def test_pm2_sends_200_requests_and_keeps_latencies(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1,PM2")
    numbers = r.row("PM2")["numbers"]
    assert numbers["requests"] == 200 and numbers["open_errors"] == 0
    assert numbers["p50_ms"] == 100 and numbers["p99_ms"] == 100


def test_windows_come_from_the_ms_column_and_no_log_is_touched_while_the_app_runs(rig_env: Rehearsal):
    r = rig_env
    assert r.run() == 0
    assert r.console.violations == []
    hist = r.state()["hist"]
    assert set(hist) == {"PM3a", "PM3b", "PM7"}
    assert hist["PM3a"]["window_s"] == 300.0 and 295 <= hist["PM3a"]["rows"] <= 300
    assert 300 <= hist["PM3b"]["window_s"] < 340 and hist["PM3b"]["rows"] >= 0.9 * hist["PM3b"]["window_s"]
    assert hist["PM7"]["window_s"] >= 250
    # no probe request inside PM3b's window (from its first state to its last)
    reqs = [t for _name, t in r.console.requests]
    gaps = [b - a for a, b in zip(reqs, reqs[1:], strict=False)]
    assert sum(1 for g in gaps if g >= rows.HIST_WINDOW_S * 1000) == 1                      # PM3b's window, and only it
    states = [ln for ln in r.calls("state") if ln["args"]["row"] == "PM3b"]
    assert len(states) == 2                                                          # its first and last state, nothing between


def test_pm3a_waits_five_minutes_and_reads_the_file_only_after_the_close(rig_env: Rehearsal):
    r = rig_env
    start = r.clock.mono()
    r.run("--rows", "PM3a")
    assert r.clock.mono() - start >= rows.HIST_WINDOW_S
    assert r.status("PM3a") == PASS and r.console.violations == []
    assert r.row("PM3a")["numbers"]["rows"] >= 295


def test_pm3a_fails_when_the_last_boot_is_a_probe_build(rig_env: Rehearsal):
    """m4: PM3a must prove it measured the release build (boot.txt's last block has no +probe)."""
    r = rig_env
    r.op.on_prompt = None
    orig = r.console.start_app
    r.console.start_app = lambda build: orig("probe")                # type: ignore[method-assign]
    r.run("--rows", "PM3a")
    assert r.status("PM3a") == FAIL and "probe build" in r.row("PM3a")["note"]


def test_pm3a_fails_when_frames_csv_has_too_few_rows(rig_env: Rehearsal):
    r = rig_env
    r.console.disturb_d = 1
    orig = r.console.sync_csv

    def thin() -> None:
        orig()
        text = r.console.files[rows.FRAMES_CSV].decode().splitlines(keepends=True)
        r.console.files[rows.FRAMES_CSV] = "".join(text[:1] + text[1:6] + text[6::5]).encode()
    r.console.sync_csv = thin                                        # type: ignore[method-assign]
    r.run("--rows", "PM3a")
    assert r.status("PM3a") == FAIL and "not usable" in r.row("PM3a")["note"]


# ============================================================================ refusals to start
def test_refuses_while_another_server_holds_the_machine_lock(rig_env: Rehearsal):
    r = rig_env
    other = MachineLock(r.state_dir)
    assert other.acquire() is None
    try:
        assert r.run() == 2
    finally:
        other.release()
    assert "lock is held" in "\n".join(r.op.said)
    assert r.rigs == [] and r.console.requests == []


def test_lock_is_released_at_the_end(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a")
    again = MachineLock(r.state_dir)
    assert again.acquire() is None
    again.release()


def test_refuses_while_the_unknown_ledger_holds_an_entry(rig_env: Rehearsal):
    r = rig_env
    UnknownLedger(r.state_dir).add("n3ds_something", "earlier-run", 1_800_000_000.0)
    assert r.run() == 2
    said = "\n".join(r.op.said)
    assert "unresolved UNKNOWN" in said and "unknowns --clear" in said
    assert r.rigs == [] and r.console.requests == []


def test_refuses_while_a_latch_record_is_on_disk(rig_env: Rehearsal):
    r = rig_env
    r.state_dir.mkdir(parents=True)
    (r.state_dir / PENDING_LATCH_FILE).write_text(json.dumps({"reason": "earlier UNKNOWN"}))
    assert r.run() == 2
    assert "latch is on record" in "\n".join(r.op.said) and r.rigs == []


def test_refuses_without_a_connected_rig(rig_env: Rehearsal):
    r = rig_env
    code = rows.main(["--state-dir", str(r.state_dir), "--results", str(r.results)], Deps(clock=r.clock, say=r.op.say, ask=r.op.ask))
    assert code == 2 and "no connected rig" in "\n".join(r.op.said)


def test_bad_row_name_and_list(rig_env: Rehearsal, capsys):
    r = rig_env
    assert r.run("--rows", "PM42") == 2
    assert rows.main(["--list"], Deps(say=print)) == 0
    assert "PM8" in capsys.readouterr().out


def test_a_ledger_entry_or_latch_that_appears_mid_sitting_stops_before_the_next_call(rig_env: Rehearsal):
    """m7: the ledger and the latch records are read again before every sending call."""
    r = rig_env
    seen = {}

    def late_latch(prompt: str) -> None:
        if "[y/n]" not in prompt and "close the" in r.op.last.lower() and not seen:
            seen["at"] = len(r.console.requests)
            (r.state_dir / PENDING_LATCH_FILE).write_text(json.dumps({"reason": "the guard latched"}))

    r.run("--rows", "PM3a")
    r.op.on_prompt = late_latch
    assert r.run("--rows", "PM0,PM1") == 1
    assert "latch is on record" in r.row("PM0")["note"] or "latch" in r.row("PM0")["note"]
    assert r.console.requests == []                                  # not one probe request after the latch
    assert not r.calls("put")                                        # not even the arm file


# ============================================================================ B1: anything that escapes a sending call is UNKNOWN
def test_unknown_writes_ledger_and_latch_and_stops_the_sitting(rig_env: Rehearsal):
    r = rig_env
    r.rig.unknown_at_state = 40
    assert r.run() == 1
    assert r.status("PM2") == FAIL and "UNKNOWN" in r.row("PM2")["note"]
    assert UnknownLedger(r.state_dir).state().count == 1
    assert (r.state_dir / PENDING_LATCH_FILE).exists()
    assert r.status("PM3b") == NOT_RUN and "PM4" not in r.state()["rows"]
    said = "\n".join(r.op.said)
    assert "unknowns --clear" in said and "the UNKNOWN list holds 1 entry" in said and "the latch record is on disk" in said
    assert r.transcript()[-1]["verdict"] == "FAIL"
    assert r.run() == 2                                              # the next start is refused until a human clears it


@pytest.mark.parametrize("exc", [RigError("the link dropped"), KeyError("session"), KeyboardInterrupt(), ValueError("bug")],
                         ids=["RigError", "KeyError", "KeyboardInterrupt", "ValueError"])
@pytest.mark.parametrize("tool", ["hello", "state", "frame", "reset", "mem_pub"])
def test_an_exit_after_the_packet_is_unknown_with_ledger_latch_and_no_further_request(rig_env: Rehearsal, monkeypatch, tool, exc):
    r = rig_env
    sent: list[int] = []
    row = {"hello": "PM1", "state": "PM1", "frame": "PM4", "reset": "PM7", "mem_pub": "PM6"}[tool]
    r.run("--rows", "PM3a,PM0" if row == "PM1" else "PM3a,PM0,PM1,PM2")
    monkeypatch.setattr(r.rig, tool, raiser(exc, log=sent, console=r.console))
    assert r.run("--rows", row) == 1
    assert UnknownLedger(r.state_dir).state().count == 1
    assert (r.state_dir / PENDING_LATCH_FILE).exists()
    assert len(sent) == 1 and len(r.console.requests) == sent[0]       # one attempt, then not one more request
    lines = [ln for ln in r.calls(tool) if ln["class"] == "UNKNOWN"]
    assert len(lines) == 1 and (type(exc).__name__ in lines[0]["text"] or "link dropped" in lines[0]["text"])
    assert r.status(row) == FAIL and "UNKNOWN" in r.row(row)["note"]
    assert r.run() == 2                                                # the ledger holds: no new sitting


def test_a_put_that_raises_after_its_packet_is_unknown(rig_env: Rehearsal, monkeypatch):
    r = rig_env
    r.run("--rows", "PM3a")
    monkeypatch.setattr(r.rig, "put", raiser(KeyError("boom")))
    assert r.run("--rows", "PM0") == 1
    assert UnknownLedger(r.state_dir).state().count == 1 and (r.state_dir / PENDING_LATCH_FILE).exists()


def test_the_hush_that_raises_after_its_packet_is_unknown_and_nothing_follows(rig_env: Rehearsal, monkeypatch):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1,PM2")
    monkeypatch.setattr(r.rig, "hush", raiser(RigError("cut"), mark=True))
    before = len(r.console.requests)
    assert r.run("--rows", "PM8") == 1
    assert UnknownLedger(r.state_dir).state().count == 1 and (r.state_dir / PENDING_LATCH_FILE).exists()
    assert not [n for n, _ in r.console.requests[before:] if n in ("state", "hush")][2:]


def test_a_rig_error_before_the_first_byte_is_a_failed_row_with_a_line_and_no_ledger(rig_env: Rehearsal, monkeypatch):
    r = rig_env
    r.run("--rows", "PM3a,PM0")
    monkeypatch.setattr(r.rig, "state", raiser(RigError("the console link is down"), mark=False))
    assert r.run("--rows", "PM1") == 1
    assert r.status("PM1") == FAIL and "link is down" in r.row("PM1")["note"]
    line = [ln for ln in r.calls("state") if ln["class"] == "FAILED"]
    assert len(line) == 1 and line[0]["reason"] == "RIG_ERROR"
    assert UnknownLedger(r.state_dir).state().count == 0 and not (r.state_dir / PENDING_LATCH_FILE).exists()


def test_a_non_rigerror_before_the_mark_is_still_unknown(rig_env: Rehearsal, monkeypatch):
    """Only the typed RigError means "nothing was sent"; a KeyError in an adapter could have come after anything."""
    r = rig_env
    r.run("--rows", "PM3a,PM0")
    monkeypatch.setattr(r.rig, "state", raiser(KeyError("x"), mark=False))
    assert r.run("--rows", "PM1") == 1
    assert UnknownLedger(r.state_dir).state().count == 1


def test_a_call_that_returns_with_its_mark_still_set_is_unknown(rig_env: Rehearsal, monkeypatch):
    r = rig_env
    r.run("--rows", "PM3a,PM0")

    def forgets_to_clear(*, effect: Any) -> Outcome:
        effect.mark("verdict wait")
        return Outcome(FAILED, "PROBE_NO_ANSWER", "no answer")

    monkeypatch.setattr(r.rig, "state", forgets_to_clear)
    assert r.run("--rows", "PM1") == 1
    assert UnknownLedger(r.state_dir).state().count == 1
    assert [ln for ln in r.calls("state") if ln["reason"] == "MARK_NOT_CLEARED"]


def test_ctrl_c_during_a_sending_call_waits_for_the_call_and_stops_between_calls(rig_env: Rehearsal, monkeypatch):
    handler_before = signal.getsignal(signal.SIGINT)                 # SIG_IGN under a background shell (`sh -c '... & wait'`)
    assert handler_before in (signal.SIG_DFL, signal.SIG_IGN, signal.default_int_handler)  # a custom handler leaked by an earlier test
    r = rig_env
    r.run("--rows", "PM3a,PM0")
    orig = r.rig.state
    calls = {"n": 0}

    def state_with_sigint(*, effect: Any) -> Outcome:
        calls["n"] += 1
        if calls["n"] == 3:
            signal.raise_signal(signal.SIGINT)                       # Ctrl-C in the middle of the call
        return orig(effect=effect)

    monkeypatch.setattr(r.rig, "state", state_with_sigint)
    assert r.run("--rows", "PM1") == 1
    assert calls["n"] == 3                                           # the call that was running ended; none followed
    assert [ln for ln in r.calls("state")][-1]["class"] == "OK"      # its verdict was recorded
    assert UnknownLedger(r.state_dir).state().count == 0 and not (r.state_dir / PENDING_LATCH_FILE).exists()
    assert "Ctrl-C during state" in r.row("PM1")["note"]
    assert signal.getsignal(signal.SIGINT) is handler_before          # the handler is back to what it was


def test_a_call_with_no_time_left_sends_nothing_and_is_a_failed_row_not_unknown(rig_env: Rehearsal):
    """The Effect's time_left_s comes from the rig's deadline: H2's pre-marker budget check has something to check against."""
    r = rig_env
    r.run("--rows", "PM3a,PM0")
    r.rig.deadline = 10.0
    before = len(r.console.requests)
    assert r.run("--rows", "PM1") == 1
    assert r.status("PM1") == FAIL and "DEADLINE" in r.row("PM1")["note"]
    assert len(r.console.requests) == before and UnknownLedger(r.state_dir).state().count == 0


def test_transcript_failure_latches_and_stops(rig_env: Rehearsal, monkeypatch):
    r = rig_env
    from threeds_mcp.run import RecordError, RunStore

    real = RunStore.record

    def broken(self, entry):
        if entry.get("tool") == "phase3_rows:state":
            raise RecordError("disk full")
        return real(self, entry)

    monkeypatch.setattr(RunStore, "record", broken)
    assert r.run("--rows", "PM3a,PM0,PM1") == 1
    assert (r.state_dir / PENDING_LATCH_FILE).exists()
    assert r.status("PM1") == FAIL


def test_the_unknown_report_says_what_is_really_on_disk(rig_env: Rehearsal, monkeypatch):
    """m6: a latch or ledger that could not be written is not announced as written."""
    r = rig_env
    r.rig.unknown_at_state = 5
    monkeypatch.setattr(rows.Sitting, "latch", lambda self, reason: None)          # the latch write fails silently
    r.run()
    said = "\n".join(r.op.said)
    assert "the UNKNOWN list holds 1 entry" in said and "WARNING: no latch record is on disk" in said


# ============================================================================ B2: one hush record, H2's
def test_pm8_writes_h2s_hush_json_and_h2s_check_sees_it_and_it_is_not_damaged(rig_env: Rehearsal):
    r = rig_env
    r.rig.hush_result = Outcome(FAILED, "PROBE_NO_ANSWER", "no hush is known")       # the window stays pessimistic on disk
    r.run()
    assert r.status("PM8") == FAIL and "stays until it ends" in r.row("PM8")["note"]
    windows = HushWindows(r.state_dir, r.clock.wall, r.clock.mono)
    entry = windows.active("testapp")
    assert entry is not None and entry.app == "testapp" and not windows.damaged
    assert json.loads((r.state_dir / "hush.json").read_text())["testapp"]["pid"] == entry.pid
    # H2's own service check and its begin() work on the same directory
    from tests.appprobe_support import PCal, ProbeManifest, Sym
    from threeds_mcp.appprobe.service import ProbeService
    from threeds_mcp.server.results import Reason, Refused
    from tests.fakes.manifests import FakeManifests
    from tests.fakes.run import FakeRun

    manifest = ProbeManifest(name="testapp", title_id="000400000F3DE700", process_name="0MCPTEST", symbols=(Sym("mcpprobe_mailbox", 300000),))
    service = ProbeService(files=None, gdb=None, manifests=FakeManifests(manifest), calibration=PCal(), run=FakeRun(), hush=windows)
    with pytest.raises(Refused) as caught:
        service.check_hush(manifest)
    assert caught.value.reason is Reason.PROBE_HUSHED
    windows.begin("testapp", entry.pid, entry.nonce, r.clock.wall() + 5000)          # not refused: the file is not damaged
    # and the script, started again, sends no probe request into the maybe-hush
    before = len(r.console.requests)
    r.run("--redo", "PM8", "--rows", "PM8")
    assert r.status("PM8") == NOT_RUN and "PROBE_HUSHED" in r.row("PM8")["note"]
    assert len(r.console.requests) == before and r.rig.hush_calls == 1


def test_pm8_hush_is_recorded_before_the_request_and_nothing_is_sent_during_it(rig_env: Rehearsal):
    r = rig_env
    assert r.run() == 0
    assert r.rig.hush_calls == 1
    app = r.console.app
    assert app is not None and app.hushes
    start, end, _ = app.hushes[0]
    assert [name for name, t in r.console.requests if start * 1000 < t < end * 1000] == []
    n = r.row("PM8")["numbers"]
    assert n["hush_polls_equal"] and n["hush_fs_calls_equal"] and n["covers_window_start"] and n["covers_window_end"]
    assert n["req_rejected_delta"] == 1 and n["req_expired_delta"] == 1 and n["nonce_changed"] and n["clock_epoch_same"]
    windows = HushWindows(r.state_dir, r.clock.wall, r.clock.mono)
    assert not windows.damaged and windows.active("testapp") is None                  # narrowed, over, and readable


def test_a_damaged_hush_file_blocks_every_probe_call_and_is_never_rewritten(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a")
    r.state_dir.mkdir(parents=True, exist_ok=True)
    (r.state_dir / "hush.json").write_text("{not json")
    assert r.run("--rows", "PM0,PM1") == 1
    assert r.status("PM1") == NOT_RUN and "PROBE_HUSHED" in r.row("PM1")["note"] and "unreadable" in r.row("PM1")["note"]
    assert r.console.requests == []
    assert (r.state_dir / "hush.json").read_text() == "{not json"


def test_pm8_is_not_run_when_the_hush_is_refused_because_hush_json_cannot_be_written(rig_env: Rehearsal):
    r = rig_env
    r.rig.hush_write_fails = True
    r.run()
    assert r.status("PM8") == NOT_RUN or r.status("PM8") == FAIL
    assert "STATE_DIR_UNUSABLE" in r.row("PM8")["note"]
    assert r.console.app is not None and not r.console.app.hushes                       # fail closed: no packet


def test_pm8_hush_that_ends_before_the_timed_window_fails(rig_env: Rehearsal):
    r = rig_env
    r.rig.hush_until_shrink_s = 30.0
    r.run()
    assert r.status("PM8") == FAIL and "ended before the timed window ended" in r.row("PM8")["note"]


def test_pm8_a_clock_epoch_bump_inside_the_hush_voids_the_coverage(rig_env: Rehearsal):
    r = rig_env
    r.rig.epoch_bump_in_hush = True
    r.run()
    assert r.status("PM8") == FAIL and "clock_epoch changed" in r.row("PM8")["note"]


def test_pm8_a_crossed_fit_is_not_judged(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1,PM2")
    r.rig.crossed = True
    r.run("--rows", "PM8")
    assert r.status("PM8") == FAIL and "crossed" in r.row("PM8")["note"]


# ============================================================================ PM8 hostile requests
def test_pm8_fails_when_the_old_nonce_or_an_expired_request_is_answered(rig_env: Rehearsal):
    r = rig_env
    r.rig.stale_answered = True
    r.rig.expired_answered = True
    r.run()
    note = r.row("PM8")["note"]
    assert r.status("PM8") == FAIL and "old nonce" in note and "expired" in note


@pytest.mark.parametrize("count", [0, 2])
def test_pm8_the_counters_must_rise_by_exactly_one(rig_env: Rehearsal, count):
    """RECHECK Rm4: no count is a miss, a double count is a probe finding; both are a FAIL (it used to pass at >= 1)."""
    r = rig_env
    r.rig.count_per_request = count
    r.run()
    note = r.row("PM8")["note"]
    assert r.status("PM8") == FAIL and f"req_rejected rose by {count}" in note and f"req_expired rose by {count}" in note
    assert r.row("PM8")["numbers"]["req_rejected_delta"] == count and r.row("PM8")["numbers"]["req_expired_delta"] == count


@pytest.mark.parametrize("answer", [Outcome(REFUSED, "PROBE_NAME_TAKEN", "x"), Outcome(FAILED, "DEADLINE", "nothing live")])
def test_pm8_a_refused_or_pre_marker_answer_proves_nothing(rig_env: Rehearsal, answer):
    r = rig_env
    r.rig.raw_outcome = answer
    r.run()
    note = r.row("PM8")["note"]
    assert r.status("PM8") == FAIL and "old-nonce request was not proven ignored" in note and "expired request was not proven ignored" in note


def test_pm8_stops_before_the_restart_when_arm_txt_is_still_there(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1,PM2")
    r.console.files[rows.ARM_FILE] = b"arm\n"
    r.run("--rows", "PM8")
    assert r.status("PM8") == NOT_RUN and "arm.txt is still on the card" in r.row("PM8")["note"]


def test_pm8_asks_guy_whether_the_counters_run_instead_of_guessing(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1,PM2")
    r.op.counters_ok = False
    r.run("--rows", "PM8")
    assert r.status("PM8") == NOT_RUN and "not up after the restart" in r.row("PM8")["note"]
    assert not [n for n, _ in r.console.requests[-1:] if n == "raw"]


# ============================================================================ PM0 against lane T's contract
def test_pm0_pass_sends_no_probe_request_and_restarts_the_app(rig_env: Rehearsal):
    r = rig_env
    assert r.run("--rows", "PM0") == 0
    assert r.console.requests == []                                  # no hello, no polling: the CSV is read with the app closed
    assert r.console.app is not None and r.console.app.build == "probe"
    assert r.status("PM0") == PASS and r.row("PM0")["numbers"]["cells"] == 30
    assert r.console.violations == []
    said = "\n".join(r.op.said)
    assert "FSMATRIX pass: the probe may start" in said and "FSMATRIX STOP" in said and "takes seconds" in said
    assert any("fresh copy of the SD card" in p for p in r.op.prompts)
    assert not [ln for ln in r.calls("stat") if PROBE_DIR in str(ln["args"])]       # m2: the probe folder is not polled


def test_pm0_directory_level_refusal_ends_the_probe_rows(rig_env: Rehearsal):
    r = rig_env
    r.console.matrix_csv = golden("fsmatrix-stop-dir.csv")
    assert r.run() == 1
    assert r.status("PM0") == FAIL and "directory-level refusal: d_create_while_list/session2" in r.row("PM0")["note"]
    assert r.status("PM1") == NOT_RUN and "needs PM0 PASS" in r.row("PM1")["note"]
    assert r.status("PM2") == NOT_RUN and r.status("PM8") == NOT_RUN
    assert all(name != "state" for name, _ in r.console.requests)
    assert r.status("PM3a") == PASS


@pytest.mark.parametrize("name", ["fsmatrix-stop.csv", "fsmatrix-stop-close.csv", "fsmatrix-stop-mode.csv", "fsmatrix-stop-size.csv"])
def test_pm0_every_stop_golden_file_is_a_fail_and_leaves_stop_txt_behind(rig_env: Rehearsal, name):
    r = rig_env
    r.console.matrix_csv = golden(name)
    r.console.matrix_stops = True
    assert r.run() == 1
    assert r.status("PM0") == FAIL and "stop rule" in r.row("PM0")["note"] and "stop.txt is on the card" in r.row("PM0")["note"]
    assert r.console.requests == [] and r.console.app is None        # not one probe request; Guy closed the app
    assert r.console.violations == []


def test_pm0_never_arms_while_stop_txt_exists(rig_env: Rehearsal):
    r = rig_env
    r.console.files[rows.STOP_FILE] = b"stop\n"
    assert r.run("--rows", "PM0") == 1
    assert r.status("PM0") == NOT_RUN and "stop.txt exists" in r.row("PM0")["note"] and "delete stop.txt by hand" in r.row("PM0")["note"]
    assert rows.ARM_FILE not in r.console.files and not r.calls("put")


def test_pm0_does_not_run_without_the_sd_copy_and_arms_nothing(rig_env: Rehearsal):
    r = rig_env
    r.op.sd_copy = False
    assert r.run("--rows", "PM0") == 1
    assert r.status("PM0") == NOT_RUN and "no fresh copy of the SD card" in r.row("PM0")["note"]
    assert rows.ARM_FILE not in r.console.files


def test_pm0_asks_for_a_new_sd_copy_in_a_new_sitting_and_after_redo(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM0")
    asked = lambda: sum(1 for p in r.op.prompts if "copy of the SD card" in p)         # noqa: E731
    assert asked() == 1
    r.run("--rows", "PM0", "--redo", "PM0")
    assert asked() == 2                                                                # --redo asks again
    r.clock.advance(86400 * 1.5)
    r.run("--rows", "PM0", "--redo", "PM0")
    assert asked() == 3


def test_pm0_needs_a_passing_phase0_matrix_result(rig_env: Rehearsal):
    r = rig_env
    r.op.phase0_ok = False
    assert r.run("--rows", "PM0") == 1
    assert r.status("PM0") == NOT_RUN and "no passing Phase 0 matrix result" in r.row("PM0")["note"]
    assert rows.ARM_FILE not in r.console.files


def test_pm0_arms_only_while_the_app_is_not_running(rig_env: Rehearsal):
    r = rig_env
    r.console.start_app("release")                                   # Guy forgot to close it
    assert r.run("--rows", "PM0") == 1
    assert r.status("PM0") == NOT_RUN and "arm.txt is written only while it is not" in r.row("PM0")["note"]
    assert rows.ARM_FILE not in r.console.files


def test_pm0_needs_the_fsmatrix_folder(rig_env: Rehearsal):
    r = rig_env
    r.console.dirs.discard(rows.FSMATRIX_DIR)
    assert r.run("--rows", "PM0") == 1
    assert "make the empty folder" in r.row("PM0")["note"]


def test_pm0_never_reads_a_stale_csv_from_an_earlier_run(rig_env: Rehearsal):
    """M2: a matrix that did not run this time (the wrong build, the arm flag not consumed) is a FAIL, never last time's PASS."""
    r = rig_env
    r.console.files[rows.MATRIX_CSV] = good_matrix().encode()        # Phase 0's result is on the card
    r.console.ignores_arm = True                                     # a build that never looks at arm.txt
    assert r.run("--rows", "PM0") == 1
    assert r.status("PM0") == FAIL and "arm.txt is still on the card" in r.row("PM0")["note"]
    # the flag was consumed but the app wrote nothing new (the old file is still the same bytes)
    r2 = rig_env
    r2.console.ignores_arm = False
    r2.console.files.pop(rows.ARM_FILE, None)
    orig = r2.console.start_app

    def start_without_writing(build: str) -> None:
        orig(build)
        r2.console.files[rows.MATRIX_CSV] = good_matrix().encode()   # exactly what was there before
    r2.console.start_app = start_without_writing                     # type: ignore[method-assign]
    r2.run("--rows", "PM0", "--redo", "PM0")
    assert r2.status("PM0") == FAIL and "same file as before the arm" in r2.row("PM0")["note"]


def test_pm0_reads_the_new_file_not_the_prev_file(rig_env: Rehearsal):
    r = rig_env
    r.console.files[rows.MATRIX_CSV] = golden("fsmatrix-stop-dir.csv").encode()      # an old failing run
    r.console.files[rows.MATRIX_CSV + ".prev"] = b"garbage"
    assert r.run("--rows", "PM0") == 0
    assert r.status("PM0") == PASS


def test_pm0_a_hang_is_a_fail_and_names_the_power_off_step(rig_env: Rehearsal):
    r = rig_env
    r.op.hangs = True
    assert r.run("--rows", "PM0") == 1
    assert r.status("PM0") == FAIL and "hung" in r.row("PM0")["note"] and "fsck_msdos -n" in r.row("PM0")["note"]
    assert any("hold POWER" in s for s in r.op.said)
    r.run("--rows", "PM1")
    assert r.status("PM1") == NOT_RUN


def test_pm0_a_csv_that_stops_in_the_middle_names_the_cell(rig_env: Rehearsal):
    r = rig_env
    lines = golden("fsmatrix-clean.csv").splitlines()
    cut = next(i for i, ln in enumerate(lines) if ln.startswith("d_open_other_in_rename,two_archives,-1,begin"))
    r.console.matrix_csv = "\n".join(lines[:cut + 1]) + "\n"
    assert r.run("--rows", "PM0") == 1
    assert r.status("PM0") == FAIL and "hung or lost power at d_open_other_in_rename/two_archives" in r.row("PM0")["note"]


def test_pm0_fails_when_the_app_that_ran_is_not_the_probe_build(rig_env: Rehearsal):
    r = rig_env
    orig = r.console.start_app

    def release_boot(build: str) -> None:
        orig(build)
        r.console.files[rows.BOOT_TXT] = r.console.files[rows.BOOT_TXT].replace(b"TESTBUILD+probe", b"TESTBUILD+fsmatrix")
    r.console.start_app = release_boot                               # type: ignore[method-assign]
    r.run("--rows", "PM0")
    assert r.status("PM0") == FAIL and "not the MCPPROBE=1 build" in r.row("PM0")["note"]


def test_pm0_a_refused_rwhile_cell_is_a_finding_not_a_stop(rig_env: Rehearsal):
    r = rig_env
    r.console.matrix_csv = golden("fsmatrix-clean.csv")
    assert r.run("--rows", "PM0") == 0
    note = r.row("PM0")["note"]
    assert "FINDING" in note and "HO-2" in note and "session2=refused" in note and "own process id" in note
    assert r.row("PM0")["numbers"]["live_read_ok"] is False


# ============================================================================ PM1 / PM2 stop rules
def test_the_first_open_error_in_pm1_stops_the_sitting(rig_env: Rehearsal):
    r = rig_env
    r.rig.open_error_at_state = 3
    assert r.run() == 1
    assert r.status("PM1") == FAIL and "m14" in r.row("PM1")["note"]
    assert len([n for n, _ in r.console.requests if n == "state"]) == 3          # nothing after the error
    assert "PM2" not in r.state()["rows"]                                         # the whole sitting stopped


def test_the_first_open_error_in_pm2_stops_the_sitting(rig_env: Rehearsal):
    r = rig_env
    r.rig.open_error_at_state = 50
    assert r.run() == 1
    assert r.status("PM2") == FAIL and "m14" in r.row("PM2")["note"] and r.console.state_calls == 50


def test_an_open_error_in_a_later_row_stops_the_sitting_too(rig_env: Rehearsal):
    """m15: one leaked handle after PM2 is a finding as well."""
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1,PM2")
    r.rig.open_error_at_state = r.console.state_calls + 1
    assert r.run("--rows", "PM6") == 1
    assert r.status("PM6") == FAIL and "m14" in r.row("PM6")["note"]
    assert not [n for n, _ in r.console.requests if n == "mem"]


def test_pm2_stops_at_the_first_bad_answer(rig_env: Rehearsal):
    r = rig_env
    r.rig.fail_at_state = 20
    assert r.run() == 1
    assert r.status("PM2") == FAIL and "Stopped at the first failure" in r.row("PM2")["note"] and r.console.state_calls == 20


def test_pm1_fails_when_old_answers_are_not_cleaned_up(rig_env: Rehearsal):
    r = rig_env
    r.rig.skip_cleanup = True
    assert r.run() == 1
    assert r.status("PM1") == FAIL and "older than the clean-up rule allows" in r.row("PM1")["note"]
    assert r.row("PM1")["numbers"]["older_answers_checked"] > 0


def test_pm1_cleanup_check_is_not_empty_for_a_small_seq(rig_env: Rehearsal):
    """The old range was empty for seq <= 3; the range is now 1 .. seq-2."""
    r = rig_env
    r.rig.skip_cleanup = True
    r.run("--rows", "PM3a,PM0,PM1")
    n = r.row("PM1")["numbers"]
    assert n["last_seq"] == 7 and n["older_answers_checked"] == 5 and n["older_answers_left"] == 5


# ============================================================================ resume (M4)
def _interrupt_open_error_count(r: Rehearsal, at: int):
    """A Ctrl-C between sending calls: raised from a local read, so nothing is on the wire."""
    orig, n = r.rig.open_error_count, {"calls": 0}

    def count() -> int:
        n["calls"] += 1
        if n["calls"] == at:
            raise KeyboardInterrupt
        return orig()
    r.rig.open_error_count = count                                    # type: ignore[method-assign]
    return orig


def test_resume_after_a_ctrl_c_between_calls_continues_pm2(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1")
    orig = _interrupt_open_error_count(r, 80)
    assert r.run("--rows", "PM2") == 1
    assert r.status("PM2") == NOT_RUN and "interrupted at" in r.row("PM2")["note"]
    assert UnknownLedger(r.state_dir).state().count == 0               # nothing was on the wire: no ledger entry
    done = r.state()["rowstate"]["PM2"]["done"]
    assert 0 < done < 200
    r.rig.open_error_count = orig                                      # type: ignore[method-assign]
    calls_before = r.console.state_calls
    assert r.run("--rows", "PM2") == 0
    assert r.console.state_calls - calls_before == 200 - done          # resumed, not restarted from zero
    assert r.row("PM2")["numbers"]["requests"] == 200 and r.status("PM2") == PASS


def test_a_resumed_process_takes_its_own_open_error_base(rig_env: Rehearsal):
    """M4: the counter is per process; a second process whose counter starts higher is not a spurious open error."""
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1")
    orig = _interrupt_open_error_count(r, 80)
    r.run("--rows", "PM2")
    r.rig.open_error_count = orig                                      # type: ignore[method-assign]
    r.rig.open_error_base = 7                                          # the new process counts from 7
    assert r.run("--rows", "PM2") == 0 and r.status("PM2") == PASS
    # and an error AFTER the resume is still seen
    r2 = rig_env
    r2.rig.open_error_at_state = r2.console.state_calls + 5
    r2.run("--rows", "PM2", "--redo", "PM2")
    assert r2.status("PM2") == FAIL and "m14" in r2.row("PM2")["note"]


def test_a_resume_in_another_boot_restarts_pm2_from_zero(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1")
    _interrupt_open_error_count(r, 80)
    r.run("--rows", "PM2")
    r.rig.open_error_count = lambda: 0                                 # type: ignore[method-assign]
    first = r.state()["rowstate"]["PM2"]
    assert 0 < first["done"] < 200
    r.console.close_app()
    r.console.start_app("probe")                                       # the app restarted between the runs: another nonce
    r.clock.advance(5)
    calls_before = r.console.state_calls
    assert r.run("--rows", "PM2") == 0
    assert r.console.state_calls - calls_before == 200                 # all 200 again, on the new boot
    assert r.row("PM2")["numbers"]["restarted_from_zero"] is True and r.row("PM2")["numbers"]["requests"] == 200
    assert r.state()["rowstate"]["PM2"]["ident"][1] == r.console.app.nonce


def test_user_stop_leaves_the_row_not_run_and_the_sitting_resumable(rig_env: Rehearsal):
    r = rig_env
    r.op.stop_at = "Install the MCPPROBE=1"
    assert r.run() == 1
    assert r.status("PM3a") == PASS and r.status("PM0") == NOT_RUN
    assert "stopped by Guy" in r.row("PM0")["note"]
    assert r.run() == 0


def test_a_fail_row_is_not_run_again_without_redo(rig_env: Rehearsal):
    r = rig_env
    r.rig.params_value = Params(probe_frame_max_s=10)
    r.rig.frame_seconds = 30.0
    r.run()
    assert r.status("PM5") == FAIL
    r.rig.frame_seconds = 5.0
    r.run()
    assert r.status("PM5") == FAIL
    r.rig.params_value = Params(probe_frame_max_s=60)
    r.run("--redo", "PM5", "--rows", "PM5")
    assert r.status("PM5") == PASS


# ============================================================================ PM3b, PM4 to PM7
def test_pm3b_fails_on_a_histogram_difference(rig_env: Rehearsal):
    r = rig_env
    r.console.disturb_d = 4
    r.run()
    assert r.status("PM3b") == FAIL and "points from PM3a" in r.row("PM3b")["note"]


def test_pm3b_fails_when_polling_costs_one_percent(rig_env: Rehearsal):
    r = rig_env
    r.rig.poll_cost_ms = 3                                           # 4 polls/s x 3 ms = 1.2 %
    r.run()
    assert r.status("PM3b") == FAIL and "poll cost" in r.row("PM3b")["note"]
    assert r.row("PM3b")["numbers"]["poll_fraction_pct"] == pytest.approx(1.2, abs=0.05)


def test_a_histogram_of_frames_without_buckets_is_not_a_pass(rig_env: Rehearsal):
    r = rig_env
    orig = r.console.sync_csv

    def zero_buckets() -> None:
        orig()
        r.console.files[rows.FRAMES_CSV] = r.console.files[rows.FRAMES_CSV].replace(b",60,59,1,0,", b",60,0,0,0,").replace(b",60,60,0,0,", b",60,0,0,0,")
    r.console.sync_csv = zero_buckets                                # type: ignore[method-assign]
    r.run("--rows", "PM3a")
    assert r.status("PM3a") == FAIL and "buckets add up" in r.row("PM3a")["note"]


def test_pm4_takes_the_shots_by_hand_compares_on_the_static_mask_and_expects_no_eye(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1,PM2,PM4")
    n = r.row("PM4")["numbers"]
    assert r.status("PM4") == PASS and n["bottom_mismatch"] == 0 and n["top_mismatch"] == 0 and n["right_eye"] == "FAILED PROBE_NO_EYE"
    by_hand = [p for p in r.op.said if "Rosalina screenshot BY HAND" in p]
    assert len(by_hand) == 4                                         # A and B of each screen, all taken by Guy
    assert r.console.shot_count == 4


def test_pm4_not_run_when_no_new_shot_appears(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1,PM2")
    r.console.take_shot = lambda: None                               # type: ignore[method-assign]
    r.run("--rows", "PM4")
    assert r.status("PM4") == NOT_RUN and "no new Rosalina screenshot" in r.row("PM4")["note"]


def test_pm4_fails_on_a_wrong_pixel_and_on_a_right_eye_in_2d(rig_env: Rehearsal):
    r = rig_env
    r.rig.corrupt_pixel = True
    r.run("--rows", "PM3a,PM0,PM1,PM2,PM4")
    assert r.status("PM4") == FAIL and "pixels differ on the static mask" in r.row("PM4")["note"]
    r.rig.corrupt_pixel = False
    r.rig.right_eye_ok = True
    r.run("--rows", "PM4", "--redo", "PM4")
    assert r.status("PM4") == FAIL and "not FAILED PROBE_NO_EYE" in r.row("PM4")["note"]


def test_a_refused_frame_leaves_the_frame_rows_not_run(rig_env: Rehearsal):
    r = rig_env
    r.rig.frame_refused = True
    r.run()
    for rid in ("PM4", "PM5", "PM7"):
        assert r.status(rid) == NOT_RUN and "PROBE_FRAME_TOO_SLOW" in r.row(rid)["note"]
    assert r.status("PM8") == PASS


def test_pm5_fails_over_the_frame_bound(rig_env: Rehearsal):
    r = rig_env
    r.rig.frame_seconds = 70.0
    r.run("--rows", "PM3a,PM0,PM1,PM2,PM5")
    assert r.status("PM5") == FAIL and "probe_frame_max_s" in r.row("PM5")["note"]


def test_pm5_needs_the_size_of_the_raw_answer(rig_env: Rehearsal):
    """m10: no fallback to the RGB888 size, which would overstate the throughput."""
    r = rig_env
    r.rig.no_answer_bytes = True
    r.run("--rows", "PM3a,PM0,PM1,PM2,PM5")
    assert r.status("PM5") == NOT_RUN and "answer_bytes" in r.row("PM5")["note"]


def test_pm6_needs_gdb_attach(rig_env: Rehearsal):
    r = rig_env
    r.rig.flags["gdb_attach"] = False
    r.run("--rows", "PM3a,PM0,PM1,PM2,PM6")
    assert r.status("PM6") == NOT_RUN and "gdb_attach" in r.row("PM6")["note"]


def test_pm6_gets_both_modes_from_two_invocations_with_the_flag_toggled(rig_env: Rehearsal):
    """RECHECK RM1: halted reads only with the flag off, continued reads only with it on; a phase that passed is kept."""
    r = rig_env
    r.rig.flags["gdb_read_running"] = True
    r.run("--rows", "PM3a,PM0,PM1,PM2,PM6")                           # flag on first: no halted phase on record
    n = r.row("PM6")["numbers"]
    assert r.status("PM6") == NOT_RUN and "no halted phase is on record" in r.row("PM6")["note"]
    assert n["continued_reads"] == 100 and n["torn_after_retry"] > 0
    r.rig.flags["gdb_read_running"] = False
    r.run("--rows", "PM6")                                            # the halted phase now runs; the continued one is on record
    assert r.status("PM6") == PASS and "earlier invocation" in r.row("PM6")["note"]
    assert r.row("PM6")["numbers"]["halted_reads"] == 5 and "skipped" in r.row("PM6")["numbers"]["continued_reads"]
    r.rig.flags["gdb_read_running"] = True
    r.run("--rows", "PM6", "--redo", "PM6")                           # --redo wipes the row, not the phases on record
    assert r.status("PM6") == PASS and r.row("PM6")["numbers"]["continued_reads"] == 100
    assert "halted pub agreed with state in an earlier invocation" in r.row("PM6")["note"]


def test_pm6_halted_only_is_the_plans_fallback_when_the_flag_stays_off(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1,PM2,PM6")
    assert r.status("PM6") == PASS and "skipped" in r.row("PM6")["numbers"]["continued_reads"]
    assert "halted only" in r.row("PM6")["note"]


def test_pm6_does_not_count_a_continued_read_as_halted(rig_env: Rehearsal):
    """RECHECK RM1: the rig says the client left the process running (flag on); the row asked for halted reads all the same."""
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1,PM2")
    r.rig.flags["gdb_read_running"] = False
    real = r.rig.mem_pub

    def lying_client(*, halted: bool, effect: Any) -> Outcome:
        out = real(halted=halted, effect=effect)
        return Outcome(out.kind, out.reason, out.text, {**out.data, "halted": False}) if out.ok else out
    r.rig.mem_pub = lying_client                                       # type: ignore[method-assign]
    r.run("--rows", "PM6")
    assert r.status("PM6") == NOT_RUN and "not counted as a halted one" in r.row("PM6")["note"]
    assert "halted" not in r.state()["ctx"].get("pm6_phases", {})


def test_pm6_does_not_count_a_halted_read_as_continued(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1,PM2")
    r.rig.flags["gdb_read_running"] = True
    real = r.rig.mem_pub

    def halting_client(*, halted: bool, effect: Any) -> Outcome:
        out = real(halted=halted, effect=effect)
        return Outcome(out.kind, out.reason, out.text, {**out.data, "halted": True})
    r.rig.mem_pub = halting_client                                     # type: ignore[method-assign]
    r.run("--rows", "PM6")
    note = r.row("PM6")["note"]
    assert r.status("PM6") == NOT_RUN and ("not a continued one" in note or "client mode is unknown" in note)
    assert "continued" not in r.state()["ctx"].get("pm6_phases", {})


def test_pm6_needs_every_stable_field_in_both_headers(rig_env: Rehearsal):
    r = rig_env
    r.rig.drop_header_keys = {"build_id"}
    r.run("--rows", "PM3a,PM0,PM1,PM2,PM6")
    assert r.status("PM6") == NOT_RUN and "build_id" in r.row("PM6")["note"]


def test_pm2_with_a_missing_counter_is_not_run_not_pass(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1")
    r.rig.drop_header_keys = {"req_superseded"}
    r.run("--rows", "PM2")
    assert r.status("PM2") == NOT_RUN and "req_superseded" in r.row("PM2")["note"]


def test_pm7_with_a_missing_maximum_is_not_run_not_pass(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1,PM2")
    r.rig.drop_header_keys = {"op_us_max"}
    r.run("--rows", "PM7")
    assert r.status("PM7") == NOT_RUN and "op_us_max" in r.row("PM7")["note"]


def test_pm7_fails_when_the_chunk_maximum_reaches_the_bound(rig_env: Rehearsal):
    r = rig_env
    r.rig.chunk_us_max = 1_200_000
    r.run()
    assert r.status("PM7") == FAIL and "chunk_us_max" in r.row("PM7")["note"]


def test_pm7_fails_when_frames_disturb_the_app(rig_env: Rehearsal):
    r = rig_env
    r.console.disturb_frames = 5
    r.run()
    assert r.status("PM7") == FAIL and "points from PM3b" in r.row("PM7")["note"]


def test_pm7_alternates_top_then_bottom(rig_env: Rehearsal):
    r = rig_env
    seen: list[int] = []
    orig = r.rig.frame
    r.run("--rows", "PM3a,PM0,PM1,PM2")

    def spy(screen: int, eye: int, *, effect: Any) -> Outcome:
        seen.append(screen)
        return orig(screen, eye, effect=effect)
    r.rig.frame = spy                                                # type: ignore[method-assign]
    r.run("--rows", "PM7")
    assert seen[:4] == [0, 1, 0, 1] and len(seen) == 20


# ============================================================================ PM9 (M5)
def test_pm9_fails_on_drift_over_the_bound(rig_env: Rehearsal):
    r = rig_env
    r.rig.drift_ppm = 600.0
    r.run()
    assert r.status("PM9") == FAIL and "ppm" in r.row("PM9")["note"]


def test_pm9_reports_the_measured_tick_rate_and_the_live_fit_width(rig_env: Rehearsal):
    r = rig_env
    r.rig.drift_ppm = 40.0
    assert r.run() == 0
    n = r.row("PM9")["numbers"]
    assert n["drift_ppm"] == pytest.approx(40, abs=15) and n["rate_hz"] == pytest.approx(268_111_856, rel=1e-4)
    assert 0 < n["fit_width_max_ms"] < n["width_bound_ms"]


def test_pm9_fails_when_the_fit_bounds_cross(rig_env: Rehearsal):
    r = rig_env
    r.rig.crossed = True
    r.run()
    assert r.status("PM9") == FAIL and "crossed" in r.row("PM9")["note"]


def test_pm9_fails_on_the_live_fit_width_not_the_bin_width(rig_env: Rehearsal):
    r = rig_env
    r.rig.latency_s = 3.2                                           # the live fit is 3.2 s wide: over probe_answer_ms / 2 = 1.5 s
    r.rig.params_value = Params(probe_clock_ppm=20000)              # wide enough bounds that the resolution is not the finding
    r.run()
    assert r.status("PM9") == FAIL and "uncertainty reached" in r.row("PM9")["note"]
    assert r.row("PM9")["numbers"]["fit_width_max_ms"] >= 1500


def test_pm9_is_not_run_when_the_span_is_too_short_for_the_ppm_bound(rig_env: Rehearsal):
    """A resolution coarser than the bound is not a pass 'as an estimate': it is NOT RUN."""
    r = rig_env
    r.rig.latency_s = 1.2                                           # 1.2 s of width over ~15 minutes is ~1300 ppm
    r.run()
    assert r.status("PM9") == NOT_RUN and "coarser than" in r.row("PM9")["note"]


def test_pm9_not_run_before_pm8(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a,PM0,PM1,PM2,PM9")
    assert r.status("PM9") == NOT_RUN and "PM8 has not run" in r.row("PM9")["note"]


# ============================================================================ errors and exit codes
def test_an_internal_error_exits_3_and_still_writes_results_and_ends_the_run(rig_env: Rehearsal, monkeypatch):
    r = rig_env

    def boom(self):
        raise ValueError("a bug")

    monkeypatch.setattr(rows.Sitting, "row_pm3a", boom)
    assert r.run("--rows", "PM3a") == 3
    assert r.results.exists() and r.transcript()[-1]["event"] == "end"
    assert r.rig.closed and MachineLock(r.state_dir).acquire() is None


def test_fresh_forgets_the_resume_file(rig_env: Rehearsal):
    r = rig_env
    r.run("--rows", "PM3a")
    assert r.status("PM3a") == PASS
    r.console.close_app()
    r.run("--rows", "PM3a", "--fresh")
    assert any("[PM3a] PASS" in s for s in r.op.said[-6:])


# ============================================================================ RESULTS.md
def test_results_md_keeps_text_around_the_generated_block(rig_env: Rehearsal):
    r = rig_env
    r.results.write_text("# Phase 3 results\n\nGuy's note above.\n\n<!-- phase3-rows:begin -->\nold\n<!-- phase3-rows:end -->\n\nGuy's note below.\n")
    r.run("--rows", "PM3a")
    text = r.results.read_text()
    assert "Guy's note above." in text and "Guy's note below." in text and "old\n" not in text
    assert text.count("<!-- phase3-rows:begin -->") == 1
    assert "| PM3a Release histogram, 5 minutes | H4 | PASS |" in text
    assert "`probe_files`: not yet" in text and "Exit level reached:" in text and "PM0 finding: none" in text


def test_every_row_has_hypothesis_title_and_stop_rule():
    assert set(rows.ROWS) == set(rows.TABLE_ORDER) == set(rows.EXEC_ORDER)
    assert all(all(field) for field in rows.ROWS.values())
    assert os.path.basename(rows.__file__) == "phase3_rows.py"


# ============================================================================ the real ProbeService through ServiceRig
class _Port:
    """A console port that needs no console: the integration test only sends probe requests."""

    def __init__(self) -> None:
        self.errors = 0

    def stat(self, path: str) -> StatInfo:
        return StatInfo(False)

    def size(self, path: str) -> int:
        raise RigError(f"{path} not found")

    def read_range(self, path: str, offset: int, length: int) -> bytes:
        return b""

    def put(self, path: str, data: bytes, *, effect: Any) -> Outcome:
        return Outcome(OK)

    def shot_names(self, screen: int) -> list[str]:
        return []

    def read_shot(self, name: str) -> Image:
        raise RigError("no shots")

    def open_error_count(self) -> int:
        return self.errors

    def has_flag(self, name: str) -> bool:
        return False


class _WorldClock:
    """The script's clock over H2's virtual ``World`` (the service and the script share one timeline)."""

    def __init__(self, world: Any) -> None:
        self.world = world

    def wall(self) -> float:
        return self.world.wall()

    def mono(self) -> float:
        return self.world.mono()

    def sleep(self, seconds: float) -> None:
        self.world.advance(seconds)

    def console_time(self) -> None:
        return None

    def add_sample(self, sample: object) -> None:
        return None


@pytest.fixture
def real_stack(tmp_path: Path):
    from tests.appprobe_support import PCal, ProbeManifest, Sym
    from tests.fakes.appprobe import FakeApp, FakeGdbList, FakeProbeFiles, Sd, World
    from tests.fakes.manifests import FakeManifests
    from tests.fakes.run import FakeRun
    from threeds_mcp.appprobe.service import ProbeService
    from threeds_mcp.run import RunStore
    from tools.phase3_rig import RecordingTransport, ServiceRig

    manifest = ProbeManifest(name="testapp", title_id="000400000F3DE700", process_name="0MCPTEST", symbols=(Sym("mcpprobe_mailbox", 300000),))
    world = World()
    sd = Sd(world)
    app = FakeApp(world, sd)
    app.start()
    files = FakeProbeFiles(world, sd)
    cal = PCal()
    windows = HushWindows(tmp_path / "state", world.wall, world.mono, "test-boot")
    service = ProbeService(files=files, gdb=FakeGdbList(), manifests=FakeManifests(manifest), calibration=cal, run=FakeRun(),
                           hush=windows, timebase=world, transport=RecordingTransport(files, cal, world))
    rig = ServiceRig(service, "testapp", _Port())
    says: list[str] = []
    deps = Deps(clock=_WorldClock(world), say=says.append, ask=lambda _p: "")
    args = rows.build_parser().parse_args(["--state-dir", str(tmp_path / "state"), "--results", str(tmp_path / "R.md")])
    directory = tmp_path / "state"
    directory.mkdir(parents=True, exist_ok=True)
    run = RunStore(directory, deps.clock, inflight=lambda: 0)
    run.start("real-stack")
    sitting = rows.Sitting(args, deps, rig, run, directory, rows._new_state())
    sitting.begin("PM8")
    yield sitting, service, windows, world, directory
    rig.close()


def test_the_real_service_through_the_rig_answers_with_what_the_rows_read(real_stack):
    sitting, service, _windows, world, _dir = real_stack
    hello = sitting.call("hello")
    assert hello.ok
    d = hello.data
    for key in ("app_ms", "t_go_ms", "t_seen_ms", "pid", "nonce", "session", "seq", "header", "counters"):
        assert key in d, key
    assert d["pid"] == 42 and d["t_seen_ms"] >= d["t_go_ms"]
    for key in ("poll_ms", "polls", "poll_errors", "poll_wall_ms_total", "req_rejected", "req_expired", "req_superseded",
                "names_overflow", "hush_count", "clock_epoch", "chunk_us_max", "op_us_max", "frame_copy_us_max", "state"):
        assert key in d["header"], key
    state = sitting.call("state")
    assert state.ok and state.data["seq"] > d["seq"] and "frames" in state.data["counters"]
    fit = sitting.fit()
    assert fit is not None and not fit.crossed and fit.lo <= fit.hi
    assert sitting.ctx["fit_width_ms"]                                # the live fit's width is sampled after each call
    from threeds_mcp.appprobe.request import CMD_STATE
    from threeds_mcp.appprobe.service import files_deadline_s
    from threeds_mcp.appprobe.transport_files import Timing
    assert sitting.rig.deadline_s("state") == files_deadline_s(Timing.of(service.cal), CMD_STATE, log_bytes=service.cached_log_bytes("testapp"))


def test_the_real_hush_writes_h2s_record_and_the_script_sees_it_and_waits_for_it(real_stack):
    sitting, service, windows, world, directory = real_stack
    assert sitting.call("hello").ok
    out = sitting.call("hush", 20)
    assert out.ok and out.data["hush_until_ms"] and out.data["window_narrowed"]
    entry = windows.active("testapp")
    assert entry is not None and not windows.damaged
    assert json.loads((directory / "hush.json").read_text())["testapp"]["pid"] == 42
    manifest = service.manifest_of("testapp")
    from threeds_mcp.server.results import Reason, Refused
    with pytest.raises(Refused) as caught:
        service.check_hush(manifest)                                  # H2's own check sees the window the call wrote
    assert caught.value.reason is Reason.PROBE_HUSHED
    with pytest.raises(rows.RowStop) as stop:
        sitting.call("state")                                         # and the script's check refuses before any packet
    assert "PROBE_HUSHED" in stop.value.note
    sitting.wait_hush_over()
    assert windows.active("testapp") is None and sitting.call("state").ok


def test_the_real_service_refused_and_failed_become_outcomes_without_a_ledger_entry(real_stack):
    sitting, service, _w, world, directory = real_stack
    assert sitting.call("hello").ok
    out = sitting.call("frame", 1, 1)                                 # the bottom screen has no right eye: a precheck, no packet
    assert out.kind == REFUSED and out.reason == "BAD_ARGUMENT"
    assert UnknownLedger(directory).state().count == 0


def test_the_real_rigs_hostile_requests_end_in_no_answer_after_the_full_verdict_and_the_app_counts_them(real_stack):
    """Review B2: submit_raw is H2's own exchange (put_new for both names, the mark, E + S) with a stale nonce / a past expiry."""
    sitting, service, _w, world, directory = real_stack
    assert sitting.call("hello").ok and sitting.call("state").ok
    before = sitting.call("state").data["header"]
    t0 = world.mono()
    stale = sitting.call("submit_raw", "state", stale_nonce=0x0BADBEEF, expired=False)
    assert (stale.kind, stale.reason) == (FAILED, "PROBE_NO_ANSWER")
    assert world.mono() - t0 >= 3.0 + 5.0 + 2.5 - 1.0                                 # W + P + S: the verdict wait ran
    assert sitting.call("hello").ok
    mid = sitting.call("state").data["header"]
    assert mid["req_rejected"] == before["req_rejected"] + 1 and mid["req_expired"] == before["req_expired"]
    expired = sitting.call("submit_raw", "state", stale_nonce=None, expired=True)
    assert (expired.kind, expired.reason) == (FAILED, "PROBE_NO_ANSWER")
    assert sitting.call("hello").ok
    after = sitting.call("state").data["header"]
    assert after["req_expired"] == mid["req_expired"] + 1 and after["req_rejected"] == mid["req_rejected"]
    assert UnknownLedger(directory).state().count == 0
    with pytest.raises(rows.RigError):
        sitting.rig.submit_raw("hush", stale_nonce=1, expired=False, effect=rows.CallScope(sitting.clock, 10).effect)


def test_the_real_rig_reports_halted_from_the_clients_read_stamp_not_from_the_caller(real_stack):
    from threeds_mcp.appprobe.abi import parse_pub  # noqa: F401 - the memory transport decodes with the real decoder
    from threeds_mcp.gdb.client import ReadStamp

    sitting, service, _w, world, directory = real_stack
    rig = sitting.rig

    class Memory:
        def __init__(self, stamp: Any) -> None:
            self.stamp = stamp

        async def read_pub(self, app: str):  # noqa: ANN202
            from tests.test_appprobe_memory import mailbox_blob
            from threeds_mcp.appprobe.abi import parse_pub

            blob, total = mailbox_blob()
            client.last_read = self.stamp
            return parse_pub(blob[0x900 : 0x900 + 0x920], expected_total=total, nonce=0x5EED1234)

    client = type("Client", (), {"last_read": None})()
    rig.client = client
    for stamp, asked in ((ReadStamp(1.0, 2.0, True, 0.1), False), (ReadStamp(1.0, 2.0, False, 0.0), True)):
        rig.memory = Memory(stamp)
        out = rig.mem_pub(halted=asked, effect=rows.CallScope(sitting.clock, 10).effect)
        assert out.ok and out.data["halted"] is stamp.halted and out.data["requested_halted"] is asked
    rig.memory = Memory(None)
    unknown_mode = rig.mem_pub(halted=True, effect=rows.CallScope(sitting.clock, 10).effect)
    assert (unknown_mode.kind, unknown_mode.reason) == (FAILED, "PROBE_MODE_UNKNOWN")


def test_the_real_service_unknown_hush_is_ledgered_and_stops(real_stack):
    sitting, service, _w, world, directory = real_stack
    assert sitting.call("hello").ok
    from threeds_mcp.server.results import Reason, Unknown

    async def unreadable(*_a, **_k):
        raise Unknown(Reason.PROBE_HUSH_UNREADABLE, "a hush may be set")
    service.hush = unreadable                                         # type: ignore[method-assign]
    with pytest.raises(rows.SittingStop) as stop:
        sitting.call("hush", 20)
    assert stop.value.unknown and UnknownLedger(directory).state().count == 1


def test_pm0_asks_whether_the_counters_run_after_the_matrix(rig_env: Rehearsal):
    r = rig_env
    r.op.counters_ok = False
    r.run("--rows", "PM0")
    assert r.status("PM0") == NOT_RUN and "not up after the matrix" in r.row("PM0")["note"]


def test_a_redo_of_pm0_starts_with_no_numbers_of_the_earlier_attempt(rig_env: Rehearsal):
    """m17."""
    r = rig_env
    r.console.matrix_csv = golden("fsmatrix-stop-dir.csv")
    r.run("--rows", "PM0")
    assert r.row("PM0")["numbers"]["end"] == "stop_dir_refused" and r.row("PM0")["numbers"]["csv_bytes"]
    r.console.matrix_csv = good_matrix()
    r.console.files.pop(rows.STOP_FILE, None)
    r.run("--rows", "PM0", "--redo", "PM0")
    numbers = r.row("PM0")["numbers"]
    assert r.status("PM0") == PASS and numbers["end"] == "pass" and numbers["stop_txt"] is False


@pytest.mark.parametrize(("method", "row", "pre", "skip"), [
    ("has_flag", "PM6", "PM3a,PM0,PM1,PM2", 0),
    ("open_error_count", "PM6", "PM3a,PM0,PM1,PM2", 1),             # the Sitting's own start-up read passes
    ("server_ms", "PM5", "PM3a,PM0,PM1,PM2", 0),
    ("fit", "PM8", "PM3a,PM0,PM1,PM2", 0),
])
def test_a_local_rig_call_that_fails_is_a_failed_row_not_an_internal_error(rig_env: Rehearsal, monkeypatch, method, row, pre, skip):
    """m8: the bare rig calls (flags, counters, clock, the fit) are wrapped: exit 1 and a FAIL row, never exit 3."""
    r = rig_env
    r.run("--rows", pre)
    orig, n = getattr(r.rig, method), {"n": 0}

    def broken(*a, **k):
        n["n"] += 1
        if n["n"] > skip:
            raise RigError(f"{method} failed")
        return orig(*a, **k)
    monkeypatch.setattr(r.rig, method, broken)
    assert r.run("--rows", row) == 1
    assert r.status(row) == FAIL and f"{method}" in r.row(row)["note"]


# ---------------------------------------------------------------- the [Mac] gates (review m10)
def test_the_mac_gates_are_asked_once_before_the_first_console_byte_and_written_with_their_dates(rig_env: Rehearsal):
    r = rig_env
    calls_at_g1: list[int] = []
    console_calls = lambda: len([ln for ln in r.transcript() if str(ln.get("tool", "")).startswith("phase3_rows:")])  # noqa: E731
    r.op.on_prompt = lambda prompt: calls_at_g1.append(console_calls()) if "[gate G1]" in prompt and not calls_at_g1 else None
    r.run("--rows", "PM3a")
    gates = [p for p in r.op.prompts if "[gate " in p]
    assert [g.split("]")[0].split()[-1] for g in gates] == [gid for gid, _t, _d in rows.MAC_GATES]
    assert calls_at_g1 == [0] and console_calls() > 0, "the first gate was asked before any console call"
    text = r.results.read_text()
    assert "[Mac] gates answered before the first console byte" in text and re.search(r"- G1 \(\d{4}-\d{2}-\d{2}\):", text)
    assert "not answered" not in text
    before = len(gates)
    r.run("--rows", "PM3a", "--redo", "PM3a")
    assert len([p for p in r.op.prompts if "[gate " in p]) == before         # the same day: every answer stands
    r.clock.advance(86400 * 1.5)
    r.run("--rows", "PM3a", "--redo", "PM3a")
    asked = [p for p in r.op.prompts if "[gate " in p][before:]
    assert [p.split("]")[0].split()[-1] for p in asked] == ["G11", "G12", "G13"]     # next day: only the build-of-the-day gates again


def test_a_gate_answered_no_ends_the_sitting_with_nothing_sent(rig_env: Rehearsal):
    r = rig_env
    r.op.gate_no = "G6"
    assert r.run("--rows", "PM3a,PM0") == 1
    assert "[Mac] gate G6 has not passed" in "\n".join(r.op.said) and "Nothing was sent" in "\n".join(r.op.said)
    assert [line for line in r.transcript() if str(line.get("tool", "")).startswith("phase3_rows:")] == [], "no console call was made"
    assert r.state()["ctx"]["mac_gates"].keys() == {"G1", "G2", "G3", "G4", "G5"}      # the gates before it stay answered
    r.op.gate_no = ""
    r.run("--rows", "PM3a")
    assert "G13" in r.state()["ctx"]["mac_gates"]


def test_close_out_asks_the_mac_gates_before_it_touches_the_console(rig_env: Rehearsal):
    """RECHECK Rm7: an invocation whose wanted rows were all on record never ran ``preflight``, yet ``close_out`` reads osdata (and
    the histograms) when a histogram is still waiting. It must ask the gates first, and a "no" must leave the console untouched."""
    r = rig_env
    state = rows._new_state()
    state["rows"]["PM3a"] = {"status": PASS, "numbers": {}, "note": "", "utc": "x", "step": ""}
    state["pending_hist"]["PM7"] = {"kind": "probe", "app_ms0": 1, "app_ms1": 2, "pid": 42, "nonce": 1}
    r.state_dir.mkdir(parents=True, exist_ok=True)
    (r.state_dir / rows.STATE_FILE).write_text(json.dumps(state))
    r.op.gate_no = "G3"
    r.run("--rows", "PM3a")
    said = "\n".join(r.op.said)
    assert "[Mac] gate G3 has not passed" in said and "Nothing was sent" in said
    assert [line for line in r.transcript() if str(line.get("tool", "")).startswith("phase3_rows:")] == [], "no console call was made"
    assert r.console.requests == []


# ---------------------------------------------------------------- PM9's lid-close sample (review m7): recorded, never gating
def test_pm9_records_the_lid_sample_and_it_does_not_change_the_verdict(rig_env: Rehearsal):
    r = rig_env
    assert r.run() == 0
    n = r.row("PM9")["numbers"]
    assert r.status("PM9") == PASS and n["lid_sample"] == "the tick counts in sleep"
    assert n["lid_server_s"] >= 60 and abs(n["lid_app_s"] - n["lid_server_s"]) < 5 and "->" in n["lid_clock_epoch"]


def test_pm9_lid_sample_says_when_the_tick_does_not_count_in_sleep_and_is_still_not_gating(rig_env: Rehearsal):
    r = rig_env
    # the app clock stands still while the lid is shut: model it by an app whose clock is a fraction of the server's during that minute
    real_clock_advance = r.clock.advance

    def lid_advance(seconds: float) -> None:
        real_clock_advance(seconds)
        if seconds == 60.0:
            r.console.app_clock_loss_s = getattr(r.console, "app_clock_loss_s", 0.0) + 60.0

    r.clock.advance = lid_advance  # type: ignore[method-assign]
    app_ms = r.console.app_ms
    r.console.app_ms = lambda: app_ms() - int(getattr(r.console, "app_clock_loss_s", 0.0) * 1000)  # type: ignore[method-assign]
    assert r.run() in (0, 1)
    n = r.row("PM9")["numbers"]
    assert "does NOT count in sleep" in n["lid_sample"]
    assert r.status("PM9") in (PASS, FAIL)                            # whatever the clock verdict says; the lid sample is no input to it


def test_pm9_lid_sample_can_be_skipped_and_a_failed_call_is_a_note_not_a_failure(rig_env: Rehearsal):
    r = rig_env
    r.op.lid_skip = True
    assert r.run() == 0
    assert r.row("PM9")["numbers"]["lid_sample"] == "skipped by Guy" and r.status("PM9") == PASS


def test_pm9_lid_sample_still_runs_when_the_clock_verdict_is_not_run(rig_env: Rehearsal):
    r = rig_env
    r.rig.latency_s = 0.2                                              # thin samples: the clock part is NOT RUN
    r.run("--rows", "PM3a,PM0,PM1,PM2,PM8,PM9")
    assert r.status("PM9") == NOT_RUN and "lid_sample" in r.row("PM9")["numbers"]


@pytest.mark.notes
def test_the_runbook_carries_the_review_notes_m7_m10_m12():
    root = Path(__file__).resolve().parents[1]
    runbook = (root / "docs" / "phase3" / "RUNBOOK.md").read_text()
    assert "PM9's span is PM1 to PM7 of ONE boot" in runbook and "lid-close sample" in runbook and "never gating" in runbook
    assert "before the first console byte the script asks 13 questions" in runbook.replace("Before the first", "before the first") and "G11 to G13" in runbook
    assert "No generic read of it while the test app is running" in runbook
    assert "NO generic get / log pull of this file while the test app runs" in (root / "recipes" / "testapp" / "app.toml").read_text()
    assert len(rows.MAC_GATES) == 13
