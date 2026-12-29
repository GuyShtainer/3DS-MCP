"""C10: only reviewed code goes to the console (KIT-PLAN R10). The build-record check and the scan of the ELF.

``load_record`` and ``check_tracked`` (R10.1) prove the binary was built from a clean, committed tree of a manifest project:
the project's build wrote ``<repo>/build-record.json`` (``{commit, dirty, build_id, sha256, elf}``, and ``elf_sha256`` for the debugger), ``git`` knows the commit
and a branch holds it. ``vet`` then (R10.2) checks the binary's SHA-256 equals the record's, that the ELF the record names
carries the recorded build id, and scans that ELF. ``scan_elf`` lists a fixed set of hits: service names (NUL-terminated
strings in the data sections), ``svc`` instructions of four kernel calls (ARM and Thumb encodings in executable sections),
and NAND archive ids as literal words. ``scan_cia_services`` lists the same service names from a ``.cia``'s exheader.
``approve`` asks the human at the guard window: any hit needs a yes, which the agent can never give. The one exception is the secure-value list (R10.2a: its
header words, and ``.symtab`` names of the ``SecureValue`` calls and of ``FSUSER_ControlSecureSave``), which no yes opens.

The scan is a heuristic of names and instructions. A clean scan is not a proof of safety; its job is to make the reach of
the code visible to Guy. Known limits, kept visible: a name built at run time, an ``svc`` reached through a table, or a NAND id
computed in code is not found; a literal that only looks like one of the patterns is a false hit (shown, not hidden); the
NAND id is looked for as a 4-aligned literal word anywhere in the loaded sections, not only "next to a call" of
``FSUSER_OpenArchive`` (that adjacency needs the symbol table of a non-stripped ELF; see KIT-K4A-NOTES). One filter, on the kit-ELF
path only (``scan_kit_elf``, the kit app, which is ARM-only): a Thumb-pattern ``svc`` inside a ``$a`` or ``$d`` mapping-symbol range is
not counted there. ``scan_elf`` by default, ``vet`` and every agent-built homebrew keep every Thumb match, whatever the symbols say (a
binary can plant ``$d`` symbols), so such a hit still needs Guy's yes.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
import subprocess
from bisect import bisect_left
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol

from threeds_mcp.install.cia import CiaError, parse_cia, read_regular
from threeds_mcp.manifests.elf import MAX_ELF_BYTES, ElfError, _Section, _read_header, _read_sections, parse_elf  # noqa: PLC2701
from threeds_mcp.screens.consent import guard_words

# R10.3: the existing n3ds_title_install joins the scan only after H3, in its own small commit (like R1.1's flip).
C10_ON_TITLE_INSTALL: Final = False

RECORD_NAME: Final = "build-record.json"
MAX_RECORD_BYTES: Final = 64 * 1024
GIT_TIMEOUT_S: Final = 20.0
SCAN_NOTE: Final = "found by a scan of names and instructions; a clean scan is not a proof"

SERVICE_NAMES: Final[tuple[str, ...]] = ("am:net", "am:sys", "am:u", "cfg:s", "cfg:nor", "ptm:sysm", "ptm:s", "fs:LDR", "ps:ps")
SERVICE_PREFIXES: Final[tuple[str, ...]] = ("pxi:",)
MAX_PREFIXED_NAME: Final = 32  # a ``pxi:`` string longer than this is shown cut
SVC_NAMES: Final[dict[int, str]] = {0x7B: "svcBackdoor", 0x7C: "svcKernelSetState", 0x71: "svcMapProcessMemory", 0x70: "svcControlProcessMemory"}
NAND_IDS: Final[dict[int, str]] = {0x1234567D: "NAND RW archive id", 0x1234567E: "NAND RO archive id", 0x1234567F: "NAND RO write archive id"}

# R10.2a: the FS commands for a title's save rollback-protection value (secure value) and secure saves. A separate, HARD list: a hit is
# REFUSED ``c10_secure_value`` with no yes path (Guy's guard-window yes is never offered), checked before every other hit. Header words
# are literal-pool/data words in an allocated section. The first three are libctru's (``source/services/fs.c`` / ``fs.h``, reference
# clone 9b55eda); the other four are "computed from Azahar, to verify": ``(command << 16) | (normal words << 6) | translate words`` from the
# argument pops of the local ``fs_user.cpp`` (projects/libazahar-py/dl/azahar-src/.../service/fs/fs_user.cpp, table :1897-1906; handlers'
# pops :1524-1527 set-this, :1559-1561 get-this, :1612-1617 set, :1655-1658 get). Azahar's handlers pop but do not check counts.
SECURE_VALUE_HEADERS: Final[dict[int, str]] = {
    0x08650140: "FSUSER_SetSaveDataSecureValue",  # libctru fs.c:1549-1553, fs.h:921 (obsoleted pair in Azahar's table)
    0x086600C0: "FSUSER_GetSaveDataSecureValue",  # libctru fs.c:1566-1570, fs.h:931 (obsoleted pair)
    0x086700C4: "FSUSER_ControlSecureSave",  # libctru fs.c:1584-1588, fs.h:941 (actions DELETE and FORMAT, fs.h:144-145)
    0x086E00C0: "SetThisSaveDataSecureValue",  # computed from Azahar, to verify (fs_user.cpp:1524-1527: slot, u64 value)
    0x086F0040: "GetThisSaveDataSecureValue",  # computed from Azahar, to verify (fs_user.cpp:1559-1561: slot)
    0x08750180: "SetSaveDataSecureValue",  # computed from Azahar, to verify (fs_user.cpp:1612-1617: u64 handle, slot, u64 value, bool flush)
    0x087600C0: "GetSaveDataSecureValue",  # computed from Azahar, to verify (fs_user.cpp:1655-1658: u64 handle, slot)
}
# ``.symtab`` names. A name holding one of these is a hit. It is HARD (``secure_value``) when it holds ``SecureValue`` or is the call
# ``FSUSER_ControlSecureSave`` as a compiler or wrapper spells it; any other ``SecureSave`` name (a program's own function, mcp-357) is
# ``secure_save_name``, a hit that needs the yes. The header words above stay hard whatever the names are.
SECURE_VALUE_SYMBOLS: Final[tuple[str, ...]] = ("SecureValue", "SecureSave")
_SECURE_SAVE_CALL: Final = re.compile(  # each repeated part starts differently from the others: no runaway backtracking on a made-up name
    r"(?:_|wrap_|real_)*FSUSER_ControlSecureSave(?:_(?:veneer|from_arm|from_thumb|wrapper|wrap|real|orig|hook|impl))*(?:\..*)?", re.DOTALL)
SECURE_VALUE_KIND: Final = "secure_value"
SECURE_SAVE_NAME_KIND: Final = "secure_save_name"
QUESTION_CHARS: Final = 1000  # what the guard keeps of a question (``guard.MAX_QUESTION``); it cuts the rest off
REASON_SECURE_VALUE: Final = "c10_secure_value"
REASON_SCAN_HIT: Final = "c10_scan_hit"

SHT_SYMTAB: Final = 2
SHT_STRTAB: Final = 3
SHT_NOTE: Final = 7
SHT_NOBITS: Final = 8
SHF_EXEC: Final = 4
SHF_ALLOC: Final = 2
_HEX = re.compile(r"[0-9a-f]+")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class Untracked(Exception):
    """The binary is not vouched for by a clean tracked build record (REFUSED ``c10_untracked``); the text says which part failed."""


@dataclass(frozen=True)
class BuildRecord:
    """What a project's build wrote: the commit, whether the tree was dirty, the ELF's build id, the output's SHA-256 and the ELF's path (relative to the repo)."""

    commit: str
    dirty: bool
    build_id: str
    sha256: str
    elf: str
    elf_sha256: str | None = None  # S2: the ELF's own SHA-256; the debugger's ``vetted`` view needs it (``sha256`` is the output file's)


@dataclass(frozen=True)
class Hit:
    """One thing the scan found: ``kind`` is ``service``, ``svc``, ``nand``, ``secure_value`` (R10.2a) or ``secure_save_name``; ``where`` is the first place; ``count`` how many."""

    kind: str
    name: str
    where: str
    count: int = 1

    def text(self) -> str:
        return f"{self.kind} {self.name}" + (f" (x{self.count})" if self.count > 1 else "") + f" at {self.where}"


@dataclass(frozen=True)
class Vetted:
    """A binary that passed R10.1 and the hash checks: its bytes, its record and the scan's hits."""

    data: bytes
    record: BuildRecord
    hits: tuple[Hit, ...]


