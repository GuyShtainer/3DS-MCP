"""The two explore tools (B2 plan sections 5 and 6): ``n3ds_explore`` (the console) and ``n3ds_explore_emu`` (the PC emulator).

Both play random inputs on the test app, find a fault, panic or hang, shrink the input log to the smallest one that fails the same
way, and save it as a recipe under the state folder (never the repo). Both sit in the ``all`` group only.

``n3ds_explore`` is a CONSOLE tool (``needs_gdb``, flags ``gdb_attach``, ``gdb_kill``, ``link_launch_app``). Before any input it calls
``allow.check_app(..., console=True)``, then checks the app is not already running, then ``await allow.backup_save(...)`` into the run
folder; a refusal or a failed backup sends nothing. ``n3ds_explore_emu`` is LOCAL: ``check_app(..., console=False)``, no backup, and it
holds the Mac's heavy lock for the whole call. Every console action is a gate child of the explore call (``ConsoleBackend``).

``build_explore_tools(services)`` takes a callable returning ``ExploreServices``: the registry exists only after ``assemble``. The
backends, the run folder, the running check and the plan check are seams, so a test runs both tools on stubs.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, ContextManager

import anyio

from threeds_mcp.explore import allow
from threeds_mcp.explore.console import (
    INPUT_S_DEFAULT,
    RESET_S_DEFAULT,
    ConsoleBackend,
    ConsoleConfig,
    ConsoleLatched,
    ConsoleStop,
    Finding,
    RunLog,
    replay_verdict,
)
from threeds_mcp.explore.emulator import EmulatorBackend, action_times_ms
from threeds_mcp.explore.model import (
    GAP_MAX_MS,
    GAP_MIN_MS,
    GEN_VERSION,
    SEED_MAX,
    Action,
    ExploreLog,
    GenConfig,
    Outcome,
    Sent,
    Weights,
    allowed_buttons,
    draw_seed,
    generate,
)
from threeds_mcp.explore.recipe_out import Finding as RecipeFinding
from threeds_mcp.explore.recipe_out import pack, write_recipe
from threeds_mcp.explore.shrink import CONSOLE_CONFIRM, EMULATOR_CONFIRM, ESTIMATE_MARGIN, GapOps, ShrinkBudget, ShrinkState, shrink
from threeds_mcp.explore.signature import Signature
from threeds_mcp.gdb.catch import STOPPED_EXITS
from threeds_mcp.manifests.boot import process_key
from threeds_mcp.input._rules import forbidden_combos, hold_cap_ms
from threeds_mcp.recipes.backend_emu import EmulatorUnavailable, HarnessFactory, unavailable_factory
from threeds_mcp.recipes.plan import plan as make_plan
from threeds_mcp.recipes.schema import Recipe, RecipeError
from threeds_mcp.run import evidence as run_evidence
from threeds_mcp.run.transcript import RecordError, RunRefused
from threeds_mcp.screens.templates import TemplateStore
from threeds_mcp.screens.video import heavy_lock
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession, StepTag
from threeds_mcp.server.results import Reason, Refused, ResultClass, ToolResult, failed, ok, refused, unknown
from threeds_mcp.server.spec import Kind, ToolSpec

LOG = logging.getLogger(__name__)

END_SLACK_S = 180  # the kill budget (about 102 s) plus a launch and cleanup (plan section 4)
EXPLORE_CALL_MAX_S = 3600  # server/deadlines.py RECIPE_RUN_MAX_S
FOLDER = "explore"
SECONDS_RANGE = (30, 1800)
SHOT_RANGE, HANG_RANGE = (5, 60), (10, 600)
MAX_ACTIONS_CAP = 20000
CONSOLE_CAPS = {"max_replays": 120, "shrink_s": 1800}
EMU_CAPS = {"max_replays": 400, "shrink_s": 3600}
TARGET_KINDS = ("fault", "panic", "hang", "user_break", "exit")
COLD_START_BY_HAND = ("a console run cannot restart the app by itself (only a person closes it, from HOME), so its shrink and replays are "
                      "skipped as not confirmed; the run, its finding and its log are kept; shrink the same seed with n3ds_explore_emu")
CONSOLE_SHRINKABLE = ("panic", "hang", "user_break", "exit")  # a fault stays stopped on the console (B1): the emulator shrinks it
WATCH_S = {"hang": 15.0, "other": 5.0}
EMU_WATCH_S = 2.0
EMU_ACTIONS_CAP = 5000
HIDDEN_EVENTS = ("shot", "hang_check", "launch")
EVENTS_SHOWN = 20
SHA_SHOWN = 12  # a reply never carries a hex run over 16 characters
PLAIN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
LATCHED, LEFT, INPUT_FAILED, LAUNCH_FAILED = "latched", "left", "input_failed", "launch_failed"
PACED_LEFT = "not_run (left)"  # the paced replay raised ConsoleStop("left"): the app was found at HOME
NO_SHRINK_ENDS = (LATCHED, LEFT, INPUT_FAILED, LAUNCH_FAILED, "cancelled")


# ---------------------------------------------------------------------------------------------------------------- services
class SessionView:
    """``console.CatchView`` over the server's catch client: always the current session, no packet sent. ``hang_rows`` reads the
    ``catch/<file>`` the hang tool named in its reply (the ``report`` rows), so a probe hang's signature names
    its threads."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def _session(self) -> Any:
        return getattr(self._client, "catch_session", None)

    state = property(lambda self: str(getattr(self._session(), "state", "idle")))
    kind = property(lambda self: getattr(self._session(), "kind", None))
    ended = property(lambda self: getattr(self._session(), "ended", None))
    last_summary = property(lambda self: getattr(self._session(), "last_summary", None) or {})
    last_stop = property(lambda self: getattr(self._session(), "last_stop", None))
    stops_collected = property(lambda self: int(getattr(self._session(), "stops_collected", 0) or 0))

    def hang_rows(self, file: str | None) -> Sequence[Mapping[str, Any]]:
        """The thread rows of the hang report file the hang tool named in its reply (``result.data["file"]``, a bare name in the session's
        ``catch`` folder), never a per-session counter: every replay's session is new, so its counter repeats names in the call's one run
        folder. ``LookupError`` when there is no file name, no session or folder, or the file is unreadable: the caller treats an
        unclear hang as UNKNOWN, never as an empty signature."""
        run_dir = getattr(self._session(), "run_dir", None)
        if not isinstance(file, str) or not PLAIN_NAME.fullmatch(file) or run_dir is None:
            raise LookupError("no saved hang report to read the threads from")
        try:
            body = json.loads((Path(run_dir) / "catch" / file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LookupError(f"the hang report {file} is not readable") from exc
        rows = body.get("report") if isinstance(body, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise LookupError(f"the hang report {file} has no thread rows")
        return rows


@dataclass
class ExploreServices:
    """What the two tools read. The first six are the server's own parts; the rest are seams (``None``: the real thing)."""

    console: Any
    gate: Any
    registry: Any
    catch_view: Callable[[], Any]
    templates: Callable[[], Path]
    state: Callable[[], Path]  # the state folder: runs/, recipes/ and the heavy lock's home
    open_run: Callable[[], ContextManager[Path]] | None = None
    console_backend: Callable[[Any, Any, TemplateStore, ConsoleConfig], Any] | None = None
    emulator_backend: Callable[[Any, str | None], Any] | None = None
    app_running: Callable[[Any, Any], Awaitable[bool]] | None = None
    plan_check: Callable[[Recipe, Any], object] | None = None
    combos: Callable[[], Sequence[frozenset[str]] | None] = forbidden_combos
    harness_factory: HarnessFactory = unavailable_factory
    clock: Callable[[], float] = time.monotonic
    symbolize: Callable[[Any], Callable[[int], str | None]] = lambda manifest: (lambda pc: None)  # noqa: E731, ARG005

    @classmethod
    def from_wiring(cls, wiring: Any, gate: Any, registry: Any, *, state: Callable[[], Path] | None = None) -> ExploreServices:
        from threeds_mcp.config import state_dir  # noqa: PLC0415 - the real state folder, only when wired for real

        return cls(wiring.console, gate, registry, lambda: SessionView(wiring.client), lambda: (state or state_dir)() / "templates", state or state_dir)

    # ---- the real defaults of each seam ---------------------------------------------------------------------------------------
    def runs_root(self) -> Path:
        return Path(getattr(self.console.run, "runs_root", None) or self.state() / "runs")

    def run_scope(self) -> ContextManager[Path]:
        return self.open_run() if self.open_run is not None else _store_run(self.console.run)

    def make_console_backend(self, session: Any, manifest: Any, store: TemplateStore, cfg: ConsoleConfig) -> Any:
        if self.console_backend is not None:
            return self.console_backend(session, manifest, store, cfg)
        specs = {spec.name: spec for spec in self.registry.active()}
        return ConsoleBackend(self.gate, session, specs, self.catch_view(), manifest, store, cfg)

    def make_emulator_backend(self, manifest: Any, start: str | None) -> Any:
        if self.emulator_backend is not None:
            return self.emulator_backend(manifest, start)
        return EmulatorBackend(self.harness_factory, {"app": manifest.name}, start, self.symbolize(manifest))

    async def running(self, session: Any, manifest: Any) -> bool:
        if self.app_running is not None:
            return await self.app_running(session, manifest)
        specs = {spec.name: spec for spec in self.registry.active()}
        tag = StepTag("explore", 0, "processes", 0, False, False, soft=True)
        session.at_boundary = False
        out = await self.gate.run_step(session, specs["n3ds_processes"], {}, tag=tag)
        if out.result.cls is not ResultClass.OK:
            raise Refused(Reason.INTERNAL, f"explore could not list the processes ({out.result.cls.value}); nothing was sent")
        listed = {process_key(str(p.get("name"))) for p in out.result.data.get("processes", [])}
        return process_key(str(manifest.process_name)) in listed

    def check_plan(self, recipe: Recipe, manifest: Any) -> object:
        if self.plan_check is not None:
            return self.plan_check(recipe, manifest)
        specs = {spec.name: spec for spec in self.registry.active()}
        manifests = self.console.manifests
        return make_plan(recipe, manifest, specs, set(specs), self.registry.validate_args, self.console.calibration.flag, None,
                         digest=manifests.digest(manifest.name) or "", widening_digest=manifests.widening_digest(manifest.name) or "",
                         parameters=self.registry.parameters)  # fmt: skip


@contextlib.contextmanager
def _store_run(store: Any) -> Iterator[Path]:
    """The folder explore writes in: the agent's open run, or its own ``runs/<stamp>-explore`` ended in the same call. A recipe's run
    is refused ``busy``."""
    info = store.current()
    if info is not None:
        if getattr(info, "owner", "") == "recipe":
            raise Refused(Reason.BUSY, "a recipe run is open; explore does not write inside it")
        yield Path(info.folder)
        return
    try:
        info = store.start("explore", owner="explore")
    except RunRefused as exc:
        raise Refused(Reason.BUSY, exc.text) from exc
    try:
        yield Path(info.folder)
    finally:
        try:
            store.end("UNPROVEN", "explore call ended", owner="explore")
        except (RunRefused, RecordError):
            LOG.exception("the explore run could not be ended")


# ---------------------------------------------------------------------------------------------------------------- arguments
def _bad(text: str) -> Refused:
    return Refused(Reason.BAD_ARGUMENT, text)


def _int(name: str, value: object, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise _bad(f"{name} must be a whole number from {low} to {high}")
    return value


def _number(args: Mapping[str, Any], name: str, default: int) -> float:
    value = args.get(name, default)
    return float(value) if type(value) in (int, float) else float(default)


def explore_budget(args: Mapping[str, Any]) -> ToolBudget:
    """The gate budget of ``n3ds_explore``: ``total_s = seconds + shrink_s + END_SLACK_S`` as the deadline, lease 0 (each child checks its
    own lease). Capped at ``EXPLORE_CALL_MAX_S``; a call that asks for more is refused by its own body."""
    total = _number(args, "seconds", 120) + _number(args, "shrink_s", 900) + END_SLACK_S
    return ToolBudget(min(total, float(EXPLORE_CALL_MAX_S)), 0.0)


@dataclass(frozen=True)
class Plan:
    """The checked arguments both tools share."""

    app: str
    seconds: int
    seed: int
    weights: Weights
    gen: GenConfig
    max_replays: int
    shrink_s: int
    finding: int
    shrink: bool
    total_s: int
    t0: float = 0.0  # the call's start on ``ExploreServices.clock``: launch and backup time count in ``total_s``


def _parse(services: ExploreServices, args: Mapping[str, Any], caps: Mapping[str, int], *, emulator: bool) -> Plan:
    app = args["app"]
    if type(app) is not str or not app:
        raise _bad("app is the name of an accepted manifest")
    seconds = _int("seconds", args["seconds"], *SECONDS_RANGE)
    max_replays = _int("max_replays", args["max_replays"], 1, caps["max_replays"])
    shrink_s = _int("shrink_s", args["shrink_s"], 1, caps["shrink_s"])
    total = seconds + shrink_s + END_SLACK_S
    if total > EXPLORE_CALL_MAX_S:
        raise _bad(f"seconds + shrink_s + {END_SLACK_S} s of cleanup is {total} s; one call may take at most {EXPLORE_CALL_MAX_S} s")
    seed = args["seed"]
    seed = draw_seed() if seed is None else _int("seed", seed, 0, SEED_MAX)
    finding = _int("finding", args["finding"], 1, 1000)
    raw = dict(args["weights"] or {})
    if emulator:
        if any(raw.get(kind, 0) for kind in ("stick", "cstick")):
            raise _bad("the emulator takes no stick input: leave stick and cstick out of weights")
        raw = {"stick": 0, "cstick": 0, **raw}
    try:
        buttons = allowed_buttons(list(args["ban"] or ()))
        weights = Weights.parse(raw, buttons, args["chords"], combos=services.combos())
        grid = tuple(args["touch_grid"]) if args["touch_grid"] is not None else (8, 6)
        mask = tuple(tuple(rect) for rect in (args["touch_mask"] or ()))
        gen = GenConfig(hold_cap_ms(services.console.calibration), grid, mask)  # type: ignore[arg-type]
    except (TypeError, ValueError, KeyError) as exc:
        raise _bad(f"bad explore argument: {str(exc)[:160]}") from exc
    return Plan(app, seconds, seed, weights, gen, max_replays, shrink_s, finding, bool(args["shrink"]), total, services.clock())


def _manifest(services: ExploreServices, app: str) -> Any:
    manifest = services.console.manifests.get(app)
    if manifest is None:
        raise _bad(f"no accepted manifest named {app!r}; accept one with n3ds_manifest_accept")
    return manifest


# ---------------------------------------------------------------------------------------------------------------- files
def _write_json(folder: Path, name: str, data: object) -> None:
    run_evidence.write_evidence(run_evidence.evidence_path(folder, FOLDER, name), json.dumps(data, sort_keys=True, indent=1).encode("ascii"))


def _read_json(folder: Path, name: str) -> Any:
    try:
        return json.loads((folder / FOLDER / name).read_text(encoding="ascii"))
    except (OSError, ValueError) as exc:
        raise _bad(f"the run has no usable {FOLDER}/{name}") from exc


def _signature_json(signature: Signature | None) -> list[Any] | None:
    return None if signature is None else json.loads(json.dumps(signature))


def _signature_of(data: object) -> Signature:
    def fix(value: Any) -> Any:
        return tuple(fix(v) for v in value) if isinstance(value, list) else value

    return fix(data)


def _function(signature: Signature) -> str:
    for part in signature[1:]:
        if isinstance(part, str) and part != "probe":
            return part[:60]
        if isinstance(part, tuple) and part and isinstance(part[0], str):
            return part[0][:60]
    return ""


# ---------------------------------------------------------------------------------------------------------------- shrink glue
def _duration_ms(action: Action) -> int:
    args = action.args
    if "steps" in args:
        return sum(int(step.get("ms", 0)) for step in args["steps"])
    return int(args.get("hold_ms", args.get("ms", 0)))


def cut_at(log: ExploreLog, at_ms: int) -> tuple[Sent, ...]:
    """The actions that started at or before the failure time ``at_ms`` (the tail after the failure is cut away)."""
    return tuple(s for s in log.sent if s.t_ms <= at_ms)


def keep_time(items: Sequence[Sent], drop: Sequence[int], carry_ms: Callable[[Action], int] | None = None) -> list[Sent]:
    """Remove ``drop`` (indices) and add each removed action's ``carry_ms`` to the next survivor's gap, so the survivors keep their
    original times. ``carry_ms`` is the backend's own cost of one call (the console's includes the input child's wall time); with none
    it is the gap plus the action's duration. Removed items with no survivor after them just go (the tail)."""
    carry_of = carry_ms or (lambda action: action.gap_ms + _duration_ms(action))
    gone, carry, out = set(drop), 0, []
    for index, item in enumerate(items):
        if index in gone:
            carry += carry_of(item.action)
        else:
            out.append(dataclasses.replace(item, action=dataclasses.replace(item.action, gap_ms=item.action.gap_ms + carry)) if carry else item)
            carry = 0
    return out


GAPS = GapOps(lambda s: s.action.gap_ms, lambda s, gap: dataclasses.replace(s, action=dataclasses.replace(s.action, gap_ms=gap)))


def simplify(item: Sent) -> list[Sent]:
    """Simpler forms of one action: a chord becomes each of its buttons, a swipe a tap at its start."""
    action, forms = item.action, []
    if action.kind == "chord":
        forms = [Action("press", {"buttons": [b], "hold_ms": action.args["hold_ms"]}, action.gap_ms) for b in action.args["buttons"]]
    elif action.kind == "swipe":
        forms = [Action("touch", {"x": action.args["x0"], "y": action.args["y0"], "hold_ms": 100}, action.gap_ms)]
    return [dataclasses.replace(item, action=form) for form in forms]


def _checkpoint_writer(folder: Path, n: int, log: ExploreLog) -> Callable[[ShrinkState[Sent]], None]:
    def write(state: ShrinkState[Sent]) -> None:
        as_log = dataclasses.replace(log, sent=tuple(state.items), events=())
        _write_json(folder, f"shrink-{n}.json", {"phase": state.phase, "replays": state.replays, "confirmed": state.confirmed,
                                                  "cache": state.cache, "items": as_log.to_json()["sent"], "input_ms": state.input_ms})  # fmt: skip

    return write


def _checkpoint_items(log: ExploreLog, rows: Any) -> tuple[Sent, ...]:
    """A shrink folds the gap of every action it drops into the next one, so a checkpoint's gap can pass ``GAP_MAX_MS`` (the log's
    reader refuses that). Read each row with its gap held in range, then put the folded gap back."""
    if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get("action"), dict) for r in rows):
        raise ValueError("the checkpoint items are not a list of sent actions")
    gaps = [r["action"].get("gap_ms") for r in rows]
    held = [{**r, "action": {**r["action"], "gap_ms": min(max(g, GAP_MIN_MS), GAP_MAX_MS) if isinstance(g, int) and not isinstance(g, bool) else g}}
            for r, g in zip(rows, gaps)]  # fmt: skip
    sent = ExploreLog.from_json({**log.to_json(), "sent": held, "events": []}).sent
    return tuple(dataclasses.replace(item, action=dataclasses.replace(item.action, gap_ms=g)) for item, g in zip(sent, gaps))


def _resume_state(folder: Path, n: int, log: ExploreLog) -> ShrinkState[Sent]:
    data = _read_json(folder, f"shrink-{n}.json")
    try:
        items = _checkpoint_items(log, data["items"])
        input_ms = data.get("input_ms")  # an old checkpoint has none: the shrink freezes it from the current mean
        if input_ms is not None and (not isinstance(input_ms, int) or isinstance(input_ms, bool)):
            raise ValueError("input_ms is not an int")
        return ShrinkState(list(items), dict(data["cache"]), int(data["replays"]), bool(data["confirmed"]), str(data["phase"]), input_ms)
    except (KeyError, ValueError, TypeError) as exc:
        raise _bad(f"the shrink checkpoint of finding {n} is not usable") from exc


def _json_data(result: Any, data: dict[str, Any]) -> dict[str, Any]:
    return {"from": result.from_len, "to": result.to_len, "replays": result.replays, "wall_s": round(result.wall_s, 1),
            "stopped_by": result.stopped_by, **({"detail": result.detail[:200]} if result.detail else {}), **data}  # fmt: skip


CONFIRMED, UNCONFIRMED, NOT_CONFIRMED = "confirmed", "unconfirmed", "not_confirmed"
UNCONFIRMED_NOTE = "unconfirmed: the failure was seen once and never replayed (the app stays stopped on a fault); shrink it with n3ds_explore_emu"


def _soft_left_s(plan: Plan, clock: Callable[[], float]) -> float:
    """Seconds of the call's budget left for shrinking: ``total_s`` less the cleanup slack and everything spent so far (the launch, the
    save backup and the explore itself count)."""
    return plan.total_s - END_SLACK_S - (clock() - plan.t0)


def _paced_estimate_s(backend: Any, steps: Sequence[Mapping[str, Any]], watch_s: float) -> float:
    """What a paced replay costs: the reset, each step's own time plus one input and one pace, and the final watch."""
    reset_s = float(getattr(backend, "reset_s", RESET_S_DEFAULT))
    input_s = float(getattr(backend, "input_s", INPUT_S_DEFAULT))
    pace_s = float(getattr(getattr(backend, "cfg", None), "pace_s", 3.0))
    total = reset_s + watch_s
    for step in steps:
        if step.get("do") == "sleep":
            total += float(step["seconds"]) + pace_s
        else:
            own = sum(int(sub.get("ms", 0)) for sub in step.get("steps", ())) / 1000.0 or int(step.get("hold_ms", step.get("ms", 0))) / 1000.0
            total += own + input_s + pace_s
    return total


async def _shrink_finding(
    backend: Any, log: ExploreLog, found: Finding, plan: Plan, folder: Path, *, console: bool, resume: ShrinkState[Sent] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[ExploreLog, dict[str, Any], str]:
    """Cut the tail, shrink, write ``shrink-<n>.json`` and ``min-<n>.json``. Returns the minimal log, the reply's ``shrink`` row and
    its confirmation: ``confirmed``, ``unconfirmed`` (a console fault: the app stays stopped, so the paced confirm cannot run; a recipe
    may be saved, marked unconfirmed) or ``not_confirmed`` (no recipe)."""
    cut = cut_at(log, found.at_ms)
    start = dataclasses.replace(log, sent=cut, events=())
    watch = WATCH_S["hang" if found.kind == "hang" else "other"] if console else EMU_WATCH_S
    if console and getattr(backend, "cold_start_by_hand", False):  # every test below starts with a cold start, which needs a hand
        skipped = {"from": len(cut), "to": len(cut), "replays": 0, "wall_s": 0.0, "stopped_by": "cold_start_by_hand",
                   "paced": "not_run (cold start by hand)", "detail": COLD_START_BY_HAND}  # fmt: skip
        return start, skipped, NOT_CONFIRMED
    if console and found.kind not in CONSOLE_SHRINKABLE:
        row: dict[str, Any] = {"from": len(cut), "to": len(cut), "replays": 0, "wall_s": 0.0, "stopped_by": "fault_on_console"}
        paced = await _paced(backend, start, found, watch, _soft_left_s(plan, clock)) if hasattr(backend, "paced_replay") else "not_run"
        row["paced"] = paced
        if paced in (LATCHED, PACED_LEFT):  # B2 fix C m4: a paced replay that left the app is FAILED app_not_running, never a quiet OK
            row["stopped_by"] = LATCHED if paced == LATCHED else LEFT
            return start, row, NOT_CONFIRMED
        return start, row, {"reproduced": CONFIRMED, "not_reproduced": NOT_CONFIRMED}.get(paced, UNCONFIRMED)

    async def test(items: list[Sent]) -> Any:
        return await replay_verdict(backend, dataclasses.replace(start, sent=tuple(items)), found.signature, watch)

    estimate = (lambda items: backend.estimate_s(items[-1].t_ms if items else 0, len(items), watch)) if hasattr(backend, "estimate_s") else None
    soft_left = _soft_left_s(plan, clock)
    shrink_s = max(1.0, min(float(plan.shrink_s), soft_left))
    knob = "shrink_s ran out" if plan.shrink_s <= soft_left else "the call's total budget (seconds + shrink_s) ran out, not shrink_s alone"
    carry = None
    if hasattr(backend, "carry_ms"):  # N1: freeze the input wall once per shrink (and keep it in the checkpoint), so one drop keeps one key
        resume = resume if resume is not None else ShrinkState(items=list(cut))
        if resume.input_ms is None:
            resume.input_ms = int(round(backend.input_s * 1000))
        carry = functools.partial(backend.carry_ms, input_ms=resume.input_ms)
    result = await shrink(
        cut, test, budget=ShrinkBudget(plan.max_replays, shrink_s, time_knob=knob), tries=2 if console else 1,
        confirm=CONSOLE_CONFIRM if console else EMULATOR_CONFIRM, keep_time=functools.partial(keep_time, carry_ms=carry), estimate=estimate, gaps=GAPS, simplify=simplify,
        checkpoint=_checkpoint_writer(folder, found.n, start), resume=resume,
    )  # fmt: skip
    minimal = dataclasses.replace(start, sent=tuple(result.items))
    _write_json(folder, f"min-{found.n}.json", minimal.to_json())
    paced, stopped_by = "not_run", result.stopped_by
    if console and result.confirmed and result.stopped_by == "done" and hasattr(backend, "paced_replay"):
        paced = await _paced(backend, minimal, found, watch, _soft_left_s(plan, clock))
        if paced in (LATCHED, PACED_LEFT):
            stopped_by = LATCHED if paced == LATCHED else LEFT
    data = _json_data(result, {"paced": paced})
    data["stopped_by"] = stopped_by
    return minimal, data, CONFIRMED if result.confirmed and stopped_by not in (LATCHED, LEFT) else NOT_CONFIRMED


async def _paced(backend: Any, log: ExploreLog, found: Finding, watch_s: float, left_s: float) -> str:
    """The paced confirm of a saved recipe's own steps. Only started when its estimate fits ``left_s`` (the call's budget less the
    cleanup slack); an UNKNOWN child gives ``latched``, never an exception."""
    steps = pack([s.action for s in log.sent])
    if left_s < ESTIMATE_MARGIN * _paced_estimate_s(backend, steps, watch_s):
        return "not_run (budget)"
    try:
        outcome = await backend.paced_replay(steps, watch_s)
    except ConsoleLatched:
        return LATCHED
    except (ConsoleStop, Refused) as exc:
        return f"not_run ({getattr(exc, 'reason', 'refused')})"
    return "reproduced" if outcome.signature == found.signature else "not_reproduced"


def _save_recipe(
    services: ExploreServices, manifest: Any, log: ExploreLog, found: Finding, confirm: str, stopped_by: str
) -> dict[str, Any]:
    if stopped_by == LATCHED:
        return {"recipe_note": "no recipe: a child ended UNKNOWN and the latch is set"}
    if confirm == NOT_CONFIRMED:
        return {"recipe_note": f"no recipe: the shrink did not confirm the failure ({stopped_by})"}
    unconfirmed = confirm == UNCONFIRMED
    marked = RecipeFinding(found.n, found.kind, found.signature, _function(found.signature), unconfirmed=unconfirmed)
    out = write_recipe(log, marked, manifest, services.state(), check=lambda recipe: services.check_plan(recipe, manifest))
    row: dict[str, Any] = {}
    if out.recipe:
        row["recipe"] = out.recipe
        if unconfirmed:
            row["recipe_unconfirmed"] = True
    notes = [n for n in (out.note, UNCONFIRMED_NOTE if unconfirmed and out.recipe else None) if n]
    if notes:
        row["recipe_note"] = "; ".join(notes)
    return row


# ---------------------------------------------------------------------------------------------------------------- the common run
def _event_rows(log: ExploreLog) -> list[dict[str, Any]]:
    return [{"kind": e.kind, "at_ms": e.t_ms} for e in log.events if e.kind not in HIDDEN_EVENTS][:EVENTS_SHOWN]


def _backup_row(backup: allow.SaveBackup | None, run_folder: Path) -> dict[str, Any] | None:
    if backup is None:
        return None
    return {"folder": backup.folder.relative_to(run_folder).as_posix(), "files": [{"name": PurePosixPath(path).name[:40], "length": length, "sha1": sha[:SHA_SHOWN]}
                                                    for path, length, sha in backup.files]}  # fmt: skip


def _write_start(folder: Path, plan: Plan, manifest: Any, tool: str) -> None:
    _write_json(folder, "session.json", {"tool": tool, "app": manifest.name, "seed": plan.seed, "gen_version": GEN_VERSION, "seconds": plan.seconds,
                                         "max_replays": plan.max_replays, "shrink_s": plan.shrink_s, "shrink": plan.shrink})  # fmt: skip


async def _findings(
    services: ExploreServices, backend: Any, manifest: Any, plan: Plan, folder: Path, log: ExploreLog, found: Sequence[Finding], *,
    console: bool, resume: bool,
) -> list[dict[str, Any]]:
    rows = []
    for item in found:
        _write_json(folder, f"finding-{item.n}.json", {"n": item.n, "kind": item.kind, "signature": _signature_json(item.signature),
                                                        "at_ms": item.at_ms, "stop_class": item.outcome.stop_class})  # fmt: skip
        row: dict[str, Any] = {"n": item.n, "kind": item.kind, "signature": _signature_json(item.signature), "at_ms": item.at_ms}
        if plan.shrink and (not resume or item.n == plan.finding):
            state = _resume_state(folder, item.n, log) if resume else None
            # m6: a shrink the emulator cannot finish, or one that runs out of the call's budget, keeps the findings in the reply.
            # The inner scope ends a little before the gate's own deadline (the emulator tool's ``fail_after``).
            hard_s = max(1.0, plan.total_s - 10.0 - (services.clock() - plan.t0))
            try:
                with anyio.move_on_after(hard_s if not console else float("inf")) as scope:
                    minimal, shrunk, confirm = await _shrink_finding(backend, log, item, plan, folder, console=console, resume=state,
                                                                     clock=services.clock)  # fmt: skip
                    row["shrink"] = shrunk
                    row.update(_save_recipe(services, manifest, minimal, item, confirm, shrunk["stopped_by"]))
            except EmulatorUnavailable as exc:
                row["shrink"] = {"stopped_by": "emulator_unavailable", "detail": str(exc)[:160]}
                row["recipe_note"] = "no recipe: the emulator became unavailable during the shrink"
                rows.append(row)
                break
            if scope.cancelled_caught:
                row["shrink"] = {"stopped_by": "timeout", "detail": "the call's budget ran out; the checkpoint is in the run folder"}
                row["recipe_note"] = "no recipe: the shrink ran out of the call's budget (resume it)"
                rows.append(row)
                break
            if shrunk["stopped_by"] == LATCHED:
                row["latched"] = True
        else:
            row["recipe_note"] = "shrink was off for this call"
        rows.append(row)
        if row.get("latched"):
            break
    return rows


def _reply_data(folder: Path, plan: Plan, run: RunLog, rows: list[dict[str, Any]], backup: dict[str, Any] | None) -> dict[str, Any]:
    return {"run": folder.name, "seed": plan.seed, "gen_version": GEN_VERSION, "actions_sent": run.actions_sent, "shots": run.shots,
            "hang_checks": run.hang_checks, "events": _event_rows(run.log), "findings": rows, "stopped_by": run.stopped_by,
            "backup": backup}  # fmt: skip


def _verdict_result(run: RunLog, rows: list[dict[str, Any]], data: dict[str, Any]) -> ToolResult:
    text = f"explore: {len(rows)} finding(s) in {run.actions_sent} action(s), seed {data['seed']}, ended by {run.stopped_by}"
    if run.stopped_by == LATCHED or any(r.get("latched") for r in rows):
        return unknown(Reason.PLAY_FAILED, f"{text}: a child ended UNKNOWN; the latch is set and nothing more was sent", **data)
    if run.stopped_by == LEFT or any(r.get("shrink", {}).get("stopped_by") == LEFT for r in rows):
        return failed(Reason.APP_NOT_RUNNING, f"{text}: a press left the app (a shot matched the HOME menu)", **data)
    if run.stopped_by == LAUNCH_FAILED:
        return failed(Reason.APP_NOT_RUNNING, f"{text}: the launch failed ({run.detail[:120]})", **data)
    if run.stopped_by == INPUT_FAILED:
        return failed(Reason.PLAY_FAILED, f"{text}: an input failed ({run.detail[:120]})", **data)
    if any(r.get("shrink", {}).get("stopped_by") == "cold_start_by_hand" for r in rows):
        text += "; " + COLD_START_BY_HAND
        if any(r.get("kind") == "fault" for r in rows):
            text += "; a fault stays stopped on the console: " + STOPPED_EXITS
    if any(r.get("shrink", {}).get("stopped_by") == "fault_on_console" for r in rows):
        text += "; a fault stays stopped on the console: " + STOPPED_EXITS
    return ok(text, **data)


# ---------------------------------------------------------------------------------------------------------------- the tools
def build_explore_tools(services: Callable[[], ExploreServices]) -> list[ToolSpec]:
    """``n3ds_explore`` and ``n3ds_explore_emu``. ``services`` is called per use (it needs the registry, built after ``assemble``)."""

    async def n3ds_explore(
        session: GateSession, app: str, seconds: int = 120, seed: int | None = None, weights: dict[str, float] | None = None,
        chords: list[str] | None = None, ban: list[str] | None = None, touch_grid: list[int] | None = None,
        touch_mask: list[list[int]] | None = None, shot_every_s: int = 10, hang_every_s: int = 30, targets: list[str] | None = None,
        match: str = "frames", max_actions: int = 2000, shrink: bool = True, max_replays: int = 40, shrink_s: int = 900,
        resume_run: str | None = None, finding: int = 1,
    ) -> ToolResult:  # fmt: skip
        """Press random buttons, touch a grid and play chords on a test app under a catch; find a fault, panic or hang, shrink the input
        log to the smallest one that fails the same way, and save it as a recipe. Sends only inputs, shots and hang checks, never HOME.
        Each shrink test, verdict replay and paced replay needs a cold start, and only a person closes the app (from HOME), so on the
        console the run goes on and keeps its finding and log but its shrink is skipped as "not confirmed": shrink with `n3ds_explore_emu`.
        An app with a save is backed up first. Refused when the app is already running or the HOME-menu template is missing."""
        svc = services()
        args = {"app": app, "seconds": seconds, "seed": seed, "weights": weights, "chords": chords, "ban": ban, "touch_grid": touch_grid,
                "touch_mask": touch_mask, "max_replays": max_replays, "shrink_s": shrink_s, "finding": finding, "shrink": shrink}  # fmt: skip
        try:
            plan = _parse(svc, args, CONSOLE_CAPS, emulator=False)
            _int("shot_every_s", shot_every_s, *SHOT_RANGE)
            _int("hang_every_s", hang_every_s, *HANG_RANGE)
            _int("max_actions", max_actions, 1, MAX_ACTIONS_CAP)
            picked = tuple(targets) if targets is not None else ("fault", "panic", "hang")
            if not picked or not set(picked) <= set(TARGET_KINDS):
                raise _bad(f"targets are some of {', '.join(TARGET_KINDS)}")
            manifest = _manifest(svc, plan.app)
            store = TemplateStore(svc.templates())
            allow.check_app(manifest, store, console=True)  # first: the night-decision rule, the category bit, the template
            with svc.run_scope() as folder:
                if resume_run is not None:
                    _check_resume(svc, resume_run, manifest, "n3ds_explore")  # before the backup: a wrong run sends nothing
                if await svc.running(session, manifest):  # a resume too: the backup must not read a live app's save
                    return refused(Reason.APP_RUNNING, f"{plan.app} is already running; close it first (nothing was sent)")
                backup = await allow.backup_save(svc.console.files, manifest, folder, cap_bytes=svc.console.files.cap_bytes)  # before any input
                cfg = ConsoleConfig(folder.name, float(shot_every_s), float(hang_every_s), targets=picked, match=match, max_actions=max_actions)
                backend = svc.make_console_backend(session, manifest, store, cfg)
                return await _run(svc, backend, manifest, plan, folder, _backup_row(backup, folder), console=True, resume_run=resume_run,
                                  explore=lambda: backend.explore(plan.seconds, generate(plan.seed, plan.weights, plan.gen), seed=plan.seed),
                                  tool="n3ds_explore")  # fmt: skip
        except Refused as exc:
            return refused(exc.reason, exc.text)

    async def n3ds_explore_emu(
        app: str, seconds: int = 300, seed: int | None = None, weights: dict[str, float] | None = None, chords: list[str] | None = None,
        ban: list[str] | None = None, touch_grid: list[int] | None = None, touch_mask: list[list[int]] | None = None, start: str | None = None,
        shrink: bool = True, max_replays: int = 150, shrink_s: int = 1800, resume_run: str | None = None, finding: int = 1,
    ) -> ToolResult:  # fmt: skip
        """The same exploring on the PC emulator: one batch job plays the whole input log with exact timing, a fault shrinks to the
        smallest log, and it is saved as a recipe. Sends nothing to a console; holds the Mac's heavy lock. No stick input."""
        svc = services()
        args = {"app": app, "seconds": seconds, "seed": seed, "weights": weights, "chords": chords, "ban": ban, "touch_grid": touch_grid,
                "touch_mask": touch_mask, "max_replays": max_replays, "shrink_s": shrink_s, "finding": finding, "shrink": shrink}  # fmt: skip
        try:
            plan = _parse(svc, args, EMU_CAPS, emulator=True)
            manifest = _manifest(svc, plan.app)
            allow.check_app(manifest, TemplateStore(svc.templates()), console=False)
            if resume_run is not None:
                _check_resume(svc, resume_run, manifest, "n3ds_explore_emu")
            with heavy_lock(svc.state(), "n3ds_explore_emu"), svc.run_scope() as folder:
                backend = svc.make_emulator_backend(manifest, start)
                try:
                    with anyio.fail_after(plan.total_s):
                        return await _run(svc, backend, manifest, plan, folder, None, console=False, resume_run=resume_run,
                                          explore=lambda: _emulator_run(backend, plan, start), tool="n3ds_explore_emu")  # fmt: skip
                except TimeoutError:
                    return failed(Reason.INTERNAL, f"the emulator explore ran out of its {plan.total_s} s budget; the checkpoint is in the run folder")
        except EmulatorUnavailable as exc:
            return refused(Reason.EMULATOR_UNAVAILABLE, str(exc))
        except Refused as exc:
            return refused(exc.reason, exc.text)

    return [
        ToolSpec("n3ds_explore", n3ds_explore, Kind.CONSOLE, n3ds_explore.__doc__ or "", explore_budget, needs_gdb=True,
                 requires_flag=("gdb_attach", "gdb_kill", "link_launch_app"),
                 reasons=frozenset({Reason.BAD_ARGUMENT, Reason.APP_RUNNING, Reason.APP_NOT_RUNNING, Reason.BUSY})),  # fmt: skip
        ToolSpec("n3ds_explore_emu", n3ds_explore_emu, Kind.LOCAL, n3ds_explore_emu.__doc__ or "", read_only=False,
                 reasons=frozenset({Reason.BAD_ARGUMENT, Reason.EMULATOR_UNAVAILABLE, Reason.MAC_BUSY, Reason.BUSY})),  # fmt: skip
    ]


async def _run(
    svc: ExploreServices, backend: Any, manifest: Any, plan: Plan, folder: Path, backup: dict[str, Any] | None, *, console: bool,
    resume_run: str | None, explore: Callable[[], Awaitable[RunLog]], tool: str,
) -> ToolResult:
    """Explore (or load a stopped run), then shrink and save each finding. Writes ``explore/*.json`` in ``folder``."""
    if resume_run is not None:
        return await _resume(svc, backend, manifest, plan, folder, backup, console=console, resume_run=resume_run)
    _write_start(folder, plan, manifest, tool)
    run = await explore()
    _write_json(folder, "log.json", run.log.to_json())
    if run.stopped_by in NO_SHRINK_ENDS:
        rows = _unshrunk(run.findings, folder)
    else:
        rows = await _findings(svc, backend, manifest, plan, folder, run.log, run.findings, console=console, resume=False)
    return _verdict_result(run, rows, _reply_data(folder, plan, run, rows, backup))


def _unshrunk(found: Sequence[Finding], folder: Path) -> list[dict[str, Any]]:
    rows = []
    for item in found:
        _write_json(folder, f"finding-{item.n}.json", {"n": item.n, "kind": item.kind, "signature": _signature_json(item.signature),
                                                        "at_ms": item.at_ms, "stop_class": item.outcome.stop_class})  # fmt: skip
        rows.append({"n": item.n, "kind": item.kind, "signature": _signature_json(item.signature), "at_ms": item.at_ms,
                     "recipe_note": "not shrunk: the run ended before the shrink could start"})  # fmt: skip
    return rows


def _check_resume(svc: ExploreServices, resume_run: str, manifest: Any, tool: str) -> tuple[Path, dict[str, Any]]:
    """The earlier run folder and its ``session.json``, refused unless it is a plain run name of the same app and the same tool (a
    console call never resumes an emulator run, nor the reverse)."""
    if not PLAIN_NAME.match(resume_run):
        raise _bad("resume_run is the name of an earlier run folder")
    old = svc.runs_root() / resume_run
    session_json = _read_json(old, "session.json")
    if session_json.get("app") != manifest.name:
        raise _bad("that run explored a different app")
    if session_json.get("tool") != tool:
        raise _bad(f"that run was made by {session_json.get('tool')}, not {tool}")
    return old, session_json


async def _resume(svc: ExploreServices, backend: Any, manifest: Any, plan: Plan, folder: Path, backup: dict[str, Any] | None, *,
                  console: bool, resume_run: str) -> ToolResult:
    """Continue a stopped shrink from ``<runs>/<resume_run>/explore/shrink-<finding>.json`` (never while the latch is set: the gate
    refuses that first). The earlier run's log and finding are read; the checkpoint's cache keeps tested candidates from replaying."""
    old, session_json = _check_resume(svc, resume_run, manifest, "n3ds_explore" if console else "n3ds_explore_emu")
    log = ExploreLog.from_json(_read_json(old, "log.json"))
    data = _read_json(old, f"finding-{plan.finding}.json")
    try:
        signature, at_ms = _signature_of(data["signature"]), int(data["at_ms"])
        outcome = Outcome(signature, at_ms, str(data["kind"]), {}, data.get("stop_class", "none"))
        item = Finding(int(data["n"]), str(data["kind"]), signature, at_ms, outcome)
    except (KeyError, TypeError, ValueError) as exc:
        raise _bad("the earlier finding file is not usable") from exc
    for name in (f"shrink-{item.n}.json",):  # the checkpoint is copied to the new folder first: ``_findings`` reads it there
        _write_json(folder, name, _read_json(old, name))
    plan = dataclasses.replace(plan, seed=int(session_json.get("seed", plan.seed)))
    _write_start(folder, plan, manifest, "resume")
    rows = await _findings(svc, backend, manifest, plan, folder, log, [item], console=console, resume=True)
    empty = RunLog(log, (), "resumed", "", len(log.sent), 0, 0, None)
    return _verdict_result(empty, rows, _reply_data(folder, plan, empty, rows, backup))


async def _emulator_run(backend: Any, plan: Plan, start: str | None) -> RunLog:
    """Draw ``seconds`` of actions (virtual time), play them as one job, and report the failure it ends with, if any."""
    sent, now, budget_ms = [], 0, plan.seconds * 1000
    for action in generate(plan.seed, plan.weights, plan.gen):
        now += action.gap_ms
        if now >= budget_ms or len(sent) >= EMU_ACTIONS_CAP:
            break
        sent.append(Sent(action, now, "OK"))
        now += _duration_ms(action)
    log = ExploreLog(plan.seed, GEN_VERSION, start or "cold_boot", tuple(sent))
    times = action_times_ms(log)  # the emulator's own frame arithmetic is the one clock: ``t_ms`` is where each action really starts
    log = dataclasses.replace(log, sent=tuple(dataclasses.replace(s, t_ms=t) for s, t in zip(sent, times, strict=True)))
    await backend.reset()
    outcome = await backend.replay(log, EMU_WATCH_S)
    if outcome.signature is None:
        return RunLog(log, (), "done", "", len(sent), 0, 0, outcome)
    found = Finding(1, str(outcome.kind), outcome.signature, outcome.at_ms, outcome)
    return RunLog(log, (found,), "done", "", len(sent), 0, 0, outcome)


__all__ = ["EXPLORE_CALL_MAX_S", "END_SLACK_S", "ExploreServices", "SessionView", "build_explore_tools", "explore_budget", "keep_time", "simplify"]
