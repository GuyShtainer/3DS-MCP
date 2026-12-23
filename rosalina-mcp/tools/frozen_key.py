#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The frozen list, the frozen key and the rules that keep the key honest (AUTO-UPDATE-PLAN.md 4.2, as amended by F1).

The frozen key says "the code that decides a trial update's rollback is byte-for-byte what the console already runs".
It is the SHA-256 over, in order:

  1. every patch of ``patches/series``; P1 (``COMPILE_LINE_ONLY``) without the object names of its ``COLD_OBJS`` list, so
     a new cold file does not move the key but a line giving a frozen object its own flags does (``p1_key_bytes``);
  2. the ``LUMA_COMMIT`` pin and the toolchain line the manifest records;
  3. for each compiled frozen file, the output of ``<cc> -E -P`` with the build's flags (headers are covered because
     they are expanded; a listed file that does not exist yet is hashed as MISSING and named in ``missing``);
  4. the flags: the non-``-D``/``-I`` tokens in order, the ``-I`` paths made relative, the ``-D`` list sorted, all
     minus the per-build stamps (``STAMP_DEFINES``);
  5. ``pack``: the word ``off``, or, for a packed build (``--pack``), one digest over the packer's own files
     (``PACK_FILES``): the console unpacks the module before any code of ours runs, so a packer change must not
     go on unattended (AU3a, finding F4).

``key`` prints one JSON line ``{"frozen_key", "missing", "waived"}``; any rule violation (see ``check_all``) or a
missing non-pending file exits 2 with the reason on stderr, so a build never writes a key that means nothing.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

STAMP_DEFINES = ("MCP_BUILD_NUMBER", "MCP_SIZE_CAP", "MCP_FROZEN_KEY_A", "MCP_FROZEN_KEY_B")  # per-build values: never in the key, never in a frozen file
COMPILE_LINE_ONLY = ("P1-makefile-mcp-sources.patch",)  # F1: P1 enters the key without the object names of its COLD_OBJS list (C1)
PACK_FILES = ("blz.py", "cxi.py", "repack.py")  # under threeds_mcp/rosalina, in this order; repack.py imports only blz and cxi
PACK_DIR = ("threeds_mcp", "rosalina")  # relative to the project root, the parent of the rosalina-mcp folder
PIN_KEYS = ("LUMA_COMMIT",)  # the lines of pins.env that enter the key (the rest, BUILD_NAME and the caps, move often)
BANNED_TOKENS = ("__FILE__", "__DATE__", "__TIME__", "__TIMESTAMP__", "__BASE_FILE__", "assert")
KINDS = ("early", "source", "header")
RULES = ("include", "cold")
C_KEYWORDS = frozenset(
    "if while for switch return sizeof defined __attribute__ __asm__ asm _Static_assert _Alignof alignof typeof "
    "__typeof__ _Generic else do case".split()
)
TIMEOUT_S = 120


class FrozenError(Exception):
    """A frozen-list, flag or rule failure; the message says what and where."""


@dataclass(frozen=True)
class Entry:
    """One line of the frozen list: a compiled file (``early`` or ``source``) or the dedicated ``header``."""

    kind: str
    path: str  # relative to the source root (rosalina-mcp/src)
    pending: bool = False  # not written yet (AU3): its absence is recorded, not an error


@dataclass
class FrozenList:
    """The parsed frozen list."""

    entries: list[Entry] = field(default_factory=list)
    handoff: list[str] = field(default_factory=list)  # functions the early file may call after the trial check
    allow: list[str] = field(default_factory=list)  # libctru/Luma function names or fnmatch patterns
    waive: list[tuple[str, str]] = field(default_factory=list)  # (rule, path) violations accepted until AU3 fixes them

    def compiled(self) -> list[Entry]:
        """The entries that are preprocessed (everything but the header)."""
        return [e for e in self.entries if e.kind != "header"]

    def header(self) -> Entry | None:
        """The one dedicated frozen header, or None when the list names none."""
        found = [e for e in self.entries if e.kind == "header"]
        return found[0] if found else None


