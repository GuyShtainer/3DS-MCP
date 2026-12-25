"""The files transport (PLAN 3.2-3.4, 3.7): one request/answer exchange with the app through the probe folder.

The sequence of one exchange: ``req-<s>-<q>.bin`` (``put_new``, an inert file until its marker exists) -> the pre-marker
budget check -> the expiry ``E = t_go + P + W`` -> the marker ``go-<s>-<q>-<exp>-<crc>`` (``put_new``; from its open packet
on the gate's pending-effect marking is set) -> the verdict: poll ``rsp-<s>-<q>.bin`` until server time ``E + S``, one
final stat, a late answer is read normally. EVERY exit after the marker's open packet goes through that verdict
(review 2 B2); only a verdict that cannot be finished is UNKNOWN. Nothing else in the folder is ever opened.

Time is a :class:`Timebase` (monotonic seconds, wall seconds, an async sleep) so the whole exchange runs on virtual
time in the tests. All durations inside are milliseconds (floats) unless a name ends in ``_s``.
"""

from __future__ import annotations

import logging
import math
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import anyio

from threeds_mcp.appprobe.abi import REASON_BAD_REQUEST, ProbeDecodeError
from threeds_mcp.appprobe.clock import ClockFit
from threeds_mcp.appprobe.request import (
    CMD_FEED,
    CMD_HELLO,
    CMD_NAMES,
    CMD_RECORD,
    CMD_SCRIPT,
    CMD_STATE,
    Response,
    decode_response,
    encode_request,
    marker_name,
    record_name,
    request_name,
    response_name,
    mic_name,
    cam_name,
    FEED_CAM,
    FEED_KIND_SHIFT,
    script_name,
)
from threeds_mcp.files.service import FilesFailed, ProbeNameTaken
from threeds_mcp.run import RecordError
from threeds_mcp.server.facade import CalibrationFacade
from threeds_mcp.server.results import Reason, Refused, Unknown

LOG = logging.getLogger(__name__)
MARKER_BODY = b"\0\0\0\0"  # a marker's content is unused (4 bytes)
SMALL_B = 4096  # a get of at most this many bytes is one small transfer (T(b) = probe_put_s)
HOSTILE_PAST_MS = 60_000  # a forced-past expiry lies this far behind the app clock's lower bound (PM8, H12)
U32 = 1 << 32
PRE_MARKER_SLACK_S = 2.0  # the gate's remaining time must cover the verdict from the marker's send plus this
TIDY_CAP_S = 5.0  # the most one tidy delete may take (the files layer caps it again, SDL-A2)
TIDY_MAX_PER_CALL = 2  # deletes one answer may start
TIDY_MAX_ATTEMPTS = 3  # failed attempts after which a carried scr- is given up (a transcript line says so)


class Timebase(Protocol):
    """Monotonic seconds, wall seconds and an async sleep (virtual in tests)."""

    def mono(self) -> float: ...
    def wall(self) -> float: ...
    async def sleep(self, seconds: float) -> None: ...


class RealTime:
    """The real clocks."""

    def mono(self) -> float:
        return time.monotonic()

    def wall(self) -> float:
        return time.time()

    async def sleep(self, seconds: float) -> None:
        await anyio.sleep(seconds)


class NeedHello(Exception):
    """The expiry came out as exactly 0 (the u32 probe clock wrapped): nothing was sent; a fresh hello moves it."""


def _proc8(link: AppLink) -> str:
    """The probe folder's name: the last segment of ``link.folder`` (``sdmc:/3ds-mcp/probe/<proc8>``)."""
    return link.folder.rsplit("/", 1)[-1]


