"""The server's single vFile client (rule 7 of docs/PLAN.md), copied from ``probe/rsp.py`` and cut down.

Facts it encodes: Luma's GDB stub on port 4002 with nothing attached; checksummed ``$...#xx`` framing
with ``}`` escaping; vFile has open/close/pread/pwrite/fstat/unlink and no listing, no mkdir (the path stat is
registered as ``fstat``; ``vFile:stat`` gets an empty reply, tio.c:494-504); paths go on the wire without ``sdmc:``; at most
``max_opens`` opens per connection (the stub counts 32 and never frees them), so the client
reconnects before the next open; an ``open`` is only ever sent after a successful ``stat`` of that
path (or, for a create, of its parent), so a failed open never happens; only stat is pipelined
(it is not, here: one request at a time). Blocking sockets: the async layer runs this in a thread.
"""

from __future__ import annotations

import socket
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from threeds_mcp.calibration import NAGLE_ARM, NODELAY_ARM, throughput_source_refusal  # noqa: F401  (re-exported)
from threeds_mcp.files.meter import Meter, TimedOut, TooLarge
from threeds_mcp.files.paths import parent

VFILE_PORT = 4002
# Probe finding (probe/rsp.py, P0.5): Luma frees the port's context on its next poll; a connect sooner than
# this after the previous close is dropped. EVERY reconnect honours it, whichever path closed the socket.
RECONNECT_PAUSE_S = 0.2
SELECTED_TEXT = (
    "a process was selected in Rosalina's debugger (Process list \u2192 Debug); "
    "Luma released it when the server disconnected; call again"
)
CLOSE_GRACE_S = 1.0  # a close still gets this long after the budget ran out, so a handle is not leaked
READ_CHUNK = 512  # one pread request; a short answer is normal and the loop continues
# One pwrite must fit Luma's receive buffer: gdb.h:153 `buffer[GDB_BUF_LEN + 4]` = 1028 bytes, and the packet's '#' has to lie
# inside it (net.c:228-232), else the connection is dropped. Packet = "$" + "vFile:pwrite:" (13) + fd (<= 2 hex) + "," +
# offset (<= 8 hex) + "," + escaped data + "#". The '#' index is 1 + 13 + 2 + 1 + 8 + 1 + escaped = 26 + escaped <= 1027,
# so escaped <= 1001 for the '#' alone; the two checksum digits after it must fit too (net.c:242 recv 3 + pos), so the bound is 980. A piece is cut by its ESCAPED length (an escapable byte costs 2), never by its byte count.
PWRITE_ESCAPED_MAX = 980  # R3-m4: the worst-case packet is "$" + 13 + fd 2 + 1 + offset 8 + 1 + 980 + "#xx" = 1009 <= 1028 (checksum digits counted)
O_RDONLY, O_WRONLY, O_CREAT, O_TRUNC, O_EXCL = 0x0, 0x1, 0x200, 0x400, 0x800
ERRNO_ENOENT, ERRNO_EMFILE = 2, 24

ESCAPABLE = frozenset(b"#$}*")
_ESCAPED = ESCAPABLE


class RspError(RuntimeError):
    """Transport or protocol failure."""


class WirePathError(RspError):
    """A path that FS would refuse (not starting with ``/`` once ``sdmc:`` is gone, or holding ``:``): refused before sending."""


class OpenRefused(RspError):
    """The client-side open guard refused a path (a known folder, or a name with no file extension): nothing was sent."""


class StatusNotClean(RspError):
    """W0: the first packet ``?`` was answered, well-formed, with something other than ``W00`` (a process is selected in
    Rosalina's debugger). A transport-class error, so every existing catcher classifies it by what had changed; the
    service turns it into a REFUSED only where nothing was changed."""


class VFileError(RspError):
    """A vFile call answered ``F-1,errno``."""

    def __init__(self, op: str, errno: int) -> None:
        super().__init__(f"vFile:{op} failed, errno {errno}")
        self.op = op
        self.errno = errno


