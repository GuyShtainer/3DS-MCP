"""The agents' tool for the unattended switch and the status section (brief UN-SW-2; UNATTENDED-SWITCH-PLAN 5, test 7).

The real switch runs on the fakes of the control tests: no keeper starts and nothing reaches the Mac. Ids are made up.
"""

import json
import threading
from pathlib import Path

import pytest

from tests.server_helpers import build
from tests.test_mc1b1_dispatch import dispatcher, spec_of
from tests.test_unattended_control import no_way_out, parts  # noqa: F401 - no_way_out is a fixture
from tests.test_unattended_switch import World, keeper_answer, playing_reply
from threeds_mcp.config import state_dir
from threeds_mcp.recipes.runner import TaintWatch
from threeds_mcp.server import tools
from threeds_mcp.server.dispatch import NO_CONSOLE_TOOLS
from threeds_mcp.server.results import Reason, ResultClass
from threeds_mcp.server.spec import Kind
from threeds_mcp.unattended import keeper, switch, windowlock
from threeds_mcp.unattended.caller import Caller

pytestmark = pytest.mark.anyio

TOOL = "n3ds_unattended_switch"
REAL_SWITCH = switch.switch


def with_fakes(monkeypatch, made):
    """The tool's switch is the real one on the parts ``made()``; returns what the tool passed to it."""
    calls = []

    def fake(on, caller, parts=None, **given):
        calls.append((on, caller, parts, given))
        return REAL_SWITCH(on, caller, made(), **given)

    monkeypatch.setattr(switch, "switch", fake)
    return calls


async def use(h, on=True):
    """(is it an error, the first line, the data) of one call."""
    result = await h.call(TOOL, on=on)
    head, _, body = result.content[0].text.partition("\n")
    return result.is_error, head, json.loads(body)


def not_latched(h):
    return h.gate.latch_reason() is None and h.gate.peek_latch() is None


async def test_allowed_on_and_off_are_ok(monkeypatch, tmp_path):
    """Red when the tool passes another caller or folder, or a ``tee``, or drops the lines or the status fields."""
    world = World(tmp_path)
    calls = with_fakes(monkeypatch, world.parts)
    h = build(specs=[])
    error, head, data = await use(h, True)
    assert not error and head.startswith("OK: ") and world.way.calls[0] == "start", head
    assert data["on"] is True and data["lines"] and data["agents"] == "allowed" and data["wanted"] is False
    assert data["last"]["by"] == "agent" and data["last"]["on"] is True and data["last"]["folder"] == Path.cwd().name
    assert calls == [(True, Caller.AGENT, None, {"folder": Path.cwd().name})]
    error, head, data = await use(h, False)
    assert not error and data["on"] is False and world.signals and data["last"]["on"] is False, head


async def test_forbidden_is_refused_and_nothing_is_started(monkeypatch, tmp_path):
    world = World(tmp_path)
    with_fakes(monkeypatch, world.parts)
    switch.set_agents(False)
    h = build(specs=[])
    error, head, data = await use(h)
    assert error and head.startswith("REFUSED switch_forbidden: agents may not use this switch"), head
    assert "a person allows agents in the menu bar icon" in head and data["agents"] == "forbidden"
    assert world.way.calls == [] and not_latched(h)


async def test_off_while_something_plays_is_busy(monkeypatch, tmp_path):
    world = World(tmp_path)
    reply = playing_reply(["n1: made up press"])
    with_fakes(monkeypatch, lambda: world.parts(ask=lambda sock: keeper_answer(reply)))
    h = build(specs=[])
    error, head, data = await use(h, False)
    assert error and head.startswith("REFUSED busy: something is playing") and "n1 (last: made up press)" in head, head
    assert data["lines"] and world.signals == [] and world.way.calls == [] and not_latched(h)


async def test_a_second_switch_is_busy(monkeypatch, tmp_path):
    world = World(tmp_path)
    with_fakes(monkeypatch, world.parts)
    h = build(specs=[])
    state_dir().mkdir(parents=True, exist_ok=True)
    fd = windowlock.take(state_dir() / switch.SWITCH_LOCK)
    try:
        error, head, _ = await use(h)
    finally:
        windowlock.release(fd)
    assert error and head.startswith("REFUSED busy: a switch is already running"), head
    assert world.way.calls == [] and not_latched(h)