def decode_failure(exc: ProbeDecodeError, what: str, *, abi_settled: bool = False) -> Exception:
    """The tool-level exception for a decoder error: REFUSED (``PROBE_ABI``), UNKNOWN + latch (a hush that cannot be
    read) or FAILED (``PROBE_BAD_ANSWER``, ``PROBE_TORN``). ``PROBE_BAD_REQUEST`` is a fake-app reason and never
    reaches a tool result. ``abi_settled`` is True for every answer but a hello's: the hello of this nonce settled the
    ABI, and a marker has been written by now, so a header that disagrees is a bad answer, not a REFUSED (review m6)."""
    if exc.reason == REASON_BAD_REQUEST:
        raise AssertionError(f"PROBE_BAD_REQUEST reached a tool result ({what}: {exc.text})")
    reason = Reason[exc.reason]
    text = f"{what}: {exc.text}"
    if abi_settled and reason is Reason.PROBE_ABI:
        return ProbeFailed(Reason.PROBE_BAD_ANSWER, f"{text} (the ABI was settled by the hello of this boot)")
    if exc.result_class == "REFUSED":
        return Refused(reason, text)
    if exc.result_class == "UNKNOWN":
        return Unknown(reason, f"{text}; a hush may be set and its end is unknown")
    return ProbeFailed(reason, text)


class ProbeFailed(Exception):
    """A FAILED result: something was sent (or looked at) and the state is known. ``data`` rides into the reply."""

    def __init__(self, reason: Reason, text: str, **data: Any) -> None:
        super().__init__(f"{reason.value}: {text}")
        self.reason = reason
        self.text = text
        self.data = data


@dataclass(frozen=True)
class Effect:
    """The gate's pending-effect marking, as the transport sees it (``GateSession.mark_effect_pending`` and its clear).

    ``time_left_s`` is the gate's remaining time for this call. ``mark`` is called from a worker thread (it must only
    set state)."""

    mark: Callable[[str], None]
    clear: Callable[[], None]
    time_left_s: Callable[[], float]


@dataclass(frozen=True)
class Timing:
    """The ``probe_*`` calibration at one moment (PLAN 8.1) and the deadline formula of PLAN 5."""

    answer_ms: float
    frame_answer_ms: float
    check_ms: float
    put_s: float
    chunk_ms: float
    op_ms: float
    margin_ms: float
    ppm: float
    throughput_bps: float

    @classmethod
    def of(cls, cal: CalibrationFacade) -> Timing:
        """Read the parameters from the calibration."""
        return cls(
            cal.param("probe_answer_ms"), cal.param("probe_frame_answer_ms"), cal.param("probe_check_ms"),
            cal.param("probe_put_s"), cal.param("probe_chunk_ms"), cal.param("probe_op_ms"),
            cal.param("probe_clock_margin_ms"), cal.param("probe_clock_ppm"), cal.param("vfile_throughput_bps"),
        )  # fmt: skip

    @property
    def settle_ms(self) -> float:
        """S = ``probe_chunk_ms + probe_op_ms + probe_clock_margin_ms``: bounds an operation that started before E."""
        return self.chunk_ms + self.op_ms + self.margin_ms

    def transfer_s(self, nbytes: int) -> float:
        """T(b): ``probe_put_s`` for a small get, else whole 30 s transfers at the calibrated throughput."""
        if nbytes <= SMALL_B:
            return self.put_s
        return math.ceil(nbytes / (30.0 * max(self.throughput_bps, 1.0))) * 30.0

    def bracket_s(self, window_ms: float, nbytes: int) -> float:
        """From the marker's send: its put P + the window W + S + the final stat F (= P) + the worst late read T(b)."""
        return self.put_s + window_ms / 1000.0 + self.settle_ms / 1000.0 + self.put_s + self.transfer_s(nbytes)

    def request_part_s(self, window_ms: float, nbytes: int) -> float:
        """R(W, b) = P (the ``req-`` put) + the bracket."""
        return self.put_s + self.bracket_s(window_ms, nbytes)

    def window_ms(self, cmd: int) -> float:
        """W of a command: ``probe_frame_answer_ms`` for a frame (cmd 2), else ``probe_answer_ms``."""
        return self.frame_answer_ms if cmd == 2 else self.answer_ms


