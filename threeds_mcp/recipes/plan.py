"""Match a parsed recipe to a manifest and to this server, and price it (PLAN 4.11 steps 2-4; frozen contract in PLAN 8).

``plan()`` is pure: no I/O, no console. It turns each step into the tool calls the runner will make (``PlannedCall``),
checks every call with the SDK's own argument path (``validate``) and against the wrapped signature (every key the
runner passes is a parameter of the tool, PLAN 4.6.1 / review 2 m4), prices each with the tool's own budget plus its shield
overrun plus the per-call overhead (PLAN 5.3 rule 5, 5.4), makes one segment of each step or whole timed window (v5 cut
(a)), and derives the lease the run needs (D6). Errors are ``RecipeError``: ``mismatch`` (manifest), ``hidden`` (server),
``bad_argument`` (arguments and run inputs), ``flag_off`` (a flag the recipe needs is off) and ``invalid`` (limits and
windows).
"""

from __future__ import annotations

import dataclasses
import inspect
import math
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from threeds_mcp.config import DEFAULT_COMBO
from threeds_mcp.files.paths import canonical, is_under
from threeds_mcp.files.paths import key as path_key
from threeds_mcp.gdb.tools import peek_length
from threeds_mcp.guard import LEASE_MAX_MINUTES
from threeds_mcp.input._rules import forbidden_combos, held_set, refuse_combo
from threeds_mcp.input.samples import held_spans, parse_samples
from threeds_mcp.recipes import schema as _schema
from threeds_mcp.recipes.schema import (
    GDB_KILL,
    LOG_READ_RUNNING,
    InputRef,
    Recipe,
    RecipeError,
    Step,
    held_order_issues,
    may_stop_catch,
    resolves_catch,
)
from threeds_mcp.recipes.steps import (
    ADVANCES,
    FSMATRIX_NAME,
    HOLD_SAME_OPS,
    LITERAL_MAX,
    STEP_TYPES,
)
from threeds_mcp.script import step_from_dict
from threeds_mcp.server.deadlines import (
    ASK_HUMAN_REPLY_MARGIN_S,
    CLOSE_ASK_TIMEOUT_S,
    ASK_HUMAN_TIMEOUT_DEFAULT_S,
    DROPS_LINK_WAIT_S,
    LEASE_MARGIN_S,
    RECIPE_BOUNDARY_MARGIN_S,
    RECIPE_FINALLY_MAX_S,
    RECIPE_STEP_MAX_S,
    RECIPE_STEP_OVERHEAD_S,
)
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.groups import TOOL_GROUP, Group
from threeds_mcp.server.results import Refused
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.testapp import TEST_APP_TITLE_ID

REPEAT_CALL_MAX_S = 600.0  # K23 (A6): one pass's call (the sleep to its mark, the pass, the finally reserve) must fit. Not the removed v5 segment cap
QUIET_TOOL = "n3ds_quiet"
QUIET_WINDOW_MARGIN_S = 2  # PLAN 4.8 v5: the open is n3ds_quiet(seconds = ceil(the window's worst case) + 2)
QUIET_MAX_S = 3600  # n3ds_quiet's own range (0 to 3600)
PREFLIGHT_TOOL = "n3ds_preflight"
CATCH_END_TOOL = "n3ds_catch_end"
# A step whose tools are alternatives chosen at run time (crash_check: the catch leg or the errf leg, S8): both are
# planned and checked, and the step is priced at the larger.
ALTERNATIVE_CALLS = frozenset({"crash_check"})

_BUILD_ID = re.compile(r"[0-9A-Za-z._+-]{1,64}")
_CHAR_TYPE = re.compile(r"char\[[0-9]+\]")
_INT_TYPES = frozenset({"u8", "u16", "u32", "u64", "i8", "i16", "i32", "i64"})
NET_TOOL = "n3ds_net_fixture"
# The put's ``local`` at check time is only its shape; at run time the runner passes the run's own file.
NET_LOCAL = "net/address.txt"
_APP_STARTS = frozenset({"launch", "catch", "reset", "threedsx"})

_PLACEHOLDERS = {"cia": "/placeholder/app.cia", "build_id": "placeholder-0", "text": "placeholder"}


@dataclass(frozen=True)
class PlannedCall:
    tool: str
    args: Mapping[str, Any]  # validated by Registry.validate_args, inputs substituted; every key a parameter (m4)
    budget_s: float  # worst case incl. overrun_s and RECIPE_STEP_OVERHEAD_S


@dataclass(frozen=True)
class PlannedStep:
    step: Step
    calls: tuple[PlannedCall, ...]
    budget_s: float
    segment: int  # 0-based over the main list: one step or one whole timed window per segment; -1 for a [[finally]] step
    guard_question: str  # "" or what the step may ask (PLAN 4.6.2)
    skipped: str = ""  # a camera step with skip_if_hidden whose tool is not registered: why, and calls is ()
    crash_leg: str = ""  # crash_check only (PLAN 4.6.1 v6): "catch" when a catch is live at this point of the main list, else "errf"
    repeat_pass: int = -1  # K23: the pass of a [[repeat]] body step (its id is "<id>-p<pass>"); -1 for every other step


@dataclass(frozen=True)
class RepeatPlan:
    """The unrolled ``[[repeat]]`` block (K23, A6). Pass ``k`` is segment ``first_segment + k``."""

    times: int
    every_s: int
    first_segment: int
    pass_worst_s: tuple[float, ...]  # per pass: its steps' budgets + RECIPE_BOUNDARY_MARGIN_S + the segment's lease check (LEASE_MARGIN_S)

    @property
    def late_risk(self) -> tuple[int, ...]:
        """The passes whose worst case is over ``every_s``: they "may be late"."""
        return tuple(k for k, worst in enumerate(self.pass_worst_s) if worst > self.every_s)

    def pass_of(self, segment: int) -> int | None:
        """The pass number of a segment, or ``None`` when the segment is not a pass."""
        k = segment - self.first_segment
        return k if 0 <= k < self.times else None