def parse_list(text: str) -> FrozenList:
    """Parse ``frozen.list`` text. Raises ``FrozenError`` with the line number on any malformed line."""
    fl = FrozenList()
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        words = line.split()
        head, rest = words[0], words[1:]
        where = f"frozen.list:{number}"
        if head in KINDS:
            if len(rest) not in (1, 2) or (len(rest) == 2 and rest[1] != "pending"):
                raise FrozenError(f"{where}: '{head} <path> [pending]' expected, got '{line}'")
            if any(e.path == rest[0] for e in fl.entries):
                raise FrozenError(f"{where}: {rest[0]} listed twice")
            fl.entries.append(Entry(head, rest[0], len(rest) == 2))
        elif head in ("handoff", "allow") and len(rest) == 1:
            (fl.handoff if head == "handoff" else fl.allow).append(rest[0])
        elif head == "waive" and len(rest) == 2 and rest[0] in RULES:
            fl.waive.append((rest[0], rest[1]))
        else:
            raise FrozenError(f"{where}: unknown line '{line}'")
    if sum(1 for e in fl.entries if e.kind == "header") > 1:
        raise FrozenError("frozen.list: more than one 'header' line (the plan allows one dedicated frozen header)")
    if sum(1 for e in fl.entries if e.kind == "early") > 1:
        raise FrozenError("frozen.list: more than one 'early' line")
    return fl


# ---------------------------------------------------------------------------------------------------------------- flags


@dataclass(frozen=True)
class Flags:
    """The build's flags, split. ``argv`` is what the preprocessor gets; the other three feed the hash."""

    argv: tuple[str, ...]  # stamps removed, real paths (the preprocessor needs them)
    other: tuple[str, ...]  # tokens that are neither -D nor -I, in order
    includes: tuple[str, ...]  # -I paths, relative (to CURDIR) or $DEVKITPRO-relative
    defines: tuple[str, ...]  # -D tokens without the -D, sorted, stamps removed


def read_make_vars(text: str) -> dict[str, str]:
    """Parse the ``NAME=value`` lines the probe makefile prints (CURDIR, DEVKITPRO, CFLAGS, INCLUDE)."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        name, sep, value = line.partition("=")
        if sep and name in ("CURDIR", "DEVKITPRO", "CFLAGS", "INCLUDE"):
            out[name] = value
    for need in ("CURDIR", "CFLAGS"):
        if need not in out:
            raise FrozenError(f"make vars: no {need}= line")
    return out


def _slash(path: str) -> str:
    return path.replace("\\", "/")


def relative_include(path: str, roots: dict[str, str]) -> str:
    """Make one ``-I`` path machine independent: under CURDIR -> relative; under DEVKITPRO -> ``$DEVKITPRO/...``."""
    path = _slash(path)
    cur = _slash(roots["CURDIR"]).rstrip("/")
    if path == cur:
        return "."
    if path.startswith(cur + "/"):
        return path[len(cur) + 1 :]
    dkp = _slash(roots.get("DEVKITPRO", "")).rstrip("/")
    if dkp and (path == dkp or path.startswith(dkp + "/")):
        return "$DEVKITPRO" + path[len(dkp) :]
    if not path.startswith("/") and not re.match(r"^[A-Za-z]:/", path):
        return path
    raise FrozenError(f"-I path '{path}' is outside CURDIR and DEVKITPRO: the key would depend on the machine")


def _fuse(tokens: list[str]) -> list[str]:
    """Join ``-D X`` and ``-I X`` into ``-DX`` and ``-IX``."""
    out: list[str] = []
    skip = False
    for i, tok in enumerate(tokens):
        if skip:
            skip = False
        elif tok in ("-D", "-I") and i + 1 < len(tokens):
            out.append(tok + tokens[i + 1])
            skip = True
        else:
            out.append(tok)
    return out


def _is_stamp(define: str) -> bool:
    return define.split("=", 1)[0] in STAMP_DEFINES


def normalize_flags(make_vars: dict[str, str]) -> Flags:
    """Split CFLAGS + INCLUDE (as the make probe printed them) into the preprocessor argv and the hashed parts."""
    try:
        tokens = _fuse(shlex.split(make_vars["CFLAGS"]) + shlex.split(make_vars.get("INCLUDE", "")))
    except ValueError as exc:
        raise FrozenError(f"CFLAGS cannot be split like a shell would: {exc}") from exc
    argv: list[str] = []
    other: list[str] = []
    includes: list[str] = []
    defines: list[str] = []
    for tok in tokens:
        if tok.startswith("-D"):
            if not _is_stamp(tok[2:]):
                defines.append(tok[2:])
                argv.append(tok)
        elif tok.startswith("-I"):
            includes.append(relative_include(tok[2:], make_vars))
            argv.append(tok)
        else:
            for root in (make_vars["CURDIR"], make_vars.get("DEVKITPRO", "")):
                if root and _slash(root) in _slash(tok):
                    raise FrozenError(f"flag '{tok}' holds the path {root}: the key would depend on the machine")
            other.append(tok)
            argv.append(tok)
    return Flags(tuple(argv), tuple(other), tuple(includes), tuple(sorted(defines)))


# ------------------------------------------------------------------------------------------------------ preprocessing


def _native_include(arg: str) -> str:
    """On Windows a python subprocess does not get MSYS's path translation: an ``-I/d/x`` becomes ``-ID:/x`` there."""
    m = re.fullmatch(r"-I/([a-zA-Z])/(.*)", arg) if os.name == "nt" else None
    return f"-I{m.group(1).upper()}:/{m.group(2)}" if m else arg


