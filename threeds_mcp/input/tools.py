"""The eight input tools (PLAN 3.4). Each builds ONE bounded script that ends neutral, checks it against
``_rules``, plays it through the gate session and tells the context tracker.

``input_specs()`` returns the ``ToolSpec`` list the wiring passes to ``app.assemble(extra_specs=...)``.
There is no ``hold`` / ``release`` tool and no way to name POWER (it is not in the button table).
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import anyio

from threeds_mcp.input._rules import (
    ComboSource,
    check_script,
    configured_combo,
    forbidden_combos,
    hold_cap_ms,
    is_neutral,
)
from threeds_mcp.ir import TOUCH_HEIGHT, TOUCH_WIDTH
from threeds_mcp.script import (
    SCRIPT_MAX_TICKS,
    STEP_MAX_MS,
    STEP_MIN_MS,
    ScriptError,
    Step,
    neutral_step,
    step_from_dict,
    ticks_for,
)
from threeds_mcp.screens.lookclock import inputs_seen, look_clock
from threeds_mcp.server.deadlines import SHOT_GFRAME_DEADLINE_S, ToolBudget, input_budget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ToolResult, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec

MOVE_MIN_MS = 100
MOVE_MAX_MS = 9800  # + the 100 ms neutral tail stays inside the 10 s / 600 tick script limit
MOVE_TAIL_MS = 100
SWIPE_STEP_MS = 50  # a swipe is a chain of touch steps this long (3 ticks), the finger down across them
MAX_GAP_MS = STEP_MAX_MS
TEST_APP_CONTEXT = "test_app"
IR_HEALTH_KEY = "X"  # the test app only logs X; it has no action on it
IR_HEALTH_POLL_S = 0.5
IR_HEALTH_WAIT_S = 3.0  # the test app flushes edges.csv once a second
IR_HEALTH_BUDGET = ToolBudget.of(SHOT_GFRAME_DEADLINE_S + 5.0)
EDGES_LOG = "edges.csv"
TEST_APP_PROCESS = "0MCPTEST"  # the test app's declared identity in its manifest
TEST_APP_TITLE_ID = "000400000F3DE700"
EDGES_HEAD_BYTES = 4096
EDGES_TEXT_CAP = 64 * 1024  # keep the whole log text for the extend-exactly check up to this size


# ---------------------------------------------------------------- argument checks and builders
def _bad(text: str) -> Refused:
    return Refused(Reason.BAD_ARGUMENT, text)


def _whole(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _bad(f"{label} must be a whole number")
    return value


def _pixel(x: object, y: object, label: str) -> tuple[int, int]:
    px, py = _whole(x, f"{label} x"), _whole(y, f"{label} y")
    if not (0 <= px < TOUCH_WIDTH and 0 <= py < TOUCH_HEIGHT):
        raise _bad(f"{label} ({px}, {py}) is outside the touch screen 0..{TOUCH_WIDTH - 1} x 0..{TOUCH_HEIGHT - 1}")
    return px, py


def _move_ms(ms: object) -> int:
    value = _whole(ms, "ms")
    if not MOVE_MIN_MS <= value <= MOVE_MAX_MS:
        raise _bad(f"ms must be {MOVE_MIN_MS}-{MOVE_MAX_MS}, got {value}")
    return value


def _split(total: int, parts: int) -> list[int]:
    """Split ``total`` into ``parts`` whole numbers that differ by at most 1."""
    base, extra = divmod(total, parts)
    return [base + 1 if i < extra else base for i in range(parts)]


def _hold(session: GateSession, hold_ms: int | None) -> int:
    cap = hold_cap_ms(session.console.calibration)
    hold = cap if hold_ms is None else _whole(hold_ms, "hold_ms")
    if not STEP_MIN_MS <= hold <= cap:
        raise _bad(f"hold_ms must be {STEP_MIN_MS}-{cap} (the calibrated hold), got {hold}")
    return hold


def _gap(session: GateSession) -> int:
    return min(int(session.console.calibration.param("press_gap_ms")), MAX_GAP_MS)


def press_steps(buttons: Sequence[str], hold: int, gap: int) -> tuple[Step, ...]:
    """Buttons held ``hold`` ms, then neutral ``gap`` ms."""
    return (Step(tuple(buttons), hold), neutral_step(gap))


def touch_steps(x: int, y: int, hold: int, gap: int) -> tuple[Step, ...]:
    """One tap."""
    return (Step((), hold, touch=(x, y)), neutral_step(gap))


def swipe_steps(x0: int, y0: int, x1: int, y1: int, ms: int) -> tuple[Step, ...]:
    """A straight drag from (x0, y0) to (x1, y1) over ``ms``, then lift."""
    count = max(2, math.ceil(ms / SWIPE_STEP_MS))
    steps = []
    for index, duration in enumerate(_split(ms, count)):
        fraction = index / (count - 1)
        point = (round(x0 + (x1 - x0) * fraction), round(y0 + (y1 - y0) * fraction))
        steps.append(Step((), duration, touch=point))
    return (*steps, neutral_step(MOVE_TAIL_MS))


def stick_steps(which: str, dx: float, dy: float, ms: int) -> tuple[Step, ...]:
    """Hold the circle pad (``which="cpad"``) or C-stick (``"cstick"``) at (dx, dy) for ``ms``, then neutral."""
    chunks = _split(ms, math.ceil(ms / STEP_MAX_MS))
    steps = [Step((), chunk, **{which: (dx, dy)}) for chunk in chunks]
    return (*steps, neutral_step(MOVE_TAIL_MS))


# ---------------------------------------------------------------- budgets (pure of the console, never raise)
def play_budget(durations_ms: Iterable[int]) -> ToolBudget:
    """The budget of a script of steps lasting ``durations_ms``: deadline = real play time + 2 s, lease = +2 s more.

    The guard plays each step ``ticks_for(ms)`` whole ticks of 1/60 s (``guard.TICK_S``), so the real play time is
    ``sum(ticks) * 1000 / 60`` ms, not ``sum(ms)``. The one place every input tool takes its budget from (PLAN 3.8).
    """
    ticks = min(sum(ticks_for(ms) for ms in durations_ms), SCRIPT_MAX_TICKS)
    return input_budget(ticks * 1000 / 60)


def _safe_budget(compute: Callable[[], Iterable[int]]) -> ToolBudget:
    try:
        return play_budget(compute())
    except (TypeError, ValueError, KeyError, AttributeError):
        return play_budget([100])  # the body refuses the arguments; nothing is sent


def _button_budget(args: Any) -> ToolBudget:
    return _safe_budget(lambda: [min(int(args.get("hold_ms") or 199), 199), MAX_GAP_MS])


def _swipe_budget(args: Any) -> ToolBudget:
    return _safe_budget(lambda: [s.ms for s in swipe_steps(0, 0, 0, 0, min(int(args["ms"]), MOVE_MAX_MS))])


def _stick_budget(args: Any) -> ToolBudget:
    return _safe_budget(lambda: [s.ms for s in stick_steps("cpad", 0.0, 0.0, min(int(args["ms"]), MOVE_MAX_MS))])


def _sequence_budget(args: Any) -> ToolBudget:
    def durations() -> list[int]:
        parsed = [step_from_dict(item) for item in args["steps"]]
        tail = [MOVE_TAIL_MS] if parsed and not is_neutral(parsed[-1]) else []  # the tool appends a neutral tail
        return [step.ms for step in parsed] + tail

    return _safe_budget(durations)


def home_script(session: GateSession, combo_source: ComboSource = configured_combo) -> tuple[Step, ...]:
    """One HOME press, checked by the same rules as ``n3ds_home`` (no touch; the calibrated hold). The caller plays it with ``session.play``
    (``install/link_launch.py`` does, for the close of an application: LF-7 ruling Q3)."""
    return check_script(
        press_steps(("HOME",), _hold(session, None), _gap(session)),
        combos=forbidden_combos(combo_source),
        cap_ms=hold_cap_ms(session.console.calibration),
        allow_touch=False,
        touch_drag=False,
    )


# ---------------------------------------------------------------- the tools
def input_specs(combo_source: ComboSource = configured_combo) -> list[ToolSpec]:
    """Return the input tools' specs. ``combo_source`` gives the configured combo text (``console.toml``)."""

    async def play_checked(
        session: GateSession, steps: Sequence[Step], text: str, *, allow_touch: bool, touch_drag: bool = False
    ) -> ToolResult:
        """Check the rules, play (``GateSession.play`` tells the context tracker), classify."""
        script = check_script(
            steps,
            combos=forbidden_combos(combo_source),
            cap_ms=hold_cap_ms(session.console.calibration),
            allow_touch=allow_touch,
            touch_drag=touch_drag,
        )
        outcome = await session.play(script)
        context = session.console.context
        look_clock(context).note_press([ms / 1000.0 for ms in outcome.sent_ms], inputs_seen(context))  # also of a play that broke off
        if not outcome.ok:
            return failed(Reason.PLAY_FAILED, outcome.error)
        return ok(text)

    async def n3ds_press(session: GateSession, buttons: list[str], hold_ms: int | None = None) -> ToolResult:
        """Press one or more buttons together, then release. hold_ms defaults to the calibrated hold and may not exceed it. Never the menu combo."""
        if not buttons:
            raise _bad("name at least one button")
        steps = press_steps(buttons, _hold(session, hold_ms), _gap(session))
        return await play_checked(session, steps, "pressed " + "+".join(buttons), allow_touch=False)

    async def n3ds_sequence(session: GateSession, steps: list[dict[str, Any]]) -> ToolResult:
        """Play a short script of steps {buttons, ms, cpad?, cstick?} (10 s at most) and end neutral. Button steps are held at most the calibrated hold. No touch, no menu combo."""
        try:
            parsed = [step_from_dict(item) for item in steps]
        except ScriptError as exc:
            raise _bad(f"invalid step: {exc}") from exc
        if parsed and not is_neutral(parsed[-1]):
            parsed.append(neutral_step(MOVE_TAIL_MS))
        return await play_checked(session, parsed, f"played {len(steps)} steps", allow_touch=False)

    async def n3ds_touch(session: GateSession, x: int, y: int, hold_ms: int | None = None) -> ToolResult:
        """Tap the bottom screen at pixel (x, y), 0..319 by 0..239."""
        px, py = _pixel(x, y, "touch")
        steps = touch_steps(px, py, _hold(session, hold_ms), _gap(session))
        return await play_checked(session, steps, f"touched ({px}, {py})", allow_touch=True)

    async def n3ds_swipe(session: GateSession, x0: int, y0: int, x1: int, y1: int, ms: int) -> ToolResult:
        """Drag a finger on the bottom screen from (x0, y0) to (x1, y1) over ms (100-9800), then lift."""
        start, end = _pixel(x0, y0, "swipe start"), _pixel(x1, y1, "swipe end")
        steps = swipe_steps(*start, *end, _move_ms(ms))
        return await play_checked(session, steps, f"swiped {start} to {end}", allow_touch=True, touch_drag=True)

    async def n3ds_circle(session: GateSession, dx: float, dy: float, ms: int) -> ToolResult:
        """Hold the circle pad at (dx, dy), each in -1..1 with +y up, for ms (100-9800), then release."""
        steps = stick_steps("cpad", dx, dy, _move_ms(ms))
        return await play_checked(session, steps, f"circle pad ({dx}, {dy})", allow_touch=False)

    async def n3ds_cstick(session: GateSession, dx: float, dy: float, ms: int) -> ToolResult:
        """Hold the C-stick at (dx, dy), each in -1..1 with +y up, for ms (100-9800), then release."""
        steps = stick_steps("cstick", dx, dy, _move_ms(ms))
        return await play_checked(session, steps, f"c-stick ({dx}, {dy})", allow_touch=False)

    async def n3ds_home(session: GateSession) -> ToolResult:
        """Press and release the HOME button once."""
        steps = press_steps(("HOME",), _hold(session, None), _gap(session))
        return await play_checked(session, steps, "pressed HOME", allow_touch=False)

    async def n3ds_ir_health(session: GateSession) -> ToolResult:
        """Check that input reaches the console, in the test app only: press an inert key and look for exactly one new X,down line in the app's edge log. Elsewhere use n3ds_screenshot (an OK shot also proves input arrives). Accepted limit: a physical X press during the check also counts."""
        context = session.console.context.current()
        if context.name == "unknown":
            raise Refused(Reason.CONTEXT_UNKNOWN, "the context is unknown; establish it first")
        if context.name != TEST_APP_CONTEXT:
            # Wiring: outside the test app a shot uses the confirm provider, whose budget (15 s + the confirm
            # bound) this tool's fixed 20 s cannot hold; n3ds_screenshot carries the right budget.
            raise Refused(Reason.BAD_ARGUMENT, "outside the test app use n3ds_screenshot: an OK shot proves input arrives")
        path = _edges_path(session)
        try:
            before = _snapshot(await session.console.files.get(path))
        except OSError as exc:  # includes FileNotFoundError: never read as "0 edges"
            return failed(Reason.PLAY_FAILED, f"{EDGES_LOG} is missing or unreadable before the press; nothing was pressed ({type(exc).__name__})")
        press = press_steps((IR_HEALTH_KEY,), _hold(session, None), _gap(session))
        result = await play_checked(session, press, f"pressed {IR_HEALTH_KEY}", allow_touch=False)
        if result.is_error:
            return result
        verdict, new_edges = await _wait_for_edge(session, path, before)
        if verdict == _SEEN:
            return ok(f"input reaches the test app: {IR_HEALTH_KEY} seen in {EDGES_LOG}",
                      edges_before=before.edges, edges_after=before.edges + new_edges)  # fmt: skip
        return failed(Reason.PLAY_FAILED, _FAIL_TEXT[verdict], edges_before=before.edges, edges_after=before.edges + new_edges)

    return [
        ToolSpec("n3ds_press", n3ds_press, Kind.CONSOLE, n3ds_press.__doc__ or "", _button_budget),
        ToolSpec("n3ds_sequence", n3ds_sequence, Kind.CONSOLE, n3ds_sequence.__doc__ or "", _sequence_budget),
        ToolSpec("n3ds_touch", n3ds_touch, Kind.CONSOLE, n3ds_touch.__doc__ or "", _button_budget),
        ToolSpec("n3ds_swipe", n3ds_swipe, Kind.CONSOLE, n3ds_swipe.__doc__ or "", _swipe_budget),
        ToolSpec("n3ds_circle", n3ds_circle, Kind.CONSOLE, n3ds_circle.__doc__ or "", _stick_budget),
        ToolSpec("n3ds_cstick", n3ds_cstick, Kind.CONSOLE, n3ds_cstick.__doc__ or "", _stick_budget),
        ToolSpec("n3ds_home", n3ds_home, Kind.CONSOLE, n3ds_home.__doc__ or "", play_budget([199, MAX_GAP_MS])),
        ToolSpec("n3ds_ir_health", n3ds_ir_health, Kind.CONSOLE, n3ds_ir_health.__doc__ or "", IR_HEALTH_BUDGET),
    ]


