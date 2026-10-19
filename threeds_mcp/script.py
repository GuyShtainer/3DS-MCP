"""Input scripts: the step type, validation, and the press/combo/hold helpers.

A script is a tuple of ``Step`` values the guard plays at 60 Hz, one full packet per
tick. A step lasts ``ceil(ms / 16.667)`` ticks (at least 1). ``ms`` must be 17-2000 and
the whole script at most 10 000 ms. An invalid script is refused whole: validation
raises ``ScriptError`` and nothing is ever sent.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from threeds_mcp.buttons import BUTTONS, is_button
from threeds_mcp.ir import (
    TOUCH_HEIGHT,
    TOUCH_WIDTH,
    Axis,
    TouchPoint,
    build_packet,
    neutral_packet,
)

HOLD_MS = 100  # a press is held this long until P0.1 measures better constants
GAP_MS = 100  # and followed by this much neutral
COMBO_HOLD_MS = 120  # the Rosalina combo spans two 50 ms polls
HOLD_MAX_MS = 2000

STEP_MIN_MS = 17
STEP_MAX_MS = 2000
SCRIPT_MAX_MS = 10_000
SCRIPT_MAX_TICKS = 600  # the actual playing time (10 s at 60 Hz), after per-step rounding up
SCRIPT_MAX_STEPS = 600
_NUMBER_LIMIT = 10**9  # anything larger is nonsense for ms, pixels or axes; also avoids float overflow
TICK_MS = 1000 / 60  # 16.667


class ScriptError(ValueError):
    """The script is invalid and is refused whole."""


@dataclass(frozen=True)
class Step:
    """One script step: what is held for ``ms`` milliseconds.

    ``buttons`` are canonical names (``buttons.BUTTONS``), ``touch`` is a pixel
    ``(x, y)`` on the 320x240 bottom screen, ``cpad`` / ``cstick`` are ``(x, y)`` in
    [-1, 1] with +y up. An empty step is neutral.
    """

    buttons: tuple[str, ...] = ()
    ms: int = HOLD_MS
    touch: TouchPoint | None = None
    cpad: Axis | None = None
    cstick: Axis | None = None

    def packet(self) -> bytes:
        """Return the 20-byte packet this step sends on every one of its ticks."""
        return build_packet(self.buttons, self.touch, self.cpad, self.cstick)

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON form used on the guard socket."""
        data: dict[str, Any] = {"buttons": list(self.buttons), "ms": self.ms}
        if self.touch is not None:
            data["touch"] = list(self.touch)
        if self.cpad is not None:
            data["cpad"] = list(self.cpad)
        if self.cstick is not None:
            data["cstick"] = list(self.cstick)
        return data


