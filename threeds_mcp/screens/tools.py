"""The screen tools (PLAN 3.7): ``n3ds_screenshot``, ``n3ds_wait_for``, ``n3ds_wait_for_change``,
``n3ds_template_save``, ``n3ds_camera_frame`` and ``n3ds_context`` (the context bootstrap).

Reply budget (R1-m4). Every PNG is under 1 MB (checked on encode). A reply carries at most
``REPLY_BUDGET_BYTES`` = 1 MiB of text plus base64 image data, measured by :func:`reply_size`: the top
screen is inline by default (``inline_all=True`` asks for the others); an image that would push the reply
over the budget is returned by path instead, and the reply says so. The stdio test measures the real thing.

Image delivery: a tool returns an :class:`ImageResult`; ``registry.to_call_tool_result`` turns ``images`` into
MCP image blocks (base64 PNG), inside the same reply budget.
"""

from __future__ import annotations

import base64
import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import anyio

from threeds_mcp.config import state_dir
from threeds_mcp.screens.camera import ROOM_WARNING, CameraError, Runner, grab_frame, run_ffmpeg
from threeds_mcp.screens.image import ImageError, Pixels, Region, mean_abs_diff
from threeds_mcp.screens.macro import Capture, MacroResult
from threeds_mcp.screens.service import GFRAME, Screens, captures_for
from threeds_mcp.screens.templates import (
    DEFAULT_TOLERANCE,
    TemplateError,
    TemplateStore,
    check_template_name,
    match_score,
)
from threeds_mcp.server.deadlines import WAIT_FOR_MAX_S, WAIT_FOR_MAX_SHOTS, ToolBudget, wait_for_budget
from threeds_mcp.server.facade import Console
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.registry import REPLY_BUDGET_BYTES
from threeds_mcp.server.results import Reason, Refused, ResultClass, ToolResult, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec

ContextName = Literal[
    "test_app", "home", "fbi_main_0", "fbi_main_11", "fbi_remote_install_0", "fbi_receive_urls", "fbi_install_prompt",
    "fbi_installing", "fbi_done", "fbi_main_6", "fbi_titles", "fbi_title_action", "fbi_launch_prompt",
]  # the contexts of PLAN 4.1; a test pins the FBI part to context.FBI_CONTEXTS
WAIT_MIN_INTERVAL_S = 1.0  # between the starts of two polling shots
WAIT_DEFAULT_TIMEOUT_S = 30.0
CHANGE_THRESHOLD = 6.0  # mean absolute per-channel difference that counts as "the region changed"
CAMERA_BUDGET = ToolBudget(8.0, 0.0)


@dataclass(frozen=True)
class ImageResult(ToolResult):
    """A ``ToolResult`` that also carries PNGs for inline MCP image blocks: ``images`` is ``(name, png)`` pairs."""

    images: tuple[tuple[str, bytes], ...] = ()


