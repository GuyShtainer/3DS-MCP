"""The recipe schema and its strict loader (PLAN 4.1-4.11 step 1 with the v4 to v6 rules; frozen contract in PLAN 8).

A recipe is a safety input like a manifest: ``tomllib`` only, unknown keys refused (named), every value type- and
range-checked, no expressions. ``parse_recipe`` is PLAN 4.11 step 1 and raises ``RecipeError("invalid", ...)`` (or
``"hidden"`` for a ``needs`` name this runner does not have); the later steps (match
the manifest, match the server, inputs) are ``recipes.plan``. Nothing here reads a file, a socket or the console.
"""

from __future__ import annotations

import hashlib
import re
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from threeds_mcp.recipes.steps import (
    CONTEXT_SETTERS,
    FSMATRIX_NAME,
    INPUT_KINDS,
    NOTE_MAX,
    ONLINE_DO,
    PROOF_SAFE_STEPS,
    REPEAT_EVERY_RANGE,
    REPEAT_KINDS,
    RETIRED_DO,
    SCREEN_STEPS,
    STEP_TYPES,
    ParamError,
    StepKind,
    StepType,
    acts,
    needs_irreversible,
    printable,
)

FORMAT_VERSION = 1
MAX_RECIPE_BYTES = 64 * 1024
MAX_STEPS = 64
MAX_FINALLY = 16
MAX_INPUTS = 16
TITLE_MAX = 80
RUN_S_RANGE = (300, 10_800)
RUN_S_DEFAULT = 3600
REPEAT_TIMES = (1, 120)  # [[repeat]] times (K23, A6)
REPEAT_EVERY_S = (10, 600)  # [[repeat]] every_s
REPEAT_BODY_MAX = 8  # steps in a [[repeat.step]] body
REPEAT_UNROLLED_MAX = 1024  # steps the plan unrolls a block into
NEEDS_KNOWN = frozenset({"repeat", "irreversible"})  # the features this runner has; any other name in ``needs`` is RECIPE_HIDDEN (D21)
LOG_READ_RUNNING = "log_read_running"
GDB_KILL = "gdb_kill"

_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_TITLE_ID = re.compile(r"[0-9A-Fa-f]{16}")
CONSOLE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_DIGEST = re.compile(r"[0-9A-Fa-f]{64}")
_EMU_START = re.compile(r"[a-z0-9][a-z0-9-]{0,39}/[a-z0-9][a-z0-9-]{0,39}")
_BUILD_ID = re.compile(r"[0-9A-Za-z._+-]{1,64}")
_HEADER_KEYS = frozenset({"format", "name", "revision", "title", "app", "title_id", "manifest_digest", "max_run_s", "catch",
                          "build", "inputs", "step", "finally", "needs", "repeat", "emu_start"})  # fmt: skip
# Header keys the format reserves or retired: each answers in its own words instead of "unknown key".
_RETIRED_HEADER = {
    "console": "the console is chosen at n3ds_recipe_start, not in the recipe",
    "diff": "diff the finished run: call n3ds_run_diff after n3ds_recipe_end",
}  # RECIPE_INVALID (PLAN 4.2)
_COMMON_KEYS = frozenset({"do", "id", "note", "on_fail", "timed", "console", "skip_if_hidden"})
_REPEAT_KEYS = frozenset({"times", "every_s", "step"})
_BUILD_KEYS = frozenset({"expect", "input", "require_proven"})
_INPUT_KEYS = frozenset({"kind", "required", "note"})

ErrorCode = Literal["invalid", "mismatch", "hidden", "ambiguous", "unreadable", "bad_argument", "flag_off"]


