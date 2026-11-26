"""The recipe runner, Part A (PLAN 4.7.1 v6, 5.4 v6, 5.5, 5.6, 5.7): start, next and end; the taint watch; the step loop over
the plan; the stop rules; LEASE_SHORT running the finally alone; both finally orders; the run-time ``kill_if_stopped``.

The runner owns no console code. Every tool call goes through an ``Executor`` (the wiring passes ``gate_executor``, which is
``Gate.run_step``); a test passes a fake. It never retries a step and never picks another route.

Hooks left for later parts (each is one method or callable, named ``TODO(part X)``):

* Part B: ``Runner._ask_human`` (table A1, A2, D1 to D8) and the try table with ``absorb_class(UNKNOWN, LINK_UNSETTLED)``.
* Part C: ``Runner._crash_leg`` (both legs), ``Runner._run_window`` (the timed windows' quiet calls), ``Runner._left_on`` (CATCH_LEFT).
* Part D: ``Runner._write_results`` (results.json and the summary) and the real ``RunStore.end`` wiring.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

import anyio

from threeds_mcp.recipes.plan import Plan, PlannedCall, PlannedStep
from threeds_mcp.recipes.steps import INPUT_STEPS, acts
from threeds_mcp.recipes.tracker import AppTracker
from threeds_mcp.server.deadlines import RECIPE_BOUNDARY_MARGIN_S, RECIPE_RUN_MAX_S
from threeds_mcp.server.gate import GateSession, StepOutcome, StepTag, step_sent_state
from threeds_mcp.server.results import Reason, ResultClass
from threeds_mcp.server.spec import Kind

Executor = Callable[[GateSession, PlannedCall, StepTag], Awaitable[StepOutcome]]
CatchState = Literal["none", "running", "stopped"]
Verdict = Literal["PASS", "FAIL", "UNPROVEN"]

_LOCAL_FIELD = "local"  # the StepType field for an H step on a LOCAL tool, read by name
NEXT_TOOL = "n3ds_recipe_next"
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
        return await gate.run_step(parent, specs[call.tool], call.args, tag=tag)

    return run


async def _no_catch() -> CatchState:
    return "none"  # TODO(part C): the wiring passes tracker + catch_check()


# ---------------------------------------------------------------------------------------------- the runner
class Runner:
    def __init__(
        self,
        plan: Plan,
        *,
        run_id: str,
        executor: Executor,
        taint: TaintWatch,
        clock: Callable[[], float] = time.monotonic,
        max_run_s: float = RECIPE_RUN_MAX_S,
        digest_now: Callable[[], str] | None = None,
        catch_state: Callable[[], Awaitable[CatchState]] = _no_catch,
        record_sink: Callable[[StepRecord], None] | None = None,
    ) -> None:
        self.plan = plan
        self.run_id = run_id
        self._exec = executor
        self.watch = taint
        self._clock = clock
        self._started = clock()
        self.max_run_s = max_run_s
        self._digest_now = digest_now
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
        if self.stop is None and self._digest_now is not None and self._digest_now() != self.plan.digest:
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
        items = self.plan.segment_steps(self.cursor)
        reserve = self.plan.finally_budget_s
        need = sum(p.budget_s for p in items) + reserve + RECIPE_BOUNDARY_MARGIN_S
        status = await parent.recheck(reserve + FINALLY_LEASE_MARGIN_S)  # raises Refused when not even the finally fits
        lease = status.lease_s if status.lease_s is not None else 0.0
        if lease < need:
            first = items[0]
            text = f"the lease has {lease:.0f} s, the step needs {need:.0f} s; the finally ran alone"
            self._record(new, StepRecord(first.step.index, first.step.id, first.step.do, False, ResultClass.REFUSED, Reason.LEASE_SHORT, text))
            self.stop = Stop(4, text, "UNPROVEN", Reason.LEASE_SHORT)
            return
        self.cursor += 1
        await self._run_window(parent, items, new)

    async def _run_window(self, parent: GateSession, items: tuple[PlannedStep, ...], new: list[StepRecord]) -> None:
        """TODO(part C): a timed window sends its planned quiet open first and the planned close last, and checks the window's
        own time. Part A runs the segment's steps in order, each once."""
        for item in items:
            if self.stop is not None:
                return
            if self.watch.taint() is not None and item is not items[0]:
                self._taint_stop()  # taint inside a window stops at the next step
                return
            await self._run_main_step(parent, item, new)

    async def _run_main_step(self, parent: GateSession, item: PlannedStep, new: list[StepRecord]) -> None:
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
        record = await self._execute(parent, item)
        self._record(new, record)
        self._after_main(item, record)

    def _precondition(self, item: PlannedStep) -> StepRecord | None:
        """PLAN 5.5 points 3 to 5. The held-log rule is here; ``None`` means the step may go ahead.

        TODO(part D or K7-3 wiring): the state preflight (point 3) and the CIA and template pins (point 4)."""
        step = item.step
        if step.type.held:
            path = step.params.get("log")
            why = self.tracker.held_refusal(path if isinstance(path, str) else None, flag_on=self.plan.held_rule == "reported")
            if why:
                return StepRecord(step.index, step.id, step.do, False, ResultClass.REFUSED, Reason.LOG_HELD, why)
        return None

    async def _execute(self, parent: GateSession, item: PlannedStep, *, calls: tuple[PlannedCall, ...] | None = None) -> StepRecord:
        """Call each planned call once, in order, through the executor. The first call that is not OK ends the step (the rest are
        not sent); the step's class is that call's class. The tracker is updated from the step's own result (PLAN 5.5 point 8)."""
        step = item.step
        if step.do == "ask_human":
            return await self._ask_human(parent, item)
        todo = item.calls if calls is None else calls
        ids: list[str] = []
        cls, reason, text, data = ResultClass.OK, None, "", {}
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
        sent = step_sent_state(cls, acts=acts(step.do), played=step.do in INPUT_STEPS, marked=False)
        self.tracker.after(step.do, cls.name, sent, killed=bool(data.get("killed")))
        return StepRecord(step.index, step.id, step.do, step.final, cls, reason, text, sent, call_ids=tuple(ids), data=data)

    async def _ask_human(self, parent: GateSession, item: PlannedStep) -> StepRecord:
        """TODO(part B): the A1, A2 and D1 to D8 table and the try table. Part A refuses the step so a run never asks by accident."""
        step = item.step
        self.tracker.after(step.do, "REFUSED", False)
        return StepRecord(step.index, step.id, step.do, step.final, ResultClass.REFUSED, Reason.INTERNAL, "ask_human is not built yet (K7-2b part B)")

    def _after_main(self, item: PlannedStep, record: StepRecord) -> None:
        """PLAN 5.7 rules 1 to 4 for a main step."""
        step = item.step
        if record.cls is ResultClass.OK:
            return
        if record.cls is ResultClass.UNKNOWN or (record.reason is Reason.CANCELLED):
            rule = 7 if record.reason is Reason.CANCELLED else 1
            self.stop = Stop(rule, f"{step.id} ended UNKNOWN: {record.text}", "UNPROVEN", record.reason, run_finally=False)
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
        for sid in ids:
            item = by_id[sid]
            step = item.step
            why = halted or self._finally_skip(item, stopped=stopped, h_only=h_only)
            if not why and parent.time_left_s() < item.budget_s:  # PLAN 5.4: before each finally step, its own budget must fit
                why = f"no time: {parent.time_left_s():.0f} s left, the step needs {item.budget_s:.0f} s"
            if why:
                self._record(new, StepRecord(step.index, step.id, step.do, True, ResultClass.OK, skipped=why))
                if why.startswith(("no time", "an earlier")):
                    self.unproven.append(f"finally step {step.id} skipped: {why}")
                continue
            calls = item.calls
            if step.do == "catch_end" and stopped:  # S1: the finally passes kill_if_stopped only on CATCH_STOPPED (run-time)
                calls = tuple(dataclasses.replace(c, args={**c.args, "kill_if_stopped": True}) for c in calls)
            record = await self._execute(parent, item, calls=calls)
            self._record(new, record)
            if record.cls is ResultClass.UNKNOWN:
                halted = "an earlier finally step ended UNKNOWN"
                self.stop = Stop(1, f"finally step {step.id} ended UNKNOWN", "UNPROVEN", record.reason, run_finally=False)
            elif record.cls is not ResultClass.OK:
                self.unproven.append(f"finally step {step.id} ended {record.cls.name}: {record.text}")

    def _finally_skip(self, item: PlannedStep, *, stopped: bool, h_only: bool) -> str:
        """Why a finally step does not run, or ``""``. Never sends."""
        step = item.step
        if item.skipped:
            return item.skipped
        if h_only and step.type.kind != "host" and not getattr(step.type, _LOCAL_FIELD):
            return "skipped (the link did not come back)"
        if stopped and step.do == "override_clear":
            return "the app was killed; its override died with it"
        if step.do == "close":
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
        if worst is ResultClass.REFUSED and any(r.final and r.sent_state for r in new):
            worst = ResultClass.FAILED  # the stop was a refusal, but a finally step sent state: the call is FAILED (PLAN 5.3)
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
        return "PASS", ""

    def _left_on(self) -> list[str]:
        """TODO(part C): ``catch_check()``, the ledger's breakpoints and ``arming.left_on`` (rule 14, ``CATCH_LEFT``)."""
        return []

    def _write_results(self, verdict: Verdict, reason: str) -> None:
        """TODO(part D): results.json, the summary and the evidence files."""

    async def end(
        self,
        *,
        in_flight: int,
        end_run: Callable[[Verdict, str], object],
        pass_refusal: Callable[[], str | None] = lambda: None,
    ) -> EndOutcome:
        """PLAN 5.8, 5.9. Refuses BUSY while a call is in flight; sets ``closing`` in the same synchronous block; reads the taint once
        more; PASS the store refuses ends UNPROVEN with the store's reason. ``end_run(verdict, note)`` is ``RunStore.end`` (Part D
        binds ``owner="recipe"``). The runner drops its state even when ``end_run`` raises."""
        if in_flight > 0:
            raise RunnerRefused(Reason.BUSY, "a call is still in flight")
        if self.state != "open":
            raise RunnerRefused(Reason.BUSY, "the run is already ending")
        self.state = "closing"
        try:
            self._taint_stop()
            verdict, reason = self.verdict()
            left = self._left_on()
            notes: list[str] = []
            if left:
                notes.append("CATCH_LEFT: " + ", ".join(left))
                if verdict == "PASS":
                    verdict, reason = "UNPROVEN", "CATCH_LEFT"
            if verdict == "PASS":
                why = pass_refusal()
                if why:
                    verdict, reason = "UNPROVEN", why
            self._write_results(verdict, reason)
            end_run(verdict, reason)
            return EndOutcome(verdict, reason, tuple(notes))
        finally:
            self.watch.disarm()
            self.state = "ended"


# ---------------------------------------------------------------------------------------------- start
def start_run(
    plan: Plan,
    *,
    run_id: str,
    executor: Executor,
    taint: TaintWatch,
    in_flight: int,
    open_run: Callable[[], object],
    **kw: Any,
) -> Runner:
    """PLAN 5.6 point 3. The caller armed ``taint`` at the top of its body and holds the machine lock. Refuses BUSY when a call is
    in flight or a foreign call arrived during the start; opens the run (``open_run`` is ``RunStore.start(label, owner="recipe")``)
    with no ``await`` before it, then baselines the watch. Any refusal disarms the watch.

    TODO(part C): rule 15, the live-catch refusal (``CATCH_LIVE`` or ``CATCH_STOPPED``)."""
    try:
        if in_flight > 0 or taint.seen_during_start():
            raise RunnerRefused(Reason.BUSY, "another call was running or drove the console during the start")
        open_run()
        taint.open_run()
    except BaseException:
        taint.disarm()
        raise
    return Runner(plan, run_id=run_id, executor=executor, taint=taint, **kw)

