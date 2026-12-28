"""The step-type allowlist of a recipe (PLAN 4.6 with the v4 to v6 rows, frozen contract in PLAN 8).

``STEP_TYPES`` is the only table that says what a recipe step may be: one row per kind of PLAN 4.6's table, built or not
(D21), retired or reserved (``refused``) included, so ``tests/test_r14_kinds.py`` holds ``set(STEP_TYPES)`` equal to the
table's kinds. A ``do`` that is not in it is refused by the schema; no tool is ever called by a recipe except through a
row of this table. Each built row also carries the typed keys the step may have (``params``), checked here at parse time
with plain ``ValueError`` (``ParamError``); the schema turns a ``ParamError`` into ``RecipeError("invalid")``. A row
whose tool is not built keeps no keys (``open_keys``): the plan answers RECIPE_HIDDEN naming the tool first.

Pure Python: nothing here touches the SDK, a socket or the console. Imports of the tool modules are for their shield
constants only (``overrun_s``), so a changed constant changes the budget with it.
"""

from __future__ import annotations

import math
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, ClassVar, Literal

from threeds_mcp.appprobe.request import encode_override_values
from threeds_mcp.buttons import is_button
from threeds_mcp.files.paths import PathError, canonical
from threeds_mcp.gdb.client import CLEANUP_BOUND_S
from threeds_mcp.gdb.inspect import WAIT_OPS, WAIT_POLL_MS_MAX, WAIT_POLL_MS_MIN, WAIT_TIMEOUT_MAX_S
from threeds_mcp.gdb.tools import RESUME_PROOF_LIMIT_S
from threeds_mcp.idents import MAX_IDENT_CHARS
from threeds_mcp.install import threedslink as _tl
from threeds_mcp.link import client as _link
from threeds_mcp.reset_to import PROFILE_NAME
from threeds_mcp.screens import audio as _audio
from threeds_mcp.screens import consent as _consent
from threeds_mcp.screens import stimuli as _stimuli
from threeds_mcp.screens.timing import CLEANUP_LIMIT_S, SHIELD_MARGIN_S
from threeds_mcp.script import SCRIPT_MAX_MS, STEP_MAX_MS, STEP_MIN_MS, ScriptError, step_from_dict

StepKind = Literal["act", "irreversible", "observe", "host"]

LITERAL_MAX = 120  # a log literal or a CSV column value (PLAN 4.10)
NOTE_MAX = 200
PATH_MAX = 200
SEQUENCE_MAX_STEPS = 32
FIELD_PARTS_MAX = 4
WHERE_MAX = 8
SAY_MAX = 200  # ask_human's say (PLAN 4.6)
ASK_TIMEOUT_RANGE = (10, 120)  # ask_human's timeout_s: the guard's confirm cap (PLAN 4.6, G1)
HANG_SECONDS = (2, 120)
# ``n3ds_wait_value``'s poll range and ``n3ds_home_and_back``'s away range. Not imported from those modules: this file is on the
# hook's import path. ``tests/test_recipe_plan.py`` holds them equal.
WAIT_VALUE_POLL_MS = (400, 5000)
AWAY_S = (1, 60)

# The shield constants of PLAN 5.3 rule 5 (``StepType.overrun_s``), taken from the tool modules, not guessed.
GDB_OVERRUN_S = RESUME_PROOF_LIMIT_S + CLEANUP_BOUND_S  # _after_halt_expiry's resume proof + the halted target's checked detach: 11 s
SCREEN_OVERRUN_S = SHIELD_MARGIN_S + CLEANUP_LIMIT_S  # the macro's critical section + the delete of the run's shot: 4 s
# The install runs on the link in a worker thread that cannot be cut (``LinkRunner.run``); its own limit ends it before the tool's
# deadline, so what is left past the deadline is the one frame wait it may be inside (the link's read timeout) plus one poll.
INSTALL_OVERRUN_S = _link.IO_TIMEOUT_S + _link.POLL_S  # 11 s
# The .3dsx send's connect and answer waits run in a worker thread that the gate's cut cannot interrupt (threedslink).
THREEDSX_OVERRUN_S = _tl.CONNECT_TIMEOUT_S + _tl.ANSWER_TIMEOUT_S  # 35 s

OPS = ("==", "!=", "<", "<=", ">", ">=")
ADVANCES = "advances"
GAP_MS_RANGE = (100, 5000)

_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_IDENT = re.compile(rf"[A-Za-z_][A-Za-z0-9_]{{0,{MAX_IDENT_CHARS - 1}}}")
_CONTEXT = re.compile(r"[a-z0-9_]{1,40}")
_TEMPLATE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")  # screens.templates.NAME_RE
INPUT_KINDS = ("cia", "build_id", "text")


class ParamError(ValueError):
    """A step key has a bad value (the text names the key's rule)."""


# ------------------------------------------------------------------ value checks
def _is_int(value: Any) -> bool:
    return type(value) is int  # exact: bool is not int


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def printable(text: str, low: int, high: int, what: str) -> str:
    """``text`` when it is ``low`` to ``high`` printable ASCII characters, else ``ParamError``."""
    if type(text) is not str:
        raise ParamError(f"{what} must be text")
    if not low <= len(text) <= high or any(not 0x20 <= ord(c) < 0x7F for c in text):
        raise ParamError(f"{what} must be {low} to {high} printable ASCII characters")
    return text