class RecipeError(ValueError):
    """A recipe is refused. ``code`` maps to the reason at the tool: invalid -> RECIPE_INVALID, mismatch ->
    RECIPE_MISMATCH, hidden -> RECIPE_HIDDEN, bad_argument -> BAD_ARGUMENT (a step's arguments or the run inputs,
    PLAN 4.11 steps 3-4; added to the frozen list), flag_off -> FLAG_OFF (a flag check of the static checks, PLAN 4.6.1
    v6: the recipe is well formed; K7-1 adds the code, PLAN 8 has none for it), ambiguous and unreadable -> the loader's
    own refusals."""

    def __init__(self, code: ErrorCode, text: str) -> None:
        super().__init__(text)
        self.code: ErrorCode = code
        self.text = text


def _bad(text: str) -> RecipeError:
    return RecipeError("invalid", text)


@dataclass(frozen=True)
class InputRef:
    """A whole-value reference to a run input: ``path = { input = "cia" }``."""

    name: str


@dataclass(frozen=True)
class InputSpec:
    """A declared run input."""

    kind: Literal["cia", "build_id", "text"]
    required: bool
    note: str


@dataclass(frozen=True)
class Step:
    """One validated step. ``index`` counts main then finally steps (0-based, one sequence), as ``StepTag.index`` does."""

    index: int
    id: str
    do: str
    params: Mapping[str, Any]  # validated per type; inputs still as InputRef
    on_fail: Literal["stop", "continue"]
    timed: str | None
    final: bool
    console: str | None = None  # the step's console key, checked against the run's pin at start; never passed to a tool
    skip_if_hidden: bool = False
    note: str = ""
    every: int = 1  # a [[repeat.step]] step runs on passes 0, every, 2 * every, ... (A6); 1 for every other step

    @property
    def type(self) -> StepType:
        """The step's row in ``STEP_TYPES``."""
        return STEP_TYPES[self.do]


@dataclass(frozen=True)
class RepeatBlock:
    """``[[repeat]]`` (K23, A6): ``times`` passes ``every_s`` apart over ``body`` (at most 8 observe and probe steps)."""

    times: int
    every_s: int
    body: tuple[Step, ...]


@dataclass(frozen=True)
class BuildRule:
    """``[build]``: how the recipe is keyed on the build id (PLAN 4.3)."""

    expect: Literal["input", "any", "none"]
    input: str | None
    require_proven: bool


@dataclass(frozen=True)
class Recipe:
    """A parsed recipe. ``sha256`` is of the exact bytes read."""

    format: int
    name: str
    revision: int
    title: str
    app: str
    title_id: str  # upper case
    manifest_digest: str | None  # lower case
    max_run_s: float
    build: BuildRule
    inputs: Mapping[str, InputSpec]
    steps: tuple[Step, ...]
    final: tuple[Step, ...]
    sha256: str
    catch: bool = False  # the header's catch: the default of every launch step's catch key (PLAN 4.2)
    repeat: RepeatBlock | None = None  # K23: runs after the main list, before the finally
    emu_start: str | None = None  # EMU-STATES: "<set>/<name>" of the saved emulator state the emulator half starts from (the console ignores it)

    @property
    def all_steps(self) -> tuple[Step, ...]:
        """Main, then the repeat body (as written), then finally."""
        return self.steps + (self.repeat.body if self.repeat is not None else ()) + self.final

    @property
    def keyed_from(self) -> int:
        """Index in ``steps`` where the build's keyed span starts: the last ``install`` step, else 0 (PLAN 4.3)."""
        last = [i for i, s in enumerate(self.steps) if s.do == "install"]
        return last[-1] if last else 0


# ------------------------------------------------------------------ small helpers
def _expect(table: Mapping[str, Any], key: str, kind: type, where: str, *, required: bool = False, default: Any = None) -> Any:
    if key not in table:
        if required:
            raise _bad(f"{where}: missing required key {key!r}")
        return default
    value = table[key]
    if type(value) is not kind:  # exact: bool is not int, dates are not text
        raise _bad(f"{where}: key {key!r} must be {kind.__name__}")
    return value


def _no_unknown(table: Mapping[str, Any], allowed: frozenset[str] | set[str], where: str) -> None:
    for key in table:
        if key not in allowed:
            raise _bad(f"{where}: unknown key {_shown(key)}")


