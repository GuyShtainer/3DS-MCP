"""The transcript says where each script ran (brief UN-U2c; UNATTENDED-PLAN 6.1 row W1).

The real gate, ``OneWay`` and ``RouteTable``; the console is a fake. Each test names the change that must turn it red.
Every id, path and picture here is made up.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from tests.fakes.guard import FakeGuard
from tests.test_unattended_oneway import HOME, LISTED, PRESS_A, TOUCH, UNLISTED, Bench, arrive, bench, look_first
from tests.test_unattended_policy import FIXTURE, TODAY
from threeds_mcp.input.tools import play_budget
from threeds_mcp.link import frames
from threeds_mcp.screens.templates import TemplateStore
from threeds_mcp.script import Step
from threeds_mcp.server.facade import PlayOutcome
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import ToolResult, ok
from threeds_mcp.server.routing import RouteTable
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended.oneway import OneWay

pytestmark = pytest.mark.anyio
PRESS_B = [Step(("B",), 100)]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def status(title: int | None) -> frames.Status:
    return frames.Status(*range(19), running_title=title)


def placed(guard: FakeGuard | None = None, *, load=None, recent_title=None, **kwargs) -> tuple[Bench, RouteTable]:
    """``bench`` with a ``OneWay`` that reads the newest STATUS of a real ``RouteTable`` on the bench's clock."""
    b = bench(guard, **kwargs)
    routes = RouteTable(None, lambda: b.now[0])
    policy = pol.parse_policy(FIXTURE, today=TODAY, draft=True)
    b.oneway = b.h.gate.oneway = OneWay(load or (lambda: policy), TemplateStore(b.saved), clock=lambda: b.now[0],
                                        recent_title=recent_title or routes.recent_title)  # fmt: skip
    return b, routes


def line(b: Bench, tool: str = "n3ds_t_script") -> dict[str, Any]:
    """The newest transcript line of ``tool``."""
    return [entry for entry in b.h.rig.run.entries if entry.get("tool") == tool][-1]


@pytest.mark.parametrize(
    ("title", "word"),
    [(LISTED, "app"), (0, "home"), (LISTED, "other"), (None, "unknown")],
    ids=["a listed app", "HOME", "listed, not seen to arrive", "not said"],
)
async def test_w1_a_touch_logs_its_place(title, word):
    """Red when the reading is dropped."""
    b, _ = placed()
    if word == "app":
        await arrive(b)
        assert "place" not in line(b)  # the refused press of ``arrive`` played nothing
    else:
        b.console.title = title
        await b.show()
    assert (await b.press()).startswith("OK")
    entry = line(b)
    assert entry["place"] == [word], entry
    written = json.dumps(entry, default=str).lower()
    for secret in (LISTED, UNLISTED):
        assert f"{secret:016x}" not in written and str(secret) not in written


async def test_w1h_home_out_of_an_app_says_where_it_started():
    """Red when the word is taken after ``_saw_home``; the second half, when the title alone counts as in front."""
    b, routes = placed()
    await arrive(b)
    assert (await b.press()).startswith("OK")
    routes.note_status(status(LISTED))
    assert (await b.press(HOME)).startswith("OK")
    assert line(b)["place"] == ["app"]
    b.now[0] += 7
    routes.note_status(status(LISTED))  # the title stays set behind HOME
    assert (await b.press(PRESS_B)).startswith("OK")
    assert line(b)["place"] == ["other"]


@pytest.mark.parametrize(("title", "word"), [(LISTED, "app"), (0, "home")], ids=["a listed app", "HOME"])
async def test_w1s_a_script_with_no_touch_and_no_a_takes_no_picture(title, word):
    """Red when a picture is taken, or the word is no longer the kept STATUS's."""
    b, routes = placed()
    assert (await b.h.text("n3ds_launch")).startswith("OK")
    routes.note_status(status(title))
    b.now[0] += 1
    assert (await b.press(PRESS_B)).startswith("OK")
    assert line(b)["place"] == [word] and b.console.pictures == 0


async def test_w1s_an_old_status_is_unknown_and_takes_no_reading():
    """Red when the age is not read, or the word of a script with no look is noted as a reading (the launch is used up)."""
    b, routes = placed()
    assert (await b.h.text("n3ds_launch")).startswith("OK")
    routes.note_status(status(LISTED))
    b.now[0] += 6
    assert (await b.press(PRESS_B)).startswith("OK")
    assert line(b)["place"] == ["unknown"] and b.console.pictures == 0
    b.console.title = LISTED
    assert (await b.press()).startswith("OK")
    assert line(b)["place"] == ["app"]


