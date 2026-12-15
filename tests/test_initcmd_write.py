"""Lane I2: where init writes and what it never overwrites (B1 plan sections 6, 7 and 8). Made-up ids; everything in tmp_path."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from threeds_mcp.initcmd import write
from threeds_mcp.initcmd.model import Derived, InitRefused
from threeds_mcp.initcmd.render import render_manifest, render_recipe
from threeds_mcp.initcmd.write import collisions, crowded_note, manifest_count, repo_guard, targets, write_new

MINE_ID = "000400000F3DE7E0"
OTHER_ID = "00040000000AAA01"


def _d(tmp_path: Path, **over) -> Derived:
    base = {"name": "myapp", "kind": "cia", "title": "myapp", "title_id": MINE_ID, "process_name": "MYCIAAPP", "save_size": 0,
            "repo": tmp_path / "proj", "install_proof": "title_list"}  # fmt: skip
    base.update(over)
    return Derived(**base)


def _put(state: Path, d: Derived) -> None:
    folder = state / "manifests"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{d.name}.toml").write_text(render_manifest(d, shown=False))


@pytest.fixture
def state(tmp_path) -> Path:
    return tmp_path / "state"


# ---------------------------------------------------------------- targets
def test_targets_name_manifest_recipe_and_the_record_lines_only_when_missing(tmp_path, state):
    d = _d(tmp_path)
    got = targets(state, d, "smoke")
    assert got == {"manifest": state / "manifests/myapp.toml", "recipe": state / "recipes/myapp/smoke.toml",
                   "build_record": state / "init/myapp/build-record.mk"}  # fmt: skip
    assert "build_record" not in targets(state, _d(tmp_path, has_build_record_target=True), "smoke")
    assert "recipe" not in targets(state, d, None)
    assert set(targets(state, _d(tmp_path, repo=None), "smoke")) == {"manifest", "recipe"}


# ---------------------------------------------------------------- write_new
def test_an_existing_target_is_refused_and_both_files_stay_byte_equal(tmp_path, state):
    d = _d(tmp_path)
    paths = targets(state, d, "smoke")
    paths["manifest"].parent.mkdir(parents=True)
    paths["manifest"].write_bytes(b"old manifest")
    paths["recipe"].parent.mkdir(parents=True)
    paths["recipe"].write_bytes(b"old recipe")
    with pytest.raises(InitRefused) as info:
        write_new({paths["manifest"]: "new", paths["recipe"]: "new"}, state)
    assert info.value.field == "target" and "<state dir>/manifests/myapp.toml" in info.value.text
    assert str(tmp_path) not in info.value.text
    assert paths["manifest"].read_bytes() == b"old manifest" and paths["recipe"].read_bytes() == b"old recipe"


def test_one_existing_target_writes_none_of_the_others(tmp_path, state):
    paths = targets(state, _d(tmp_path), "smoke")
    paths["recipe"].parent.mkdir(parents=True)
    paths["recipe"].write_bytes(b"old")
    with pytest.raises(InitRefused):
        write_new({paths["manifest"]: "new", paths["recipe"]: "new"}, state)
    assert not paths["manifest"].exists()
    assert not (state / "manifests").exists()


def test_files_are_0600_and_new_folders_0700(tmp_path, state):
    paths = targets(state, _d(tmp_path), "smoke")
    written = write_new({paths["manifest"]: "m = 1\n", paths["recipe"]: "r = 1\n"}, state)
    assert written == [paths["manifest"], paths["recipe"]]
    for path in written:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for folder in (state / "manifests", state / "recipes", state / "recipes" / "myapp"):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert paths["manifest"].read_text() == "m = 1\n"


def test_a_failed_later_write_removes_only_this_runs_files(tmp_path, state):
    keep = state / "manifests" / "other.toml"
    keep.parent.mkdir(parents=True)
    keep.write_text("keep")
    first = state / "manifests" / "myapp.toml"
    blocked = state / "recipes"
    blocked.write_text("a file where the recipe folder should go")
    with pytest.raises(OSError):
        write_new({first: "one", blocked / "myapp" / "smoke.toml": "two"}, state)
    assert not first.exists()
    assert keep.read_text() == "keep" and blocked.read_text() == "a file where the recipe folder should go"


def test_a_failed_write_removes_the_folders_it_made(tmp_path, state, monkeypatch):
    paths = targets(state, _d(tmp_path), "smoke")
    real_open = os.open

    def flaky(path, flags, mode=0o777, **kwargs):
        if path == paths["recipe"]:
            raise OSError(28, "no space")
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(write.os, "open", flaky)
    with pytest.raises(OSError):
        write_new({paths["manifest"]: "one", paths["recipe"]: "two"}, state)
    assert not state.exists() or not any(state.rglob("*"))


# ---------------------------------------------------------------- collisions
def test_a_manifest_with_the_same_title_id_collides(tmp_path, state):
    _put(state, _d(tmp_path, name="rival", process_name="RIVALAPP"))
    got = collisions(state, _d(tmp_path), recipes_dir=tmp_path / "norecipes")
    assert len(got) == 1 and "title id" in got[0] and "'rival'" in got[0]


def test_the_server_rule_process8_is_case_sensitive_and_process_key_is_stricter(tmp_path, state):
    _put(state, _d(tmp_path, name="rival", title_id=OTHER_ID, process_name="MYCIAAPP-LONGER"))
    assert any("process name" in c for c in collisions(state, _d(tmp_path), recipes_dir=tmp_path / "none"))
    # same name in another case: the server rule lets it through, process_key does not
    state2 = tmp_path / "state2"
    _put(state2, _d(tmp_path, name="rival", title_id=OTHER_ID, process_name="mYcIaApP"))
    got = collisions(state2, _d(tmp_path), recipes_dir=tmp_path / "none")
    assert len(got) == 1 and "lists like" in got[0]
    # and a name that differs after the 8th character is no clash at all
    state3 = tmp_path / "state3"
    _put(state3, _d(tmp_path, name="rival", title_id=OTHER_ID, process_name="DIFFERENT"))
    assert collisions(state3, _d(tmp_path), recipes_dir=tmp_path / "none") == []


def test_a_name_in_the_repos_recipes_collides_and_the_own_target_does_not(tmp_path, state):
    recipes = tmp_path / "recipes"
    (recipes / "myapp").mkdir(parents=True)
    other = _d(tmp_path, title_id=OTHER_ID, process_name="ELSEAPP")
    (recipes / "myapp" / "app.toml").write_text(render_manifest(other, shown=False))
    got = collisions(state, _d(tmp_path), recipes_dir=recipes)
    assert len(got) == 1 and "name 'myapp'" in got[0]
    _put(state, _d(tmp_path))  # the existing target is write_new's refusal, not a collision
    assert collisions(state, _d(tmp_path), recipes_dir=tmp_path / "none") == []


def test_a_recipe_in_a_recipe_dirs_folder_collides(tmp_path, state):
    extra = tmp_path / "extra-recipes"
    (extra / "myapp").mkdir(parents=True)
    (extra / "myapp" / "smoke.toml").write_text("x")
    got = collisions(state, _d(tmp_path), [extra, tmp_path / "missing"], recipes_dir=tmp_path / "none")
    assert got == ["recipe myapp/smoke is already in a recipe_dirs folder of console.toml"]


def test_an_unloadable_manifest_clashes_with_nothing(tmp_path, state):
    (state / "manifests").mkdir(parents=True)
    (state / "manifests" / "broken.toml").write_text("not [ valid")
    assert collisions(state, _d(tmp_path), recipes_dir=tmp_path / "none") == []


# ---------------------------------------------------------------- 64 files
def test_a_crowded_manifests_folder_warns_at_64(tmp_path, state):
    folder = state / "manifests"
    folder.mkdir(parents=True)
    for index in range(63):
        (folder / f"m{index:02d}.toml").write_text("")
    assert manifest_count(state) == 63 and crowded_note(state) is None
    (folder / "m63.toml").write_text("")
    (folder / "readme.txt").write_text("")
    note = crowded_note(state)
    assert manifest_count(state) == 64 and note is not None and note.level == "warn"
    assert manifest_count(tmp_path / "nowhere") == 0


# ---------------------------------------------------------------- repo guard
def _fake_git(folder: Path, *, as_file: bool = False) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ".git").write_text("gitdir: elsewhere") if as_file else (folder / ".git").mkdir()


def test_repo_guard_refuses_inside_the_projects_repo_and_the_servers_checkout(tmp_path, monkeypatch):
    repo = tmp_path / "proj"
    _fake_git(repo)
    checkout = tmp_path / "server"
    _fake_git(checkout, as_file=True)
    monkeypatch.setattr(write, "server_checkout", lambda: checkout)
    d = _d(tmp_path, repo=repo)
    assert repo_guard(repo / "state", d) == "refuse"
    assert repo_guard(repo, d) == "refuse"
    assert repo_guard(checkout / "x" / "y", d) == "refuse"


def test_repo_guard_warns_for_another_git_tree_and_passes_a_clean_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(write, "server_checkout", lambda: tmp_path / "server")
    d = _d(tmp_path, repo=tmp_path / "proj")
    home = tmp_path / "dotfiles"
    _fake_git(home)
    assert repo_guard(home / ".local" / "state" / "3ds-mcp", d) == "warn"
    assert repo_guard(tmp_path / "plain" / "state", d) == "ok"
    assert repo_guard(tmp_path / "plain", _d(tmp_path, repo=None)) == "ok"


def test_the_servers_checkout_is_found_from_the_package_file():
    root = write.server_checkout()
    assert root is None or (root / ".git").exists()
