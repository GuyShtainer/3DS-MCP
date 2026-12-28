"""The probe service (PLAN 3, 5): what the files tools do, one call at a time, on top of :class:`FilesTransport`.

The call sequence of a files tool (PLAN 5): precheck (zero packets) -> osdata (is ``process8`` running, which pid; a new
pid drops the fit, the nonce and the log cursor) -> stat of the probe folder -> a ``hello`` when there is no fit, the fit
is looser than ``W / 2`` or the app is on another session -> (a ``hush`` only) the precautionary ``hush.json`` entry,
fail closed -> the exchange. Results are plain dicts; ``Refused`` / ``Unknown`` pass up to the gate, :class:`ProbeFailed`
is a FAILED. Nothing here writes app memory, imports the guard, or sends input.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import json
import logging
import re
import struct
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from threeds_mcp.appprobe.abi import (
    REASON_TORN,
    STATE_BITS,
    Counters,
    Header,
    Pub,
    ProbeDecodeError,
    StatePayload,
    parse_hello_payload,
    parse_state_payload,
    state_window,
)
from threeds_mcp.appprobe.clock import ClockFit
from threeds_mcp.appprobe.frame import Frame, decode_frame, parse_too_big_payload
from threeds_mcp.appprobe.hush import HushStateError, HushWindows
from threeds_mcp.appprobe.request import (
    CMD_DUMP_FRAMES,
    CMD_DUMP_TOUCHES,
    CMD_FRAME,
    CMD_HASH_SCREENS,
    CMD_HELLO,
    CMD_HUSH,
    CMD_IDLE,
    CMD_OVERRIDE,
    CMD_OVERRIDE_CLEAR,
    CMD_RECORD,
    CMD_RESET,
    CMD_SCRIPT,
    CMD_SENSE,
    CMD_FEED,
    FEED_KIND_SHIFT,
    FEED_M_MIC,
    FEED_MIC,
    FEED_CAM,
    FEED_M_CAM,
    CAM_H,
    CAM_W,
    CAM_MIN_MINOR,
    build_mic_file,
    FEED_HEADER_BYTES,
    MIC_RATE,
    CMD_SOUND,
    CMD_STATE,
    MIN_MINOR,
    RECORD_MAX_FRAMES,
    RING_MAX_LAST,
    SCRIPT_MAX_BYTES,
    RESULT_BAD_SCREEN,
    RESULT_NO_EYE,
    RESULT_NO_FRAME,
    RESULT_TOO_BIG,
    check_record,
    check_script,
    encode_override_values,
    OVERRIDE_KEYS,
    SENSE_KEYS,
    pack_sound_arg,
    parse_hush_payload,
    parse_idle_payload,
    parse_override_payload,
    parse_reset_payload,
    record_name,
)
from threeds_mcp.appprobe.ring import TIMING_NOTE, RingMismatch, dump_bytes, parse_ring_dump, row_has_screens, summarize
from threeds_mcp.appprobe.sound import StartAnswer, parse_start_answer
from threeds_mcp.appprobe.transport_files import (
    Answer,
    AppLink,
    PRE_MARKER_SLACK_S,
    Effect,
    FilesTransport,
    NeedHello,
    ProbeFailed,
    RealTime,
    Timebase,
    Timing,
    decode_failure,
)
from threeds_mcp.files.asklog import AskEntry
from threeds_mcp.files.savecopy import write_new_file
from threeds_mcp.files.service import _PROBE_NAMES, PROBE_DELETE_CAP_S, FilesFailed
from threeds_mcp.manifests.boot import process_key
from threeds_mcp.run.tags import Tag
from threeds_mcp.screens.camfeed import CamSource
from threeds_mcp.screens.mic import MicSource
from threeds_mcp.screens.image import ImageError, Pixels, encode_png
from threeds_mcp.server import lastwrite
from threeds_mcp.server.facade import CalibrationFacade, Manifest, ManifestsFacade, ProcessInfo, RunFacade
from threeds_mcp.server.results import Reason, Refused, Unknown

LOG = logging.getLogger(__name__)
PROBE_ROOT = "sdmc:/3ds-mcp/probe"
PROC8 = re.compile(r"[0-9A-Za-z_-]{1,8}")
HELLO_FILE_BYTES = 32 + 0x920  # the answer file of a hello: header + pub (PLAN 5: "0x940")
STATE_FILE_BYTES = 0x950  # + the log bytes of the window (PLAN 5: "0x950 + log bytes")
RESET_FILE_BYTES = 36
HUSH_FILE_BYTES = 40
SOUND_FILE_BYTES = 64  # a 32-byte answer header and the 28-byte start answer
DEFAULT_LOG_BYTES = 16 + 16384  # a 16 KiB ring (the default); a hello's header says what the app really has
DEFAULT_FRAME_CAPACITY = 288_000
TOP_RGB565_BYTES = 400 * 240 * 2  # the largest real frame of the test app (review m4): a capacity of this size prices a frame at 88 s
SCREENS = {"top": 0, "bottom": 1}
EYES = {"left": 0, "right": 1}
SCREEN_PIXELS = {0: 400 * 240, 1: 320 * 240}
TICKS_PER_MS = 268_111.856
HIST_LABELS = ("<15", "<17.5", "<20", "<25", "<33.5", "<50", ">=50")  # ms
MAX_LOG_LINES = 2000
HUSH_EPS_S = 1.0  # scheduling slack in the precautionary window
U32 = 1 << 32
CMD_NAME = {CMD_IDLE: "idle", CMD_OVERRIDE: "override", CMD_OVERRIDE_CLEAR: "override_clear", CMD_SCRIPT: "script", CMD_RECORD: "record",
            CMD_DUMP_FRAMES: "dump_frames", CMD_DUMP_TOUCHES: "dump_touches", CMD_HASH_SCREENS: "hash_screens", CMD_SOUND: "sound", CMD_SENSE: "sense",
            CMD_FEED: "feed"}
INPUT_CMDS = frozenset({CMD_OVERRIDE, CMD_OVERRIDE_CLEAR, CMD_SCRIPT, CMD_RECORD, CMD_SENSE, CMD_FEED})  # the ones that carry the run tag INPUTS_OVERRIDDEN
SENSE_NOTE = "the app was told; the console did not sleep"
SWEEP_TMPS_MAX = 4  # mirrors ``sweep_tmps(c, 4)`` in the core's ``answer()`` (pinned by tests/test_hostprobe_core.py)


@dataclass
class HushRecord:
    """What the server expects of the last hush it sent, for the proof in the first ``status`` after it."""

    count_before: int
    hush_until_ms: int
    sent_wall: float
    proved: bool = False


@dataclass
class AppState:
    """Per app and pid: the link (folder, nonce, fit) and what was learned from its answers."""

    link: AppLink
    header: Header | None = None
    log_to: int | None = None
    log_dropped: int = 0
    clock_fault: str = ""
    hush: HushRecord | None = None
    poll_ms: int = 0


@dataclass
class Ctx:
    """One call's resolved app."""

    manifest: Manifest
    state: AppState

    @property
    def link(self) -> AppLink:
        return self.state.link


@dataclass(frozen=True)
class FrameOutcome:
    """A decoded frame, its PNG and the files written."""

    frame: Frame
    png: bytes
    payload: bytes
    saved: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RawProbe:
    """What the sitting script reads of one hello, state or reset exchange: the app's pid and boot nonce, the decoded header
    and the three counters the rows use. A plain value, so the script needs no private member of the service."""

    pid: int
    nonce: int | None
    header: Header
    counters: dict[str, int]


def _raw_counters(counters: Any) -> dict[str, int]:
    return {"frames": counters.frames, "frame_us_max": counters.frame_us_max, "max_epoch": counters.max_epoch}