def reply_size(result: ToolResult) -> int:
    """Bytes of a reply: the rendered text plus the base64 form of its images."""
    text = len(result.render().encode("utf-8"))
    images = getattr(result, "images", ())
    return text + sum(4 * ((len(png) + 2) // 3) for _name, png in images)


def _inline_choice(images: dict[str, bytes], inline_all: bool, text_reserve: int) -> tuple[list[str], list[str]]:
    """Split image names into (inline, by path only) by the policy and the reply budget."""
    wanted = list(images) if inline_all else [name for name in images if name == "top"]
    inline: list[str] = []
    used = text_reserve
    for name in wanted:
        cost = 4 * ((len(images[name]) + 2) // 3)
        if used + cost > REPLY_BUDGET_BYTES:
            continue
        inline.append(name)
        used += cost
    return inline, [name for name in images if name not in inline]


def failure_result(result: MacroResult) -> ToolResult:
    """Map a non-OK macro result (one that did not latch) to a FAILED reply."""
    if result.status == "cancelled":
        return failed(Reason.CANCELLED, result.note, stem=result.stem, left_on_sd=result.left_on_sd)
    if result.status in {"pull_failed", "png_failed"}:
        return failed(Reason.INTERNAL, f"{result.status}: {result.note}", stem=result.stem, left_on_sd=result.left_on_sd)
    return failed(Reason.PLAY_FAILED, f"{result.status}: {result.note}", closed_check=result.provider)


def _stamp(console: Console) -> str:
    moment = dt.datetime.fromtimestamp(console.clock.wall(), dt.UTC)
    return moment.strftime("%Y%m%dT%H%M%S") + f"{moment.microsecond // 1000:03d}"


def build_screen_specs(
    screens: Screens,
    console: Console,
    *,
    templates_dir: Callable[[], Path] | None = None,
    camera_runner: Runner = run_ffmpeg,
    platform: str | None = None,
) -> list[ToolSpec]:
    """Return the screen tools' specs, bound to ``screens`` and ``console``."""
    store = lambda: TemplateStore(templates_dir() if templates_dir else state_dir() / "templates")  # noqa: E731

    def wait_budget(args: dict[str, object]) -> ToolBudget:
        raw = args.get("timeout", WAIT_DEFAULT_TIMEOUT_S)
        seconds = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else WAIT_DEFAULT_TIMEOUT_S
        return wait_for_budget(min(max(seconds, 1.0), WAIT_FOR_MAX_S))

    async def n3ds_context(session: GateSession, name: ContextName) -> ToolResult:
        """Tell the server what is in front of the console, verified without a screenshot.
        test_app: the test app's process is running and its frame counter advances (or, without gdb_attach,
        you confirm in the guard window). home: you confirm in the guard window; needs the home_navigation flag.
        fbi_main_0: you confirm in the guard window that FBI was just started, main menu, cursor on the first item;
        needs fbi_main_0 in the shot_contexts flag. The other fbi_* names are entered by the install and launch
        steps, never set by hand (REFUSED).
        A screenshot is refused until a context is set; any other input or any latch drops it to unknown."""
        state = await screens.bootstrap(session, name)
        return ok(f"context {state.name} verified by {state.how}", name=state.name, how=state.how)

    async def n3ds_screenshot(
        session: GateSession,
        which: Literal["top", "bottom", "both"] = "top",
        right_eye: bool = False,
        inline_all: bool = False,
    ) -> ToolResult:
        """Take a screenshot with Rosalina (combo, A, B, B), one critical section; needs a verified context
        (n3ds_context). The top screen comes back inline, other screens by file path unless inline_all is true;
        right_eye adds the right-eye image when the 3D slider is up. A shot that cannot prove the menu closed
        latches the server: clear it with c in the guard window. Without gdb_attach a shot cannot be tied to this
        run, so the files stay on the SD card (the reply's left_on_sd names them); with gdb_attach they are deleted."""
        result = await screens.capture(session, captures_for(which, right_eye))
        if not result.ok:
            return failure_result(result)
        shot = screens.to_shot_result(result)
        if not shot.ok:
            return failed(Reason.INTERNAL, f"{shot.status}: {shot.note}", stem=result.stem)
        inline, by_path = _inline_choice(dict(shot.images), inline_all, text_reserve=8192)
        data = {
            "paths": dict(shot.paths),
            "inline": inline,
            "by_path_only": by_path,
            "slider_up": result.slider_up,
            "closed_check": result.provider,
            "left_on_sd": result.left_on_sd,
        }
        text = f"screenshot {which} taken" + (f"; {result.note}" if result.note else "")
        return ImageResult(ResultClass.OK, None, text, data, None, tuple((name, shot.images[name]) for name in inline))

    async def n3ds_template_save(
        session: GateSession, name: str, region: list[int], screen: Literal["top", "bottom"] = "top"
    ) -> ToolResult:
        """Save the pixels of region [x, y, w, h] of a fresh screenshot as template `name` (user data under the
        state dir's templates folder). n3ds_wait_for later waits until that region looks like it again."""
        try:
            area = Region.parse(region, screen)
            check_template_name(name)  # fail before any input is sent
        except (ImageError, TemplateError) as exc:
            raise Refused(Reason.BAD_ARGUMENT, str(exc)) from exc
        result = await screens.capture(session, [Capture(screen, area)])
        if not result.ok:
            return failure_result(result)
        try:
            path = store().save(name, screen, area, result.pixels[screen])
        except (TemplateError, ImageError, OSError) as exc:
            return failed(Reason.INTERNAL, f"template could not be saved: {exc}")
        return ok(f"template {name} saved", name=name, screen=screen, region=area.as_list(), path=str(path))

    async def _watch(
        session: GateSession,
        screen: Literal["top", "bottom"],
        area: Region,
        timeout: float,
        judge: Callable[[Pixels], ToolResult | None],
    ) -> ToolResult:
        if not 0 < timeout <= WAIT_FOR_MAX_S:
            raise Refused(Reason.BAD_ARGUMENT, f"timeout must be in (0, {WAIT_FOR_MAX_S:g}] seconds")
        if screens.provider_for(console.context.current().name) != GFRAME:
            raise Refused(
                Reason.FLAG_OFF,
                "waiting polls the screenshot macro and needs the g_frame closed check (test app and gdb_attach); "
                "with guard confirmation it would be a human polling loop",
            )
        started = console.clock.mono()
        last_start: float | None = None
        shots = 0
        while shots < WAIT_FOR_MAX_SHOTS:
            if last_start is not None:
                wait = last_start + WAIT_MIN_INTERVAL_S - console.clock.mono()
                if wait > 0:
                    await screens.sleep(wait)
            if console.clock.mono() - started >= timeout:
                break
            last_start = console.clock.mono()
            result = await screens.capture(session, [Capture(screen, area)])
            shots += 1
            if not result.ok:
                return failure_result(result)  # stop at the first non-OK result
            verdict = judge(result.pixels[screen])
            if verdict is not None:
                return verdict
        return failed(Reason.DEADLINE, f"not seen within {shots} shots / {timeout:g} s", shots=shots)

    async def n3ds_wait_for(session: GateSession, template: str, timeout: float = WAIT_FOR_MAX_S / 5) -> ToolResult:
        """Wait until the saved template's region looks like the template again. Polls the screenshot macro:
        at most 10 shots, at least 1 s apart, within `timeout` seconds; stops at the first failed shot. Refused
        unless the g_frame closed check is available (test app with gdb_attach)."""
        try:
            saved = store().load(template)
        except TemplateError as exc:
            raise Refused(Reason.BAD_ARGUMENT, str(exc)) from exc
        shots = {"n": 0}

        def judge(pixels: Pixels) -> ToolResult | None:
            shots["n"] += 1
            score = match_score(pixels, saved.pixels)
            if score <= DEFAULT_TOLERANCE:
                return ok(f"template {template} seen", score=round(score, 2), shots=shots["n"])
            return None

        return await _watch(session, saved.screen, saved.region, timeout, judge)  # type: ignore[arg-type]

    async def n3ds_wait_for_change(
        session: GateSession,
        region: list[int],
        timeout: float = WAIT_FOR_MAX_S / 5,
        screen: Literal["top", "bottom"] = "top",
        threshold: float = CHANGE_THRESHOLD,
    ) -> ToolResult:
        """Wait until region [x, y, w, h] of a screen changes from how it first looked (mean per-channel
        difference above `threshold`). Same bounds as n3ds_wait_for: at most 10 shots, at least 1 s apart."""
        try:
            area = Region.parse(region, screen)
        except ImageError as exc:
            raise Refused(Reason.BAD_ARGUMENT, str(exc)) from exc
        baseline: list[Pixels] = []

        def judge(pixels: Pixels) -> ToolResult | None:
            if not baseline:
                baseline.append(pixels)
                return None
            score = mean_abs_diff(pixels, baseline[0])
            if score > threshold:
                return ok("the region changed", score=round(score, 2))
            return None

        return await _watch(session, screen, area, timeout, judge)

    async def n3ds_camera_frame(session: GateSession) -> ToolResult:
        """Take one JPEG from the host camera (ffmpeg) into the run folder. The camera sees the whole room."""
        run = console.run.current()
        folder = state_dir() / run.folder if run is not None else state_dir() / "camera"
        try:
            path = await anyio.to_thread.run_sync(
                lambda: grab_frame(folder, _stamp(console), platform=platform, runner=camera_runner)
            )
        except CameraError as exc:
            return failed(Reason.INTERNAL, str(exc))
        return ok(f"camera frame saved to {path}. {ROOM_WARNING}", path=str(path), warning=ROOM_WARNING)

    return [
        ToolSpec("n3ds_context", n3ds_context, Kind.CONSOLE, n3ds_context.__doc__ or "",
                 lambda args: screens.bootstrap_budget(str(args.get("name", "test_app")))),
        ToolSpec("n3ds_screenshot", n3ds_screenshot, Kind.CONSOLE, n3ds_screenshot.__doc__ or "",
                 lambda args: screens.shot_budget()),
        ToolSpec("n3ds_template_save", n3ds_template_save, Kind.CONSOLE, n3ds_template_save.__doc__ or "",
                 lambda args: screens.shot_budget()),
        ToolSpec("n3ds_wait_for", n3ds_wait_for, Kind.CONSOLE, n3ds_wait_for.__doc__ or "", wait_budget),
        ToolSpec("n3ds_wait_for_change", n3ds_wait_for_change, Kind.CONSOLE, n3ds_wait_for_change.__doc__ or "",
                 wait_budget),
        ToolSpec("n3ds_camera_frame", n3ds_camera_frame, Kind.SAFETY, n3ds_camera_frame.__doc__ or "",
                 CAMERA_BUDGET, requires_flag="camera"),
    ]  # fmt: skip


__all__ = ["ImageResult", "build_screen_specs", "reply_size"]