# ---------------------------------------------------------------- ir_health helpers
_SEEN, _NONE, _MANY, _REPLACED, _UNREADABLE = "seen", "none", "many", "replaced", "unreadable"
_FAIL_TEXT = {
    _NONE: f"no new {IR_HEALTH_KEY} line in {EDGES_LOG} after the press: input is not arriving",
    _MANY: f"more than one new {IR_HEALTH_KEY} line in {EDGES_LOG} after one press: the proof is ambiguous",
    _REPLACED: f"{EDGES_LOG} shrank or was replaced during the check: the proof is void",
    _UNREADABLE: f"{EDGES_LOG} could not be read after the press",
}


@dataclass(frozen=True)
class _LogSnapshot:
    """The log before the press. The files facade has no inode, so the identity is the size plus a SHA-1 of the
    first ``EDGES_HEAD_BYTES`` (a log is append-only: a re-created one differs there or is shorter); the whole
    text is kept when it is at most ``EDGES_TEXT_CAP`` bytes, and the new bytes must then extend it exactly."""

    size: int
    head_sha1: str
    text: bytes | None
    edges: int


def _head(data: bytes) -> str:
    return hashlib.sha1(data[:EDGES_HEAD_BYTES]).hexdigest()  # noqa: S324 - an identity check, not security


