"""K16: every example under docs/user/kit/examples/ parses with the real manifest and recipe loaders and plans on the real specs."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from tests.recipe_rf_support import ALL_FLAGS, flags_of, sdk_validator
from threeds_mcp.config import ConsoleConfig, write_console_config
from threeds_mcp.manifests.schema import parse_manifest, to_facade
from threeds_mcp.recipes.loader import RecipeLoader
from threeds_mcp.recipes.plan import plan, tool_parameters
from threeds_mcp.server import app
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.groups import Group, ToolSelection
from threeds_mcp.server.wiring import build_wiring

EXAMPLES = Path(__file__).resolve().parent.parent / "docs" / "user" / "kit" / "examples"
APPS = sorted(p.name for p in EXAMPLES.iterdir() if (p / "app.toml").is_file())
KINDS = {"cia-app", "kit-app", "two-core-app", "game-saves", "plugin-target", "mod-target", "threedsx-app", "hbldr-host", "helper-v2"}
INPUTS = {"cia": "/work/build/app.cia", "build_id": "20261102-abc"}


async def _no_neutral() -> int:
    raise AssertionError("no test here sends neutral")


def _facade(app_name: str) -> Manifest:
    model = parse_manifest(app_name, (EXAMPLES / app_name / "app.toml").read_text())
    known = {f.name for f in dataclasses.fields(Manifest)}
    return Manifest(**{k: v for k, v in to_facade(model).items() if k in known})


def test_every_kind_has_an_example_manifest():
    assert KINDS <= set(APPS)


@pytest.mark.parametrize("name", APPS)
def test_manifest_parses(name):
    parse_manifest(name, (EXAMPLES / name / "app.toml").read_text())


RECIPES = sorted((a.name, r.stem) for a in EXAMPLES.iterdir() if (a / "recipes").is_dir() for r in (a / "recipes").glob("*.toml"))


def test_every_recipe_folder_is_found():
    assert len(RECIPES) >= 6


@pytest.mark.parametrize(("app_name", "recipe_name"), RECIPES)
def test_recipe_loads_and_plans_on_the_real_specs(app_name, recipe_name, tmp_path):
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y", tools=None))
    registry, _ = app.assemble_wiring(build_wiring(neutral=_no_neutral), identity=ServerIdentity(4711, "test", "KQZT"))
    specs = registry._specs  # noqa: SLF001
    flags = flags_of(*ALL_FLAGS, "log_read_running", *{f for s in specs.values() for f in s.required_flags})
    loaded = RecipeLoader(EXAMPLES, tmp_path / "state", log_read_running=True).find(app_name, recipe_name)
    selection = ToolSelection(Group.ALL, "test")
    shown = {n for n in specs if selection.shows(n)}
    got = plan(loaded.recipe, _facade(app_name), specs, shown, sdk_validator(), flags, {k: v for k, v in INPUTS.items() if k in loaded.recipe.inputs}, parameters=tool_parameters)
    assert got.main_steps
