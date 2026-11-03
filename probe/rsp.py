"""Probe-grade GDB Remote Serial Protocol client for Luma's Rosalina stub.

Facts it encodes (docs/research/console-side.md section 2):
  * checksummed ``$...#xx`` framing, ``}``-escaping of binary data, optional NoAck mode;
  * PacketSize 0x400, so ``m`` reads are capped at 512 bytes;
  * vFile has open/close/pread/pwrite/stat/unlink and no listing, no mkdir.

Rule 7 (docs/PLAN.md section 3) is built into :class:`VFile`: an ``open`` is only ever sent after a
successful ``stat`` of that path (or, for a create, of its parent); the client reconnects before
the 31st open; only stat calls are pipelined.  A probe-only ``max_opens`` override exists for P0.5
and is refused unless the connection is fresh.
"""
from __future__ import annotations

import posixpath
import re
import socket
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass

DEFAULT_MAX_OPENS = 30
MEM_READ_MAX = 512
STAT_PIPELINE = 5
PREAD_DEFAULT = 4096

O_RDONLY, O_WRONLY, O_RDWR = 0x0, 0x1, 0x2
O_CREAT, O_TRUNC, O_APPEND = 0x200, 0x400, 0x8
ERRNO_ENOENT = 2
ERRNO_EMFILE = 24
ERRNO_EISDIR = 21
RECONNECT_PAUSE_S = 0.2     # Luma frees the port's context on its next poll; connect too soon and it is dropped

_ESCAPED = {0x23, 0x24, 0x7D, 0x2A}


class RspError(RuntimeError):
    """Transport or protocol failure."""


class FileTooLarge(RspError):
    """``file_size`` found a byte at the limit (a size answer, not a transport failure)."""


class WirePathError(RspError):
    """A path FS would refuse (no leading ``/`` once ``sdmc:`` is stripped, or a ``:``): refused before sending."""


def wire_path(path: str) -> str:
    """The path as FS wants it: ``sdmc:`` stripped, no trailing slash (Luma passes the hex bytes on as an FS path, tio.c:165-184)."""
    if path.startswith("sdmc:"):
        path = path[len("sdmc:"):]
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"
    if not path.startswith("/") or ":" in path:
        raise WirePathError(f"not an FS path: {path!r}")
    return path


# One pwrite must fit Luma's 1028-byte receive buffer (gdb.h:153): the '#' index is 1 + 13 + 2 + 1 + 8 + 1 + escaped <= 1027.
PWRITE_ESCAPED_MAX = 1027 - (1 + 13 + 2 + 1 + 8 + 1)


class VFileError(RspError):
    """A vFile call answered ``F-1,errno``."""

    def __init__(self, op: str, errno: int):
        super().__init__(f"vFile:{op} failed, errno {errno}")
        self.op = op
        self.errno = errno


class Rule7Violation(RspError):
    """The caller tried to break a file rule (open without stat, pipelined open, ...)."""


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
    """Existence only: Luma's vFile stat never fills the size and escapes its own buffer into itself (tio.c, v13.4 and
    master), so a success body is ``F0;`` repeated; no size, no mode."""

    exists: bool


