"""B2 lane X6: the hang step's ``expect`` (``hung`` | ``alive``). An OK hang child whose ``hung`` answer differs from the expectation is
FAILED ``expect_failed``; ``expect`` is a recipe key only and never reaches the tool."""

from __future__ import annotations

from typing import Any

import pytest

from tests.recipe_rf_support import MINI
from tests.test_recipe_plan import refused, run_plan
from tests.test_recipe_runner import FakeExec, FakeParent, make
from threeds_mcp.server.results import Reason, ResultClass, ok

pytestmark = pytest.mark.anyio

HANG = MINI + '[[step]]\ndo = "catch"\n[[step]]\ndo = "hang"\nseconds = 3\nsource = "probe"\n{extra}[[finally]]\ndo = "catch_end"\n'


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def recipe(extra: str = "") -> str:
    return HANG.format(extra=extra)


async def hang_record(extra: str, hung: Any) -> tuple[Any, FakeExec]:
    ex = FakeExec(n3ds_hang_check=ok("verdict", hung=hung))
    run, ex, _ = make(recipe(extra), ex=ex, catch="live")
    parent = FakeParent()
    while not (await run.next(parent)).done:
        pass
    return next(r for r in run.records if r.do == "hang"), ex


async def test_expect_hung_and_hung_is_ok() -> None:
    rec, _ = await hang_record('expect = "hung"\n', True)
    assert rec.cls is ResultClass.OK


async def test_expect_hung_and_alive_fails_expect_failed() -> None:
    rec, _ = await hang_record('expect = "hung"\n', False)
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED)
    assert "hung" in rec.text and "alive" in rec.text


async def test_expect_alive_and_hung_fails_and_alive_is_ok() -> None:
    bad, _ = await hang_record('expect = "alive"\n', True)
    good, _ = await hang_record('expect = "alive"\n', False)
    assert bad.reason is Reason.EXPECT_FAILED and good.cls is ResultClass.OK


async def test_no_expect_keeps_today_s_behaviour() -> None:
    rec, _ = await hang_record("", True)
    assert rec.cls is ResultClass.OK


async def test_an_answer_with_no_hung_flag_fails_when_expect_is_set() -> None:
    rec, _ = await hang_record('expect = "hung"\n', None)
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED)


async def test_a_non_ok_hang_child_keeps_its_own_class() -> None:
    ex = FakeExec(n3ds_hang_check=ResultClassFailed())
    run, _, _ = make(recipe('expect = "hung"\n'), ex=ex, catch="live")
    parent = FakeParent()
    while not (await run.next(parent)).done:
        pass
    rec = next(r for r in run.records if r.do == "hang")
    assert rec.cls is ResultClass.FAILED and rec.reason is Reason.CATCH_STOPPED


def ResultClassFailed() -> Any:
    from threeds_mcp.server.results import failed

    return failed(Reason.CATCH_STOPPED, "the app stopped")


async def test_expect_is_not_passed_to_the_tool() -> None:
    _, ex = await hang_record('expect = "hung"\n', True)
    args = next(a for tool, a, _ in ex.calls if tool == "n3ds_hang_check")
    assert args == {"seconds": 3, "source": "probe"}


def test_bad_expect_value_is_recipe_invalid() -> None:
    err = refused("invalid", "expect", text=recipe('expect = "maybe"\n'), name="mini")
    assert "hang" in str(err) or "expect" in str(err)


def test_a_good_expect_plans() -> None:
    plan = run_plan(recipe('expect = "hung"\n'), "mini")
    hang = next(i for i in plan.steps if i.step.do == "hang")
    assert hang.step.params["expect"] == "hung"
