"""The Mac side's rules (M1a review), against a scripted console that breaks them on purpose. The scripted console is
built from ``threeds_mcp.link.frames``; test_frames.py pins that module to hand-written bytes."""

import hashlib
import socket
import threading
from collections.abc import Callable

import pytest

from threeds_mcp.link import auth, frames
from threeds_mcp.link import client as link

KEY = bytes(range(100, 132))
NC = bytes(range(16))
SCREEN_BYTES = 480 * 400


class Script:
    """The console's end of one connection: it does HELLO and AUTH, then hands the socket to ``scenario``."""

    def __init__(self, scenario: Callable[["Script"], None], *, paired: bool = True) -> None:
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.scenario, self.paired = scenario, paired
        self.seq = 0
        self.session: bytes | None = None
        self.rx_buffer = b""
        threading.Thread(target=self._run, daemon=True).start()

    def send(self, ftype: int, payload: bytes = b"", flags: int = 0, *, seq: int | None = None, key: bytes | None = ...) -> None:
        key = self.session if key is ... else key
        raw = frames.encode_frame(ftype, payload, seq=self.seq if seq is None else seq, flags=flags, key=key, direction=frames.DIR_CONSOLE)
        self.conn.sendall(raw)
        self.seq += 1

    def read(self, count: int) -> bytes:
        while len(self.rx_buffer) < count:
            chunk = self.conn.recv(4096)
            if not chunk:
                raise ConnectionError
            self.rx_buffer += chunk
        out, self.rx_buffer = self.rx_buffer[:count], self.rx_buffer[count:]
        return out

    def read_frame(self) -> frames.Frame:
        head = self.read(frames.HEADER_LEN)
        header = frames.decode_header(head)
        rest = self.read(frames.frame_size(header, self.session is not None) - frames.HEADER_LEN)
        return frames.decode_frame(head + rest, key=self.session, sender=frames.DIR_MAC)

    def _run(self) -> None:
        self.conn, _ = self.server.accept()
        try:
            self.read_frame()  # HELLO
            flags = 1 if self.paired else 0
            hello = frames.HelloR(3, 1, 13, 4, b"\0\0\0\0", flags, 3, NC)
            self.send(frames.T_HELLO_R, frames.encode_hello_r(hello), key=None)
            if not self.paired:
                return
            request = self.read_frame()
            nm = request.payload[1:17]
            self.send(frames.T_AUTH_R, auth.expected_auth_r(KEY, nm, NC), key=None)
            self.session = auth.session_key(KEY, NC, nm)
            self.scenario(self)
        except (OSError, ConnectionError, frames.FrameError):
            pass
        finally:
            self.conn.close()
            self.server.close()


def header_bytes(screen: int = 0, lines: int = 400, length: int | None = None) -> bytes:
    length = lines * 480 if length is None else length
    return frames.encode_image_header(frames.ImageHeader(screen, 2, 240, lines, 480, 0, length, 1))


