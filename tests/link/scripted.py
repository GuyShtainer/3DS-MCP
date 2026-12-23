"""A scripted console for the M4-1 tests: Python, written from PROTOCOL.md only (not from the C). It does HELLO and AUTH (and
the pairing exchange) for any number of connections, in any role, then hands each connection to a scenario function. Unlike
the fakeconsole host tool it serves several connections at once, so the three roles and a still-live old session can be tested.
"""

from __future__ import annotations

import hashlib
import hmac
import socket
import struct
import threading
import time
from collections.abc import Callable

from tests.link import waitclock
from threeds_mcp.link import auth, frames

NC = bytes(range(0x40, 0x50))
NP = bytes(range(0x60, 0x70))


class Conn:
    """The console's end of one authenticated connection."""

    def __init__(self, sock: socket.socket, console: ScriptedConsole, index: int) -> None:
        self.sock, self.console, self.index = sock, console, index
        self.seq = 0
        self.session: bytes | None = None
        self.role = 0
        self.buffer = b""
        self.state = "work"  # "read" (waits for a frame), "hold" (silent on purpose) or "work"; ``busy`` reads it
        self.hold_until = 0.0

    def hold(self, seconds: float) -> None:
        """Say nothing for ``seconds`` of the test's clock time (``WaitClock``), or until the console is stopped."""
        self.hold_until = waitclock.line_now() + seconds
        self.state = "hold"
        waitclock.moved()
        waitclock.wait_until(self.hold_until, self.console.stopping)
        self.state = "work"
        waitclock.moved()

    def busy(self) -> bool:
        """True while an answer may still come from this end: the test's clock then does not count the Mac's wait."""
        if self.state == "read":
            return waitclock.readable(self.sock)
        return self.state == "work" or (self.state == "hold" and waitclock.line_now() >= self.hold_until)

    def send(self, ftype: int, payload: bytes = b"", flags: int = 0) -> None:
        raw = frames.encode_frame(ftype, payload, seq=self.seq, flags=flags, key=self.session, direction=frames.DIR_CONSOLE)
        waitclock.moved()
        self.sock.sendall(raw)
        self.seq += 1

    def ok(self, payload: bytes = b"") -> None:
        self.send(frames.T_OK, payload)

    def err(self, code: int, detail: int = 0) -> None:
        self.send(frames.T_ERR, frames.encode_err(code, detail))

    def progress(self, kind: int = 8, done: int = 0, total: int = 0, call_seconds: int = 0) -> None:
        self.send(frames.T_PROGRESS, struct.pack("<BQQH", kind, done, total, call_seconds))

    def _read(self, count: int) -> bytes:
        while len(self.buffer) < count:
            self.state = "read"
            self.sock.recv(1, socket.MSG_PEEK)  # waits, takes nothing: until the next line the socket still reads as readable
            self.state = "work"
            waitclock.moved()
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError
            self.buffer += chunk
        out, self.buffer = self.buffer[:count], self.buffer[count:]
        return out

    def read_frame(self) -> frames.Frame:
        head = self._read(frames.HEADER_LEN)
        header = frames.decode_header(head)
        rest = self._read(frames.frame_size(header, self.session is not None) - frames.HEADER_LEN)
        return frames.decode_frame(head + rest, key=self.session, sender=frames.DIR_MAC)

    def serve(self, table: dict[int, Callable[[Conn, frames.Frame], None]]) -> None:
        """Answer frames from ``table`` (type to function) until the Mac closes; PING and BYE are built in."""
        while True:
            frame = self.read_frame()
            if frame.type == frames.T_BYE:
                return
            if frame.type == frames.T_PING:
                self.ok()
            elif frame.type in table:
                table[frame.type](self, frame)
            else:
                self.err(frames.ErrorCode.UNSUPPORTED, frame.type)