def preprocess(cc: str, flags: Flags, source: Path, forbidden: list[str]) -> bytes:
    """``cc -E -P`` of one file. Fails when the compiler fails or its output holds one of the ``forbidden`` paths."""
    # AU3a: the two project source folders by their real path, last: a frozen file under glue/ includes headers of core/, and a
    # Windows compiler cannot open the MSYS-style -I paths of the build's own flags (the earlier -I still win)
    sibling = [f"-I{source.parent.parent / name}" for name in ("core", "glue")]
    argv = [_native_include(a) for a in flags.argv]
    cmd = [cc, "-E", "-P", *argv, *sibling, str(source)]
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise FrozenError(f"cannot run {cc} -E on {source.name}: {exc}") from exc
    if done.returncode != 0:
        raise FrozenError(f"{cc} -E failed on {source}: {done.stderr.decode('utf-8', 'replace').strip()[:400]}")
    text = done.stdout.replace(b"\r\n", b"\n")
    for path in forbidden:
        if path and path.encode() in text:
            raise FrozenError(f"the -E output of {source.name} holds the path '{path}' (an assert or __FILE__?)")
    return text


# -------------------------------------------------------------------------------------------------------------- the key


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def series_parts(rm: Path) -> list[tuple[str, bytes]]:
    """The patches of ``patches/series`` in order as (name, bytes). P1 enters with its COLD_OBJS object names removed (C1)."""
    series = rm / "patches" / "series"
    parts: list[tuple[str, bytes]] = []
    for line in series.read_text().splitlines():
        name = line.strip()
        if not name or name.startswith("#"):
            continue
        patch = rm / "patches" / name
        if not patch.is_file():
            raise FrozenError(f"patches/series names {name}, which does not exist")
        data = patch.read_bytes()
        text = _INDEX_LINE.sub("", data.decode())  # F8: git's blob ids change with any file a patch touches
        if name in COMPILE_LINE_ONLY:
            text = p1_key_bytes(text)
        parts.append((name, text.encode()))
    return parts


def allow_part(fl: FrozenList) -> bytes:
    """The ``allow`` lines as the key sees them (AU3fix m8), sorted: widening the list of names a frozen file may call moves the key."""
    return "\n".join(sorted(fl.allow)).encode()


def pin_part(rm: Path) -> bytes:
    """The pinned lines of pins.env that enter the key."""
    lines: dict[str, str] = {}
    for line in (rm / "pins.env").read_text().splitlines():
        name, sep, value = line.partition("=")
        if sep and name in PIN_KEYS:
            lines[name] = value.split("#", 1)[0].strip()
    missing = [k for k in PIN_KEYS if k not in lines]
    if missing:
        raise FrozenError(f"pins.env has no {', '.join(missing)}")
    return "".join(f"{k}={lines[k]}\n" for k in PIN_KEYS).encode()


