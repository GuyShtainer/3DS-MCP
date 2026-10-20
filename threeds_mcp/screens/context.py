"""The context state machine (PLAN 3.7, R2-M7): what the server believes is in front of the console.

Two contexts exist in Phase 1:

* ``test_app``: bootstrapped without a shot (``g_frame`` advancing, or a guard confirm). Every input
  keeps it except ``HOME``; touch keeps it.
* ``home``: exists only behind the ``home_navigation`` flag, bootstrapped by a guard confirm. Only
  d-pad moves keep it.

Any other input, and any latch, sets it to ``unknown``; a shot in ``unknown`` is refused.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from threeds_mcp.server.facade import ContextState

UNKNOWN = "unknown"
TEST_APP = "test_app"
HOME = "home"
CONTEXT_NAMES = (TEST_APP, HOME)

DPAD = frozenset({"UP", "DOWN", "LEFT", "RIGHT"})
_NEVER_KEEPS_TEST_APP = frozenset({"HOME"})


def keeps(context: str, buttons: Sequence[str]) -> bool:
    """True when an input made of ``buttons`` leaves ``context`` unchanged.

    An empty input (a neutral step) never changes anything. ``unknown`` is kept by everything: only a
    verified bootstrap leaves it.
    """
    pressed = set(buttons)
    if not pressed or context == UNKNOWN:
        return True
    if context == TEST_APP:
        return not pressed & _NEVER_KEEPS_TEST_APP
    if context == HOME:
        return pressed <= DPAD
    return False


class ContextTracker:
    """Implements ``ContextFacade``. ``home_allowed`` says whether ``home_navigation`` is cleared."""

    def __init__(self, mono: Callable[[], float], home_allowed: Callable[[], bool] = lambda: False) -> None:
        self._mono = mono
        self._home_allowed = home_allowed
        self._state = ContextState()

    def current(self) -> ContextState:
        """Return the current context (never raises)."""
        return self._state

    def note_input(self, buttons: Sequence[str]) -> None:
        """Record an input; it keeps the context only by this module's rules, else the context drops to unknown."""
        if self._state.name == UNKNOWN:
            return
        if keeps(self._state.name, buttons):
            if buttons:
                self._state = ContextState(
                    self._state.name, self._state.how, self._state.set_mono, self._state.inputs_since + 1
                )
            return
        self.invalidate()

    def set(self, name: str, how: str) -> None:
        """Set a verified context. ``home`` needs ``home_navigation``; an unknown name is a programming error."""
        if name not in (*CONTEXT_NAMES, UNKNOWN):
            raise ValueError(f"unknown context name {name!r}")
        if name == HOME and not self._home_allowed():
            raise ValueError("the home context needs the home_navigation flag")
        self._state = ContextState(name, how, self._mono(), 0)

    def invalidate(self) -> None:
        """Drop to ``unknown`` (a latch, an input that does not keep the context)."""
        self._state = ContextState(UNKNOWN, "none", self._mono(), 0)