class RspClient:
    """One TCP connection to a Luma GDB port (4000-4003) with blocking request/response calls."""

    def __init__(self, host: str, port: int, *, timeout: float = 5.0,
                 connect: Callable[[str, int, float], socket.socket] | None = None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._connect = connect or (lambda h, p, t: socket.create_connection((h, p), t))
        self.sock: socket.socket | None = None
        self.no_ack = False
        self.extended = False
        self._buffer = b""
        self.connections = 0
        self.requests = 0
        self.vfile = VFile(self)
        self.reconnect()

    # ---- connection ---------------------------------------------------------------------
    def reconnect(self) -> None:
        """Close and re-open the TCP connection (resets NoAck, extended mode and the open count)."""
        had_connection = self.sock is not None
        self.close()
        if had_connection:
            time.sleep(RECONNECT_PAUSE_S)
        self.sock = self._connect(self.host, self.port, self.timeout)
        self.sock.settimeout(self.timeout)
        self.no_ack = False
        self.extended = False
        self._buffer = b""
        self.connections += 1
        self.requests = 0
        self.vfile.on_connect()

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            finally:
                self.sock = None

    def __enter__(self) -> RspClient:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- framing -----------------------------------------------------------------------
    def _read(self, count: int) -> bytes:
        while len(self._buffer) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RspError("connection closed by the stub")
            self._buffer += chunk
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data

    def _read_until(self, marker: int) -> bytes:
        while True:
            index = self._buffer.find(bytes((marker,)))
            if index >= 0:
                data, self._buffer = self._buffer[:index], self._buffer[index + 1:]
                return data
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RspError("connection closed by the stub")
            self._buffer += chunk

    def _send_frame(self, payload: bytes) -> None:
        self.sock.sendall(frame(payload))
        self.requests += 1

    def _recv_payload(self) -> bytes:
        """Read one reply packet, verify its checksum, ack it unless NoAck, return it still escaped."""
        while True:
            lead = self._read(1)
            if lead == b"$":
                break
            # stray '+'/'-' acks and notification noise are skipped
        payload = self._read_until(0x23)
        wanted = int(self._read(2), 16)
        if checksum(payload) != wanted:
            if not self.no_ack:
                self.sock.sendall(b"-")
            raise RspError("bad checksum from the stub")
        if not self.no_ack:
            self.sock.sendall(b"+")
        return payload

    def _read_ack(self) -> None:
        if self.no_ack:
            return
        ack = self._read(1)
        while ack not in (b"+", b"-"):
            ack = self._read(1)
        if ack == b"-":
            raise RspError("stub asked for a resend (NAK)")

    def transact(self, payload: bytes | str) -> bytes:
        """Send one packet and return the reply payload (escaped bytes as received)."""
        data = payload.encode() if isinstance(payload, str) else payload
        self._send_frame(data)
        self._read_ack()
        return self._recv_payload()

    def send_only(self, payload: bytes | str) -> None:
        """Send a packet without waiting (for ``c``, whose reply is a later stop reply)."""
        data = payload.encode() if isinstance(payload, str) else payload
        self._send_frame(data)
        self._read_ack()

    def interrupt(self) -> None:
        """Send the bare 0x03 break byte."""
        self.sock.sendall(b"\x03")

    def recv_stop_reply(self) -> bytes:
        """Wait for the next packet (a stop reply after ``c`` or ``vAttach``)."""
        return self._recv_payload()

    # ---- session commands --------------------------------------------------------------
    def q_supported(self) -> dict[str, str | bool]:
        """Negotiate features; returns the stub's feature map (``PacketSize`` stays hex text)."""
        reply = self.transact("qSupported:multiprocess+;swbreak+;vContSupported+").decode()
        features: dict[str, str | bool] = {}
        for item in reply.split(";"):
            if item.endswith("+") and "=" not in item:
                features[item[:-1]] = True
            elif "=" in item:
                key, value = item.split("=", 1)
                features[key] = value
        return features

    def start_no_ack(self) -> None:
        """Enter NoAck mode; after this a stray '+' would kill the session, so none is sent."""
        reply = self.transact("QStartNoAckMode")
        if reply != b"OK":
            raise RspError(f"QStartNoAckMode refused: {reply!r}")
        self.no_ack = True

    def enable_extended(self) -> None:
        """Send ``!`` (ports 4000-4002 only)."""
        if self.transact("!") != b"OK":
            raise RspError("extended mode refused")
        self.extended = True

    def osdata(self, annex: str = "processes") -> str:
        """Read ``qXfer:osdata:read:<annex>`` completely (``m``/``l`` chunking)."""
        out = b""
        offset = 0
        while True:
            reply = self.transact(f"qXfer:osdata:read:{annex}:{offset:x},3e0")
            if not reply or reply[:1] not in (b"m", b"l"):
                raise RspError(f"osdata read failed: {reply!r}")
            body = unescape(reply[1:])
            out += body
            offset += len(body)
            if reply[:1] == b"l":
                return out.decode(errors="replace")

    def processes(self) -> list[tuple[int, str]]:
        """List (displayed pid, 8-character name) from the osdata processes table."""
        root = ET.fromstring(self.osdata("processes"))
        found = []
        for item in root.iter("item"):
            columns = {c.get("name"): (c.text or "") for c in item.iter("column")}
            text = columns.get("pid", "0")
            found.append((int(text) if text.isdigit() else int(text, 16), columns.get("command", "")))
        return found

    def cfw_version(self) -> str:
        """Return the CFW version text from osdata (the annex whose name mentions cfw)."""
        types = self.osdata("")
        annexes = re.findall(r'<column name="type">([^<]*)</column>', types)
        names = [a for a in annexes if "cfw" in a.lower()]
        return self.osdata(names[0]) if names else ""

    def v_attach(self, pid: int) -> bytes:
        """``vAttach;<pid>`` (extended mode); the process halts and the stop reply comes back."""
        return self.transact(f"vAttach;{pid:x}")

    def v_run(self, title_id: str, media_type: str = "1") -> bytes:
        """``vRun`` with the hex-in-hex arguments Luma expects (media type 1 = SD)."""
        args = ";".join(a.encode().hex() for a in (title_id, media_type))
        return self.transact(f"vRun;{args}")

    def read_memory(self, address: int, length: int) -> bytes:
        """Read memory in <= 512-byte ``m`` packets."""
        out = b""
        while length > 0:
            count = min(length, MEM_READ_MAX)
            reply = self.transact(f"m{address:x},{count:x}")
            if reply[:1] == b"E" or len(reply) != count * 2:
                raise RspError(f"memory read at {address:#x} failed: {reply!r}")
            out += bytes.fromhex(reply.decode())
            address += count
            length -= count
        return out

    def cont(self) -> None:
        """Continue (``c``); the later stop reply, if any, is not awaited."""
        self.send_only("c")

    def detach(self) -> bytes:
        """``D``: detach and let the process run."""
        return self.transact("D")

    def kill(self) -> bytes:
        """``k``: terminate the debugged process."""
        return self.transact("k")


class VFile:
    """vFile operations of one :class:`RspClient`, with rule 7 enforced."""

    def __init__(self, client: RspClient):
        self.client = client
        self.max_opens = DEFAULT_MAX_OPENS
        self._override_allowed = True
        self.opens = 0

    def on_connect(self) -> None:
        self.opens = 0
        self.max_opens = DEFAULT_MAX_OPENS
        self._override_allowed = True

    # ---- probe-only override -------------------------------------------------------------
    def set_probe_max_opens(self, limit: int) -> None:
        """P0.5 only: raise the open limit; refused unless this connection is fresh."""
        if self.opens or not self._override_allowed:
            raise Rule7Violation("max_opens override is allowed only on a fresh connection")
        self.max_opens = limit
        self._override_allowed = False

    # ---- stat ----------------------------------------------------------------------------
    @staticmethod
    def _parse_f(reply: bytes, op: str) -> tuple[int, bytes]:
        if not reply.startswith(b"F"):
            raise RspError(f"vFile:{op} unexpected reply {reply!r}")
        head, _, body = reply[1:].partition(b";")
        fields = head.split(b",")
        value = int(fields[0], 16) if not fields[0].startswith(b"-") else -int(fields[0][1:], 16)
        if value < 0:
            errno = int(fields[1], 16) if len(fields) > 1 else 0
            raise VFileError(op, errno)
        return value, unescape(body)

    def stat_request(self, path: str) -> bytes:
        """The raw packet for a stat of ``path`` (used for pipelining)."""
        return b"vFile:fstat:" + wire_path(path).encode().hex().encode()  # tio.c:500: the path stat is named fstat

    def _decode_stat(self, reply: bytes, path: str) -> StatResult:
        try:
            self._parse_f(reply, "fstat")
        except VFileError as error:
            if error.errno == ERRNO_ENOENT:
                return StatResult(False)
            raise
        return StatResult(True)

    def stat(self, path: str) -> StatResult:
        """Stat one path; a missing file is ``exists=False``, any other failure raises."""
        return self._decode_stat(self.client.transact(self.stat_request(path)), path)

    def exists(self, path: str) -> bool:
        """The tool is ``exists``, not ``stat``: size comes from reading to EOF."""
        return self.stat(path).exists

    def exists_many(self, paths: list[str], *, per_write: int = STAT_PIPELINE) -> list[bool]:
        """Pipeline stat calls only: ``per_write`` requests per send, replies read in order."""
        results: list[bool] = []
        client = self.client
        try:
            for start in range(0, len(paths), per_write):
                chunk = paths[start:start + per_write]
                blob = b"".join(frame(self.stat_request(p)) for p in chunk)
                client.sock.sendall(blob)
                client.requests += len(chunk)
                for path in chunk:
                    client._read_ack()
                    results.append(self._decode_stat(client._recv_payload(), path).exists)
        except BaseException:
            client.reconnect()          # unread replies would desynchronise every later request
            raise
        return results

    # ---- open / io -------------------------------------------------------------------------
    def _check_rule7(self, path: str, create: bool) -> None:
        """Rule 7: a fresh stat right before every open (a cached one can be stale: the file may have gone),
        never of a directory; a create needs the parent to exist."""
        if self.stat(path).exists:
            return  # a folder is not caught here: Luma's stat cannot tell it from a file
        if not create:
            raise VFileError("open", ERRNO_ENOENT)  # never open a path that was not found
        parent = posixpath.dirname(path.rstrip("/"))
        if parent == "sdmc:":
            parent = "sdmc:/"
        if not parent or not self.exists(parent):
            raise VFileError("open", ERRNO_ENOENT)  # never create under a missing parent

    def open(self, path: str, flags: int = O_RDONLY, mode: int = 0o644) -> int:
        """Open after rule 7's stat; reconnect first when the open budget is used up."""
        create = bool(flags & O_CREAT)
        if self._override_allowed and self.opens >= self.max_opens:
            self.client.reconnect()          # first, so the stat below is on the connection that opens
        self._check_rule7(path, create)
        self.opens += 1
        reply = self.client.transact(
            f"vFile:open:{wire_path(path).encode().hex()},{flags:x},{mode:x}".encode())
        fd, _ = self._parse_f(reply, "open")
        return fd

    def close(self, fd: int) -> None:
        self._parse_f(self.client.transact(f"vFile:close:{fd:x}".encode()), "close")

    def pread(self, fd: int, count: int, offset: int) -> bytes:
        """Read up to ``count`` bytes; a short or empty answer is normal (EOF or a capped reply)."""
        reply = self.client.transact(f"vFile:pread:{fd:x},{count:x},{offset:x}".encode())
        length, body = self._parse_f(reply, "pread")
        return body[:length]

    def pread_piece(self, fd: int, want: int, offset: int) -> bytes:
        """At least a 2-byte ask: Luma's escape budget is the bytes read (net.c:64), so a 1-byte read of ``#$*}`` is empty."""
        return self.pread(fd, max(want, 2), offset)[:want]

    def pwrite(self, fd: int, offset: int, data: bytes) -> int:
        """Write ``data`` at ``offset`` (binary-escaped); returns the byte count the stub accepted."""
        packet = f"vFile:pwrite:{fd:x},{offset:x},".encode() + escape(data)
        written, _ = self._parse_f(self.client.transact(packet), "pwrite")
        return written

    def unlink(self, path: str, *, owned: set[str] | frozenset[str]) -> None:
        """Delete a file this run made: ``path`` must be in ``owned`` and must stat as a file right now."""
        if path not in owned:
            raise Rule7Violation(f"refusing to delete a file this run did not make: {path}")
        if not self.stat(path).exists:
            raise VFileError("unlink", ERRNO_ENOENT)
        self._parse_f(self.client.transact(b"vFile:unlink:" + wire_path(path).encode().hex().encode()),
                      "unlink")

    # ---- whole-file helpers -----------------------------------------------------------------
    def read_file(self, path: str, *, chunk: int = PREAD_DEFAULT, offset: int = 0,
                  limit: int | None = None) -> bytes:
        """Read a file to EOF (or ``limit`` bytes); returns b"" semantics via exists() first."""
        fd = self.open(path)
        try:
            out = bytearray()
            position = offset
            while limit is None or len(out) < limit:
                want = chunk if limit is None else min(chunk, limit - len(out))
                piece = self.pread_piece(fd, want, position)
                if not piece:
                    break
                out += piece
                position += len(piece)
            return bytes(out)
        finally:
            self.close(fd)

    def file_size(self, path: str, *, limit: int = 1 << 30) -> int:
        """The size of ``path``, learned by 1-byte preads (stat has none): doubling offsets, then a binary search."""
        fd = self.open(path)
        try:
            def has(offset: int) -> bool:
                return bool(self.pread_piece(fd, 2, offset))

            if not has(0):
                return 0
            low, high = 0, 1
            while has(high):
                if high >= limit:
                    raise FileTooLarge(f"{path} is larger than {limit} bytes")
                low, high = high, min(high * 2, limit)
            while high - low > 1:
                mid = (low + high) // 2
                low, high = (mid, high) if has(mid) else (low, mid)
            last = self.pread_piece(fd, 2, high - 1)
            return high + 1 if last and last[0] in _ESCAPED else high  # an escapable byte is only returned when one follows
        finally:
            self.close(fd)

    def write_file(self, path: str, data: bytes, *, chunk: int = 1024) -> None:
        """Create or truncate ``path`` and write ``data`` in ``chunk``-byte pwrites."""
        fd = self.open(path, O_WRONLY | O_CREAT | O_TRUNC)
        try:
            position = 0
            while position < len(data):
                size, end = 0, position  # cut by the ESCAPED length so the packet fits Luma's receive buffer
                while end < len(data) and end - position < chunk and size + (2 if data[end] in _ESCAPED else 1) <= PWRITE_ESCAPED_MAX:
                    size += 2 if data[end] in _ESCAPED else 1
                    end += 1
                piece = data[position:end]
                written = self.pwrite(fd, position, piece)
                if written != len(piece):
                    raise RspError(f"pwrite wrote {written} of {len(piece)} bytes")
                position += written
        finally:
            self.close(fd)
