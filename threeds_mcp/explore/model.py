"""The input model of ``n3ds_explore`` (B2 plan section 2): seeded random actions, their 1:1 map onto a tool call and a recipe step,
and the strict JSON log a run leaves.

Every action maps to the tool that plays it **and** to the recipe step that replays it (``action_call`` / ``action_step``), so a
saved recipe plays exactly what the run sent. The generator draws only ``random.Random(seed).random()`` through its own mapping
(no ``choice``, ``randrange``, ``hash()`` or set order), so one seed, weights and ``GEN_VERSION`` give the same actions on every
Python 3.11+. HOME and the menu combos can never be drawn; a log that names HOME is refused when it is read back.
"""

from __future__ import annotations

import json
import math
import re
import secrets
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from random import Random
from typing import Any, Literal, Protocol

from threeds_mcp.buttons import is_button
from threeds_mcp.config import DEFAULT_COMBO
from threeds_mcp.explore.signature import Signature
from threeds_mcp.input._rules import RELEASE_TICKS, held_set, parse_combo, to_dpad
from threeds_mcp.script import STEP_MAX_MS, STEP_MIN_MS, Step, ticks_for
from threeds_mcp.server.results import Reason, Refused

GEN_VERSION = 1
SEED_MAX = 2**31 - 1
KINDS = ("press", "chord", "touch", "swipe", "stick", "cstick")
# The physical buttons an action may press. HOME, TOUCH and the stick names are not here: HOME is banned, the rest have their own kinds.
DEFAULT_BUTTONS = ("A", "B", "X", "Y", "L", "R", "ZL", "ZR", "START", "SELECT", "UP", "DOWN", "LEFT", "RIGHT")
KIND_DEFAULTS = {"press": 5.0, "chord": 0.5, "touch": 3.0, "swipe": 1.0, "stick": 1.0, "cstick": 0.0}
WEIGHT_MAX = 100.0
CHORD_MAX_LISTED = 8
HOLD_MIN_MS = 34  # two ticks
HOLD_MAX_MS = 183  # 11 ticks, ``HARD_MAX_TICKS``: 12 ticks (200 ms) is never allowed
GAP_MIN_MS = 100  # ``RELEASE_TICKS`` (6) whole ticks: two presses never join into one hold
GAP_MAX_MS = 1500
SWIPE_MS = (100, 600)
WEAK_STICK_MAX_MS = 1500
NEUTRAL_TAIL_MS = 100
SCREEN_W, SCREEN_H = 320, 240
GRID_MAX = 64
RESULTS = ("OK", "REFUSED", "FAILED", "UNKNOWN")
SENT_MAX, EVENTS_MAX = 20_000, 100_000
_DEFAULT_COMBOS = (to_dpad(parse_combo(DEFAULT_COMBO)),)
_DIAGONAL = 0.707
_DIRECTIONS = ((0.0, 1.0), (_DIAGONAL, _DIAGONAL), (1.0, 0.0), (_DIAGONAL, -_DIAGONAL), (0.0, -1.0), (-_DIAGONAL, -_DIAGONAL), (-1.0, 0.0), (-_DIAGONAL, _DIAGONAL))
_MAGNITUDES = (0.35, 0.7, 1.0)
_EVENT_KIND = re.compile(r"[a-z][a-z_0-9]{0,23}")
_START = re.compile(r"[a-z][a-z_0-9]{0,39}")
StopClass = Literal["none", "detachable", "stuck"]


def _bad(text: str) -> Refused:
    return Refused(Reason.BAD_ARGUMENT, text)


class LogError(ValueError):
    """A log, an action or an event is not what this module writes: refused whole."""


def draw_seed() -> int:
    """A fresh seed from ``secrets`` (the only non-deterministic call here); always reported to the caller."""
    return secrets.randbelow(SEED_MAX + 1)


def _is_int(value: object) -> bool:
    return type(value) is int


def _check_seed(seed: object) -> int:
    if not _is_int(seed) or not 0 <= seed <= SEED_MAX:  # type: ignore[operator]
        raise _bad(f"seed must be a whole number from 0 to {SEED_MAX}")
    return seed  # type: ignore[return-value]


