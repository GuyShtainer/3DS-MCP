"""A bounded, pure-Python ELF32 symbol reader (replaces ``nm``).

Reads the header, the section headers, ``.symtab`` and its string table and returns the OBJECT and FUNC
symbols by name. Every offset and size is checked against the file length first. Whatever the input,
the only exception that leaves this module is :class:`ElfError`, and the work done is bounded by the
file length (capped at ``MAX_ELF_BYTES``).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

MAX_ELF_BYTES = 128 * 1024 * 1024
MAX_SECTIONS = 4096
MAX_SYMBOLS = 400_000
MAX_NAME_BYTES = 256
MAX_BUILD_ID_BYTES = 64

EM_ARM = 40
ET_NONE_MAX = 4  # ET_NONE..ET_CORE
SHT_PROGBITS = 1
SHT_SYMTAB = 2
SHT_STRTAB = 3
STT_OBJECT = 1
STT_FUNC = 2
SHN_UNDEF = 0
SHN_LORESERVE = 0xFF00
SHN_ABS = 0xFFF1
SHF_ALLOC = 2
SHF_EXECINSTR = 4
_EHDR = struct.Struct("<16sHHIIIIIHHHHHH")  # 52 bytes
_SHDR = struct.Struct("<IIIIIIIIII")  # 40 bytes
_SYM = struct.Struct("<IIIBBH")  # 16 bytes


class ElfError(ValueError):
    """The file is not a usable little-endian ELF32 ARM image; the text says why."""


@dataclass(frozen=True)
class ElfSymbol:
    """One OBJECT or FUNC symbol: ``value`` (st_value), ``size`` (st_size), ``kind`` and its section name.

    ``placed`` is True only for an OBJECT in an allocated section whose ``[value, value + size)`` lies inside
    that section: the one kind of symbol a readable region may come from (W1-4). ABS, COMMON, FUNC and
    out-of-section symbols are never placed.
    """

    name: str
    value: int
    size: int
    kind: str
    section: str
    shndx: int = 0
    placed: bool = False


@dataclass(frozen=True)
class _Section:
    name: str
    kind: int
    addr: int
    offset: int
    size: int
    flags: int = 0


@dataclass(frozen=True)
class ElfSymbols:
    """The symbols of one ELF. ``ambiguous`` names appear twice with different values and are not in ``symbols``."""

    symbols: dict[str, ElfSymbol]
    ambiguous: frozenset[str]
    _data: bytes = field(repr=False, default=b"")
    _sections: tuple[_Section, ...] = field(repr=False, default=())

    def contents(self, name: str, limit: int) -> bytes:
        """Return up to ``limit`` initialised bytes of symbol ``name`` (its ``st_size`` at most).

        Raises :class:`ElfError` when the symbol is missing, ambiguous, not backed by file bytes (``.bss``) or
        lies outside its section or the file.
        """
        symbol = self.symbols.get(name)
        if symbol is None:
            raise ElfError(f"symbol {name!r} is not in the ELF" if name not in self.ambiguous else f"symbol {name!r} is ambiguous in the ELF")
        if not 0 < symbol.shndx < len(self._sections):
            raise ElfError(f"symbol {name!r} is not inside a section")
        section = self._sections[symbol.shndx]
        if section.kind != SHT_PROGBITS:
            raise ElfError(f"symbol {name!r} has no initialised bytes in the file")
        start = symbol.value - section.addr
        length = min(symbol.size, limit)
        if start < 0 or start + length > section.size or section.offset + start + length > len(self._data):
            raise ElfError(f"symbol {name!r} lies outside its section")
        begin = section.offset + start
        return self._data[begin : begin + length]

    def executable_ranges(self) -> list[tuple[int, int]]:
        """The ``[start, end)`` address range of every allocated section flagged ``SHF_EXECINSTR`` (``.text`` and its kin)."""
        return [(sec.addr, sec.addr + sec.size) for sec in self._sections if sec.flags & SHF_ALLOC and sec.flags & SHF_EXECINSTR and sec.size]

    def text(self, name: str) -> str:
        """Return the NUL-terminated ASCII string held by symbol ``name`` (1 to 64 characters)."""
        raw = self.contents(name, MAX_BUILD_ID_BYTES + 1)
        raw = raw.split(b"\0", 1)[0]
        if not 1 <= len(raw) <= MAX_BUILD_ID_BYTES or any(not 0x20 <= byte < 0x7F for byte in raw):
            raise ElfError(f"symbol {name!r} does not hold a printable string of 1 to {MAX_BUILD_ID_BYTES} characters")
        return raw.decode("ascii")


def _cstring(blob: bytes, offset: int, what: str) -> str:
    if offset >= len(blob):
        raise ElfError(f"{what}: name offset is outside its string table")
    end = blob.find(b"\0", offset, offset + MAX_NAME_BYTES + 1)
    if end < 0:
        raise ElfError(f"{what}: name is not terminated within {MAX_NAME_BYTES} bytes")
    raw = blob[offset:end]
    if any(not 0x20 <= byte < 0x7F for byte in raw):
        raise ElfError(f"{what}: name is not printable ASCII")
    return raw.decode("ascii")


def _slice(data: bytes, offset: int, size: int, what: str) -> bytes:
    if offset < 0 or size < 0 or offset > len(data) or size > len(data) - offset:
        raise ElfError(f"{what} lies outside the file")
    return data[offset : offset + size]


def _read_header(data: bytes) -> tuple[int, int, int]:
    if len(data) < _EHDR.size:
        raise ElfError("file is shorter than an ELF32 header")
    ident, _etype, machine, _ver, _entry, _phoff, shoff, _flags, _ehsize, _phes, _phn, shentsize, shnum, shstrndx = _EHDR.unpack_from(data)
    if ident[:4] != b"\x7fELF":
        raise ElfError("not an ELF file (bad magic)")
    if ident[4] != 1:
        raise ElfError("not ELF32 (class is not 1)")
    if ident[5] != 1:
        raise ElfError("not little-endian")
    if ident[6] != 1:
        raise ElfError("unknown ELF version")
    if machine != EM_ARM:
        raise ElfError(f"not an ARM image (machine {machine})")
    if shoff == 0 or shnum == 0:
        raise ElfError("ELF has no section headers")
    if shentsize != _SHDR.size:
        raise ElfError("unexpected section header size")
    if shnum > MAX_SECTIONS:
        raise ElfError(f"more than {MAX_SECTIONS} sections")
    if shstrndx >= shnum:
        raise ElfError("section name table index is out of range")
    return shoff, shnum, shstrndx


def _read_sections(data: bytes, shoff: int, shnum: int, shstrndx: int) -> tuple[list[tuple[int, ...]], tuple[_Section, ...]]:
    table = _slice(data, shoff, shnum * _SHDR.size, "section header table")
    raw = [_SHDR.unpack_from(table, i * _SHDR.size) for i in range(shnum)]
    names = raw[shstrndx]
    if names[1] == 8:  # SHT_NOBITS cannot hold names
        raise ElfError("section name table is not backed by file bytes")
    name_blob = _slice(data, names[4], names[5], "section name table")
    sections = []
    for entry in raw:
        sections.append(_Section(_cstring(name_blob, entry[0], "section"), entry[1], entry[3], entry[4], entry[5], entry[2]))
    return raw, tuple(sections)


def parse_elf(data: bytes) -> ElfSymbols:
    """Parse ``data`` (a whole ELF file) into its OBJECT and FUNC symbols; raise :class:`ElfError` otherwise."""
    if not isinstance(data, (bytes, bytearray)):
        raise ElfError("ELF input must be bytes")
    if len(data) > MAX_ELF_BYTES:
        raise ElfError(f"file is larger than {MAX_ELF_BYTES} bytes")
    data = bytes(data)
    try:
        return _parse(data)
    except (struct.error, IndexError, OverflowError, MemoryError, UnicodeError) as exc:  # belt and braces: never leak
        raise ElfError(f"corrupt ELF ({type(exc).__name__})") from exc


def _inside(section: _Section, value: int, size: int) -> bool:
    """True when an allocated ``section`` wholly holds ``[value, value + size)``."""
    return bool(section.flags & SHF_ALLOC) and section.addr <= value and value + size <= section.addr + section.size


def _parse(data: bytes) -> ElfSymbols:
    shoff, shnum, shstrndx = _read_header(data)
    raw, sections = _read_sections(data, shoff, shnum, shstrndx)
    symtabs = [i for i, entry in enumerate(raw) if entry[1] == SHT_SYMTAB]
    if not symtabs:
        raise ElfError("ELF has no .symtab (stripped?)")
    symtab = raw[symtabs[0]]
    link = symtab[6]
    if link >= shnum or raw[link][1] != SHT_STRTAB:
        raise ElfError(".symtab does not link to a string table")
    str_blob = _slice(data, raw[link][4], raw[link][5], "symbol string table")
    sym_blob = _slice(data, symtab[4], symtab[5], ".symtab")
    if len(sym_blob) % _SYM.size:
        raise ElfError(".symtab size is not a multiple of the symbol size")
    count = len(sym_blob) // _SYM.size
    if count > MAX_SYMBOLS:
        raise ElfError(f"more than {MAX_SYMBOLS} symbols")
    found: dict[str, ElfSymbol] = {}
    ambiguous: set[str] = set()
    for index in range(count):
        st_name, value, size, info, _other, shndx = _SYM.unpack_from(sym_blob, index * _SYM.size)
        kind = info & 0xF
        if kind not in (STT_OBJECT, STT_FUNC) or shndx == SHN_UNDEF:
            continue
        if shndx == SHN_ABS:
            section = "ABS"
        elif shndx >= SHN_LORESERVE:
            continue  # COMMON and the like: no address to trust
        elif shndx >= shnum:
            raise ElfError(f"symbol {index} names a section that does not exist")
        else:
            section = sections[shndx].name
        name = _cstring(str_blob, st_name, f"symbol {index}") if st_name else ""
        if not name:
            continue
        placed = shndx != SHN_ABS and kind == STT_OBJECT and _inside(sections[shndx], value, size)
        symbol = ElfSymbol(name, value, size, "object" if kind == STT_OBJECT else "func", section,
                           0 if shndx == SHN_ABS else shndx, placed)  # fmt: skip
        if name in ambiguous:
            continue
        previous = found.get(name)
        if previous is not None and (previous.value, previous.size) != (symbol.value, symbol.size):
            ambiguous.add(name)
            del found[name]
        else:
            found[name] = symbol
    return ElfSymbols(found, frozenset(ambiguous), data, sections)
