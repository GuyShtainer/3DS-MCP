"""``n3ds_together``: one call, a list of steps per console, the consoles side by side (mc-together).

* There is no second road to a console. Every step is an existing tool run through ``Dispatcher._run_on`` on its own console's slot, with a step
  token derived from the call's one ``FenceToken``, so that console's lock, latch, pin, lease, grants and live-link proof apply as for a single call.
* The step tools are the frozen list ``gate.TOGETHER_STEP_TOOLS``. A permission rule of the client sees only ``n3ds_together``, never the inner
  name: that is why the list is short and holds nothing that removes, installs, restarts, launches or nests another call.
* Every plan is checked before the first packet. A step that is not OK ends its own console's list only.
* A stop ends every list: ``n3ds_stop`` or ``n3ds_neutral`` (seen by an observer on every gate), or a key in the guard window (the guard's
  count, read with each step's status). No step that starts, and no script not yet sent, goes out after it.
* One time bound for the whole call (``BOUND_S``); a console still busy when it runs out is UNKNOWN and latched.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import anyio

from threeds_mcp.screens.tools import JOINT_STEP_QUALITY, jpeg_start
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import TOGETHER_STEP_TOOLS, FenceToken, GateSession, JointCall
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, refused, unknown
from threeds_mcp.server.spec import Kind, ToolSpec

if TYPE_CHECKING:
    from threeds_mcp.server.dispatch import ConsoleSlot, Dispatcher

LOG = logging.getLogger("threeds_mcp.server")
TOGETHER_TOOL = "n3ds_together"
PLANS_MAX = 6
STEPS_MAX = 8
WAIT_MAX_S = 10.0  # the longest ``timeout`` of a ``n3ds_wait_for_change`` step, and its value when none is given
BOUND_S = 600.0  # the whole call; under the longest single-tool budget (the save copy's 1800 s)
STEP_DATA_MAX = 16 * 1024  # one step's data in the reply; longer is cut, so 48 steps stay inside the reply budget
LINE_TEXT_MAX = 300  # a bad step's text in the console's line
STOP_TOOLS = frozenset({"n3ds_stop", "n3ds_neutral"})  # either one, for any console, ends every list of a running call
_WORST = (ResultClass.UNKNOWN, ResultClass.FAILED, ResultClass.REFUSED, ResultClass.OK)


@dataclass(frozen=True)
class _Step:
    spec: ToolSpec
    args: Mapping[str, Any]
    fast_jpeg: bool = False  # a screenshot with no format named: JPEG from a lower quality


@dataclass
class _Lane:
    """One console's list and what became of it."""

    slot: ConsoleSlot
    steps: list[_Step]
    results: list[ToolResult] = field(default_factory=list)
    spans: list[tuple[float, float]] = field(default_factory=list)  # (from, to) of each step that had the console, on ``time.monotonic``
    token: FenceToken | None = None  # the step in flight
    done: bool = False

    @property
    def bad(self) -> ToolResult | None:
        return next((r for r in self.results if r.cls is not ResultClass.OK), None)


class _BadPlan(Exception):
    """A plan that is refused before anything is sent."""

    def __init__(self, text: str, reason: Reason = Reason.BAD_ARGUMENT) -> None:
        super().__init__(text)
        self.reason = reason


# ---- checking ------------------------------------------------------------------------------------------------------------------------
def _check(dispatcher: Dispatcher, plans: object) -> list[_Lane]:
    """Every plan as a ``_Lane``, or ``_BadPlan``. Nothing is sent here."""
    if not isinstance(plans, list) or not 1 <= len(plans) <= PLANS_MAX:
        raise _BadPlan(f"plans is a list of 1 to {PLANS_MAX} consoles")
    lanes: list[_Lane] = []
    seen: set[str] = set()
    for plan in plans:
        if not isinstance(plan, dict) or set(plan) != {"console", "steps"}:
            raise _BadPlan("each plan is {console, steps}")
        slot = _slot(dispatcher, plan["console"])
        if slot.console_id in seen:
            raise _BadPlan(f"{slot.console_id} is named twice")
        seen.add(slot.console_id)
        steps = plan["steps"]
        if not isinstance(steps, list) or not 1 <= len(steps) <= STEPS_MAX:
            raise _BadPlan(f"{slot.console_id}: steps is a list of 1 to {STEPS_MAX} steps")
        lanes.append(_Lane(slot, [_step(slot, number, step) for number, step in enumerate(steps, 1)]))
    return lanes


