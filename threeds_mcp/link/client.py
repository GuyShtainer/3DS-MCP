"""The Mac side of the Rosalina-MCP link (PROTOCOL.md sections 1 to 4, 6.4, 9 and 11; PLAN 9.3).

Two layers, both blocking (the server runs them in a worker thread, one thread at a time):

- ``LinkClient``: one authenticated connection in one role (control, bulk or stream). ``connect`` (HELLO, AUTH, both sides
  prove the key), then the commands. ``PROGRESS`` frames are read and skipped; 60 s with no frame of any type is a lost
  connection; a ``PROGRESS`` that says one SD or AM call has run for over 120 s closes the connection (``LinkStalled``).
- ``Link``: up to three ``LinkClient`` (one per role), reconnect, op ids, and ``settle(op)``: the lost-reply rules of
  PLAN 9.3 in one function. It returns a ``Settled``: a result kind (OK, REFUSED, FAILED or UNKNOWN) and its proof.
  UNKNOWN is the only kind that latches; this module never clears one and has no way to.

Time comes from an injected ``Clock`` so a test can run a 60 s rule in a fraction of a second.

Rules kept here (M1a review):
- ``DATA`` is accepted only between the ``OK`` of a ``SHOT`` and its tagged ``END``; anywhere else it is a protocol error.
- DATA bytes are counted against the size the image headers declared; an overrun closes the connection at once.
- A ``SHOT`` sent without the hash flag has an unauthenticated body (DATA frames carry no tag). ``shot`` asks for the
  hash by default and verifies it; ``ShotResult.authenticated`` says whether the body was covered by a verified hash.

Failure kinds (each a ``LinkError``): ``LinkUnreachable`` (nothing connected: nothing was sent), ``LinkNotPaired``,
``LinkInert`` and ``LinkBadKey`` (refused at connect, before any command; the same ERR after a command frame is a ``ConsoleError``, FAILED), ``LinkLost`` (the connection ended or stalled after a
command went out), ``LinkProtocolError`` (the peer broke the rules; the connection is closed), ``ConsoleError`` (the console
answered ``ERR``).
"""

from __future__ import annotations

import hashlib
import logging
import select
import os
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum
from types import TracebackType

from threeds_mcp.link import auth, frames, jpegdec, lossless
from threeds_mcp.link.armstate import armed_bits
from threeds_mcp.link.convert import ConvertError, to_pixels, upright
from threeds_mcp.link.frames import Frame, FrameError, HelloR, ImageHeader
from threeds_mcp.link.timing import CONNECT_TIMES
from threeds_mcp.screens.image import Pixels

LOG = logging.getLogger(__name__)

DEFAULT_PORT = 4960
CONNECT_TIMEOUT_S = 3.0
IO_TIMEOUT_S = 10.0  # the longest the console may be silent in the middle of a reply to a read-only command
LOST_S = 60.0  # PROTOCOL.md 6.4: no frame of any type for this long on a connection with a command out = lost
STALL_S = float(frames.PROGRESS_STALL_S)  # one SD or AM call longer than this: close and settle
POLL_S = 1.0  # settle asks again this often (pending, running job, reconnect)
RELEASE_POLL_S = 0.25  # how often the read repeats inside that window
RELEASE_STATUS_S = 2.0  # after NET_RELEASE OK: one STATUS read, this long at most, to see a service the console could not stop (N2)
PENDING_S = 60.0  # PLAN 9.3: `pending` is asked again for this long, then UNKNOWN
RECONNECT_S = 30.0  # no reconnect within this long: UNKNOWN
RECONNECT_FOLDER_COPY_S = 600.0  # inside a folder-copy job
RECONNECT_REBOOT_S = 120.0
CAP_POWER_OFF_BIT = 1 << 21
NO_POWER_OFF = "this module cannot switch the console off; it needs a newer module"
POWER_LISTEN_S = 60.0  # how long a console switched off is listened for (POWER-OFF-PLAN 3 step 7)
POWER_STOP_S = 10.0  # before this a ``done ok`` from the same boot may be a console still on its way down
RUNNING_WAIT_MAX_S = 3600.0  # a `started` op whose job still runs is waited for, at most this long
IDLE_PING_S = 20.0  # a connection quiet for this long is pinged before a state-changing command (the console idles at 60 s)
JUST_READ_S = 1.0  # how old a STATUS of the same connection may be and still stand for the one ``arm`` would read
SHOT_DEADLINE_S = 20.0  # a whole shot (PLAN 5.2 aims at 0.7 s)
CAP_RAW_SHOT = 1 << 1  # PROTOCOL.md 7 capability bit 1
CAP_JPEG_SHOT = 1 << 9  # capability bit 9: SHOT format 1 (JPEG); a console without it answers UNSUPPORTED
CAP_LOSSLESS_SHOT = 1 << 13  # capability bit 13: SHOT format 2 (lossless); a console without it answers UNSUPPORTED
CAP_RADIO_OFF = 1 << 14  # capability bit 14: RADIO_OFF and STATUS bytes 130 to 135 (WIRELESS-OFF.md 26.2)
CAP_APP_LAUNCH = 1 << 15  # capability bit 15: APP_LAUNCH and APP_CLOSE (PROTOCOL.md v3.8)
CAP_APP_FRONT = 1 << 18  # capability bit 18: APP_LAUNCH mode 2 (restart into a title)
FRONT_WAIT_S = 30.0  # after the restart: how long HOME is given to open the title before it is called not in front
CLOCK_SLACK_MS = 10_000  # the read back may differ this much from the Mac: transit, the 200 ms settle, STATUS's whole seconds
CLOCK_SANE_MS = range(8766 * 86_400_000, 18263 * 86_400_000)  # 2024 to 2049: outside it, the Mac's clock is wrong
CAP_TRIAL_UPDATE = 1 << 16  # capability bit 16: UPDATE_APPLY, UPDATE_COMMIT and STATUS bytes 136 to 153 (AUTO-UPDATE-PLAN 4.10)
APP_LAUNCH_ASK_EXTRA_S = 10.0  # PROTOCOL.md 11: a started APP_LAUNCH is asked again until wait_ms plus this, then UNKNOWN
APP_CLOSE_ASK_S = 15.0  # PROTOCOL.md 11: a started APP_CLOSE is asked again for this long, then UNKNOWN
RADIO_FIRST_TRY_S = 10.0  # the first try after a RADIO_OFF reply: not earlier, the console is still draining its connections (S10)
RADIO_TRY_EVERY_S = 10.0  # one try this often until the asked time is over (an early end by hand)
RADIO_RETURN_WINDOW_S = 120.0  # then a try every POLL_S for this long: the on, the association, DHCP and the listen (W-H1 may shorten it)
RADIO_STARTED_WAIT_S = 60.0  # a started or pending op is asked again every second for this long, then UNKNOWN
JPEG_MAX_BYTES = 65512
MAX_SCREEN_BYTES = 0x200000  # cmd_shot.h SHOT_MAX_SCREEN_BYTES
SCREEN_NAMES = {0: "top", 1: "bottom", 2: "top_right"}
LINE_COUNTS = (400, 320, 800)


class Clock:
    """Time for the client: ``scale`` 1.0 is real time. A test passes a scale (say 200) and uses the same factor for the
    fake console's ``--fake-clock``: a 60 s rule then takes 0.3 s of real time and every number in the code stays 60."""

    def __init__(self, scale: float = 1.0) -> None:
        if scale <= 0:
            raise ValueError("scale must be positive")
        self.scale = scale

    def now(self) -> float:
        """Clock seconds (monotonic)."""
        return time.monotonic() * self.scale

    def sleep(self, seconds: float) -> None:
        """Wait ``seconds`` of clock time."""
        time.sleep(max(seconds, 0.0) / self.scale)

    def real(self, seconds: float) -> float:
        """The real seconds that ``seconds`` of clock time take (for a socket timeout)."""
        return max(seconds, 0.0) / self.scale

    def waited(self, seconds: float) -> None:
        """Called when a socket wait of ``seconds`` clock seconds ended with nothing to read. Real time has passed by itself, so there
        is nothing to do; a test's clock that does not run on real time moves here."""


SYSTEM_CLOCK = Clock()


@dataclass(frozen=True)
class LinkTarget:
    """Where the console is and the key it was paired with. The key is a secret: never print it."""

    host: str
    key: bytes = field(repr=False)
    port: int = DEFAULT_PORT


def default_link_target(console_id: str | None = None) -> LinkTarget | None:
    """The target from the server's config folder (host in console.toml, the stored link key) of ``console_id`` (``n1``:
    today's files), or None when there is no key. Reads the user's config: tests pass their own target instead of calling this."""
    from threeds_mcp.config import ENV_LINK_PORT, current_console_id, loopback_port, read_console_config, read_rosalina_key  # local: keeps the client importable alone

    console_id = console_id or current_console_id()  # a slot's call runs inside config.using_console(its id)
    key = read_rosalina_key(console_id)
    if key is None:
        return None
    host = read_console_config(console_id=console_id).host
    return LinkTarget(host, key, loopback_port(ENV_LINK_PORT, host, DEFAULT_PORT))


class LinkError(Exception):
    """Base of every failure of the link client."""


class LinkUnreachable(LinkError):
    """No connection was made: nothing was sent. ``errno`` is the OS error number of a failed connect (None otherwise)."""

    def __init__(self, message: str = "", *, errno: int | None = None) -> None:
        super().__init__(message)
        self.errno = errno


class LinkNotPaired(LinkError):
    """The console holds no key (HELLO_R state flag, or ERR NOT_PAIRED)."""


class LinkInert(LinkError):
    """The fork does not match this Luma or this console (HELLO_R state flag, or ERR INERT)."""


class LinkBadKey(LinkError):
    """Auth failed: the console refused our proof (ERR BAD_AUTH) or could not prove the key itself."""


class LinkLost(LinkError):
    """The connection ended or went silent after a command was sent. For a read-only command the console did not change."""


class LinkStalled(LinkLost):
    """A PROGRESS frame said one SD or AM call has run for over 120 s: the connection has been closed. The command may
    still be running on the console; settle it with ``Link.settle``."""


class LinkUnsupported(LinkError):
    """The console is not a build this client can use for the asked command (protocol version or capability bit missing)."""


class LinkProtocolError(LinkError):
    """The peer broke the rules of PROTOCOL.md. The connection has been closed."""


class ConsoleError(LinkError):
    """The console answered ``ERR``."""

    def __init__(self, code: int, detail: int, phase: str = "command") -> None:
        # `detail` is kept as a field but left out of the text: it can carry a number the model must not see (S8)
        what = "connection refused" if phase == "connect" else "console error"
        super().__init__(f"{what}: {frames.error_name(code)} ({code})")
        self.code = code
        self.name = frames.error_name(code)
        self.detail = detail
        self.phase = phase  # "connect" (HELLO or AUTH was refused) or "command"


@dataclass(frozen=True)
class ShotResult:
    """The pictures of one ``SHOT``, by name (``top``, ``bottom``, ``top_right``).

    ``authenticated`` is True only when the END carried a SHA-256 that matched the DATA bytes. ``late_torn`` is the END flag
    bit 1: in split and strip modes a tear was seen after the headers went out, so a picture may be torn.
    """

    pixels: dict[str, Pixels]
    headers: dict[str, ImageHeader]
    authenticated: bool
    late_torn: bool
    total_bytes: int = 0
    notes: list[str] = field(default_factory=list)
    phases: dict[str, float] = field(default_factory=dict)  # Mac-side milliseconds: request_to_header, body_to_end, convert
    held_at_take: int | None = None  # the console's total held when the arena was taken; not on the SHOT wire, so None until the timing record is read
    payload_sha256: str = ""  # SHA-256 (hex) of the DATA bytes as received, before any decode: the byte-identity check of S-FIT row B

    @property
    def split_gap_ms(self) -> float | None:
        """Milliseconds between the first and the last capture of a ``split`` shot (the ticks of the headers, 268.111 MHz
        ARM11 clock); None when the shot is not split, or when any header tick is 0 (a screen captured after the headers went out
        has no tick on the wire: the gap is then in the timing record, ``timing.TimingRecord.split_gap_ms``)."""
        if not self.headers or not all(h.flags & frames.IMAGE_FLAG_SPLIT for h in self.headers.values()):
            return None
        ticks = [h.tick for h in self.headers.values()]
        if 0 in ticks:
            return None
        return (max(ticks) - min(ticks)) * 1000.0 / frames.TICKS_PER_SECOND


@dataclass(frozen=True)
class SelftestReply:
    """What a 5-byte SELFTEST returned: the OK payload, the DATA bytes (empty when none were asked for), whether the END's
    SHA-256 covered them, and the Mac's milliseconds from the request to the last frame."""

    ok_payload: bytes
    body: bytes
    authenticated: bool
    ms: float


