"""A tiny ELF32 little-endian writer for tests of ``debugprobe/tools/release_compare.py`` (no toolchain needed)."""

from __future__ import annotations

import dataclasses
import struct

SHT_PROGBITS, SHT_SYMTAB, SHT_STRTAB, SHT_NOTE, SHT_NOBITS = 1, 2, 3, 7, 8
SHF_WRITE, SHF_ALLOC, SHF_EXEC = 1, 2, 4
STT_NOTYPE, STT_OBJECT, STT_FUNC = 0, 1, 2


@dataclasses.dataclass
class Sec:
    name: str
    data: bytes = b""
    addr: int = 0
    type: int = SHT_PROGBITS
    flags: int = SHF_ALLOC
    align: int = 4
    size: int | None = None  # NOBITS only: the size (it has no bytes)


@dataclasses.dataclass
class Sym:
    name: str
    section: str  # section name, "" = absolute
    value: int
    size: int = 4
    type: int = STT_OBJECT


def text(data: bytes = b"\x01\x02\x03\x04\x05\x06\x07\x08", addr: int = 0x100000) -> Sec:
    return Sec(".text", data, addr, flags=SHF_ALLOC | SHF_EXEC)


def rodata(data: bytes = b"hello\0\0\0", addr: int = 0x200000) -> Sec:
    return Sec(".rodata", data, addr)


def data_sec(data: bytes = b"\x00" * 8, addr: int = 0x300000) -> Sec:
    return Sec(".data", data, addr, flags=SHF_ALLOC | SHF_WRITE)


def bss(size: int = 64, addr: int = 0x400000) -> Sec:
    return Sec(".bss", b"", addr, type=SHT_NOBITS, flags=SHF_ALLOC | SHF_WRITE, size=size)


def base_sections() -> list[Sec]:
    return [text(), rodata(), data_sec(), bss()]


def make_elf(
    sections: list[Sec],
    symbols: list[Sym] | None = None,
    *,
    entry: int = 0x100000,
    segments: list[tuple[int, int, int, int, int, int]] | None = None,
    machine: int = 40,
    flags: int = 0,
    strip_symbols: bool = False,
    no_section_headers: bool = False,
    extra_load: bytes | None = None,
    cover_sections: bool = False,
) -> bytes:
    """Layout: header, program headers, section bodies, [extra_load], .symtab, .strtab, .shstrtab, section header table.
    `segments` = (vaddr, paddr, filesz, memsz, flags, align) per PT_LOAD; default = one covering the allocated ones.
    `cover_sections`: that default segment points at the real section bytes (p_offset = the first body byte, filesz = all
    allocated bodies) instead of offset 0. `extra_load`: bytes in no section, covered by a second PT_LOAD.
    `strip_symbols`: no .symtab/.strtab. `no_section_headers`: e_shoff, e_shnum and e_shstrndx zeroed (a stripped file)."""
    symbols = symbols or []
    alloc = [s for s in sections if s.flags & SHF_ALLOC]
    if segments is None:
        lo = min((s.addr for s in alloc), default=0)
        hi = max((s.addr + (s.size if s.type == SHT_NOBITS else len(s.data)) for s in alloc), default=0)
        filesz = sum(len(s.data) for s in alloc if s.type != SHT_NOBITS)
        segments = [(lo, lo, filesz, hi - lo, 5, 0x1000)]
    n_loads = len(segments) + (1 if extra_load is not None else 0)
    names = [s.name for s in sections]
    index = {n: i + 1 for i, n in enumerate(names)}  # index 0 is the null section

    strtab = b"\0"
    symtab = struct.pack("<IIIBBH", 0, 0, 0, 0, 0, 0)
    for sym in symbols:
        symtab += struct.pack(
            "<IIIBBH", len(strtab), sym.value, sym.size, (1 << 4) | sym.type, 0, index.get(sym.section, 0)
        )
        strtab += sym.name.encode() + b"\0"
    shstr = b"\0"
    name_off: dict[str, int] = {}
    for n in [*names, ".symtab", ".strtab", ".shstrtab"]:
        name_off[n] = len(shstr)
        shstr += n.encode() + b"\0"

    body = bytearray()
    phoff = 52
    body_start = phoff + 32 * n_loads
    offs: dict[str, int] = {}
    for s in sections:
        offs[s.name] = body_start + len(body)
        if s.type != SHT_NOBITS:
            body += s.data
    extra_off = body_start + len(body)
    if extra_load is not None:
        body += extra_load
    for n, blob in ((".symtab", symtab), (".strtab", strtab), (".shstrtab", shstr)):
        offs[n] = body_start + len(body)
        body += blob
    shoff = body_start + len(body)

    headers = [struct.pack("<IIIIIIIIII", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)]
    for s in sections:
        size = s.size if s.type == SHT_NOBITS and s.size is not None else len(s.data)
        headers.append(
            struct.pack("<IIIIIIIIII", name_off[s.name], s.type, s.flags, s.addr, offs[s.name], size, 0, 0, s.align, 0)
        )
    n_user = len(sections)
    if not strip_symbols:
        headers.append(
            struct.pack("<IIIIIIIIII", name_off[".symtab"], SHT_SYMTAB, 0, 0, offs[".symtab"], len(symtab), n_user + 2, 1, 4, 16)
        )
        headers.append(struct.pack("<IIIIIIIIII", name_off[".strtab"], SHT_STRTAB, 0, 0, offs[".strtab"], len(strtab), 0, 0, 1, 0))
    headers.append(struct.pack("<IIIIIIIIII", name_off[".shstrtab"], SHT_STRTAB, 0, 0, offs[".shstrtab"], len(shstr), 0, 0, 1, 0))

    ehdr = b"\x7fELF" + bytes([1, 1, 1, 0]) + b"\0" * 8
    sh = (0, 0, 0) if no_section_headers else (shoff, len(headers), len(headers) - 1)
    ehdr += struct.pack("<HHIIIIIHHHHHH", 2, machine, 1, entry, phoff, sh[0], flags, 52, 32, n_loads, 40, sh[1], sh[2])
    first_body = body_start
    loads = [(1, first_body if cover_sections and i == 0 else 0, v, p, f, m, fl, al) for i, (v, p, f, m, fl, al) in enumerate(segments)]
    if cover_sections and loads:
        v, p, _f, m, fl, al = segments[0]
        total = sum(len(x.data) for x in sections if x.type != SHT_NOBITS)
        loads[0] = (1, first_body, v, p, total, m, fl, al)
    if extra_load is not None:
        loads.append((1, extra_off, 0x500000, 0x500000, len(extra_load), len(extra_load), 6, 0x1000))
    phdrs = b"".join(struct.pack("<IIIIIIII", *ld) for ld in loads)
    return ehdr + phdrs + bytes(body) + b"".join(headers)


def probe_sections(build_id: bytes = b"0123456789ab+probe\0") -> tuple[list[Sec], list[Sym]]:
    """A base layout plus what the MCPPROBE=1 build adds: a bigger .text, the mailbox in .bss (8-aligned), ids in .rodata."""
    secs = [text(b"\x01\x02\x03\x04\x05\x06\x07\x08\xaa\xbb\xcc\xdd"), rodata(build_id.ljust(24, b"\0")), data_sec(), bss(4096)]
    syms = [
        Sym("mcpprobe_mailbox", ".bss", 0x400000, 4000),
        Sym("mcpprobe_build_id", ".rodata", 0x200000, len(build_id)),
        Sym("g_build_id", ".rodata", 0x200000, len(build_id)),
    ]
    return secs, syms
