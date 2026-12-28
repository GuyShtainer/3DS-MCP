"""The park file: a console that needs a person's hands (or a pause) says why and what to do (UNATTENDED-PLAN §4.3).

One ``parked.json`` (0600) in that console's own folder. The caller passes the folder in (``console_state_dir(id)``).
Only "no such file" means not parked; anything that cannot be read safely counts as parked. Who reads and then writes or
removes the file does it under ``park_lock``.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import fcntl
import json
import os
import secrets
import stat
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

PARK_FILE = "parked.json"
SCHEMA = 1
MAX_BYTES = 65536
MAX_DETAIL = 2000
MAX_SINCE = 1e11  # seconds since the epoch; a later value is not a time this file can have been written at
PARK_LOCK_WAIT_S = 2.0  # the keeper's main loop takes this lock: it must reach its stop signal
PARK_LOCK_STEP_S = 0.05

HAND_STEPS: dict[str, str] = {
    "app_open": (
        "An app is open and the Mac cannot close it: press HOME, tap Close. If HOME does nothing, hold POWER until "
        "the console turns off, then turn it on."
    ),
    "debugger_stopped": (
        "Hold POWER until the console turns off, then turn it on. If it is still parked 15 minutes later, do it once more."
    ),
    # A module that waits for A does not start its link, so it looks silent too (plan §4.2). A on a running link turns it
    # off, so both steps name the button the page shows before they ask for one.
    "console_silent": (
        "The console does not answer: check that it is on, charging, and that wireless is on in the HOME menu. If it "
        "is on and wireless works: open the Rosalina menu, choose MCP. If the page says A: start the link or A: turn "
        "on, press A. If it says A: turn off, press B. If it is frozen, hold POWER, then turn it on."
    ),
    "boot_paused": (
        "Open the Rosalina menu, choose MCP. If the page says A: start the link or A: turn on, press A. If it says "
        "A: turn off, press B."
    ),
    "recover_failed": (
        "The check failed 6 times: hold POWER until the console turns off, then turn it on. It checks again by itself."
    ),
    "recover_cap": "Paused until midnight. Nothing to do.",
    "latched_wait": "A result is unclear: look at the console, then on the Mac unlock in the guard app, or press c in the window of 3ds-mcp guard.",
    "module_update_open": "In Terminal, run: 3ds-mcp rosalina update --settle",
    "park_file_unreadable": "In Terminal, run: 3ds-mcp unpark",
}

# Pauses that any other reason replaces, so "nothing to do" never hides a freeze.
REPLACEABLE = frozenset({"recover_cap", "latched_wait"})

_CHECK_OR_BOOT = frozenset({"app_open", "recover_failed", "module_update_open"})
_BOOT_ONLY = frozenset({"debugger_stopped", "boot_paused"})


@dataclass(frozen=True)
class ParkRecord:
    """Why a console is parked. ``since`` is epoch seconds; ``detail`` stays on this machine and is never shown."""

    reason: str
    since: float
    boot_count: int | None = None
    detail: str = ""
    notified: bool = False
    notify_failed: bool = False

    @property
    def hand_step(self) -> str:
        """The fixed text that says what a person has to do."""
        return HAND_STEPS[self.reason]


@contextlib.contextmanager
def park_lock(directory: Path) -> Iterator[None]:
    """An exclusive ``flock`` on the console's own folder (made first when missing); ``OSError`` when it cannot be taken,
    with ``ETIMEDOUT`` when another holder does not free it within ``PARK_LOCK_WAIT_S``.

    Held only around a read and the write that follows from it, never while a command runs. It does not nest: a second
    ``flock`` of the same folder on a new descriptor times out, also in the same process. The unknown-list locks the
    same folder for the one-console id, so never call one inside the other.
    """
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        deadline = time.monotonic() + PARK_LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise OSError(errno.ETIMEDOUT, "the park lock is held too long") from None
                time.sleep(PARK_LOCK_STEP_S)
        yield
    finally:
        os.close(fd)


def write_park(
    directory: Path,
    reason: str,
    *,
    clock: Callable[[], float] = time.time,
    boot_count: int | None = None,
    detail: str = "",
) -> ParkRecord:
    """Park the console of ``directory`` and return the park that now stands.

    An existing park is kept (the first reason wins) unless its reason is in ``REPLACEABLE`` and the new one differs.
    An unreadable file counts as a park and is left as it is (the notice replaces it). Raises ``ValueError`` for an
    unknown reason, before anything is written, and ``OSError`` when the file cannot be written or locked.
    """
    if reason not in HAND_STEPS:
        raise ValueError(f"unknown park reason: {reason!r}")
    with park_lock(directory):
        current = read_park(directory)
        if current is not None and (current.reason not in REPLACEABLE or current.reason == reason):
            return current
        record = ParkRecord(reason, float(clock()), boot_count, detail[:MAX_DETAIL])
        save_park(directory, record)
        return record


def read_park(directory: Path) -> ParkRecord | None:
    """The park of ``directory``; None only when there is no file.

    A symlink, a file that is not a private regular file of this user, bad JSON or an unknown reason reads as
    ``park_file_unreadable`` (``since`` is then the file's own time).
    """
    path = Path(directory) / PARK_FILE
    try:
        return _parse(_read_private(path))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return ParkRecord("park_file_unreadable", _file_time(path))


def save_park(directory: Path, record: ParkRecord) -> None:
    """Write ``record`` whole (temp file, fsync, rename), replacing whatever is there, a symlink included.

    Unconditional: ``write_park`` is the call that respects an existing park. Raises ``OSError``. It takes no lock
    (``read_park`` neither): it is called under ``park_lock``, and taking that again would time out.
    """
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = json.dumps({"schema": SCHEMA, **asdict(record)}, sort_keys=True).encode("utf-8")
    tmp = folder / f"{PARK_FILE}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, folder / PARK_FILE)
    finally:
        with contextlib.suppress(FileNotFoundError):  # gone already when the rename worked
            os.unlink(tmp)
    _fsync_dir(folder)


def clear_park(directory: Path, *, only: ParkRecord | None = None) -> bool:
    """Remove the park; True when it was removed. It never clears a latch. Raises ``OSError`` when it cannot.

    With ``only``, a park is removed only when its ``reason`` and ``since`` are those of ``only`` (the notice changes the
    other fields), so a park written after ``only`` was read stays.
    """
    folder = Path(directory)
    with park_lock(folder):
        if only is not None:
            current = read_park(folder)
            if current is None or (current.reason, current.since) != (only.reason, only.since):
                return False
        try:
            os.unlink(folder / PARK_FILE)
        except FileNotFoundError:
            return False
        _fsync_dir(folder)
        return True


def note_boot_count(directory: Path, record: ParkRecord, boot_count: int) -> bool:
    """Give the park that stands its first boot count; True when it was written. Only when it is still ``record`` (the same
    ``reason`` and ``since``) and has no count. Nothing else in it changes, so no second message goes out. Raises
    ``OSError``."""
    folder = Path(directory)
    with park_lock(folder):
        current = read_park(folder)
        if current is None or (current.reason, current.since) != (record.reason, record.since) or current.boot_count is not None:
            return False
        save_park(folder, replace(current, boot_count=boot_count))
        return True


def unpark_due(
    record: ParkRecord,
    *,
    boot_count: int | None = None,
    check_passed: bool = False,
    latched: bool | None = None,
    now: float | None = None,
) -> bool:
    """True when the park may be removed by itself.

    ``boot_count`` is what a login just reported, ``latched`` whether the console is latched (None: not known), ``now``
    epoch seconds (None: the present).

    Unparking never clears a latch. The boot count rises at every start of the *link*, also when a person switches MCP
    off and on at its page (``rosalina-mcp/src/glue/mcp_work.c``), so a higher count does not prove that a stopped app
    is gone; a recovery checks its own restart as well.
    """
    higher = boot_count is not None and record.boot_count is not None and boot_count > record.boot_count
    if record.reason == "recover_cap":
        today = dt.date.fromtimestamp(time.time() if now is None else now)
        return today != dt.date.fromtimestamp(record.since)
    if record.reason == "latched_wait":
        return latched is False
    if record.reason == "console_silent":
        return boot_count is not None
    if record.reason in _CHECK_OR_BOOT:
        return check_passed or higher
    if record.reason in _BOOT_ONLY:
        return higher
    return False


def status_summary(record: ParkRecord | None) -> dict[str, Any]:
    """The park as a status answer shows it (``since`` in ISO form, UTC). ``detail`` is never part of it."""
    if record is None:
        return {"parked": False, "reason": None, "since": None, "hand_step": None, "notify_failed": False}
    since = dt.datetime.fromtimestamp(record.since, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "parked": True,
        "reason": record.reason,
        "since": since,
        "hand_step": record.hand_step,
        "notify_failed": record.notify_failed,
    }


def _read_private(path: Path) -> bytes:
    """The bytes of a private regular file of this user; ``OSError``/``ValueError`` for anything else."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)  # non-blocking: a pipe must not hang the reader
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError("not a private regular file of this user")
        raw = os.read(fd, MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_BYTES:
        raise ValueError("too large")
    return raw


def _parse(raw: bytes) -> ParkRecord:
    """The record in ``raw``; ``ValueError``/``KeyError``/``TypeError`` when the shape or a value is wrong."""
    data = json.loads(raw.decode("utf-8"))
    if data["schema"] != SCHEMA or data["reason"] not in HAND_STEPS:
        raise ValueError("unknown schema or reason")
    since, boot_count = data["since"], data["boot_count"]
    if type(since) not in (int, float) or not 0 <= since < MAX_SINCE:
        raise ValueError("bad since")
    if boot_count is not None and type(boot_count) is not int:
        raise ValueError("bad boot_count")
    if type(data["detail"]) is not str or type(data["notified"]) is not bool or type(data["notify_failed"]) is not bool:
        raise ValueError("bad field")
    return ParkRecord(
        data["reason"],
        float(since),
        boot_count=boot_count,
        detail=data["detail"],
        notified=data["notified"],
        notify_failed=data["notify_failed"],
    )


def _file_time(path: Path) -> float:
    """The modification time of ``path`` itself (a link is not followed), or 0 when even that cannot be read."""
    try:
        since = os.lstat(path).st_mtime
    except OSError:
        return 0.0
    return since if 0 <= since < MAX_SINCE else 0.0


def _fsync_dir(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