@dataclass(frozen=True)
class Plan:
    recipe: Recipe
    manifest_name: str
    digest: str  # the full digest (m9)
    widening_digest: str
    steps: tuple[PlannedStep, ...]  # main then finally
    finally_budget_s: float
    total_budget_s: float
    lease_required_s: float  # D6
    segments: int
    groups_needed: Literal["core", "default", "all"]
    tools_called: tuple[str, ...]  # D2, m6
    notes: tuple[str, ...] = ()  # for n3ds_recipe_check: placeholders used, held rule lifted, unused inputs, unobserved build
    inputs_checked: bool = True  # False: type-correct placeholders stood in for the run inputs
    held_rule: str = "enforced"  # "enforced" | "reported" (log_read_running on)
    finally_order: tuple[str, ...] = ()  # PLAN 4.7.1 v6, a running catch or none: finally step ids, override_clear, catch_end, close, the rest as written
    finally_order_stopped: tuple[str, ...] = ()  # ... a stopped catch: catch_end first, then override_clear, close, the rest as written
    repeat: RepeatPlan | None = None  # K23: the unrolled block, when the recipe has one

    @property
    def main_steps(self) -> tuple[PlannedStep, ...]:
        """The main list's planned steps."""
        return tuple(p for p in self.steps if not p.step.final)

    @property
    def final_steps(self) -> tuple[PlannedStep, ...]:
        """The [[finally]] list's planned steps."""
        return tuple(p for p in self.steps if p.step.final)

    def segment_steps(self, segment: int) -> tuple[PlannedStep, ...]:
        """The planned steps of one segment."""
        return tuple(p for p in self.steps if p.segment == segment)

    def segment_budget_s(self, segment: int) -> float:
        """The segment's worst case plus the finally reserve (PLAN 5.4); ``n3ds_recipe_next``'s deadline. A repeat pass adds the
        sleep to its mark (at most ``every_s``) and its boundary margin and lease check."""
        extra = 0.0
        if self.repeat is not None and self.repeat.pass_of(segment) is not None:
            extra = self.repeat.every_s + RECIPE_BOUNDARY_MARGIN_S + LEASE_MARGIN_S
        return sum(p.budget_s for p in self.segment_steps(segment)) + self.finally_budget_s + extra


def tool_parameters(spec: ToolSpec) -> frozenset[str]:
    """The wrapped signature's names, the session parameter skipped (what ``Registry.parameters`` returns)."""
    try:
        signature = inspect.signature(spec.fn, eval_str=True)
    except (NameError, TypeError):
        signature = inspect.signature(spec.fn)
    names = list(signature.parameters)
    return frozenset(names[1:] if spec.kind is not Kind.LOCAL else names)


def resolve_inputs(recipe: Recipe, inputs: Mapping[str, str] | None) -> tuple[dict[str, str], bool]:
    """The run inputs checked against the declared ones (PLAN 4.4), or type-correct placeholders when ``inputs`` is None.

    Returns ``(values, checked)``. ``RecipeError("bad_argument")`` for an undeclared, missing or ill-formed input."""
    if inputs is None:
        return {name: _PLACEHOLDERS[spec.kind] for name, spec in recipe.inputs.items()}, False
    values: dict[str, str] = {}
    for name in inputs:
        if name not in recipe.inputs:
            raise RecipeError("bad_argument", f"input {name!r} is not declared by the recipe")
    for name, spec in recipe.inputs.items():
        if name not in inputs:
            if spec.required:
                raise RecipeError("bad_argument", f"input {name!r} ({spec.kind}) is required")
            continue
        value = inputs[name]
        if type(value) is not str:
            raise RecipeError("bad_argument", f"input {name!r} must be text")
        if spec.kind == "build_id" and _BUILD_ID.fullmatch(value) is None:
            raise RecipeError("bad_argument", f"input {name!r}: a build id is 1 to 64 of 0-9 A-Z a-z . _ + -")
        if spec.kind == "text" and (not 1 <= len(value) <= 200 or any(not 0x20 <= ord(c) < 0x7F for c in value)):
            raise RecipeError("bad_argument", f"input {name!r}: text is 1 to 200 printable ASCII characters")
        if spec.kind == "cia" and (not value or len(value) > 1024 or "\0" in value or not value.lower().endswith(".cia")):
            raise RecipeError("bad_argument", f"input {name!r}: a host path to a .cia file")
        values[name] = value
    return values, True


class _Context:
    """What ``plan`` needs while it walks the steps."""

    def __init__(self, recipe: Recipe, manifest: Manifest, specs: Mapping[str, ToolSpec], registered: Collection[str],
                 validate: Callable[[ToolSpec, Mapping[str, Any]], dict[str, Any]], flags: Callable[[str], bool],
                 values: Mapping[str, str], parameters: Callable[[ToolSpec], frozenset[str]]) -> None:  # fmt: skip
        self.recipe, self.manifest, self.specs, self.registered = recipe, manifest, specs, set(registered)
        self.validate, self.flags, self.values, self.parameters = validate, flags, values, parameters
        self.symbols = {s.name: s for s in manifest.symbols}
        self.break_names = frozenset(manifest.break_names)
        self.logs = {path_key(canonical(p)): p for p in manifest.logs}
        self.test_app = manifest.title_id.upper() == TEST_APP_TITLE_ID

    # -------------------------------------------------------- helpers
    def where(self, step: Step) -> str:
        return f"step {step.id!r} ({step.do})"

    def value(self, step: Step, key: str) -> Any:
        """A step parameter with a run input substituted."""
        raw = step.params[key]
        if isinstance(raw, InputRef):
            if raw.name not in self.values:
                raise RecipeError("bad_argument", f"{self.where(step)}: input {raw.name!r} was not given")
            return self.values[raw.name]
        return raw

    def spec(self, step: Step, tool: str, *, optional: bool = False) -> ToolSpec | None:
        """The registered spec of ``tool``; ``RecipeError("hidden")`` (D3) naming the tool and why."""
        spec = self.specs.get(tool)
        if spec is None:
            if optional:
                return None
            raise RecipeError("hidden", f"{self.where(step)}: {tool} is not built in this server")
        if tool not in self.registered:
            if optional:
                return None
            off = [flag for flag in spec.required_flags if not self.flags(flag)]
            if off:
                why = "needs the flag " + ", ".join(off) + " (off)"
            else:
                group = TOOL_GROUP.get(tool, Group.ALL).value
                why = f"is not registered (the tool group hides it, or the calibration is inert); it is in the {group} group"
            raise RecipeError("hidden", f"{self.where(step)}: {tool} {why}")
        return spec

    def log(self, step: Step, path: str) -> str:
        """``path`` as the manifest spells it, or ``mismatch``."""
        found = self.logs.get(path_key(path))
        if found is None:
            raise RecipeError("mismatch", f"{self.where(step)}: {path} is not in the manifest's logs")
        return found

    def require_test_app(self, step: Step, what: str) -> None:
        if not self.test_app:
            raise RecipeError("hidden", f"{self.where(step)}: {what} exists for the test app only")


# ------------------------------------------------------------------ step -> calls
def _only(p: Mapping[str, Any], *names: str) -> dict[str, Any]:
    """The named keys that the step carries."""
    return {k: p[k] for k in names if k in p}


