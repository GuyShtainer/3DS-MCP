"""The sampler loop of ``n3ds_profile`` (B3 plan sections 2.5, 3.1, 4, 5.3, 5.6).

``run`` drives ``CatchSession.sample_interrupted`` on the pace ``Pacer`` sets: before every sample it does what K22's
``n3ds_wait_for_global`` does before every poll (loss before live, ended before stopped), it keeps the budget and the caps, it
answers every outcome as the plan's section 5.3 table says, and it names and unwinds the samples only after the last ``c``,
in a worker thread. Every result is PERTURBED and no timing result (C9): nothing here judges a verdict or imports ``run.claims``.

K19 TODO: once ``lane/k19`` puts ``halt_lock`` on ``CatchSession``, take it per sample (never per run) around the
``sample_interrupted`` call below. It is not on this base, so nothing here takes it.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import anyio
from anyio import to_thread

from threeds_mcp import __version__
from threeds_mcp.gdb.unwind import unwind
from threeds_mcp.profile import output, pace
from threeds_mcp.profile.model import Name, Profile, Sample
from threeds_mcp.server.results import Failed, Reason, Refused, Unknown

SKIPS_MAX = 3  # F requests pending this many samples in a row end the run (``hio_busy``)
SKIP_WAIT_S = pace.HALT_FLOOR_NEXT_S  # the wait after a skipped sample (nothing was sent for it)
OFFLINE_MIN_S = 5.0  # the offline pass starts only with this much time left
THREAD_CAP = 16  # all mode reads at most this many threads per sample (``catch.SAMPLE_THREADS_MAX``)
TOOL_NAME = "n3ds_profile"


class _Calibration(Protocol):
    def param(self, name: str) -> float: ...


@dataclass
class Run:
    """What a finished run hands the tool: the plain data of the files, the profile for the reply, and why it ended.

    ``ended``: ``done``, ``exited``, ``probe_hushed``, ``deadline`` or ``hio_busy``. ``profile`` is None only when there was no time to
    name the samples (then ``flat_text`` and ``folded`` are None too and only the raw files were written). ``saved`` is ``profile/<n>``
    or None when the files were not written."""

    ended: str
    samples: int
    profile: Profile | None
    header: str
    flat_text: str | None
    folded: list[str] | None
    sample_rows: list[dict[str, Any]]
    session: dict[str, Any]
    report: pace.PaceReport
    saved: str | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class _State:
    """The loop's mutable record, so the ``finally`` can write what happened even when the loop did not finish."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    raw: list[tuple[str, dict[str, int], bytes, dict[str, Any]]] = field(default_factory=list)  # (thread, registers, stack, its row entry) for the offline pass
    reason: str = ""
    regions: tuple[Any, ...] | None = None
    thread_ids: list[str] | None = None
    threads_lost: int = 0
    cut_samples: int = 0
    thread_list_len: int = 0
    skips: int = 0
    start: float = 0.0
    elapsed: float = 0.0


def _header(report: pace.PaceReport) -> str:
    return (
        f"perturbed: the app was halted {report.samples} times for {report.halted_total_s * 1000:.0f} ms in total "
        f"({report.halted_share * 100:.1f}% of {report.elapsed_s:.1f} s); a profile ranks code, it measures no timing (C9)"
    )


