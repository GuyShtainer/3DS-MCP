"""The hang check (KIT-PLAN section 2.K3): is the caught app still moving, and when it is not, where is every thread?

Three ways to tell, chosen by ``source`` (``auto`` takes the probe when the app has one, else two shots):

* ``probe``: the mailbox frame counter, read twice ``seconds`` apart (``g_frame`` publishes through it); from K9a on also the
  helper's GPU-hang marker (a rising ``gpu_hang_count`` whose last hang is at the newest frame, or any count while the counter is frozen);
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

from threeds_mcp.gdb import catchfiles
from threeds_mcp.run.diff import DEFAULT_SHOT_NOISE, NOISE_FACTOR, block_difference
from threeds_mcp.screens.image import ImageError, decode_png
from threeds_mcp.server.results import Reason, Refused

SOURCES = ("auto", "shots", "stream", "probe")
LID_OVERRIDE = 0x100  # overrides_active: the lid bit of the app's published mask (MCPPROBE_SENSE_M_LID)
SECONDS_MIN, SECONDS_MAX = 2, 120
BUDGET_EXTRA_S = 30.0  # the tool's budget is seconds + 30 (the interrupt, the reads, the continue), plus two shot deadlines for ``auto`` and ``shots``
SHOT_SOURCES = ("auto", "shots")  # the sources that may take screenshots
SNAPSHOT_RESERVE_S = 20.0  # the interrupt is sent only with this much of the call's deadline left (B1)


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
    ``SourceUnavailable``; ``noise()`` is the calibration's ``shot_noise`` or ``None`` while HK1 has not measured it (K8's rule: two shots
    are the same up to ``shot_noise * NOISE_FACTOR``); ``sleep`` is ``anyio.sleep`` (a test passes a virtual clock's)."""

    counters: Callable[[Any, str], Awaitable[dict[str, Any]]] | None = None
    shot: Callable[[Any], Awaitable[bytes]] | None = None
    stream_frame: Callable[[Any], Awaitable[bytes]] | None = None
    noise: Callable[[], float | None] = lambda: None
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep
    shot_route: Callable[[], str] = lambda: ""  # LF-9 (C1 row 8): how the last shot came ("link" or ""); the shot verdict names the link route
    shot_deadline_s: Callable[[], float] = lambda: 0.0  # the screenshot service's deadline now (``Screens.shot_budget``); two of them join the budget of a shot source


@dataclass
class Verdict:
    """What the watch saw. ``alive`` with how (``rate`` in frames per second for the probe), or not alive with why."""

    alive: bool
    source: str
    text: str
    gpu_hang: str = ""
    notes: list[str] = field(default_factory=list)
    stalls: int | None = None  # alive, but the GPU stalled this many times while we watched (S3)


def _int(counters: dict[str, Any], key: str) -> int | None:
    value = counters.get(key)
    return value if isinstance(value, int) else None


async def watch_probe(deps: HangDeps, session: Any, name: str, seconds: int) -> Verdict:
    """Two counter reads ``seconds`` apart. A frame counter that stayed put while the app says it is held asleep by a closed lid (cmd 14) is the
    override, not a hang. Else hung when the frame counter stayed put, or when the helper's GPU-hang count rose and its last hang
    is at the newest frame (stuck now). A count that rose with frames still coming after it is a stall the app recovered from: alive, said so (S3)."""
    if deps.counters is None:
        raise SourceUnavailable("the server has no probe service")
    first = await deps.counters(session, name)
    await deps.sleep(seconds)
    second = await deps.counters(session, name)
    f0, f1 = _int(first, "frames"), _int(second, "frames")
    if f0 is None or f1 is None:
        raise SourceUnavailable("the probe answered no frame counter")
    c0, c1 = _int(first, "gpu_hang_count"), _int(second, "gpu_hang_count")
    last = _int(second, "gpu_hang_frame")
    rose = c1 is not None and c1 > (c0 or 0)
    if f1 == f0 and not rose and (_int(second, "overrides_active") or 0) & LID_OVERRIDE and second.get("lid_sleep_held"):
        return Verdict(True, "probe", f"asleep by override: the frame counter stayed at {f1} for {seconds} s while the app is held "
                       "asleep by a closed lid, so this is not a hang; n3ds_probe_override_clear ends it")  # fmt: skip
    if f1 == f0:
        gpu = ""
        if c1:
            gpu = f"GPU hang marker: {c1} hang(s), the last at frame {last}" if rose else f"GPU hang marker (set earlier, since boot): {c1} hang(s), the last at frame {last}"
        return Verdict(False, "probe", f"the frame counter stayed at {f1} for {seconds} s", gpu_hang=gpu)
    if rose and last is not None and last >= f1:
        return Verdict(False, "probe", f"the frame counter moved {f1 - f0} frames, but the GPU is hung at the newest frame",
                       gpu_hang=f"GPU hang marker: {c1} hang(s), the last at frame {last}")  # fmt: skip
    text = f"alive: the frame counter moved {f1 - f0} frames in {seconds} s ({(f1 - f0) / seconds:.1f} frames/s)"
    if rose:
        stalls = (c1 or 0) - (c0 or 0)
        return Verdict(True, "probe", text, notes=[f"GPU stalled {stalls} time(s) over 500 ms, the last at frame {last}"], stalls=stalls)
    return Verdict(True, "probe", text)


