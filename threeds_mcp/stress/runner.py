"""The ramp and its steps (MULTI-CONSOLE 4.3, 4.4): S1..S6 and the burst, driven through injected ``StressEnv`` seams.

Nothing here knows the real server, the guard, ``sysctl`` or a console: ``entry.py`` builds the real ``StressEnv``, a test builds a fake one.
One step runs the fixed mix per console (STATUS, raw shot, JPEG shot, a file get, a stream near the end), a monitor checks the stop rules
every ``check_s`` and ends the step at once when one fires, and one summary line per step is appended to ``<state>/stress/summary.jsonl``.
"""

from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.server.results import ResultClass, ToolResult
from threeds_mcp.stress.stoprules import Readings, StopRules

STEP_COUNT_MAX = 6
SUMMARY_NAME = "summary.jsonl"


@dataclass(frozen=True)
class Schedule:
    """The mix of 4.3 in seconds. Tests pass tiny values; the defaults are the plan's."""

    step_s: float = 300.0
    status_s: float = 1.0
    raw_s: float = 5.0
    jpeg_s: float = 10.0
    get_s: float = 30.0
    stream_last_s: float = 60.0
    check_s: float = 2.0
    burst_s: float = 120.0
    burst_factor: float = 2.0

    def burst(self) -> Schedule:
        """The burst step: shots at ``burst_factor`` times the rate on every console, for ``burst_s``, no stream."""
        return replace(self, step_s=self.burst_s, raw_s=self.raw_s / self.burst_factor, jpeg_s=self.jpeg_s / self.burst_factor,
                       stream_last_s=0.0)


Call = Callable[[str, str, Mapping[str, Any]], Awaitable[ToolResult]]  # (console id, tool name, arguments) -> result, through the fence and dispatcher


@dataclass
class StressEnv:
    """Everything the runner touches. ``sample`` returns the readings that are not the runner's own (load, memory, rss, ``other_heavy``)."""

    call: Call
    guard_bound: Callable[[], Awaitable[bool]]
    sample: Callable[[], Readings]
    clock: Callable[[], float] = time.monotonic
    link_down: Callable[[], Mapping[str, float]] = lambda: {}
    quit_pressed: Callable[[], bool] = lambda: False
    put_folder: str = ""  # the granted folder on each card; empty: no file part (the get is skipped, counted)


@dataclass
class ConsoleStats:
    calls: dict[str, dict[str, int]] = field(default_factory=dict)  # tool -> class -> count
    status_ms: list[float] = field(default_factory=list)
    shots_ok: int = 0
    gets_ok: int = 0
    get_bytes: int = 0

    def count(self, tool: str, result: ToolResult) -> None:
        by_class = self.calls.setdefault(tool, {})
        by_class[result.cls.value] = by_class.get(result.cls.value, 0) + 1


