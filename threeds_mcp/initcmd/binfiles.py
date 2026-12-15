"""Small readers of built files for init (B1 plan 2.1): the SMDH, a ``.3dsx`` and the exheader process name. Bounds-checked."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp.initcmd.model import InitRefused
from threeds_mcp.install.cia import CiaError, read_regular

MAX_3DSX_BYTES = 64 << 20
SMDH_TITLES_AT = 8  # after the magic, version and reserved word
SMDH_TITLE_COUNT = 16
SMDH_TITLE_SIZE = 0x200  # 0x80 short + 0x100 long + 0x80 publisher, UTF-16LE
SMDH_ENGLISH = 1
_3DSX_BASIC_HEADER = 0x20
_3DSX_EXT_HEADER = 0x2C  # adds the SMDH offset, SMDH size and RomFS offset


@dataclass(frozen=True)
class Smdh:
    """The titles of an SMDH (English, else the first language that has a short title). Text as stored, never trusted."""

    short_title: str
    long_title: str
    publisher: str


def _utf16(raw: bytes) -> str:
    return raw.decode("utf-16-le", errors="replace").split("\0", 1)[0]


def parse_smdh(data: bytes) -> Smdh:
    """Parse SMDH bytes; ``InitRefused`` when the magic is wrong or the titles are cut off."""
    if data[:4] != b"SMDH":
        raise InitRefused("smdh", "not an SMDH (bad magic)")
    if len(data) < SMDH_TITLES_AT + SMDH_TITLE_COUNT * SMDH_TITLE_SIZE:
        raise InitRefused("smdh", "the SMDH is cut off before its titles end")
    chosen = None
    for index in [SMDH_ENGLISH, *range(SMDH_TITLE_COUNT)]:
        at = SMDH_TITLES_AT + index * SMDH_TITLE_SIZE
        entry = data[at : at + SMDH_TITLE_SIZE]
        if _utf16(entry[:0x80]):
            chosen = entry
            break
    if chosen is None:
        return Smdh("", "", "")
    return Smdh(_utf16(chosen[:0x80]), _utf16(chosen[0x80:0x180]), _utf16(chosen[0x180:0x200]))


def read_3dsx(path: Path) -> Smdh | None:
    """The SMDH inside a ``.3dsx`` (None when the file carries none); ``InitRefused`` for a bad or truncated file."""
    try:
        data = read_regular(Path(path), MAX_3DSX_BYTES)
    except CiaError as exc:
        raise InitRefused("3dsx", exc.text) from exc
    if len(data) < _3DSX_BASIC_HEADER or data[:4] != b"3DSX":
        raise InitRefused("3dsx", "not a .3dsx (bad magic or too short)")
    header_size = struct.unpack_from("<H", data, 4)[0]
    if header_size < _3DSX_EXT_HEADER:
        return None
    if len(data) < _3DSX_EXT_HEADER:
        raise InitRefused("3dsx", "the .3dsx header is cut off")
    smdh_at, smdh_size = struct.unpack_from("<II", data, 0x20)
    if smdh_at == 0 or smdh_size == 0:
        return None
    if smdh_at + smdh_size > len(data):
        raise InitRefused("3dsx", "the SMDH lies outside the file")
    return parse_smdh(data[smdh_at : smdh_at + smdh_size])


def decode_name(raw: bytes) -> str:
    """The exheader process name: cut at the first NUL, trailing blanks stripped (``b"3DS-MCP "`` -> ``3DS-MCP``).

    ``InitRefused`` for a byte outside printable ASCII, or an empty name."""
    cut = raw.split(b"\0", 1)[0]
    if any(not 0x20 <= b < 0x7F for b in cut):
        raise InitRefused("process_name", "the built exheader name holds a byte outside printable ASCII")
    name = cut.decode("ascii").rstrip(" ")
    if not name:
        raise InitRefused("process_name", "the built exheader name is empty")
    return name
