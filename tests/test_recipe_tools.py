"""K7-3 Part B: the four recipe tools (``recipes/tools.py``) over fakes. Each test names what it fails without."""

from __future__ import annotations

import pytest

from tests.recipe_tools_support import FakeSession, ToolRig
from threeds_mcp.server.results import Reason, ResultClass

pytestmark = pytest.mark.anyio


@pytest.fixture
def rig(tmp_path):
    return ToolRig(tmp_path)


# ---- n3ds_recipe_check ---------------------------------------------------------------------------------------------
async def test_check_with_no_recipe_lists_every_recipe_found(rig):
    out = await rig.tool("n3ds_recipe_check")()
    assert out.cls is ResultClass.OK
    assert [r["recipe"] for r in out.data["recipes"]] == ["testapp/mini"] and out.data["recipes"][0]["status"] == "ok"


async def test_check_reports_the_plan_the_tools_and_the_lease(rig):
    out = await rig.tool("n3ds_recipe_check")("testapp/mini")
    plan = rig.plan
    assert out.cls is ResultClass.OK
    assert out.data["tools_called"] == list(plan.tools_called) and out.data["tools_called"]
    assert out.data["total_budget_s"] == round(plan.total_budget_s, 1)
    assert out.data["lease_minutes"] == round(plan.lease_required_s / 60.0, 1)
    assert [s["id"] for s in out.data["steps"]] == [p.step.id for p in plan.steps]
    assert out.data["groups_needed"] == plan.groups_needed and out.data["revision"] == rig.loaded.recipe.revision


async def test_check_sends_nothing_and_opens_no_run(rig):
    await rig.tool("n3ds_recipe_check")("testapp/mini")
    assert rig.store.started == [] and rig.lock.taken == 0 and rig.observers == [] and rig.guard.asked == []


@pytest.mark.parametrize("bad", ["mini", "testapp/", "/mini", "a/b/c"])
async def test_check_wants_app_slash_name(rig, bad):
    out = await rig.tool("n3ds_recipe_check")(bad)
    assert out.cls is ResultClass.REFUSED and out.reason is Reason.BAD_ARGUMENT


async def test_check_an_unknown_recipe_is_recipe_invalid(rig):
    out = await rig.tool("n3ds_recipe_check")("testapp/nosuch")
    assert out.cls is ResultClass.REFUSED and out.reason is Reason.RECIPE_INVALID and "no recipe" in out.text


async def test_check_with_no_accepted_manifest_is_recipe_mismatch(rig):
    rig.manifests.value = None
    out = await rig.tool("n3ds_recipe_check")("testapp/mini")
    assert out.cls is ResultClass.REFUSED and out.reason is Reason.RECIPE_MISMATCH


async def test_check_with_a_narrower_group_names_the_hidden_tool(rig):
    keep = {k: v for k, v in rig.specs.items() if k != "n3ds_press"}
    rig.services.registry.active = lambda: list(keep.values())
    out = await rig.tool("n3ds_recipe_check")("testapp/mini")
    assert out.cls is ResultClass.REFUSED and out.reason is Reason.RECIPE_HIDDEN and "n3ds_press" in out.text