def add_tool(b: Bench, body) -> None:
    b.h.registry.add(ToolSpec("n3ds_t_two", body, Kind.CONSOLE, "test two", play_budget([100, 100])))
    b.h.mcp = b.h.registry.build_mcp()


async def test_w1t_two_scripts_in_one_call_have_a_word_each_in_order():
    """Red when the call keeps one word."""
    b, routes = placed()

    async def two(session: GateSession) -> ToolResult:
        routes.note_status(status(0))
        await session.play(PRESS_B)
        routes.note_status(status(UNLISTED))
        await session.play(PRESS_B)
        return ok("pressed")

    add_tool(b, two)
    assert (await b.h.text("n3ds_t_two")).startswith("OK")
    assert line(b, "n3ds_t_two")["place"] == ["home", "other"]


async def test_w1n_a_script_that_never_left_has_no_word():
    """Red when the word stays."""
    b, routes = placed()
    routes.note_status(status(0))
    b.h.rig.guard.play = AsyncMock(return_value=PlayOutcome(False, "gone", reached=False))
    reply = await b.press(PRESS_B)
    assert reply.startswith("REFUSED guard_unreachable"), reply
    assert "place" not in line(b)


async def test_w1n_the_word_of_an_earlier_script_stays():
    """Red when every word of the call is taken out."""
    b, routes = placed()

    async def two(session: GateSession) -> ToolResult:
        routes.note_status(status(0))
        await session.play(PRESS_B)
        b.h.rig.guard.play = AsyncMock(return_value=PlayOutcome(False, "gone", reached=False))
        routes.note_status(status(UNLISTED))
        await session.play(PRESS_B)
        return ok("pressed")

    add_tool(b, two)
    await b.h.text("n3ds_t_two")
    assert line(b, "n3ds_t_two")["place"] == ["home"]


async def test_w1c_a_call_cut_in_its_script_still_has_the_word():
    """Red when the word is added after the play."""
    b, routes = placed()
    routes.note_status(status(0))
    b.h.rig.guard.play = AsyncMock(side_effect=RuntimeError("cut"))
    assert not (await b.press(PRESS_B)).startswith("OK")
    assert line(b)["place"] == ["home"]


async def test_w1w_under_a_window_the_line_has_no_place():
    """Red when the mode is not read."""
    b, routes = placed(FakeGuard(), save=False)
    routes.note_status(status(0))
    for script in (TOUCH, PRESS_B):
        assert (await b.press(script)).startswith("OK")
        assert "place" not in line(b)


def unreadable() -> pol.Policy:
    raise pol.PolicyError("expired", "expires: that day has passed")


def broken() -> int:
    raise RuntimeError("no status")


@pytest.mark.parametrize("fault", [{"load": unreadable}, {"recent_title": broken}], ids=["the policy", "the status reader"])
async def test_w1e_a_word_that_cannot_be_found_is_unknown_and_refuses_nothing(fault):
    """Red when the error reaches the call."""
    b, routes = placed(**fault)
    routes.note_status(status(UNLISTED))
    reply = await b.press(PRESS_B)
    assert reply.startswith("OK") and b.plays == 1, reply
    assert line(b)["place"] == ["unknown"]


async def test_w1r_a_refused_press_is_still_refused_and_has_no_word():
    """Red when a word is noted for a script that was refused."""
    b, _ = placed()
    b.script[:] = PRESS_A
    reply = await b.h.text("n3ds_t_script")
    assert look_first(reply) and b.plays == 0, reply
    assert "place" not in line(b)


def test_w1_the_built_server_reads_the_route_tables_status():
    """Red when the wiring hands ``OneWay`` no ``recent_title``."""
    from tests.test_tool_groups import no_neutral  # noqa: PLC0415
    from threeds_mcp.config import ConsoleConfig, write_console_config  # noqa: PLC0415
    from threeds_mcp.server.wiring import build_wiring  # noqa: PLC0415

    write_console_config(ConsoleConfig("127.0.0.1", "L+Down+Select", tools=None))
    wiring = build_wiring(neutral=no_neutral)
    wiring.routes.note_status(status(0))
    assert wiring.oneway._place_without_look() == "home"  # noqa: SLF001
