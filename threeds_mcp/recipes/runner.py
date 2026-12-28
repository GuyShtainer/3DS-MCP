"""The recipe runner (PLAN 4.3, 4.7.1 v6, 5.4 v6, 5.5 to 5.10): start, next and end; the taint watch; the step loop over
the plan; the stop rules; LEASE_SHORT running the finally alone; both finally orders; the run-time ``kill_if_stopped``.

The runner owns no console code. Every tool call goes through an ``Executor`` (the wiring passes ``gate_executor``, which is
``Gate.run_step``); a test passes a fake. It never retries a step and never picks another route.

Hooks left for later parts (each is one method or callable, named ``TODO(part X)``):

* Part B (built): ``Runner._ask_human`` (table A1, A2, D1 to D8), the try table, the check evaluation and ``process_listed``.
* Part C (built): ``Runner._crash_check`` (both legs), ``Runner._run_window`` (the timed windows' quiet calls), ``Runner._left_on`` (CATCH_LEFT), rule 15.
* Part D (built): ``Runner._write_results`` (results.json, the summary, steps.jsonl), ``store_hooks`` (``RunStore`` start and end with
  ``owner="recipe"``), the ``expect_log`` and ``mark`` checks, the state preflight and the CIA and template pins.
"""

from __future__ import annotations

import dataclasses
import hashlib
import math
import re
import time
from collections import Counter
from pathlib import Path
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import anyio

from threeds_mcp.recipes import evidence, predicates
from threeds_mcp.manifests.boot import process_key
from threeds_mcp.netfix.api import NetStop
from threeds_mcp.recipes import schema as _schema
from threeds_mcp.recipes.plan import CATCH_END_TOOL, NET_LOCAL, QUIET_TOOL, Plan, PlannedCall, PlannedStep
from threeds_mcp.recipes.soak import soak_pass_entry
from threeds_mcp.recipes.steps import INPUT_STEPS, acts
from threeds_mcp.recipes.tracker import AppTracker
from threeds_mcp.run import evidence as run_evidence
from threeds_mcp.run import RunRefused
from threeds_mcp.run.results import ResultsContext, read_regular, write_results
from threeds_mcp.run.tags import Tag
from threeds_mcp.screens.audio import COVERAGE_PARTIAL
from threeds_mcp.screens.consent import clear_flags
from threeds_mcp.server.answers import NOBODY, is_unattended
from threeds_mcp.server.deadlines import (
    ASK_HUMAN_TIMEOUT_DEFAULT_S,
    DROPS_LINK_TRY_EVERY_S,
    DROPS_LINK_WAIT_S,
    ASK_HUMAN_REPLY_MARGIN_S,
    CLOSE_ASK_TIMEOUT_S,
    RECIPE_BOUNDARY_MARGIN_S,
    RECIPE_RUN_MAX_S,
)
from threeds_mcp.server.facade import ConfirmResult
from threeds_mcp.server.gate import GateSession, StepOutcome, StepTag, step_sent_state
from threeds_mcp.server.results import APP_MAY_STILL_RUN_TEXT, CLOSE_FROM_HOME_TEXT, Reason, ResultClass, refused
from threeds_mcp.server.spec import Kind

Executor = Callable[[GateSession, PlannedCall, StepTag], Awaitable[StepOutcome]]
Asker = Callable[[str, float], Awaitable[tuple[bool, str]]]  # (question, timeout_s) -> (yes, why not); the guard's confirm
Sleeper = Callable[[float], Awaitable[None]]
CatchState = Literal["none", "running", "stopped"]
Verdict = Literal["PASS", "FAIL", "UNPROVEN"]

_LOCAL_FIELD = "local"  # the StepType field for an H step on a LOCAL tool, read by name
NEXT_TOOL = "n3ds_recipe_next"
LOG_CAP_BYTES = 4 * 1024 * 1024  # the pull's cap (files.tools.LINK_CAP_BYTES; tests/test_recipe_runner_results.py holds the two equal)
FINALLY_LEASE_MARGIN_S = 2.0  # gate check 6 and each child's recheck() want the budget + 2 s (PLAN 5.4)
# PLAN 5.6 point 1: SAFETY calls that send nothing and so never taint.
EXEMPT_SAFETY = frozenset({"n3ds_camera_frame", "n3ds_run_start", "n3ds_run_end", "n3ds_recipe_start", "n3ds_recipe_end"})
# A taint by these ends input: the runner sends no finally after it (PLAN 5.6, review 2 m11).
NO_FINALLY_TAINTS = frozenset({"n3ds_stop", "n3ds_neutral"})
MAIN_STOP_RULES = {1: "UNKNOWN", 2: "FAILED", 4: "REFUSED", 5: "taint or manifest", 6: "run deadline", 7: "cancelled"}


class RunnerRefused(Exception):
    """``start`` or ``end`` refused; nothing was sent. ``reason`` is the ``Reason`` the tool answers with."""

    def __init__(self, reason: Reason, text: str) -> None:
        super().__init__(text)
        self.reason = reason
        self.text = text


# ---------------------------------------------------------------------------------------------- the taint watch
@dataclass(frozen=True)
class Taint:
    text: str
    no_finally: bool  # a stop or neutral was seen: no finally (PLAN 5.6)


def _lease_of(status: Any) -> float:
    """The seconds of lease a segment may count on: endless under a keeper; a window that names none gives none."""
    if getattr(status, "unattended", False):
        return math.inf
    return status.lease_s if status.lease_s is not None else 0.0


class TaintWatch:
    """PLAN 5.6: the gate observer, the lock generation and the observer-fault count, read at every boundary.

    ``generation`` and ``faults`` are callables (``lambda: lock.generation``, ``lambda: gate.observer_faults``), so a test
    drives them without a gate."""

    def __init__(self, *, generation: Callable[[], int], faults: Callable[[], int]) -> None:
        self._generation = generation
        self._faults = faults
        self._remove: Callable[[], None] | None = None
        self.foreign: list[tuple[str, str]] = []  # (tool, call id) of every foreign call seen since arming
        self._open = False
        self._base_generation = generation()
        self._base_faults = faults()

    def arm(self, add_observer: Callable[[Callable[[str, Kind, str], None]], Callable[[], None]]) -> None:
        """Start buffering (the start of ``n3ds_recipe_start``'s body, review 2 M2)."""
        self._remove = add_observer(self.see)

    def disarm(self) -> None:
        if self._remove is not None:
            self._remove()
            self._remove = None

    def see(self, name: str, kind: Kind, call_id: str) -> None:
        """The gate's observer. Foreign: every CONSOLE call but ``n3ds_recipe_next`` and every SAFETY call not exempt. A kind
        this code does not know is foreign too (fail closed)."""
        if kind is Kind.LOCAL:
            return
        if kind is Kind.CONSOLE and name == NEXT_TOOL:
            return
        if kind is Kind.SAFETY and name in EXEMPT_SAFETY:
            return
        self.foreign.append((name, call_id))

    def seen_during_start(self) -> bool:
        """True when a foreign call or an observer fault arrived before the run opened (``start`` then refuses BUSY)."""
        return bool(self.foreign) or self._faults() != self._base_faults

    def open_run(self) -> None:
        """The run opened: forget the start's own buffer, baseline the generation and the fault count (``start`` holds the lock)."""
        self.foreign.clear()
        self._base_generation = self._generation()
        self._base_faults = self._faults()
        self._open = True

    def taint(self) -> Taint | None:
        """Read at every boundary, and again by ``end`` after its last ``await``."""
        parts: list[str] = []
        if self.foreign:
            parts.append("foreign console call(s): " + ", ".join(f"{t} ({c})" for t, c in self.foreign))
        if self._generation() != self._base_generation:
            parts.append("the machine lock was released during the run")
        if self._faults() != self._base_faults:
            parts.append("a gate observer failed (fail closed)")
        if not parts:
            return None
        return Taint("; ".join(parts), any(t in NO_FINALLY_TAINTS for t, _ in self.foreign))


# ---------------------------------------------------------------------------------------------- records and stops
@dataclass(frozen=True)
class StepRecord:
    """One step's end (PLAN 5.10's record is written from this in Part D)."""

    index: int
    id: str
    do: str
    final: bool
    cls: ResultClass
    reason: Reason | None = None
    text: str = ""
    sent_state: bool = False
    skipped: str = ""  # non-empty: the step was not run (a finally step skipped, a camera step hidden)
    call_ids: tuple[str, ...] = ()
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Stop:
    rule: int  # PLAN 5.7's row
    text: str
    verdict: Verdict
    reason: Reason | None = None
    run_finally: bool = True
    h_only: bool = False  # the finally runs its H steps only (D3, D5: Part B sets it)


@dataclass(frozen=True)
class NextOutcome:
    """What one ``n3ds_recipe_next`` call did; the tool wraps it in a ``ToolResult``."""

    cls: ResultClass
    reason: Reason | None
    text: str
    records: tuple[StepRecord, ...]
    stop: Stop | None
    done: bool  # the main list is finished or the run stopped, and the finally has run (or was owed none)


@dataclass(frozen=True)
class EndOutcome:
    verdict: Verdict
    reason: str
    notes: tuple[str, ...]


def gate_executor(gate: Any, specs: Mapping[str, Any]) -> Executor:
    """The real executor: ``Gate.run_step`` for the planned call's tool."""

    async def run(parent: GateSession, call: PlannedCall, tag: StepTag) -> StepOutcome:
        if call.tool not in specs:  # LF-CLOSE FIX1: a leg the runner adds at run time (continue, step over) may be hidden by the group
            return StepOutcome(refused(Reason.RECIPE_HIDDEN, f"{call.tool} is not registered on this server"), "", False, False)
        return await gate.run_step(parent, specs[call.tool], call.args, tag=tag)

    return run


async def _no_ask(question: str, timeout_s: float) -> tuple[bool, str]:
    return False, "no guard question is wired"  # the wiring (K7-3) passes asyncguard's confirm


# A row of kind stop in n3ds_catch_log's body is "{n} stop: {kind}: signal {s}" (gdb/tools.py log_body, gdb/catch.py add("stop", ...)). Every
# caught launch logs its own entry stop, and an interrupt or a breakpoint hit logs one too: only these kinds are a crash (FAULT_SIGNALS,
# an svcBreak, or a stop the catch cannot name).
_HALTED_OVERRIDE = "the app is halted"  # the stopped order's override_clear when the kill did not end OK (PLAN 4.7.1 v6)
_CRASH_ROW = re.compile(r"^(\d+) stop: (?:fault|svcbreak|other):")
_STOP_ROW = re.compile(r"^(\d+) stop:")

# PLAN 5.7 v6 try table: a try that ends this way means "not back yet, try again".
_STOP_KIND = re.compile(r"^\d+ stop: (\w+):", re.MULTILINE)  # a stop row of n3ds_catch_log's body: the kind after "stop: "
_LET_RUN = {"svcbreak": "n3ds_continue", "interrupt": "n3ds_continue", "breakpoint": "n3ds_step_over_break"}  # the kinds that can run on (DETACHABLE_STOPS)
_FAULT_TEXT = ("the caught app is stopped on a fault and cannot be continued: hold the power button to restart the console "
               "(n3ds_reboot is refused while the catch lives)")