def pack_part(rm: Path, packed: bool) -> bytes:
    """The ``pack`` component: ``off``, or one SHA-256 over the packer's files, each led by its name and length."""
    if not packed:
        return b"off"
    folder = rm.parent.joinpath(*PACK_DIR)
    digest = hashlib.sha256()
    for name in PACK_FILES:
        try:
            data = (folder / name).read_bytes()
        except OSError as exc:
            raise FrozenError(f"a packed build needs {name} of the packer: {exc}") from exc
        digest.update(f"{name}\0{len(data)}\0".encode())
        digest.update(data)
    return digest.hexdigest().encode()


@dataclass
class KeyResult:
    """The frozen key, what is missing, which violations were waived, and each component's digest."""

    key: str
    missing: list[str]
    waived: list[str]
    components: dict[str, str]


def compute_key(rm: Path, src_root: Path, make_vars: dict[str, str], cc: str, toolchain_line: str,
                strict: bool = False, pack: bool = False) -> KeyResult:
    """The frozen key of one build. Runs the rules first; a violation raises ``FrozenError``."""
    rm, src_root = rm.resolve(), src_root.resolve()  # absolute: the path test below must not match a short relative name
    fl = parse_list((rm / "frozen.list").read_text())
    flags = normalize_flags(make_vars)
    missing = [e.path for e in fl.entries if not (src_root / e.path).is_file()]
    hard = [m for m in missing if not next(e for e in fl.entries if e.path == m).pending]
    if hard or (strict and missing):
        raise FrozenError("frozen file(s) listed but missing: " + ", ".join(hard or missing))
    waived = check_all(fl, src_root, rm, flags)
    comps: dict[str, bytes] = {}
    for name, data in series_parts(rm):
        comps[f"patch:{name}"] = data
    comps["pins"] = pin_part(rm)
    comps["cold:frozen"] = "\n".join(cold_frozen(fl, rm)).encode()  # F9: a frozen object put on or off the cold list
    comps["allow"] = allow_part(fl)  # AU3fix m8: the names a frozen file may call without defining
    comps["waive"] = "\n".join(sorted(f"{rule} {path}" for rule, path in fl.waive)).encode()  # F9: accepted violations
    comps["toolchain"] = toolchain_line.encode()
    forbidden = [str(src_root), str(rm)] + [make_vars["CURDIR"]]
    for entry in fl.compiled():
        path = src_root / entry.path
        comps[f"file:{entry.path}"] = b"MISSING" if entry.path in missing else preprocess(cc, flags, path, forbidden + [str(path)])
    comps["flags:other"] = "\n".join(flags.other).encode()
    comps["flags:includes"] = "\n".join(flags.includes).encode()
    comps["flags:defines"] = "\n".join(flags.defines).encode()
    comps["pack"] = pack_part(rm, pack)
    digests = {name: _digest(data) for name, data in comps.items()}
    top = hashlib.sha256()
    for name, dig in digests.items():
        top.update(f"{name}\0{dig}\n".encode())
    return KeyResult(top.hexdigest(), sorted(missing), waived, digests)


# ------------------------------------------------------------------------------------------------------------- the rules

