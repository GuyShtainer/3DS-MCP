"""AT6 (T18, T19): the sheet file and ``n3ds_sheet``. Files in tmp folders and run folders written by hand in the shape the
report reader reads; no console, no socket."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.recipe_rf_support import MINI
from threeds_mcp.recipes.loader import RecipeLoader
from threeds_mcp.recipes.sheet import Row, Sheet, SheetError, find_sheet, judge, parse_sheet, read_sheet
from threeds_mcp.recipes.sheettool import build_sheet_tool
from threeds_mcp.runcli.codes import Outcome, Verdict

pytestmark = pytest.mark.anyio

FORMAT_MD = Path(__file__).resolve().parent.parent / "threeds_mcp" / "recipes" / "FORMAT.md"
GOOD = """schema = 1
app = "demo"

[[row]]
id = "one"
title = "One"
recipe = "one"
"""


# ------------------------------------------------------------------------------------------------ T19: the file
def test_the_format_text_example_parses():
    text = FORMAT_MD.read_text(encoding="utf-8")
    block = re.search(r"## The sheet file.*?```toml\n(.*?)```", text, re.S)
    assert block is not None
    sheet = parse_sheet(block.group(1), "demo")
    assert [r.id for r in sheet.rows] == ["cstick-turn", "second-menu"]
    assert sheet.rows[0].evidence == ("values", "shots") and sheet.rows[1].blocked == "needs the test save"


@pytest.mark.parametrize(
    ("text", "app", "words"),
    [
        (GOOD.replace("schema = 1", "schema = 2"), "demo", "schema"),
        (GOOD, "other", "'demo'"),
        (GOOD + "colour = 1\n", "demo", "colour"),
        (GOOD.replace('recipe = "one"', 'recipe = "one"\nflavour = "x"'), "demo", "flavour"),
        (GOOD.replace('recipe = "one"', 'recipe = "one"\nblocked = "why"'), "demo", "exactly one"),
        (GOOD.replace('recipe = "one"', ""), "demo", "exactly one"),
        (GOOD + '\n[[row]]\nid = "one"\ntitle = "T"\nrecipe = "two"\n', "demo", "twice"),
        (GOOD.replace('id = "one"', 'id = "One_"'), "demo", "id must be"),
        (GOOD.replace('recipe = "one"', 'recipe = "one"\nevidence = ["video"]'), "demo", "video"),
        (GOOD.replace('recipe = "one"', 'recipe = "one"\nperson = "a\\u0007b"'), "demo", "control"),
        ('schema = 1\napp = "demo"\n', "demo", "[[row]]"),
        ("schema = 1\napp = \"demo\"\n" + "".join(f'[[row]]\nid = "r{i}"\ntitle = "t"\nrecipe = "x"\n' for i in range(41)), "demo", "41 rows"),
    ],
)
def test_a_bad_sheet_is_refused_and_the_text_names_the_fault(text, app, words):
    with pytest.raises(SheetError) as err:
        parse_sheet(text, app)
    assert words in err.value.text


def test_forty_rows_and_the_defaults_parse():
    text = 'schema = 1\napp = "demo"\n' + "".join(f'[[row]]\nid = "r{i}"\ntitle = "t"\nrecipe = "x"\n' for i in range(40))
    sheet = parse_sheet(text, "demo")
    assert len(sheet.rows) == 40 and sheet.rows[0].person == "" and sheet.rows[0].evidence == ()


def _places(tmp_path: Path):
    repo, state = tmp_path / "repo", tmp_path / "state"
    for folder in (repo, state, state / "recipes"):
        folder.mkdir(exist_ok=True)
    return repo, state


def _recipe(folder: Path, name: str = "mini") -> bytes:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.toml"
    path.write_text(MINI.replace('name = "mini"', f'name = "{name}"'), encoding="utf-8")
    return path.read_bytes()


def test_the_sheet_is_found_beside_the_recipe_folder_and_the_loader_ignores_it(tmp_path):
    repo, state = _places(tmp_path)
    _recipe(repo / "testapp" / "recipes")
    sheet_path = repo / "testapp" / "testapp.sheet.toml"
    sheet_path.write_text(GOOD.replace('"demo"', '"testapp"'), encoding="utf-8")
    loader = RecipeLoader(repo, state, [])
    assert find_sheet(loader, "testapp") == sheet_path
    assert read_sheet(sheet_path, "testapp").app == "testapp"
    assert [e.name for e in loader.listing()] == ["mini"]


def test_no_sheet_names_the_kinds_looked_at_and_no_path(tmp_path):
    repo, state = _places(tmp_path)
    _recipe(repo / "testapp" / "recipes")
    with pytest.raises(SheetError) as err:
        find_sheet(RecipeLoader(repo, state, []), "testapp")
    assert "repo" in err.value.text and str(tmp_path) not in err.value.text and err.value.code == "none"


def test_two_sheets_are_ambiguous(tmp_path):
    repo, state = _places(tmp_path)
    _recipe(repo / "testapp" / "recipes")
    _recipe(state / "recipes" / "testapp")
    (repo / "testapp" / "testapp.sheet.toml").write_text("x", encoding="utf-8")
    (state / "recipes" / "testapp.sheet.toml").write_text("x", encoding="utf-8")
    with pytest.raises(SheetError) as err:
        find_sheet(RecipeLoader(repo, state, []), "testapp")
    assert "ambiguous" in err.value.text


def test_a_linked_or_writable_sheet_file_is_not_read(tmp_path):
    real = tmp_path / "real.toml"
    real.write_text(GOOD, encoding="utf-8")
    link = tmp_path / "demo.sheet.toml"
    link.symlink_to(real)
    with pytest.raises(SheetError):
        read_sheet(link, "demo")
    real.chmod(0o666)
    with pytest.raises(SheetError):
        read_sheet(real, "demo")


# ------------------------------------------------------------------------------------------------ T18: the verdicts
B1, B2 = "build-one", "build-two"


def run(recipe: str, verdict: Verdict, build: str = B1, cause: str = "", reason: str = "", name: str = "") -> Outcome:
    return Outcome(key=f"demo/{recipe}", label=recipe, source="repo", verdict=verdict, build=build, cause=cause, reason=reason,
                   run_private=name or f"{recipe}-{verdict.value}")  # fmt: skip


def sheet_of(*rows: Row) -> Sheet:
    return Sheet("demo", rows)


ROWS = sheet_of(
    Row("a-pass", "t", recipe="a"), Row("b-person", "t", recipe="b", person="looks right"), Row("c-fail", "t", recipe="c"),
    Row("d-unknown", "t", recipe="d"), Row("e-unproven", "t", recipe="e"), Row("f-none", "t", recipe="f"), Row("g-blocked", "t", blocked="needs a save"),
    Row("h-cut", "t", recipe="h"), Row("i-none", "t", recipe="i"),
)  # fmt: skip
RUNS = [
    run("a", Verdict.PASS), run("b", Verdict.PASS), run("c", Verdict.FAIL), run("d", Verdict.UNKNOWN),
    run("e", Verdict.UNPROVEN, reason="expect_failed"), run("h", Verdict.NOT_RUN, build="", cause="no results"),
]


def table(result):
    return {r.id: (r.verdict, r.why) for r in result.rows}


def test_each_line_of_the_table():
    got = table(judge(ROWS, RUNS))
    assert got["a-pass"] == ("passed", "passed")
    assert got["b-person"] == ("open", "machine part passed; a person judges: looks right")
    assert got["c-fail"][0] == "failed"
    assert got["d-unknown"] == ("open", "outcome unknown: a person must look")
    assert got["e-unproven"] == ("open", "unproven (expect_failed)")
    assert got["f-none"][0] == "open" and "no run" in got["f-none"][1]
    assert got["g-blocked"] == ("open", "blocked: needs a save")
    assert got["h-cut"] == ("open", "outcome unknown: a person must look")


def test_next_is_the_first_unproven_or_unrun_row_never_unknown_or_failed():
    result = judge(ROWS, RUNS)
    assert result.next == "e" and result.build == B1
    assert judge(sheet_of(Row("c", "t", recipe="c"), Row("d", "t", recipe="d")), RUNS[2:4]).next == ""
    assert "no row" in judge(sheet_of(Row("c", "t", recipe="c")), RUNS[2:3]).next_why


def test_a_failure_then_a_pass_is_passed_and_names_the_failure():
    one = sheet_of(Row("a", "t", recipe="a"))
    result = judge(one, [run("a", Verdict.FAIL), run("a", Verdict.FAIL), run("a", Verdict.PASS)])
    assert table(result)["a"] == ("passed", "passed; failed 2 of 3 runs")
    assert table(judge(one, [run("a", Verdict.PASS), run("a", Verdict.FAIL)]))["a"][0] == "failed"


def test_a_cut_run_then_a_pass_is_passed_but_a_pass_then_a_cut_run_is_open():
    one = sheet_of(Row("a", "t", recipe="a"))
    cut = run("a", Verdict.NOT_RUN, build="", cause="no verdict")
    assert table(judge(one, [cut, run("a", Verdict.PASS)]))["a"] == ("passed", "passed")
    assert table(judge(one, [run("a", Verdict.PASS), cut]))["a"][0] == "open"


def test_another_build_does_not_count_and_a_finished_run_without_a_build_cannot_pass():
    one = sheet_of(Row("a", "t", recipe="a"))
    result = judge(one, [run("a", Verdict.PASS, build=B1), run("a", Verdict.UNPROVEN, build=B2)])
    assert result.build == B2 and table(result)["a"][0] == "open" and result.rows[0].waiting
    old = judge(one, [run("a", Verdict.FAIL, build=B1)], build=B2)
    assert table(old)["a"][0] == "open" and "no run on this build" in table(old)["a"][1] and "1 run(s) of an older build" in table(old)["a"][1]
    assert table(judge(one, [run("a", Verdict.PASS, build="")]))["a"][0] == "open"


def test_a_latch_empties_next_and_changes_no_verdict():
    plain, latched = judge(ROWS, RUNS), judge(ROWS, RUNS, latched="link lost")
    assert plain.next and latched.next == "" and "link lost" in latched.next_why
    assert table(plain) == table(latched)


def test_a_second_call_gives_the_same_answer_and_missing_evidence_stops_a_pass():
    assert judge(ROWS, RUNS) == judge(ROWS, RUNS)
    got = table(judge(ROWS, RUNS, evidence_missing={"a-pass": ["shots"], "b-person": ["values"]}))
    assert got["a-pass"] == ("open", "evidence missing: shots") and got["b-person"][1] == "evidence missing: values"


# ------------------------------------------------------------------------------------------------ the tool
def _end_line(folder: Path) -> None:
    clean = {"calls": 2, "unknown": 0, "latch_history": [], "first_latch": None, "in_flight_at_end": 0, "latch_at_end": None}
    (folder / "transcript.jsonl").write_text(json.dumps({"event": "start"}) + "\n" + json.dumps({"event": "end", "verdict": "PASS", "summary": clean}) + "\n")


def _stored_run(root: Path, stamp: str, data: bytes, verdict: str, *, build: str = "0123456789ab", end: bool = True, png: bool = False) -> str:
    name = f"{stamp}-recipe-testapp-mini"
    folder = root / name
    (folder / "recipe").mkdir(parents=True)
    (folder / "recipe" / "recipe.sha256").write_text(f"{hashlib.sha256(data).hexdigest()}  mini.toml\n")
    (folder / "results.json").write_text(json.dumps({"schema": 1, "build_id": build, "route": "recipe", "verdict": verdict, "steps": [], "counters": {}}))
    if end:
        _end_line(folder)
    if png:
        (folder / "shot-1.png").write_bytes(b"png")
    return name


class Setup:
    def __init__(self, tmp_path: Path, latch: str | None = None) -> None:
        repo, state = _places(tmp_path)
        self.data = _recipe(repo / "testapp" / "recipes")
        (repo / "testapp" / "testapp.sheet.toml").write_text(
            'schema = 1\napp = "testapp"\n[[row]]\nid = "m"\ntitle = "Mini"\nrecipe = "mini"\nevidence = ["values", "shots"]\n'
            '[[row]]\nid = "z"\ntitle = "Z"\nrecipe = "zed"\n', encoding="utf-8")
        self.root = tmp_path / "runs"
        self.root.mkdir()
        loader = RecipeLoader(repo, state, [])
        clock = SimpleNamespace(console_time=lambda: None, wall=lambda: 1_800_000_000.0)
        console = SimpleNamespace(clock=clock, run=SimpleNamespace(runs_root=self.root))
        services = SimpleNamespace(gate=SimpleNamespace(latch_reason=lambda: latch), loader=lambda: loader)
        (self.spec,) = build_sheet_tool(lambda: services, console)  # type: ignore[arg-type]

    async def call(self, **kw):
        return await self.spec.fn(**kw)


async def test_the_tool_reads_runs_judges_and_lists_the_evidence(tmp_path):
    s = Setup(tmp_path)
    name = _stored_run(s.root, "20270115T080000Z", s.data, "PASS", png=True)
    before = sorted(p.name for p in s.root.rglob("*"))
    res = await s.call(app="testapp", since="20270101T000000Z")
    assert res.data["rows"][0]["verdict"] == "passed" and res.data["next"] == "zed"
    assert res.data["rows"][0]["run"] == name and res.data["build"] == "0123456789ab"
    kinds = {(e["kind"], e["file"]) for e in res.data["rows"][0]["evidence"]}
    assert kinds == {("values", "results.json"), ("shots", "shot-1.png")}
    assert all(len(e["sha256"]) == 64 for e in res.data["rows"][0]["evidence"])
    assert "m  passed" in res.text and "next: zed" in res.text
    assert sorted(p.name for p in s.root.rglob("*")) == before  # writes nothing


async def test_a_pass_without_its_evidence_is_open_and_a_changed_recipe_starts_from_zero(tmp_path):
    s = Setup(tmp_path)
    _stored_run(s.root, "20270115T080000Z", s.data, "PASS")
    res = await s.call(app="testapp", since="20270101T000000Z")
    assert res.data["rows"][0]["verdict"] == "open" and "evidence missing: shots" in res.data["rows"][0]["why"]
    _stored_run(s.root, "20270116T080000Z", b"an older recipe text", "PASS", png=True)
    res = await s.call(app="testapp", since="20270101T000000Z")
    assert res.data["rows"][0]["runs"] == 1  # the run of other recipe bytes is not this row's


async def test_since_filters_by_the_stamp_and_a_bad_since_or_missing_sheet_is_refused(tmp_path):
    s = Setup(tmp_path)
    _stored_run(s.root, "20270115T080000Z", s.data, "FAIL")
    assert (await s.call(app="testapp", since="20270116T000000Z")).data["rows"][0]["runs"] == 0
    assert (await s.call(app="testapp", since="20270115T080000Z")).data["rows"][0]["verdict"] == "failed"
    assert (await s.call(app="testapp", since="yesterday")).cls.name == "REFUSED"
    assert (await s.call(app="nosuch")).cls.name == "REFUSED"
    assert (await s.call(app="../x")).cls.name == "REFUSED"


async def test_a_run_cut_before_its_end_line_is_unknown_and_a_latch_empties_next(tmp_path):
    s = Setup(tmp_path, latch="link lost")
    _stored_run(s.root, "20270115T080000Z", s.data, "PASS", end=False)
    res = await s.call(app="testapp", since="20270101T000000Z")
    assert res.data["rows"][0]["why"].startswith("outcome unknown") and res.data["next"] == ""
    assert "link lost" in res.data["next_why"] and os.listdir(s.root)
