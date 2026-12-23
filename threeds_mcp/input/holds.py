"""``n3ds_hold`` (AT1b): one input script in which a button, the touch screen or the circle pad may be held longer than
the short cap, because the app's manifest says so (``max_hold_ms``, accepted by the user).

The console keeps the last pad state it received until a new one arrives, and input goes over UDP while reads go over TCP,
so "a read answered" does not say that the final neutral arrived. A script that holds something longer than the short cap
is therefore OK only after ``prove_released``: the app's frame counter answers, a fresh neutral goes out AFTER that first
good answer, and the counter still moves afterwards. Only that proof calls ``session.settle``.

After a play the gate turns a raised ``Refused``, a deadline or an error into UNKNOWN + latch unless ``settle`` was called
since, so this tool RETURNS ``failed(...)`` after a play and never raises ``Refused`` there. The UNKNOWN latch is never
weakened: no clear, no retry, and an UNKNOWN becomes FAILED only with the proof named in ``prove_released``.

``samples`` (AT2) read variables and take pictures while the script plays (``input/samples.py``). A halt that ran out, in a
sample or in the proof, is UNKNOWN unless frames advance; then the proof is made once more and the answer is FAILED deadline.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.gdb.client import GdbClient, GdbError, HaltExpired
from threeds_mcp.gdb.front import advancing, boot_and_start, read_frame
from threeds_mcp.gdb.proof import G_FRAME_GAP_S, RESUME_PROOF_LIMIT_S
from threeds_mcp.gdb.tools import CATCH_READ_REASONS, _after_halt_expiry, decode_typed, peek_length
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
from threeds_mcp.input.samples import (
    PICTURE_TAIL_S,
    ProcessGone,
    Sample,
    SampleRun,
    Spans,
    held_spans,
    parse_samples,
    run_samples,
)
from threeds_mcp.input.tools import MOVE_TAIL_MS, play_budget
from threeds_mcp.link import client as link_client
from threeds_mcp.link.frames import SCREEN_BOTTOM, SCREEN_TOP
from threeds_mcp.manifests.boot import process_key
from threeds_mcp.screens.image import ImageError, Pixels
from threeds_mcp.screens.macro import MacroResult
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
    {Reason.CONTEXT_UNKNOWN, Reason.PLAY_FAILED, Reason.EXPECT_FAILED, Reason.GDB_UNAVAILABLE, Reason.DEADLINE,
     Reason.PROBE_HUSHED, Reason.PROBE_ABSENT}
)  # fmt: skip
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
        self.samples: tuple[Sample, ...] = ()
        self.total_ms = 0  # the caller's script, without the neutral tail
        self.spans: Spans = held_spans(script)  # when something is held: what a sample is judged against
        self.reads: dict[str, tuple[str, int]] = {}  # sampled name -> (type, bytes)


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
    plan = _Plan(script, _held_longer_than_short_cap(script, short))
    if not plan.spans:
        raise _bad("nothing is held in these steps")
    return plan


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
        # after an expired halt: the resume proof, then the release proof once more
        again = RESUME_PROOF_LIMIT_S + 2 * per_read + lists + FRESH_GAP_S
        extra = reads + lists + 2 * FRONT_GAP_S + RETRY_GAP_S + FRESH_GAP_S + again + _SPARE_S
        samples = args.get("samples")
        kinds = {key for item in samples if isinstance(item, dict) for key in item} if isinstance(samples, (list, tuple)) else set()
        if "read" in kinds:  # a read that is still running when the play ends, and one process list after a failed one
            extra += per_read + _LIST_TRIPS * rsp
        if "shot" in kinds:
            extra += PICTURE_TAIL_S + link_client.CONNECT_TIMEOUT_S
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
    frames advance; then the proof once more, FAILED deadline, never OK; FAILED with the proof's own reason when it finds the
    app standing still or gone. A second expiry is UNKNOWN."""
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
        proof = await prove_released(session, client, app, boot, outcome, done, limit_s=limit_s)
    except HaltExpired as again:
        raise _unproven(f"the halt budget ran out again after the hold: {again}") from again
    if proof.reason in (Reason.EXPECT_FAILED, Reason.GDB_UNAVAILABLE):  # the app stands still or is gone: ``answer`` says it advances
        return failed(proof.reason, f"{expired}; then {proof.text}", halt_s=round(expired.halt_s, 3))
    return answer


async def _raise_if_gone(client: GdbClient, process: str, why: Exception) -> None:
    """``ProcessGone`` when the process list answers without ``process``; a list that cannot be read proves nothing."""
    try:
        found = await client.processes()
    except HaltExpired:
        raise
    except (GdbError, Refused, TimeoutError, OSError):
        return
    if all(process_key(p.name) != process_key(process) for p in found):
        raise ProcessGone(f"{process} is not in the process list any more: {why}") from why


