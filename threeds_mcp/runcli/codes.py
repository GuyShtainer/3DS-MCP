"""Data for ``3ds-mcp run`` (B4 plan section 5): the five verdicts and one recipe's outcome. Data only, no logic."""

from __future__ import annotations

import enum
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


class Verdict(enum.Enum):
    """How one recipe ended in a batch."""

    PASS = "PASS"
    FAIL = "FAIL"
    UNPROVEN = "UNPROVEN"
    UNKNOWN = "UNKNOWN"
    NOT_RUN = "NOT_RUN"


UNACCEPTED_TEXT = "manifest not accepted"


@dataclass(frozen=True)
class Outcome:
    """One recipe's result. ``label`` and ``run_public`` are the only names that may reach an output file;
    ``run_private`` and ``key`` stay in the private batch index. ``step`` is -1 when no step is named, ``cause`` is a
    short word (``emulator``, ``lease``, ...) for NOT_RUN, ``build`` is cut to 12 characters by the scrubber, and
    ``skipped`` holds the step ids an emulator run skipped. ``reason`` is always a ``Reason`` code (or empty); free text
    from a recipe summary goes in ``detail``, which the scrubber keeps for repo recipes only."""

    key: str
    label: str
    source: str
    verdict: Verdict
    reason: str = ""
    step: int = -1
    cause: str = ""
    seconds: float = 0.0
    run_public: str = ""
    run_private: str = ""
    build: str = ""
    skipped: tuple[str, ...] = ()
    diff: Mapping[str, Any] | None = None
    detail: str = ""
    unaccepted: bool = False  # emulator only: the run used a manifest nobody accepted
