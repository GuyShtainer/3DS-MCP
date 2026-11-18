"""One control connection to the Rosalina-MCP link (PROTOCOL.md sections 1 to 4, 9 and 11).

A blocking client: ``connect`` (HELLO, AUTH, both sides prove the key), then ``ping``, ``status`` and ``shot``. The server
runs it in a worker thread. M4-1 grows it to three roles and reconnects; this first cut is the control role only.

Rules kept here (M1a review):
- ``DATA`` is accepted only between the ``OK`` of a ``SHOT`` and its tagged ``END``; anywhere else it is a protocol error.
- DATA bytes are counted against the size the image headers declared; an overrun closes the connection at once.
- A ``SHOT`` sent without the hash flag has an unauthenticated body (DATA frames carry no tag). ``shot`` asks for the
  hash by default and verifies it; ``ShotResult.authenticated`` says whether the body was covered by a verified hash.

Failure kinds (each a ``LinkError``): ``LinkUnreachable`` (nothing connected: nothing was sent), ``LinkNotPaired``,
``LinkInert`` and ``LinkBadKey`` (refused before any command), ``LinkLost`` (the connection ended or stalled after a
command went out), ``LinkProtocolError`` (the peer broke the rules; the connection is closed), ``ConsoleError`` (the console
answered ``ERR``).
"""

from __future__ import annotations

import hashlib
import os
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from types import TracebackType

from threeds_mcp.link import auth, frames
from threeds_mcp.link.convert import ConvertError, to_pixels
from threeds_mcp.link.frames import Frame, FrameError, HelloR, ImageHeader
from threeds_mcp.screens.image import Pixels

DEFAULT_PORT = 4960
CONNECT_TIMEOUT_S = 3.0
IO_TIMEOUT_S = 10.0  # the longest the console may be silent in the middle of a reply
SHOT_DEADLINE_S = 20.0  # a whole shot (PLAN 5.2 aims at 0.7 s)
MAX_SCREEN_BYTES = 0x200000  # cmd_shot.h SHOT_MAX_SCREEN_BYTES
SCREEN_NAMES = {0: "top", 1: "bottom", 2: "top_right"}
LINE_COUNTS = (400, 320, 800)


@dataclass(frozen=True)
class LinkTarget:
    """Where the console is and the key it was paired with. The key is a secret: never print it."""

    host: str
    key: bytes = field(repr=False)
    port: int = DEFAULT_PORT


def default_link_target() -> LinkTarget | None:
    """The target from the server's config folder (host in console.toml, the stored link key), or None when there is no
    key. Reads the user's config: tests pass their own target instead of calling this."""
    from threeds_mcp.config import read_console_config, read_rosalina_key  # local: keeps the client importable alone

    key = read_rosalina_key()
    return None if key is None else LinkTarget(read_console_config().host, key)


class LinkError(Exception):
    """Base of every failure of the link client."""


class LinkUnreachable(LinkError):
    """No connection was made: nothing was sent."""


class LinkNotPaired(LinkError):
    """The console holds no key (HELLO_R state flag, or ERR NOT_PAIRED)."""


class LinkInert(LinkError):
    """The fork does not match this Luma or this console (HELLO_R state flag, or ERR INERT)."""


class LinkBadKey(LinkError):
    """Auth failed: the console refused our proof (ERR BAD_AUTH) or could not prove the key itself."""


class LinkLost(LinkError):
    """The connection ended or went silent after a command was sent. For a read-only command the console did not change."""


class LinkProtocolError(LinkError):
    """The peer broke the rules of PROTOCOL.md. The connection has been closed."""


class ConsoleError(LinkError):
    """The console answered ``ERR``."""

    def __init__(self, code: int, detail: int) -> None:
        super().__init__(f"console error {frames.error_name(code)} ({code}), detail {detail:#x}")
        self.code = code
        self.name = frames.error_name(code)
        self.detail = detail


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