# ---------------------------------------------------------------------------------------------------- R10.1: the build record
def load_record(repo: Path) -> BuildRecord:
    """Read ``<repo>/build-record.json`` (a regular file, no symlink, at most 64 KiB). Raises :class:`Untracked`."""
    path = Path(repo) / RECORD_NAME
    try:
        raw = read_regular(path, MAX_RECORD_BYTES)
    except (OSError, ValueError, CiaError) as exc:
        raise Untracked(f"the project has no readable {RECORD_NAME} ({exc})") from exc
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise Untracked(f"{RECORD_NAME} is not JSON") from exc
    if not isinstance(doc, dict):
        raise Untracked(f"{RECORD_NAME} is not an object")
    commit, dirty, build_id, sha, elf = (doc.get(k) for k in ("commit", "dirty", "build_id", "sha256", "elf"))
    if not (isinstance(commit, str) and 7 <= len(commit) <= 64 and _HEX.fullmatch(commit)):
        raise Untracked(f"{RECORD_NAME}: commit is not a hex commit id")
    if not isinstance(dirty, bool):
        raise Untracked(f"{RECORD_NAME}: dirty is not true or false")
    if not (isinstance(build_id, str) and 1 <= len(build_id) <= 128 and all(0x20 <= ord(c) < 0x7F for c in build_id)):
        raise Untracked(f"{RECORD_NAME}: build_id is missing or not printable")
    if not (isinstance(sha, str) and _SHA256.fullmatch(sha)):
        raise Untracked(f"{RECORD_NAME}: sha256 is not 64 lower-case hex digits")
    if not (isinstance(elf, str) and 1 <= len(elf) <= 256 and "\0" not in elf):
        raise Untracked(f"{RECORD_NAME}: elf is missing")
    elf_sha = doc.get("elf_sha256")
    if elf_sha is not None and not (isinstance(elf_sha, str) and _SHA256.fullmatch(elf_sha)):
        raise Untracked(f"{RECORD_NAME}: elf_sha256 is not 64 lower-case hex digits")
    return BuildRecord(commit, dirty, build_id, sha, elf, elf_sha)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-C", str(repo), *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=GIT_TIMEOUT_S, check=False)


