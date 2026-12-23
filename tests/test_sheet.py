"""AT6 (T18, T19): the sheet file and ``n3ds_sheet``. Files in tmp folders and run folders written by hand in the shape the
report reader reads; no console, no socket."""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes.clock import FakeClock
from tests.recipe_rf_support import MINI
from threeds_mcp.recipes.loader import RecipeLoader
from threeds_mcp.recipes.sheet import Row, Sheet, SheetError, find_sheet, judge, parse_sheet, read_sheet
from threeds_mcp.recipes.evidence import jsonl_line
from threeds_mcp.recipes import sheettool
from threeds_mcp.recipes.sheettool import build_sheet_tool, collect_evidence
from threeds_mcp.run import RunStore
from threeds_mcp.run.evidence import evidence_path, write_evidence
from threeds_mcp.run.results import ResultsContext, write_results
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


@pytest.mark.parametrize("first", [run("a", Verdict.UNKNOWN, name="u"), run("a", Verdict.NOT_RUN, build="", cause="no results", name="u")])
def test_an_unknown_or_cut_run_stays_until_a_later_pass_or_fail(first):
    one = sheet_of(Row("a", "t", recipe="a"))
    unproven = run("a", Verdict.UNPROVEN, reason="expect_failed")
    not_run = run("a", Verdict.NOT_RUN, reason="no_go")
    for later in ([unproven], [not_run], [unproven, not_run]):
        result = judge(one, [first, *later])
        assert table(result)["a"][0] == "open" and table(result)["a"][1].startswith("outcome unknown: a person must look")
        assert result.next == "" and not result.rows[0].waiting and result.rows[0].run == "u"
    assert table(judge(one, [first, unproven, run("a", Verdict.PASS)]))["a"][0] == "passed"
    assert table(judge(one, [first, unproven, run("a", Verdict.FAIL)]))["a"][0] == "failed"
    hidden = judge(one, [unproven], hidden=[first])
    assert hidden.next == "" and table(hidden)["a"][1].startswith("outcome unknown: a person must look")
    silent = judge(one, [], build=B1, hidden=[first, unproven])
    assert silent.next == "" and "an older run is unknown" in table(silent)["a"][1]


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
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24  # a picture's first bytes, then filler
CHECKED = {"index": 3, "id": "s3", "do": "var", "final": False, "class": "OK", "reason": None, "text": "", "sent_state": True, "call_ids": [],
           "data": {"check": {"ok": True, "observed": 7, "expected": "eq 7", "text": "", "notes": []}}}  # fmt: skip
LOGGED = {**CHECKED, "do": "expect_log", "data": {"check": {"ok": True, "observed": "hello", "expected": "contains", "text": "", "notes": []}}}


def _epoch(stamp: str) -> float:
    return dt.datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.UTC).timestamp()


def _stored_run(root: Path, stamp: str, data: bytes, verdict: str, *, build: str = "0123456789ab", end: bool = True, png: bool = False, route: str = "recipe",
                log: bytes | None = None, steps: tuple[dict, ...] = (), pictures: Mapping[str, bytes] | None = None, sha: bool = True) -> str:
    """A run folder made by the real ``RunStore`` and the real evidence writers (``write_evidence``, ``jsonl_line``, ``write_results``)."""
    store = RunStore(root.parent, FakeClock(base_wall=_epoch(stamp)), inflight=lambda: 0)
    info = store.start("recipe-testapp-mini", owner="recipe")
    folder = Path(info.folder)
    store.record({"tool": "n3ds_peek", "class": "OK"})  # one console call, so a PASS may close
    if sha:
        write_evidence(evidence_path(folder, "recipe", "recipe.sha256"), f"{hashlib.sha256(data).hexdigest()}  mini.toml\n".encode())
    if steps:
        write_evidence(evidence_path(folder, "recipe", "steps.jsonl"), b"".join(jsonl_line(step) for step in steps))
    if log is not None:
        write_evidence(evidence_path(folder, "files", f"{hashlib.sha256(log).hexdigest()[:12]}-app.log"), log)
    for name, content in ({"shot-top-001_top.png": PNG} if png else {}).items() | (pictures or {}).items():
        write_evidence(folder / name, content)
    write_results(folder, ResultsContext(build_id=build, route=route), verdict)
    if end:
        store.end(verdict, owner="recipe")
    else:
        store._abandon()  # noqa: SLF001 - what a dead server leaves: no end line
    return folder.name