def _calls(ctx: _Context, step: Step) -> tuple[list[tuple[str, dict[str, Any]]], float]:
    """The tool calls of ``step`` as ``(tool, args)`` in order, and extra host seconds that are not a call."""
    app, do, p = ctx.manifest.name, step.do, step.params
    kind = STEP_TYPES[do]
    if not kind.built:  # D21: a kind whose tool is not built answers HIDDEN naming the tool
        raise RecipeError("hidden", f"{ctx.where(step)}: {kind.tools[0]} is not built in this server")
    if do == "sleep":
        return [], float(p["seconds"]) + 1.0
    if do == "net_fixture":
        if ("script" in p) == ("phase" in p):
            raise RecipeError("invalid", f"{ctx.where(step)}: net_fixture takes exactly one of script or phase")
        if "phase" in p:
            return [(NET_TOOL, {"action": "phase", "phase": p["phase"]})], 0.0
        if not ctx.manifest.net_address_file:
            raise RecipeError("mismatch", f"{ctx.where(step)}: the manifest has no net key")
        return [(NET_TOOL, {"action": "start", "app": app, "script": p["script"]}),
                ("n3ds_put", {"local": NET_LOCAL, "path": ctx.manifest.net_address_file})], 0.0  # fmt: skip
    if do == "expect_net":
        if "route" in p and "exchange" in p:
            raise RecipeError("invalid", f"{ctx.where(step)}: expect_net takes a route or an exchange, not both")
        if "op" in p and "count" not in p:
            raise RecipeError("invalid", f"{ctx.where(step)}: op needs a count")
        check = _only(p, "service", "route", "exchange", "since", "unexpected_ok", "faults_served")
        if "count" in p:
            check["count"] = {"op": p.get("op", "ge"), "value": p["count"]}
        return [(NET_TOOL, {"action": "check", "check": check})], 0.0
    if do == "ask_human":
        return _ask_calls(ctx, step), 0.0
    if do == "install":
        stated = {"apps_closed": p["apps_closed"]} if "apps_closed" in p else {}  # the author says it on purpose; never filled in here
        return [("n3ds_title_install", {"path": ctx.value(step, "path"), "app": app, "replace": p.get("replace", "own"), **stated})], 0.0
    if do in ("launch", "catch"):
        return [("n3ds_launch", {"app": app, "catch": resolves_catch(step, ctx.recipe.catch)})], 0.0
    if do == "catch_end":
        return [(CATCH_END_TOOL, {"kill_if_stopped": bool(p.get("kill_if_stopped", False))})], 0.0
    if do == "close":
        if not ctx.manifest.process_name:
            raise RecipeError("mismatch", f"{ctx.where(step)}: the manifest declares no process_name to close")
        return [("n3ds_kill", {"target": ctx.manifest.process_name})], 0.0
    if do == "soak_summary":  # the runner passes the run's own folder name; the check-time value only has to be a valid run name
        return [("n3ds_soak_summary", {"run": "run"})], 0.0
    if do in ("processes", "health", "home", "camera", "preflight"):
        return [(kind.tools[0], {})], 0.0
    if do == "clock":
        ctx.require_test_app(step, "the clock step")
        return [("n3ds_clock_refresh", {})], 0.0
    if do == "context":
        return [("n3ds_context", {"name": p["name"]})], 0.0
    if do in ("press", "sequence", "touch", "swipe", "screenshot", "wait_change", "expect_screen"):
        return [(kind.tools[0], dict(p))], 0.0
    if do == "crash_check":
        return [("n3ds_catch_log", {"kind": "stops"}), ("n3ds_errf_check", {})], 0.0
    if do == "hang":
        return [("n3ds_hang_check", _only(p, "seconds", "source"))], 0.0
    if do == "break":
        _known_function(ctx, step, p["at"])
        return [("n3ds_break", _only(p, "at", "on"))], 0.0
    if do == "watchpoint":
        _known_symbol(ctx, step, p["var"])
        return [("n3ds_watchpoint", _only(p, "var", "kind", "on", "size"))], 0.0
    if do == "var":
        _known_symbol(ctx, step, p["name"])
        if "check" in p:
            _var_check(ctx, step, ctx.symbols[p["name"]], p["check"], p.get("length"), p.get("offset", 0))
        return [("n3ds_var", _only(p, "name", "offset", "length"))], 0.0
    if do == "wait_global":
        _known_symbol(ctx, step, p["name"])
        args = {"symbol": p["name"], "value": p.get("value", 0), **_only(p, "op", "timeout_s", "poll_ms")}
        if p.get("op", "eq") != "changed" and "value" not in p:
            raise RecipeError("invalid", f"{ctx.where(step)}: wait_global needs a value unless op is changed")
        _wait_checks(ctx, step, ctx.symbols[p["name"]], p.get("op", "eq"), p.get("value", 0))
        return [("n3ds_wait_for_global", args)], 0.0
    if do == "wait_value":
        return [("n3ds_wait_value", _wait_value_args(ctx, step))], 0.0
    if do == "hold":
        return [("n3ds_hold", _hold_args(ctx, step))], 0.0
    if do == "home_back":
        return [("n3ds_home_and_back", {"app": app, **_only(p, "away_s")})], 0.0
    if do == "override":
        return [("n3ds_probe_override", {"app": app, "values": dict(p["values"])})], 0.0
    if do == "override_clear":
        return [("n3ds_probe_override_clear", {"app": app})], 0.0
    if do == "script":
        return [("n3ds_probe_script", {"app": app, "file": ctx.value(step, "file")})], 0.0
    if do == "reset":
        return [("n3ds_reset_to", {"profile": p["profile"], "app": app})], 0.0
    if do == "threedsx":
        v = ctx.value(step, "file")
        if v != _PLACEHOLDERS["text"] and not v.lower().endswith(".3dsx"):
            raise RecipeError("bad_argument", f"{ctx.where(step)}: file must name a .3dsx")
        return [("n3ds_3dsx_run", {"local_file": v, "route": "3dslink", "app": app, **_only(p, "args", "stdio")})], 0.0
    if do == "audio":
        return [("n3ds_audio_capture", _only(p, "seconds", "input"))], 0.0
    if do in ("picture", "sound"):
        other = "qr_text" if do == "picture" else "tone_hz"
        if ("file" in p) == (other in p):
            raise RecipeError("invalid", f"{ctx.where(step)}: {do} takes exactly one of file or {other}")
    if do == "picture":
        return [("n3ds_show_picture", _only(p, "file", "qr_text", "seconds"))], 0.0
    if do == "sound":
        return [("n3ds_play_sound", _only(p, "file", "tone_hz", "seconds"))], 0.0
    if do == "expect_memory":
        symbol = _symbol(ctx, step, p["symbol"])
        check = p["check"]
        _compatible(ctx, step, symbol, check)
        peek = ("n3ds_peek", {"app": app, "names": [symbol.name]})
        if check["op"] == ADVANCES:
            return [peek, peek], check["gap_ms"] / 1000.0
        return [peek], 0.0
    if do == "build":
        name = ctx.manifest.build_id_symbol
        if not name:
            raise RecipeError("mismatch", f"{ctx.where(step)}: the manifest declares no build_id_symbol")
        symbol = _symbol(ctx, step, name)
        if symbol.size is None or not (symbol.type == "bytes" or _CHAR_TYPE.fullmatch(symbol.type or "")):
            raise RecipeError("mismatch", f"{ctx.where(step)}: build_id_symbol {name} has no size, or a type other than char[n] or bytes")
        return [("n3ds_peek", {"app": app, "names": [name]})], 0.0
    if do == "mark":
        path = ctx.log(step, p["log"])
        return [("n3ds_exists", {"path": path}), ("n3ds_get", {"path": path})], 0.0
    if do == "expect_log":
        return [("n3ds_get", {"path": ctx.log(step, p["log"])})], 0.0
    if do == "pull":
        logs = list(ctx.logs.values()) if p["logs"] == "all" else [ctx.log(step, x) for x in p["logs"]]
        if not logs:
            raise RecipeError("mismatch", f"{ctx.where(step)}: the manifest lists no logs to pull")
        return [("n3ds_get", {"path": x}) for x in logs], 0.0
    if do == "list":
        return [("n3ds_ls", {"path": _list_path(ctx, step, p["path"])})], 0.0
    if do == "save_copy":
        return [("n3ds_save_copy", {"app": app})], 0.0
    if do == "expect_probe":
        if not ctx.manifest.probe:
            raise RecipeError("mismatch", f"{ctx.where(step)}: the manifest declares no probe")
        return [(f"n3ds_probe_{p['what']}", {"app": app})], 0.0
    raise RecipeError("invalid", f"{ctx.where(step)}: no plan for this step type")  # pragma: no cover


