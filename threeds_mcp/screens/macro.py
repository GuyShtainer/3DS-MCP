"""The screenshot macro, async (PLAN 3.7; copied from ``probe/shot.py`` and ``docs/phase0/PLAN.md`` 1.3).

Sequence: combo + A (one play), find the ``_top`` name by stats in a window, stat the ``_bot`` name,
B held through the file write + neutral + B (one play), closed check, recovery B (test app only),
then pull the wanted screens (partial reads) and delete this run's files through ``delete_own_shot``.

**Before the first packet** the config carries the three validated scripts (open, close, recover; V4), and
nothing in this module sends before they exist.

**The latch rule (R2-B2).** The critical section, the cancel shield and the latch rule start at the
FIRST combo packet and end after B #2 and the closed check. From there on any non-OK outcome (cancel,
abort, ``play_failed``, ``missed``, ``no_bot``, ``ambiguous``, closed check ``no`` or ``unknown``, a
play that cannot be sent) raises ``Unknown`` and the gate latches, unless a ``g_frame`` check then
proves the app runs: that ends as a plain failure result with no latch. A failed or partial open play
leaves the menu possibly open and Rosalina freezes the app only some time after the combo, so that proof
is taken only ``MENU_SETTLE_MS`` after the last packet and over a window of ``PROOF_WINDOW_MS`` (V2).
This replaces the copied ``must_stop``.

**The cancel shield.** The critical section runs in ``session.shielded(limit)``, so a cancel (Claude's
stop, the gate's deadline) cannot cut the combo/A/B/B sequence in half and leave the menu open. The shield
is bounded (V3): every SD, GDB, confirm and play call inside has its own timeout and the whole section ends
after the tool's deadline plus ``SHIELD_MARGIN_S``; when a bound expires the result is ``Unknown`` (latch).
A cancel that arrives meanwhile is honoured right after B #2 and the check: ``cancelled`` is reported and
nothing more is pulled. After the section the console is proven settled (``session.settle``): a slow pull
that misses the tool's deadline must not latch.

**Phase 2 (PLAN 3.1, 8.0).** A closed check may answer ``Verdict.DEFERRED`` (every FBI context): that is OK without
a settle, the tracker records ``defer("shot")`` and the session stays unsettled. A YES settles the tracker's menu
state too (``frame`` for the ``g_frame`` provider, else ``guard``). With ``on_missed = "return"`` a missed shot
returns ``MacroOutcome.MISSED`` (menu deferred, context unknown) instead of raising; every other failure still
raises through ``_fail``. Every play carries ``origin="macro"``; the B tail is armed once a ``_top`` file is found.
"""

from __future__ import annotations

import struct
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

import anyio
import anyio.lowlevel

from threeds_mcp.screens.clockfit import WindowPlan
from threeds_mcp.screens.closedcheck import ClosedCheck, GFrameCheck, Verdict
from threeds_mcp.screens.image import ImageError, Pixels, Region, read_bmp_pixels
from threeds_mcp.screens.menuscripts import MenuScripts, script_ms
from threeds_mcp.screens.sdcard import ShotCard
from threeds_mcp.screens.timing import (
    BOT_WAIT_MS,
    CLEANUP_LIMIT_S,
    CLOCK_SLACK_MS,
    G_SHOT_BYTES,
    GDB_CALL_TIMEOUT_S,
    LAST_SHOT_POLL_MS,
    LAST_SHOT_WAIT_MS,
    MENU_SETTLE_MS,
    PLAY_MARGIN_S,
    POLL_MS,
    PROOF_WINDOW_MS,
    RESCAN_LAG_MS,
    SHIELD_MARGIN_S,
    STAT_PIPELINE,
    TOP_WAIT_MS,
    host_1900_ms,
    shot_name_stem,
    stem_ms,
)
from threeds_mcp.script import Step
from threeds_mcp.server.deadlines import input_budget
from threeds_mcp.server.facade import ClockFacade, GdbFacade, PlayOutcome
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, Unknown

ScreenKey = Literal["top", "bottom", "top_right"]
Sleep = Callable[[float], Awaitable[None]]
SUFFIX: Mapping[str, str] = {"top": "_top.bmp", "bottom": "_bot.bmp", "top_right": "_top_right.bmp"}


class MacroOutcome(str, Enum):
    """How a macro run ended, apart from ``status`` (which stays for Phase 1 callers)."""

    OK = "ok"
    MISSED = "missed"  # only with ``on_missed="return"``: no ``_top`` in the window; the menu is deferred
    FAILED = "failed"