class Setup:
    def __init__(self, tmp_path: Path, latch: str | None = None, kinds: str = '"values", "shots"', *, zed: bool = True,
                 console_ahead_s: float | None = None) -> None:  # fmt: skip
        repo, state = _places(tmp_path)
        self.data = _recipe(repo / "testapp" / "recipes")
        if zed:
            _recipe(repo / "testapp" / "recipes", "zed")
        (repo / "testapp" / "testapp.sheet.toml").write_text(
            f'schema = 1\napp = "testapp"\n[[row]]\nid = "m"\ntitle = "Mini"\nrecipe = "mini"\nevidence = [{kinds}]\n'
            '[[row]]\nid = "z"\ntitle = "Z"\nrecipe = "zed"\n', encoding="utf-8")
        self.root = tmp_path / "runs"
        self.root.mkdir()
        loader = RecipeLoader(repo, state, [])
        ahead = None if console_ahead_s is None else SimpleNamespace(utc=1_800_000_000.0 + console_ahead_s)
        self.wall = 1_800_000_000.0
        clock = SimpleNamespace(console_time=lambda: ahead, wall=lambda: self.wall)
        console = SimpleNamespace(clock=clock, run=SimpleNamespace(runs_root=self.root))
        services = SimpleNamespace(gate=SimpleNamespace(latch_reason=lambda: latch), loader=lambda: loader)
        (self.spec,) = build_sheet_tool(lambda: services, console)  # type: ignore[arg-type]

    async def call(self, **kw):
        return await self.spec.fn(**kw)


FULL = {"log": b"app says hello\n", "steps": (CHECKED,), "png": True}  # every kind present
ALL_KINDS = '"log", "values", "hash", "shots"'


async def test_the_tool_reads_runs_judges_and_lists_the_evidence(tmp_path):
    s = Setup(tmp_path, kinds=ALL_KINDS)
    name = _stored_run(s.root, "20270115T080000Z", s.data, "PASS", **FULL)
    before = sorted(p.name for p in s.root.rglob("*"))
    res = await s.call(app="testapp", since="20270101T000000Z")
    assert res.data["rows"][0]["verdict"] == "passed" and res.data["next"] == "zed"
    assert res.data["rows"][0]["run"] == name and res.data["build"] == "0123456789ab"
    got = {(e["kind"], re.sub(r"[0-9a-f]{12}-", "H-", e["file"])) for e in res.data["rows"][0]["evidence"]}
    assert got == {("log", "files/H-app.log"), ("values", "recipe/steps.jsonl"), ("hash", "recipe/recipe.sha256"), ("shots", "shot-top-001_top.png")}
    assert all(len(e["sha256"]) == 64 for e in res.data["rows"][0]["evidence"])
    assert "m  passed" in res.text and "next: zed" in res.text
    assert sorted(p.name for p in s.root.rglob("*")) == before  # writes nothing


# M1: one run folder per absent kind, written by the real writers; the row is open and the text names the kind.
@pytest.mark.parametrize(
    ("kind", "without"),
    [("log", {"log": None}), ("values", {"steps": ()}), ("shots", {"png": False})],
)
async def test_a_pass_missing_one_kind_of_evidence_is_open_and_names_it(tmp_path, kind, without):
    s = Setup(tmp_path, kinds=ALL_KINDS)
    _stored_run(s.root, "20270115T080000Z", s.data, "PASS", **{**FULL, **without})
    row = (await s.call(app="testapp", since="20270101T000000Z")).data["rows"][0]
    assert row["verdict"] == "open" and row["why"] == f"evidence missing: {kind}", row


async def test_a_run_that_pulled_no_log_and_read_no_value_is_open_for_both(tmp_path):
    s = Setup(tmp_path, kinds='"log", "values", "hash"')
    _stored_run(s.root, "20270115T080000Z", s.data, "PASS")  # scenario A of the review
    row = (await s.call(app="testapp", since="20270101T000000Z")).data["rows"][0]
    assert row["verdict"] == "open" and row["why"] == "evidence missing: log, values"


