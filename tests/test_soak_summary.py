"""K23 (A6): ``n3ds_soak_summary`` and the pass entry it reads. A LOCAL tool: it reads ``recipe/soak-passes.jsonl`` of a run folder and
writes ``recipe/soak-summary.json``; nothing goes to a console."""

from __future__ import annotations

import hashlib
import json
import types
from pathlib import Path
from typing import Any

import pytest

from threeds_mcp.appprobe.service import HIST_LABELS
from threeds_mcp.recipes import soak
from threeds_mcp.recipes.soak import HIST_ORDER, build_soak_tools, soak_pass_entry, soak_summary, summarise
from threeds_mcp.server.groups import TOOL_GROUP, Group
from threeds_mcp.server.results import Reason, ResultClass
from threeds_mcp.server.spec import Kind

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def rec(do: str, data: dict[str, Any], cls: ResultClass = ResultClass.OK, sid: str = "r0") -> Any:
    return types.SimpleNamespace(id=sid, do=do, cls=cls, data=data)


def entry(k: int, t: float, heap: int, hist: list[int], pct: int, late: bool = False, hung: bool = False, of: int = 5) -> dict[str, Any]:
    return {"pass": k, "of": of, "late": late, "t_s": t, "steps": [],
            "probe": {"hist": hist, "heap_high_water": heap, "frames": sum(hist)},
            "battery": {"pct": pct, "charging": False}, "hang": {"hung": hung, "source": "catch"}}  # fmt: skip


def put(tmp_path: Path, entries: list[dict[str, Any]], run: str = "run-1") -> Path:
    folder = tmp_path / run / "recipe"
    folder.mkdir(parents=True)
    (folder / "soak-passes.jsonl").write_text("".join(json.dumps(e) + "\n" for e in entries))
    return folder


def test_the_histogram_order_is_the_probes():
    assert HIST_ORDER == HIST_LABELS


def test_5_passes_with_a_growing_heap_give_the_slope_and_the_one_late_pass(tmp_path):
    hist = [0] * 7
    rows = []
    for k in range(5):
        hist = [hist[0] + 50, hist[1] + 5, *hist[2:]]
        rows.append(entry(k, 90.0 * k, 1_000_000 + 4096 * k, list(hist), 100 - k, late=(k == 3)))
    folder = put(tmp_path, rows)
    res = soak_summary(tmp_path, "run-1")
    assert res.cls is ResultClass.OK
    doc = json.loads((folder / "soak-summary.json").read_text())
    assert doc["heap"]["slope_per_10min"] == pytest.approx(4096 / 90 * 600, abs=0.2)
    assert doc["heap"]["first"] == 1_000_000 and doc["heap"]["last"] == 1_016_384
    assert doc["late"] == [3] and doc["passes"] == 5 and doc["missed"] == 0
    assert doc["battery"] == {"first_pct": 100, "last_pct": 96, "drop_pct": 4}
    assert doc["frames"]["worst_p99_us"] == 17_500 and len(doc["frames"]["per_pass"]) == 5
    assert res.data["late"] == 1 and res.data["heap_slope_per_10min"] == doc["heap"]["slope_per_10min"]
    assert res.data["sha256"] == hashlib.sha256((folder / "soak-summary.json").read_bytes()).hexdigest()


def test_per_pass_percentiles_come_from_the_change_in_the_bins_and_a_restart_resets_them():
    rows = [entry(0, 0.0, 1, [100, 0, 0, 0, 0, 0, 0], 90), entry(1, 90.0, 1, [100, 0, 0, 0, 0, 0, 10], 90),
            entry(2, 180.0, 1, [5, 0, 0, 0, 0, 0, 0], 90)]  # pass 2: counters went down, the app restarted
    doc = summarise(rows, "r")
    per = {f["pass"]: f for f in doc["frames"]["per_pass"]}
    assert per[0]["p99_us"] == 15_000 and per[1]["frames"] == 10 and per[1]["p50_us"] == 50_000
    assert per[2]["frames"] == 5 and per[2]["p99_us"] == 15_000
    assert doc["frames"]["worst_p99_us"] == 50_000


def test_hangs_and_missed_passes_are_counted():
    rows = [entry(0, 0.0, 5, [1] * 7, 80), entry(1, 90.0, 5, [2] * 7, 79, hung=True), entry(2, 180.0, 5, [3] * 7, 78)]
    doc = summarise(rows, "r")
    assert doc["hang"] == {"checks": 3, "hung_passes": [1], "not_checked": []} and doc["missed"] == 2 and doc["of"] == 5
    assert doc["interrupt_waits"] == []


def test_a_one_point_heap_has_no_slope_and_no_probe_data_is_none():
    doc = summarise([{"pass": 0, "of": 1, "late": False, "t_s": 0.0, "steps": []}], "r")
    assert doc["heap"]["slope_per_10min"] is None and doc["frames"]["worst_p99_us"] is None and doc["battery"]["drop_pct"] is None


