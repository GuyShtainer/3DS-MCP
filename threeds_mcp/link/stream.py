"""The live screen on the Mac (PLAN 5.4 and 5.6; PROTOCOL.md 4 FRAME rows, 9 JPEG headers).

``StreamSession`` owns one stream-role connection and a receiver thread. The thread reads ``FRAME`` records into a ring
(the last ``RING_FRAMES`` records; a "same" record stays a record, it is never a copy of the picture). JPEGs are decoded
only when a caller asks for pixels, once per frame. ``screen`` answers with the newest frame and its age; a frame whose
age is over ``STALE_S`` is FAILED ``stale_frame``, never passed off as current. Every method returns a ``Settled``
(OK, REFUSED, FAILED, UNKNOWN); nothing here is UNKNOWN, because a stream leaves nothing on the console that a lost
connection does not undo (the console stops it when the connection ends).
"""

from __future__ import annotations

import struct
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from threeds_mcp.link import frames, jpegdec
from threeds_mcp.link.client import (
    SCREEN_NAMES,
    SYSTEM_CLOCK,
    Clock,
    ConsoleError,
    LinkBadKey,
    LinkClient,
    LinkError,
    LinkInert,
    LinkLost,
    LinkNotPaired,
    LinkProtocolError,
    LinkTarget,
    LinkUnreachable,
    ResultKind,
    Settled,
    _failed,
    _ok,
    _refused,
    settle_connect_error,
    settle_console_error,
)
from threeds_mcp.link.convert import upright
from threeds_mcp.link.livefiles import LiveFiles
from threeds_mcp.screens.image import Pixels

RING_FRAMES = 120  # PLAN 5.6
STALE_S = 2.0  # PLAN 5.6: older than this with no "same" record since is stale
SILENCE_S = 8.0  # no record at all for this long: the connection is taken as lost (the console sends "same" every 500 ms)
SCREENS_BIT = {"top": frames.SCREEN_TOP, "bottom": frames.SCREEN_BOTTOM}
STOP_WAIT_S = 6.0  # real seconds stop() waits for the receiver thread


STOP_REASONS = {1: "stale", 2: "refused", 3: "replaced", 4: "silent", 5: "errors"}  # the console's no-frame stop, cmd_stream.c


def decode_stop_detail(detail: int) -> dict[str, object]:
    """Decode a stopped record's ``detail`` (``reason<<24 | stale<<16 | refused<<8 | replaced``, each count saturating at 255).

    Returns ``raw`` (the detail as sent), ``reason`` (the code), ``reason_text`` (``stale``, ``refused``, ``replaced``,
    ``silent``, ``errors``, or ``none`` for 0 and ``unknown`` for any other code) and the drop counts ``stale``, ``refused``, ``replaced``."""
    reason = (detail >> 24) & 0xFF
    text = "none" if reason == 0 else STOP_REASONS.get(reason, "unknown")
    return {"raw": detail, "reason": reason, "reason_text": text,
            "stale": (detail >> 16) & 0xFF, "refused": (detail >> 8) & 0xFF, "replaced": detail & 0xFF}  # fmt: skip


