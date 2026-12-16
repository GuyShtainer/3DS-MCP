"""T1 (B4 plan section 6): the recipe runner's own fence allows three tools, each only after one arm."""

from __future__ import annotations

from pathlib import Path

import pytest

from threeds_mcp.runcli import fence

pytestmark = pytest.mark.anyio

ALLOWED = ("n3ds_recipe_start", "n3ds_recipe_next", "n3ds_recipe_end")


def test_the_allowed_names_are_exactly_the_three_recipe_tools() -> None:
    assert tuple(sorted(fence.RUNNER_TOOLS)) == tuple(sorted(ALLOWED))


@pytest.mark.parametrize("tool", ALLOWED)
async def test_an_armed_recipe_tool_is_allowed_once(tool: str) -> None:
    gate = fence.RecipeRunnerFence()
    gate.arm(tool, {"recipe": "x"})
    first = await gate.consume(tool)
    second = await gate.consume(tool)
    assert first.allowed is True
    assert second.allowed is False
    assert second.reason.startswith("fence_no_record")


@pytest.mark.parametrize("tool", ALLOWED)
async def test_an_unarmed_call_is_refused(tool: str) -> None:
    verdict = await fence.RecipeRunnerFence().consume(tool)
    assert verdict.allowed is False
    assert verdict.reason == "fence_no_record: not a runner call"


@pytest.mark.parametrize("tool", ["n3ds_press", "n3ds_title_install", "n3ds_unheard_of", ""])
async def test_any_other_name_is_refused_even_if_armed(tool: str) -> None:
    gate = fence.RecipeRunnerFence()
    with pytest.raises(ValueError):
        gate.arm(tool, {})
    verdict = await gate.consume(tool)
    assert verdict.allowed is False
    assert verdict.reason == "fence_no_record: not a runner call"


async def test_an_arm_for_one_tool_does_not_allow_another() -> None:
    gate = fence.RecipeRunnerFence()
    gate.arm("n3ds_recipe_start", {})
    assert (await gate.consume("n3ds_recipe_end")).allowed is False
    gate.arm("n3ds_recipe_start", {})
    assert (await gate.consume("n3ds_recipe_start")).allowed is True


async def test_an_arm_made_after_a_task_started_is_not_seen_by_it() -> None:
    import anyio

    gate = fence.RecipeRunnerFence()
    seen: list[bool] = []
    armed = anyio.Event()

    async def early() -> None:
        await armed.wait()
        seen.append((await gate.consume("n3ds_recipe_next")).allowed)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(early)
        gate.arm("n3ds_recipe_next", {})
        armed.set()
    assert seen == [False]
    assert (await gate.consume("n3ds_recipe_next")).allowed is True


async def test_a_child_task_consume_clears_the_parents_arm_once() -> None:
    import anyio

    gate = fence.RecipeRunnerFence()
    gate.arm("n3ds_recipe_next", {})
    seen: list[bool] = []

    async def child() -> None:
        seen.append((await gate.consume("n3ds_recipe_next")).allowed)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(child)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(child)
    assert seen == [True, False]
    assert (await gate.consume("n3ds_recipe_next")).allowed is False


async def test_a_consume_for_the_wrong_tool_leaves_nothing_armed() -> None:
    gate = fence.RecipeRunnerFence()
    gate.arm("n3ds_recipe_start", {})
    assert (await gate.consume("n3ds_recipe_end")).allowed is False
    assert (await gate.consume("n3ds_recipe_start")).allowed is False


def test_the_hint_is_text() -> None:
    assert fence.RecipeRunnerFence().hint() == "the recipe runner's own fence"


def test_the_package_never_builds_a_server() -> None:
    root = Path(fence.__file__).parent
    for path in root.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "build_mcp" not in text, path.name
        assert "serve_stdio" not in text, path.name
