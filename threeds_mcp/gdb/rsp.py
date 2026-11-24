"""Async GDB Remote Serial Protocol client for Luma's Rosalina stub (lane G).

Copied in shape from ``probe/rsp.py`` (checksummed ``$...#xx`` framing, ``}`` escaping, acks kept on
because NoAck mode turns a stray ``+`` into a dead session) and made async with anyio. It has no vFile
part: lane F owns the file port. Facts (docs/research/console-side.md section 2): PacketSize 0x400, so an
``m`` read is at most 512 bytes; a socket close detaches the debugged process and resumes it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
import xml.etree.ElementTree as ET

import anyio
import anyio.abc

MEM_READ_MAX = 512
MAX_PACKET_BYTES = 0x1000  # PacketSize is 0x400; escaping can double a payload, so 4 KiB is a hard upper bound
OSDATA_MAX_CHUNKS = 64  # at most this many ``qXfer:osdata`` round trips per table
OSDATA_MAX_BYTES = 64 * 1024  # and at most this many bytes of it
OSDATA_CHUNK = 0x3E0
_ESCAPED = {0x23, 0x24, 0x7D, 0x2A}
_STOP_RE = re.compile(rb"^[STWX][0-9a-fA-F]{2}")
_HEX_PAIR = re.compile(rb"^[0-9a-fA-F]{2}$")
_DECIMAL = re.compile(r"^[0-9]{1,10}$")


class RspError(RuntimeError):
    """Transport or protocol failure."""


class RspTimeout(RspError):
    """A packet did not complete in time."""


class RspReplyError(RspError):
    """A well-formed reply that says no (``E14``, a short or non-hex memory reply): the transport is fine."""


class RspUnexpectedStop(RspError):
    """A stop or crash packet arrived where an ack belongs: the target stopped by itself."""

    def __init__(self, reply: bytes) -> None:
        super().__init__(f"unexpected stop reply {reply[:40]!r}")
        self.reply = reply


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


def is_stop_reply(reply: bytes) -> bool:
    """True for a stop reply (``S05``, ``T05...``, ``W00``, ``X0b``); memory replies are hex and ``E..`` is an error."""
    return _STOP_RE.match(reply) is not None


_STOP_PID_RE = re.compile(rb"thread:p([0-9a-fA-F]+)\.")


def stop_pid(reply: bytes) -> int | None:
    """The (displayed) pid in a ``T`` stop reply's ``thread:p<pid>.<tid>`` (debug.c:335, thread.c:105), or None."""
    found = _STOP_PID_RE.search(reply)
    return int(found.group(1), 16) if found else None


def stop_signal(reply: bytes) -> int | None:
    """The signal number of an ``S``/``T`` stop reply, the exit code of ``W``, or None for anything else."""
    if not is_stop_reply(reply):
        return None
    return int(reply[1:3], 16)


_STOP_EXPECTING = (b"?", b"vAttach", b"vRun", b"c", b"s", b"vCont")  # requests whose reply is a stop reply