def _shown(value: object) -> str:
    return repr("".join(c if 0x20 <= ord(c) < 0x7F else "?" for c in str(value)[:40]))


def _walk_strings(value: Any, where: str = "recipe") -> None:
    """Every string, key or value, anywhere in the file is printable ASCII (PLAN 4.1)."""
    if isinstance(value, str):
        if any(not 0x20 <= ord(c) < 0x7F for c in value):
            raise _bad(f"{where}: text must be printable ASCII")
    elif isinstance(value, dict):
        for key, item in value.items():
            _walk_strings(key, where)
            _walk_strings(item, where)
    elif isinstance(value, list):
        for item in value:
            _walk_strings(item, where)


def _text(table: Mapping[str, Any], key: str, where: str, high: int, *, required: bool = False) -> str:
    value = _expect(table, key, str, where, required=required, default="")
    try:
        return printable(value, 0 if not required else 1, high, f"{where}: {key}")
    except ParamError as exc:
        raise _bad(str(exc)) from exc


# ------------------------------------------------------------------ parse
def parse_recipe(name: str, data: bytes, *, log_read_running: bool = False) -> Recipe:
    """PLAN 4.11 step 1: size, text, unknown keys, types and ranges, ``format``, ``name`` = stem, ids, per-type keys,
    inputs as whole values, retired and reserved kinds, windows, the catch rules, held-step order, ``since``. Raises
    ``RecipeError("invalid")``, or ``"hidden"`` for the reserved ``needs`` and ``[[repeat]]``.

    ``name`` is the file stem. ``log_read_running`` is the flag of that name: when on, the held-step order is not
    enforced for ordinary logs (it still is for ``fsmatrix.csv`` and for nothing else a flag can lift)."""
    if len(data) > MAX_RECIPE_BYTES:
        raise _bad(f"recipe is larger than {MAX_RECIPE_BYTES} bytes")
    try:
        text = data.decode("utf-8")
        table = tomllib.loads(text)
    except UnicodeDecodeError:
        raise _bad("recipe is not UTF-8") from None
    except tomllib.TOMLDecodeError as exc:
        raise _bad(f"recipe is not valid TOML: {exc}") from None
    _walk_strings(table)
    for key, why in _RETIRED_HEADER.items():
        if key in table:
            raise _bad(f"recipe: {key!r} is not a format 1 key ({why})")
    _no_unknown(table, _HEADER_KEYS, "recipe")

    version = _expect(table, "format", int, "recipe", required=True)
    if version != FORMAT_VERSION:
        raise _bad(f"format {version}; this server reads {FORMAT_VERSION}")
    if _expect(table, "name", str, "recipe", required=True) != name:
        raise _bad("name must equal the file name")
    if _SLUG.fullmatch(name) is None:
        raise _bad("a recipe name is 1 to 32 characters of a-z 0-9 _ -")
    revision = _expect(table, "revision", int, "recipe", required=True)
    if revision < 1:
        raise _bad("revision must be 1 or more")
    title = _text(table, "title", "recipe", TITLE_MAX)
    app = _expect(table, "app", str, "recipe", required=True)
    if _SLUG.fullmatch(app) is None:
        raise _bad("app must be a manifest name (1 to 32 characters of a-z 0-9 _ -)")
    title_id = _expect(table, "title_id", str, "recipe", required=True)
    if _TITLE_ID.fullmatch(title_id) is None:
        raise _bad("title_id must be 16 hex digits")
    digest = _expect(table, "manifest_digest", str, "recipe")
    if digest is not None and _DIGEST.fullmatch(digest) is None:
        raise _bad("manifest_digest must be 64 hex digits (the manifest's widening digest)")
    max_run = _expect(table, "max_run_s", int, "recipe", default=RUN_S_DEFAULT)
    if not RUN_S_RANGE[0] <= max_run <= RUN_S_RANGE[1]:
        raise _bad(f"max_run_s must be {RUN_S_RANGE[0]} to {RUN_S_RANGE[1]}")
    catch = _expect(table, "catch", bool, "recipe", default=False)
    needs = _needs(table.get("needs"))
    emu_start = _expect(table, "emu_start", str, "recipe")
    if emu_start is not None and _EMU_START.fullmatch(emu_start) is None:
        raise _bad("recipe: emu_start is <set>/<name> (lowercase letters, digits and '-')")

    inputs = _inputs(table.get("inputs", {}))
    build = _build(table.get("build"), inputs)
    main = _steps(table.get("step"), inputs, final=False, start=0)
    repeat = _repeat(table.get("repeat"), inputs, len(main)) if "repeat" in table else None
    if repeat is not None and "repeat" not in needs:
        raise _bad('a recipe with [[repeat]] declares needs = ["repeat"]')
    body = list(repeat.body) if repeat is not None else []
    final = _steps(table.get("finally", []), inputs, final=True, start=len(main) + len(body), allow_empty=True)
    if "irreversible" not in needs:
        unguarded = next((st for st in [*main, *body, *final] if needs_irreversible(st)), None)
        if unguarded is not None:
            raise _bad(f'step {unguarded.id!r} ({unguarded.do}) changes the console for good: the recipe declares needs = ["irreversible"]')

    flow = main + body  # the body runs after the main list: the catch, context, since and held-order rules follow that order
    _unique_ids(flow + final)
    if repeat is not None:  # N2: a written id that looks like a pass occurrence's (<id>-p<k>) could collide with one after the unroll
        clash = next((st.id for st in flow + final if re.search(r"-p\d+$", st.id)), None)
        if clash is not None:
            raise _bad(f"step id {clash!r} ends in -p<number>: with [[repeat]] that form names a pass occurrence")
    _windows(main)
    catch_rules(flow, final, catch)
    _since_marks(flow, final)
    _context_before_screen(flow)
    held = held_order_issues(flow, flag_on=log_read_running) + held_order_issues(final, flag_on=log_read_running)
    if held:
        raise _bad(held[0])
    return Recipe(version, name, revision, title, app, title_id.upper(), digest.lower() if digest else None,
                  float(max_run), build, inputs, tuple(main), tuple(final), hashlib.sha256(data).hexdigest(), catch, repeat, emu_start)  # fmt: skip