def ticks_for(ms: int) -> int:
    """Return how many 60 Hz ticks a step of ``ms`` milliseconds lasts (>= 1).

    This is ``ceil(ms / 16.667)``, computed exactly as ``ceil(ms * 60 / 1000)``; the two
    agree for every legal ``ms`` (a test sweeps them all).
    """
    return max(1, -((-ms * 60) // 1000))


def _is_number(value: object) -> bool:
    """True for a finite int/float of sane size (huge ints are invalid, not an OverflowError)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return -_NUMBER_LIMIT <= value <= _NUMBER_LIMIT
    return isinstance(value, float) and math.isfinite(value)


def _is_whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and _is_number(value)


def _parse_pair(value: object, label: str) -> tuple[float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ScriptError(f"{label} must be a pair [x, y]")
    if not all(_is_number(v) for v in value):
        raise ScriptError(f"{label} must hold two numbers")
    return (value[0], value[1])


def step_from_dict(data: object) -> Step:
    """Build and validate one ``Step`` from its JSON form; raise ``ScriptError``."""
    if not isinstance(data, Mapping):
        raise ScriptError("a step must be an object")
    unknown = set(data) - {"buttons", "ms", "touch", "cpad", "cstick"}
    if unknown:
        raise ScriptError(f"unknown step keys {sorted(unknown)}")
    raw_buttons = data.get("buttons", [])
    if isinstance(raw_buttons, str) or not isinstance(raw_buttons, (list, tuple)):
        raise ScriptError("buttons must be a list of names")
    if len(raw_buttons) > len(BUTTONS):
        raise ScriptError("too many buttons")
    for name in raw_buttons:
        if not isinstance(name, str) or not is_button(name):
            raise ScriptError(f"unknown button {name!r}")
    ms = data.get("ms")
    if isinstance(ms, bool) or not isinstance(ms, int) or not _is_number(ms):
        raise ScriptError("ms must be an integer of sane size")
    touch: TouchPoint | None = None
    if data.get("touch") is not None:
        tx, ty = _parse_pair(data["touch"], "touch")
        if not (tx == int(tx) and ty == int(ty)):
            raise ScriptError("touch coordinates must be whole pixels")
        touch = (int(tx), int(ty))
    cpad = _parse_pair(data["cpad"], "cpad") if data.get("cpad") is not None else None
    cstick = _parse_pair(data["cstick"], "cstick") if data.get("cstick") is not None else None
    return Step(tuple(raw_buttons), ms, touch, cpad, cstick)


def validate_step(step: Step) -> None:
    """Raise ``ScriptError`` unless ``step`` is fully legal."""
    if not isinstance(step, Step):
        raise ScriptError(f"not a Step: {step!r}")
    if not (isinstance(step.ms, int) and not isinstance(step.ms, bool)):
        raise ScriptError("ms must be an integer")
    if not isinstance(step.buttons, (tuple, list)):
        raise ScriptError("buttons must be a tuple of names")
    if not STEP_MIN_MS <= step.ms <= STEP_MAX_MS:
        raise ScriptError(f"ms must be {STEP_MIN_MS}-{STEP_MAX_MS}, got {step.ms}")
    for name in step.buttons:
        if not isinstance(name, str) or not is_button(name):
            raise ScriptError(f"unknown button {name!r}")
    if "TOUCH" in step.buttons and step.touch is None:
        raise ScriptError("TOUCH needs touch coordinates")
    if step.touch is not None:
        if not (isinstance(step.touch, (tuple, list)) and len(step.touch) == 2
                and all(_is_whole(v) for v in step.touch)):  # fmt: skip
            raise ScriptError("touch must be two whole pixels")
        x, y = step.touch
        if not (0 <= x <= TOUCH_WIDTH and 0 <= y <= TOUCH_HEIGHT):
            raise ScriptError(f"touch {step.touch!r} is outside the {TOUCH_WIDTH}x{TOUCH_HEIGHT} screen")
    for label, axis in (("cpad", step.cpad), ("cstick", step.cstick)):
        if axis is not None and not (
            isinstance(axis, (tuple, list)) and len(axis) == 2
            and all(_is_number(v) and -1.0 <= v <= 1.0 for v in axis)
        ):  # fmt: skip
            raise ScriptError(f"{label} must be two numbers within [-1, 1]")
    try:
        step.packet()  # the packet builder is the last word
    except (ValueError, TypeError, OverflowError) as exc:
        raise ScriptError(str(exc)) from exc


def validate_script(steps: Iterable[Step]) -> tuple[Step, ...]:
    """Return ``steps`` as a tuple if the whole script is legal, else raise ScriptError."""
    script = tuple(steps)
    if not script:
        raise ScriptError("a script needs at least one step")
    if len(script) > SCRIPT_MAX_STEPS:
        raise ScriptError(f"at most {SCRIPT_MAX_STEPS} steps")
    for step in script:
        validate_step(step)
    total = sum(step.ms for step in script)
    if total > SCRIPT_MAX_MS:
        raise ScriptError(f"script lasts {total} ms, the limit is {SCRIPT_MAX_MS}")
    ticks = sum(ticks_for(step.ms) for step in script)
    if ticks > SCRIPT_MAX_TICKS:
        raise ScriptError(f"script plays {ticks} ticks, the limit is {SCRIPT_MAX_TICKS}")
    return script


def script_from_json(data: object) -> tuple[Step, ...]:
    """Parse and validate a JSON list of step objects; raise ScriptError."""
    if isinstance(data, (str, bytes)) or not isinstance(data, Sequence):
        raise ScriptError("a script must be a list of steps")
    if len(data) > SCRIPT_MAX_STEPS:  # before building a single Step
        raise ScriptError(f"at most {SCRIPT_MAX_STEPS} steps")
    return validate_script(step_from_dict(item) for item in data)


def script_to_json(steps: Iterable[Step]) -> list[dict[str, Any]]:
    """Return the JSON form of a script."""
    return [step.to_dict() for step in steps]


def total_ms(steps: Iterable[Step]) -> int:
    """Return the summed duration of ``steps`` in milliseconds."""
    return sum(step.ms for step in steps)


def neutral_step(ms: int = GAP_MS) -> Step:
    """Return a step that holds nothing for ``ms``."""
    return Step((), ms)


def press(*names: str, hold_ms: int = HOLD_MS, gap_ms: int = GAP_MS) -> tuple[Step, ...]:
    """Press ``names`` together for ``hold_ms``, then neutral for ``gap_ms``."""
    return (Step(tuple(names), hold_ms), neutral_step(gap_ms))


def combo(*names: str, gap_ms: int = GAP_MS) -> tuple[Step, ...]:
    """Hold a Rosalina-style combo for 120 ms (two 50 ms polls), then neutral."""
    return (Step(tuple(names), COMBO_HOLD_MS), neutral_step(gap_ms))


def hold(*names: str, ms: int, gap_ms: int = GAP_MS) -> tuple[Step, ...]:
    """Hold ``names`` for ``ms`` (at most 2000), then neutral for ``gap_ms``."""
    if not STEP_MIN_MS <= ms <= HOLD_MAX_MS:
        raise ScriptError(f"hold ms must be {STEP_MIN_MS}-{HOLD_MAX_MS}, got {ms}")
    return (Step(tuple(names), ms), neutral_step(gap_ms))


def packets_for(steps: Iterable[Step]) -> list[tuple[bytes, int]]:
    """Return ``(packet, ticks)`` for each step of an already validated script."""
    return [(step.packet(), ticks_for(step.ms)) for step in steps]


__all__ = [
    "BUTTONS", "GAP_MS", "HOLD_MS", "COMBO_HOLD_MS", "HOLD_MAX_MS", "ScriptError", "Step",
    "combo", "hold", "neutral_packet", "neutral_step", "press", "script_from_json",
    "script_to_json", "ticks_for", "total_ms", "validate_script", "validate_step",
]  # fmt: skip
