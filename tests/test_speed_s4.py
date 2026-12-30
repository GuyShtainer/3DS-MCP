"""SPEED-PLAN S4: a press and the look after it in one joint call (T11); a press refused "health due" brings the health picture
and still sends nothing (T12); the call's log line holds the true send time and each part's time (T13)."""

from __future__ import annotations

from typing import Literal

import anyio
import pytest

from tests import test_together
from tests.server_helpers import PRESS, Harness, build
from threeds_mcp.config import ConsoleConfig, write_console_config
from threeds_mcp.run import RecordError
from threeds_mcp.screens.tools import ImageResult
from threeds_mcp.server import app
from threeds_mcp.server.deadlines import ToolBudget, input_budget
from threeds_mcp.server.facade import PlayOutcome
from threeds_mcp.server.gate import VIEW_STAYS, GateSession, ServerIdentity
from threeds_mcp.server.registry import INSTRUCTIONS
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.server.wiring import build_wiring

pytestmark = pytest.mark.anyio

PNG = b"\x89PNG the health picture"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_a_press_and_the_look_after_it_are_one_call_on_two_consoles(monkeypatch):
    """T11. Red before S4: ``n3ds_screen`` and the sticks are not steps of ``n3ds_together``."""
    real = test_together.step_specs
    asked: list[tuple[str, str]] = []
    both_looking = anyio.Event()
    noted: list[object] = []

    def specs(box):
        async def n3ds_screen(session: GateSession, which: Literal["top", "bottom", "both"] = "top") -> ToolResult:
            asked.append((box[0].slot.console_id, which))
            if len(asked) == 2:
                both_looking.set()
            with anyio.fail_after(5):
                await both_looking.wait()  # both consoles are in their look at the same time, or the call never ends OK
            return ImageResult(ResultClass.OK, None, "seen", {}, None, (("bottom", PNG),))

        async def n3ds_circle(session: GateSession, dx: float, dy: float, ms: int) -> ToolResult:
            return ok("moved")

        return [*real(box), ToolSpec("n3ds_screen", n3ds_screen, Kind.CONSOLE, "stand-in", ToolBudget.of(20.0)),
                ToolSpec("n3ds_circle", n3ds_circle, Kind.CONSOLE, "stand-in", input_budget(100)),
                ToolSpec("n3ds_cstick", n3ds_circle, Kind.CONSOLE, "stand-in", input_budget(100))]  # fmt: skip

    monkeypatch.setattr(test_together, "step_specs", specs)
    b = test_together.bench()
    for c in b.consoles.values():
        c.slot.gate.oneway = type("Oneway", (), {"note_shown": lambda _s, p: noted.append(p), "note_launch": lambda _s: None,
                                                  "forget": lambda _s: None, "__getattr__": lambda _s, _n: _allow})()  # fmt: skip
    step = [test_together.press(), {"tool": "n3ds_screen"}]
    got = await b.run([test_together.plan("n1", *step), test_together.plan("n2", *step)])
    assert got.cls is ResultClass.OK, got.text
    assert sorted(asked) == [("n1", "both"), ("n2", "both")], asked
    assert [name for name, _ in got.images] == ["n1 step 2 bottom", "n2 step 2 bottom"]  # type: ignore[attr-defined]
    assert not noted, "a joint picture counted as a look"
    stick = {"args": {"dx": 0.0, "dy": 1.0, "ms": 100}}
    got = await b.run([test_together.plan("n1", {"tool": "n3ds_circle", **stick}, {"tool": "n3ds_cstick", **stick})], use_id="u2")
    assert got.cls is ResultClass.OK, got.text
    assert "n3ds_screen" in VIEW_STAYS and "A joint step that looks is n3ds_screen " in INSTRUCTIONS


async def _allow(*_args: object, **_kwargs: object) -> None:
    return None


def health_rig(shot: list[ToolResult]) -> tuple[Harness, list[str]]:
    """A press tool and a stand-in screenshot that answers ``shot[0]``, bound as the server binds them."""
    routes: list[str] = []

    async def n3ds_press(session: GateSession) -> ToolResult:
        outcome = await session.play(PRESS)
        return ok("pressed") if outcome.ok else failed(Reason.PLAY_FAILED, outcome.error)

    async def n3ds_screenshot(session: GateSession, route: Literal["auto", "link", "stock"] = "auto") -> ToolResult:
        routes.append(route)
        return shot[0]

    h = build(specs=[ToolSpec("n3ds_press", n3ds_press, Kind.CONSOLE, "press", input_budget(100)),
                     ToolSpec("n3ds_screenshot", n3ds_screenshot, Kind.CONSOLE, "shot", ToolBudget.of(20.0))])  # fmt: skip
    h.gate.bind_validator(h.registry.validate_args)
    h.gate.bind_health_picture(h.registry.spec("n3ds_screenshot"))
    return h, routes