def wire_path(path: str) -> str:
    """The path as FS wants it: ``sdmc:`` stripped (``sdmc:/a/b`` -> ``/a/b``, ``sdmc:/`` -> ``/``; tio.c:165-184 passes the
    hex bytes on as an FS path on ARCHIVE_SDMC, so a scheme gives EINVAL), no trailing slash. A path that is still not an
    FS path (no leading ``/``, or a ``:``) is refused here, before anything is sent."""
    if path.startswith("sdmc:"):
        path = path[len("sdmc:"):]
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"
    if not path.startswith("/") or ":" in path:
        raise WirePathError(f"not an FS path: {path!r}")
    return path


def _hex_path(path: str) -> str:
    return wire_path(path).encode().hex()


def tail_status(data: bytes) -> str:
    """What a whole-file read can say about its last byte. Luma's pread can never return a final ``#`` ``$`` ``*`` ``}``
    (net.c:64 clamps the escape budget to the bytes read, so an escaped last byte never fits; the header counts bytes consumed,
    tio.c:342-343, so the loss is silent). ``one_byte_missing``: the data ends in an escapable byte, which Luma returns
    only when a further byte follows, and the read ended, so exactly one escapable byte is missing (value unknown).
    ``unverifiable``: the last byte cannot be proven (a lost escapable byte is indistinguishable from the end)."""
    return "one_byte_missing" if data and data[-1] in ESCAPABLE else "unverifiable"


def readback_matches(expected: bytes, got: bytes) -> tuple[bool, bool]:
    """``(matches, tail_unverified)``: equal, or (when ``expected`` ends in an escapable byte Luma cannot return) equal except
    for that last byte, which is then recorded as unverified."""
    if got == expected:
        return True, False
    if expected and expected[-1] in ESCAPABLE and got == expected[:-1]:
        return True, True
    return False, False


def pieces(data: bytes) -> list[bytes]:
    """Cut ``data`` into pwrite pieces whose escaped length is at most ``PWRITE_ESCAPED_MAX``."""
    out, start, size = [], 0, 0
    for index, byte in enumerate(data):
        cost = 2 if byte in ESCAPABLE else 1
        if size + cost > PWRITE_ESCAPED_MAX:
            out.append(data[start:index])
            start, size = index, 0
        size += cost
    if start < len(data):
        out.append(data[start:])
    return out


def checksum(payload: bytes) -> int:
    """Modulo-256 sum of the payload bytes."""
    return sum(payload) & 0xFF


def escape(data: bytes) -> bytes:
    """Escape ``# $ } *`` as ``}`` followed by the byte xor 0x20."""
    out = bytearray()
    for byte in data:
        if byte in _ESCAPED:
            out += bytes((0x7D, byte ^ 0x20))
        else:
            out.append(byte)
    return bytes(out)


def unescape(data: bytes) -> bytes:
    """Undo :func:`escape`."""
    out = bytearray()
    index = 0
    while index < len(data):
        if data[index] == 0x7D and index + 1 < len(data):
            out.append(data[index + 1] ^ 0x20)
            index += 2
        else:
            out.append(data[index])
            index += 1
    return bytes(out)


def frame(payload: bytes) -> bytes:
    """Wrap an (already escaped) payload as ``$payload#xx``."""
    return b"$" + payload + b"#" + b"%02x" % checksum(payload)


@dataclass(frozen=True)
class StatResult:
    """Existence only. Luma's path stat (``vFile:fstat:<hexpath>``) never fills the size and escapes its own buffer into itself (tio.c, v13.4 and
    master), so a success body is ``F0;`` repeated and carries no size and no mode; sizes come from reading, folders are unknown."""

    exists: bool


def _parse_f(reply: bytes, op: str) -> tuple[int, bytes]:
    if not reply.startswith(b"F"):
        raise RspError(f"vFile:{op} unexpected reply {reply!r}")
    head, _, body = reply[1:].partition(b";")
    fields = head.split(b",")
    try:
        value = int(fields[0], 16) if not fields[0].startswith(b"-") else -int(fields[0][1:], 16)
        errno = int(fields[1], 16) if value < 0 and len(fields) > 1 else 0
    except ValueError:
        raise RspError(f"vFile:{op} unparsable reply {reply!r}") from None
    if value < 0:
        raise VFileError(op, errno)
    return value, unescape(body)


Connector = Callable[[str, int, float], socket.socket]