def _net_order(recipe: Recipe) -> None:
    """B5: the fixture is started once, before the app first starts; a phase or a check needs it started; no start state
    (the app of a saved state read no address file of this run)."""
    started = launched = False
    for step in recipe.all_steps:
        if step.do in _APP_STARTS:
            launched = True
        if step.do not in ("net_fixture", "expect_net"):
            continue
        if recipe.emu_start is not None:
            raise RecipeError("invalid", f"step {step.id}: a recipe with a net step takes no emu_start")
        if step.do == "net_fixture" and "script" in step.params:
            if started:
                raise RecipeError("invalid", f"step {step.id}: a recipe has one net_fixture script step")
            if launched:
                raise RecipeError("invalid", f"step {step.id}: the net_fixture script step goes before the first launch")
            started = True
        elif not started:
            raise RecipeError("invalid", f"step {step.id}: {step.do} needs a net_fixture script step before it")


def _ask_calls(ctx: _Context, step: Step) -> list[tuple[str, dict[str, Any]]]:
    """``ask_human`` calls no tool of its own: the guard's confirm (D16). With ``drops_link`` the runner ends the catch
    first and then tries ``n3ds_preflight`` until the link is back (PLAN 5.7 v6), so both tools must be registered
    (S3: under ``default`` or ``core`` the step is RECIPE_HIDDEN naming ``n3ds_preflight``)."""
    if not step.params.get("drops_link", False):
        return []
    return [(CATCH_END_TOOL, {"kill_if_stopped": False}), (PREFLIGHT_TOOL, {})]


def _known_symbol(ctx: _Context, step: Step, name: str) -> None:
    if name not in ctx.symbols:
        raise RecipeError("mismatch", f"{ctx.where(step)}: symbol {name} is not in the manifest")


def _known_function(ctx: _Context, step: Step, name: str) -> None:
    """``break.at`` names a code function the manifest declares in ``[break_at] names``; n3ds_break refuses a data symbol."""
    if name in ctx.break_names:
        return
    if name in ctx.symbols:
        raise RecipeError("mismatch", f"{ctx.where(step)}: {name} is a data symbol; a break names a function declared in [break_at] names")
    raise RecipeError("mismatch", f"{ctx.where(step)}: function {name} is not declared in the manifest's [break_at] names")


def _symbol(ctx: _Context, step: Step, name: str) -> Any:
    symbol = ctx.symbols.get(name)
    if symbol is None:
        raise RecipeError("mismatch", f"{ctx.where(step)}: symbol {name} is not in the manifest")
    if symbol.size is None or not symbol.type:
        raise RecipeError("mismatch", f"{ctx.where(step)}: symbol {name} has no declared size and type")
    return symbol


def _var_check(ctx: _Context, step: Step, symbol: Any, check: Mapping[str, Any], length: int | None, offset: int = 0) -> None:
    """A ``var`` check compares the raw unsigned integer ``n3ds_var`` returns for a 1, 2, 4 or 8 byte read (K7-4 C3 S3)."""
    value = check["value"]
    if type(value) is not int:
        raise RecipeError("mismatch", f"{ctx.where(step)}: a var check compares the raw unsigned integer; the value must be a whole number")
    if value < 0:
        raise RecipeError("mismatch", f"{ctx.where(step)}: a var check compares an unsigned integer; the value must be 0 or more")
    # The size n3ds_var reads (gdb/inspect.py: ``length or symbol.size - offset``; length 0 means the whole rest).
    size = length or (symbol.size - offset if symbol.size is not None else None)
    if size is not None and size not in (1, 2, 4, 8):
        raise RecipeError("mismatch", f"{ctx.where(step)}: a var check needs a 1, 2, 4 or 8 byte read; {symbol.name} reads {size}")


def _wait_checks(ctx: _Context, step: Step, symbol: Any, op: str, value: int) -> None:
    """``wait_global`` refuses at plan time what ``n3ds_wait_for_global`` would refuse after the launch (as ``var`` does): a symbol that is
    not 1, 2, 4 or 8 bytes, a negative ``ge``/``le`` value, and a value that does not fit the symbol's size."""
    size = symbol.size
    if size is not None and size not in (1, 2, 4, 8):
        raise RecipeError("mismatch", f"{ctx.where(step)}: wait_global reads 1, 2, 4 or 8 bytes; {symbol.name} is {size}")
    if op in ("ge", "le") and value < 0:
        raise RecipeError("invalid", f"{ctx.where(step)}: wait_global compares the raw unsigned value; ge and le need a value of 0 or more")
    if op != "changed" and size is not None and not -(1 << (size * 8 - 1)) <= value < (1 << (size * 8)):
        raise RecipeError("mismatch", f"{ctx.where(step)}: the value does not fit {symbol.name}'s {size} byte(s)")


