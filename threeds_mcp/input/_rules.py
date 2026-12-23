"""The input rules every public input tool applies before a single packet is sent (PLAN 3.4, R1-B3).

* No step may hold all the buttons of a menu combo: the configured one (``console.toml``) or Rosalina's own
  default. A step holding a superset of a combo counts. The circle-pad direction names also count as the
  matching d-pad direction (conservative).
  A circle-pad axis at or past half deflection counts as the matching d-pad direction everywhere (combo check,
  hold limit, release), and a combo spelled with ``CP_*`` names is compared as the d-pad name (one table).
* A step that holds a button, the touch screen, or a circle pad past half is held at most the calibrated hold,
  and always for fewer than 200 ms of real playing time (a step plays whole 60 Hz ticks, so 12 ticks = 200 ms is
  too long). Consecutive steps that share an input are one hold: ``A`` 100 ms then ``A`` 100 ms is a 200 ms hold.
  A neutral gap shorter than ``RELEASE_TICKS`` is not a release: it joins the hold, gap included.
  Only neutral steps, a circle pad under half and a C-stick may be longer.
* The script ends neutral.
* Touch input exists only in the ``touch`` and ``swipe`` tools.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence

from threeds_mcp.buttons import CPAD_NAMES, STICK_DIRECTIONS, is_button
from threeds_mcp.config import DEFAULT_COMBO, ConfigError, read_console_config
from threeds_mcp.script import ScriptError, Step, ticks_for, validate_script
from threeds_mcp.server.facade import CalibrationFacade
from threeds_mcp.server.results import Reason, Refused

HARD_MAX_TICKS = 11  # 11 ticks = 183 ms; 12 ticks = 200 ms is never allowed for a button or touch hold
PAD_THRESHOLD = 0.5  # an analog axis at or past this counts as the digital direction (the test app's rule)
# ONE policy table: the circle-pad name and the d-pad name are the same input (CP_DOWN counts as DOWN).
DPAD_OF = {name: name.removeprefix("CP_") for name in CPAD_NAMES}
# A key counts as released only after this many continuous neutral ticks (6 ticks = 100 ms at 60 Hz).
# Why: FBI auto-repeats a held key after 500 ms and one delayed UDP packet (Luma polls the socket with a
# 10 ms timeout) can bridge a shorter gap, so a shorter gap must not reset the hold run.
RELEASE_TICKS = 6

ComboSource = Callable[[], str]


def configured_combo() -> str:
    """The combo from ``console.toml`` (raises ``ConfigError`` when the file is unusable)."""
    return read_console_config().combo


def parse_combo(text: str) -> frozenset[str]:
    """Return the buttons of a ``"L+DOWN+SELECT"`` style combo; raise ``ValueError`` if unusable."""
    names = [part.strip().upper() for part in text.split("+")]
    if not names or any(not name for name in names):
        raise ValueError(f"combo {text!r} is empty or malformed")
    unknown = [name for name in names if not is_button(name)]
    if unknown:
        raise ValueError(f"combo {text!r} names unknown buttons {unknown}")
    return frozenset(names)


def to_dpad(names: Iterable[str]) -> frozenset[str]:
    """Map every circle-pad name to its d-pad name (the one alias table)."""
    return frozenset(DPAD_OF.get(name, name) for name in names)


def forbidden_combos(source: ComboSource = configured_combo) -> tuple[frozenset[str], ...]:
    """The configured combo and Rosalina's default one. Fail closed: an unreadable config refuses."""
    try:
        configured = parse_combo(source())
    except (ConfigError, ValueError) as exc:
        raise Refused(Reason.MENU_COMBO, f"the menu combo is unknown ({exc}); input is refused") from exc
    return (to_dpad(configured), to_dpad(parse_combo(DEFAULT_COMBO)))


def refuse_combo(index: int, held: frozenset[str], combos: Sequence[frozenset[str]]) -> None:
    """Raise ``Refused`` (``MENU_COMBO``) when step ``index``, which holds ``held``, holds a whole menu combo."""
    for combo in combos:
        if combo <= held:
            raise Refused(Reason.MENU_COMBO, f"step {index}: holds the menu combo {'+'.join(sorted(combo))}; refused")


def hold_cap_ms(calibration: CalibrationFacade) -> int:
    """The longest requested hold of a button or touch step: the calibrated ``press_hold_ms``."""
    return int(calibration.param("press_hold_ms"))


