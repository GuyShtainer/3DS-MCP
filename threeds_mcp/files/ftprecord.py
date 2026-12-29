"""What an FTP job keeps on disk, so that a killed server still latches and a paused job can go on (FULL-FTP-PLAN 3 and 4.3).

Written like ``threeds_mcp/gdb/catchrecord.py``: a temporary file, ``fsync``, rename; the folder is 0700 and each file 0600.
Two files per console, in the folder the caller gives (the console's state folder):

- the **open step** (``ftp-open-<id>.json``): a ``STOR`` or a rename that was begun and has not settled;
- the **done list** (``ftp-done-<id>.json``): a job's words and its finished files.

A record holds no address, no content and no secret, but it names paths: it stays on the Mac, is never logged and is never
quoted in a reply.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from threeds_mcp.server.latchfiles import FTP_OPEN_PREFIX as OPEN_PREFIX, check_console_id

DONE_PREFIX = "ftp-done-"
SUFFIX = ".json"


class RecordError(OSError):
    """The record could not be written: the step is not begun."""


@dataclass(frozen=True)
class OpenStep:
    """One changing step that was begun: ``op`` on ``path`` (and ``temp``, the job's temporary name, when there is one)."""

    console_id: str
    pid: int
    job_id: str
    op: str
    path: str
    temp: str = ""


@dataclass(frozen=True)
class DoneList:
    """A job's ``words`` (the arguments that make it the same job again) and its finished ``files``, keyed by path. ``temps``
    are temporary names an upload made on the card and has not yet renamed, written before each file is made."""

    words: dict[str, str]
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    temps: list[str] = field(default_factory=list)


def _record(directory: Path, prefix: str, console_id: str) -> Path:
    return directory / f"{prefix}{check_console_id(console_id)}{SUFFIX}"


def _write(path: Path, body: dict[str, Any]) -> None:
    temp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)  # an older temporary file keeps its mode otherwise
            handle.write(json.dumps(body))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except OSError as exc:
        raise RecordError(f"the FTP job's record could not be written: {type(exc).__name__}") from exc


def write_open(directory: Path, console_id: str, step: OpenStep) -> None:
    """Put ``step`` on disk before it is begun; raises :class:`RecordError`."""
    _write(_record(directory, OPEN_PREFIX, console_id), asdict(step))


def clear_open(directory: Path, console_id: str) -> None:
    """The step has settled, or its latch is written. A missing record is fine."""
    _record(directory, OPEN_PREFIX, console_id).unlink(missing_ok=True)


def write_report(path: Path, body: dict[str, Any]) -> None:
    """A job's report: the same private, whole-or-nothing write as the records."""
    _write(path, body)


def put_recorder(directory: Path, console_id: str, job_id: str = "put") -> Callable[[str, str, str], None]:
    """``PutEnv.record`` for one console: ``(op, path, temp)`` is written, ``("", "", "")`` removes the record."""

    def record(op: str, path: str, temp: str) -> None:
        if op:
            write_open(directory, console_id, OpenStep(console_id, os.getpid(), job_id, op, path, temp))
        else:
            clear_open(directory, console_id)

    return record


def write_done(directory: Path, console_id: str, done: DoneList) -> None:
    """Keep the done list; raises :class:`RecordError`."""
    _write(_record(directory, DONE_PREFIX, console_id), asdict(done))


def read_done(directory: Path, console_id: str) -> DoneList | None:
    """The done list of ``console_id``, or None when there is none or it cannot be read (then nothing counts as done)."""
    try:
        data = json.loads(_record(directory, DONE_PREFIX, console_id).read_text(encoding="utf-8"))
        return DoneList(dict(data["words"]), dict(data["files"]), list(data.get("temps", [])))
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None


def drop_done(directory: Path, console_id: str) -> None:
    """The job is done: its list is not needed any more."""
    _record(directory, DONE_PREFIX, console_id).unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stale_at_start(directory: Path, holder_pid: int | None) -> list[OpenStep]:
    """The steps whose server is dead, or alive but not the holder of the machine lock, in file-name order.

    A record with our own pid is from an earlier process too. A record that cannot be read counts as stale for the console
    in its name, with ``op="unknown"``: a damaged file must latch, never be skipped.
    """
    found: list[OpenStep] = []
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob(f"{OPEN_PREFIX}*{SUFFIX}")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            step = OpenStep(check_console_id(str(data["console_id"])), int(data["pid"]), str(data["job_id"]), str(data["op"]),
                            str(data["path"]), str(data.get("temp", "")))
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            try:
                console_id = check_console_id(path.name[len(OPEN_PREFIX) : -len(SUFFIX)])
            except ValueError:
                continue
            found.append(OpenStep(console_id, 0, "", "unknown", ""))
            continue
        if step.pid == os.getpid() or step.pid != holder_pid or not _pid_alive(step.pid):
            found.append(step)
    return found
