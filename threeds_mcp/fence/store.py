"""The fence log and the consumed-ids file (stdlib only; shared by the hook and the server).

``fence.log`` is JSON lines, one per hook decision. ``fence.consumed`` holds the ids of allow
records a server call already used, one per line. Both live in the state directory (0600) and
every read or write happens under one ``flock`` on ``fence.lock``, so concurrent hooks and a
reading server never see a torn line.

Clock choice (PLAN 3.2 asks for the 5 s window): the hook and the server are different
processes on the same host, so ``time.monotonic()`` is comparable between them (CLOCK_MONOTONIC
on Linux, mach_absolute_time on macOS: system-wide, one boot). Wall time can jump (NTP, DST is
not an issue for epoch seconds, but a step is), so it is the secondary check only: a record
passes when its monotonic age is in [-0.5, window] s AND its wall age is in [-5, window + 25] s. The wall
check catches a record left by an earlier boot, whose monotonic stamp would otherwise be
meaningless.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import secrets
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

LOG_NAME = "fence.log"
CONSUMED_NAME = "fence.consumed"
LOCK_NAME = "fence.lock"

WINDOW_S = 5.0
# A call that carries a tool-use id matches only the record with exactly that id, and the hook runs
# BEFORE the permission prompt, so the record may wait there while the user decides.
ID_WINDOW_S = 300.0
MONO_SKEW_S = 0.5
WALL_AHEAD_S = 5.0
WALL_SLACK_S = 25.0
LOCK_DEADLINE_S = 2.0
LOCK_POLL_S = 0.01

MAX_LOG_BYTES = 256 * 1024
TAIL_BYTES = 1024 * 1024
KEEP_LOG_LINES = 200
MAX_CONSUMED_LINES = 2000
KEEP_CONSUMED_LINES = 1000
MAX_FIELD_CHARS = 200
MAX_KEYS = 50
UNSAFE_MODE = 0o022  # group- or world-writable


class LockTimeout(OSError):
    """``fence.lock`` stayed held past the deadline."""


def new_record_id() -> str:
    """Return a random record id."""
    return secrets.token_hex(8)


def clip(text: str) -> str:
    """Cut a hostile string to ``MAX_FIELD_CHARS``."""
    return text[:MAX_FIELD_CHARS]


@contextlib.contextmanager
def locked(state: Path, deadline_s: float = LOCK_DEADLINE_S) -> Iterator[None]:
    """Hold the fence lock (creating the state dir 0700 and the lock file 0600 when missing).

    Raises ``LockTimeout`` when another process holds it for longer than ``deadline_s``.
    """
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(state / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        give_up = time.monotonic() + deadline_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= give_up:
                    raise LockTimeout("fence lock busy") from None
                time.sleep(LOCK_POLL_S)
        yield
    finally:
        os.close(fd)  # closing releases the flock


def _read_tail(fd: int) -> list[str]:
    """Return the lines of the last ``TAIL_BYTES`` of ``fd``, starting at a line boundary."""
    size = os.fstat(fd).st_size
    start = max(0, size - TAIL_BYTES)
    os.lseek(fd, start, os.SEEK_SET)
    data = b""
    while len(data) < size - start:
        chunk = os.read(fd, size - start - len(data))
        if not chunk:
            break
        data += chunk
    lines = data.decode("utf-8", "replace").splitlines()
    return lines[1:] if start > 0 and lines else lines


def _read_lines(path: Path) -> list[str]:
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return []
    try:
        return _read_tail(fd)
    finally:
        os.close(fd)


def _rewrite(path: Path, lines: list[str]) -> None:
    """Replace ``path`` atomically: temp file in the same directory, fsync, ``os.replace``."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("".join(line + "\n" for line in lines))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def append_log(state: Path, entry: dict[str, Any]) -> None:
    """Append one decision line (0600, under the lock); trim the log when it grows past the cap."""
    line = json.dumps(entry, separators=(",", ":"), allow_nan=False)
    with locked(state):
        path = state / LOG_NAME
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
            size = os.fstat(fd).st_size
        finally:
            os.close(fd)
        if size > MAX_LOG_BYTES:
            _rewrite(path, _read_lines(path)[-KEEP_LOG_LINES:])


