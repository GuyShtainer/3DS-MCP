"""The hardware run loop of ``3ds-mcp run --hardware`` (B4 plan 2.3 steps 11-13, 2.4): the recipes of one bound start, one after another.

Every call goes through the recipe runner's own fence: ``arm`` right before ``dispatcher.call`` (the first await inside it is the
fence's consume). The batch sends only ``n3ds_recipe_start``, ``n3ds_recipe_next`` and ``n3ds_recipe_end``; it never grants, never
clears a latch and never opens a terminal of its own. An UNKNOWN stops the batch with the latch left for Guy.

Nothing a tool said as text reaches an outcome or a ``say`` line: reason codes, the public label and the run folder's name only
(the start's lock refusal holds a path)."""

from __future__ import annotations

import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable, Mapping, MutableSequence, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any, TypeVar

import anyio

from threeds_mcp.runcli.codes import Outcome, Verdict
from threeds_mcp.runcli.exitcode import stop_after
from threeds_mcp.runcli.reportmode import report_runs_with_sha
from threeds_mcp.runcli.select import Selected, own_inputs
from threeds_mcp.server.results import Reason, ResultClass, ToolResult

if TYPE_CHECKING:
    from threeds_mcp.runcli.hwstart import HardwareStart

LOG = logging.getLogger("threeds_mcp.runcli")

LEASE_MARGIN_S = 60.0
EXTRA_NEXT_CALLS = 2
NOTE_UNKNOWN = "batch stopped: UNKNOWN"
NOTE_INTERRUPTED = "batch stopped: interrupted"
NOTE_RUNNER_FAULT = "batch stopped: runner fault"
NOTE_END_REFUSED = "batch stopped: end refused"
# every cause a NOT_RUN or UNKNOWN outcome of this loop can carry (the scrubber must know each one)
CAUSES = ("guard", "latch", "lease", "unknown", "start", "end", "stopped", "interrupted")
T = TypeVar("T")


@dataclass
class _Batch:
    """What the finally needs: whether a recipe run is still open on the console, the note its end gets and the cause of the
    recipes left without an outcome."""

    open: bool = False
    note: str = ""
    unrun_cause: str = "interrupted"


def _not_run(item: Selected, cause: str, *, reason: str = "") -> Outcome:
    return Outcome(f"{item.entry.app}/{item.entry.name}", item.label, item.entry.source, Verdict.NOT_RUN, reason=reason, cause=cause)


def _unknown(item: Selected, cause: str, *, reason: str = "") -> Outcome:
    return Outcome(f"{item.entry.app}/{item.entry.name}", item.label, item.entry.source, Verdict.UNKNOWN, reason=reason, cause=cause)


def _reason(result: ToolResult) -> str:
    return result.reason.value if result.reason is not None else ""


async def _call(start: HardwareStart, tool: str, args: Mapping[str, Any]) -> ToolResult:
    """One recipe tool through the dispatcher, the fence armed for exactly this call."""
    spec = start.slot.registry.spec(tool)
    if spec is None:
        raise RuntimeError(f"{tool} is not built")
    start.fence.arm(tool, args)
    return await start.dispatcher.call(spec, dict(args), start.console_id, None)


async def _latched(start: HardwareStart, status: Any) -> bool:
    return bool(status.latch or start.slot.gate.latch_reason())


async def _end(start: HardwareStart, note: str) -> ToolResult:
    return await _call(start, "n3ds_recipe_end", {"note": note} if note else {})


async def _run_one(start: HardwareStart, item: Selected, plan: Any, inputs: Mapping[str, str], loader: Any, stop_on_fail: bool,
                   say: Callable[[str], None], batch: _Batch, place: int) -> tuple[Outcome, str]:
    """One recipe, steps 11-12. Returns its outcome and the cause that stops the batch ('' to go on)."""
    status = await start.guard.status()
    if not status.reachable:
        return _not_run(item, "guard"), "guard"
    if await _latched(start, status):
        return _unknown(item, "latch"), "latch"
    if not status.bound or (status.lease_s or 0.0) < plan.lease_required_s + LEASE_MARGIN_S:
        return _not_run(item, "lease"), "lease"
    first = await _call(start, "n3ds_recipe_start", {"recipe": f"{item.entry.app}/{item.entry.name}", "inputs": dict(inputs),
                                                    "console": start.console_id})  # fmt: skip
    if first.cls is ResultClass.UNKNOWN:
        return _unknown(item, "unknown", reason=_reason(first)), "unknown"
    if first.cls is ResultClass.REFUSED and first.reason is Reason.LATCH_SET:  # the gate's own latch (memory, records, group), not the guard's
        return _unknown(item, "latch", reason=_reason(first)), "latch"
    if first.cls is not ResultClass.OK:
        return _not_run(item, "start", reason=_reason(first)), "start"
    batch.open = True
    saw_unknown = await _drive(start, plan, batch)
    ended = await _end(start, NOTE_UNKNOWN if saw_unknown else "")
    if ended.cls is ResultClass.REFUSED:  # BUSY: the run stays open, the finally tries once more
        batch.note = NOTE_UNKNOWN if saw_unknown else NOTE_END_REFUSED
        if saw_unknown:  # a step was UNKNOWN: plan 2.4, exit 3 wins over everything
            return _unknown(item, "unknown", reason=_reason(ended)), "unknown"
        return _not_run(item, "end", reason=_reason(ended)), "end"
    batch.open = False
    if ended.cls is not ResultClass.OK:  # the end could not be written: nothing to judge
        return _unknown(item, "end", reason=_reason(ended)), "end"
    outcome = _judge(item, ended, start.runs_root, loader, place)
    status = await start.guard.status()
    if outcome.verdict is not Verdict.UNKNOWN and (saw_unknown or await _latched(start, status)):
        outcome = replace(outcome, verdict=Verdict.UNKNOWN, cause="unknown" if saw_unknown else "latch")
    cause = ""
    if stop_after(outcome.verdict, stop_on_fail=stop_on_fail):
        cause = outcome.cause or "stopped"
    return outcome, cause