def _slot(dispatcher: Dispatcher, console: object) -> ConsoleSlot:
    if not isinstance(console, str) or console not in dispatcher.configured:
        raise _BadPlan("that console id is not configured; n3ds_status lists the ids", Reason.CONSOLE_UNKNOWN)
    slot = dispatcher.slots.get(console)
    if slot is None:
        raise _BadPlan(f"{console} is configured but not enabled", Reason.CONSOLE_DISABLED)
    return slot


def _step(slot: ConsoleSlot, number: int, step: object) -> _Step:
    """One step, its arguments checked as the SDK checks a single call's (an unknown key is refused, never dropped)."""
    where = f"{slot.console_id} step {number}"
    if not isinstance(step, dict) or "tool" not in step or not set(step) <= {"tool", "args"}:
        raise _BadPlan(f"{where}: a step is {{tool, args}}")
    name = step["tool"]
    if not isinstance(name, str) or name not in TOGETHER_STEP_TOOLS:
        raise _BadPlan(f"{where}: the tool is not one of {', '.join(sorted(TOGETHER_STEP_TOOLS))}; make it a single call")
    spec = slot.registry.spec(name)
    if spec is None or name not in slot.registry.names():
        raise _BadPlan(f"{where}: {name} is not registered", Reason.NOT_REGISTERED)
    args = step.get("args", {})
    if not isinstance(args, dict):
        raise _BadPlan(f"{where}: args is an object")
    extra = sorted(str(key) for key in args if key == "console" or key not in slot.registry.parameters(spec))
    if extra:
        raise _BadPlan(f"{where}: {name} takes no argument {', '.join(extra)}")
    try:
        checked = _limited(name, args, slot.registry.validate_args(spec, args))
        spec.budget_for(checked)
    except ValueError as exc:
        raise _BadPlan(f"{where}: {exc}") from exc
    fast = name == "n3ds_screenshot" and "format" not in args and "format" in checked
    if fast:
        checked["format"] = "jpeg"
    return _Step(spec, checked, fast)


def _limited(name: str, given: Mapping[str, Any], checked: dict[str, Any]) -> dict[str, Any]:
    """The narrowings of a step: a screenshot takes the link route only (no menu macro), a screen shows both screens unless
    one is named, a wait is short."""
    if name == "n3ds_screen" and "which" not in given:
        checked["which"] = "both"
    if name == "n3ds_screenshot":
        if "route" in given and checked["route"] != "link":
            raise ValueError('a screenshot step takes route "link" only')
        checked["route"] = "link"
    if name == "n3ds_wait_for_change":
        if "timeout" not in given:
            checked["timeout"] = WAIT_MAX_S
        if not 0 < checked["timeout"] <= WAIT_MAX_S:
            raise ValueError(f"the timeout of a wait step is at most {WAIT_MAX_S:g} s")
    return checked


# ---- running -------------------------------------------------------------------------------------------------------------------------
async def _run_lane(dispatcher: Dispatcher, lane: _Lane, token: FenceToken, joint: JointCall, tool_use_id: str | None) -> None:
    """One console's steps in order, stopping at the first that is not OK. A fault here never reaches the other consoles."""
    for step in lane.steps:
        lane.token = token.for_together_step(step.spec.name, joint)
        quality = jpeg_start.set(JOINT_STEP_QUALITY if step.fast_jpeg else None)
        try:
            result = await dispatcher._run_on(lane.slot, step.spec, step.args, tool_use_id, lane.token)  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001 - as the all-consoles forms: that console latches, the others go on
            LOG.exception("%s on %s raised", step.spec.name, lane.slot.console_id)
            text = f"{step.spec.name} on {lane.slot.console_id} raised {type(exc).__name__}"
            await dispatcher._latch(lane.slot, text)  # noqa: SLF001
            result = unknown(Reason.INTERNAL, text, latch=text)
        finally:
            jpeg_start.reset(quality)
        _close_span(lane)
        lane.results.append(result)
        if result.cls is not ResultClass.OK:
            break
    lane.done = True


def _close_span(lane: _Lane) -> None:
    """The step in flight ended: count it from when it had its console (a step refused before that was never in flight)."""
    if lane.token is not None and lane.token.entered:
        lane.spans.append((lane.token.entered, time.monotonic()))
    lane.token = None