async def _loss_answer(live: Any, calibration: _Calibration, samples: int, sent: bool = False) -> str:
    """K22's ``answer_loss`` for a session that ended (section 2.5): ``"exited"`` ends the run OK partial; every other end raises.

    Lost and proven running: FAILED ``catch_lost``. Lost and not proven: one UNKNOWN ``catch_lost`` (the session's own latch is
    the loss's latch; the tool raises once and marks it reported). Any other end (asked, another launch, idle): FAILED
    ``not_caught``. ``sent`` is True once an interrupt went out (the halt was real, even with no sample taken): only when nothing
    was ever sent are the non-loss ends REFUSED (K22: bytes out is FAILED, never REFUSED)."""
    ended = live.ended
    assert ended is not None  # noqa: S101
    if ended.why == "exited":
        if samples == 0:
            if sent:
                raise Failed(Reason.NOT_CAUGHT, "the caught app exited during the first sample (the interrupt had gone out)")
            raise Refused(Reason.NOT_CAUGHT, "the caught app has exited")
        return "exited"
    if not ended.why.startswith("lost"):
        if samples == 0 and not sent:
            raise Refused(Reason.NOT_CAUGHT, f"the catch ended before the first sample ({ended.why})")
        raise Failed(Reason.NOT_CAUGHT, f"the catch ended during the profile ({ended.why})")
    if ended.result == "":  # the resume proof is still running: give it the RSP timeout, then answer as latched
        with anyio.move_on_after(calibration.param("rsp_timeout_s")):
            while ended.result == "":
                await anyio.sleep(0.02)
    if ended.result == "failed":
        raise Failed(Reason.CATCH_LOST, f"{ended.why} (the app was proven to run)")
    live.loss_reported = True
    raise Unknown(ended.reason or Reason.CATCH_LOST, f"the catch was lost during the profile: {ended.why}; the app may still be halted")


def _name_of(view: Any) -> Callable[[int], Name | None]:
    def name(address: int) -> Name | None:
        frame = view.symbolizer.lookup(address)
        return None if frame.function is None else Name(frame.function, frame.file, frame.line)

    return name


def _offline(view: Any, raw: list[tuple[str, dict[str, int], bytes, dict[str, Any]]], mode: str) -> Profile:
    """Unwind and name every sample (runs in a worker thread, after the last resume). Guessed frames are dropped by the model.
    The frame addresses go back into the sample's own row entry, for ``samples.jsonl``."""
    profile = Profile(_name_of(view), mode=mode)
    for tid, regs, stack, entry in raw:
        frames = unwind({**regs, "r11": regs.get("fp", 0)}, stack, cfi=view.cfi, is_code=view.in_text)
        profile.add(Sample(tid, tuple(frames)))
        entry["frames"] = [frame.pc for frame in frames]
    return profile


def _sample_row(index: int, elapsed: float, read: Any) -> dict[str, Any]:
    return {
        "n": index,
        "t": round(elapsed, 3),
        "halted_ms": round(read.halted_s * 1000, 1),
        "outcome": read.outcome,
        "cut": bool(read.cut),
        "stop_thread": read.stop_thread,
        "threads": [
            {"tid": t.tid, **{k: v for k, v in t.registers.items() if k in ("pc", "lr", "sp")}, **({"error": t.error} if t.error else {})}
            for t in read.threads
        ],
    }