_TRY_AGAIN = frozenset({(ResultClass.REFUSED, Reason.LINK_UNREACHABLE), (ResultClass.REFUSED, Reason.NO_GO), (ResultClass.FAILED, Reason.LINK_LOST)})


StateCheck = Callable[[], "tuple[Reason, str] | None"]  # local state only: (reason, text) when an input step must not go ahead


@dataclass(frozen=True)
class Pins:
    """PLAN 4.4: the files pinned at ``n3ds_recipe_start``. ``cia`` maps the resolved ``.cia`` path to its ``(sha256, sha1)``,
    ``templates`` maps a template name to its sha256 and ``step_paths`` the paths each reset or threedsx step pinned. ``cia_now`` and ``template_now`` re-hash the file right now and return the
    sha256, or ``None`` when it is missing or unreadable (the wiring passes real hashers; a test passes fakes)."""

    cia: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    templates: Mapping[str, str] = field(default_factory=dict)
    cia_now: Callable[[str], str | None] = lambda path: None
    template_now: Callable[[str], str | None] = lambda name: None
    step_paths: Mapping[int, tuple[str, ...]] = field(default_factory=dict)  # the paths a reset or threedsx step pinned, by step index


def hash_file(path: str, cap: int = 1 << 30) -> tuple[str, str] | None:
    """``(sha256, sha1)`` of a regular file, or ``None`` when it cannot be read as one (never through a link)."""
    try:
        data = read_regular(Path(path), cap)
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest(), hashlib.sha1(data).hexdigest()  # noqa: S324 - the install's identity checksum


@dataclass(frozen=True)
class StoreHooks:
    """``RunStore`` bound for a recipe run: ``open_run`` for ``start_run``, ``end_run`` and ``pass_refusal`` for ``Runner.end``."""

    open_run: Callable[[], object]
    end_run: Callable[[Verdict, str], object]
    pass_refusal: Callable[[], str | None]


def _end_and_clear(store: Any, verdict: Verdict, note: str, latched: str | None) -> object:
    """``RunStore.end`` for the recipe's run, then the K15 yes flags go too (best effort, as ``n3ds_run_end`` does)."""
    info = store.end(verdict, note, latched=latched, owner="recipe")
    clear_flags()
    return info


def store_hooks(store: Any, label: str, latched: Callable[[], str | None]) -> StoreHooks:
    """Bind a ``RunStore`` with ``owner="recipe"`` (a plain ``n3ds_run_end`` cannot close it; PLAN 5.8). ``latched`` is the live latch."""
    return StoreHooks(
        lambda: store.start(label, owner="recipe"),
        lambda verdict, note: _end_and_clear(store, verdict, note, latched()),
        lambda: store.pass_refusal(latched()),
    )