@dataclass
class AppLink:
    """What the transport needs to know about one app in one pid: its folder, boot nonce, clock fit, session state."""

    name: str
    folder: str
    pid: int
    fit: ClockFit
    nonce: int | None = None
    hello_session: int | None = None  # the session of the last hello the app answered: it is the app's current session


@dataclass(frozen=True)
class Answer:
    """A checked answer: the response, the server times that bracket the app's sampling, the sequence number."""

    response: Response
    t_go_ms: float
    t_seen_ms: float
    seq: int
    bytes_read: int = 0
    exp: int = 0  # the marker's ``<exp>`` (0 for a hello): what a hush answer's end is checked against (review m3)


@dataclass
class _Marker:
    sent: bool = False
    confirmed: bool = False
    detail: str = ""
    record_error: RecordError | None = None  # the transcript line of the marker's put_new failed (re-raised after the verdict)


def upload_name(cmd: int, arg: int, session: int, seq: int) -> str:
    """The name of the file a ``script`` or ``feed`` request names; a feed's kind is in its argument."""
    if cmd == CMD_SCRIPT:
        return script_name(session, seq)
    assert cmd == CMD_FEED, cmd  # noqa: S101 - no other command carries a file
    return (cam_name if arg >> FEED_KIND_SHIFT == FEED_CAM else mic_name)(session, seq)

NO_ANSWER_TEXT = {
    "hello": "no answer to the hello",
    "state": "no answer by E + S and after the final stat; a .tmp and an orphan rsp-<s>-<q>.bin may still appear in the "
    "probe folder, the app's next clean-up removes them; no app state changes",
    "frame": "no answer by E + S and after the final stat; a .tmp and an orphan rsp-<s>-<q>.bin may still appear in the "
    "probe folder, the app's next clean-up removes them; no app state changes",
    "hush": "no answer; no hush is known; probe tools stay refused until {until} in case it starts late",
    "reset": "no answer; a reset may still happen late; the next counters show it by max_epoch",
    "idle": "no answer; the idle counting may or may not have started or stopped: the next counters show it by idle_since_ticks",
    "override": "no answer; the override may still be applied late: read the app's behaviour, or send override_clear",
    "override_clear": "no answer; the overrides may still be cleared late; send override_clear again to be sure",
    "script": "no answer; the script may still start late; send override_clear to stop it",
    "record": "no answer; a recording may still start late and write a rec- file",
    "feed": "no answer; the feed may still be armed late; send override_clear to stop it",
    "dump_frames": "no answer; ask again (a late answer file is removed by the app's clean-up); a script's freeze may have ended",
    "dump_touches": "no answer; the dump only reads: ask again (a late answer file is removed by the app's clean-up)",
    "hash_screens": "no answer; the screen slots may or may not have changed: the next counters show hash_flags",
}


