"""A minimal ARM ELF32 writer for tests (KIT-PLAN R10's fixture helper, first needed by K2's symbolizer).

pyelftools cannot write ELFs, so this builds one by hand: a ``.text`` (given bytes at ``TEXT_ADDR``), an optional ``.rodata``
of given strings, an optional ``.data`` holding the build id string under ``g_build_id``, a ``.symtab`` with the given FUNC
and OBJECT symbols, and, when ``lines`` is given, a tiny DWARF 2 ``.debug_info`` + ``.debug_abbrev`` + ``.debug_line`` so a
line table can be read back. Nothing here comes from a real build.

Also holds K4a's ``elf`` (the C10 scan fixtures, wrapping ``tests/elf_synth``) and its svc constants.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from tests.elf_synth import Sym, data_sec, make_elf, rodata, text

TEXT_ADDR = 0x00100000
DATA_ADDR = 0x00200000
RODATA_ADDR = 0x00180000
BSS_ADDR = 0x00300000
SHF_WRITE, SHF_ALLOC, SHF_EXEC = 1, 2, 4


@dataclass(frozen=True)
class Func:
    name: str
    addr: int
    size: int
    thumb: bool = False  # sets bit 0 of st_value, as a Thumb function symbol does


@dataclass(frozen=True)
class Frame:
    """One FDE for a GCC-style ``push {fp, lr}`` function: from ``start+after`` the CFA is sp+8, fp saved at CFA-8, lr at CFA-4."""

    start: int
    size: int
    after: int = 4


@dataclass(frozen=True)
class Obj:
    name: str
    addr: int
    size: int
    section: str = ".data"


def _uleb(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _sleb(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if (value == 0 and not byte & 0x40) or (value == -1 and byte & 0x40):
            out.append(byte)
            return bytes(out)
        out.append(byte | 0x80)


def line_program(rows: list[tuple[int, int]], end_addr: int, file_name: str = "kitmain.c") -> bytes:
    """A DWARF 2 line-number program for ``rows`` (address, line) in one sequence ending at ``end_addr``."""
    prog = bytearray(b"\x00\x05\x02" + struct.pack("<I", rows[0][0]))  # DW_LNE_set_address
    addr, line = rows[0][0], 1
    for index, (a, ln) in enumerate(rows):
        if index:
            prog += b"\x02" + _uleb(a - addr)  # DW_LNS_advance_pc
            addr = a
        prog += b"\x03" + _sleb(ln - line)  # DW_LNS_advance_line
        line = ln
        prog += b"\x01"  # DW_LNS_copy
    prog += b"\x02" + _uleb(end_addr - addr) + b"\x00\x01\x01"  # advance_pc, DW_LNE_end_sequence
    opcode_lengths = bytes([0, 1, 1, 1, 1, 0, 0, 0, 1])
    header_rest = struct.pack("<BBbBB", 1, 1, -5, 14, 10) + opcode_lengths + b"\x00" + file_name.encode() + b"\x00\x00\x00\x00" + b"\x00"
    body = struct.pack("<H", 2) + struct.pack("<I", len(header_rest)) + header_rest + bytes(prog)
    return struct.pack("<I", len(body)) + body


def debug_frame(frames: list[Frame]) -> bytes:
    """A ``.debug_frame``: one version-1 CIE (CFA = sp+0 on entry) and one FDE per ``Frame``."""
    cie_body = struct.pack("<IB", 0xFFFFFFFF, 1) + b"\x00" + _uleb(1) + _sleb(-4) + bytes([14]) + b"\x0c\x0d\x00"  # def_cfa r13, 0
    cie_body += b"\x00" * (-(len(cie_body)) % 4)
    out = struct.pack("<I", len(cie_body)) + cie_body
    for fr in frames:
        body = struct.pack("<III", 0, fr.start, fr.size)
        body += bytes([0x40 | fr.after, 0x0E, 8, 0x80 | 11, 2, 0x80 | 14, 1])  # advance_loc, def_cfa_offset 8, offset fp, offset lr
        body += b"\x00" * (-(len(body)) % 4)
        out += struct.pack("<I", len(body)) + body
    return out


def build_elf(*, text: bytes = b"\x00" * 64, funcs: list[Func] | None = None, objects: list[Obj] | None = None,
              build_id: str | None = "kit-build-1", rodata: bytes = b"", lines: list[tuple[int, int]] | None = None,
              line_file: str = "kitmain.c", padding: int = 0,
              frames: list[Frame] | None = None, bss_size: int = 0) -> bytes:
    """Return the bytes of a small ARM ELF. ``padding`` appends that many zero bytes (for the size-cap tests)."""
    funcs = list(funcs or [])
    objects = list(objects or [])
    sections: list[tuple[str, int, int, int, bytes]] = []  # name, type, flags, addr, data
    sections.append((".text", 1, SHF_ALLOC | SHF_EXEC, TEXT_ADDR, text))
    data = b""
    if build_id is not None:
        data = build_id.encode() + b"\x00"
        objects.append(Obj("g_build_id", DATA_ADDR, len(data)))
    sections.append((".data", 1, SHF_ALLOC | SHF_WRITE, DATA_ADDR, data or b"\x00" * 4))
    sections.append((".rodata", 1, SHF_ALLOC, RODATA_ADDR, rodata or b"\x00" * 4))
    if bss_size:  # K6: a .bss (NOBITS) at BSS_ADDR; the writer keeps its zero bytes in the file, which no reader of the symbols looks at
        sections.append((".bss", 8, SHF_ALLOC | SHF_WRITE, BSS_ADDR, b"\x00" * bss_size))
    if lines or frames:
        info_body = struct.pack("<HIB", 2, 0, 4) + b"\x01" + struct.pack("<I", 0) + line_file.encode() + b"\x00"
        sections.append((".debug_info", 1, 0, 0, struct.pack("<I", len(info_body)) + info_body))
        sections.append((".debug_abbrev", 1, 0, 0, b"\x01\x11\x00\x10\x06\x03\x08\x00\x00\x00"))
        if lines:
            sections.append((".debug_line", 1, 0, 0, line_program(lines, TEXT_ADDR + len(text), line_file)))
        if frames:
            sections.append((".debug_frame", 1, 0, 0, debug_frame(frames)))
    index_of = {name: i + 1 for i, (name, *_rest) in enumerate(sections)}
    strtab = bytearray(b"\x00")
    symtab = bytearray(b"\x00" * 16)
    for fn in funcs:
        name_off = len(strtab)
        strtab += fn.name.encode() + b"\x00"
        symtab += struct.pack("<IIIBBH", name_off, fn.addr | (1 if fn.thumb else 0), fn.size, 0x12, 0, index_of[".text"])  # GLOBAL FUNC
    for ob in objects:
        name_off = len(strtab)
        strtab += ob.name.encode() + b"\x00"
        symtab += struct.pack("<IIIBBH", name_off, ob.addr, ob.size, 0x11, 0, index_of[ob.section])  # GLOBAL OBJECT
    sections.append((".symtab", 2, 0, 0, bytes(symtab)))
    sections.append((".strtab", 3, 0, 0, bytes(strtab)))
    names = bytearray(b"\x00")
    name_off = {}
    for name, *_rest in [*sections, (".shstrtab",)]:
        name_off[name] = len(names)
        names += name.encode() + b"\x00"
    sections.append((".shstrtab", 3, 0, 0, bytes(names)))
    strtab_index = index_of_name(sections, ".strtab")
    out = bytearray(52)
    offsets = []
    for _name, _type, _flags, _addr, blob in sections:
        offsets.append(len(out))
        out += blob
    out += b"\x00" * padding
    while len(out) % 4:
        out += b"\x00"
    shoff = len(out)
    out += b"\x00" * 40
    for (name, typ, flags, addr, blob), off in zip(sections, offsets, strict=True):
        link = strtab_index if typ == 2 else 0
        info, entsize = (1, 16) if typ == 2 else (0, 0)
        out += struct.pack("<IIIIIIIIII", name_off[name], typ, flags, addr, off, len(blob), link, info, 0, entsize)
    ident = b"\x7fELF\x01\x01\x01" + b"\x00" * 9
    out[0:52] = struct.pack("<16sHHIIIIIHHHHHH", ident, 2, 40, 1, TEXT_ADDR, 0, shoff, 0, 52, 0, 0, 40, len(sections) + 1, len(sections))
    return bytes(out)


def index_of_name(sections: list[tuple[str, int, int, int, bytes]], name: str) -> int:
    return 1 + next(i for i, s in enumerate(sections) if s[0] == name)

BUILD_ID = "k4a-test-build"


def elf(*, services: tuple[str, ...] = (), code: bytes = b"\x01\x02\x03\x04\x05\x06\x07\x08", words: tuple[int, ...] = (), build_id: str = BUILD_ID,
        symbols: tuple[str, ...] = ()) -> bytes:
    """A small ARM ELF with ``g_build_id`` in .rodata. ``services`` are NUL-separated names in .rodata; ``words`` literal words in .data; ``symbols`` extra OBJECT names in ``.symtab`` (R10.2a)."""
    text_bytes = build_id.encode() + b"\0"
    names = b"".join(s.encode() + b"\0" for s in services)
    ro = rodata((text_bytes + b"\0" * (-len(text_bytes) % 4) + names + b"\0" * 4), 0x200000)
    data = data_sec(b"".join(struct.pack("<I", w) for w in words) or b"\0" * 8)
    return make_elf([text(code), ro, data], [Sym("g_build_id", ".rodata", 0x200000, len(text_bytes)), *(Sym(n, ".rodata", 0x200000, 4) for n in symbols)])


ARM_SVC_BACKDOOR = struct.pack("<I", 0xEF00007B)
THUMB_SVC_BACKDOOR = struct.pack("<H", 0xDF7B) + b"\0\0"