def _needs(raw: Any) -> frozenset[str]:
    """The header's ``needs``: a list of feature names. A name this runner lacks is RECIPE_HIDDEN (D21): a runner without K23
    answers the same for ``repeat``."""
    if raw is None:
        return frozenset()
    if type(raw) is not list or not all(type(item) is str for item in raw):
        raise _bad("recipe: needs must be a list of feature names")
    for name in raw:
        if name not in NEEDS_KNOWN:
            raise RecipeError("hidden", f"recipe: needs {_shown(name)}, which this server does not have")
    return frozenset(raw)


def _int_range(table: Mapping[str, Any], key: str, bounds: tuple[int, int], where: str) -> int:
    value = _expect(table, key, int, where, required=True)
    if not bounds[0] <= value <= bounds[1]:
        raise _bad(f"{where}: {key} must be {bounds[0]} to {bounds[1]}")
    return value


def _repeat(raw: Any, inputs: Mapping[str, InputSpec], start: int) -> RepeatBlock:
    """``[[repeat]]``: one block (K23, A6) with ``times``, ``every_s`` and ``[[repeat.step]]`` body steps of the observe and probe
    kinds. No nested repeat (``repeat`` is not a step key), no input kind, no ``ask_human``: each is refused as an unknown or
    disallowed step."""
    if type(raw) is not list or len(raw) != 1 or type(raw[0]) is not dict:
        raise _bad("[[repeat]]: one block, a single [[repeat]] table")
    table = raw[0]
    _no_unknown(table, _REPEAT_KEYS, "[[repeat]]")
    times = _int_range(table, "times", REPEAT_TIMES, "[[repeat]]")
    every_s = _int_range(table, "every_s", REPEAT_EVERY_S, "[[repeat]]")
    body_raw = table.get("step")
    if type(body_raw) is not list or any(type(item) is not dict for item in body_raw):
        raise _bad("[[repeat]]: missing required array [[repeat.step]] of tables")
    if not 1 <= len(body_raw) <= REPEAT_BODY_MAX:
        raise _bad(f"[[repeat.step]]: 1 to {REPEAT_BODY_MAX} steps")
    body = tuple(_step(item, start + i, inputs, False, body=True) for i, item in enumerate(body_raw))
    if all(step.every != 1 for step in body):
        raise _bad("[[repeat.step]]: at least one step runs every pass (every = 1), or some passes would have no step")
    return RepeatBlock(times, every_s, body)


