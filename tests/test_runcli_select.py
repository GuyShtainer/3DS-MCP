"""T24 (B4 R1): picking recipes by name or glob; only ``ok`` entries match; no loader path ever reaches a message."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from threeds_mcp.recipes.loader import LoadedRecipe, LoadEntry
from threeds_mcp.recipes.schema import RecipeError
from threeds_mcp.runcli.codes import Verdict
from threeds_mcp.runcli.exitcode import stop_after
from threeds_mcp.runcli.select import Selected, SelectError, own_inputs, public_label, select

SECRET_DIR = "/zz-private-folder/recipes"


class FakeLoader:
    def __init__(self, rows: list[tuple[str, str, str, str]]) -> None:
        self.rows = rows  # (app, name, source, status)
        self.found: list[str] = []

    def listing(self) -> list[LoadEntry]:
        return [LoadEntry(a, n, s, f"{SECRET_DIR}/{a}/{n}.toml", st, "" if st == "ok" else "broken at a path")
                for a, n, s, st in self.rows]

    def find(self, app: str, name: str) -> LoadedRecipe:
        self.found.append(f"{app}/{name}")
        src = next(s for a, n, s, _ in self.rows if (a, n) == (app, name))
        data = f"{app}/{name}".encode()
        return LoadedRecipe(app, name, src, f"{SECRET_DIR}/{app}/{name}.toml", None, data,  # type: ignore[arg-type]
                            hashlib.sha256(data).hexdigest())


ROWS = [
    ("testapp", "look", "repo", "ok"),
    ("testapp", "fail", "repo", "ok"),
    ("testapp", "smoke", "repo", "ok"),
    ("testapp", "bad", "repo", "invalid"),
    ("testapp", "hid", "repo", "hidden"),
    ("mine", "one", "state", "ok"),
    ("mine", "dup", "state", "ambiguous"),
    ("mine", "dup", "repo", "ambiguous"),
]


def _labels(sel: list[Selected]) -> list[str]:
    return [s.label for s in sel]


def test_a_glob_matches_only_ok_entries() -> None:
    loader = FakeLoader(ROWS)
    got = select(loader, ["testapp/*"])
    assert sorted(s.loaded.name for s in got) == ["fail", "look", "smoke"]
    assert all(s.entry.status == "ok" for s in got)
    assert "testapp/bad" not in loader.found and "testapp/hid" not in loader.found
    assert select(loader, ["mine/one"])[0].loaded.name == "one"
    with pytest.raises(SelectError, match="ambiguous"):  # m8: a glob that reaches the ambiguous pair says so
        select(loader, ["mine/*"])


def test_a_name_matches_itself_in_the_order_given_without_repeats() -> None:
    got = select(FakeLoader(ROWS), ["testapp/look", "testapp/fail", "testapp/look", "testapp/l*"])
    assert [s.loaded.name for s in got] == ["look", "fail"]


@pytest.mark.parametrize("pattern", ["testapp/bad", "testapp/hid", "nope/x", "testapp/zz*", "*/nothing"])
def test_an_empty_match_or_a_non_ok_name_refuses_without_a_path(pattern: str) -> None:
    with pytest.raises(SelectError) as err:
        select(FakeLoader(ROWS), [pattern])
    assert SECRET_DIR not in str(err.value) and "/zz-private" not in str(err.value)


def test_an_ambiguous_name_refuses_and_names_no_path() -> None:
    with pytest.raises(SelectError) as err:
        select(FakeLoader(ROWS), ["mine/dup"])
    text = str(err.value)
    assert "ambiguous" in text and SECRET_DIR not in text and ".toml" not in text


@pytest.mark.parametrize("pattern", ["", "look", "a/b/c", "/look", "testapp/", "Bad Name/x"])
def test_a_bad_name_refuses(pattern: str) -> None:
    with pytest.raises(SelectError):
        select(FakeLoader(ROWS), [pattern])


def test_no_patterns_refuses() -> None:
    with pytest.raises(SelectError):
        select(FakeLoader(ROWS), [])


def test_a_loader_error_is_turned_into_a_select_error_without_its_text() -> None:
    class Boom(FakeLoader):
        def find(self, app: str, name: str) -> LoadedRecipe:
            raise RecipeError("unreadable", f"no recipe at {SECRET_DIR}/x.toml")

    with pytest.raises(SelectError) as err:
        select(Boom(ROWS), ["testapp/look"])
    assert SECRET_DIR not in str(err.value)


def test_labels_are_app_name_for_repo_and_local_hash_for_the_rest() -> None:
    got = {s.loaded.name: s for s in select(FakeLoader(ROWS), ["testapp/look", "mine/one"])}
    assert got["look"].label == "testapp/look"
    sha8 = hashlib.sha256(b"mine/one").hexdigest()[:8]
    assert got["one"].label == f"local/{sha8}"
    assert "mine" not in got["one"].label and "one" not in got["one"].label.removeprefix("local/")
    assert public_label(got["one"].loaded) == got["one"].label
    assert public_label(LoadEntry("testapp", "look", "repo", "p", "ok")) == "testapp/look"


def test_stop_on_fail_stops_after_a_fail_and_the_default_runs_all() -> None:
    sel = select(FakeLoader(ROWS), ["testapp/*"])
    verdicts = {"look": Verdict.PASS, "fail": Verdict.FAIL, "smoke": Verdict.PASS}

    def run(stop_on_fail: bool) -> list[str]:
        ran = []
        for s in sel:
            ran.append(s.loaded.name)
            if stop_after(verdicts[s.loaded.name], stop_on_fail=stop_on_fail):
                break
        return ran

    names = [s.loaded.name for s in sel]
    assert run(False) == names
    assert run(True) == names[: names.index("fail") + 1] and len(run(True)) < len(names)


def test_each_recipe_gets_the_inputs_it_declares_and_one_nobody_declares_stays_for_the_planner_to_refuse() -> None:
    def item(*declared: str) -> Selected:
        loaded = SimpleNamespace(recipe=SimpleNamespace(inputs=dict.fromkeys(declared)))
        return Selected(LoadEntry("testapp", "x", "repo", "", "ok"), loaded, "testapp/x")  # type: ignore[arg-type]

    given = {"cia": "a.cia", "id": "7", "typo": "z"}
    assert own_inputs([item(), item("cia", "id"), item("id")], given) == [
        {"typo": "z"}, {"cia": "a.cia", "id": "7", "typo": "z"}, {"id": "7", "typo": "z"}]
    assert own_inputs([item()], {"cia": "a.cia"}) == [{"cia": "a.cia"}] and own_inputs([], given) == []