def test_the_entry_reads_probe_hang_battery_and_screenshot_data(tmp_path):
    shot = tmp_path / "top-1.png"
    shot.write_bytes(b"png")
    records = [
        rec("preflight", {"battery_pct": 71, "charging": False}),
        rec("expect_probe", {"frames": 600, "frame_us_max": 20_000, "hist_ms": {"<15": 590, "<17.5": 10}, "counters": {"heap_high_water": 123, "ndsp_dry": 2}, "mem_free": [99, 98, 97]}),
        rec("hang", {"hung": False, "source": "catch"}),
        rec("screenshot", {"paths": {"top": str(shot)}}),
    ]
    e = soak_pass_entry(3, True, 271.04, records, 40, tmp_path)
    assert (e["pass"], e["of"], e["late"], e["t_s"]) == (3, 40, True, 271.0)
    assert e["battery"] == {"pct": 71, "charging": False} and e["hang"]["hung"] is False
    assert e["probe"]["hist"] == [590, 10, 0, 0, 0, 0, 0] and e["probe"]["heap_high_water"] == 123 and e["probe"]["ndsp_dry"] == 2
    assert e["shots"] == [{"name": "top-1.png", "sha256": hashlib.sha256(b"png").hexdigest()}]
    json.dumps(e)


def test_a_bad_value_is_none_not_a_crash():
    e = soak_pass_entry(0, False, 0.0, [rec("expect_probe", {"frames": True, "hist_ms": {"<15": -1}}), rec("preflight", {"battery_pct": "x"})])
    assert "probe" not in e and e["battery"]["pct"] is None


@pytest.mark.parametrize("name", ["", "..", "../x", ".hidden", "_x", "a/b", "nope"])
def test_an_unknown_or_unsafe_run_name_is_refused(tmp_path, name):
    (tmp_path / "run-1").mkdir()
    res = soak_summary(tmp_path, name)
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.BAD_ARGUMENT


def test_a_run_without_passes_is_refused_and_a_broken_file_fails(tmp_path):
    (tmp_path / "run-1").mkdir()
    assert soak_summary(tmp_path, "run-1").reason is Reason.BAD_ARGUMENT
    put(tmp_path, [], run="run-2")
    (tmp_path / "run-2" / "recipe" / "soak-passes.jsonl").write_text("not json\n")
    res = soak_summary(tmp_path, "run-2")
    assert res.cls is ResultClass.FAILED and res.reason is Reason.INTERNAL
    put(tmp_path, [], run="run-3")
    (tmp_path / "run-3" / "recipe" / "soak-passes.jsonl").write_text("[1]\n")
    assert soak_summary(tmp_path, "run-3").cls is ResultClass.FAILED


def test_a_passes_file_that_is_a_link_is_refused(tmp_path):
    folder = put(tmp_path, [entry(0, 0.0, 1, [1] * 7, 50)])
    (folder / "real.jsonl").write_text((folder / "soak-passes.jsonl").read_text())
    (folder / "soak-passes.jsonl").unlink()
    (folder / "soak-passes.jsonl").symlink_to(folder / "real.jsonl")
    assert soak_summary(tmp_path, "run-1").cls is ResultClass.REFUSED


def test_the_summary_file_is_private_and_a_second_run_overwrites_it(tmp_path):
    folder = put(tmp_path, [entry(0, 0.0, 1, [1] * 7, 50)])
    assert soak_summary(tmp_path, "run-1").cls is ResultClass.OK
    assert (folder / "soak-summary.json").stat().st_mode & 0o777 == 0o600
    assert soak_summary(tmp_path, "run-1").cls is ResultClass.OK


async def test_the_tool_is_local_group_all_and_runs_off_the_loop(tmp_path):
    (spec,) = build_soak_tools(lambda: tmp_path)
    assert spec.name == "n3ds_soak_summary" and spec.kind is Kind.LOCAL and spec.read_only is False
    assert TOOL_GROUP["n3ds_soak_summary"] is Group.ALL
    put(tmp_path, [entry(0, 0.0, 1, [1] * 7, 50)])
    res = await spec.fn(run="run-1")
    assert res.cls is ResultClass.OK and "soak summary: 1 passes" in res.text


async def test_a_runs_root_that_raises_is_failed_internal():
    def boom() -> Path:
        raise RuntimeError("x")

    (spec,) = build_soak_tools(boom)
    res = await spec.fn(run="run-1")
    assert res.cls is ResultClass.FAILED and res.reason is Reason.INTERNAL


def test_the_module_names_no_console_or_app():
    text = Path(soak.__file__).read_text().lower()
    assert "title_id" not in text and "ssid" not in text


