"""The macro's input scripts: open Rosalina and press A, close it with two Bs, one recovery B.

The combo itself is built ONLY by lane I's private builder (``threeds_mcp.input._macro.build_menu_script``,
the one place allowed to hold the menu combo). This module adds the A press and builds the two scripts that
do not hold the combo (the closing Bs, the recovery B). :func:`menu_scripts` builds AND validates all three
before the first packet of a run (V4): a script that cannot be played means REFUSED with nothing sent.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from threeds_mcp.input._macro import build_menu_script
from threeds_mcp.screens.timing import A_HOLD_MS, B2_HOLD_MS, NEUTRAL_AFTER_B1_MS, RECOVERY_B_MS
from threeds_mcp.script import ScriptError, Step, validate_script
from threeds_mcp.server.results import Reason, Refused


@dataclass(frozen=True)
class MenuScripts:
    """The three validated scripts of one macro run."""

    open: tuple[Step, ...]  # the combo (lane I's builder: combo held, then neutral), then A held 100 ms
    close: tuple[Step, ...]  # B held ``b1_hold_ms`` (through the file write), neutral 300 ms, B held 100 ms
    recover: tuple[Step, ...]  # one B (test app only)


def menu_scripts(combo: Sequence[str], b1_hold_ms: int) -> MenuScripts:
    """Build and validate the open, close and recovery scripts; raise ``Refused`` (BAD_ARGUMENT) if any is illegal."""
    try:
        opening = (*build_menu_script("+".join(combo)), Step(("A",), A_HOLD_MS))
        closing = (Step(("B",), b1_hold_ms), Step((), NEUTRAL_AFTER_B1_MS), Step(("B",), B2_HOLD_MS))
        recovery = (Step(("B",), RECOVERY_B_MS),)
        return MenuScripts(validate_script(opening), validate_script(closing), validate_script(recovery))
    except (ScriptError, ValueError) as exc:
        raise Refused(
            Reason.BAD_ARGUMENT, f"the screenshot scripts cannot be played (check shot_t_ms and the menu combo): {exc}"
        ) from exc


def script_ms(script: Sequence[Step]) -> int:
    """Total length of ``script`` in milliseconds."""
    return sum(step.ms for step in script)
