"""K7-3 Part B: ``ask_human`` through the tool path. The question goes to the guard under ``n3ds_recipe_next`` with the step's own timeout;
a no, a timeout or a guard that cannot answer ends the run UNPROVEN with HUMAN_NO and never PASS."""

from __future__ import annotations

import pytest

from tests.recipe_rf_support import MINI
from tests.recipe_tools_support import FakeSession, NextSession, ToolRig, patch_runner
from threeds_mcp.server.facade import ConfirmResult
from threeds_mcp.server.results import Reason, ResultClass

pytestmark = pytest.mark.anyio

ASKING = MINI + '[[step]]\ndo = "ask_human"\nsay = "Is the cable in?"\ntimeout_s = 30\n'


async def whole_run(rig, monkeypatch):
    patch_runner(rig, monkeypatch)
    rig.effects.live, rig.overrides = [], []
    assert (await rig.tool("n3ds_recipe_start")(FakeSession(), "testapp/mini")).cls is ResultClass.OK
    outs = []
    for _ in range(10):
        outs.append(await rig.tool("n3ds_recipe_next")(NextSession(rig)))
        if outs[-1].data.get("done") or outs[-1].data.get("stopped"):
            break
    return outs, await rig.tool("n3ds_recipe_end")(FakeSession())


async def test_a_yes_lets_the_run_pass_and_the_question_carries_the_console_the_tool_and_the_timeout(tmp_path, monkeypatch):
    rig = ToolRig(tmp_path, ASKING)
    outs, end = await whole_run(rig, monkeypatch)
    assert end.data["verdict"] == "PASS", end.text
    assert rig.guard.asked == [("[c1] Is the cable in?", "n3ds_recipe_next", 30.0)]


async def test_a_no_ends_unproven_with_human_no_never_pass(tmp_path, monkeypatch):
    rig = ToolRig(tmp_path, ASKING)
    rig.guard.yes = False
    outs, end = await whole_run(rig, monkeypatch)
    assert outs[-1].cls is not ResultClass.OK and outs[-1].reason is Reason.HUMAN_NO
    assert end.data["verdict"] == "UNPROVEN" and end.data["verdict"] != "PASS"


async def test_a_timeout_answer_is_the_same_as_a_no(tmp_path, monkeypatch):
    rig = ToolRig(tmp_path, ASKING)

    async def late(question, tool, timeout_s=None):
        return ConfirmResult(False, "no answer in 30 s")

    rig.guard.confirm = late
    outs, end = await whole_run(rig, monkeypatch)
    assert outs[-1].reason is Reason.HUMAN_NO and end.data["verdict"] == "UNPROVEN"


async def test_a_guard_that_cannot_answer_is_a_no_and_not_a_pass(tmp_path, monkeypatch):
    rig = ToolRig(tmp_path, ASKING)

    async def broken(question, tool, timeout_s=None):
        raise ConnectionError("guard gone")

    rig.guard.confirm = broken
    outs, end = await whole_run(rig, monkeypatch)
    assert outs[-1].cls is not ResultClass.OK and end.data["verdict"] == "UNPROVEN"
