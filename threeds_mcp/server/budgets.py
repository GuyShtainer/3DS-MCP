"""The Mac-wide budgets as file locks under ``<state>/budget/`` (MULTI-CONSOLE 2.4, S6): held across processes, never waited for.

* ``bulk.lock``: one bulk job across all consoles (a folder copy, a CIA install, a save copy, the reset's reboot, install and sd parts).
  A second one is REFUSED ``bulk_busy``, naming the console and the tool that hold it.
* ``audio.lock`` (``AUDIO_BUSY``), ``stream-1.lock`` and ``stream-2.lock`` (``STREAM_BUSY``) and ``heavy.lock`` (``MAC_BUSY``) are taken
  where those tools run (``screens.audio.capture_locks``, ``screens.video.heavy_lock``); this module is where the budget's names and its
  holder record are written down once, and ``bulk_lock`` is the one this lane adds.

Each lock holds a small JSON record (pid, console id, tool, since) so a refusal can say who holds it. A flock dies with its process, so a
killed server never leaves a budget held.
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Iterator
from pathlib import Path

from threeds_mcp.config import state_dir
from threeds_mcp.screens.audio import AUDIO_LOCK, BUDGET_FOLDER, STREAM_LOCKS, _release, _try_lock  # noqa: PLC2701 - the one lock primitive
from threeds_mcp.server.results import Reason, Refused

BULK_LOCK = "bulk.lock"
HEAVY_LOCK = "heavy.lock"
BUDGETS = {"bulk": (BULK_LOCK, Reason.BULK_BUSY), "audio": (AUDIO_LOCK, Reason.AUDIO_BUSY), "heavy": (HEAVY_LOCK, Reason.MAC_BUSY),
           "stream": (STREAM_LOCKS[0], Reason.STREAM_BUSY)}  # fmt: skip


@contextlib.contextmanager
def bulk_lock(console_id: str, tool: str, directory: Path | None = None) -> Iterator[None]:
    """Hold ``bulk.lock`` for one bulk job; raise ``Refused`` ``bulk_busy`` (naming the holder) when another job holds it."""
    record = {"pid": os.getpid(), "console": console_id, "tool": tool, "since": time.time()}
    held = _try_lock((directory or state_dir()) / BUDGET_FOLDER, BULK_LOCK, record)
    if isinstance(held, str):
        raise Refused(Reason.BULK_BUSY, f"another bulk job holds the Mac ({held})")
    try:
        yield
    finally:
        _release(held)
