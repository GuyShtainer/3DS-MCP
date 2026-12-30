"""The live-screen tools (PLAN 5.4, 5.6, 9.4): ``n3ds_stream_start``, ``n3ds_stream_stop``, ``n3ds_screen``, ``n3ds_watch`` and
``n3ds_record``. Thin wrappers over ``StreamHub`` / ``StreamSession`` (``link/stream.py``) and ``link/streamview.py``.

Four are CONSOLE tools (gate order unchanged, PLAN 9.2); ``n3ds_stream_stop`` is SAFETY (it only ends activity, so it passes a latch
like ``n3ds_stop``; ``StreamHub`` serializes it against a start). All are link-only. None is ever UNKNOWN: a stream leaves nothing on the
console that a lost connection does not undo, and ``n3ds_screen``'s fallback is one read-only SHOT. A dead stream is never turned
into a picture: ``stream_lost`` / ``stream_stopped`` / ``stale_frame`` are FAILED replies, and ``n3ds_watch`` / ``n3ds_record``
that the stream ends under are FAILED too (``n3ds_record`` keeps what it wrote, and its manifest says why it is short).
"""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import anyio

from threeds_mcp.config import state_dir
from threeds_mcp.link import client as link
from threeds_mcp.link import frames, jpegdec, streamview
from threeds_mcp.link.streamhub import StreamHub
from threeds_mcp.screens import lookclock
from threeds_mcp.screens.image import ImageError, Pixels, downscale, encode_png
from threeds_mcp.screens.tools import ImageResult
from threeds_mcp.screens.video import build_video_tools
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok, refused
from threeds_mcp.server.routing import RouteTable, settled_result
from threeds_mcp.server.spec import Kind, ToolSpec

CAP_STREAM = 10  # PROTOCOL.md section 7
CAP_RAW_SHOT = 1
QUALITY = {"low": 0, "med": 1, "high": 2, "best": 3}
SCREENS = {"top": frames.SCREEN_TOP, "bottom": frames.SCREEN_BOTTOM, "both": frames.SCREEN_TOP | frames.SCREEN_BOTTOM}
BOTH_MAX_FPS = {1: 8, 2: 10}  # by scale, when the caller names none: what both screens held on hardware (2026-12-26)
RUNG_TOP_ONLY = 6  # pinned for "both" unless the caller names its own rungs: at this rung the bottom screen stops
WATCH_MAX_S = 60.0
WATCH_MAX_FRAMES = 12
RECORD_MAX_S = 300.0
DECODE_S = 3.0  # budget kept per decoded frame (the pure Python decoder: about 1 s per 400x240 frame)
_LOST = {"stream_lost", "link_lost", "unreachable"}
_STATE_OF_CODE = {"stale_frame": "stale", "stream_lost": "lost", "stream_stopped": "stopped"}  # a start check's code as a record state
_REFUSALS = {
    "already_running": Reason.STREAM_RUNNING, "stream_running": Reason.STREAM_RUNNING, "ntr_running": Reason.NTR_RUNNING,
    "no_stream": Reason.NO_STREAM, "start_in_progress": Reason.START_IN_PROGRESS, "bad_argument": Reason.BAD_ARGUMENT, "ntr_unavailable": Reason.LINK_UNSUPPORTED,
}  # fmt: skip


def _result(settled: link.Settled, what: str, **data: Any) -> ToolResult:
    """A ``Settled`` as a tool result: the stream's own refusal codes get their reasons, the rest is ``settled_result``'s."""
    if settled.kind is link.ResultKind.REFUSED and settled.code in _REFUSALS:
        return refused(_REFUSALS[settled.code], f"{what}: {settled.message or settled.code}")
    return settled_result(settled, what, route="link", **data)


def _png(pixels: Pixels, scale: int) -> tuple[bytes, list[int]]:
    small = downscale(pixels, scale)
    return encode_png(small), [small.width, small.height]


