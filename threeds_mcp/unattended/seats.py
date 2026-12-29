"""Which chats use the consoles (docs/rosalina-mcp/TOGGLES-PLAN.md, sections 1 and 5). One chat is one server process.

``config.state_dir()/seats/<chat>.json`` is flocked by the chat's server for as long as it has its seat, so a seat
counts only while it is held and a reused pid cannot fake one. ``seats/wait-<console>-<chat>.json`` says that a chat waits
for a console. A console lock held by a process with no seat, whose record has no ``"seats"`` word, is a server from
before this: it counts as one. No ``mcp`` import.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.config import CONSOLE_ID_PATTERN, ONE_CONSOLE_ID, console_state_dir, state_dir
from threeds_mcp.unattended.positions import pid_alive, read_object, replace_file

SEATS_DIR = "seats"
LOCK_FILE = "seats.lock"  # in state_dir(), held while one chat looks and takes
CONSOLE_LOCK = "console.lock"  # server/machinelock.py LOCK_FILE
TAKE_S = 0.5
FRESH_S = 300.0  # a waiting mark counts this long after its chat's last call

_CHAT = secrets.token_hex(4)
_OPENED = time.time()
_held: tuple[int, dict[str, Any]] | None = None  # the flocked descriptor of this process's seat, and what it holds


def chat_id() -> str:
    """This chat: 8 hex digits, the same for the life of the process."""
    return _CHAT


def opened() -> float:
    """When this chat's process started (seconds since the epoch)."""
    return _OPENED


def _folder() -> Path:
    return state_dir() / SEATS_DIR


def _write(seat: dict[str, Any]) -> None:
    """Replace this process's seat file by one that is locked before anybody can see it."""
    global _held
    folder = _folder()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=folder)
    try:
        os.write(fd, json.dumps(seat).encode())
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.replace(temporary, folder / f"{_CHAT}.json")
    except OSError:
        os.close(fd)
        Path(temporary).unlink(missing_ok=True)
        raise
    if _held is not None:
        os.close(_held[0])
    _held = (fd, seat)


def _held_elsewhere(path: Path) -> bool:
    """True while some process holds the flock of the file that is now at ``path``."""
    while True:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if os.fstat(fd).st_ino == os.stat(path).st_ino:
                return False
        except BlockingIOError:
            return True
        except OSError:
            return False
        finally:
            os.close(fd)
        # its owner replaced the file between the open and the lock: look at the new one


def _held_seats() -> list[dict[str, Any]]:
    found = []
    for path in _folder().glob("*.json"):
        if path.name.startswith("wait-") or not _held_elsewhere(path):
            continue
        try:
            seat = read_object(path)
        except (OSError, ValueError, RecursionError):
            continue
        if seat is not None and seat.get("chat") == path.stem and isinstance(seat.get("since"), int | float):
            found.append(seat)
    return found


def _old_servers(seated: set[int]) -> list[dict[str, Any]]:
    """One entry per process that holds a console lock, has no seat and does not know about seats."""
    found: dict[int, dict[str, Any]] = {}
    folders = [(ONE_CONSOLE_ID, console_state_dir(ONE_CONSOLE_ID))]
    folders += [(path.name, path) for path in (state_dir() / "consoles").glob("*")
                if path.name != ONE_CONSOLE_ID and CONSOLE_ID_PATTERN.fullmatch(path.name)]
    for console, folder in folders:
        lock = folder / CONSOLE_LOCK
        try:
            record = read_object(lock)
        except (OSError, ValueError, RecursionError):
            continue
        if record is None or "seats" in record:
            continue
        pid, since = record.get("pid"), record.get("since_wall")
        if type(pid) is not int or pid in seated or pid == os.getpid() or not isinstance(since, int | float):
            continue
        if not pid_alive(pid) or not _held_elsewhere(lock):  # the flock is probed only for such a record
            continue
        entry = found.setdefault(pid, {"v": 1, "chat": "", "pid": pid, "opened": since, "since": since, "last": since,
                                       "consoles": [], "open": "", "old": True})
        entry["consoles"].append(console)
    return list(found.values())


