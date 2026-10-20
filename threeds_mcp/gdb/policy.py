"""What the GDB client may attach to (PLAN 3.5): manifest processes only, never a system one.

The denylist is a SECOND check, refused before any packet is sent. ``osdata`` gives only a pid and
an 8-character name, so the name is all there is to compare.
"""

from __future__ import annotations

NEVER_ATTACH: frozenset[str] = frozenset(
    "fs pm sm am loader pxi nwm hid rosalina ns socket gsp dsp ptm cfg menu errdisp ac http ssl".split()
)


def normalise(name: str) -> str:
    """A process name as compared: stripped of blanks and NULs, lower case."""
    return name.strip().strip("\0").strip().lower()


def is_denied(name: str) -> bool:
    """True when ``name`` is on the never-attach list (case-insensitive, exact)."""
    return normalise(name) in NEVER_ATTACH
