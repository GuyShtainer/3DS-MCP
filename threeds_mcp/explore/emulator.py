"""The emulator backend of ``n3ds_explore_emu`` (B2 plan sections 3 and 4): one replay is one batch job.

``EmulatorBackend`` turns an ``ExploreLog`` into the batch runner's timeline (the log's own times, as frames, so the job runs with
``exact_inputs``), runs it through a ``BatchHarness`` from the same ``start`` (a saved state, else a cold boot) with ``stop_on_fault``,
only up to the last input plus the watch, and reads the stop back as an ``Outcome``. The job ends the emulator with it, so ``reset`` has
nothing to do and every stop is ``stop_class`` ``none``.

Signatures come from ``signature.from_emulator``: ``("fault", function)`` (or the pc with no symbol) and ``("guest_error", first word)``;
a guest break is ``("guest_break",)``. They are never compared with console signatures. Sticks are refused (the batch timeline has pad
buttons and touch rows only). A core older than lazpy.3 cannot take the two flags: that is ``EmulatorUnavailable``.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable, Mapping
from typing import Any

import anyio.to_thread

from threeds_mcp.explore.model import ExploreLog, Outcome
from threeds_mcp.explore.signature import Signature, from_emulator
from threeds_mcp.recipes.backend_emu import FPS, SETTLE_FRAMES, EmulatorUnavailable, HarnessFactory
from threeds_mcp.recipes.backend_emu_batch import MAX_FRAMES, BatchHarness, JobResult, Timeline
from threeds_mcp.server.results import Reason, Refused

DEFAULT_RECIPE = "explore"  # the name the factory gets for the app (its ``app`` callable maps it to a build)
SWIPE_STEP_FRAMES = 2  # a swipe moves the touch point every 2 frames
_OLD_CORE = "NeedsLazpyCore"
REPLAY_S_DEFAULT = 60.0  # the estimate of one replay's wall time until one has been measured

Row = tuple[Any, ...]


def _frame(ms: int) -> int:
    """The 1-based frame a time falls on (frame 1 is the first frame run, as the batch recorder numbers them)."""
    return int(ms * FPS / 1000) + 1


def _action_rows(kind: str, args: Mapping[str, Any], start: int) -> tuple[list[Row], int]:
    """The timeline rows of one action that begins at frame ``start``, and the frame its last row falls on."""
    if kind in ("press", "chord"):
        end = start + max(1, round(args["hold_ms"] * FPS / 1000))
        return [(start, "b", list(args["buttons"])), (end, "b", [])], end
    if kind == "touch":
        end = start + max(1, round(args["hold_ms"] * FPS / 1000))
        return [(start, "t", args["x"], args["y"]), (end, "u")], end
    if kind == "swipe":
        span = max(SWIPE_STEP_FRAMES, round(args["ms"] * FPS / 1000))
        count = span // SWIPE_STEP_FRAMES
        rows: list[Row] = []
        for i in range(count + 1):
            x = round(args["x0"] + (args["x1"] - args["x0"]) * i / count)
            y = round(args["y0"] + (args["y1"] - args["y0"]) * i / count)
            rows.append((start + i * SWIPE_STEP_FRAMES, "t", x, y))
        end = start + count * SWIPE_STEP_FRAMES + 1
        rows.append((end, "u"))
        return rows, end
    raise Refused(Reason.BAD_ARGUMENT, f"the emulator has no {kind} input: stick and cstick weights must be 0 on the emulator")


def _walk(log: ExploreLog) -> tuple[list[Row], int, list[int]]:
    rows: list[Row] = []
    starts: list[int] = []
    cursor = 1
    for sent in log.sent:
        if sent.result == "REFUSED":
            continue
        start = cursor + int(sent.action.gap_ms * FPS / 1000)
        more, cursor = _action_rows(sent.action.kind, sent.action.args, start)
        rows += more
        starts.append(start)
    return rows, cursor, starts


def log_inputs(log: ExploreLog) -> tuple[list[Row], int]:
    """The batch timeline's input rows for ``log`` and the frame of its last row (0 for no input). A sent action the gate refused is
    skipped (it never reached the console). Each action starts its ``gap_ms`` after the previous one ended (the gaps, not ``t_ms``,
    are the timing, so a shrink that shortens a gap shortens the replay), so the survivors keep their order."""
    rows, cursor, _ = _walk(log)
    return rows, (cursor if rows else 0)


def action_times_ms(log: ExploreLog) -> list[int]:
    """The time (ms from frame 1) at which each played action of ``log`` starts on the emulator: the same frame arithmetic as
    ``log_inputs``, so a recorded ``t_ms`` is never ahead of the real frames (B2 fix C B2: one time source on the emulator)."""
    return [int((start - 1) * 1000 / FPS) for start in _walk(log)[2]]


def _outcome(job: JobResult, symbolize: Callable[[int], str | None]) -> Outcome:
    at_ms = int(job.frames * 1000 / FPS)
    evidence: dict[str, Any] = {"stopped_by": job.stopped_by, "frames": job.frames}
    signature: Signature | None = None
    if job.stopped_by == "fault" and job.fault is not None:
        signature = from_emulator({"pc": job.fault["pc"]}, symbolize)
        evidence.update(pc=job.fault["pc"], address=job.fault["address"], frame=job.fault["frame"])
    elif job.stopped_by == "guest_error":
        signature = from_emulator({"guest_error": job.message or "unknown"}, symbolize)
        evidence["message"] = job.message[:120]
    elif job.stopped_by == "guest_break":
        signature = ("guest_break",)
    kind = job.stopped_by if signature is not None else "none"
    return Outcome(signature, at_ms, kind, evidence, "none")


class EmulatorBackend:
    """``Backend`` over the batch emulator runner. ``harness_factory(host, recipe, args)`` is the runner's own factory (it returns a
    ``BatchHarness``; a new one for every replay, because a job deletes its folder). ``app_args`` go to it as ``args``; a ``start`` name is
    added as ``args["start"]`` (the factory's ``start`` callable should read it back). ``symbolize`` maps a pc to a function name or None."""

    name = "emulator"

    def __init__(self, harness_factory: HarnessFactory, app_args: Mapping[str, str], start: str | None, symbolize: Callable[[int], str | None],
                 *, recipe: str = DEFAULT_RECIPE, host: str = "pc") -> None:
        self._factory, self._args, self._start, self._symbolize = harness_factory, dict(app_args), start, symbolize
        self._recipe, self._host = recipe, host
        self._walls: list[float] = []

    def estimate_s(self, _last_t_ms: int, _n_inputs: int, _watch_s: float) -> float:
        """The largest measured replay wall time (``REPLAY_S_DEFAULT`` until one is measured): a replay is started only if it fits."""
        return max(self._walls) if self._walls else REPLAY_S_DEFAULT

    async def reset(self) -> None:
        """Nothing to do: every replay boots its own emulator from the start state."""
        return None

    def _timeline(self, log: ExploreLog, watch_s: float) -> Timeline:
        rows, last = log_inputs(log)
        frames = max(last + (SETTLE_FRAMES if rows else 0) + max(0, round(watch_s * FPS)), 1)
        if frames > MAX_FRAMES:
            raise Refused(Reason.BAD_ARGUMENT, f"the replay would run {frames} frames; the limit is {MAX_FRAMES}")
        return Timeline(frames, tuple(rows), (), ())

    def _harness(self) -> BatchHarness:
        args = {**self._args, **({"start": self._start} if self._start else {})}
        harness = self._factory(self._host, self._recipe, args)
        if not isinstance(harness, BatchHarness):
            raise EmulatorUnavailable("explore needs the PC batch runner: the harness is not a BatchHarness")
        harness.stop_on_fault = harness.exact_inputs = True
        return harness

    async def replay(self, log: ExploreLog, watch_s: float) -> Outcome:
        """Play ``log`` in one job, up to its last input plus ``watch_s``, and report how it ended. Raises ``Refused`` for a stick action
        and ``EmulatorUnavailable`` when the job cannot run (no PC, an older core)."""
        timeline = self._timeline(log, watch_s)
        harness = self._harness()
        timeline = dataclasses.replace(timeline, frames=max(timeline.frames, harness.min_frames))
        began = time.monotonic()
        try:
            job = await anyio.to_thread.run_sync(harness.run_job, timeline)
        except EmulatorUnavailable as exc:
            if _OLD_CORE in str(exc):
                raise EmulatorUnavailable("explore on the emulator needs core lazpy.3 or later (stop_on_fault and exact_inputs)") from exc
            raise
        self._walls.append(time.monotonic() - began)
        return _outcome(job, self._symbolize)


__all__ = ["EmulatorBackend", "action_times_ms", "log_inputs"]