def good_shot(s: Script, *, headers: bytes | None = None, chunks: list[bytes] | None = None, end_total: int | None = None,
              end_flags: int = frames.END_FLAG_HASH, digest: bytes | None = None, extra_before_end: bytes | None = None) -> None:
    s.read_frame()  # SHOT
    body = bytes(range(256)) * (SCREEN_BYTES // 256)
    s.send(frames.T_OK, headers or header_bytes())
    for chunk in chunks if chunks is not None else [body[i : i + 16384] for i in range(0, SCREEN_BYTES, 16384)]:
        s.send(frames.T_DATA, chunk)
    if extra_before_end is not None:
        s.send(frames.T_DATA, extra_before_end)
    total = SCREEN_BYTES if end_total is None else end_total
    payload = total.to_bytes(8, "little") + ((digest or hashlib.sha256(body).digest()) if end_flags & 1 else b"")
    s.send(frames.T_END, payload, end_flags)
    try:
        s.conn.settimeout(2)
        s.conn.recv(1)
    except OSError:
        pass


def take_shot(scenario: Callable[[Script], None], *, hashed: bool = True) -> link.ShotResult:
    script = Script(scenario)
    with link.LinkClient("127.0.0.1", script.port, KEY, io_timeout=3.0) as c:
        return c.shot(frames.SCREEN_TOP, hashed=hashed)


def test_the_scripted_console_baseline_is_accepted():
    result = take_shot(good_shot)
    assert result.authenticated and not result.late_torn and result.pixels["top"].width == 400


def test_late_torn_flag_is_surfaced_not_failed():
    result = take_shot(lambda s: good_shot(s, end_flags=frames.END_FLAG_HASH | frames.END_FLAG_LATE_TORN))
    assert result.late_torn and result.authenticated


def test_end_without_hash_when_none_was_asked_is_unauthenticated():
    result = take_shot(lambda s: good_shot(s, end_flags=0), hashed=False)
    assert not result.authenticated


@pytest.mark.parametrize(
    "scenario",
    [
        lambda s: good_shot(s, extra_before_end=b"x"),  # one byte over the declared size
        lambda s: good_shot(s, chunks=[bytes(65536)] * 3),  # an overrun inside a chunk
        lambda s: good_shot(s, end_total=SCREEN_BYTES - 1),  # END disagrees with the bytes
        lambda s: good_shot(s, digest=bytes(32)),  # hash does not match
        lambda s: good_shot(s, end_flags=0),  # a hash was asked for and the END has none
        lambda s: good_shot(s, headers=header_bytes(screen=1)),  # a screen that was not asked for
        lambda s: good_shot(s, headers=header_bytes(lines=401, length=401 * 480)),  # a stored-line count that is no mode
        lambda s: good_shot(s, headers=header_bytes()[:-1]),  # not a whole header
        lambda s: (s.read_frame(), s.send(frames.T_DATA, b"early")),  # DATA where an OK was due
        lambda s: (s.read_frame(), s.send(frames.T_OK, header_bytes(), seq=s.seq + 1)),  # a sequence gap
        lambda s: (s.read_frame(), s.conn.sendall(frames.encode_frame(frames.T_OK, header_bytes(), seq=s.seq, key=bytes(32), direction=frames.DIR_CONSOLE))),  # bad tag
        lambda s: (s.read_frame(), s.send(frames.T_OK, header_bytes(), key=s.session), s.send(frames.T_PING)),  # END expected, got PING
    ],
)
def test_rule_breaks_are_protocol_errors(scenario):
    with pytest.raises(link.LinkProtocolError):
        take_shot(scenario)


def test_data_outside_a_transfer_is_a_protocol_error():
    script = Script(lambda s: (s.read_frame(), s.send(frames.T_DATA, b"x")))
    with link.LinkClient("127.0.0.1", script.port, KEY, io_timeout=3.0) as c, pytest.raises(link.LinkProtocolError):
        c.ping()


def test_connection_is_closed_after_an_overrun():
    script = Script(lambda s: good_shot(s, extra_before_end=b"x"))
    c = link.LinkClient("127.0.0.1", script.port, KEY, io_timeout=3.0)
    c.connect()
    with pytest.raises(link.LinkProtocolError):
        c.shot(frames.SCREEN_TOP)
    with pytest.raises(link.LinkLost):  # the socket is gone: a further command cannot be sent
        c.ping()


def test_hello_r_not_paired_is_not_paired():
    script = Script(lambda s: None, paired=False)
    with pytest.raises(link.LinkNotPaired):
        link.LinkClient("127.0.0.1", script.port, KEY, io_timeout=3.0).connect()


def test_console_that_cannot_prove_the_key_is_refused():
    other = bytes(range(32))

    def scenario(s: Script) -> None:
        pass

    script = Script(scenario)
    with pytest.raises(link.LinkBadKey):  # the scripted console holds KEY, the Mac was given another
        link.LinkClient("127.0.0.1", script.port, other, io_timeout=3.0).connect()
