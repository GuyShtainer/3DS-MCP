"""PRIVATE: the one place that may build a script holding the menu combo (the screenshot macro, lane V).

The public input tools never import this module (a test scans every module of the package for it).
Import it as ``from threeds_mcp.input._macro import build_menu_script``; nothing re-exports it.
"""

from __future__ import annotations

from threeds_mcp.input._rules import parse_combo
from threeds_mcp.script import COMBO_HOLD_MS, GAP_MS, Step, combo, validate_script


def build_menu_script(menu_combo: str, *, gap_ms: int = GAP_MS) -> tuple[Step, ...]:
    """Return the script that opens Rosalina: ``menu_combo`` held 120 ms, then neutral for ``gap_ms``.

    ``menu_combo`` is text like ``"L+DOWN+SELECT"``. Raises ``ValueError`` (``ScriptError`` included) for
    an unknown or empty combo or an illegal gap; it never checks the combo against any menu rule, that is
    the point of this module.
    """
    names = sorted(parse_combo(menu_combo))
    steps = combo(*names, gap_ms=gap_ms)
    return validate_script(steps)


__all__ = ["COMBO_HOLD_MS", "build_menu_script"]