# one pass over comments and literals (C3): whichever starts first wins, so a "/*" inside a string starts nothing
_TOKEN = re.compile(r'(/\*.*?\*/|//[^\n]*)|("(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\')', re.S)
_INCLUDE_BAD = re.compile(r'^[ \t]*#[ \t]*include\b(?![ \t]*[<"])[^\n]*', re.M)
_INCLUDE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*([<"])([^>"\n]+)[>"]', re.M)
_CALL = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
_FUNC_DEF = re.compile(r"^[A-Za-z_][\w \t\*]*?\b([A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{", re.M)
_MACRO_DEF = re.compile(r"^[ \t]*#[ \t]*define[ \t]+([A-Za-z_]\w*)\(", re.M)


def strip_code(text: str) -> str:
    """The text without comments and string/char literals (their length is not kept)."""
    return _TOKEN.sub(lambda m: " " if m.group(1) is not None else '""', text)


def defined_names(text: str) -> set[str]:
    """Function names defined at column 0 and function-like macros defined in this text."""
    code = strip_code(text)
    return {m.group(1) for m in _FUNC_DEF.finditer(code)} | {m.group(1) for m in _MACRO_DEF.finditer(code)}


def list_calls(text: str) -> list[str]:
    """Every name written as ``name(`` in the code, sorted, without keywords: the grep the plan asks the test for."""
    code = strip_code(text)
    return sorted({m.group(1) for m in _CALL.finditer(code)} - C_KEYWORDS)


def _read(src_root: Path, entry: Entry) -> str | None:
    path = src_root / entry.path
    return path.read_text() if path.is_file() else None


def check_banned(fl: FrozenList, src_root: Path) -> list[str]:
    """Rule 2: no __FILE__/__DATE__/__TIME__, no assert, no stamp macro in a frozen file or the frozen header."""
    bad: list[str] = []
    for entry in fl.entries:
        text = _read(src_root, entry)
        if text is None:
            continue
        code = strip_code(text)
        for token in (*BANNED_TOKENS, *STAMP_DEFINES):
            if re.search(r"(?<![\w.])" + re.escape(token) + r"(?![\w])", code):
                bad.append(f"{entry.path}: uses {token}")
    return bad


def _resolve(name: str, owner: Path, include_dirs: list[Path]) -> Path | None:
    for base in [owner.parent, *include_dirs]:
        cand = base / name
        if cand.is_file():
            return cand.resolve()
    return None


def allowed_headers(fl: FrozenList, src_root: Path) -> set[Path]:
    """The project headers a frozen file may include: the dedicated one and each frozen .c's own pair header."""
    allowed: set[Path] = set()
    head = fl.header()
    if head is not None:
        allowed.add((src_root / head.path).resolve())
    for entry in fl.compiled():
        allowed.add((src_root / entry.path).with_suffix(".h").resolve())
    return allowed


def check_includes(fl: FrozenList, src_root: Path, include_dirs: list[Path]) -> list[str]:
    """Rule 1: walking the includes of every frozen file, a project header must be an allowed one (see above).

    Returns violation strings ``<path of the offending header>: ...`` (the path is what ``waive include`` names).
    """
    root = src_root.resolve()
    allowed = allowed_headers(fl, src_root)
    bad: list[str] = []
    seen: set[Path] = set()
    todo = [(src_root / e.path) for e in fl.entries if (src_root / e.path).is_file()]
    while todo:
        owner = todo.pop()
        if owner.resolve() in seen:
            continue
        seen.add(owner.resolve())
        code = strip_code_keep_strings(owner.read_text())
        bad += [f"{owner.name}: `{m.group(0).strip()}` (an #include must be followed by < or \")" for m in _INCLUDE_BAD.finditer(code)]
        for kind, name in _INCLUDE.findall(code):
            target = _resolve(name, owner, include_dirs)
            if target is None:
                if kind == '"':
                    bad.append(f"{name}: included by {owner.name} but not found on the include path")
                continue
            if root in target.parents:
                rel = target.relative_to(root).as_posix()
                if target not in allowed:
                    bad.append(f"{rel}: a project header other than the frozen header, included by {owner.name}")
                else:
                    todo.append(target)
    return bad


def strip_code_keep_strings(text: str) -> str:
    """Comments removed, string literals kept (an ``#include "x.h"`` line holds one)."""
    return _TOKEN.sub(lambda m: " " if m.group(1) is not None else m.group(2), text)


def check_early_calls(fl: FrozenList, src_root: Path) -> tuple[list[str], list[str]]:
    """Rule 4: every call in the early file is a frozen function, an ``allow`` name or a ``handoff`` name.

    Returns (violations, all calls found), the second for the list the plan wants printed.
    """
    early = next((e for e in fl.entries if e.kind == "early"), None)
    text = _read(src_root, early) if early else None
    if early is None or text is None:
        return [], []
    own: set[str] = set()
    for entry in fl.entries:
        body = _read(src_root, entry)
        if body is not None:
            own |= defined_names(body)
    calls = list_calls(text)
    patterns = [*fl.allow, *fl.handoff]
    bad = [f"{early.path}: calls {c}, which is neither frozen, allowed nor the hand-off"
           for c in calls if c not in own and not any(fnmatch.fnmatchcase(c, p) for p in patterns)]
    return bad, calls


_COLD_LIST = re.compile(r"^\+COLD_OBJS\s*:=(.*?)(?=^\+\$\(COLD_OBJS\))", re.M | re.S)
_HUNK_HEAD = re.compile(r"^@@ [^@\n]*@@", re.M)
_INDEX_LINE = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+(?: [0-9]+)?\n", re.M)
_PLAIN_OBJ = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+-]*\.o$")