def check_tracked(record: BuildRecord, repo: Path, *, git: Callable[..., subprocess.CompletedProcess[bytes]] = _git) -> None:
    """R10.1: a dirty build is refused; ``git cat-file -e <commit>`` must succeed and ``git branch --contains <commit>`` must not be empty."""
    if record.dirty:
        raise Untracked("the build record says the tree was dirty when it was built")
    try:
        known = git(Path(repo), "cat-file", "-e", f"{record.commit}^{{commit}}")
        held = git(Path(repo), "branch", "--contains", record.commit)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Untracked(f"git could not be asked about commit {record.commit[:12]} ({type(exc).__name__})") from exc
    if known.returncode != 0:
        raise Untracked(f"git does not know commit {record.commit[:12]}")
    if held.returncode != 0 or not held.stdout.strip():
        raise Untracked(f"no branch holds commit {record.commit[:12]}")


def record_elf(record: BuildRecord, repo: Path) -> bytes:
    """The bytes of the ELF the record names. It must lie inside the repo (no ``..``, no symlink out) and be a regular file."""
    root = Path(repo).resolve()
    path = (root / record.elf).resolve()
    if root != path and root not in path.parents:
        raise Untracked("the build record names an ELF outside the project's folder")
    try:
        return read_regular(path, MAX_ELF_BYTES)
    except (OSError, ValueError, CiaError) as exc:
        raise Untracked(f"the ELF the build record names cannot be read ({exc})") from exc