@dataclass(frozen=True)
class FindResult:
    """``find_top``'s answer: the unseen stem (``why == "ok"``), or None with ``missed`` / ``ambiguous``."""

    stem: str | None
    why: str


@dataclass(frozen=True)
class Capture:
    """One screen to bring back: the whole image, or only ``region`` (partial row reads)."""

    key: ScreenKey
    region: Region | None = None


@dataclass(frozen=True)
class MacroConfig:
    """Everything one macro run needs that is decided before the first packet."""

    scripts: MenuScripts  # open / close / recover, built AND validated before the first packet (V4)
    inert: bool  # the test app: wide window, recovery B (R2-m4); decided by the context, never by a manifest
    tool: str
    b1_hold_ms: int  # calibrated T (shot_t_ms), for the report only: the scripts already carry it
    open_lease_s: float  # the lease the guard must show before the combo goes out
    window: WindowPlan
    delay_default_ms: float  # calibrated A-to-name delay, used only to bound the stat search by "now"
    max_age_s: float
    captures: tuple[Capture, ...]
    on_missed: Literal["raise", "return"] = "raise"  # S3 alone uses "return" (PLAN 4.2 step 8)


@dataclass
class MacroResult:
    """What one run produced. ``status`` is ``ok`` or a failure word; failures here never latch (those raise)."""

    status: str = "ok"
    note: str = ""
    stem: str | None = None
    provider: str = ""
    window_ms: float | None = None
    hold_ms: int | None = None
    recovered: bool = False
    slider_up: bool | None = None
    right_eye_may_exist: bool = False  # the top image was 3D (link: flagged 3d; stock: a right-eye file listed) and the eye was not asked for
    split_gap_ms: float | None = None  # link route, split shots only: the first to last capture, from the header ticks
    held_at_take: int | None = None  # link route: the console's total held at the take, when known
    jpeg_quality: int | None = None  # link route: the JPEG quality that succeeded; None when the shot was raw
    last_shot_match: bool | None = None
    q_ms: float | None = None  # the counted clock sample: offset + A-to-name delay
    counted: bool = False
    cancelled: bool = False
    pixels: dict[str, Pixels] = field(default_factory=dict)
    left_on_sd: list[str] = field(default_factory=list)
    outcome: MacroOutcome = MacroOutcome.OK

    @property
    def ok(self) -> bool:
        """True when the shot succeeded."""
        return self.status == "ok"


async def find_top(
    card: ShotCard,
    clock: ClockFacade,
    seen: set[str],
    a_host_ms: float,
    plan: WindowPlan,
    delay_default_ms: float,
    sleep: Sleep,
) -> FindResult:
    """Stat the candidate ``_top`` names nearest-the-centre first. A pass covers the WHOLE candidate range
    before it answers, so two hits anywhere in it are ``ambiguous`` (not just inside one pipelined chunk).

    Rescans (V5): a file appears up to ``RESCAN_LAG_MS`` after its name time, and the clock estimate is good to
    +-half, so a pass starts from where the PREVIOUS pass started (its estimated "now", minus the uncertainty
    and the lag), never from the current time: a slow pass (sequential stats) must not lose the names it
    visited before they existed. The wait ends only when the last pass STARTED after the deadline.

    Shared by the shot macro and the A-probe (``a_host_ms`` is the host time of the A that may have taken a shot)."""
    center = a_host_ms + plan.center_q_ms
    half = plan.half_ms
    lo, hi = int(center - half), int(center + half)
    offset_estimate = plan.center_q_ms - delay_default_ms  # console_ms ~ host_1900 + this
    deadline = clock.mono() + TOP_WAIT_MS / 1000.0
    previous_now: int | None = None
    while True:
        pass_started = clock.mono()
        now_ms = int(host_1900_ms(clock.wall()) + offset_estimate) + CLOCK_SLACK_MS
        upper = min(hi, now_ms + int(half))  # a name cannot be newer than "now" (give or take the window)
        start = lo if previous_now is None else max(lo, previous_now - int(half) - RESCAN_LAG_MS)
        candidates = sorted(
            (ms for ms in range(start, upper + 1) if shot_name_stem(ms) not in seen),
            key=lambda ms: abs(ms - center),
        )
        hits: list[int] = []
        for first in range(0, len(candidates), STAT_PIPELINE):
            chunk = candidates[first : first + STAT_PIPELINE]
            there = await card.exists_many([card.path(shot_name_stem(ms), "_top.bmp") for ms in chunk])
            hits += [ms for ms, found in zip(chunk, there, strict=True) if found]
        if len(hits) > 1:
            return FindResult(None, "ambiguous")
        if hits:
            return FindResult(shot_name_stem(hits[0]), "ok")
        previous_now = now_ms
        if now_ms > hi + RESCAN_LAG_MS or pass_started >= deadline:
            return FindResult(None, "missed")
        await sleep(POLL_MS / 1000.0)


