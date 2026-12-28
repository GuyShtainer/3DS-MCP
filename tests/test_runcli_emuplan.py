"""T26 (B4 plan section 6): ``CliEmuBinding.resolve`` plans with the real accepted manifest and the scratch catalog."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from threeds_mcp.config import state_dir
from threeds_mcp.manifests.accept import AcceptanceStore
from threeds_mcp.manifests.registry import ManifestRegistry, default_recipes_dir
from threeds_mcp.recipes import emu_bind
from threeds_mcp.recipes.emu_seed import UnresolvedRecipe
from threeds_mcp.recipes.loader import RecipeLoader
from threeds_mcp.recipes.plan import Plan
from threeds_mcp.runcli import catalog as catalog_module
from threeds_mcp.runcli.catalog import catalog
from threeds_mcp.runcli.emuplan import CliEmuBinding, EmulatorManifests
from threeds_mcp.server.results import Reason, ResultClass, ToolResult


def registry(*, accepted: bool) -> ManifestRegistry:
    reg = ManifestRegistry(state_dir(), recipes_dir=default_recipes_dir(),
                           elf_dirs=[state_dir() / "elf", default_recipes_dir().parent / "testapp"])  # fmt: skip
    if accepted:
        for entry in reg.pending():
            AcceptanceStore(state_dir()).record(entry.model)
        reg.reload()
    return reg


def binding(tmp_path: Path, *, accepted: bool = True, cat=None) -> CliEmuBinding:
    loader = RecipeLoader(default_recipes_dir(), state_dir())
    return CliEmuBinding(manifests=registry(accepted=accepted), loader=lambda: loader, runs_root=lambda: tmp_path / "runs",
                         environ={}, noise=lambda: None, workdir=lambda: tmp_path / "jobs", cat=cat)


@pytest.fixture(scope="module")
def scratch_catalog():
    return catalog()


def test_the_scratch_catalog_holds_every_tool_and_restores_the_environment(monkeypatch):
    monkeypatch.setenv(catalog_module.ENV_TOOLS, "core")
    specs, validate, parameters = catalog()
    assert "n3ds_probe_script" in specs and callable(validate) and callable(parameters)
    import os

    assert os.environ[catalog_module.ENV_TOOLS] == "core"


def test_resolve_plans_with_the_accepted_manifest_and_the_scratch_specs(tmp_path, scratch_catalog):
    planned = binding(tmp_path, cat=scratch_catalog).resolve("testapp/look", {})
    assert isinstance(planned, Plan)
    assert planned.manifest_name == "testapp" and planned.lease_required_s > 0 and planned.steps


def test_no_accepted_manifest_is_refused_recipe_mismatch(tmp_path, scratch_catalog):
    got = binding(tmp_path, accepted=False, cat=scratch_catalog).resolve("testapp/look", {})
    assert isinstance(got, ToolResult) and got.cls is ResultClass.REFUSED and got.reason is Reason.RECIPE_MISMATCH


def test_an_unknown_or_badly_named_recipe_is_refused_not_raised(tmp_path, scratch_catalog):
    bound = binding(tmp_path, cat=scratch_catalog)
    assert bound.resolve("testapp/nope", {}).reason is Reason.RECIPE_INVALID
    assert bound.resolve("nonsense", {}).reason is Reason.BAD_ARGUMENT


def test_a_bad_input_is_a_refusal_from_the_planner(tmp_path, scratch_catalog):
    got = binding(tmp_path, cat=scratch_catalog).resolve("testapp/smoke", {"nothing": "x"})
    assert got.cls is ResultClass.REFUSED


def test_the_catalog_is_built_once_and_lazily(tmp_path, monkeypatch, scratch_catalog):
    calls: list[int] = []
    monkeypatch.setattr("threeds_mcp.runcli.emuplan.catalog", lambda: calls.append(1) or scratch_catalog)
    bound = binding(tmp_path)
    assert calls == []
    bound.resolve("testapp/look", {})
    bound.resolve("testapp/look", {})
    assert calls == [1]


def test_the_factory_seed_and_start_use_the_override(tmp_path, monkeypatch, scratch_catalog):
    seen: dict[str, Any] = {}
    monkeypatch.setattr(emu_bind, "batch_factory", lambda **kw: seen.update(kw) or object())
    missing = binding(tmp_path, accepted=False, cat=scratch_catalog)  # built first: the acceptance record is per state folder
    missing.harness_factory()
    assert seen["start"]("testapp/look", {}) is None
    with pytest.raises(UnresolvedRecipe):
        seen["seed_files"]("testapp/look", {})
    seen.clear()
    bound = binding(tmp_path, cat=scratch_catalog)
    bound.harness_factory()
    assert seen["start"]("testapp/look", {"audio": "1"}) == "testapp/booted"
    assert seen["seed_files"]("testapp/look", {"emu_start": "walk"}) == {}  # a resolved plan with no script step: an empty seed


def test_the_emulator_view_plans_with_a_manifest_nobody_accepted_and_records_nothing(tmp_path, scratch_catalog):
    reg = registry(accepted=False)
    view = EmulatorManifests(reg)
    bound = binding(tmp_path, accepted=False, cat=scratch_catalog)
    bound._manifests = view
    planned = bound.resolve("testapp/look", {})
    assert isinstance(planned, Plan) and view.unaccepted("testapp")
    reg.reload()
    assert reg.names() == [] and reg.get("testapp") is None  # the registry itself still knows no accepted manifest
    accepted = EmulatorManifests(registry(accepted=True))
    assert not accepted.unaccepted("testapp") and accepted.digest("testapp") == view.digest("testapp")


def test_the_emulator_view_keeps_a_refused_manifest_unknown(tmp_path):
    folder = state_dir() / "manifests"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "broken.toml").write_text("title_id = 3\n")
    for name in ("twin1", "twin2"):
        (folder / f"{name}.toml").write_text('title_id = "000400000F3DE800"\nprocess_name = "twinapp"\n')  # one title, two files
    view = EmulatorManifests(reg := registry(accepted=False))
    assert {e.name: e.reason.split(":")[0] for e in reg.report() if e.name.startswith("twin")} == {"twin1": "ambiguous", "twin2": "ambiguous"}
    for name in ("broken", "twin1", "twin2", "nothere"):
        assert view.get(name) is None and view.digest(name) is None and not view.unaccepted(name)
