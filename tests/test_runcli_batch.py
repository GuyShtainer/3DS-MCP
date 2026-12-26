"""``threeds_mcp.runcli.batch`` (B4 plan sections 2.7, 2.8; tests T13, T15): the private batch index and the K8 comparison."""

from __future__ import annotations

import json
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from threeds_mcp.run.diff import DiffError, run_folder
from threeds_mcp.runcli.batch import BATCHES_DIR, BatchError, BatchIndex, compare, find_baseline
from threeds_mcp.runcli.codes import Outcome, Verdict


def make_run(root: Path, name: str, *, p99: int = 20000, steps: tuple[dict, ...] = (), tags: tuple[str, ...] = ()) -> str:
    folder = root / name
    folder.mkdir(parents=True)
    doc = {
        "schema": 1, "server_version": "0.0.1", "build_id": "b1", "route": "hardware", "tags": list(tags),
        "steps": list(steps), "shots": [],
        "counters": {"frame_p50_us": 17500, "frame_p99_us": p99, "frame_max_us": 30000, "spans": {"draw": 0.4},
                     "mem_free": None, "log_errors": 0, "by_bin": True},
    }  # fmt: skip
    (folder / "results.json").write_text(json.dumps(doc))
    return name


def outcome(key: str, run: str, verdict: Verdict = Verdict.PASS, skipped: tuple[str, ...] = ()) -> Outcome:
    return Outcome(key=key, label=key, source="repo", verdict=verdict, run_private=run, skipped=skipped)


def write(index: BatchIndex, batch_id: str, mode: str, outcomes: list[Outcome], shas: dict[str, str]) -> None:
    index.write(batch_id, mode, outcomes, exit_code=0, recipe_sha=shas)


def test_the_index_is_private_and_reads_back(tmp_path: Path) -> None:
    index = BatchIndex(tmp_path)
    when = datetime(2026, 12, 15, 10, 30, 5, tzinfo=UTC)
    batch_id = index.new_id("emulator", when)
    assert batch_id == "20261215T103005Z-emulator"
    path = index.write(batch_id, "emulator", [outcome("testapp/look", "r1", skipped=("s1",))], exit_code=0,
                       recipe_sha={"testapp/look": "aa"}, build_id="b1")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path == tmp_path / "_batches" / batch_id / "batch.json"
    doc = index.read(batch_id)
    assert doc["mode"] == "emulator" and doc["exit_code"] == 0 and doc["build_id"] == "b1"
    assert doc["recipes"] == [{"key": "testapp/look", "sha256": "aa", "source": "repo", "run": "r1", "verdict": "PASS",
                               "reason": "", "skipped": ["s1"], "unaccepted": False}]
    assert index.ids() == [batch_id]
    with pytest.raises(BatchError):
        index.write(batch_id, "emulator", [], exit_code=0, recipe_sha={})  # never overwrites


def test_a_batch_name_cannot_leave_the_index(tmp_path: Path) -> None:
    index = BatchIndex(tmp_path)
    for bad in ("../x", "a/b", ".hidden", "", "x" * 200):
        with pytest.raises(BatchError):
            index.read(bad)


def test_t15_baseline_last_is_the_newest_earlier_batch_of_the_same_mode(tmp_path: Path) -> None:
    index = BatchIndex(tmp_path)
    for batch_id, mode in (("20261201T000000Z-emulator", "emulator"), ("20261202T000000Z-hardware", "hardware"),
                           ("20261203T000000Z-emulator", "emulator"), ("20261205T000000Z-emulator", "emulator")):
        write(index, batch_id, mode, [], {})
    assert find_baseline(index, "emulator", "20261204T000000Z-emulator", "last")["batch_id"] == "20261203T000000Z-emulator"
    assert find_baseline(index, "emulator", "20261201T000000Z-emulator", "last") is None  # nothing earlier: "no baseline"
    # report pairs with hardware
    assert find_baseline(index, "report", "20261210T000000Z-report", "last")["batch_id"] == "20261202T000000Z-hardware"