def elf_build_id(elf: bytes) -> str | None:
    """The ELF's build id: ``.note.gnu.build-id`` as lower-case hex, else the text of its ``g_build_id`` symbol (the test app's), else None."""
    try:
        shoff, shnum, shstrndx = _read_header(elf)
        _raw, sections = _read_sections(elf, shoff, shnum, shstrndx)
    except (ElfError, struct.error, IndexError, OverflowError):
        return None
    for sec in sections:
        if sec.name == ".note.gnu.build-id" and sec.kind == SHT_NOTE and 16 <= sec.size <= 4096 and sec.offset + sec.size <= len(elf):
            note = elf[sec.offset : sec.offset + sec.size]
            namesz, descsz, _kind = struct.unpack_from("<III", note, 0)
            start = 12 + (namesz + 3) // 4 * 4
            if start + descsz <= len(note) and descsz:
                return note[start : start + descsz].hex()
    try:
        return parse_elf(elf).text("g_build_id")
    except ElfError:
        return None


def check_elf_build_id(record: BuildRecord, elf: bytes) -> None:
    """Raise :class:`Untracked` when ``elf`` does not carry the build id the record names."""
    if elf_build_id(elf) != record.build_id:
        raise Untracked("the ELF the build record names does not carry the recorded build id")


# ---------------------------------------------------------------------------------------------------- R10.2: the scan
def _bounded(elf: bytes, sec: _Section) -> bytes:
    if sec.kind == SHT_NOBITS or sec.offset > len(elf) or sec.size > len(elf) - sec.offset:
        return b""
    return elf[sec.offset : sec.offset + sec.size]


def _raw_symtab_names(elf: bytes, shoff: int, shnum: int) -> list[str]:
    """The names holding a secure-value word, read from the raw bytes of each ``.symtab``'s linked string table (N6; NOTYPE labels too).

    Every string of the table that holds one, and every name a symbol starts inside such a string (a linker lets a short name
    share the end of a longer one)."""
    found: set[str] = set()
    parts = [part.encode() for part in SECURE_VALUE_SYMBOLS]
    for index in range(shnum):
        entry = elf[shoff + index * 40 : shoff + index * 40 + 40]
        if len(entry) < 40 or struct.unpack_from("<I", entry, 4)[0] != SHT_SYMTAB:
            continue
        link = struct.unpack_from("<I", entry, 24)[0]
        strtab = elf[shoff + link * 40 : shoff + link * 40 + 40] if link < shnum else b""
        if len(strtab) < 40:
            continue
        offset, size = struct.unpack_from("<II", strtab, 16)
        if struct.unpack_from("<I", strtab, 4)[0] != SHT_STRTAB or offset > len(elf) or size > len(elf) - offset:
            continue
        body = elf[offset : offset + size]
        sym_off, sym_size = struct.unpack_from("<II", entry, 16)
        starts: list[int] = []
        if sym_off <= len(elf) and sym_size <= len(elf) - sym_off:
            starts = sorted({struct.unpack_from("<I", elf, at)[0] for at in range(sym_off, sym_off + sym_size - 15, 16)})
        at = 0
        for string in body.split(b"\0"):
            if any(part in string for part in parts):
                end = at + len(string)
                for start in [at, *starts[bisect_left(starts, at) : bisect_left(starts, end)]]:
                    name = body[start:end]
                    if any(part in name for part in parts):
                        found.add(name.decode("latin-1"))
            at += len(string) + 1
    return sorted(found)


def _name_kind(name: str, *, strict: bool) -> str | None:
    """The kind of hit a symbol name gives, or None. ``strict`` makes every such name hard (the kit app's scan)."""
    if not any(part in name for part in SECURE_VALUE_SYMBOLS):
        return None
    if strict or "SecureValue" in name or _SECURE_SAVE_CALL.fullmatch(name):
        return SECURE_VALUE_KIND
    return SECURE_SAVE_NAME_KIND