def _take_picture(screen: str, deadline_s: float) -> Pixels:
    """One exact screenshot over the link (blocking). ``LinkNotPaired`` without a key, ``LinkError("torn")`` for a tear."""
    try:
        target = link_client.default_link_target()
    except Exception:  # noqa: BLE001 - an unreadable config means "no link target here": nothing was sent
        target = None
    if target is None:
        raise link_client.LinkNotPaired("no link key")
    with link_client.LinkClient(target.host, target.port, target.key) as link:
        got = link.shot_exact(SCREEN_TOP if screen == "top" else SCREEN_BOTTOM, deadline_s=deadline_s)
    if got.late_torn or any(header.torn for header in got.headers.values()):
        raise link_client.LinkError("torn")
    pixels = got.pixels.get(screen)
    if pixels is None:
        raise link_client.LinkError(f"the link screenshot had no {screen} picture")
    return pixels


async def link_picture(screen: str, deadline_s: float) -> Pixels:
    """``_take_picture`` in a thread that a cancel leaves behind: without that the abort waits for the thread too."""
    return await anyio.to_thread.run_sync(_take_picture, screen, deadline_s, abandon_on_cancel=True)


async def _no_picture(screen: str, deadline_s: float) -> Pixels:
    raise link_client.LinkNotPaired("no picture route is wired")


def _store_pictures(screens: Any, run: SampleRun, anchor: float, spans: Spans) -> None:
    """Write the pictures into the run folder once ``during`` is final. A failed write is that sample's error."""
    for record in run.records:
        if record.pixels is None:
            continue
        stem = "hold-during" if record.row(anchor, spans)["during"] else "hold-late"
        screen = record.sample.shot
        try:
            shot = screens.to_shot_result(MacroResult(stem=stem, pixels={screen: record.pixels}))
            if screen not in shot.paths:
                record.error = shot.note or shot.status
                continue
            record.file = Path(shot.paths[screen]).name
            record.sha256 = hashlib.sha256(shot.images[screen]).hexdigest()
        except (OSError, ImageError) as exc:
            record.error = f"the picture was not stored: {exc}"


