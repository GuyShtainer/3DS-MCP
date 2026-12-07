"""The caught app's ELF as the debugger tools see it (KIT-PLAN K6, R2.4, R3, R10.1).

``DebugSource.view(name)`` is the manifest's ELF (``crash_symbols``, build id checked) for the read tools: symbols, the
symbolizer and the unwinder's call-frame index. ``DebugSource.vetted(name)`` is the same for the break tools, and also
proves a clean build record: the manifest's ``repo`` holds a ``build-record.json`` with ``dirty: false`` and a commit git
holds, and the record's build id equals the running app's build id and the ELF's, and the ELF's SHA-256 equals the record's ``elf_sha256`` (S2). Anything else is REFUSED
``c10_untracked``, before any ``Z`` is sent. The ELF is decoded in a worker thread and kept per build id.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio.to_thread

from threeds_mcp.gdb.symbolize import Symbolizer
from threeds_mcp.gdb.unwind import CfiIndex
from threeds_mcp.install import scan
from threeds_mcp.manifests.elf import ElfError, ElfSymbols, parse_elf
from threeds_mcp.server.results import Reason, Refused, Unknown
from threeds_mcp.testapp import TEST_APP_TITLE_ID


def own_checkout() -> Path:
    """The folder this server runs from (the root of its checkout)."""
    return Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class DebugView:
    """One build's symbols. ``text`` is the ``[start, end)`` ranges of its executable sections."""

    build_id: str
    symbols: ElfSymbols
    symbolizer: Symbolizer
    cfi: CfiIndex
    text: tuple[tuple[int, int], ...]

    def in_text(self, address: int) -> bool:
        """True when ``address`` lies inside an executable section of the ELF."""
        return any(start <= address < end for start, end in self.text)

    def function_at(self, address: int) -> tuple[str, int] | None:
        """``(name, offset)`` of the function holding ``address``, or None."""
        frame = self.symbolizer.lookup(address)
        return None if frame.function is None or frame.offset is None else (frame.function, frame.offset)


def _decode(elf: bytes, build_id_symbol: str, expected: str | None) -> DebugView:
    symbolizer = Symbolizer.from_elf(elf, build_id_symbol=build_id_symbol, expected_build_id=expected)
    symbols = parse_elf(elf)
    return DebugView(symbolizer.build_id, symbols, symbolizer, CfiIndex.from_elf(elf), tuple(symbols.executable_ranges()))


class DebugSource:
    """``resolve(name)`` is ``GdbClient.resolve_target``; ``crash_symbols(title_id)`` is ``ManifestRegistry.crash_symbols``;
    ``base()`` is the folder a manifest's relative ``repo`` is read against (the config folder); ``git`` is the build-record
    check's git runner (tests give a fake)."""

    def __init__(
        self,
        resolve: Callable[[str], Any],
        crash_symbols: Callable[[str], Any],
        base: Callable[[], Path],
        git: Callable[..., Any] | None = None,
        load_boot: Callable[[str], Awaitable[Any]] | None = None,
        checkout: Callable[[], Path] | None = own_checkout,
    ) -> None:
        self._resolve, self._crash_symbols, self._base, self._git = resolve, crash_symbols, base, git
        self._load_boot = load_boot  # reads the app's boot file (``GdbClient.read_boot``) when the build id is not known yet
        self._checkout = checkout  # the folder searched for the test app's build record when its manifest names no ``repo`` (None: never)
        self._views: dict[tuple[str, bool], DebugView] = {}

    async def _symbols_of(self, name: str) -> tuple[Any, Any]:
        manifest = self._resolve(name)
        symbols = self._crash_symbols(manifest.title_id)
        if (symbols is None or symbols.expected_build_id is None) and self._load_boot is not None:
            try:  # once: the boot read makes the registry resolve the build id (bug 3); a failure says why
                await self._load_boot(name)
            except Unknown:
                raise  # C1-E 7: an unknown outcome keeps its latch, never becomes a refusal
            except Exception as exc:  # noqa: BLE001 - Refused, GdbError, OSError: all mean "no build id", with the text
                text = getattr(exc, "text", "") or str(exc) or type(exc).__name__
                raise Refused(Reason.ELF_MISMATCH, f"the boot file could not be read: {text}") from exc
            symbols = self._crash_symbols(manifest.title_id)
        if symbols is None or symbols.expected_build_id is None:
            raise Refused(Reason.ELF_MISMATCH, f"{name} has no ELF with a known build id (no manifest ELF, or boot.txt was never read)")
        return manifest, symbols

    def _default_repo(self, manifest: Any) -> Path | None:
        """The server's own checkout, for the test app's title only and only when it holds a build record (else None: C10 stays)."""
        if self._checkout is None or getattr(manifest, "title_id", None) != TEST_APP_TITLE_ID:
            return None
        root = self._checkout().resolve()
        return root if (root / "build-record.json").is_file() else None

    async def view(self, name: str) -> DebugView:
        """The manifest's ELF of the running build. ``Refused(elf_mismatch)`` when it is missing or of another build."""
        manifest, symbols = await self._symbols_of(name)
        key = (symbols.expected_build_id, False)
        if key not in self._views:
            def load() -> DebugView:
                try:
                    return _decode(symbols.read_elf(), symbols.build_id_symbol, symbols.expected_build_id)
                except (ElfError, OSError, ValueError) as exc:
                    raise Refused(Reason.ELF_MISMATCH, f"the ELF of {name} cannot be read ({type(exc).__name__})") from exc

            self._views[key] = await anyio.to_thread.run_sync(load)
        return self._views[key]

    async def vetted(self, name: str) -> DebugView:
        """``view`` for a build a clean build record proves we made (R10.1); ``Refused(c10_untracked)`` otherwise."""
        manifest, symbols = await self._symbols_of(name)
        key = (symbols.expected_build_id, True)
        if key in self._views:
            return self._views[key]
        text = getattr(manifest, "repo", "") or ""
        if text:
            repo = (Path(text) if os.path.isabs(text) else self._base() / text).resolve()
        else:
            repo = self._default_repo(manifest)
            if repo is None:
                raise Refused(Reason.C10_UNTRACKED, f"the manifest of {name} names no repo, so no build record vouches for the running build")
        git = self._git

        def load() -> DebugView:
            try:
                record = scan.load_record(repo)
                if git is None:
                    scan.check_tracked(record, repo)
                else:
                    scan.check_tracked(record, repo, git=git)
                elf = scan.record_elf(record, repo)
            except scan.Untracked as exc:
                raise Refused(Reason.C10_UNTRACKED, str(exc)) from exc
            if record.elf_sha256 is None:
                raise Refused(Reason.C10_UNTRACKED, "the build record has no elf_sha256, so the ELF is not proven to be the one built")
            if hashlib.sha256(elf).hexdigest() != record.elf_sha256:
                raise Refused(Reason.C10_UNTRACKED, "the ELF's SHA-256 is not the one in the build record (it was not made by that build)")
            if record.build_id != symbols.expected_build_id or scan.elf_build_id(elf) != record.build_id:
                raise Refused(Reason.C10_UNTRACKED, "the build record's build id is not the running app's build id")
            try:
                return _decode(elf, symbols.build_id_symbol, symbols.expected_build_id)
            except (ElfError, ValueError) as exc:
                raise Refused(Reason.C10_UNTRACKED, f"the recorded ELF cannot be read ({type(exc).__name__})") from exc

        self._views[key] = await anyio.to_thread.run_sync(load)
        return self._views[key]
