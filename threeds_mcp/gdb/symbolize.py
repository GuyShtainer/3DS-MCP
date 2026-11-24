"""Address to function, file and line for an ELF of ours (KIT-PLAN K2; K1's unwinder reuses it).

Function names come from ``manifests/elf.py`` (``parse_elf``: its FUNC symbols; a name that appears twice with different
addresses is dropped there, so a lookup in such a function says nothing rather than guessing). File and line come from the
DWARF line table through pyelftools (public domain), read once per build id in a worker thread and cached as a compact
sorted table at ``<state>/symcache/<build_id>.json`` (0700, never inside a git work tree, 256 MiB cap, oldest out first).

An ELF over ``MAX_SYMBOLIZE_ELF_BYTES`` (64 MiB) is REFUSED ``elf_too_big`` before pyelftools opens it; one whose build id
is not the manifest's is REFUSED ``elf_mismatch``. Nothing here touches the console.
"""

from __future__ import annotations

import bisect
import io
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import anyio.to_thread

from threeds_mcp.manifests.elf import ElfError, parse_elf
from threeds_mcp.server.results import Reason, Refused

MAX_SYMBOLIZE_ELF_BYTES = 64 * 1024 * 1024
CACHE_CAP_BYTES = 256 * 1024 * 1024
CACHE_VERSION = 1
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


@dataclass(frozen=True)
class Frame:
    """One symbolized address. ``function`` is None when no FUNC symbol holds it; ``file`` and ``line`` are None without a line table."""

    addr: int
    function: str | None
    offset: int | None
    file: str | None
    line: int | None

    def describe(self) -> str:
        where = f"{self.function}+0x{self.offset:x}" if self.function is not None and self.offset is not None else "?"
        return f"0x{self.addr:08x} {where}" + (f" ({self.file}:{self.line})" if self.file and self.line else "")


@dataclass(frozen=True)
class _Table:
    funcs: list[tuple[int, int, str]]  # (start, size, name) sorted by start; Thumb bit cleared
    lines: list[tuple[int, int, int, bool]]  # (address, file index, line, end_sequence) sorted by address
    files: list[str]


def _inside_git_tree(path: Path) -> bool:
    return any((p / ".git").exists() for p in (path, *path.parents))


def _read_dwarf(data: bytes) -> tuple[list[tuple[int, int, int, bool]], list[str]]:
    """The line table rows and file names of every compilation unit (empty without DWARF)."""
    rows: list[tuple[int, int, int, bool]] = []
    files: list[str] = []
    try:
        from elftools.elf.elffile import ELFFile  # here, so a missing package costs the line table and nothing else
    except ImportError:
        return rows, files
    try:
        elf = ELFFile(io.BytesIO(data))
        if not elf.has_dwarf_info():
            return rows, files
        info = elf.get_dwarf_info()
        for cu in info.iter_CUs():
            program = info.line_program_for_CU(cu)
            if program is None:
                continue
            base = len(files)
            for entry in program["file_entry"]:
                raw = entry.name
                files.append(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw))
            version = program["version"]
            for entry in program.get_entries():
                state = entry.state
                if state is None:
                    continue
                index = state.file - (1 if version < 5 else 0)  # DWARF 2-4 files are 1-based
                rows.append((state.address, base + max(index, 0), state.line, bool(state.end_sequence)))
    except Exception:  # noqa: BLE001 - pyelftools on odd DWARF raises struct.error, TypeError, construct errors, RecursionError: all are "no line table"
        return [], files
    rows.sort(key=lambda r: (r[0], not r[3]))  # an end marker sorts before a row that starts at the same address
    return rows, files


def _build_table(data: bytes) -> _Table:
    symbols = parse_elf(data)
    funcs = sorted((s.value & ~1, s.size, s.name) for s in symbols.symbols.values() if s.kind == "func")
    rows, files = _read_dwarf(data)
    return _Table(funcs, rows, files)