# ------------------------------------------------------------------------------------------------ buttons, chords, weights
def allowed_buttons(ban: Sequence[str] = ()) -> tuple[str, ...]:
    """``DEFAULT_BUTTONS`` minus the banned names (any case). An unknown name is refused; banning HOME changes nothing."""
    banned: set[str] = set()
    for name in ban:
        upper = str(name).upper()
        if not is_button(upper):
            raise _bad(f"ban names an unknown button {name!r}")
        banned.add(upper)
    return tuple(b for b in DEFAULT_BUTTONS if b not in banned)


def _chord(text: object, buttons: Sequence[str], combos: Sequence[frozenset[str]]) -> tuple[str, ...]:
    if not isinstance(text, str):
        raise _bad("a chord is text like 'ZL+ZR+B'")
    names = tuple(part.strip().upper() for part in text.split("+"))
    if "HOME" in names:
        raise _bad(f"chord {text!r} names HOME, which explore never presses")
    if not 2 <= len(names) <= 3 or len(set(names)) != len(names):
        raise _bad(f"chord {text!r} must be 2 or 3 different buttons")
    for name in names:
        if name not in buttons:
            raise _bad(f"chord {text!r}: {name} is not an allowed button (unknown, banned or not a plain button)")
    held = to_dpad(names)
    for combo in combos:
        if combo <= held:
            raise _bad(f"chord {text!r} holds the menu combo {'+'.join(sorted(combo))}")
    return names


def _weight(name: str, value: object) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= WEIGHT_MAX:  # type: ignore[operator]
        raise _bad(f"weight {name!r} must be a number from 0 to {WEIGHT_MAX:g}")
    return float(value)  # type: ignore[arg-type]


@dataclass(frozen=True)
class Weights:
    """Validated weights: ``kinds`` (all six, fixed order), ``buttons`` (the allowed singles) and the listed ``chords``."""

    kinds: tuple[tuple[str, float], ...]
    buttons: tuple[tuple[str, float], ...]
    chords: tuple[tuple[str, ...], ...]

    @classmethod
    def parse(
        cls,
        raw: Mapping[str, Any] | None,
        buttons: Sequence[str],
        chords: Sequence[str] | None,
        *,
        combos: Sequence[frozenset[str]] | None = None,
    ) -> Weights:
        """Check ``raw`` (kind names and button names to weights 0..100), the allowed ``buttons`` and the ``chords`` list.

        ``combos`` are the menu combos no chord may contain; the tool passes ``input._rules.forbidden_combos()``. When absent only
        Rosalina's default is used (so a test never reads the console config). Raises ``Refused`` ``bad_argument`` naming the input.
        """
        combo_set = _DEFAULT_COMBOS if combos is None else tuple(combos)
        listed = list(chords or ())
        if len(listed) > CHORD_MAX_LISTED:
            raise _bad(f"at most {CHORD_MAX_LISTED} chords may be listed")
        parsed = tuple(_chord(text, buttons, combo_set) for text in listed)
        kinds = dict(KIND_DEFAULTS)
        if not parsed:
            kinds["chord"] = 0.0
        single = dict.fromkeys(buttons, 1.0)
        explicit_chord = False
        for key, value in dict(raw or {}).items():
            if not isinstance(key, str):
                raise _bad("weight names are text")
            if key.upper() == "HOME":
                raise _bad("HOME is never pressed by explore: it cannot be weighted")
            if key in KINDS:
                kinds[key] = _weight(key, value)
                explicit_chord = explicit_chord or (key == "chord" and kinds[key] > 0)
            elif key.upper() in single:
                single[key.upper()] = _weight(key, value)
            elif is_button(key.upper()):
                raise _bad(f"weight {key!r}: that button is banned or not a plain button")
            else:
                raise _bad(f"unknown weight name {key!r}")
        if explicit_chord and not parsed:
            raise _bad("a chord weight needs a chords list")
        effective = {k: (0.0 if k == "press" and not any(single.values()) else w) for k, w in kinds.items()}
        if not any(effective.values()):
            raise _bad("every weight is zero: nothing could be drawn")
        return cls(tuple((k, kinds[k]) for k in KINDS), tuple(single.items()), parsed)


