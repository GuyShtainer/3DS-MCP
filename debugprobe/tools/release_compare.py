#!/usr/bin/env python3
"""Prove that an app's release build is unchanged by the debug-probe hooks (Phase 3 plan v3, section 6).

Stdlib only: a small ELF32 reader, a section-by-section compare, a positive control for the probe build, a source
lint for the forbidden hook forms, and a build driver that does all of it in ONE fixed directory.

    release_compare.py compare BASE.elf HEAD.elf        every SHF_ALLOC section + PT_LOAD bytes + entry point
    release_compare.py control BASE.elf PROBE.elf       the MCPPROBE=1 build differs and holds the probe symbols
    release_compare.py control --kind fsmatrix BASE.elf FSM.elf   the FSMATRIX=1 build differs, holds the matrix, no probe
    release_compare.py lint FILE.c [FILE.h ...]         forbidden hook forms, date macros
    release_compare.py run --repo R --base REF --head REF --project testapp --scratch DIR --build-id 0123456789ab
                           [--with-fsmatrix] [--lint-dir DIR ...]

Exit status: 0 = every check passed, 1 = a difference, a failed control, a lint hit, a failed build or a VOID
comparison, 2 = bad usage, an unreadable ELF, or an ELF that cannot be compared (no SHF_ALLOC PROGBITS section, no
symbol table: a stripped file would pass vacuously).

This file lives in debugprobe/tools/ (review m9): the other app sessions (the dual-emulator app, the L-app) vendor only debugprobe/ at a tag,
so the tool that proves their release build unchanged travels with it. It imports only the standard library.

What is compared, and why (devkitarm-3ds-build consult, section 3):
  * SHF_ALLOC sections by name: type, address, size, flags, alignment, SHA-256 of the bytes. SHT_NOBITS (.bss) by
    size only (it has no bytes). `.note.gnu.build-id` is listed but never counted: its hash covers the DWARF.
  * PT_LOAD headers (vaddr, paddr, filesz, memsz, flags, align; not the file offset), the file bytes of every PT_LOAD
    (SHA-256, with the ELF/program headers and the ignored build-id note masked out), the entry point, e_machine and
    e_flags.
  * Non-allocated sections (DWARF, symbols, ...) are listed when they differ, never counted: `-g` does not change
    codegen, and the line table moves with any source edit.
  * The head release symbol table must hold no probe-side name.
  * Reproducibility first: the base built twice (clean, same directory, pinned BUILD_ID, SOURCE_DATE_EPOCH) must be
    section-identical, else the comparison is VOID (the toolchain or the tree is not reproducible, so a clean result
    would prove nothing).
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

SHT_PROGBITS = 1
SHT_SYMTAB = 2
SHT_NOTE = 7
SHT_NOBITS = 8
SHF_ALLOC = 0x2
PT_LOAD = 1
STT_OBJECT = 1
SHN_LORESERVE = 0xFF00
CONTEXT = 16

# Sections that are listed but never counted (an allocated one whose bytes depend on the DWARF).
DEFAULT_IGNORED_ALLOC = (".note.gnu.build-id",)
# Names that must not appear in a release symbol table.
DEFAULT_FORBIDDEN_SYMBOLS = ("mcpprobe", "testapp_probe", "fsmatrix")


class ElfError(ValueError):
    """The file is not an ELF32 little-endian object this tool can read."""


@dataclasses.dataclass(frozen=True)
class Section:
    index: int
    name: str
    type: int
    flags: int
    addr: int
    offset: int
    size: int
    link: int
    info: int
    align: int
    entsize: int

    @property
    def alloc(self) -> bool:
        return bool(self.flags & SHF_ALLOC)


@dataclasses.dataclass(frozen=True)
class Segment:
    type: int
    offset: int
    vaddr: int
    paddr: int
    filesz: int
    memsz: int
    flags: int
    align: int


@dataclasses.dataclass(frozen=True)
class Symbol:
    name: str
    value: int
    size: int
    bind: int
    type: int
    shndx: int


class Elf:
    """A parsed ELF32 LE file. Every offset is bounds-checked; nothing is executed or trusted."""

    def __init__(self, data: bytes, name: str = "<elf>") -> None:
        self.data = data
        self.name = name
        if len(data) < 52 or data[:4] != b"\x7fELF":
            raise ElfError(f"{name}: not an ELF file")
        if data[4] != 1 or data[5] != 1:
            raise ElfError(f"{name}: not ELF32 little-endian")
        (_t, self.machine, _v, self.entry, phoff, shoff, self.flags, _ehs, phentsize, phnum, shentsize, shnum, shstrndx) = (
            struct.unpack_from("<HHIIIIIHHHHHH", data, 16)
        )
        self.headers_end = phoff + phentsize * phnum if phnum else 52  # the ELF header + program header table
        self.segments = self._segments(phoff, phentsize, phnum)
        self.sections = self._sections(shoff, shentsize, shnum, shstrndx)

    def _slice(self, offset: int, size: int, what: str) -> bytes:
        if offset < 0 or size < 0 or offset + size > len(self.data):
            raise ElfError(f"{self.name}: {what} runs past the end of the file")
        return self.data[offset : offset + size]

    def _segments(self, phoff: int, entsize: int, num: int) -> list[Segment]:
        if num == 0:
            return []
        if entsize < 32 or num > 256:
            raise ElfError(f"{self.name}: bad program header table")
        out = []
        for i in range(num):
            raw = self._slice(phoff + i * entsize, 32, "program header")
            t, off, vaddr, paddr, filesz, memsz, flags, align = struct.unpack("<IIIIIIII", raw)
            out.append(Segment(t, off, vaddr, paddr, filesz, memsz, flags, align))
        return out

    def _sections(self, shoff: int, entsize: int, num: int, strndx: int) -> list[Section]:
        if num == 0:
            return []
        if entsize < 40 or num > 4096:
            raise ElfError(f"{self.name}: bad section header table")
        raw: list[tuple[int, ...]] = []
        for i in range(num):
            raw.append(struct.unpack("<IIIIIIIIII", self._slice(shoff + i * entsize, 40, "section header")))
        if not 0 <= strndx < num:
            raise ElfError(f"{self.name}: bad section name table index")
        s_off, s_size = raw[strndx][4], raw[strndx][5]
        names = self._slice(s_off, s_size, "section name table") if raw[strndx][1] != SHT_NOBITS else b""
        out = []
        for i, (name, typ, flags, addr, off, size, link, info, align, ent) in enumerate(raw):
            out.append(Section(i, _cstr(names, name), typ, flags, addr, off, size, link, info, align, ent))
        return out

    def require_comparable(self) -> None:
        """Refuse an ELF a comparison could pass vacuously (review M6): without section headers nothing is hashed, and
        without a symbol table the release symbol checks cannot fail."""
        if not any(s.alloc and s.type == SHT_PROGBITS for s in self.sections):
            raise ElfError(f"{self.name}: no SHF_ALLOC PROGBITS section (section headers stripped?): nothing to compare")
        if not any(s.type == SHT_SYMTAB for s in self.sections):
            raise ElfError(f"{self.name}: no symbol table (stripped): the symbol checks would pass vacuously")

    def load_contents(self, ignored_alloc: Sequence[str]) -> list[bytes]:
        """The file bytes of each PT_LOAD, without the ELF and program headers (a segment may start at offset 0, and
        e_shoff moves with every non-allocated section) and with the ignored allocated sections zeroed."""
        out = []
        for seg in self.segments:
            if seg.type != PT_LOAD:
                continue
            start, end = max(seg.offset, self.headers_end), seg.offset + seg.filesz
            body = bytearray(self._slice(start, max(0, end - start), "PT_LOAD contents"))
            for sec in self.sections:
                if sec.alloc and sec.name in ignored_alloc and sec.type != SHT_NOBITS:
                    lo, hi = max(sec.offset, start), min(sec.offset + sec.size, end)
                    if lo < hi:
                        body[lo - start : hi - start] = bytes(hi - lo)
            out.append(bytes(body))
        return out

    def section_bytes(self, sec: Section) -> bytes:
        if sec.type == SHT_NOBITS:
            return b""
        return self._slice(sec.offset, sec.size, f"section {sec.name}")

    def symbols(self) -> list[Symbol]:
        out: list[Symbol] = []
        for sec in self.sections:
            if sec.type != SHT_SYMTAB or sec.entsize < 16 or not 0 <= sec.link < len(self.sections):
                continue
            strtab = self.section_bytes(self.sections[sec.link])
            body = self.section_bytes(sec)
            for pos in range(0, len(body) - 15, sec.entsize):
                name, value, size, info, _other, shndx = struct.unpack_from("<IIIBBH", body, pos)
                out.append(Symbol(_cstr(strtab, name), value, size, info >> 4, info & 0xF, shndx))
        return out

    def section_of(self, sym: Symbol) -> Section | None:
        if 0 < sym.shndx < min(SHN_LORESERVE, len(self.sections)):
            return self.sections[sym.shndx]
        return None

    def symbol_bytes(self, sym: Symbol) -> bytes | None:
        """The initialised bytes of a symbol in a PROGBITS section, or None (NOBITS, absolute, out of range)."""
        sec = self.section_of(sym)
        if sec is None or sec.type == SHT_NOBITS or sym.value < sec.addr:
            return None
        start = sym.value - sec.addr
        if start + sym.size > sec.size:
            return None
        return self.section_bytes(sec)[start : start + sym.size]


def _cstr(blob: bytes, offset: int) -> str:
    if offset >= len(blob):
        return ""
    end = blob.find(b"\0", offset)
    return blob[offset : end if end >= 0 else len(blob)].decode("latin-1")


def load_elf(path: str | Path) -> Elf:
    try:
        return Elf(Path(path).read_bytes(), str(path))
    except OSError as exc:
        raise ElfError(f"{path}: {exc.strerror or exc}") from exc


# ---- compare ---------------------------------------------------------------------------------------------------------


@dataclasses.dataclass
class CompareResult:
    differences: list[str] = dataclasses.field(default_factory=list)   # counted: any of these fails the compare
    notes: list[str] = dataclasses.field(default_factory=list)         # listed, not counted

    @property
    def identical(self) -> bool:
        return not self.differences


def _hex(blob: bytes) -> str:
    return blob.hex(" ")


def _first_difference(a: bytes, b: bytes) -> str:
    limit = min(len(a), len(b))
    pos = next((i for i in range(limit) if a[i] != b[i]), limit)
    lo = max(0, pos - CONTEXT)
    return (
        f"first differing byte at section offset 0x{pos:x}\n"
        f"      base[0x{lo:x}..]: {_hex(a[lo : pos + CONTEXT])}\n"
        f"      head[0x{lo:x}..]: {_hex(b[lo : pos + CONTEXT])}"
    )


def _keyed(sections: Iterable[Section]) -> dict[tuple[str, int], Section]:
    seen: dict[str, int] = {}
    out: dict[tuple[str, int], Section] = {}
    for sec in sections:
        n = seen.get(sec.name, 0)
        seen[sec.name] = n + 1
        out[(sec.name, n)] = sec
    return out


def _report(res: CompareResult, ignored: bool, text: str) -> None:
    if ignored:
        res.notes.append(text + "  [listed, not counted]")
    else:
        res.differences.append(text)


def compare_elfs(
    base: Elf,
    head: Elf,
    *,
    ignored_alloc: Sequence[str] = DEFAULT_IGNORED_ALLOC,
) -> CompareResult:
    """Section by section. The first differing section is the first entry of `differences`. Raises ElfError for an ELF
    with no allocated PROGBITS section or no symbol table (review M6)."""
    base.require_comparable()
    head.require_comparable()
    res = CompareResult()
    layout: list[str] = []
    bsec, hsec = _keyed(base.sections), _keyed(head.sections)
    b_alloc = {k: v for k, v in bsec.items() if v.alloc}
    h_alloc = {k: v for k, v in hsec.items() if v.alloc}
    for key in b_alloc:
        if key not in h_alloc:
            _report(res, key[0] in ignored_alloc, f"section {key[0]}: in base, missing from head")
    for key in h_alloc:
        if key not in b_alloc:
            _report(res, key[0] in ignored_alloc, f"section {key[0]}: added in head (size {h_alloc[key].size})")
    for key, b in b_alloc.items():
        h = h_alloc.get(key)
        if h is None:
            continue
        label = key[0] if key[1] == 0 else f"{key[0]}#{key[1]}"
        ignored = b.name in ignored_alloc
        found: list[str] = []
        for field in ("type", "addr", "size", "flags", "align", "entsize"):
            if getattr(b, field) != getattr(h, field):
                found.append(f"{field}: base 0x{getattr(b, field):x}, head 0x{getattr(h, field):x}")
        if b.type != SHT_NOBITS and h.type != SHT_NOBITS:
            bb, hb = base.section_bytes(b), head.section_bytes(h)
            if hashlib.sha256(bb).digest() != hashlib.sha256(hb).digest():
                found.append("contents differ (SHA-256): " + _first_difference(bb, hb))
        if not found:
            continue
        _report(res, ignored, f"section {label}: " + "; ".join(found))
    for key, b in bsec.items():
        h = hsec.get(key)
        if b.alloc or h is None or h.alloc or b.type == SHT_NOBITS:
            continue
        if base.section_bytes(b) != head.section_bytes(h):
            res.notes.append(f"section {key[0]} (not allocated) differs  [listed, not counted]")
    if base.machine != head.machine:
        layout.append(f"e_machine: base 0x{base.machine:x}, head 0x{head.machine:x}")
    if base.flags != head.flags:
        layout.append(f"e_flags: base 0x{base.flags:x}, head 0x{head.flags:x}")
    if base.entry != head.entry:
        layout.append(f"entry point: base 0x{base.entry:x}, head 0x{head.entry:x}")
    bl = [(s.vaddr, s.paddr, s.filesz, s.memsz, s.flags, s.align) for s in base.segments if s.type == PT_LOAD]
    hl = [(s.vaddr, s.paddr, s.filesz, s.memsz, s.flags, s.align) for s in head.segments if s.type == PT_LOAD]
    if bl != hl:
        layout.append(
            "PT_LOAD headers (vaddr, paddr, filesz, memsz, flags, align) differ:\n"
            f"      base: {[tuple(hex(v) for v in t) for t in bl]}\n      head: {[tuple(hex(v) for v in t) for t in hl]}"
        )
    for i, (bb, hb) in enumerate(zip(base.load_contents(ignored_alloc), head.load_contents(ignored_alloc))):
        if hashlib.sha256(bb).digest() != hashlib.sha256(hb).digest():
            layout.append(f"PT_LOAD #{i} file bytes differ (SHA-256): " + _first_difference(bb, hb))
    res.differences += layout   # the section differences come first: the report names the first differing section
    return res


def forbidden_symbols(elf: Elf, needles: Sequence[str] = DEFAULT_FORBIDDEN_SYMBOLS) -> list[str]:
    return sorted({s.name for s in elf.symbols() if any(n in s.name.lower() for n in needles)})


def _id_text(elf: Elf, name: str) -> tuple[str | None, str]:
    for sym in elf.symbols():
        if sym.name == name and sym.type == STT_OBJECT:
            raw = elf.symbol_bytes(sym)
            if raw is None:
                return None, f"{name}: not initialised bytes in an allocated section"
            return raw.split(b"\0", 1)[0].decode("latin-1"), ""
    return None, f"{name}: no such OBJECT symbol"


def check_release_head(head: Elf, id_symbol: str = "g_build_id") -> list[str]:
    problems = [f"release symbol table holds a probe-side symbol: {n}" for n in forbidden_symbols(head)]
    if id_symbol:
        text, why = _id_text(head, id_symbol)
        if text is None:
            problems.append(f"release {why}")
        elif text.endswith("+probe"):
            problems.append(f"release {id_symbol} is {text!r}: a release id must never end in +probe")
    return problems


def positive_control(base: Elf, probe: Elf, id_symbol: str = "g_build_id") -> list[str]:
    """The MCPPROBE=1 build must differ from the base, hold the mailbox 8-aligned in an allocated section, and carry
    a `+probe` id in .rodata. An empty list means the control passed (so a clean release compare means something)."""
    problems: list[str] = []
    if compare_elfs(base, probe).identical:
        problems.append("the probe build is section-identical to the base: the comparison cannot see a difference")
    syms = {s.name: s for s in probe.symbols() if s.type == STT_OBJECT}
    mailbox = syms.get("mcpprobe_mailbox")
    if mailbox is None:
        problems.append("mcpprobe_mailbox: no such OBJECT symbol")
    else:
        sec = probe.section_of(mailbox)
        if sec is None or not sec.alloc:
            problems.append("mcpprobe_mailbox is not in an allocated section")
        if mailbox.value % 8 != 0:
            problems.append(f"mcpprobe_mailbox is at 0x{mailbox.value:x}, not 0 mod 8 (u64 atomics would fault)")
    bid = syms.get("mcpprobe_build_id")
    if bid is None:
        problems.append("mcpprobe_build_id: no such OBJECT symbol")
    else:
        sec = probe.section_of(bid)
        if sec is None or not sec.name.startswith(".rodata"):
            problems.append("mcpprobe_build_id is not in .rodata")
        text, why = _id_text(probe, "mcpprobe_build_id")
        if text is None:
            problems.append(why)
        elif not text.endswith("+probe"):
            problems.append(f"mcpprobe_build_id is {text!r}, it must end in +probe")
    if id_symbol:
        text, why = _id_text(probe, id_symbol)
        if text is None:
            problems.append(why)
        elif not text.endswith("+probe"):
            problems.append(f"{id_symbol} is {text!r}, it must end in +probe in a probe build")
    return problems


def fsmatrix_control(base: Elf, fsm: Elf, id_symbol: str = "g_build_id") -> list[str]:
    """The FSMATRIX=1 build (the matrix, no probe) must differ from the base, hold the matrix entry point, hold nothing of
    the probe, and carry a `+fsmatrix` id. An empty list means the control passed."""
    problems: list[str] = []
    if compare_elfs(base, fsm).identical:
        problems.append("the FSMATRIX=1 build is section-identical to the base: the comparison cannot see a difference")
    names = {s.name for s in fsm.symbols()}
    if "fsmatrix_run_if_armed" not in names:
        problems.append("fsmatrix_run_if_armed: no such symbol (the matrix is not in the FSMATRIX=1 build)")
    leaked = sorted(n for n in names if "mcpprobe" in n.lower() or "testapp_probe" in n.lower())
    if leaked:
        problems.append("the FSMATRIX=1 build holds probe-side symbols: " + ", ".join(leaked[:5]))
    if id_symbol:
        text, why = _id_text(fsm, id_symbol)
        if text is None:
            problems.append(why)
        elif not text.endswith("+fsmatrix"):
            problems.append(f"{id_symbol} is {text!r}, it must end in +fsmatrix in a FSMATRIX=1 build")
        elif text.endswith("+probe+fsmatrix") or "+probe" in text:
            problems.append(f"{id_symbol} is {text!r}: a matrix-only build must not carry +probe")
    return problems


# ---- source lint -------------------------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class LintHit:
    path: str
    line: int
    rule: str
    text: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule}: {self.text.strip()}"


def strip_c(text: str, *, keep_strings: bool = False) -> str:
    """Blank out comments (and string/char literals unless kept), keeping every newline and every column."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        c, d = text[i], text[i + 1] if i + 1 < n else ""
        if c == "/" and d == "/":
            while i < n and text[i] != "\n":
                out[i] = " "
                i += 1
        elif c == "/" and d == "*":
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
            for j in range(i, end):
                if text[j] != "\n":
                    out[j] = " "
            i = end
        elif c in "\"'":
            j = i + 1
            while j < n and text[j] != c and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            end = min(j + 1, n)
            if not keep_strings:
                for k in range(i + 1, min(j, n)):
                    if text[k] != "\n":
                        out[k] = " "
            i = end
        else:
            i += 1
    return "".join(out)