def status_payload(boot: int = 5, line: int = 40, job: int = 0, call_seconds: int = 0, *, tail: dict[str, int | bytes] | None = None,
                   length: int | None = None, flags: int = 0, free_system: int = 0, floor: int = 0,
                   trial: dict[str, int | bytes] | None = None) -> bytes:
    """A STATUS payload. With no ``tail``: the 72 bytes the console sends today. ``tail`` maps names of ``frames.STATUS_FIELDS``
    to raw values; every field up to the last one named that is not named holds its "not read" value (``staged_sha4``: zeros),
    and the length is the end of the last one named. ``length`` forces another length (zero padded, or cut). ``trial`` maps names
    of ``frames.TRIAL_FIELDS`` to raw values and makes the payload the 154 bytes of a console with capability bit 16 (a name left out
    holds NONE, no seconds left, zero sha4s; byte 153 is 0xFF); bytes 120 to 135 are the filler."""
    if trial is not None:
        tail = {"enc_core": 3, **(tail or {})}
    out = bytearray(frames.STATUS_MIN_LEN)
    struct.pack_into("<H", out, 24, flags)
    struct.pack_into("<I", out, 26, boot)
    struct.pack_into("<I", out, 30, line)
    struct.pack_into("<II", out, 34, free_system, 0)
    struct.pack_into("<I", out, 46, floor)
    out[50] = job
    struct.pack_into("<H", out, 67, call_seconds)
    if tail:
        fields = {name: (off, code, not_read) for name, off, code, not_read, _ in frames.STATUS_FIELDS}
        end = max(off + struct.calcsize("<" + code) for name, (off, code, _) in fields.items() if name in tail)
        out.extend(bytes(end - len(out)))
        for name, (off, code, not_read) in fields.items():
            if off + struct.calcsize("<" + code) > end:
                continue
            value = tail.get(name, bytes(4) if code == "4s" else not_read)
            struct.pack_into("<" + code, out, off, value)
    if trial is not None:
        out.extend(bytes(frames.STATUS_TRIAL_LEN - len(out)))
        defaults: dict[str, int | bytes] = {"trial_seconds_left": 0xFFFF, "old_sha4": bytes(4), "running_sha4": bytes(4)}
        for name, off, code, _, _ in frames.TRIAL_FIELDS:
            struct.pack_into("<" + code, out, off, trial.get(name, defaults.get(name, 0)))
        out[153] = 0xFF
    if length is not None:
        out = out[:length] if length <= len(out) else out + bytes(length - len(out))
    return bytes(out)