def _wait_value_args(ctx: _Context, step: Step) -> dict[str, Any]:
    """The arguments of ``n3ds_wait_value``, refused at plan time where the tool would refuse them after the launch: a symbol
    that is no integer, no ``value`` (unless ``op`` is ``changed``), a value outside the type's own range. ``already_ok`` is
    the runner's key and is never sent."""
    p = step.params
    symbol, op = _symbol(ctx, step, p["name"]), p.get("op", "eq")
    if symbol.type not in _INT_TYPES:
        raise RecipeError(
            "mismatch",
            f"{ctx.where(step)}: wait_value takes an integer symbol; {symbol.name} is {symbol.type}. Use instead: a hold with "
            "check op changed or same on the block, or expect_memory, or sleep and then expect_log",
        )
    if op != "changed":
        if "value" not in p:
            raise RecipeError("invalid", f"{ctx.where(step)}: wait_value needs a value unless op is changed")
        bits, signed = int(symbol.type[1:]), symbol.type.startswith("i")
        low, high = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1)
        if not low <= p["value"] <= high:
            raise RecipeError("mismatch", f"{ctx.where(step)}: the value does not fit {symbol.name}'s {symbol.type} ({low} to {high})")
    return {"app": ctx.manifest.name, **_only(p, "name", "op", "value", "timeout_s", "poll_ms")}


def _plan_combos() -> tuple[frozenset[str], ...]:
    """The tool's forbidden combos. With no readable console.toml only the default one: the tool itself refuses then."""
    try:
        return forbidden_combos()
    except Refused:
        return forbidden_combos(lambda: DEFAULT_COMBO)


def _readable(ctx: _Context, step: Step, symbol: Any) -> None:
    """``n3ds_hold``'s own size rule, so a symbol it cannot read is refused before the launch."""
    try:
        peek_length(symbol.type or "bytes", symbol.size)
    except ValueError as exc:
        raise RecipeError("invalid", f"{ctx.where(step)}: {symbol.name}: {exc}") from None


def _hold_args(ctx: _Context, step: Step) -> dict[str, Any]:
    """The arguments of ``n3ds_hold``. ``check`` is the runner's key and is never sent. The samples are parsed with the
    tool's own rules; a checked symbol must be read in a sample (in two for ``changed`` and ``same``)."""
    p = step.params
    total = sum(item["ms"] for item in p["steps"])
    limit = int(ctx.manifest.max_hold_ms)
    if limit and total > limit:
        raise RecipeError("mismatch", f"{ctx.where(step)}: the steps add up to {total} ms; the manifest's max_hold_ms is {limit}")
    try:
        samples = parse_samples(p["samples"], total) if "samples" in p else ()
    except Refused as exc:
        raise RecipeError("invalid", f"{ctx.where(step)}: {exc.text}") from None
    script = [step_from_dict(item) for item in p["steps"]]
    try:
        for index, one in enumerate(script):
            refuse_combo(index, held_set(one), _plan_combos())
    except Refused as exc:
        raise RecipeError("invalid", f"{ctx.where(step)}: {exc.text}") from None
    spans = held_spans(script)
    if not spans:
        raise RecipeError("invalid", f"{ctx.where(step)}: nothing is held in these steps")
    for number, sample in enumerate(samples, start=1):
        if not any(first <= sample.ms <= last for first, last in spans):
            held = ", ".join(f"{first}-{last} ms" for first, last in spans)
            raise RecipeError("invalid", f"{ctx.where(step)}: sample {number} at {sample.ms} ms lies in no held stretch (held: {held})")
        for name in sample.read:
            _readable(ctx, step, _symbol(ctx, step, name))
    check = p.get("check")
    if check:
        symbol = _symbol(ctx, step, check["symbol"])
        need = 2 if check["op"] in HOLD_SAME_OPS else 1
        have = sum(1 for sample in samples if symbol.name in sample.read)
        if have < need:
            raise RecipeError("invalid", f"{ctx.where(step)}: check {check['op']} needs {symbol.name} in at least {need} read sample(s), not {have}")
        if need == 1:
            _compatible(ctx, step, symbol, check)
    return {"app": ctx.manifest.name, **_only(p, "steps", "samples")}


def _compatible(ctx: _Context, step: Step, symbol: Any, check: Mapping[str, Any]) -> None:
    """The check's operator and value fit the symbol's declared type (``n3ds_peek`` decodes with it)."""
    kind, op = symbol.type, check["op"]
    numeric = kind in _INT_TYPES or kind == "f32"
    if op == ADVANCES:
        if kind not in _INT_TYPES:
            raise RecipeError("mismatch", f"{ctx.where(step)}: advances needs an integer symbol; {symbol.name} is {kind}")
        return
    value = check["value"]
    if numeric and type(value) not in (int, float):
        raise RecipeError("mismatch", f"{ctx.where(step)}: {symbol.name} is {kind}; the value must be a number")
    if kind in _INT_TYPES and type(value) is float and value != int(value):
        raise RecipeError("mismatch", f"{ctx.where(step)}: {symbol.name} is {kind}; the value must be a whole number")
    if not numeric:
        if type(value) is not str:
            raise RecipeError("mismatch", f"{ctx.where(step)}: {symbol.name} is {kind}; the value must be text")
        if op not in ("==", "!="):
            raise RecipeError("mismatch", f"{ctx.where(step)}: {symbol.name} is {kind}; only == and != apply")
        if len(value) > LITERAL_MAX:  # pragma: no cover - the schema bounds it
            raise RecipeError("mismatch", f"{ctx.where(step)}: the value is too long")


def _list_path(ctx: _Context, step: Step, path: str) -> str:
    key = path_key(path)
    roots = [path_key("sdmc:/3ds-mcp")]
    for log in ctx.logs.values():
        roots.append(path_key(log.rsplit("/", 1)[0]))
    if not any(is_under(key, root) for root in roots):
        raise RecipeError("mismatch", f"{ctx.where(step)}: {path} is not under sdmc:/3ds-mcp/ or a folder of the manifest's logs")
    return path