_HOOK = re.compile(r"\bMCPPROBE(?:_DECL)?\s*\(")
_INCLUDE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*[<"]([^>"\n]*)[>"]', re.MULTILINE)
_PROBE_HEADER = re.compile(r"mcpprobe|debugprobe|testapp_probe|fsmatrix", re.IGNORECASE)
_DATE = re.compile(r"\b__(?:DATE|TIME|TIMESTAMP)__\b")


def _match_paren_back(code: str, close: int) -> int:
    depth = 0
    for i in range(close, -1, -1):
        if code[i] == ")":
            depth += 1
        elif code[i] == "(":
            depth -= 1
            if depth == 0:
                return i
    return -1


def lint_source(path: str, text: str) -> list[LintHit]:
    """The forbidden forms: a hook as the only body of if/else/do/for/while, a hook alone on a line, an #include of
    a probe header, and the three date macros (reproducibility)."""
    hits: list[LintHit] = []
    lines = text.split("\n")
    code = strip_c(text)

    def line_of(pos: int) -> int:
        return code.count("\n", 0, pos) + 1

    for m in _HOOK.finditer(code):
        ln = line_of(m.start())
        line_start = code.rfind("\n", 0, m.start()) + 1
        if code[line_start : m.start()].strip() == "":
            hits.append(LintHit(path, ln, "hook alone on a line", lines[ln - 1]))
        before = code[: m.start()].rstrip()
        if re.search(r"\b(?:else|do)$", before):
            hits.append(LintHit(path, ln, "hook is the only body of else/do", lines[ln - 1]))
        elif before.endswith(")"):
            open_at = _match_paren_back(before, len(before) - 1)
            keyword = re.search(r"\b(if|for|while)\s*$", before[:open_at]) if open_at > 0 else None
            if keyword:
                hits.append(LintHit(path, ln, f"hook is the only body of {keyword.group(1)}", lines[ln - 1]))
    kept = strip_c(text, keep_strings=True)
    for m in _INCLUDE.finditer(kept):
        if _PROBE_HEADER.search(m.group(1)):
            ln = line_of(m.start())
            hits.append(LintHit(path, ln, "#include of a probe header in a source file", lines[ln - 1]))
    for m in _DATE.finditer(code):
        ln = line_of(m.start())
        hits.append(LintHit(path, ln, f"{m.group(0)} makes the build non-reproducible", lines[ln - 1]))
    return hits


# ---- the build driver ------------------------------------------------------------------------------------------------


class DriverError(RuntimeError):
    pass


def _run(cmd: Sequence[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(list(cmd), cwd=cwd, env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stdout + proc.stderr).strip().splitlines()[-12:]
        raise DriverError(f"{' '.join(cmd)} failed ({proc.returncode}):\n  " + "\n  ".join(tail))
    return proc.stdout


def _tool_version(cmd: Sequence[str], env: dict[str, str] | None = None) -> str:
    try:
        proc = subprocess.run(list(cmd), capture_output=True, text=True, timeout=20, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"
    return (proc.stdout or proc.stderr).strip().splitlines()[0] if (proc.stdout or proc.stderr).strip() else "unknown"


def toolchain_lines(make: str, env: dict[str, str]) -> list[str]:
    """The toolchain a result was made with (review m10): the compiler under $DEVKITARM/bin (never whichever
    arm-none-eabi-gcc comes first on PATH, which can be another install), and libctru's package version."""
    lines = [f"make: {_tool_version([make, '--version'], env)}"]
    devkitarm, devkitpro = env.get("DEVKITARM", ""), env.get("DEVKITPRO", "")
    gcc = Path(devkitarm) / "bin" / "arm-none-eabi-gcc" if devkitarm else None
    if gcc is not None and gcc.is_file():
        lines.append(f"arm-none-eabi-gcc ({gcc}): {_tool_version([str(gcc), '--version'], env)}")
    else:
        lines.append(
            "arm-none-eabi-gcc: DEVKITARM is unset or has no bin/arm-none-eabi-gcc; PATH's: "
            + _tool_version(["arm-none-eabi-gcc", "--version"], env)
        )
    # Linux installs name it dkp-pacman; the macOS installer ships it as plain pacman
    names = ("dkp-pacman", "pacman")
    found = [Path(devkitpro) / "pacman" / "bin" / n for n in names] if devkitpro else []
    pacman = next((f for f in found if f.is_file()), None)
    if pacman is not None:
        lines.append("libctru: " + _tool_version([str(pacman), "-Q", "libctru"], env))
    else:
        lines.append("libctru: unavailable (no $DEVKITPRO/pacman/bin/dkp-pacman or pacman)")
    return lines


def _pin_ref(repo: Path, ref: str) -> str:
    """The commit sha `ref` names in `repo`; an unknown ref is returned as given and fails at its checkout."""
    try:
        return _run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"]).strip() or ref
    except DriverError:
        return ref


@dataclasses.dataclass
class RunReport:
    lines: list[str] = dataclasses.field(default_factory=list)
    void: bool = False
    ok: bool = True

    def say(self, text: str = "") -> None:
        self.lines.append(text)

    def warn(self, text: str) -> None:
        self.lines.append("WARNING: " + text)

    def fail(self, text: str) -> None:
        self.ok = False
        self.lines.append("FAIL: " + text)


SCRATCH_MARKER = ".release_compare_scratch"
_PROJECT = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")
# Variables that change what `make` builds or how it runs; none of them may leak in from the caller's environment.
_ENV_DROPPED = ("MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKELEVEL", "MCPPROBE", "FSMATRIX", "BUILD_ID", "DEBUGPROBE")


def source_lint_targets(project_dir: Path, dirs: Sequence[str] = ("source", "core", "include")) -> list[Path]:
    """The files a release build compiles from the project itself (default source/, core/, include/; never fsmatrix/ or
    the probe). `dirs` are relative to the project; run_driver takes them from the project's own SOURCES / INCLUDES."""
    out: set[Path] = set()
    root = project_dir.resolve()
    for sub in dirs:
        d = (project_dir / sub).resolve()
        if d.is_dir() and (d == root or root in d.parents):
            out.update(p for p in d.rglob("*") if p.suffix in (".c", ".h") and not p.name.startswith("test_"))
    return sorted(out)


def make_lint_dirs(make: str, proj: Path, env: dict[str, str], build_id: str) -> list[str] | None:
    """SOURCES and INCLUDES of the project's release build, from `make -pn` (None when make does not say)."""
    try:
        out = subprocess.run(
            [make, "-C", str(proj), "-pn", f"BUILD_ID={build_id}"], capture_output=True, text=True, env=env, timeout=120
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    found: dict[str, str] = {}
    for m in re.finditer(r"^(SOURCES|INCLUDES) :?= (.*)$", out, re.MULTILINE):
        found[m.group(1)] = m.group(2)
    if "SOURCES" not in found:
        return None
    dirs: list[str] = []
    for d in (found["SOURCES"] + " " + found.get("INCLUDES", "")).split():
        if d not in dirs:
            dirs.append(d)
    return dirs


def prepare_scratch(repo: Path, scratch: Path) -> None:
    """`out/` and `wt/` under the scratch are removed without asking, so the scratch must be empty or this tool's own
    (marked), and must not contain the repo (review m11)."""
    scratch_r, repo_r = scratch.resolve(), repo.resolve()
    if scratch_r == repo_r or scratch_r in repo_r.parents:
        raise DriverError(f"--scratch {scratch} is, or contains, the repository: refusing to delete under it")
    if scratch.exists():
        if not scratch.is_dir():
            raise DriverError(f"--scratch {scratch} is not a directory")
        if any(scratch.iterdir()) and not (scratch / SCRATCH_MARKER).is_file():
            raise DriverError(
                f"--scratch {scratch} is not empty and was not made by release_compare: give an empty directory "
                "(out/ and wt/ under it are removed on each run)"
            )
    scratch.mkdir(parents=True, exist_ok=True)
    (scratch / SCRATCH_MARKER).write_text("made by release_compare.py; out/ and wt/ below are removed on each run\n")


def run_driver(
    repo: Path,
    base: str,
    head: str,
    project: str,
    scratch: Path,
    build_id: str,
    *,
    make: str = "make",
    source_date_epoch: str = "1700000000",
    id_symbol: str = "g_build_id",
    keep: bool = False,
    with_fsmatrix: bool = False,
    lint_dirs: Sequence[str] | None = None,
) -> RunReport:
    """Build base, base again, head (release), head (MCPPROBE=1) and, with `with_fsmatrix`, head (FSMATRIX=1) in ONE git
    worktree at `scratch/wt` (so `__FILE__` and every absolute path are equal, and no -ffile-prefix-map is needed),
    `make clean` before each, then compare. Returns the report; `report.ok` is the verdict."""
    rep = RunReport()
    if not re.fullmatch(r"[0-9a-f]{12}", build_id):
        raise DriverError("--build-id must be exactly 12 lower-case hex digits (a pinned id; the git-derived id moves)")
    if not _PROJECT.fullmatch(project) or ".." in project.split("/"):
        raise DriverError(f"--project {project!r} must be a relative path inside the repository (letters, digits, . _ - and /)")
    repo, scratch = Path(repo), Path(scratch)
    prepare_scratch(repo, scratch)
    wt, out = scratch / "wt", scratch / "out"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir()
    if wt.exists():
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], capture_output=True)
        shutil.rmtree(wt, ignore_errors=True)
    _run(["git", "-C", str(repo), "worktree", "prune"])
    # a symbolic ref (HEAD, a branch) would be read again inside the scratch worktree, where HEAD is the base
    base, head = _pin_ref(repo, base), _pin_ref(repo, head)
    _run(["git", "-C", str(repo), "worktree", "add", "--detach", str(wt), base])
    env = {k: v for k, v in os.environ.items() if k not in _ENV_DROPPED}
    env.update(SOURCE_DATE_EPOCH=source_date_epoch, TZ="UTC", LC_ALL="C")
    proj = wt / project
    if not proj.is_dir() or not proj.resolve().is_relative_to(wt.resolve()):
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], capture_output=True)
        raise DriverError(f"--project {project!r} is not a directory inside the base checkout")
    rep.say(f"fixed build directory: {proj}")
    rep.say(f"base {base}  head {head}  BUILD_ID {build_id}  SOURCE_DATE_EPOCH {source_date_epoch}")
    for line in toolchain_lines(make, env):
        rep.say(line)
    try:   # a head that does not exist fails at its checkout below, as a failed report
        same = _run(["git", "-C", str(repo), "rev-parse", f"{base}^{{commit}}"]).strip() == _run(
            ["git", "-C", str(repo), "rev-parse", f"{head}^{{commit}}"]
        ).strip()
    except DriverError:
        same = False
    if same:
        rep.warn("base and head are the same commit: the compare proves nothing about the hooks")
    plan: list[tuple[str, str, list[str]]] = [
        ("base1", base, []),
        ("base2", base, []),
        ("head", head, []),
        ("probe", head, ["MCPPROBE=1"]),
    ]
    if with_fsmatrix:
        plan.append(("fsmatrix", head, ["FSMATRIX=1"]))
    built: dict[str, Path] = {}
    lint_hits: list[LintHit] = []
    hooks_seen = 0
    try:
        for label, ref, extra in plan:
            _run(["git", "-C", str(wt), "checkout", "--detach", "--force", "--quiet", ref])
            _run(["git", "-C", str(wt), "clean", "-fdxq"])
            _run([make, "-C", str(proj), "clean"], env=env)
            _run([make, "-C", str(proj), f"BUILD_ID={build_id}", *extra], env=env)
            elfs = sorted(proj.glob("*.elf"))
            if len(elfs) != 1:
                raise DriverError(f"{label}: expected exactly one .elf in {proj}, found {[e.name for e in elfs]}")
            built[label] = out / f"{label}.elf"
            shutil.copyfile(elfs[0], built[label])
            rep.say(f"built {label}: {ref}{' ' + ' '.join(extra) if extra else ''} -> {built[label].name}")
        # the head tree is checked out last: lint exactly what the release build compiled
        _run(["git", "-C", str(wt), "checkout", "--detach", "--force", "--quiet", head])
        dirs = list(lint_dirs) if lint_dirs else make_lint_dirs(make, proj, env, build_id)
        if not dirs:
            dirs = ["source", "core", "include"]
            rep.say("lint scope: make did not name SOURCES; the default source/ core/ include/")
        else:
            rep.say("lint scope: " + " ".join(dirs) + ("  (--lint-dir)" if lint_dirs else "  (the project's SOURCES and INCLUDES)"))
        for path in source_lint_targets(proj, dirs):
            text = path.read_text(errors="replace")
            hooks_seen += len(_HOOK.findall(strip_c(text)))
            lint_hits += lint_source(str(path.relative_to(wt)), text)
        elf = {k: load_elf(v) for k, v in built.items()}
    except (DriverError, ElfError) as exc:
        rep.fail(f"build step failed: {exc}")
        rep.say("RESULT: FAILED (no comparison was made)")
        return rep
    finally:
        if not keep:
            subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)], capture_output=True)
            subprocess.run(["git", "-C", str(repo), "worktree", "prune"], capture_output=True)
    if hooks_seen == 0:
        rep.warn("the head sources hold no MCPPROBE(...) hook in the linted directories: nothing was hooked")
    rep.say("")
    try:
        again = compare_elfs(elf["base1"], elf["base2"])
        if not again.identical:
            rep.void = True
            rep.fail("COMPARISON VOID: the base built twice is not section-identical, so a clean compare would prove nothing")
            rep.lines += ["  " + d for d in again.differences]
            return rep
        rep.say("reproducibility: base built twice is section-identical")
        for note in again.notes:
            rep.say("  note: " + note)
        result = compare_elfs(elf["base1"], elf["head"])
    except ElfError as exc:
        rep.fail(f"an ELF cannot be compared: {exc}")
        rep.say("RESULT: FAILED (no comparison was made)")
        return rep
    if result.identical:
        rep.say("release compare: base and head are section-identical (SHF_ALLOC, PT_LOAD bytes and headers, entry point)")
    else:
        rep.fail("release head differs from base (first difference first):")
        rep.lines += ["  " + d for d in result.differences]
    for note in result.notes:
        rep.say("  note: " + note)
    for problem in check_release_head(elf["head"], id_symbol):
        rep.fail(problem)
    control = positive_control(elf["base1"], elf["probe"], id_symbol)
    if control:
        for problem in control:
            rep.fail("positive control: " + problem)
    else:
        rep.say("positive control: the MCPPROBE=1 build differs, mailbox is 8-aligned, ids end in +probe")
    if with_fsmatrix:
        fsm = fsmatrix_control(elf["base1"], elf["fsmatrix"], id_symbol)
        if fsm:
            for problem in fsm:
                rep.fail("FSMATRIX control: " + problem)
        else:
            rep.say("FSMATRIX control: the FSMATRIX=1 build differs, holds the matrix and no probe symbol, id ends in +fsmatrix")
    if lint_hits:
        for hit in lint_hits:
            rep.fail(f"lint {hit}")
    else:
        rep.say("lint: no forbidden hook form, probe include or date macro")
    rep.say("")
    rep.say("RESULT: " + ("IDENTICAL, control passed" if rep.ok else "FAILED"))
    return rep