def build_stream_specs(
    hub: StreamHub,
    routes: RouteTable,
    *,
    record_root: Callable[[], Path],
    link_target: Callable[[], Any] | None = None,
    link_factory: Callable[[link.LinkTarget], link.Link] | None = None,
) -> list[ToolSpec]:
    """The five live-screen specs. ``record_root`` is the folder that recordings and sheets go under (the server passes the run
    folder, else a ``records`` folder of the state dir); ``link_factory`` builds the ``Link`` of the SHOT fallback."""
    factory = link_factory or link.Link

    def _proven(session: GateSession, current: Any, names: tuple[str, ...]) -> str | None:
        """Wait (at most about a second after the last press) for a picture of the running stream that says something about that
        press, and say which of the four words it is. None with the proof off or no press noted."""
        if not lookclock.wanted(state_dir()):
            return None
        context = session.console.context
        clock = lookclock.look_clock(context)
        if clock.press is None:
            return None
        if clock.mark != lookclock.inputs_seen(context):
            return lookclock.UNPROVEN
        give_up = time.monotonic() + lookclock.LIMIT_S + 0.5  # real time: the wait ends even if a clock stands still
        while True:
            records, newest, first_seq, quiet = current.pictures()
            word = lookclock.judge(clock, records, newest, first_seq, names, session.console.clock.mono(), quiet)
            if word is not None:
                lookclock.note_trial(state_dir(), clock, records, word, session.console.clock.mono())
                return word
            if current.state != "running" or time.monotonic() >= give_up:
                return lookclock.UNPROVEN
            current.wait_for_record(records[-1].seq if records else -1, 0.02)

    def _arg_refusal(text: str) -> ToolResult:
        return refused(Reason.BAD_ARGUMENT, text)

    def _stamp() -> str:
        moment = dt.datetime.now(dt.UTC)
        return moment.strftime("%Y%m%dT%H%M%S") + f"{moment.microsecond // 1000:03d}"

    def _note_loss(settled: link.Settled) -> None:
        if settled.code in _LOST:
            routes.mark_lost(f"the stream: {settled.code}")

    async def n3ds_stream_start(
        session: GateSession,
        source: Literal["rosalina", "ntr"] = "rosalina",
        screens: Literal["top", "bottom", "both"] = "top",
        quality: Literal["low", "med", "high", "best"] = "high",
        scale: Literal[1, 2] = 1,
        max_fps: int | None = None,
        pin_rungs: list[int] | None = None,
    ) -> ToolResult:
        """Start the live screen (link only). source "rosalina" is the built-in stream (frames are read with n3ds_screen,
        n3ds_watch, n3ds_record and by the wait tools); "ntr" is NTR-HR, started by the Mac on request, and never while the
        built-in stream runs (REFUSED, nothing sent). quality low, med, high or best; scale 2 is half size; max_fps 0 is
        as fast as the console can (left out: 0, but for screens "both" 8 at full size and 10 at half size); pin_rungs
        lists degrade rungs 1 to 6 the console must never take (left out: none, but for "both" rung 6, which drops the
        bottom screen). The console may still
        lower the rate, quality or size when it is short of time; each frame says which rung it came from."""
        if max_fps is None:
            max_fps = BOTH_MAX_FPS.get(scale, 0) if screens == "both" else 0
        if not isinstance(max_fps, int) or isinstance(max_fps, bool) or not 0 <= max_fps <= 255:
            return _arg_refusal("max_fps is 0 to 255")
        if pin_rungs is None and screens == "both":
            pin_rungs = [RUNG_TOP_ONLY]
        pin = 0
        for rung in pin_rungs or []:
            if not isinstance(rung, int) or isinstance(rung, bool) or not 1 <= rung <= 6:
                return _arg_refusal("pin_rungs are whole numbers 1 to 6")
            pin |= 1 << rung
        if source == "rosalina":
            decision = await routes.resolve("auto", bit=CAP_STREAM, link_only=True, tool="n3ds_stream_start")
            if decision.refusal is not None:
                return decision.refusal
        settled = await anyio.to_thread.run_sync(
            lambda: hub.start(source, screens=SCREENS[screens], quality=QUALITY[quality], scale=scale, max_fps=max_fps, pin=pin)
        )
        _note_loss(settled)
        if settled.kind is not link.ResultKind.OK:
            return _result(settled, "stream start")
        return ok(f"the {source} stream is running" + ("; left eye only" if source == "rosalina" else ""), source=source, screens=screens, quality=quality, scale=scale, route="link")

    async def n3ds_stream_stop(session: GateSession) -> ToolResult:
        """Stop the live screen (link only). OK also when no stream runs or its connection already ended."""
        settled = await anyio.to_thread.run_sync(hub.stop)
        return _result(settled, "stream stop") if settled.kind is not link.ResultKind.OK else ok("the stream is stopped")

    async def _shot(which: tuple[str, ...]) -> ToolResult | tuple[link.Settled, dict[str, Pixels]]:
        """One SHOT, or the ``ToolResult`` that says why it cannot be taken (the route's own refusal, reason kept)."""
        decision = await routes.resolve("auto", bit=CAP_RAW_SHOT, link_only=True, tool="n3ds_screen")
        if decision.refusal is not None:
            return decision.refusal
        target = (link_target or link.default_link_target)()
        if target is None:
            return refused(Reason.LINK_NOT_PAIRED, "screen (no stream, SHOT): no link key is stored; pair first")
        wanted = sum(SCREENS[name] for name in which)

        def run() -> link.Settled:
            with factory(target) as lk:
                return lk.read_only(frames.ROLE_CONTROL, lambda client: client.shot_exact(wanted))

        settled = await anyio.to_thread.run_sync(run)
        return settled, ({k: v for k, v in settled.value.pixels.items() if k in which} if settled.kind is link.ResultKind.OK else {})

    async def n3ds_screen(
        session: GateSession, which: Literal["top", "bottom", "both"] = "top", scale: Literal[1, 2, 4] = 1
    ) -> ToolResult:
        """The newest picture of the live screen, with its age (link only, no console round trip while a stream runs). With no
        stream started, one SHOT is taken instead (age 0). A frame older than 2 s with no "same" record since is FAILED
        stale_frame, and a stream that ended is FAILED stream_lost or stream_stopped: a dead stream is never shown as a
        picture; stop it and start it again. scale 1, 2 or 4 shrinks the inline copy."""
        if scale not in (1, 2, 4):
            return _arg_refusal("scale is 1, 2 or 4")
        names = ("top", "bottom") if which == "both" else (which,)
        current = hub.session
        if current is None or current.state == "idle":
            shot = await _shot(names)
            if isinstance(shot, ToolResult):
                return shot
            settled, pixels = shot
            if settled.kind is not link.ResultKind.OK:
                _note_loss(settled)
                return _result(settled, "screen (no stream, SHOT)")
            source, age, extra, word = "shot", 0.0, {}, None
        else:
            word = await anyio.to_thread.run_sync(_proven, session, current, names)
            settled = await anyio.to_thread.run_sync(lambda: current.screen(names))
            if settled.kind is not link.ResultKind.OK:
                _note_loss(settled)
                return _result(settled, "screen")
            got = settled.value
            pixels, source, age = got.pixels, "stream", got.age_s
            extra = {"seq": got.record.seq, "rung": got.record.rung, "half_size": got.half}
        try:
            copies = {name: _png(pic, scale) for name, pic in pixels.items()}
        except ImageError as exc:
            return _arg_refusal(f"scale {scale}: {exc}")
        text = f"{'+'.join(copies)} from the {source}, {age:.2f} s old"
        if word is not None:
            text, extra = f"{text}; {word}", {**extra, "since_press": word}
        data = {"source": source, "age_s": round(age, 2), "inline": list(copies), "inline_scale": scale, "route": "link", **extra}
        return ImageResult(ResultClass.OK, None, text, data, None, tuple((name, png) for name, (png, _size) in copies.items()))

    def _watch_budget(args: Any) -> ToolBudget:
        try:
            seconds = min(max(float(args.get("seconds", 5.0)), 0.0), WATCH_MAX_S)
            frames_n = min(max(int(args.get("max_frames", 6)), 1), WATCH_MAX_FRAMES)
        except (TypeError, ValueError):
            seconds, frames_n = 5.0, 6
        return ToolBudget.of(seconds + DECODE_S * frames_n + 10.0)

    def _record_budget(args: Any) -> ToolBudget:
        try:
            seconds = min(max(float(args.get("seconds", 10.0)), 0.0), RECORD_MAX_S)
        except (TypeError, ValueError):
            seconds = 10.0
        return ToolBudget.of(seconds + 10.0)

    def _ended(current: Any) -> ToolResult | None:
        """The reply for a stream that is not running, or None when it is."""
        if current is None or current.state == "idle":
            return refused(Reason.NO_STREAM, "no stream is running; start one with n3ds_stream_start")
        if current.state == "running":
            return None
        settled = current.screen(None, 0.0)  # says stream_lost or stream_stopped, with the cause
        _note_loss(settled)
        return _result(settled, "stream")

    def _start_check(current: Any) -> link.Settled | None:
        """Why the window cannot start on a fresh picture, or None: the newest frame older than the stale limit is FAILED
        ``stale_frame`` (PLAN 5.6), a stream that ended meanwhile keeps its own code. No frame yet is fine: the window waits for
        the first one."""
        settled = current.screen(None, 0.0, False)
        if settled.kind is link.ResultKind.OK or settled.code == "no_frame":
            return None
        _note_loss(settled)
        return settled

    def _base(current: Any) -> list[Any]:
        """The newest real frame already in the ring, so a window starts with the picture that is on screen."""
        ring = current.records()
        return [next(r for r in reversed(ring) if r.kind == "real")] if any(r.kind == "real" for r in ring) else []

    async def n3ds_watch(
        session: GateSession, seconds: float = 5.0, max_frames: int = 6, screen: Literal["top", "bottom"] = "top"
    ) -> ToolResult:
        """Watch the live screen for `seconds` (at most 60) and return ONE contact sheet of the frames where the picture
        changed, at most `max_frames` (1 to 12), spread over the window, the picture on screen at the start first. Runs of
        "same" records are collapsed into one frame and counted in the reply. Link only; needs a running stream
        (n3ds_stream_start). The frames are laid out left to right, three to a row, in the order the reply lists them. If the
        stream ends before the time is up the reply is FAILED and no sheet is made: a short watch is not passed off as a full one."""
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds <= WATCH_MAX_S:
            return _arg_refusal(f"seconds is above 0 and at most {WATCH_MAX_S:g}")
        if isinstance(max_frames, bool) or not isinstance(max_frames, int) or not 1 <= max_frames <= WATCH_MAX_FRAMES:
            return _arg_refusal(f"max_frames is 1 to {WATCH_MAX_FRAMES}")
        current = hub.session
        if (gone := _ended(current)) is not None:
            return gone
        assert current is not None
        if not current.asks(screen):
            return refused(Reason.SCREEN_ABSENT, f"watch: the running stream was not asked for the {screen} screen; nothing was waited for")

        def run() -> tuple[str, streamview.SegmentCollector, ToolResult | None, Pixels | None, list[streamview.Segment]]:
            got = streamview.SegmentCollector()
            if (old := _start_check(current)) is not None:
                return "start_stale", got, _result(old, "stream"), None, []
            for base in _base(current):
                got.add(base)
            state = streamview.follow(current, float(seconds), got.add)
            if state != "done":
                return state, got, None, None, []
            held = [s for s in got.segments if screen in s.record.screens]
            if not held:
                return state, got, failed(Reason.LINK_ERROR, f"watch: the stream held no {screen} frame in the window", code="no_frame"), None, []
            chosen = streamview.pick(held, max_frames)
            try:
                cells = [(screen, seg.record.pixels((screen,))[screen]) for seg in chosen]
            except (jpegdec.JpegError, ValueError) as exc:
                return state, got, failed(Reason.LINK_ERROR, f"watch: a frame does not decode: {exc}", code="bad_jpeg"), None, []
            return state, got, None, streamview.contact_sheet(cells), chosen

        state, got, problem, sheet, chosen = await anyio.to_thread.run_sync(run)
        if state == "start_stale":
            assert problem is not None
            return problem
        if state == "stale":
            return failed(Reason.LINK_ERROR, f"watch: no record came for over {current.stale_s:g} s; the window is not passed off as a "
                          f"full one, no sheet. {got.real} frames had come", code="stale_frame")  # fmt: skip
        if state != "done":
            settled = current.screen(None, 0.0)
            _note_loss(settled)
            return failed(Reason.LINK_ERROR, f"watch: the stream ended ({state}) before {seconds:g} s were up; no sheet. "
                          f"{got.real} frames had come. {settled.message}", code=f"stream_{state}")  # fmt: skip
        if problem is not None:
            return problem
        assert sheet is not None
        t0 = got.first_arrived or 0.0
        listing = [{"frame": i + 1, "seq": seg.record.seq, "t_s": round(seg.record.arrived - t0, 2), "rung": seg.record.rung,
                    "same_after": seg.same_count, "held_s": round(seg.held_s, 2)} for i, seg in enumerate(chosen)]  # fmt: skip
        png = encode_png(sheet)
        data: dict[str, Any] = {"seconds": seconds, "screen": screen, "frames": listing, "real_frames": got.real,
                                "same_records": got.same, "shown": len(chosen), "route": "link",
                                "inline": ["sheet"], "inline_scale": 1}  # fmt: skip
        text = f"contact sheet of {len(chosen)} frames from {data['real_frames']} changes in {seconds:g} s"
        try:
            root = record_root()
            root.mkdir(parents=True, exist_ok=True)
            path = root / f"sheet-{_stamp()}.png"
            path.write_bytes(png)
            data["path"] = str(path)
        except OSError as exc:
            text += f"; the sheet could not be saved ({exc})"
        return ImageResult(ResultClass.OK, None, text, data, None, (("sheet", png),))

    async def n3ds_record(session: GateSession, seconds: float = 10.0) -> ToolResult:
        """Record the live screen for `seconds` (at most 300) into a new folder under the run folder and reply with its path
        (link only; needs a running stream). The folder holds one JPEG per changed frame (the bytes as the console sent them),
        records.jsonl with a line for every record, "same" records included, and manifest.json written last: its status is
        "complete". If the stream ends first the reply is FAILED, the folder keeps what was written, and the manifest says why
        it is short. No video file is made; the frames are numbered JPEGs."""
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds <= RECORD_MAX_S:
            return _arg_refusal(f"seconds is above 0 and at most {RECORD_MAX_S:g}")
        current = hub.session
        if (gone := _ended(current)) is not None:
            return gone
        assert current is not None
        try:
            root = record_root()
            root.mkdir(parents=True, exist_ok=True)
            writer = streamview.RecordWriter(root / f"record-{_stamp()}")
        except OSError as exc:
            return failed(Reason.INTERNAL, f"record: the folder could not be made: {exc}")

        def run() -> tuple[str, str]:
            try:
                if (old := _start_check(current)) is not None:
                    return _STATE_OF_CODE.get(old.code, old.code), old.message or old.code
                for record in _base(current):
                    writer.add(record)
                state = streamview.follow(current, float(seconds), writer.add, writer.note_gap)
                return state, current.screen(None, 0.0, False).message if state in ("stopped", "lost") else ""
            except OSError as exc:
                return "write_failed", str(exc)

        state, cause = await anyio.to_thread.run_sync(run)
        counts = {"folder": str(writer.folder), "real_frames": writer.real, "same_records": writer.same, "jpeg_files": writer.files,
                  "missed_records": writer.missed, "seq_gaps": [list(g) for g in writer.gaps], "seconds": seconds, "route": "link"}  # fmt: skip
        if state == "done" and writer.real + writer.same == 0:
            state, cause = "no_frames", "no record arrived in the window"
        try:
            writer.finish("complete" if state == "done" else state, cause)
        except OSError as exc:
            return failed(Reason.INTERNAL, f"record: the manifest could not be written: {exc}", **counts)
        if state == "done":
            return ok(f"recorded {writer.real} frames and {writer.same} same records to {writer.folder}"
                      + (f"; {writer.missed} records were missed (seq gaps, see the manifest)" if writer.missed else ""), **counts)
        if state == "lost":
            _note_loss(link.Settled(link.ResultKind.FAILED, "stream_lost", "stream", ""))
        reason = Reason.INTERNAL if state == "write_failed" else Reason.LINK_ERROR
        code = {"stale": "stale_frame", "lost": "stream_lost", "stopped": "stream_stopped", "idle": "stream_idle"}.get(state, state)
        return failed(reason, f"record: ended early ({state}{': ' + cause if cause else ''}); what was written is in "
                      f"{writer.folder}", code=code, **counts)  # fmt: skip

    return [
        ToolSpec("n3ds_stream_start", n3ds_stream_start, Kind.CONSOLE, n3ds_stream_start.__doc__ or "", ToolBudget.of(60.0)),
        ToolSpec("n3ds_stream_stop", n3ds_stream_stop, Kind.SAFETY, n3ds_stream_stop.__doc__ or "", ToolBudget.of(15.0)),
        ToolSpec("n3ds_screen", n3ds_screen, Kind.CONSOLE, n3ds_screen.__doc__ or "", ToolBudget.of(30.0)),
        ToolSpec("n3ds_watch", n3ds_watch, Kind.CONSOLE, n3ds_watch.__doc__ or "", _watch_budget),
        ToolSpec("n3ds_record", n3ds_record, Kind.CONSOLE, n3ds_record.__doc__ or "", _record_budget),
        *build_video_tools(record_root=record_root),  # K24
    ]  # fmt: skip


__all__ = ["build_stream_specs"]
