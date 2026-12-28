"""The probe tools (PLAN 5): ``n3ds_probe_status``, ``_counters``, ``_log``, ``_frame``, ``_hush`` and ``_mem`` (and the ABI 1.2 and 1.3
input tools, ``_record_get`` among them).

All are console tools behind the gate (``needs_gdb``: osdata). Each tool's pre-body checks are its ``ToolSpec.precheck`` (also
returned by name from :func:`build_probe_tools`; the gate runs it before check 7, so a refusal sends zero console packets) and run again at the top of the body (idempotent).
``Refused`` and ``Unknown`` pass up to the gate; a :class:`ProbeFailed` is a FAILED result; nothing here turns an UNKNOWN
into anything else. ``n3ds_peek`` lives in ``gdb/tools.py``.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable, Mapping
from typing import Any

from threeds_mcp.appprobe.frame import FORMAT_NAMES
from threeds_mcp.appprobe.ring import dump_bytes
from threeds_mcp.appprobe.request import CMD_DUMP_FRAMES, CMD_DUMP_TOUCHES, RING_MAX_LAST, CMD_OVERRIDE, CMD_OVERRIDE_CLEAR, CMD_RECORD, CMD_SCRIPT, CMD_SENSE, CMD_FEED, MIC_FILE_MAX_BYTES, CAM_FILE_BYTES, OVERRIDE_KEYS, SENSE_KEYS, RECORD_MAX_FRAMES, SCRIPT_MAX_BYTES
from threeds_mcp.appprobe.service import DEFAULT_LOG_BYTES, ProbeService
from threeds_mcp.appprobe.transport_files import PRE_MARKER_SLACK_S, Effect, ProbeFailed, Timing
from threeds_mcp.appprobe.transport_memory import MemoryTransport
from threeds_mcp.files.service import PROBE_DELETE_CAP_S
from threeds_mcp.screens.camfeed import CAM_CONVERT_TIMEOUT_S
from threeds_mcp.screens.mic import MIC_CONVERT_TIMEOUT_S
from threeds_mcp.screens.tools import ImageResult
from threeds_mcp.server.deadlines import (
    ToolBudget,
    probe_command_budget,
    probe_frame_budget,
    probe_hush_budget,
    probe_memory_budget,
    probe_state_budget,
)
from threeds_mcp.server.facade import CalibrationFacade, Console
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ResultClass, ToolResult, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec

WRITE_RACE = frozenset({Reason.PROBE_WRITE_RACE})  # K5: a request name taken by another writer
MEM_FLAGS = ("probe_memory", "gdb_attach")
INLINE_PNG_MAX = 1_000_000


def effect_of(session: GateSession) -> Effect:
    """The gate's pending-effect marking and remaining time as the transport sees them. The three attributes are read
    NOW, so a gate without any of them fails here, before anything is sent. ``time_left_s`` is MANDATORY (review M1): a
    stopwatch started in the body would be too high by what the recheck and ``check_gdb`` took, and the pre-marker budget
    check would let a marker go that the gate's deadline then interrupts. The wiring implements it from the ``fail_after``
    scope: ``scope.deadline - anyio.current_time()``."""
    return Effect(
        session.mark_effect_pending, session.clear_effect_pending, session.time_left_s  # type: ignore[attr-defined]
    )


MEM_READ_CHUNK = 4096  # the unit the log ring is read in (one GDB read per chunk)


def memory_reads(what: str, log_bytes: int = DEFAULT_LOG_BYTES) -> int:
    """The GDB reads a memory-source call may make, retry included (review M2): the header once, then the snapshot twice
    (``1 + 2``), or twice over [ring head, ⌈ring / 4096⌉ data chunks, ring head] for the log (``1 + 2 (2 + ⌈ring/4096⌉)``).
    One more read is the ``osdata`` of the hello rule (``_require_hello``)."""
    if what in ("status", "counters"):
        return 1 + 2
    return 1 + 2 * (2 + math.ceil(log_bytes / MEM_READ_CHUNK))


def memory_deadline_s(cal: CalibrationFacade, what: str, log_bytes: int = DEFAULT_LOG_BYTES) -> float:
    """10 s + reads x (halt_budget_s + rsp_timeout_s) + 30 s (one boot get). The reads are :func:`memory_reads` plus the
    ``osdata`` round trip of ``_require_hello``."""
    per_read = cal.param("halt_budget_s") + cal.param("rsp_timeout_s")
    return 10.0 + (memory_reads(what, log_bytes) + 1) * per_read + 30.0


def _failed(exc: ProbeFailed) -> ToolResult:
    return failed(exc.reason, exc.text, **exc.data)


def build_probe_tools(
    console: Console, service: ProbeService, memory: MemoryTransport | None = None
) -> tuple[list[ToolSpec], dict[str, Callable[[Mapping[str, Any]], None]]]:
    """(the tool specs, the prechecks by tool name). ``memory`` None leaves out ``n3ds_probe_mem``."""
    cal = console.calibration

    # ---- budgets: the one formula lives in ``server.deadlines`` (functions of the arguments; an unknown app gets a nominal
    # one, the body then REFUSES) ----
    def status_budget(args: Mapping[str, Any]) -> ToolBudget:
        return probe_state_budget(cal, service, args.get("app"))

    def counters_budget(args: Mapping[str, Any]) -> ToolBudget:
        return probe_state_budget(cal, service, args.get("app"), reset=bool(args.get("reset_max")))

    def frame_budget(args: Mapping[str, Any]) -> ToolBudget:
        return probe_frame_budget(cal, service, args.get("app", ""))

    def hush_budget(args: Mapping[str, Any]) -> ToolBudget:
        return probe_hush_budget(cal)

    def mem_budget(args: Mapping[str, Any]) -> ToolBudget:
        return probe_memory_budget(cal, service, str(args.get("what", "status")), args.get("app"))

    def override_budget(args: Mapping[str, Any]) -> ToolBudget:
        values = args.get("values")
        keys = set(values) if isinstance(values, dict) else set()
        cmds = [cmd for cmd, names in ((CMD_OVERRIDE, OVERRIDE_KEYS), (CMD_SENSE, SENSE_KEYS)) if keys & set(names)]
        budgets = [probe_command_budget(cal, cmd) for cmd in cmds or [CMD_OVERRIDE]]  # both halves: two requests
        feeds = [(size, convert) for key, size, convert in (("mic_file", MIC_FILE_MAX_BYTES, MIC_CONVERT_TIMEOUT_S),
                                                            ("camera_file", CAM_FILE_BYTES, CAM_CONVERT_TIMEOUT_S)) if key in keys]  # fmt: skip
        if not feeds:
            return budgets[0] if len(budgets) == 1 else ToolBudget.of(sum(b.deadline_s for b in budgets))
        others = sum(b.deadline_s for b in budgets) if cmds else 0.0
        return ToolBudget.of(others + sum(probe_command_budget(cal, CMD_FEED, upload_bytes=size).deadline_s + convert for size, convert in feeds))

    def clear_budget(args: Mapping[str, Any]) -> ToolBudget:
        return probe_command_budget(cal, CMD_OVERRIDE_CLEAR)

    def script_budget(args: Mapping[str, Any]) -> ToolBudget:
        try:
            size = os.stat(str(args.get("file", ""))).st_size  # noqa: PTH116 - a missing file gets the largest script's price; the body REFUSES
        except OSError:
            size = SCRIPT_MAX_BYTES
        return probe_command_budget(cal, CMD_SCRIPT, upload_bytes=min(size, SCRIPT_MAX_BYTES))

    def record_budget(args: Mapping[str, Any]) -> ToolBudget:
        return probe_command_budget(cal, CMD_RECORD)

    def record_get_budget(args: Mapping[str, Any]) -> ToolBudget:
        timing = Timing.of(cal)  # the size stat, one whole read, the delete's cap and its slack
        return ToolBudget.of(10.0 + timing.put_s + timing.transfer_s(SCRIPT_MAX_BYTES) + PROBE_DELETE_CAP_S + PRE_MARKER_SLACK_S)

    def ring_budget(args: Mapping[str, Any]) -> ToolBudget:
        kind = "touches" if args.get("kind") == "touches" else "frames"
        last = args.get("last", 600)
        last = last if isinstance(last, int) and not isinstance(last, bool) and 1 <= last <= RING_MAX_LAST else RING_MAX_LAST
        return probe_command_budget(cal, CMD_DUMP_TOUCHES if kind == "touches" else CMD_DUMP_FRAMES, answer_bytes=dump_bytes(last, kind))

    # ---- prechecks: zero packets -----------------------------------------------------------------------------
    def pre_status(args: Mapping[str, Any]) -> None:
        service.precheck("status", str(args.get("app", "")))

    def pre_counters(args: Mapping[str, Any]) -> None:
        service.precheck("counters", str(args.get("app", "")))

    def pre_log(args: Mapping[str, Any]) -> None:
        service.precheck("log", str(args.get("app", "")), max_lines=int(args.get("max_lines", 200)))

    def pre_frame(args: Mapping[str, Any]) -> None:
        service.precheck("frame", str(args.get("app", "")), screen=str(args.get("screen", "")), eye=str(args.get("eye", "left")))

    def pre_hush(args: Mapping[str, Any]) -> None:
        service.precheck("hush", str(args.get("app", "")), seconds=int(args.get("seconds", 0)))

    def pre_override(args: Mapping[str, Any]) -> None:
        service.check_hush(service.manifest_of(str(args.get("app", ""))))
        _fields, _sense, mic_path, camera_path = service.override_values(args.get("values"))  # type: ignore[arg-type]  # REFUSED bad_argument for a value out of range
        if mic_path is not None:
            service.mic.check(mic_path)  # no ffmpeg, or a path the file rule refuses: REFUSED before anything
        if camera_path is not None:
            service.cam.check(camera_path)

    def pre_clear(args: Mapping[str, Any]) -> None:
        service.check_hush(service.manifest_of(str(args.get("app", ""))))

    def pre_script(args: Mapping[str, Any]) -> None:
        service.check_hush(service.manifest_of(str(args.get("app", ""))))
        service.script_bytes(str(args.get("file", "")))

    def pre_record(args: Mapping[str, Any]) -> None:
        service.check_hush(service.manifest_of(str(args.get("app", ""))))
        frames = args.get("frames")
        if isinstance(frames, bool) or not isinstance(frames, int) or not 1 <= frames <= RECORD_MAX_FRAMES:
            raise Refused(Reason.BAD_ARGUMENT, f"frames must be 1 to {RECORD_MAX_FRAMES}")

    def pre_record_get(args: Mapping[str, Any]) -> None:
        service.record_target(str(args.get("app", "")), args.get("file", ""))  # type: ignore[arg-type]

    def pre_ring(args: Mapping[str, Any]) -> None:
        service.check_hush(service.manifest_of(str(args.get("app", ""))))
        if args.get("kind", "frames") not in ("frames", "touches"):
            raise Refused(Reason.BAD_ARGUMENT, "kind is frames or touches")
        last = args.get("last", 600)
        if isinstance(last, bool) or not isinstance(last, int) or not 1 <= last <= RING_MAX_LAST:
            raise Refused(Reason.BAD_ARGUMENT, f"last must be 1 to {RING_MAX_LAST}")

    def pre_mem(args: Mapping[str, Any]) -> None:
        service.check_hush(service.manifest_of(str(args.get("app", ""))))
        if str(args.get("what", "status")) not in ("status", "counters", "log"):
            raise Refused(Reason.BAD_ARGUMENT, "what is status, counters or log")

    # ---- the tools --------------------------------------------------------------------------------------------
    async def n3ds_probe_status(session: GateSession, app: str) -> ToolResult:
        """State of an app's debug probe over the SD files: ABI, build id, state bits, poll statistics, uptime, the last
        request, rejects, and, after a hush, the proof (frozen polls and FS calls, the window covered). Sends a `hello`
        when there is no clock fit. App needs a manifest with a probe and a debug build running."""
        pre_status({"app": app})
        try:
            data = await service.status(app, effect_of(session))
        except ProbeFailed as exc:
            return _failed(exc)
        return ok(f"probe of {app}: {', '.join(data['state']) or 'no state bits'}", **data)

    async def n3ds_probe_counters(session: GateSession, app: str, reset_max: bool = False) -> ToolResult:
        """Frame counter, histogram, last and max frame time (with the reset epoch), the app's counters and spans. An ABI 1.1 app
        also reports idle_ticks and idle_permille (per core, with idle_since_ticks; the share up to the snapshot: after a stop or across a
        suspend it reads low), mem_free, linear_free, vram_free,
        heap_high_water, ndsp_* (queued, late, dry, peak), gpu_us_*, gpu_hang_*, clock_mode, l2_on, core2_claimed,
        step_seq/step_name and selftest; a field the app does not report is null. With reset_max the longest frame time is
        reset afterwards, and so is an ABI 1.1 app's ndsp_peak_max (gpu_us_max and heap_high_water are not); it is a separate
        `reset` request and its answer carries the new epoch."""
        pre_counters({"app": app})
        try:
            data = await service.counters(app, effect_of(session), reset_max=reset_max)
        except ProbeFailed as exc:
            return _failed(exc)
        return ok(f"{data['frames']} frames, max {data['frame_us_max']} us (epoch {data['max_epoch']})", **data)

    async def n3ds_probe_log(session: GateSession, app: str, max_lines: int = 200) -> ToolResult:
        """The app's probe log lines since the last call (a cursor per app, pid and boot), with `lost_to_wrap` (lines the
        ring overwrote) and `dropped` (lines the app dropped because its lock was busy)."""
        pre_log({"app": app, "max_lines": max_lines})
        try:
            data = await service.log(app, effect_of(session), max_lines=max_lines)
        except ProbeFailed as exc:
            return _failed(exc)
        return ok(f"{len(data['lines'])} new lines", **data)

    async def n3ds_probe_frame(session: GateSession, app: str, screen: str, eye: str = "left") -> ToolResult:
        """One frame of the app's own screen buffer (top or bottom, left or right eye) as a PNG, exactly as the app drew
        it; also saved with the raw answer in the run folder. The right eye answers NO_EYE unless the app is in 3D."""
        pre_frame({"app": app, "screen": screen, "eye": eye})
        try:
            outcome = await service.frame(app, effect_of(session), screen=screen, eye=eye)
        except ProbeFailed as exc:
            return _failed(exc)
        head = outcome.frame.header
        shape = f"{head.width}x{head.height} {FORMAT_NAMES[head.format]}"
        data = {"width": head.width, "height": head.height, "format": FORMAT_NAMES[head.format], "layout": head.layout,
                "app_frame": head.app_frame, "screen": screen, "eye": eye, **outcome.saved}  # fmt: skip
        inline = len(outcome.png) < INLINE_PNG_MAX  # PLAN 5: the PNG is inline below 1 MB, else only on disk
        data["inline"] = inline
        return ImageResult(ResultClass.OK, None, f"{screen} {eye} frame {shape}, app frame {head.app_frame}", data, None, images=((f"{screen}_{eye}", outcome.png),) if inline else ())

    async def n3ds_probe_hush(session: GateSession, app: str, seconds: int) -> ToolResult:
        """Silence the probe's SD traffic for 1 to probe_hush_max_s seconds (there is no way to end it early). Confirmed by
        the app's answer; proven afterwards by the first n3ds_probe_status. The server refuses every probe call for the app
        until the window (written before the request was sent) is over."""
        pre_hush({"app": app, "seconds": seconds})
        try:
            data = await service.hush(app, seconds, effect_of(session))
        except ProbeFailed as exc:
            return _failed(exc)
        return ok(f"{app} hushed for {seconds} s", **data)

    # ---- ABI 1.2: the overrides, the input script, the recording. Every one sets the run tag INPUTS_OVERRIDDEN (in the service). ----
    async def n3ds_probe_override(session: GateSession, app: str, values: dict[str, Any]) -> ToolResult:
        """Make the app see other values than the console has (ABI 1.2 app, MCPPROBE build): values is an object with any of
        accel [x, y, z] and gyro [x, y, z] (each -32768 to 32767), slider 0 to 100 (the 3D slider, percent; read through
        mcpprobe_get_3d_slider), volume 0 to 63, language 0 to 11, region 0 to 6, time_offset_ms (the clock the app reads through osGetTime
        and time moves by that many ms, within 10 years). Keys not named keep their value.
        Also lid "open", "closed" (the app only reads a closed shell) or "sleep" (closed, and the app goes through its sleep and wake-up code), lid_seconds 1 to 120
        (default 10; the lid then reopens by itself) and headset "in" or "out" (read through mcpprobe_get_headset()): these need an ABI 1.5 app built with
        MCPPROBE_SENSES. The app was told; the console did not sleep. Two limits: the app's worker threads keep running here but stop in a real sleep, and an app
        that calls aptHandleSleep itself, without aptMainLoop, never sees the sleep. The run is tagged "inputs overridden".
        mic_file, an absolute path to a sound in the run folder or a put_sources folder: an ABI 1.6 app built with MCPPROBE_MIC_FEED_BYTES records
        that sound, looped by the app's own sampling settings, instead of the room. It is converted with ffmpeg (without ffmpeg the call is
        refused) to 16-bit mono at 16364 Hz, at most 4 s. The app's microphone buffer event is not signalled by the feed.
        On the stock file route one upload holds less: a longer sound is cut there, and the answer says how many seconds were kept.
        camera_file, an absolute path to a picture under the same path rule: an ABI 1.7 app built with MCPPROBE_CAM_FEED_BYTES receives that
        picture from one outer camera set to 400x240 RGB565, from its next frame on, at 15 frames a second. It is converted with ffmpeg to one
        frame with the whole picture kept and black bars around it. Any other size, format or camera selection goes to the real camera
        (the app's log says so once). The picture needs about 188 KiB in one upload, which only the link route takes under the default
        limit: on the stock route the call is refused before anything is sent.
        The slider takes effect only in an app that reads it through mcpprobe_get_3d_slider(); accel, gyro, volume, language, region
        and the clock only where the app was linked with the wrap flags (INTEGRATION.md). An app below ABI 1.2 is refused (probe_abi);
        a value out of range is refused (bad_argument). n3ds_probe_override_clear undoes it; n3ds_run_end says when one is still on; it does not clear it.
        The app publishes what is in force (n3ds_probe_status and _counters show overrides_active)."""
        pre_override({"app": app, "values": values})
        try:
            data = await service.override(app, effect_of(session), values)
        except ProbeFailed as exc:
            return _failed(exc)
        return ok(f"{app} overridden: {', '.join(data['overrides'])}", **data)

    async def n3ds_probe_override_clear(session: GateSession, app: str) -> ToolResult:
        """Drop every override of n3ds_probe_override and stop a running script: the app reads the console's own values again.
        A running recording is not stopped. The run stays tagged "inputs overridden"."""
        pre_clear({"app": app})
        try:
            data = await service.override_clear(app, effect_of(session))
        except ProbeFailed as exc:
            return _failed(exc)
        return ok(f"{app} overrides cleared", **data)

    async def n3ds_probe_script(session: GateSession, app: str, file: str) -> ToolResult:
        """Replay an input script (a local file: header MCPS, version 1 (16 bytes) or, for an app at ABI 1.3, version 2 (32 bytes: a start tick and a flag that freezes the frame ring at the last frame), frame count, CRC-32, then 16 bytes a frame: held keys u32,
        touch x u16, touch y u16, circle x i16, circle y i16, reserved u32; 1 to 36000 frames) in the app: from its next
        hidScanInput, frame n of the script is what the app's n-th scan reads (keys, touch, circle pad). Any script command stops
        the script that was playing first: a file the app then refuses (size, magic, CRC) leaves none armed. End a script on a
        neutral frame (no keys held): keys held on its last frame are not released as hidKeysUp. A wrong file is
        refused before it is sent; an app below ABI 1.2 is refused (probe_abi). The run is tagged "inputs overridden"."""
        pre_script({"app": app, "file": file})
        try:
            data = await service.script(app, effect_of(session), file)
        except ProbeFailed as exc:
            return _failed(exc)
        return ok(f"{app} replays a {data['frames']}-frame script", **data)

    async def n3ds_probe_record(session: GateSession, app: str, frames: int) -> ToolResult:
        """Record the app's input (keys, touch, circle pad as the app read them, after any override) for frames frames (1 up to
        the app's recording buffer, 3600 by default; a larger request is answered range) from its next scan; the app writes the recording, in the script format with
        magic MCPT, to the file rec-<session>-<seq>.bin in its probe folder once it is done; the file this returns names it. The app
        writes it; n3ds_probe_record_get copies it to the run folder and then deletes it from the card. A second record while one is
        pending answers busy.
        The run is tagged "inputs overridden"."""
        pre_record({"app": app, "frames": frames})
        try:
            data = await service.record(app, effect_of(session), frames)
        except ProbeFailed as exc:
            return _failed(exc)
        return ok(f"{app} records {data['frames']} frames", **data)

    async def n3ds_probe_record_get(session: GateSession, app: str, file: str) -> ToolResult:
        """Copy a recording the app wrote (the file n3ds_probe_record returned: rec-<session>-<seq>.bin in the app's probe folder; a recording asked for in an older server session
        works too while the ask log still has it open) to probe/ in the run folder, check it (magic MCPT, size, CRC-32), and only then delete it from the SD
        card. A recording that is missing (the app is not done), too big or bad is FAILED and stays on the card. The reply carries
        file (the copy), frames, bytes and deleted: false when the delete did not happen (it is a note in the transcript; the copy is
        safe and a second call tries the delete again). Only a rec- name of this session, or of an older one in the ask log (asked, not yet fetched), is read; any other name is refused
        before a packet (the fix: ask again with n3ds_probe_record)."""
        pre_record_get({"app": app, "file": file})
        try:
            data = await service.record_get(app, effect_of(session), file)
        except ProbeFailed as exc:
            return _failed(exc)
        return ok(f"{app}: {data['frames']}-frame recording saved" + ("" if data["deleted"] else " (still on the card)"), **data)

    async def n3ds_probe_ring(session: GateSession, app: str, kind: str = "frames", last: int = 600) -> ToolResult:
        """Read the app's frame hash ring (kind frames: per frame its CRC-32 of each buffer the app hashed, the ticks since the
        last frame end, the script frame served) or its touch log (kind touches: the raw touch point and the point the app
        mapped it to, per frame the touch was down, and the up edge with raw point 0xFFFF): the last last entries (1 to 4096,
        600 by default), oldest first. The reply says the entries read and dropped, the frames that took two or more periods, the
        hashing cost per frame (max and mean, in microseconds), the screen slots' state (frame times taken with the slots on are
        marked "slots on: not timing evidence"), and for touches the count and the largest distance between the app's mapped
        point and the raw point. The entries go to frames.jsonl or touches.jsonl in the run folder. It does not see scan-out
        tearing. A frames read ends a freeze a script left. An app below ABI 1.3 is refused (probe_abi); a read whose CRC-32
        does not match its entries is failed (ring_hash_mismatch)."""
        pre_ring({"app": app, "kind": kind, "last": last})
        try:
            data = await service.ring(app, effect_of(session), kind, last)
        except ProbeFailed as exc:
            return _failed(exc)
        return ok(f"{app}: {data['entries_read']} {kind} read, {data['entries_dropped']} dropped", **data)

    specs = [
        ToolSpec("n3ds_probe_status", n3ds_probe_status, Kind.CONSOLE, n3ds_probe_status.__doc__ or "", status_budget, needs_gdb=True, requires_flag="probe_files", precheck=pre_status, reasons=WRITE_RACE),
        ToolSpec("n3ds_probe_counters", n3ds_probe_counters, Kind.CONSOLE, n3ds_probe_counters.__doc__ or "", counters_budget, needs_gdb=True, requires_flag="probe_files", precheck=pre_counters, reasons=WRITE_RACE),
        ToolSpec("n3ds_probe_log", n3ds_probe_log, Kind.CONSOLE, n3ds_probe_log.__doc__ or "", status_budget, needs_gdb=True, requires_flag="probe_files", precheck=pre_log, reasons=WRITE_RACE),
        ToolSpec("n3ds_probe_frame", n3ds_probe_frame, Kind.CONSOLE, n3ds_probe_frame.__doc__ or "", frame_budget, needs_gdb=True, requires_flag=("probe_files", "probe_frame"), precheck=pre_frame, reasons=WRITE_RACE),
        ToolSpec("n3ds_probe_hush", n3ds_probe_hush, Kind.CONSOLE, n3ds_probe_hush.__doc__ or "", hush_budget, needs_gdb=True, requires_flag="probe_files", precheck=pre_hush, reasons=WRITE_RACE),
        ToolSpec("n3ds_probe_override", n3ds_probe_override, Kind.CONSOLE, n3ds_probe_override.__doc__ or "", override_budget, needs_gdb=False, precheck=pre_override, reasons=WRITE_RACE),
        ToolSpec("n3ds_probe_override_clear", n3ds_probe_override_clear, Kind.CONSOLE, n3ds_probe_override_clear.__doc__ or "", clear_budget, needs_gdb=False, precheck=pre_clear, reasons=WRITE_RACE),
        ToolSpec("n3ds_probe_script", n3ds_probe_script, Kind.CONSOLE, n3ds_probe_script.__doc__ or "", script_budget, needs_gdb=False, precheck=pre_script, reasons=WRITE_RACE),
        ToolSpec("n3ds_probe_record", n3ds_probe_record, Kind.CONSOLE, n3ds_probe_record.__doc__ or "", record_budget, needs_gdb=False, precheck=pre_record, reasons=WRITE_RACE),
        ToolSpec("n3ds_probe_record_get", n3ds_probe_record_get, Kind.CONSOLE, n3ds_probe_record_get.__doc__ or "", record_get_budget, needs_gdb=False, precheck=pre_record_get, reasons=WRITE_RACE),
        ToolSpec("n3ds_probe_ring", n3ds_probe_ring, Kind.CONSOLE, n3ds_probe_ring.__doc__ or "", ring_budget, needs_gdb=False, precheck=pre_ring, reasons=WRITE_RACE | {Reason.RING_HASH_MISMATCH}),
    ]  # fmt: skip
    prechecks: dict[str, Callable[[Mapping[str, Any]], None]] = {
        "n3ds_probe_status": pre_status, "n3ds_probe_counters": pre_counters, "n3ds_probe_log": pre_log,
        "n3ds_probe_frame": pre_frame, "n3ds_probe_hush": pre_hush, "n3ds_probe_override": pre_override,
        "n3ds_probe_override_clear": pre_clear, "n3ds_probe_script": pre_script, "n3ds_probe_record": pre_record,
        "n3ds_probe_record_get": pre_record_get, "n3ds_probe_ring": pre_ring,
    }  # fmt: skip

    if memory is not None:
        async def n3ds_probe_mem(session: GateSession, app: str, what: str = "status") -> ToolResult:
            """Read the probe's published snapshot (status or counters) or log ring from the app's memory through the fenced
            GDB read (halts the app briefly). Needs the probe_memory and gdb_attach flags; a torn snapshot is FAILED."""
            pre_mem({"app": app, "what": what})
            manifest = service.manifest_of(app)
            try:
                if what == "status":
                    data = await memory.status(manifest.name)
                elif what == "counters":
                    data = await memory.counters(manifest.name)
                else:
                    data = await memory.log(manifest.name)
            except ProbeFailed as exc:
                return _failed(exc)
            return ok(f"{what} of {app} from memory", **data)

        specs.append(ToolSpec("n3ds_probe_mem", n3ds_probe_mem, Kind.CONSOLE, n3ds_probe_mem.__doc__ or "", mem_budget, needs_gdb=True, requires_flag=MEM_FLAGS, precheck=pre_mem))
        prechecks["n3ds_probe_mem"] = pre_mem
    return specs, prechecks

