"""B1 lane I4: what ``3ds-mcp init`` writes for each kind matches the K16 example of that kind (plan section 8).

Each case builds fake files in ``tmp_path`` (nothing is committed as a binary), runs ``find_inputs``, ``derive`` and the
renderers, then compares the manifest's widening snapshot and the recipe's ``do`` list, ``[build]`` and ``[inputs]`` with the
example. The known differences are dropped from both sides first: ``repo`` (a real folder here), ``logs`` and ``kill_safe``
(Q2), and for the probe case the proof lines (plan 2.3).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fakes.threedsx import make_3dsx, make_smdh
from tests.test_initcmd_derive import CORE2, KFLAGS, cia, make_project, probe_elf, rsf_text
from tests.test_recipe_a3_r import NEEDS_F, THREEDSX
from threeds_mcp.initcmd.derive import derive, find_inputs
from threeds_mcp.initcmd.model import Derived, InitOptions
from threeds_mcp.initcmd.render import render_manifest, render_recipe
from threeds_mcp.manifests.schema import parse_manifest
from threeds_mcp.recipes.schema import InputRef, RecipeError, parse_recipe
from threeds_mcp.recipes.steps import STEP_TYPES

EXAMPLES = Path(__file__).resolve().parent.parent / "docs" / "user" / "kit" / "examples"
DROPPED = ("repo", "logs", "kill_safe")


def _derive(project: Path, **kw) -> Derived:
    opts = InitOptions(project=project, **kw)
    return derive(find_inputs(opts), opts)


def _widening(text: str, name: str, drop: tuple[str, ...] = DROPPED) -> dict:
    return {k: v for k, v in parse_manifest(name, text).widening.items() if k not in drop}


def _same_proof(name: str, text: str, example: str) -> None:
    """The proof the manifest declares (``install_proof``), which the widening snapshot leaves out, equals the example's."""
    assert parse_manifest(name, text).install_proof == parse_manifest("example", example).install_proof


def _example(kind_dir: str) -> str:
    return (EXAMPLES / kind_dir / "app.toml").read_text()


def _recipe_shape(name: str, text: str):
    recipe = parse_recipe(name, text.encode())
    return [(s.do, dict(s.params), s.on_fail) for s in recipe.steps], [(s.do, dict(s.params)) for s in recipe.final], recipe.build, dict(recipe.inputs)


def _shape_of_example(kind_dir: str, recipe: str):
    return _recipe_shape(recipe, (EXAMPLES / kind_dir / "recipes" / f"{recipe}.toml").read_text())


def _cia_project(tmp_path: Path, folder: str, title_id: int, process: bytes, **kw) -> Path:
    project = make_project(tmp_path / "work", sub=folder)
    (project / f"{folder}.cia").write_bytes(cia(title_id, name=process, **kw))
    (project / "Makefile").write_text(f"TARGET := {folder}\n")
    return project


def test_a_cia_matches_the_cia_example(tmp_path: Path) -> None:
    d = _derive(_cia_project(tmp_path, "mycia", 0x000400000F3DE7E0, b"MYCIAAPP"))
    assert d.kind == "cia"
    manifest = render_manifest(d, shown=False)
    assert _widening(manifest, "mycia") == _widening(_example("cia-app"), "cia-app")
    _same_proof("mycia", manifest, _example("cia-app"))
    recipe = render_recipe(d)
    assert recipe is not None
    assert _recipe_shape(*recipe) == _shape_of_example("cia-app", "smoke")


def test_a_two_core_build_matches_the_two_core_example_with_the_probe_proof(tmp_path: Path) -> None:
    project = _cia_project(tmp_path, "twocore", 0x00040000000AAA01, b"TWOCORE\0", kflags=CORE2, flag1=3)
    (project / "twocore.elf").write_bytes(probe_elf(with_g=False))
    d = _derive(project)
    assert (d.kind, d.probe, d.install_proof) == ("two-core", True, "build_id")
    drop = (*DROPPED, "symbols", "build_id_symbol", "probe")  # the probe row declares the probe's own build id symbol (plan 2.3)
    assert parse_manifest("twocore", render_manifest(d, shown=False)).widening["probe"] == {"boot": "sdmc:/3ds-mcp/probe/TWOCORE/boot.txt"}
    assert _widening(render_manifest(d, shown=False), "twocore", drop) == _widening(_example("two-core-app"), "two-core-app", drop)
    _same_proof("twocore", render_manifest(d, shown=False), _example("two-core-app"))
    recipe = render_recipe(d)
    assert recipe is not None
    assert _recipe_shape(*recipe) == _shape_of_example("two-core-app", "timing")