# ---- command line ----------------------------------------------------------------------------------------------------


def _print_compare(result: CompareResult) -> None:
    if result.identical:
        print("IDENTICAL: every allocated section, PT_LOAD header and the entry point match")
    else:
        print("DIFFERENT (first difference first):")
        for d in result.differences:
            print("  " + d)
    for note in result.notes:
        print("  note: " + note)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("compare", help="compare two ELFs")
    p.add_argument("base")
    p.add_argument("head")
    p = sub.add_parser("control", help="positive control on a MCPPROBE=1 (or, with --kind fsmatrix, a FSMATRIX=1) ELF")
    p.add_argument("base")
    p.add_argument("probe")
    p.add_argument("--id-symbol", default="g_build_id")
    p.add_argument("--kind", choices=("probe", "fsmatrix"), default="probe")
    p = sub.add_parser("lint", help="lint C sources for the forbidden hook forms")
    p.add_argument("files", nargs="+")
    p = sub.add_parser("run", help="build base/head/probe in one directory and compare")
    p.add_argument("--repo", required=True)
    p.add_argument("--base", required=True)
    p.add_argument("--head", required=True)
    p.add_argument("--project", default="testapp")
    p.add_argument("--scratch", required=True)
    p.add_argument("--build-id", required=True)
    p.add_argument("--make", default="make")
    p.add_argument("--source-date-epoch", default="1700000000")
    p.add_argument("--id-symbol", default="g_build_id")
    p.add_argument("--keep", action="store_true")
    p.add_argument("--with-fsmatrix", action="store_true", help="also build head with FSMATRIX=1 and run its control")
    p.add_argument("--lint-dir", action="append", default=None, help="a directory (relative to the project) to lint; default: the project's SOURCES and INCLUDES")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "compare":
            result = compare_elfs(load_elf(args.base), load_elf(args.head))
            _print_compare(result)
            head = load_elf(args.head)
            problems = check_release_head(head, "")
            for problem in problems:
                print("FAIL: " + problem)
            return 0 if result.identical and not problems else 1
        if args.cmd == "control":
            if args.kind == "fsmatrix":
                problems = fsmatrix_control(load_elf(args.base), load_elf(args.probe), args.id_symbol)
            else:
                problems = positive_control(load_elf(args.base), load_elf(args.probe), args.id_symbol)
            for problem in problems:
                print("FAIL: " + problem)
            if not problems and args.kind == "fsmatrix":
                print("control passed: differs from base, holds the matrix and no probe symbol, id ends in +fsmatrix")
            elif not problems:
                print("control passed: differs from base, mailbox 8-aligned, ids end in +probe")
            return 1 if problems else 0
        if args.cmd == "lint":
            hits: list[LintHit] = []
            for name in args.files:
                hits += lint_source(name, Path(name).read_text(errors="replace"))
            for hit in hits:
                print(hit)
            if not hits:
                print("lint: clean")
            return 1 if hits else 0
        rep = run_driver(
            Path(args.repo),
            args.base,
            args.head,
            args.project,
            Path(args.scratch),
            args.build_id,
            make=args.make,
            source_date_epoch=args.source_date_epoch,
            id_symbol=args.id_symbol,
            keep=args.keep,
            with_fsmatrix=args.with_fsmatrix,
            lint_dirs=args.lint_dir,
        )
        print("\n".join(rep.lines))
        return 0 if rep.ok else 1
    except (ElfError, DriverError, OSError) as exc:
        print(f"release_compare: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