async def run_together(dispatcher: Dispatcher, kwargs: Mapping[str, Any], tool_use_id: str | None, token: FenceToken) -> ToolResult:
    """The body of ``n3ds_together``; the dispatcher has consumed the call's one hook record (``token``)."""
    try:
        lanes = _check(dispatcher, kwargs.get("plans"))
    except _BadPlan as exc:
        return refused(exc.reason, f"{exc} (nothing was sent)")
    joint = JointCall()

    def saw(name: str, kind: Kind, call_id: str) -> None:
        if name in STOP_TOOLS:
            joint.stopped_by = joint.stopped_by or name

    removers = [slot.gate.add_observer(saw) for slot in dispatcher.slots.values()]  # before the first await: no stop is missed
    started = time.monotonic()
    try:
        for lane in lanes:
            status = await lane.slot.gate.console.guard.status()
            if not status.reachable:  # without the count a stop key in the guard window could not end the lists later
                return refused(Reason.GUARD_UNREACHABLE, f"the guard of {lane.slot.console_id} did not answer (nothing was sent)")
            joint.person_stops[lane.slot.console_id] = status.person_stops
        with anyio.move_on_after(BOUND_S) as scope:
            async with anyio.create_task_group() as tasks:
                for lane in lanes:
                    tasks.start_soon(_run_lane, dispatcher, lane, token, joint, tool_use_id)
    finally:
        for remove in removers:
            remove()
    if scope.cancelled_caught:
        for lane in lanes:
            if not lane.done:
                text = f"{TOGETHER_TOOL} did not settle within {BOUND_S:.0f} s on {lane.slot.console_id}"
                await dispatcher._latch(lane.slot, text)  # noqa: SLF001
                _close_span(lane)
                lane.results.append(unknown(Reason.DEADLINE, text, latch=text))
    return _reply(lanes, started, time.monotonic())


# ---- the reply -----------------------------------------------------------------------------------------------------------------------
def overlap_s(spans: Sequence[Sequence[tuple[float, float]]]) -> float:
    """The seconds during which two or more consoles each had a step in flight (one console's own steps never overlap)."""
    edges = sorted(edge for lane in spans for a, b in lane for edge in ((a, 1), (b, -1)))
    total, active, since = 0.0, 0, 0.0
    for at, change in edges:
        if active >= 2:
            total += at - since
        active, since = active + change, at
    return total


def _record(step: _Step, result: ToolResult) -> dict[str, Any]:
    data = dict(result.data)
    size = len(json.dumps(data, default=str))
    if size > STEP_DATA_MAX and "paths" not in data:
        data = {"cut": f"{size} bytes left out; run this step as a single call for all of it"}
    return {"tool": step.spec.name, "class": result.cls.value,
            "reason": None if result.reason is None else result.reason.value, "text": result.text, "data": data}  # fmt: skip


def _shown_step(result: ToolResult, record: dict[str, Any]) -> dict[str, Any]:
    """How a step reads in the reply: an OK one is its line and what data says something; any other is its whole record."""
    if result.cls is not ResultClass.OK or result.latch is not None:
        return record
    data = record["data"]
    if result.shown is not None and "cut" not in data:
        data = dict(result.shown(data))
    words = " ".join(record["text"].split())
    line = {"step": f"{record['tool']} OK" + (f": {words}" if words else "")}
    return {**line, "data": data} if data else line


def _console_report(lane: _Lane, started: float) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """The console's line, its data, and its steps as the reply shows them."""
    ok_steps = sum(1 for r in lane.results if r.cls is ResultClass.OK)
    bad = lane.bad
    first = round(lane.spans[0][0] - started, 2) if lane.spans else None
    last = round(lane.spans[-1][1] - started, 2) if lane.spans else None
    head = "OK" if bad is None else bad.cls.value
    line = f"{lane.slot.console_id}: {head} {ok_steps}/{len(lane.steps)} steps"
    line += ", never started" if first is None else f", from +{first:.2f} s to +{last:.2f} s"
    first_bad = None
    if bad is not None:
        at = lane.results.index(bad)
        why = "" if bad.reason is None else f" {bad.reason.value}"
        text = " ".join(bad.text.split())[:LINE_TEXT_MAX]
        line += f"; step {at + 1} ({lane.steps[at].spec.name}): {bad.cls.value}{why}: {text}".rstrip(": ")
        first_bad = at + 1
    data = {"steps_done": ok_steps, "steps": len(lane.steps), "start_s": first, "end_s": last, "first_bad_step": first_bad,
            "results": [_record(step, result) for step, result in zip(lane.steps, lane.results, strict=False)]}  # fmt: skip
    shown = [_shown_step(result, record) for result, record in zip(lane.results, data["results"], strict=True)]
    return line, data, shown