class LinkClient:
    """One control connection. Not thread-safe; use it from one thread at a time."""

    def __init__(
        self,
        host: str,
        port: int,
        key: bytes,
        *,
        role: int = frames.ROLE_CONTROL,
        connect_timeout: float = CONNECT_TIMEOUT_S,
        io_timeout: float = IO_TIMEOUT_S,
        random_bytes: Callable[[int], bytes] = os.urandom,
        clock: Clock = SYSTEM_CLOCK,
    ) -> None:
        if len(key) != frames.KEY_LEN:
            raise ValueError(f"the link key is {frames.KEY_LEN} bytes")
        if role not in (frames.ROLE_CONTROL, frames.ROLE_BULK, frames.ROLE_STREAM):
            raise ValueError("role is 1 control, 2 bulk or 3 stream")
        self._host, self._port, self._key = host, port, key
        self.role = role
        self._clock = clock
        self._last_frame_at = 0.0
        self._last_activity_at = 0.0
        self.last_progress: frames.Progress | None = None
        self._connect_timeout, self._io_timeout = connect_timeout, io_timeout
        self._random = random_bytes
        self._sock: socket.socket | None = None
        self._session_key: bytes | None = None
        self._tx = 0
        self._rx = 0
        self.hello: HelloR | None = None
        self.limit: float | None = None  # clock time past which no wait starts or goes on (the caller's hard stop; see ``Link.set_limit``)
        self.connect_ms: dict[str, float] = {}  # the last connect's TCP connect and HELLO+AUTH times (for the shot driver)
        self._just_read: tuple[frames.Status, float] | None = None  # the last STATUS, while nothing was sent after it

    @property
    def is_open(self) -> bool:
        """True while the socket is open and authenticated (it may still be dead; a ping finds out)."""
        return self._sock is not None and self._session_key is not None

    @property
    def idle_s(self) -> float:
        """Clock seconds since this connection last sent or received a frame."""
        return self._clock.now() - self._last_activity_at

    # ---- connection ------------------------------------------------------------------------------------------
    def __enter__(self) -> LinkClient:
        self.connect()
        return self

    def __exit__(self, *_exc: type[BaseException] | BaseException | TracebackType | None) -> None:
        self.close()

    def close(self) -> None:
        """Close the socket and forget the session key. Safe to call twice."""
        sock, self._sock = self._sock, None
        self._session_key = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def connect(self) -> HelloR:
        """Open the connection, HELLO, AUTH as the control role. Returns the console's HELLO_R.

        Raises ``LinkUnreachable`` (nothing connected), ``LinkNotPaired``, ``LinkInert``, ``LinkBadKey`` or
        ``LinkProtocolError``. Nothing but HELLO and AUTH has been sent when any of them is raised.
        """
        self.close()
        self._tx = self._rx = 0
        self.last_progress = None
        began = time.perf_counter()
        try:
            self._sock = socket.create_connection((self._host, self._port), timeout=self._connect_wait())
        except OSError as exc:
            raise LinkUnreachable(f"cannot connect: {exc.__class__.__name__}", errno=exc.errno) from exc
        connected = time.perf_counter()
        self._last_frame_at = self._last_activity_at = self._clock.now()
        try:
            hello = self._handshake()
        except LinkError:
            self.close()
            raise
        self.connect_ms = {"tcp": (connected - began) * 1000, "hello_auth": (time.perf_counter() - connected) * 1000}
        if (times := CONNECT_TIMES.get()) is not None:
            times.append(sum(self.connect_ms.values()))
        return hello

    def _connect_wait(self) -> float:
        """The real seconds a TCP connect may take: the connect timeout, cut at ``limit``. ``LinkUnreachable`` when none is left."""
        if self.limit is None:
            return self._connect_timeout
        left = self._clock.real(self.limit - self._clock.now())
        if left <= 0:
            raise LinkUnreachable("no time left to connect")
        return min(self._connect_timeout, left)

    def open_hello(self) -> HelloR:
        """Open the connection and do HELLO only, for pairing (``pairing.py``): nothing is authenticated. Same errors as
        ``connect`` except those about the key. Follow with ``exchange`` and ``close``."""
        self.close()
        self._tx = self._rx = 0
        try:
            self._sock = socket.create_connection((self._host, self._port), timeout=self._connect_timeout)
        except OSError as exc:
            raise LinkUnreachable(f"cannot connect: {exc.__class__.__name__}", errno=exc.errno) from exc
        self._last_frame_at = self._last_activity_at = self._clock.now()
        try:
            return self._hello()
        except LinkError:
            self.close()
            raise

    def exchange(self, frame_type: int, payload: bytes) -> Frame:
        """Send one untagged pre-auth frame and return the console's next frame. An ERR frame is returned, not raised."""
        if self._session_key is not None:
            raise RuntimeError("exchange is for pre-auth frames")
        self._send(frame_type, payload)
        return self._recv()

    def error_of(self, frame: Frame) -> ConsoleError:
        """The ``ConsoleError`` an ERR frame stands for (the connection stays as it is)."""
        try:
            code, detail = frames.decode_err(frame.payload)
        except FrameError as exc:
            raise self._violation(str(exc)) from exc
        return ConsoleError(code, detail, "connect" if self._session_key is None else "command")

    def _hello(self) -> HelloR:
        self._send(frames.T_HELLO, frames.encode_hello())
        reply = self._recv()
        if reply.type == frames.T_ERR:
            self._raise_console_error(reply, phase="connect")
        if reply.type != frames.T_HELLO_R:
            raise self._violation("expected HELLO_R")
        try:
            hello = frames.decode_hello_r(reply.payload)
        except FrameError as exc:
            raise self._violation(str(exc)) from exc
        self.hello = hello
        return hello

    def _handshake(self) -> HelloR:
        hello = self._hello()
        if hello.inert:
            raise LinkInert("the fork reports that it does not match this Luma or console")
        if not hello.paired:
            raise LinkNotPaired("the console holds no key")
        nonce = self._random(auth.NONCE_LEN)
        self._send(frames.T_AUTH, auth.auth_payload(self._key, hello.nonce, nonce, self.role))
        answer = self._recv()
        if answer.type == frames.T_ERR:
            self._raise_console_error(answer, phase="connect")
        if answer.type != frames.T_AUTH_R:
            raise self._violation(f"expected AUTH_R, got type {answer.type:#x}")
        if not auth.check_auth_r(self._key, nonce, hello.nonce, answer.payload):
            raise LinkBadKey("the console did not prove it holds the key")
        self._session_key = auth.session_key(self._key, hello.nonce, nonce)
        return hello

    # ---- frame I/O -------------------------------------------------------------------------------------------
    def _send(self, frame_type: int, payload: bytes = b"", flags: int = 0, timeout_s: float | None = None) -> None:
        if self._sock is None:
            raise LinkLost("not connected")
        self._just_read = None  # whatever was read before this frame is no longer "just read"
        raw = frames.encode_frame(frame_type, payload, seq=self._tx, flags=flags, key=self._session_key)
        try:
            if timeout_s is not None:  # a send's own limit; the receive poll's short timeout would cut a slow card
                self._sock.settimeout(max(self._clock.real(timeout_s), 0.01))
            self._sock.sendall(raw)
        except OSError as exc:
            self.close()
            raise LinkLost(f"send failed: {exc.__class__.__name__}") from exc
        self._tx += 1
        self._last_frame_at = self._last_activity_at = self._clock.now()  # the silence clock counts from a send too

    def _read_exact(self, count: int, deadline: float | None, silence: float) -> bytes:
        """``count`` bytes. Lost (and closed) when ``deadline`` passes or no frame has arrived for ``silence`` clock seconds."""
        sock = self._sock
        if sock is None:
            raise LinkLost("not connected")
        if self.limit is not None:
            deadline = self.limit if deadline is None else min(deadline, self.limit)
        poll = max(0.01, min(1.0, silence / 5))
        chunks: list[bytes] = []
        left = count
        while left > 0:
            now = self._clock.now()
            if now - self._last_frame_at > silence:
                self.close()
                raise LinkLost(f"no frame for {silence:g} s")
            sock.settimeout(self._clock.real(poll))
            try:
                chunk = sock.recv(min(left, 65536))
            except TimeoutError:
                self._clock.waited(poll)
                if deadline is not None and self._clock.now() > deadline:  # only an empty socket ends at the deadline (r3-n1)
                    self.close()
                    raise LinkLost("deadline passed")
                continue
            except OSError as exc:
                self.close()
                raise LinkLost(f"receive failed: {exc.__class__.__name__}") from exc
            if not chunk:
                self.close()
                raise LinkLost("the console closed the connection")
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)

    def _violation(self, text: str) -> LinkProtocolError:
        self.close()
        return LinkProtocolError(text)

    def _recv(self, *, allow_data: bool = False, deadline: float | None = None, silence_s: float | None = None) -> Frame:
        """Read one frame, check header, tag and sequence. ``DATA`` is returned only when ``allow_data`` is set. A PROGRESS
        frame is recorded in ``last_progress`` and skipped; one that reports a call over 120 s closes the connection."""
        silence = self._io_timeout if silence_s is None else silence_s
        while True:
            head_raw = self._read_exact(frames.HEADER_LEN, deadline, silence)
            try:
                header = frames.decode_header(head_raw)
                authed = self._session_key is not None
                rest = self._read_exact(frames.frame_size(header, authed) - frames.HEADER_LEN, deadline, silence)
                frame = frames.decode_frame(head_raw + rest, key=self._session_key, sender=frames.DIR_CONSOLE)
            except FrameError as exc:
                raise self._violation(str(exc)) from exc
            if frame.seq != self._rx:
                raise self._violation(f"sequence {frame.seq}, expected {self._rx}")
            self._rx += 1
            self._last_frame_at = self._last_activity_at = self._clock.now()
            if frame.type == frames.T_DATA and not allow_data:
                raise self._violation("DATA outside a transfer")
            if frame.type != frames.T_PROGRESS:
                return frame
            if self._session_key is None:
                raise self._violation("PROGRESS before auth")
            try:
                self.last_progress = frames.decode_progress(frame.payload)
            except FrameError as exc:
                raise self._violation(str(exc)) from exc
            if self.last_progress.call_seconds > STALL_S:
                self.close()
                raise LinkStalled(f"one SD or AM call has run for {self.last_progress.call_seconds} s")

    def _raise_console_error(self, frame: Frame, phase: str = "command") -> None:
        try:
            code, detail = frames.decode_err(frame.payload)
        except FrameError as exc:
            raise self._violation(str(exc)) from exc
        if phase == "command" and code in (frames.ErrorCode.BAD_AUTH, frames.ErrorCode.NOT_PAIRED, frames.ErrorCode.INERT):
            self.close()  # PLAN 9.3 / PROTOCOL 5: after a command frame went out the answer is a console reply, not a refusal
            raise ConsoleError(code, detail, phase)
        if code == frames.ErrorCode.BAD_AUTH:
            self.close()
            raise LinkBadKey("the console refused the key")
        if code == frames.ErrorCode.NOT_PAIRED:
            self.close()
            raise LinkNotPaired("the console holds no key")
        if code == frames.ErrorCode.INERT:
            self.close()
            raise LinkInert("the fork reports that it is inert")
        raise ConsoleError(code, detail, phase)

    # ---- commands --------------------------------------------------------------------------------------------
    def _ok(self, frame_type: int, payload: bytes = b"", flags: int = 0) -> bytes:
        self._send(frame_type, payload, flags)
        reply = self._recv()
        if reply.type == frames.T_ERR:
            self._raise_console_error(reply)
        if reply.type != frames.T_OK:
            raise self._violation(f"expected OK, got type {reply.type:#x}")
        return reply.payload

    def ping(self) -> None:
        """PING; returns when the console answered OK."""
        self._ok(frames.T_PING)

    def status(self) -> bytes:
        """STATUS: the raw payload, 72 bytes or more (PROTOCOL.md 8.1; ``decode_status`` checks the length rules)."""
        payload = self._ok(frames.T_STATUS)
        if len(payload) < frames.STATUS_MIN_LEN:
            raise self._violation(f"STATUS is at least {frames.STATUS_MIN_LEN} bytes, got {len(payload)}")
        return payload

    def status_info(self) -> frames.Status:
        """STATUS, parsed (boot count and journal line for op ids, the job and the seconds in its current call)."""
        try:
            caps = 0 if self.hello is None else self.hello.caps
            status = frames.decode_status(self.status(), radio=bool(caps & CAP_RADIO_OFF), trial=bool(caps & CAP_TRIAL_UPDATE))
            self._just_read = (status, self._clock.now())
            return status
        except FrameError as exc:
            raise self._violation(str(exc)) from exc

    def just_read_status(self) -> frames.Status | None:
        """The STATUS this open connection read a moment ago, when nothing was sent on it since; else None."""
        if self._just_read is None or not self.is_open or self._clock.now() - self._just_read[1] > JUST_READ_S:
            return None
        return self._just_read[0]

    def op_query(self, op_id: bytes) -> tuple[frames.OpState, int]:
        """OP_QUERY: ``(state, error code)``. Allowed while another command of this connection is outstanding."""
        reply = self._ok(frames.T_OP_QUERY, frames.encode_op_query(op_id))
        try:
            return frames.decode_op_reply(reply)
        except FrameError as exc:
            raise self._violation(str(exc)) from exc

    def call_s(self, frame_type: int, payload: bytes, *, silence_s: float = LOST_S, deadline: float | None = None, flags: int = 0) -> bytes:
        """A state-changing command: send it and wait for its reply (which may be deferred behind the worker). PROGRESS
        frames keep the silence clock alive but not ``deadline`` (a clock time): past it the wait ends ``LinkLost``. ``silence_s``
        without any frame, or a call over 120 s, raises ``LinkLost`` or ``LinkStalled`` with the connection closed. ``ConsoleError`` for an ERR. Returns the OK payload."""
        self._send(frame_type, payload, flags)
        reply = self._recv(silence_s=silence_s, deadline=deadline)
        if reply.type == frames.T_ERR:
            self._raise_console_error(reply)
        if reply.type != frames.T_OK:
            raise self._violation(f"expected OK, got type {reply.type:#x}")
        return reply.payload

    def await_ok(self, *, silence_s: float = LOST_S, deadline: float | None = None) -> bytes:
        """The next reply of a command already sent (an install's phase 2 follows the header DATA): OK payload, or
        ``ConsoleError`` for an ERR. Same silence and deadline rules as ``call_s``."""
        reply = self._recv(silence_s=silence_s, deadline=deadline)
        if reply.type == frames.T_ERR:
            self._raise_console_error(reply)
        if reply.type != frames.T_OK:
            raise self._violation(f"expected OK, got type {reply.type:#x}")
        return reply.payload

    def send_data(self, chunk: bytes, timeout_s: float | None = None) -> None:
        """One DATA frame of an upload (at most 65,536 bytes; the console answers it only with an ERR). ``timeout_s`` is the
        time the whole send may take (the silence rule, cut at the tool's budget); without it the last receive timeout holds."""
        self._send(frames.T_DATA, chunk, timeout_s=timeout_s)

    def poll_console_error(self) -> None:
        """During an upload: when a frame is already waiting, read it. An ERR raises ``ConsoleError`` (the upload stopped; that
        one ERR settles it, PROTOCOL.md 6.2: no FS_WRITE_END, no ABORT and no wait for a reply follow); anything else closes."""
        sock = self._sock
        if sock is None:
            raise LinkLost("not connected")
        waiting = select.poll()  # poll(), not select(): select() raises ValueError for a descriptor at or above 1024
        waiting.register(sock, select.POLLIN)
        if not waiting.poll(0):
            return
        frame = self._recv(allow_data=True, silence_s=self._io_timeout)
        if frame.type == frames.T_ERR:
            self._raise_console_error(frame)
        raise self._violation(f"unexpected frame type {frame.type:#x} during an upload")

    def fs_download(self, payload: bytes, *, deadline: float | None = None, silence_s: float = LOST_S) -> bytes:
        """FS_READ: OK with the actual length, DATA frames, a hashed END. The byte count and the SHA-256 are checked; an ERR
        in the middle is a ``ConsoleError`` (the connection stays open, PROTOCOL.md 6.1); anything else wrong closes it."""
        self._send(frames.T_FS_READ, payload)
        reply = self._recv(silence_s=silence_s, deadline=deadline)
        if reply.type == frames.T_ERR:
            self._raise_console_error(reply)
        if reply.type != frames.T_OK:
            raise self._violation(f"expected OK, got type {reply.type:#x}")
        try:
            declared = frames.decode_read_reply(reply.payload)
        except FrameError as exc:
            raise self._violation(str(exc)) from exc
        chunks: list[bytes] = []
        got = 0
        while got < declared:
            frame = self._recv(allow_data=True, silence_s=silence_s, deadline=deadline)
            if frame.type == frames.T_ERR:
                self._raise_console_error(frame)
            if frame.type != frames.T_DATA:
                raise self._violation("the download ended before the declared bytes arrived")
            got += len(frame.payload)
            if got > declared:
                raise self._violation("DATA overran the length the console declared")
            chunks.append(frame.payload)
        end = self._recv(allow_data=True, silence_s=silence_s, deadline=deadline)
        if end.type == frames.T_ERR:
            self._raise_console_error(end)
        if end.type != frames.T_END:
            raise self._violation("expected END after the download")
        try:
            total, digest = frames.decode_end(end.payload)
        except FrameError as exc:
            raise self._violation(str(exc)) from exc
        body = b"".join(chunks)
        if total != len(body) or digest is None or hashlib.sha256(body).digest() != digest:
            raise self._violation("the download does not match its END (count or SHA-256)")
        return body

    def selftest_small(self, selector: int, argument: int, *, read_data: bool = False, deadline_s: float = 120.0) -> SelftestReply:
        """SELFTEST in its 5-byte form (debug builds, selectors 6 to 9). With ``read_data`` the OK is followed by DATA frames
        and an END, read to the end and checked against the END's count (and SHA-256 when it carries one). A release build
        or the fake answers ``ConsoleError`` UNSUPPORTED (or BAD_FRAME). Use a bulk-role connection for 8 and 9."""
        deadline = self._clock.now() + deadline_s
        began = time.perf_counter()
        self._send(frames.T_SELFTEST, frames.encode_selftest_small(selector, argument))
        reply = self._recv(deadline=deadline)
        if reply.type == frames.T_ERR:
            self._raise_console_error(reply)
        if reply.type != frames.T_OK:
            raise self._violation(f"expected OK after SELFTEST, got type {reply.type:#x}")
        if not read_data:
            return SelftestReply(reply.payload, b"", False, (time.perf_counter() - began) * 1000)
        chunks: list[bytes] = []
        while True:
            frame = self._recv(allow_data=True, deadline=deadline)
            if frame.type == frames.T_DATA:
                chunks.append(frame.payload)
                continue
            if frame.type == frames.T_ERR:
                self._raise_console_error(frame)
            if frame.type != frames.T_END:
                raise self._violation(f"expected DATA or END in a SELFTEST download, got type {frame.type:#x}")
            break
        try:
            total, digest = frames.decode_end(frame.payload)
        except FrameError as exc:
            raise self._violation(str(exc)) from exc
        body = b"".join(chunks)
        if total != len(body):
            raise self._violation("END total does not match the bytes received")
        if digest is not None and digest != hashlib.sha256(body).digest():
            raise self._violation("the SHA-256 in END does not match the DATA bytes")
        return SelftestReply(reply.payload, body, digest is not None, (time.perf_counter() - began) * 1000)

    # ---- the stream role (PROTOCOL.md 4, FRAME and STREAM_*) ---------------------------------------------------
    def stream_start(self, request: bytes, flags: int = 0) -> None:
        """STREAM_START on a stream-role connection; returns when the console answered OK. ``ConsoleError`` for an ERR (BUSY,
        LOW_MEMORY, BAD_FRAME ...)."""
        self._ok(frames.T_STREAM_START, request, flags)

    def read_stream_frame(self, silence_s: float) -> Frame:
        """The next ``FRAME`` record. ``LinkLost`` (connection closed) after ``silence_s`` clock seconds with no frame or
        when the console closed; ``LinkProtocolError`` for any other frame type; ``ConsoleError`` for an ERR."""
        frame = self._recv(silence_s=silence_s)
        if frame.type == frames.T_ERR:
            self._raise_console_error(frame)
        if frame.type != frames.T_FRAME:
            raise self._violation(f"expected FRAME, got type {frame.type:#x}")
        return frame

    def stream_stop(self, silence_s: float = 5.0) -> None:
        """STREAM_STOP, then read (and drop) the FRAMEs still in flight up to its OK."""
        self._send(frames.T_STREAM_STOP)
        while True:
            frame = self._recv(silence_s=silence_s)
            if frame.type == frames.T_OK:
                return
            if frame.type == frames.T_ERR:
                self._raise_console_error(frame)
            if frame.type != frames.T_FRAME:
                raise self._violation(f"expected OK or FRAME after STREAM_STOP, got type {frame.type:#x}")

    def shot(
        self,
        screens: int = frames.SCREEN_TOP | frames.SCREEN_BOTTOM,
        *,
        fmt: int = 0,
        quality: int = 0,
        scale: int = 1,
        hashed: bool = True,
        deadline_s: float = SHOT_DEADLINE_S,
    ) -> ShotResult:
        """Take a raw shot. ``screens``: 1 top, 2 bottom, 3 both, +4 right eye (left out by the console in 2D).

        ``fmt`` 2 (lossless, capability bit 13) returns the very pixels a raw shot would, as coded blocks (one per strip of 16
        stored lines, PROTOCOL.md section 9) that are decoded here; without the bit the console answers UNSUPPORTED and this
        raises ``LinkUnsupported`` before anything is sent. ``fmt`` 1 (JPEG, capability bit 9) takes ``quality`` 0 (low) .. 3 (best) and ``scale`` 1 or 2 (half size); each screen
        is one JPEG of 1 to 65,512 bytes and is decoded here. The console answers TOO_BIG when a screen does not fit (ask one
        quality lower), LOW_MEMORY when it has no room for the work arena (ask raw) and BUSY while a stream or another JPEG
        shot holds the encoder; ``ConsoleError`` carries each. With
        ``hashed`` (the default) the END must carry a SHA-256 of the DATA bytes, which is verified; without it the body is
        unauthenticated and ``ShotResult.authenticated`` is False. A lost reply is ``LinkLost`` (a shot changes nothing on
        the console); a broken rule is ``LinkProtocolError`` and closes the connection.
        """
        if not 1 <= (screens & 3) <= 3 or screens > 7:
            raise ValueError("screens must ask for the top and/or the bottom screen (1..3, +4 right eye)")
        if fmt not in (0, 1, 2):
            raise ValueError("format 0 is raw, 1 is JPEG, 2 is lossless")
        if not (0 <= quality <= 3 and scale in (1, 2)):
            raise ValueError("quality is 0 to 3 and scale is 1 or 2")
        if self.hello is None or self.hello.version != frames.VERSION:
            raise LinkUnsupported("the console speaks another protocol version than this client (3)")
        if not self.hello.caps & CAP_RAW_SHOT:
            raise LinkUnsupported("this fork build has no raw shot (capability bit 1); use the stock screenshot route")
        if fmt == 2 and not self.hello.caps & CAP_LOSSLESS_SHOT:
            raise LinkUnsupported("this fork build has no lossless shot (capability bit 13); ask for raw")
        deadline = self._clock.now() + deadline_s
        began = time.perf_counter()
        self._send(frames.T_SHOT, frames.encode_shot_request(screens, fmt, quality, scale), frames.SHOT_FLAG_HASH if hashed else 0)
        first = self._recv(deadline=deadline)
        header_at = time.perf_counter()
        if first.type == frames.T_ERR:
            self._raise_console_error(first)
        if first.type != frames.T_OK:
            raise self._violation(f"expected OK after SHOT, got type {first.type:#x}")
        headers = self._parse_headers(first.payload, screens, jpeg=fmt == 1, scale=scale, coded=fmt == 2)
        got = {h.screen for h in headers}
        for bit, screen in ((frames.SCREEN_TOP, 0), (frames.SCREEN_BOTTOM, 1)):
            if screens & bit and screen not in got:  # screen 2 (right eye) may be absent in 2D
                raise self._violation(f"the console left out the image of screen {screen}, which was asked for")
        if fmt == 2:  # the headers give the decoded size; the wire is shorter, and END says where it stops
            cap = sum(lossless.max_wire_bytes(h.lines, h.length // h.lines // 240) for h in headers)
            body, end_frame = self._read_until_end(cap, deadline)
            result = self._finish(headers, body, hashed, deadline, end=end_frame)
        else:
            declared = sum(h.length for h in headers)
            body = self._read_body(declared, deadline)
            result = self._finish(headers, body, hashed, deadline)
        done = time.perf_counter()
        convert_ms = result.phases.get("convert", 0.0)
        result.phases.update(
            request_to_header=(header_at - began) * 1000, body_to_end=(done - header_at) * 1000 - convert_ms
        )
        return result

    def shot_exact(
        self,
        screens: int = frames.SCREEN_TOP | frames.SCREEN_BOTTOM,
        *,
        hashed: bool = True,
        deadline_s: float = SHOT_DEADLINE_S,
    ) -> ShotResult:
        """A shot whose pixels are exact (templates compare them): lossless when the console reports capability bit 13
        (fewer bytes, the same pixels as raw), else raw. A console that answers UNSUPPORTED to the lossless form anyway is
        asked again for raw on the same connection with the time that is left of ``deadline_s``; the note says which one was used."""
        if self.hello is not None and self.hello.caps & CAP_LOSSLESS_SHOT:
            ends = self._clock.now() + deadline_s
            try:
                return self.shot(screens, fmt=2, hashed=hashed, deadline_s=deadline_s)
            except ConsoleError as exc:
                if exc.name != "UNSUPPORTED":
                    raise
                got = self.shot(screens, hashed=hashed, deadline_s=max(ends - self._clock.now(), 0.001))
                got.notes.append("lossless refused (UNSUPPORTED); raw shot instead")
                return got
        return self.shot(screens, hashed=hashed, deadline_s=deadline_s)

    def _parse_headers(
        self, payload: bytes, screens: int, jpeg: bool = False, scale: int = 1, coded: bool = False
    ) -> list[ImageHeader]:
        """Image headers of a SHOT OK (the count is length / 21), each checked against what was asked for."""
        if len(payload) == 0 or len(payload) % frames.IMAGE_HEADER_LEN != 0:
            raise self._violation("SHOT OK is not a whole number of image headers")
        asked = {
            0: bool(screens & frames.SCREEN_TOP),
            1: bool(screens & frames.SCREEN_BOTTOM),
            2: bool(screens & frames.SCREEN_RIGHT_EYE),
        }
        headers: list[ImageHeader] = []
        seen: set[int] = set()
        last = -1
        split = False
        for start in range(0, len(payload), frames.IMAGE_HEADER_LEN):
            header = frames.decode_image_header(payload[start : start + frames.IMAGE_HEADER_LEN])
            bpp = frames.FORMAT_BYTES.get(header.fmt - frames.FORMAT_LOSSLESS_BASE if coded else header.fmt)
            split = split or bool(header.flags & frames.IMAGE_FLAG_SPLIT)
            if jpeg:  # format 16 only when JPEG was asked: stride 0, the real length of one JPEG, 1 to 65,512 bytes
                if (
                    not asked.get(header.screen)
                    or header.screen in seen
                    or header.fmt != frames.FORMAT_JPEG
                    or header.stride != 0
                    or not 1 <= header.length <= JPEG_MAX_BYTES
                    or header.pixels not in (240, 120)
                    or bool(header.flags & frames.IMAGE_FLAG_HALF) != (scale == 2)  # HALF must match the scale asked
                    or header.lines not in LINE_COUNTS + tuple(n // 2 for n in LINE_COUNTS)
                ):
                    raise self._violation("an image header breaks the rules of PROTOCOL.md section 9")
                if header.screen < last and not header.flags & frames.IMAGE_FLAG_SPLIT:
                    raise self._violation("an image header breaks the rules of PROTOCOL.md section 9")
                seen.add(header.screen)
                last = header.screen
                headers.append(header)
                continue
            if (
                not asked.get(header.screen)
                or header.screen in seen  # a screen is never given twice, in any mode
                or bpp is None
                or header.pixels != 240
                or header.lines not in LINE_COUNTS
                or header.stride < header.pixels * bpp
                or (coded and header.stride != header.pixels * bpp)  # the pad is dropped: the stride is the pixels' bytes
                or header.length != header.stride * header.lines
                or header.length > MAX_SCREEN_BYTES
            ):
                raise self._violation("an image header breaks the rules of PROTOCOL.md section 9")
            if header.screen < last and not header.flags & frames.IMAGE_FLAG_SPLIT:
                raise self._violation("an image header breaks the rules of PROTOCOL.md section 9")  # whole and strip: ascending
            seen.add(header.screen)
            last = header.screen
            headers.append(header)
        if split and not all(h.flags & frames.IMAGE_FLAG_SPLIT for h in headers):
            raise self._violation("an image header breaks the rules of PROTOCOL.md section 9")  # split marks every screen of its shot
        return headers

    def _read_body(self, declared: int, deadline: float) -> bytes:
        """DATA frames until an END is next; the byte count is held to ``declared`` and an overrun closes the connection."""
        chunks: list[bytes] = []
        got = 0
        while got < declared:
            frame = self._recv(allow_data=True, deadline=deadline)
            if frame.type == frames.T_ERR:
                self.close()
                self._raise_console_error(frame)
            if frame.type != frames.T_DATA:
                raise self._violation("the shot ended before the declared bytes arrived")
            got += len(frame.payload)
            if got > declared:
                raise self._violation("DATA overran the size the image headers declared")
            chunks.append(frame.payload)
        return b"".join(chunks)

    def _read_until_end(self, cap: int, deadline: float) -> tuple[bytes, Frame]:
        """DATA frames until the END arrives (a lossless shot's length is not in its headers); more than ``cap`` bytes, the
        most the headers allow, closes the connection. Returns the bytes and the END frame."""
        chunks: list[bytes] = []
        got = 0
        while True:
            frame = self._recv(allow_data=True, deadline=deadline)
            if frame.type == frames.T_ERR:
                self.close()
                self._raise_console_error(frame)
            if frame.type == frames.T_END:
                return b"".join(chunks), frame
            if frame.type != frames.T_DATA:
                raise self._violation("the shot ended before the END frame")
            got += len(frame.payload)
            if got > cap:
                raise self._violation("DATA overran the size the image headers allow")
            chunks.append(frame.payload)

    def _finish(
        self, headers: list[ImageHeader], body: bytes, hashed: bool, deadline: float, end: Frame | None = None
    ) -> ShotResult:
        if end is None:
            end = self._recv(allow_data=True, deadline=deadline)  # allow_data only to name an overrun as such below
        if end.type == frames.T_DATA:
            raise self._violation("DATA after the declared bytes")
        if end.type == frames.T_ERR:
            self.close()
            self._raise_console_error(end)
        if end.type != frames.T_END:
            raise self._violation("expected END after the data")
        try:
            total, digest = frames.decode_end(end.payload)
        except FrameError as exc:
            raise self._violation(str(exc)) from exc
        if total != len(body):
            raise self._violation("END total does not match the bytes received")
        has_hash = bool(end.flags & frames.END_FLAG_HASH)
        if has_hash != (digest is not None):
            raise self._violation("END hash flag and payload disagree")
        if hashed and digest is None:
            raise self._violation("the END carries no hash although one was asked for")
        body_sha = hashlib.sha256(body)  # once: the END check and ShotResult.payload_sha256 share it
        authenticated = False
        if digest is not None:
            if digest != body_sha.digest():
                raise self._violation("the SHA-256 in END does not match the DATA bytes")
            authenticated = True
        pixels: dict[str, Pixels] = {}
        out_headers: dict[str, ImageHeader] = {}
        offset = 0
        convert_began = time.perf_counter()
        for header in headers:
            try:
                if header.fmt >= frames.FORMAT_LOSSLESS_BASE:
                    base = header.fmt - frames.FORMAT_LOSSLESS_BASE
                    native, offset = lossless.decode_screen(
                        body, offset, header.lines, frames.FORMAT_BYTES[base], coded_ok=base in (1, 2)  # BGR8 and RGB565 only
                    )
                    plain = ImageHeader(
                        header.screen, base, header.pixels, header.lines, header.stride, header.flags, header.length, header.tick
                    )
                    pixels[SCREEN_NAMES[header.screen]] = to_pixels(plain, native)
                    out_headers[SCREEN_NAMES[header.screen]] = header
                    continue
                if header.fmt == frames.FORMAT_JPEG:
                    width, height, red, green, blue = jpegdec.decode(
                        body[offset : offset + header.length], (header.pixels, header.lines)
                    )
                    pixels[SCREEN_NAMES[header.screen]] = upright(red, green, blue, header.pixels, header.lines)
                else:
                    pixels[SCREEN_NAMES[header.screen]] = to_pixels(header, body[offset : offset + header.length])
            except (ConvertError, jpegdec.JpegError, lossless.LosslessError) as exc:
                raise self._violation(str(exc)) from exc
            out_headers[SCREEN_NAMES[header.screen]] = header
            offset += header.length
        if any(h.fmt >= frames.FORMAT_LOSSLESS_BASE for h in headers) and offset != len(body):
            raise self._violation("lossless blocks end before the DATA bytes do")
        return ShotResult(
            pixels, out_headers, authenticated, bool(end.flags & frames.END_FLAG_LATE_TORN), total,
            phases={"convert": (time.perf_counter() - convert_began) * 1000},
            payload_sha256=body_sha.hexdigest(),
        )  # fmt: skip


# ================================================================================================================ results
class ResultKind(str, Enum):
    """The four classes of PLAN 9.3. UNKNOWN is the only one that latches, until a human clears it at the guard."""

    OK = "OK"
    REFUSED = "REFUSED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class Settled:
    """A result kind and its proof. ``code`` is a short stable word (``not_received``, ``link_lost``, a console error name
    in lower case, ``no_reconnect`` ...); ``proof`` says what established it (``op_query:done_ok``, ``boot_count+1``,
    ``console_reply``); ``message`` is for people. ``reply`` is the console's OK payload when there was one."""

    kind: ResultKind
    code: str
    proof: str
    message: str = ""
    reply: bytes = b""
    value: object = None
    detail: int = 0  # the console's ERR detail word (a console error only); never put in text for the model

    @property
    def latches(self) -> bool:
        """True for UNKNOWN: the caller must record it in the guard's list, and only a human clears it."""
        return self.kind is ResultKind.UNKNOWN


@dataclass(frozen=True)
class RadioOffSent:
    """A ``RADIO_OFF`` that went out. ``pre`` is the STATUS read just before it (the boot count, the job, bytes 110, 111, 118, 130
    and 131); ``t0`` the clock time of the OK (or of the loss); ``reply`` is ``(seconds taken, stop bits)`` or None when the reply
    was lost or unreadable."""

    op_id: bytes
    pre: frames.Status
    t0: float
    reply: tuple[int, int] | None


@dataclass(frozen=True)
class RadioFacts:
    """What the console said when it came back after a ``RADIO_OFF``: its STATUS and the OP_QUERY answer (None when the boot
    count had changed, so the op id says nothing), and the seconds from ``t0`` to the first connection that passed AUTH."""

    status: frames.Status
    op_state: frames.OpState | None
    op_code: int
    back_after_s: float


def can_power_off(hello: "frames.Hello | None") -> bool:
    """Whether the module that answered with ``hello`` can switch off; no HELLO is no."""
    return hello is not None and bool(hello.caps & CAP_POWER_OFF_BIT)


@dataclass(frozen=True)
class PowerSent:
    """A power off that went out: ``reply_lost`` when no OK came back."""

    op_id: bytes
    boot_count: int
    reply_lost: bool


@dataclass(frozen=True)
class PowerHeard:
    """What was heard after a power off. ``heard`` False: silent to the end. ``status`` None with ``heard``: the console answered
    the connection and could not be read."""

    heard: bool
    status: frames.Status | None = None
    op_state: frames.OpState | None = None
    op_code: int = 0


def _ok(proof: str, message: str = "", reply: bytes = b"") -> Settled:
    return Settled(ResultKind.OK, "ok", proof, message, reply)


def _failed(code: str, proof: str, message: str = "") -> Settled:
    return Settled(ResultKind.FAILED, code, proof, message)


def _refused(code: str, message: str = "") -> Settled:
    return Settled(ResultKind.REFUSED, code, "nothing_sent", message)


def _unknown(code: str, message: str) -> Settled:
    return Settled(ResultKind.UNKNOWN, code, "none", message)


#: LF-CLOSE (LAUNCH-FIX-PLAN 7): no APP_CLOSE answer is ever OK; the process ending does not update HOME's record.
HOME_UNPROVEN_TEXT = "APP_CLOSE was answered OK: the process ended; HOME's state is unproven: look at HOME and close the card from HOME"


def settle_console_error(exc: ConsoleError) -> Settled:
    """Class of an ERR the console sent as the reply to a command (PLAN 9.3 rows 2 and 5): the reply itself proves what
    state the console is in, so FAILED with the console's code. A code this build does not know is UNKNOWN."""
    try:
        code = frames.ErrorCode(exc.code)
    except ValueError:
        return _unknown(f"error_{exc.code}", f"the console answered an error code this client does not know ({exc.code})")
    if code is frames.ErrorCode.TORN:  # a flag in image headers, never an ERR
        return _unknown("error_torn", "the console answered ERR TORN, which is not an error code")
    return Settled(ResultKind.FAILED, code.name.lower(), "console_reply", str(exc), detail=exc.detail)


def settle_connect_error(exc: LinkError) -> Settled:
    """Class of a failure to connect: only HELLO and AUTH went out, so nothing on the console changed."""
    if isinstance(exc, LinkNotPaired):
        return _refused("not_paired", str(exc))
    if isinstance(exc, LinkInert):
        return _refused("inert", str(exc))
    if isinstance(exc, LinkBadKey):
        return _refused("bad_key", str(exc))
    if isinstance(exc, LinkUnsupported):
        return _refused("unsupported", str(exc))
    if isinstance(exc, ConsoleError):
        return settle_console_error(exc)
    if isinstance(exc, LinkUnreachable):
        return _failed("unreachable", "nothing_sent", str(exc))
    return _failed("link_lost", "nothing_sent", str(exc))


# ================================================================================================================ the ops
@dataclass
class Op:
    """One state-changing command, as far as settling needs to know it.

    ``check`` is the proof for a command the console says it ``started`` but never finished: True (the change is there)
    is OK, False (it is not) is FAILED, None (cannot tell) or no ``check`` at all is UNKNOWN. A file write passes
    FS_HASH of the target, FS_DELETE / FS_MKDIR / FS_RENAME an FS_STAT; an install or a title delete passes none.
    ``verify`` is the tool's own proof after the console answered OK: it gets the OK as a ``Settled`` and returns the
    final one (UNKNOWN when it cannot confirm). ``reconnect_s`` is how long to try for a reconnect (30 s; 600 s inside a
    folder copy; 120 s for REBOOT, which also sets ``reboot``).
    """

    op_id: bytes
    name: str
    frame_type: int
    role: int = frames.ROLE_CONTROL
    check: Callable[[Link], bool | None] | None = None
    verify: Callable[[Link, Settled], Settled] | None = None
    reconnect_s: float = RECONNECT_S
    reboot: bool = False
    # A ``reboot`` op only: what is still to prove once the boot count shows the restart. Without it the restart is the proof.
    after_restart: Callable[[Link], Settled] | None = None
    # PROTOCOL.md 11: ``done ok`` after a lost reply proves the command ran, not what it did. This reads STATUS and says what
    # became of it (ARM / DISARM: bytes 110 and 111).
    on_done_ok: Callable[[frames.Status], Settled] | None = None
    # ``started`` for ARM / DISARM / SELF_REMOVE: same boot count, ask again (the worker is on it). A newer boot count is
    # UNKNOWN, or FAILED when ``new_boot_failed`` (the start-up recovery wrote ``cancel``).
    ask_again: bool = False
    new_boot_failed: bool = False
    budget_end: float | None = None  # clock time by which the caller's budget ends; settle never runs past it (review M9 S3)
    # An install the connection dropped under: the console's drop path (cmd_title_session_gone, then the worker's cancel line)
    # runs a moment after the Mac reconnects, so a `started` answer with no job running is asked again for this long before
    # it is called unproven. A power cut never writes the line, so the wait ends in the same UNKNOWN (M7-2 review S6).
    started_wait_s: float = 0.0
    # ``started`` with ``ask_again``: how long the same boot count is asked again before UNKNOWN (PENDING_S unless the op's own row says more).
    ask_again_s: float = PENDING_S
    # ``started`` with ``ask_again`` and a newer boot count: the op's own answer (APP_LAUNCH FAILED ``rebooted``, APP_CLOSE OK). Wins over ``new_boot_failed``.
    on_new_boot: Callable[[frames.Status], Settled] | None = None

    def __post_init__(self) -> None:
        if len(self.op_id) != frames.OP_ID_LEN:
            raise ValueError("an op id is 16 bytes")

    @property
    def boot_count(self) -> int:
        """The boot count inside the op id (what the Mac last read in STATUS)."""
        return int.from_bytes(self.op_id[:4], "little")


class _OutOfBudget(Exception):
    """Inside ``settle``: the caller's budget ended while a poll loop was still waiting."""


class _Unsettled(Exception):
    """Inside ``settle``: the question could not be put to the console (no reconnect in time)."""


def _arm_from_status(name: str, bits: int, disarm: bool, status: frames.Status) -> Settled:
    """PROTOCOL.md 11, ``done ok`` for ARM / DISARM after a lost reply: STATUS bytes 110 (input) and 111 (debugger) stand in
    for the reply, for each service asked. ARM: 2 started, 1 already on, 0 FAILED "off at the check" (the byte is the state at
    the read, not the command's result, so the text never says the start failed). DISARM: 0 stopped, 1 not ours, 2 FAILED still
    on. A byte that is 0xFF, not carried or an anomaly (None) is UNKNOWN, which wins over FAILED."""
    seen = {"input": status.input_arm if bits & 1 else 0, "debugger": status.debugger_arm if bits & 2 else 0}
    asked = [(svc, seen[svc]) for svc, bit in (("input", 1), ("debugger", 2)) if bits & bit]
    value = tuple(v for _svc, v in asked)
    if any(v is None for _svc, v in asked):
        return _unknown("arm_byte_unreadable", f"{name} was answered done ok, but STATUS does not say what each service did")
    bad = [svc for svc, v in asked if (v == 2 if disarm else v == 0)]
    if bad:
        what = "still on" if disarm else "off at the check"
        return Settled(ResultKind.FAILED, "still_on" if disarm else "off_at_check", "status_byte",
                       f"{name}: {', '.join(bad)} {what}", value=value)
    notes = [f"{svc} {'not ours, left alone' if disarm else 'already on'}" for svc, v in asked if v == 1]
    return Settled(ResultKind.OK, "ok", "status_byte", f"{name} done" + (f" ({'; '.join(notes)})" if notes else ""), value=value)


# ================================================================================================================ the link
class Link:
    """The three roles, reconnect, op ids and settling. One thread at a time.

    ``client(role)`` returns a connected, recently-live ``LinkClient`` for the role (it connects on first use and again
    after a loss). ``run(op, body)`` sends a state-changing command and returns a ``Settled``; a reply that is lost goes
    to ``settle(op)``. ``read_only(role, fn)`` runs a read-only call and turns a lost reply into FAILED ``link_lost``.
    """

    def __init__(
        self,
        target: LinkTarget,
        *,
        clock: Clock = SYSTEM_CLOCK,
        random_bytes: Callable[[int], bytes] = os.urandom,
        connect_timeout: float = CONNECT_TIMEOUT_S,
        io_timeout: float = IO_TIMEOUT_S,
        neutral_step: Callable[[], object] | None = None,
    ) -> None:
        self.target = target
        self.clock = clock
        self._neutral_step = neutral_step  # PLAN 4.3: sends the neutral packets and waits; run before every input DISARM
        self._random = random_bytes
        self._connect_timeout, self._io_timeout = connect_timeout, io_timeout
        self._clients: dict[int, LinkClient] = {}
        self._last_status: frames.Status | None = None
        self._status_observers: list[Callable[[frames.Status], None]] = []
        self._limit: float | None = None

    @property
    def last_status(self) -> frames.Status | None:
        """The newest STATUS this link read (op ids and settling read it), or None."""
        return self._last_status

    def add_status_observer(self, callback: Callable[[frames.Status], None]) -> Callable[[], None]:
        """Call ``callback(status)`` with each STATUS this link reads (a catch session watches the boot count; KIT-PLAN S5).
        Returns the function that removes it (safe to call twice). A callback that raises is logged and never stops the read."""
        self._status_observers.append(callback)

        def remove() -> None:
            if callback in self._status_observers:
                self._status_observers.remove(callback)

        return remove

    def _observed(self, status: frames.Status) -> frames.Status:
        self._note_status(status)
        return status

    def _note_status(self, status: frames.Status) -> None:
        self._last_status = status
        for callback in list(self._status_observers):
            try:
                callback(status)
            except Exception:  # noqa: BLE001 - an observer's fault never fails the read
                LOG.exception("a STATUS observer failed")

    # ---- roles and reconnect ---------------------------------------------------------------------------------
    def _new_client(self, role: int) -> LinkClient:
        client = LinkClient(
            self.target.host, self.target.port, self.target.key, role=role, connect_timeout=self._connect_timeout,
            io_timeout=self._io_timeout, random_bytes=self._random, clock=self.clock,
        )  # fmt: skip
        client.limit = self._limit
        return client

    def set_limit(self, end: float | None) -> None:
        """A hard stop (clock time) for every wait of this link, on every connection now and later: the connect, HELLO and AUTH,
        and any reply that has no deadline of its own (STATUS, PING, OP_QUERY, GRANT_LIST, a range read). A wait that reaches it
        ends ``LinkLost`` (a connect that cannot start, ``LinkUnreachable``), so the worker thread is back by the gate's
        deadline. Classing is unchanged: a state-changing command cut by it goes to ``settle``, which is UNKNOWN when unproven."""
        self._limit = end
        for client in self._clients.values():
            client.limit = end

    def client(self, role: int = frames.ROLE_CONTROL) -> LinkClient:
        """A connected client for ``role``. A connection quiet for 20 s is pinged first, and replaced if it is dead, so a
        state-changing command does not go into a socket the console has already closed. Raises the connect errors of
        ``LinkClient.connect`` (``LinkUnreachable``, ``LinkNotPaired``, ``LinkInert``, ``LinkBadKey``, ``ConsoleError``
        BUSY when the role is taken, ``LinkLost``, ``LinkProtocolError``)."""
        client = self._clients.get(role)
        if client is not None and client.is_open and client.idle_s > IDLE_PING_S:
            try:
                client.ping()
            except LinkError:
                client.close()
        if client is None or not client.is_open:
            client = self._new_client(role)
            client.connect()
            self._clients[role] = client
        return client

    def close_role(self, role: int) -> None:
        """Close the connection of one role (safe when it is not open)."""
        client = self._clients.pop(role, None)
        if client is not None:
            client.close()

    def close(self) -> None:
        """Close all three connections."""
        for role in list(self._clients):
            self.close_role(role)

    def __enter__(self) -> Link:
        return self

    def __exit__(self, *_exc: type[BaseException] | BaseException | TracebackType | None) -> None:
        self.close()

    def keepalive(self) -> None:
        """PING every open connection (the console closes one that is silent for 60 s); a dead one is closed and will be
        reconnected on next use. The server calls this about every 20 s."""
        for role in list(self._clients):
            client = self._clients[role]
            if client.is_open:
                try:
                    client.ping()
                except LinkError:
                    self.close_role(role)

    # ---- op ids ----------------------------------------------------------------------------------------------
    def new_op_id(self, *, fresh: bool = False, just_read: bool = False) -> bytes:
        """Boot count and journal line as the Mac last read them in STATUS, then 8 random bytes. ``fresh`` reads STATUS
        now (a REBOOT needs the boot count to be today's); with ``just_read`` the STATUS this very connection read a moment ago,
        with nothing sent since, stands for it. Raises the connect errors and ``LinkLost`` when STATUS fails."""
        if fresh or self._last_status is None:
            client = self.client()
            self._note_status((client.just_read_status() if just_read else None) or client.status_info())
        return frames.make_op_id(self._last_status.boot_count, self._last_status.journal_line, self._random(8))

    # ---- read-only calls -------------------------------------------------------------------------------------
    def read_only(self, role: int, call: Callable[[LinkClient], object]) -> Settled:
        """Run a read-only call (SHOT, FS_LIST, STATUS ...) and class it. A lost reply is FAILED ``link_lost`` (the console
        did not change); an ERR is FAILED with its code; a failed connect is REFUSED or FAILED as for a command. The result
        is in ``Settled.value``. Never UNKNOWN for a lost reply (PLAN 9.3 row 3)."""
        try:
            client = self.client(role)
            value = call(client)
        except ConsoleError as exc:
            return settle_console_error(exc)
        except (LinkNotPaired, LinkInert, LinkBadKey, LinkUnreachable) as exc:
            return settle_connect_error(exc)
        except (LinkLost, LinkProtocolError) as exc:
            self.close_role(role)
            return _failed("link_lost", "read_only", str(exc))
        except FrameError as exc:  # a reply that does not decode (empty, overlong): the connection is not trusted any more
            self.close_role(role)
            return _failed("protocol", "read_only", f"the console's reply could not be read: {exc}")
        return Settled(ResultKind.OK, "ok", "console_reply", value=value)

    # ---- state-changing commands -----------------------------------------------------------------------------
    def run(self, op: Op, body: bytes) -> Settled:
        """Send a state-changing command (``body`` starts with the op id) and class the outcome by PLAN 9.3.

        Not connected, not paired or a local problem: REFUSED or FAILED, nothing sent. An ERR: FAILED with the console's code.
        OK: OK after ``op.verify``. A reply that is lost, stalled or broken: ``settle(op)``.
        """
        if body[: frames.OP_ID_LEN] != op.op_id:
            raise ValueError("the command body must start with the op id")
        try:
            client = self.client(op.role)
        except LinkError as exc:
            return settle_connect_error(exc)
        if op.budget_end is not None and self.clock.now() >= op.budget_end:  # the connect used it up: nothing sent (review M4 r3-s1)
            return _refused("no_budget", f"{op.name} was not sent: the tool's time is used up")
        silence_s = LOST_S
        if op.budget_end is not None:  # the wait for the reply is cut at the tool's budget too (review M4 S1)
            silence_s = min(LOST_S, max(op.budget_end - self.clock.now(), 0.0))
        try:
            reply = client.call_s(op.frame_type, body, silence_s=silence_s, deadline=op.budget_end)
        except ConsoleError as exc:
            return settle_console_error(exc)
        except (LinkLost, LinkProtocolError):
            self.close_role(op.role)
            return self._settle_guarded(op)
        except Exception as exc:  # noqa: BLE001 - the frame may have gone out: never FAILED (review M4 S2)
            self.close_role(op.role)
            return _unknown("internal_after_send", f"{op.name} may have run; unexpected {type(exc).__name__} after the send")
        result = _ok("console_reply", reply=reply)
        if op.verify is None:
            return result
        try:
            return op.verify(self, result)
        except Exception as exc:  # noqa: BLE001
            return _unknown("internal_after_send", f"{op.name} was answered OK; its proof raised {type(exc).__name__}")

    def _settle_guarded(self, op: Op) -> Settled:
        """``settle`` for a command that went out: an exception nobody expected is UNKNOWN, never FAILED."""
        try:
            return self.settle(op)
        except Exception as exc:  # noqa: BLE001
            self.close_role(op.role)
            return _unknown("internal_after_send", f"{op.name} may have run; unexpected {type(exc).__name__} while settling")

    def settle(self, op: Op, *, since: float | None = None) -> Settled:
        """The lost-reply rules of PLAN 9.3 / PROTOCOL.md 11 as one function: reconnect (within ``op.reconnect_s``), ask
        OP_QUERY, and class the answer with its proof.

        done ok: OK. done with error, cancelled: FAILED (the line proves it). not seen: FAILED ``not_received``. unknown, or
        an id older than the ring: UNKNOWN. ``pending``: asked again every second for 60 s, then UNKNOWN. ``started``: wait
        while the console's STATUS shows a job still running, then ``op.check`` (True OK, False FAILED, else UNKNOWN; no
        check, as for an install, is UNKNOWN). No reconnect in time: UNKNOWN. A REBOOT is settled by the boot count.
        The op's own connection is closed first: a command still queued on it is then removed by the console and never
        runs, which the answer ``not seen`` confirms.
        """
        started = self.clock.now() if since is None else since
        self.close_role(op.role)
        try:
            if op.reboot:
                return self._settle_reboot(op, started)
            return self._settle_by_query(op, started)
        except _Unsettled as exc:
            return _unknown("no_reconnect_in_budget" if self._clipped(op, started) else "no_reconnect", str(exc))
        except _OutOfBudget as exc:
            return _unknown("no_reconnect_in_budget", str(exc))

    @staticmethod
    def _window_end(op: Op, started: float) -> float:
        """Clock time at which the reconnecting stops: ``op.reconnect_s`` after the loss, cut at the caller's budget."""
        end = started + op.reconnect_s
        return end if op.budget_end is None else min(end, op.budget_end)

    def _clipped(self, op: Op, started: float) -> bool:
        """True when the window was cut by the caller's budget and that cut is what ended the wait."""
        return op.budget_end is not None and op.budget_end < started + op.reconnect_s and self.clock.now() + POLL_S > op.budget_end

    def _check_budget(self, op: Op) -> None:
        """Inside a settle loop: stop (UNKNOWN, never weaker) when the caller's budget has no room for another poll."""
        if op.budget_end is not None and self.clock.now() + POLL_S > op.budget_end:
            raise _OutOfBudget(f"{op.name} is not settled and the tool's time is used up")

    # -- internals of settle
    def _control(self, deadline: float, what: str) -> LinkClient:
        """A control connection, trying again every second until ``deadline`` (clock time). A role still held by the dead
        session (ERR BUSY) is retried too. A console that is not paired, inert or refuses the key can no longer be asked."""
        while True:
            try:
                return self.client(frames.ROLE_CONTROL)
            except (LinkNotPaired, LinkInert, LinkBadKey) as exc:
                raise _Unsettled(f"cannot ask the console {what}: {exc}") from exc
            except ConsoleError as exc:
                if exc.code != frames.ErrorCode.BUSY:
                    raise _Unsettled(f"cannot ask the console {what}: {exc}") from exc
            except (LinkUnreachable, LinkLost, LinkProtocolError):
                pass
            if self.clock.now() + POLL_S > deadline:
                raise _Unsettled(f"no reconnect to ask {what} within {deadline - self.clock.now():.0f} s of the window")
            self.clock.sleep(POLL_S)

    def _ask(self, op: Op, deadline: float) -> tuple[frames.OpState, int]:
        """OP_QUERY with reconnects; ``deadline`` bounds the reconnecting."""
        while True:
            client = self._control(deadline, f"about {op.name}")
            try:
                return client.op_query(op.op_id)
            except ConsoleError as exc:
                self.close_role(frames.ROLE_CONTROL)
                raise _Unsettled(f"the console cannot answer OP_QUERY: {exc}") from exc
            except (LinkLost, LinkProtocolError):
                self.close_role(frames.ROLE_CONTROL)
                self._wait_or_give_up(deadline, op)

    def _wait_or_give_up(self, deadline: float, op: Op) -> None:
        """After a connection that came up and then failed: wait a second and try again, or give up at the deadline."""
        if self.clock.now() + POLL_S > deadline:
            raise _Unsettled(f"the console does not answer about {op.name} before the window ends")
        self.clock.sleep(POLL_S)

    def _status(self, op: Op, deadline: float) -> frames.Status:
        while True:
            client = self._control(deadline, f"about {op.name}")
            try:
                status = client.status_info()
            except ConsoleError as exc:
                self.close_role(frames.ROLE_CONTROL)
                raise _Unsettled(f"the console cannot answer STATUS: {exc}") from exc
            except (LinkLost, LinkProtocolError):
                self.close_role(frames.ROLE_CONTROL)
                self._wait_or_give_up(deadline, op)
                continue
            self._note_status(status)
            return status

    def _settle_by_query(self, op: Op, started: float) -> Settled:
        pending_since: float | None = None
        running_since: float | None = None
        again_since: float | None = None
        job_ended = False
        quiet_since: float | None = None
        while True:
            state, code = self._ask(op, self._window_end(op, started))
            if state is frames.OpState.DONE_OK:
                done = _ok("op_query:done_ok", f"{op.name} finished on the console")
                if op.on_done_ok is None:
                    return done
                return op.on_done_ok(self._status(op, self._window_end(op, started)))
            if state is frames.OpState.DONE_ERROR:
                return _failed(frames.error_name(code).lower(), "op_query:done_error", f"{op.name} ended with an error")
            if state is frames.OpState.CANCELLED:
                return _failed("cancelled", "op_query:cancelled", f"{op.name} was undone or never committed")
            if state is frames.OpState.NOT_SEEN:
                return _failed("not_received", "op_query:not_seen", f"the console never received {op.name}")
            if state is frames.OpState.UNKNOWN:
                return _unknown("op_unknown", f"the console cannot say what became of {op.name}")
            if state is frames.OpState.PENDING:
                pending_since = self.clock.now() if pending_since is None else pending_since
                if self.clock.now() - pending_since >= PENDING_S:
                    return _unknown("pending_timeout", f"{op.name} stayed pending for {PENDING_S:g} s")
                self._check_budget(op)
                self.clock.sleep(POLL_S)
                continue
            # started: still running, or ended without a closing line
            status = self._status(op, self._window_end(op, started))
            if op.ask_again:
                if status.boot_count != op.boot_count:
                    if op.on_new_boot is not None:
                        return op.on_new_boot(status)
                    if op.new_boot_failed:
                        return _failed("cancelled", "boot_count:newer", f"{op.name} started, the console restarted and the start-up recovery undid it")
                    return _unknown("started_new_boot", f"{op.name} started and the console restarted since: not provably done")
                again_since = self.clock.now() if again_since is None else again_since
                if self.clock.now() - again_since >= op.ask_again_s:
                    return _unknown("started_timeout", f"{op.name} stayed started for {op.ask_again_s:g} s")
                self._check_budget(op)
                self.clock.sleep(POLL_S)
                continue
            if status.job != 0:
                running_since = self.clock.now() if running_since is None else running_since
                if status.call_seconds > STALL_S:
                    return _unknown("stalled", f"{op.name} is inside one SD or AM call of {status.call_seconds} s")
                if self.clock.now() - running_since > RUNNING_WAIT_MAX_S:
                    return _unknown("still_running", f"{op.name} was still running after {RUNNING_WAIT_MAX_S:g} s")
                self._check_budget(op)
                self.clock.sleep(POLL_S)
                continue
            if running_since is not None and not job_ended:
                job_ended = True  # N5: the job is over; ask once more, the answer is often `done ok` (no check needed)
                continue
            if op.started_wait_s > 0.0:
                quiet_since = self.clock.now() if quiet_since is None else quiet_since
                if self.clock.now() - quiet_since < op.started_wait_s:
                    self._check_budget(op)
                    self.clock.sleep(POLL_S)
                    continue
            return self._prove_started(op)

    def _prove_started(self, op: Op) -> Settled:
        if op.check is None:
            return _unknown("started_no_proof", f"{op.name} began and no read-only call can show how it ended")
        try:
            verdict = op.check(self)
        except LinkError as exc:
            self.close_role(frames.ROLE_CONTROL)
            return _unknown("check_failed_to_run", f"the proof for {op.name} could not be read: {exc}")
        except Exception as exc:  # noqa: BLE001 - the op started; a broken check proves nothing (review M4 S2)
            return _unknown("check_raised", f"the proof for {op.name} raised {type(exc).__name__}")
        if verdict is True:
            return _ok("check", f"{op.name} is in place")
        if verdict is False:
            return _failed("not_in_place", "check", f"{op.name} began but its result is not there")
        return _unknown("check_inconclusive", f"the proof for {op.name} could not tell")

    def _settle_reboot(self, op: Op, started: float) -> Settled:
        """REBOOT: the boot count in STATUS one higher is the proof. The same boot count with a ``not seen``, ``cancelled`` or
        error answer is FAILED; a higher jump, or no change within the window, is UNKNOWN."""
        deadline = self._window_end(op, started)
        while True:
            status = self._status(op, deadline)
            if status.boot_count == op.boot_count + 1:
                if op.after_restart is None:
                    return _ok("boot_count+1", "the console restarted")
                return op.after_restart(self)
            if status.boot_count != op.boot_count:
                return _unknown("boot_count_jump", f"boot count {status.boot_count} after {op.boot_count}: not provably ours")
            state, code = self._ask(op, deadline)
            if state is frames.OpState.NOT_SEEN:
                return _failed("not_received", "op_query:not_seen", f"the console never received {op.name}")
            if state is frames.OpState.CANCELLED:
                return _failed("cancelled", "op_query:cancelled", "the reboot was cancelled")
            if state is frames.OpState.DONE_ERROR:
                return _failed(frames.error_name(code).lower(), "op_query:done_error", f"{op.name} ended with an error")
            if state is frames.OpState.UNKNOWN:
                return _unknown("op_unknown", f"the console cannot say what became of {op.name}")
            if self.clock.now() + POLL_S > deadline:
                if self._clipped(op, started):
                    return _unknown("no_reconnect_in_budget", f"no restart within the tool's time ({op.name})")
                return _unknown("no_restart", f"no restart within {op.reconnect_s:g} s")
            self.clock.sleep(POLL_S)

    # ---- the commands ----------------------------------------------------------------------------------------
    def reboot(self, force: bool = False, budget_s: float | None = None) -> Settled:
        """REBOOT. OK only once the boot count in STATUS is one higher (reconnect within 120 s); the console's own OK is
        a promise, not a proof. ``RUNNING_TITLE`` without ``force`` while an application runs, ``BUSY`` during a bulk job.
        ``budget_s`` is the time the caller has left: the settle never runs past it and ends UNKNOWN ``no_reconnect_in_budget``."""
        if budget_s is not None and budget_s <= 0:
            return _refused("no_budget", "REBOOT was not sent: the tool's time is used up")
        self._run_neutral_step()  # PLAN 4.3 (P12 line): the console stops input itself when it restarts
        budget_end = None if budget_s is None else self.clock.now() + budget_s
        try:
            op_id = self.new_op_id(fresh=True)
        except LinkError as exc:
            return settle_connect_error(exc)
        op = Op(op_id, "REBOOT", frames.T_REBOOT, reconnect_s=RECONNECT_REBOOT_S, reboot=True, budget_end=budget_end,
                verify=lambda link, _ok: link._reboot_proof(op))  # fmt: skip
        return self.run(op, frames.encode_reboot(op_id, force))

    def _reboot_proof(self, op: Op) -> Settled:
        started = self.clock.now()
        try:
            return self._settle_reboot(op, started)
        except _Unsettled as exc:
            return _unknown("no_reconnect_in_budget" if self._clipped(op, started) else "no_reconnect", str(exc))

    def _run_neutral_step(self) -> bool:
        """The neutral step before an input stop the Mac causes: ``DISARM`` of input, ``NET_RELEASE`` and ``REBOOT`` (PLAN 4.3,
        the P12 line). A link built without one skips it here (only an input ``DISARM`` insists, see ``arm``). A failed send
        must not keep a release or a reboot from going: the step finishes its wait either way, and the guard's own exits send neutral too.
        Returns False when a send failed; an input ``DISARM`` then does not go (fail closed, M5-1 B1 / review N3)."""
        if self._neutral_step is None:
            return True
        try:
            self._neutral_step()
        except OSError as exc:
            LOG.warning("the neutral step failed to send: %s", exc)
            return False
        return True

    def arm(self, bits: int, *, disarm: bool = False, budget_s: float | None = None) -> Settled:
        """ARM or DISARM (bits 1 input, 2 debugger). ``value`` is the decoded reply: ``((input state, code), (debugger
        state, code))``. A service that failed (state 3) makes the result FAILED ``arm_failed``. ``budget_s`` is the time the
        caller has left (as for ``net_release``): a lost reply's settle never runs past it and ends UNKNOWN
        ``no_reconnect_in_budget`` (M5-1 B fix 2, S-1: a worker thread cannot be cut by the gate's deadline). With no budget left
        nothing is sent: REFUSED ``no_budget``."""
        name, ftype = ("DISARM", frames.T_DISARM) if disarm else ("ARM", frames.T_ARM)
        if budget_s is not None and budget_s <= 0:
            return _refused("no_budget", f"{name} was not sent: the time for this step is used up")
        if disarm and bits & 1:
            if self._neutral_step is None:  # fail closed (M5-1 B1): no input stop without the neutral step; nothing is sent
                return _refused("no_neutral_step", "DISARM of input was not sent: this link has no neutral step to run before input stops")
            if not self._run_neutral_step():  # three neutral packets 20 ms apart and the 50 ms wait, before input stops (PLAN 4.3)
                return _refused("neutral_failed", "DISARM of input was not sent: the neutral packets before it could not be sent, so input stays on")
        try:
            op_id = self.new_op_id(fresh=True, just_read=True)
            body = frames.encode_arm(op_id, bits)
        except LinkError as exc:
            return settle_connect_error(exc)
        except FrameError as exc:
            return _refused("bad_request", str(exc))

        def verify(_link: Link, ok: Settled) -> Settled:
            try:
                states = frames.decode_arm_reply(ok.reply)
            except FrameError as exc:
                return _unknown("bad_reply", str(exc))
            if any(state == 3 for state, _code in states):
                return Settled(ResultKind.FAILED, "arm_failed", "console_reply", f"{name} failed for a service", ok.reply, states)
            return Settled(ResultKind.OK, "ok", "console_reply", reply=ok.reply, value=states)

        def on_done_ok(status: frames.Status) -> Settled:
            return _arm_from_status(name, bits, disarm, status)

        budget_end = None if budget_s is None else self.clock.now() + budget_s  # after the neutral step: its 50 ms are not the step's
        return self.run(Op(op_id, name, ftype, verify=verify, on_done_ok=on_done_ok, ask_again=True, budget_end=budget_end), body)

    def clock_set(self, local_ms: Callable[[], int], budget_s: float | None = None) -> Settled:
        """CLOCK_SET: the console's clock becomes ``local_ms()`` (ms since 2000, local time), asked for just before the send.
        OK only when the time read back is within ``CLOCK_SLACK_MS`` of ``local_ms()``; ``value`` is ``(sent, before,
        read back, raw)``. A lost reply that OP_QUERY calls done ok is proven by STATUS's clock, ``before`` and ``raw``
        then unknown (None). The console refuses while an application runs. A set the console reports as failed may be half
        done, so the clock is then read from STATUS: FAILED with what it shows, UNKNOWN when it cannot be read."""
        if budget_s is not None and budget_s <= 0:
            return _refused("no_budget", "CLOCK_SET was not sent: the tool's time is used up")
        try:
            op_id = self.new_op_id(fresh=True)
            sent = local_ms()
            if sent not in CLOCK_SANE_MS:
                return _refused("bad_request", "this Mac's clock reads a year before 2024 or after 2049; CLOCK_SET was not sent")
            body = frames.encode_clock_set(op_id, sent)
        except LinkError as exc:
            return settle_connect_error(exc)
        except FrameError as exc:
            return _refused("bad_request", str(exc))

        def proven(ok: Settled, old_ms: int | None, new_ms: int, rtc_ms: int | None) -> Settled:
            facts = (sent, old_ms, new_ms, rtc_ms)
            off_ms = new_ms - local_ms()
            if abs(off_ms) > CLOCK_SLACK_MS:
                return Settled(ResultKind.FAILED, "clock_not_set", ok.proof, f"the console's clock reads {off_ms // 1000} s from the asked time", ok.reply, facts)
            return Settled(ResultKind.OK, "ok", ok.proof, reply=ok.reply, value=facts)

        def verify(_link: Link, ok: Settled) -> Settled:
            try:
                old_ms, new_ms, rtc_ms = frames.decode_clock_reply(ok.reply)
            except FrameError as exc:
                return _unknown("bad_reply", str(exc))
            return proven(ok, old_ms, new_ms, rtc_ms or None)

        def on_done_ok(status: frames.Status) -> Settled:
            return proven(_ok("op_query:done_ok"), None, status.clock_s * 1000, None)

        budget_end = None if budget_s is None else self.clock.now() + budget_s
        op = Op(op_id, "CLOCK_SET", frames.T_CLOCK_SET, verify=verify, on_done_ok=on_done_ok, budget_end=budget_end)
        settled = self.run(op, body)
        if settled.kind is ResultKind.FAILED and settled.code == "io":
            return self._clock_after_failed_set(op, settled, sent, local_ms)
        return settled

    def _clock_after_failed_set(self, op: Op, failed: Settled, sent: int, local_ms: Callable[[], int]) -> Settled:
        """CLOCK_SET answered ``io``: the console sets two clocks one after the other, so one may have moved."""
        try:
            status = self._status(op, self._window_end(op, self.clock.now()))
        except Exception as exc:  # noqa: BLE001 - whatever stops the read, the clock's state is not known
            self.close_role(op.role)
            return _unknown("clock_unread", f"the set failed, maybe half way, and the clock could not be read ({type(exc).__name__})")
        if status.clock_s == 0:
            return _unknown("clock_unread", "the set failed, maybe half way, and STATUS does not give the clock")
        read_ms = status.clock_s * 1000
        message = (f"the console reports that the set failed; the clock may have changed all the same: it now reads "
                   f"{(read_ms - local_ms()) // 1000} s from this Mac's time")
        return Settled(ResultKind.FAILED, failed.code, failed.proof, message, value=(sent, None, read_ms, None))

    def net_release(self, minutes: int, budget_s: float | None = None, *, reply_bound_s: float | None = None) -> Settled:
        """NET_RELEASE: the console hands the network back for ``minutes``. Afterwards it cannot be reached; a lost reply
        is settled only if the console answers again within the minutes plus 60 s, else UNKNOWN. ``budget_s`` is the time the
        caller has left: the settle never runs past it and ends UNKNOWN ``no_reconnect_in_budget`` (earlier than PROTOCOL.md
        11, never weaker; a thread cannot be cut by the gate's deadline). With no budget left nothing is sent: REFUSED
        ``no_budget`` (nit r8). ``reply_bound_s`` (MULTI-CONSOLE 3.1, R2-B2: ``n3ds_group release``) replaces the budget: after the neutral
        step the call waits at most this long for the reply and never runs the reconnect settle (no reply in time is UNKNOWN
        ``no_reconnect_in_budget``, which latches), and the 2 s "still armed" read after an OK is skipped (the group's pre-check
        refused anything held by hand)."""
        if reply_bound_s is not None:
            if budget_s is not None:
                raise ValueError("net_release takes budget_s or reply_bound_s, not both")
            budget_s = reply_bound_s
        if budget_s is not None and budget_s <= 0:
            return _refused("no_budget", "NET_RELEASE was not sent: the tool's time is used up")
        self._run_neutral_step()  # PLAN 4.3 (P12 line): the console ends the link and its input when the network is handed back
        try:
            op_id = self.new_op_id()
            body = frames.encode_net_release(op_id, minutes)
        except LinkError as exc:
            return settle_connect_error(exc)
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        # The console is away for the whole time: a lost reply is settled at the first reconnect after it (PROTOCOL.md 11).
        budget_end = None if budget_s is None else self.clock.now() + max(budget_s, 0.0)
        done = self.run(Op(op_id, "NET_RELEASE", frames.T_NET_RELEASE, reconnect_s=minutes * 60.0 + 60.0, budget_end=budget_end), body)
        return done if reply_bound_s is not None else self._note_still_armed(done)

    def _note_still_armed(self, done: Settled) -> Settled:
        """N2 (M5-1 glue review): the console's disarm before a release is refused while the Rosalina menu is open, and the release
        then goes on with link-armed input or the debugger still on (they hold the network, so it is not given back). After an OK,
        STATUS is read for up to about 2 s (no reconnect; the console may already be away, which says nothing) and names a service that still reads 2 at the end.
        The result stays OK: the console agreed. Only the message grows."""
        if done.kind is not ResultKind.OK:
            return done
        bits = self._release_bits_after_wait()
        if not bits:
            return done
        names = " and ".join(n for n, bit in (("input", 1), ("the debugger", 2)) if bits & bit)
        return replace(done, message=(f"{done.message + '; ' if done.message else ''}{names} still on from the link: the console's stop "
                                      "was refused (the Rosalina menu may be open), so the network may not be given back. Close the menu "
                                      "and stop it with the menu's Stop item. Nothing was stopped for you."))

    def _release_bits_after_wait(self) -> int:
        """The services STATUS still says are the link's at the end of ``RELEASE_STATUS_S``. The console replies OK first and its
        worker then disarms and releases, so a read right after the OK may still see 2: it is read again every ``RELEASE_POLL_S``
        and only a byte that still reads 2 at the end counts (S4). A link that has gone, or a byte that reads 0 at any read, says nothing."""
        saved = self._limit
        end = self.clock.now() + RELEASE_STATUS_S
        bits = 0
        try:
            while True:
                self.close_role(frames.ROLE_CONTROL)  # the console closes the connection that carried the release
                self.set_limit(end)
                seen = self.read_only(frames.ROLE_CONTROL, lambda c: self._observed(c.status_info()))
                if seen.kind is not ResultKind.OK:
                    return 0  # the console is already away (or never answered): that says nothing
                bits = armed_bits(seen.value)  # type: ignore[arg-type]
                if not bits or self.clock.now() + RELEASE_POLL_S >= end:
                    return bits
                self.clock.sleep(RELEASE_POLL_S)
        finally:
            self.close_role(frames.ROLE_CONTROL)
            self.set_limit(saved)

    # ---- RADIO_OFF (WIRELESS-OFF.md 26.2 to 26.4) --------------------------------------------------------------
    def radio_off(self, seconds: int, budget_s: float | None = None) -> Settled | RadioOffSent:
        """RADIO_OFF: the console turns its Wi-Fi radio off for ``seconds`` and on again by itself. One STATUS read first (a
        bulk job: REFUSED ``busy_job``, nothing sent; the rest, bytes 110, 111, 118, 130 and 131, is kept for the report), then
        the neutral step (the console disarms input on the off, PLAN 4.3), then the frame with a new op id. A ``Settled`` is
        returned when the console did not act (nothing sent, or an ERR: FAILED with the console's code and ``detail``). A
        ``RadioOffSent`` is returned when the frame went out: its ``reply`` is the 8-byte OK, or None when the reply was lost
        (the radio may go off seconds after the console answers, so a lost reply is the likely case and is not settled here:
        ``radio_wait`` asks about the op id once the console is back). Every connection is closed afterwards."""
        if budget_s is not None and budget_s <= 0:
            return _refused("no_budget", "RADIO_OFF was not sent: the tool's time is used up")
        budget_end = None if budget_s is None else self.clock.now() + budget_s
        try:
            op_id = self.new_op_id(fresh=True)  # the pre-read: STATUS now
            pre = self._last_status
            assert pre is not None
            if pre.job != 0:
                return _refused("busy_job", "a file or install job is running on the console")
            body = frames.encode_radio_off(op_id, seconds)
        except LinkError as exc:
            return settle_connect_error(exc)
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        self._run_neutral_step()  # before the frame: the console stops input itself when the radio goes off
        if budget_end is not None and self.clock.now() >= budget_end:
            return _refused("no_budget", "RADIO_OFF was not sent: the tool's time is used up")
        try:
            client = self.client()
            silence_s = LOST_S if budget_end is None else min(LOST_S, max(budget_end - self.clock.now(), 0.0))
            reply = client.call_s(frames.T_RADIO_OFF, body, silence_s=silence_s, deadline=budget_end)
        except ConsoleError as exc:
            self.close()
            return settle_console_error(exc)
        except (LinkLost, LinkProtocolError):
            self.close()
            return RadioOffSent(op_id, pre, self.clock.now(), None)
        except LinkError as exc:  # a connect failure after the pre-read: nothing was sent
            self.close()
            return settle_connect_error(exc)
        t0 = self.clock.now()
        self.close()  # the console closes every connection after its OK
        try:
            taken, stops = frames.decode_radio_off_reply(reply)
        except FrameError:
            return RadioOffSent(op_id, pre, t0, None)  # an OK that is not ours to read: settled by OP_QUERY like a lost reply
        return RadioOffSent(op_id, pre, t0, (taken, stops))

    def radio_wait(self, sent: RadioOffSent, seconds: int, *, budget_s: float | None = None, one_try: bool = False) -> Settled:
        """Wait for the console after a ``RADIO_OFF`` that went out, then ask what became of it. The first try is at ``t0 + 10 s``
        (never earlier), one every 10 s until ``t0 + seconds``, then one every ``POLL_S`` until ``t0 + seconds + 120 s``, never
        past ``budget_s``. A try is a whole connection (HELLO and AUTH). On the first that passes: STATUS (the boot count and
        bytes 130 and 131), then OP_QUERY (``started`` and ``pending`` are asked again every second for 60 s). ``one_try``: one
        try at ``t0 + 10 s`` only (a ``wait=false`` call whose reply was lost). The result is an OK ``Settled`` whose ``value`` is
        a ``RadioFacts``, or UNKNOWN ``no_return`` (the console never answered); how the facts class is the tool's business."""
        budget_end = None if budget_s is None else self.clock.now() + max(budget_s, 0.0)
        first = sent.t0 + RADIO_FIRST_TRY_S
        window_end = first if one_try else sent.t0 + seconds + RADIO_RETURN_WINDOW_S
        end = window_end if budget_end is None else min(window_end, budget_end)
        saved = self._limit
        try:
            self.close()
            self.set_limit(None if budget_end is None else budget_end)
            while True:
                moment = self.clock.now()
                if moment < first:
                    if first > end:
                        break
                    self.clock.sleep(first - moment)
                elif moment > end:
                    break
                try:
                    client = self.client(frames.ROLE_CONTROL)
                except (LinkNotPaired, LinkInert, LinkBadKey) as exc:
                    return _unknown("no_return", f"the console cannot be asked after the off: {exc}")
                except LinkError:  # unreachable, lost mid-handshake, role busy: the radio is still off
                    self.close()
                    if one_try:
                        break
                    gap = RADIO_TRY_EVERY_S if self.clock.now() < sent.t0 + seconds else POLL_S
                    if self.clock.now() + gap > end:
                        break
                    self.clock.sleep(gap)
                    continue
                return self._radio_facts(client, sent.op_id, sent.pre.boot_count, self.clock.now() - sent.t0, budget_end)
            return _unknown("no_return", "the console did not answer again within the time allowed after the off")
        finally:
            self.close()
            self.set_limit(saved)

    def radio_ask(self, op_id: bytes, boot_count: int, budget_s: float | None = None) -> Settled:
        """One try: connect and ask how the ``RADIO_OFF`` of ``op_id`` (sent at ``boot_count``) ended. For a ``wait=false`` off whose
        record is settled by the first call that reaches the console. UNKNOWN ``no_return`` when it does not answer."""
        budget_end = None if budget_s is None else self.clock.now() + max(budget_s, 0.0)
        saved = self._limit
        try:
            self.set_limit(budget_end)
            try:
                client = self.client(frames.ROLE_CONTROL)
            except (LinkUnreachable, LinkLost) as exc:  # only a connect or read timeout: nothing was asked, the caller keeps its record
                return _unknown("no_connect", f"the console did not answer: {exc}")
            except LinkError as exc:  # not paired, a bad key, inert, unsupported or an ERR at AUTH: waiting will not change it (N-4)
                return _unknown("no_auth", f"the console answered the connection but would not let the server in ({type(exc).__name__}: {exc}); "
                                "the off could not be settled")
            return self._radio_facts(client, op_id, boot_count, 0.0, budget_end)
        finally:
            self.close()
            self.set_limit(saved)

    def _radio_facts(self, client: LinkClient, op_id: bytes, boot_count: int, back_s: float, budget_end: float | None) -> Settled:
        """STATUS and OP_QUERY on the first connection that came back. A connection that breaks here is UNKNOWN ``no_return``."""
        started = self.clock.now()
        status: frames.Status
        try:
            while True:
                state, code = client.op_query(op_id)  # OP_QUERY first, then STATUS: a done op is never paired with bytes from before it (N11)
                status = client.status_info()
                self._note_status(status)
                if status.boot_count != boot_count:
                    return Settled(ResultKind.OK, "ok", "boot_count", value=RadioFacts(status, None, 0, back_s))
                if state not in (frames.OpState.STARTED, frames.OpState.PENDING):
                    break
                if self.clock.now() - started >= RADIO_STARTED_WAIT_S or (budget_end is not None and self.clock.now() + POLL_S > budget_end):
                    break
                self.clock.sleep(POLL_S)
        except ConsoleError as exc:
            return _unknown("no_return", f"the console came back and could not answer about the off: {exc}")
        except (LinkLost, LinkProtocolError) as exc:
            return _unknown("no_return", f"the console came back and the connection broke before it could say how the off ended: {exc}")
        return Settled(ResultKind.OK, "ok", "op_query", value=RadioFacts(status, state, code, back_s))

    def power_off(self, cannot: Callable[[frames.Status], object], prepare: Callable[[bytes, int], None],
                  before_send: Callable[[], None], budget_s: float | None = None) -> object:
        """Switch the console off: REBOOT with flags 2, sent once and never resent. STATUS (the op id), ``cannot``, ``prepare``
        (the caller's record; its error stops everything), STATUS and ``cannot`` once more, the neutral step, ``before_send``,
        the frame. Returns a ``Settled`` or what ``cannot`` gave when nothing was done, else ``PowerSent``."""
        if budget_s is not None and budget_s <= 0:
            return _refused("no_budget", "the power off was not sent: the tool's time is used up")
        budget_end = None if budget_s is None else self.clock.now() + budget_s
        try:
            if not can_power_off(self.client().hello):  # an older module would read flags 2 as a restart
                return _refused("unsupported", NO_POWER_OFF)
            op_id = self.new_op_id(fresh=True)
            pre = self._last_status
            assert pre is not None
            if (no := cannot(pre)) is not None:
                return no
            prepare(op_id, pre.boot_count)
            status = self.client().status_info()
            self._note_status(status)
            if (no := cannot(status)) is not None:
                return no
            self._run_neutral_step()
            client = self.client()
            if not can_power_off(client.hello):  # the neutral step may have cost the connection: this one sends
                return _refused("unsupported", NO_POWER_OFF)
        except LinkError as exc:
            return settle_connect_error(exc)
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        if budget_end is not None and self.clock.now() >= budget_end:
            return _refused("no_budget", "the power off was not sent: the tool's time is used up")
        before_send()
        lost = False
        try:
            silence_s = LOST_S if budget_end is None else min(LOST_S, max(budget_end - self.clock.now(), 0.0))
            client.call_s(frames.T_REBOOT, frames.encode_power_off(op_id), silence_s=silence_s, deadline=budget_end)
        except ConsoleError as exc:
            self.close()
            return settle_console_error(exc)
        except Exception:  # noqa: BLE001 - the frame may have gone out: never FAILED
            lost = True
        self.close()  # the console closes every connection after its OK
        return PowerSent(op_id, pre.boot_count, lost)

    def power_listen(self, sent: PowerSent, seconds: float) -> PowerHeard:
        """One short login a second for ``seconds``. Returns at once on an answer that settles it: a newer boot count, or the op
        not seen, cancelled or ended with an error; ``done ok`` after ``POWER_STOP_S`` (the console stops its link first)."""
        started = self.clock.now()
        end = started + max(seconds, 0.0)
        saved = self._limit
        last = PowerHeard(False)
        try:
            self.close()
            self.set_limit(end)
            while True:
                try:
                    client = self.client(frames.ROLE_CONTROL)
                    status = client.status_info()
                    self._note_status(status)
                    if status.boot_count != sent.boot_count:
                        return PowerHeard(True, status)
                    state, code = client.op_query(sent.op_id)
                    last = PowerHeard(True, status, state, code)
                    if state in (frames.OpState.NOT_SEEN, frames.OpState.CANCELLED, frames.OpState.DONE_ERROR):
                        return last
                    if state is frames.OpState.DONE_OK and self.clock.now() - started >= POWER_STOP_S:
                        return last
                except (ConsoleError, LinkNotPaired, LinkInert, LinkBadKey):
                    last = PowerHeard(True)
                except (LinkError, FrameError):
                    last = PowerHeard(False)  # silent now: an older answer no longer says it is on
                self.close()
                if self.clock.now() + POLL_S > end:
                    return last
                self.clock.sleep(POLL_S)
        finally:
            self.close()
            self.set_limit(saved)

    def quiet(self, milliseconds: int, budget_s: float | None = None) -> Settled:
        """QUIET: the stream stops and bulk jobs pause for ``milliseconds`` (0 ends it, at most one hour)."""
        return self._set_timer("QUIET", frames.T_QUIET, frames.encode_quiet, milliseconds, budget_s)

    def keep_awake(self, minutes: int, budget_s: float | None = None) -> Settled:
        """KEEP_AWAKE: the console does not sleep for ``minutes`` (0 ends it, at most 30 per call)."""
        return self._set_timer("KEEP_AWAKE", frames.T_KEEP_AWAKE, frames.encode_keep_awake, minutes, budget_s)

    # ---- APP_LAUNCH / APP_CLOSE (PROTOCOL.md v3.8, PLAN LAUNCH-FIX 4, 7) ---------------------------------------------
    def _app_op_id(self, name: str, budget_s: float | None, need: int = CAP_APP_LAUNCH) -> bytes | Settled:
        """The op id for an app command, or the REFUSED / FAILED to hand back: no budget, no connection, or a console without
        the ``need`` capability (nothing is sent in any of those cases)."""
        if budget_s is not None and budget_s <= 0:
            return _refused("no_budget", f"{name} was not sent: the tool's time is used up")
        try:
            client = self.client()
            if client.hello is not None and not client.hello.caps & need:
                what = "application launcher" if need == CAP_APP_LAUNCH else "restart into an application"
                return _refused("unsupported", f"this console build has no {what} (capability bit {need.bit_length() - 1}); {name} was not sent")
            return self.new_op_id(fresh=need == CAP_APP_FRONT)  # a restart is proven by the boot count: read it now
        except LinkError as exc:
            return settle_connect_error(exc)

    def app_launch(self, title_id: int, *, mode: int, catch: bool, wait_ms: int, ns_flags: int = 0, budget_s: float | None = None) -> Settled:
        """APP_LAUNCH: ``mode`` 0 starts the title through NS, 1 waits for someone else to start it; ``catch`` holds the process
        before its first instruction for a client of the debugger's next-application port. OK carries a ``frames.AppLaunchReply``
        in ``value``. A lost reply is settled by OP_QUERY (PROTOCOL.md 11): not seen FAILED ``not_received``; started, same boot,
        asked again until ``wait_ms`` plus 10 s then UNKNOWN; started, newer boot, FAILED ``rebooted``; done with error FAILED
        with the journal's code; done ok with catch OK with ``value`` None (the pid check on the held context is the caller's
        proof), without catch OK only when STATUS names this title as running. Nothing is retried."""
        try:
            body_tail = frames.encode_app_launch(bytes(frames.OP_ID_LEN), title_id, mode=mode, catch=catch, wait_ms=wait_ms, ns_flags=ns_flags)[frames.OP_ID_LEN :]
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        op_id = self._app_op_id("APP_LAUNCH", budget_s)
        if isinstance(op_id, Settled):
            return op_id
        budget_end = None if budget_s is None else self.clock.now() + max(budget_s, 0.0)

        def verify(_link: Link, ok: Settled) -> Settled:
            try:
                reply = frames.decode_app_launch_reply(ok.reply)
            except FrameError as exc:
                return _unknown("bad_reply", f"APP_LAUNCH was answered OK; the reply could not be read: {exc}")
            if reply.caught != catch:
                return _unknown("caught_mismatch", f"APP_LAUNCH was answered OK with caught {int(reply.caught)} for a request with catch {int(catch)}")
            return Settled(ResultKind.OK, "ok", "console_reply", "APP_LAUNCH done", ok.reply, value=reply)

        def on_done_ok(status: frames.Status) -> Settled:
            if catch:
                return Settled(ResultKind.OK, "ok", "op_query:done_ok", "APP_LAUNCH finished on the console with the title held; its pid check on the held context is the proof")
            if status.running_title is None:
                return _unknown("running_title_unreadable", "APP_LAUNCH finished on the console and STATUS does not say which title runs")
            if status.running_title == title_id:
                return Settled(ResultKind.OK, "ok", "op_query:done_ok+status", "APP_LAUNCH finished and STATUS names the title as running")
            return _failed("not_running", "op_query:done_ok+status", "APP_LAUNCH finished on the console but the title is not the running one")

        def on_new_boot(status: frames.Status) -> Settled:
            # boot_count rises at every link start (a page Link off/on, the low-memory restart), so a newer boot is not a console reboot
            # (review lf-asbuilt finding 4): STATUS byte 94 decides, and where it cannot be read the answer is UNKNOWN.
            if status.running_title is None:
                return _unknown("running_title_unreadable", "APP_LAUNCH started, the link restarted since, and STATUS does not say which title runs")
            if status.running_title != title_id:
                return _failed("rebooted", "boot_count:newer+status", "APP_LAUNCH started, the link restarted since and STATUS does not name the title as running")
            if catch:
                return _unknown("started_new_boot", "APP_LAUNCH started, the link restarted since, the title runs and nothing proves it was caught")
            return Settled(ResultKind.OK, "ok", "boot_count:newer+status", "APP_LAUNCH started, the link restarted since and STATUS names the title as running")

        op = Op(op_id, "APP_LAUNCH", frames.T_APP_LAUNCH, verify=verify, on_done_ok=on_done_ok, ask_again=True,
                ask_again_s=wait_ms / 1000.0 + APP_LAUNCH_ASK_EXTRA_S, budget_end=budget_end,
                on_new_boot=on_new_boot)
        return self.run(op, op_id + body_tail)

    def app_front(self, title_id: int, budget_s: float | None = None) -> Settled:
        """APP_LAUNCH mode 2: the console stores HOME's note for the title, reads it back and restarts once. OK only when the boot
        count is one higher AND STATUS then names the title as running (within ``FRONT_WAIT_S``). Running is not the same as
        seen on the screen. Another title or none after that wait is FAILED ``not_in_front``; a title STATUS cannot read, a wait
        cut by ``budget_s`` or no reconnect is UNKNOWN. A lost reply is settled like REBOOT's, then by the same title proof.
        Nothing is retried."""
        try:
            tail = frames.encode_app_launch(bytes(frames.OP_ID_LEN), title_id, mode=frames.APP_MODE_FRONT, catch=False,
                                            wait_ms=frames.APP_WAIT_MIN_MS)[frames.OP_ID_LEN :]  # fmt: skip
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        op_id = self._app_op_id("APP_LAUNCH", budget_s, CAP_APP_FRONT)
        if isinstance(op_id, Settled):
            return op_id
        self._run_neutral_step()  # as for REBOOT: the console stops input itself when it restarts
        budget_end = None if budget_s is None else self.clock.now() + max(budget_s, 0.0)
        op = Op(op_id, "APP_LAUNCH", frames.T_APP_LAUNCH, reconnect_s=RECONNECT_REBOOT_S, reboot=True, budget_end=budget_end,
                verify=lambda link, _ok_reply: link._reboot_proof(op),
                after_restart=lambda link: link._front_proof(op, title_id))  # fmt: skip
        return self.run(op, op_id + tail)

    def _front_proof(self, op: Op, title_id: int) -> Settled:
        """The restart is proven: poll STATUS until it names the title, for ``FRONT_WAIT_S`` inside the caller's budget."""
        full_end = self.clock.now() + FRONT_WAIT_S
        end = full_end if op.budget_end is None else min(full_end, op.budget_end)
        while True:
            status = self._status(op, end)
            if status.boot_count != op.boot_count + 1:
                return _unknown("boot_count_jump", f"boot count {status.boot_count} after {op.boot_count}: the console restarted again")
            running = status.running_title
            if running == title_id:
                return _ok("boot_count+1+status", "the console restarted and STATUS names the title as running")
            if self.clock.now() + POLL_S > end:
                break
            self.clock.sleep(POLL_S)
        if running is None:
            return _unknown("running_title_unreadable", "the console restarted and STATUS does not say which title runs")
        if end < full_end:
            return _unknown("front_wait_cut", "the console restarted; the tool's time ended before the title was seen running")
        return _failed("not_in_front", "boot_count+1+status",
                       f"the console restarted and the title is not the running one after {FRONT_WAIT_S:g} s")  # fmt: skip

    def app_close(self, title_id: int, budget_s: float | None = None) -> Settled:
        """APP_CLOSE of the running title (the probe's; the host's tools never send it, LF-CLOSE). It is never OK: the process ending
        proves nothing about HOME's card (R3C-DIAGNOSIS), so an OK from a build that still closes is UNKNOWN ``home_unproven`` with the
        decoded ``frames.AppCloseReply`` kept in ``value``. A lost reply: done ok with STATUS no longer naming the title is the same
        UNKNOWN (still running: FAILED ``still_running``); started is asked again for 15 s then UNKNOWN; started and a newer boot count
        with STATUS not naming the title is UNKNOWN ``home_unproven`` too (a newer boot count is also a link restart)."""
        try:
            body_tail = frames.encode_app_close(bytes(frames.OP_ID_LEN), title_id)[frames.OP_ID_LEN :]
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        op_id = self._app_op_id("APP_CLOSE", budget_s)
        if isinstance(op_id, Settled):
            return op_id
        budget_end = None if budget_s is None else self.clock.now() + max(budget_s, 0.0)

        def verify(_link: Link, ok: Settled) -> Settled:
            try:
                reply = frames.decode_app_close_reply(ok.reply)
            except FrameError as exc:
                return _unknown("bad_reply", f"APP_CLOSE was answered OK; the reply could not be read: {exc}")
            return Settled(ResultKind.UNKNOWN, "home_unproven", "console_reply", HOME_UNPROVEN_TEXT, ok.reply, value=reply)

        def on_done_ok(status: frames.Status) -> Settled:
            if status.running_title is None:
                return _unknown("running_title_unreadable", "APP_CLOSE finished on the console and STATUS does not say which title runs")
            if status.running_title != title_id:
                return _unknown("home_unproven", HOME_UNPROVEN_TEXT)
            return _failed("still_running", "op_query:done_ok+status", "APP_CLOSE finished on the console but STATUS still names the title as running")

        def on_new_boot(status: frames.Status) -> Settled:
            # a newer boot count is a link restart as well as a reboot (review lf-asbuilt finding 4): OK only when STATUS byte 94 is readable and not the title
            if status.running_title is None:
                return _unknown("running_title_unreadable", "APP_CLOSE started, the link restarted since, and STATUS does not say which title runs")
            if status.running_title == title_id:
                return _unknown("started_new_boot", "APP_CLOSE started, the link restarted since and STATUS still names the title as running")
            return _unknown("home_unproven", HOME_UNPROVEN_TEXT)

        op = Op(op_id, "APP_CLOSE", frames.T_APP_CLOSE, verify=verify, on_done_ok=on_done_ok, ask_again=True,
                ask_again_s=APP_CLOSE_ASK_S, budget_end=budget_end,
                on_new_boot=on_new_boot)
        return self.run(op, op_id + body_tail)

    def _set_timer(self, name: str, frame_type: int, encode: Callable[[int], bytes], value: int, budget_s: float | None = None) -> Settled:
        """A timer command has no op id, so OP_QUERY cannot settle a lost reply. Setting the same timer again is safe: it
        ends in the state asked for. So a lost reply is answered by one reconnect (within ``RECONNECT_S`` of the loss) and
        one resend; the second OK is the proof. Once the reply is lost nothing but that OK may be answered: BUSY on the
        reconnect (the dead session still holds the role) is retried, and every other error, a not-paired, inert or bad-key
        answer, a second loss or the end of ``budget_s`` is UNKNOWN (review M9 B1, S3). Before any loss the usual classes
        stand: the command either was not sent or the console's reply proves what happened."""
        try:
            body = encode(value)
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        budget_end = None if budget_s is None else self.clock.now() + max(budget_s, 0.0)
        deadline = 0.0  # set at the loss: RECONNECT_S from then, cut at the budget
        lost = False
        def silence_left() -> float:
            return LOST_S if budget_end is None else min(LOST_S, budget_end - self.clock.now())

        def no_time() -> Settled:
            if not lost:
                return _refused("no_budget", f"{name} was not sent: the tool's time is used up")
            return _unknown("no_reconnect_in_budget", f"{name} lost its reply and the tool's time is used up")

        while True:
            if silence_left() <= 0:
                return no_time()
            try:
                client = self.client()
            except ConsoleError as exc:
                if not lost:
                    return settle_console_error(exc)
                if exc.code != frames.ErrorCode.BUSY:
                    return _unknown("reconnect_error", f"{name} lost its reply and the console then answered: {exc}")
                self.close_role(frames.ROLE_CONTROL)
            except (LinkNotPaired, LinkInert, LinkBadKey) as exc:
                if not lost:
                    return settle_connect_error(exc)
                return _unknown("reconnect_refused", f"{name} lost its reply and the console can no longer be asked: {exc}")
            except (LinkLost, LinkProtocolError, LinkError) as exc:
                if not lost:
                    return settle_connect_error(exc)
            except Exception as exc:  # noqa: BLE001 - after a loss the first send may have run: never FAILED (review M4 r3-n2)
                if not lost:
                    raise
                self.close_role(frames.ROLE_CONTROL)
                return _unknown("reconnect_error", f"{name} lost its reply and the reconnect raised {type(exc).__name__}")
            else:
                silence = silence_left()  # after the connect: a slow connect uses the budget (R-S5)
                if silence <= 0:
                    return no_time()
                try:
                    reply = client.call_s(frame_type, body, silence_s=silence, deadline=budget_end)
                except ConsoleError as exc:
                    if not lost:
                        return settle_console_error(exc)
                    self.close_role(frames.ROLE_CONTROL)
                    if exc.code in (frames.ErrorCode.BAD_AUTH, frames.ErrorCode.NOT_PAIRED, frames.ErrorCode.INERT):
                        return _unknown("reconnect_refused", f"{name} lost its reply and the console can no longer be asked: {exc}")
                    return _unknown("resend_error", f"{name} lost its reply and the resend was answered: {exc}")
                except (LinkLost, LinkProtocolError):
                    self.close_role(frames.ROLE_CONTROL)
                    if lost:  # the resend was lost as well
                        return _unknown("reply_lost_twice", f"{name} was sent twice and no reply came back")
                    lost = True
                    deadline = self.clock.now() + RECONNECT_S
                    if budget_end is not None:
                        deadline = min(deadline, budget_end)
                    continue
                except LinkError as exc:  # call_s cannot raise a refusal: the frame went out, so never REFUSED (review M4 d1)
                    self.close_role(frames.ROLE_CONTROL)
                    if not lost:
                        return _unknown("internal_after_send", f"{name} may have run; unexpected {type(exc).__name__} after the send")
                    return _unknown("resend_error", f"{name} lost its reply and the resend failed: {exc}")
                except Exception as exc:  # noqa: BLE001 - the frame may have gone out: never FAILED (review M4 s2)
                    self.close_role(frames.ROLE_CONTROL)
                    return _unknown("internal_after_send", f"{name} may have run; unexpected {type(exc).__name__} after the send")
                return _ok("resent_ok" if lost else "console_reply", reply=reply)
            # no connection (again) after the loss, or BUSY: wait and try again until the window ends
            if self.clock.now() + POLL_S > deadline:
                code = "no_reconnect_in_budget" if budget_end is not None and deadline == budget_end else "no_reconnect"
                return _unknown(code, f"{name} lost its reply and the console did not answer within {RECONNECT_S:g} s")
            self.clock.sleep(POLL_S)

    def selftest(self, selector: int, seconds: int, *, role: int = frames.ROLE_CONTROL, check: Callable[[Link], bool | None] | None = None) -> Settled:
        """SELFTEST (the fake console and debug builds): a fake job of ``seconds``. Used by the tests of the deadlines."""
        try:
            op_id = self.new_op_id()
        except LinkError as exc:
            return settle_connect_error(exc)
        return self.run(Op(op_id, "SELFTEST", frames.T_SELFTEST, role=role, check=check),
                        frames.encode_selftest(op_id, selector, seconds))  # fmt: skip

    def self_remove(self) -> Settled:
        """SELF_REMOVE on the bulk connection: the module is renamed to ``rosalina.cxi.off``. Settled by OP_QUERY; a
        ``started`` answer is asked again on the same boot count, FAILED on a newer one (PROTOCOL.md 11; review M4 S4)."""
        try:
            op_id = self.new_op_id(fresh=True)
        except LinkError as exc:
            return settle_connect_error(exc)
        return self.run(Op(op_id, "SELF_REMOVE", frames.T_SELF_REMOVE, role=frames.ROLE_BULK, ask_again=True, new_boot_failed=True), op_id)
