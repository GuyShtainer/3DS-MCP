"""``3ds-mcp guard --unattended``: the keeper under its life lock (UNATTENDED-PLAN 3.1, 3.2)."""

from __future__ import annotations

from pathlib import Path

from threeds_mcp.guard import EXIT_ALREADY_RUNNING
from threeds_mcp.unattended import keeper, windowlock
from threeds_mcp.unattended.refused import note_refusal

KEEPER_LOCK = "keeper.lock"  # beside the guard socket, held for the keeper's whole life


def keeper_lock(sock_path: Path) -> Path:
    """The keeper's lock file beside the guard socket at ``sock_path``."""
    return Path(sock_path).with_name(KEEPER_LOCK)


def run_unattended(sock_path: Path) -> int:
    """Run the keeper with ``keeper.lock`` held, so two starts at one instant cannot both claim a stale socket. Returns
    ``run_keeper``'s exit code; 3 when another keeper holds the lock; 1 when the lock cannot be made."""
    try:
        Path(sock_path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = windowlock.take(keeper_lock(sock_path))
    except BlockingIOError:
        note_refusal("already_running", "not started: another keeper holds keeper.lock. Nothing was sent.", log=keeper.log)
        return EXIT_ALREADY_RUNNING
    except OSError as exc:
        keeper.log(f"not started: keeper.lock cannot be taken (error {exc.errno}). Nothing was sent.")
        return keeper.EXIT_TICK_FAILED
    try:
        return keeper.run_keeper(sock_path)  # no parts: the keeper's own defaults are the whole set
    finally:
        windowlock.release(fd)