def test_t15_emulator_against_hardware_is_refused(tmp_path: Path) -> None:
    index = BatchIndex(tmp_path)
    write(index, "20261202T000000Z-hardware", "hardware", [], {})
    write(index, "20261203T000000Z-emulator", "emulator", [], {})
    with pytest.raises(BatchError, match="n3ds_emu_vs_hw"):
        find_baseline(index, "emulator", "20261204T000000Z-emulator", "20261202T000000Z-hardware")
    with pytest.raises(BatchError, match="n3ds_emu_vs_hw"):
        find_baseline(index, "hardware", "20261204T000000Z-hardware", "20261203T000000Z-emulator")
    assert find_baseline(index, "report", "20261204T000000Z-report", "20261202T000000Z-hardware")["mode"] == "hardware"
    with pytest.raises(BatchError):
        find_baseline(index, "emulator", "20261204T000000Z-emulator", "20261299T000000Z-emulator")  # unknown batch


def test_t15_pairs_are_made_by_key_and_sha_never_by_position(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    index = BatchIndex(runs)
    for name in ("a1", "b1", "a2", "b2", "c2"):
        make_run(runs, name)
    write(index, "20261201T000000Z-hardware", "hardware", [outcome("x/one", "a1"), outcome("x/two", "b1")], {"x/one": "s1", "x/two": "s2"})
    # reversed order; x/two changed its recipe (sha), x/three is new
    write(index, "20261202T000000Z-hardware", "hardware", [outcome("x/two", "b2"), outcome("x/one", "a2"), outcome("x/three", "c2")],
          {"x/two": "s2-new", "x/one": "s1", "x/three": "s3"})
    result = compare(runs, index.read("20261201T000000Z-hardware"), index.read("20261202T000000Z-hardware"))
    assert [p["key"] for p in result["pairs"]] == ["x/one"]
    assert result["pairs"][0]["run_base"] == "a1" and result["pairs"][0]["run_this"] == "a2"
    assert sorted((u["key"], u["side"]) for u in result["unpaired"]) == [("x/three", "this"), ("x/two", "base"), ("x/two", "this")]


def test_t15_run_folder_refuses_the_batches_folder(tmp_path: Path) -> None:
    BatchIndex(tmp_path).write("20261201T000000Z-hardware", "hardware", [], exit_code=0, recipe_sha={})
    with pytest.raises(DiffError):
        run_folder(tmp_path, BATCHES_DIR)


def _pair(tmp_path: Path, mode: str, p99_this: int, skipped: tuple[str, ...]) -> dict:
    runs = tmp_path / "runs"
    index = BatchIndex(runs)
    make_run(runs, "old", steps=({"name": "s1", "verdict": "PASS"},))
    make_run(runs, "new", p99=p99_this, steps=({"name": "s1", "verdict": "SKIPPED"},), tags=("emulator",))
    write(index, f"20261201T000000Z-{mode}", mode, [outcome("x/one", "old", skipped=skipped)], {"x/one": "s"})
    write(index, f"20261202T000000Z-{mode}", mode, [outcome("x/one", "new", skipped=skipped)], {"x/one": "s"})
    return compare(runs, index.read(f"20261201T000000Z-{mode}"), index.read(f"20261202T000000Z-{mode}"))


def test_t13_emulator_timing_is_not_judged_and_skipped_steps_are_listed_apart(tmp_path: Path) -> None:
    result = _pair(tmp_path, "emulator", 45000, ("s1",))
    pair = result["pairs"][0]
    assert pair["timing_not_judged"] and all("not judged" in t["note"] for t in pair["timing_not_judged"])
    assert [s["step"] for s in pair["skipped_on_emulator"]] == ["s1"]
    assert pair["differences"]["steps"] == []  # the skipped step's verdict change is not a difference
    assert result["differences"] == 0


def test_hardware_timing_is_a_difference(tmp_path: Path) -> None:
    result = _pair(tmp_path, "hardware", 45000, ())
    pair = result["pairs"][0]
    assert any(c["counter"] == "frame_p99_us" for c in pair["counters_past"])
    assert result["differences"] >= 1