class LinkClient:
    """One control connection. Not thread-safe; use it from one thread at a time."""

    def __init__(
        self,
        host: str,
        port: int,
        key: bytes,
        *,
        connect_timeout: float = CONNECT_TIMEOUT_S,
        io_timeout: float = IO_TIMEOUT_S,
        random_bytes: Callable[[int], bytes] = os.urandom,
    ) -> None:
        if len(key) != frames.KEY_LEN:
            raise ValueError(f"the link key is {frames.KEY_LEN} bytes")
        self._host, self._port, self._key = host, port, key
        self._connect_timeout, self._io_timeout = connect_timeout, io_timeout
        self._random = random_bytes
        self._sock: socket.socket | None = None
        self._session_key: bytes | None = None
        self._tx = 0
        self._rx = 0
        self.hello: HelloR | None = None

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
        try:
            self._sock = socket.create_connection((self._host, self._port), timeout=self._connect_timeout)
        except OSError as exc:
            raise LinkUnreachable(f"cannot connect: {exc.__class__.__name__}") from exc
        self._sock.settimeout(self._io_timeout)
        try:
            return self._handshake()
        except LinkError:
            self.close()
            raise

    def _handshake(self) -> HelloR:
        self._send(frames.T_HELLO, frames.encode_hello())
        reply = self._recv()
        if reply.type == frames.T_ERR:
            self._raise_console_error(reply)
        if reply.type != frames.T_HELLO_R:
            raise self._violation("expected HELLO_R")
        try:
            hello = frames.decode_hello_r(reply.payload)
        except FrameError as exc:
            raise self._violation(str(exc)) from exc
        self.hello = hello
        if hello.inert:
            raise LinkInert("the fork reports that it does not match this Luma or console")
        if not hello.paired:
            raise LinkNotPaired("the console holds no key")
        nonce = self._random(auth.NONCE_LEN)
        self._send(frames.T_AUTH, auth.auth_payload(self._key, hello.nonce, nonce, frames.ROLE_CONTROL))
        answer = self._recv()
        if answer.type == frames.T_ERR:
            self._raise_console_error(answer)
        if answer.type != frames.T_AUTH_R or not auth.check_auth_r(self._key, nonce, hello.nonce, answer.payload):
            raise LinkBadKey("the console did not prove it holds the key")
        self._session_key = auth.session_key(self._key, hello.nonce, nonce)
        return hello

    # ---- frame I/O -------------------------------------------------------------------------------------------
    def _send(self, frame_type: int, payload: bytes = b"", flags: int = 0) -> None:
        if self._sock is None:
            raise LinkLost("not connected")
        raw = frames.encode_frame(frame_type, payload, seq=self._tx, flags=flags, key=self._session_key)
        try:
            self._sock.sendall(raw)
        except OSError as exc:
            self.close()
            raise LinkLost(f"send failed: {exc.__class__.__name__}") from exc
        self._tx += 1

    def _read_exact(self, count: int, deadline: float | None) -> bytes:
        sock = self._sock
        if sock is None:
            raise LinkLost("not connected")
        chunks: list[bytes] = []
        left = count
        while left > 0:
            if deadline is not None and time.monotonic() > deadline:
                self.close()
                raise LinkLost("deadline passed")
            try:
                chunk = sock.recv(min(left, 65536))
            except OSError as exc:  # includes socket.timeout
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

    def _recv(self, *, allow_data: bool = False, deadline: float | None = None) -> Frame:
        """Read one frame, check header, tag and sequence. ``DATA`` is returned only when ``allow_data`` is set."""
        head_raw = self._read_exact(frames.HEADER_LEN, deadline)
        try:
            header = frames.decode_header(head_raw)
            authed = self._session_key is not None
            rest = self._read_exact(frames.frame_size(header, authed) - frames.HEADER_LEN, deadline)
            frame = frames.decode_frame(head_raw + rest, key=self._session_key, sender=frames.DIR_CONSOLE)
        except FrameError as exc:
            raise self._violation(str(exc)) from exc
        if frame.seq != self._rx:
            raise self._violation(f"sequence {frame.seq}, expected {self._rx}")
        self._rx += 1
        if frame.type == frames.T_DATA and not allow_data:
            raise self._violation("DATA outside a transfer")
        return frame

    def _raise_console_error(self, frame: Frame) -> None:
        try:
            code, detail = frames.decode_err(frame.payload)
        except FrameError as exc:
            raise self._violation(str(exc)) from exc
        if code == frames.ErrorCode.BAD_AUTH:
            self.close()
            raise LinkBadKey("the console refused the key")
        if code == frames.ErrorCode.NOT_PAIRED:
            self.close()
            raise LinkNotPaired("the console holds no key")
        if code == frames.ErrorCode.INERT:
            self.close()
            raise LinkInert("the fork reports that it is inert")
        raise ConsoleError(code, detail)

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
        """STATUS: the raw 72-byte payload (layout in ``cmd.h``)."""
        payload = self._ok(frames.T_STATUS)
        if len(payload) != frames.STATUS_LEN:
            raise self._violation(f"STATUS is {frames.STATUS_LEN} bytes, got {len(payload)}")
        return payload

    def shot(
        self,
        screens: int = frames.SCREEN_TOP | frames.SCREEN_BOTTOM,
        *,
        fmt: int = 0,
        hashed: bool = True,
        deadline_s: float = SHOT_DEADLINE_S,
    ) -> ShotResult:
        """Take a raw shot. ``screens``: 1 top, 2 bottom, 3 both, +4 right eye (left out by the console in 2D).

        ``fmt`` 1 (JPEG) is sent as asked and the console answers ``ConsoleError`` UNSUPPORTED until M8a. With
        ``hashed`` (the default) the END must carry a SHA-256 of the DATA bytes, which is verified; without it the body is
        unauthenticated and ``ShotResult.authenticated`` is False. A lost reply is ``LinkLost`` (a shot changes nothing on
        the console); a broken rule is ``LinkProtocolError`` and closes the connection.
        """
        if not 1 <= (screens & 3) <= 3 or screens > 7:
            raise ValueError("screens must ask for the top and/or the bottom screen (1..3, +4 right eye)")
        if fmt not in (0, 1):
            raise ValueError("format 0 is raw, 1 is JPEG")
        deadline = time.monotonic() + deadline_s
        self._send(frames.T_SHOT, frames.encode_shot_request(screens, fmt), frames.SHOT_FLAG_HASH if hashed else 0)
        first = self._recv(deadline=deadline)
        if first.type == frames.T_ERR:
            self._raise_console_error(first)
        if first.type != frames.T_OK:
            raise self._violation(f"expected OK after SHOT, got type {first.type:#x}")
        headers = self._parse_headers(first.payload, screens)
        declared = sum(h.length for h in headers)
        body = self._read_body(declared, deadline)
        return self._finish(headers, body, hashed, deadline)

    def _parse_headers(self, payload: bytes, screens: int) -> list[ImageHeader]:
        """Image headers of a SHOT OK (the count is length / 21), each checked against what was asked for."""
        if len(payload) == 0 or len(payload) % frames.IMAGE_HEADER_LEN != 0:
            raise self._violation("SHOT OK is not a whole number of image headers")
        asked = {
            0: bool(screens & frames.SCREEN_TOP),
            1: bool(screens & frames.SCREEN_BOTTOM),
            2: bool(screens & frames.SCREEN_RIGHT_EYE),
        }
        headers: list[ImageHeader] = []
        seen = -1
        for start in range(0, len(payload), frames.IMAGE_HEADER_LEN):
            header = frames.decode_image_header(payload[start : start + frames.IMAGE_HEADER_LEN])
            bpp = frames.FORMAT_BYTES.get(header.fmt)
            if (
                not asked.get(header.screen)
                or header.screen <= seen
                or bpp is None
                or header.pixels != 240
                or header.lines not in LINE_COUNTS
                or header.stride < header.pixels * bpp
                or header.length != header.stride * header.lines
                or header.length > MAX_SCREEN_BYTES
            ):
                raise self._violation("an image header breaks the rules of PROTOCOL.md section 9")
            seen = header.screen
            headers.append(header)
        return headers

    def _read_body(self, declared: int, deadline: float) -> bytes:
        """DATA frames until an END is next; the byte count is held to ``declared`` and an overrun closes the connection."""
        chunks: list[bytes] = []
        got = 0
        while got < declared:
            frame = self._recv(allow_data=True, deadline=deadline)
            if frame.type == frames.T_ERR:
                self.close()
                code, detail = frames.decode_err(frame.payload)
                raise ConsoleError(code, detail)
            if frame.type != frames.T_DATA:
                raise self._violation("the shot ended before the declared bytes arrived")
            got += len(frame.payload)
            if got > declared:
                raise self._violation("DATA overran the size the image headers declared")
            chunks.append(frame.payload)
        return b"".join(chunks)

    def _finish(self, headers: list[ImageHeader], body: bytes, hashed: bool, deadline: float) -> ShotResult:
        end = self._recv(allow_data=True, deadline=deadline)  # allow_data only to name an overrun as such below
        if end.type == frames.T_DATA:
            raise self._violation("DATA after the declared bytes")
        if end.type == frames.T_ERR:
            self.close()
            code, detail = frames.decode_err(end.payload)
            raise ConsoleError(code, detail)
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
        authenticated = False
        if digest is not None:
            if digest != hashlib.sha256(body).digest():
                raise self._violation("the SHA-256 in END does not match the DATA bytes")
            authenticated = True
        pixels: dict[str, Pixels] = {}
        out_headers: dict[str, ImageHeader] = {}
        offset = 0
        for header in headers:
            try:
                pixels[SCREEN_NAMES[header.screen]] = to_pixels(header, body[offset : offset + header.length])
            except ConvertError as exc:
                raise self._violation(str(exc)) from exc
            out_headers[SCREEN_NAMES[header.screen]] = header
            offset += header.length
        return ShotResult(
            pixels, out_headers, authenticated, bool(end.flags & frames.END_FLAG_LATE_TORN), total
        )