def build_hold_tools(
    client: GdbClient, calibration: CalibrationFacade, combo_source: ComboSource = configured_combo, *,
    hush_check: Callable[[Any], None] | None = None, shot: Callable[[str, float], Awaitable[Pixels]] = _no_picture,
) -> list[ToolSpec]:  # fmt: skip
    """The ``n3ds_hold`` spec. ``hush_check`` is ``ProbeService.check_hush``; ``shot`` takes one screen's picture (wired:
    ``link_picture``). Not part of ``input_specs()``: that list is pinned in ``tests/test_input_tools.py``."""

    def quiet(manifest: Any) -> None:
        """PROBE_HUSHED while a hush window is open (no packet), as ``n3ds_peek``."""
        if getattr(manifest, "probe", False):
            if hush_check is None:
                raise Refused(Reason.PROBE_ABSENT, f"manifest {manifest.name} has a probe but the probe service is not wired to n3ds_hold")
            hush_check(manifest)

    def read_plan(manifest: Any, samples: tuple[Sample, ...]) -> dict[str, tuple[str, int]]:
        names = [name for sample in samples for name in sample.read]
        if names:
            quiet(manifest)
        reads: dict[str, tuple[str, int]] = {}
        for name in names:
            declared = next((d for d in getattr(manifest, "symbols", ()) if d.name == name), None)
            if declared is None or not declared.size:
                raise _bad(f"{name!r} is not a symbol of manifest {manifest.name} with a declared size")
            kind = getattr(declared, "type", "") or "bytes"
            try:
                reads[name] = (kind, peek_length(kind, declared.size))
            except ValueError as exc:
                raise _bad(f"{name}: {exc}") from exc
        return reads

    def plan(app: str, steps: object, samples: object) -> _Plan:
        parsed = _script_of(steps)
        manifest = client.resolve_target(app)  # a manifest that waits for the user's yes is refused here
        checked = _check(manifest, parsed, calibration, combo_source)
        if samples is not None:
            checked.total_ms = sum(step_from_dict(item).ms for item in steps)  # type: ignore[attr-defined] - _script_of checked it
            checked.samples = parse_samples(samples, checked.total_ms)
            checked.reads = read_plan(manifest, checked.samples)
        return checked

    def precheck(args: Mapping[str, Any]) -> None:
        plan(str(args.get("app", "")), args.get("steps"), args.get("samples"))

    async def play_sampled(session: GateSession, app: str, manifest: Any, boot: Any, wanted: _Plan) -> tuple[Any, ...]:
        """Play the script with the sampler beside it: (outcome, the play's exception, the samples, t0, abort acknowledged).
        The play's exception is caught here so that it never leaves the task group wrapped; cancellation is not caught."""

        async def read(names: tuple[str, ...]) -> dict[str, Any]:
            values: dict[str, Any] = {}
            for name in names:
                quiet(manifest)  # the quiet window may have opened since the last read
                kind, length = wanted.reads[name]
                try:
                    raw = await client.read_symbol_span(app, name, 0, length, boot=boot)
                except HaltExpired:
                    raise
                except (GdbError, Refused) as exc:
                    await _raise_if_gone(client, manifest.process_name, exc)
                    raise
                values[name] = {"type": kind, "value": decode_typed(kind, raw)}
            return values

        outcome, error, run, acked = None, None, SampleRun(), True
        stop = anyio.Event()
        t0 = time.monotonic()  # the clock of ``PlayOutcome.anchor_mono``
        async with anyio.create_task_group() as group:

            async def sample() -> None:
                nonlocal run, acked
                run = await run_samples(
                    wanted.samples, read=read, shot=shot, clock=time.monotonic, sleep=anyio.sleep, t0=t0,
                    total_ms=wanted.total_ms, stop=stop,
                )  # fmt: skip
                if run.hard is not None:
                    acked = await session.fresh_neutral()  # it aborts the play, which is never cancelled

            group.start_soon(sample)
            try:
                outcome = await session.play(wanted.script)
            except Exception as exc:  # noqa: BLE001 - raised bare after the group
                error = exc
            finally:
                stop.set()
        return outcome, error, run, t0, acked

    async def n3ds_hold(
        session: GateSession, app: str, steps: list[dict[str, Any]], samples: list[dict[str, Any]] | None = None
    ) -> ToolResult:
        """Play ONE input script in an app whose manifest allows long holds (max_hold_ms, accepted by the user), then prove
        the input is released. A step is {buttons: [..], ms, touch: [x, y]?, cpad: [x, y]?, cstick: [x, y]?}; ms is 17 to 2000
        per step and the whole script at most the manifest's max_hold_ms. A neutral tail is added when the last step is not neutral. Never HOME, never the
        menu combo. Without max_hold_ms in the manifest a hold is limited like n3ds_press. The app must be in front with
        a frame counter that moves; after a long hold the tool reads that counter, sends a fresh neutral and reads it again.
        After a short hold there is no such proof: the app may freeze then and the answer is still OK ("short hold"). A sample
        that fails hard while the guard is still arming does not stop the script: it plays to its end, then is proven released.
        samples: up to 8, in time order, taken while the script plays, {ms, read: [symbol names]} or {ms, shot: "top"|"bottom"}
        (4 pictures at most); ms counts from the start of your steps. Each answer has start_ms, end_ms and during (true only
        when wholly inside one stretch of held input, 200 ms from both of its ends; steps that hold nothing are refused). A picture takes 1 to 2 s: put it at least 2.2 s before the hold's end.
        Reads halt the app for a moment: do not measure speed in a hold with samples.
        Example, ZR held and the C-stick turned for 2 s: app="myapp", steps=[{"buttons": ["ZR"], "ms": 2000, "cstick": [1.0, 0.0]}].
        A moving finger: 33 or 50 ms per touch step, each step with the next point."""
        script_plan = plan(app, steps, samples)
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
        run, error, t0, acked = SampleRun(), None, 0.0, True
        if script_plan.samples:
            outcome, error, run, t0, acked = await play_sampled(session, app, manifest, boot, script_plan)
        else:
            outcome = await session.play(script)
        hard = run.hard
        if isinstance(error, Unknown):
            raise error
        if isinstance(hard, Unknown):
            raise Unknown(hard.reason, f"{hard.text}; {STILL_HELD}")
        if hard is not None and not acked:
            raise _unproven("the guard did not acknowledge the fresh neutral after a failed sample")
        if hard is not None and not isinstance(hard, (HaltExpired, ProcessGone)):
            raise Unknown(Reason.INTERNAL, f"a sample failed ({type(hard).__name__}: {hard}); {STILL_HELD}")
        if error is not None:
            if isinstance(hard, HaltExpired):
                try:
                    await _after_halt_expiry(session, client, manifest.process_name, hard)
                except Unknown as exc:
                    raise _unproven(exc.text) from exc
            raise error
        ticks = sum(ticks_for(step.ms) for step in script)
        data = {
            "total_ms": _ms_of(ticks),
            "steps": len(script),
            "held_max_ms": _ms_of(longest_hold_ticks(script)),
            "released": "proven" if script_plan.long_hold else "short hold",
        }
        done = ok(f"held {len(script)} steps in {app}", **data)
        if isinstance(hard, ProcessGone):  # proven also after a short hold, and never OK
            done = failed(Reason.GDB_UNAVAILABLE, str(hard))
        if hard is not None or script_plan.long_hold:
            result = await _released(
                session, client, app, manifest.process_name, boot, outcome, done, limit_s=limit_s,
                expired=hard if isinstance(hard, HaltExpired) else None,
            )  # fmt: skip
        else:
            result = done if outcome.ok else failed(Reason.PLAY_FAILED, outcome.error)
        if not script_plan.samples:
            return result
        anchor = outcome.anchor_mono or t0  # the guard's own start: arming the input can take seconds
        _store_pictures(session.console.screens, run, anchor, script_plan.spans)
        rows = [record.row(anchor, script_plan.spans) for record in run.records]
        timing = "guard" if outcome.anchor_mono else "estimated"
        return replace(result, data={**result.data, "samples": rows, "timing": timing})

    return [
        ToolSpec(
            "n3ds_hold", n3ds_hold, Kind.CONSOLE, n3ds_hold.__doc__ or "", _hold_budget(calibration), needs_gdb=True,
            requires_flag="gdb_attach", precheck=precheck, reasons=HOLD_REASONS,
        )
    ]  # fmt: skip