@dataclass(frozen=True)
class GenConfig:
    """The shape of the draws: the hold cap (the calibrated ``press_hold_ms``), the touch grid and mask, the gap range."""

    hold_cap_ms: int = 150
    touch_grid: tuple[int, int] = (8, 6)
    touch_mask: tuple[tuple[int, int, int, int], ...] = ()
    gap_min_ms: int = GAP_MIN_MS
    gap_max_ms: int = GAP_MAX_MS

    def __post_init__(self) -> None:
        object.__setattr__(self, "touch_grid", tuple(self.touch_grid))
        object.__setattr__(self, "touch_mask", tuple(tuple(r) for r in self.touch_mask))
        if not _is_int(self.hold_cap_ms) or self.hold_cap_ms < HOLD_MIN_MS:
            raise _bad(f"the hold cap must be a whole number of at least {HOLD_MIN_MS} ms")
        cols_rows = self.touch_grid
        if len(cols_rows) != 2 or not all(_is_int(n) and 1 <= n <= GRID_MAX for n in cols_rows):
            raise _bad(f"touch_grid is [columns, rows], each 1 to {GRID_MAX}")
        for rect in self.touch_mask:
            if len(rect) != 4 or not all(_is_int(n) for n in rect):
                raise _bad("a touch_mask rectangle is [x, y, w, h], whole numbers")
            x, y, w, h = rect
            if x < 0 or y < 0 or w < 1 or h < 1 or x + w > SCREEN_W or y + h > SCREEN_H:
                raise _bad("a touch_mask rectangle must lie inside the 320x240 screen")
        if not (_is_int(self.gap_min_ms) and _is_int(self.gap_max_ms)) or ticks_for(self.gap_min_ms) < RELEASE_TICKS or self.gap_max_ms < self.gap_min_ms:
            raise _bad(f"gaps run from at least {GAP_MIN_MS} ms (a release) up to the maximum")
        if not self.cells():
            raise _bad("touch_mask covers the whole screen: nothing is left to touch")

    @property
    def hold_hi_ms(self) -> int:
        return min(self.hold_cap_ms, HOLD_MAX_MS)

    def cells(self) -> tuple[tuple[int, int, int, int], ...]:
        """The grid cells ``(x0, y0, x1, y1)`` (end exclusive) that no mask rectangle touches, row by row."""
        cols, rows = self.touch_grid
        found = []
        for row in range(rows):
            for col in range(cols):
                x0, x1 = col * SCREEN_W // cols, (col + 1) * SCREEN_W // cols
                y0, y1 = row * SCREEN_H // rows, (row + 1) * SCREEN_H // rows
                if not any(x0 < mx + mw and mx < x1 and y0 < my + mh and my < y1 for mx, my, mw, mh in self.touch_mask):
                    found.append((x0, y0, x1, y1))
        return tuple(found)


# ------------------------------------------------------------------------------------------------------------------ actions
def _int_in(value: object, low: int, high: int, what: str) -> int:
    if not _is_int(value) or not low <= value <= high:  # type: ignore[operator]
        raise LogError(f"{what} must be a whole number from {low} to {high}")
    return value  # type: ignore[return-value]


def _names(value: object, low: int, high: int) -> list[str]:
    if type(value) is not list or not low <= len(value) <= high:
        raise LogError(f"buttons must be a list of {low} to {high} names")
    for name in value:
        if type(name) is not str:
            raise LogError("button names are text")
        if name == "HOME":
            raise LogError("HOME is never an explore input")
        if name not in DEFAULT_BUTTONS:
            raise LogError(f"{name!r} is not a plain button")
    if len(set(value)) != len(value):
        raise LogError("a button is named twice")
    return list(value)


def _exact(args: Mapping[str, Any], keys: set[str], kind: str) -> None:
    if set(args) != keys:
        raise LogError(f"{kind} arguments are exactly {sorted(keys)}, got {sorted(args)}")


def _axis(value: object) -> list[float]:
    if type(value) is not list or len(value) != 2 or not all(type(v) in (int, float) and not isinstance(v, bool) and -1 <= v <= 1 for v in value):
        raise LogError("an axis is [x, y], each from -1 to 1")
    return [float(v) + 0.0 for v in value]