def _snapshot(data: bytes) -> _LogSnapshot:
    return _LogSnapshot(len(data), _head(data), data if len(data) <= EDGES_TEXT_CAP else None, count_down_edges(data, IR_HEALTH_KEY))


def _edges_path(session: GateSession) -> str:
    """The test app's ``edges.csv``, from the manifest that declares the test app's process name AND title ID."""
    manifest = session.console.manifests.for_process(TEST_APP_PROCESS)
    if manifest is None or manifest.title_id.upper() != TEST_APP_TITLE_ID:
        raise _bad("no test-app manifest is loaded")
    for path in manifest.logs:
        if path.rsplit("/", 1)[-1] == EDGES_LOG:
            return path
    raise _bad(f"the test-app manifest lists no {EDGES_LOG} log")


def count_down_edges(data: bytes, key: str) -> int:
    """Count complete ``ms,frame,<key>,down`` lines (a half-written last line is ignored)."""
    lines = data.decode("utf-8", "replace").split("\n")[:-1]
    return sum(1 for line in lines if line.split(",")[2:4] == [key, "down"])


def _judge(before: _LogSnapshot, after: bytes) -> tuple[str | None, int]:
    """Compare the log after the press with the snapshot: (verdict, new X,down lines); verdict None = keep waiting."""
    if len(after) < before.size or _head(after[: before.size]) != before.head_sha1:
        return _REPLACED, 0
    if before.text is not None and not after.startswith(before.text):
        return _REPLACED, 0
    if len(after) == before.size:
        return None, 0
    start = after.rfind(b"\n", 0, before.size) + 1  # a half line at the end of `before` is completed by the new bytes
    new = count_down_edges(after[start:], IR_HEALTH_KEY)
    if new >= 2:
        return _MANY, new
    return (_SEEN, new) if new == 1 else (None, 0)


async def _wait_for_edge(session: GateSession, path: str, before: _LogSnapshot) -> tuple[str, int]:
    """Poll the log until the verdict is known or ``IR_HEALTH_WAIT_S`` passes; return (verdict, new edges)."""
    give_up = anyio.current_time() + IR_HEALTH_WAIT_S
    verdict: str | None = _UNREADABLE
    new = 0
    while True:
        try:
            verdict, new = _judge(before, await session.console.files.get(path))
        except OSError:
            verdict, new = None, 0  # unreadable now; the timeout decides
            seen_error = True
        else:
            seen_error = False
        if verdict is not None:
            return verdict, new
        if anyio.current_time() >= give_up:
            return (_UNREADABLE if seen_error else _NONE), 0
        await anyio.sleep(IR_HEALTH_POLL_S)