def fresh(entry: dict[str, Any], now_mono: float, now_wall: float, window_s: float = WINDOW_S) -> bool:
    """True when ``entry``'s stamps put it inside ``window_s`` (see the module docstring)."""
    mono, wall = entry.get("mono"), entry.get("wall")
    if not isinstance(mono, (int, float)) or not isinstance(wall, (int, float)):
        return False
    mono_age, wall_age = now_mono - float(mono), now_wall - float(wall)
    return -MONO_SKEW_S <= mono_age <= window_s and -WALL_AHEAD_S <= wall_age <= window_s + WALL_SLACK_S


def name_matches(recorded: Any, tool: str) -> bool:
    """True when the hook's full tool name ``recorded`` is ``tool`` or ``mcp__<server>__<tool>``.

    ``tool`` must be the whole last segment: ``mcp__x__n3ds_press_extra`` is not ``n3ds_press``.
    """
    if not isinstance(recorded, str):
        return False
    return recorded == tool or re.fullmatch(r"mcp__[^\s]+__" + re.escape(tool), recorded) is not None


def _unsafe(info: os.stat_result) -> str:
    if info.st_uid != os.geteuid():
        return "not owned by this user"
    if info.st_mode & UNSAFE_MODE:
        return "writable by group or others"
    return ""


def _read_trusted(path: Path, what: str) -> tuple[list[str], str]:
    """Read ``path``'s tail through one fd after checking owner and mode on that same fd."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return [], ""
    try:
        bad = _unsafe(os.fstat(fd))
        if bad:
            return [], f"the {what} is {bad}"
        return _read_tail(fd), ""
    finally:
        os.close(fd)


def take_allow(state: Path, tool: str, tool_use_id: str | None) -> tuple[bool, str]:
    """Find, consume and report an allow record for ``tool``; ``(False, reason)`` when none fits.

    ``tool`` is the bare spec name (``n3ds_press``); the record holds the full MCP name.
    With a ``tool_use_id`` only a record with exactly that id matches (valid ``ID_WINDOW_S``);
    without one, the oldest record fresh within ``WINDOW_S`` matches by name. Every reason names
    the state directory. A missing log, or a log or consumed file not owned by this user or
    writable by group or others, is a refusal.
    """
    where = f" (state dir {state})"
    window = ID_WINDOW_S if tool_use_id is not None else WINDOW_S
    now_mono, now_wall = time.monotonic(), time.time()
    try:
        with locked(state):
            log_lines, bad = _read_trusted(state / LOG_NAME, "fence log")
            if bad:
                return False, bad + where
            if not log_lines:
                return False, "no fence log (the hook has not run)" + where
            consumed_lines, bad = _read_trusted(state / CONSUMED_NAME, "consumed-ids file")
            if bad:
                return False, bad + where
            consumed = set(consumed_lines)
            chosen: str | None = None
            for raw in log_lines:
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(entry, dict) or entry.get("decision") != "allow":
                    continue
                rid = entry.get("id")
                if not isinstance(rid, str) or rid in consumed or not name_matches(entry.get("tool"), tool):
                    continue
                if tool_use_id is not None and entry.get("tool_use_id") != tool_use_id:
                    continue
                if fresh(entry, now_mono, now_wall, window):
                    chosen = rid
                    break
            if chosen is None:
                return False, "no unconsumed allow record for this call" + where
            _append_consumed(state, chosen)
    except LockTimeout:
        return False, "fence lock busy (gave up after 2 s)" + where
    except OSError as exc:
        return False, f"fence log unreadable ({type(exc).__name__})" + where
    return True, ""


def _append_consumed(state: Path, rid: str) -> None:
    path = state / CONSUMED_NAME
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (rid + "\n").encode("ascii"))
    finally:
        os.close(fd)
    lines = _read_lines(path)
    if len(lines) > MAX_CONSUMED_LINES:
        with contextlib.suppress(OSError):  # the id is already stored; a failed trim keeps the old file whole
            _rewrite(path, lines[-KEEP_CONSUMED_LINES:])
