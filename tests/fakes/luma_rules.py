"""Luma3DS v13.4's vFile rules, as pure functions, shared by every fake GDB stub that serves vFile.

The truth is Luma's source (``sysmodules/rosalina/source/gdb/{tio,net,gdb,verbose}.c``, ``include/gdb.h``; ``tio.c`` on
master is byte-identical) and Azahar's ``path_parser.cpp``. Each rule below cites the line it copies. A fake that
differs from these is wrong, not the client.
"""

from __future__ import annotations

ESCAPABLE = frozenset(b"#$}*")  # net.c GDB_EscapeBinaryData: '$' '#' '}' '*'

GDB_BUF_LEN = 1024  # gdb.h:31
RECV_BUFFER = GDB_BUF_LEN + 4  # gdb.h:153 `char buffer[GDB_BUF_LEN + 4]`: the packet's '#' must lie inside it (net.c:228-232)
MAX_TIO_OPEN_FILE = 32  # gdb.h:26; tio.c's open refuses with EMFILE once numOpenTioFiles >= 32, and close never decrements it
PREAD_MAX = GDB_BUF_LEN - 4 - 2 - 8  # tio.c:318-320: buf2[GDB_BUF_LEN-4], buf = buf2 - 2 - 8 = 1010 bytes; count is clamped to it (tio.c:327)

# The names in tio.c's table (tio.c:494-504). `stat` is NOT one of them: it goes to GDB_HandleUnsupported -> empty reply (gdb.c:191-194).
TIO_OPS = ("open", "close", "pread", "pwrite", "fstat", "unlink", "readlink", "setfs")

# GDB_TioConvertResult (tio.c:124-137) can only produce these; open adds EMFILE (tio.c:223) and a bad fd EBADF (tio.c).
ENOENT, EEXIST, EBADF, EINVAL, EMFILE, ENOSPC, ENAMETOOLONG, EUNKNOWN = 2, 17, 9, 22, 24, 28, 91, 9999
CONVERT_RESULT_ERRNOS = frozenset({ENOENT, EEXIST, EINVAL, ENOSPC, ENAMETOOLONG, EUNKNOWN})

# The stat body (tio.c:371-377): "F0;" then GDB_EscapeBinaryData of the 64-byte struct, written INTO the same buffer, so
# the 64 bytes it escapes are the "F0;" it just wrote, repeated; none of F, 0, ; needs escaping, so 64 bytes come out.
STAT_REPLY = b"F0;" + (b"F0;" * 22)[:64]


def escape_budget(src: bytes, budget: int) -> tuple[bytes, int]:
    """net.c:61-81 GDB_EscapeBinaryData(dst, src, len, maxLen): ``(encoded, consumed)``.

    ``maxLen`` is clamped to ``len`` first (net.c:64), so an escaped byte (2 output bytes) can only fit while
    ``output + 1 < maxLen`` (net.c:70); the last input byte is therefore lost when it needs escaping.
    """
    budget = min(budget, len(src))
    out = bytearray()
    index = 0
    while len(out) < budget and index < len(src):
        byte = src[index]
        if byte in ESCAPABLE:
            if len(out) + 1 >= budget:
                break
            out += bytes((0x7D, byte ^ 0x20))
        else:
            out.append(byte)
        index += 1
    return bytes(out), index


def pread_reply(data: bytes, offset: int, count: int) -> bytes:
    """tio.c:315-345: read at most 1010 bytes at ``offset`` (nothing past the end), escape with a budget of the bytes read, and
    put the number of INPUT bytes consumed in the header (``F%08x;``)."""
    count = min(count, PREAD_MAX)  # tio.c:327
    read = data[offset:offset + count]  # IFile_Read: a short or empty read past the end is success
    encoded, consumed = escape_budget(read, PREAD_MAX)  # tio.c:342 passes sizeof(buf); net.c:64 clamps it to numRead
    return b"F%08x;" % consumed + encoded


def reply_errno(errno: int) -> bytes:
    """tio.c:186-189 GDB_TioReplyErrno."""
    return b"F-1,%x" % errno


def wire_path_errno(wire_path: str) -> int | None:
    """The errno FS gives a path as sent: it must start with ``/`` and hold no ``:`` (Azahar ``path_parser.cpp:20,28``, modelled
    on hardware; tio.c:165-184 passes the bytes on unchanged) -> ``0xE0E046BE`` -> EINVAL (tio.c:133)."""
    if not wire_path.startswith("/") or ":" in wire_path:
        return EINVAL
    return None


def wire_to_card(wire_path: str) -> str:
    """The fake card keys its files ``sdmc:/...``; the wire spelling is ``/...``."""
    return "sdmc:" + wire_path


def packet_fits(packet_from_dollar: bytes) -> bool:
    """net.c:228-232: the receive buffer is ``RECV_BUFFER`` bytes and the '#' must be in it, else the packet is "malformed" and
    the connection is dropped. ``packet_from_dollar`` starts at the '$'; the first raw '#' ends the payload."""
    return packet_from_dollar.index(b"#") + 3 <= RECV_BUFFER  # net.c:242: the two checksum digits are read into the same buffer (R4-m2)


# ---- R3 rules (Luma v13.4 net.c / debug.c / query.c / server.c) ------------------------------------------------------------
# One select loop serves every port (server.c); net.c:194-213 consumes a lone '+' and then BLOCKS in socRecv on that socket, so
# no other port is served until that client sends again (see tests/fakes/luma_loop.py). net.c:197-198: in NoAck mode a leading
# '+' drops the connection. So a client must never send '+' or '-' (it needs no ack for Luma to carry on) and a vFile client
# negotiates QStartNoAckMode (query.c:115-119; NoAck starts after the packet that follows it, net.c:253-257).
CLIENT_ACK_BYTES = (b"+", b"-")
# R5-M1: noAckSent is per context and survives a close (server.c:181-215), so a connection can be in NoAck from its second packet;
# Luma then sends no '+' and nothing at all for `c` until a stop (net.c:253-257): a client must not wait for an ack after `c` once in NoAck.

# debug.c:155-171: with multiprocess+ negotiated a bare `D` -> E8a (EILSEQ), nothing is detached; `D;pid` detaches (a wrong pid -> EPERM).
EILSEQ_REPLY = b"E8a"
# debug.c:173-181: `k` kills and sends NO reply. debug.c:183-204: `vKill;pid` kills and answers OK.

# net.c:242 `socRecv(buffer, 3 + pos)` into buffer[1028]: '#' plus its two checksum digits must fit in RECV_BUFFER.
PWRITE_PREFIX = len(b"$vFile:pwrite:")  # 14 with the '$'
PWRITE_FD_MAX_DIGITS, PWRITE_OFFSET_MAX_DIGITS = 2, 8


def worst_pwrite_packet_size(escaped: int) -> int:
    """'$' + 'vFile:pwrite:' + fd (<= 2 hex) + ',' + offset (<= 8 hex) + ',' + escaped data + '#xx'."""
    return PWRITE_PREFIX + PWRITE_FD_MAX_DIGITS + 1 + PWRITE_OFFSET_MAX_DIGITS + 1 + escaped + 3
