"""B4 fix round 3: B1'' (a plain run closed with a call in flight or a live latch), m-h, m-i and m-j.

Every end line here is written by a real ``RunStore``, never by hand, so a renamed summary key fails a test (m-i).
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.fakes.clock import FakeClock
from tests.test_runcli_batch import make_run, outcome
from tests.test_runcli_cli import Setup
from tests.test_runcli_fixround import code_of
from tests.test_runcli_reportmode import ROWS, FakeLoader
from threeds_mcp.run import RunStore
from threeds_mcp.run.results import ResultsContext, write_results
from threeds_mcp.runcli import batch as batch_module
from threeds_mcp.runcli.codes import Verdict
from threeds_mcp.runcli.reportmode import report_runs


def _plain_run(root: Path, flying: list[int], *, end: str, latched: str | None = None, results: str | None = None,
               after=None) -> str:  # fmt: skip
    """A plain run (start, one console call, end) written by a real RunStore into ``root``; ``results.json`` is written as
    ``n3ds_run_end`` does. ``after`` runs once the run is closed (a call that was still running ends then)."""
    store = RunStore(root.parent, FakeClock(), inflight=lambda: flying[0])
    info = store.start("plain")
    store.record({"tool": "n3ds_press", "class": "OK"})
    done = store.end(end, "", latched=latched)  # type: ignore[arg-type]
    write_results(Path(done.folder), ResultsContext(), results or end)
    if after:
        after(store)
    return Path(done.folder).name


def _codes(got) -> tuple[int, int]:
    return code_of(got), code_of(got, allow=True)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "state" / "runs"
    root.mkdir(parents=True)
    return root


def test_b1pp_a_plain_run_ended_with_a_call_in_flight_that_then_ends_unknown_is_unknown_exit_3(tmp_path):
    root = _root(tmp_path)

    def late(store: RunStore) -> None:  # the call ends after the run closed: its line goes to _norun, the run is shut
        flying[0] = 0
        store.record({"tool": "n3ds_press", "class": "UNKNOWN", "latch": "link_unsettled"})
        store.note_latch("link_unsettled")

    flying = [1]
    name = _plain_run(root, flying, end="UNPROVEN", after=late)
    got = report_runs([name], root, FakeLoader(ROWS))
    assert (got[0].verdict, got[0].reason) == (Verdict.UNKNOWN, "latch_set")
    assert _codes(got) == (3, 3)


def test_b1pp_a_fail_run_ended_with_a_call_in_flight_is_unknown_exit_3(tmp_path):
    root = _root(tmp_path)
    name = _plain_run(root, [1], end="FAIL")
    assert _codes(report_runs([name], root, FakeLoader(ROWS))) == (3, 3)


def test_b1pp_a_fail_run_ended_with_a_live_latch_is_unknown_exit_3(tmp_path):
    root = _root(tmp_path)
    name = _plain_run(root, [0], end="FAIL", latched="link_unsettled")
    got = report_runs([name], root, FakeLoader(ROWS))
    assert got[0].verdict is Verdict.UNKNOWN and _codes(got) == (3, 3)


def test_b1pp_an_unproven_run_started_under_a_live_latch_is_unknown(tmp_path):
    root = _root(tmp_path)
    name = _plain_run(root, [0], end="UNPROVEN", latched="link_unsettled")
    assert _codes(report_runs([name], root, FakeLoader(ROWS))) == (3, 3)


def test_b1pp_a_clean_real_run_keeps_its_verdict(tmp_path):
    root = _root(tmp_path)
    name = _plain_run(root, [0], end="PASS")
    got = report_runs([name], root, FakeLoader(ROWS))
    assert got[0].verdict is Verdict.PASS and _codes(got) == (0, 0)


def test_b1pp_an_unreadable_in_flight_count_is_written_as_a_latch(tmp_path):
    root = _root(tmp_path)
    store = RunStore(root.parent, FakeClock(), inflight=lambda: 1 // 0)
    store.start("plain")
    store.record({"tool": "n3ds_press", "class": "OK"})
    done = store.end("UNPROVEN")
    write_results(Path(done.folder), ResultsContext(), "UNPROVEN")
    assert _codes(report_runs([Path(done.folder).name], root, FakeLoader(ROWS))) == (3, 3)


def test_mh_pass_only_when_results_and_the_end_line_both_say_pass(tmp_path):
    root = _root(tmp_path)
    a = _plain_run(root, [0], end="UNPROVEN", results="PASS")  # results.json says PASS, the signed end line UNPROVEN
    got = report_runs([a], root, FakeLoader(ROWS))
    assert got[0].verdict is Verdict.UNPROVEN


def test_mh_the_worse_of_the_two_wins(tmp_path):
    root = _root(tmp_path)
    store = RunStore(root.parent, FakeClock(), inflight=lambda: 0)
    store.start("plain")
    store.record({"tool": "n3ds_press", "class": "OK"})
    done = store.end("FAIL")
    write_results(Path(done.folder), ResultsContext(), "UNPROVEN")
    assert report_runs([Path(done.folder).name], root, FakeLoader(ROWS))[0].verdict is Verdict.FAIL


def test_mj_baseline_last_names_the_unreadable_batch_it_skipped(tmp_path, capsys):
    world = Setup(tmp_path)
    assert world.go(["testapp/look", "--emulator", "--allow-unproven"]) in (0, 5)
    half = world.root / "_batches" / "20261215T100001Z-emulator"
    half.mkdir(parents=True)
    (half / "batch.json").write_text('{"batch_id": "20261215T100001Z-emulator", "recipes": [')
    capsys.readouterr()
    world.go(["testapp/look", "--emulator", "--allow-unproven", "--baseline", "last"])
    out = capsys.readouterr().out
    assert "baseline: 20261215T100000Z-emulator" in out and "skipped unreadable batch 20261215T100001Z-emulator" in out


def test_mj_find_baseline_reports_the_skipped_ids(tmp_path):
    index = batch_module.BatchIndex(tmp_path)
    make_run(tmp_path, "a1")
    index.write("20261201T000000Z-hardware", "hardware", [outcome("testapp/look", "a1")], exit_code=0, recipe_sha={})
    half = tmp_path / "_batches" / "20261202T000000Z-hardware"
    half.mkdir(parents=True)
    (half / "batch.json").write_text("{")
    got = batch_module.find_baseline(index, "hardware", "20261203T000000Z-hardware", "last")
    assert got is not None and got[batch_module.SKIPPED_KEY] == ["20261202T000000Z-hardware"]
    assert json.dumps(got)


def _strip_new_keys(root: Path, name: str) -> None:
    """Make the run's end line look like one written before B1'' (no in_flight_at_end, no latch_at_end)."""
    path = root / name / "transcript.jsonl"
    lines = path.read_text().splitlines()
    end = json.loads(lines[-1])
    for key in ("in_flight_at_end", "latch_at_end"):
        end["summary"].pop(key, None)
    path.write_text("\n".join([*lines[:-1], json.dumps(end)]) + "\n")


def test_mk_a_legacy_unproven_end_line_without_the_new_keys_is_unknown(tmp_path):
    root = _root(tmp_path)
    name = _plain_run(root, [0], end="UNPROVEN")
    _strip_new_keys(root, name)
    got = report_runs([name], root, FakeLoader(ROWS))
    assert got[0].verdict is Verdict.UNKNOWN and _codes(got) == (3, 3)


def test_mk_a_legacy_pass_end_line_without_the_new_keys_still_passes(tmp_path):
    root = _root(tmp_path)
    name = _plain_run(root, [0], end="PASS")
    _strip_new_keys(root, name)
    assert report_runs([name], root, FakeLoader(ROWS))[0].verdict is Verdict.PASS
