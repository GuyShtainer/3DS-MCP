"""The ``symbolize`` provider of ``CatchDeps`` (KIT-PLAN K1-B, S4): process name -> the session's frame hook.

At attach time the manifest's ELF is read and decoded in a worker thread (a large ELF never stalls the server's event loop): the
``Symbolizer`` (function and line) and the ``CfiIndex`` (the unwinder's call-frame rows) come from the same bytes. The hook the session
calls at a stop uses them when they are ready and answers no frames otherwise, never blocking. Any failure (no manifest, no ELF, a
build id that does not match) means no frames; the stop line and the registers are still recorded."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from threeds_mcp.gdb.symbolize import Symbolizer
from threeds_mcp.gdb.unwind import CfiIndex, frame_hook

Hook = Callable[[Any, list[dict[str, Any]]], list[str]]


class _Loaded:
    """One title's decoded ELF, built in a thread started by the constructor."""

    def __init__(self, symbols: Any, cache_dir: Path | None) -> None:
        self.hook: Hook | None = None
        self.error = ""
        self.done = threading.Event()
        threading.Thread(target=self._run, args=(symbols, cache_dir), name="catch-symbols", daemon=True).start()

    def _run(self, symbols: Any, cache_dir: Path | None) -> None:
        try:
            data = symbols.read_elf()
            sym = Symbolizer.load(lambda: data, build_id_symbol=symbols.build_id_symbol, expected_build_id=symbols.expected_build_id,
                                  cache_dir=cache_dir)
            cfi = CfiIndex.from_elf(data)  # N6: parsed here, on the worker thread
            self.hook = frame_hook(lambda a: sym.lookup(a).describe(), cfi=cfi, is_code=lambda a: sym.lookup(a).function is not None)
        except Exception as exc:  # noqa: BLE001 - Refused (build id, size), OSError, a parser error: all mean "no frames"
            self.error = type(exc).__name__
        finally:
            self.done.set()


def make_symbolize_provider(resolve: Callable[[str], Any], crash_symbols: Callable[[str], Any], cache_dir: Path | None = None) -> Callable[[str], Hook | None]:
    """``resolve(name)`` is ``GdbClient.resolve_target`` (a manifest with ``title_id``); ``crash_symbols`` is ``ManifestRegistry.crash_symbols``.
    The hook is lazy (bug 3): it asks ``crash_symbols`` (in memory, no I/O) at every call, so a build id learnt after the attach
    (a boot read) starts the load then; a changed build id starts a new one. Until the load is done it answers no frames."""

    def provider(name: str) -> Hook | None:
        try:
            title_id = resolve(name).title_id
        except Exception:  # noqa: BLE001 - a name with no manifest has no symbols
            return None
        lock = threading.Lock()
        current: list[Any] = [None, None]  # [build id, _Loaded]

        def hook(stop: Any, threads: list[dict[str, Any]]) -> list[str]:
            try:
                symbols = crash_symbols(title_id)
            except Exception:  # noqa: BLE001
                return []
            build_id = None if symbols is None else symbols.expected_build_id
            if build_id is None:
                return []  # the build id is not known yet (no boot.txt was read): never trust an ELF of unknown age
            with lock:
                if current[0] != build_id:
                    current[0], current[1] = build_id, _Loaded(symbols, cache_dir)
                    hook.loaded = current[1]  # type: ignore[attr-defined] - a test waits on loaded.done
                loaded = current[1]
            if not loaded.done.is_set() or loaded.hook is None:
                return []
            return loaded.hook(stop, threads)

        return hook

    return provider