def _guard_question(ctx: _Context, step: Step) -> str:
    """What the step may ask at the guard (PLAN 4.6.2)."""
    if step.do == "context" and (step.params["name"] in ("home", "fbi_main_0") or not ctx.flags("gdb_attach")):
        return f"n3ds_context {step.params['name']} asks you to confirm in the guard window"
    if step.do in ("home", "home_back"):
        return f"{STEP_TYPES[step.do].tools[0]} asks you to confirm in the guard window (the home context)"
    if step.do == "ask_human":
        return "asks you: " + step.params["say"]
    if step.do == "threedsx":
        return "n3ds_3dsx_run asks you to approve in the guard window if the scan finds a reach beyond an ordinary app"
    if step.do == "reset":
        return "n3ds_reset_to may ask you to confirm an install (when its profile names a cia)"
    return ""


# ------------------------------------------------------------------ plan
def plan(
    recipe: Recipe,
    manifest: Manifest,
    specs: Mapping[str, ToolSpec],
    registered: Collection[str],
    validate: Callable[[ToolSpec, Mapping[str, Any]], dict[str, Any]],
    flags: Callable[[str], bool],
    inputs: Mapping[str, str] | None,
    *,
    digest: str | None = None,
    widening_digest: str | None = None,
    parameters: Callable[[ToolSpec], frozenset[str]] | None = None,
) -> Plan:
    """PLAN 4.11 steps 2-4.

    ``flags(name)`` is True when the flag is on. ``digest`` and ``widening_digest`` are the accepted manifest's; the
    facade ``Manifest`` does not carry them, so the wiring passes them. ``parameters`` is ``Registry.parameters``; it
    defaults to ``tool_parameters``. Raises ``RecipeError``."""
    notes: list[str] = []
    wide = widening_digest if widening_digest is not None else getattr(manifest, "widening_digest", "")
    full = digest if digest is not None else getattr(manifest, "digest", "")

    # 2. match the manifest
    if recipe.app != manifest.name:
        raise RecipeError("mismatch", f"recipe app {recipe.app!r} is not manifest {manifest.name!r}")
    if recipe.title_id.upper() != manifest.title_id.upper():
        raise RecipeError("mismatch", f"title_id: the recipe says {recipe.title_id}, the accepted manifest says {manifest.title_id}")
    if recipe.manifest_digest is not None:
        if not wide:
            raise RecipeError("mismatch", "manifest_digest is pinned, but this manifest's widening digest is not available to compare")
        if recipe.manifest_digest.lower() != wide.lower():
            raise RecipeError("mismatch", "manifest_digest: the accepted manifest's widening digest is not the one the recipe pins")

    values, checked = resolve_inputs(recipe, inputs)
    if not checked:
        notes.append("the run inputs were not given: type-correct placeholders stood in for them")
    used = {ref.name for s in recipe.all_steps for ref in s.params.values() if isinstance(ref, InputRef)}
    if recipe.build.input:
        used.add(recipe.build.input)
    for name in recipe.inputs:
        if name not in used:
            notes.append(f"input {name!r} is not used by any step")

    ctx = _Context(recipe, manifest, specs, registered, validate, flags, values, parameters or tool_parameters)
    _net_order(recipe)

    # the held-step rule, again with the flag as it stands now (a recipe parsed with the flag on is re-checked with it off)
    flag_on = bool(flags(LOG_READ_RUNNING))
    all_logs_have_fsmatrix = any(path.rsplit("/", 1)[-1].casefold() == FSMATRIX_NAME for path in manifest.logs)

    def always(step: Step) -> bool:
        return _schema.explicit_fsmatrix(step) or (step.do == "pull" and step.params["logs"] == "all" and all_logs_have_fsmatrix)

    issues = held_order_issues(recipe.steps, flag_on=flag_on, always_held=always) + held_order_issues(
        recipe.final, flag_on=flag_on, always_held=always)  # fmt: skip
    if issues:
        raise RecipeError("invalid", issues[0])
    if flag_on:
        notes.append("log_read_running is on: the held-log order is reported, not enforced (fsmatrix.csv is always enforced)")

    # 3. match the server
    planned: list[PlannedStep] = []
    tools: set[str] = set()
    group = Group.CORE
    crash_legs = _crash_legs(recipe)
    for step in recipe.all_steps:
        segment = -1 if step.final else 0  # the real segment is set below
        if step.do == "camera" and step.skip_if_hidden and ctx.spec(step, "n3ds_camera_frame", optional=True) is None:
            planned.append(PlannedStep(step, (), 0.0, segment, "", "camera tool not registered (skip_if_hidden)"))
            continue
        if step.timed is not None:  # a timed window opens with n3ds_quiet (R1.3): under default or core it is hidden
            ctx.spec(step, QUIET_TOOL)
        if step.do == "ask_human" and step.params.get("drops_link"):  # N2: name the missing preflight before the catch_end
            ctx.spec(step, PREFLIGHT_TOOL)
        pairs, extra = _calls(ctx, step)
        address = manifest.net_address_file
        if address and any(tool == "n3ds_get" and path_key(args["path"]) == path_key(address) for tool, args in pairs):
            raise RecipeError("invalid", f"{ctx.where(step)}: no step reads the net address_file")
        calls: list[PlannedCall] = []
        overrun = STEP_TYPES[step.do].overrun_s
        for tool, args in pairs:
            spec = ctx.spec(step, tool)
            assert spec is not None
            stray = sorted(set(args) - ctx.parameters(spec))
            if stray:
                raise RecipeError("hidden", f"{ctx.where(step)}: {tool} has no parameter {stray[0]!r} in this server")
            if step.timed is not None and spec.needs_gdb and step.do != "launch":
                raise RecipeError("invalid", f"{ctx.where(step)}: a timed window allows no tool that uses GDB ({tool})")
            try:
                good = dict(validate(spec, args))
            except ValueError as exc:
                raise RecipeError("bad_argument", f"{ctx.where(step)}: {tool}: {exc}") from None
            try:
                deadline = spec.budget_for(good).deadline_s
            except ValueError as exc:
                raise RecipeError("bad_argument", f"{ctx.where(step)}: {tool}: {exc}") from None
            calls.append(PlannedCall(tool, good, deadline + overrun + RECIPE_STEP_OVERHEAD_S))
            tools.add(tool)
            group = max(group, TOOL_GROUP.get(tool, Group.ALL), key=lambda g: g.rank)
        if step.do == "ask_human":
            group = max(group, Group.ALL if step.params.get("drops_link") else Group.CORE, key=lambda g: g.rank)
        _stop_flag(ctx, step)
        budget = _price(step, calls, extra)
        planned.append(PlannedStep(step, tuple(calls), budget, segment, _guard_question(ctx, step), "", crash_legs.get(step.id, "")))

    _build_notes(recipe, notes)
    _catch_note(recipe, notes)
    planned = _quiet_windows(ctx, planned, tools)
    group = max([group] + [TOOL_GROUP.get(t, Group.ALL) for t in tools], key=lambda g: g.rank)
    finally_budget = sum(p.budget_s for p in planned if p.step.final)
    for item in planned:  # S2: a step's cap counts the finally reserve (the finally runs in the same call)
        reserve = 0.0 if item.step.final else finally_budget
        if item.budget_s + reserve > RECIPE_STEP_MAX_S:
            raise RecipeError(
                "invalid",
                f"{ctx.where(item.step)}: worst case {item.budget_s:.0f} s"
                + (f" plus the {finally_budget:.0f} s finally reserve" if reserve else "")
                + f" is above the {RECIPE_STEP_MAX_S:.0f} s a step may take",
            )
    if finally_budget > RECIPE_FINALLY_MAX_S:
        raise RecipeError("invalid", f"the [[finally]] list's worst case is {finally_budget:.0f} s; the cap is {RECIPE_FINALLY_MAX_S:.0f} s")

    body_ids = {s.id for s in recipe.repeat.body} if recipe.repeat is not None else set()
    templates = [p for p in planned if p.step.id in body_ids]
    planned, segments = _segment([p for p in planned if p.step.id not in body_ids], finally_budget)
    repeat_plan: RepeatPlan | None = None
    total = sum(p.budget_s for p in planned)
    lease = total + RECIPE_BOUNDARY_MARGIN_S * (segments - 1) + LEASE_MARGIN_S
    if recipe.repeat is not None:
        planned, repeat_plan, passes_total, passes_lease = _unroll(recipe.repeat, templates, planned, segments, finally_budget)
        total += passes_total
        lease += RECIPE_BOUNDARY_MARGIN_S + passes_lease  # the boundary into the block, then the passes
        segments += recipe.repeat.times
        notes.append(_repeat_note(repeat_plan, lease))
    if lease > LEASE_MAX_MINUTES * 60:
        raise RecipeError("invalid", f"needs a lease of {lease / 60:.0f} min; the guard grants at most {LEASE_MAX_MINUTES}")
    return Plan(recipe, manifest.name, full, wide, tuple(planned), finally_budget, total, lease, segments,
                group.value, tuple(sorted(tools)), tuple(notes), checked, "reported" if flag_on else "enforced",  # type: ignore[arg-type]
                *finally_orders(recipe.final), repeat=repeat_plan)  # fmt: skip