def _mapping_symbols(elf: bytes, shoff: int, shnum: int) -> dict[int, list[tuple[int, str]]]:
    """The ARM mapping symbols (``$a`` ARM code, ``$t`` Thumb code, ``$d`` data) of every ``.symtab``: section index -> sorted (address, kind).

    An ELF with no symbol table, or a table that cannot be read, gives ``{}`` (every Thumb-pattern match then stays a hit, as before)."""
    out: dict[int, list[tuple[int, str]]] = {}
    for index in range(shnum):
        entry = elf[shoff + index * 40 : shoff + index * 40 + 40]
        if len(entry) < 40 or struct.unpack_from("<I", entry, 4)[0] != SHT_SYMTAB:
            continue
        link = struct.unpack_from("<I", entry, 24)[0]
        strtab = elf[shoff + link * 40 : shoff + link * 40 + 40] if link < shnum else b""
        if len(strtab) < 40 or struct.unpack_from("<I", strtab, 4)[0] != SHT_STRTAB:
            continue
        sym_off, sym_size = struct.unpack_from("<II", entry, 16)
        str_off, str_size = struct.unpack_from("<II", strtab, 16)
        if sym_off > len(elf) or sym_size > len(elf) - sym_off or str_off > len(elf) or str_size > len(elf) - str_off:
            continue
        names = elf[str_off : str_off + str_size]
        for at in range(sym_off, sym_off + sym_size - 15, 16):
            name_off, value, _size, _info, _other, shndx = struct.unpack_from("<IIIBBH", elf, at)
            label = names[name_off : name_off + 3]
            if name_off < len(names) and label[:1] == b"$" and label[1:2] in (b"a", b"t", b"d") and (len(label) == 2 or label[2:3] in (b".", b"\0")):
                out.setdefault(shndx, []).append((value, label[1:2].decode()))
    for marks in out.values():
        marks.sort()
    return out


def _arm_or_data(marks: list[tuple[int, str]], address: int) -> bool:
    """True when the last mapping symbol at or before ``address`` is ``$a`` or ``$d`` (the bytes there are not Thumb code)."""
    kind = ""
    for value, mark in marks:
        if value > address:
            break
        kind = mark
    return kind in ("a", "d")


def scan_elf(elf: bytes, *, skip_thumb_in_arm_data: bool = False, strict_names: bool = False) -> list[Hit]:
    """List the fixed hits of an ELF32 ARM image (R10.2). Raises :class:`ElfError` for a file that is not one.

    ``skip_thumb_in_arm_data`` (default False: strict) drops a Thumb ``svc`` match that lies inside an ``$a`` or ``$d`` mapping-symbol
    range. Only :func:`scan_kit_elf` sets it; ``vet`` and every other caller keep every Thumb match. ``strict_names`` (the same
    caller only) keeps every ``SecureSave`` symbol name a hard hit."""
    if len(elf) > MAX_ELF_BYTES:
        raise ElfError("ELF is too large to scan")
    shoff, shnum, shstrndx = _read_header(elf)
    _raw, sections = _read_sections(elf, shoff, shnum, shstrndx)
    found: dict[tuple[str, str], list[Any]] = {}  # (kind, name) -> [first where, count]
    marks = _mapping_symbols(elf, shoff, shnum)

    def add(kind: str, name: str, sec: _Section, offset: int) -> None:
        entry = found.setdefault((kind, name), [f"{sec.name}+{offset:#x}", 0])
        entry[1] += 1

    for sec_index, sec in enumerate(sections):
        if not sec.flags & SHF_ALLOC or sec.kind == SHT_NOBITS:
            continue
        body = _bounded(elf, sec)
        if sec.flags & SHF_EXEC:
            for match in re.finditer(rb"(?=([\x70\x71\x7b\x7c])\x00\x00[\x0f\x1f\x2f\x3f\x4f\x5f\x6f\x7f\x8f\x9f\xaf\xbf\xcf\xdf\xef])", body):
                if match.start() % 4 == 0:  # ARM: ``svc #n`` is cond:1111 then the number (0xEF0000nn when always)
                    add("svc", SVC_NAMES[match.group(1)[0]], sec, match.start())
            for match in re.finditer(rb"(?=([\x70\x71\x7b\x7c])\xdf)", body):
                # Thumb: ``svc #n`` is 0xDFnn; it counts only where the code can be Thumb (an ELF with mapping symbols: not inside an ``$a`` or ``$d`` range)
                if match.start() % 2 == 0 and not (skip_thumb_in_arm_data and _arm_or_data(marks.get(sec_index, []), sec.addr + match.start())):
                    add("svc", SVC_NAMES[match.group(1)[0]], sec, match.start())
        else:
            for name in SERVICE_NAMES:
                needle = name.encode() + b"\0"
                at = body.find(needle)
                while at >= 0:
                    if at == 0 or body[at - 1] == 0:
                        add("service", name, sec, at)
                    at = body.find(needle, at + 1)
            for prefix in SERVICE_PREFIXES:
                at = body.find(prefix.encode())
                while at >= 0:
                    if at == 0 or body[at - 1] == 0:
                        end = body.find(b"\0", at, at + MAX_PREFIXED_NAME)
                        text = body[at : end if end >= 0 else at + MAX_PREFIXED_NAME]
                        add("service", "".join(chr(b) if 0x20 <= b < 0x7F else "?" for b in text), sec, at)
                    at = body.find(prefix.encode(), at + 1)
        for word_id, label in NAND_IDS.items():  # literal words, 4-aligned, in code (literal pools) and data
            needle = struct.pack("<I", word_id)
            at = body.find(needle)
            while at >= 0:
                if at % 4 == 0:
                    add("nand", f"{word_id:#010x} ({label})", sec, at)
                at = body.find(needle, at + 1)
        for word_id, label in SECURE_VALUE_HEADERS.items():  # R10.2a: the hard list, same literal-word search
            needle = struct.pack("<I", word_id)
            at = body.find(needle)
            while at >= 0:
                if at % 4 == 0:
                    add(SECURE_VALUE_KIND, f"{label} ({word_id:#010x})", sec, at)
                at = body.find(needle, at + 1)
    names: list[str] = []
    try:  # R10.2a: ``.symtab`` names (a stripped ELF has none and falls back to the header words above)
        syms = parse_elf(elf)
        names = sorted(set(syms.symbols) | set(syms.ambiguous))
    except ElfError:  # the parse failed (a long or non-ASCII name, too many symbols): the raw search below covers it
        pass
    for name in [*names, *_raw_symtab_names(elf, shoff, shnum)]:  # N6b: both (the parsed read keeps only OBJECT and FUNC, not NOTYPE labels)
        kind = _name_kind(name, strict=strict_names)
        if kind is not None:
            found.setdefault((kind, "".join(c if " " <= c <= "~" else "?" for c in name)), ["symtab", 1])
    hits = [Hit(kind, name, str(info[0]), int(info[1])) for (kind, name), info in found.items()]
    order = {SECURE_VALUE_KIND: 0, SECURE_SAVE_NAME_KIND: 1}
    return sorted(hits, key=lambda h: order.get(h.kind, 2))  # the hard hits first, then the names to be read (stable for the rest)