def _int(low: int, high: int) -> Callable[[Any], int]:
    def check(value: Any) -> int:
        if not _is_int(value) or not low <= value <= high:
            raise ParamError(f"must be a whole number from {low} to {high}")
        return value

    return check


def _audio_seconds(value: Any) -> float:
    """``n3ds_audio_capture``'s own range for the cable, read at check time (S3): a retuned cap reaches recipes with no edit here. A
    recipe's audio step is the cable or the link (the room microphone is K14's: the schema refuses it), so the bound is the cable's cap
    (K13b ruling 1: a 120 s drift clip needs it); a room step is refused whatever its length."""
    return _number(_audio.MIN_SECONDS, _audio.MAX_CABLE_SECONDS)(value)


def _stimulus_seconds(value: Any) -> float:
    """``n3ds_show_picture`` / ``n3ds_play_sound``'s own range (above 0, at most the sitting's cap), read at check time."""
    if not _is_number(value) or not 0 < value <= _consent.STIMULI_MAX_SECONDS:
        raise ParamError(f"must be a number above 0 and at most {_consent.STIMULI_MAX_SECONDS:g}")
    return value


def _qr_text(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= _stimuli.QR_MAX_CHARS:
        raise ParamError(f"must be text of 1 to {_stimuli.QR_MAX_CHARS} characters")
    return value


def _number(low: float, high: float) -> Callable[[Any], float]:
    def check(value: Any) -> float:
        if not _is_number(value) or not low <= value <= high:
            raise ParamError(f"must be a number from {low} to {high}")
        return value

    return check


def _wait_value(value: Any) -> int:
    """``wait_global``'s ``value``: a whole number the largest global (8 bytes) can hold, signed or not; the tool's own size check follows."""
    if not _is_int(value) or not -(1 << 63) <= value < (1 << 64):
        raise ParamError("must be a whole number that fits 8 bytes")
    return value


def _bool(value: Any) -> bool:
    if type(value) is not bool:
        raise ParamError("must be true or false")
    return value


def _enum(*allowed: Any) -> Callable[[Any], Any]:
    def check(value: Any) -> Any:
        if type(value) not in (str, int) or value not in allowed or type(value) is not type(allowed[0]):
            raise ParamError("must be one of " + ", ".join(repr(a) for a in allowed))
        return value

    return check


def _pattern(regex: re.Pattern[str], what: str) -> Callable[[Any], str]:
    def check(value: Any) -> str:
        if type(value) is not str or regex.fullmatch(value) is None:
            raise ParamError(f"must be {what}")
        return value

    return check


def _absolute_file(what: str) -> Callable[[Any], str]:
    """A picture or sound ``file``: text that is an absolute path (the stimulus tools refuse a relative one mid-run)."""

    def check(value: Any) -> str:
        if type(value) is not str or not value:
            raise ParamError(f"must be {what}")
        if not os.path.isabs(value):
            raise ParamError(f"must be an absolute path to {what}")
        return value

    return check


def _threedsx_args(value: Any) -> list[str]:
    """The args of a threedsx step: a list of at most ``MAX_ARGS`` printable ASCII strings of at most ``MAX_ARG_CHARS`` characters."""
    if not isinstance(value, list) or len(value) > _tl.MAX_ARGS:
        raise ParamError(f"args is a list of at most {_tl.MAX_ARGS} strings")
    for item in value:
        if not isinstance(item, str) or len(item) > _tl.MAX_ARG_CHARS or not item.isascii() or not item.isprintable():
            raise ParamError(f"each arg is printable ASCII text of at most {_tl.MAX_ARG_CHARS} characters")
    return list(value)


def _buttons(value: Any) -> list[str]:
    if type(value) is not list or not 1 <= len(value) <= 8:
        raise ParamError("must be a list of 1 to 8 button names")
    for name in value:
        if type(name) is not str or not is_button(name):
            raise ParamError(f"unknown button {name!r}" if type(name) is str else "button names must be text")
    return list(value)


def _log_path(value: Any) -> str:
    if type(value) is not str or len(value) > PATH_MAX:
        raise ParamError(f"must be an sdmc:/ path of at most {PATH_MAX} characters")
    try:
        return canonical(value)
    except PathError as exc:
        raise ParamError(str(exc)) from exc


def _dir_path(value: Any) -> str:
    """A folder path for ``list``: a canonical ``sdmc:/`` path, a trailing ``/`` allowed and dropped."""
    if type(value) is not str or len(value) > PATH_MAX:
        raise ParamError(f"must be an sdmc:/ path of at most {PATH_MAX} characters")
    try:
        return canonical(value, allow_trailing_slash=True)
    except PathError as exc:
        raise ParamError(str(exc)) from exc


def _logs(value: Any) -> str | list[str]:
    if value == "all":
        return "all"
    if type(value) is not list or not 1 <= len(value) <= 32:
        raise ParamError('must be "all" or a list of 1 to 32 manifest log paths')
    paths = [_log_path(item) for item in value]
    if len({p.casefold() for p in paths}) != len(paths):
        raise ParamError("lists a path twice")
    return paths


def _region(value: Any) -> list[int]:
    if type(value) is not list or len(value) != 4 or not all(_is_int(v) for v in value):
        raise ParamError("must be [x, y, w, h], four whole numbers")
    x, y, w, h = value
    if x < 0 or y < 0 or w < 1 or h < 1 or x + w > 400 or y + h > 240:
        raise ParamError("must lie inside the 400x240 screen with a positive width and height")
    return list(value)


def _sequence(value: Any) -> list[dict[str, Any]]:
    if type(value) is not list or not 1 <= len(value) <= SEQUENCE_MAX_STEPS or not all(type(s) is dict for s in value):
        raise ParamError(f"must be a list of 1 to {SEQUENCE_MAX_STEPS} step tables")
    total = 0
    for item in value:
        if "touch" in item:
            raise ParamError("a sequence takes no touch (use the touch step)")
        for key, field in item.items():
            if key == "buttons":
                _buttons_or_empty(field)
            elif key == "ms":
                if not _is_int(field) or not STEP_MIN_MS <= field <= STEP_MAX_MS:
                    raise ParamError(f"a step's ms must be a whole number from {STEP_MIN_MS} to {STEP_MAX_MS}")
            elif key in ("cpad", "cstick"):
                if type(field) is not list or len(field) != 2 or not all(_is_number(v) and -1 <= v <= 1 for v in field):
                    raise ParamError(f"{key} must be [x, y], each from -1 to 1")
            else:
                raise ParamError(f"unknown sequence step key {key!r}")
        try:
            step_from_dict(item)
        except ScriptError as exc:
            raise ParamError(f"invalid step: {exc}") from exc
        total += item["ms"]
    if total > SCRIPT_MAX_MS:
        raise ParamError(f"the steps add up to {total} ms; the tool's bound is {SCRIPT_MAX_MS}")
    return [dict(item) for item in value]


def _hold_steps(value: Any) -> list[dict[str, Any]]:
    """``hold``'s ``steps``: like ``_sequence``, and a step may touch. HOME is never part of a hold. The manifest's
    ``max_hold_ms`` is the plan's check."""
    if type(value) is not list or not 1 <= len(value) <= SEQUENCE_MAX_STEPS or not all(type(s) is dict for s in value):
        raise ParamError(f"must be a list of 1 to {SEQUENCE_MAX_STEPS} step tables")
    total = 0
    for item in value:
        ms = item.get("ms")
        if not _is_int(ms) or not STEP_MIN_MS <= ms <= STEP_MAX_MS:
            raise ParamError(f"a step's ms must be a whole number from {STEP_MIN_MS} to {STEP_MAX_MS}")
        try:
            parsed = step_from_dict(item)
        except ScriptError as exc:
            raise ParamError(f"invalid step: {exc}") from exc
        if any(name.upper() == "HOME" for name in parsed.buttons):
            raise ParamError("the HOME button is never part of a hold; use the home step")
        total += ms
    if total > SCRIPT_MAX_MS:
        raise ParamError(f"the steps add up to {total} ms; the tool's bound is {SCRIPT_MAX_MS}")
    return [dict(item) for item in value]


def _sample_tables(value: Any) -> list[dict[str, Any]]:
    """``hold``'s ``samples``, the shape only: the plan runs the tool's own ``parse_samples`` with the steps' total."""
    if type(value) is not list or not value or not all(type(s) is dict for s in value):
        raise ParamError("must be a list of {ms, read} or {ms, shot} tables")
    return [dict(item) for item in value]


HOLD_SAME_OPS = ("changed", "same")  # they compare the first and the last sample and take no value


def _hold_check(value: Any) -> dict[str, Any]:
    """``hold``'s ``check``: ``{symbol, op, value?}``."""
    table = _only(value, {"symbol", "op", "value"}, "check")
    name = table.get("symbol")
    if type(name) is not str or _IDENT.fullmatch(name) is None:
        raise ParamError("check needs symbol, a C identifier")
    op = _op(table, HOLD_SAME_OPS)
    if op in HOLD_SAME_OPS:
        if "value" in table:
            raise ParamError(f"{op} takes no value")
        return {"symbol": name, "op": op}
    if "value" not in table:
        raise ParamError("a check needs a value")
    return {"symbol": name, "op": op, "value": _value(table["value"])}


def _buttons_or_empty(value: Any) -> None:
    if type(value) is not list or len(value) > 8 or not all(type(n) is str and is_button(n) for n in value):
        raise ParamError("a step's buttons must be a list of button names")


def _literal(value: Any, what: str = "a literal") -> str:
    return printable(value, 1, LITERAL_MAX, what)


def _value(value: Any) -> int | float | str:
    if type(value) is str:
        return printable(value, 0, LITERAL_MAX, "a text value")
    if _is_int(value):
        if not -(2**63) <= value < 2**64:
            raise ParamError("an integer value must fit 64 bits")
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise ParamError("value must be a number or text")


def _count(value: Any) -> int:
    if not _is_int(value) or not 0 <= value <= 10**9:
        raise ParamError("value must be a whole number from 0 to 1000000000")
    return value


def _only(table: Any, keys: set[str], what: str) -> dict[str, Any]:
    if type(table) is not dict:
        raise ParamError(f"{what} must be a table")
    stray = sorted(set(table) - keys)
    if stray:
        raise ParamError(f"unknown key {stray[0]!r} in {what}")
    return table


NET_COUNT_OPS = ("eq", "ge", "le")  # the fixture check's own operators, not the log checks' OPS
NET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")  # a script, phase, service or exchange name (netfix/script.py)


def _net_route(value: Any) -> str:
    return printable(value, 1, 128, "a route id")


def _net_count(table: Any) -> dict[str, Any]:
    table = _only(table, {"op", "value"}, "faults_served")
    if "op" not in table or "value" not in table:
        raise ParamError("faults_served needs op and value")
    if type(table["op"]) is not str or table["op"] not in NET_COUNT_OPS:
        raise ParamError("op must be one of " + ", ".join(repr(o) for o in NET_COUNT_OPS))
    return {"op": table["op"], "value": _count(table["value"])}


def _op(table: dict[str, Any], extra: tuple[str, ...] = ()) -> str:
    op = table.get("op")
    if type(op) is not str or op not in (*OPS, *extra):
        raise ParamError("op must be one of " + ", ".join(repr(o) for o in (*OPS, *extra)))
    return op


def _symbol(what: str) -> Callable[[Any], str]:
    """A manifest symbol name (a C identifier); a hex address is refused in words, never taken for a name."""

    def check(value: Any) -> str:
        if type(value) is str and re.fullmatch(r"(0[xX][0-9A-Fa-f]+|[0-9]+)", value):
            raise ParamError(f"must be a manifest symbol name, not an address ({what})")
        if type(value) is not str or _IDENT.fullmatch(value) is None:
            raise ParamError(f"must be a manifest symbol name (a C identifier, {what})")
        return value

    return check


def _function(what: str) -> Callable[[Any], str]:
    """A function name declared in the manifest's ``[break_at] names`` (a C identifier); the plan checks the declaration."""

    def check(value: Any) -> str:
        if type(value) is str and re.fullmatch(r"(0[xX][0-9A-Fa-f]+|[0-9]+)", value):
            raise ParamError(f"must be a declared function name, not an address ({what})")
        if type(value) is not str or _IDENT.fullmatch(value) is None:
            raise ParamError(f"must be a declared function name (a C identifier, {what})")
        return value

    return check


def _say(value: Any) -> str:
    """``ask_human``'s ``say``: one sentence, printable ASCII (no newline can pass that), 1 to 200 characters."""
    return printable(value, 1, SAY_MAX, "say")


def _override_values(value: Any) -> dict[str, Any]:
    """``override``'s ``values``: the tool's own table and range check (``encode_override_values``), run at parse time;
    ``mic_file`` and ``camera_file`` are absolute paths, as a ``sound`` or ``picture`` step's ``file`` is."""
    if type(value) is not dict:
        raise ParamError("must be a table of override values")
    rest = dict(value)
    for key, what in (("mic_file", "a sound file"), ("camera_file", "a picture file")):
        if key not in rest:
            continue
        try:
            _absolute_file(what)(rest.pop(key))
        except ParamError as exc:
            raise ParamError(f"{key} {exc}") from exc
    try:
        if rest or not value:
            encode_override_values(rest)
    except ValueError as exc:
        raise ParamError(str(exc)) from exc
    return dict(value)


def check_var(value: Any) -> dict[str, Any]:
    """``var``'s ``check``: ``{op, value}`` on the bytes read, a number or text (no ``advances``: one read)."""
    table = _only(value, {"op", "value"}, "check")
    if "value" not in table:
        raise ParamError("a check needs a value")
    return {"op": _op(table), "value": _value(table["value"])}


def check_memory(value: Any) -> dict[str, Any]:
    """``expect_memory``'s ``check`` (PLAN 4.9): ``{op, value}`` or ``{op = "advances", gap_ms}``."""
    table = _only(value, {"op", "value", "gap_ms"}, "check")
    op = _op(table, (ADVANCES,))
    if op == ADVANCES:
        if "value" in table:
            raise ParamError("advances takes gap_ms, not value")
        gap = table.get("gap_ms")
        low, high = GAP_MS_RANGE
        if not _is_int(gap) or not low <= gap <= high:
            raise ParamError(f"advances needs gap_ms, a whole number from {low} to {high}")
        return {"op": op, "gap_ms": gap}
    if "gap_ms" in table:
        raise ParamError("gap_ms is for op = \"advances\" only")
    if "value" not in table:
        raise ParamError("a check needs a value")
    return {"op": op, "value": _value(table["value"])}


def _compare(table: Any, what: str) -> dict[str, Any]:
    table = _only(table, {"op", "value"}, what)
    if "value" not in table:
        raise ParamError(f"{what} needs a value")
    return {"op": _op(table), "value": _count(table["value"])}


NUMBER_WHICH = ("all", "any", "last")
SKIP_MAX = 100
MIN_LINES_MAX = 1000


def _number_check(body: Any) -> dict[str, Any]:
    """``number``: the figure right after a text in each line of the window; ``skip_first``/``skip_last`` drop edge lines,
    ``min_lines`` is the fewest lines that must be left."""
    table = _only(body, {"after", "op", "value", "which", "skip_first", "skip_last", "min_lines"}, "number")
    if "after" not in table:
        raise ParamError("number needs after")
    if "value" not in table:
        raise ParamError("number needs a value")
    value = table["value"]
    if not _is_number(value):
        raise ParamError("number's value must be a whole or decimal number")
    which = table.get("which", "all")
    if type(which) is not str or which not in NUMBER_WHICH:
        raise ParamError("which must be one of " + ", ".join(repr(w) for w in NUMBER_WHICH))
    out: dict[str, Any] = {"after": _literal(table["after"], "after"), "op": _op(table), "value": value, "which": which}
    for key in ("skip_first", "skip_last"):
        skip = table.get(key, 0)
        if not _is_int(skip) or not 0 <= skip <= SKIP_MAX:
            raise ParamError(f"{key} must be a whole number from 0 to {SKIP_MAX}")
        out[key] = skip
    least = table.get("min_lines", 1)
    if not _is_int(least) or not 1 <= least <= MIN_LINES_MAX:
        raise ParamError(f"min_lines must be a whole number from 1 to {MIN_LINES_MAX}")
    out["min_lines"] = least
    return out


def check_log(value: Any) -> dict[str, Any]:
    """``expect_log``'s ``check``: exactly one of ``contains``, ``absent``, ``lines``, ``csv_count``, ``number``."""
    table = _only(value, {"contains", "absent", "lines", "csv_count", "number"}, "check")
    if len(table) != 1:
        raise ParamError("a check names exactly one of contains, absent, lines, csv_count, number")
    ((key, body),) = table.items()
    if key in ("contains", "absent"):
        return {key: _literal(body, f"{key}")}
    if key == "lines":
        return {key: _compare(body, "lines")}
    if key == "number":
        return {key: _number_check(body)}
    csv = _only(body, {"where", "op", "value"}, "csv_count")
    where = csv.get("where")
    if type(where) is not dict or not 1 <= len(where) <= WHERE_MAX:
        raise ParamError(f"where must be a table of 1 to {WHERE_MAX} column = literal pairs")
    for column, literal in where.items():
        if _IDENT.fullmatch(column) is None:
            raise ParamError(f"column {column!r} is not a plain column name")
        printable(literal, 0, LITERAL_MAX, f"the literal of column {column!r}")
    if "value" not in csv:
        raise ParamError("csv_count needs a value")
    return {key: {"where": dict(where), "op": _op(csv), "value": _count(csv["value"])}}


def check_probe(value: Any) -> dict[str, Any]:
    """``expect_probe``'s ``check``: ``{field, op, value}`` on a dotted data field (at most 4 parts)."""
    table = _only(value, {"field", "op", "value"}, "check")
    name = table.get("field")
    if type(name) is not str or not 1 <= len(name.split(".")) <= FIELD_PARTS_MAX or any(
        _IDENT.fullmatch(part) is None for part in name.split(".")
    ):
        raise ParamError(f"field must be a dotted name of at most {FIELD_PARTS_MAX} parts")
    if "value" not in table:
        raise ParamError("a check needs a value")
    return {"field": name, "op": _op(table), "value": _value(table["value"])}




# ------------------------------------------------------------------ the table
@dataclass(frozen=True)
class Param:
    """One step key: its check, whether it is required, and the input kinds it accepts as a whole value."""

    name: str
    check: Callable[[Any], Any]
    required: bool = False
    inputs: frozenset[str] = frozenset()  # the `[inputs]` kinds `{ input = "name" }` must stand for here (non-empty: only an input)


@dataclass(frozen=True)
class StepType:
    """One row of PLAN 4.6 (the contract of PLAN 8 with its v5 and v6 additions)."""

    online_free: ClassVar[bool] = True  # D20: no kind or key matches IP4's pattern; tests/test_recipe_step_names.py holds it

    do: str
    tools: tuple[str, ...]  # the only tools this type may call, in call order (mark: exists, get); crash_check: its two legs
    kind: StepKind | None  # None: a refused row
    observation: bool  # may carry on_fail = "continue"
    timed_ok: bool
    held: bool  # PLAN 4.6.4
    proves_closed: bool  # PLAN 4.6.4 (processes: only when the name is absent)
    rev3: bool  # listed in tools/r14_kinds.txt (R14 f); tests/test_r14_kinds.py holds the two equal
    local: bool  # an H step on a LOCAL tool (picture, sound): checks 5 to 7 skipped (PLAN 5.2.1)
    built: bool  # False: RECIPE_HIDDEN naming the tool until it registers (D21)
    overrun_s: float  # the tool's shield past its deadline (PLAN 5.3 rule 5)
    test_app_only: bool = False  # clock, the Phase 1 launch form
    params: tuple[Param, ...] = ()
    final_ok: bool = False  # may appear in [[finally]] (PLAN 4.7: cleanup and observation only)
    live_log: bool = False  # reads a log while the app runs: needs the flag log_read_running (health)
    needs_catch: bool = False  # v5 (S1): break, watchpoint, var, hang (crash_check left it in v6, S8)
    no_catch: bool = False  # v5 (S1): install, save_copy, kit_save (R1.7 refuses them under a catch)
    opens_catch: bool = False  # v5 (B2): catch; launch when its catch resolves true (the schema decides per step)
    may_stop_catch: bool = False  # v6 (S1): break; watchpoint when on is true (the schema decides per step)
    refused: str = ""  # non-empty: RECIPE_INVALID with this text (return_to, cheats)
    retired_keys: tuple[tuple[str, str], ...] = ()  # (key, text): the key is RECIPE_INVALID with this text
    open_keys: bool = False  # an unbuilt row takes its keys unchecked: the plan answers HIDDEN before any is read

    @property
    def keys(self) -> frozenset[str]:
        """The step-specific keys."""
        return frozenset(p.name for p in self.params)


_LOG = Param("log", _log_path, required=True)
_HOLD = Param("hold_ms", _int(STEP_MIN_MS, 10_000))
_NONE: tuple[Param, ...] = ()


def _t(do: str, tools: tuple[str, ...], kind: StepKind | None, **kw: Any) -> tuple[str, StepType]:
    kw.setdefault("observation", kind == "observe")
    for name in ("timed_ok", "held", "proves_closed", "rev3", "local"):
        kw.setdefault(name, False)
    kw.setdefault("built", True)
    kw.setdefault("overrun_s", 0.0)
    return do, StepType(do, tools, kind, **kw)


def _unbuilt(do: str, tool: str, kind: StepKind, **kw: Any) -> tuple[str, StepType]:
    """A kind whose tool is not built: kept in the table so R14 (f) sees it by its ``do`` (D21)."""
    return _t(do, (tool,), kind, built=False, open_keys=True, **kw)


STEP_TYPES: Mapping[str, StepType] = MappingProxyType(dict([
    _t("install", ("n3ds_title_install",), "irreversible", proves_closed=True, overrun_s=INSTALL_OVERRUN_S, no_catch=True,
       params=(Param("path", _pattern(re.compile(r".+"), "a path"), True, frozenset({"cia"})),
               Param("replace", _enum("own")),
               Param("apps_closed", _bool)),
       retired_keys=(("route", "the link has one install route; leave route out"),)),
    _t("launch", ("n3ds_launch",), "act", timed_ok=True, overrun_s=GDB_OVERRUN_S, opens_catch=True,
       params=(Param("catch", _bool),)),
    _t("catch", ("n3ds_launch",), "act", overrun_s=GDB_OVERRUN_S, opens_catch=True),
    _t("catch_end", ("n3ds_catch_end",), "act", overrun_s=GDB_OVERRUN_S, proves_closed=False, final_ok=True,
       params=(Param("kill_if_stopped", _bool),)),
    _t("close", ("n3ds_kill",), "irreversible", proves_closed=True, overrun_s=GDB_OVERRUN_S, final_ok=True,
       retired_keys=(("tool_app", "close has no tool_app now; it closes the app"),)),
    _t("return_to", (), None, refused="return_to is retired: use home"),
    _t("processes", ("n3ds_processes",), "observe", proves_closed=True, overrun_s=GDB_OVERRUN_S, final_ok=True),
    _t("context", ("n3ds_context",), "act", overrun_s=GDB_OVERRUN_S,
       params=(Param("name", _pattern(_CONTEXT, "a context name"), True),)),
    _t("press", ("n3ds_press",), "act", timed_ok=True, params=(Param("buttons", _buttons, True), _HOLD)),
    _t("sequence", ("n3ds_sequence",), "act", timed_ok=True, params=(Param("steps", _sequence, True),)),
    _t("touch", ("n3ds_touch",), "act", timed_ok=True,
       params=(Param("x", _int(0, 319), True), Param("y", _int(0, 239), True), _HOLD)),
    _t("swipe", ("n3ds_swipe",), "act", timed_ok=True,
       params=(Param("x0", _int(0, 319), True), Param("y0", _int(0, 239), True), Param("x1", _int(0, 319), True),
               Param("y1", _int(0, 239), True), Param("ms", _int(100, 9800), True))),
    _t("home", ("n3ds_home",), "act", timed_ok=True),
    _t("hold", ("n3ds_hold",), "act", overrun_s=GDB_OVERRUN_S,
       params=(Param("steps", _hold_steps, True), Param("samples", _sample_tables), Param("check", _hold_check))),
    _t("health", ("n3ds_ir_health",), "observe", held=True, live_log=True),
    _t("sleep", (), "host", timed_ok=True, final_ok=True, params=(Param("seconds", _number(0.1, 60), True),)),
    _t("screenshot", ("n3ds_screenshot",), "observe", overrun_s=SCREEN_OVERRUN_S,
       params=(Param("which", _enum("top", "bottom", "both")), Param("right_eye", _bool), Param("scale", _enum(1, 2, 4)))),
    _t("wait_change", ("n3ds_wait_for_change",), "observe", overrun_s=SCREEN_OVERRUN_S,
       params=(Param("region", _region, True), Param("timeout", _number(1, 150)), Param("screen", _enum("top", "bottom")),
               Param("threshold", _number(0, 255)), Param("settle", _bool), Param("image", _enum("none", "region", "screen")),
               Param("scale", _enum(1, 2, 4)))),
    _t("expect_screen", ("n3ds_wait_for",), "observe", overrun_s=SCREEN_OVERRUN_S,
       params=(Param("template", _pattern(_TEMPLATE, "a template name"), True), Param("timeout", _number(1, 150)))),
    _t("expect_memory", ("n3ds_peek",), "observe", overrun_s=GDB_OVERRUN_S, final_ok=True,
       params=(Param("symbol", _pattern(_IDENT, "a C identifier"), True), Param("check", check_memory, True))),
    _t("build", ("n3ds_peek",), "observe", overrun_s=GDB_OVERRUN_S, final_ok=True),
    _t("clock", ("n3ds_clock_refresh",), "observe", overrun_s=GDB_OVERRUN_S, test_app_only=True),
    _t("mark", ("n3ds_exists", "n3ds_get"), "observe", held=True, final_ok=True, params=(_LOG,)),
    _t("expect_log", ("n3ds_get",), "observe", held=True, final_ok=True,
       params=(_LOG, Param("check", check_log, True), Param("since", _enum("mark", "file"), True))),
    _t("expect_probe", ("n3ds_probe_status", "n3ds_probe_counters", "n3ds_probe_log"), "observe", final_ok=True,
       params=(Param("what", _enum("status", "counters", "log"), True), Param("check", check_probe))),
    _t("pull", ("n3ds_get",), "observe", held=True, final_ok=True, params=(Param("logs", _logs, True),)),
    _t("list", ("n3ds_ls",), "observe", params=(Param("path", _dir_path, True),)),
    _t("save_copy", ("n3ds_save_copy",), "observe", final_ok=True, no_catch=True,
       retired_keys=(("via", "save_copy takes no via: use the kit_save step"),)),
    _unbuilt("kit_save", "n3ds_kit_save", "observe", rev3=True, no_catch=True),
    _t("camera", ("n3ds_camera_frame",), "observe", final_ok=True),
    _t("crash_check", ("n3ds_catch_log", "n3ds_errf_check"), "irreversible", overrun_s=GDB_OVERRUN_S),
    _t("hang", ("n3ds_hang_check",), "act", overrun_s=GDB_OVERRUN_S, needs_catch=True,
       params=(Param("seconds", _int(*HANG_SECONDS)), Param("source", _enum("auto", "shots", "stream", "probe")),
               Param("expect", _enum("hung", "alive")))),
    _t("break", ("n3ds_break",), "act", rev3=True, overrun_s=GDB_OVERRUN_S, needs_catch=True, may_stop_catch=True,
       params=(Param("at", _function("break.at"), True), Param("on", _bool))),
    _t("watchpoint", ("n3ds_watchpoint",), "act", rev3=True, overrun_s=GDB_OVERRUN_S, needs_catch=True, may_stop_catch=True,
       params=(Param("var", _symbol("watchpoint.var"), True), Param("kind", _enum("write", "read", "access")),
               Param("on", _bool), Param("size", _enum(1, 2, 4)))),
    _t("var", ("n3ds_var",), "observe", overrun_s=GDB_OVERRUN_S, needs_catch=True,
       params=(Param("name", _symbol("var.name"), True), Param("offset", _int(0, 1 << 20)), Param("length", _int(0, 4096)),
               Param("check", check_var, True))),
    _t("wait_global", ("n3ds_wait_for_global",), "observe", overrun_s=GDB_OVERRUN_S, needs_catch=True,
       params=(Param("name", _symbol("wait_global.name"), True), Param("op", _enum(*WAIT_OPS)), Param("value", _wait_value),
               Param("timeout_s", _int(1, int(WAIT_TIMEOUT_MAX_S))), Param("poll_ms", _int(WAIT_POLL_MS_MIN, WAIT_POLL_MS_MAX)))),
    _t("wait_value", ("n3ds_wait_value",), "observe", overrun_s=GDB_OVERRUN_S,
       params=(Param("name", _symbol("wait_value.name"), True), Param("op", _enum(*WAIT_OPS)), Param("value", _wait_value),
               Param("timeout_s", _int(1, int(WAIT_TIMEOUT_MAX_S))), Param("poll_ms", _int(*WAIT_VALUE_POLL_MS)),
               Param("already_ok", _bool))),
    _t("home_back", ("n3ds_home_and_back",), "act", overrun_s=GDB_OVERRUN_S, params=(Param("away_s", _number(*AWAY_S)),)),
    _t("override", ("n3ds_probe_override",), "act", params=(Param("values", _override_values, True),)),
    _t("override_clear", ("n3ds_probe_override_clear",), "act", final_ok=True),
    _t("script", ("n3ds_probe_script",), "act",
       params=(Param("file", _pattern(re.compile(r".+"), "a script file path"), True, frozenset({"text"})),)),
    _t("reset", ("n3ds_reset_to",), "irreversible", no_catch=True, overrun_s=max(GDB_OVERRUN_S, INSTALL_OVERRUN_S),
       params=(Param("profile", _pattern(PROFILE_NAME, "a profile name"), True),)),
    _t("threedsx", ("n3ds_3dsx_run",), "irreversible", no_catch=True, overrun_s=THREEDSX_OVERRUN_S,
       params=(Param("file", _pattern(re.compile(r".+"), "a .3dsx file path"), True, frozenset({"text"})),
               Param("args", _threedsx_args), Param("stdio", _bool)),
       retired_keys=(("route", "the threedsx step always uses route 3dslink"),)),
    _unbuilt("plugin", "n3ds_plugin_run", "irreversible", rev3=True),
    _unbuilt("mod", "n3ds_mod_run", "irreversible", rev3=True),
    _t("audio", ("n3ds_audio_capture",), "observe",
       params=(Param("seconds", _audio_seconds), Param("input", _enum("cable", "room", "link")))),
    _t("picture", ("n3ds_show_picture",), "host", local=True,
       params=(Param("file", _absolute_file("a picture file")), Param("qr_text", _qr_text), Param("seconds", _stimulus_seconds))),
    _t("sound", ("n3ds_play_sound",), "host", local=True,
       params=(Param("file", _absolute_file("a sound file")), Param("tone_hz", _int(_stimuli.TONE_HZ_MIN, _stimuli.TONE_HZ_MAX)),
               Param("seconds", _stimulus_seconds))),
    _unbuilt("mem_read", "n3ds_mem_read", "observe", rev3=True),
    _unbuilt("mem_search", "n3ds_mem_search", "observe", rev3=True),
    _unbuilt("mem_write", "n3ds_mem_write", "irreversible", rev3=True),
    _unbuilt("mem_freeze", "n3ds_mem_freeze", "irreversible", rev3=True),
    _t("cheats", (), None, rev3=True, refused="cheats is reserved and always refused"),
    _t("preflight", ("n3ds_preflight",), "observe"),
    _t("soak_summary", ("n3ds_soak_summary",), "observe", final_ok=True, local=True),
    _t("ask_human", (), "act", final_ok=False,
       params=(Param("say", _say, True), Param("timeout_s", _int(*ASK_TIMEOUT_RANGE)), Param("drops_link", _bool))),
    # B5: a stub network service on this computer for your own app's test server. ``script`` starts it (and puts its address
    # file on the card), ``phase`` switches or clears a fault phase; the recipe runner's end stops it.
    _t("net_fixture", ("n3ds_net_fixture", "n3ds_put"), "act", rev3=True,
       params=(Param("script", _pattern(NET_NAME, "a script name")),
               Param("phase", _pattern(re.compile(f"(?:{NET_NAME.pattern})?"), "a phase name, or empty to clear")))),
    _t("expect_net", ("n3ds_net_fixture",), "observe", final_ok=False, rev3=True,
       params=(Param("service", _pattern(NET_NAME, "a service name"), True), Param("route", _net_route),
               Param("exchange", _pattern(NET_NAME, "an exchange name")), Param("count", _count),
               Param("op", _enum(*NET_COUNT_OPS)), Param("since", _enum("start", "last")), Param("unexpected_ok", _bool),
               Param("faults_served", _net_count))),
]))

# Retired or never-a-step names: a ``do`` that is not in the table but gets its own words (PLAN 4.6, 4.6.3).
RETIRED_DO: Mapping[str, str] = MappingProxyType({"replay": "replay is retired: use script"})
# D20 (IP4's pattern): no step goes online, whatever registers later.
ONLINE_DO = re.compile(r"online|multiplayer|matchmak|trade|leaderboard|netplay|friend", re.IGNORECASE)

# The steps that change what is in front of the console or whether the app runs (PLAN 4.6.4: input at HOME can start a title).
INPUT_STEPS = frozenset({"press", "sequence", "touch", "swipe", "home", "home_back", "hold"})
# After a proof, only these A or I steps may come before a held read (they cannot start the app; v4: close and install).
PROOF_SAFE_STEPS = frozenset({"close", "install"})
# A screen step needs a context set first by one of these (PLAN 4.6.1).
CONTEXT_SETTERS = frozenset({"context", "launch", "catch"})
SCREEN_STEPS = frozenset({"screenshot", "wait_change", "expect_screen"})
# The steps a ``[[repeat]]`` body may hold (A6): observe and probe kinds only, ``wait_global`` among them (A6:412).
REPEAT_KINDS = frozenset({"screenshot", "expect_probe", "hang", "health", "preflight", "var", "wait_global"})
REPEAT_EVERY_RANGE = (1, 60)
FSMATRIX_NAME = "fsmatrix.csv"  # always held, whatever log_read_running says (PLAN 4.6.4, review 2 m8)


SAVE_WRITE_OPS = ("in", "ext_in", "wipe")


def needs_irreversible(step: Any) -> bool:
    """True when ``step`` changes the console for good and so needs the recipe header ``needs = ["irreversible"]``."""
    return step.type.built and (step.do in {"reset", "threedsx", "plugin", "mod"}
                                or (step.do == "kit_save" and step.params.get("op") in SAVE_WRITE_OPS))


def acts(do: str) -> bool:
    """True for a step whose kind is A or I (the ``StepTag.acts`` of PLAN 8); ``crash_check`` counts on its errf leg only."""
    return STEP_TYPES[do].kind in ("act", "irreversible")
