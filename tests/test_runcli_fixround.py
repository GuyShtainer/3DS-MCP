"""B4-FIX (item mcp-345): the as-built review's blocker, majors and minors, each pinned by a test that fails without its fix.

B1 and M1 use run folders written by the real runner (``run_emulator_cli`` with a step that ends UNKNOWN), never a planted
verdict string."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_emu_vs_hw import FakeHarness, plan_of
from tests.test_runcli_batch import make_run, outcome
from tests.test_runcli_cli import NOW, Setup, parse
from tests.test_runcli_emu import BUILD, pick
from tests.test_runcli_reportmode import ADDR, ROWS, FakeLoader, _end_line, _run, _sha
from tests.test_runcli_select import FakeLoader as SelectLoader
from threeds_mcp.recipes.backend_emu import EmuExecutor
from threeds_mcp.runcli import batch as batch_module
from threeds_mcp.runcli.codes import Outcome, Verdict
from threeds_mcp.runcli.emu import run_emulator_cli
from threeds_mcp.runcli.exitcode import exit_code
from threeds_mcp.runcli.main import _build_scrub, _Tally
from threeds_mcp.runcli.report import EMULATOR_UNKNOWN_TEXT, LATCHED_TEXT, write_junit
from threeds_mcp.runcli.reportmode import ReportRefused, report_runs
from threeds_mcp.runcli.scrub import Scrub
from threeds_mcp.runcli.select import SelectError, select
from threeds_mcp.server.results import Reason, unknown


def code_of(outcomes: list[Outcome], *, allow: bool = False, diff: bool = False) -> int:
    return exit_code(outcomes, allow_unproven=allow, fail_on_diff=diff, refused_before_run=False, runner_error=False, interrupted=False)


def emulate(tmp_path: Path, items: list, monkeypatch: pytest.MonkeyPatch, *, unknown_step: bool = True, **kw):
    """The real ``run_emulator_cli``; with ``unknown_step`` every screenshot step ends UNKNOWN (a real runner path)."""
    if unknown_step:
        async def lost(self, args):  # noqa: ANN001, ARG001
            return unknown(Reason.INTERNAL, "cannot tell")

        monkeypatch.setattr(EmuExecutor, "_screenshot", lost)
    return run_emulator_cli(items, {}, tmp_path / "runs", BUILD, {}, factory=lambda h, r, a: FakeHarness(),
                            resolve=lambda r, i: plan_of(), busy=lambda: None, lock_dir=tmp_path / "state", **kw)


def as_console_run(root: Path, name: str, sha: str) -> None:
    """Make a real emulator run folder readable by report mode as a console run: only ``route`` is edited, plus the sha file."""
    folder = root / name
    doc = json.loads((folder / "results.json").read_text())
    doc["route"] = "recipe"  # m-g: what a real recipe run writes
    (folder / "results.json").write_text(json.dumps(doc))
    _end_line(folder, {"unknown": 1})  # the real run's transcript end line counts the UNKNOWN call
    (folder / "recipe").mkdir(exist_ok=True)
    (folder / "recipe" / "recipe.sha256").write_text(f"{sha}  x.toml\n")


# ---- B1 ---------------------------------------------------------------------------------------------------------------
def test_b1_a_run_whose_step_ended_unknown_is_unknown_in_report_mode_exit_3_with_or_without_the_flag(tmp_path, monkeypatch):
    [real] = emulate(tmp_path, [pick("look")], monkeypatch)
    doc = json.loads((tmp_path / "runs" / real.run_private / "results.json").read_text())
    assert doc["verdict"] == "UNPROVEN" and "UNKNOWN" in {s["verdict"] for s in doc["steps"]}  # the shape the real runner writes
    as_console_run(tmp_path / "runs", real.run_private, _sha("testapp", "look"))
    got = report_runs([real.run_private], tmp_path / "runs", FakeLoader(ROWS))
    assert got[0].verdict is Verdict.UNKNOWN and got[0].step >= 0
    assert (code_of(got), code_of(got, allow=True)) == (3, 3)


def test_b1_an_unknown_step_beats_a_fail_and_a_missing_run_verdict(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    _run(root, "r1", verdict="FAIL", sha=_sha("testapp", "look"), steps=(("a", "FAILED"), ("b", "UNKNOWN")))
    _run(root, "r2", verdict=None, sha=_sha("testapp", "look"), steps=(("a", "UNKNOWN"),))
    got = report_runs(["r1", "r2"], root, FakeLoader(ROWS))
    assert [(o.verdict, o.step) for o in got] == [(Verdict.UNKNOWN, 1), (Verdict.UNKNOWN, 0)]


# ---- M1 ---------------------------------------------------------------------------------------------------------------
def test_m1_an_unknown_step_on_the_emulator_is_unknown_stops_the_batch_and_is_exit_3_even_with_the_flag(tmp_path, monkeypatch):
    first, second = emulate(tmp_path, [pick("one"), pick("two")], monkeypatch)
    assert first.verdict is Verdict.UNKNOWN and first.step >= 0
    assert (second.verdict, second.cause) == (Verdict.NOT_RUN, "stopped") and second.run_private == ""  # listed as not run
    assert (code_of([first, second]), code_of([first, second], allow=True)) == (3, 3)
    assert len(list((tmp_path / "runs").glob("emu-*"))) == 1  # the second recipe never started


def test_m1_the_emulator_report_does_not_say_latched(tmp_path, monkeypatch):
    outcomes = emulate(tmp_path, [pick("one")], monkeypatch)
    write_junit(tmp_path / "r.xml", outcomes, Scrub("", "", []), mode="emulator")
    text = (tmp_path / "r.xml").read_text()
    assert EMULATOR_UNKNOWN_TEXT in text and LATCHED_TEXT not in text


# ---- M2 ---------------------------------------------------------------------------------------------------------------
def test_m2_known_strings_replace_whole_tokens_only():
    scrub = Scrub("", "", ["look", "emulator", "boot"])
    assert scrub.text("see look-x and x_look and (look) but not lookup or bootleg") == "see [local]-x and x_[local] and ([local]) but not lookup or bootleg"
    repo = Outcome("testapp/look", "testapp/look", "repo", Verdict.NOT_RUN, reason="emulator_unavailable", cause="emulator",
                   run_public="emu-1765", skipped=("boot",))  # fmt: skip
    clean = scrub.outcome(repo)
    assert (clean.label, clean.reason, clean.cause, clean.run_public, clean.skipped) == ("testapp/look", "emulator_unavailable", "emulator",
                                                                                          "emu-1765", ("boot",))  # fmt: skip


def test_m2_a_local_recipe_named_like_a_repo_recipe_leaves_the_repo_row_alone():
    scrub = Scrub("", "", ["look", "emulator"])
    repo = Outcome("testapp/look", "testapp/look", "repo", Verdict.FAIL, reason="internal", detail=f"look at {ADDR}")
    assert scrub.outcome(repo).label == "testapp/look" and scrub.outcome(repo).detail == "[local] at [an address]"


# ---- m1 ---------------------------------------------------------------------------------------------------------------
def test_m1_minor_a_finished_recipe_is_kept_when_a_later_one_raises(tmp_path):
    calls: list[str] = []

    def factory(host, recipe, args):
        calls.append(recipe)
        if len(calls) > 1:  # the first recipe: reuses its probe; the second recipe's probe raises a bug
            raise KeyError("bug")
        return FakeHarness()

    kept: list[Outcome] = []
    with pytest.raises(KeyError):
        run_emulator_cli([pick("one"), pick("two")], {}, tmp_path / "runs", BUILD, {}, factory=factory, resolve=lambda r, i: plan_of(),
                         busy=lambda: None, lock_dir=tmp_path / "state", partial=kept)  # fmt: skip
    assert [o.key for o in kept] == ["app/one"]


def test_m1_minor_the_real_runner_is_given_the_tally_list(tmp_path, monkeypatch):
    def fake(selected, inputs, root, build, environ, *, partial, stop_on_fail, **_k):
        partial.append(Outcome("testapp/look", "testapp/look", "repo", Verdict.UNKNOWN, run_private="emu-1", run_public="emu-1"))
        raise ValueError("bug")

    monkeypatch.setattr("threeds_mcp.runcli.emu.run_emulator_cli", fake)
    world = Setup(tmp_path)
    world.deps = type(world.deps)(**{**world.deps.__dict__, "emulator": None})
    assert world.go(["testapp/look", "--emulator"]) == 3  # the UNKNOWN recorded before the bug wins over it (6)


# ---- m3, m4 -----------------------------------------------------------------------------------------------------------
def test_m3_two_character_local_names_are_known_and_whole_tokens_keep_longer_words():
    loader = FakeLoader([("qz", "nm", "state", "ok")])
    scrub = _build_scrub(loader, "")
    assert scrub.text("qz and nm but qzx") == "[local] and [local] but qzx"


def test_m4_scrub_regex_gaps():
    scrub = Scrub("", "", [])
    assert "10.9.8.7" not in scrub.text("addr_10.9.8.7")  # public-check: allow
    assert "aabbccddeeff" not in scrub.text("mac aabbccddeeff")
    assert scrub.text("at 10:00:00 sharp") == "at 10:00:00 sharp"
    assert scrub.text("fe80::1 here") == "[an address] here"


# ---- m5 ---------------------------------------------------------------------------------------------------------------
def test_m5_report_mode_refuses_an_emulator_run_with_exit_2(tmp_path, monkeypatch):
    [real] = emulate(tmp_path, [pick("look")], monkeypatch, unknown_step=False)
    with pytest.raises(ReportRefused) as err:
        report_runs([real.run_private], tmp_path / "runs", FakeLoader(ROWS))
    assert err.value.exit_code == 2 and "emulator run" in str(err.value)
    world = Setup(tmp_path)
    assert world.go([real.run_private, "--report"]) == 2


# ---- m6 ---------------------------------------------------------------------------------------------------------------
def test_m6_the_same_recipe_twice_pairs_by_occurrence_and_incomparable_pairs_are_counted(tmp_path):
    for name, p99 in (("a1", 20000), ("a2", 20000), ("b1", 20000), ("b2", 50000)):
        make_run(tmp_path, name, p99=p99)
    sha = {"testapp/look": "s" * 64}
    base = {"mode": "hardware", "recipes": [{"key": "testapp/look", "sha256": sha["testapp/look"], "run": r, "verdict": "PASS"} for r in ("a1", "a2")]}
    this = {"mode": "hardware", "recipes": [{"key": "testapp/look", "sha256": sha["testapp/look"], "run": r, "verdict": "PASS"} for r in ("b1", "b2")]}
    result = batch_module.compare(tmp_path, base, this)
    assert [(p["n"], p["run_base"], p["run_this"]) for p in result["pairs"]] == [(0, "a1", "b1"), (1, "a2", "b2")]
    assert result["unpaired"] == []
    this["recipes"][0]["run"] = "pruned-away"  # a baseline folder that is gone
    broken = batch_module.compare(tmp_path, base, this)
    assert sum("incomparable" in p for p in broken["pairs"]) == 1


# ---- m7 ---------------------------------------------------------------------------------------------------------------
def test_m7_an_unwritable_runs_folder_is_exit_4_not_6(tmp_path):
    (tmp_path / "runs").write_text("a file where the folder should be")
    outcomes = run_emulator_cli([pick("one"), pick("two")], {}, tmp_path / "runs", BUILD, {}, factory=lambda h, r, a: FakeHarness(),
                                resolve=lambda r, i: plan_of(), busy=lambda: None, lock_dir=tmp_path / "state")  # fmt: skip
    assert [(o.verdict, o.cause) for o in outcomes] == [(Verdict.NOT_RUN, "output"), (Verdict.NOT_RUN, "output")]
    assert code_of(outcomes) == 4


def test_m7_a_batch_index_that_cannot_be_written_is_exit_4(tmp_path, monkeypatch):
    def full(self, *a, **k):  # noqa: ANN001, ARG001
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(batch_module.BatchIndex, "write", full)
    assert Setup(tmp_path).go(["testapp/look", "--emulator", "--allow-unproven"]) == 4


# ---- m8, m9 -----------------------------------------------------------------------------------------------------------
def test_m8_a_glob_never_drops_an_ambiguous_recipe_in_silence():
    rows = [("mine", "one", "state", "ok"), ("mine", "dup", "state", "ambiguous"), ("mine", "dup", "repo", "ambiguous")]
    with pytest.raises(SelectError, match="ambiguous"):
        select(SelectLoader(rows), ["mine/*"])
    assert [s.label for s in select(SelectLoader(rows), ["mine/one"])] and True


def test_m9_a_zero_difference_count_is_not_a_difference():
    zero = Outcome("a/b", "a/b", "repo", Verdict.PASS, diff={"differences": 0})
    one = Outcome("a/b", "a/b", "repo", Verdict.PASS, diff={"differences": 1})
    assert (code_of([zero], diff=True), code_of([one], diff=True)) == (0, 1)


# ---- m10 --------------------------------------------------------------------------------------------------------------
def test_m10_reason_and_cause_are_closed_sets_and_free_text_goes_to_detail():
    scrub = Scrub("", "", [])
    free = Outcome("a/b", "a/b", "repo", Verdict.FAIL, reason=f"broke at {ADDR}", cause="odd words", detail=f"broke at {ADDR}")
    clean = scrub.outcome(free)
    assert (clean.reason, clean.cause, clean.detail) == ("", "", "broke at [an address]")
    local = Outcome("a/b", "local/ab12cd34", "local", Verdict.NOT_RUN, reason="internal", cause="no results", detail="secret words")
    kept = scrub.outcome(local)
    assert (kept.reason, kept.cause, kept.detail) == ("internal", "no results", "")


def test_m10_report_mode_reads_the_reason_code_from_the_step_record_and_keeps_the_why_as_detail(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    folder = _run(root, "r1", verdict="FAIL", sha=_sha("testapp", "fail"), why="expect_screen did not match", steps=(("a", "FAILED"),))
    (folder / "recipe" / "steps.jsonl").write_text(json.dumps({"index": 0, "id": "a", "class": "FAILED", "reason": "internal"}) + "\n")
    [got] = report_runs(["r1"], root, FakeLoader(ROWS))
    assert (got.reason, got.detail) == ("internal", "expect_screen did not match")


# ---- m13 --------------------------------------------------------------------------------------------------------------
def test_m13_an_unreadable_console_file_is_not_a_raw_traceback(tmp_path):
    def broken() -> str:
        raise PermissionError("console.toml")

    world = Setup(tmp_path)
    world.deps = type(world.deps)(**{**world.deps.__dict__, "host": broken})
    assert world.go(["testapp/look", "--emulator"]) == 5  # the run goes on without a host to scrub (unproven, no flag)
