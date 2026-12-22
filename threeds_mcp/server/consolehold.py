"""One guard for the commands that write to a console from the command line (``rosalina update``, ``rosalina remove``,
``grants revoke``, and the launch rows of the probe).

``console_hold`` takes the console's machine lock, looks at the on-disk latch while it holds the lock, and keeps the lock for the whole
body. It refuses (yields a sentence, the caller prints it and sends nothing) when another process holds the lock or a latch is set. It
writes and clears no latch record: the way out of a latch is a person in the guard window.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from threeds_mcp.server import latchfiles
from threeds_mcp.server.machinelock import MachineLock

HELD_TEXT = "another session holds the console; ask it to run n3ds_release. Nothing was sent."


def latched_text(reason: str) -> str:
    """The sentence for a set latch."""
    return (f"the server is locked after an unclear answer ({reason}). Look at the console first; then a person clears it in the "
            f"guard window with c, then y. Nothing was sent.")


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