def _unroll(block: Any, templates: list[PlannedStep], planned: list[PlannedStep], first_segment: int,
            finally_budget: float) -> tuple[list[PlannedStep], RepeatPlan, float, float]:
    """K23 (A6): unroll the ``[[repeat]]`` block at plan time. Pass ``k`` is one segment holding each body step whose ``every`` divides
    ``k`` (an occurrence is the written step with the id ``<id>-p<k>``). The block sits after the main list and before the finally.

    Returns the steps (main, the occurrences, finally), the ``RepeatPlan``, the occurrences' total budget and the passes' lease: the
    sum over the passes of max(``every_s``, the pass's worst case), because the marks are absolute and a late pass never moves the
    next mark. A pass whose call (the sleep, the pass, the finally reserve) is over ``REPEAT_CALL_MAX_S`` is ``invalid``."""
    occurrences: list[PlannedStep] = []
    worst: list[float] = []
    for k in range(block.times):
        cost = 0.0
        for item in templates:
            if k % item.step.every:
                continue
            step = dataclasses.replace(item.step, id=f"{item.step.id}-p{k}")
            occurrences.append(dataclasses.replace(item, step=step, segment=first_segment + k, repeat_pass=k))
            cost += item.budget_s
        if len(occurrences) > _schema.REPEAT_UNROLLED_MAX:
            raise RecipeError("invalid", f"[[repeat]] unrolls to more than {_schema.REPEAT_UNROLLED_MAX} steps")
        worst.append(cost + RECIPE_BOUNDARY_MARGIN_S + LEASE_MARGIN_S)
        call = block.every_s + worst[-1] + finally_budget
        if call > REPEAT_CALL_MAX_S:
            raise RecipeError("invalid", f"[[repeat]] pass {k}: its call needs {call:.0f} s (the sleep, the pass and the finally reserve); a call holds {REPEAT_CALL_MAX_S:.0f} s. Split the soak into two recipes")
    main = [p for p in planned if not p.step.final]
    final = [p for p in planned if p.step.final]
    repeat = RepeatPlan(block.times, block.every_s, first_segment, tuple(worst))
    return main + occurrences + final, repeat, sum(p.budget_s for p in occurrences), sum(max(float(block.every_s), w) for w in worst)


def _repeat_note(repeat: RepeatPlan, lease_s: float) -> str:
    risky = repeat.late_risk
    late = f"; {len(risky)} pass(es) may be late (worst case over {repeat.every_s} s): {', '.join(map(str, risky[:12]))}{'...' if len(risky) > 12 else ''}" if risky else ""
    return f"repeat: {repeat.times} passes, one every {repeat.every_s} s; needs about {lease_s / 60:.0f} min{late}"


def _crash_legs(recipe: Recipe) -> dict[str, str]:
    """PLAN 4.6.1 v6: the leg each main ``crash_check`` gets at check time. A catch is live from a step that opens it until a
    ``catch_end`` or ``close``; the runner reads the tracker and ``catch_check()`` again at run time and may choose differently."""
    legs: dict[str, str] = {}
    live = False
    for step in recipe.steps:
        if step.do == "crash_check":
            legs[step.id] = "catch" if live else "errf"
        elif _schema.opens_catch(step, recipe.catch):
            live = True
        elif step.do in ("catch_end", "close"):
            live = False
    for step in recipe.final:
        if step.do == "crash_check":
            legs[step.id] = "errf"
    return legs


