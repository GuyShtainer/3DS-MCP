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


# ---- EVH-FIX (item mcp-348): the console half of n3ds_emu_vs_hw does not count its own outer call in its end line
import types  # noqa: E402

import pytest  # noqa: E402

from tests.recipe_rf_support import MINI  # noqa: E402
from tests.test_emu_bind_run import hw, make  # noqa: E402
from threeds_mcp.server.results import Reason, refused  # noqa: E402
from threeds_mcp.server.wiring import Wiring  # noqa: E402


async def _evh_console_run(tmp_path, monkeypatch, *, job_running: bool):
    """The real ``EmuBinding.hardware`` and a real ``RunStore`` reading the real ``Wiring.in_flight``; the gate counts the one outer call."""
    rig, binding = make(tmp_path, monkeypatch, text=MINI)
    store = RunStore(tmp_path / "state", FakeClock(), inflight=lambda: wiring.in_flight())
    wiring = Wiring(console=None, link=None)  # type: ignore[arg-type]
    gate = types.SimpleNamespace(in_flight=1, set_job_probe=lambda probe: None)  # the outer n3ds_emu_vs_hw call, as Gate.run counts it
    wiring.bind_gate(gate)
    wiring.emu_binding = binding
    if job_running:
        wiring.jobs.running = lambda: types.SimpleNamespace(job_id="j1")  # type: ignore[method-assign]
    rig.services.console.run = store
    rig.ring_result = lambda: refused(Reason.BAD_ARGUMENT, "no ring in this test")  # the ring step writes into the rig's fake folder: leave it out
    binding._runs_root = lambda: store.runs_root  # noqa: SLF001
    out = await hw(rig, binding)
    assert out.data.get("run"), out.text
    root = store.runs_root
    end = [json.loads(x) for x in (root / out.data["run"] / "transcript.jsonl").read_text().splitlines() if '"end"' in x][-1]
    return root, out.data["run"], end


@pytest.mark.anyio
async def test_evh_a_console_half_with_no_stray_job_reads_its_true_verdict_in_report_mode(tmp_path, monkeypatch):  # red without the outer-call discount
    root, name, end = await _evh_console_run(tmp_path, monkeypatch, job_running=False)
    assert end["summary"]["in_flight_at_end"] == 0
    got = report_runs([name], root, FakeLoader(ROWS))
    assert got[0].verdict is not Verdict.UNKNOWN and code_of(got) != 3


@pytest.mark.anyio
async def test_evh_b_a_stray_job_still_in_flight_reads_unknown_in_report_mode(tmp_path, monkeypatch):  # red when the discount is taken off the job too
    root, name, end = await _evh_console_run(tmp_path, monkeypatch, job_running=True)
    assert end["summary"]["in_flight_at_end"] == 1
    got = report_runs([name], root, FakeLoader(ROWS))
    assert got[0].verdict is Verdict.UNKNOWN and code_of(got) == 3