class Symbolizer:
    """``lookup(addr) -> Frame``. Build one with :meth:`from_elf` or :meth:`load`."""

    def __init__(self, table: _Table, build_id: str) -> None:
        self._table = table
        self.build_id = build_id
        self._func_starts = [f[0] for f in table.funcs]
        self._line_addrs = [r[0] for r in table.lines]

    # -------------------------------------------------------------------------------- lookup
    def lookup(self, addr: int) -> Frame:
        probe = addr & ~1  # a Thumb return address carries bit 0
        function = offset = None
        i = bisect.bisect_right(self._func_starts, probe) - 1
        if i >= 0:
            start, size, name = self._table.funcs[i]
            nxt = self._table.funcs[i + 1][0] if i + 1 < len(self._table.funcs) else None
            if probe < start + size or (size == 0 and (nxt is None or probe < nxt)):
                function, offset = name, probe - start
        file = line = None
        j = bisect.bisect_right(self._line_addrs, probe) - 1
        if j >= 0:
            row = self._table.lines[j]
            if not row[3] and 0 <= row[1] < len(self._table.files):
                file, line = self._table.files[row[1]], row[2]
        return Frame(addr, function, offset, file, line)

    # -------------------------------------------------------------------------------- building
    @classmethod
    def from_elf(cls, data: bytes, *, build_id_symbol: str, expected_build_id: str | None) -> Symbolizer:
        """Build from ELF bytes. Raises ``Refused(elf_too_big)`` or ``Refused(elf_mismatch)``; no cache."""
        return _from_bytes(data, build_id_symbol, expected_build_id)

    @classmethod
    def load(cls, read_elf: Callable[[], bytes], *, build_id_symbol: str, expected_build_id: str | None, cache_dir: Path | None = None) -> Symbolizer:
        """Build from the cache when ``expected_build_id`` has an entry (``read_elf`` is then never called), else from the ELF and write it.

        ``read_elf`` returns the ELF bytes (it may read at most ``MAX_SYMBOLIZE_ELF_BYTES + 1``). Blocking: use :meth:`load_async` in the server.
        """
        usable = cache_dir is not None and expected_build_id is not None and _SAFE_ID.match(expected_build_id) is not None
        if usable:
            cached = _read_cache(cache_dir / f"{expected_build_id}.json", expected_build_id)  # type: ignore[operator, union-attr]
            if cached is not None:
                return cached
        sym = _from_bytes(read_elf(), build_id_symbol, expected_build_id)
        if usable and cache_dir is not None:
            _write_cache(cache_dir, sym)
        return sym

    @classmethod
    async def load_async(cls, read_elf: Callable[[], bytes], *, build_id_symbol: str, expected_build_id: str | None, cache_dir: Path | None = None) -> Symbolizer:
        """:meth:`load` in a worker thread, so the server's event loop never stalls."""
        return await anyio.to_thread.run_sync(lambda: cls.load(read_elf, build_id_symbol=build_id_symbol, expected_build_id=expected_build_id, cache_dir=cache_dir))


def _from_bytes(data: bytes, build_id_symbol: str, expected: str | None) -> Symbolizer:
    if len(data) > MAX_SYMBOLIZE_ELF_BYTES:
        raise Refused(Reason.ELF_TOO_BIG, f"the ELF is {len(data)} bytes, over the {MAX_SYMBOLIZE_ELF_BYTES} byte symbolizer cap")
    try:
        symbols = parse_elf(data)
        elf_id = symbols.text(build_id_symbol)
    except ElfError as exc:
        raise Refused(Reason.ELF_MISMATCH, f"the ELF has no readable build id ({exc})") from exc
    if expected is None or elf_id != expected:
        raise Refused(Reason.ELF_MISMATCH, f"the ELF's build id is {elf_id!r}, the manifest's is {expected!r}")
    return Symbolizer(_build_table(data), elf_id)


# ------------------------------------------------------------------------------------------------ the cache
def _read_cache(path: Path, build_id: str) -> Symbolizer | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw["v"] != CACHE_VERSION or raw["build_id"] != build_id:
            return None
        table = _Table([tuple(f) for f in raw["funcs"]], [(a, f, n, bool(e)) for a, f, n, e in raw["lines"]], list(raw["files"]))  # type: ignore[misc]
        os.utime(path)  # a hit is "recent" for the oldest-first pruning
        return Symbolizer(table, build_id)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_cache(folder: Path, sym: Symbolizer) -> None:
    """Best effort: a cache that cannot be written is only slower. Refused inside a git work tree; 0700."""
    try:
        folder = folder.resolve()
        if _inside_git_tree(folder):
            return
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
        table = sym._table  # noqa: SLF001
        payload = {"v": CACHE_VERSION, "build_id": sym.build_id, "funcs": table.funcs, "lines": [[a, f, n, int(e)] for a, f, n, e in table.lines], "files": table.files}
        tmp = folder / f".{sym.build_id}.tmp"
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, folder / f"{sym.build_id}.json")
        _prune(folder)
    except OSError:
        return


def _prune(folder: Path, cap: int = CACHE_CAP_BYTES) -> None:
    files = sorted((p for p in folder.glob("*.json") if p.is_file()), key=lambda p: p.stat().st_mtime)
    total = sum(p.stat().st_size for p in files)
    for path in files[:-1]:  # the newest stays even when it alone is over the cap
        if total <= cap:
            break
        total -= path.stat().st_size
        path.unlink(missing_ok=True)