async def run(
    live: Any,
    view: Any,
    pacer: pace.Pacer,
    *,
    seconds: int,
    threads: str,
    stack: bool,
    hush: Callable[[], None] | None,
    time_left: Callable[[], float],
    clock: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]],
    calibration: _Calibration,
    seed: int | None = None,
    halt_clock: Callable[[], float] = time.monotonic,
) -> Run:
    """Sample the caught app for ``seconds`` of ``clock`` and return the profile as plain data (the files are written too).

    ``hush`` raises ``Refused(probe_hushed)`` while a hush window is open (None: no probe). ``time_left`` is the gate's seconds left
    (``GateSession.time_left_s``). ``halt_clock`` times one sample's halt for the cap between reads. Returns a ``Run``; ends OK
    partial on an exit, a hush, the deadline or three skips in a row. Raises ``Refused`` when nothing was sent (hush before the
    first sample, no catch), ``Failed`` for a stop (``catch_stopped``), no time for the first sample (``deadline``) or a loss proven
    harmless, and ``Unknown`` for a loss not proven or any timeout the session raised; a stub error (``RspReplyError``) passes up.
    After a cancel or any raise only the two raw files are written, and a ``Failed`` or ``Unknown`` text names them."""
    state = _State(start=clock())
    rsp = calibration.param("rsp_timeout_s")
    reserve = pace.OFFLINE_RESERVE_S + calibration.param("halt_budget_s") + 2 * rsp
    all_mode = threads == "all"
    stack_bytes = 512 if stack else 0  # MEM_READ_MAX of the wire; the session clamps it to the mapping that holds sp

    def settings(ended: str) -> dict[str, Any]:
        report = pacer.report(state.elapsed)
        return {
            "tool": TOOL_NAME, "perturbed": True, "timing_pass": False, "ended": ended, "samples": report.samples,
            "effective_hz": round(report.effective_hz, 3), "halted_ms_total": round(report.halted_total_s * 1000, 1),
            "halted_ms_max": round(report.halted_max_s * 1000, 1), "halted_share": round(report.halted_share, 4),
            "threads_mode": threads, "stack": stack, "seconds": seconds, "hz": pacer.hz, "max_halted_share": pacer.share,
            "thread_cap": THREAD_CAP, "thread_list_len": state.thread_list_len, "threads_lost": state.threads_lost,
            "cut_samples": state.cut_samples, "seed": seed, "version": __version__, "build_id": getattr(view, "build_id", None),
        }

    def save_raw(ended: str) -> str | None:
        state.elapsed = clock() - state.start
        return output.save(live.run_dir, _header(pacer.report(state.elapsed)), None, None, state.rows, settings(ended))

    try:
        await _loop(live, pacer, state, seconds=seconds, all_mode=all_mode, stack_bytes=stack_bytes, hush=hush, time_left=time_left,
                    clock=clock, sleep=sleep, calibration=calibration, reserve=reserve, rsp=rsp, halt_clock=halt_clock)
    except BaseException as exc:  # a cancel, a Failed/Unknown/Refused, a stub error: only the raw files, synchronously (no await)
        if state.rows:
            cancelled = isinstance(exc, anyio.get_cancelled_exc_class())
            saved = save_raw(state.reason or ("cancelled" if cancelled else f"error: {type(exc).__name__}"))
            if isinstance(exc, (Failed, Unknown)):
                where = f"partial profile in {saved}" if saved else "partial profile not written"
                raise type(exc)(exc.reason, f"{exc.text} ({where})") from exc
        raise
    ended = state.reason
    mode = "all" if all_mode else "running"
    profile: Profile | None = None
    notes: list[str] = []
    try:  # the offline pass and the save are inside the net too: on an error or a cancel the raw files are still written
        state.elapsed = clock() - state.start
        flat_text = folded = None
        if time_left() >= OFFLINE_MIN_S:
            try:
                profile = await to_thread.run_sync(_offline, view, state.raw, mode)
                header = _header(pacer.report(state.elapsed))
                flat_text, folded = profile.flat_text(header), profile.folded()
            except Exception as exc:  # noqa: BLE001 (any naming failure keeps the raw files; a cancel is a BaseException and goes to the outer except)
                profile = flat_text = folded = None
                notes.append(f"naming the samples failed ({type(exc).__name__}): only the raw files were written")
        else:
            notes.append("no time to name the samples: only the raw files were written")
        report = pacer.report(state.elapsed)
        header = _header(report)
        info = settings(ended)
        if profile is not None:
            info |= {"fp_stacks": profile.fp_stacks, "truncated": profile.truncated}
        if notes:
            info["note"] = notes[0]
        saved = output.save(live.run_dir, header, flat_text, folded, state.rows, info)
    except BaseException as exc:  # a cancel or a loud save error: the raw files first, then the same exception
        if state.rows:
            save_raw("cancelled" if isinstance(exc, anyio.get_cancelled_exc_class()) else f"error: {type(exc).__name__}")
        raise
    return Run(ended, report.samples, profile, header, flat_text, folded, state.rows, info, report, saved, notes)