@pytest.mark.parametrize(
    ("kind", "kw"),
    [
        ("log", {"log": b"", "steps": (CHECKED,), "png": True}),  # an empty app log
        ("shots", {"log": b"x", "steps": (CHECKED,), "pictures": {"shot-top-001_top.png": b""}}),  # scenario B: a picture of 0 bytes
        ("shots", {"log": b"x", "steps": (CHECKED,), "pictures": {"shot-top-001_top.png": b"png"}}),  # not a picture's first bytes
        ("shots", {"log": b"x", "steps": (CHECKED,), "pictures": {"sheet-20270115T080000Z.png": PNG}}),  # a contact sheet is no shot
        ("values", {"log": b"x", "png": True, "steps": (LOGGED,)}),  # a checked log line is not a read value
        ("values", {"log": b"x", "png": True, "steps": ({**CHECKED, "class": "FAILED"},)}),  # a failed check read nothing
    ],
)
async def test_an_empty_or_wrong_file_is_no_evidence(tmp_path, kind, kw):
    s = Setup(tmp_path, kinds=ALL_KINDS)
    _stored_run(s.root, "20270115T080000Z", s.data, "PASS", **kw)
    row = (await s.call(app="testapp", since="20270101T000000Z")).data["rows"][0]
    assert row["verdict"] == "open" and row["why"] == f"evidence missing: {kind}", row


HELD = {**CHECKED, "do": "hold"}
WAITED = {**CHECKED, "do": "wait_value", "data": {"value": 7, "first": 3, "already": False, "polls": 2, "waited_ms": 40}}


@pytest.mark.parametrize(
    ("step", "verdict"),
    [
        (HELD, "passed"),  # a checked hold read a value
        (WAITED, "passed"),  # wait_value answers the value itself, no check block
        ({**HELD, "data": {}}, "open"),  # a hold without a check read nothing
        ({**WAITED, "class": "FAILED"}, "open"),
    ],
)
async def test_a_checked_hold_or_a_waited_value_counts_as_values(tmp_path, step, verdict):
    s = Setup(tmp_path, kinds='"values"')
    _stored_run(s.root, "20270115T080000Z", s.data, "PASS", steps=(step,))
    row = (await s.call(app="testapp", since="20270101T000000Z")).data["rows"][0]
    assert row["verdict"] == verdict, row
    assert row["why"] == ("evidence missing: values" if verdict == "open" else row["why"])


def test_the_hash_kind_is_present_absent_and_empty_in_real_folders(tmp_path):
    root = tmp_path / "runs"
    row = Row("m", "t", recipe="mini", evidence=("hash",))
    here = _stored_run(root, "20270115T080000Z", b"d", "PASS")
    assert collect_evidence(root, row, here)[1] == []
    gone = _stored_run(root, "20270115T090000Z", b"d", "PASS", sha=False)
    assert collect_evidence(root, row, gone)[1] == ["hash"]
    (root / here / "recipe" / "recipe.sha256").write_bytes(b"")
    assert collect_evidence(root, row, here)[1] == ["hash"]


async def test_a_pass_without_its_evidence_is_open_and_a_changed_recipe_starts_from_zero(tmp_path):
    s = Setup(tmp_path)
    _stored_run(s.root, "20270115T080000Z", s.data, "PASS", steps=(CHECKED,))
    res = await s.call(app="testapp", since="20270101T000000Z")
    assert res.data["rows"][0]["verdict"] == "open" and "evidence missing: shots" in res.data["rows"][0]["why"]
    _stored_run(s.root, "20270116T080000Z", b"an older recipe text", "PASS", png=True, steps=(CHECKED,))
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


# ------------------------------------------------------------------------------------------------ M2: the window, the folder, the order
async def test_the_window_is_the_hosts_24_hours_whatever_the_consoles_clock_says(tmp_path):
    s = Setup(tmp_path, console_ahead_s=2 * 86400)  # the console is two days ahead
    _stored_run(s.root, "20270115T070000Z", s.data, "PASS", end=False)  # an hour before "now" (wall 20270115T080000Z), cut: unknown
    res = await s.call(app="testapp")
    assert res.data["since"] == "20270114T080000Z"
    row = res.data["rows"][0]
    assert row["why"].startswith("outcome unknown") and res.data["next"] == "zed"  # the row is not offered


