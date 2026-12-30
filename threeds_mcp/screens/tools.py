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
import time
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import anyio

from threeds_mcp.config import state_dir
from threeds_mcp.screens.camera import ROOM_WARNING, CameraError, Runner, grab_frame, run_ffmpeg
from threeds_mcp.screens.image import ImageError, Pixels, Region, downscale, encode_png, mean_abs_diff
from threeds_mcp.screens.jpegladder import JpegMemory
from threeds_mcp.screens.macro import Capture, MacroResult
from threeds_mcp.screens.service import GFRAME, Screens, captures_for
from threeds_mcp.screens.stereo import build_stereo_tools
from threeds_mcp.screens.templates import (
    DEFAULT_TOLERANCE,
    TemplateError,
    TemplateStore,
    check_template_name,
    match_score,
)
from threeds_mcp.server.deadlines import (
    SHOT_GFRAME_DEADLINE_S,
    WAIT_FOR_MAX_S,
    WAIT_FOR_MAX_SHOTS,
    ToolBudget,
    wait_for_budget,
    wait_for_change_budget,
)
from threeds_mcp.server.facade import Console
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.registry import REPLY_BUDGET_BYTES
from threeds_mcp.server.results import Reason, Refused, ResultClass, ToolResult, failed, ok, refused
from threeds_mcp.server.routing import RouteTable, check_requested, decide, settled_result
from threeds_mcp.server.spec import Kind, ToolSpec

ContextName = Literal[
    "test_app", "home", "fbi_main_0", "fbi_main_11", "fbi_remote_install_0", "fbi_receive_urls", "fbi_install_prompt",
    "fbi_installing", "fbi_done", "fbi_main_6", "fbi_titles", "fbi_title_action", "fbi_launch_prompt",
]  # the contexts of PLAN 4.1; a test pins the FBI part to context.FBI_CONTEXTS
WAIT_MIN_INTERVAL_S = 1.0  # between the starts of two polling shots
WAIT_DEFAULT_TIMEOUT_S = 30.0
STREAM_SLACK_S = 3.0  # budget kept for the decode of a frame judged just before the timeout
CHANGE_THRESHOLD = 6.0  # mean absolute per-channel difference that counts as "the region changed"
CAMERA_BUDGET = ToolBudget(8.0, 0.0)
SCALES = (1, 2, 4)  # the inline-copy scales (Amendment 1, I2); the full PNG on disk is always full size
if TYPE_CHECKING:
    from threeds_mcp.link.streamhub import StreamHub

IMAGE_MODES = ("none", "region", "screen")
CAP_RAW_SHOT = 1  # PROTOCOL.md section 7 capability bit (not imported from link.detect: that module reaches screens.image)
JPEG_QUALITY = 3  # the JPEG shot starts at the best quality and steps down on TOO_BIG
JOINT_STEP_QUALITY = 1  # a screenshot step of n3ds_together that names no format: JPEG, from this quality
jpeg_start: ContextVar[int | None] = ContextVar("jpeg_start", default=None)  # set by the joint call around such a step
RIGHT_EYE_MAY_EXIST = "the top screen was in 3D; this shot has the left eye only; ask again with right_eye=true for both eyes"
RIGHT_EYE_TOOL_TEXT = (
    "Pass right_eye=true when you need the stereo pair: the projects on this console draw in stereo 3D, and the right eye "
    "is the only way to see depth or a fault in one eye. It costs about one more top image of time."
)
DETAIL_IS_A_NUMBER = frozenset({"TOO_BIG", "IO", "AM"})  # codes whose ERR detail is a protocol number (a limit, a result code)


@dataclass(frozen=True)
class ImageResult(ToolResult):
    """A ``ToolResult`` that also carries PNGs for inline MCP image blocks: ``images`` is ``(name, png)`` pairs."""

    images: tuple[tuple[str, bytes], ...] = ()


#: Screenshot data left out of the reply while it says nothing (None, false or empty). Every other key is always shown.
QUIET_SHOT_KEYS = frozenset({"right_eye_may_exist", "split_gap_ms", "left_on_sd", "inline_size"})


def _shown_shot(data: Mapping[str, Any]) -> dict[str, Any]:
    """A screenshot's data without the quiet keys that say nothing (a 0 is a value and stays)."""
    return {key: value for key, value in data.items()
            if key not in QUIET_SHOT_KEYS or not (value is None or value is False or value in ("", [], {}, ()))}  # fmt: skip