def _reply(lanes: Sequence[_Lane], started: float, ended: float) -> ToolResult:
    from threeds_mcp.screens.tools import ImageResult  # noqa: PLC0415 - deferred, as in gate.py (import cycle)

    lines, consoles, steps_shown = [], {}, {}
    images: list[tuple[str, bytes]] = []
    for lane in lanes:
        line, consoles[lane.slot.console_id], steps_shown[lane.slot.console_id] = _console_report(lane, started)
        lines.append(line)
        for number, result in enumerate(lane.results, 1):
            images += [(f"{lane.slot.console_id} step {number} {name}", png) for name, png in getattr(result, "images", ())]
    total = ended - started
    one_by_one = sum(b - a for lane in lanes for a, b in lane.spans)
    overlap = overlap_s([lane.spans for lane in lanes])
    lines.append(f"total {total:.2f} s; one by one {one_by_one:.2f} s; overlap {overlap:.2f} s")
    every = [result for lane in lanes for result in lane.results]
    worst = min(every, key=lambda r: _WORST.index(r.cls))
    latch = next((r.latch for r in every if r.latch), None)
    cls = worst.cls
    if cls is ResultClass.REFUSED and any(result.cls is ResultClass.OK for result in every):
        cls = ResultClass.FAILED  # REFUSED means nothing was sent; a step of this call ran
        lines.append("some steps ran: do not send the whole plan again; each console's line says how far it got")
    data = {"total_s": round(total, 2), "one_by_one_s": round(one_by_one, 2), "overlap_s": round(overlap, 2), "consoles": consoles}

    def shown(whole: Mapping[str, Any]) -> dict[str, Any]:
        short = {cid: {**console, "results": steps_shown[cid]} for cid, console in whole["consoles"].items()}
        return {**whole, "consoles": short}

    return ImageResult(cls, worst.reason, "\n".join(lines), data, latch, tuple(images), shown=shown)


# ---- the registry entry --------------------------------------------------------------------------------------------------------------
async def _stub(session: GateSession, plans: list[dict[str, Any]]) -> ToolResult:
    """Run short step lists on several consoles side by side, in one call. `plans` is a list of {console, steps}: 1 to 6 consoles, each
    named once and enabled, and 1 to 8 steps each; a step is {tool, args}, with the same args as the single call (no `console` in
    them). Each console runs its own steps in order. The tools a step may use: n3ds_screenshot (the link route only; a JPEG unless `format` is named), n3ds_screen
    (both screens unless `which` is named), n3ds_ls, n3ds_exists, n3ds_hash, n3ds_get, n3ds_put, n3ds_title_list, n3ds_press,
    n3ds_circle, n3ds_cstick and n3ds_wait_for_change (`timeout` at most 10 s, 10 when
    none is given; it reads a running stream of that screen only). So a press and the look after it are one call. Anything else stays a single call. Everything is checked before anything is sent. Every step passes its own
    console's lock, latch, lease, grants and link proof like a single call. A step that is not OK ends that console's list only;
    UNKNOWN latches that console only. n3ds_stop, n3ds_neutral or a stop key in the guard window ends every list. In unattended
    mode a step cannot look, so A or a touch outside a listed app is refused: make it a single call. The whole call is bounded at 600 s: a console still busy then is UNKNOWN and latched.
    The reply has one line per console (steps done, start, end, the first step that was not OK), then the total time, the time the
    same steps take one by one, and the seconds two or more consoles worked at once; each step's answer and each screenshot's file
    path are in the data. The answer is REFUSED only when no step ran; after any step that ran it is FAILED or UNKNOWN."""
    return refused(Reason.INTERNAL, "n3ds_together runs through the slot dispatcher only")


def together_spec() -> ToolSpec:
    """The registry entry of ``n3ds_together`` (group ``all``): CONSOLE kind, no ``console`` argument. The dispatcher runs it."""
    return ToolSpec(TOGETHER_TOOL, _stub, Kind.CONSOLE, _stub.__doc__ or "", ToolBudget.of(BOUND_S))