@pytest.mark.parametrize(("end", "verdict", "word"), [(False, "PASS", "unknown"), (True, "FAIL", "failed")])
async def test_an_older_failed_or_unknown_run_is_named_and_the_row_is_not_offered(tmp_path, end, verdict, word):
    s = Setup(tmp_path)
    _stored_run(s.root, "20270114T070000Z", s.data, verdict, end=end)  # 25 hours old
    res = await s.call(app="testapp")
    row = res.data["rows"][0]
    assert row["verdict"] == "open" and row["runs"] == 0
    assert f"an older run is {word}" in row["why"] and "since=" in row["why"]
    assert res.data["next"] == "zed"
    again = await s.call(app="testapp", since="20270114T000000Z")  # with the earlier since the run counts
    assert again.data["rows"][0]["runs"] == 1


async def test_an_older_run_that_passed_leaves_the_row_offered(tmp_path):
    s = Setup(tmp_path)
    _stored_run(s.root, "20270114T070000Z", s.data, "PASS", **FULL)
    res = await s.call(app="testapp")
    assert res.data["rows"][0]["why"].startswith("no run") and res.data["next"] == "mini"


async def test_an_unreadable_runs_folder_is_failed_without_a_path_and_a_missing_one_is_no_runs(tmp_path, monkeypatch):
    s = Setup(tmp_path)
    _stored_run(s.root, "20270115T070000Z", s.data, "FAIL")

    real = os.listdir

    def deny(path="."):
        if Path(path) == s.root:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr("threeds_mcp.recipes.sheettool.os.listdir", deny)
    res = await s.call(app="testapp")
    assert res.cls.name == "FAILED" and str(tmp_path) not in res.text and "runs folder" in res.text
    monkeypatch.undo()
    for child in s.root.iterdir():
        for leaf in sorted(child.rglob("*"), reverse=True):
            leaf.rmdir() if leaf.is_dir() else leaf.unlink()
        child.rmdir()
    s.root.rmdir()
    gone = await s.call(app="testapp")
    assert gone.cls.name == "OK" and gone.data["rows"][0]["runs"] == 0


async def test_eleven_runs_in_one_second_are_ordered_by_their_number_and_the_newest_decides(tmp_path):
    s = Setup(tmp_path)
    for _ in range(10):
        _stored_run(s.root, "20270115T070000Z", s.data, "PASS", **FULL)
    last = _stored_run(s.root, "20270115T070000Z", s.data, "FAIL")  # the 11th folder ends in -11, which sorts before -2 as text
    assert last.endswith("-11")
    row = (await s.call(app="testapp")).data["rows"][0]
    assert row["verdict"] == "failed" and row["run"] == last


async def test_a_row_whose_recipe_is_missing_is_open_and_never_next(tmp_path):
    s = Setup(tmp_path, zed=False)
    res = await s.call(app="testapp")
    assert res.data["rows"][1]["verdict"] == "open" and res.data["rows"][1]["why"] == "recipe missing"
    assert res.data["next"] == "mini"
    (tmp_path / "again").mkdir()
    done = Setup(tmp_path / "again", zed=False)
    _stored_run(done.root, "20270115T070000Z", done.data, "PASS", **FULL)
    assert (await done.call(app="testapp")).data["next"] == ""


async def test_a_row_whose_recipe_does_not_load_is_invalid_and_never_next(tmp_path):
    s = Setup(tmp_path)
    (tmp_path / "repo" / "testapp" / "recipes" / "zed.toml").write_text("format = 1\nname = 'zed'\n[[bogus", encoding="utf-8")
    res = await s.call(app="testapp")
    assert res.data["rows"][1]["why"] == "recipe invalid" and res.data["next"] == "mini"