def _cold_words(p1_text: str) -> tuple[re.Match[str], list[str]]:
    match = _COLD_LIST.search(p1_text)
    if match is None:
        raise FrozenError("patch P1 has no COLD_OBJS list: the Makefile assumption of AUTO-UPDATE-PLAN 4.2 broke")
    words = re.sub(r"^\+", "", match.group(1), flags=re.M).replace("\\", " ").split()
    bad = [w for w in words if not _PLAIN_OBJ.match(w)]
    if bad:  # F10: a pattern or variable could hide a frozen object from the key and from check_cold
        raise FrozenError("patch P1's COLD_OBJS list holds a word that is not a plain 'name.o': " + ", ".join(bad))
    return match, words


def cold_objs(p1_text: str) -> set[str]:
    """The ``.c`` names of the ``COLD_OBJS`` list in patch P1 (built with -flto)."""
    return {w[:-2] + ".c" for w in _cold_words(p1_text)[1] if w.endswith(".o")}


def p1_key_bytes(p1_text: str) -> str:
    """P1 as the key sees it (C1): the object names of ``COLD_OBJS`` removed, and the line counts of the hunk headers.

    A new cold file is a name on that list (and one more line of the hunk), which must not move the key; every other
    line of P1 does, so a line giving ``trial.o`` its own flags changes the key.
    """
    match, words = _cold_words(p1_text)
    kept = " ".join(w for w in words if not w.endswith(".o"))
    text = p1_text[: match.start(1)] + (" " + kept if kept else "") + "\n" + p1_text[match.end(1):]
    return _HUNK_HEAD.sub("@@", text)


def cold_frozen(fl: FrozenList, rm: Path) -> list[str]:
    """F9: the frozen files whose object is on P1's cold list (sorted), so the key moves when one goes on or off."""
    cold = cold_objs((rm / "patches" / COMPILE_LINE_ONLY[0]).read_text())
    return sorted(e.path for e in fl.compiled() if Path(e.path).name in cold)


def check_cold(fl: FrozenList, rm: Path) -> list[str]:
    """F1: a frozen file's object is not in COLD_OBJS (cold objects are built with -flto)."""
    p1 = rm / "patches" / COMPILE_LINE_ONLY[0]
    cold = cold_objs(p1.read_text())
    return [f"{e.path}: its object is in P1's COLD_OBJS (built with -flto)" for e in fl.compiled()
            if Path(e.path).name in cold]


# what the compiler may call on its own (division, shifts, 64-bit maths, long jumps through the toolchain's runtime)
COMPILER_HELPERS = ("__aeabi_*", "__gnu_*", "__udivsi3", "__divsi3", "__umodsi3", "__modsi3", "__clzsi2", "__ctzsi2")