@dataclass(eq=False)
class StreamRecord:
    """One FRAME record. ``kind`` is ``real``, ``same`` or ``stopped``. A real record holds the headers and the JPEG bytes
    of each screen; a same record holds ``ref_seq`` (the seq of the last real record) and the console tick of the check; a
    stopped record holds the code and detail of PROTOCOL.md 5."""

    seq: int
    kind: str
    rung: int
    arrived: float
    headers: tuple[frames.ImageHeader, ...] = ()
    jpegs: tuple[bytes, ...] = ()
    ref_seq: int = 0
    tick: int = 0
    code: int = 0
    detail: int = 0
    _pixels: dict[str, Pixels] | None = field(default=None, repr=False)

    @property
    def stop_info(self) -> dict[str, object]:
        """The decoded ``detail`` of a stopped record (see ``decode_stop_detail``; ``raw`` keeps the sent value)."""
        return decode_stop_detail(self.detail)

    @property
    def screens(self) -> tuple[str, ...]:
        """Names of the screens a real record holds."""
        return tuple(SCREEN_NAMES[h.screen] for h in self.headers)

    def pixels(self, only: tuple[str, ...] | None = None) -> dict[str, Pixels]:
        """The upright pictures by screen name (each screen is decoded on the first ask for it, then cached; ``only`` names the
        screens wanted, None is all). Raises ``jpegdec.JpegError``. A half-size frame is returned at its own size (see
        ``half``)."""
        if self.kind != "real":
            raise ValueError("only a real record holds a picture")
        if self._pixels is None:
            self._pixels = {}
        for header, data in zip(self.headers, self.jpegs, strict=True):
            name = SCREEN_NAMES[header.screen]
            if (only is None or name in only) and name not in self._pixels:
                width, height, red, green, blue = jpegdec.decode(data, (header.pixels, header.lines))
                self._pixels[name] = upright(red, green, blue, header.pixels, header.lines)
        return {name: pic for name, pic in self._pixels.items() if only is None or name in only}

    @property
    def half(self) -> bool:
        """True when the frame is at half size."""
        return bool(self.headers and self.headers[0].flags & frames.IMAGE_FLAG_HALF)


def parse_record(frame: frames.Frame, arrived: float, asked: int, have_real: bool, last_real: int | None = None) -> StreamRecord:
    """Turn one ``FRAME`` into a record. ``asked`` is the screens bit mask of the request, ``have_real`` whether a real record
    came before on this connection, ``last_real`` the seq of the newest one (a "same" record must name it). Raises ``frames.FrameError`` when the payload breaks PROTOCOL.md 4 or 9."""
    flags = frame.flags
    rung = (flags >> frames.STREAM_RUNG_SHIFT) & 15
    low = flags & ~0xF0
    if rung > 6:
        raise frames.FrameError("a FRAME names a rung above 6")
    if low & ~(frames.STREAM_F_SAME | frames.STREAM_F_STOPPED):
        raise frames.FrameError("a FRAME sets a reserved flag bit")
    if low == frames.STREAM_F_SAME | frames.STREAM_F_STOPPED:
        raise frames.FrameError("a FRAME is both same and stopped")
    if low == frames.STREAM_F_SAME:
        if len(frame.payload) != frames.STREAM_SAME_LEN:
            raise frames.FrameError("a same record is 12 bytes")
        if not have_real:
            raise frames.FrameError("a same record came before any real frame")
        ref, tick = struct.unpack("<IQ", frame.payload)
        if last_real is not None and ref != last_real:
            raise frames.FrameError("a same record names a frame that is not the newest real one")
        return StreamRecord(frame.seq, "same", rung, arrived, ref_seq=ref, tick=tick)
    if low == frames.STREAM_F_STOPPED:
        if len(frame.payload) != frames.STREAM_STOPPED_LEN:
            raise frames.FrameError("a stopped record is 6 bytes")
        code, detail = struct.unpack("<HI", frame.payload)
        return StreamRecord(frame.seq, "stopped", rung, arrived, code=code, detail=detail)
    return _parse_real(frame, arrived, asked, rung)


def _parse_real(frame: frames.Frame, arrived: float, asked: int, rung: int) -> StreamRecord:
    payload = frame.payload
    allowed = {0: asked & frames.SCREEN_TOP, 1: asked & frames.SCREEN_BOTTOM, 2: asked & frames.SCREEN_RIGHT_EYE}
    for count in (1, 2, 3):
        head_end = count * frames.IMAGE_HEADER_LEN
        if len(payload) < head_end:
            break
        headers = tuple(
            frames.decode_image_header(payload[i : i + frames.IMAGE_HEADER_LEN])
            for i in range(0, head_end, frames.IMAGE_HEADER_LEN)
        )
        if sum(h.length for h in headers) != len(payload) - head_end:
            continue
        screens = [h.screen for h in headers]
        if (
            screens != sorted(set(screens))
            or any(not allowed.get(s) for s in screens)
            or any(h.fmt != frames.FORMAT_JPEG or h.pixels < 1 or h.lines < 1 or h.length < 4 or h.stride != 0 for h in headers)
            or len({bool(h.flags & frames.IMAGE_FLAG_HALF) for h in headers}) != 1
        ):
            raise frames.FrameError("an image header of a FRAME breaks the rules of PROTOCOL.md 9")
        jpegs: list[bytes] = []
        at = head_end
        for header in headers:
            jpegs.append(payload[at : at + header.length])
            at += header.length
            if jpegs[-1][:2] != b"\xff\xd8":
                raise frames.FrameError("a FRAME's picture is not a JPEG")
        return StreamRecord(frame.seq, "real", rung, arrived, headers=headers, jpegs=tuple(jpegs))
    raise frames.FrameError("the image headers of a FRAME do not add up to its payload")