def _inputs(raw: Any) -> dict[str, InputSpec]:
    if type(raw) is not dict:
        raise _bad("inputs must be tables ([inputs.<name>])")
    if len(raw) > MAX_INPUTS:
        raise _bad(f"more than {MAX_INPUTS} inputs")
    result: dict[str, InputSpec] = {}
    for key, body in raw.items():
        where = f"[inputs.{_shown(key)[1:-1]}]"
        if _SLUG.fullmatch(key) is None:
            raise _bad(f"{where}: an input name is 1 to 32 characters of a-z 0-9 _ -")
        if type(body) is not dict:
            raise _bad(f"{where} must be a table")
        _no_unknown(body, _INPUT_KEYS, where)
        kind = _expect(body, "kind", str, where, required=True)
        if kind not in INPUT_KINDS:
            raise _bad(f"{where}: kind must be one of {', '.join(INPUT_KINDS)}")
        required = _expect(body, "required", bool, where, default=True)
        result[key] = InputSpec(kind, required, _text(body, "note", where, NOTE_MAX))  # type: ignore[arg-type]
    return result


def _build(raw: Any, inputs: Mapping[str, InputSpec]) -> BuildRule:
    if raw is None:
        raise _bad("recipe: missing required table [build]")
    if type(raw) is not dict:
        raise _bad("[build] must be a table")
    _no_unknown(raw, _BUILD_KEYS, "[build]")
    expect = _expect(raw, "expect", str, "[build]", required=True)
    if expect not in ("input", "any", "none"):
        raise _bad('[build]: expect must be "input", "any" or "none"')
    name = _expect(raw, "input", str, "[build]")
    if expect == "input":
        spec = inputs.get(name or "")
        if name is None:
            raise _bad('[build]: expect = "input" needs input')
        if spec is None or spec.kind != "build_id":
            raise _bad(f"[build]: input {name!r} must be a declared input of kind build_id")
        if not spec.required:
            raise _bad(f"[build]: input {name!r} must be required")
    elif name is not None:
        raise _bad('[build]: input is for expect = "input" only')
    require = _expect(raw, "require_proven", bool, "[build]", default=expect != "none")
    if expect == "none" and require:
        raise _bad('[build]: expect = "none" identifies no build, so require_proven cannot be true')
    return BuildRule(expect, name, require)  # type: ignore[arg-type]


def _steps(raw: Any, inputs: Mapping[str, InputSpec], *, final: bool, start: int, allow_empty: bool = False) -> list[Step]:
    label = "[[finally]]" if final else "[[step]]"
    if raw is None:
        raise _bad(f"recipe: missing required array {label}")
    if type(raw) is not list or any(type(item) is not dict for item in raw):
        raise _bad(f"{label} must be an array of tables")
    limit = MAX_FINALLY if final else MAX_STEPS
    if len(raw) > limit or (not raw and not allow_empty):
        raise _bad(f"{label}: {'0' if allow_empty else '1'} to {limit} steps")
    return [_step(item, start + i, inputs, final) for i, item in enumerate(raw)]