def object_symbols(nm: str, obj: Path) -> tuple[set[str], set[str], bool]:
    """(defined, undefined, only_lto_bytecode) of one object file, from ``nm -g`` (external symbols; a static is never undefined)."""
    proc = subprocess.run([nm, "-g", str(obj)], capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
    if proc.returncode != 0:
        raise FrozenError(f"{nm} could not read {obj.name}: {proc.stderr.strip()[:200]}")
    defined: set[str] = set()
    undefined: set[str] = set()
    for line in proc.stdout.splitlines():
        words = line.split()
        if len(words) >= 2 and words[-2] == "U":
            undefined.add(words[-1])
        elif len(words) >= 2 and len(words[-2]) == 1:
            defined.add(words[-1])
    lto = any(name.startswith("__gnu_lto_") for name in defined)
    return defined, undefined, lto


def check_objects(fl: FrozenList, obj_dir: Path, nm: str, require_all: bool = False) -> tuple[list[str], list[str]]:
    """C2: the calls of every frozen object that was built, read from the object and not from the text.

    Each undefined name must be defined by a frozen object, match an ``allow`` line or be a compiler helper; the object of
    the ``early`` entry may also call the ``handoff`` names (it is the one place that starts the unfrozen side). An object with
    only LTO bytecode cannot be read: an error, except for a file with a ``waive cold`` line (skipped, and said so).
    Returns (violations, notes). A listed file with no object (pending, or empty in this build) is not an error, unless
    ``require_all`` (an auto-update build, AU3b2): then every listed compiled file must have been built.
    """
    objs = {e.path: obj_dir / (Path(e.path).stem + ".o") for e in fl.compiled()}
    syms: dict[str, tuple[set[str], set[str]]] = {}
    bad: list[str] = []
    notes: list[str] = []
    for path, obj in objs.items():
        if not obj.is_file():
            if require_all:
                bad.append(f"{path}: no object was built for this frozen file")
            continue
        defined, undefined, lto = object_symbols(nm, obj)
        if lto:
            if ("cold", path) in fl.waive:
                notes.append(f"{path}: only LTO bytecode, its calls were not read (waive cold)")
            else:
                bad.append(f"{path}: the object holds only LTO bytecode, so its calls cannot be read")
            continue
        syms[path] = (defined, undefined)
    own = set().union(*(d for d, _ in syms.values())) if syms else set()
    early = next((e.path for e in fl.entries if e.kind == "early"), None)
    for path, (_, undefined) in syms.items():
        patterns = [*fl.allow, *COMPILER_HELPERS, *(fl.handoff if path == early else ())]
        for name in sorted(undefined - own):
            if not any(fnmatch.fnmatchcase(name, pat) for pat in patterns):
                bad.append(f"{path}: its object calls {name}, which is neither frozen, allowed nor a compiler helper")
    return bad, notes


def check_allowed_defs(fl: FrozenList, obj_dir: Path, nm: str, project_stems: set[str], lto_nm: str) -> list[str]:
    """AU3fix m8: a project object outside the frozen list must not define a name an ``allow`` line lets a frozen file call.

    Such an object would stand in for the library function the frozen code trusts. ``project_stems`` are the file stems of
    the project's own sources (the build folder holds Luma's objects too, which are not ours to judge); a frozen entry's
    own object is not looked at here. An object with only LTO bytecode is read with ``lto_nm`` (gcc-nm, which loads the
    compiler's LTO plugin); one that still shows no names is an error, never skipped.
    """
    frozen = {Path(e.path).stem for e in fl.compiled()}
    bad: list[str] = []
    for obj in sorted(obj_dir.glob("*.o")):
        if obj.stem in frozen or obj.stem not in project_stems:
            continue
        defined, _, lto = object_symbols(nm, obj)
        if lto:
            defined, _, lto = object_symbols(lto_nm, obj)
            if lto:
                bad.append(f"{obj.name}: {lto_nm} shows only LTO bytecode, so its names cannot be checked")
                continue
        for name in sorted(defined):
            if any(fnmatch.fnmatchcase(name, pat) for pat in fl.allow):
                bad.append(f"{obj.name}: a project object outside the frozen list defines {name}, which an allow line trusts")
    return bad


def project_stems(src_root: Path) -> set[str]:
    """The stems of the project's own C and assembly sources under ``src_root``."""
    return {p.stem for pat in ("*.c", "*.s", "*.S") for p in src_root.rglob(pat)}


def check_all(fl: FrozenList, src_root: Path, rm: Path, flags: Flags | None = None,
              include_dirs: list[Path] | None = None) -> list[str]:
    """Run every rule. Returns the waived violations (as warnings); raises ``FrozenError`` on an unwaived one."""
    dirs = include_dirs
    if dirs is None:
        dirs = [Path(p[2:]) for p in (flags.argv if flags else ()) if p.startswith("-I")]
        # AU3a: the project's own two source folders, by the tree itself (the build's -I paths are MSYS-style on the PC and a
        # Windows python cannot open them); a frozen file under glue/ includes headers of core/ (trial.h, sha256.h)
        dirs += [src_root / "core", src_root / "glue"]
    found: list[tuple[str, str]] = [("banned", m) for m in check_banned(fl, src_root)]
    found += [("include", m) for m in check_includes(fl, src_root, dirs)]
    found += [("early", m) for m in check_early_calls(fl, src_root)[0]]
    found += [("cold", m) for m in check_cold(fl, rm)]
    if fl.header() is None:
        found.append(("header", "frozen.list names no dedicated frozen header"))
    waived: list[str] = []
    hard: list[str] = []
    for rule, message in found:
        subject = message.split(":", 1)[0]
        if (rule, subject) in set(fl.waive):
            waived.append(f"waived {rule}: {message}")
        else:
            hard.append(f"{rule}: {message}")
    unused = [f"waive {r} {p}" for r, p in fl.waive if not any(f"waived {r}: {p}:" in w for w in waived)]
    hard += [f"stale: '{u}' waives nothing; delete it" for u in unused]
    if hard:
        raise FrozenError("frozen rules broken:\n  " + "\n  ".join(hard))
    return waived


# ------------------------------------------------------------------------------------------------------------------ CLI


def main(argv: list[str] | None = None) -> int:
    """``frozen_key.py key|rules|objects --rm DIR --src-root DIR [--make-vars FILE --cc CC --toolchain-line S]``."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("command", choices=("key", "rules", "objects"))
    ap.add_argument("--rm", type=Path, required=True, help="the rosalina-mcp folder (frozen.list, patches/, pins.env)")
    ap.add_argument("--src-root", type=Path, required=True, help="the folder frozen.list paths are relative to")
    ap.add_argument("--make-vars", type=Path, help="the probe makefile's output (key); optional for rules")
    ap.add_argument("--cc", default="arm-none-eabi-gcc")
    ap.add_argument("--toolchain-line", default="")
    ap.add_argument("--obj-dir", type=Path, help="objects: the folder of the built .o files")
    ap.add_argument("--nm", default="arm-none-eabi-nm", help="objects: the nm to read them with")
    ap.add_argument("--lto-nm", default="arm-none-eabi-gcc-nm", help="objects: the nm that reads LTO objects")
    ap.add_argument("--pack", action="store_true", help="key: the build is packed, so the packer's files enter the key")
    ap.add_argument("--require-all", action="store_true", help="objects: every listed compiled file must have an object (an auto-update build)")
    ap.add_argument("--strict", action="store_true", help="a pending file that is missing is an error too")
    ap.add_argument("--explain", action="store_true", help="print each component's digest on stderr")
    args = ap.parse_args(argv)
    try:
        if args.command == "rules":
            fl = parse_list((args.rm / "frozen.list").read_text())
            dirs = [args.src_root / "core", args.src_root / "glue"]
            waived = check_all(fl, args.src_root, args.rm, include_dirs=dirs)
            for line in waived:
                print(line, file=sys.stderr)
            print(json.dumps({"calls": check_early_calls(fl, args.src_root)[1], "waived": waived}))
            return 0
        if args.command == "objects":
            if args.obj_dir is None:
                raise FrozenError("objects needs --obj-dir")
            fl_obj = parse_list((args.rm / "frozen.list").read_text())
            bad, notes = check_objects(fl_obj, args.obj_dir, args.nm, args.require_all)
            bad += check_allowed_defs(fl_obj, args.obj_dir, args.nm, project_stems(args.src_root), args.lto_nm)
            for line in notes:
                print(f"frozen_key: {line}", file=sys.stderr)
            if bad:
                raise FrozenError("frozen objects break the call rule:\n  " + "\n  ".join(bad))
            print(json.dumps({"checked": sorted(p.name for p in args.obj_dir.glob("*.o")), "notes": notes}))
            return 0
        if args.make_vars is None:
            raise FrozenError("key needs --make-vars")
        result = compute_key(args.rm, args.src_root, read_make_vars(args.make_vars.read_text()), args.cc,
                             args.toolchain_line, args.strict, args.pack)
    except (FrozenError, OSError) as exc:
        print(f"frozen_key: {exc}", file=sys.stderr)
        return 2
    if args.explain:
        for name, dig in result.components.items():
            print(f"{dig[:12]} {name}", file=sys.stderr)
    for line in result.waived:
        print(f"frozen_key: {line}", file=sys.stderr)
    print(json.dumps({"frozen_key": result.key, "missing": result.missing, "waived": result.waived}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