def refusal(hits: Sequence[Hit]) -> str | None:
    """R10.2a: the REFUSED reason the hits give, ``c10_secure_value`` first (no yes path), else ``c10_scan_hit`` (a yes may follow), else None."""
    if any(h.kind == SECURE_VALUE_KIND for h in hits):
        return REASON_SECURE_VALUE
    return REASON_SCAN_HIT if hits else None


def scan_kit_elf(elf: bytes) -> list[Hit]:
    """R10.2a on the kit app's ELF (R5.1): the same scan; the caller refuses on ``refusal(hits) == "c10_secure_value"`` before it reviews a hash.

    The only caller that applies the Thumb mapping-symbol filter (see the module's known limits). Every ``SecureSave`` name is
    hard here: the kit app is our own code and has no reason to carry one."""
    return scan_elf(elf, skip_thumb_in_arm_data=True, strict_names=True)


def scan_cia_services(cia: bytes) -> list[Hit]:
    """The R10.2 service names in a ``.cia``'s exheader service access list (read through ``install/cia.py``). Raises :class:`CiaError`."""
    hits = []
    for name in parse_cia(cia).services:
        if name in SERVICE_NAMES or any(name.startswith(p) for p in SERVICE_PREFIXES):
            hits.append(Hit("service", name, "exheader service access list"))
    return hits