def seats() -> list[dict[str, Any]]:
    """The seats that count, the first comer first: each as its file holds it. A server from before the update has ``chat``
    "" and ``"old": True``."""
    held = _held_seats()
    return sorted(held + _old_servers({seat.get("pid") for seat in held}), key=lambda s: (s["since"], s["chat"]))


def _remove_dead_seats() -> None:
    for path in _folder().glob("*.json"):
        if not path.name.startswith("wait-") and not _held_elsewhere(path):
            path.unlink(missing_ok=True)


async def take(limit: int) -> str:
    """Take this chat's seat, or keep it and mark it used now. Returns "" or ``limit``: ``limit`` chats (0: any number) that
    came first have the seats, or ``seats.lock`` was not free within ``TAKE_S``. A chat refused after the limit was lowered
    keeps its seat and its place. Raises ``OSError`` when a file cannot be written."""
    _folder().mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = os.open(state_dir() / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + TAKE_S
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return "limit"
                await anyio.sleep(0.01)
        if _held is None:
            _remove_dead_seats()
        others = [seat for seat in seats() if seat["chat"] != _CHAT]
        now = time.time()
        if _held is None:
            if limit and len(others) >= limit:
                return "limit"
            _write({"v": 1, "chat": _CHAT, "pid": os.getpid(), "opened": _OPENED, "since": now, "last": now,
                    "consoles": [], "open": ""})
            return ""
        mine = _held[1]
        if limit and sum((s["since"], s["chat"]) < (mine["since"], _CHAT) for s in others) >= limit:
            return "limit"
        _write({**mine, "last": now})
        return ""
    finally:
        os.close(lock)


def note(consoles: Iterable[str] | None = None, running: str | None = None) -> None:
    """Keep in this chat's seat which consoles it holds and what still runs (the file's ``open``, "" for nothing). None
    leaves a value as it is. Nothing without a seat."""
    if _held is None:
        return
    seat = dict(_held[1])
    if consoles is not None:
        seat["consoles"] = sorted(consoles)
    if running is not None:
        seat["open"] = running
    if seat != _held[1]:
        _write(seat)


def leave() -> None:
    """Give up this chat's seat and its waiting marks. Nothing when it has none."""
    global _held
    for path in _folder().glob(f"wait-*-{_CHAT}.json"):
        path.unlink(missing_ok=True)
    if _held is None:
        return
    (_folder() / f"{_CHAT}.json").unlink(missing_ok=True)
    os.close(_held[0])
    _held = None


# ------------------------------------------------------------------------------------------------ waiting marks
def _mark_path(console: str, chat: str) -> Path:
    return _folder() / f"wait-{console}-{chat}.json"


def _fresh(mark: dict[str, Any] | None, console: str, now: float) -> bool:
    return (mark is not None and mark.get("console") == console and type(mark.get("pid")) is int
            and isinstance(mark.get("chat"), str) and isinstance(mark.get("first"), int | float)
            and isinstance(mark.get("last"), int | float) and now - mark["last"] <= FRESH_S and pid_alive(mark["pid"]))


def _read_mark(path: Path) -> dict[str, Any] | None:
    try:
        return read_object(path)
    except (OSError, ValueError, RecursionError):
        return None


def wait_mark(console: str) -> None:
    """Say that this chat waits for ``console``, or that it still does: a fresh mark keeps its ``first`` time."""
    now = time.time()
    path = _mark_path(console, _CHAT)
    before = _read_mark(path)
    first = before["first"] if _fresh(before, console, now) else now
    replace_file(path, {"v": 1, "chat": _CHAT, "opened": _OPENED, "pid": os.getpid(), "console": console,
                        "first": first, "last": now})


def clear_mark(console: str) -> None:
    """This chat no longer waits for ``console``."""
    _mark_path(console, _CHAT).unlink(missing_ok=True)


def next_waiting(console: str) -> dict[str, Any] | None:
    """The oldest fresh waiting mark of ``console`` (this chat's own too: compare ``chat`` with ``chat_id()``), or None.
    Marks that are no longer fresh are removed."""
    now = time.time()
    found = []
    for path in _folder().glob(f"wait-{console}-*.json"):
        mark = _read_mark(path)
        if _fresh(mark, console, now):
            found.append(mark)
        else:
            path.unlink(missing_ok=True)
    return min(found, key=lambda m: (m["first"], m["chat"]), default=None)