def _check_args(kind: str, args: object) -> dict[str, Any]:
    """The arguments of an ``kind`` action as plain data, or ``LogError``: exact keys, bounded numbers, no HOME."""
    if not isinstance(args, Mapping):
        raise LogError("action args must be an object")
    if kind in ("press", "chord"):
        _exact(args, {"buttons", "hold_ms"}, kind)
        low, high = (1, 1) if kind == "press" else (2, 3)
        return {"buttons": _names(args["buttons"], low, high), "hold_ms": _int_in(args["hold_ms"], HOLD_MIN_MS, HOLD_MAX_MS, "hold_ms")}
    if kind == "touch":
        _exact(args, {"x", "y", "hold_ms"}, kind)
        return {"x": _int_in(args["x"], 0, SCREEN_W - 1, "x"), "y": _int_in(args["y"], 0, SCREEN_H - 1, "y"),
                "hold_ms": _int_in(args["hold_ms"], HOLD_MIN_MS, HOLD_MAX_MS, "hold_ms")}  # fmt: skip
    if kind == "swipe":
        _exact(args, {"x0", "y0", "x1", "y1", "ms"}, kind)
        return {"x0": _int_in(args["x0"], 0, SCREEN_W - 1, "x0"), "y0": _int_in(args["y0"], 0, SCREEN_H - 1, "y0"),
                "x1": _int_in(args["x1"], 0, SCREEN_W - 1, "x1"), "y1": _int_in(args["y1"], 0, SCREEN_H - 1, "y1"),
                "ms": _int_in(args["ms"], SWIPE_MS[0], SWIPE_MS[1], "ms")}  # fmt: skip
    if kind in ("stick", "cstick"):
        _exact(args, {"steps"}, kind)
        steps = args["steps"]
        if type(steps) is not list or len(steps) != 2 or not all(isinstance(s, Mapping) for s in steps):
            raise LogError("a stick action is two steps: the deflection, then neutral")
        move, tail = steps
        which = "cpad" if kind == "stick" else "cstick"
        _exact(move, {which, "ms"}, kind)
        if dict(tail) != {"buttons": [], "ms": NEUTRAL_TAIL_MS}:
            raise LogError("a stick action ends with one neutral step")
        return {"steps": [{which: _axis(move[which]), "ms": _int_in(move["ms"], STEP_MIN_MS, STEP_MAX_MS, "ms")}, {"buttons": [], "ms": NEUTRAL_TAIL_MS}]}
    raise LogError(f"unknown action kind {kind!r}")


@dataclass(frozen=True)
class Action:
    """One input: ``kind``, its ``args`` (plain data, checked by ``from_json``) and the neutral ``gap_ms`` waited before it."""

    kind: str
    args: Mapping[str, Any]
    gap_ms: int

    def key(self) -> str:
        """A canonical text of the action: equal actions have equal keys (for caches and the hash)."""
        return json.dumps([self.kind, self.gap_ms, self.args], sort_keys=True, separators=(",", ":"))

    def __hash__(self) -> int:
        return hash(self.key())

    def to_json(self) -> dict[str, Any]:
        return {"kind": self.kind, "args": json.loads(json.dumps(self.args)), "gap_ms": self.gap_ms}

    @classmethod
    def from_json(cls, data: object) -> Action:
        """Read one action back; unknown keys, a wrong kind, a bad number or HOME raise ``LogError``."""
        if not isinstance(data, Mapping) or set(data) != {"kind", "args", "gap_ms"}:
            raise LogError("an action is exactly {kind, args, gap_ms}")
        kind = data["kind"]
        if kind not in KINDS:
            raise LogError(f"unknown action kind {kind!r}")
        return cls(kind, _check_args(kind, data["args"]), _int_in(data["gap_ms"], GAP_MIN_MS, GAP_MAX_MS, "gap_ms"))


def action_call(action: Action) -> tuple[str, dict[str, Any]]:
    """The tool call that plays ``action``: ``(tool name, arguments)``."""
    args = json.loads(json.dumps(action.args))
    if action.kind in ("press", "chord"):
        return "n3ds_press", args
    if action.kind == "touch":
        return "n3ds_touch", args
    if action.kind == "swipe":
        return "n3ds_swipe", args
    return "n3ds_sequence", args


def action_step(action: Action) -> dict[str, Any]:
    """The recipe step that plays ``action``: a step table with ``do``. ``action_call`` of it is the same call (the 1:1 invariant)."""
    do = {"press": "press", "chord": "press", "touch": "touch", "swipe": "swipe", "stick": "sequence", "cstick": "sequence"}[action.kind]
    return {"do": do, **json.loads(json.dumps(action.args))}