def _changed(png_a: bytes, png_b: bytes, noise: float) -> tuple[bool, float]:
    """K8's rule: two pictures are the same up to ``noise * NOISE_FACTOR`` of their blocks (``run.diff``)."""
    share = block_difference(decode_png(png_a), decode_png(png_b))
    return share > noise * NOISE_FACTOR, share


async def _watch_pictures(deps: HangDeps, session: Any, seconds: int, take: Callable[[Any], Awaitable[bytes]], source: str) -> Verdict:
    first = await take(session)
    await deps.sleep(seconds)
    second = await take(session)
    measured = deps.noise()
    noise = DEFAULT_SHOT_NOISE if measured is None else float(measured)
    try:
        moved, share = _changed(first, second, noise)
    except ImageError as exc:
        raise SourceUnavailable(f"the two pictures cannot be compared: {exc}") from exc
    notes = ["top shots over the link"] if deps.shot_route() == "link" else []  # LF-9: sitting row H1 tells the link from the stock macro by this
    notes += [f"shot noise {DEFAULT_SHOT_NOISE} is a default: HK1 has not measured it yet (noise not calibrated)"] if measured is None else []
    if moved:
        return Verdict(True, source, f"alive: screen changing ({share * 100:.1f} % of the picture moved in {seconds} s)", notes=notes)
    return Verdict(False, source, f"the screen did not change for {seconds} s ({share * 100:.2f} % of the picture moved)", notes=notes)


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
        except Refused as exc:
            if label == "shots" and skipped and exc.reason is not Reason.PROBE_HUSHED:  # keep why the probe was skipped
                raise Refused(exc.reason, f"{'; '.join(skipped)}; shots: {exc.text}") from None
            raise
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
        row["lr"] = regs.get("lr", 0)
        if "error" in entry:  # the registers came, the stack did not (N1)
            row["error"] = entry["error"]
        pretend = SimpleNamespace(thread=entry.get("id"), registers=regs)  # the hook picks the entry named by ``thread``
        try:
            frames = frames_of(pretend, [entry])
        except Exception:  # noqa: BLE001 - a raising hook gives this thread no frames; the pc is still reported
            frames = []
        row["frames"] = frames or []
        rows.append(row)
    return rows


HUNG_NEXT = "a hung app: n3ds_catch_end, then hold the power button; do not n3ds_reboot"  # C1-E 9: force would reach a caught app


def format_report(verdict: Verdict, rows: list[dict[str, Any]]) -> list[str]:
    lines = [f"hung ({verdict.source}): {verdict.text}", HUNG_NEXT]
    if verdict.gpu_hang:
        lines.append(verdict.gpu_hang)
    for row in rows:
        if "error" in row and "pc" not in row:
            lines.append(f"thread {row['id']}: registers not read ({row['error']})")
            continue
        lines.append(f"thread {row['id']}: pc {row['pc']:#x}" + (f" (stack not read: {row['error']})" if "error" in row else ""))
        lines += [f"  frame {i}: {frame}" for i, frame in enumerate(row["frames"])]
    return lines


def save_report(run_dir: Any, verdict: Verdict, stop: Any, threads: list[dict[str, Any]], rows: list[dict[str, Any]]) -> str | None:
    """``<run>/catch/hang-<n>.json``, the number after the folder's last (the raw stacks stay here, R7). Returns the file's name, or ``None`` when there is no run folder or it
    cannot be written."""
    if run_dir is None:
        return None
    folder = run_dir / "catch"
    body = {"source": verdict.source, "why": verdict.text, "gpu_hang": verdict.gpu_hang, "signal": getattr(stop, "signal", None),
            "threads": threads, "report": rows}  # fmt: skip
    with contextlib.suppress(OSError):
        return catchfiles.write_new(folder, "hang", catchfiles.next_number(folder, "hang"), json.dumps(body))
    return None
