"""Fake context: the name / how / when / inputs-since record, implementing ``ContextFacade``.

Lane V's rules (which inputs keep which context) live in V's real class and extend this module;
the fake only stores what it is told, plus a plain "any input drops it unless kept".
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace

from threeds_mcp.server.facade import ContextState


class FakeContext:
    """A settable context; ``noted`` records every input."""

    def __init__(self, mono: Callable[[], float] = lambda: 0.0) -> None:
        self._mono = mono
        self._state = ContextState()
        self.noted: list[tuple[str, ...]] = []
        self.invalidations = 0

    def current(self) -> ContextState:
        return self._state

    def note_input(self, buttons: Sequence[str]) -> None:
        self.noted.append(tuple(buttons))
        self._state = replace(self._state, inputs_since=self._state.inputs_since + 1)

    def set(self, name: str, how: str) -> None:
        self._state = ContextState(name, how, self._mono(), 0)

    def invalidate(self) -> None:
        self.invalidations += 1
        self._state = ContextState()