def _step(raw: dict[str, Any], index: int, inputs: Mapping[str, InputSpec], final: bool, *, body: bool = False) -> Step:
    do = _expect(raw, "do", str, f"step {index}", required=True)
    where = f"step {index} ({_shown(do)[1:-1]})"
    if do in RETIRED_DO:
        raise _bad(f"{where}: {RETIRED_DO[do]}")
    kind = STEP_TYPES.get(do)
    if kind is None:
        if ONLINE_DO.search(do):
            raise _bad(f"{where}: no step goes online")
        raise _bad(f"{where}: no such step type (the allowlist is closed)")
    if kind.refused:
        raise _bad(f"{where}: {kind.refused}")
    if final and not kind.final_ok:
        raise _bad(f"{where}: not allowed in [[finally]] (clean-up and observation steps only)")
    if body and do not in REPEAT_KINDS:
        raise _bad(f"{where}: not allowed in [[repeat.step]] (observe and probe steps only: {', '.join(sorted(REPEAT_KINDS))})")
    for key, why in kind.retired_keys:
        if key in raw:
            raise _bad(f"{where}: {why}")
    allowed = _COMMON_KEYS | kind.keys | ({"every"} if body else frozenset())
    if not kind.open_keys:
        _no_unknown(raw, allowed, where)
    step_id = _expect(raw, "id", str, where, default=f"{'f' if final else 'r' if body else 's'}{index}")
    if _SLUG.fullmatch(step_id) is None:
        raise _bad(f"{where}: id must be 1 to 32 characters of a-z 0-9 _ -")
    where = f"step {step_id!r} ({do})"
    note = _text(raw, "note", where, NOTE_MAX)
    on_fail = _expect(raw, "on_fail", str, where, default="stop")
    if on_fail not in ("stop", "continue"):
        raise _bad(f'{where}: on_fail must be "stop" or "continue"')
    if on_fail == "continue" and not kind.observation:
        raise _bad(f'{where}: on_fail = "continue" is for observation steps only')
    timed = _timed(raw, where, index, kind, final)
    every = _expect(raw, "every", int, where, default=1) if body else 1
    if not REPEAT_EVERY_RANGE[0] <= every <= REPEAT_EVERY_RANGE[1]:
        raise _bad(f"{where}: every must be {REPEAT_EVERY_RANGE[0]} to {REPEAT_EVERY_RANGE[1]}")
    console = _expect(raw, "console", str, where)
    if console is not None and CONSOLE_ID.fullmatch(console) is None:
        raise _bad(f"{where}: console is a console id (1 to 32 characters of a-z 0-9 _ -)")
    skip = _expect(raw, "skip_if_hidden", bool, where, default=False)
    if skip and do != "camera":
        raise _bad(f"{where}: skip_if_hidden is for camera only")
    params: dict[str, Any] = {}
    if kind.open_keys:
        params = {k: v for k, v in raw.items() if k not in _COMMON_KEYS}
    for param in kind.params:
        if param.name not in raw:
            if param.required:
                raise _bad(f"{where}: missing required key {param.name!r}")
            continue
        value = raw[param.name]
        ref = _input_ref(value, param.inputs, inputs, f"{where}: {param.name}")
        if ref is not None:
            params[param.name] = ref
            continue
        if param.inputs:
            raise _bad(f'{where}: {param.name} must be an input ({param.name} = {{ input = "<name>" }})')
        try:
            params[param.name] = param.check(value)
        except ParamError as exc:
            raise _bad(f"{where}: {param.name} {exc}") from None
    _cross_keys(do, params, where, final)
    return Step(index, step_id, do, params, on_fail, timed, final, console, skip, note, every)  # type: ignore[arg-type]


def _timed(raw: Mapping[str, Any], where: str, index: int, kind: StepType, final: bool) -> str | None:
    """``timed``: a label, or ``true`` for a window of this one step (PLAN 4.5); a one-step label cannot be typed."""
    if "timed" not in raw:
        return None
    value = raw["timed"]
    if value is not True and type(value) is not str:
        raise _bad(f"{where}: timed is a label or true")
    if final or not kind.timed_ok:
        raise _bad(f"{where}: only press, sequence, touch, swipe, home, launch and sleep in the main list can be timed")
    if value is True:
        return f"#{index}"
    if _SLUG.fullmatch(value) is None:
        raise _bad(f"{where}: a timed label is 1 to 32 characters of a-z 0-9 _ -")
    return value