async def test_no_rules_file_is_failed_without_a_latch(monkeypatch):
    """Red when a refusal of ``on`` itself latches, ends UNKNOWN or loses what ``on`` printed."""
    with_fakes(monkeypatch, lambda: parts(load=keeper.installed_policy, ask=lambda sock: None))
    h = build(specs=[])
    error, head, data = await use(h)
    assert error and head.startswith("FAILED: the policy file cannot be used (absent)"), head
    assert data["lines"][0].startswith("the policy file cannot be used") and data["last"] is None
    assert not_latched(h)


async def test_a_switch_over_the_limit_is_answered_and_goes_on(monkeypatch):
    release, ended = threading.Event(), threading.Event()

    def slow(on, caller, **given):
        release.wait(5.0)
        ended.set()
        return switch.Result(0, ("made up",), "")

    monkeypatch.setattr(switch, "switch", slow)
    monkeypatch.setattr(tools, "SWITCH_WAIT_S", 0.05)
    h = build(specs=[])
    try:
        error, head, data = await use(h)
        assert error and head == "FAILED: still switching; look at n3ds_status", head
        assert data["on"] is True and data["lines"] == [] and not ended.is_set() and not_latched(h)
    finally:
        release.set()
    assert ended.wait(5.0)


async def test_an_exception_is_failed(monkeypatch):
    def broken(on, caller, **given):
        raise RuntimeError("made up")

    monkeypatch.setattr(switch, "switch", broken)
    h = build(specs=[])
    result = await h.call(TOOL, on=True)
    assert result.is_error and result.content[0].text.startswith("FAILED internal: RuntimeError"), result.content
    assert not_latched(h)


async def test_an_inert_server_lists_it_as_a_safety_tool(isolated_env):
    h = build(calibration_body=None, specs=[])
    assert TOOL in {tool.name for tool in await h.mcp.list_tools()}
    spec = h.registry.spec(TOOL)
    assert spec.kind is Kind.SAFETY and spec.reasons == {Reason.SWITCH_FORBIDDEN}
    assert spec.budget_for({}).deadline_s > tools.SWITCH_WAIT_S


async def test_two_consoles_no_console_argument_one_call():
    """Red when the tool is not in ``NO_CONSOLE_TOOLS``: the call is REFUSED console_required."""
    d = dispatcher()
    got = await d.call(spec_of(TOOL, Kind.SAFETY), {"on": True}, None, "u")
    assert got.cls is ResultClass.OK, got.render()
    assert [len(slot.registry.calls) for slot in d.slots.values()] == [1, 0]
    assert TOOL in NO_CONSOLE_TOOLS and not d.takes_console(spec_of(TOOL, Kind.SAFETY))


async def test_status_shows_the_section_with_one_console():
    switch.set_agents(False)
    h = build(specs=[])
    data = json.loads((await h.text("n3ds_status")).partition("\n")[2])
    assert data["unattended"] == {"agents": "forbidden", "wanted": False, "switching": False, "last": None}


async def test_status_shows_the_section_with_two_consoles():
    d = dispatcher()
    got = await d.call(spec_of("n3ds_status", Kind.LOCAL), {}, None, "u")
    assert got.data["unattended"] == {"agents": "allowed", "wanted": False, "switching": False, "last": None}


def test_it_marks_an_open_recipe_run():
    watch = TaintWatch(generation=lambda: 0, faults=lambda: 0)
    watch.see(TOOL, Kind.SAFETY, "c1")
    assert [name for name, _ in watch.foreign] == [TOOL]


async def test_a_removed_working_folder_is_no_error(monkeypatch, tmp_path):
    """Red when the tool ends FAILED internal because the server's folder is gone."""
    world = World(tmp_path)
    calls = with_fakes(monkeypatch, world.parts)
    h = build(specs=[])
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    error, head, _ = await use(h, True)
    assert not error and calls[0][3] == {"folder": ""}, head