def test_a_two_core_build_without_an_elf_gets_the_cia_smoke_and_no_probe(tmp_path: Path) -> None:
    d = _derive(_cia_project(tmp_path, "twocore", 0x00040000000AAA01, b"TWOCORE\0", kflags=CORE2, flag1=3))
    assert (d.kind, d.probe, d.install_proof) == ("two-core", False, "title_list")
    manifest = parse_manifest("twocore", render_manifest(d, shown=False))
    assert "probe" not in manifest.widening
    recipe = render_recipe(d)
    assert recipe is not None
    assert _recipe_shape(*recipe) == _shape_of_example("cia-app", "smoke")


def test_a_plugin_target_matches_the_plugin_target_example(tmp_path: Path) -> None:
    target = tmp_path / "game.cia"
    target.write_bytes(cia(0x0004000000123500, name=b"PLGTARGT"))
    d = _derive(make_project(tmp_path / "work", sub="plugin-target"), kind="plugin-target", target_cia=target)
    assert d.kind == "plugin-target" and d.repo is None and d.symbols == ()
    assert _widening(render_manifest(d, shown=False), "plugin-target") == _widening(_example("plugin-target"), "plugin-target")
    _same_proof("plugin-target", render_manifest(d, shown=False), _example("plugin-target"))
    recipe = render_recipe(d)
    assert recipe is not None
    assert _recipe_shape(*recipe) == _shape_of_example("plugin-target", "look")


def _3dsx_derived(tmp_path: Path) -> Derived:
    project = make_project(tmp_path / "work", sub="my3dsx")
    (project / "my3dsx.3dsx").write_bytes(make_3dsx(make_smdh("My 3dsx app")))
    (project / "Makefile").write_text("TARGET := my3dsx\n")
    return _derive(project, title_id="0004000000AABBCC", process_name="MY3DSX")


def test_a_3dsx_matches_the_3dsx_example_manifest(tmp_path: Path) -> None:
    d = _3dsx_derived(tmp_path)
    assert d.kind == "3dsx"
    assert _widening(render_manifest(d, shown=False), "my3dsx") == _widening(_example("threedsx-app"), "threedsx-app")
    _same_proof("my3dsx", render_manifest(d, shown=False), _example("threedsx-app"))


@pytest.mark.skipif("threedsx" not in STEP_TYPES, reason="the threedsx recipe step is not on this base")
def test_a_3dsx_recipe_matches_the_lane_r_shape(tmp_path: Path) -> None:
    recipe = render_recipe(_3dsx_derived(tmp_path))
    assert recipe is not None
    ours = parse_recipe(*[recipe[0], recipe[1].encode()])
    lane_r = parse_recipe("mini", (NEEDS_F + THREEDSX).encode())  # tests/test_recipe_a3_r.py:30-34: needs irreversible, a text input, the step
    assert [s.do for s in ours.steps] == ["processes", "threedsx"] and lane_r.steps[-1].do == "threedsx"
    step, theirs = ours.steps[-1], lane_r.steps[-1]
    assert step.params == {"file": InputRef(name="threedsx")} and theirs.params == {"file": InputRef(name="f")}
    assert step.on_fail == theirs.on_fail
    assert {k: v.kind for k, v in ours.inputs.items()} == {"threedsx": "text"} == {"threedsx": lane_r.inputs["f"].kind}
    assert ours.build == lane_r.build
    with pytest.raises(RecipeError, match="irreversible"):  # the declaration is really there: without it the step is refused
        parse_recipe(recipe[0], recipe[1].replace('needs = ["irreversible"]\n', "").encode())


def test_the_dry_run_text_holds_the_repo_placeholder_not_the_folder(tmp_path: Path) -> None:
    d = _derive(_cia_project(tmp_path, "mycia", 0x000400000F3DE7E0, b"MYCIAAPP"))
    shown = render_manifest(d, shown=True)
    assert 'repo = "<repo>"' in shown and str(tmp_path) not in shown
    assert str(d.repo) in render_manifest(d, shown=False)


def test_rsf_and_kernel_flags_stay_consistent_for_the_fixture(tmp_path: Path) -> None:
    project = _cia_project(tmp_path, "mycia", 0x0004000000123500, b"MYCIAAPP", kflags=KFLAGS)
    (project / "app.rsf").write_text(rsf_text(title="MYCIAAPP", uid="0x1235"))
    d = _derive(project)
    assert d.kind == "cia" and not [n for n in d.notes if n.level == "warn"]