def held_set(step: Step) -> frozenset[str]:
    """Every digital input the step holds, as d-pad names (touch is ``TOUCH``; a circle-pad name or an axis
    at or past ``PAD_THRESHOLD`` is the matching d-pad direction)."""
    held = set(to_dpad(step.buttons))
    if step.cpad is not None:
        for direction, (dx, dy) in STICK_DIRECTIONS.items():
            if dx * step.cpad[0] + dy * step.cpad[1] >= PAD_THRESHOLD:
                held.add(direction)
    if step.touch is not None:
        held.add("TOUCH")
    return frozenset(held)


def note_names(steps: Iterable[Step]) -> tuple[str, ...]:
    """The input names to tell the context tracker: buttons, TOUCH, and analog directions past half."""
    seen: dict[str, None] = {}
    for step in steps:
        for name in step.buttons:
            seen[name] = None
        if step.touch is not None:
            seen["TOUCH"] = None
        for prefix, axis in (("CP_", step.cpad), ("CS_", step.cstick)):
            if axis is None:
                continue
            for direction, (dx, dy) in STICK_DIRECTIONS.items():
                if dx * axis[0] + dy * axis[1] >= PAD_THRESHOLD:
                    seen[prefix + direction] = None
    return tuple(seen)


def is_neutral(step: Step) -> bool:
    """True when the step holds nothing at all."""
    return not step.buttons and step.touch is None and step.cpad is None and step.cstick is None


def _refuse(text: str) -> Refused:
    return Refused(Reason.BAD_ARGUMENT, text)


def check_script(
    steps: Sequence[Step],
    *,
    combos: Sequence[frozenset[str]],
    cap_ms: int,
    allow_touch: bool,
    touch_drag: bool = False,
    hard_max_ticks: int = HARD_MAX_TICKS,
) -> tuple[Step, ...]:
    """Return the script if every rule holds, else raise ``Refused`` (``MENU_COMBO`` for a combo, else
    ``BAD_ARGUMENT``); nothing is sent.

    ``touch_drag`` is for the swipe builder only: its touch steps are short by construction, and the
    finger stays down across them.

    ``hard_max_ticks`` is the longest hold in 60 Hz ticks; only a hold tool whose app manifest carries ``max_hold_ms``
    passes a larger one than :data:`HARD_MAX_TICKS`.
    """
    try:
        script = validate_script(steps)
    except ScriptError as exc:
        raise _refuse(f"invalid script: {exc}") from exc
    if not is_neutral(script[-1]):
        raise _refuse("a script must end neutral")
    run_ms: dict[str, int] = {}
    run_ticks: dict[str, int] = {}
    gap_ms: dict[str, int] = {}  # neutral time since the input was last held (a short gap joins the run)
    gap_ticks: dict[str, int] = {}
    for index, step in enumerate(script):
        held = held_set(step)
        if "TOUCH" in held and not allow_touch:
            raise _refuse(f"step {index}: touch is only available through n3ds_touch and n3ds_swipe")
        refuse_combo(index, held, combos)
        digital = held if not touch_drag else held - {"TOUCH"}
        ticks = ticks_for(step.ms)
        for name in list(run_ms):  # inputs not held now: the gap grows; enough neutral ends the run
            if name in digital:
                continue
            gap_ms[name] = gap_ms.get(name, 0) + step.ms
            gap_ticks[name] = gap_ticks.get(name, 0) + ticks
            if gap_ticks[name] >= RELEASE_TICKS:
                del run_ms[name], run_ticks[name], gap_ms[name], gap_ticks[name]
        for name in digital:
            run_ms[name] = run_ms.get(name, 0) + gap_ms.pop(name, 0) + step.ms
            run_ticks[name] = run_ticks.get(name, 0) + gap_ticks.pop(name, 0) + ticks
            if run_ms[name] > cap_ms or run_ticks[name] > hard_max_ticks:
                limit = "under 200 ms" if hard_max_ticks == HARD_MAX_TICKS else f"at most {hard_max_ticks} ticks"
                raise _refuse(
                    f"step {index}: {name} would be held {run_ms[name]} ms "
                    f"({run_ticks[name]} ticks, gaps under {RELEASE_TICKS} ticks included); "
                    f"the limit is {cap_ms} ms and {limit}"
                )
    return script
