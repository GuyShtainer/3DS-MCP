"""The ONLY place the probes import the guard/input package from.

The probes describe a step as a plain dict ``{"buttons": [...], "ms": N, "touch": [x, y]?}``;
:func:`to_steps` turns that into the package's ``Step`` objects and :data:`guard` is the
guard client with that adapter in front of ``play``.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from threeds_mcp import config, guardclient, ir, script
from threeds_mcp.guardclient import PlayResult
from threeds_mcp.script import ScriptError, Step


def to_steps(steps: Iterable[Any]) -> tuple[Step, ...]:
    """Dict steps (or ready ``Step`` objects) -> a validated tuple of ``Step``."""
    built = []
    for item in steps:
        if isinstance(item, Step):
            built.append(item)
            continue
        touch = item.get("touch")
        built.append(Step(tuple(item.get("buttons", ())), int(item["ms"]),
                          tuple(touch) if touch is not None else None,
                          tuple(item["cpad"]) if item.get("cpad") is not None else None,
                          tuple(item["cstick"]) if item.get("cstick") is not None else None))
    return script.validate_script(built)


class _Guard:
    """``status()``, ``play(dict steps)`` and ``abort()`` on the real guard socket."""

    @staticmethod
    def status() -> dict:
        return guardclient.status()

    @staticmethod
    def play(steps: Iterable[Any]) -> PlayResult:
        try:
            return guardclient.play(to_steps(steps))
        except ScriptError as exc:
            return PlayResult(False, f"invalid script: {exc}")

    @staticmethod
    def abort() -> dict:
        return guardclient.abort()


guard = _Guard()

validate_combo_for_outside = config.validate_combo_for_outside

__all__ = ["PlayResult", "ScriptError", "Step", "config", "guard", "guardclient", "ir", "script", "to_steps", "validate_combo_for_outside"]