class RspStream:
    """One TCP connection to a Luma GDB port with request/response calls, each under a deadline."""

    def __init__(self, stream: anyio.abc.ByteStream) -> None:
        self._stream = stream
        self._buffer = b""
        self._early: bytes | None = None
        self.requests = 0
        self.pending = False  # True while a request has no complete reply yet
        self.no_ack = False  # set once a '$' was taken as the reply: the context is in NoAck, Luma sends no '+' (net.c:253-257, server.c:181-215)
        self.attached_pid: int | None = None  # the displayed pid this connection attached or launched: `D;pid` and `vKill;pid` need it (debug.c:155-204)

    async def aclose(self) -> None:
        """Close the socket (Luma then detaches the process and resumes it); safe inside a cancelled scope."""
        with anyio.CancelScope(shield=True), anyio.move_on_after(1.0):
            try:
                await self._stream.aclose()
            except OSError:
                pass

    def raw_socket(self):  # noqa: ANN201 - the platform socket, or None when the stream has none (a test pipe)
        """The underlying socket, for options a catch session sets (keepalive, R1.4 (c))."""
        return self._stream.extra(anyio.abc.SocketAttribute.raw_socket, None)

    async def peer_closed(self, wait: float) -> bool:
        """True when the stub has closed the connection (a reboot looks like this); waits at most ``wait`` s."""
        try:
            with anyio.fail_after(wait):
                await self._fill()
        except TimeoutError:
            return False
        except RspError:
            return True
        return False

    # ---- framing ---------------------------------------------------------------------------
    async def _fill(self) -> None:
        try:
            chunk = await self._stream.receive(65536)
        except anyio.EndOfStream as exc:
            raise RspError("connection closed by the stub") from exc
        except (anyio.BrokenResourceError, anyio.ClosedResourceError) as exc:
            raise RspError("connection broken") from exc
        self._buffer += chunk

    async def _send_raw(self, data: bytes) -> None:
        try:
            await self._stream.send(data)
        except (anyio.BrokenResourceError, anyio.ClosedResourceError, OSError) as exc:
            raise RspError("send failed") from exc

    async def _parse_buffer(self) -> tuple[str, bytes] | None:
        """Take one ack or one whole packet off the buffer, or None when more bytes are needed.

        Nothing is consumed from a partial packet, so a packet split across reads is never lost.
        """
        buf = self._buffer
        while buf and buf[0] not in (0x2B, 0x2D, 0x24):  # junk before an ack or a '$'
            buf = buf[1:]
        self._buffer = buf
        if not buf:
            return None
        if buf[0] != 0x24:
            self._buffer = buf[1:]
            return "ack", buf[:1]
        end = buf.find(b"#", 1)
        if end < 0:
            if len(buf) > MAX_PACKET_BYTES + 4:
                raise RspError(f"packet longer than {MAX_PACKET_BYTES} bytes without a terminator")
            return None
        if end - 1 > MAX_PACKET_BYTES:
            raise RspError(f"packet longer than {MAX_PACKET_BYTES} bytes")
        if len(buf) < end + 3:
            return None
        payload, wanted = buf[1:end], buf[end + 1 : end + 3]
        self._buffer = buf[end + 3 :]
        # Never answer a reply with '+' or '-' (R3-B1): Luma needs no ack from us, a lone '+' pins its single socket thread
        # (net.c:194-213) and in NoAck mode it drops the connection (net.c:197-198).
        if not _HEX_PAIR.match(wanted):
            raise RspError(f"checksum {wanted!r} is not hexadecimal")
        if checksum(payload) != int(wanted, 16):
            raise RspError("bad checksum from the stub")
        return "packet", payload

    async def _next(self) -> tuple[str, bytes]:
        while True:
            item = await self._parse_buffer()
            if item is not None:
                return item
            await self._fill()

    async def _recv_payload(self) -> bytes:
        """Read one reply packet (verified, never acked), return it still escaped; stray acks are skipped."""
        if self._early is not None:  # a reply that came without a '+' (see _read_ack)
            early, self._early = self._early, None
            return early
        while True:
            kind, data = await self._next()
            if kind == "packet":
                return data

    async def _read_ack(self, *, reply_ok: bool = False, stop_ok: bool = False) -> None:
        """Wait for the stub's ``+``, which is OPTIONAL: Luma's noAckSent survives a close (server.c:181-215), so a context can
        already be in NoAck mode on a fresh connection and answer with no ``+`` at all (R4-M1).

        A ``$`` in the ack slot is then the reply itself (kept for ``_recv_payload``) when ``reply_ok``; a stop reply there is
        the target stopping by itself unless the request wanted one (``stop_ok``); anything else is a protocol error.
        """
        while True:
            buf = self._buffer
            while buf and buf[0] not in (0x2B, 0x2D, 0x24):  # junk before an ack or a '$'
                buf = buf[1:]
            self._buffer = buf
            if buf and buf[0] == 0x24:
                kind, data = await self._next()
                if is_stop_reply(data) and not stop_ok:
                    raise RspUnexpectedStop(data)
                if not reply_ok:
                    raise RspError(f"packet {data[:40]!r} where an ack belongs")
                self._early = data
                self.no_ack = True
                return
            if buf:
                self._buffer = buf[1:]
                if buf[:1] == b"-":
                    raise RspError("stub asked for a resend (NAK)")
                return
            await self._fill()

    # ---- calls -----------------------------------------------------------------------------
    async def transact(self, payload: bytes | str, timeout: float) -> bytes:
        """Send one packet and return the reply payload (escaped bytes as received); ``RspTimeout`` past ``timeout`` s.

        ``pending`` stays True when this raises: a late reply may still arrive, so the connection can no
        longer be trusted to pair requests with replies.
        """
        data = payload.encode() if isinstance(payload, str) else payload
        try:
            with anyio.fail_after(timeout):
                self.pending = True
                await self._send_raw(frame(data))
                self.requests += 1
                await self._read_ack(reply_ok=True, stop_ok=data.startswith(_STOP_EXPECTING))
                reply = await self._recv_payload()
                self.pending = False
                return reply
        except TimeoutError as exc:
            raise RspTimeout(f"no reply to {data[:24]!r} within {timeout:.2f} s") from exc

    async def send_only(self, payload: bytes | str, timeout: float) -> None:
        """Send a packet and read its ack only (for ``c``, whose reply is a later stop reply)."""
        data = payload.encode() if isinstance(payload, str) else payload
        try:
            with anyio.fail_after(timeout):
                self.pending = True
                await self._send_raw(frame(data))
                self.requests += 1
                if not self.no_ack:  # in NoAck Luma sends nothing for `c` until a stop: the send is the confirmation
                    await self._read_ack()
                self.pending = False
        except TimeoutError as exc:
            raise RspTimeout(f"no ack for {data[:24]!r} within {timeout:.2f} s") from exc

    async def send_frame(self, payload: bytes | str) -> None:
        """Send one framed packet and read nothing (a catch session's reader reads every reply and ack)."""
        data = payload.encode() if isinstance(payload, str) else payload
        await self._send_raw(frame(data))
        self.requests += 1

    async def send_interrupt(self) -> None:
        """Send the bare ``\\x03`` break byte (no frame, no ack)."""
        await self._send_raw(b"\x03")

    async def poll_packet(self, wait: float) -> bytes | None:
        """Return a packet that is already on its way (a stop reply after ``c``), or None after ``wait`` s.

        A half-received packet stays in the buffer for the next call.
        """
        try:
            with anyio.fail_after(wait):
                return await self._recv_payload()
        except TimeoutError:
            return None

    # ---- the commands the client uses --------------------------------------------------------------
    async def osdata(self, annex: str, timeout: float) -> str:
        """Read ``qXfer:osdata:read:<annex>`` completely (``m``/``l`` chunking), bounded in chunks and in bytes."""
        out = b""
        for _ in range(OSDATA_MAX_CHUNKS):
            reply = await self.transact(f"qXfer:osdata:read:{annex}:{len(out):x},{OSDATA_CHUNK:x}", timeout)
            if not reply or reply[:1] not in (b"m", b"l"):
                raise RspError(f"osdata read failed: {reply[:40]!r}")
            body = unescape(reply[1:])
            if reply[:1] == b"m" and not body:
                raise RspError("osdata made no progress (an empty chunk with more to come)")
            out += body
            if len(out) > OSDATA_MAX_BYTES:
                raise RspError(f"osdata longer than {OSDATA_MAX_BYTES} bytes")
            if reply[:1] == b"l":
                return out.decode(errors="replace")
        raise RspError(f"osdata needs more than {OSDATA_MAX_CHUNKS} chunks")


