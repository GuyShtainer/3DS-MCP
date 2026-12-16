"""Standing approval (PLAN 3.9): the pure scope rule and the log line, with no I/O beyond one append.

The guard holds the grant in memory and calls :func:`allows` for each blocked request; nothing here grants anything.
"""

from __future__ import annotations

from threeds_mcp.standing.log import ALLOWED_KEYS, StandingLog, make_line
from threeds_mcp.standing.scope import (
    ALLOWED_CLASSES,
    PinnedEntry,
    Standing,
    StandingBlock,
    allows,
)

__all__ = [
    "ALLOWED_CLASSES",
    "ALLOWED_KEYS",
    "PinnedEntry",
    "Standing",
    "StandingBlock",
    "StandingLog",
    "allows",
    "make_line",
]