async def _drive(start: HardwareStart, plan: Any, batch: _Batch) -> bool:
    """Call next until the run is done or stopped, or a call is not OK. True when a result was UNKNOWN. More than ``segments + 2``
    calls is a runner bug: the run is ended, then this raises."""
    for _ in range(plan.segments + EXTRA_NEXT_CALLS):
        step = await _call(start, "n3ds_recipe_next", {})
        if step.cls is ResultClass.UNKNOWN:
            return True
        if step.cls is not ResultClass.OK or step.data.get("done") or step.data.get("stopped"):
            return False
    ended = await _end(start, NOTE_RUNNER_FAULT)
    batch.open = ended.cls is ResultClass.REFUSED
    raise RuntimeError("the recipe did not finish within its planned segments")


def _judge(item: Selected, ended: ToolResult, runs_root: Path, loader: Any, place: int) -> Outcome:
    """The run's own record judges it; only the folder's name is taken from the end result. ``place`` is the recipe's place in the
    batch (from 1): a local recipe's public run name is numbered by it."""
    name = Path(str(ended.data["folder"])).name
    judged, _shas = report_runs_with_sha([name], runs_root, loader)
    outcome = judged[0]
    if outcome.run_public.startswith("local-run-"):  # judged one at a time, each would be number 1
        outcome = replace(outcome, run_public=f"local-run-{place}")
    return outcome


async def run_hardware(start: HardwareStart, selected: Sequence[Selected], inputs: Mapping[str, str], *, stop_on_fail: bool,
                       loader: Any, say: Callable[[str], None], outcomes: MutableSequence[Outcome]) -> list[Outcome]:
    """Steps 11-13: each chosen recipe on the console, in order. Each outcome is appended to ``outcomes`` as it is judged (the caller
    reads it after a cancel). Once stopped, every later recipe is NOT_RUN with the stop's cause. The finally ends a run still open and
    closes the start (guard first, then the locks) on every way out."""
    stopped = ""
    batch = _Batch()
    try:
        for item, plan, own in zip(selected, start.plans, own_inputs(selected, inputs), strict=True):
            if stopped:
                outcomes.append(_not_run(item, stopped))
                continue
            outcome, stopped = await _run_one(start, item, plan, own, loader, stop_on_fail, say, batch, len(outcomes) + 1)
            outcomes.append(outcome)
            say(f"{item.label}: {outcome.verdict.value}" + (f" ({outcome.cause})" if outcome.cause else ""))
    except Exception:
        batch.note, batch.unrun_cause = NOTE_RUNNER_FAULT, "stopped"
        raise
    except BaseException:  # a signal's cancel
        batch.note = NOTE_INTERRUPTED
        raise
    finally:
        with anyio.CancelScope(shield=True):
            try:
                if batch.open:
                    with contextlib.suppress(Exception):
                        await _end(start, batch.note)
                _fill_unrun(start, selected, outcomes, batch.unrun_cause)
            finally:
                await start.close()
    return list(outcomes)


def _fill_unrun(start: HardwareStart, selected: Sequence[Selected], outcomes: MutableSequence[Outcome], cause: str) -> None:
    """A cancel or a fault left recipes without an outcome: the one in flight is UNKNOWN when the console is latched (exit 3), else
    NOT_RUN; every later one is NOT_RUN with ``cause`` ('interrupted' for a signal, 'stopped' for a fault), so a report lists every
    recipe that was chosen."""
    if len(outcomes) >= len(selected):
        return
    try:
        latched = bool(start.slot.gate.latch_reason())
    except Exception:  # noqa: BLE001 - the latch cannot be read: say nothing worse than the truth we have
        latched = False
    item = selected[len(outcomes)]
    outcomes.append(_unknown(item, "latch") if latched else _not_run(item, cause))
    outcomes.extend(_not_run(rest, cause) for rest in selected[len(outcomes):])


async def with_signals(body: Callable[[], Awaitable[T]]) -> tuple[T | None, bool]:
    """Run ``body``; the first SIGINT or SIGTERM cancels it (its shielded cleanup runs) and marks the batch interrupted. Later signals
    during the cleanup are ignored. The handlers in force before are put back on the way out. Main thread only."""
    previous: dict[int, Any] = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
    result: list[T] = []
    interrupted = False

    async def run_body(scope: anyio.abc.TaskGroup) -> None:
        result.append(await body())
        scope.cancel_scope.cancel()  # the watcher is done with

    async def watch(scope: anyio.abc.TaskGroup, signals: Any) -> None:
        nonlocal interrupted
        async for _number in signals:
            interrupted = True
            scope.cancel_scope.cancel()
            return

    try:
        with anyio.open_signal_receiver(signal.SIGINT, signal.SIGTERM) as signals:
            async with anyio.create_task_group() as group:
                group.start_soon(watch, group, signals)
                group.start_soon(run_body, group)
    finally:
        for number, old in previous.items():
            signal.signal(number, signal.SIG_DFL if old is None else old)
    return (result[0] if result and not interrupted else None), interrupted