def _input_ref(value: Any, kinds: frozenset[str], inputs: Mapping[str, InputSpec], where: str) -> InputRef | None:
    """A whole-value reference ``{ input = "name" }``, only where the key accepts one. No interpolation."""
    if not kinds or type(value) is not dict:
        return None
    if set(value) != {"input"} or type(value["input"]) is not str:
        raise _bad(f'{where}: an input reference is exactly {{ input = "<name>" }}')
    name = value["input"]
    spec = inputs.get(name)
    if spec is None:
        raise _bad(f"{where}: input {name!r} is not declared")
    if spec.kind not in kinds:
        raise _bad(f"{where}: input {name!r} is a {spec.kind} input; this key takes {' or '.join(sorted(kinds))}")
    return InputRef(name)


def _cross_keys(do: str, params: Mapping[str, Any], where: str, final: bool) -> None:
    if do == "audio" and params.get("input") == "room":
        raise _bad(f"{where}: the room microphone is K14's; use input = \"cable\"")
    if do == "catch_end" and final and "kill_if_stopped" in params:
        raise _bad(f"{where}: the finally sets kill_if_stopped from the catch's state; leave the key out")


# ------------------------------------------------------------------ whole-recipe rules
def _unique_ids(steps: Sequence[Step]) -> None:
    seen: set[str] = set()
    for step in steps:
        if step.id in seen:
            raise _bad(f"step id {step.id!r} is used twice")
        seen.add(step.id)


def _windows(steps: Sequence[Step]) -> None:
    """A timed label names one unbroken row (PLAN 4.8)."""
    closed: set[str] = set()
    current: str | None = None
    for step in steps:
        if step.timed != current:
            if current is not None:
                closed.add(current)
            current = step.timed
            if current is not None and current in closed:
                raise _bad(f"timed window {current!r} is not one unbroken row of steps")


def resolves_catch(step: Step, header_catch: bool) -> bool:
    """The ``catch`` a ``launch`` or ``catch`` step passes to ``n3ds_launch``: always true for ``catch``; for ``launch`` its
    key, else the header's, and false in a timed window whatever is written (R1.3)."""
    if step.do == "catch":
        return True
    if step.do != "launch" or step.timed is not None:
        return False
    return bool(step.params.get("catch", header_catch))


def opens_catch(step: Step, header_catch: bool) -> bool:
    """True for a step that opens a catch: a ``catch`` step, or a ``launch`` whose catch resolves true."""
    return step.do in ("catch", "launch") and resolves_catch(step, header_catch)


def may_stop_catch(step: Step) -> bool:
    """True for a step that can leave the catch stopped: a ``break``, or a ``watchpoint`` with ``on`` true (default true)."""
    if step.do == "break":
        return True
    return step.do == "watchpoint" and bool(step.params.get("on", True))


def catch_rules(main: Sequence[Step], final: Sequence[Step], header_catch: bool) -> None:
    """The check-time rules of PLAN 4.6.1 that follow a catch through the main list, and the two forced finally steps.

    A catch is live from a step that opens it until a ``catch_end`` or ``close``. ``break``, ``watchpoint``, ``var``,
    ``wait_global`` and ``hang`` need one; ``install``, ``save_copy`` and ``kit_save`` need none live. A recipe that can open a catch has a
    ``catch_end`` or ``close`` in its finally, and one with ``override`` has ``override_clear`` there. Every refusal is
    ``RECIPE_INVALID``."""
    live = False
    opened = False
    for step in main:
        kind = step.type
        where = f"step {step.id!r} ({step.do})"
        if step.do == "launch" and step.timed is not None and step.params.get("catch") is True:
            raise _bad(f"{where}: a launch in a timed window is never caught (R1.3); leave catch = true out")
        if kind.needs_catch and not live:
            raise _bad(f"{where}: no live catch (open one with a catch step or launch with catch = true first)")
        if kind.no_catch and live:
            raise _bad(f"{where}: end the catch first (a catch is live; catch_end or close ends it)")
        if opens_catch(step, header_catch):
            live = opened = True
        elif step.do in ("catch_end", "close"):
            live = False
    finals = {s.do for s in final}
    if opened and not finals & {"catch_end", "close"}:
        raise _bad("a catch needs catch_end or close in [[finally]]")
    if any(s.do == "override" for s in main) and "override_clear" not in finals:
        raise _bad("override needs override_clear in [[finally]]")


