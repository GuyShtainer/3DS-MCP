"""Fake ``.3dsx`` and SMDH bytes for the init readers; built in memory, never committed as binaries."""

from __future__ import annotations

import struct


def make_smdh(short: str = "Fake App", long: str = "A fake application", publisher: str = "Nobody", *, lang: int = 1) -> bytes:
    """An SMDH whose only title is in language slot ``lang`` (1 = English)."""
    titles = bytearray(16 * 0x200)
    at = lang * 0x200
    titles[at : at + 0x80] = short.encode("utf-16-le")[:0x80].ljust(0x80, b"\0")
    titles[at + 0x80 : at + 0x180] = long.encode("utf-16-le")[:0x100].ljust(0x100, b"\0")
    titles[at + 0x180 : at + 0x200] = publisher.encode("utf-16-le")[:0x80].ljust(0x80, b"\0")
    return b"SMDH" + struct.pack("<HH", 0, 0) + bytes(titles) + b"\0" * (0x36C0 - 8 - len(titles))


def make_3dsx(smdh: bytes | None = None, *, header_size: int = 0x2C) -> bytes:
    """A ``.3dsx`` with the extended header and ``smdh`` after it (no relocations, no code worth the name)."""
    head = bytearray(header_size)
    head[0:4] = b"3DSX"
    struct.pack_into("<HH", head, 4, header_size, 0x20)
    body = b"\0" * 0x20
    if smdh is not None and header_size >= 0x2C:
        struct.pack_into("<II", head, 0x20, header_size + len(body), len(smdh))
        return bytes(head) + body + smdh
    return bytes(head) + body
