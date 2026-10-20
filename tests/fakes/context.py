"""Fake context: the name / how / when / inputs-since record, implementing ``ContextFacade``.

Lane V's rules (which inputs keep which context) live in V's real class and extend this module;
the fake only stores what it is told, plus a plain "any input drops it unless kept".
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace

from threeds_mcp.screens.context import MenuStatus
from threeds_mcp.server.facade import ContextState


class FakeContext:
    """A settable context; ``noted`` records every input."""

    def __init__(self, mono: Callable[[], float] = lambda: 0.0) -> None:
        self._mono = mono
        self._state = ContextState()
        self.noted: list[tuple[str, ...]] = []
        self.admitted: list[tuple[tuple[str, ...], str]] = []
        self.deferrals: list[str] = []
        self.settles: list[str] = []
        self.tails = 0
        self._menu = MenuStatus("closed", 0.0, "initial")
        self.invalidations = 0

    def current(self) -> ContextState:
        return self._state

    def admit(self, buttons: Sequence[str], origin: str = "tool") -> None:
        self.admitted.append((tuple(buttons), origin))

    def note_input(self, buttons: Sequence[str], origin: str = "tool") -> None:
        self.noted.append(tuple(buttons))
        self._state = replace(self._state, inputs_since=self._state.inputs_since + 1)

    # Phase 2 menu state: a settled menu unless a test says otherwise (Phase 1 fixtures need a closed menu).
    def menu(self) -> MenuStatus:
        return self._menu

    def defer(self, reason: str) -> None:
        self.deferrals.append(reason)
        self._menu = MenuStatus("deferred", self._mono(), reason)

    def settle_menu(self, effect: str, *, launched_here: bool = False) -> bool:
        self.settles.append(effect)
        self._menu = MenuStatus("closed", self._mono(), effect)
        return True

    def disarm_tail(self) -> None:
        self.disarmed = getattr(self, "disarmed", 0) + 1

    def arm_tail(self) -> None:
        self.tails += 1

    def expect(self, name: str) -> None:
        self._state = ContextState(name, "expected", self._mono(), 0, False)

    def set(self, name: str, how: str) -> None:
        self._state = ContextState(name, how, self._mono(), 0)

    def invalidate(self) -> None:
        self.invalidations += 1
        self._state = ContextState()
