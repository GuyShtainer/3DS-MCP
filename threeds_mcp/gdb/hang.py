"""The hang check (KIT-PLAN section 2.K3): is the caught app still moving, and when it is not, where is every thread?

Three ways to tell, chosen by ``source`` (``auto`` takes the probe when the app has one, else two shots):

* ``probe``: the mailbox frame counter, read twice ``seconds`` apart (``g_frame`` publishes through it); from K9a on also the
  helper's GPU-hang marker (``gpu_hang_count`` rising, or already set while the counter is frozen);
* ``shots``: two screenshots ``seconds`` apart, compared by K8's perceptual block difference (``run.diff.block_difference``);
* ``stream``: the same compare on two frames of a running stream.

A change means "alive". No change means the session interrupts (``\\x03``; the interrupt is a stop kind, R2.2), reads every thread's
registers and stack, unwinds each, saves ``<run>/catch/hang-<n>.json`` (raw bytes stay in that local file, R7), and sends the
``c`` after the read. It never sends ``vKill``: a hung app is left running, and ending it is the caller's decision.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import anyio

from threeds_mcp.run.diff import block_difference
from threeds_mcp.screens.image import ImageError, decode_png

SOURCES = ("auto", "shots", "stream", "probe")
SECONDS_MIN, SECONDS_MAX = 2, 120
CHANGE_SHARE = 0.01  # two shots differ when at least 1 % of their 4x4 blocks moved by more than K8's BLOCK_LEVELS
BUDGET_EXTRA_S = 30.0  # the tool's budget is seconds + 30 (the interrupt, the reads, the continue)


class SourceUnavailable(Exception):
    """The chosen source cannot be used (no probe, no stream); ``auto`` falls through to the next one."""


class SourceFailed(Exception):
    """The source was used and failed (something was sent): the tool answers FAILED with ``reason``."""

    def __init__(self, reason: Any, text: str) -> None:
        super().__init__(text)
        self.reason, self.text = reason, text


@dataclass(frozen=True)
class HangDeps:
    """What the tool needs from the rest of the server (all optional, so a server without them still builds the tool).

    ``counters(session, process_name)`` is ``ProbeService.counters``'s dict (raises ``SourceUnavailable`` for an app without a probe and
    ``SourceFailed`` when the probe was asked and failed);
    ``shot(session)`` is one PNG of the top screen; ``stream_frame(session)`` is one PNG of a running stream or raises
    ``SourceUnavailable``; ``sleep`` is ``anyio.sleep`` (a test passes a virtual clock's)."""

    counters: Callable[[Any, str], Awaitable[dict[str, Any]]] | None = None
    shot: Callable[[Any], Awaitable[bytes]] | None = None
    stream_frame: Callable[[Any], Awaitable[bytes]] | None = None
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep


@dataclass
class Verdict:
    """What the watch saw. ``alive`` with how (``rate`` in frames per second for the probe), or not alive with why."""

    alive: bool
    source: str
    text: str
    gpu_hang: str = ""
    notes: list[str] = field(default_factory=list)


def _int(counters: dict[str, Any], key: str) -> int | None:
    value = counters.get(key)
    return value if isinstance(value, int) else None


async def watch_probe(deps: HangDeps, session: Any, name: str, seconds: int) -> Verdict:
    """Two counter reads ``seconds`` apart. Alive when the frame counter moved and no GPU hang was reported in between."""
    if deps.counters is None:
        raise SourceUnavailable("the server has no probe service")
    first = await deps.counters(session, name)
    await deps.sleep(seconds)
    second = await deps.counters(session, name)
    f0, f1 = _int(first, "frames"), _int(second, "frames")
    if f0 is None or f1 is None:
        raise SourceUnavailable("the probe answered no frame counter")
    gpu = ""
    c0, c1 = _int(first, "gpu_hang_count"), _int(second, "gpu_hang_count")
    if c1 is not None and (c1 > (c0 or 0) or (c1 > 0 and f1 == f0)):
        gpu = f"GPU hang marker: {c1} hang(s), the last at frame {_int(second, 'gpu_hang_frame')}"
    if f1 != f0 and not gpu:
        return Verdict(True, "probe", f"alive: the frame counter moved {f1 - f0} frames in {seconds} s ({(f1 - f0) / seconds:.1f} frames/s)")
    why = f"the frame counter stayed at {f1} for {seconds} s" if f1 == f0 else f"the frame counter moved {f1 - f0} frames, but the GPU reported a hang"
    return Verdict(False, "probe", why, gpu_hang=gpu)


def _changed(png_a: bytes, png_b: bytes) -> tuple[bool, float]:
    share = block_difference(decode_png(png_a), decode_png(png_b))
    return share >= CHANGE_SHARE, share


async def _watch_pictures(deps: HangDeps, session: Any, seconds: int, take: Callable[[Any], Awaitable[bytes]], source: str) -> Verdict:
    first = await take(session)
    await deps.sleep(seconds)
    second = await take(session)
    try:
        moved, share = _changed(first, second)
    except ImageError as exc:
        raise SourceUnavailable(f"the two pictures cannot be compared: {exc}") from exc
    if moved:
        return Verdict(True, source, f"alive: screen changing ({share * 100:.1f} % of the picture moved in {seconds} s)")
    return Verdict(False, source, f"the screen did not change for {seconds} s ({share * 100:.2f} % of the picture moved)")


async def watch_shots(deps: HangDeps, session: Any, seconds: int) -> Verdict:
    if deps.shot is None:
        raise SourceUnavailable("the server has no screenshot service")
    return await _watch_pictures(deps, session, seconds, deps.shot, "shots")


async def watch_stream(deps: HangDeps, session: Any, seconds: int) -> Verdict:
    if deps.stream_frame is None:
        raise SourceUnavailable("no stream is wired to this tool")
    return await _watch_pictures(deps, session, seconds, deps.stream_frame, "stream")


async def watch(deps: HangDeps, session: Any, name: str, seconds: int, source: str) -> Verdict:
    """The verdict for ``source``. ``auto`` tries the probe, then shots; a named source that cannot be used raises ``SourceUnavailable``."""
    if source == "probe":
        return await watch_probe(deps, session, name, seconds)
    if source == "shots":
        return await watch_shots(deps, session, seconds)
    if source == "stream":
        return await watch_stream(deps, session, seconds)
    skipped: list[str] = []
    for label, attempt in (("probe", lambda: watch_probe(deps, session, name, seconds)), ("shots", lambda: watch_shots(deps, session, seconds))):
        try:
            verdict = await attempt()
        except SourceUnavailable as exc:
            skipped.append(f"{label}: {exc}")
            continue
        verdict.notes += skipped
        return verdict
    raise SourceUnavailable("; ".join(skipped))


def thread_report(stop: Any, threads: list[dict[str, Any]], frames_of: Callable[[Any, list[dict[str, Any]]], list[str] | None]) -> list[dict[str, Any]]:
    """One row per thread: id, pc and its backtrace lines exactly as the unwinder gives them (its ``[guessed]``, ``[fp]`` and ``[lr]``
    marks included). A thread whose registers could not be read carries its error."""
    rows: list[dict[str, Any]] = []
    for entry in threads:
        row: dict[str, Any] = {"id": entry.get("id")}
        regs = entry.get("registers")
        if not isinstance(regs, dict):
            row["error"] = entry.get("error", "no registers")
            rows.append(row)
            continue
        row["pc"] = regs.get("pc", 0)
        pretend = SimpleNamespace(thread=entry.get("id"), registers=regs)  # the hook picks the entry named by ``thread``
        try:
            frames = frames_of(pretend, [entry])
        except Exception:  # noqa: BLE001 - a raising hook gives this thread no frames; the pc is still reported
            frames = []
        row["frames"] = frames or []
        rows.append(row)
    return rows


def format_report(verdict: Verdict, rows: list[dict[str, Any]]) -> list[str]:
    lines = [f"hung ({verdict.source}): {verdict.text}"]
    if verdict.gpu_hang:
        lines.append(verdict.gpu_hang)
    for row in rows:
        if "error" in row and "pc" not in row:
            lines.append(f"thread {row['id']}: registers not read ({row['error']})")
            continue
        lines.append(f"thread {row['id']}: pc {row['pc']:#x}")
        lines += [f"  frame {i}: {frame}" for i, frame in enumerate(row["frames"])]
    return lines


def save_report(run_dir: Any, number: int, verdict: Verdict, stop: Any, threads: list[dict[str, Any]], rows: list[dict[str, Any]]) -> str | None:
    """``<run>/catch/hang-<n>.json`` (the raw stacks stay here, R7). Returns the file name, or ``None`` when there is no run folder or it
    cannot be written."""
    if run_dir is None:
        return None
    path = run_dir / "catch" / f"hang-{number}.json"
    body = {"source": verdict.source, "why": verdict.text, "gpu_hang": verdict.gpu_hang, "signal": getattr(stop, "signal", None),
            "threads": threads, "report": rows}  # fmt: skip
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(body), encoding="utf-8")
        return path.name
    return None
