"""The echo-test driver's pure parts and its runner (docs/rosalina-mcp/H2-GAPS.md section 1; rows H1b-10 and H2-1).

The guard stamps when each press goes out (``sent_ms``, the guard's monotonic clock); the test app's ``edges.csv`` says when the
press landed (``osGetTime`` at that frame's input scan). Their difference carries an unknown, drifting clock offset, so only the
difference from a baseline fitted through two load-free phases counts. The guard, the edges reader, the load and the clock are
injected, so the tests use fakes. No libctru, no console: this module never opens a socket itself."""

from __future__ import annotations

import math
import random
import statistics
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import anyio

from threeds_mcp.input.tools import IR_HEALTH_KEY, press_steps

EDGES_PATH = "/3ds-mcp/testapp/edges.csv"  # the test app's LOG_DIR plus edges.csv; a test pins it to the C source
HOLD_MS = 100  # about 6 frames and 10 input polls: the down edge always lands
GAP_MIN_MS, GAP_MAX_MS = 250, 550  # a random gap keeps the presses from locking to the 60 Hz frame
FLUSH_WAIT_S = 1.5  # the test app's log writer flushes once a second (at most about 1.05 s after an edge); a short read waits this long once more
PRESSES = 30
MAX_LOAD_ROUNDS = 4
MIN_LOAD_PRESSES = 20
LOAD_TAIL_MS = 200.0  # a press this close to the load's end is outside its window
PASS_MS = 20.0
BASELINE_SHIFT_MS = 5.0
BASELINE_SPREAD_MS = 30.0
DRIFT_LIMIT_PPM = 500.0
DRIFT_FLOOR_PPM = -50.0  # the lowest true drift the step guard assumes (a New 3DS tick measured +43 ppm; the Mac's crystal adds a few tens)
PAIRING_RESIDUAL_MS = 150.0  # gaps are 250 to 550 ms, so a press paired with its neighbour's edge is always far off

OK, REFUSED, FAILED, UNKNOWN = "OK", "REFUSED", "FAILED", "UNKNOWN"
EXIT_CODES = {OK: 0, FAILED: 1, REFUSED: 2, UNKNOWN: 3}


# ---------------------------------------------------------------- pure parts
def parse_down_edges(data: bytes, key: str = IR_HEALTH_KEY) -> list[int]:
    """The ``ms`` of every complete ``ms,frame,<key>,down`` line, in file order. A half-written last line, other keys, ``up``
    edges and the header are ignored."""
    out: list[int] = []
    for line in data.decode("utf-8", "replace").split("\n")[:-1]:
        parts = line.rstrip("\r").split(",")
        if len(parts) == 4 and parts[2] == key and parts[3] == "down":
            try:
                out.append(int(parts[0]))
            except ValueError:
                continue
    return out


def _theil_sen(points: Sequence[tuple[float, float]]) -> tuple[float, float]:
    """(slope, intercept) of the Theil-Sen line, with no clamp. ``run.clock._theil_sen`` is the same algorithm but fits ms against
    seconds and limits the slope to 0.2 ms per s; on this module's ms-against-ms points that limit would read 200,000 ppm, so
    importing it would mislead. Kept as a copy so the driver can report any drift (``clock_drift`` above 500 ppm)."""
    slopes = [(y2 - y1) / (x2 - x1) for i, (x1, y1) in enumerate(points) for (x2, y2) in points[i + 1 :] if x2 - x1 > 1e-6]
    slope = statistics.median(slopes) if slopes else 0.0
    return slope, statistics.median(y - slope * x for x, y in points)


def fit_baseline(points: Sequence[tuple[float, float]]) -> tuple[float, float]:
    """Fit ``d = a + b*s`` through the baseline points ``(s_ms, d_ms)``; returns ``(a, b)``. ``s`` is taken from the first point so
    the intercept stays small."""
    if not points:
        return 0.0, 0.0
    s0 = points[0][0]
    slope, intercept = _theil_sen([(s - s0, d) for s, d in points])
    return intercept - slope * s0, slope