FULL = ImageResult(ResultClass.OK, None, "top from the console", {"inline_scale": 1}, None, (("top", PNG),))


async def test_a_press_refused_health_due_brings_the_picture_and_sends_nothing(isolated_env):
    """T12. Red before S4: the refusal holds no picture."""
    h, routes = health_rig([FULL])
    h.gate.link.owe("the console was quiet")
    got = await h.call("n3ds_press")
    text = got.content[0].text
    assert text.startswith("REFUSED health_due") and "no input was sent" in text and "run n3ds_screenshot first" not in text, text
    assert [block.type for block in got.content] == ["text", "image"] and routes == ["link"]
    assert not h.rig.guard.plays and not h.gate.link.due
    lines = [entry["tool"] for entry in h.rig.run.entries if entry.get("tool", "").startswith("n3ds_")]
    assert lines == ["n3ds_screenshot", "n3ds_press"], lines
    assert (await h.text("n3ds_press")).startswith("OK") and len(h.rig.guard.plays) == 1


@pytest.mark.parametrize(
    "shot",
    [failed(Reason.LINK_ERROR, "no picture"), ImageResult(ResultClass.OK, None, "small", {"inline_scale": 2}, None, (("top", PNG),))],
    ids=["failed", "not-full"],
)
async def test_without_a_full_picture_the_debt_stays_and_the_reply_is_todays(isolated_env, shot):
    h, _routes = health_rig([shot])
    h.gate.link.owe("the console was quiet")
    got = await h.call("n3ds_press")
    text = got.content[0].text
    assert text.startswith("REFUSED health_due") and "run n3ds_screenshot first" in text, text
    assert [block.type for block in got.content] == ["text"] and not h.rig.guard.plays and h.gate.link.due
    assert not h.rig.guard.latch_calls


@pytest.mark.parametrize("shot", [FULL, failed(Reason.LINK_ERROR, "no picture")], ids=["full", "no-picture"])
async def test_a_health_picture_whose_line_fails_answers_unknown(isolated_env, shot):
    """Review m1. Red when the latch it sets goes back under the press's REFUSED, or unnamed when the picture is not full."""
    h, _routes = health_rig([shot])
    real = h.rig.run.record

    def record(entry):  # noqa: ANN001
        if entry.get("tool") == "n3ds_screenshot":
            raise RecordError("disk full")
        real(entry)

    h.rig.run.record = record
    h.gate.link.owe("the console was quiet")
    text = await h.text("n3ds_press")
    assert text.startswith("LATCH SET") and "). UNKNOWN " in text and not h.rig.guard.plays, text


async def test_the_server_binds_the_health_picture(isolated_env):
    async def no_neutral() -> bool:
        return True

    write_console_config(ConsoleConfig("127.0.0.1", "L+Y", tools=None))
    _registry, gate = app.assemble_wiring(build_wiring(neutral=no_neutral), identity=ServerIdentity(4711, "test", "KQZT"))
    assert gate._health_picture is not None and gate._health_picture.name == "n3ds_screenshot"


async def test_the_log_line_holds_the_send_time_and_each_part(isolated_env):
    """T13. Red before S4: ``sent_ms`` is shifted twice, and no part's time is logged."""
    h = build()
    clock = h.rig.console.clock

    async def play(steps, **_kwargs):
        clock.advance(0.25)  # reaching the guard and its first packet
        sent = clock.mono()
        clock.advance(0.5)  # the script plays
        return PlayOutcome(True, sent_ms=[sent * 1000.0], anchor_mono=sent)

    h.rig.guard.play = play
    assert (await h.text("n3ds_t_press")).startswith("OK")
    line = next(entry for entry in h.rig.run.entries if entry.get("tool") == "n3ds_t_press")
    assert line["sent_ms"] == [250.0] and line["parts_ms"] == {"gate": 0.0, "guard": 750.0, "send": 250.0}, line
    assert PRESS