# ---------------------------------------------------------------------------------------------------------------- the draw
def _index(r: float, count: int) -> int:
    return min(int(r * count), count - 1)


def _between(r: float, low: int, high: int) -> int:
    return low + _index(r, high - low + 1)


def _pick(r: float, items: Sequence[tuple[Any, float]]) -> Any:
    """Weighted choice over the items with a positive weight, in the order given."""
    live = [(item, w) for item, w in items if w > 0]
    target, acc = r * math.fsum(w for _, w in live), 0.0
    for item, weight in live:
        acc += weight
        if target < acc:
            return item
    return live[-1][0]


def _point(rng: Random, cell: tuple[int, int, int, int]) -> tuple[int, int]:
    x0, y0, x1, y1 = cell
    return x0 + _index(rng.random(), x1 - x0), y0 + _index(rng.random(), y1 - y0)


def _stick(kind: str, rng: Random, hold_hi: int) -> dict[str, Any]:
    dx, dy = _DIRECTIONS[_index(rng.random(), len(_DIRECTIONS))]
    magnitude = _MAGNITUDES[_index(rng.random(), len(_MAGNITUDES))]
    axis = [round(dx * magnitude, 3) + 0.0, round(dy * magnitude, 3) + 0.0]
    strong = bool(held_set(Step((), 100, cpad=(axis[0], axis[1]))))  # at or past half it counts as a held direction (_rules.py)
    r = rng.random()
    ms = _between(r, HOLD_MIN_MS, hold_hi) if strong else _between(r, 100, WEAK_STICK_MAX_MS)
    which = "cpad" if kind == "stick" else "cstick"
    return {"steps": [{which: axis, "ms": ms}, {"buttons": [], "ms": NEUTRAL_TAIL_MS}]}


def _draw(rng: Random, kind: str, weights: Weights, cfg: GenConfig, cells: Sequence[tuple[int, int, int, int]]) -> dict[str, Any]:
    hold_hi = cfg.hold_hi_ms
    if kind == "press":
        button = _pick(rng.random(), weights.buttons)
        return {"buttons": [button], "hold_ms": _between(rng.random(), HOLD_MIN_MS, hold_hi)}
    if kind == "chord":
        names = weights.chords[_index(rng.random(), len(weights.chords))]
        return {"buttons": list(names), "hold_ms": _between(rng.random(), HOLD_MIN_MS, hold_hi)}
    if kind == "touch":
        x, y = _point(rng, cells[_index(rng.random(), len(cells))])
        return {"x": x, "y": y, "hold_ms": _between(rng.random(), HOLD_MIN_MS, hold_hi)}
    if kind == "swipe":
        x0, y0 = _point(rng, cells[_index(rng.random(), len(cells))])
        x1, y1 = _point(rng, cells[_index(rng.random(), len(cells))])
        return {"x0": x0, "y0": y0, "x1": x1, "y1": y1, "ms": _between(rng.random(), SWIPE_MS[0], SWIPE_MS[1])}
    return _stick(kind, rng, hold_hi)


def generate(seed: int, weights: Weights, cfg: GenConfig) -> Iterator[Action]:
    """The endless action stream of ``seed``. Arguments are checked now (``Refused``); the stream itself is lazy.

    Per action it draws, in this order: the gap, the kind, then the kind's own draws (``GEN_VERSION`` 1)."""
    _check_seed(seed)
    kinds = [(k, w) for k, w in weights.kinds if w > 0 and not (k == "press" and not any(b for _, b in weights.buttons))]
    if not kinds:
        raise _bad("every weight is zero: nothing could be drawn")
    cells = cfg.cells()

    def stream() -> Iterator[Action]:
        rng = Random(seed)
        while True:
            gap = _between(rng.random(), cfg.gap_min_ms, cfg.gap_max_ms)
            kind = _pick(rng.random(), kinds)
            yield Action(kind, _draw(rng, kind, weights, cfg, cells), gap)

    return stream()


# ---------------------------------------------------------------------------------------------------------------- the log
@dataclass(frozen=True)
class Sent:
    """An action that went out: when (``t_ms`` from the run start) and the result kind of its call."""

    action: Action
    t_ms: int
    result: str


