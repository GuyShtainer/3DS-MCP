"""``n3ds_hold`` (AT1b): one input script in which a button, the touch screen or the circle pad may be held longer than
the short cap, because the app's manifest says so (``max_hold_ms``, accepted by the user).

The console keeps the last pad state it received until a new one arrives, and input goes over UDP while reads go over TCP,
so "a read answered" does not say that the final neutral arrived. A script that holds something longer than the short cap
is therefore OK only after ``prove_released``: the app's frame counter answers, a fresh neutral goes out AFTER that first
good answer, and the counter still moves afterwards. Only that proof calls ``session.settle``.

After a play the gate turns a raised ``Refused``, a deadline or an error into UNKNOWN + latch unless ``settle`` was called
since, so this tool RETURNS ``failed(...)`` after a play and never raises ``Refused`` there. The UNKNOWN latch is never
weakened: no clear, no retry, and an UNKNOWN becomes FAILED only with the proof named in ``prove_released``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import anyio

from threeds_mcp.gdb.client import GdbClient, GdbError, HaltExpired
from threeds_mcp.gdb.front import advancing, boot_and_start, read_frame
from threeds_mcp.gdb.proof import G_FRAME_GAP_S
from threeds_mcp.gdb.tools import CATCH_READ_REASONS, _after_halt_expiry
from threeds_mcp.input._rules import (
    RELEASE_TICKS,
    ComboSource,
    check_script,
    configured_combo,
    forbidden_combos,
    held_set,
    hold_cap_ms,
    is_neutral,
)
from threeds_mcp.input.tools import MOVE_TAIL_MS, play_budget
from threeds_mcp.script import SCRIPT_MAX_TICKS, STEP_MAX_MS, ScriptError, Step, neutral_step, step_from_dict, ticks_for
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.facade import CalibrationFacade, Manifest
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ToolResult, Unknown, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec

FRONT_GAP_S = G_FRAME_GAP_S  # the two reads of the front proof before the play
FRESH_GAP_S = 0.3
RETRY_GAP_S = 0.5  # one more front proof after this pause: a loading screen also stops the counter
SPLIT_HINT = (
    "One step is at most 2000 ms and every step is rounded up to a whole tick (a tick is 1/60 s), so the total "
    "can pass the limit: split a hold into steps whose ms are multiples of 50"
)  # the pause between the fresh neutral and the second answer
_BOOT_TRIP_S = 10.0 + 30.0  # the same fixed terms ``n3ds_peek`` budgets for a boot read
_LIST_TRIPS = 3  # ``n3ds_processes`` budgets three round trips of the RSP timeout
_SPARE_S = 1.0
HOLD_REASONS = CATCH_READ_REASONS | frozenset(
    {Reason.CONTEXT_UNKNOWN, Reason.PLAY_FAILED, Reason.EXPECT_FAILED, Reason.GDB_UNAVAILABLE, Reason.DEADLINE}
)
STILL_HELD = (
    "an input may still be held on the console. Clearing the latch sends no neutral: when the network is back, "
    "call n3ds_neutral first, then let the user clear the latch"
)


def _bad(text: str) -> Refused:
    return Refused(Reason.BAD_ARGUMENT, text)


def longest_hold_ticks(script: tuple[Step, ...]) -> int:
    """The longest run, in 60 Hz ticks, of any one digital input (a gap under ``RELEASE_TICKS`` joins the run)."""
    runs: dict[str, int] = {}
    gaps: dict[str, int] = {}
    longest = 0
    for step in script:
        held, ticks = held_set(step), ticks_for(step.ms)
        for name in list(runs):
            if name in held:
                continue
            gaps[name] = gaps.get(name, 0) + ticks
            if gaps[name] >= RELEASE_TICKS:
                del runs[name], gaps[name]
        for name in held:
            runs[name] = runs.get(name, 0) + gaps.pop(name, 0) + ticks
            longest = max(longest, runs[name])
    return longest


def _ms_of(ticks: int) -> int:
    return round(ticks * 1000 / 60)


def _held_longer_than_short_cap(script: tuple[Step, ...], short_cap_ms: int) -> bool:
    """True when the script breaks the short hold rule of the other input tools (the rules module is the one judge)."""
    try:
        check_script(script, combos=(), cap_ms=short_cap_ms, allow_touch=True)
    except Refused:
        return True
    return False


def _script_of(raw: object) -> list[Step]:
    if not isinstance(raw, (list, tuple)) or not raw:
        raise _bad("give at least one step: [{buttons: [...], ms, touch?, cpad?, cstick?}]")
    try:
        parsed = [step_from_dict(item) for item in raw]
    except ScriptError as exc:
        raise _bad(f"invalid step: {exc}") from exc
    if any(name.upper() == "HOME" for step in parsed for name in step.buttons):
        raise _bad("the HOME button is never part of a hold; use n3ds_home")
    if not is_neutral(parsed[-1]):
        parsed.append(neutral_step(MOVE_TAIL_MS))
    return parsed


class _Plan:
    """Everything about one call that is decidable without a packet."""

    def __init__(self, script: tuple[Step, ...], long_hold: bool) -> None:
        self.script = script
        self.long_hold = long_hold


def _check(manifest: Manifest, parsed: list[Step], calibration: CalibrationFacade, combo_source: ComboSource) -> _Plan:
    """Steps 1 and 2 of the brief: the rules, against the manifest's ``max_hold_ms`` or today's short cap."""
    combos = forbidden_combos(combo_source)
    short = hold_cap_ms(calibration)
    limit = int(manifest.max_hold_ms)
    if limit:
        try:
            script = check_script(parsed, combos=combos, cap_ms=limit, allow_touch=True, hard_max_ticks=ticks_for(limit))
        except Refused as exc:
            if exc.reason is Reason.BAD_ARGUMENT:
                raise _bad(f"{exc.text}. {SPLIT_HINT}") from exc
            raise
    else:
        try:
            script = check_script(parsed, combos=combos, cap_ms=short, allow_touch=True)
        except Refused as exc:
            if exc.reason is Reason.BAD_ARGUMENT and _only_the_hold_is_long(parsed):
                raise _bad(
                    f"{exc.text}. A longer hold needs max_hold_ms in the app's manifest file for {manifest.name}; "
                    "the user must accept it (n3ds_manifest_accept)"
                ) from exc
            raise
    return _Plan(script, _held_longer_than_short_cap(script, short))


def _only_the_hold_is_long(parsed: list[Step]) -> bool:
    """True when the script would pass with the longest hold the script limit allows (so the hold length was the refusal)."""
    try:
        check_script(parsed, combos=(), cap_ms=SCRIPT_MAX_TICKS * 17, allow_touch=True, hard_max_ticks=SCRIPT_MAX_TICKS)
    except Refused:
        return False
    return True


def _hold_budget(calibration: CalibrationFacade):
    def budget(args: Mapping[str, Any]) -> ToolBudget:
        try:
            durations = [step.ms for step in _script_of(args["steps"])]
        except (Refused, KeyError, TypeError):
            durations = [100]  # the body refuses the arguments; nothing is sent
        halt, rsp = calibration.param("halt_budget_s"), calibration.param("rsp_timeout_s")
        per_read = halt + rsp
        reads = _BOOT_TRIP_S + 6 * per_read  # the boot read, and the 6 frame reads: 2 + 2 of the front proof and 2 of the release proof
        lists = 2 * _LIST_TRIPS * rsp  # the process list twice
        extra = reads + lists + 2 * FRONT_GAP_S + RETRY_GAP_S + FRESH_GAP_S + _SPARE_S
        return ToolBudget.of(play_budget(durations).deadline_s + extra)

    return budget


def _read_timeout_s(calibration: CalibrationFacade) -> float:
    return calibration.param("halt_budget_s") + calibration.param("rsp_timeout_s") + _SPARE_S


async def _frame_or_none(client: GdbClient, app: str, boot: Any, limit_s: float) -> int | None:
    try:
        with anyio.fail_after(limit_s):
            return await read_frame(client, app, boot)
    except HaltExpired:  # a GdbError, but never "gone or unreadable": the app may stand still (``_released`` judges it)
        raise
    except (GdbError, Refused, TimeoutError, OSError):
        return None


async def _processes_or_none(client: GdbClient, limit_s: float) -> list[Any] | None:
    try:
        with anyio.fail_after(limit_s):
            return await client.processes()
    except HaltExpired:  # a GdbError, but never "gone or unreadable": the app may stand still (``_released`` judges it)
        raise
    except (GdbError, Refused, TimeoutError, OSError):
        return None


def _unproven(why: str) -> Unknown:
    return Unknown(Reason.DEADLINE, f"{why}; {STILL_HELD}")


async def prove_released(
    session: GateSession, client: GdbClient, app: str, boot: Any, outcome: Any, done: ToolResult, *, limit_s: float
) -> ToolResult:
    """The proof after a play that held something longer than the short cap (also when the play failed). ``done`` is the
    result to answer when the play was ok. Order, with a fresh neutral only AFTER the first good answer:

    * the frame counter answers, a fresh neutral is acknowledged, 0.3 s later it answers again: the values differ, then
      ``settle`` and ``done`` (FAILED ``PLAY_FAILED`` when the play had failed); equal, then ``settle`` and FAILED
      ``EXPECT_FAILED``;
    * the counter does not answer, but the process list does (twice around a fresh neutral): ``settle`` and FAILED
      ``GDB_UNAVAILABLE`` (the app is gone or unreadable; the input is released);
    * anything else (no acknowledgement, no second answer, no answer at all): UNKNOWN ``DEADLINE``, which latches.

    ``settle`` is called only where the proof is complete. An expired halt raises ``HaltExpired`` for ``_released``."""
    first = await _frame_or_none(client, app, boot, limit_s)
    if first is not None:
        if not await session.fresh_neutral():
            raise _unproven("the guard did not acknowledge the fresh neutral")
        await anyio.sleep(FRESH_GAP_S)
        second = await _frame_or_none(client, app, boot, limit_s)
        if second is None:
            raise _unproven("the app's frame counter did not answer after the fresh neutral")
        if first != second:
            session.settle(f"{app}: frames advance after a fresh neutral")
            if outcome.ok:
                return done
            return failed(Reason.PLAY_FAILED, outcome.error)
        session.settle(f"{app}: released: two answers around a fresh neutral")
        return failed(Reason.EXPECT_FAILED, f"{app}: the app answers but its frames stand still")
    if await _processes_or_none(client, limit_s) is None:
        raise _unproven(f"{app} gave no answer after the hold, and neither did the process list")
    if not await session.fresh_neutral():
        raise _unproven("the guard did not acknowledge the fresh neutral")
    await anyio.sleep(FRESH_GAP_S)
    if await _processes_or_none(client, limit_s) is None:
        raise _unproven("the process list did not answer after the fresh neutral")
    session.settle(f"{app}: released: the process list answered around a fresh neutral")
    return failed(Reason.GDB_UNAVAILABLE, f"{app}: the app is gone or unreadable after the hold; the input is released")


async def _released(
    session: GateSession, client: GdbClient, app: str, process: str, boot: Any, outcome: Any, done: ToolResult,
    *, limit_s: float, expired: HaltExpired | None = None,
) -> ToolResult:  # fmt: skip
    """``prove_released``, with the one rule for an expired halt (``expired``: one a sample already hit): UNKNOWN unless
    frames advance; then the proof once more, FAILED deadline, never OK. A second expiry is UNKNOWN."""
    if expired is None:
        try:
            return await prove_released(session, client, app, boot, outcome, done, limit_s=limit_s)
        except HaltExpired as exc:
            expired = exc
    try:
        answer = await _after_halt_expiry(session, client, process, expired)
    except Unknown as exc:
        raise _unproven(exc.text) from exc
    try:
        await prove_released(session, client, app, boot, outcome, done, limit_s=limit_s)
    except HaltExpired as again:
        raise _unproven(f"the halt budget ran out again after the hold: {again}") from again
    return answer


def build_hold_tools(client: GdbClient, calibration: CalibrationFacade, combo_source: ComboSource = configured_combo) -> list[ToolSpec]:
    """The ``n3ds_hold`` spec. Not part of ``input_specs()``: that list is pinned in ``tests/test_input_tools.py``."""

    def plan(app: str, steps: object) -> _Plan:
        parsed = _script_of(steps)
        manifest = client.resolve_target(app)  # a manifest that waits for the user's yes is refused here
        return _check(manifest, parsed, calibration, combo_source)

    def precheck(args: Mapping[str, Any]) -> None:
        plan(str(args.get("app", "")), args.get("steps"))

    async def n3ds_hold(session: GateSession, app: str, steps: list[dict[str, Any]]) -> ToolResult:
        """Play ONE input script in an app whose manifest allows long holds (max_hold_ms, accepted by the user), then prove
        the input is released. A step is {buttons: [..], ms, touch: [x, y]?, cpad: [x, y]?, cstick: [x, y]?}; ms is 17 to 2000
        per step and the whole script at most the manifest's max_hold_ms. A neutral tail is added when the last step is not neutral. Never HOME, never the
        menu combo. Without max_hold_ms in the manifest a hold is limited like n3ds_press. The app must be in front with
        a frame counter that moves; after a long hold the tool reads that counter, sends a fresh neutral and reads it again.
        Example, ZR held and the C-stick turned for 2 s: app="myapp", steps=[{"buttons": ["ZR"], "ms": 2000, "cstick": [1.0, 0.0]}].
        A moving finger: 33 or 50 ms per touch step, each step with the next point."""
        script_plan = plan(app, steps)
        script = script_plan.script
        manifest = client.resolve_target(app)
        limit_s = _read_timeout_s(session.console.calibration)
        try:
            boot, _start = await boot_and_start(client, app)
            front = await advancing(client, app, boot, gap_s=FRONT_GAP_S)
            if not front:  # one retry, nothing sent between: a loading pause also stops the counter
                await anyio.sleep(RETRY_GAP_S)
                front = await advancing(client, app, boot, gap_s=FRONT_GAP_S)
        except HaltExpired as exc:
            return await _after_halt_expiry(session, client, manifest.process_name, exc)
        except GdbError as exc:
            raise Refused(exc.reason, f"{app}: the front proof could not read the app: {exc}") from exc
        if not front:
            raise Refused(Reason.CONTEXT_UNKNOWN, f"{app} is not proven in front: its frame counter does not advance")
        outcome = await session.play(script)
        ticks = sum(ticks_for(step.ms) for step in script)
        data = {
            "total_ms": _ms_of(ticks),
            "steps": len(script),
            "held_max_ms": _ms_of(longest_hold_ticks(script)),
            "released": "proven" if script_plan.long_hold else "short hold",
        }
        done = ok(f"held {len(script)} steps in {app}", **data)
        if not script_plan.long_hold:
            return done if outcome.ok else failed(Reason.PLAY_FAILED, outcome.error)
        return await _released(session, client, app, manifest.process_name, boot, outcome, done, limit_s=limit_s)

    return [
        ToolSpec(
            "n3ds_hold", n3ds_hold, Kind.CONSOLE, n3ds_hold.__doc__ or "", _hold_budget(calibration), needs_gdb=True,
            requires_flag="gdb_attach", precheck=precheck, reasons=HOLD_REASONS,
        )
    ]  # fmt: skip
