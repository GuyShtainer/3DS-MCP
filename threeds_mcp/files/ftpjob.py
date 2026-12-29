"""Copies over FTP as background jobs: any size, whole folders, both ways (FULL-FTP-PLAN sections 3 and 4).

The jobs fit ``TreeJobs`` as ``TreeJob`` does. Every rule comes in as a call in :class:`JobRules`; this module imports no
policy, no gate and no route. Stubs: lane A fills them.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from threeds_mcp.files.ftpconn import FtpConn, Result
from threeds_mcp.files.treejob import TreePlan


@dataclass(frozen=True)
class JobRules:
    """What the job may do, given by the tools. A text answer is a refusal (or the latch's reason); None allows."""

    open: Callable[[], Result[FtpConn]]
    prove: Callable[[FtpConn], str | None]
    tag: Callable[[FtpConn], str | None]
    may_copy: Callable[[str, str], str | None]  # folder, name
    may_change: Callable[[str, str, bool], str | None]  # op, path, exists
    is_save: Callable[[str], bool]
    pushing: Callable[[], bool]
    latched: Callable[[], str | None]
    on_unknown: Callable[[str], None]


class _FtpJob:
    """What ``TreeJobs`` and the status tool need from a job."""

    in_flight = ""
    latching = False

    @property
    def active(self) -> bool:
        raise NotImplementedError("FULL-FTP lane A")

    def cancel(self) -> None:
        raise NotImplementedError("FULL-FTP lane A")

    def snapshot(self) -> dict[str, Any]:
        raise NotImplementedError("FULL-FTP lane A")

    def run(self) -> None:
        raise NotImplementedError("FULL-FTP lane A")


class FtpGetJob(_FtpJob):
    """One file or one folder from the card to ``target`` on the Mac."""

    def __init__(self, job_id: str, console_id: str, path: str, target: Path, rules: JobRules, *, records: Path,
                 check_target: Callable[[Sequence[Path]], str | None], on_end: Callable[[], None] | None = None) -> None:
        raise NotImplementedError("FULL-FTP lane A")


class FtpPutJob(_FtpJob):
    """``plan`` from the Mac into ``sd_folder`` on the card."""

    def __init__(self, job_id: str, console_id: str, plan: TreePlan, sd_folder: str, rules: JobRules, *, records: Path,
                 replace: str, verify: str, first_line: str, on_end: Callable[[], None] | None = None) -> None:
        raise NotImplementedError("FULL-FTP lane A")
