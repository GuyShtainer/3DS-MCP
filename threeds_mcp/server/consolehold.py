"""One guard for the commands that write to a console from the command line (``rosalina update``, ``rosalina remove``,
``grants revoke``, and the launch rows of the probe).

``console_hold`` takes the console's machine lock, looks at the on-disk latch while it holds the lock, and keeps the lock for the whole
body. It refuses (yields a sentence, the caller prints it and sends nothing) when another process holds the lock or a latch is set. It
writes and clears no latch record: the way out of a latch is a person in the guard window.

The same commands must leave a latch when they are stopped half way: ``stop_signals_raise`` turns a closed Terminal (SIGHUP, unless
it was already ignored) and SIGTERM into ``TerminalClosed``, which is caught where Ctrl-C is, and ``signals_held`` keeps a stop from cutting a latch write short.
"""

from __future__ import annotations

import contextlib
import signal
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from threeds_mcp.guardapp import words
from threeds_mcp.server import latchfiles
from threeds_mcp.server.machinelock import MachineLock

HELD_TEXT = "another session holds the console; ask it to run n3ds_release. Nothing was sent."


class TerminalClosed(KeyboardInterrupt):
    """A closed Terminal (SIGHUP) or a stop request (SIGTERM), raised where Ctrl-C would be."""


def _raise_closed(signum: int, _frame: object) -> None:
    raise TerminalClosed(signal.Signals(signum).name)


@contextmanager
def _handling(signals: tuple[signal.Signals, ...], handler: Callable[..., Any] | signal.Handlers) -> Iterator[None]:
    """``handler`` for ``signals`` inside the block, the old ones back after it, also when it raises. Outside the main thread
    Python allows no handler to be set, so nothing changes there."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    old = {sig: signal.signal(sig, handler) for sig in signals}
    try:
        yield
    finally:
        for sig, before in old.items():
            signal.signal(sig, signal.SIG_DFL if before is None else before)  # None: not set by Python


def stop_signals_raise() -> contextlib.AbstractContextManager[None]:
    """Inside the block SIGHUP and SIGTERM raise ``TerminalClosed`` instead of killing the process (main thread only). A SIGHUP that
    is ignored at entry (a run started with ``nohup``) stays ignored: that run is meant to outlive its Terminal."""
    hangup_ignored = signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    return _handling((signal.SIGTERM,) if hangup_ignored else (signal.SIGHUP, signal.SIGTERM), _raise_closed)


def signals_held() -> contextlib.AbstractContextManager[None]:
    """Inside the block Ctrl-C, SIGHUP and SIGTERM are ignored (main thread only): for the write of a latch record."""
    return _handling((signal.SIGINT, signal.SIGHUP, signal.SIGTERM), signal.SIG_IGN)


def latched_text(reason: str) -> str:
    """The sentence for a set latch."""
    return (f"the server is locked after an unclear answer ({reason}). Look at the console first; then a person unlocks: "
            f"{words.UNLOCK} (c, then y). Nothing was sent.")


def _unusable_text(exc: OSError) -> str:
    return f"the console's lock or latch file could not be used ({exc.__class__.__name__}). Nothing was sent."


@contextmanager
def console_hold(directory: Path, held: MachineLock | None = None) -> Iterator[str | None]:
    """Yield None while this process holds the console's lock and no latch is set; else yield the sentence to print.

    ``held`` is a lock the caller already holds (the joined update run takes the lock itself): it is used as it is, looked at the latch
    under, and left held. A second ``MachineLock`` in the same process would be refused by its own caller. Without ``held`` the lock is
    taken here and always released in the ``finally``, also after an error or Ctrl-C.
    """
    lock = held if held is not None and held.held else MachineLock(directory)
    owned = not lock.held
    refusal: str | None = None
    try:
        if owned and lock.acquire() is not None:
            refusal = HELD_TEXT
        else:
            reason = latchfiles.read_latch(directory)
            refusal = None if reason is None else latched_text(reason)
    except OSError as exc:  # never go on without the lock and a look at the latch
        refusal = _unusable_text(exc)
    if refusal is not None:
        if owned:
            lock.release()
        yield refusal
        return
    try:
        yield None
    finally:
        if owned:
            lock.release()
