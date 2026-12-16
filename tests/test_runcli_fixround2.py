"""B4-FIX2 (item mcp-345): the re-check's blocker B1' and minors m-a to m-d, each pinned by a test that fails without its fix."""

from __future__ import annotations

import json

from tests.test_emu_vs_hw import FakeHarness, plan_of
from tests.test_runcli_batch import make_run, outcome
from tests.test_runcli_cli import Setup
from tests.test_runcli_emu import BUILD, pick
from tests.test_runcli_fixround import code_of
from tests.test_runcli_reportmode import ROWS, FakeLoader, _end_line, _run, _sha
from threeds_mcp.runcli import batch as batch_module
from threeds_mcp.runcli.codes import Outcome, Verdict
from threeds_mcp.runcli.emu import run_emulator_cli
from threeds_mcp.runcli.report import write_markdown
from threeds_mcp.runcli.reportmode import report_runs
from threeds_mcp.runcli.scrub import Scrub

SHA = _sha("testapp", "look")


def _codes(got: list[Outcome]) -> tuple[int, int]:
    return code_of(got), code_of(got, allow=True)


# ---- B1' --------------------------------------------------------------------------------------------------------------
def test_b1p_a_call_outside_the_recipe_that_ended_unknown_is_unknown_exit_3(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    _run(root, "r1", verdict="UNPROVEN", sha=SHA, steps=(("a", "OK"), ("b", "OK")), end={"unknown": 1})  # steps all OK
    got = report_runs(["r1"], root, FakeLoader(ROWS))
    assert (got[0].verdict, got[0].step, got[0].reason) == (Verdict.UNKNOWN, -1, "latch_set")
    assert _codes(got) == (3, 3)


def test_b1p_a_gate_latch_with_no_unknown_row_is_unknown_even_in_a_fail_run(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    _run(root, "r1", verdict="FAIL", sha=SHA, steps=(("a", "FAILED"),), end={"first_latch": "link_unsettled"})
    _run(root, "r2", verdict="UNPROVEN", sha=SHA, steps=(("a", "OK"),), end={"latch_history": ["link_unsettled"]})
    got = report_runs(["r1", "r2"], root, FakeLoader(ROWS))
    assert [o.verdict for o in got] == [Verdict.UNKNOWN, Verdict.UNKNOWN]
    assert _codes(got[:1]) == (3, 3)  # UNKNOWN beats the FAIL


def test_b1p_a_plain_run_start_run_end_folder_with_a_latch_is_unknown(tmp_path):
    from pathlib import Path  # noqa: PLC0415

    from tests.fakes.clock import FakeClock  # noqa: PLC0415
    from threeds_mcp.run import RunStore  # noqa: PLC0415
    from threeds_mcp.run.results import ResultsContext, write_results  # noqa: PLC0415

    root = tmp_path / "state" / "runs"
    root.mkdir(parents=True)
    store = RunStore(root.parent, FakeClock(), inflight=lambda: 0)  # m-i: the end line is the real store's, not hand-written
    store.start("plain")
    store.record({"tool": "n3ds_press", "class": "UNKNOWN"})
    done = store.end("UNPROVEN")
    write_results(Path(done.folder), ResultsContext(), "UNPROVEN")
    got = report_runs([Path(done.folder).name], root, FakeLoader(ROWS))
    assert got[0].verdict is Verdict.UNKNOWN and got[0].label.startswith("local/")
    assert _codes(got) == (3, 3)


def test_b1p_a_missing_or_unreadable_end_line_is_not_run_never_a_pass(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    _run(root, "none", verdict="PASS", sha=SHA, steps=(("a", "OK"),), end=False)  # no transcript at all
    _run(root, "cut", verdict="PASS", sha=SHA, steps=(("a", "OK"),))
    (root / "cut" / "transcript.jsonl").write_text('{"event": "start"}\n{"event": "end", "sum')  # cut off mid-line
    _run(root, "open", verdict="PASS", sha=SHA, steps=(("a", "OK"),))
    (root / "open" / "transcript.jsonl").write_text('{"event": "start"}\n')  # still open: no end line
    got = report_runs(["none", "cut", "open"], root, FakeLoader(ROWS))
    assert [(o.verdict, o.cause) for o in got] == [(Verdict.NOT_RUN, "no results")] * 3


def test_b1p_a_clean_end_line_keeps_a_pass(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    _run(root, "r1", verdict="PASS", sha=SHA, steps=(("a", "OK"),))
    assert report_runs(["r1"], root, FakeLoader(ROWS))[0].verdict is Verdict.PASS


# ---- m-a --------------------------------------------------------------------------------------------------------------
def test_ma_the_probe_is_closed_when_the_runs_folder_cannot_be_made(tmp_path):
    (tmp_path / "runs").write_text("a file where the folder should be")
    made: list[FakeHarness] = []

    def factory(host, recipe, args):
        harness = FakeHarness()
        made.append(harness)
        return harness

    run_emulator_cli([pick("one")], {}, tmp_path / "runs", BUILD, {}, factory=factory, resolve=lambda r, i: plan_of(),
                     busy=lambda: None, lock_dir=tmp_path / "state")  # fmt: skip
    assert len(made) == 1 and made[0].closed


# ---- m-b --------------------------------------------------------------------------------------------------------------
def test_mb_the_batch_id_and_the_catalog_line_are_not_scrubbed_as_local_names(tmp_path):
    scrub = Scrub("", "", ["emulator", "catalog", "full"])
    write_markdown(tmp_path / "r.md", [], scrub, mode="emulator", batch_id="20261216T120000Z-emulator", exit_code=0,
                   catalog="planned against: full (estimate)")  # fmt: skip
    text = (tmp_path / "r.md").read_text()
    assert "- batch: 20261216T120000Z-emulator" in text and "Catalog: planned against: full (estimate)" in text


# ---- m-c --------------------------------------------------------------------------------------------------------------
def test_mc_the_host_is_scrubbed_also_when_known_is_false():
    scrub = Scrub("my3ds", "cid77", ["look"])
    assert scrub.text("20261216-my3ds look cid77", known=False) == "20261216-[an address] look [the console]"
    assert scrub.text("20261216-my3ds look") == "20261216-[an address] [local]"


# ---- m-d --------------------------------------------------------------------------------------------------------------
def test_md_the_index_is_rewritten_when_the_report_step_changes_the_code(tmp_path):
    world = Setup(tmp_path)
    (tmp_path / "blocker").write_text("a file")
    bad = tmp_path / "blocker" / "r.xml"  # the report path cannot be made
    assert world.go(["testapp/look", "--emulator", "--allow-unproven", "--junit", str(bad)]) == 4
    index = batch_module.BatchIndex(world.root)
    [bid] = index.ids()
    assert index.read(bid)["exit_code"] == 4


def test_md_a_half_written_index_is_skipped_by_baseline_last(tmp_path):
    index = batch_module.BatchIndex(tmp_path)
    make_run(tmp_path, "a1")
    index.write("20261201T000000Z-hardware", "hardware", [outcome("testapp/look", "a1")], exit_code=0, recipe_sha={})
    half = tmp_path / "_batches" / "20261202T000000Z-hardware"
    half.mkdir(parents=True)
    (half / "batch.json").write_text('{"batch_id": "20261202T000000Z-hardware", "recipes": [')  # cut off by a full disk
    got = batch_module.find_baseline(index, "hardware", "20261203T000000Z-hardware", "last")
    assert got is not None and got["batch_id"] == "20261201T000000Z-hardware"
    only = tmp_path / "other"
    only.mkdir()
    lone = batch_module.BatchIndex(only)
    (only / "_batches" / "20261202T000000Z-hardware").mkdir(parents=True)
    (only / "_batches" / "20261202T000000Z-hardware" / "batch.json").write_text("{")
    assert batch_module.find_baseline(lone, "hardware", "20261203T000000Z-hardware", "last") is None


def test_md_rewrite_leaves_no_temp_file_and_keeps_the_index_readable(tmp_path):
    index = batch_module.BatchIndex(tmp_path)
    index.write("20261201T000000Z-hardware", "hardware", [], exit_code=0, recipe_sha={})
    index.rewrite("20261201T000000Z-hardware", 4)
    folder = tmp_path / "_batches" / "20261201T000000Z-hardware"
    assert sorted(p.name for p in folder.iterdir()) == ["batch.json"]
    assert json.loads((folder / "batch.json").read_text())["exit_code"] == 4

