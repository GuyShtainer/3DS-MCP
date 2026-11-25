"""Lane RF: the recipe loader (PLAN 4.1): the three sources, ``<dir>/<app>/<name>.toml``, ambiguity, the file rules, a bad
``recipe_dirs`` entry skipped, and the ``recipe_dirs`` key of ``console.toml``. Files only; no socket."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.recipe_rf_support import MINI
from threeds_mcp import config
from threeds_mcp.recipes.loader import LoadedRecipe, RecipeLoader
from threeds_mcp.recipes.schema import MAX_RECIPE_BYTES, RecipeError


def recipe_text(name: str = "mini", app: str = "testapp") -> str:
    return MINI.replace('name = "mini"', f'name = "{name}"').replace('app = "testapp"', f'app = "{app}"')


def put(folder: Path, name: str = "mini", app: str = "testapp", text: str | None = None, mode: int = 0o644) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o755)
    path = folder / f"{name}.toml"
    path.write_text(text if text is not None else recipe_text(name, app), encoding="utf-8")
    path.chmod(mode)
    return path


@pytest.fixture
def places(tmp_path: Path):
    repo, state, extra = tmp_path / "repo", tmp_path / "state", tmp_path / "extra"
    for folder in (repo, state, extra):
        folder.mkdir()
        folder.chmod(0o755)
    return repo, state, extra


def loader(places, *dirs: Path | str) -> RecipeLoader:
    repo, state, extra = places
    return RecipeLoader(repo, state, list(dirs) if dirs else [extra])


# ---------------------------------------------------------------- the three sources
def test_the_repo_source_is_app_slash_recipes_slash_name(places):
    repo, _, _ = places
    path = put(repo / "testapp" / "recipes")
    found = loader(places).find("testapp", "mini")
    assert isinstance(found, LoadedRecipe)
    assert (found.app, found.name, found.source, found.path) == ("testapp", "mini", "repo", str(path))
    assert found.recipe.name == "mini" and found.data == path.read_bytes() and found.sha256 == found.recipe.sha256


def test_the_state_source_is_state_recipes_app_name(places):
    _, state, _ = places
    put(state / "recipes" / "testapp")
    assert loader(places).find("testapp", "mini").source == "state"


def test_a_recipe_dirs_source_is_dir_app_name_and_not_dir_name(places):
    _, _, extra = places
    put(extra / "testapp")
    found = loader(places).find("testapp", "mini")
    assert found.source == "dir" and found.path == str(extra / "testapp" / "mini.toml")
    # the flat layout of the first draft is not read
    flat = extra / "flat.toml"
    flat.write_text(recipe_text("flat"))
    with pytest.raises(RecipeError) as info:
        loader(places).find("testapp", "flat")
    assert info.value.code == "unreadable"


def test_the_package_layout_does_not_confuse_the_repo_source(places):
    """After the packaging move the repo source folder also holds python modules and caches next to each app folder."""
    repo, _, _ = places
    (repo / "__pycache__").mkdir()
    (repo / "schema.py").write_text("x = 1\n")
    (repo / "FORMAT.md").write_text("# format\n")
    put(repo / "testapp" / "recipes")
    (repo / "testapp" / "app.toml").write_text("title = 'x'\n")  # the manifest sits beside the recipes folder
    entries = loader(places).listing()
    assert [(e.app, e.name, e.status) for e in entries] == [("testapp", "mini", "ok")]


def test_several_recipe_dirs_and_apps(places, tmp_path):
    _, _, extra = places
    other = tmp_path / "other"
    other.mkdir()
    other.chmod(0o755)
    put(extra / "one", "a", "one")
    put(other / "two", "b", "two")
    put(other / "two", "c", "two")
    entries = loader(places, extra, other).listing()
    assert [(e.app, e.name, e.status, e.source) for e in entries] == [
        ("one", "a", "ok", "dir"), ("two", "b", "ok", "dir"), ("two", "c", "ok", "dir")]


def test_not_found_and_bad_addresses(places):
    with pytest.raises(RecipeError, match="no recipe testapp/nope") as info:
        loader(places).find("testapp", "nope")
    assert info.value.code == "unreadable"
    for app, name in (("Test App", "mini"), ("testapp", "../mini"), ("testapp", ""), ("", "mini"), ("testapp", "a" * 33)):
        with pytest.raises(RecipeError) as info:
            loader(places).find(app, name)
        assert info.value.code == "invalid"


def test_no_repo_dir_and_missing_folders_are_fine(tmp_path):
    none = RecipeLoader(None, tmp_path / "no-state", [])
    assert none.listing() == []
    with pytest.raises(RecipeError):
        none.find("testapp", "mini")


# ---------------------------------------------------------------- ambiguity
def test_the_same_address_in_two_sources_is_ambiguous_both_named(places):
    repo, state, extra = places
    a = put(repo / "testapp" / "recipes")
    b = put(state / "recipes" / "testapp")
    with pytest.raises(RecipeError) as info:
        loader(places).find("testapp", "mini")
    assert info.value.code == "ambiguous"
    assert str(a) in info.value.text and str(b) in info.value.text
    c = put(extra / "testapp")
    with pytest.raises(RecipeError, match="more than one place") as info:
        loader(places).find("testapp", "mini")
    assert str(c) in info.value.text
    entries = loader(places).listing()
    assert [e.status for e in entries] == ["ambiguous"] * 3
    assert all(str(a) in e.reason or e.path == str(a) for e in entries)


def test_other_names_are_not_ambiguous_with_it(places):
    repo, state, _ = places
    put(repo / "testapp" / "recipes", "one")
    put(state / "recipes" / "testapp", "two")
    entries = loader(places).listing()
    assert [(e.name, e.status) for e in entries] == [("one", "ok"), ("two", "ok")]


# ---------------------------------------------------------------- the file's own app
def test_the_files_own_app_must_equal_the_folder(places):
    _, _, extra = places
    put(extra / "otherapp", "mini", text=recipe_text("mini", "testapp"))
    with pytest.raises(RecipeError, match="the file's app is 'testapp', not the folder's 'otherapp'") as info:
        loader(places).find("otherapp", "mini")
    assert info.value.code == "invalid"
    assert loader(places).listing()[0].status == "invalid"


def test_the_stem_must_equal_the_name_key(places):
    repo, _, _ = places
    put(repo / "testapp" / "recipes", "mini", text=recipe_text("renamed"))
    with pytest.raises(RecipeError, match="name must equal the file name"):
        loader(places).find("testapp", "mini")


# ---------------------------------------------------------------- file rules
def test_a_group_or_world_writable_file_is_refused(places):
    repo, _, _ = places
    path = put(repo / "testapp" / "recipes", mode=0o666)
    with pytest.raises(RecipeError, match="writable by others") as info:
        loader(places).find("testapp", "mini")
    assert info.value.code == "unreadable"
    path.chmod(0o664)
    with pytest.raises(RecipeError, match="writable by others"):
        loader(places).find("testapp", "mini")
    path.chmod(0o644)
    assert loader(places).find("testapp", "mini")


def test_a_symlinked_recipe_is_refused_not_followed(places, tmp_path):
    repo, _, _ = places
    folder = repo / "testapp" / "recipes"
    folder.mkdir(parents=True)
    real = tmp_path / "real.toml"
    real.write_text(recipe_text())
    (folder / "mini.toml").symlink_to(real)
    with pytest.raises(RecipeError) as info:
        loader(places).find("testapp", "mini")
    assert info.value.code == "unreadable" and "link" in info.value.text


def test_a_recipe_larger_than_64_kib_is_refused(places):
    repo, _, _ = places
    put(repo / "testapp" / "recipes", text=recipe_text() + "# " + "x" * MAX_RECIPE_BYTES)
    with pytest.raises(RecipeError, match="larger than") as info:
        loader(places).find("testapp", "mini")
    assert info.value.code == "unreadable"


def test_a_directory_named_like_a_recipe_is_not_a_file(places):
    repo, _, _ = places
    (repo / "testapp" / "recipes" / "mini.toml").mkdir(parents=True)
    with pytest.raises(RecipeError) as info:
        loader(places).find("testapp", "mini")
    assert info.value.code == "unreadable"


def test_a_bad_recipe_is_invalid_with_its_reason(places):
    repo, _, _ = places
    put(repo / "testapp" / "recipes", text="not = = toml")
    with pytest.raises(RecipeError, match="not valid TOML") as info:
        loader(places).find("testapp", "mini")
    assert info.value.code == "invalid"


def test_non_slug_names_and_other_suffixes_are_not_recipes(places):
    repo, _, _ = places
    folder = repo / "testapp" / "recipes"
    put(folder, "good")
    for odd in ("Bad.toml", "-dash.toml", "notes.txt", "x.toml.bak", ".hidden.toml", "a b.toml"):
        (folder / odd).write_text(recipe_text())
    assert [e.name for e in loader(places).listing()] == ["good"]


# ---------------------------------------------------------------- a bad recipe_dirs entry is skipped, with a reason
def test_a_relative_missing_file_or_writable_recipe_dir_is_skipped_with_a_reason(places, tmp_path):
    _, _, extra = places
    put(extra / "testapp")
    afile = tmp_path / "afile"
    afile.write_text("x")
    open_dir = tmp_path / "open"
    open_dir.mkdir()
    open_dir.chmod(0o777)
    (open_dir / "testapp").mkdir()
    (open_dir / "testapp").chmod(0o755)
    put(open_dir / "testapp")
    open_dir.chmod(0o777)
    entries = loader(places, "relative/dir", tmp_path / "missing", afile, open_dir, extra).listing()
    skipped = [e for e in entries if e.status == "skipped"]
    assert len(skipped) == 4 and all(e.source == "dir" and e.reason and not e.name for e in skipped)
    reasons = {e.path: e.reason for e in skipped}
    assert reasons["relative/dir"] == "not an absolute path"
    assert "not found" in reasons[str(tmp_path / "missing")]
    assert "not a directory" in reasons[str(afile)]
    assert "writable by others" in reasons[str(open_dir)]
    assert [(e.app, e.name, e.status) for e in entries if e.status == "ok"] == [("testapp", "mini", "ok")]  # the good entry still loads
    # and find() never reads from the skipped one
    assert loader(places, open_dir).listing()[0].status == "skipped"
    with pytest.raises(RecipeError):
        loader(places, open_dir).find("testapp", "mini")


def test_a_writable_app_folder_inside_a_recipe_dir_is_skipped(places):
    _, _, extra = places
    put(extra / "testapp")
    (extra / "testapp").chmod(0o775)
    entries = loader(places).listing()
    assert [(e.app, e.status) for e in entries] == [("testapp", "skipped")]
    assert "writable by others" in entries[0].reason


def test_a_symlinked_app_folder_is_not_followed(places, tmp_path):
    _, _, extra = places
    real = tmp_path / "real-app"
    put(real)
    (extra / "testapp").symlink_to(real)
    assert loader(places).listing() == []


def test_listing_never_raises(places, monkeypatch):
    put(places[0] / "testapp" / "recipes")

    def boom(*_a, **_k):
        raise PermissionError("no")

    monkeypatch.setattr(os, "listdir", boom)
    assert loader(places).listing() == []  # unreadable folders read as empty
    monkeypatch.undo()

    def explode(self):
        raise RuntimeError("bug")

    monkeypatch.setattr(RecipeLoader, "_candidates", explode)
    entries = loader(places).listing()
    assert len(entries) == 1 and entries[0].status == "unreadable"


def test_listing_carries_title_and_revision(places):
    repo, _, _ = places
    put(repo / "testapp" / "recipes", text=recipe_text().replace("revision = 1", 'revision = 4\ntitle = "Hello"'))
    (entry,) = loader(places).listing()
    assert (entry.title, entry.revision, entry.status, entry.reason) == ("Hello", 4, "ok", "")


def test_recipes_are_reread_on_every_call(places):
    repo, _, _ = places
    path = put(repo / "testapp" / "recipes")
    first = loader(places)
    assert first.find("testapp", "mini").recipe.revision == 1
    path.write_text(recipe_text().replace("revision = 1", "revision = 2"))
    assert first.find("testapp", "mini").recipe.revision == 2


# ---------------------------------------------------------------- console.toml's recipe_dirs
def test_recipe_dirs_round_trips_through_console_toml(tmp_path):
    path = tmp_path / "console.toml"
    cfg = config.ConsoleConfig("127.0.0.1", recipe_dirs=("/srv/app/3ds-mcp/recipes", 'odd "dir"'))
    config.write_console_config(cfg, path)
    assert 'recipe_dirs = ["/srv/app/3ds-mcp/recipes", "odd \\"dir\\""]' in path.read_text()
    assert config.read_console_config(path).recipe_dirs == ("/srv/app/3ds-mcp/recipes", 'odd "dir"')


def test_recipe_dirs_is_optional_and_typed(tmp_path):
    path = tmp_path / "console.toml"
    config.write_console_config(config.ConsoleConfig("127.0.0.1"), path)
    assert "recipe_dirs" not in path.read_text()
    assert config.read_console_config(path).recipe_dirs == ()
    for bad in ('recipe_dirs = "x"', "recipe_dirs = [1]", 'recipe_dirs = [["a"]]'):
        path.write_text(f'host = "127.0.0.1"\n{bad}\n')
        with pytest.raises(config.ConfigError, match="recipe_dirs must be a list of strings"):
            config.read_console_config(path)


def test_the_positional_fields_of_console_config_are_unchanged():
    cfg = config.ConsoleConfig("127.0.0.1", "L+Y", "deny", ("sdmc:/a",), ("/srv/p",), "default")
    assert cfg.tools == "default" and cfg.recipe_dirs == ()
    assert config.ConsoleConfig("127.0.0.1", "L+Y", "d", (), (), None, ("/x",)).recipe_dirs == ("/x",)