def percentile(values: Sequence[float], fraction: float) -> float | None:
    """Nearest-rank percentile of ``values`` (None when empty)."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


@dataclass(frozen=True)
class StepResult:
    step: str
    consoles: tuple[str, ...]
    ran_s: float
    stopped_by: str | None
    summary: dict[str, Any]


class StepRunner:
    """Runs one step. ``stopped_by`` is the first stop rule's text (or None); the run's streams and files are cleaned by the caller."""

    def __init__(self, env: StressEnv, rules: StopRules, schedule: Schedule, *, started_streams: set[str], files: dict[str, str]) -> None:
        self._env = env
        self._rules = rules
        self._sched = schedule
        self._streams = started_streams  # console ids with a stream the cleanup must end (shared across steps)
        self._files = files  # console id -> the remote path of its 1 MB file (empty when no put was made)
        self._stats: dict[str, ConsoleStats] = {}
        self._reasons: list[str] = []
        self._unknown = False
        self._fired: str | None = None
        self._load_max = 0.0
        self._rss_max = 0.0

    # ---- one result ------------------------------------------------------------------------------------------------------------
    async def _do(self, console_id: str, tool: str, args: Mapping[str, Any]) -> ToolResult:
        began = self._env.clock()
        result = await self._env.call(console_id, tool, args)
        took_ms = (self._env.clock() - began) * 1000.0
        stats = self._stats[console_id]
        stats.count(tool, result)
        if tool == "n3ds_status":
            stats.status_ms.append(took_ms)
        if result.cls is ResultClass.UNKNOWN:
            self._unknown = True  # sticky: the latch needs a human, so the rest of the step must not go on
        if result.reason is not None:
            self._reasons.append(result.reason.name)
        return result

    # ---- the monitor -----------------------------------------------------------------------------------------------------------
    async def _monitor(self, scope: anyio.CancelScope, end_s: float) -> None:
        env = self._env
        due = env.clock() + self._sched.check_s
        while env.clock() < end_s and not scope.cancel_called:
            await anyio.sleep(max(0.0, due - env.clock()))
            now = env.clock()
            late = max(0.0, now - due)
            due = now + self._sched.check_s if late > 0 else due + self._sched.check_s
            reason = await self._check(now, late)
            if reason is not None:
                self._fired = reason
                scope.cancel()
                return

    async def _check(self, now: float, late: float) -> str | None:
        env = self._env
        try:
            base = env.sample()
        except ValueError as exc:  # a reader that cannot read: fail closed
            return f"a reader could not be read: {exc}"
        reasons, self._reasons = tuple(self._reasons), []
        if not await env.guard_bound():
            reasons = (*reasons, "GUARD_NOT_BOUND")
        self._load_max = max(self._load_max, base.load1)
        self._rss_max = max(self._rss_max, base.server_rss_mb)
        readings = replace(base, now_s=now, check_late_s=late, unknown_seen=self._unknown or base.unknown_seen,
                           result_reasons=reasons, link_down_s=dict(env.link_down()), quit_pressed=env.quit_pressed() or base.quit_pressed)
        return self._rules.check(readings)

    # ---- one console's mix -----------------------------------------------------------------------------------------------------
    async def _drive(self, console_id: str, index: int, count: int, start_s: float, end_s: float, stream: bool) -> None:
        env, sched = self._env, self._sched
        next_raw = start_s + sched.raw_s * index / count  # staggered: no two consoles start the same kind in the same second
        next_jpeg = start_s + sched.jpeg_s * index / count
        next_get = start_s + sched.get_s * (index + 1) / count
        stream_at = end_s - sched.stream_last_s
        while env.clock() < end_s:
            now = env.clock()
            await self._do(console_id, "n3ds_status", {})
            if now >= next_raw:
                next_raw += sched.raw_s
                await self._shot(console_id, "raw")
            if now >= next_jpeg:
                next_jpeg += sched.jpeg_s
                await self._shot(console_id, "jpeg")
            if now >= next_get and env.put_folder:
                next_get += sched.get_s
                await self._get(console_id)
            if stream and sched.stream_last_s > 0 and now >= stream_at and console_id not in self._streams:
                self._streams.add(console_id)  # before the call: a cleanup must end a stream whose start was cut off
                await self._do(console_id, "n3ds_stream_start", {})
            await anyio.sleep(max(0.0, now + sched.status_s - env.clock()))

    async def _shot(self, console_id: str, fmt: str) -> None:
        result = await self._do(console_id, "n3ds_screenshot", {"which": "both", "format": fmt})
        if result.cls is ResultClass.OK:
            self._stats[console_id].shots_ok += 1

    async def _get(self, console_id: str) -> None:
        path = self._files.get(console_id)
        if not path:
            return
        result = await self._do(console_id, "n3ds_get", {"path": path})
        if result.cls is ResultClass.OK:
            self._stats[console_id].gets_ok += 1
            self._stats[console_id].get_bytes += int(result.data.get("size", 0) or 0)

    # ---- the step --------------------------------------------------------------------------------------------------------------
    async def run(self, name: str, console_ids: Sequence[str]) -> StepResult:
        env, sched = self._env, self._sched
        self._stats = {cid: ConsoleStats() for cid in console_ids}
        self._reasons, self._unknown, self._fired = [], False, None
        start = env.clock()
        end = start + sched.step_s
        streamers = set(console_ids[:2])  # one stream on N1, from step 2 a second on N2 (never more than two Mac-wide)
        with anyio.CancelScope() as scope:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(self._monitor, scope, end)
                for index, cid in enumerate(console_ids):
                    tasks.start_soon(self._drive, cid, index, len(console_ids), start, end, cid in streamers)
                await anyio.sleep(max(0.0, end - env.clock()))
                scope.cancel()
        ran = env.clock() - start
        return StepResult(name, tuple(console_ids), ran, self._fired, self._summary(name, console_ids, ran))

    def _summary(self, name: str, console_ids: Sequence[str], ran_s: float) -> dict[str, Any]:
        per: dict[str, Any] = {}
        for cid in console_ids:
            stats = self._stats[cid]
            per[cid] = {"calls": stats.calls, "status_p50_ms": _round(percentile(stats.status_ms, 0.50)),
                        "status_p95_ms": _round(percentile(stats.status_ms, 0.95)), "shots_ok": stats.shots_ok,
                        "gets_ok": stats.gets_ok, "get_bytes": stats.get_bytes}  # fmt: skip
        totals: dict[str, int] = {}
        for stats in self._stats.values():
            for by_class in stats.calls.values():
                for cls, n in by_class.items():
                    totals[cls] = totals.get(cls, 0) + n
        return {"step": name, "consoles": list(console_ids), "ran_s": round(ran_s, 1), "stopped_by": self._fired, "results": totals,
                "per_console": per, "load_max": round(self._load_max, 2), "server_rss_max_mb": round(self._rss_max, 1)}  # fmt: skip


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


class SummaryWriter:
    """One JSON line per step, appended and fsynced, to ``<directory>/summary.jsonl`` (local, never tracked)."""

    def __init__(self, directory: Path) -> None:
        self._path = directory / SUMMARY_NAME

    def write(self, line: Mapping[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(line, sort_keys=True) + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)


@dataclass(frozen=True)
class RampResult:
    steps: tuple[StepResult, ...]
    stopped_by: str | None  # the first rule that ended a step (the ramp stops there)


async def run_ramp(env: StressEnv, console_ids: Sequence[str], schedule: Schedule, writer: SummaryWriter, *, started_streams: set[str],
                   files: dict[str, str], max_steps: int = STEP_COUNT_MAX, burst: bool = True) -> RampResult:
    """S1 with the first console, S2 with the first two ... up to ``max_steps`` or the consoles given; then, only if every step passed, the burst.
    A step that a stop rule ended is summarised (with the rule) and ends the ramp. Streams started in a step are stopped at its end (a failure there
    propagates; the caller's cleanup still runs and stops any that remain)."""
    first = env.sample()
    rules = StopRules(first.pressure, first.swap_used_mb)
    done: list[StepResult] = []
    plan = [(f"S{n}", list(console_ids[:n]), schedule) for n in range(1, min(len(console_ids), max_steps, STEP_COUNT_MAX) + 1)]
    for name, members, sched in plan + ([("burst", list(console_ids[: len(plan)]), schedule.burst())] if burst and plan else []):
        rules.new_step(env.sample().swap_used_mb)
        result = await StepRunner(env, rules, sched, started_streams=started_streams, files=files).run(name, members)
        writer.write({**result.summary, "at": time.time()})
        done.append(result)
        if result.stopped_by is not None:
            return RampResult(tuple(done), result.stopped_by)
        await end_streams(env, started_streams)
    return RampResult(tuple(done), None)


async def end_streams(env: StressEnv, started_streams: set[str]) -> None:
    """Stop the stream of every console in ``started_streams`` (the set is emptied as each one is stopped)."""
    for cid in sorted(started_streams):
        await env.call(cid, "n3ds_stream_stop", {})
        started_streams.discard(cid)
