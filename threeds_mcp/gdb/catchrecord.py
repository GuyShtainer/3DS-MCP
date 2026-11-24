"""The catch record: a durable file that outlives a killed server (KIT-PLAN R1.13, review B1).

Every loss path of a catch session runs inside the server process. A ``kill -9``, an out-of-memory end or the Mac going down
runs none of them, so the next server would start with no latch while the console holds an app stopped under the debugger.
The session therefore keeps ``<state>/catch-live-<console id>.json`` on the pattern of the guard's pending latch
(``latchfiles.write_pending``): written to a temp file, ``fsync``, renamed.

* ``write`` makes it, in the handover step before the session is built; a failure (``CatchRecordError``) means no session.
* ``update`` rewrites it on each stop, continue and ``Z`` set or cleared.
* ``remove`` runs only on a clean end (a checked ``D``, a ``vKill`` proven by ``osdata``, a loss whose latch is written or
  whose resume proof showed the app moved), never before.
* ``stale_at_start`` lists the records whose server pid is dead, or alive but not holding the machine lock (a reused pid): the server latches from each one before it serves a tool.

The file holds the console id, the server's pid, the caught pid on the console, the state, whether any ``Z`` is set and the
link-armed bits the arming object owes a DISARM for. It holds no address, no name of an app and no raw byte (R7).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from threeds_mcp.config import state_dir
from threeds_mcp.server.latchfiles import check_console_id

PREFIX = "catch-live-"
SUFFIX = ".json"
STATES = ("running", "stopped")
State = Literal["running", "stopped"]


class CatchRecordError(OSError):
    """The record could not be written: no catch session may start."""


@dataclass(frozen=True)
class CatchRecord:
    console_id: str
    server_pid: int
    caught_pid: int
    state: State
    any_z: bool = False
    armed_bits: int = 0
    wall: float = 0.0

    @property
    def stopped_like(self) -> bool:
        """A stopped app, or any ``Z`` set, is the ``catch_lost_stopped`` case; a plain running app is ``catch_lost``."""
        return self.state == "stopped" or self.any_z


def record_path(console_id: str, directory: Path | None = None) -> Path:
    return (directory or state_dir()) / f"{PREFIX}{check_console_id(console_id)}{SUFFIX}"


def write(
    console_id: str,
    caught_pid: int,
    state: State,
    *,
    any_z: bool = False,
    armed_bits: int = 0,
    directory: Path | None = None,
    server_pid: int | None = None,
) -> CatchRecord:
    """Write the record atomically (temp file, ``fsync``, rename). ``CatchRecordError`` when any step fails."""
    if state not in STATES:
        raise ValueError(f"unknown catch state {state!r}")
    record = CatchRecord(check_console_id(console_id), os.getpid() if server_pid is None else server_pid,
                         caught_pid, state, any_z, armed_bits, time.time())
    path = record_path(console_id, directory)
    temp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(temp, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(asdict(record)))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except OSError as exc:
        raise CatchRecordError(f"the catch record could not be written: {type(exc).__name__}") from exc
    return record


def update(
    console_id: str,
    *,
    state: State | None = None,
    any_z: bool | None = None,
    armed_bits: int | None = None,
    directory: Path | None = None,
) -> CatchRecord:
    """Rewrite the record with some fields changed (the caught pid and the server pid stay). ``CatchRecordError`` when it
    is missing or cannot be written."""
    current = read(console_id, directory)
    if current is None:
        raise CatchRecordError("the catch record is missing")
    return write(
        console_id,
        current.caught_pid,
        current.state if state is None else state,
        any_z=current.any_z if any_z is None else any_z,
        armed_bits=current.armed_bits if armed_bits is None else armed_bits,
        directory=directory,
        server_pid=current.server_pid,
    )


def remove(console_id: str, directory: Path | None = None) -> None:
    """Delete the record (a clean end). A missing file is fine."""
    try:
        record_path(console_id, directory).unlink()
    except FileNotFoundError:
        pass


def _parse(path: Path) -> CatchRecord | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        console_id = check_console_id(str(data["console_id"]))
        state = data["state"]
        if state not in STATES:
            return None
        return CatchRecord(console_id, int(data["server_pid"]), int(data["caught_pid"]), state,
                           bool(data.get("any_z", False)), int(data.get("armed_bits", 0)), float(data.get("wall", 0.0)))
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None


def read(console_id: str, directory: Path | None = None) -> CatchRecord | None:
    """The record for ``console_id``, or None when absent or unreadable."""
    return _parse(record_path(console_id, directory))


def pid_alive(pid: int) -> bool:
    """True when process ``pid`` exists (``os.kill(pid, 0)``; a permission error means it exists)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stale_at_start(directory: Path | None = None, lock_holder_pid: int | None = None) -> list[CatchRecord]:
    """Every record whose server is gone, in file-name order. A server is gone when its pid is dead, or alive but not the process
    that holds the machine lock now (``lock_holder_pid``): after a ``kill -9`` or a reboot the pid is often reused by another
    process (S10). A record whose server is alive AND holds the lock is left alone. An unreadable record counts as stale for the console in its name, as a stopped one:
    a damaged file must latch, never be skipped."""
    base = directory or state_dir()
    found: list[CatchRecord] = []
    if not base.is_dir():
        return found
    for path in sorted(base.glob(f"{PREFIX}*{SUFFIX}")):
        record = _parse(path)
        if record is None:
            name = path.name[len(PREFIX) : -len(SUFFIX)]
            try:
                found.append(CatchRecord(check_console_id(name), 0, 0, "stopped"))
            except ValueError:
                continue
            continue
        if record.server_pid == os.getpid() or not pid_alive(record.server_pid) or record.server_pid != lock_holder_pid:
            found.append(record)
    return found