class ShotMacro:
    """One run of the macro. Build it, ``await run()``; it raises ``Refused`` (nothing sent) or ``Unknown`` (latch)."""

    def __init__(
        self,
        *,
        session: GateSession,
        config: MacroConfig,
        card: ShotCard,
        chain: ClosedCheck,
        proof: GFrameCheck | None,
        gdb: GdbFacade | None,
        shot_target: str,
        clock: ClockFacade,
        sleep: Sleep,
        seen: set[str],
    ) -> None:
        self._session, self._cfg, self._card = session, config, card
        self._chain, self._proof = chain, proof
        self._gdb, self._shot_target = gdb, shot_target
        self._clock, self._sleep, self._seen = clock, sleep, seen
        self._before_shot: tuple[int, str] | None = None
        self._last_play_end = clock.mono()
        self._context = session.console.context

    # ---- the whole run ------------------------------------------------------------------------
    async def run(self) -> MacroResult:
        """Run the macro once and return its result (see the module docstring for the latch rule)."""
        try:
            result = await self._run()
        finally:
            self._context.disarm_tail()  # an unused tail never outlives its call
        if result.outcome is MacroOutcome.OK and not result.ok and result.status not in ("cancelled", "pull_failed"):
            result.outcome = MacroOutcome.FAILED  # cancelled / pull_failed: the shot itself was fine
        return result

    async def _run(self) -> MacroResult:
        result = MacroResult(window_ms=self._cfg.window.half_ms, hold_ms=self._cfg.b1_hold_ms)
        self._before_shot = await self._shot_state()
        limit_s = self._session.budget.deadline_s + SHIELD_MARGIN_S
        async with self._session.shielded(limit_s) as bound:
            try:
                await self._critical(result)
            except TimeoutError as exc:  # a call inside the shield outran its own bound
                raise Unknown(
                    Reason.CONTEXT_UNKNOWN, f"screenshot: a call inside the critical section timed out ({exc}); the Rosalina menu may be open"
                ) from exc
        if bound.cancelled_caught:
            raise Unknown(
                Reason.CONTEXT_UNKNOWN,
                f"screenshot: the critical section did not end within {limit_s:.1f} s; the Rosalina menu may be open",
            )
        # _critical returned: the menu is closed (closed check) or g_frame proved the app runs, and it said so
        # through session.settle(). A failure from here on is "settled", not "input in flight".
        if result.stem is not None and not result.ok:
            result.left_on_sd = self._sd_names(result.stem)
        if not result.ok:
            return result
        if await self._cancel_pending():
            self._honour_cancel(result)
            return result
        await self._collect(result)
        return result

    async def _cancel_pending(self) -> bool:
        """True when a cancel arrived during the shielded section (it is honoured here)."""
        try:
            await anyio.lowlevel.checkpoint()
        except anyio.get_cancelled_exc_class():
            return True
        return False

    def _honour_cancel(self, result: MacroResult) -> None:
        """The cancel is honoured after B #2 and the check: nothing is pulled, the shot stays on the SD."""
        result.status = "cancelled"
        result.cancelled = True
        result.note = "cancel honoured after the menu was closed (verified); nothing was pulled"
        if result.stem is not None:
            result.left_on_sd = self._sd_names(result.stem)

    # ---- the critical section: first combo packet .. B #2 and the closed check -------------------
    async def _critical(self, r: MacroResult) -> None:
        cfg = self._cfg
        opened = await self._play("open", cfg.scripts.open, cfg.open_lease_s, first=True)
        if not opened.ok or len(opened.sent_ms) < 3:
            await self._fail(r, "play_failed", opened.error or "the guard did not play the whole combo script")
            return
        a_wall = opened.anchor_wall + opened.sent_ms[2] / 1000.0 - opened.anchor_mono  # sent_ms: absolute mono ms
        a_host_ms = host_1900_ms(a_wall)
        found = await find_top(
            self._card, self._clock, self._seen, a_host_ms, cfg.window, cfg.delay_default_ms, self._sleep
        )
        stem, why = found.stem, found.why
        if stem is None and why == "missed" and cfg.on_missed == "return":
            self._missed(r)
            return
        if stem is None:
            await self._fail(r, why, "no unseen _top file in the window" if why == "missed" else "two unseen _top files in the sweep")
            return
        self._seen.add(stem)
        r.stem = stem
        self._context.arm_tail()  # a BMP exists: the closing Bs are the B tail (PLAN 3.1 d), one play
        top_ms = stem_ms(stem)
        r.q_ms = top_ms - a_host_ms
        if not await self._wait_exists(self._card.path(stem, SUFFIX["bottom"]), BOT_WAIT_MS):
            await self._fail(r, "no_bot", "the _bot file never appeared")
            return
        close = cfg.scripts.close
        closing = await self._play("close", close, input_budget(script_ms(close)).lease_required_s)
        if not closing.ok:
            await self._fail(r, "play_failed", closing.error or "the closing Bs were not played")
            return
        await self._verify_closed(r)

    def _missed(self, r: MacroResult) -> None:
        """``on_missed="return"``: no BMP in the window. Either the combo missed (the A reached the app) or the A was
        lost with the menu open on item 0: unprovable, so the menu is deferred and the context unknown (PLAN 3.3)."""
        r.status, r.outcome = "missed", MacroOutcome.MISSED
        r.note = "no unseen _top file in the window; the Rosalina menu is unproven"
        self._context.defer("missed")
        self._context.invalidate()

    def _closed_yes(self, verdict_provider: str) -> None:
        """The closed check said YES: the session is settled and so is the tracker's menu state."""
        if self._context.settle_menu("frame" if verdict_provider == "g_frame" else "guard"):
            self._session.settle(f"menu closed: {verdict_provider} says yes")

    async def _verify_closed(self, r: MacroResult) -> None:
        verdict = await self._chain.check(self._cfg.tool)
        r.provider = verdict.provider
        if verdict.verdict is Verdict.YES:
            self._closed_yes(verdict.provider)
            return
        if verdict.verdict is Verdict.DEFERRED:
            self._context.defer("shot")  # OK, but not settled: only a later effect proves the menu closed
            r.note = (r.note + " the Rosalina menu stays unproven (deferred) until a later step settles it.").strip()
            return
        if verdict.verdict is Verdict.NO and self._cfg.inert:
            recover = self._cfg.scripts.recover
            played = await self._play("recover", recover, input_budget(script_ms(recover)).lease_required_s)
            r.recovered = True
            if played.ok:
                again = await self._chain.check(self._cfg.tool)
                r.provider = again.provider
                if again.verdict is Verdict.YES:
                    r.note = "the menu was still open: one recovery B closed it"
                    self._closed_yes(again.provider)
                    return
                verdict = again
        raise Unknown(
            Reason.CONTEXT_UNKNOWN,
            f"screenshot: closed check {verdict.verdict.value} via {verdict.provider} ({verdict.detail}); "
            "the Rosalina menu may be open",
        )

    async def _play(self, label: str, script: Sequence[Step], lease_s: float, *, first: bool = False) -> PlayOutcome:
        """Play inside the critical section. Before the first packet a refusal is a plain refusal; after it, it is a latch.

        The play has its own bound (script length + ``PLAY_MARGIN_S``): a ``TimeoutError`` ends the run as ``Unknown``."""
        try:
            with anyio.fail_after(script_ms(script) / 1000.0 + PLAY_MARGIN_S):
                outcome = await self._session.play(script, lease_required_s=lease_s, origin="macro")
        except Refused as exc:
            if first:
                raise
            raise Unknown(
                Reason.CONTEXT_UNKNOWN,
                f"screenshot: the {label} script could not be sent ({exc.reason.value}); the Rosalina menu may be open",
            ) from exc
        self._last_play_end = self._clock.mono()
        return outcome

    async def _fail(self, r: MacroResult, status: str, note: str) -> None:
        """A non-OK outcome after the first combo packet: latch (raise) unless g_frame proves the app runs.

        The menu may still be open (it freezes the app only a moment after the combo), so the proof is only
        taken ``MENU_SETTLE_MS`` after the last packet and across ``PROOF_WINDOW_MS`` (V2)."""
        r.status, r.note = status, note
        if self._proof is not None and await self._proves_running(self._proof):
            r.provider = self._proof.name
            r.note = f"{note}; g_frame kept advancing {MENU_SETTLE_MS} ms after the last packet, so the app runs and the menu is closed"
            self._session.settle("g_frame advancing after the settle time")
            return
        raise Unknown(
            Reason.CONTEXT_UNKNOWN,
            f"screenshot {status}: {note}; nothing proves the Rosalina menu is closed",
        )

    async def _proves_running(self, proof: GFrameCheck) -> bool:
        wait = MENU_SETTLE_MS / 1000.0 - (self._clock.mono() - self._last_play_end)
        if wait > 0:
            await self._sleep(wait)
        return await proof.advancing(PROOF_WINDOW_MS) is True

    # ---- finding the files ------------------------------------------------------------------------
    async def _wait_exists(self, path: str, timeout_ms: int) -> bool:
        deadline = self._clock.mono() + timeout_ms / 1000.0
        while True:
            if await self._card.exists(path):
                return True
            if self._clock.mono() >= deadline:
                return False
            await self._sleep(POLL_MS / 1000.0)

    @staticmethod
    def _sd_names(stem: str) -> list[str]:
        return [ShotCard.path(stem, SUFFIX[key]) for key in ("top", "bottom")]

    # ---- after the critical section: slider, pull, sample, delete ------------------------------------
    async def _collect(self, r: MacroResult) -> None:
        stem = r.stem
        if stem is None:
            raise RuntimeError("a successful shot has a stem")  # unreachable: ok implies a stem
        r.slider_up = await self._card.exists(self._card.path(stem, SUFFIX["top_right"]))
        await self._compare_last_shot(r)
        wide = self._cfg.window.wide
        attributable = r.last_shot_match is True or (r.last_shot_match is None and not wide)
        r.counted = r.last_shot_match is True if self._cfg.inert else r.last_shot_match is not False
        if not attributable:
            r.left_on_sd = self._sd_names(stem)
            r.note = (r.note + " the shot is not attributable to this run: left on the SD.").strip()
            await self._pull(r, stem)
            return
        # V6: claim BEFORE the pull, so that whatever happens next (cancel, failed pull) a bounded, shielded
        # cleanup (or, if that cannot run, a later one) may delete it through delete_own_shot.
        await self._card.claim(stem)
        try:
            await self._pull(r, stem)
        finally:
            await self._delete_own(r, stem)

    async def _pull(self, r: MacroResult, stem: str) -> None:
        try:
            for capture in self._cfg.captures:
                if capture.key == "top_right" and not r.slider_up:
                    r.note = (r.note + " no right-eye image: the console reported no separate right-eye buffer.").strip()
                    continue
                path = self._card.path(stem, SUFFIX[capture.key])
                r.pixels[capture.key] = await read_bmp_pixels(
                    lambda offset, count, p=path: self._card.read_range(p, offset, count), capture.region
                )
        except (ImageError, OSError, RuntimeError, ValueError) as exc:
            r.status, r.note = "pull_failed", f"{type(exc).__name__}: {exc}"

    async def _delete_own(self, r: MacroResult, stem: str) -> None:
        """Delete this run's claimed shot in a bounded, shielded cleanup (it also runs after a cancel). If it cannot
        run to the end the stem stays claimed, so a later ``delete_own_shot`` still accepts it."""
        deleted = False
        async with self._session.shielded(CLEANUP_LIMIT_S):
            try:
                deleted = await self._card.delete(stem)
            except (OSError, RuntimeError, ValueError):  # a TimeoutError is an OSError
                deleted = False
        if not deleted:
            r.left_on_sd = self._sd_names(stem)
            r.note = (r.note + " the shot files could not be deleted from the SD (still claimed).").strip()

    async def _shot_state(self) -> tuple[int, str] | None:
        """(seq, name) of the test app's last shot, or None (no reader, or it cannot read)."""
        if self._gdb is None or not self._cfg.inert:
            return None
        try:
            with anyio.fail_after(GDB_CALL_TIMEOUT_S):
                raw = await self._gdb.read(self._shot_target, "g_shot", G_SHOT_BYTES)
        except (OSError, TimeoutError, RuntimeError, ValueError, KeyError):
            return None
        if len(raw) < G_SHOT_BYTES:
            return None
        (seq,) = struct.unpack_from("<I", raw, 0)
        return seq, raw[4:G_SHOT_BYTES].split(b"\0", 1)[0].decode("ascii", "replace")

    async def _compare_last_shot(self, r: MacroResult) -> None:
        """Ground truth: wait for the app's shot counter to move past the value read before the combo, then compare names."""
        before = self._before_shot
        if before is None or r.stem is None:
            return
        deadline = self._clock.mono() + LAST_SHOT_WAIT_MS / 1000.0
        while True:
            now = await self._shot_state()
            if now is None:
                return
            if now[0] != before[0]:
                if now[1]:
                    r.last_shot_match = r.stem in now[1]
                return
            if self._clock.mono() >= deadline:
                return
            await self._sleep(LAST_SHOT_POLL_MS / 1000.0)


__all__ = ["Capture", "FindResult", "MacroConfig", "MacroOutcome", "MacroResult", "ShotMacro", "find_top"]
