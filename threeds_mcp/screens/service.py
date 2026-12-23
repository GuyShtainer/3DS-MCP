"""``Screens``: the real ``ScreensFacade`` and the owner of the context (PLAN 3.7).

Build it, give its ``context`` to the ``Console``, then ``bind`` the console::

    screens = Screens()
    console = Console(..., screens=screens, context=screens.context, ...)
    screens.bind(console)

Everything the macro needs comes from the console's facades; the closed-check provider is chosen from
the context and the flags (``g_frame`` only for the test app with ``gdb_attach`` cleared, else guard
confirmation). Samples for the clock model live here and are also fed to ``console.clock``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, Literal

import anyio

from threeds_mcp.config import ConfigError, read_console_config, state_dir, validate_combo_for_outside
from threeds_mcp.run.clock import MIN_INLIERS
from threeds_mcp.screens.clockfit import SampleBook
from threeds_mcp.screens.closedcheck import (
    PROVIDER_ERRORS,
    CameraCheck,
    ChainCheck,
    ClosedCheck,
    CLOSED_QUESTION,
    ConfirmCheck,
    DeferredCheck,
    GFrameCheck,
    Verdict,
)
from threeds_mcp.screens.aprobe import AProbeResult, run_a_probe
from threeds_mcp.screens.context import (
    FBI_CONTEXTS,
    FBI_MAIN_0,
    HOME,
    HOME_CLOSE_PROMPT,
    TEST_APP,
    UNKNOWN,
    ContextTracker,
    MenuState,
)
from threeds_mcp.screens.image import ImageError, encode_png
from threeds_mcp.screens.macro import Capture, MacroConfig, MacroResult, ShotMacro
from threeds_mcp.screens.menuscripts import menu_scripts
from threeds_mcp.screens.sdcard import ShotCard
from threeds_mcp.screens.timing import CONFIRM_TTL_S, GDB_CALL_TIMEOUT_S
from threeds_mcp.server.answers import under_keeper
from threeds_mcp.server.deadlines import ToolBudget, screenshot_budget
from threeds_mcp.server.facade import ClockSample, Console, ContextState, ShotResult, Which
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, Unknown
from threeds_mcp.testapp import TEST_APP_NAME, TEST_APP_TITLE_ID

DEFAULT_TEST_APP_MANIFEST = "testapp"  # the manifest name used as the GDB read target when no manifest is loaded
DEFAULT_FRAME_SYMBOL = "g_frame"
GFRAME = "g_frame"
TEST_APP_QUESTION = "Is the test app in front?"
HOME_QUESTION = "Is the console on the HOME menu?"
FBI_MAIN_0_QUESTION = "Was FBI just started from HOME, on its main menu with the cursor on the first item?"
CONFIRM = "confirm"
DEFERRED = "deferred"
Provider = Literal["g_frame", "confirm", "deferred"]
BOOTSTRAP_BASE_S = 5.0
STALE_BUDGET_MARGIN_S = 30.0  # the budget counts a re-verify confirm when the context is this close to its TTL

Sleep = Callable[[float], Awaitable[None]]


def captures_for(which: Which, right_eye: bool = False) -> tuple[Capture, ...]:
    """The captures a ``which`` asks for (the right eye rides with the top screen)."""
    keys: list[str] = []
    if which in ("top", "both"):
        keys.append("top")
        if right_eye:
            keys.append("top_right")
    if which in ("bottom", "both"):
        keys.append("bottom")
    return tuple(Capture(key) for key in keys)  # type: ignore[arg-type]


def clock_need_text(clock: Any) -> str:
    """The refusal text for a missing clock model: how many samples are held and how many more are needed."""
    counter = getattr(clock, "sample_count", None)  # ClockStore.sample_count() already exists (pruned): no new property needed
    have = counter() if callable(counter) else None
    if not isinstance(have, int):
        return "no clock model to centre the name search on: refresh the clock first (n3ds_clock_refresh)"
    more = max(MIN_INLIERS - have, 1)
    return f"needs {MIN_INLIERS} clock samples (have {have}): call n3ds_clock_refresh {more} more time{'s' if more != 1 else ''}"


class Screens:
    """Implements ``ScreensFacade``; ``.context`` implements ``ContextFacade``."""

    def __init__(
        self,
        *,
        sleep: Sleep = anyio.sleep,
        combo: Callable[[], Sequence[str]] | None = None,
        shots_dir: Callable[[], Path] | None = None,
        shot_contexts: Callable[[], tuple[str, ...]] | None = None,
        menu_initial: MenuState = "deferred",
        inert_keys: Callable[[], frozenset[str] | None] = lambda: None,
        new_process_frame_ok: Callable[[], bool] = lambda: False,
    ) -> None:
        self._shot_contexts = shot_contexts  # the contexts (besides test_app and home) the flag clears for a shot
        self._sleep = sleep
        self._combo_source = combo
        self._shots_dir_source = shots_dir
        self._console: Console | None = None
        self.samples = SampleBook()
        self.seen_names: set[str] = set()
        self._counter = 0
        self.context = ContextTracker(
            lambda: self._need().clock.mono(),
            lambda: self._need().calibration.flag("home_navigation"),
            menu_initial=menu_initial,
            inert_keys=inert_keys,
            new_process_frame_ok=new_process_frame_ok,
        )

    # ---- wiring -----------------------------------------------------------------------------------
    def bind(self, console: Console) -> None:
        """Give the screens their console (they need it only at call time)."""
        self._console = console

    def _need(self) -> Console:
        if self._console is None:
            raise RuntimeError("Screens.bind(console) was not called")
        return self._console

    # ---- providers and budgets -------------------------------------------------------------------------
    def provider_for(self, context_name: str) -> Provider:
        """``deferred`` for every FBI context and the HOME close prompt; ``g_frame`` for the test app with
        ``gdb_attach`` cleared; otherwise guard confirmation."""
        if context_name in FBI_CONTEXTS or context_name == HOME_CLOSE_PROMPT:
            return DEFERRED
        if context_name == TEST_APP and self._need().calibration.flag("gdb_attach"):
            return GFRAME
        return CONFIRM

    def shot_budget(self) -> ToolBudget:
        """The screenshot deadline and lease for the current context (PLAN 3.8: g_frame 15 s, confirm 15 s + bound)."""
        console = self._need()
        ctx = console.context.current()
        provider = self.provider_for(ctx.name)
        bound = console.calibration.param("confirm_bound_s")
        base = screenshot_budget(provider, bound)
        if provider == CONFIRM and self._confirm_age(ctx) > CONFIRM_TTL_S - STALE_BUDGET_MARGIN_S:
            return ToolBudget.of(base.deadline_s + bound)  # the macro will ask "is it still in front?" first (V1)
        return base

    def _confirm_age(self, ctx: ContextState) -> float:
        """Seconds since ``ctx`` was set (by a human answer, or by a shot whose closed check the human confirmed)."""
        return self._need().clock.mono() - ctx.set_mono

    def bootstrap_budget(self, name: str) -> ToolBudget:
        """Deadline and lease of a context bootstrap (a confirm waits for the human)."""
        console = self._need()
        if name == TEST_APP and console.calibration.flag("gdb_attach"):
            return ToolBudget.of(BOOTSTRAP_BASE_S)
        bound = console.calibration.param("confirm_bound_s")
        questions = 2 if console.context.menu().state == "deferred" else 1  # the context question, then the guard question
        return ToolBudget.of(BOOTSTRAP_BASE_S + questions * bound)

    def _gframe(self) -> GFrameCheck:
        console = self._need()
        manifest = console.manifests.for_process(TEST_APP_NAME)
        target = manifest.name if manifest else DEFAULT_TEST_APP_MANIFEST
        symbol = (manifest.frame_symbol if manifest else "") or DEFAULT_FRAME_SYMBOL
        return GFrameCheck(console.gdb, target, symbol, self._sleep)

    def _chain(self, provider: str) -> ClosedCheck:
        console = self._need()
        providers: list[ClosedCheck] = []
        if provider == GFRAME:
            providers.append(self._gframe())
        if console.calibration.flag("camera_closed_check"):
            providers.append(CameraCheck())
        if provider == DEFERRED:
            providers.append(DeferredCheck())
        if provider == CONFIRM:
            bound_s = console.calibration.param("confirm_bound_s")
            providers.append(ConfirmCheck(console.guard, bound_s=bound_s, in_macro=True))
        return ChainCheck(providers)

    @property
    def sleep(self) -> Sleep:
        """The sleep the macro and the wait tools use (``anyio.sleep``; tests inject a virtual one)."""
        return self._sleep

    def _combo_now(self) -> tuple[str, ...]:
        if self._combo_source is not None:
            return tuple(self._combo_source())
        raw = read_console_config().combo
        return tuple(raw.split("+")) if isinstance(raw, str) else tuple(raw)

    # ---- context bootstrap -------------------------------------------------------------------------------
    async def bootstrap(self, session: GateSession, name: str) -> ContextState:
        """Verify and set a context without a shot (PLAN 3.7); raise ``Refused`` when it cannot be verified."""
        console = self._need()
        cal = console.calibration
        if name == TEST_APP:
            state = await self._bootstrap_test_app(session)
            return await self._settle_menu_by_question(session, state)
        if name == HOME:
            if not cal.flag("home_navigation"):
                raise Refused(Reason.FLAG_OFF, "the home context needs the home_navigation flag")
            answer = await ConfirmCheck(console.guard, HOME_QUESTION, self._confirm_bound()).check(
                session.spec.name
            )
            if answer.verdict is not Verdict.YES:
                console.context.invalidate()
                raise Refused(Reason.CONTEXT_UNKNOWN, f"HOME menu not confirmed ({answer.detail})")
            console.context.set(HOME, CONFIRM)
            return await self._settle_menu_by_question(session, console.context.current())
        if name == FBI_MAIN_0:
            if FBI_MAIN_0 not in self.shot_context_names():
                raise Refused(Reason.FLAG_OFF, f"the {FBI_MAIN_0} context needs {FBI_MAIN_0} in the shot_contexts flag")
            answer = await ConfirmCheck(console.guard, FBI_MAIN_0_QUESTION, self._confirm_bound()).check(session.spec.name)
            if answer.verdict is not Verdict.YES:
                console.context.invalidate()
                raise Refused(Reason.CONTEXT_UNKNOWN, f"FBI's main menu not confirmed ({answer.detail})")
            console.context.set(FBI_MAIN_0, CONFIRM)
            return await self._settle_menu_by_question(session, console.context.current())
        if name in FBI_CONTEXTS:
            raise Refused(Reason.BAD_ARGUMENT, f"{name} is entered by the install and launch steps, never set by hand; use {FBI_MAIN_0}")
        raise Refused(Reason.BAD_ARGUMENT, f"unknown context {name!r}; use test_app, home or {FBI_MAIN_0}")

    async def confirm_menu_closed(self, session: GateSession, *, tool: str) -> bool:
        """The guard question (PLAN 3.1): "Is the Rosalina menu closed?". True only on an explicit yes; it does not
        change the tracker (the caller settles with ``settle_menu("guard")``)."""
        console = self._need()
        answer = await ConfirmCheck(console.guard, CLOSED_QUESTION, self._confirm_bound()).check(tool)
        return answer.verdict is Verdict.YES

    async def _settle_menu_by_question(self, session: GateSession, state: ContextState) -> ContextState:
        """``n3ds_context``: a deferred menu is settled by the test app's frame counter (E-frame) or, failing that,
        by the guard question. A "no" leaves the menu deferred and ends REFUSED (nothing was sent)."""
        console = self._need()
        tracker = console.context
        if tracker.menu().state != "deferred":
            return state
        if state.name == TEST_APP and state.how == GFRAME:
            if tracker.settle_menu("frame"):  # g_frame advanced in the bootstrap: the menu is not open over the app
                return state
            # launched here while deferred and the app may run under the menu: ask the guard instead
        if await self.confirm_menu_closed(session, tool=session.spec.name):
            tracker.settle_menu("guard")
            return state
        raise Refused(
            Reason.MENU_UNPROVEN,
            f"the context {state.name} is set, but the Rosalina menu was not confirmed closed; "
            "look at the console, close the menu, and call n3ds_context again",
        )

    def _confirm_bound(self) -> float:
        return self._need().calibration.param("confirm_bound_s")

    async def _bootstrap_test_app(self, session: GateSession) -> ContextState:
        console = self._need()
        if not console.calibration.flag("gdb_attach"):
            answer = await ConfirmCheck(console.guard, TEST_APP_QUESTION, self._confirm_bound()).check(session.spec.name)
            if answer.verdict is not Verdict.YES:
                console.context.invalidate()
                raise Refused(Reason.CONTEXT_UNKNOWN, f"test app not confirmed ({answer.detail})")
            console.context.set(TEST_APP, CONFIRM)
            return console.context.current()
        manifest = console.manifests.for_process(TEST_APP_NAME)
        if manifest is not None and manifest.title_id.upper() != TEST_APP_TITLE_ID:
            raise Refused(Reason.BAD_ARGUMENT, "the manifest for the test app's process does not match the code constants")
        await session.require_gdb()  # gate check 7: this tool reads GDB, its static spec cannot say so (V7)
        await self._require_test_app_running()
        console.context.set(TEST_APP, GFRAME)
        return console.context.current()

    async def _require_test_app_running(self) -> None:
        """The test app's process is listed and its ``g_frame`` advances; else the context drops and ``Refused``."""
        console = self._need()
        try:
            with anyio.fail_after(GDB_CALL_TIMEOUT_S):
                listed = await console.gdb.processes()
        except PROVIDER_ERRORS as exc:
            console.context.invalidate()
            raise Refused(Reason.GDB_UNAVAILABLE, f"processes could not be listed: {type(exc).__name__}") from exc
        if not any(process.name == TEST_APP_NAME for process in listed):
            console.context.invalidate()
            raise Refused(Reason.CONTEXT_UNKNOWN, "the test app is not running")
        if not await self._gframe().advancing():
            console.context.invalidate()
            raise Refused(Reason.CONTEXT_UNKNOWN, "g_frame is not advancing: the test app is not in front; nothing was sent")

    async def _reverify(self, session: GateSession, ctx: ContextState, provider: str, tool: str) -> None:
        """Before the first packet of a macro run: is the context still true? (V1) Raises ``Refused``, nothing sent.

        With gdb: the test app's process is listed and ``g_frame`` advances. With the confirm provider: a context
        set by a human answer is good for ``CONFIRM_TTL_S``; older, the question is asked again and a no or a
        timeout drops the context to unknown."""
        console = self._need()
        if provider == DEFERRED:
            return  # templates and effects verify FBI contexts (Phase 2), not a human or a counter
        if provider == GFRAME:
            await session.require_gdb()
            await self._require_test_app_running()
            return
        if self._confirm_age(ctx) <= CONFIRM_TTL_S:
            return
        if ctx.name == HOME and not console.calibration.flag("home_navigation"):
            console.context.invalidate()
            raise Refused(Reason.FLAG_OFF, "the home context needs the home_navigation flag")
        question = HOME_QUESTION if ctx.name == HOME else TEST_APP_QUESTION
        answer = await ConfirmCheck(console.guard, question, self._confirm_bound()).check(tool)
        if answer.verdict is not Verdict.YES:
            console.context.invalidate()
            raise Refused(Reason.CONTEXT_UNKNOWN, f"the {ctx.name} context is older than {CONFIRM_TTL_S:.0f} s and was not confirmed again ({answer.detail}); nothing was sent")
        console.context.set(ctx.name, CONFIRM)

    # ---- the macro -------------------------------------------------------------------------------------------
    def shot_context_names(self) -> tuple[str, ...]:
        """The contexts a shot may run in: ``test_app`` and ``home`` (Phase 1; ``home`` also needs its own flag at
        bootstrap) plus the ``shot_contexts`` flag's list."""
        extra = self._shot_contexts() if self._shot_contexts is not None else ()
        return (TEST_APP, HOME, *extra)

    async def capture(
        self,
        session: GateSession,
        captures: Sequence[Capture],
        *,
        tool: str | None = None,
        on_missed: Literal["raise", "return"] = "raise",
    ) -> MacroResult:
        """Run the macro for ``captures`` in ``session``'s critical section.

        Raises ``Refused`` (nothing was sent) or ``Unknown`` (the gate latches; the context drops to unknown). With
        ``on_missed="return"`` a missed shot returns ``MacroOutcome.MISSED`` (menu deferred, context unknown) instead.
        """
        console = self._need()
        await self._require_a_person(console)
        cal = console.calibration
        ctx = console.context.current()
        name = tool or session.spec.name
        if ctx.name == UNKNOWN:
            raise Refused(Reason.CONTEXT_UNKNOWN, "no verified context: call n3ds_context first")
        if ctx.name not in self.shot_context_names():
            raise Refused(Reason.CONTEXT_UNKNOWN, f"a shot is not cleared in the {ctx.name} context (the shot_contexts flag)")
        inert = ctx.name == TEST_APP
        try:
            combo = self._combo_now()
        except ConfigError as exc:
            raise Refused(Reason.BAD_ARGUMENT, f"no usable console config for the menu combo: {exc}") from exc
        if not inert:
            error = validate_combo_for_outside(combo)
            if error:
                raise Refused(Reason.BAD_ARGUMENT, f"the menu combo is unsafe outside the test app: {error}")
        provider = self.provider_for(ctx.name)
        max_age_s = cal.param("clock_max_age_min") * 60.0
        a_to_name = cal.param("shot_a_to_name_ms")
        plan = self.samples.plan(console.clock.mono(), max_age_s, cal.param("shot_window_ms"), self._default_q(a_to_name))
        if plan is None:
            raise Refused(Reason.CONTEXT_UNKNOWN, clock_need_text(console.clock))
        if plan.wide and not inert:
            raise Refused(
                Reason.CONTEXT_UNKNOWN,
                "outside the test app the name window must be narrow: it needs at least 3 fresh counted shots from the test app",
            )
        b1_hold_ms = int(cal.param("shot_t_ms"))
        scripts = menu_scripts(combo, b1_hold_ms)  # V4: all three scripts valid, or Refused with nothing sent
        await self._reverify(session, ctx, provider, name)  # V1/V7: still true? gate check 7 when GDB is read
        gframe = self._gframe() if provider == GFRAME else None
        config = MacroConfig(
            scripts=scripts, inert=inert, tool=name, b1_hold_ms=b1_hold_ms,
            open_lease_s=screenshot_budget(provider, cal.param("confirm_bound_s")).lease_required_s,
            window=plan, delay_default_ms=a_to_name, max_age_s=max_age_s, captures=tuple(captures), on_missed=on_missed,
        )  # fmt: skip
        macro = ShotMacro(
            session=session, config=config, card=ShotCard(console.files), chain=self._chain(provider), proof=gframe,
            gdb=console.gdb if cal.flag("gdb_attach") else None,
            shot_target=gframe_target(console), clock=console.clock, sleep=self._sleep, seen=self.seen_names,
        )  # fmt: skip
        try:
            result = await macro.run()
        except Exception:
            console.context.invalidate()  # Unknown (the gate latches) or anything else raised after a play
            raise
        if result.counted and result.q_ms is not None:
            now = console.clock.mono()
            self.samples.add(now, result.q_ms)
            console.clock.add_sample(ClockSample(result.q_ms, "shot", now))
        if result.ok and provider != DEFERRED:
            console.context.set(ctx.name, "shot")  # a deferred-provider context keeps its (expected / template) record
        return result

    async def a_probe(self, session: GateSession, *, tool: str | None = None) -> AProbeResult:
        """Play one lone A with origin ``a_probe`` and look for a screenshot (PLAN 3.2).

        Returns ``AProbeResult(bmp=False)`` when no BMP appeared; a BMP (the menu was open) plays the B tail and
        raises ``Unknown(MENU_UNPROVEN)``; so do two BMPs. Needs a narrow name window (>= 3 fresh counted shots)."""
        console = self._need()
        await self._require_a_person(console)
        cal = console.calibration
        a_to_name = cal.param("shot_a_to_name_ms")
        max_age_s = cal.param("clock_max_age_min") * 60.0
        plan = self.samples.plan(console.clock.mono(), max_age_s, cal.param("shot_window_ms"), self._default_q(a_to_name))
        if plan is None:
            raise Refused(Reason.CONTEXT_UNKNOWN, clock_need_text(console.clock))
        if plan.wide:
            raise Refused(Reason.CONTEXT_UNKNOWN, "the A-probe needs a narrow name window: at least 3 fresh counted shots")
        try:
            return await run_a_probe(
                session, card=ShotCard(console.files), clock=console.clock, sleep=self._sleep, seen=self.seen_names,
                plan=plan, delay_default_ms=a_to_name, b1_hold_ms=int(cal.param("shot_t_ms")),
            )  # fmt: skip
        except Unknown:
            console.context.invalidate()  # the A went out: the context is no longer known
            raise

    async def _require_a_person(self, console: Console) -> None:
        """The menu macro opens Rosalina's menu: under a keeper it is ``Refused`` before anything is asked or sent."""
        if await under_keeper(console.guard):
            raise Refused(Reason.NEEDS_HUMAN, "the menu screenshot macro is not used unattended; n3ds_screen takes the picture through the link")

    def _default_q(self, a_to_name_ms: float) -> float | None:
        """Console clock model offset plus the calibrated A-to-name delay, or None without a model."""
        console = self._need()
        estimate = console.clock.console_time()
        if estimate is None:
            return None
        return (estimate.utc - console.clock.wall()) * 1000.0 + a_to_name_ms

    # ---- ScreensFacade ----------------------------------------------------------------------------------------
    async def shot(self, session: GateSession, which: Which, right_eye: bool = False) -> ShotResult:
        """Run the screenshot macro for ``which`` screens and return PNGs and run-folder paths.

        ``session`` is the calling tool's ``GateSession``: the macro is part of that tool's critical
        section and sends every play through ``session.play``. Failures that latch raise ``Unknown``;
        ``ShotResult.latched`` stays False.
        """
        result = await self.capture(session, captures_for(which, right_eye))
        return self.to_shot_result(result)

    def to_shot_result(self, result: MacroResult) -> ShotResult:
        """Encode a macro result's pixels as PNGs, save them under the shots folder and describe them."""
        images: dict[str, bytes] = {}
        paths: dict[str, str] = {}
        status, note = result.status, result.note
        folder = self.shots_dir()
        for key, pixels in result.pixels.items():
            try:
                png = encode_png(pixels)
            except ImageError as exc:
                status, note = "png_failed", f"{key}: {exc}"
                continue
            images[key] = png
            folder.mkdir(parents=True, exist_ok=True)
            self._counter += 1
            target = folder / f"shot-{result.stem}-{self._counter:03d}_{key}.png"
            target.write_bytes(png)
            paths[key] = str(target)
        sample = None
        if result.counted and result.q_ms is not None:
            sample = ClockSample(result.q_ms, "shot", self._need().clock.mono())
        return ShotResult(status, images, paths, sample, note, latched=False)

    def shots_dir(self) -> Path:
        """Where PNGs go: the open run's folder, else ``<state dir>/shots``."""
        if self._shots_dir_source is not None:
            return self._shots_dir_source()
        run = self._need().run.current()
        return state_dir() / run.folder if run is not None else state_dir() / "shots"


def gframe_target(console: Console) -> str:
    """The GDB read target of the test app (its manifest's name)."""
    manifest = console.manifests.for_process(TEST_APP_NAME)
    return manifest.name if manifest else DEFAULT_TEST_APP_MANIFEST


__all__ = ["AProbeResult", "Provider", "Screens", "captures_for"]
