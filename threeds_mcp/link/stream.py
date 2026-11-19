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
from threeds_mcp.screens.image import Pixels

RING_FRAMES = 120  # PLAN 5.6
STALE_S = 2.0  # PLAN 5.6: older than this with no "same" record since is stale
SILENCE_S = 8.0  # no record at all for this long: the connection is taken as lost (the console sends "same" every 500 ms)
STOP_WAIT_S = 6.0  # real seconds stop() waits for the receiver thread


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
    def screens(self) -> tuple[str, ...]:
        """Names of the screens a real record holds."""
        return tuple(SCREEN_NAMES[h.screen] for h in self.headers)

    def pixels(self) -> dict[str, Pixels]:
        """The upright pictures by screen name (decoded on the first call, cached). Raises ``jpegdec.JpegError``. A half-size
        frame is returned at its own size (see ``half``)."""
        if self.kind != "real":
            raise ValueError("only a real record holds a picture")
        if self._pixels is None:
            out: dict[str, Pixels] = {}
            for header, data in zip(self.headers, self.jpegs, strict=True):
                width, height, red, green, blue = jpegdec.decode(data)
                if (width, height) != (header.pixels, header.lines):
                    raise jpegdec.JpegError("the JPEG size is not the one its image header declares")
                out[SCREEN_NAMES[header.screen]] = upright(red, green, blue, header.pixels, header.lines)
            self._pixels = out
        return self._pixels

    @property
    def half(self) -> bool:
        """True when the frame is at half size."""
        return bool(self.headers and self.headers[0].flags & frames.IMAGE_FLAG_HALF)


def parse_record(frame: frames.Frame, arrived: float, asked: int, have_real: bool) -> StreamRecord:
    """Turn one ``FRAME`` into a record. ``asked`` is the screens bit mask of the request, ``have_real`` whether a real record
    came before on this connection. Raises ``frames.FrameError`` when the payload breaks PROTOCOL.md 4 or 9."""
    flags = frame.flags
    rung = (flags >> frames.STREAM_RUNG_SHIFT) & 15
    low = flags & ~0xF0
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
            or any(h.fmt != frames.FORMAT_JPEG or h.pixels < 1 or h.lines < 1 or h.length < 4 for h in headers)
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
        self._latest_real: StreamRecord | None = None
        self._last_same_at = 0.0
        self._state = "idle"
        self._cause = ""
        self._stopped: StreamRecord | None = None
        self._asked = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._client: LinkClient | None = None
        self.counts = {"real": 0, "same": 0}

    # ---- state ---------------------------------------------------------------------------------------------
    @property
    def state(self) -> str:
        """``idle``, ``running``, ``lost`` or ``stopped`` (the console ended it)."""
        with self._cond:
            return self._state

    def records(self) -> list[StreamRecord]:
        """A copy of the ring, oldest first."""
        with self._cond:
            return list(self._ring)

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
            self._latest_real = self._stopped = None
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
            self._cond.notify_all()
        return _ok("console_reply" if was == "running" else "not_running", "the stream is stopped" if thread else "no stream was running")

    def _join_old(self) -> None:
        thread, self._thread = self._thread, None
        if thread is not None:
            self._stop.set()
            thread.join(STOP_WAIT_S)

    # ---- the receiver thread -----------------------------------------------------------------------------------
    def _receive(self, client: LinkClient) -> None:
        have_real = False
        try:
            while not self._stop.is_set():
                frame = client.read_stream_frame(self._silence_s)
                record = parse_record(frame, self._clock.now(), self._asked, have_real)
                have_real = have_real or record.kind == "real"
                with self._cond:
                    self._take(record)
                    self._cond.notify_all()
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

    def _take(self, record: StreamRecord) -> None:
        self._ring.append(record)
        if record.kind == "real":
            self._latest_real = record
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
    def screen(self, which: tuple[str, ...] | None = None, wait_s: float = 3.0) -> Settled:
        """The newest real frame, decoded, with its age (``Settled.value`` is a ``ScreenResult``). While the stream runs and no
        frame has come yet it waits up to ``wait_s`` real seconds. FAILED ``stale_frame`` when the newest frame is older
        than the stale limit with no "same" record since; FAILED ``stream_lost`` or ``stream_stopped`` once the stream
        ended (a dead stream is never reported as a picture); REFUSED ``no_stream`` when none was started; FAILED
        ``bad_jpeg`` for a picture that does not decode; FAILED ``screen_absent`` when ``which`` names no screen in the frame."""
        end = time.monotonic() + wait_s
        with self._cond:
            if self._state == "idle" and self._latest_real is None:
                return _refused("no_stream", "no stream is running; start one or take a shot")
            while self._latest_real is None and self._state == "running" and time.monotonic() < end:
                self._cond.wait(max(end - time.monotonic(), 0.0))
            state, cause, stopped = self._state, self._cause, self._stopped
            record, same_at = self._latest_real, self._last_same_at
        if state == "lost":
            return _failed("stream_lost", "stream", f"the stream connection ended: {cause}")
        if state == "stopped" and stopped is not None:
            return _failed("stream_stopped", "stream", f"the console stopped the stream: {frames.error_name(stopped.code)} detail {stopped.detail}")
        if record is None:
            return _failed("no_frame", "stream", "the stream is running but no frame has arrived yet")
        age = self._clock.now() - max(record.arrived, same_at)
        if age > self._stale_s:
            return _failed("stale_frame", "stream", f"the newest frame is {age:.1f} s old (limit {self._stale_s:g} s)")
        try:
            pixels = record.pixels()
        except (jpegdec.JpegError, ValueError) as exc:
            return _failed("bad_jpeg", "stream", f"the frame does not decode: {exc}")
        if which is not None:
            pixels = {name: pic for name, pic in pixels.items() if name in which}
            if not pixels:
                return _failed("screen_absent", "stream", f"the frame (rung {record.rung}) holds {', '.join(record.screens)}, not what was asked")
        return Settled(ResultKind.OK, "ok", "stream", f"frame {record.seq}, {age:.2f} s old, rung {record.rung}", value=ScreenResult(pixels, record, age, record.half))
