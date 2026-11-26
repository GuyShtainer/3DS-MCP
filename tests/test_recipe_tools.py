"""K7-3 Part B: the four recipe tools (``recipes/tools.py``) over fakes. Each test names what it fails without."""

from __future__ import annotations

import types

import pytest

from tests.recipe_tools_support import FakeSession, ToolRig
from threeds_mcp.server.results import Reason, ResultClass
from threeds_mcp.server.spec import Kind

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


# ---- n3ds_recipe_start ---------------------------------------------------------------------------------------------
async def start(rig, session=None, **kw):
    return await rig.tool("n3ds_recipe_start")(session or FakeSession(), "testapp/mini", **kw)


async def test_start_opens_the_run_pins_the_console_and_keeps_the_watch_armed(rig):
    out = await start(rig)
    assert out.cls is ResultClass.OK and out.data["console"] == "c1" and out.data["run_id"]
    assert rig.store.started == [("recipe-testapp-mini", "recipe")] and rig.lock.taken == 1
    assert len(rig.observers) == 1 and out.data["tools_called"]  # the watch stays armed for the run


async def test_start_reads_the_lease_against_the_whole_plan(rig):
    session = FakeSession()
    await start(rig, session)
    assert session.rechecks == [rig.plan.lease_required_s]


async def test_start_with_a_short_lease_is_lease_short_and_opens_nothing(rig):
    out = await start(rig, FakeSession(lease_s=0.5))
    assert out.cls is ResultClass.REFUSED and out.reason is Reason.LEASE_SHORT
    assert rig.store.started == [] and rig.lock.taken == 0 and rig.observers == []


async def test_start_with_a_set_latch_is_latch_set_and_the_watch_is_off(rig):
    rig.latch = "unknown-x"
    out = await start(rig)
    assert out.reason is Reason.LATCH_SET and rig.store.started == [] and rig.observers == []


async def test_start_arms_the_watch_before_it_reads_anything(rig):
    seen = []
    loader = rig.services.loader()
    real = loader.find
    loader.find = lambda a, n: (seen.append(len(rig.observers)), real(a, n))[1]
    rig.services.loader = lambda: loader
    await start(rig)
    assert seen == [1]


async def test_start_pins_the_one_console_and_refuses_another(rig):
    assert (await start(rig, console="c1")).cls is ResultClass.OK
    other = ToolRig(rig.store.folder.parent)
    out = await start(other, console="c2")
    assert out.reason is Reason.BAD_ARGUMENT and other.store.started == [] and other.observers == []


async def test_start_refuses_a_step_that_names_another_console(tmp_path):
    from tests.recipe_rf_support import MINI

    rig = ToolRig(tmp_path, MINI.replace('do = "press"', 'do = "press"\nconsole = "c2"'))
    out = await start(rig)
    assert out.cls is ResultClass.REFUSED and out.reason is Reason.RECIPE_CONSOLE and "c2" in out.text and "c1" in out.text
    assert rig.store.started == [] and rig.observers == []


async def test_start_while_the_machine_lock_is_held_elsewhere_is_lock_held(rig):
    rig.lock.holder = types.SimpleNamespace(pid=7, session_dir="/other")
    out = await start(rig)
    assert out.reason is Reason.LOCK_HELD and rig.store.started == [] and rig.observers == []


async def test_start_with_an_unusable_state_dir_is_refused_by_name(rig):
    rig.lock.error = OSError("read-only")
    out = await start(rig)
    assert out.reason is Reason.STATE_DIR_UNUSABLE and rig.store.started == [] and rig.observers == []


async def test_a_second_start_while_a_run_is_open_is_busy(rig):
    await start(rig)
    out = await start(rig)
    assert out.reason is Reason.BUSY and len(rig.store.started) == 1


async def test_start_over_a_live_catch_is_catch_live(rig):
    rig.session_state = "running"
    out = await start(rig)
    assert out.reason is Reason.CATCH_LIVE and rig.store.started == [] and rig.observers == []


async def test_a_foreign_call_while_the_lease_is_read_makes_start_busy(rig):
    session = FakeSession(during=lambda: rig.observers[0]("n3ds_press", Kind.CONSOLE, "call-9"))
    out = await start(rig, session)
    assert out.reason is Reason.BUSY and rig.store.started == [] and rig.observers == []


async def test_a_header_write_failure_is_failed_internal_and_the_run_ends_unproven(rig, monkeypatch):
    from threeds_mcp.recipes import session as session_mod

    def boom(*_a, **_k):
        raise OSError("disk")

    monkeypatch.setattr(session_mod.run_evidence, "write_evidence", boom)
    out = await start(rig)
    assert out.cls is ResultClass.FAILED and out.reason is Reason.INTERNAL
    assert rig.store.ended[0][0] == "UNPROVEN" and rig.observers == []
    assert (await rig.tool("n3ds_recipe_end")(FakeSession())).reason is Reason.CONSOLE_REQUIRED  # no run is live


async def test_start_names_a_recipe_as_app_slash_name(rig):
    out = await rig.tool("n3ds_recipe_start")(FakeSession(), "mini")
    assert out.reason is Reason.BAD_ARGUMENT and rig.observers == []