def finally_orders(final: tuple[Step, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """PLAN 4.7.1 v6: both orders of the finally list, as step ids. A running catch or none: ``override_clear``, ``catch_end``,
    ``close``, the rest as written. A stopped catch: ``catch_end`` first, then ``override_clear``, ``close``, the rest."""

    def order(ranks: Mapping[str, int]) -> tuple[str, ...]:
        keyed = [(ranks.get(s.do, len(ranks)), i, s.id) for i, s in enumerate(final)]
        return tuple(sid for _rank, _i, sid in sorted(keyed))

    return (
        order({"override_clear": 0, "catch_end": 1, "close": 2}),
        order({"catch_end": 0, "override_clear": 1, "close": 2}),
    )


def _quiet_windows(ctx: _Context, planned: list[PlannedStep], tools: set[str]) -> list[PlannedStep]:
    """S1 (review): a timed window opens with ``n3ds_quiet(seconds = ceil(the window's worst case) + 2)`` on its first step
    and closes with ``n3ds_quiet(0)`` on its last (PLAN 4.8, 5.4 v5: the segment is its open, its steps and its close).
    Both are planned calls, so ``tools_called``, the group and the step and segment budgets pick them up."""
    out = list(planned)
    index = 0
    while index < len(out):
        label = out[index].step.timed
        if label is None or out[index].step.final:
            index += 1
            continue
        end = index
        while end + 1 < len(out) and not out[end + 1].step.final and out[end + 1].step.timed == label:
            end += 1
        worst = sum(p.budget_s for p in out[index : end + 1])
        seconds = min(math.ceil(worst) + QUIET_WINDOW_MARGIN_S, QUIET_MAX_S)
        first, last = out[index], out[end]
        opened = _quiet_call(ctx, first.step, seconds)
        closed = _quiet_call(ctx, last.step, 0)
        if end == index:
            out[index] = _with_calls(first, (opened, *first.calls, closed))
        else:
            out[index] = _with_calls(first, (opened, *first.calls))
            out[end] = _with_calls(last, (*last.calls, closed))
        tools.add(QUIET_TOOL)
        index = end + 1
    return out


def _quiet_call(ctx: _Context, step: Step, seconds: int) -> PlannedCall:
    spec = ctx.spec(step, QUIET_TOOL)
    assert spec is not None
    try:
        good = dict(ctx.validate(spec, {"seconds": seconds}))
        deadline = spec.budget_for(good).deadline_s
    except ValueError as exc:
        raise RecipeError("bad_argument", f"{ctx.where(step)}: {QUIET_TOOL}: {exc}") from None
    return PlannedCall(QUIET_TOOL, good, deadline + RECIPE_STEP_OVERHEAD_S)


def _with_calls(item: PlannedStep, calls: tuple[PlannedCall, ...]) -> PlannedStep:
    added = sum(c.budget_s for c in calls) - sum(c.budget_s for c in item.calls)
    return PlannedStep(item.step, calls, item.budget_s + added, item.segment, item.guard_question, item.skipped, item.crash_leg)


def _stop_flag(ctx: _Context, step: Step) -> None:
    """S1: a step that can leave the catch stopped (``break``, ``watchpoint`` with ``on``), and a main ``catch_end`` with
    ``kill_if_stopped = true``, need ``gdb_kill``, so the finally can end a stopped catch. REFUSED ``FLAG_OFF`` at check
    and at start, nothing sent."""
    wants = may_stop_catch(step) or (step.do == "catch_end" and not step.final and bool(step.params.get("kill_if_stopped")))
    if wants and not ctx.flags(GDB_KILL):
        raise RecipeError("flag_off", f"{ctx.where(step)}: needs the flag {GDB_KILL} (off): without it nothing can end a stopped catch")


def _price(step: Step, calls: list[PlannedCall], extra: float) -> float:
    """A step's worst case. ``crash_check`` runs one of its two legs (the larger is priced); ``ask_human`` waits for the
    reply (``timeout_s`` + the reply margin), and with ``drops_link`` for the link to come back as well."""
    if step.do in ALTERNATIVE_CALLS:
        return max(c.budget_s for c in calls)
    budget = sum(c.budget_s for c in calls) + extra
    if step.do == "close" and not step.final:  # LF-CLOSE FIX1 A: a refused main close asks the person once (timeout + margin), then runs once more.
        # A finally close is priced as before: its question is asked only from the time the finally has left (the finally is capped at 300 s).
        budget += sum(c.budget_s for c in calls) + CLOSE_ASK_TIMEOUT_S + ASK_HUMAN_REPLY_MARGIN_S
    if step.do == "ask_human":
        budget += float(step.params.get("timeout_s", ASK_HUMAN_TIMEOUT_DEFAULT_S)) + ASK_HUMAN_REPLY_MARGIN_S
        if step.params.get("drops_link"):
            budget += DROPS_LINK_WAIT_S
    return budget


def _build_notes(recipe: Recipe, notes: list[str]) -> None:
    """Notes for the check report that need no error: a keyed span that nothing observes."""
    if recipe.build.expect == "none":
        notes.append('the build is not identified ([build] expect = "none"): a PASS reads "PASS (build not identified)"')
        return
    keyed = recipe.steps[recipe.keyed_from :]
    # launch reports no build id until X2 (K7-3 review N2): only a build step or an expect_probe status can observe one
    sources = [s for s in keyed if s.do == "build" or (s.do == "expect_probe" and s.params["what"] == "status")]
    if recipe.build.require_proven and not sources:
        notes.append("no step in the keyed span can observe a build id: the run can only end UNPROVEN (build not observed)")


def _catch_note(recipe: Recipe, notes: list[str]) -> None:
    """NOHANDS C: an app started without a catch dies with nothing to read when nobody is at the console."""
    launches = [s for s in recipe.steps if s.do == "launch"]
    if launches and not any(_schema.opens_catch(s, recipe.catch) for s in recipe.steps):
        notes.append("a crash here leaves no registers: set catch = true in the header and add catch_end to [[finally]] (the emulator skips such a launch)")


def _segment(planned: list[PlannedStep], finally_budget: float = 0.0) -> tuple[list[PlannedStep], int]:
    """One segment per step, or per whole timed window (PLAN 5.4 v5): the finally runs in the call that stops. A window
    above ``RECIPE_STEP_MAX_S`` is ``invalid`` (a window never spans a call)."""
    units: list[list[PlannedStep]] = []
    for item in (p for p in planned if not p.step.final):
        label = item.step.timed
        if label is not None and units and units[-1][0].step.timed == label:
            units[-1].append(item)
        else:
            units.append([item])
    out: dict[str, int] = {}
    for number, unit in enumerate(units):
        cost = sum(p.budget_s for p in unit)
        if len(unit) > 1 and cost + finally_budget > RECIPE_STEP_MAX_S:  # S2: with the finally reserve
            raise RecipeError("invalid", f"timed window {unit[0].step.timed!r} needs {cost:.0f} s plus the {finally_budget:.0f} s finally reserve; a call holds {RECIPE_STEP_MAX_S:.0f} s")
        for item in unit:
            out[item.step.id] = number
    result = [PlannedStep(p.step, p.calls, p.budget_s, -1 if p.step.final else out[p.step.id], p.guard_question, p.skipped, p.crash_leg)
              for p in planned]  # fmt: skip
    return result, max(len(units), 1)