def _log_key(path: str) -> str:
    return path.casefold()


def _since_marks(main: Sequence[Step], final: Sequence[Step]) -> None:
    """``expect_log since = "mark"`` needs an earlier ``mark`` of the same path in the main list (PLAN 4.6.1)."""
    marked: set[str] = set()
    for step in [*main, *final]:
        if step.do == "mark":
            marked.add(_log_key(step.params["log"]))
        elif step.do == "expect_log" and step.params["since"] == "mark" and _log_key(step.params["log"]) not in marked:
            raise _bad(f'step {step.id!r}: since = "mark" needs an earlier mark of {step.params["log"]} in the recipe')


RESETS_CONTEXT = frozenset({"reset", "threedsx", "plugin", "mod"})  # the app or host title changes: a screen step needs a fresh context


def _context_before_screen(main: Sequence[Step]) -> None:
    """A screen step needs a context set first by a ``context``, ``launch`` or ``catch`` step (PLAN 4.6.1)."""
    set_ = False
    for step in main:
        if step.do in CONTEXT_SETTERS:
            set_ = True
        elif step.do in RESETS_CONTEXT:
            set_ = False
        elif step.do in SCREEN_STEPS and not set_:
            raise _bad(f"step {step.id!r} ({step.do}): the recipe sets no context before it (add a context step or a launch)")


def held_order_issues(
    steps: Sequence[Step], *, flag_on: bool, always_held: Callable[[Step], bool] | None = None,
) -> list[str]:  # fmt: skip
    """The held-step order of PLAN 4.6.4, for one list (main or finally). Returns the problems, empty when fine.

    A held step (``mark``, ``expect_log``, ``pull``, ``health``) needs a proving step earlier in its list
    (``close`` of the app, ``install``, ``processes``) with no A or I step between but ``close`` and ``install``.
    ``health`` reads while the app runs, so it needs the flag. With ``flag_on`` the rule is not enforced, except for a
    step ``always_held`` names (``fsmatrix.csv``, PLAN 4.6.4 review 2 m8)."""
    always = always_held or explicit_fsmatrix
    proven = False
    host_run = False  # a threedsx ran: close and processes cannot prove the app ended (the tracker's host_run rule)
    problems: list[str] = []
    for step in steps:
        kind = step.type
        if step.do == "threedsx":
            host_run = True
            proven = False
            continue
        if kind.live_log and not flag_on:
            problems.append(f"step {step.id!r} (health): reads edges.csv while the app runs and needs the log_read_running flag")
        if kind.held and not kind.live_log and not proven and (not flag_on or always(step)):
            problems.append(f"step {step.id!r} ({step.do}): a held log read needs the app proven closed first, with no action after the proof")
        if kind.proves_closed:
            proven = not host_run
        elif acts(step.do) and step.do not in PROOF_SAFE_STEPS:
            proven = False
    return problems


def explicit_fsmatrix(step: Step) -> bool:
    """True when ``step`` names ``fsmatrix.csv`` explicitly (``logs = "all"`` is expanded by ``plan``)."""
    paths: list[str] = []
    if isinstance(step.params.get("log"), str):
        paths.append(step.params["log"])
    if isinstance(step.params.get("logs"), list):
        paths.extend(step.params["logs"])
    return any(p.rsplit("/", 1)[-1].casefold() == FSMATRIX_NAME for p in paths)


def step_kind(step: Step) -> StepKind | None:
    """The step's kind (act, irreversible, observe, host)."""
    return step.type.kind