# ---------------------------------------------------------------------------------------------- the runner
class Runner:
    def __init__(
        self,
        plan: Plan,
        *,
        run_id: str,
        executor: Executor,
        taint: TaintWatch,
        digest_now: Callable[[], str],
        catch_state: Callable[[], Awaitable[CatchState]],
        left_on: Callable[[], Sequence[str]],
        overrides_left: Callable[[], Sequence[str]],
        state_check: StateCheck,
        ledger_tags: Callable[[], Sequence[str]],
        emulator: bool,
        clock: Callable[[], float] = time.monotonic,
        max_run_s: float = RECIPE_RUN_MAX_S,
        record_sink: Callable[[StepRecord], None] | None = None,
        ask: Asker = _no_ask,
        sleep: Sleeper = anyio.sleep,
        console_id: str = "console",
        process_name: str | None = None,
        wall: Callable[[], float] = time.time,
        folder: Path | str | None = None,
        meta: Mapping[str, Any] | None = None,
        integrity: Callable[[], Mapping[str, Any]] | None = None,
        results_context: Callable[[], ResultsContext] | None = None,
        pins: Pins | None = None,
        log_cap: int = LOG_CAP_BYTES,
        finally_check: Callable[[PlannedStep], str | None] | None = None,
        build_input: str | None = None,
        touch_catch: Callable[[], bool] | None = None,
    ) -> None:
        self.build_input = build_input  # PLAN 4.3: the run input named by [build] input (the build the run must see); None when the recipe names none
        self.build_seen: list[dict[str, str]] = []  # every in-span build observation: {step, source, id}
        self.build_before: list[dict[str, str]] = []  # observations before the keyed span ("before the install"): recorded, never compared
        self.build_bad = False  # an in-span observation disagreed or was unreadable (BUILD_MISMATCH)
        keyed = plan.recipe.steps[plan.recipe.keyed_from :]
        self._span_from = keyed[0].index if keyed else 0  # the keyed span starts at the last install step (else the whole run)
        self.folder = Path(folder) if folder is not None else None  # the run folder: evidence is written only when it is given
        self.meta = dict(meta or {})  # recipe, revision, recipe_sha256, build_id, proven_by, not_checked, weak, flag_changes, observations
        self._integrity, self._results_ctx = integrity, results_context
        self.pins, self._state_check, self.log_cap = pins, state_check, log_cap
        self._finally_check = finally_check  # PLAN 4.7: after a manifest change, why a finally step no longer validates (None: it does)
        self._crash_since = 0  # the highest stop row the catch leg has read in this catch session (rows at or below it are not read again)
        self._catch_sent = False  # PLAN 4.7.1 v4: a catch or catch launch sent state and no OK catch_end or close followed
        self._override_sent = False  # PLAN 4.7.1 v4: an override step sent state
        self.marks: dict[str, predicates.Mark] = {}  # the log marks of this run (PLAN 4.9)
        self.lost: list[str] = []  # step records that could not be written (the summary names them)
        self._left_cb, self._overrides_cb, self._wall = left_on, overrides_left, wall
        self.windows: list[dict[str, Any]] = []  # PLAN 4.8: each window's label, monotonic and wall start and end, quiet seconds
        self._ask, self._sleep, self.console_id, self.process_name = ask, sleep, console_id, process_name
        self.plan = plan
        self.run_id = run_id
        self._exec = executor
        self.watch = taint
        self._clock = clock
        self._started = clock()
        self.max_run_s = max_run_s
        self._digest_now = digest_now
        self._ledger_tags = ledger_tags  # the effects ledger's tags for this console (NOT_OUR_BUILD): read at the end
        self.tags: set[Tag] = {Tag.EMULATOR} if emulator else set()
        self._ledger: list[str] = []
        self._catch_state = catch_state
        self._sink = record_sink
        self.tracker = AppTracker()
        self.state: Literal["open", "closing", "ended"] = "open"
        self.cursor = 0  # the next main segment
        self.stop: Stop | None = None
        self.records: list[StepRecord] = []
        self.finally_done = False
        self.unproven: list[str] = []  # why the run cannot PASS although no stop rule fired (a finally step skipped or failed)
        self.soft_failed: list[str] = []  # rule 3: observations that failed with on_fail = "continue"
        self.latched: str | None = None
        self._close_asked = False  # LF-CLOSE FIX1: the person is asked to close the app from HOME at most once per run
        self._keeper = False  # the last lease read found a keeper: there is nobody to ask
        self._touch_catch = touch_catch  # K23 (rev2 B1): the run's own live catch is touched at the end of each repeat pass
        self._repeat_t0: float | None = None  # monotonic start of pass 0; pass k's mark is this + k * every_s
        self._pass_log: list[dict[str, Any]] = []  # one entry per pass that ran (written to recipe/soak-passes.jsonl)
        self._pass_bytes = b""
        self._pass_ids: set[str] = set()  # ids of the body occurrences: results.json carries one repeat entry for them

    # ---- the call ------------------------------------------------------------------------------------------
    async def next(self, parent: GateSession) -> NextOutcome:
        """One main step or one whole timed window (PLAN 5.5 v5), then the finally when the run stops or the list ends."""
        if self.state == "closing":
            return self._refuse(Reason.BUSY, "n3ds_recipe_end is running")
        if self.stop is not None or self.cursor >= self.plan.segments:
            return self._refuse(Reason.INTERNAL, self._after_stop_text())
        new: list[StepRecord] = []
        try:
            await self._boundary(parent, new)
            if self.stop is None:
                await self._main_segment(parent, new)
            if self.stop is None:
                self._taint_stop()  # once more after the segment's last step, before verdict_pending is read (review 2 m17)
            if self.stop is not None or self.cursor >= self.plan.segments:
                await self._finally(parent, new)
        except anyio.get_cancelled_exc_class():
            if self.stop is None or self.stop.run_finally:
                self.stop = Stop(7, "n3ds_recipe_next was cancelled", "UNPROVEN", Reason.CANCELLED, run_finally=False)
            raise
        return self._outcome(new)

    def _after_stop_text(self) -> str:
        if self.stop is not None:
            return f"the run stopped (rule {self.stop.rule}: {self.stop.text}); call n3ds_recipe_end"
        return "every step has run; call n3ds_recipe_end"

    @staticmethod
    def _refuse_outcome(reason: Reason, text: str, stop: Stop | None = None) -> NextOutcome:
        return NextOutcome(ResultClass.REFUSED, reason, text, (), stop, False)

    def _refuse(self, reason: Reason, text: str) -> NextOutcome:
        return self._refuse_outcome(reason, text, self.stop)

    # ---- boundary checks (PLAN 5.5 points 1, 2 and the run deadline) ---------------------------------------------
    async def _boundary(self, parent: GateSession, new: list[StepRecord]) -> None:
        self._taint_stop()
        if self.stop is None and self._digest_now() != self.plan.digest:
            self.stop = Stop(5, "the manifest changed during the run", "UNPROVEN", Reason.RECIPE_MISMATCH)
        if self.stop is None and self._clock() - self._started > self.max_run_s:
            self.stop = Stop(6, f"the run is older than max_run_s ({self.max_run_s:.0f} s)", "UNPROVEN", Reason.DEADLINE)

    def _taint_stop(self) -> None:
        if self.stop is not None:
            return
        found = self.watch.taint()
        if found is not None:
            self.stop = Stop(5, found.text, "UNPROVEN", Reason.RECIPE_TAINTED, run_finally=not found.no_finally)

    # ---- the main segment ------------------------------------------------------------------------------------------
    async def _main_segment(self, parent: GateSession, new: list[StepRecord]) -> None:
        rep = self.plan.repeat
        k = rep.pass_of(self.cursor) if rep is not None else None
        wait, late = self._pass_timing(rep, k) if rep is not None and k is not None else (0.0, False)
        items = self.plan.segment_steps(self.cursor)
        reserve = self.plan.finally_budget_s
        need = sum(p.budget_s for p in items) + reserve + RECIPE_BOUNDARY_MARGIN_S
        status = await parent.recheck(reserve + FINALLY_LEASE_MARGIN_S)  # raises Refused when not even the finally fits
        self._keeper = getattr(status, "unattended", False)
        lease = _lease_of(status)
        if lease < need + wait:  # K23 S4: the lease is read before the sleep, so a short one stops here and the finally runs in this call
            self._lease_short(new, items, lease, need + wait, k)
            return
        if wait > 0:
            await self._sleep(wait)  # K23: the call for pass k sleeps to its mark first
            await self._boundary(parent, new)  # the taint, the digest and max_run_s are read again after the sleep
            if self.stop is not None:
                return
            status = await parent.recheck(reserve + FINALLY_LEASE_MARGIN_S)
            self._keeper = getattr(status, "unattended", False)
            lease = _lease_of(status)
            if lease < need:
                self._lease_short(new, items, lease, need, k)
                return
        self.cursor += 1
        if k is not None:
            await self._run_pass(parent, items, new, k, late)
            return
        await self._run_window(parent, items, new)

    def _lease_short(self, new: list[StepRecord], items: tuple[PlannedStep, ...], lease: float, need: float, k: int | None) -> None:
        first = items[0]
        text = f"the lease has {lease:.0f} s, the step needs {need:.0f} s; the finally ran alone"
        if k is not None:
            self._pass_ids.add(first.step.id)  # the refused pass step belongs to the repeat entry, as its passes do
        self._record(new, StepRecord(first.step.index, first.step.id, first.step.do, False, ResultClass.REFUSED, Reason.LEASE_SHORT, text))
        self.stop = Stop(4, text, "UNPROVEN", Reason.LEASE_SHORT)

    def _pass_timing(self, rep: Any, k: int) -> tuple[float, bool]:
        """K23 (A6): the seconds to sleep to pass ``k``'s mark (``start + k * every_s``, at most ``every_s``, never negative) and whether the
        pass starts after its mark (late). The marks are absolute, so a late pass never moves the next one."""
        now = self._clock()
        if self._repeat_t0 is None:
            self._repeat_t0 = now
        mark = self._repeat_t0 + k * rep.every_s
        return max(min(float(rep.every_s), mark - now), 0.0), k > 0 and now > mark

    async def _run_pass(self, parent: GateSession, items: tuple[PlannedStep, ...], new: list[StepRecord], k: int, late: bool) -> None:
        """One pass of the repeat block: its steps through the usual main-step path (so every stop rule holds), then its line in
        ``soak-passes.jsonl`` and a touch of the run's own live catch (rev2 B1)."""
        first = len(new)
        for item in items:
            if self.stop is not None:
                break
            self._pass_ids.add(item.step.id)
            await self._run_main_step(parent, item, new)
        entry = soak_pass_entry(k, late, self._clock() - (self._repeat_t0 or 0.0), new[first:], self.plan.repeat.times if self.plan.repeat else 0, self.folder)
        self._pass_log.append(entry)
        self._write_passes()
        if self._touch_catch is not None and self.stop is None:  # a run that stopped holds no catch worth keeping (N7)
            try:
                self._touch_catch()
            except Exception:  # noqa: BLE001 - a touch that fails must not end the run; the catch's own state decides later
                pass

    def _write_passes(self) -> None:
        """Rewrite ``recipe/soak-passes.jsonl`` (whole, 0600) after each pass; a write that fails is named in the summary."""
        if self.folder is None:
            return
        self._pass_bytes += evidence.jsonl_line(self._pass_log[-1])
        try:
            run_evidence.write_evidence(run_evidence.evidence_path(self.folder, evidence.FOLDER, evidence.SOAK_PASSES), self._pass_bytes)
        except Exception as exc:  # noqa: BLE001
            self.lost.append(f"{evidence.SOAK_PASSES} ({type(exc).__name__})")

    def repeat_summary(self) -> dict[str, Any] | None:
        """The ``repeat`` block of the summary: counts only, and the two soak files' hashes when they exist."""
        rep = self.plan.repeat
        if rep is None:
            return None
        ran = len(self._pass_log)
        doc: dict[str, Any] = {"times": rep.times, "every_s": rep.every_s, "passes": ran, "late": sum(1 for e in self._pass_log if e["late"]),
                               "missed": rep.times - ran, "files": {}}  # fmt: skip
        if self.folder is not None:
            for name in (evidence.SOAK_PASSES, evidence.SOAK_SUMMARY):
                path = self.folder / evidence.FOLDER / name
                if path.is_file():
                    doc["files"][name] = evidence.sha256_hex(path.read_bytes())
        return doc

    async def _run_window(self, parent: GateSession, items: tuple[PlannedStep, ...], new: list[StepRecord]) -> None:
        """One segment: a single step, or a whole timed window (PLAN 4.8 v5, v6). A window checks for a live catch (nothing sent),
        sends the planned ``n3ds_quiet(seconds)`` before its first step and ``n3ds_quiet(0)`` after its last, and times itself. A step
        failure stops the run by the usual rules, and the close is still sent unless the run is latched or tainted into no finally."""
        first, last = items[0], items[-1]
        windowed = first.step.timed is not None and bool(first.calls) and first.calls[0].tool == QUIET_TOOL and last.calls[-1].tool == QUIET_TOOL
        if not windowed:
            for item in items:
                if self.stop is not None:
                    return
                if self.watch.taint() is not None and item is not items[0]:
                    self._taint_stop()  # taint inside a window stops at the next step
                    return
                await self._run_main_step(parent, item, new)
            return
        state = await self._catch_state()  # check 1 of the open: the tracker and catch_check() (nothing sent)
        if state != "none":
            reason = Reason.CATCH_STOPPED if state == "stopped" else Reason.CATCH_LIVE
            text = "a catch is live: end it before a timed window (n3ds_quiet is refused under a catch)" if state == "running" else "a stopped catch is live: collect it with n3ds_catch_log, then end it"
            step = first.step
            record = StepRecord(step.index, f"{step.id}:open", step.do, False, ResultClass.REFUSED, reason, text)
            self._record(new, record)
            self.stop = Stop(4, f"{step.id} was refused: {text}", "UNPROVEN", reason)
            return
        opening, closing = first.calls[0], last.calls[-1]
        label = str(first.step.timed)
        began, wall_began = self._clock(), self._wall()
        quiet_s = int(opening.args.get("seconds", 0))
        cls, reason, text, _data, cid = await self._child(parent, first, 0, opening)
        open_record = StepRecord(first.step.index, f"{first.step.id}:open", first.step.do, False, cls, reason, text, sent_state=cls is not ResultClass.REFUSED, call_ids=(cid,))
        self._record(new, open_record)
        self.tags.add(Tag.CATCH_OFF_TIMING)
        if cls is not ResultClass.OK:
            self._after_main(first, open_record)  # REFUSED rule 4, FAILED rule 2, UNKNOWN rule 1
            if cls is ResultClass.FAILED and self.stop is not None and self.stop.run_finally:
                await self._close_window(parent, last, closing, new, label, began, wall_began, quiet_s, opened=True)
            return
        for item in items:
            if self.stop is not None:
                break
            if self.watch.taint() is not None and item is not first:
                self._taint_stop()
                break
            calls = item.calls
            if item is first:
                calls = calls[1:]
            if item is last:
                calls = calls[:-1]
            await self._run_main_step(parent, item, new, calls)
        if self.stop is not None and not self.stop.run_finally:
            self._note_window(label, began, wall_began, quiet_s, closed=False)
            return
        await self._close_window(parent, last, closing, new, label, began, wall_began, quiet_s, opened=True)

    async def _close_window(self, parent: GateSession, last: PlannedStep, closing: PlannedCall, new: list[StepRecord], label: str, began: float,
                            wall_began: float, quiet_s: int, *, opened: bool) -> None:
        """``n3ds_quiet(0)``. UNKNOWN is rule 1 (latched, no finally); REFUSED or FAILED is UNPROVEN "window not closed" and the
        finally still runs; a REFUSED close (nothing sent) is tried once more."""
        step = last.step
        number = len(last.calls) - 1
        cls, reason, text, _data, cid = await self._child(parent, last, number, closing)
        if cls is ResultClass.REFUSED:
            cls, reason, text, _data, cid = await self._child(parent, last, number, closing, retry=True)
        self._record(new, StepRecord(step.index, f"{step.id}:close", step.do, False, cls, reason, text, sent_state=cls is not ResultClass.REFUSED, call_ids=(cid,)))
        elapsed = self._clock() - began
        self._note_window(label, began, wall_began, quiet_s, closed=cls is ResultClass.OK)
        if cls is ResultClass.UNKNOWN or reason is Reason.CANCELLED:
            rule = 7 if reason is Reason.CANCELLED else 1
            self.stop = Stop(rule, f"{step.id}: the window's close ended UNKNOWN: {text}", "UNPROVEN", reason, run_finally=False)
        elif cls is not ResultClass.OK:
            self.unproven.append(f"window {label!r} not closed: {cls.name} {text}")
        elif elapsed > quiet_s:  # the window's own time: the quiet lapsed before the close, so the window was not quiet throughout
            self.unproven.append(f"window {label!r} ran {elapsed:.0f} s, longer than its {quiet_s} s of quiet")

    def _note_window(self, label: str, began: float, wall_began: float, quiet_s: int, *, closed: bool) -> None:
        self.windows.append({"label": label, "start": began, "end": self._clock(), "wall_start": wall_began, "wall_end": self._wall(), "quiet_s": quiet_s, "closed": closed})

    async def _run_main_step(self, parent: GateSession, item: PlannedStep, new: list[StepRecord], calls: tuple[PlannedCall, ...] | None = None) -> None:
        step = item.step
        if item.skipped:
            self._record(new, StepRecord(step.index, step.id, step.do, False, ResultClass.OK, skipped=item.skipped))
            return
        refusal = self._precondition(item)
        if refusal is not None:
            self._record(new, refusal)
            self.stop = Stop(4, refusal.text, "UNPROVEN", refusal.reason)
            return
        left = parent.time_left_s()
        if left < item.budget_s + self.plan.finally_budget_s:
            text = f"the time check: {left:.0f} s left, the step needs {item.budget_s:.0f} s plus the {self.plan.finally_budget_s:.0f} s finally reserve"
            self._record(new, StepRecord(step.index, step.id, step.do, False, ResultClass.REFUSED, Reason.DEADLINE, text))
            self.stop = Stop(4, text, "UNPROVEN", Reason.DEADLINE)
            return
        record = await self._execute(parent, item, calls=calls)
        self._record(new, record)
        self._after_main(item, record)

    def _precondition(self, item: PlannedStep) -> StepRecord | None:
        """PLAN 5.5 points 3 to 5; ``None`` means the step may go ahead. Nothing here sends.

        Point 3: before an ``act`` or ``irreversible`` step the wiring's ``state_check`` (local state: the latch, the guard) may refuse.
        Point 4: before an ``install`` the CIA is hashed again, before an ``expect_screen`` its template; a change or a missing file is
        REFUSED ``RECIPE_MISMATCH``. Point 5: the held-log rule."""
        step = item.step

        def refuse(reason: Reason, text: str) -> StepRecord:
            return StepRecord(step.index, step.id, step.do, False, ResultClass.REFUSED, reason, text)

        if step.type.kind in ("act", "irreversible") and (state := self._state_check()) is not None:
            return refuse(state[0], state[1])
        if self.pins is not None:
            pins = self.pins
            if step.do == "install":
                for call in item.calls:
                    path = str(call.args.get("path", ""))
                    if path not in pins.cia or pins.cia_now(path) != pins.cia[path][0]:  # an unpinned path fails closed too
                        return refuse(Reason.RECIPE_MISMATCH, "the CIA changed since recipe_start")
            elif step.do in ("reset", "threedsx"):
                paths = pins.step_paths.get(step.index, ())
                if not paths or any(path not in pins.cia or pins.cia_now(path) != pins.cia[path][0] for path in paths):  # unpinned fails closed
                    what = "the reset profile" if step.do == "reset" else "the .3dsx"
                    return refuse(Reason.RECIPE_MISMATCH, f"{what} changed since recipe_start")
            elif step.do == "expect_screen":
                name = str(step.params.get("template", ""))
                if name not in pins.templates or pins.template_now(name) != pins.templates[name]:
                    return refuse(Reason.RECIPE_MISMATCH, "the template changed since recipe_start")
        if step.type.held:
            path = step.params.get("log")
            why = self.tracker.held_refusal(path if isinstance(path, str) else None, flag_on=self.plan.held_rule == "reported")
            if why:
                return refuse(Reason.LOG_HELD, why)
        return None

    async def _execute(self, parent: GateSession, item: PlannedStep, *, calls: tuple[PlannedCall, ...] | None = None) -> StepRecord:
        """Call each planned call once, in order, through the executor. The first call that is not OK ends the step (the rest are
        not sent); the step's class is that call's class. The tracker is updated from the step's own result (PLAN 5.5 point 8)."""
        step = item.step
        if step.do == "ask_human":
            return await self._ask_human(parent, item)
        if step.do == "crash_check" and calls is None:
            return await self._crash_check(parent, item)
        if step.do == "close":
            return await self._close(parent, item, calls)
        return await self._run_calls(parent, item, calls)

    async def _run_calls(self, parent: GateSession, item: PlannedStep, calls: tuple[PlannedCall, ...] | None) -> StepRecord:
        """The generic body of ``_execute``: every planned call once, the first that is not OK ends the step."""
        step = item.step
        todo = item.calls if calls is None else calls
        if step.do == "soak_summary" and self.folder is not None:  # K23: the tool reads this run's own folder
            todo = tuple(dataclasses.replace(c, args={**c.args, "run": self.folder.name}) for c in todo)
        if step.do == "net_fixture" and self.folder is not None:  # B5: the put sends this run's own address file, by its full path
            local = str(self.folder / NET_LOCAL)
            todo = tuple(dataclasses.replace(c, args={**c.args, "local": local}) if c.tool == "n3ds_put" else c for c in todo)
        ids: list[str] = []
        cls, reason, text, data = ResultClass.OK, None, "", {}
        results: list[Mapping[str, Any]] = []
        for number, call in enumerate(todo):
            parent.at_boundary = False
            tag = StepTag(self.run_id, step.index, step.id, number, step.final, acts(step.do))
            outcome = await self._exec(parent, call, tag)
            ids.append(outcome.call_id)
            res = outcome.result
            data = dict(res.data)
            if outcome.record_failed:
                cls, reason, text = ResultClass.UNKNOWN, res.reason or Reason.INTERNAL, "the step's transcript line could not be written"
                break
            if outcome.cancelled:
                cls, reason, text = res.cls, Reason.CANCELLED, res.text
                break
            if res.cls is not ResultClass.OK:
                cls, reason, text = res.cls, res.reason, res.text
                break
            text = res.text
            results.append(dict(res.data))
            if step.do == "mark" and number == 0 and res.data.get("exists") is False:
                break  # a missing log: the mark is size 0, and there is nothing to get
        listed = self._process_listed(step.do, cls, data)
        if cls is ResultClass.OK:
            cls, reason, text, data = self._evaluate(step, results, text, data)
        if cls is ResultClass.OK and step.do == "hang":
            cls, reason, text, data = self._hang_expect(step, text, data)
        if cls is ResultClass.OK and step.do in ("mark", "expect_log"):
            cls, reason, text, data = self._log_check(step, todo[-1], results, text, data)
        if cls is ResultClass.OK and step.do == "install":
            cls, reason, text, data = self._delivered(todo[-1], text, data)
        if cls is ResultClass.OK and step.do == "reset":
            cls, reason, text, data = self._delivered_reset(text, data)
        if cls is ResultClass.OK and step.do == "threedsx":
            cls, reason, text, data = self._delivered_3dsx(todo[-1], text, data)
        if cls is ResultClass.OK and (step.do in ("launch", "build") or (step.do == "expect_probe" and step.params.get("what") == "status")):
            cls, reason, text, data = self._observe_build(step, todo, results, text, data)
        if cls is ResultClass.OK and step.do == "audio" and step.params.get("input") == "link" and todo[-1].tool == "n3ds_audio_capture":
            cls, reason, text, data = self._link_sound(step, text, data)
        sent = step_sent_state(cls, acts=acts(step.do), played=step.do in INPUT_STEPS, marked=False)
        self.tracker.after(step.do, cls.name, sent, process_listed=listed, killed=bool(data.get("killed")))
        self._note_sent(step, cls, sent)
        return StepRecord(step.index, step.id, step.do, step.final, cls, reason, text, sent, call_ids=tuple(ids), data=data)

    @staticmethod
    def _hang_expect(step: Any, text: str, data: dict[str, Any]) -> tuple[ResultClass, Reason | None, str, dict[str, Any]]:
        """B2 (X6): an OK ``n3ds_hang_check`` whose ``hung`` answer differs from the step's ``expect`` (``hung`` | ``alive``) is FAILED
        ``EXPECT_FAILED``. An answer with no boolean ``hung`` never passes an ``expect``. Without ``expect`` the step is as before."""
        want = step.params.get("expect")
        if want is None:
            return ResultClass.OK, None, text, data
        hung = data.get("hung")
        got = "hung" if hung is True else "alive" if hung is False else "unclear"
        if got == want:
            return ResultClass.OK, None, text, data
        return ResultClass.FAILED, Reason.EXPECT_FAILED, f"{step.id}: expected the app {want}, the hang check found it {got}", data

    @staticmethod
    def _link_sound(step: Any, text: str, data: dict[str, Any]) -> tuple[ResultClass, Reason | None, str, dict[str, Any]]:
        """SOUND-WIFI-PLAN 4.3 (M4): an OK link clip whose coverage is under ``COVERAGE_PARTIAL`` (or names none), or whose gap check
        is inconclusive, is FAILED ``SOUND_PARTIAL``; the text names the link gaps and the clip stays as the step's evidence. The tool
        itself stays OK: only a recipe step that needs the whole clip fails."""
        coverage = data.get("coverage")
        if isinstance(coverage, bool) or not isinstance(coverage, (int, float)):
            why = "the link sound result named no coverage"
        elif coverage < COVERAGE_PARTIAL:
            why = f"coverage {coverage:.2f} is under {COVERAGE_PARTIAL:.2f}"
        elif data.get("gap_check") == "inconclusive":
            why = "the gap check is inconclusive (an audio gap touches a capture hole)"
        else:
            return ResultClass.OK, None, text, data
        gaps = str(data.get("link_gap_list_ms") or "")
        named = f"; link gaps (start+length ms): {gaps}" if gaps else "; no link gap was named"
        exited = data.get("exited_at_ms")
        if isinstance(exited, (int, float)) and not isinstance(exited, bool):  # R7: the app quitting is the usual cause of a short clip
            named += f"; the app exited at t = {exited / 1000:g} s"
        return ResultClass.FAILED, Reason.SOUND_PARTIAL, f"{step.id}: sound_partial: {why}{named}", data

    # ---- the build rule (PLAN 4.3, 5.5 point 8) ------------------------------------------------------------------------------
    def _observe_build(self, step: Any, todo: Sequence[PlannedCall], results: list[Mapping[str, Any]], text: str, data: dict[str, Any]) -> tuple[ResultClass, Reason | None, str, dict[str, Any]]:
        """One build observation from an OK ``launch``, ``build`` or ``expect_probe`` (status) result. An unreadable id of a ``build``
        step is FAILED ``BUILD_MISMATCH``. In the keyed span the id must equal the run input (``expect = "input"``) or the first one seen
        (``"any"``), else the step is FAILED ``BUILD_MISMATCH`` (read-only: the state is known). Before the span it is only recorded."""
        rule = self.plan.recipe.build
        outside = step.final or step.index < self._span_from
        source, value = step.do, None
        if step.do == "build":
            name = str(todo[0].args["names"][0]) if todo and todo[0].args.get("names") else ""
            try:
                value, why = predicates.build_id_from_peek(results[0]["values"][name])
            except (KeyError, IndexError, TypeError):
                value, why = None, "unreadable build id"
            if value is None:
                self.build_bad = True
                return ResultClass.FAILED, Reason.BUILD_MISMATCH, f"{step.id}: {why}", data
        else:
            for r in reversed(results):
                if r.get("build_id") not in (None, ""):
                    value = r["build_id"]
                    source = str(r.get("build_id_source") or step.do) if step.do == "launch" else "probe"
                    break
            if value is None:
                return ResultClass.OK, None, text, data  # this call did not report a build: nothing observed
            if not isinstance(value, str) or not predicates.BUILD_ID_RE.fullmatch(value):
                if rule.expect == "none" or outside:
                    return ResultClass.OK, None, text, data
                self.build_bad = True
                return ResultClass.FAILED, Reason.BUILD_MISMATCH, f"{step.id}: unreadable build id", data
        obs = {"step": step.id, "source": source, "id": value}
        if outside:
            self.build_before.append(obs)
            return ResultClass.OK, None, text, data
        expected = self.build_input if rule.expect == "input" else (self.build_seen[0]["id"] if self.build_seen else value)
        self.build_seen.append(obs)
        if rule.expect != "none" and value != expected:
            self.build_bad = True
            want = "no build input was given" if expected is None else (f"the run input {expected}" if rule.expect == "input" else f"the first observation {expected}")
            return ResultClass.FAILED, Reason.BUILD_MISMATCH, f"{step.id}: build {value} observed ({source}); expected {want}", {**data, "build_observed": obs}
        return ResultClass.OK, None, text, {**data, "build_observed": obs}

    @property
    def build_proven(self) -> bool:
        """PLAN 4.3, Q5: true only when the recipe names a build, every in-span observation agreed and there was at least one."""
        return self.plan.recipe.build.expect != "none" and bool(self.build_seen) and not self.build_bad

    def _note_sent(self, step: Any, cls: ResultClass, sent: bool) -> None:
        """The tracker's two finally facts (PLAN 4.7.1 v4): whether a catch may be live and whether an override sent state."""
        if sent and _schema.opens_catch(step, self.plan.recipe.catch):
            self._catch_sent = True
            self.tags.add(Tag.CATCH_ON)
            self._crash_since = 0  # a new catch session numbers its rows from 1
        elif cls is ResultClass.OK and step.do in ("catch_end", "close"):
            self._catch_sent = False
            self._crash_since = 0
        if sent and step.do == "override":
            self._override_sent = True
            self.tags.add(Tag.INPUTS_OVERRIDDEN)

    # ---- crash_check (PLAN 4.6.1 v6, S8) ---------------------------------------------------------------------------------
    async def _crash_check(self, parent: GateSession, item: PlannedStep) -> StepRecord:
        """One of two legs, chosen at run time from ``catch_state`` (the tracker and ``catch_check()``): with a live catch only the
        catch's own stop log (no packet); with none only ``n3ds_errf_check``. ``PlannedStep.crash_leg`` is the check-time guess and
        only a note here: the run-time state wins."""
        step = item.step
        state = await self._catch_state()
        leg = "catch" if state != "none" else "errf"
        call = item.calls[0] if leg == "catch" else item.calls[1]
        if leg == "catch":
            call = dataclasses.replace(call, args={**call.args, "since": self._crash_since})
        cls, reason, text, data, cid = await self._child(parent, item, 0, call)
        data = dict(data)
        if cls is ResultClass.OK and leg == "catch":
            lines = text.splitlines()
            stops = [ln for ln in lines if _CRASH_ROW.match(ln)]
            seen = [int(m.group(1)) for ln in lines if (m := _STOP_ROW.match(ln))]
            if seen:
                self._crash_since = max(self._crash_since, *seen)
            if stops:
                cls, reason, text = ResultClass.FAILED, Reason.EXPECT_FAILED, f"the app stopped: {stops[-1]}"
            else:
                text = f"{text}\nerrf not checked: a catch is live".strip()
        elif cls is ResultClass.OK and text.startswith("error screen"):
            cls, reason = ResultClass.FAILED, Reason.EXPECT_FAILED  # errf rebooted the console: no later console step runs
            data["h_only"] = True
        if item.crash_leg and item.crash_leg != leg:
            text += f" (leg chosen at run time: {leg}; the check-time guess was {item.crash_leg})"
        data["leg"] = leg
        sent = step_sent_state(cls, acts=leg == "errf", played=False, marked=False)
        self.tracker.after(step.do, cls.name, sent, errf_leg=leg == "errf")
        return StepRecord(step.index, step.id, step.do, step.final, cls, reason, text, sent, call_ids=(cid,), data=data)

    def _process_listed(self, do: str, cls: ResultClass, data: Mapping[str, Any]) -> bool | None:
        """For an OK ``processes``: whether the manifest's process name is in the list (Luma shortens names to 8 characters)."""
        if do != "processes" or cls is not ResultClass.OK or not self.process_name or not isinstance(data.get("processes"), list):
            return None
        want = process_key(self.process_name)
        return any(isinstance(p, Mapping) and process_key(str(p.get("name", ""))) == want for p in data["processes"])

    def _delivered(self, call: PlannedCall, text: str, data: dict[str, Any]) -> tuple[ResultClass, Reason | None, str, dict[str, Any]]:
        """PLAN 4.4: after an OK install, a delivered SHA-1 the result names must equal the pinned one, else FAILED ``RECIPE_MISMATCH``
        (FBI ended the action, so the state is known). A result that names none is not judged here."""
        pinned = self.pins.cia.get(str(call.args.get("path", ""))) if self.pins is not None else None
        delivered = data.get("cia_sha1")
        if pinned is not None and isinstance(delivered, str) and delivered != pinned[1]:
            return ResultClass.FAILED, Reason.RECIPE_MISMATCH, "a different CIA was delivered", data
        return ResultClass.OK, None, text, data

    def _delivered_reset(self, text: str, data: dict[str, Any]) -> tuple[ResultClass, Reason | None, str, dict[str, Any]]:
        """After an OK reset, the profile's app the result names must be the recipe's app, else FAILED ``RECIPE_MISMATCH`` (the reset ran)."""
        if data.get("app") != self.plan.recipe.app:
            return ResultClass.FAILED, Reason.RECIPE_MISMATCH, "the reset profile is for another app", data
        return ResultClass.OK, None, text, data

    def _delivered_3dsx(self, call: PlannedCall, text: str, data: dict[str, Any]) -> tuple[ResultClass, Reason | None, str, dict[str, Any]]:
        """After an OK threedsx, the sha256 of the bytes the tool sent, when it names one, must be the pinned file's, else FAILED
        ``RECIPE_MISMATCH``. A result that names none is not judged here."""
        pinned = self.pins.cia.get(str(call.args.get("local_file", ""))) if self.pins is not None else None
        sent = data.get("sha256")
        if pinned is not None and isinstance(sent, str) and sent != pinned[0]:
            return ResultClass.FAILED, Reason.RECIPE_MISMATCH, "a different .3dsx was sent", data
        return ResultClass.OK, None, text, data

    def _saved_bytes(self, data: Mapping[str, Any]) -> tuple[bytes | None, str]:
        """The bytes of the file ``n3ds_get`` saved in the run folder (``saved_to``): ``(bytes, "")`` or ``(None, why)``. The preview in
        the result is never read. Missing, unreadable, not a plain file, outside the run folder or over the pull's cap: no bytes."""
        saved = data.get("saved_to")
        if not isinstance(saved, str) or not saved:
            return None, "the pull saved no file to read the log from"
        path = Path(saved)
        if self.folder is not None:
            try:
                path.resolve().relative_to(self.folder.resolve())
            except (ValueError, OSError):
                return None, "the saved log is outside the run folder"
        try:
            return read_regular(path, self.log_cap), ""
        except OSError as exc:
            return None, f"the saved log could not be read ({exc.strerror or str(exc) or type(exc).__name__})"

    def _log_check(self, step: Any, call: PlannedCall, results: list[Mapping[str, Any]], text: str, data: dict[str, Any]) -> tuple[ResultClass, Reason | None, str, dict[str, Any]]:
        """``mark`` and ``expect_log`` (PLAN 4.9): the saved file's bytes, never the preview. Anything that cannot be read is FAILED
        ``EXPECT_FAILED``, never a pass."""
        path = str(call.args.get("path", ""))

        def bad(why: str) -> tuple[ResultClass, Reason | None, str, dict[str, Any]]:
            return ResultClass.FAILED, Reason.EXPECT_FAILED, f"{step.id}: {why}", data

        if step.do == "mark" and results and results[0].get("exists") is False:
            self.marks[path] = predicates.Mark(path, 0, predicates.sha1_hex(b""))
            return ResultClass.OK, None, f"{text} (the log does not exist yet; marked at 0 bytes)".strip(), data
        raw, why = self._saved_bytes(data)
        if raw is None:
            return bad(why)
        if step.do == "mark":
            self.marks[path] = predicates.Mark(path, len(raw), predicates.sha1_hex(raw), str(data.get("saved_to")))
            return ResultClass.OK, None, text, {**data, "mark": {"size": len(raw), "sha1": self.marks[path].sha1}}
        check = step.params.get("check")
        region = predicates.log_region(raw, str(step.params.get("since", "")), self.marks.get(path))
        res = predicates.check_log(check, region)
        data = {**data, "check": res.as_dict()}
        if res.ok:
            return ResultClass.OK, None, text, data
        return ResultClass.FAILED, Reason.EXPECT_FAILED, res.text or "the log check was false", data

    @staticmethod
    def _evaluate(step: Any, results: list[Mapping[str, Any]], text: str, data: dict[str, Any]) -> tuple[ResultClass, Reason | None, str, dict[str, Any]]:
        """The check of an OK ``expect_memory``, ``expect_probe`` or ``var`` (predicates.py). A false check is FAILED
        ``EXPECT_FAILED``; a result the check cannot read (a ``var`` with no integer ``value``) is FAILED with the reason in the
        text (never a pass by default)."""
        if step.do == "hold":
            return Runner._hold_samples(step, text, data)
        if step.do == "wait_value":
            return Runner._met_by_old_value(step, text, data)
        check = step.params.get("check")
        if step.do not in ("expect_memory", "expect_probe", "var") or not check:
            return ResultClass.OK, None, text, data
        try:
            if step.do == "expect_probe":
                res = predicates.check_probe(check, results[0])
            elif step.do == "var":
                value = results[0].get("value")
                if isinstance(value, bool) or not isinstance(value, int):
                    return ResultClass.FAILED, Reason.EXPECT_FAILED, f"{step.id}: the variable read gave no number to check", data
                res = predicates.check_memory(check, value)
            else:
                symbol = step.params["symbol"]
                first = predicates.peek_value(results[0], symbol)
                second = predicates.peek_value(results[1], symbol) if len(results) > 1 else None
                res = predicates.check_memory(check, first, second)
        except (KeyError, IndexError, TypeError) as exc:
            return ResultClass.FAILED, Reason.EXPECT_FAILED, f"the check could not read the result ({type(exc).__name__})", data
        data = {**data, "check": res.as_dict()}
        if res.ok:
            return ResultClass.OK, None, text, data
        return ResultClass.FAILED, Reason.EXPECT_FAILED, res.text, data

    @staticmethod
    def _hold_samples(step: Any, text: str, data: dict[str, Any]) -> tuple[ResultClass, Reason | None, str, dict[str, Any]]:
        """An OK ``n3ds_hold``: every asked sample was taken, inside the hold and without an error, also when the step has
        no ``check``; then the check."""
        rows = data.get("samples") or []

        def bad(why: str) -> tuple[ResultClass, Reason | None, str, dict[str, Any]]:
            return ResultClass.FAILED, Reason.EXPECT_FAILED, f"{step.id}: {why}", data

        asked = len(step.params.get("samples", ()))
        if len(rows) != asked:
            return bad(f"{asked} sample(s) asked, {len(rows)} answered")
        for row in rows:
            if row.get("error") or row.get("during") is not True:
                return bad(f"the sample at {row.get('ms')} ms failed: {row.get('error') or 'it was not wholly inside the hold'}")
            if row.get("kind") == "shot" and not row.get("file"):
                return bad(f"the sample at {row.get('ms')} ms failed: no picture file")
        if asked and data.get("timing") != "guard":  # counted from before the arming: "during" proves nothing then
            return bad("the sample times are estimated (the guard gave no start time), so none is proven inside the hold")
        check = step.params.get("check")
        if not check:
            return ResultClass.OK, None, text, data
        res = predicates.check_samples(check, rows)
        data = {**data, "check": res.as_dict()}
        return (ResultClass.OK, None, text, data) if res.ok else (ResultClass.FAILED, Reason.EXPECT_FAILED, f"{step.id}: {res.text}", data)

    @staticmethod
    def _met_by_old_value(step: Any, text: str, data: dict[str, Any]) -> tuple[ResultClass, Reason | None, str, dict[str, Any]]:
        """An OK ``n3ds_wait_value`` that was already true at its first read may predate the step before it: FAILED, unless the
        recipe says ``already_ok``. ``changed`` compares with the first read, so it cannot be met there."""
        if step.params.get("op", "eq") == "changed" or step.params.get("already_ok") or data.get("already") is False:
            return ResultClass.OK, None, text, data
        why = "the value was already there at the first read" if data.get("already") is True else "the answer does not say whether the value was already there"
        return ResultClass.FAILED, Reason.EXPECT_FAILED, f"{step.id}: {why}", data

    async def _ask_human(self, parent: GateSession, item: PlannedStep) -> StepRecord:
        """PLAN 5.7 v6: the step table (A1, A2, D1 to D8) and the try table. Every outcome sets the tracker to ``unknown`` (S4)
        and is absorbed once into the parent with ``absorb_class`` (the guard's confirm is no child)."""
        step = item.step
        self.tags.add(Tag.HUMAN_STEP)
        record = await self._ask_class(parent, item)
        parent.absorb_class(record.cls, record.reason or Reason.INTERNAL, acts=acts(step.do))
        self.tracker.after(step.do, record.cls.name, record.sent_state)
        return record

    def _ask_record(self, item: PlannedStep, cls: ResultClass, reason: Reason | None, text: str, *, sent: bool = False,
                    ids: tuple[str, ...] = (), **data: Any) -> StepRecord:
        s = item.step
        return StepRecord(s.index, s.id, s.do, s.final, cls, reason, text, sent, call_ids=ids, data=data)

    @staticmethod
    def _not_yes(yes: bool, why: str) -> tuple[Reason, str]:
        """The reason and text of an answer that is not a yes: a keeper's ``unattended`` is not a person's no."""
        if is_unattended(ConfirmResult(yes, why)):
            return Reason.NEEDS_HUMAN, NOBODY
        return Reason.HUMAN_NO, f"no answer of yes: {why}"

    async def _question(self, item: PlannedStep) -> tuple[bool, str]:
        params = item.step.params
        timeout = float(params.get("timeout_s", ASK_HUMAN_TIMEOUT_DEFAULT_S))
        try:
            return await self._ask(f"[{self.console_id}] {params.get('say', '')}", timeout)
        except Exception as exc:  # noqa: BLE001 - the guard failing is "unreachable", which is a no
            return False, f"the guard did not answer ({type(exc).__name__})"

    async def _child(self, parent: GateSession, item: PlannedStep, number: int, call: PlannedCall, *, retry: bool = False) -> tuple[ResultClass, Reason | None, str, dict[str, Any], str]:
        """One planned call of the step through the executor: ``(class, reason, text, data, call id)``."""
        step = item.step
        parent.at_boundary = False
        tag = StepTag(self.run_id, step.index, step.id, number, step.final, acts(step.do), retry=retry)
        outcome = await self._exec(parent, call, tag)
        res = outcome.result
        if outcome.record_failed:
            return ResultClass.UNKNOWN, res.reason or Reason.INTERNAL, "the step's transcript line could not be written", dict(res.data), outcome.call_id
        if outcome.cancelled:
            return res.cls, Reason.CANCELLED, res.text, dict(res.data), outcome.call_id
        return res.cls, res.reason, res.text, dict(res.data), outcome.call_id

    async def _ask_class(self, parent: GateSession, item: PlannedStep) -> StepRecord:
        step = item.step
        if self._keeper:  # before the catch end and the boot read: nothing is asked, nothing changes
            return self._ask_record(item, ResultClass.REFUSED, Reason.NEEDS_HUMAN, f"{NOBODY}; nothing was asked")
        if not step.params.get("drops_link", False):
            yes, why = await self._question(item)
            if yes:
                return self._ask_record(item, ResultClass.OK, None, "Guy answered yes")  # A1
            return self._ask_record(item, ResultClass.REFUSED, *self._not_yes(yes, why))  # A2
        state = await self._catch_state()
        if state == "stopped":  # D1: nothing sent, no question
            return self._ask_record(item, ResultClass.REFUSED, Reason.CATCH_STOPPED, "a stopped catch is collected first; nothing was asked")
        ids: list[str] = []
        sent_before = False
        number = 0
        if state == "running":  # the pre-question catch_end (calls[0]); a catch that is not live has none to end
            cls, reason, text, _data, cid = await self._child(parent, item, 0, item.calls[0])
            ids.append(cid)
            number = 1
            if cls is not ResultClass.OK:  # D2: the child's class
                return self._ask_record(item, cls, reason, text, sent=cls is not ResultClass.REFUSED, ids=tuple(ids))
            sent_before = True
            self.tags.add(Tag.CATCH_OFF_RADIO)  # a drops_link step ended the catch
        cls, reason, text, data, cid = await self._child(parent, item, number, item.calls[-1])  # the boot read (the last call, n3ds_preflight)
        ids.append(cid)
        number += 1
        if cls is not ResultClass.OK or not isinstance(data.get("boot_count"), int):
            if cls is ResultClass.OK:
                cls, reason, text = ResultClass.REFUSED, Reason.INTERNAL, "no boot count"
            if cls is ResultClass.REFUSED and sent_before:
                cls = ResultClass.FAILED  # state was sent by the catch_end
            return self._ask_record(item, cls, reason, text, sent=sent_before or cls is ResultClass.FAILED, ids=tuple(ids))
        boot = data["boot_count"]
        yes, why = await self._question(item)
        return await self._tries(parent, item, boot, yes, why, sent_before, number, ids)

    async def _tries(self, parent: GateSession, item: PlannedStep, boot: int, yes: bool, why: str, sent_before: bool, number: int, ids: list[str]) -> StepRecord:
        """PLAN 5.7 v6's try table: one ``n3ds_preflight`` every ``DROPS_LINK_TRY_EVERY_S`` while ``DROPS_LINK_WAIT_S`` is open."""
        began = self._clock()
        last = "no try ran"
        while True:
            cls, reason, text, data, cid = await self._child(parent, item, number, item.calls[-1], retry=True)
            number += 1
            ids.append(cid)
            last = f"try {number}: {cls.name} {reason.value if reason else ''} {text}".strip()
            if cls is ResultClass.OK and isinstance(data.get("boot_count"), int):
                return self._after_link_back(item, boot, data["boot_count"], yes, why, sent_before, ids, last)
            if (cls, reason) not in _TRY_AGAIN:  # D4: OK without a boot count, FAILED link_error, any other REFUSED, UNKNOWN
                return self._ask_record(item, ResultClass.UNKNOWN, Reason.LINK_UNSETTLED, f"the link-back try ended {last}", sent=True, ids=tuple(ids))
            if self._clock() - began + DROPS_LINK_TRY_EVERY_S >= DROPS_LINK_WAIT_S:  # D3: only "try again" results until the window closes
                return self._ask_record(item, ResultClass.FAILED, Reason.LINK_LOST, f"the link did not come back within {DROPS_LINK_WAIT_S:.0f} s ({last})",
                                        sent=True, ids=tuple(ids), h_only=True)
            await self._sleep(DROPS_LINK_TRY_EVERY_S)

    def _after_link_back(self, item: PlannedStep, before: int, after: int, yes: bool, why: str, sent_before: bool, ids: list[str], last: str) -> StepRecord:
        tup = tuple(ids)
        if after != before:  # D5: rebooted, the app is gone
            return self._ask_record(item, ResultClass.FAILED, Reason.LINK_DROPPED, f"boot count {before} became {after}; {last}", sent=True, ids=tup, h_only=True)
        if yes:  # D6
            return self._ask_record(item, ResultClass.OK, None, "Guy answered yes; the link is back", sent=sent_before, ids=tup)
        if sent_before:  # D8: the pre-question catch_end sent state, so the no is FAILED (B1)
            return self._ask_record(item, ResultClass.FAILED, *self._not_yes(yes, why), sent=True, ids=tup)
        return self._ask_record(item, ResultClass.REFUSED, *self._not_yes(yes, why), ids=tup)  # D7

    # ---- close: the person closes the app from HOME (LF-CLOSE FIX1 A and C) -------------------------------------------------------
    async def _close(self, parent: GateSession, item: PlannedStep, calls: tuple[PlannedCall, ...] | None) -> StepRecord:
        """``close`` asks ``n3ds_kill``, which since LF-CLOSE only reads the process list. Refused ``close_from_home`` with a catch live:
        end the catch first (a stopped one is let run on first), then ask again. Refused with no catch: ask the person once, then once more."""
        first = await self._run_calls(parent, item, calls)
        if first.cls is not ResultClass.REFUSED or first.reason is not Reason.CLOSE_FROM_HOME:
            return first
        state = await self._catch_state()
        if state != "none":
            ended = await self._release_catch(parent, item, state)
            if ended is not None:  # the catch could not be ended: say so, the app may still run
                return ended
            again = await self._run_calls(parent, item, calls)
            if again.cls is not ResultClass.REFUSED or again.reason is not Reason.CLOSE_FROM_HOME:
                return dataclasses.replace(again, sent_state=True)
            first = dataclasses.replace(again, sent_state=True)
        return await self._close_by_hand(parent, item, first, calls)

    async def _close_by_hand(self, parent: GateSession, item: PlannedStep, first: StepRecord, calls: tuple[PlannedCall, ...] | None) -> StepRecord:
        """Ask once per run (guard confirm, the shared sentence), then run the close once more. Yes and gone is OK; anything else keeps the
        refusal (UNPROVEN) and names the hand steps. In the finally the question is asked only when it fits the time left."""
        def unproven(why: str) -> StepRecord:
            return dataclasses.replace(first, text=f"{first.text}; {why}: {APP_MAY_STILL_RUN_TEXT}")

        if self._close_asked:
            return unproven("the person was already asked once in this run")
        if self._keeper:
            return unproven(NOBODY)
        call_s = sum(c.budget_s for c in item.calls)
        timeout = CLOSE_ASK_TIMEOUT_S
        reserve = 0.0 if item.step.final else self.plan.finally_budget_s
        if parent.time_left_s() < call_s + timeout + ASK_HUMAN_REPLY_MARGIN_S + reserve:
            return unproven("there is no time left to ask")
        self._close_asked = True
        self.tags.add(Tag.HUMAN_STEP)
        try:
            yes, why = await self._ask(f"[{self.console_id}] {CLOSE_FROM_HOME_TEXT}. Answer yes when the app is closed.", timeout)
        except Exception as exc:  # noqa: BLE001 - the guard failing is "unreachable", which is a no
            yes, why = False, f"the guard did not answer ({type(exc).__name__})"
        parent.absorb_class(ResultClass.OK if yes else ResultClass.REFUSED, Reason.HUMAN_NO, acts=False)
        if not yes:
            return unproven(NOBODY if is_unattended(ConfirmResult(yes, why)) else f"no yes from the person ({why})")
        second = await self._run_calls(parent, item, calls)
        if second.cls is ResultClass.REFUSED and second.reason is Reason.CLOSE_FROM_HOME:
            return dataclasses.replace(second, text=f"{second.text}; still listed after the yes: {APP_MAY_STILL_RUN_TEXT}")
        return second

    async def _release_catch(self, parent: GateSession, item: PlannedStep, state: str) -> StepRecord | None:
        """End the run's catch with a plain ``catch_end`` (no kill). A stopped catch is let run on first: ``n3ds_continue`` (svcBreak,
        interrupt) or ``n3ds_step_over_break`` (our own breakpoint); a fault stop is not continued. ``None`` when the catch is ended, else the
        record that says why not (the app may still run, with what the person can do)."""
        step = item.step
        budget = max(c.budget_s for c in item.calls)
        number = len(item.calls)
        ids: list[str] = []
        sent = False

        def stuck(cls: ResultClass, reason: Reason | None, text: str) -> StepRecord:
            return StepRecord(step.index, step.id, step.do, step.final, cls, reason, text, sent, call_ids=tuple(ids))

        async def leg(tool: str, args: dict[str, Any]) -> tuple[ResultClass, Reason | None, str]:
            nonlocal number
            cls, reason, text, _data, cid = await self._child(parent, item, number, PlannedCall(tool, args, budget))
            number += 1
            ids.append(cid)
            return cls, reason, text

        if state == "stopped":
            cls, reason, text = await leg("n3ds_catch_log", {"kind": "stops", "tail": 5})
            if cls is not ResultClass.OK:
                return stuck(cls, reason, f"{text}; {APP_MAY_STILL_RUN_TEXT}")
            kinds = _STOP_KIND.findall(text)
            tool = _LET_RUN.get(kinds[-1]) if kinds else None
            if tool is None:
                return stuck(ResultClass.REFUSED, Reason.CLOSE_FROM_HOME, f"{_FAULT_TEXT}; {APP_MAY_STILL_RUN_TEXT}")
            cls, reason, text = await leg(tool, {})
            if cls is not ResultClass.OK:
                return stuck(cls, reason, f"the stopped app could not be let run ({text}); {APP_MAY_STILL_RUN_TEXT}")
            sent = True
        cls, reason, text = await leg(CATCH_END_TOOL, {"kill_if_stopped": False})
        if cls is not ResultClass.OK:
            return stuck(cls, reason, f"{text}; {APP_MAY_STILL_RUN_TEXT}")
        self._catch_sent = False
        self._crash_since = 0
        return None

    async def _release_stopped_finally(self, parent: GateSession, item: PlannedStep) -> StepRecord:
        """The stopped order's ``catch_end`` with ``kill_if_stopped`` was refused ``close_from_home``: let the app run on and end the catch
        plainly instead; the finally's ``close`` then asks the person. OK with the catch ended, or the record that says why not."""
        why = await self._release_catch(parent, item, "stopped")
        if why is not None:
            return why
        self.tracker.after("catch_end", "OK", False)
        step = item.step
        return StepRecord(step.index, step.id, step.do, True, ResultClass.OK, None, "the stopped app was let run on and the catch ended; the app may still run", True)

    def _after_main(self, item: PlannedStep, record: StepRecord) -> None:
        """PLAN 5.7 rules 1 to 4 for a main step."""
        step = item.step
        if record.cls is ResultClass.OK:
            return
        if record.cls is ResultClass.UNKNOWN or (record.reason is Reason.CANCELLED):
            rule = 7 if record.reason is Reason.CANCELLED else 1
            self.stop = Stop(rule, f"{step.id} ended UNKNOWN: {record.text}", "UNPROVEN", record.reason, run_finally=False)
        elif record.cls is ResultClass.FAILED and step.do == "ask_human":
            # no check was false: the run is UNPROVEN, never FAIL (PLAN 5.7 v6); D3 and D5 run the finally's H steps only
            self.stop = Stop(2, f"{step.id} failed: {record.text}", "UNPROVEN", record.reason, h_only=bool(record.data.get("h_only")))
        elif record.cls is ResultClass.FAILED and record.data.get("h_only"):  # an error screen rebooted the console
            self.stop = Stop(2, f"{step.id} failed: {record.text}", "FAIL", record.reason, h_only=True)
        elif record.cls is ResultClass.FAILED:
            if step.on_fail == "continue" and step.type.observation:
                self.soft_failed.append(step.id)
            else:
                self.stop = Stop(2, f"{step.id} failed: {record.text}", "FAIL", record.reason)
        else:  # REFUSED
            self.stop = Stop(4, f"{step.id} was refused: {record.text}", "UNPROVEN", record.reason)

    def _record(self, new: list[StepRecord], record: StepRecord) -> None:
        """PLAN 5.5 point 9. A record that cannot be written makes the run UNPROVEN, by rule 1 (no finally)."""
        self.records.append(record)
        new.append(record)
        if self._sink is not None:
            try:
                self._sink(record)
            except Exception as exc:  # noqa: BLE001 - any write failure is rule 1
                self.lost.append(record.id)
                self.stop = Stop(1, f"the record of {record.id} could not be written ({type(exc).__name__})", "UNPROVEN", Reason.INTERNAL, run_finally=False)

    # ---- the finally ---------------------------------------------------------------------------------------------------
    async def _finally(self, parent: GateSession, new: list[StepRecord]) -> None:
        if self.finally_done:
            return
        self.finally_done = True
        if self.stop is not None and not self.stop.run_finally:
            return
        state = await self._catch_state()
        stopped = state == "stopped"
        ids = self.plan.finally_order_stopped if stopped else self.plan.finally_order
        by_id = {p.step.id: p for p in self.plan.final_steps}
        h_only = self.stop.h_only if self.stop is not None else False
        halted = ""
        kill: ResultClass | None = None  # the stopped order's catch_end (the kill): its class once it ran
        changed = self._digest_now is not None and self._finally_check is not None and self._digest_now() != self.plan.digest
        for sid in ids:
            item = by_id[sid]
            step = item.step
            why = halted or self._finally_skip(item, stopped=stopped, h_only=h_only, catch_live=state != "none", kill=kill)
            if not why and changed and (gone := self._finally_check(item)) is not None:  # type: ignore[misc]
                why = f"manifest changed: {gone}"
            if why == _HALTED_OVERRIDE:
                self.unproven.append("override not cleared")
            need = sum(c.budget_s for c in item.calls) if step.do == "close" else item.budget_s  # a close's question is asked only if it fits (FIX1 A)
            if not why and parent.time_left_s() < need:  # PLAN 5.4: before each finally step, its own budget must fit
                why = f"no time: {parent.time_left_s():.0f} s left, the step needs {need:.0f} s"
            if why:
                self._record(new, StepRecord(step.index, step.id, step.do, True, ResultClass.OK, skipped=why))
                if why.startswith(("no time", "an earlier")):
                    self.unproven.append(f"finally step {step.id} skipped: {why}")
                continue
            calls = item.calls
            if step.do == "catch_end" and stopped:  # S1: the finally passes kill_if_stopped only on CATCH_STOPPED (run-time)
                calls = tuple(dataclasses.replace(c, args={**c.args, "kill_if_stopped": True}) for c in calls)
            record = await self._execute(parent, item, calls=calls)
            if step.do == "catch_end" and stopped and record.cls is ResultClass.REFUSED and record.reason is Reason.CLOSE_FROM_HOME:
                record = await self._release_stopped_finally(parent, item)  # LF-CLOSE FIX1 C: let it run on, end the catch, then the close asks
                if record.cls is ResultClass.OK:
                    stopped, state = False, "none"
            self._record(new, record)
            if step.do == "catch_end" and stopped:
                kill = record.cls
                if record.cls is ResultClass.OK:
                    self.tracker.after("catch_end", "OK", False, killed=True)  # the kill proves the app gone (PLAN 4.7.1 v6)
            if record.cls is ResultClass.UNKNOWN:
                halted = "an earlier finally step ended UNKNOWN"
                self.stop = Stop(1, f"finally step {step.id} ended UNKNOWN", "UNPROVEN", record.reason, run_finally=False)
            elif record.cls is not ResultClass.OK:
                self.unproven.append(f"finally step {step.id} ended {record.cls.name}: {record.text}")

    def _finally_skip(self, item: PlannedStep, *, stopped: bool, h_only: bool, catch_live: bool = False, kill: ResultClass | None = None) -> str:
        """Why a finally step does not run, or ``""``. Never sends. ``catch_live`` is the wiring's ``catch_check()`` (the second source)."""
        step = item.step
        if item.skipped:
            return item.skipped
        if h_only and step.type.kind != "host" and not getattr(step.type, _LOCAL_FIELD):
            return "skipped (the link did not come back)"
        if step.type.held:
            path = step.params.get("log")
            if self.tracker.held_refusal(path if isinstance(path, str) else None, flag_on=self.plan.held_rule == "reported"):
                return "skipped: the app may be running"  # PLAN 4.6.4, 4.7: a held log is never read while the app may run
        if step.do == "catch_end" and not (self._catch_sent or catch_live):
            return "skipped: no catch is live"  # PLAN 4.7.1 v5: skipped only when the tracker and catch_check() both say no
        if step.do == "override_clear":
            if not self._override_sent:
                return "skipped: no override sent state"
            if stopped:
                return "the app was killed; its override died with it" if kill is ResultClass.OK else _HALTED_OVERRIDE
        if step.do == "close":
            if stopped and kill is ResultClass.OK:
                return "the kill already proved the app gone"
            why = self.tracker.close_skip_reason()
            if why:
                return why
        return ""

    # ---- the call's own class (PLAN 5.3) ---------------------------------------------------------------------------------
    def _outcome(self, new: list[StepRecord]) -> NextOutcome:
        worst = ResultClass.OK
        reason: Reason | None = None
        order = [ResultClass.OK, ResultClass.REFUSED, ResultClass.FAILED, ResultClass.UNKNOWN]
        for r in new:
            if order.index(r.cls) > order.index(worst):
                worst, reason = r.cls, r.reason
        if worst is ResultClass.REFUSED and any(r.sent_state for r in new):
            worst = ResultClass.FAILED  # the stop was a refusal, but a step of this call sent state (a finally step or an earlier main step): FAILED (PLAN 5.3)
        done = self.finally_done or (self.stop is not None and not self.stop.run_finally)
        text = self.stop.text if self.stop is not None else f"{len(new)} step(s) ran"
        return NextOutcome(worst, reason, text, tuple(new), self.stop, done)

    # ---- the end ------------------------------------------------------------------------------------------------------------
    def verdict(self) -> tuple[Verdict, str]:
        """The run's verdict from local state (PLAN 5.7)."""
        if self.stop is not None:
            return self.stop.verdict, self.stop.text
        if self.unproven:
            return "UNPROVEN", self.unproven[0]
        if self.cursor < self.plan.segments or not self.finally_done:
            return "UNPROVEN", "the main list did not complete"
        if self.soft_failed:
            return "FAIL", "observation(s) failed: " + ", ".join(self.soft_failed)
        rule = self.plan.recipe.build
        if rule.expect != "none" and rule.require_proven and not self.build_seen:
            return "UNPROVEN", "build not observed"  # PLAN 4.3: PASS needs one observation in the keyed span
        return "PASS", ""

    async def _left_on(self) -> list[str]:
        """Rule 14 v6: what is still on, from local state only (nothing is sent): a live catch (``catch_state``), and what the wiring's
        ``left_on`` lists (the ledger's breakpoints, the launch arming's owed DISARM)."""
        left: list[str] = []
        state = await self._catch_state()
        if state != "none":
            left.append("a stopped catch" if state == "stopped" else "a live catch")
        left.extend(self._left_cb())
        return left

    @property
    def catch_sent(self) -> bool:
        """True while a catch or catch launch sent state and no OK catch_end or close followed (the wiring's ``catch_state`` reads it)."""
        return self._catch_sent

    def overrides_left(self) -> list[str]:
        """The run-end report ``overrides_left`` (K9b), beside the catch report. It changes no verdict."""
        return list(self._overrides_cb())

    def summary(self, verdict: Verdict, reason: str) -> dict[str, Any]:
        """The summary dict (PLAN 5.10): ``evidence.first_line`` first, then why, counts, windows, the taint record, lost records."""
        counts = Counter("skipped" if r.skipped else r.cls.name for r in self.records)
        taint = self.watch.taint()
        m = self.meta
        doc: dict[str, Any] = {
            "first_line": evidence.first_line(verdict, reason, self._build_id(), self._proven_by()),
            "recipe": m.get("recipe", self.plan.recipe.name), "revision": m.get("revision", ""), "recipe_sha256": m.get("recipe_sha256", ""),
            "verdict": verdict, "why": reason, "counts": dict(counts), "windows": self.windows,
            "taint": taint.text if taint is not None else "", "lost_records": list(self.lost),
            "skipped": [{"id": r.id, "why": r.skipped} for r in self.records if r.skipped],
        }
        doc["build"] = {"expect": self.plan.recipe.build.expect, "proven": self.build_proven, "observed": self.build_seen, "before_install": self.build_before}
        for key in ("not_checked", "weak", "flag_changes", "observations"):
            if m.get(key):
                doc[key] = m[key]
        repeat = self.repeat_summary()
        if repeat is not None:
            doc["repeat"] = repeat
        if self._integrity is not None:
            try:
                doc["integrity"] = dict(self._integrity())
            except Exception as exc:  # noqa: BLE001 - an unreadable integrity is said, not hidden
                doc["integrity"] = {"error": type(exc).__name__}
        return doc

    def _build_id(self) -> str | None:
        """The build the summary names: the proven one, else the wiring's ``meta["build_id"]``."""
        return self.build_seen[0]["id"] if self.build_proven else (self.meta.get("build_id") or None)

    def _proven_by(self) -> str | None:
        return self.build_seen[0]["source"] if self.build_proven else (self.meta.get("proven_by") or None)

    def _repeat_verdict(self) -> str:
        """The repeat entry's verdict: the worst class among the occurrences (UNKNOWN, FAILED, REFUSED), SKIPPED when a stop left passes
        unrun, else OK."""
        classes = {r.cls.name for r in self.records if r.id in self._pass_ids and not r.skipped}
        for name in ("UNKNOWN", "FAILED", "REFUSED"):
            if name in classes:
                return name
        rep = self.plan.repeat
        return "SKIPPED" if rep is not None and len(self._pass_log) < rep.times else "OK"

    def _write_results(self, verdict: Verdict, reason: str) -> dict[str, str]:
        """PLAN 5.10, 5.9 v4: ``recipe/steps.jsonl``, ``recipe/summary.json``, ``recipe/summary.md`` and ``results.json`` in the run folder,
        each through the run folder's private-write path. Returns each file's SHA-256 (the end line carries them). With no folder: nothing,
        ``{}``. Raises when a file cannot be written (``end`` then ends the run UNPROVEN)."""
        if self.folder is None:
            return {}
        summary = self.summary(verdict, reason)
        lines = b"".join(evidence.jsonl_line(_record_dict(r)) for r in self.records)
        files = {
            evidence.STEPS: lines,
            evidence.SUMMARY_JSON: evidence.json_bytes(evidence.clean(summary)),
            evidence.SUMMARY_MD: evidence.clean(evidence.render_markdown(summary)).encode("utf-8", "replace") + b"\n",
        }
        hashes: dict[str, str] = {}
        for name, data in files.items():
            run_evidence.write_evidence(run_evidence.evidence_path(self.folder, evidence.FOLDER, name), data)
            hashes[name] = evidence.sha256_hex(data)
        ctx = self._results_ctx() if self._results_ctx is not None else ResultsContext()
        steps: tuple[dict[str, Any], ...] = ()
        for r in self.records:
            if r.id in self._pass_ids:
                continue
            if r.final and self.plan.repeat is not None and not any(s["name"] == "repeat" for s in steps):
                steps += ({"name": "repeat", "verdict": self._repeat_verdict(), "tags": []},)  # K23: before the finally's entries
            steps += ({"name": r.id, "verdict": "SKIPPED" if r.skipped else r.cls.name, "tags": []},)
        if self.plan.repeat is not None and not any(s["name"] == "repeat" for s in steps):  # one entry instead of one per occurrence
            steps += ({"name": "repeat", "verdict": self._repeat_verdict(), "tags": []},)
        ctx = dataclasses.replace(
            ctx, build_id=ctx.build_id or str(self._build_id() or ""), route=ctx.route or "recipe",
            tags=tuple(sorted({*ctx.tags, *(t.value for t in self.tags), *self._ledger})), steps=ctx.steps or steps[:256],
        )
        path = write_results(self.folder, ctx, verdict)
        hashes["results.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
        return hashes

    async def end(
        self,
        *,
        in_flight: int | Callable[[], int],
        end_run: Callable[[Verdict, str], object],
        pass_refusal: Callable[[], str | None],
        net_stop: NetStop | None = None,
    ) -> EndOutcome:
        """PLAN 5.8, 5.9. Refuses BUSY while a call is in flight; sets ``closing`` in the same synchronous block. Every reader is awaited
        or called first, each on its own try (a reader that raises is named in "<list> not read" and the run ends UNPROVEN). Then, in one
        synchronous block with no ``await``: ``in_flight`` once more (a call that entered during the readers refuses BUSY and the run
        stays open), the taint, the verdict, the summary and results, and ``end_run`` (``RunStore.end`` with ``owner="recipe"``). PASS
        the store refuses ends UNPROVEN with the store's reason; an ``end_run`` that refuses is retried once as UNPROVEN (point 3f).
        ``in_flight`` is a count or a callable returning the live count. The runner drops its state even when ``end_run`` raises.

        ``net_stop`` (B5; None where there is no network fixture) is the last reader, shielded from cancellation. It latches an
        unconfirmed stop itself; here that stop, or one that raises, is "not read". A BUSY refusal after it leaves the fixture
        stopped, so the reopened run can never PASS."""

        def flying() -> int:
            return in_flight() if callable(in_flight) else in_flight

        if flying() > 0:
            raise RunnerRefused(Reason.BUSY, "a call is still in flight")
        if self.state != "open":
            raise RunnerRefused(Reason.BUSY, "the run is already ending")
        self.state = "closing"
        try:
            unread: list[str] = []
            try:
                left = await self._left_on()
            except Exception:  # noqa: BLE001 - a reader that raises is "not read", never a pass
                left = []
                unread.append("what is left on")
            try:
                overrides = self.overrides_left()
            except Exception:  # noqa: BLE001
                overrides = []
                unread.append("overrides_left")
            try:
                self._ledger = [str(t) for t in self._ledger_tags()]
            except Exception:  # noqa: BLE001
                self._ledger = []
                unread.append("the effects ledger's tags")
            if net_stop is not None:  # last: a BUSY refusal below leaves the fixture stopped
                with anyio.CancelScope(shield=True):
                    try:
                        stopped = (await net_stop()).stopped
                    except Exception:  # noqa: BLE001 - a stop that raises is not confirmed
                        stopped = False
                    if not stopped:
                        unread.append("the network fixture's stop")
            # ---- the synchronous block: nothing below awaits ----
            if flying() > 0:  # PLAN 5.9 3b: a call entered while the readers ran
                self.state = "open"
                if net_stop is not None:
                    self.unproven.append("the network fixture was stopped by an end refused BUSY")
                raise RunnerRefused(Reason.BUSY, "a call entered while the run was ending")
            self._taint_stop()
            verdict, reason = self.verdict()
            notes: list[str] = []
            if left:
                notes.append("CATCH_LEFT: " + ", ".join(left) + "; a catch and its breakpoints are still on; n3ds_catch_end clears them")
            if overrides:
                notes.append("overrides_left: " + ", ".join(overrides))
            if left and verdict == "PASS":  # CATCH_LEFT blocks a PASS; a FAIL stays a FAIL
                verdict, reason = "UNPROVEN", Reason.CATCH_LEFT.name
            if unread and verdict != "FAIL":
                said = ", ".join(unread) + " not read"
                verdict, reason = "UNPROVEN", said if verdict == "PASS" else f"{reason}; {said}"
            if verdict == "PASS":
                try:
                    why = pass_refusal()
                except Exception:  # noqa: BLE001 - the store's rules were not read
                    why = "the store's PASS rules were not read"
                if why:
                    verdict, reason = "UNPROVEN", why
            verdict, reason, hashes = self._write_end_files(verdict, reason)
            try:
                end_run(verdict, self._end_note(reason, hashes))
            except RunRefused as exc:  # PLAN 5.9 3f: a rule pass_refusal did not foresee: UNPROVEN with the store's reason
                if verdict == "UNPROVEN":
                    raise
                verdict, reason, hashes = self._write_end_files("UNPROVEN", f"the store refused the end: {exc}")
                end_run(verdict, self._end_note(reason, hashes))
            return EndOutcome(verdict, reason, tuple(notes))
        finally:
            if self.state == "closing":
                self.watch.disarm()
                self.state = "ended"

    def _write_end_files(self, verdict: Verdict, reason: str) -> tuple[Verdict, str, dict[str, str]]:
        """The summary and ``results.json`` for this verdict. A write that fails ends the run UNPROVEN "summary not written" (a PASS or a
        FAIL alike, PLAN 5.9 3e); the files are written once more with that verdict, and if that fails too the end line still goes out."""
        try:
            return verdict, reason, self._write_results(verdict, reason)
        except Exception as exc:  # noqa: BLE001 - a run folder without its summary is UNPROVEN by definition (PLAN 5.10)
            if verdict != "UNPROVEN":
                verdict, reason = "UNPROVEN", f"summary not written: the evidence could not be written ({type(exc).__name__})"
            try:
                return verdict, reason, self._write_results(verdict, reason)
            except Exception:  # noqa: BLE001 - the missing file makes the run UNPROVEN anyway
                return verdict, reason, {}

    def _end_note(self, reason: str, hashes: Mapping[str, str]) -> str:
        """The end line's note: the reason, ``build_proven`` (inside the HMAC chain, Q5) and the evidence hashes."""
        return reason + f" [build_proven: {str(self.build_proven).lower()}]" + (" [evidence sha256: " + ", ".join(f"{n} {h}" for n, h in sorted(hashes.items())) + "]" if hashes else "")


def _record_dict(r: StepRecord) -> dict[str, Any]:
    """One ``steps.jsonl`` line's content: the step's record (the call ids name each call's own transcript line)."""
    out: dict[str, Any] = {
        "index": r.index, "id": r.id, "do": r.do, "final": r.final, "class": r.cls.name, "reason": r.reason.value if r.reason else None,
        "text": r.text, "sent_state": r.sent_state, "call_ids": list(r.call_ids), "data": dict(r.data),
    }
    if r.skipped:
        out["skipped"] = r.skipped
    return out


# ---------------------------------------------------------------------------------------------- start
def start_run(
    plan: Plan,
    *,
    run_id: str,
    executor: Executor,
    taint: TaintWatch,
    in_flight: int,
    open_run: Callable[[], object],
    catch_live: Callable[[], CatchState],
    **kw: Any,
) -> Runner:
    """PLAN 5.6 point 3. The caller armed ``taint`` at the top of its body and holds the machine lock. Refuses BUSY when a call is
    in flight or a foreign call arrived during the start; opens the run (``open_run`` is ``RunStore.start(label, owner="recipe")``)
    with no ``await`` before it, then baselines the watch. Any refusal disarms the watch.

    Rule 15: ``catch_live`` (local, sync) reports a live catch on the pinned console: REFUSED ``CATCH_LIVE`` or ``CATCH_STOPPED``, nothing opened."""
    try:
        if in_flight > 0 or taint.seen_during_start():
            raise RunnerRefused(Reason.BUSY, "another call was running or drove the console during the start")
        live = catch_live()  # rule 15: local and sync, so no await comes before open_run
        if live == "running":
            raise RunnerRefused(Reason.CATCH_LIVE, "end the catch first (n3ds_catch_end)")
        if live == "stopped":
            raise RunnerRefused(Reason.CATCH_STOPPED, "a stopped catch is live: collect it with n3ds_catch_log, then end it (n3ds_catch_end)")
        open_run()
        taint.open_run()
    except BaseException:
        taint.disarm()
        raise
    return Runner(plan, run_id=run_id, executor=executor, taint=taint, **kw)