async def _loop(
    live: Any, pacer: pace.Pacer, state: _State, *, seconds: int, all_mode: bool, stack_bytes: int, hush: Callable[[], None] | None,
    time_left: Callable[[], float], clock: Callable[[], float], sleep: Callable[[float], Awaitable[None]], calibration: _Calibration,
    reserve: float, rsp: float, halt_clock: Callable[[], float],
) -> None:
    """The paced loop. Sets ``state.reason`` to why it stopped (or before it raises)."""
    taken = 0
    sent = False  # True once an interrupt may have gone out: a REFUSED means nothing was sent
    while True:
        elapsed = clock() - state.start
        if elapsed >= seconds:
            state.reason = "done"
            return
        if live.ended is not None:  # K22's order: the loss first (it may be a loss), then the live-and-running check
            state.reason = await _loss_answer(live, calibration, taken, sent)
            return
        if live.state != "running":
            state.reason = "stopped"
            if taken == 0:
                raise Refused(Reason.CATCH_STOPPED, "the caught app is stopped: read it with n3ds_catch_log")
            raise Failed(Reason.CATCH_STOPPED, f"the caught app stopped during the profile ({live.kind or 'a stop'}): read it with n3ds_catch_log")
        if hush is not None:
            try:
                hush()
            except Refused as exc:
                if exc.reason is not Reason.PROBE_HUSHED or taken == 0:
                    raise
                state.reason = "probe_hushed"
                return
        if not pace.may_start(time_left(), reserve):
            if taken == 0:
                raise Failed(Reason.DEADLINE, "too little time is left for a first sample: ask again")
            state.reason = "deadline"
            return
        began = halt_clock()

        def may_read() -> bool:
            return pace.may_read(time_left(), halt_clock() - began, rsp)

        ids = None if not all_mode else (state.thread_ids if state.thread_ids is not None else [])
        sent = True  # set before the call: a cancel or a raise inside it has already sent bytes
        read = await live.sample_interrupted(ids, stack_bytes, state.regions, may_read)
        if read.outcome == "skipped":
            sent = taken > 0  # a skip sent nothing
        elapsed = clock() - state.start
        if live.ended is not None:  # exited or lost mid-sample: answered as in a gap, never as a profile
            state.reason = await _loss_answer(live, calibration, taken, sent)
            return
        if read.outcome == "ended":
            state.reason = "exited"
            return
        if read.outcome in ("raced", "no_thread"):
            state.reason = "stopped"
            state.rows.append(_sample_row(len(state.rows) + 1, elapsed, read))
            if read.outcome == "no_thread":
                raise Failed(Reason.CATCH_STOPPED, "Luma answered the interrupt with no thread; the app is halted on our interrupt: end it with n3ds_catch_end")
            raise Failed(Reason.CATCH_STOPPED, f"stopped on {read.kind or 'a stop'} during the profile: read it with n3ds_catch_log")
        if read.outcome == "skipped":
            state.skips += 1
            if state.skips >= SKIPS_MAX:
                if taken == 0:
                    raise Refused(Reason.BUSY, "an F request is pending: ask again")
                state.reason = "hio_busy"
                return
            await sleep(SKIP_WAIT_S)
            continue
        state.skips = 0
        taken += 1
        row = _sample_row(taken, elapsed, read)
        state.rows.append(row)
        state.cut_samples += bool(read.cut)
        state.threads_lost += read.threads_lost
        if read.regions is not None:
            state.regions = tuple(read.regions)
        if all_mode:
            state.thread_ids = [] if read.refresh_threads else list(read.thread_ids or state.thread_ids or [])
            state.thread_list_len = max(state.thread_list_len, len(read.thread_ids))
        for thread, entry in zip(read.threads, row["threads"], strict=True):
            if thread.registers.get("pc") is not None and not thread.error:
                state.raw.append((thread.tid, dict(thread.registers), thread.stack, entry))
        gap = pacer.gap(read.halted_s)
        await sleep(max(0.0, min(gap, seconds - (clock() - state.start))))
