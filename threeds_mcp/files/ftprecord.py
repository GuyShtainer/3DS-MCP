"""The open step of an FTP job on disk, so that a killed server still latches (FULL-FTP-PLAN sections 3 and 4.3).

Written like ``threeds_mcp/gdb/catchrecord.py``. A record holds no address, no content and no secret. Stubs: lane A fills them.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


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


def write_open(directory: Path, console_id: str, step: OpenStep) -> None:
    """Put ``step`` on disk before it is begun; raises :class:`RecordError`."""
    raise NotImplementedError("FULL-FTP lane A")


def clear_open(directory: Path, console_id: str) -> None:
    """The step has settled, or its latch is written."""
    raise NotImplementedError("FULL-FTP lane A")


def stale_at_start(directory: Path, holder_pid: int | None) -> list[OpenStep]:
    """The steps whose server is dead, or alive but not the holder of the machine lock."""
    raise NotImplementedError("FULL-FTP lane A")