def _stop_words(record: StreamRecord) -> str:
    """The decoded reason and drop counts, as the tail of a stopped message ("" when the detail names no reason)."""
    info = record.stop_info
    if not info["reason"]:
        return ""
    return f" ({info['reason_text']}; dropped stale {info['stale']}, refused {info['refused']}, replaced {info['replaced']})"


@dataclass(frozen=True)
class ScreenResult:
    """What ``screen`` returns in ``Settled.value``: pictures by screen name, the newest real record, and its age in clock
    seconds (since the later of that record and the last "same" record)."""

    pixels: dict[str, Pixels]
    record: StreamRecord
    age_s: float
    half: bool


class StreamSession:
    """One live screen. Thread-safe for use from one caller thread plus its own receiver thread."""

    def __init__(self, target: LinkTarget, *, clock: Clock = SYSTEM_CLOCK, silence_s: float = SILENCE_S,
                 stale_s: float = STALE_S, ring_frames: int = RING_FRAMES) -> None:  # fmt: skip
        self._target = target
        self._clock = clock
        self._silence_s = silence_s
        self._stale_s = stale_s
        self._cond = threading.Condition()
        self._ring: deque[StreamRecord] = deque(maxlen=ring_frames)
        self._first_real: int | None = None
        self._latest_real: StreamRecord | None = None
        self._latest_by: dict[str, StreamRecord] = {}  # the newest real record that holds each screen (rung 6 sends one screen)
        self._last_same_at = 0.0
        self._state = "idle"
        self._cause = ""
        self._stopped: StreamRecord | None = None
        self._asked = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._client: LinkClient | None = None
        self.live_files: LiveFiles | None = None  # set by the hub before start: the screens window's files (mcp-358)
        self.counts = {"real": 0, "same": 0}

    # ---- state ---------------------------------------------------------------------------------------------
    @property
    def state(self) -> str:
        """``idle``, ``running``, ``lost`` or ``stopped`` (the console ended it)."""
        with self._cond:
            return self._state

    @property
    def stale_s(self) -> float:
        """The stale limit of this session, in clock seconds."""
        return self._stale_s

    def real(self, seconds: float) -> float:
        """The real seconds that ``seconds`` of this session's clock take."""
        return self._clock.real(seconds)

    def asks(self, screen: str) -> bool:
        """True when the running stream was asked for ``screen`` (``top`` or ``bottom``)."""
        with self._cond:
            return self._state == "running" and bool(self._asked & SCREENS_BIT[screen])

    def quiet_s(self) -> float:
        """Clock seconds since the newest record of any kind (a real or "same" record) arrived; infinite when none came."""
        with self._cond:
            last = self._ring[-1].arrived if self._ring else None
        return float("inf") if last is None else max(self._clock.now() - last, 0.0)

    def records(self) -> list[StreamRecord]:
        """A copy of the ring, oldest first."""
        with self._cond:
            return list(self._ring)

    def pictures(self) -> tuple[list[StreamRecord], dict[str, StreamRecord], int | None, float]:
        """For the look clock: the ring, the newest real record of each screen, the seq of this stream's first real record and
        the clock seconds since the newest real one arrived (infinite when none came)."""
        with self._cond:
            newest = self._latest_real
            quiet = float("inf") if newest is None else self._clock.now() - newest.arrived
            return list(self._ring), dict(self._latest_by), self._first_real, quiet

    def wait_for_record(self, after_seq: int, timeout_s: float) -> StreamRecord | None:
        """The first record in the ring with a seq above ``after_seq``, waiting up to ``timeout_s`` real seconds; None when
        none came (or the stream ended with none newer)."""
        end = time.monotonic() + timeout_s
        with self._cond:
            while True:
                for record in self._ring:
                    if record.seq > after_seq:
                        return record
                left = end - time.monotonic()
                if left <= 0 or self._state != "running":
                    return None
                self._cond.wait(left)

    # ---- start and stop --------------------------------------------------------------------------------------
    def start(self, screens: int = frames.SCREEN_TOP, quality: int = 2, scale: int = 1, max_fps: int = 0, pin: int = 0) -> Settled:
        """Open the stream connection and send STREAM_START. ``pin`` is a mask of rungs 1 to 6 (bit n) the console must
        never take. REFUSED ``already_running`` (nothing sent), REFUSED for a bad argument, the connect errors of
        ``settle_connect_error``, and the console's ERR as FAILED with its name (``busy``, ``low_memory`` ...)."""
        with self._cond:
            if self._state == "running":
                return _refused("already_running", "a stream is already running; stop it first")
        if not (screens & 3) or screens > 7 or not 0 <= quality <= 3 or scale not in (1, 2) or not 0 <= max_fps <= 255 or pin & ~frames.STREAM_PIN_MASK:
            return _refused("bad_argument", "screens 1 to 7 with top or bottom, quality 0 to 3, scale 1 or 2, fps 0 to 255, pin bits 1 to 6")
        self._join_old()
        client = LinkClient(self._target.host, self._target.port, self._target.key, role=frames.ROLE_STREAM, clock=self._clock)
        try:
            client.connect()
            client.stream_start(frames.encode_stream_request(screens, quality, scale, max_fps), pin)
        except ConsoleError as exc:
            client.close()
            return settle_console_error(exc) if exc.phase == "command" else settle_connect_error(exc)
        except (LinkNotPaired, LinkInert, LinkBadKey, LinkUnreachable) as exc:
            client.close()
            return settle_connect_error(exc)
        except (LinkLost, LinkProtocolError) as exc:
            client.close()
            return _failed("link_lost", "stream_start", str(exc))
        with self._cond:
            self._ring.clear()
            self._latest_real = self._stopped = self._first_real = None
            self._latest_by = {}
            self._last_same_at = 0.0
            self.counts = {"real": 0, "same": 0}
            self._cause = ""
            self._asked = screens
            self._state = "running"
        self._stop.clear()
        self._client = client
        self._thread = threading.Thread(target=self._receive, args=(client,), name="stream-receiver", daemon=True)
        self._thread.start()
        return _ok("console_reply", "the stream is running")

    def stop(self) -> Settled:
        """End the stream: STREAM_STOP, then close. OK also when none runs or the connection already ended (the console
        stops a stream when its connection ends)."""
        thread = self._thread
        if thread is not None:
            self._stop.set()
            thread.join(STOP_WAIT_S)
            self._client = None
            self._thread = None
        with self._cond:
            was = self._state
            self._state = "idle"
            self._latest_real = None
            self._latest_by = {}
            self._cond.notify_all()
        return _ok("console_reply" if was == "running" else "not_running", "the stream is stopped" if thread else "no stream was running")

    def _join_old(self) -> None:
        thread, self._thread = self._thread, None
        if thread is not None:
            self._stop.set()
            thread.join(STOP_WAIT_S)

    # ---- the receiver thread -----------------------------------------------------------------------------------
    def _receive(self, client: LinkClient) -> None:
        last_real: int | None = None
        try:
            while not self._stop.is_set():
                frame = client.read_stream_frame(self._silence_s)
                record = parse_record(frame, self._clock.now(), self._asked, last_real is not None, last_real)
                if record.kind == "real":
                    last_real = record.seq
                with self._cond:
                    self._take(record)
                    self._cond.notify_all()
                if self.live_files is not None:
                    self.live_files.put(record)  # hands the bytes over; the disk work is on another thread
                if record.kind == "stopped":
                    client.close()
                    return
            try:
                client.stream_stop()
            except (LinkError, OSError):
                pass
            client.close()
        except frames.FrameError as exc:
            client.close()
            self._end("lost", f"the console broke the protocol: {exc}")
        except ConsoleError as exc:
            client.close()
            self._end("lost", f"the console answered an error: {exc}")
        except LinkError as exc:
            client.close()
            self._end("lost", str(exc))
        except Exception as exc:  # noqa: BLE001 - a thread must never die silently with the state left "running"
            client.close()
            self._end("lost", f"the receiver failed: {type(exc).__name__}: {exc}")
        finally:
            if self.live_files is not None:
                self.live_files.close()  # the stream ended, however it ended

    def _take(self, record: StreamRecord) -> None:
        self._ring.append(record)
        if record.kind == "real":
            if self._first_real is None:
                self._first_real = record.seq
            self._latest_real = record
            for name in record.screens:
                self._latest_by[name] = record
            self._last_same_at = 0.0
            self.counts["real"] += 1
        elif record.kind == "same":
            self._last_same_at = record.arrived
            self.counts["same"] += 1
        else:
            self._stopped = record
            self._state = "stopped"

    def _end(self, state: str, cause: str) -> None:
        with self._cond:
            if self._state == "running":
                self._state = state
                self._cause = cause
            self._cond.notify_all()

    # ---- the newest frame --------------------------------------------------------------------------------------
    def screen(self, which: tuple[str, ...] | None = None, wait_s: float = 3.0, decode: bool = True) -> Settled:
        """The newest real frame of each asked screen, decoded, with its age (``Settled.value`` is a ``ScreenResult``). While the
        stream runs and no frame has come yet it waits up to ``wait_s`` real seconds. Every asked screen must be present and
        fresh: FAILED ``stale_frame`` when any is older than the stale limit with no "same" record since (a "same" record
        covers only a screen whose newest record is the one it names); FAILED ``stream_lost`` or ``stream_stopped`` once the
        stream ended (a dead stream is never reported as a picture); REFUSED ``no_stream`` when none was started; FAILED
        ``bad_jpeg`` for a picture that does not decode; FAILED ``screen_absent`` when an asked screen never came (rung 6
        sends the top screen only). ``which`` None is the screens of the newest frame. ``decode`` False checks the frame
        and its age only (``ScreenResult.pixels`` is empty)."""
        end = time.monotonic() + wait_s
        with self._cond:
            if self._state == "idle" and self._latest_real is None:
                return _refused("no_stream", "no stream is running; start one or take a shot")
            while self._latest_real is None and self._state == "running" and time.monotonic() < end:
                self._cond.wait(max(end - time.monotonic(), 0.0))
            state, cause, stopped = self._state, self._cause, self._stopped
            newest, same_at, by = self._latest_real, self._last_same_at, dict(self._latest_by)
        if state == "lost":
            return _failed("stream_lost", "stream", f"the stream connection ended: {cause}")
        if state == "stopped" and stopped is not None:
            return _failed("stream_stopped", "stream", f"the console stopped the stream: {frames.error_name(stopped.code)} detail {stopped.detail}{_stop_words(stopped)}")
        if newest is None:
            return _failed("no_frame", "stream", "the stream is running but no frame has arrived yet")
        names = tuple(which) if which is not None else newest.screens
        missing = [name for name in names if name not in by]
        if missing:
            return _failed("screen_absent", "stream", f"no frame of {', '.join(missing)} has come (rung {newest.rung}; newest frame holds {', '.join(newest.screens)})")
        now = self._clock.now()
        ages = {name: now - max(by[name].arrived, same_at if by[name] is newest else 0.0) for name in names}
        worst = max(ages.values())
        if worst > self._stale_s:
            return _failed("stale_frame", "stream", f"the newest frame is {worst:.1f} s old (limit {self._stale_s:g} s)")
        record = max((by[name] for name in names), key=lambda r: r.seq)
        pixels: dict[str, Pixels] = {}
        if decode:
            try:
                for name in names:
                    pixels[name] = by[name].pixels((name,))[name]
            except (jpegdec.JpegError, ValueError) as exc:
                return _failed("bad_jpeg", "stream", f"the frame does not decode: {exc}")
        half = any(by[name].half for name in names)
        return Settled(ResultKind.OK, "ok", "stream", f"frame {record.seq}, {worst:.2f} s old, rung {record.rung}", value=ScreenResult(pixels, record, worst, half))
