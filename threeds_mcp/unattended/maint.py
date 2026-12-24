"""``maint recover --console ID [--neutral yes|no]``: look at one latched console and say what was found (UNATTENDED-PLAN
revision 4, 3.7).

The keeper starts it. It prints one JSON line on stdout and ends; words go to stderr. It clears nothing, parks nothing and
writes no evidence: the keeper does the three, with the line in hand. No address, title id or latch text goes into the line.
"""

from __future__ import annotations

import contextlib
import json
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import TextIO

NOT_STARTED = "not_started"  # the job would not start; exit 2. Every other outcome exits 0


@dataclass
class Report:
    """The one line. ``outcome``: not_started, lock_held, none, pass, fail or cannot_run."""

    console: str = ""
    outcome: str = ""
    park: str = ""  # a key of ``park.HAND_STEPS``
    reason: str = ""
    serials: list[str] = field(default_factory=list)  # of the latches that waited when the checks began
    ledger_ids: list[str] = field(default_factory=list)
    ledger: str = "not_read"  # "not_read", "ok" or "corrupt"
    classes: list[str] = field(default_factory=list)
    checks: list[dict[str, object]] = field(default_factory=list)
    started: float = 0.0  # Mac wall seconds
    ended: float = 0.0

    def line(self) -> str:
        return json.dumps({"job": "recover", **asdict(self)})


@dataclass
class Sources:
    """What the job reads and does; a test passes its own."""

    wall: Callable[[], float] = time.time


def default_sources() -> Sources:
    return Sources()


def _run(console_id: str | None, neutral: bool | None, sources: Sources, report: Report) -> None:
    report.outcome, report.reason = NOT_STARTED, "not_built"


def recover_console(console_id: str | None, neutral: bool | None, sources: Sources) -> Report:
    """One run of the job. ``neutral`` is what the keeper saw of its neutral packet; None: it did not say."""
    report = Report(started=sources.wall())
    _run(console_id, neutral, sources, report)
    report.ended = sources.wall()
    return report


def run_command(console_id: str | None, neutral: str | None, out: TextIO) -> int:
    """The command: one line on ``out`` and nothing else (a stray print of the work goes to stderr); exit 2 when not started."""
    sources = default_sources()
    with contextlib.redirect_stdout(sys.stderr):
        report = recover_console(console_id, {"yes": True, "no": False, None: None}[neutral], sources)
    print(report.line(), file=out, flush=True)
    return 2 if report.outcome == NOT_STARTED else 0