async def test_a_mistyped_build_is_refused_when_runs_of_other_builds_exist(tmp_path):
    s = Setup(tmp_path)
    _stored_run(s.root, "20270115T070000Z", s.data, "PASS", **FULL)
    res = await s.call(app="testapp", build="0123456789ac")
    assert res.cls.name == "REFUSED" and "0123456789ab" in res.text
    assert (await s.call(app="testapp", build="0123456789ab")).cls.name == "OK"
    (tmp_path / "e").mkdir()
    empty = Setup(tmp_path / "e")
    assert (await empty.call(app="testapp", build="0123456789ac")).cls.name == "OK"  # no run at all: nothing to compare with


async def test_the_window_moves_with_the_hosts_clock(tmp_path):
    s = Setup(tmp_path)
    _stored_run(s.root, "20270115T070000Z", s.data, "FAIL")  # an hour before wall 20270115T080000Z
    assert (await s.call(app="testapp")).data["rows"][0]["verdict"] == "failed"
    s.wall += 3 * 86400  # three days later the same run is outside the 24 hours
    later = await s.call(app="testapp")
    assert later.data["since"] == "20270117T080000Z" and later.data["rows"][0]["runs"] == 0 and "an older run is failed" in later.data["rows"][0]["why"]


async def test_run_folders_beyond_the_limit_are_counted_and_said(tmp_path, monkeypatch):
    s = Setup(tmp_path)
    for minute in range(3):
        _stored_run(s.root, f"20270115T080{minute}00Z", s.data, "PASS", **FULL)
    quiet = (await s.call(app="testapp", since="20270101T000000Z")).text
    assert "not read" not in quiet and "not counted" not in quiet and "could not be read" not in quiet
    monkeypatch.setattr(sheettool, "RUNS_MAX", 2)
    res = await s.call(app="testapp", since="20270101T000000Z")
    assert "1 older run folders not read (limit 2)" in res.text and res.data["rows"][0]["verdict"] == "passed"


async def test_an_emulator_run_is_counted_as_unreadable_and_decides_nothing(tmp_path):
    s = Setup(tmp_path)
    _stored_run(s.root, "20270115T080000Z", s.data, "PASS", **FULL)
    _stored_run(s.root, "20270115T090000Z", s.data, "FAIL", route="emulator")
    res = await s.call(app="testapp", since="20270101T000000Z")
    assert "1 run folders could not be read as console runs" in res.text and res.data["rows"][0]["verdict"] == "passed"


async def test_a_run_of_a_recipe_edited_since_is_counted_and_said(tmp_path):
    s = Setup(tmp_path)
    _stored_run(s.root, "20270115T080000Z", s.data + b"# as it was before an edit\n", "PASS", **FULL)
    res = await s.call(app="testapp", since="20270101T000000Z")
    assert "1 runs of recipes that are not on this computer in that version are not counted" in res.text
    assert res.data["rows"][0]["verdict"] == "open"


# ------------------------------------------------------------------------------------------------ APPTEST-ASBUILT-2 minors 14 and 15
def test_a_cut_run_ended_by_a_run_of_another_build_is_still_named():
    one = sheet_of(Row("a", "t", recipe="a"))
    cut = run("a", Verdict.NOT_RUN, build="", cause="no verdict")
    result = judge(one, [run("a", Verdict.PASS), cut, run("a", Verdict.PASS, build="b" * 12)], B1)
    assert table(result)["a"] == ("passed", "passed; unknown 1 of 2 runs (1 run(s) of an older build not counted)")


async def test_a_late_hold_picture_is_no_evidence(tmp_path):
    s = Setup(tmp_path, kinds='"shots"')
    _stored_run(s.root, "20270115T080000Z", s.data, "PASS", pictures={"shot-hold-late-001_top.png": PNG})
    row = (await s.call(app="testapp", since="20270101T000000Z")).data["rows"][0]
    assert row["verdict"] == "open" and row["why"] == "evidence missing: shots", row


async def test_a_run_folder_more_than_a_day_ahead_is_not_counted_and_said_so(tmp_path):
    s = Setup(tmp_path)
    _stored_run(s.root, "20270116T090000Z", s.data, "PASS")  # 25 hours after the host's now
    res = await s.call(app="testapp")
    assert res.data["rows"][0]["runs"] == 0 and res.data["next"] == "mini", res.data["rows"][0]
    assert "1 run folders are stamped more than a day in the future and are not counted" in res.text