def vet(binary: Path, repo: Path, *, git: Callable[..., subprocess.CompletedProcess[bytes]] = _git, tracked: bool = True) -> Vetted:
    """R10.1 and R10.2 for one local binary of a manifest project at ``repo``: the record, the commit, the hashes and the scan.

    Raises :class:`Untracked` for every way the binary is not vouched for. ``CiaError`` and ``ElfError`` are folded into it: a
    binary or ELF that cannot be read is not reviewed code. ``tracked=False`` leaves out the commit check only (full control's
    uncommitted builds). Nothing here touches the network."""
    record = load_record(repo)
    if tracked:
        check_tracked(record, repo, git=git)
    try:
        data = read_regular(Path(binary), 64 << 20)
    except (OSError, ValueError, CiaError) as exc:
        raise Untracked(f"the file cannot be read ({exc})") from exc
    if hashlib.sha256(data).hexdigest() != record.sha256:
        raise Untracked("the file's SHA-256 is not the one in the build record (it was not made by that build)")
    elf = record_elf(record, repo)
    check_elf_build_id(record, elf)
    try:
        hits = scan_elf(elf)
        if Path(binary).suffix.lower() == ".cia":
            hits += scan_cia_services(data)
    except (ElfError, CiaError) as exc:
        raise Untracked(f"the scan could not read the binary or its ELF ({exc})") from exc
    return Vetted(data, record, tuple(hits))


# ---------------------------------------------------------------------------------------------------- R10.2: the human's yes
class GuardLike(Protocol):
    async def confirm(self, question: str, tool: str) -> Any: ...


class ApprovalLog(Protocol):
    def append(self, action: str, folder: str, words: str, result: str) -> None: ...


def describe(hits: Sequence[Hit], limit: int = 12) -> str:
    shown = "; ".join(h.text() for h in hits[:limit])
    return shown + (f"; and {len(hits) - limit} more" if len(hits) > limit else "")


async def approve(hits: Sequence[Hit], binary: str, guard: GuardLike | None, *, tool: str = "n3ds_3dsx_run",
                  log: ApprovalLog | None = None) -> bool:
    """No hits: True without a question. Hits: ask the human at the guard window (``guard.confirm``); True only on an explicit yes.

    Every ``secure_save_name`` hit is in the question by its full name. When the question is then too long to be shown whole,
    none is asked and the answer is no.

    No guard, an unreachable guard, a no and no answer are all False. The yes or no goes to the private grant log (never a
    tracked file); a log line that cannot be written makes a yes a no (the record of what Guy allowed must exist)."""
    if not hits:
        return True
    if refusal(hits) == REASON_SECURE_VALUE:  # R10.2a: checked first; no question, no yes window, whatever the guard would say
        if log is not None:
            try:
                log.append("c10_scan", binary, f"{len(hits)} hits", f"refused: {REASON_SECURE_VALUE}")
            except OSError:
                pass
        return False
    named = sum(h.kind == SECURE_SAVE_NAME_KIND for h in hits)
    ordered = sorted(hits, key=lambda h: h.kind != SECURE_SAVE_NAME_KIND)  # a scan of two files joins their lists
    question = (f"{binary} reaches beyond an ordinary app. The scan found: {describe(ordered, max(12, named))}.\n"
                f"({SCAN_NOTE}.)\nSend it to the console anyway? y/N")
    if named and len(question) > QUESTION_CHARS:
        if log is not None:
            try:
                log.append("c10_scan", binary, f"{len(hits)} hits", "no: the names do not fit in the question")
            except OSError:
                pass
        return False
    answer_yes, why = False, "no guard"
    if guard is not None:
        try:
            answer = await guard.confirm(question, tool)
            answer_yes = getattr(answer, "yes", None) is True
            why = "yes" if answer_yes else (guard_words(getattr(answer, "reason", "")) or "no")
        except OSError:
            why = "the guard did not answer"
    if log is not None:
        try:
            log.append("c10_scan", binary, f"{len(hits)} hits", "yes" if answer_yes else f"no: {why}")
        except OSError:
            return False
    return answer_yes


__all__ = ["C10_ON_TITLE_INSTALL", "QUESTION_CHARS", "REASON_SCAN_HIT", "REASON_SECURE_VALUE", "SECURE_SAVE_NAME_KIND", "SECURE_VALUE_HEADERS", "SECURE_VALUE_SYMBOLS", "BuildRecord", "Hit", "Untracked", "Vetted", "approve", "check_elf_build_id", "check_tracked", "describe", "elf_build_id",
           "load_record", "record_elf", "refusal", "scan_cia_services", "scan_elf", "scan_kit_elf", "vet"]
