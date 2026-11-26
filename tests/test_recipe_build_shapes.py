"""K7-3 Part A: the build ids the runner reads sit where the REAL tools put them. ``n3ds_probe_status`` returns ``summarise_header``'s
``build_id`` at the top of its data; the launch tool names no build (X2 is not built), so a launch alone observes nothing."""

from __future__ import annotations

import pytest

from tests.recipe_runner_kw import bound
from tests.test_recipe_build_shapes_support import STATUS_RECIPE, header_of
from tests.test_recipe_plan import run_plan
from tests.test_recipe_runner import Counters, FakeExec, FakeParent
from threeds_mcp.appprobe.service import summarise_header
from threeds_mcp.recipes.runner import Runner, TaintWatch
from threeds_mcp.server.results import ResultClass, ok

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def run_all(ex: FakeExec, text: str) -> Runner:
    count = Counters()
    plan = run_plan(text, "mini", inputs={"build_id": "B1"})
    run = Runner(plan, run_id="r", executor=ex, taint=TaintWatch(generation=lambda: count.generation, faults=lambda: count.faults),
                 build_input="B1", **bound(plan))
    parent = FakeParent()
    while not (await run.next(parent)).done:
        pass
    return run


async def test_the_real_probe_status_data_carries_the_build_id_the_runner_reads():
    data = summarise_header(header_of("B1"))
    assert data["build_id"] == "B1"
    run = await run_all(FakeExec(n3ds_probe_status=ok("probe", **data)), STATUS_RECIPE)
    assert run.build_seen and run.build_seen[0]["id"] == "B1" and run.build_seen[0]["source"] == "probe"
    assert run.build_proven


async def test_a_launch_result_without_a_build_id_observes_nothing_and_does_not_fail():
    run = await run_all(FakeExec(n3ds_launch=ok("launched", pid=1234)), STATUS_RECIPE.replace('[[step]]\ndo = "expect_probe"\nwhat = "status"\n', ""))
    assert run.build_seen == [] and not run.build_proven
    assert all(r.cls is ResultClass.OK for r in run.records)