def _scoped(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Run an operation in the M1 scope: once any request or marker file was written in the call, a ``Refused`` raised by a
    later step is a ``ProbeFailed`` with the same reason. REFUSED means nothing that changes console state was sent."""

    @functools.wraps(fn)
    async def wrapper(self: ProbeService, *args: Any, **kwargs: Any) -> Any:
        start = self.transport.writes
        self._hello_floor = None
        try:
            return await fn(self, *args, **kwargs)
        except Refused as exc:
            floor = start if self._hello_floor is None else self._hello_floor
            if self.transport.writes > floor:
                raise ProbeFailed(
                    exc.reason, f"{exc.text} (found after this call had already written to the probe folder, so the call is "
                    "FAILED, not REFUSED: the state is known)"
                ) from exc  # fmt: skip
            raise
        finally:
            end_call = getattr(self.files, "end_call", None)  # the link route keeps its connection only within one call
            if end_call is not None:
                end_call()

    return wrapper


# ---------------------------------------------------------------------------------- deadlines (PLAN 5)
def files_deadline_s(
    timing: Timing, cmd: int, *, log_bytes: int = DEFAULT_LOG_BYTES, frame_bytes: int = 0, reset: bool = False, upload_bytes: int = 0,
    answer_bytes: int = 0,
) -> float:  # fmt: skip
    """A files tool's deadline: 10 s + R(probe_answer_ms, 0x940) [the hello, always budgeted] + R(W, b) of its command
    (+ R(probe_answer_ms, 36) for a ``reset``). ``frame_bytes`` is the file size of a frame answer (header + pixels)."""
    total = 10.0 + timing.request_part_s(timing.answer_ms, HELLO_FILE_BYTES)
    if cmd == CMD_STATE:
        total += timing.request_part_s(timing.answer_ms, STATE_FILE_BYTES + log_bytes)
    elif cmd == CMD_FRAME:
        total += timing.request_part_s(timing.frame_answer_ms, 64 + frame_bytes)
    elif cmd == CMD_HUSH:
        total += timing.request_part_s(timing.answer_ms, HUSH_FILE_BYTES)
    elif cmd in (CMD_DUMP_FRAMES, CMD_DUMP_TOUCHES):
        total += timing.request_part_s(timing.answer_ms, answer_bytes or RESET_FILE_BYTES)  # a ring dump: up to 160 KiB of entries
    elif cmd != CMD_HELLO:
        total += timing.request_part_s(timing.answer_ms, RESET_FILE_BYTES)
    if reset:
        total += timing.request_part_s(timing.answer_ms, RESET_FILE_BYTES)
    if upload_bytes:  # a script's scr- file: put (and read back) before the request, in whole 30 s transfers
        total += timing.transfer_s(2 * upload_bytes)
    return total


def sound_probe_s(timing: Timing, log_bytes: int = DEFAULT_LOG_BYTES) -> float:
    """The probe's share of an ``input="link"`` sound capture's deadline, on the same formula as :func:`files_deadline_s`:
    10 s + R(W, 0x940) [the hello] + R(W, 64) [cmd 13] + three ``state`` reads (the drop counter before, the sound group,
    the drop counter after). Each exchange starts only with its whole verdict left (the pre-marker check), so a flat number
    under that refuses every call before its first marker."""
    hello = timing.request_part_s(timing.answer_ms, HELLO_FILE_BYTES)
    start = timing.request_part_s(timing.answer_ms, SOUND_FILE_BYTES)
    state = timing.request_part_s(timing.answer_ms, STATE_FILE_BYTES + log_bytes)
    return 10.0 + hello + start + 3.0 * state


def frame_estimate_bytes(capacity: int | None = None) -> int:
    """The bytes a frame answer's pixels may take: the app's capacity (``frame_bytes - 32`` of its hello), else the plan's
    default. NOT the screen's size at 3 bytes a pixel: a wide top screen or RGBA8 sends more (review M2). The precheck, the
    tool budget and the body all use this one number."""
    return DEFAULT_FRAME_CAPACITY if not capacity else capacity


def mailbox_name(manifest: Manifest) -> str:
    """The folder name of ``manifest``: its 8-character process name."""
    return manifest.process_name[:8]


# ---------------------------------------------------------------------------------- the service
class ProbeService:
    """Per-server state (session, apps, hush windows) and the five files operations."""

    def __init__(
        self, *, files: Any, gdb: Any, manifests: ManifestsFacade, calibration: CalibrationFacade, run: RunFacade,
        hush: HushWindows, timebase: Timebase | None = None, transport: FilesTransport | None = None, mic: MicSource | None = None, cam: CamSource | None = None,
    ) -> None:  # fmt: skip
        self.mic = mic or MicSource(run)
        self.cam = cam or CamSource(run)
        self.files, self.gdb, self.manifests, self.cal, self.run = files, gdb, manifests, calibration, run
        self.time = timebase or RealTime()
        self.hush_windows = hush
        self.transport = transport or FilesTransport(files, calibration, self.time)
        if self.transport.note is None:
            self.transport.note = run.record  # a tidy's failure note goes to the transcript (SDL-A3)
        self._apps: dict[str, AppState] = {}
        self._hello_pids: dict[str, int] = {}
        self._tagged_run: str | None = None  # the run the published-state tag was last recorded in
        self._ovr_set: set[str] = set()  # apps this server sent an override or a script to and has not cleared since (B1)
        self._pub_active: set[str] = set()  # apps whose last published read showed overrides_active nonzero
        self._hello_floor: int | None = None  # set by ``_after_hello``: the M1 scope then measures from there (a hello changes nothing)

    # ---- hooks for the wiring -------------------------------------------------------------------------
    def hello_seen(self, manifest: Manifest, pid: int) -> bool:
        """True when a ``hello`` was answered in ``pid`` for ``manifest`` (what ``GdbClient._boot`` asks; PLAN 3.8)."""
        return self._hello_pids.get(manifest.name) == pid

    def note_processes(self, found: list[ProcessInfo]) -> list[str]:
        """Any tool's ``osdata`` read: drop hush entries whose pid is gone (never called by the probe tools themselves)."""
        current: dict[str, set[int]] = {}
        running: dict[str, set[int]] = {}
        for p in found:  # two processes with one 8-character name keep both pids (review m10)
            running.setdefault(process_key(p.name), set()).add(p.pid)
        for name in self.manifests.names():
            manifest = self.manifests.get(name)
            if manifest is not None and getattr(manifest, "probe", False):
                current[name] = running.get(process_key(mailbox_name(manifest)), set())
        return self.hush_windows.observe_processes(current)

    def cached_log_bytes(self, app: str) -> int:
        """The log ring size the app's last hello reported (the default before one): what the budgets assume."""
        state = self._apps.get(getattr(self.manifests.get(app), "name", ""))
        return state.header.log_bytes if state is not None and state.header is not None and state.header.log_bytes else DEFAULT_LOG_BYTES

    def frame_capacity(self, app: str) -> int:
        """The app's frame capacity from its last hello (``frame_bytes - 32``), else the plan's default."""
        state = self._apps.get(getattr(self.manifests.get(app), "name", ""))
        header = state.header if state is not None else None
        return header.frame_bytes - 32 if header is not None and header.frame_bytes > 32 else DEFAULT_FRAME_CAPACITY

    # ---- precheck (zero packets) ------------------------------------------------------------------------
    def manifest_of(self, app: str) -> Manifest:
        """The manifest ``app`` names with a ``probe``; ``Refused`` otherwise. No packet."""
        manifest = self.manifests.get(app) or self.manifests.for_process(app)
        if manifest is None:
            raise Refused(Reason.BAD_ARGUMENT, f"{app!r} is not a manifest")
        if not getattr(manifest, "probe", False):
            raise Refused(Reason.PROBE_ABSENT, f"manifest {manifest.name} has no probe field")
        if not PROC8.fullmatch(mailbox_name(manifest)):
            raise Refused(Reason.PROBE_ABSENT, f"{manifest.process_name[:8]!r} is not a legal probe folder name")
        return manifest

    def _set_fail_closed(self) -> None:
        """An unreadable ``hush.json`` fails closed for ``probe_hush_max_s`` + the longest request span (review m1)."""
        timing = Timing.of(self.cal)
        span = 2 * timing.put_s + timing.answer_ms / 1000.0 + timing.settle_ms / 1000.0 + timing.margin_ms / 1000.0 + HUSH_EPS_S
        self.hush_windows.fail_closed_s = (float(self.cal.param("probe_hush_max_s")) + span) * (1.0 + timing.ppm / 1e6) + HUSH_EPS_S

    def check_hush(self, manifest: Manifest) -> None:
        """PROBE_HUSHED while the server's hush window for ``manifest`` is open (a precaution included). No packet."""
        self._set_fail_closed()
        window = self.hush_windows.active(manifest.name)
        if window is not None:
            wait = max(0.0, self.hush_windows.remaining_s(window))
            raise Refused(Reason.PROBE_HUSHED, f"a hush window for {manifest.name} is open for another {wait:.0f} s (possibly a precaution)")

    def precheck(self, tool: str, app: str, *, screen: str = "top", eye: str = "left", seconds: int = 0, max_lines: int = 200) -> Manifest:
        """Everything decidable without the console: arguments, the manifest's ``probe``, the hush window and, for a
        frame, PROBE_FRAME_TOO_SLOW. Raises ``Refused``; sends nothing."""
        manifest = self.manifest_of(app)
        if tool == "frame":
            if screen not in SCREENS or eye not in EYES:
                raise Refused(Reason.BAD_ARGUMENT, "screen is top or bottom, eye is left or right")
            if screen == "bottom" and eye == "right":
                raise Refused(Reason.BAD_ARGUMENT, "the bottom screen has no right eye")
        elif tool == "hush":
            limit = int(self.cal.param("probe_hush_max_s"))
            if not 1 <= seconds <= limit:
                raise Refused(Reason.BAD_ARGUMENT, f"seconds must be 1 to {limit}")
        elif tool == "log" and not 1 <= max_lines <= MAX_LOG_LINES:
            raise Refused(Reason.BAD_ARGUMENT, f"max_lines must be 1 to {MAX_LOG_LINES}")
        self.check_hush(manifest)
        if tool == "frame":
            deadline = files_deadline_s(Timing.of(self.cal), CMD_FRAME, frame_bytes=frame_estimate_bytes(self.frame_capacity(app)))
            if deadline > self.cal.param("probe_frame_max_s"):
                raise Refused(
                    Reason.PROBE_FRAME_TOO_SLOW,
                    f"a {screen} frame needs a {deadline:.0f} s deadline, over probe_frame_max_s = {self.cal.param('probe_frame_max_s'):g}; the "
                    f"deadline is priced on the app's frame capacity ({self.frame_capacity(app)} B), not on the frame: an app built with a "
                    f"smaller MCPPROBE_FRAME_BYTES needs less (the test app's largest real frame, 400x240 RGB565, is {TOP_RGB565_BYTES} B)",
                )  # fmt: skip
        return manifest

    # ---- the console part of a call -------------------------------------------------------------------------
    async def _context(self, manifest: Manifest) -> Ctx:
        """osdata -> the pid; the folder stat. REFUSED (APP_NOT_RUNNING, PROBE_ABSENT, PROBE_CLOCK) before any write."""
        proc8 = mailbox_name(manifest)
        try:
            found = await self.gdb.processes()
        except (OSError, RuntimeError, TimeoutError) as exc:
            raise Refused(Reason.GDB_UNAVAILABLE, f"cannot read the process list ({type(exc).__name__})") from exc
        matches = [p for p in found if process_key(p.name) == process_key(proc8)]
        if not matches:
            raise Refused(Reason.APP_NOT_RUNNING, f"{proc8} is not running")
        if len(matches) > 1:
            raise Refused(Reason.BAD_ARGUMENT, f"{len(matches)} processes are called {proc8}: ambiguous")
        pid = matches[0].pid
        timing = Timing.of(self.cal)
        state = self._apps.get(manifest.name)
        if state is None or state.link.pid != pid:
            link = AppLink(manifest.name, f"{PROBE_ROOT}/{proc8}", pid, ClockFit(timing.ppm, timing.margin_ms))
            state = self._apps[manifest.name] = AppState(link)
            self._hello_pids.pop(manifest.name, None)
        state.link.fit.ppm, state.link.fit.margin_ms = timing.ppm, timing.margin_ms
        try:
            folder_there = await self.files.exists(state.link.folder)
        except FilesFailed as exc:
            raise ProbeFailed(exc.reason, f"the probe folder could not be checked: {exc.text}") from exc
        if not folder_there:
            raise Refused(Reason.PROBE_ABSENT, f"{state.link.folder} does not exist: the app has not started its probe (or is a release build)")
        if state.clock_fault:
            raise Refused(Reason.PROBE_CLOCK, state.clock_fault)
        return Ctx(manifest, state)

    @staticmethod
    def _note_request() -> None:
        """A request file is about to be written: the card's last write is not one a check can look for."""
        try:
            lastwrite.note_unknown(lastwrite.here(), lastwrite.FILE_SLOT, "a request file in the app's probe folder")
        except OSError as error:
            raise Refused(Reason.STATE_DIR_UNUSABLE, "the note of the last write could not be kept on this Mac, so no request was written") from error

    async def _exchange(self, ctx: Ctx, effect: Effect, cmd: int, **kwargs: Any) -> Answer:
        """One exchange; when the masked expiry came out as 0 (nothing was sent) the fit is dropped, a hello rebuilds it and
        the exchange is tried once more."""
        for attempt in (1, 2):
            self._note_request()
            try:
                return await self.transport.exchange(ctx.link, cmd, effect=effect, **kwargs)
            except NeedHello:
                ctx.link.fit.reset()
                if attempt == 2 or cmd == CMD_HELLO:
                    raise ProbeFailed(Reason.DEADLINE, "the probe-clock expiry fell on 0 twice; nothing live was sent") from None
                await self._hello(ctx, effect)
        raise AssertionError("unreachable")  # pragma: no cover

    def _observe(self, ctx: Ctx, answer: Answer) -> None:
        fit = ctx.link.fit
        fit.observe(answer.response.app_ms, answer.t_go_ms, answer.t_seen_ms)
        if fit.crossed and not ctx.state.clock_fault:
            ctx.state.clock_fault = (
                "the clock fit's bounds crossed: the app's tick rate or the conversion is wrong, so request expiries are no "
                "longer safe; probe tools stay refused until the app restarts"
            )  # fmt: skip

    def _adopt(self, ctx: Ctx, header: Header, answer: Answer) -> None:
        """A hello's header: a new boot nonce drops the per-boot state; this session is now the app's."""
        link, state = ctx.link, ctx.state
        if link.nonce != header.boot_nonce:
            link.fit.reset()
            state.log_to, state.log_dropped, state.clock_fault = None, 0, ""
            link.nonce = header.boot_nonce
        link.hello_session = self.transport.session
        state.header = header
        state.poll_ms = header.poll_ms
        self._hello_pids[ctx.manifest.name] = link.pid
        self._observe(ctx, answer)

    async def _hello(self, ctx: Ctx, effect: Effect) -> Pub:
        self._note_request()
        answer = await self.transport.exchange(ctx.link, CMD_HELLO, effect=effect, answer_bytes=HELLO_FILE_BYTES)
        try:
            pub = parse_hello_payload(answer.response)
        except ProbeDecodeError as exc:
            raise decode_failure(exc, "the hello's payload is unusable") from exc  # PROBE_ABI is REFUSED (PLAN 5, m10)
        self._adopt(ctx, pub.header, answer)
        timing = self.transport.timing()
        if timing.answer_ms < 2 * pub.header.poll_ms:
            raise Refused(
                Reason.BAD_ARGUMENT,
                f"probe_answer_ms = {timing.answer_ms:g} is less than twice the app's poll_ms = {pub.header.poll_ms}; raise it",
            )  # fmt: skip
        return pub

    async def _ensure_ready(self, ctx: Ctx, effect: Effect, cmd: int) -> Pub | None:
        """A hello when there is no fit, the fit is looser than W/2, or the app is on another session; its pub, else None."""
        link, timing = ctx.link, self.transport.timing()
        poll_ms = ctx.state.poll_ms
        if poll_ms and timing.window_ms(cmd) < 2 * poll_ms:  # on EVERY call, not only in the hello (review m4)
            raise Refused(
                Reason.BAD_ARGUMENT,
                f"the answer window {timing.window_ms(cmd):g} ms is less than twice the app's poll_ms = {poll_ms}; raise probe_answer_ms",
            )  # fmt: skip
        spread = link.fit.uncertainty(self.transport.now_ms()) if link.fit.valid else None
        if (
            spread is not None and spread <= timing.window_ms(cmd) / 2.0
            and link.nonce is not None and link.hello_session == self.transport.session
        ):  # fmt: skip
            return None
        return await self._hello(ctx, effect)

    def _parse_state(self, ctx: Ctx, answer: Answer) -> StatePayload:
        try:
            payload = parse_state_payload(answer.response)
        except ProbeDecodeError as exc:
            raise decode_failure(exc, "the state payload is unusable", abi_settled=True) from exc
        self._observe(ctx, answer)
        ctx.state.header = payload.pub.header
        return payload

    async def _state(self, ctx: Ctx, effect: Effect, *, tidy: bool = False) -> tuple[StatePayload | None, Pub | None]:
        """(a ``state`` answer's payload, the hello's pub when a hello had to come first). When that hello's answer crossed
        the clock fit nothing more is sent (review m5): the payload is None and the hello's pub is the call's answer.
        ``tidy`` lets the transport delete finished ``scr-`` files after the answer (status, log, counters without a reset)."""
        hello = await self._ensure_ready(ctx, effect, CMD_STATE)
        if hello is not None and ctx.state.clock_fault:
            return None, hello
        log_bytes = ctx.state.header.log_bytes if ctx.state.header else DEFAULT_LOG_BYTES
        answer = await self._exchange(ctx, effect, CMD_STATE, answer_bytes=STATE_FILE_BYTES + log_bytes, tidy=tidy)
        return self._parse_state(ctx, answer), hello

    def _clock_note(self, ctx: Ctx) -> dict[str, Any]:
        return {"clock_fault": ctx.state.clock_fault} if ctx.state.clock_fault else {}

    # ---- the operations ---------------------------------------------------------------------------------------
    @_scoped
    async def status(self, app: str, effect: Effect) -> dict[str, Any]:
        """``hello`` when there is no fit, else ``state``: ABI, build id, state bits, poll stats, uptime, the last
        request, rejects and the hush proof."""
        ctx = await self._context(self.manifest_of(app))
        hello = await self._ensure_ready(ctx, effect, CMD_STATE)
        pub = hello
        if pub is None:
            payload, pub = await self._state(ctx, effect, tidy=True)
            pub = payload.pub if payload is not None else pub
        header = pub.header
        ctx.state.header = header
        data = summarise_header(header)
        proof = self._hush_proof(ctx, header)
        if proof is not None:
            data["hush_proof"] = proof
        data.update(self._clock_note(ctx), fit=self._fit_info(ctx), pid=ctx.link.pid)
        self._published_overrides(self.manifest_of(app).name, data, pub.counters)
        return data

    def _published_overrides(self, name: str, data: dict[str, Any], counters: Counters) -> None:
        """B1: what the app says is in force. When it is nonzero the result says so, and the run is tagged (once per run), even
        when this server never sent cmd 6 (an earlier run, another session, a restarted server)."""
        active = overrides_active(counters)
        data["overrides_active"] = active
        if active and counters.ovr_state is not None and counters.ovr_state & LID_SLEEP_HELD:
            data["lid_sleep_held"] = True  # the hang check: a still frame counter is the override, not a hang
        if active:
            self._pub_active.add(name)
        else:
            self._pub_active.discard(name)
        if not active:
            return
        data["tags"] = [Tag.INPUTS_OVERRIDDEN.value]
        data["overrides_note"] = (
            "the app reports overrides or a script still in force (overrides_active); the run is tagged "
            f"\"{Tag.INPUTS_OVERRIDDEN.value}\"; n3ds_probe_override_clear drops them"
        )
        info = self.run.current()
        key = getattr(info, "folder", None)
        if key is not None and key == self._tagged_run:
            return
        self._tagged_run = key
        self.run.record({"event": "run_tag", "tag": Tag.INPUTS_OVERRIDDEN.value, "cmd": "published state", "overrides_active": active})

    @_scoped
    async def counters(self, app: str, effect: Effect, *, reset_max: bool = False) -> dict[str, Any]:
        """``state``'s counters; with ``reset_max`` a ``reset`` after them (a NO_ANSWER then carries the counters in its text)."""
        ctx = await self._context(self.manifest_of(app))
        payload, hello = await self._state(ctx, effect, tidy=not reset_max)
        pub = payload.pub if payload is not None else hello
        assert pub is not None
        data = summarise_counters(pub.counters, pub.header, pub.pub_uptime_ms)
        data.update(self._clock_note(ctx))
        self._published_overrides(self.manifest_of(app).name, data, pub.counters)
        if not reset_max:
            return data
        if ctx.state.clock_fault:  # the fit crossed with this call's answer: no expiry is safe, send nothing more
            data["reset"] = "not sent: the clock fit crossed"
            return data
        try:
            answer = await self._exchange(ctx, effect, CMD_RESET, answer_bytes=RESET_FILE_BYTES)
            data["max_epoch_after_reset"] = parse_reset_payload(answer.response.payload)
        except ProbeFailed as exc:
            raise ProbeFailed(exc.reason, f"{exc.text}; the counters read before the reset: {data}", **exc.data) from exc
        except ProbeDecodeError as exc:
            failure = decode_failure(exc, "the reset answer is unusable", abi_settled=True)
            raise ProbeFailed(Reason.PROBE_BAD_ANSWER, f"{failure}; the counters read before the reset: {data}") from exc
        self._observe(ctx, answer)
        return data

    @_scoped
    async def log(self, app: str, effect: Effect, *, max_lines: int = 200) -> dict[str, Any]:
        """New lines since this (pid, nonce)'s cursor, ``lost_to_wrap`` and ``dropped``."""
        ctx = await self._context(self.manifest_of(app))
        payload, _ = await self._state(ctx, effect, tidy=True)
        state = ctx.state
        if payload is None:  # the hello's answer crossed the fit: it carries no log, and nothing more is sent
            return {"lines": [], "omitted_older": 0, "lost_to_wrap": 0, "lost_to_wrap_unit": "bytes", "dropped": 0, "cursor": state.log_to,
                    "ring_lines_total": 0, "log_read": False, **self._clock_note(ctx)}  # fmt: skip
        try:
            window = state_window(payload, state.log_to)
        except ProbeDecodeError as exc:
            if exc.reason != REASON_TORN:
                raise decode_failure(exc, "the log window is unusable") from exc
            window = state_window(payload, None)  # a cursor ahead of the ring head: drop it and read again from the start
        lines = list(window.lines)
        omitted = max(0, len(lines) - max_lines)
        lines = lines[-max_lines:]
        dropped_delta = window.dropped - state.log_dropped if window.dropped >= state.log_dropped else window.dropped
        state.log_to, state.log_dropped = window.next_cursor, window.dropped
        data = {"lines": lines, "omitted_older": omitted, "lost_to_wrap": window.lost_bytes, "lost_to_wrap_unit": "bytes",
                "dropped": dropped_delta, "cursor": window.next_cursor, "ring_lines_total": window.total_lines}  # fmt: skip
        data.update(self._clock_note(ctx))
        return data

    @_scoped
    async def frame(self, app: str, effect: Effect, *, screen: str, eye: str) -> FrameOutcome:
        """One frame of ``screen``/``eye`` as PNG (and the raw answer) in the run folder."""
        ctx = await self._context(self.manifest_of(app))
        await self._ensure_ready(ctx, effect, CMD_FRAME)
        if ctx.state.clock_fault:
            raise ProbeFailed(Reason.PROBE_CLOCK, f"{ctx.state.clock_fault}; no frame was requested")
        header = ctx.state.header
        capacity = (header.frame_bytes - 32) if header and header.frame_bytes > 32 else DEFAULT_FRAME_CAPACITY
        if header is not None and header.frame_bytes == 0:
            raise ProbeFailed(Reason.PROBE_NO_FRAME, "the app was built with frames compiled out (frame_bytes = 0)")
        want = frame_estimate_bytes(capacity)
        answer = await self._exchange(
            ctx, effect, CMD_FRAME, answer_bytes=64 + want, screen=SCREENS[screen], eye=EYES[eye]
        )  # fmt: skip
        self._observe(ctx, answer)
        result = answer.response.result
        if result == RESULT_TOO_BIG:  # a plain 32-byte frame header with an even seq: its pixel bytes are the size needed
            try:
                needed = parse_too_big_payload(
                    answer.response.payload, session=answer.response.session, seq=answer.response.seq,
                    screen=SCREENS[screen], eye=EYES[eye],
                )  # fmt: skip
            except ProbeDecodeError as exc:
                raise decode_failure(exc, "the TOO_BIG payload is unusable", abi_settled=True) from exc
            raise ProbeFailed(
                Reason.PROBE_TOO_BIG,
                f"the {screen} frame needs {needed} bytes of pixels, the app's frame section holds {capacity}; "
                "rebuild the app with a larger MCPPROBE_FRAME_BYTES",
                needed_bytes=needed, capacity_bytes=capacity,
            )  # fmt: skip
        refusal = {RESULT_NO_FRAME: Reason.PROBE_NO_FRAME, RESULT_NO_EYE: Reason.PROBE_NO_EYE}.get(result)
        if refusal is not None:
            raise ProbeFailed(refusal, f"the app answered {refusal.value}")
        if result == RESULT_BAD_SCREEN:
            raise ProbeFailed(Reason.PROBE_BAD_ANSWER, "the app answered BAD_SCREEN to a screen the server validated")
        response = answer.response
        try:
            frame = decode_frame(response.payload, session=response.session, seq=response.seq, screen=SCREENS[screen], eye=EYES[eye])
        except ProbeDecodeError as exc:
            raise decode_failure(exc, "the frame payload is unusable", abi_settled=True) from exc
        head = frame.header
        try:
            png = encode_png(Pixels(head.width, head.height, frame.to_rgb()))
        except ImageError as exc:
            raise ProbeFailed(Reason.INTERNAL, f"the frame cannot be encoded as a PNG: {exc}") from exc
        saved = self._save_frame(screen, eye, frame, png, response.payload)
        return FrameOutcome(frame, png, response.payload, saved)

    def _save_frame(self, screen: str, eye: str, frame: Frame, png: bytes, payload: bytes) -> dict[str, str]:
        info = self.run.current()
        if info is None or not Path(info.folder).is_dir():
            return {}
        folder = Path(info.folder) / "probe"
        stem = f"frame-{screen}-{eye}-{frame.header.app_frame}"
        try:
            folder.mkdir(exist_ok=True)
            (folder / f"{stem}.png").write_bytes(png)
            (folder / f"{stem}.raw").write_bytes(payload)
        except OSError as exc:
            LOG.warning("cannot save the frame into the run folder: %s", exc)
            return {}
        return {"png": str(folder / f"{stem}.png"), "raw": str(folder / f"{stem}.raw")}

    @_scoped
    async def hush(self, app: str, seconds: int, effect: Effect) -> dict[str, Any]:
        """``hush`` for ``seconds``: the precautionary window first (fail closed), the window extended to the REAL expiry
        right before the marker (review B1), the request, then the narrowed window (never on a crossed fit, review B2)."""
        manifest = self.manifest_of(app)
        ctx = await self._context(manifest)
        await self._ensure_ready(ctx, effect, CMD_HUSH)
        if ctx.state.clock_fault:
            raise ProbeFailed(Reason.PROBE_CLOCK, f"{ctx.state.clock_fault}; no hush was requested")
        self._set_fail_closed()
        timing = self.transport.timing()
        link, state = ctx.link, ctx.state
        # E <= now + 2P + W (the req- put, then the marker put, then W), until = E + arg + S + margin (+ ppm of the span).
        # This assumes the req- put and everything before the marker stay inside P; nothing makes that true, so the
        # window is extended to the real E by ``extend`` once the marker is about to go.
        span_s = (2 * timing.put_s + timing.answer_ms / 1000.0 + seconds + timing.settle_ms / 1000.0 + timing.margin_ms / 1000.0)
        until = self.time.wall() + span_s * (1.0 + timing.ppm / 1e6) + HUSH_EPS_S
        try:
            self.hush_windows.begin(manifest.name, link.pid, link.nonce, until)
        except HushStateError as exc:
            raise Refused(Reason.STATE_DIR_UNUSABLE, f"hush.json cannot be written ({exc}); nothing was sent") from exc

        def extend(expiry_ms: float) -> None:
            """Before the marker's first packet: the window follows the real E (it only ever grows)."""
            now = self.transport.timing()
            tail_s = (expiry_ms - self.transport.now_ms()) / 1000.0 + seconds + now.settle_ms / 1000.0 + now.margin_ms / 1000.0
            real = self.time.wall() + max(tail_s, 0.0) * (1.0 + now.ppm / 1e6) + HUSH_EPS_S
            try:
                self.hush_windows.begin(manifest.name, link.pid, link.nonce, real)
            except HushStateError as exc:
                raise ProbeFailed(
                    Reason.STATE_DIR_UNUSABLE,
                    f"nothing live: only an inert req- was written; hush.json could not be extended to the real expiry ({exc})",
                ) from exc

        count_before = state.header.hush_count if state.header else 0
        until_text = f"{until:.0f} (unix time)"
        try:
            answer = await self._exchange(
                ctx, effect, CMD_HUSH, answer_bytes=HUSH_FILE_BYTES, arg=seconds, no_answer_extra=until_text, before_marker=extend
            )  # fmt: skip
        except ProbeFailed as exc:
            if exc.reason is Reason.PROBE_BAD_ANSWER:  # an answer file that exists but cannot be read: a hush may be set
                raise Unknown(Reason.PROBE_HUSH_UNREADABLE, f"{exc.text}; a hush may be set; probe tools stay refused until {until_text}") from exc
            raise
        try:
            payload = parse_hush_payload(answer.response.payload)
        except ProbeDecodeError as exc:
            failure = decode_failure(exc, "the hush answer is unusable")
            raise Unknown(Reason.PROBE_HUSH_UNREADABLE, f"{failure.text}; probe tools stay refused until {until_text}") from exc
        hush_until_ms, epoch = payload.hush_until_ms, payload.clock_epoch
        self._observe(ctx, answer)
        app_ms = answer.response.app_ms
        span_ms = (hush_until_ms - app_ms) % U32  # the hush's length from the app's own sample, mod 2^32 (review B2, m3)
        exp_gap_ms = (answer.exp - app_ms) % U32 if answer.exp else U32
        # The real core fixes ``hush_until`` at its expiry check and samples ``app_ms`` AFTER it: ``answer()`` first sweeps up to
        # SWEEP_TMPS_MAX stale ``.tmp`` names, then checks again and opens its own ``.tmp``. That is up to SWEEP_TMPS_MAX + 1 FS calls
        # of at most ``probe_op_ms`` each, plus the clock margin, so the span can be shorter than the request by that much (review
        # m13; RECHECK Rm1: S alone covers one call). The upper bound is unchanged: the check happened before exp, so
        # ``until < exp + seconds``.
        gap_ms = round((SWEEP_TMPS_MAX + 1) * timing.op_ms + timing.margin_ms)
        sane = max(0, seconds * 1000 - gap_ms) <= span_ms <= exp_gap_ms + seconds * 1000
        if not sane:
            raise Unknown(
                Reason.PROBE_HUSH_UNREADABLE,
                f"the hush answer's end ({span_ms} ms after the app's sample) is impossible for a {seconds} s hush; a hush may "
                f"be set and its end cannot be placed; probe tools stay refused until {until_text} or later",
            )  # fmt: skip
        now_ms = self.transport.now_ms()
        if link.fit.crossed:
            # The fit is wrong, so no bound that uses it can narrow: extend the window to the bound this one answer gives
            # (it does not depend on the fit) and report that the end cannot be placed.
            seen_wall = self.time.wall() - (now_ms - answer.t_seen_ms) / 1000.0
            single = seen_wall + (span_ms / 1000.0) * (1.0 + timing.ppm / 1e6) + timing.margin_ms / 1000.0
            try:
                self.hush_windows.begin(manifest.name, link.pid, link.nonce, single)
            except HushStateError as exc:
                LOG.error("could not extend the hush window to the single-answer bound (%s); the pessimistic entry stays", exc)
            raise Unknown(
                Reason.PROBE_HUSH_UNREADABLE,
                f"a hush is set but the clock fit crossed, so its end cannot be placed in server time; the window was kept at "
                f"least until about {single:.0f} (unix time) and probe tools stay refused until the app restarts",
            )  # fmt: skip
        bound = link.fit.server_ms_at_least(app_ms + span_ms, now_ms) + timing.margin_ms
        bound += (bound - now_ms) * timing.ppm / 1e6
        end_wall = self.time.wall() + (bound - now_ms) / 1000.0
        narrowed = self.hush_windows.narrow(manifest.name, link.pid, link.nonce, end_wall)
        state.hush = HushRecord(count_before, hush_until_ms, self.time.wall())
        data = {"hush_until_ms": hush_until_ms, "clock_epoch": epoch, "hush_until_server_wall": end_wall,
                "window_narrowed": narrowed, "seconds": seconds}  # fmt: skip
        data.update(self._clock_note(ctx))
        return data

    # ---- ABI 1.1 / 1.2 commands: idle, override, override_clear, script, record -------------------------------
    def _after_hello(self) -> None:
        """A hello only reads: a ``Refused`` found after it (an app too old for the command) stays REFUSED, because the
        M1 scope then counts writes from here."""
        self._hello_floor = self.transport.writes

    async def _send(self, app: str, effect: Effect, cmd: int, *, need: int | None = None, answer_bytes: int = HUSH_FILE_BYTES, **kwargs: Any) -> tuple[Ctx, Answer]:
        """The common path of cmds 5 to 9: the precheck, a hello when the fit is gone, REFUSED ``probe_abi`` BEFORE any
        request byte for an app below the command's minor, the transcript's run tag, then the exchange."""
        manifest = self.manifest_of(app)
        self.check_hush(manifest)
        ctx = await self._context(manifest)
        known = ctx.state.header
        if known is not None and known.boot_nonce == ctx.link.nonce:
            self._require_minor(app, cmd, known, need)  # S1: the cached header of this boot settles it, so no hello is written first
        await self._ensure_ready(ctx, effect, cmd)
        self._after_hello()
        header = ctx.state.header
        self._require_minor(app, cmd, header, need)
        if ctx.state.clock_fault:
            raise ProbeFailed(Reason.PROBE_CLOCK, f"{ctx.state.clock_fault}; no {CMD_NAME[cmd]} was requested")
        if cmd in INPUT_CMDS:
            if cmd in (CMD_OVERRIDE, CMD_SCRIPT, CMD_SENSE, CMD_FEED):
                self._ovr_set.add(manifest.name)  # B1: n3ds_run_end names it while it is on, whether or not the answer comes
            self.run.record({"event": "run_tag", "tag": Tag.INPUTS_OVERRIDDEN.value, "cmd": CMD_NAME[cmd]})  # before the send: a lost answer may still have applied it
        try:
            answer = await self._exchange(ctx, effect, cmd, answer_bytes=answer_bytes, **kwargs)
        except ProbeFailed as exc:
            if cmd in INPUT_CMDS:
                exc.data.setdefault("tags", [Tag.INPUTS_OVERRIDDEN.value])  # it may have applied: the run is tagged either way
            raise
        self._observe(ctx, answer)
        return ctx, answer

    @staticmethod
    def _require_minor(app: str, cmd: int, header: Header | None, need: int | None = None) -> None:
        need = MIN_MINOR[cmd] if need is None else need
        if header is None or header.abi_minor < need or header.abi_major != 1:
            have = "unknown" if header is None else f"{header.abi_major}.{header.abi_minor}"
            raise Refused(Reason.PROBE_ABI, f"{CMD_NAME[cmd]} needs ABI 1.{need} and {app} reports {have}; nothing was sent")

    @_scoped
    async def idle(self, app: str, effect: Effect, *, start: bool) -> dict[str, Any]:
        """cmd 5: start or stop the per-core idle counting. The share is read from ``counters`` (``idle_permille``), never
        computed here. Answer ``{arg, idle_threads}``: a start with 0 threads is "started, nothing to count"."""
        _ctx, answer = await self._send(app, effect, CMD_IDLE, arg=1 if start else 0)
        try:
            payload = parse_idle_payload(answer.response.payload)
        except ProbeDecodeError as exc:
            raise decode_failure(exc, "the idle answer is unusable", abi_settled=True) from exc
        if payload.arg != (1 if start else 0):
            raise ProbeFailed(Reason.PROBE_BAD_ANSWER, f"the idle answer echoes arg {payload.arg}, the request sent {1 if start else 0}")
        data: dict[str, Any] = {"idle": "started" if start else "stopped", "idle_threads": payload.idle_threads}
        if start and payload.idle_threads == 0:
            data["note"] = "started, nothing to count: the app has no idle threads, so idle_permille stays empty"
        return data

    def _override_result(self, answer: Answer, what: str) -> tuple[int, int]:
        try:
            return self._override_status(answer, what)
        except ProbeFailed as exc:
            if what != "idle":
                exc.data.setdefault("tags", [Tag.INPUTS_OVERRIDDEN.value])
            raise

    def _override_status(self, answer: Answer, what: str) -> tuple[int, int]:
        """(status, value) of a cmd 6 to 9 or 14 answer; a non-OK status is the matching FAILED (the request was sent)."""
        try:
            payload = parse_override_payload(answer.response.payload)
        except ProbeDecodeError as exc:
            raise decode_failure(exc, f"the {what} answer is unusable", abi_settled=True) from exc
        status, value = payload.status, payload.value
        if status == 0:
            return status, value
        word = payload.status_name
        if word == "UNSUPPORTED" and what == "sense":
            raise ProbeFailed(
                Reason.PROBE_ABI, "the app answered UNSUPPORTED to sense: it was built without MCPPROBE_SENSES, or lid \"sleep\" was asked "
                "and it has more APT hooks than the helper's copy holds"
            )  # fmt: skip
        if word == "UNSUPPORTED" and what == "camera feed":
            raise ProbeFailed(Reason.PROBE_ABI, "the app answered UNSUPPORTED to the camera feed: it was built without MCPPROBE_CAM_FEED_BYTES")
        if word == "RANGE" and what == "camera feed":
            raise ProbeFailed(Reason.BAD_ARGUMENT, f"the app answered RANGE to the camera feed: its buffer holds {value} bytes", capacity_bytes=value)
        if word == "BUSY" and what == "camera feed":
            raise ProbeFailed(Reason.BUSY, "the app answered BUSY to the camera feed: it was still reading the earlier one; nothing is armed")
        if word == "UNSUPPORTED" and what == "feed":
            raise ProbeFailed(Reason.PROBE_ABI, "the app answered UNSUPPORTED to feed: it was built without MCPPROBE_MIC_FEED_BYTES")
        if word == "RANGE" and what == "feed":
            raise ProbeFailed(Reason.BAD_ARGUMENT, f"the app answered RANGE to feed: its buffer holds {value} bytes", capacity_bytes=value)
        if word == "BUSY" and what == "feed":
            raise ProbeFailed(Reason.BUSY, "the app answered BUSY to feed: it was still reading the earlier one; nothing is armed")
        if word == "UNSUPPORTED":
            raise ProbeFailed(Reason.PROBE_ABI, f"the app answered UNSUPPORTED to {what}: it was built without the override, script or record buffer")
        if word == "BUSY":
            raise ProbeFailed(Reason.BUSY, f"the app answered BUSY to {what}: a recording is running or not yet written to its file")
        if word == "RANGE" and what in ("script", "record"):
            raise ProbeFailed(Reason.BAD_ARGUMENT, f"the app answered RANGE to {what}: its buffer holds {value} frames", capacity_frames=value)
        raise ProbeFailed(Reason.PROBE_BAD_ANSWER, f"the app answered {word} to {what} (value {value})")

    @_scoped
    async def override(self, app: str, effect: Effect, values: dict[str, Any]) -> dict[str, Any]:
        """cmd 6 for accel, gyro, slider, volume, language, region and time_offset_ms (the ones not named keep what they had),
        cmd 14 for lid, lid_seconds and headset and cmd 15 for mic_file, then for camera_file, in that order; an app too old for a
        later one gets nothing. REFUSED ``bad_argument`` for a value out of range, a file that cannot be converted or a picture
        the route cannot take, before anything is sent. A sound longer than the route takes is cut, and the answer says so."""
        fields, sense, mic_path, camera_path = self.override_values(values)
        sound = None if mic_path is None else await asyncio.to_thread(self.mic.load, mic_path)
        picture = None if camera_path is None else await asyncio.to_thread(self.cam.load, camera_path)
        if sound is not None or picture is not None:
            self.check_hush(self.manifest_of(app))  # asking the route may look for it: nothing may go out while the app is hushed
        sound, picture, cut = await self._fit_route(sound, picture)
        tags = [Tag.INPUTS_OVERRIDDEN.value]
        parts: list[tuple[int, list[str], dict[str, Any]]] = []
        if fields is not None:
            parts.append((CMD_OVERRIDE, [k for k in values if k in OVERRIDE_KEYS], {"fields": fields}))
        if sense is not None:
            parts.append((CMD_SENSE, [k for k in values if k in SENSE_KEYS], {"arg": sense}))
        if sound is not None:
            parts.append((CMD_FEED, ["mic_file"], {"arg": FEED_MIC << FEED_KIND_SHIFT | len(sound), "upload": sound}))
        if picture is not None:
            parts.append((CMD_FEED, ["camera_file"], {"arg": FEED_CAM << FEED_KIND_SHIFT | len(picture), "upload": picture}))
        # REFUSED probe_abi before the first part is sent: the first request asks for the highest minor of them all
        minors = [CAM_MIN_MINOR if keys == ["camera_file"] else MIN_MINOR[cmd] for cmd, keys, _kw in parts]
        need = max(minors) if len(parts) > 1 or picture is not None else None
        mask, on = 0, []
        for cmd, keys, kwargs in parts:
            what = "camera feed" if keys == ["camera_file"] else CMD_NAME[cmd]
            try:
                _ctx, answer = await self._send(app, effect, cmd, need=need if not on else None, **kwargs)
                _status, value = self._override_result(answer, what)
            except (ProbeFailed, Refused, Unknown) as exc:
                if not on:
                    raise
                text = (
                    f"{exc.text}. The first part IS on: {', '.join(sorted(on))} (active_mask {mask:#x}); the {', '.join(sorted(keys))} part has "
                    "no OK answer; n3ds_probe_override_clear drops what is on"
                )
                if isinstance(exc, Unknown):
                    raise Unknown(exc.reason, text) from exc
                raise ProbeFailed(exc.reason, text, **{**getattr(exc, "data", {}), "tags": tags}) from exc
            # cmd 6 and 14 answer the whole mask; cmd 15 answers the file's size, and its bit is the feed's own
            if cmd == CMD_FEED:
                mask |= FEED_M_CAM if what == "camera feed" else FEED_M_MIC
            else:
                mask = value
            on += keys
        data: dict[str, Any] = {"overrides": sorted(values), "active_mask": mask, "tags": tags}
        if sense is not None:
            data["note"] = SENSE_NOTE
        if sound is not None:
            data["mic_file"] = {"bytes": len(sound), "seconds": round((len(sound) - FEED_HEADER_BYTES) / 2 / MIC_RATE, 3)}
            if cut:
                data["mic_file"]["cut"] = (
                    f"only the first {data['mic_file']['seconds']} s were kept: that is what one upload holds on the stock file route "
                    "(the link route takes 4 s)"
                )
        if picture is not None:
            data["camera_file"] = {"bytes": len(picture), "width": CAM_W, "height": CAM_H}
        return data

    async def _fit_route(self, sound: bytes | None, picture: bytes | None) -> tuple[bytes | None, bytes | None, bool]:
        """(``sound``, ``picture``, whether the sound was cut) as one upload of the route can hold them, asked before the hello. A
        picture cannot be cut: REFUSED before anything is sent. A route that falls back to stock after this is REFUSED by the
        files layer before it writes."""
        if picture is not None:
            room = await self.transport.upload_room("cam")
            if room is not None and len(picture) > room:
                raise Refused(
                    Reason.BAD_ARGUMENT,
                    f"camera_file needs {len(picture)} bytes in one upload and the stock file route takes {room} (half its transfer cap); "
                    "the link route (the console's module) takes it whole; nothing was sent",
                )
        if sound is None:
            return sound, picture, False
        room = await self.transport.upload_room("mic")
        if room is None or len(sound) <= room:
            return sound, picture, False
        keep = (room - FEED_HEADER_BYTES) // 2 * 2
        if keep <= 0:
            raise Refused(Reason.BAD_ARGUMENT, f"mic_file does not fit: one upload on this route takes {room} bytes; nothing was sent")
        return build_mic_file(MIC_RATE, sound[FEED_HEADER_BYTES:FEED_HEADER_BYTES + keep]), picture, True

    @staticmethod
    def override_values(values: dict[str, Any]) -> tuple[bytes | None, int | None, str | None, str | None]:
        """(cmd 6's field block, cmd 14's argument, the ``mic_file`` path, the ``camera_file`` path) of ``values``; REFUSED
        ``bad_argument`` when a value is wrong. No packet, and the files are not read here."""
        rest = dict(values) if isinstance(values, dict) else values
        paths: list[str | None] = []
        for key, what in (("mic_file", "a sound file"), ("camera_file", "a picture file")):
            path = rest.pop(key, None) if isinstance(rest, dict) else None
            if isinstance(values, dict) and key in values and (not isinstance(path, str) or not path):
                raise Refused(Reason.BAD_ARGUMENT, f"{key} is the absolute path of {what}")
            paths.append(path)
        if not rest and any(paths):
            return None, None, *paths
        try:
            return (*encode_override_values(rest), *paths)
        except ValueError as exc:
            raise Refused(Reason.BAD_ARGUMENT, str(exc)) from exc

    @_scoped
    async def override_clear(self, app: str, effect: Effect) -> dict[str, Any]:
        """cmd 7: drop every override and stop a running script; the real values come back."""
        _ctx, answer = await self._send(app, effect, CMD_OVERRIDE_CLEAR)
        _status, was = self._override_result(answer, "override_clear")
        name = self.manifest_of(app).name
        self._ovr_set.discard(name)
        self._pub_active.discard(name)  # N-L2: an answered OK clear; the next status read says again
        return {"cleared_mask": was, "tags": [Tag.INPUTS_OVERRIDDEN.value]}

    def overrides_left(self) -> list[str]:
        """B-R1: the apps with an override or a script possibly still on, from local state only (nothing is sent): the ones this
        server set and has not cleared, and the ones whose last published read showed ``overrides_active`` nonzero."""
        return sorted(self._ovr_set | self._pub_active)

    @staticmethod
    def script_bytes(file: str) -> bytes:
        """The script file's bytes, checked as the app will check them; REFUSED ``bad_argument`` for a file that is missing,
        unreadable or wrong. No packet."""
        try:
            data = Path(file).read_bytes()
            check_script(data)
        except OSError as exc:
            raise Refused(Reason.BAD_ARGUMENT, f"the script file {file!r} cannot be read ({type(exc).__name__})") from exc
        except ValueError as exc:
            raise Refused(Reason.BAD_ARGUMENT, str(exc)) from exc
        return data

    @_scoped
    async def script(self, app: str, effect: Effect, file: str) -> dict[str, Any]:
        """cmd 8: upload ``file`` as ``scr-<s>-<q>.bin`` and start it: from the app's next ``hidScanInput`` one frame of the
        script per call. The app's own answer says how many frames it took."""
        data = self.script_bytes(file)
        frames = check_script(data)
        v2 = struct.unpack_from("<I", data, 4)[0] == 2  # a version-2 header (start tick, freeze) is ABI 1.3: never sent to an older app
        _ctx, answer = await self._send(app, effect, CMD_SCRIPT, need=3 if v2 else None, arg=frames, upload=data)
        _status, taken = self._override_result(answer, "script")
        return {"frames": taken, "bytes": len(data), "tags": [Tag.INPUTS_OVERRIDDEN.value]}

    @_scoped
    async def record(self, app: str, effect: Effect, frames: int) -> dict[str, Any]:
        """cmd 9: record the app's input for ``frames`` frames from the next one; the app writes ``rec-<s>-<q>.bin`` when done."""
        if isinstance(frames, bool) or not isinstance(frames, int) or not 1 <= frames <= RECORD_MAX_FRAMES:
            raise Refused(Reason.BAD_ARGUMENT, f"frames must be 1 to {RECORD_MAX_FRAMES}")
        ctx, answer = await self._send(app, effect, CMD_RECORD, arg=frames)
        _status, taken = self._override_result(answer, "record")
        name = record_name(self.transport.session, answer.seq)
        return {"frames": taken, "file": f"{ctx.link.folder}/{name}", "tags": [Tag.INPUTS_OVERRIDDEN.value]}

    def record_target(self, app: str, file: str) -> tuple[Manifest, str, str, int, int]:
        """(manifest, folder, file name, session, seq) of the ``rec-`` file ``file`` names, or ``Refused``; nothing is sent.

        ``file`` is the path ``n3ds_probe_record`` returned (or its bare name): a ``rec-<s>-<q>.bin`` directly in the app's own probe
        folder, of THIS server session or of an older one the ask log still has open."""
        manifest = self.manifest_of(app)
        self.check_hush(manifest)
        folder = f"{PROBE_ROOT}/{mailbox_name(manifest)}"
        name = file.rpartition("/")[2] if isinstance(file, str) else ""
        found = _PROBE_NAMES["rec"].fullmatch(name)
        if found is None or not isinstance(file, str) or file not in (name, f"{folder}/{name}"):
            raise Refused(Reason.BAD_ARGUMENT, f"file must be a rec-<session>-<seq>.bin of {folder}/ (the path n3ds_probe_record returned)")
        session, seq = int(found.group(1), 16), int(found.group(2), 16)
        if session != self.transport.session:
            self.ask_proof(f"{folder}/{name}")  # SDL-N9: an older session's rec- is fetched only while the ask log has it open
        return manifest, folder, name, session, seq

    def ask_proof(self, canon: str) -> AskEntry:
        """The open ask-log entry of ``canon`` (a ``rec-`` of an older server session), else ``Refused`` PATH_POLICY; nothing is sent.
        A files layer without an ask log, or a damaged log, never gives one."""
        ask_open = getattr(getattr(self.files, "records", None), "ask_open", None)
        entry, why = ask_open(canon) if ask_open is not None else (None, "there is no ask log")
        if entry is None:
            raise Refused(Reason.PATH_POLICY, f"{canon.rpartition('/')[2]} was asked for in another server session and {why}; ask again with n3ds_probe_record")
        return entry

    @_scoped
    async def record_get(self, app: str, effect: Effect, file: str) -> dict[str, Any]:
        """Copy the recording ``file`` (a ``rec-`` of this session, or of an older one the ask log has open) from the card to ``probe/`` in the run folder, check it (magic
        ``MCPT``, size, CRC-32), then delete it from the card (SDL-A5). A copy that is missing, too big, bad or not saved deletes
        nothing. A delete that fails or has no time left is a transcript note only: the answer stays OK with ``deleted`` false."""
        manifest, folder, name, session, seq = self.record_target(app, file)
        path, proc8 = f"{folder}/{name}", mailbox_name(manifest)
        ask = self.ask_proof(path) if session != self.transport.session else None
        own = {"proc8": proc8, "session": session, "seq": seq}
        try:
            size = await self.files.probe_size(path, **own)
            if size is None:
                raise ProbeFailed(Reason.PROBE_NO_ANSWER, f"{name} is not on the card (the app has not finished the recording, or it was fetched already)")
            if size > SCRIPT_MAX_BYTES:
                raise ProbeFailed(Reason.PROBE_BAD_ANSWER, f"{name} is {size} bytes, more than any recording ({SCRIPT_MAX_BYTES}); nothing was deleted")
            data = bytes(await self.files.get_probe_answer(path, **own))
        except FileNotFoundError as exc:
            raise ProbeFailed(Reason.PROBE_NO_ANSWER, f"{name} is not on the card (the app has not finished the recording, or it was fetched already)") from exc
        except FilesFailed as exc:
            raise ProbeFailed(exc.reason, f"{name} could not be read: {exc.text}; nothing was deleted") from exc
        try:
            frames = check_record(data)
        except ValueError as exc:
            raise ProbeFailed(Reason.PROBE_BAD_ANSWER, f"{name} is not a good recording ({exc}); it stays on the card") from exc
        saved = self._save_record(name, data)
        data_out: dict[str, Any] = {"file": saved, "frames": frames, "bytes": len(data), "source": path}
        data_out["deleted"] = await self._delete_fetched(path, proc8, session, effect, ask)
        return data_out

    def _save_record(self, name: str, data: bytes) -> str:
        """``probe/<name>`` in the run folder, read back to the same length; ``ProbeFailed`` (nothing is deleted) when it cannot be kept."""
        info = self.run.current()
        if info is None or not Path(info.folder).is_dir():
            raise ProbeFailed(Reason.INTERNAL, f"there is no run folder to keep {name} in (n3ds_run_start first); it stays on the card")
        target = Path(info.folder) / "probe" / name
        try:
            write_new_file(target, data)  # the same bytes already kept: no write
        except FileExistsError as exc:
            raise ProbeFailed(Reason.PROBE_NAME_TAKEN, f"{name} already exists in the run folder with other bytes; it is never replaced, and the card copy stays") from exc
        except OSError as exc:
            raise ProbeFailed(Reason.INTERNAL, f"{name} could not be saved to the run folder ({type(exc).__name__}); it stays on the card") from exc
        return str(target)

    async def _delete_fetched(self, path: str, proc8: str, session: int, effect: Effect, ask: AskEntry | None = None) -> bool:
        """The tidy of a fetched ``rec-`` (SDL-A5): only with ``PROBE_DELETE_CAP_S`` and the slack left of the gate's time. Any
        ``Exception`` is a transcript note and False, never a change of the result; a cancel is not an Exception and propagates."""
        delete = getattr(self.files, "delete_probe_own", None)
        if delete is None:
            self._tidy_note({"event": "probe_tidy", "path": path, "phase": "skipped", "error": "the files layer has no delete method"})
            return False
        if effect.time_left_s() < PROBE_DELETE_CAP_S + PRE_MARKER_SLACK_S:
            self._tidy_note({"event": "probe_tidy", "path": path, "phase": "skipped", "error": "no time was left for the delete"})
            return False
        try:
            gone = bool(await (delete(path, proc8=proc8, session=session, cap_s=PROBE_DELETE_CAP_S) if ask is None else delete(path, proc8=proc8, session=session, cap_s=PROBE_DELETE_CAP_S, ask=ask)))
        except Exception as exc:  # noqa: BLE001 - a tidy never changes the call's result (plan section 1)
            self._tidy_note({"event": "probe_tidy", "path": path, "phase": "failed", "error": f"{type(exc).__name__}: {exc}"})
            return False
        if not gone:
            self._tidy_note({"event": "probe_tidy", "path": path, "phase": "skipped", "error": "the delete sent nothing or did not remove the file (stale route, link down or no record); it stays on the card"})
        return gone

    def _tidy_note(self, entry: dict[str, Any]) -> None:
        try:
            self.run.record(entry)
        except Exception:  # noqa: BLE001 - the note is the least important line there is
            LOG.warning("probe tidy note could not be written: %s", entry, exc_info=True)

    @_scoped
    async def ring(self, app: str, effect: Effect, kind: str = "frames", last: int = 600) -> dict[str, Any]:
        """cmd 10 or 11 (ABI 1.3): the last ``last`` entries of the frame hash ring or the touch log. The dump is read from the
        answer file, its CRC-32 checked, the drop rule applied; the entries go to ``frames.jsonl`` or ``touches.jsonl`` in the run
        folder. REFUSED ``probe_abi`` below ABI 1.3 (nothing sent); FAILED ``ring_hash_mismatch`` on a bad CRC-32."""
        if kind not in ("frames", "touches"):
            raise Refused(Reason.BAD_ARGUMENT, "kind is frames or touches")
        if isinstance(last, bool) or not isinstance(last, int) or not 1 <= last <= RING_MAX_LAST:
            raise Refused(Reason.BAD_ARGUMENT, f"last must be 1 to {RING_MAX_LAST}")
        cmd = CMD_DUMP_FRAMES if kind == "frames" else CMD_DUMP_TOUCHES
        try:
            _ctx, answer = await self._send(app, effect, cmd, arg=last, answer_bytes=dump_bytes(last, kind))
            dump = parse_ring_dump(answer.response.payload, kind)
        except RingMismatch as exc:
            raise ProbeFailed(Reason.RING_HASH_MISMATCH, str(exc)) from exc
        except ProbeDecodeError as exc:
            raise decode_failure(exc, f"the {kind} dump is unusable", abi_settled=True) from exc
        data = summarize(dump)
        data["dropped_in_dump"] = dump.dropped
        data["requested"] = last
        if kind == "touches":
            data["mapping"] = "identity: the distance is between the app's mapped point and the raw point (no manifest formula is read yet)"
        data["limits"] = "the ring shows the content and pacing of the buffers hashed; it does not see scan-out tearing"
        saved = self._save_ring(kind, dump)
        if saved:
            data["file"] = saved
        return data

    def _save_ring(self, kind: str, dump: Any) -> str:
        info = self.run.current()
        if info is None or not Path(info.folder).is_dir():
            return ""
        path = Path(info.folder) / "probe" / f"{kind}.jsonl"
        try:
            path.parent.mkdir(exist_ok=True)
            with path.open("w") as out:
                for e in dump.entries:
                    row = dataclasses.asdict(e)
                    if row_has_screens(e):  # by the row's own slot_mask, not by the flag at read time
                        row["note"] = TIMING_NOTE
                    out.write(json.dumps(row) + "\n")
        except OSError as exc:
            LOG.warning("cannot save the %s into the run folder: %s", kind, exc)
            return ""
        return str(path)

    @_scoped
    async def hash_screens(self, app: str, effect: Effect, on: bool) -> dict[str, Any]:
        """cmd 12 (ABI 1.3): the screen slots of the frame ring on or off. Answer ``{status, hash_flags}``."""
        _ctx, answer = await self._send(app, effect, CMD_HASH_SCREENS, arg=1 if on else 0)
        p = answer.response.payload
        if len(p) != 8:
            raise ProbeFailed(Reason.PROBE_BAD_ANSWER, f"the hash_screens answer is {len(p)} bytes, expected 8")
        status, flags = struct.unpack("<II", p)
        if status:
            raise ProbeFailed(Reason.PROBE_BAD_ANSWER, "the app has no frame ring (hash_screens UNSUPPORTED)")
        return {"screen_slots": "on" if flags & 1 else "off", "hash_flags": flags}

    @_scoped
    async def sound(self, app: str, effect: Effect, seconds: int, mode: str = "mono") -> tuple[StartAnswer, int, int]:
        """cmd 13 (ABI 1.4, mcp-336): start the sound tap for ``seconds`` (0 stops) in ``mode``. Returns the 28-byte start answer, the
        session and the seq, which name the chunk files (``snd-<session>-<seq>-<n>.bin``). REFUSED ``probe_abi`` below ABI 1.4
        (nothing sent) and ``bad_argument`` for a seconds or mode the wire refuses."""
        try:
            arg = pack_sound_arg(seconds, mode)
        except ValueError as exc:
            raise Refused(Reason.BAD_ARGUMENT, str(exc)) from exc
        _ctx, answer = await self._send(app, effect, CMD_SOUND, arg=arg, answer_bytes=SOUND_FILE_BYTES)
        try:
            started = parse_start_answer(answer.response.payload)
        except ValueError as exc:
            raise ProbeFailed(Reason.PROBE_BAD_ANSWER, f"the sound answer is unusable: {exc}") from exc
        return started, self.transport.session, answer.seq

    @_scoped
    async def sound_group(self, app: str, effect: Effect) -> bool | None:
        """n4 of SOUND-ASBUILT: whether the app's counter block carries the sound group (``v2_present`` bit 9), read from a ``state`` before any
        cmd 13 goes out. False when the group bit is clear or the minor is under 4; None when no counters could be read."""
        ctx = await self._context(self.manifest_of(app))
        payload, hello = await self._state(ctx, effect, tidy=True)
        pub = payload.pub if payload is not None else hello
        return None if pub is None else pub.counters.snd_state is not None

    @_scoped
    async def sound_counters(self, app: str, effect: Effect) -> tuple[int | None, int | None] | None:
        """R1 / R2 of SOUND-RECHECK: (``snd_chunks_dropped``, ``snd_seq_next``) of the app's sound group from one ``state``; None when no
        counters could be read or the group is absent. Read-only."""
        ctx = await self._context(self.manifest_of(app))
        payload, hello = await self._state(ctx, effect, tidy=True)
        pub = payload.pub if payload is not None else hello
        if pub is None or pub.counters.snd_state is None:
            return None
        return pub.counters.snd_chunks_dropped, pub.counters.snd_seq_next

    # ---- raw operations for the sitting script (tools/phase3_rig.py): public, so it touches no private member ----------
    def fit_bounds(self, app: str) -> tuple[float, float, bool] | None:
        """(lo, hi, crossed) of the clock fit of ``app``'s current pid, ppm-widened to now; None without a fit. No packet."""
        state = self._apps.get(self.manifest_of(app).name)
        bounds = None if state is None else state.link.fit.bounds(self.transport.now_ms())
        return None if bounds is None or state is None else (bounds[0], bounds[1], state.link.fit.crossed)

    @_scoped
    async def hello(self, app: str, effect: Effect) -> RawProbe:
        """One ``hello`` exchange (check_hush, osdata, folder stat, the hello) and what it returned."""
        manifest = self.manifest_of(app)
        self.check_hush(manifest)
        ctx = await self._context(manifest)
        pub = await self._hello(ctx, effect)
        return RawProbe(ctx.link.pid, ctx.link.nonce, pub.header, _raw_counters(pub.counters))

    @_scoped
    async def state(self, app: str, effect: Effect) -> RawProbe:
        """One ``state`` exchange (a hello first when there is no fit) and what it returned."""
        manifest = self.manifest_of(app)
        self.check_hush(manifest)
        ctx = await self._context(manifest)
        payload, hello = await self._state(ctx, effect)
        pub = payload.pub if payload is not None else hello
        assert pub is not None
        return RawProbe(ctx.link.pid, ctx.link.nonce, pub.header, _raw_counters(pub.counters))

    @_scoped
    async def reset(self, app: str, effect: Effect) -> RawProbe:
        """``counters`` with ``reset_max`` (a ``state`` then a ``reset``); the returned counters carry the epoch AFTER the reset."""
        manifest = self.manifest_of(app)
        self.check_hush(manifest)
        data = await self.counters(app, effect, reset_max=True)
        ctx = await self._context(manifest)
        header = ctx.state.header
        if header is None or "max_epoch_after_reset" not in data:
            raise ProbeFailed(Reason.PROBE_BAD_ANSWER, f"the reset did not complete: {data.get('reset', 'no answer')}")
        counters = {"frames": data["frames"], "frame_us_max": data["frame_us_max"], "max_epoch": data["max_epoch_after_reset"]}
        return RawProbe(ctx.link.pid, ctx.link.nonce, header, counters)

    @_scoped
    async def submit_raw(self, app: str, effect: Effect, *, stale_nonce: int | None = None, expired: bool = False) -> Answer:
        """PM8's hostile request (review B2): a ``state`` request whose record carries ``stale_nonce``, or whose marker carries an
        expiry that is already past on the app's clock. A hello comes first when there is no fit. The exchange is the normal one
        (same ``put_new``, same marking, the full ``E + S`` verdict). The expected end is FAILED ``PROBE_NO_ANSWER`` (the
        transport's); an ``Answer`` means the app acted on a request it must ignore. Only ever ``state``: never a hush,
        reset or frame."""
        if stale_nonce is None and not expired:
            raise Refused(Reason.BAD_ARGUMENT, "submit_raw needs a stale nonce or an expired request")
        manifest = self.manifest_of(app)
        self.check_hush(manifest)
        ctx = await self._context(manifest)
        await self._ensure_ready(ctx, effect, CMD_STATE)
        if ctx.state.clock_fault:
            raise ProbeFailed(Reason.PROBE_CLOCK, f"{ctx.state.clock_fault}; no request was sent")
        log_bytes = ctx.state.header.log_bytes if ctx.state.header else DEFAULT_LOG_BYTES
        return await self._exchange(
            ctx, effect, CMD_STATE, answer_bytes=STATE_FILE_BYTES + log_bytes, force_nonce=stale_nonce, force_exp_past=expired
        )  # fmt: skip

    # ---- proofs -------------------------------------------------------------------------------------------------
    def _fit_info(self, ctx: Ctx) -> dict[str, Any]:
        fit, now = ctx.link.fit, self.transport.now_ms()
        bounds = fit.bounds(now)
        return {"valid": fit.valid, "observations": fit.observations,
                "uncertainty_ms": None if bounds is None else round(max(0.0, bounds[1] - bounds[0]), 1)}  # fmt: skip

    def _hush_proof(self, ctx: Ctx, header: Header) -> dict[str, Any] | None:
        """The first status after a hush (PLAN 3.6): frozen counters, hush_count advanced by one, and the window the hush
        covered in server time: from ``hush_started_ms - lo`` to ``hush_until_ms - hi`` (widened by the ppm rule)."""
        rec = ctx.state.hush
        if rec is None or header.hush_count < rec.count_before:
            return None
        bounds = ctx.link.fit.bounds(self.transport.now_ms())
        if bounds is None or header.hushed:
            return None if bounds is None else {"hushed_now": True, "note": "the hush is still running; ask again after it ends"}
        lo, hi = bounds
        now_ms, wall = self.transport.now_ms(), self.time.wall()
        covered_from = header.hush_started_ms - lo
        covered_to = header.hush_until_ms - hi
        rec.proved = header.hush_count == rec.count_before + 1
        return {
            "polls_frozen": header.hush_polls_at_start == header.hush_polls_at_end,
            "fs_calls_frozen": header.hush_fs_calls_at_start == header.hush_fs_calls_at_end,
            "hush_count_advanced_by_one": header.hush_count == rec.count_before + 1,
            "covered_server_wall": [round(wall + (covered_from - now_ms) / 1000.0, 3), round(wall + (covered_to - now_ms) / 1000.0, 3)],
            "covered_server_ms": [round(covered_from, 1), round(covered_to, 1)],
            "hush_started_ms": header.hush_started_ms,
            "hush_until_ms": header.hush_until_ms,
        }


# ---------------------------------------------------------------------------------- result shaping
def summarise_header(header: Header) -> dict[str, Any]:
    """The status fields of a header."""
    return {
        "abi": f"{header.abi_major}.{header.abi_minor}",
        "build_id": header.build_id,
        "proc8": header.proc8,
        "boot_nonce": f"{header.boot_nonce:08x}",
        "state": [name for name, bit in STATE_BITS.items() if header.state >> bit & 1],
        "poll_ms": header.poll_ms,
        "uptime_ms": header.uptime_ms,
        "polls": header.polls,
        "poll_errors": header.poll_errors,
        "poll_us_max": header.poll_us_max,
        "poll_wall_ms_total": header.poll_wall_ms_total,
        "fs_calls": header.fs_calls,
        "last_request": {"session": f"{header.req_session:08x}", "seq": header.req_seq, "result": header.req_result},
        "rejected": header.req_rejected,
        "expired": header.req_expired,
        "superseded": header.req_superseded,
        "names_overflow": header.names_overflow,
        "foreign_files": header.foreign_files,
        "hush_count": header.hush_count,
        "hush_until_ms": header.hush_until_ms,
        "hush_started_ms": header.hush_started_ms,
        "clock_epoch": header.clock_epoch,
        "chunk_us_max": header.chunk_us_max,
        "op_us_max": header.op_us_max,
        "frame_copy_us_max": header.frame_copy_us_max,
        "answers_skipped": header.answers_skipped,
    }


_V2_KEYS = ("idle_ticks", "idle_since_ticks", "idle_until_ticks", "mem_free", "linear_free", "vram_free", "heap_high_water", "ndsp_queued",
            "ndsp_late", "ndsp_dry", "ndsp_peak_last", "ndsp_peak_max", "gpu_us_last", "gpu_us_max", "gpu_hang_count",
            "gpu_hang_frame", "clock_mode", "l2_on", "core2_claimed", "step_seq", "step_name", "selftest")  # fmt: skip


def _idle_permille(counters: Counters, uptime_ms: int) -> tuple[int | None, ...] | None:
    """Each core's idle share of the counting window, in permille. ``idle_since_ticks`` is ticks since the probe started, so
    the window is the uptime of the snapshot (in ticks) minus it. After a stop (ABI 1.2: ``idle_until_ticks`` nonzero) the window
    ends at the stop, not at the snapshot. ``None`` when idle is not reported or the window is empty."""
    if counters.idle_ticks is None or counters.idle_since_ticks is None:
        return None
    end = counters.idle_until_ticks or int(uptime_ms * TICKS_PER_MS)
    window = end - counters.idle_since_ticks
    if window <= 0:
        return None
    return tuple(min(1000, round(1000 * t / window)) for t in counters.idle_ticks)


LID_SLEEP_HELD = 0x40  # ovr_state: the app is held asleep by a closed lid now (MCPPROBE_OVR_ST_LID_SLEEP)
SCRIPT_PLAYING = 0x80  # overrides_active: a script is playing (the override mask uses bits 0 to 6, lid 0x100, headset 0x200, a fed microphone 0x400, a fed camera 0x800)


def overrides_active(counters: Counters) -> int | None:
    """The app's published override mask, plus ``SCRIPT_PLAYING`` while a script plays; None when the app publishes none
    (a minor below 2, or no cmd 6 to 9 ever ran in it)."""
    if counters.ovr_mask is None or counters.ovr_state is None:
        return None
    return counters.ovr_mask | (SCRIPT_PLAYING if counters.ovr_state & 2 else 0)


def _v2_summary(counters: Counters, uptime_ms: int) -> dict[str, Any]:
    """The ABI 1.1 fields: every key is present, ``None`` when the app is older or the group is not reported."""
    out: dict[str, Any] = {k: getattr(counters, k) for k in _V2_KEYS}
    if counters.step_seq is not None and counters.step_seq % 2 == 1:
        out["step_name"] = None  # the name is being written (O7); a reader retries
    permille = _idle_permille(counters, uptime_ms)
    out["idle_permille"] = permille
    if permille is not None:
        out["idle_window"] = "stopped" if counters.idle_until_ticks else "running"
        out["idle_note"] = (
            "idle_permille is the idle ticks over the window from idle_since_ticks to "
            + ("the stop" if counters.idle_until_ticks else "this snapshot")
            + "; a suspend (sleep) inside the window stops the idle counters but not the window, so it reads low"
        )
    return out


def summarise_counters(counters: Counters, header: Header, pub_uptime_ms: int | None = None) -> dict[str, Any]:
    """The counters fields (the max is always reported with its epoch). ``pub_uptime_ms`` is the snapshot's own clock, the
    end of the idle window; the header's uptime is the fallback."""
    ticks = max(header.uptime_ms, 1) * TICKS_PER_MS
    return {
        "frames": counters.frames,
        "frame_us_last": counters.frame_us_last,
        "frame_us_max": counters.frame_us_max,
        "max_epoch": counters.max_epoch,
        "hist_ms": dict(zip(HIST_LABELS, counters.hist, strict=True)),
        "counters": {name: value for name, value in counters.counters},
        "spans": [
            {"name": s.name, "count": s.count, "max_us": s.max_us, "busy_pct": round(100.0 * s.busy_ticks / ticks, 2)}
            for s in counters.spans
        ],
        "uptime_ms": header.uptime_ms,
        **_v2_summary(counters, pub_uptime_ms if pub_uptime_ms is not None else header.uptime_ms),
    }  # fmt: skip