@dataclass(frozen=True)
class Watched:
    """What the polling loop ended with: the verdict, the shots used, the macro result of the shot that gave the verdict
    (``last``) and, when asked, of the extra whole-screen capture (``whole``)."""

    result: ToolResult
    shots: int
    last: MacroResult | None = None
    whole: MacroResult | None = None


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


def _check_scale(scale: object) -> int:
    """``scale`` as an int of 1, 2 or 4, else ``Refused`` (BAD_ARGUMENT): the SDK schema also pins it."""
    if isinstance(scale, bool) or not isinstance(scale, int) or scale not in SCALES:
        raise Refused(Reason.BAD_ARGUMENT, f"scale must be one of {', '.join(map(str, SCALES))}")
    return scale


def _scaled_png(pixels: Pixels, png: bytes, scale: int) -> tuple[bytes, list[int]]:
    """The inline copy of one image: ``png`` itself at scale 1, else the box-filtered ``pixels`` re-encoded.

    Raises ``ImageError`` (an undivisible size, or an oversize encode); the caller drops only that copy."""
    if scale == 1:
        return png, [pixels.width, pixels.height]
    small = downscale(pixels, scale)
    return encode_png(small), [small.width, small.height]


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
    link_target: Callable[[], Any] | None = None,  # () -> link.client.LinkTarget | None; None: the config folder's
    routes: RouteTable | None = None,  # the route table (PLAN 9.2); None: "auto" is stock, "link" tries the link
    stream: StreamHub | None = None,  # the live screen (PLAN 5.4): while its stream runs, the wait tools read it, not shots
) -> list[ToolSpec]:
    """Return the screen tools' specs, bound to ``screens`` and ``console``."""
    store = lambda: TemplateStore(templates_dir() if templates_dir else state_dir() / "templates")  # noqa: E731
    jpeg_memory = JpegMemory(JPEG_QUALITY)  # one console's specs, so one memory per server and console

    def _stream_slack() -> float:
        """A decode started just before the timeout ends a little after it: while a stream runs the budget holds that."""
        return STREAM_SLACK_S if stream is not None and stream.live() is not None else 0.0

    def wait_budget(args: dict[str, object]) -> ToolBudget:
        raw = args.get("timeout", WAIT_DEFAULT_TIMEOUT_S)
        seconds = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else WAIT_DEFAULT_TIMEOUT_S
        base = wait_for_budget(min(max(seconds, 1.0), WAIT_FOR_MAX_S))
        return ToolBudget.of(base.deadline_s + _stream_slack())

    def change_budget(args: dict[str, object]) -> ToolBudget:
        raw = args.get("timeout", WAIT_DEFAULT_TIMEOUT_S)
        seconds = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else WAIT_DEFAULT_TIMEOUT_S
        image = args.get("image")  # a bad value is REFUSED by the body; the budget only has to be a valid one
        base = wait_for_change_budget(
            min(max(seconds, 1.0), WAIT_FOR_MAX_S), args.get("settle") is True, image if image in IMAGE_MODES else "none"
        )
        return ToolBudget.of(base.deadline_s + _stream_slack())

    async def n3ds_context(session: GateSession, name: ContextName) -> ToolResult:
        """Tell the server what is in front of the console, verified without a screenshot.
        test_app: the test app's process is running and its frame counter advances (or, without gdb_attach,
        you confirm at the guard). home: you confirm at the guard; needs the home_navigation flag.
        fbi_main_0: you confirm at the guard that FBI was just started, main menu, cursor on the first item;
        needs fbi_main_0 in the shot_contexts flag. The other fbi_* names are entered by the install and launch
        steps, never set by hand (REFUSED).
        A screenshot is refused until a context is set; any other input or any latch drops it to unknown."""
        state = await screens.bootstrap(session, name)
        return ok(f"context {state.name} verified by {state.how}", name=state.name, how=state.how)

    async def _link_capture(which: str, right_eye: bool, jpeg: bool = False, lossless: bool = False) -> MacroResult | ToolResult:
        """The route="link" shot: one raw SHOT on a control connection, converted to RGB. Returns a ``MacroResult`` shaped
        like the macro's, or the ``ToolResult`` that ends the call (REFUSED before anything is sent, FAILED after)."""
        from threeds_mcp.link import client as link_client  # here: link.convert imports screens.image (import cycle)
        from threeds_mcp.link.frames import IMAGE_FLAG_3D, SCREEN_BOTTOM, SCREEN_RIGHT_EYE, SCREEN_TOP

        target = (link_target or link_client.default_link_target)()
        if target is None:
            return refused(Reason.LINK_NOT_PAIRED, "no link key is stored; install the fork and pair first")
        wanted = (SCREEN_TOP if which in ("top", "both") else 0) | (SCREEN_BOTTOM if which in ("bottom", "both") else 0)
        if right_eye and which in ("top", "both"):
            wanted |= SCREEN_RIGHT_EYE

        jpeg_notes: list[str] = []
        jpeg_done: list[int] = []  # the quality that succeeded (empty: the shot was raw)
        start = jpeg_start.get()  # not None: JPEG is this call's own choice, so a console without it gets the raw shot

        first = 0
        if jpeg:
            boot = routes.last_boot_count if routes is not None else None
            first = jpeg_memory.start(wanted, boot, JPEG_QUALITY if start is None else start)

        def run() -> link_client.ShotResult:
            end = time.monotonic() + link_client.SHOT_DEADLINE_S  # one deadline for the whole retry chain

            def left() -> float:
                return max(end - time.monotonic(), 0.1)

            with link_client.LinkClient(target.host, target.port, target.key) as link:
                if jpeg:
                    quality = first
                    stepped = False  # a TOO_BIG was answered in this shot
                    while True:  # TOO_BIG: one quality lower, down to 0; LOW_MEMORY, BUSY (or still too big): the raw shot
                        try:
                            got = link.shot(wanted, fmt=1, quality=quality, deadline_s=left())
                            jpeg_done.append(quality)
                            (jpeg_memory.too_big if stepped else jpeg_memory.fitted)(wanted, quality)
                            return got
                        except link_client.ConsoleError as exc:
                            if exc.name == "TOO_BIG" and quality > 0:
                                quality -= 1
                                stepped = True
                                jpeg_notes.append(f"JPEG too big at quality {quality + 1}; retried at {quality}")
                                continue
                            if exc.name == "TOO_BIG":
                                jpeg_memory.too_big(wanted, 0)
                            if exc.name in ("TOO_BIG", "LOW_MEMORY"):
                                jpeg_notes.append(f"JPEG refused ({exc.name}); raw shot instead")
                                break
                            if exc.name == "BUSY":
                                jpeg_notes.append(f"JPEG busy (detail {exc.detail}); raw shot instead")
                                break
                            if exc.name == "IO" and exc.detail == 0:  # no picture within 2 s: the encoder gets no time while a game loads
                                jpeg_notes.append("JPEG not ready in time (IO); raw shot instead")
                                break
                            if exc.name == "UNSUPPORTED" and start is not None:
                                jpeg_notes.append("this console has no JPEG shot; raw shot instead")
                                break
                            raise
                if lossless:  # format "lossless": exact pixels in fewer bytes, or a plain refusal when the console has no bit
                    return link.shot(wanted, fmt=2, deadline_s=left())
                return link.shot(wanted, deadline_s=left())  # raw means a raw SHOT (format 0), whatever the console can do

        try:
            shot = await anyio.to_thread.run_sync(run)
        except link_client.LinkUnreachable as exc:
            return refused(Reason.LINK_UNREACHABLE, str(exc))
        except link_client.LinkNotPaired as exc:
            return refused(Reason.LINK_NOT_PAIRED, f"{exc}; pair the console first")
        except link_client.LinkInert as exc:
            return refused(Reason.LINK_INERT, str(exc))
        except link_client.LinkBadKey as exc:
            return refused(Reason.LINK_BAD_KEY, f"{exc}; the stored key is not the one on the console")
        except link_client.LinkUnsupported as exc:
            return refused(Reason.LINK_UNSUPPORTED, str(exc))
        except link_client.LinkLost as exc:
            return failed(Reason.LINK_LOST, f"the reply to the shot was lost ({exc}); the console state did not change")
        except link_client.ConsoleError as exc:
            if exc.phase == "connect":
                return failed(Reason.LINK_ERROR, f"the console refused the connection: {exc.name}", code=exc.name)
            data = {"detail": exc.detail} if exc.name in DETAIL_IS_A_NUMBER else {}  # S8: no other detail reaches the model
            return failed(Reason.LINK_ERROR, f"the console refused the shot: {exc.name}", code=exc.name, **data)
        except link_client.LinkProtocolError as exc:
            return failed(Reason.LINK_PROTOCOL, f"the link broke its rules and was closed: {exc}")
        notes = jpeg_notes + list(shot.notes)
        if not shot.authenticated:
            notes.append("the shot body was not covered by a verified hash (unauthenticated)")
        if shot.late_torn or any(h.torn for h in shot.headers.values()):
            notes.append("the picture may be torn: the screen changed while it was read")
        may_exist = False
        if right_eye and "top_right" not in shot.pixels:
            notes.append("no right-eye image: the console reported no separate right-eye buffer")
        elif not right_eye and which in ("top", "both") and "top" in shot.headers and shot.headers["top"].flags & IMAGE_FLAG_3D:
            may_exist = True
            notes.append(RIGHT_EYE_MAY_EXIST)
        return MacroResult(
            note="; ".join(notes), stem=_stamp(console), provider="link", pixels=dict(shot.pixels),
            slider_up="top_right" in shot.pixels, right_eye_may_exist=may_exist,
            split_gap_ms=shot.split_gap_ms, held_at_take=shot.held_at_take,
            jpeg_quality=jpeg_done[0] if jpeg_done else None,
        )  # fmt: skip

    async def n3ds_screenshot(
        session: GateSession,
        which: Literal["top", "bottom", "both"] = "top",
        right_eye: bool = False,
        inline_all: bool = False,
        scale: Literal[1, 2, 4] = 1,
        route: Literal["auto", "link", "stock"] = "auto",
        format: Literal["raw", "jpeg", "lossless"] = "raw",
    ) -> ToolResult:
        """Take a screenshot with Rosalina (combo, A, B, B), one critical section; needs a verified context
        (n3ds_context). The top screen comes back inline, other screens by file path unless inline_all is true;
        right_eye (default false; you choose per call) adds the right-eye image of the top screen. Pass right_eye=true
        when you need the stereo pair: the projects on this console draw in stereo 3D, and the right eye is the only way
        to see depth or a fault in one eye. It costs about one more top image of time (another 288,000 bytes, about 1 to 2 s
        on the link route). A 3D top image sent without its right eye says "the top screen was in 3D; this shot has the left
        eye only; ask again with right_eye=true for both eyes".
        A shot that cannot prove the menu closed
        latches the server: a person clears it at the guard. Without gdb_attach a shot cannot be tied to this
        run, so the files stay on the SD card (the reply's left_on_sd names them); with gdb_attach they are deleted.
        scale (1, 2 or 4) shrinks only the inline copy (a box filter); the full-size PNG stays in the run folder and
        `paths` points at it. At scale 4 text cannot be read; use it for polling, not for reading.
        route "link" asks the Rosalina-MCP fork over Wi-Fi instead (needs the fork, a paired key and no verified context):
        no input is sent and the app is not paused; "stock" is the menu macro above; "auto" (the default) takes the link when
        the fork answered at the last detection and reports raw shots, else stock. The road is fixed when the call starts: a
        link failure is this call's result and the call is never repeated on stock. On stock the reply says "weak route".
        format "jpeg" (link route only) asks the console for one small JPEG per screen (at most 65,512 bytes, quality loss,
        far faster than raw); when a screen does not fit it retries one quality lower and, if the console has no room, takes
        the raw shot and says so. format "lossless" (link route only) asks for the very pixels of a raw shot, sent as coded
        blocks (smaller on most screens, at most one byte more per 16 lines); a console without the lossless bit is REFUSED
        with the reason.
        right_eye works the same way on all formats."""
        scale = _check_scale(scale)
        if format not in ("raw", "jpeg", "lossless"):
            raise Refused(Reason.BAD_ARGUMENT, 'format is "raw", "jpeg" or "lossless"')
        if format != "raw" and route == "stock":
            raise Refused(Reason.BAD_ARGUMENT, f'format "{format}" needs the link route')
        try:
            requested = check_requested(route)
        except ValueError as exc:
            raise Refused(Reason.BAD_ARGUMENT, str(exc)) from exc
        if routes is not None:
            decision = await routes.resolve(requested, bit=CAP_RAW_SHOT, tool="n3ds_screenshot")
        else:
            decision = decide(requested, None, bit=CAP_RAW_SHOT, link_only=False, tool="n3ds_screenshot")
        if decision.refusal is not None:
            return decision.refusal
        route = decision.route  # fixed for the rest of this call
        if route == "link":
            result = await _link_capture(which, right_eye, format == "jpeg", format == "lossless")
            if isinstance(result, ToolResult):
                if routes is not None and result.reason in (Reason.LINK_LOST, Reason.LINK_UNREACHABLE, Reason.LINK_PROTOCOL):
                    routes.mark_lost(f"n3ds_screenshot: {result.reason.value}")
                return result
        else:
            result = await screens.capture(session, captures_for(which, right_eye))
        if not result.ok:
            return failure_result(result)
        if route == "stock" and not right_eye and which in ("top", "both") and result.slider_up and not result.right_eye_may_exist:
            result.right_eye_may_exist = True  # the stock route saw the right-eye file next to the top one, but was not asked for it
            result.note = "; ".join(part for part in (result.note, RIGHT_EYE_MAY_EXIST) if part)
        shot = screens.to_shot_result(result)
        if not shot.ok:
            return failed(Reason.INTERNAL, f"{shot.status}: {shot.note}", stem=result.stem)
        wanted = list(shot.images) if inline_all else [name for name in shot.images if name == "top"]
        copies: dict[str, bytes] = {}
        sizes: dict[str, list[int]] = {}
        dropped: list[str] = []
        for name in wanted:
            try:
                copies[name], sizes[name] = _scaled_png(result.pixels[name], shot.images[name], scale)
            except ImageError as exc:
                dropped.append(f"{name}: {exc}")
        inline, _ = _inline_choice(copies, True, text_reserve=8192)
        by_path = [name for name in shot.images if name not in inline]
        data = {
            "paths": dict(shot.paths),
            "inline": inline,
            "by_path_only": by_path,
            "inline_scale": scale,
            "inline_size": {name: sizes[name] for name in inline},
            "slider_up": result.slider_up,  # kept until M10; right_eye_sent is the key to read
            "right_eye_sent": "top_right" in result.pixels,
            "right_eye_may_exist": result.right_eye_may_exist,
            "split_gap_ms": result.split_gap_ms,
            "held_at_take": result.held_at_take,
            "jpeg_quality": result.jpeg_quality,
            "closed_check": result.provider,
            "left_on_sd": result.left_on_sd,
        }
        text = f"screenshot {which} taken" + (f"; {result.note}" if result.note else "")
        data["route"] = route
        if decision.note:
            data["route_note"] = decision.note
        if route == "stock":
            data["weak_route"] = True
            text += "; weak route: the stock screenshot route loses most shots on this console"
        if dropped:
            text += f"; inline copy dropped at scale {scale} ({'; '.join(dropped)}), the full PNG is on disk"
        return ImageResult(ResultClass.OK, None, text, data, None, tuple((name, copies[name]) for name in inline), shown=_shown_shot)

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

    async def _poll(
        session: GateSession,
        screen: Literal["top", "bottom"],
        area: Region,
        timeout: float,
        judge: Callable[[Pixels], ToolResult | None],
        *,
        max_shots: int = WAIT_FOR_MAX_SHOTS,
        exhausted: Callable[[int], ToolResult] | None = None,
        extra: bool = False,
        reserve_s: float = 0.0,
    ) -> Watched:
        """The polling loop: at most ``max_shots`` region shots, at least 1 s apart, each started within ``timeout``.

        With ``extra``, an OK verdict is followed by ONE more capture of the whole screen (no timeout test: it is the
        tail the budget reserves); the caller passes ``max_shots`` one lower so the extra capture is never an 11th shot.

        ``reserve_s`` (0 = off, today's loop) is the gate's time a new shot must still have left: one shot's deadline,
        plus another when the extra capture is owed. The budget's slack (``wait_for_change_budget``) is measured from the
        call's start, but ``timeout`` from here, so the time the gate spent before the body (recheck, precheck) is taken
        from the slack. Reading ``session.time_left_s()`` once here and counting down on the console clock makes the loop
        stop like it ran out of shots instead of starting a shot the budget cannot hold. The first (baseline) shot is
        always taken."""
        if not 0 < timeout <= WAIT_FOR_MAX_S:
            raise Refused(Reason.BAD_ARGUMENT, f"timeout must be in (0, {WAIT_FOR_MAX_S:g}] seconds")
        live = stream.live() if stream is not None else None
        if live is not None and live.asks(screen):  # a stream that did not ask for this screen leaves the shot road; the road is fixed here: a stream that dies mid-wait is this call's FAILED result
            return await _poll_stream(live, screen, area, timeout, judge, exhausted, extra)
        if session.call.joint is not None:  # a stock shot goes through the Rosalina menu, which n3ds_together never opens
            raise Refused(
                Reason.NO_STREAM,
                "a wait step of n3ds_together reads a running stream of that screen only: start one with n3ds_stream_start, "
                "or make this wait a single call",
            )
        if screens.provider_for(console.context.current().name) != GFRAME:
            raise Refused(
                Reason.FLAG_OFF,
                "waiting polls the screenshot macro and needs the g_frame closed check (test app and gdb_attach); "
                "with guard confirmation it would be a human polling loop",
            )
        started = console.clock.mono()
        budget_left = session.time_left_s() if reserve_s > 0 else 0.0  # read once, counted down on the console clock
        last_start: float | None = None
        shots = 0
        while shots < max_shots:
            if last_start is not None:
                wait = last_start + WAIT_MIN_INTERVAL_S - console.clock.mono()
                if wait > 0:
                    await screens.sleep(wait)
            if console.clock.mono() - started >= timeout:
                break
            if reserve_s > 0 and shots > 0 and budget_left - (console.clock.mono() - started) < reserve_s:
                break  # the gate's budget could not hold another shot (and the extra capture): same end as running out
            last_start = console.clock.mono()
            result = await screens.capture(session, [Capture(screen, area)])
            shots += 1
            if not result.ok:
                return Watched(failure_result(result), shots)  # stop at the first non-OK result
            verdict = judge(result.pixels[screen])
            if verdict is None:
                continue
            if not (extra and verdict.cls is ResultClass.OK):
                return Watched(verdict, shots, result)
            wait = last_start + WAIT_MIN_INTERVAL_S - console.clock.mono()
            if wait > 0:
                await screens.sleep(wait)
            whole = await screens.capture(session, [Capture(screen, None)])
            shots += 1
            if not whole.ok:
                return Watched(failure_result(whole), shots)  # the extra shot is held to today's rules too
            return Watched(verdict, shots, result, whole)
        if exhausted is not None:
            return Watched(exhausted(shots), shots)
        return Watched(failed(Reason.DEADLINE, f"not seen within {shots} shots / {timeout:g} s", shots=shots), shots)

    async def _poll_stream(
        live: Any,
        screen: str,
        area: Region,
        timeout: float,
        judge: Callable[[Pixels], ToolResult | None],
        exhausted: Callable[[int], ToolResult] | None,
        extra: bool,
    ) -> Watched:
        """The polling loop on the stream (PLAN 5.6): no shot and no console round trip. It judges the newest real frame, then
        waits for a record newer than the last one it saw; a frame it has judged is never judged again. A frame is decoded only
        when it is judged (about 1 s each), so frames that come faster than that are skipped, newest wins. The baseline is the
        frame on screen at the start. A "same" record that names the judged frame counts as that frame again (the picture is
        still), so a settle can complete; each judgment counts as one shot. A half-size frame cannot be compared with a region
        in full-size coordinates: FAILED."""
        started = time.monotonic()
        shots = 0
        seen = max((r.seq for r in live.records()), default=-1)
        judged = -1
        last_part: Pixels | None = None
        last_whole: Pixels | None = None
        trigger: Any = None

        def made(pix: Pixels, seq: int) -> MacroResult:
            return MacroResult(note=f"stream frame {seq}", stem=_stamp(console), provider="stream", pixels={screen: pix})

        while True:
            elapsed = time.monotonic() - started
            if shots > 0:
                if elapsed >= timeout:
                    break
                record = await anyio.to_thread.run_sync(live.wait_for_record, seen, min(timeout - elapsed, 1.0))
                if record is None:
                    if live.state != "running":
                        return Watched(settled_result(await anyio.to_thread.run_sync(live.screen, (screen,), 0.0), "wait on the stream"), shots)
                    continue
                seen = record.seq
                trigger = record
            settled = await anyio.to_thread.run_sync(live.screen, (screen,), 3.0)
            if settled.kind.value != "OK":
                return Watched(settled_result(settled, "wait on the stream", route="stream"), shots)
            got = settled.value
            if got.record.seq == judged:
                if trigger is None or trigger.kind != "same" or trigger.ref_seq != judged or last_part is None:
                    continue
                shots += 1  # the picture is still the judged one: judge its crop again
                verdict = judge(last_part)
                if verdict is None:
                    continue
                return Watched(verdict, shots, made(last_part, judged), made(last_whole, judged) if extra and verdict.cls is ResultClass.OK and last_whole is not None else None)
            if got.half:
                return Watched(failed(Reason.LINK_ERROR, "the stream is at half size (the console lowered it): a region in full-size "
                                      "coordinates cannot be compared; start the stream with pin_rungs [5] (rung 5 is half size) so the console never takes it", code="half_size_frame"), shots)
            judged = got.record.seq
            whole = got.pixels[screen]
            last_part, last_whole = None, whole
            try:
                part = whole.crop(area)
            except ImageError as exc:
                raise Refused(Reason.BAD_ARGUMENT, f"the region does not fit the {whole.width}x{whole.height} frame: {exc}") from exc
            last_part = part
            shots += 1
            verdict = judge(part)
            if verdict is None:
                continue
            return Watched(verdict, shots, made(part, got.record.seq), made(whole, got.record.seq) if extra and verdict.cls is ResultClass.OK else None)
        if exhausted is not None:
            return Watched(exhausted(shots), shots)
        return Watched(failed(Reason.DEADLINE, f"not seen within {shots} frames / {timeout:g} s", shots=shots), shots)

    async def _watch(
        session: GateSession,
        screen: Literal["top", "bottom"],
        area: Region,
        timeout: float,
        judge: Callable[[Pixels], ToolResult | None],
    ) -> ToolResult:
        return (await _poll(session, screen, area, timeout, judge)).result

    async def n3ds_wait_for(session: GateSession, template: str, timeout: float = WAIT_FOR_MAX_S / 5) -> ToolResult:
        """Wait until the saved template's region looks like the template again. Polls the screenshot macro:
        at most 10 shots, at least 1 s apart, within `timeout` seconds; stops at the first failed shot. Refused
        unless the g_frame closed check is available (test app with gdb_attach). While a stream
        runs that asked for this screen, it waits on the stream instead (no shots); a half-size frame (rung 5) is FAILED
        half_size_frame there: start the stream with pin_rungs [5]."""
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
        settle: bool = False,
        image: Literal["none", "region", "screen"] = "none",
        scale: Literal[1, 2, 4] = 1,
    ) -> ToolResult:
        """Wait until region [x, y, w, h] of a screen changes from how it first looked (mean per-channel
        difference above `threshold`). Same bounds as n3ds_wait_for: at most 10 shots, at least 1 s apart, each
        started within `timeout` (at most 150 s). With settle=true it then keeps shooting until two shots in a row
        differ by at most `threshold` (costs at least one more shot; FAILED not_settled if the screen never rests).
        image="region" returns the region of the last shot, image="screen" takes one more capture of the whole
        screen (up to 15 s more, and one of the 10 shots); either one comes back inline at `scale` (1, 2 or 4; a
        region must divide by it) and as a full-size PNG in the run folder. The image comes with OK only. With settle or
        image="screen" a new shot also starts only while the call's own time still holds it (and the extra capture), so a
        change seen in the last second or so can end FAILED deadline instead of OK. While a stream runs that asked for this screen the wait reads the stream
        instead of shooting (a "same" record re-judges the still picture, so settle completes); a half-size frame (rung 5)
        is FAILED half_size_frame there: start the stream with pin_rungs [5]."""
        try:
            area = Region.parse(region, screen)
        except ImageError as exc:
            raise Refused(Reason.BAD_ARGUMENT, str(exc)) from exc
        scale = _check_scale(scale)
        if image not in IMAGE_MODES:
            raise Refused(Reason.BAD_ARGUMENT, f"image must be one of {', '.join(IMAGE_MODES)}")
        if not isinstance(settle, bool):
            raise Refused(Reason.BAD_ARGUMENT, "settle must be true or false")
        if image == "region" and (area.w % scale or area.h % scale):
            raise Refused(Reason.BAD_ARGUMENT, f"region {area.w}x{area.h} is not divisible by scale {scale}")
        baseline: list[Pixels] = []
        seen: dict[str, Any] = {"change": None, "previous": None, "last": None, "settled": None}

        def judge(pixels: Pixels) -> ToolResult | None:
            if not baseline:
                baseline.append(pixels)
                return None
            if seen["change"] is None:
                score = mean_abs_diff(pixels, baseline[0])
                if score <= threshold:
                    return None
                seen["change"], seen["last"] = score, score
                if not settle:
                    return ok("")
                seen["previous"] = pixels  # the change shot is the first of the settling pair
                return None
            score = mean_abs_diff(pixels, seen["previous"])
            seen["last"] = score
            if score <= threshold:
                seen["settled"] = score
                return ok("")
            seen["previous"] = pixels
            return None

        def exhausted(shots: int) -> ToolResult:
            if seen["change"] is None:
                return failed(Reason.DEADLINE, f"not seen within {shots} shots / {timeout:g} s", shots=shots)
            return failed(
                Reason.NOT_SETTLED,
                f"the region changed but did not settle within {shots} shots / {timeout:g} s",
                score=round(seen["last"], 2),
                change_score=round(seen["change"], 2),
                shots=shots,
            )

        # With image="screen" the loop keeps one of the 10 shots for the extra capture.
        cap = WAIT_FOR_MAX_SHOTS - 1 if image == "screen" else WAIT_FOR_MAX_SHOTS
        # The budget has slack (one shot, two with the extra capture) only with settle or the screen image; a new shot
        # must leave that much of it. At the defaults reserve is 0 and the loop is today's, byte for byte.
        reserve = SHOT_GFRAME_DEADLINE_S * ((1 if image == "screen" else 0) + 1) if settle or image == "screen" else 0.0
        watched = await _poll(
            session, screen, area, timeout, judge,
            max_shots=cap, exhausted=exhausted, extra=image == "screen", reserve_s=reserve,
        )  # fmt: skip
        if watched.result.cls is not ResultClass.OK or watched.last is None:
            return watched.result
        if not settle and image == "none":
            return ok("the region changed", score=round(seen["change"], 2))  # today's reply, byte for byte
        text = "the region changed" + (" and settled" if settle else "")
        data: dict[str, Any] = {"score": round(seen["change"], 2), "shots": watched.shots}
        if settle:
            data["settle_score"] = round(seen["settled"], 2)
        if image == "none":
            return ok(text, **data)
        source = watched.whole if image == "screen" else watched.last
        data["image"] = image
        shot = screens.to_shot_result(source) if source is not None else None
        if shot is None or screen not in shot.images:
            note = f"{shot.status}: {shot.note}" if shot is not None else "no capture"
            # No PNG reached the disk: say so in the data, so a caller can tell this from an image dropped for the
            # reply budget (that one has `paths`). The change itself was proven on the full pixels, so it stays OK.
            return ok(f"{text}; no image ({note})", **data, inline=[], inline_scale=scale, image_error=note)
        data["paths"] = dict(shot.paths)
        try:
            inline_png, size = _scaled_png(source.pixels[screen], shot.images[screen], scale)
        except ImageError as exc:
            return ok(f"{text}; inline image dropped ({exc}), the full PNG is on disk", **data, inline=[], inline_scale=scale)
        inline, _ = _inline_choice({screen: inline_png}, True, text_reserve=8192)
        data.update(inline=inline, inline_scale=scale, inline_size={name: size for name in inline})
        if not inline:
            text += "; image too large for the reply, read it by path"
        return ImageResult(ResultClass.OK, None, text, data, None, tuple((name, inline_png) for name in inline))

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
                 change_budget),
        ToolSpec("n3ds_camera_frame", n3ds_camera_frame, Kind.SAFETY, n3ds_camera_frame.__doc__ or "",
                 CAMERA_BUDGET, requires_flag="camera"),
        *build_stereo_tools(console),  # K21
    ]  # fmt: skip


__all__ = ["ImageResult", "Watched", "build_screen_specs", "reply_size"]