def parse_processes(xml_text: str) -> list[tuple[int, str]]:
    """List (displayed pid, 8-character name) from the osdata ``processes`` table."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise RspError(f"osdata processes is not XML: {exc}") from exc
    found = []
    for item in root.iter("item"):
        columns = {c.get("name"): (c.text or "") for c in item.iter("column")}
        text = columns.get("pid", "").strip()
        if not _DECIMAL.match(text):  # Luma prints decimal pids; a missing or odd one is an error, never 0 or a hex guess
            raise RspError(f"osdata pid {text!r} is not a decimal number")
        found.append((int(text), columns.get("command", "").strip()))
    return found


def parse_cfw_version(xml_text: str) -> str:
    """The Luma version ("v13.4") out of the osdata cfwversion table; "" when it cannot be read."""
    match = re.search(r"Luma3DS\s+(v?[0-9][0-9A-Za-z.\-]*)", xml_text)
    if match:
        return match.group(1) if match.group(1).startswith("v") else "v" + match.group(1)
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return ""
    for column in root.iter("column"):
        text = (column.text or "").strip()
        if text:
            return text
    return ""


def decode_memory(reply: bytes, count: int) -> bytes:
    """Decode an ``m`` reply of exactly ``count`` bytes; raises ``RspError`` for an error or a short reply."""
    if reply[:1] == b"E" or len(reply) != count * 2:
        raise RspReplyError(f"memory read failed: {reply[:40]!r}")
    try:
        return bytes.fromhex(reply.decode("ascii"))
    except ValueError as exc:
        raise RspReplyError(f"memory reply is not hex: {reply[:40]!r}") from exc


# ---- parsers for a catch run (KIT-PLAN section 2.K1): pure, bounded, no xml.etree on network text -----------------------
PARSE_MAX_BYTES = 0x10000  # the longest text any parser below reads
PARSE_MAX_ITEMS = 256  # the most threads or map rows kept
_REG_NAMES = {**{f"{i:x}": f"r{i}" for i in range(13)}, "d": "sp", "e": "lr", "f": "pc", "19": "cpsr"}


@dataclass(frozen=True)
class Stop:
    """A parsed ``T`` stop reply: the signal, the thread token, the core, the CPU registers and the other ``key:value`` fields."""

    signal: int
    thread: str = ""
    core: int | None = None
    registers: dict[str, int] = field(default_factory=dict)
    extra: dict[str, str] = field(default_factory=dict)
    pid: int | None = None


def parse_stop(reply: bytes) -> Stop:
    """Parse a ``T<sig>thread:..;core:..;<reg>:<8 hex>;...`` reply (Luma debug.c:335-359). ``S``/``W``/``X`` give the signal alone.

    Registers are byte-swapped words as Luma sends them (``__builtin_bswap32``), so ``0:78563412`` is r0 = 0x12345678.
    Floating-point registers (``1a:`` and up) are skipped; bare flags (``swbreak:``) land in ``extra`` with an empty value.
    """
    if len(reply) > MAX_PACKET_BYTES or not is_stop_reply(reply):
        raise RspError(f"not a stop reply: {reply[:24]!r}")
    signal = int(reply[1:3], 16)
    if reply[:1] != b"T":
        return Stop(signal)
    thread = ""
    core = None
    registers: dict[str, int] = {}
    extra: dict[str, str] = {}
    for item in reply[3:].decode("ascii", errors="replace").split(";"):
        key, sep, value = item.partition(":")
        if not sep:
            continue
        if key == "thread":
            thread = value
        elif key == "core":
            core = _hex_or_none(value)
        elif key in _REG_NAMES:
            word = _hex_or_none(value)
            if word is None or len(value) != 8:
                raise RspError(f"stop register {key!r} is not an 8-digit word: {value[:20]!r}")
            registers[_REG_NAMES[key]] = int.from_bytes(word.to_bytes(4, "big"), "little")
        else:
            extra[key] = value
    return Stop(signal, thread, core, registers, extra, stop_pid(reply))


def _hex_or_none(text: str) -> int | None:
    return int(text, 16) if re.fullmatch(r"[0-9a-fA-F]{1,16}", text) else None


def parse_output(packet: bytes) -> str:
    """The text of an ``O<hex>`` console-output packet (UTF-8, bad bytes replaced); RspError when it is not one."""
    if packet[:1] != b"O" or len(packet) > MAX_PACKET_BYTES or not re.fullmatch(rb"[0-9a-fA-F]*", packet[1:]) or len(packet) % 2 == 0:
        raise RspError(f"not an O packet: {packet[:24]!r}")
    return bytes.fromhex(packet[1:].decode("ascii")).decode("utf-8", errors="replace")


@dataclass(frozen=True)
class FileIo:
    """A GDB File-I/O request ``F<func>,<arg>,...`` (Luma hio.c:37-62); each arg is its raw text (``addr/len`` for strings)."""

    func: str
    args: tuple[str, ...]


_FUNC_RE = re.compile(r"[a-z_]{1,16}")
_ARG_RE = re.compile(r"[0-9a-fA-F]{1,16}(?:/[0-9a-fA-F]{1,8})?")


def parse_file_io(packet: bytes) -> FileIo:
    """Parse an ``F`` request. Not an ``F<name>`` request (including an ``F<n>`` reply), a long one or a bad argument: RspError."""
    if packet[:1] != b"F" or len(packet) > 256:
        raise RspError(f"not an F request: {packet[:24]!r}")
    func, *args = packet[1:].decode("ascii", errors="replace").split(",")
    if not _FUNC_RE.fullmatch(func) or len(args) > 8 or any(not _ARG_RE.fullmatch(a) for a in args):
        raise RspError(f"bad F request: {packet[:40]!r}")
    return FileIo(func, tuple(args))


@dataclass(frozen=True)
class ThreadInfo:
    id: str
    core: int | None = None
    name: str = ""


@dataclass(frozen=True)
class MapRegion:
    kind: str
    start: int
    length: int
    perms: str = ""
    state: str = ""


_TAG_RE = re.compile(r"<(/?)([a-z-]+)((?:\s+[a-z-]+=\"[^\"<>]*\")*)\s*(/?)>")
_ATTR_RE = re.compile(r"([a-z-]+)=\"([^\"<>]*)\"")


def _tags(text: str, root: str, item: str) -> list[dict[str, str]]:
    """The attribute dicts of every ``<item .../>`` inside ``<root>``; any other shape is an RspError (fixed shapes only)."""
    if len(text) > PARSE_MAX_BYTES:
        raise RspError(f"{root} text longer than {PARSE_MAX_BYTES} bytes")
    body = re.sub(r"^\s*<\?xml[^>]*\?>\s*|<!DOCTYPE[^>]*>\s*", "", text)
    found: list[dict[str, str]] = []
    depth = 0
    for match in _TAG_RE.finditer(body):
        closing, name, attrs, selfclose = match.groups()
        if name == root and not closing:
            depth += 1
            if selfclose:
                depth -= 1
        elif name == root and closing:
            depth -= 1
        elif name == item and depth == 1 and not closing:
            if len(found) >= PARSE_MAX_ITEMS:
                raise RspError(f"{root} has more than {PARSE_MAX_ITEMS} rows")
            found.append(dict(_ATTR_RE.findall(attrs)))
        elif name != item:
            raise RspError(f"unexpected <{name}> in {root}")
    if depth != 0 or not re.search(rf"<{root}[\s>/]", body):
        raise RspError(f"{root} is not the expected document")
    return found


def parse_threads_xml(text: str) -> list[ThreadInfo]:
    """``<threads><thread id="p1.2" core="0" name="x"/></threads>`` (the GDB ``qXfer:threads:read`` shape)."""
    out = []
    for attrs in _tags(text, "threads", "thread"):
        if not attrs.get("id"):
            raise RspError("a thread row has no id")
        out.append(ThreadInfo(attrs["id"], _hex_or_none(attrs.get("core", "")), attrs.get("name", "")[:64]))
    return out


def parse_memory_map_xml(text: str) -> list[MapRegion]:
    """``<memory-map><memory type="ram" start="0x100000" length="0x4000"/></memory-map>`` (``qXfer:memory-map:read``)."""
    out = []
    for attrs in _tags(text, "memory-map", "memory"):
        try:
            out.append(MapRegion(attrs.get("type", ""), int(attrs["start"], 0), int(attrs["length"], 0)))
        except (KeyError, ValueError) as exc:
            raise RspError(f"a memory row has no usable start and length: {attrs!r}") from exc
    return out


MEMREGIONS_CUT = 477  # Luma stops its getmemregions reply here, so a reply this long may have lost rows
_MEMREGION_LINE = re.compile(r"^([0-9a-fA-F]{8}) - ([0-9a-fA-F]{8}) ([r-][w-][x-]|\?\?\?) (\S{1,32})$")


def parse_memregions(text: str) -> tuple[list[MapRegion], bool]:
    """Parse Luma's ``getmemregions`` text, one ``%08lx - %08lx <perms> <state>`` line per mapping (end exclusive).

    Returns ``(regions, partial)``; ``partial`` is true when the text is ``MEMREGIONS_CUT`` bytes or longer, because Luma
    cuts its reply there. Raises ``RspError`` on text too long, too many rows or any line of another shape.
    """
    if len(text) > PARSE_MAX_BYTES:
        raise RspError(f"memory regions text longer than {PARSE_MAX_BYTES} bytes")
    out: list[MapRegion] = []
    for line in text.replace("\r", "").split("\n"):
        if not line.strip():
            continue
        match = _MEMREGION_LINE.match(line)
        if match is None:
            if len(text) >= MEMREGIONS_CUT:  # the cut may land inside the last row; keep what parsed
                break
            raise RspError(f"a memory region line has an unexpected shape: {line[:40]!r}")
        if len(out) >= PARSE_MAX_ITEMS:
            raise RspError(f"memory regions has more than {PARSE_MAX_ITEMS} rows")
        start, end = int(match.group(1), 16), int(match.group(2), 16)
        if end < start:
            raise RspError("a memory region ends before it starts")
        out.append(MapRegion("region", start, end - start, match.group(3), match.group(4)))
    return out, len(text) >= MEMREGIONS_CUT