def _pct(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return math.nan
    pos = (len(ordered) - 1) * q
    lo = math.floor(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


@dataclass
class Sample:
    """One press: ``sent_ms`` (guard monotonic ms), ``edge_ms`` (console ms), ``d_ms`` their difference, ``resid_ms`` the residual
    from the baseline (filled by ``judge``)."""

    phase: str
    i: int
    sent_ms: float
    edge_ms: float
    resid_ms: float = math.nan

    @property
    def d_ms(self) -> float:
        return self.edge_ms - self.sent_ms


@dataclass
class EchoVerdict:
    """What ``judge`` decided: a kind, a short code, and the numbers."""

    kind: str
    code: str = ""
    message: str = ""
    added_ms: float | None = None
    drift_ppm: float | None = None
    stats: dict[str, dict[str, float]] = field(default_factory=dict)
    step_ms: float = 0.0


def judge(phases: dict[str, list[Sample]]) -> EchoVerdict:
    """Fit the baseline through A and B, fill each sample's residual, and apply the checks of section 1.2 in order."""
    base = [s for p in ("A", "B") for s in phases.get(p, [])]
    a, b = fit_baseline([(s.sent_ms, s.d_ms) for s in base])
    for sample in (s for rows in phases.values() for s in rows):
        sample.resid_ms = sample.d_ms - (a + b * sample.sent_ms)
    stats: dict[str, dict[str, float]] = {}
    for name, rows in phases.items():
        res = [s.resid_ms for s in rows]
        if res:
            stats[name] = {"n": len(res), "median_ms": statistics.median(res), "p90_ms": _pct(res, 0.9)}
    drift = b * 1e6
    loaded = phases.get("L", [])
    added = (statistics.median(s.resid_ms for s in loaded) - statistics.median(s.resid_ms for s in base)) if loaded and base else None
    # Two baseline clusters cannot tell a drift from a whole-phase step in B: the fit absorbs the step as slope. The most a step
    # could have hidden at L, if the true drift is at least DRIFT_FLOOR_PPM, is the slope above the floor times the A-to-L distance.
    step_ms = 0.0
    if phases.get("A") and loaded:
        gap_ms = statistics.fmean(s.sent_ms for s in loaded) - statistics.fmean(s.sent_ms for s in phases["A"])
        step_ms = max(0.0, drift - DRIFT_FLOOR_PPM) * 1e-6 * gap_ms
    verdict = EchoVerdict(FAILED, added_ms=added, drift_ppm=drift, stats=stats, step_ms=step_ms)
    ra, rb = [s.resid_ms for s in phases.get("A", [])], [s.resid_ms for s in phases.get("B", [])]
    allres = ra + rb
    # L carries the load penalty in every residual, so L is checked against its own median; A and B against the baseline line
    med_l = statistics.median(s.resid_ms for s in loaded) if loaded else 0.0
    if any(abs(s.resid_ms - (med_l if name == "L" else 0.0)) > PAIRING_RESIDUAL_MS for name, rows in phases.items() for s in rows):
        verdict.code, verdict.message = "pairing", "a press and its edge are far apart (a lost press hidden by a stray edge?): run the row again"
    elif not ra or not rb or abs(statistics.median(ra) - statistics.median(rb)) > BASELINE_SHIFT_MS \
            or _pct(allres, 0.9) - _pct(allres, 0.1) > BASELINE_SPREAD_MS:  # fmt: skip
        verdict.code, verdict.message = "baseline_unstable", "the two baselines disagree or are too scattered: run the row again"
    elif abs(drift) > DRIFT_LIMIT_PPM:
        verdict.code, verdict.message = "clock_drift", f"the console clock drifts {drift:.0f} ppm against the Mac: run the row again"
    elif len(loaded) < MIN_LOAD_PRESSES or added is None:
        verdict.code, verdict.message = "too_few_load_presses", f"only {len(loaded)} presses landed inside the load window (need {MIN_LOAD_PRESSES})"
    elif added > PASS_MS:
        verdict.code, verdict.message = "over_bound", f"the load added {added:.1f} ms, over the {PASS_MS:g} ms line"
    elif added + step_ms > PASS_MS:
        verdict.code = "over_bound"
        verdict.message = (f"the load added {added:.1f} ms; up to {added + step_ms:.1f} ms if the baseline slope is a step in B "
                           f"(step_ms {step_ms:.1f}; line {PASS_MS:g} ms)")
    else:
        verdict.kind, verdict.message = OK, f"the load added {added:.1f} ms (step_ms {step_ms:.1f}; line {PASS_MS:g} ms)"
    return verdict


# ---------------------------------------------------------------- what the runner is given
class EdgesUnavailable(Exception):
    """The edges log cannot be read. ``code`` is ``no_edges_log`` or ``debugger_off``."""

    def __init__(self, code: str, text: str = "") -> None:
        super().__init__(text or code)
        self.code = code


class LoadHandle(Protocol):
    first_ms: float
    end_ms: float | None
    error: str
    bytes: int

    def done(self) -> bool: ...


class Load(Protocol):
    def precheck(self) -> str | None:
        """None when the load can run, else the reason (read-only, nothing played)."""

    def start(self) -> LoadHandle: ...


class ThreadLoad:
    """Runs ``round_fn() -> bytes moved`` in a worker thread per round; the presses go out on the caller's side meanwhile."""

    def __init__(self, round_fn: Callable[[], int], clock: Callable[[], float], precheck: Callable[[], str | None] = lambda: None) -> None:
        self._round, self._clock, self._precheck = round_fn, clock, precheck

    def precheck(self) -> str | None:
        return self._precheck()

    def start(self) -> LoadHandle:
        import threading  # noqa: PLC0415

        handle = _ThreadHandle(self._clock)

        def work() -> None:
            try:
                handle.bytes = self._round()
            except Exception as exc:  # noqa: BLE001 - any failure of the load is a result, never a crash of the thread
                handle.error = f"{type(exc).__name__}: {getattr(exc, 'name', '') or exc}"
            handle.end_ms = self._clock()

        threading.Thread(target=work, daemon=True, name="echo-load").start()
        return handle


class _ThreadHandle:
    def __init__(self, clock: Callable[[], float]) -> None:
        self.first_ms = clock()
        self.end_ms: float | None = None
        self.error = ""
        self.bytes = 0

    def done(self) -> bool:
        return self.end_ms is not None


@dataclass
class EchoReport:
    kind: str
    code: str = ""
    message: str = ""
    rows: list[Sample] = field(default_factory=list)
    added_ms: float | None = None
    drift_ppm: float | None = None
    stats: dict[str, dict[str, float]] = field(default_factory=dict)
    load: dict[str, Any] = field(default_factory=dict)
    dropped: list[Sample] = field(default_factory=list)
    step_ms: float = 0.0

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.kind]


class _Stop(Exception):
    def __init__(self, report: EchoReport) -> None:
        self.report = report


# ---------------------------------------------------------------- the runner
async def run_echo(
    guard: Any,
    read_edges: Callable[[], Awaitable[bytes]],
    load: Load,
    *,
    rng: random.Random,
    input_state: Callable[[], int | None],
    latched: Callable[[], str | None],
    on_unknown: Callable[[str], None],
    presses: int = PRESSES,
    hold_ms: int = HOLD_MS,
    clock: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
) -> EchoReport:
    """Run the phases W, A, L, B against an injected guard (``status()``, ``play(steps)``), edges reader and load.

    ``guard.play`` returns an object with ``ok``, ``error``, ``sent_ms``, ``reached`` and ``lost`` (the guard's PlayOutcome);
    ``read_edges`` raises ``EdgesUnavailable``; ``input_state`` is STATUS byte 110 (None unreadable); ``on_unknown(reason)`` latches.
    Never raises for a measurement problem: every outcome is a report with a kind."""

    def refused(code: str, text: str) -> EchoReport:
        return EchoReport(REFUSED, code, text)

    def failed(code: str, text: str, **kw: Any) -> _Stop:
        return _Stop(EchoReport(FAILED, code, text, **kw))

    # ---- preconditions: nothing is sent before they all hold
    reason = latched()
    if reason is not None:
        return refused("latched", f"the server is latched ({reason}); clear it at the guard window first")
    status = await guard.status()
    if not status.reachable:
        return refused("guard_absent", "the guard is not running")
    if not status.bound:
        return refused("not_bound", "this run is not bound in the guard window")
    arm = input_state()
    if arm is None:
        return refused("input_unreadable", "STATUS byte 110 (who started input) cannot be read")
    if arm == 0:
        return refused("input_off", "input is off: start it from the Rosalina menu first (this driver never ARMs)")
    try:
        log = await read_edges()
    except EdgesUnavailable as exc:
        return refused(exc.code, str(exc) if str(exc) != exc.code else "the test app's edge log cannot be read (is the test app running, and the debugger on?)")
    unavailable = load.precheck()
    if unavailable is not None:
        return refused("load_unavailable", unavailable)

    seen = parse_down_edges(log)  # edges counted so far
    state = {"log": log, "seen": len(seen)}

    async def press_one() -> float:
        gap = rng.randint(GAP_MIN_MS, GAP_MAX_MS)
        out = await guard.play(press_steps((IR_HEALTH_KEY,), hold_ms, gap))
        if getattr(out, "lost", False):
            on_unknown("echo-test: play_lost")
            raise _Stop(EchoReport(UNKNOWN, "play_lost", "a play's reply was lost: a key may be held; the server is latched until a human clears it"))
        if not out.ok or not out.sent_ms:
            raise failed("play_failed", f"the guard did not play the press ({out.error or 'no error text'})")
        return float(out.sent_ms[0])

    async def collect(phase: str, sent: list[float], first: int) -> list[Sample]:
        """Read the log after the phase; pair its new X,down lines with ``sent`` by order."""
        new: list[int] = []
        for attempt in range(2):
            await sleep(FLUSH_WAIT_S)
            try:
                data = await read_edges()
            except EdgesUnavailable as exc:
                raise failed(exc.code, f"the edge log became unreadable after phase {phase}") from exc
            if not data.startswith(state["log"]):
                raise failed("log_replaced", "edges.csv shrank or was replaced during the run: the proof is void")
            state["log"] = data
            new = parse_down_edges(data)[state["seen"] :]
            if len(new) >= len(sent) or attempt:  # too many is never re-read; too few gets one more look (a slow SD flush)
                break
        state["seen"] += len(new)
        if len(new) < len(sent):
            raise failed("press_lost" if phase != "W" else "no_input", f"phase {phase}: {len(sent)} presses, {len(new)} edges")
        if len(new) > len(sent):
            raise failed("edge_count", f"phase {phase}: {len(sent)} presses but {len(new)} edges (a hand on X?)")
        return [Sample(phase, first + i, s, float(e)) for i, (s, e) in enumerate(zip(sent, new, strict=True))]

    phases: dict[str, list[Sample]] = {}
    dropped: list[Sample] = []
    load_info: dict[str, Any] = {"rounds": 0, "bytes": 0, "seconds": 0.0}
    try:
        phases["W"] = await collect("W", [await press_one()], 0)
        phases["A"] = await collect("A", [await press_one() for _ in range(presses)], 0)
        # ---- the load phase: whole rounds until enough presses are inside a window
        sent_l: list[float] = []
        windows: list[tuple[float, float]] = []
        inside = 0
        for _ in range(MAX_LOAD_ROUNDS):
            handle = load.start()
            load_info["rounds"] += 1
            while not handle.done():
                sent_l.append(await press_one())
                if handle.error:
                    break
            if handle.error:
                raise failed("load_failed", f"the load failed mid-run ({handle.error})")
            end = handle.end_ms if handle.end_ms is not None else clock()
            windows.append((handle.first_ms, end - LOAD_TAIL_MS))
            load_info["bytes"] += handle.bytes
            load_info["seconds"] += (end - handle.first_ms) / 1000.0
            inside = sum(1 for s in sent_l if any(lo <= s <= hi for lo, hi in windows))
            if inside >= presses:
                break
        landed = await collect("L", sent_l, 0)
        phases["L"] = [r for r in landed if any(lo <= r.sent_ms <= hi for lo, hi in windows)]
        dropped = [r for r in landed if r not in phases["L"]]
        phases["B"] = await collect("B", [await press_one() for _ in range(presses)], 0)
    except _Stop as stop:
        stop.report.rows = [s for p in phases.values() for s in p]
        stop.report.load = load_info
        return stop.report

    verdict = judge({k: v for k, v in phases.items() if k != "W"})
    return EchoReport(verdict.kind, verdict.code, verdict.message, [s for k, v in phases.items() if k != "W" for s in v],
                      verdict.added_ms, verdict.drift_ppm, verdict.stats, load_info, dropped, verdict.step_ms)  # fmt: skip