class ScriptedConsole:
    """Listens on a free loopback port. ``scenario(conn)`` runs on a thread per authenticated connection, after AUTH_R."""

    def __init__(
        self,
        key: bytes,
        scenario: Callable[[Conn], None] | None = None,
        *,
        code: str | None = None,
        busy_auths: int = 0,
        caps: int = 3,
    ) -> None:
        self.key, self.scenario, self.code = key, scenario, code
        self.hello_caps = caps  # the HELLO_R capability word (bit 16 is the trial update)
        self.busy_auths = busy_auths  # the first N AUTHs get ERR BUSY (an old session still holds the role)
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(8)
        self.server.settimeout(1.0)  # accept() never blocks for good; an accepted socket still blocks (Python resets it)
        self.port = self.server.getsockname()[1]
        self.connections: list[Conn] = []
        self.roles: list[int] = []
        self.wrong_codes = 0
        self.paired_key: bytes | None = None
        self._closing = False
        self.accepting = False
        self.stopping = threading.Event()
        waitclock.CONSOLES.add(self)
        self._threads: list[threading.Thread] = []
        self._start(self._accept)

    def busy(self) -> bool:
        """True while a connection waits to be accepted or an answer may still come from one that is open."""
        return waitclock.readable(self.server) or self.accepting or any(conn.busy() for conn in list(self.connections))

    def stop(self) -> None:
        self._closing = True
        self.stopping.set()
        waitclock.CONSOLES.discard(self)
        try:
            self.server.shutdown(socket.SHUT_RDWR)  # Linux: close() alone does not wake a thread blocked in accept()
        except OSError:
            pass  # macOS: ENOTCONN on a listening socket; its close() wakes accept()
        self.server.close()
        for conn in list(self.connections):
            try:
                conn.sock.close()
            except OSError:
                pass
        deadline = time.monotonic() + 2.0  # the sockets are closed, so readers end; a scenario asleep is not waited for long
        for t in list(self._threads):
            if t is not threading.current_thread() and t.is_alive():  # a finished thread costs no wait
                t.join(max(0.0, deadline - time.monotonic()))

    def _start(self, target: Callable[..., None], *args: object) -> None:
        t = threading.Thread(target=target, args=args, daemon=True)
        self._threads.append(t)
        t.start()

    def _accept(self) -> None:
        while not self._closing:
            if self.server.fileno() < 0:
                return
            if not waitclock.readable(self.server, 50):
                continue
            self.accepting = True  # before accept() empties the queue, until the connection is in the list
            try:
                sock, _ = self.server.accept()
                conn = Conn(sock, self, len(self.connections))
                self.connections.append(conn)
                waitclock.moved()
            except TimeoutError:  # the peer took its connection back before the accept
                continue
            except OSError:
                return
            finally:
                self.accepting = False
            self._start(self._run, conn)

    def _hello(self, conn: Conn) -> None:
        flags = (1 if self.key else 0) | (8 if self.code else 0)
        hello = frames.HelloR(3, 1, 13, 4, b"\0\0\0\0", flags, self.hello_caps, NC)
        conn.send(frames.T_HELLO_R, frames.encode_hello_r(hello))

    def _run(self, conn: Conn) -> None:
        try:
            conn.read_frame()  # HELLO
            self._hello(conn)
            while True:
                request = conn.read_frame()
                if request.type == frames.T_PAIR_BEGIN:
                    self._pairing(conn, request)
                    continue
                break
            if request.type != frames.T_AUTH:
                return
            if self.busy_auths > 0:
                self.busy_auths -= 1
                conn.err(frames.ErrorCode.BUSY, request.payload[0])
                return
            role, nm = request.payload[0], request.payload[1:17]
            if request.payload != auth.auth_payload(self.key, NC, nm, role):
                conn.err(frames.ErrorCode.BAD_AUTH)
                return
            conn.send(frames.T_AUTH_R, auth.expected_auth_r(self.key, nm, NC))
            conn.session = auth.session_key(self.key, NC, nm)
            conn.role = role
            self.roles.append(role)
            if self.scenario is not None:
                self.scenario(conn)
        except (OSError, ConnectionError, frames.FrameError):
            pass
        finally:
            try:
                conn.sock.close()
            except OSError:
                pass
            conn.state = "done"  # after the close: the end of the connection is the last answer still to come
            waitclock.moved()

    def _pairing(self, conn: Conn, begin: frames.Frame) -> None:
        """The console's side of PROTOCOL.md 3.2, written out with plain hmac calls."""
        if not self.code:
            conn.err(frames.ErrorCode.UNSUPPORTED, frames.T_PAIR_BEGIN)
            raise ConnectionError
        nm = begin.payload
        conn.send(frames.T_PAIR_R, NP)
        finish = conn.read_frame()
        wrapped, tag = finish.payload[:32], finish.payload[32:]
        pk = hmac.new(self.code.encode("ascii"), b"M3-pair-v1" + nm + NP, hashlib.sha256).digest()
        if not hmac.compare_digest(hmac.new(pk, b"tag" + wrapped, hashlib.sha256).digest(), tag):
            self.wrong_codes += 1
            conn.err(frames.ErrorCode.BAD_AUTH)
            raise ConnectionError
        mask = hmac.new(pk, b"wrap", hashlib.sha256).digest()
        self.key = bytes(a ^ b for a, b in zip(wrapped, mask, strict=True))
        self.paired_key = self.key
        self.code = None
        conn.send(frames.T_PAIR_OK, hmac.new(self.key, b"paired" + nm, hashlib.sha256).digest())