class FilesTransport:
    """The exchange machine. ``files`` is the ``SdFiles`` (or a fake with the same five methods)."""

    def __init__(self, files: Any, cal: CalibrationFacade, clock: Timebase, *, session: int | None = None) -> None:
        self.files, self._cal, self._time = files, cal, clock
        self._session = session or secrets.randbelow(0xFFFFFFFF) + 1
        self._seq = 0
        self.packets_marked = 0  # how many markers had their open packet sent (tests)
        self.note: Callable[[dict[str, Any]], None] | None = None  # the transcript line writer for a tidy's failure note (the service sets it)
        self._tidy_failures: dict[tuple[str, int, int], int] = {}  # failed delete attempts per carried key (dropped after TIDY_MAX_ATTEMPTS)
        self._carried: dict[tuple[str, int, int], str] = {}  # (folder, session, seq) -> name of the uploaded files this process carried to a verdict, oldest first
        self.writes = 0  # request and marker files this transport got onto the card, ever; a call that saw it grow has WRITTEN (review M1)

    # ---- session, time -----------------------------------------------------------------------------
    @property
    def session(self) -> int:
        """The server's session id: random, nonzero, new per server start and renewed after a taken name."""
        return self._session

    def renew_session(self) -> int:
        """A new session (after PROBE_NAME_TAKEN); the next call must send a hello first."""
        self._session = secrets.randbelow(0xFFFFFFFF) + 1
        self._seq = 0
        self._carried.clear()  # the old session's uploads are never tidied (the fence names the current session only): do not keep them (A4-8)
        self._tidy_failures.clear()
        return self._session

    def now_ms(self) -> float:
        """Server monotonic milliseconds."""
        return self._time.mono() * 1000.0

    def timing(self) -> Timing:
        """The calibration now."""
        return Timing.of(self._cal)

    # ---- the exchange ------------------------------------------------------------------------------
    async def exchange(
        self, link: AppLink, cmd: int, *, effect: Effect, answer_bytes: int, window_ms: float | None = None,
        screen: int = 0, eye: int = 0, arg: int = 0, no_answer_extra: str = "",
        before_marker: Callable[[float], None] | None = None, force_nonce: int | None = None, force_exp_past: bool = False,
        fields: bytes = b"", upload: bytes | None = None, tidy: bool = False,
    ) -> Answer:  # fmt: skip
        """One request and its answer, or an exception: ``Refused`` (a taken ``req-`` name), ``ProbeFailed``,
        ``Unknown`` (a hello without an answer; a verdict that could not be finished; a files-layer UNKNOWN).

        ``before_marker(E_server_ms)`` runs after the ``req-`` put and the pre-marker budget check, with the REAL
        expiry ``E = t_go + P + W``, and before the marker's first packet (review B1). A ``hush`` uses it to extend its
        precautionary window to the real ``E``; if it raises (``ProbeFailed``) nothing live was sent.

        ``force_nonce`` and ``force_exp_past`` make a HOSTILE request (PM8, review B2): the record carries that stale boot
        nonce, or the marker carries an expiry that is already past on the app's clock. They are restricted to the
        ``state`` command (never a hush, reset or frame: even a probe bug that acts on one changes no state) and change
        nothing else: the same ``put_new`` for both names, the same marker marking, the same ``E + S`` verdict. The
        expected end is FAILED ``PROBE_NO_ANSWER``; an answer would be a defect of the app (H10, H12).

        ``fields`` is cmd 6's 28-byte block. ``upload`` is the file a request names (a ``script``'s ``scr-<s>-<q>.bin``, a
        ``feed``'s ``mic-<s>-<q>.bin`` or ``cam-<s>-<q>.bin``): it is put BEFORE the request (inert until the marker, like the request), so a request never names a file that is not there.

        ``tidy`` (a ``state`` answer only: status, log, counters without a reset) deletes up to two finished uploaded files of
        this process AFTER the answer is built (SDL-A3, plan A.3 S3): see :meth:`_tidy`. It never changes the call's result."""
        timing = self.timing()
        window = timing.window_ms(cmd) if window_ms is None else window_ms
        name = CMD_NAMES[cmd]
        hostile = force_nonce is not None or force_exp_past
        if hostile:
            if cmd != CMD_STATE:
                raise Refused(Reason.BAD_ARGUMENT, f"a hostile request is only ever a state request, not a {name}; nothing was sent")
            if force_nonce is not None and (not 0 < force_nonce < U32 or force_nonce == link.nonce):
                raise Refused(Reason.BAD_ARGUMENT, "a stale nonce must be nonzero and differ from the app's current boot nonce; nothing was sent")
        if cmd != CMD_HELLO and (link.nonce is None or not link.fit.valid):
            raise ProbeFailed(Reason.INTERNAL, "no boot nonce or clock fit for a non-hello request (a hello comes first); nothing was sent")
        self._seq += 1
        seq, session = self._seq, self._session
        if cmd != CMD_HELLO and link.fit.expiry(self.now_ms() + (2 * timing.put_s) * 1000.0 + window, self.now_ms()) == 0:
            raise NeedHello  # the masked expiry is 0 (checked before anything is written; the real one is checked again below)
        record_nonce = force_nonce if force_nonce is not None else link.nonce
        request = encode_request(cmd, nonce=0 if cmd == CMD_HELLO else record_nonce, session=session, seq=seq,
                                 arg=arg, screen=screen, eye=eye, fields=fields)  # fmt: skip
        if cmd == CMD_RECORD:
            self._ask_fence(link, session, seq)  # before any packet of this request: the ``rec-`` the app will write is then ours to delete (SDL-A5)
        sent = None if upload is None else upload_name(cmd, arg, session, seq)
        if upload is not None:
            await self._put_upload(link, sent, upload, session, seq, timing)
        try:
            await self._put_request(link, request, session, seq, timing)
        except ProbeFailed:
            self._carry(link, sent, session, seq)  # the request put failed: its scr- is inert and finished
            raise
        bracket = timing.bracket_s(window, answer_bytes)
        left = effect.time_left_s()
        if left < bracket + PRE_MARKER_SLACK_S:
            self._carry(link, sent, session, seq)  # nothing live was sent: the scr- stays inert
            raise ProbeFailed(
                Reason.DEADLINE,
                f"nothing live: only an inert req- was written ({name}); the gate has {left:.1f} s left and the verdict "
                f"from the marker's send needs {bracket + PRE_MARKER_SLACK_S:.1f} s",
            )  # fmt: skip
        t_go = self.now_ms()
        expiry_ms = t_go + timing.put_s * 1000.0 + window  # E = t_go + P + W
        if force_exp_past:
            lo = link.fit.bounds(t_go)[0]  # type: ignore[index]  # the fit is valid (checked above)
            exp = (math.floor(t_go + lo) - HOSTILE_PAST_MS) % U32 or U32 - 1  # nonzero, within 2**31 behind the app clock: the core reads it as past
        else:
            exp = 0 if cmd == CMD_HELLO else link.fit.expiry(expiry_ms, t_go)
        if exp == 0 and cmd != CMD_HELLO:
            link.fit.reset()
            self._carry(link, sent, session, seq)
            raise ProbeFailed(Reason.DEADLINE, f"nothing live: only an inert req- was written ({name}); the probe-clock expiry fell on 0, a fresh hello comes next")
        if before_marker is not None:
            before_marker(expiry_ms)  # synchronous and instant: the server time of t_go stays the one E was computed from
        marker = await self._put_marker(link, session, seq, marker_name(request, exp), timing, effect, name, expiry_ms)
        # From the marker's open packet on, every exit goes through the verdict.
        final_at = expiry_ms + timing.settle_ms
        try:
            data, t_seen, stat_error = await self._verdict(link, session, seq, final_at, timing, answer_bytes)
        except ProbeFailed as failed:
            effect.clear()  # the verdict was reached (an answer exists but cannot be read); a cancel never comes here
            if marker.record_error is not None:
                raise marker.record_error from failed  # the missing transcript line wins: the gate latches it (m2, RECHECK Rm2)
            raise
        effect.clear()
        self._carry(link, sent, session, seq)  # a verdict was reached: the app is done with this request
        if marker.record_error is not None:
            raise marker.record_error  # the verdict is reached and the mark is clear; the gate latches the missing transcript line (m2)
        if data is None:
            self._no_answer(link, cmd, name, marker, stat_error, no_answer_extra)
        try:
            response = decode_response(data, cmd=cmd, session=session, seq=seq, nonce=None if cmd == CMD_HELLO else link.nonce)
        except ProbeDecodeError as exc:
            raise decode_failure(exc, f"the {name} answer is unusable", abi_settled=cmd != CMD_HELLO) from exc
        answer = Answer(response, t_go, t_seen if t_seen is not None else self.now_ms(), seq, len(data), exp)
        if tidy and cmd == CMD_STATE and not hostile:
            await self._tidy(link, effect, current_seq=seq)
        return answer

    async def upload_room(self, kind: str) -> int | None:
        """The most one uploaded ``kind`` file may hold on the route the next upload takes; None when the files layer does not say."""
        room = getattr(self.files, "put_new_room", None)
        return None if room is None else int(await room(kind))

    # ---- the tidy of finished scr- files (SDL-A3, plan A.3 S3) -----------------------------------------------------
    def _carry(self, link: AppLink, name: str | None, session: int, seq: int) -> None:
        """Remember an uploaded file this process put and carried to a verdict (or to a failure before its marker)."""
        if name is not None:
            self._carried[(link.folder, session, seq)] = name

    async def _tidy(self, link: AppLink, effect: Effect, *, current_seq: int) -> None:
        """Delete at most ``TIDY_MAX_PER_CALL`` finished uploaded files of this folder and the CURRENT session, oldest first.

        Called only after a ``state`` answer was built, so no call that can still end REFUSED gets here. A delete starts only
        with ``TIDY_CAP_S + PRE_MARKER_SLACK_S`` of the gate's time left, so a slow delete cannot move the deadline. A failure
        is a transcript note and nothing else: no kind change, no latch. Only ``Exception`` is caught, never a cancel. The
        files layer writes the ``deleting`` line before its packet and the ``removed`` line after it."""
        delete = getattr(self.files, "delete_probe_own", None)
        records = getattr(self.files, "records", None)
        probe_entry = getattr(records, "probe_entry", None)
        if delete is None or probe_entry is None:
            return
        started = 0
        for key in list(self._carried):
            folder, session, seq = key
            if started >= TIDY_MAX_PER_CALL:
                break
            if folder != link.folder or session != self._session or seq == current_seq:
                continue
            name = self._carried[key]
            path = f"{folder}/{name}"
            if probe_entry(path) is None:
                del self._carried[key]  # no put line (or already removed): there is nothing to delete
                continue
            if effect.time_left_s() < TIDY_CAP_S + PRE_MARKER_SLACK_S:
                break
            started += 1
            try:
                gone = await delete(path, proc8=_proc8(link), session=session, cap_s=TIDY_CAP_S)
            except Exception as exc:  # noqa: BLE001 - a tidy never changes the call's result (plan section 1); a cancel is not an Exception
                self._tidy_note({"event": "probe_tidy", "path": path, "phase": "failed", "error": f"{type(exc).__name__}: {exc}"})
                del self._carried[key]
                if isinstance(exc, FilesFailed):
                    tries = self._tidy_failures.get(key, 0) + 1
                    if tries < TIDY_MAX_ATTEMPTS:
                        self._tidy_failures[key] = tries
                        self._carried[key] = name  # a failure to settle is asked again later, at the back of the line
                    else:
                        self._tidy_failures.pop(key, None)
                        self._tidy_note({"event": "probe_tidy", "path": path, "phase": "given_up", "attempts": tries})
                break  # one failure ends this call's tidy: the link may be lost, and a second delete must not start on it (A4-1)
            if gone:
                del self._carried[key]
                self._tidy_failures.pop(key, None)

    def _ask_fence(self, link: AppLink, session: int, seq: int) -> None:
        """The ``own_probe`` line ``asked`` for the ``rec-<session>-<seq>.bin`` a ``record`` request makes the app write. A files layer
        without records (a test stand-in) has no fence; a line that cannot be written is logged and the recording is then never
        deleted (safe), and the request goes on."""
        records = getattr(self.files, "records", None)
        probe_asked = getattr(records, "probe_asked", None)
        if probe_asked is None:
            return
        path = f"{link.folder}/{record_name(session, seq)}"
        try:
            probe_asked(path)
        except Exception:  # noqa: BLE001 - the fence is best effort; a missing line only means "never deleted"
            LOG.warning("own_probe asked line for %s could not be written", path, exc_info=True)

    def _tidy_note(self, entry: dict[str, Any]) -> None:
        """The failure note of a tidy: best effort, a transcript that cannot be written is logged and nothing else."""
        if self.note is None:
            LOG.warning("probe tidy: %s", entry)
            return
        try:
            self.note(entry)
        except Exception:  # noqa: BLE001 - the note is the least important line there is
            LOG.warning("probe tidy note could not be written: %s", entry, exc_info=True)

    async def _put_upload(self, link: AppLink, name: str, data: bytes, session: int, seq: int, timing: Timing) -> None:
        path = f"{link.folder}/{name}"
        try:
            await self.files.put_new(path, data, time_cap_s=timing.transfer_s(2 * len(data)), session=session, seq=seq, proc8=_proc8(link))
            self.writes += 1
        except ProbeNameTaken:
            self.renew_session()
            raise Refused(Reason.PROBE_NAME_TAKEN, f"{path} already exists; the session was renewed, call again") from None
        except FilesFailed as exc:
            raise ProbeFailed(exc.reason, f"{exc.text}; at most an inert {name[:4]} exists (the name is never reused)") from exc

    async def _put_request(self, link: AppLink, request: bytes, session: int, seq: int, timing: Timing) -> None:
        path = f"{link.folder}/{request_name(session, seq)}"
        try:
            await self.files.put_new(path, request, time_cap_s=timing.put_s, session=session, seq=seq, proc8=_proc8(link))
            self.writes += 1
        except ProbeNameTaken:
            self.renew_session()
            raise Refused(Reason.PROBE_NAME_TAKEN, f"{path} already exists; the session was renewed, call again") from None
        except FilesFailed as exc:
            raise ProbeFailed(exc.reason, f"{exc.text}; at most an inert req- exists (the name is never reused)") from exc

    async def _put_marker(
        self, link: AppLink, session: int, seq: int, marker: str, timing: Timing, effect: Effect, name: str, expiry_ms: float
    ) -> _Marker:  # fmt: skip
        """Create the marker. Returns what is known about it; raises only for failures BEFORE its open packet."""
        state = _Marker()

        def on_sent() -> None:
            state.sent = True
            self.writes += 1
            left_s = max(0.0, (expiry_ms - self.now_ms()) / 1000.0)
            effect.mark(
                f"the verdict wait for the {name} could not be finished; the marker may exist and the app may act on it "
                f"until about {left_s:.0f} s from the marker's send"
            )  # fmt: skip

        path = f"{link.folder}/{marker}"
        try:
            await self.files.put_new(path, MARKER_BODY, time_cap_s=timing.put_s, on_sent=on_sent, session=session, seq=seq, proc8=_proc8(link))
        except ProbeNameTaken:
            # A marker with this request's CRC exists: the app WILL pair it with the request (PLAN 3.2): the verdict.
            if not state.sent:
                on_sent()
            state.confirmed, state.detail = True, "the marker name was already taken"
            return state
        except (FilesFailed, Unknown, Refused) as exc:
            if not state.sent:
                if isinstance(exc, Unknown):
                    raise
                reason = exc.reason
                raise ProbeFailed(reason, f"{exc.text}; only an inert req- was written, no marker") from exc
            state.confirmed = bool(getattr(exc, "open_confirmed", False))
            state.detail = f"{type(exc).__name__}: {getattr(exc, 'text', exc)}"
            return state
        except RecordError as exc:
            # put_new's `finally` could not write its transcript line (m2). Before the packet that is the gate's to latch
            # at once; after it the verdict must still run, and the failure is raised once the mark is clear.
            if not state.sent:
                raise
            state.record_error = exc
            state.detail = f"RecordError: {exc}"
            return state
        except Exception as exc:  # noqa: BLE001 - anything after the packet is sent goes to the verdict
            if not state.sent:
                raise
            state.detail = f"{type(exc).__name__}: {exc}"
            return state
        state.confirmed = True
        self.packets_marked += 1
        return state

    # ---- the verdict -------------------------------------------------------------------------------
    async def _verdict(self, link: AppLink, session: int, seq: int, final_at_ms: float, timing: Timing, expected: int) -> tuple[bytes | None, float | None, Exception | None]:
        """Poll for the answer until ``E + S``, make the final stat after that time, read a late answer normally.

        Returns (answer bytes | None, server ms when it was seen, the final stat's error | None)."""
        path = f"{link.folder}/{response_name(session, seq)}"
        own = {"proc8": _proc8(link), "session": session, "seq": seq}
        while self.now_ms() < final_at_ms:
            await self._time.sleep(min(timing.check_ms, max(final_at_ms - self.now_ms(), 1.0)) / 1000.0)
            if self.now_ms() >= final_at_ms:
                break
            if await self._present(path, timing):
                seen = self.now_ms()  # the stat that saw the file, not the end of a (possibly long) read (review m8)
                return await self._read(path, expected, own), seen, None
        try:
            present = await self.files.exists(path, time_cap_s=timing.put_s)  # on a fresh connection after a transport error (the files layer reconnects)
        except Exception as exc:  # noqa: BLE001 - a failed final stat is a verdict input, not a crash
            return None, None, exc
        if not present:
            return None, None, None
        seen = self.now_ms()
        return await self._read(path, expected, own), seen, None

    async def _present(self, path: str, timing: Timing) -> bool:
        try:
            return bool(await self.files.exists(path, time_cap_s=timing.put_s))  # capped at F = probe_put_s (m3)
        except Exception as exc:  # noqa: BLE001 - a failed poll is retried; the final stat decides
            LOG.debug("probe poll stat failed: %r", exc)
            return False

    async def _read(self, path: str, expected: int, own: dict[str, Any]) -> bytes:
        """Read the whole answer file with NO separate size stat (it is not in T(b), review m15): one ``get`` when the
        expected size fits the transfer cap (that get stats and refuses a bigger file itself), else whole-cap ranged
        transfers until one comes back short."""
        try:
            cap = int(self.files.cap_bytes)
            if expected <= cap:
                return bytes(await self.files.get_probe_answer(path, **own))
            out = bytearray()
            while True:
                piece = bytes(await self.files.get_probe_answer(path, offset=len(out), count=cap, **own))
                out += piece
                if len(piece) < cap:
                    return bytes(out)
        except (FilesFailed, FileNotFoundError, OSError, Refused) as exc:
            text = getattr(exc, "text", None) or str(exc)
            raise ProbeFailed(Reason.PROBE_BAD_ANSWER, f"the answer file exists but could not be read ({type(exc).__name__}: {text})") from exc

    def _no_answer(self, link: AppLink, cmd: int, name: str, marker: _Marker, stat_error: Exception | None, extra: str) -> None:
        """No answer was found. Hello and an unfinished verdict are UNKNOWN; the rest is FAILED NO_ANSWER."""
        link.fit.reset()  # a NO_ANSWER drops the fit: the next call's hello builds a new one
        if stat_error is not None and not marker.confirmed:
            raise Unknown(
                Reason.PROBE_MARKER_UNSURE,
                f"the verdict wait for the {name} could not be finished (the final stat failed: {stat_error!r}); the marker "
                f"may exist and the app may act on it until its expiry",
            )  # fmt: skip
        if cmd == CMD_HELLO:
            why = f" (the final stat failed: {stat_error!r})" if stat_error else ""
            raise Unknown(Reason.PROBE_HELLO_UNANSWERED, f"the hello got no answer{why}; a hello has no expiry, so it may be answered late")
        text = NO_ANSWER_TEXT[name].format(until=extra or "the hush window ends")
        if stat_error is not None:
            text += f" (the final stat failed: {stat_error!r})"
        raise ProbeFailed(Reason.PROBE_NO_ANSWER, text)