# The P0.5n arms and the throughput-source rule live in `calibration` (its loader enforces them); re-exported above.


def tcp_connector(*, nodelay: bool = False, port: int | None = None) -> Connector:
    """The default vFile connector: a blocking ``socket.create_connection``.

    ``nodelay`` (the ``vfile_nodelay`` flag) sets ``TCP_NODELAY`` = 1 right after connect: the one-byte ``+`` we send
    after each reply must not hold the next request back until the console ACKs it. Off, the socket is left exactly as
    ``create_connection`` made it (no option touched). A ``setsockopt`` that fails closes the socket and raises: a
    connection that was asked to run without Nagle never runs with it unseen. ``port`` replaces the port the client
    asks for (the loopback test hook behind ``wiring._port_connector``).
    """

    def connect(host: str, asked_port: int, timeout: float) -> socket.socket:
        sock = socket.create_connection((host, asked_port if port is None else port), timeout)
        if nodelay:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except BaseException:
                sock.close()
                raise
        return sock

    return connect


class VFileClient:
    """One vFile connection with rule 7 enforced. Not thread-safe: the caller serialises."""

    def __init__(
        self,
        host: str,
        *,
        port: int = VFILE_PORT,
        timeout: float = 2.0,
        max_opens: int = 30,
        connect: Connector | None = None,
        nodelay: bool = False,
        pause_s: float = RECONNECT_PAUSE_S,
        on_bug: Callable[[str], None] | None = None,
        open_guard: Callable[[str, bool], str | None] | None = None,
    ) -> None:
        self.host, self.port, self.timeout, self.max_opens = host, port, timeout, max_opens
        if nodelay and connect is not None:
            # `nodelay` only shapes the default connector; a connector passed in is the caller's own, so the flag
            # would be lost without a sign. The caller sets the option in its own connector (`tcp_connector(nodelay=True)`).
            raise ValueError("nodelay=True cannot be combined with connect=: build the connector with tcp_connector(nodelay=True)")
        self.nodelay = nodelay
        self._connect = connect or tcp_connector(nodelay=nodelay)
        self._pause_s = pause_s
        self._on_bug = on_bug or (lambda text: None)
        self._open_guard = open_guard  # (path, create) -> a refusal text, or None; Luma cannot tell a folder from a file
        self._sock: socket.socket | None = None
        self._buffer = b""
        self.no_ack = False
        self._closed_at: float | None = None
        self.budget: Meter | None = None  # set by the service for the length of one transfer
        self.opens = 0
        self.connections = 0
        self.open_errors = 0  # per process: every `vFile:open` that got an F-1, and every create whose packet was sent with no reply

    # ---- connection ----------------------------------------------------------------------
    def close(self) -> None:
        """Drop the connection (the next call reconnects)."""
        sock, self._sock = self._sock, None
        if sock is not None:
            self._closed_at = time.monotonic()
            try:
                sock.close()
            except OSError:
                pass

    def reconnect(self) -> None:
        """Close and re-open; resets the open count."""
        self.close()
        if self._closed_at is not None:
            wait = self._pause_s - (time.monotonic() - self._closed_at)
            if wait > 0:
                time.sleep(wait)
        self._check_budget()
        sock = self._connect(self.host, self.port, self._wait_s())
        sock.settimeout(self._wait_s())
        self._sock, self._buffer, self.opens = sock, b"", 0
        self.no_ack = False
        self.connections += 1
        self._status_gate()
        self.start_no_ack()

    def start_no_ack(self) -> None:
        """QStartNoAckMode (query.c:115-119): the stub stops acking, so no '+' can ever be needed or sent (R3-B1)."""
        reply = self.transact(b"QStartNoAckMode")
        if reply != b"OK":
            self.close()
            raise RspError(f"QStartNoAckMode refused: {reply[:40]!r}")
        self.no_ack = True

    def _status_gate(self) -> None:
        """W0: the first packet of every connection is ``?``; only an exact ``W00`` passes, anything else closes at once."""
        try:
            reply = self.transact(b"?")
        except BaseException:  # a timeout, a spent budget or a transport error: classified as before W0
            self.close()
            raise
        if reply != b"W00":
            self.close()
            raise StatusNotClean(SELECTED_TEXT)

    def _check_budget(self) -> None:
        if self.budget is not None:
            self.budget.check()

    def _wait_s(self) -> float:
        """The longest one socket wait may take: the client timeout, cut to the time left in the budget."""
        if self.budget is None:
            return self.timeout
        return max(0.001, min(self.timeout, self.budget.remaining()))

    def _ensure(self) -> socket.socket:
        if self._sock is None:
            self.reconnect()
        assert self._sock is not None
        return self._sock

    # ---- framing -------------------------------------------------------------------------
    def _read(self, count: int) -> bytes:
        sock = self._ensure()
        while len(self._buffer) < count:
            chunk = sock.recv(65536)
            if not chunk:
                raise RspError("connection closed by the stub")
            self._buffer += chunk
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data

    def _read_until(self, marker: int) -> bytes:
        sock = self._ensure()
        while True:
            index = self._buffer.find(bytes((marker,)))
            if index >= 0:
                data, self._buffer = self._buffer[:index], self._buffer[index + 1:]
                return data
            chunk = sock.recv(65536)
            if not chunk:
                raise RspError("connection closed by the stub")
            self._buffer += chunk

    def transact(self, payload: bytes, *, grace: bool = False) -> bytes:
        """Send one packet and return the reply payload (still escaped).

        Raises ``TimedOut`` before sending when the budget is spent, and bounds every socket wait by the time
        left. ``grace`` (a close) ignores the budget but waits at most ``CLOSE_GRACE_S``.
        """
        if not grace:
            self._check_budget()
        sock = self._ensure()
        sock.settimeout(min(self.timeout, CLOSE_GRACE_S) if grace else self._wait_s())
        sock.sendall(frame(payload))
        return self._receive(sock)

    def _receive(self, sock: socket.socket) -> bytes:
        """Read one reply packet (the stub's ack, then ``$..#xx``) and check it. Never acknowledges it (R3-B1)."""
        first = b"" if self.no_ack else self._read(1)
        if not self.no_ack:
            # The '+' is optional (R4-M1): Luma's noAckSent survives a close (server.c:181-215), so a fresh connection can
            # already be in NoAck mode from its second packet on. A '$' first means the reply came without an ack.
            while first not in (b"+", b"-", b"$"):
                first = self._read(1)
            if first == b"-":
                raise RspError("stub asked for a resend (NAK)")
            if first == b"$":
                self.no_ack = True
        if first != b"$":
            while self._read(1) != b"$":  # the first packet after QStartNoAckMode still carries one last '+' (net.c:270-274)
                pass
        reply = self._read_until(0x23)
        wanted = int(self._read(2), 16)
        if checksum(reply) != wanted:
            # Never send '-' or '+' (R3-B1): a lone '+' pins Luma's single socket thread (net.c:194-213), and in NoAck mode drops us.
            raise RspError("bad checksum from the stub")
        return reply

    def transact_many(self, payloads: Sequence[bytes]) -> list[bytes]:
        """Send every packet back to back, then read the replies in order (pipelined).

        Same budget rules as ``transact``. Any error (NAK, bad checksum, closed connection, timeout) raises and
        leaves the unread replies on the wire: the caller must drop the connection (``close``).
        """
        self._check_budget()
        sock = self._ensure()
        sock.settimeout(self._wait_s())
        sock.sendall(b"".join(frame(payload) for payload in payloads))
        replies = []
        for _ in payloads:
            self._check_budget()
            sock.settimeout(self._wait_s())
            replies.append(self._receive(sock))
        return replies

    # ---- stat ----------------------------------------------------------------------------
    def stat(self, path: str) -> StatResult:
        """Stat one path; a missing file is ``exists=False``, any other failure raises."""
        reply = self.transact(b"vFile:fstat:" + _hex_path(path).encode())  # tio.c:500: the path stat is named fstat
        try:
            _parse_f(reply, "fstat")
        except VFileError as error:
            if error.errno == ERRNO_ENOENT:
                return StatResult(False)
            raise
        return StatResult(True)

    def stat_many(self, paths: Sequence[str]) -> list[StatResult]:
        """Stat several paths in one pipelined batch, results in the order of ``paths``.

        A missing file is ``exists=False``; any other failure (including a protocol error anywhere in the
        batch) raises and the whole batch is void: never a guessed answer. The caller closes the connection.
        """
        replies = self.transact_many([b"vFile:fstat:" + _hex_path(path).encode() for path in paths])
        results = []
        for reply in replies:
            try:
                _parse_f(reply, "fstat")
            except VFileError as error:
                if error.errno != ERRNO_ENOENT:
                    raise
                results.append(StatResult(False))
            else:
                results.append(StatResult(True))
        return results

    # ---- open / io -----------------------------------------------------------------------
    def _check_rule7(self, path: str, create: bool) -> None:
        """A fresh stat right before every open; never open a path that was not found; a create needs its parent to
        exist. Luma's stat cannot tell a folder from a file and a failed open leaks an SD archive handle until reboot, so
        the open guard (known folders, file extensions) runs first, before anything is sent."""
        wire_path(path)  # refused here, before any packet, when FS would answer EINVAL
        if self._open_guard is not None:
            why = self._open_guard(path, create)
            if why:
                raise OpenRefused(why)
        if self.stat(path).exists:
            return
        if not create:
            raise VFileError("open", ERRNO_ENOENT)
        if not self.stat(parent(path)).exists:
            raise VFileError("open", ERRNO_ENOENT)

    def _open_once(self, path: str, flags: int, on_sent: Callable[[], None] | None = None) -> int:
        if self.opens >= self.max_opens:
            self.reconnect()  # first, so the stat below is on the connection that opens
        self._check_rule7(path, bool(flags & O_CREAT))
        self.opens += 1
        if on_sent is not None:
            self._check_budget()
            self._ensure()  # a connect failure happens BEFORE the flag: "sent" means the open packet is about to go out
            on_sent()
        try:
            reply = self.transact(f"vFile:open:{_hex_path(path)},{flags:x},{0o644:x}".encode())
            return _parse_f(reply, "open")[0]
        except VFileError:
            self.open_errors += 1  # the server answered F-1 (Phase 3 m14: the first one stops the sitting)
            raise
        except BaseException:
            if on_sent is not None:
                self.open_errors += 1  # the open packet was (about to be) sent and no reply came: the server's result is unknown
            raise

    def open(self, path: str, flags: int = O_RDONLY, on_sent: Callable[[], None] | None = None) -> int:
        """Open after rule 7's stat. EMFILE cannot happen by design: if it does, reconnect, log a bug, retry once.

        ``on_sent`` runs immediately before the open packet is sent (review 2 B2/M6): from then on the file may
        exist or be truncated even if no reply ever comes."""
        try:
            return self._open_once(path, flags, on_sent)
        except VFileError as error:
            if error.errno != ERRNO_EMFILE or error.op != "open":
                raise
        self._on_bug(f"EMFILE on open after {self.opens} opens on connection {self.connections}: {path}")
        self.reconnect()
        return self._open_once(path, flags, on_sent)

    def close_fd(self, fd: int, *, grace: bool = False) -> None:
        """Close a descriptor (``grace``: even when the budget is spent)."""
        _parse_f(self.transact(f"vFile:close:{fd:x}".encode(), grace=grace), "close")

    def pread(self, fd: int, count: int, offset: int) -> bytes:
        """Read up to ``count`` bytes; a short or empty answer is normal (EOF or a capped reply)."""
        reply = self.transact(f"vFile:pread:{fd:x},{count:x},{offset:x}".encode())
        length, body = _parse_f(reply, "pread")
        return body[:length]

    def pwrite(self, fd: int, offset: int, data: bytes) -> int:
        """Write ``data`` at ``offset``; returns the byte count the stub accepted."""
        packet = f"vFile:pwrite:{fd:x},{offset:x},".encode() + escape(data)
        return _parse_f(self.transact(packet), "pwrite")[0]

    def unlink(self, path: str) -> None:
        """Delete a file that stats as existing right now (the caller checked it is one of ours)."""
        if not self.stat(path).exists:
            raise VFileError("unlink", ERRNO_ENOENT)
        _parse_f(self.transact(b"vFile:unlink:" + _hex_path(path).encode()), "unlink")

    # ---- whole-file helpers ----------------------------------------------------------------
    def pread_piece(self, fd: int, want: int, offset: int) -> bytes:
        """Up to ``want`` bytes, asking for at least 2. Luma's escape budget is the number of bytes READ (net.c:64), so a 1-byte
        read of an escapable byte comes back empty even in mid-file, which would read as EOF; with 2 the byte is returned
        unless it is the file's last."""
        return self.pread(fd, max(want, 2), offset)[:want]

    def file_size(self, path: str, meter: Callable[[int], None], *, limit: int) -> int:
        """The size of ``path``, learned by reading since ``stat`` has none: one open, 2-byte preads at doubling offsets until
        one is past the end, then a binary search. About 2 x log2(size) round trips, so the save copy (which reads to EOF
        anyway) does not use it. Raises ``TooLarge`` when a byte exists at offset ``limit``.

        Exact except for a lost final ``#`` ``$`` ``*`` ``}`` (see :func:`tail_status`). The search finds ``n`` with a byte
        at ``n - 1`` and none returned at ``n``. If byte ``n - 1`` is escapable, Luma only returned it because another byte
        follows, so the size is ``n + 1`` (exact). Otherwise a hidden escapable last byte cannot be excluded:
        ``self.size_tail_unverified`` is set."""
        fd = self.open(path, O_RDONLY)
        try:
            def has(offset: int) -> bool:
                piece = self.pread_piece(fd, 2, offset)
                if piece:
                    meter(1)
                return bool(piece)

            self.size_tail_unverified = True
            if not has(0):
                return 0  # an empty answer at 0 is also what a 1-byte file holding an escapable byte gives
            low, high = 0, 1  # a byte lies at `low`; nothing is known at `high`
            while has(high):
                if high >= limit:
                    raise TooLarge
                low, high = high, min(high * 2, limit)
            while high - low > 1:
                mid = (low + high) // 2
                low, high = (mid, high) if has(mid) else (low, mid)
            last = self.pread_piece(fd, 2, high - 1)
            if last and last[0] in ESCAPABLE:
                self.size_tail_unverified = False
                return high + 1
            return high
        finally:
            self._close_quietly(fd)

    size_tail_unverified = True

    def read_file(self, path: str, meter: Callable[[int], None], *, limit: int | None = None) -> bytes:
        """Read to EOF (the size is learned by reading). ``meter(n)`` is called per piece and may raise.

        ``limit`` bounds the bytes returned. Stops at ``limit`` without reading further. The last byte of the file cannot be
        proven when it is ``#`` ``$`` ``*`` ``}`` (see :func:`tail_status`).
        """
        fd = self.open(path, O_RDONLY)
        try:
            out = bytearray()
            while limit is None or len(out) < limit:
                want = READ_CHUNK if limit is None else min(READ_CHUNK, limit - len(out))
                piece = self.pread_piece(fd, want, len(out))
                if not piece:
                    break
                meter(len(piece))
                out += piece
            return bytes(out)
        finally:
            self._close_quietly(fd)

    def write_file(
        self, path: str, data: bytes, meter: Callable[[int], None], on_opened: Callable[[], None] = lambda: None,
        *, flags: int = O_WRONLY | O_CREAT | O_TRUNC, on_sent: Callable[[], None] | None = None,
    ) -> None:
        """Create or truncate ``path`` and write ``data``; ``meter(n)`` is called per piece and may raise.

        ``on_opened`` runs right after the open succeeded: from then on the old content is gone. ``on_sent`` runs
        right before the open packet goes out. ``flags`` lets ``put_new`` ask for ``O_CREAT | O_EXCL``.
        """
        fd = self.open(path, flags, on_sent)
        on_opened()
        try:
            position = 0
            for piece in pieces(data):
                written = self.pwrite(fd, position, piece)
                if written != len(piece):
                    raise RspError(f"pwrite wrote {written} of {len(piece)} bytes")
                position += written
                meter(written)
        finally:
            self._close_quietly(fd)

    def _close_quietly(self, fd: int) -> None:
        """Close ``fd``; if that fails the connection is in doubt, so drop it rather than mask the first error."""
        if self._sock is None:
            return  # the connection is gone, and with it the handle
        try:
            self.close_fd(fd, grace=True)
        except (RspError, OSError, TimedOut):
            self.close()