def test_the_real_reply_shapes_mem_free_is_three_numbers_and_paths_is_a_dict(tmp_path):
    """Review S2, S3: the probe's ``mem_free`` is (application, system, base) and the screenshot's ``paths`` is ``{screen: path}``."""
    folder = tmp_path / "run-1"
    shots = folder / "screens"
    shots.mkdir(parents=True)
    top = shots / "shot-1_top.png"
    top.write_bytes(b"top")
    (shots / "shot-1_bottom.png").write_bytes(b"bottom")
    bare = tmp_path / "top"  # a bare key must never be opened as a file, even when one of that name exists
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"secret")
    records = [
        rec("expect_probe", {"frames": 60, "hist_ms": {"<15": 60}, "mem_free": [1_000_000, 2_000_000, 3_000_000], "heap_high_water": 5}),
        rec("screenshot", {"paths": {"top": str(top), "bottom": str(shots / "shot-1_bottom.png")}}),
    ]
    e = soak_pass_entry(0, False, 0.0, records, 5, folder)
    assert e["probe"]["mem_free"] == [1_000_000, 2_000_000, 3_000_000]
    assert e["shots"] == [{"name": "shot-1_top.png", "sha256": hashlib.sha256(b"top").hexdigest()},
                          {"name": "shot-1_bottom.png", "sha256": hashlib.sha256(b"bottom").hexdigest()}]  # fmt: skip
    bare.write_bytes(b"x")
    other = soak_pass_entry(0, False, 0.0, [rec("screenshot", {"paths": {"top": "top", "x": str(outside), "y": "../outside.png"}})], 5, folder)
    assert [s["sha256"] for s in other["shots"]] == ["", "", ""]  # relative, outside the run folder and traversing paths are never read
    assert soak_pass_entry(0, False, 0.0, [rec("screenshot", {"paths": {"top": str(top)}})], 5)["shots"][0]["sha256"] == ""  # no folder: no read
    json.dumps(e)


def test_a_refused_or_unknown_hang_is_named_and_not_counted_as_a_check(tmp_path):
    """Review S5: a hang step that is not OK with a bool verdict is not a clean check; the summary and its reply name the pass."""
    rows = []
    for k, (hung, cls) in enumerate([(False, "OK"), (None, "REFUSED"), (None, "UNKNOWN"), (True, "OK")]):
        row = entry(k, 90.0 * k, 1_000_000, [10 * (k + 1)] + [0] * 6, 90)
        row["hang"] = {"hung": hung, "source": "catch", "class": cls}
        rows.append(row)
    put(tmp_path, rows)
    res = soak_summary(tmp_path, "run-1")
    doc = json.loads((tmp_path / "run-1" / "recipe" / "soak-summary.json").read_text())
    assert doc["hang"] == {"checks": 2, "hung_passes": [3], "not_checked": [{"pass": 1, "class": "REFUSED"}, {"pass": 2, "class": "UNKNOWN"}]}
    assert "REFUSED" in res.text and "UNKNOWN" in res.text and res.data["hang_not_checked"] == doc["hang"]["not_checked"]


def test_the_entry_records_the_class_of_the_hang_step():
    refused_hang = types.SimpleNamespace(id="h", do="hang", cls=ResultClass.REFUSED, data={})
    assert soak_pass_entry(2, False, 0.0, [refused_hang])["hang"] == {"hung": None, "source": "", "class": "REFUSED"}


def test_a_pass_that_waited_by_interrupt_is_marked_and_a_running_read_is_not():
    """K22-STEP (A6): the pass records ``interrupt_wait`` from its wait_global reply's ``read_mode``; the summary lists those passes."""
    recs = [
        [types.SimpleNamespace(id="w", do="wait_global", cls=ResultClass.OK, data={"read_mode": "interrupt", "polls": 3})],
        [types.SimpleNamespace(id="w", do="wait_global", cls=ResultClass.OK, data={"read_mode": "running", "polls": 3})],
        [types.SimpleNamespace(id="w", do="wait_global", cls=ResultClass.FAILED, data={"polls": 2})],
        [types.SimpleNamespace(id="w", do="wait_global", cls=ResultClass.FAILED, data={"read_mode": "interrupt", "polls": 9})],
    ]
    rows = [soak_pass_entry(k, False, 90.0 * k, r, 4) for k, r in enumerate(recs)]
    assert [bool(e.get("interrupt_wait")) for e in rows] == [True, False, True, True]
    assert summarise(rows, "r")["interrupt_waits"] == [0, 2, 3]


def test_a_failed_wait_without_a_read_mode_still_marks_the_pass_and_a_refused_one_does_not():
    """K22-STEP N1: catch_stopped, catch_lost and gdb_unavailable replies carry no ``read_mode`` but came after halting polls."""
    def one(cls: ResultClass, data: dict) -> dict:
        return soak_pass_entry(0, False, 0.0, [types.SimpleNamespace(id="w", do="wait_global", cls=cls, data=data)], 1)

    for reason in ("catch_stopped", "catch_lost", "gdb_unavailable"):
        assert one(ResultClass.FAILED, {"reason": reason}).get("interrupt_wait") is True, reason
    assert "interrupt_wait" not in one(ResultClass.REFUSED, {"reason": "bad_argument"})
    assert "interrupt_wait" not in one(ResultClass.FAILED, {"read_mode": "running", "reason": "wait_timeout"})