@dataclass(frozen=True)
class Event:
    """An observation (shot, hang check, catch event). Never a shrinkable element; ``info`` holds flat scalars only."""

    kind: str
    t_ms: int
    info: Mapping[str, Any] = field(default_factory=dict)


def _scalar_info(info: object) -> dict[str, Any]:
    if not isinstance(info, Mapping):
        raise LogError("event info must be an object")
    for key, value in info.items():
        if type(key) is not str or not (value is None or type(value) in (bool, int, float, str)) or (type(value) is str and len(value) > 200):
            raise LogError("event info holds flat scalars (short text, numbers, true/false) only")
    return dict(info)


@dataclass(frozen=True)
class ExploreLog:
    """What a run did: seed, generator version, the start (a cold launch under a catch), each sent action and each observation."""

    seed: int
    gen_version: int
    start: str
    sent: tuple[Sent, ...] = ()
    events: tuple[Event, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {
            "gen_version": self.gen_version,
            "seed": self.seed,
            "start": self.start,
            "sent": [{"action": s.action.to_json(), "t_ms": s.t_ms, "result": s.result} for s in self.sent],
            "events": [{"kind": e.kind, "t_ms": e.t_ms, "info": dict(e.info)} for e in self.events],
        }

    @classmethod
    def from_json(cls, data: object) -> ExploreLog:
        """Read a log (an object or its JSON text); anything outside the exact shape raises ``LogError``."""
        if isinstance(data, (str, bytes)):
            try:
                data = json.loads(data)
            except ValueError as exc:
                raise LogError("the log is not JSON") from exc
        if not isinstance(data, Mapping) or set(data) != {"gen_version", "seed", "start", "sent", "events"}:
            raise LogError("a log is exactly {gen_version, seed, start, sent, events}")
        start = data["start"]
        if type(start) is not str or _START.fullmatch(start) is None:
            raise LogError("start is a short lowercase name")
        sent, events = data["sent"], data["events"]
        if type(sent) is not list or len(sent) > SENT_MAX or type(events) is not list or len(events) > EVENTS_MAX:
            raise LogError("sent and events are lists within their bounds")
        return cls(
            seed=_int_in(data["seed"], 0, SEED_MAX, "seed"),
            gen_version=_int_in(data["gen_version"], 1, 10**6, "gen_version"),
            start=start,
            sent=tuple(_read_sent(item) for item in sent),
            events=tuple(_read_event(item) for item in events),
        )


def _read_sent(item: object) -> Sent:
    if not isinstance(item, Mapping) or set(item) != {"action", "t_ms", "result"}:
        raise LogError("a sent entry is exactly {action, t_ms, result}")
    if item["result"] not in RESULTS:
        raise LogError(f"result must be one of {RESULTS}")
    return Sent(Action.from_json(item["action"]), _int_in(item["t_ms"], 0, 10**9, "t_ms"), item["result"])


def _read_event(item: object) -> Event:
    if not isinstance(item, Mapping) or set(item) != {"kind", "t_ms", "info"}:
        raise LogError("an event is exactly {kind, t_ms, info}")
    kind = item["kind"]
    if type(kind) is not str or _EVENT_KIND.fullmatch(kind) is None:
        raise LogError("an event kind is a short lowercase name")
    return Event(kind, _int_in(item["t_ms"], 0, 10**9, "t_ms"), _scalar_info(item["info"]))


# ------------------------------------------------------------------------------------------------------------- the backend
@dataclass(frozen=True)
class Outcome:
    """What one replay ended with. ``signature`` is None when nothing failed; ``stop_class`` says whether a stop left is ``detachable``
    (the reset can close it), ``stuck`` (it cannot, the shrink ends) or ``none``."""

    signature: Signature | None
    at_ms: int
    kind: str
    evidence: Mapping[str, Any]
    stop_class: StopClass


class Backend(Protocol):
    """A place a log can be replayed: the console or the emulator (the shrinker sees only this)."""

    name: str

    async def reset(self) -> None:
        """Bring the app to the cold start of a replay."""
        ...

    async def replay(self, log: ExploreLog, watch_s: float) -> Outcome:
        """Play ``log``'s inputs, then watch ``watch_s`` seconds, and report how it ended."""
        ...
