"""K8: ``results.json`` at run end and ``n3ds_run_diff`` on stored fake runs (KIT-PLAN §2.K8)."""

from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace

import anyio

from tests.fakes.clock import FakeClock
from threeds_mcp.appprobe.abi import Counters, Span
from threeds_mcp.run import RunStore
from threeds_mcp.run.diff import build_diff_tools
from threeds_mcp.run.results import ResultsContext, percentile_by_bin, read_results
from threeds_mcp.run.tools import build_run_tools
from threeds_mcp.screens.image import Pixels, encode_png
from threeds_mcp.server.facade import GuardStatus
from threeds_mcp.server.results import Reason, ResultClass

W, H = 64, 48


def png(fn) -> bytes:
    rgb = bytearray()
    for y in range(H):
        for x in range(W):
            rgb += bytes(fn(x, y))
    return encode_png(Pixels(W, H, bytes(rgb)))


def still(x: int, y: int):
    return (min(255, x * 4), min(255, y * 5), 90)


def make_run(root: Path, name: str, *, shot: bytes | None = None, p99: int = 20000, tags=(), steps=(), schema: int = 1, build="b1") -> str:
    folder = root / name
    folder.mkdir(parents=True)
    shots = []
    if shot is not None:
        (folder / "boot.png").write_bytes(shot)
        import hashlib

        shots = [{"name": "boot", "path": "boot.png", "sha256": hashlib.sha256(shot).hexdigest()}]
    doc = {
        "schema": schema, "server_version": "0.0.1", "build_id": build, "route": "hardware", "tags": list(tags),
        "steps": list(steps), "shots": shots,
        "counters": {"frame_p50_us": 17500, "frame_p99_us": p99, "frame_max_us": 30000, "spans": {"draw": 0.4},
                     "mem_free": None, "log_errors": 0, "by_bin": True},
    }  # fmt: skip
    (folder / "results.json").write_text(json.dumps(doc))
    return name


def diff(root: Path, a: str, b: str, **kw):
    spec = build_diff_tools(lambda: root, lambda: None)[0]
    return anyio.run(lambda: spec.fn(a, b, **kw))


def test_the_same_build_twice_shows_no_change(tmp_path):
    shot = png(still)
    a, b = make_run(tmp_path, "a", shot=shot), make_run(tmp_path, "b", shot=shot)
    res = diff(tmp_path, a, b)
    assert res.cls is ResultClass.OK and res.text.startswith("no difference")
    assert not (res.data["verdicts_changed"] or res.data["counters_past"] or res.data["shots_past_noise"])
    assert res.data["tags_changed"] == {"added": [], "removed": []}


def test_a_slower_build_flags_frame_p99_at_ten_percent_and_not_at_nine(tmp_path):
    a = make_run(tmp_path, "a", p99=20000)
    ten = make_run(tmp_path, "ten", p99=22000)
    nine = make_run(tmp_path, "nine", p99=21800)
    flagged = diff(tmp_path, a, ten).data["counters_past"]
    assert [c["counter"] for c in flagged] == ["frame_p99_us"] and flagged[0]["change_pct"] == 10.0
    assert diff(tmp_path, a, nine).data["counters_past"] == []
    assert diff(tmp_path, a, nine, frame_pct=9.0).data["counters_past"][0]["counter"] == "frame_p99_us"


def test_a_changed_screen_is_flagged_and_a_side_by_side_picture_is_saved(tmp_path):
    a = make_run(tmp_path, "a", shot=png(still))
    b = make_run(tmp_path, "b", shot=png(lambda x, y: (200, 30, 30) if x < 32 else still(x, y)))
    res = diff(tmp_path, a, b)
    flagged = res.data["shots_past_noise"]
    assert [s["name"] for s in flagged] == ["boot"] and flagged[0]["changed_block_share"] > 0.3
    picture = Path(flagged[0]["picture"])
    assert picture.parent == tmp_path / "b" and picture.is_file() and res.data["pictures"] == [str(picture)]


def test_a_still_screen_with_noise_below_the_threshold_is_not_flagged(tmp_path):
    rng = random.Random(7)
    base = png(still)
    quiet = png(lambda x, y: tuple(max(0, min(255, c + rng.randint(-3, 3))) for c in still(x, y)))  # under 8 levels
    patch = png(lambda x, y: (255, 255, 255) if x < 8 and y < 8 else still(x, y))  # 4 of 192 blocks: 2 percent
    a = make_run(tmp_path, "a", shot=base)
    for name, shot in (("quiet", quiet), ("patch", patch)):
        res = diff(tmp_path, a, make_run(tmp_path, name, shot=shot))
        assert res.data["shots_past_noise"] == [], name
    assert diff(tmp_path, a, "patch", shot_noise=0.001).data["shots_past_noise"], "a stricter noise flags the same patch"


def test_the_reply_says_the_default_shot_noise_until_hk1_measures_it(tmp_path):
    a, b = make_run(tmp_path, "a"), make_run(tmp_path, "b")
    res = diff(tmp_path, a, b)
    assert res.data["shot_noise"] == 0.01 and res.data["shot_noise_is_default"] and "default" in res.text and "HK1" in res.text
    assert "bin edges" in res.text and res.data["by_bin"] is True
    spec = build_diff_tools(lambda: tmp_path, lambda: 0.02)[0]
    measured = anyio.run(lambda: spec.fn(a, b))
    assert measured.data["shot_noise"] == 0.02 and not measured.data["shot_noise_is_default"]


def test_tag_and_verdict_changes_are_listed(tmp_path):
    a = make_run(tmp_path, "a", tags=["catch on"], steps=[{"name": "boot", "verdict": "PASS", "tags": []}])
    b = make_run(tmp_path, "b", tags=["emulator"], steps=[{"name": "boot", "verdict": "FAIL", "tags": ["human step"]}])
    res = diff(tmp_path, a, b)
    assert res.data["verdicts_changed"] == [{"step": "boot", "a": "PASS", "b": "FAIL"}]
    assert res.data["tags_changed"] == {"added": ["boot: human step", "emulator"], "removed": ["catch on"]}


def test_another_schema_or_no_results_file_is_refused_incomparable(tmp_path):
    a = make_run(tmp_path, "a")
    old = make_run(tmp_path, "old", schema=2)
    (tmp_path / "bare").mkdir()
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "results.json").write_text("{not json")
    for other in ("old", "bare", "broken"):
        res = diff(tmp_path, a, other)
        assert (res.cls, res.reason) == (ResultClass.REFUSED, Reason.RUN_INCOMPARABLE), other
    assert old == "old"


def test_an_unknown_run_or_a_bad_argument_is_refused_bad_argument(tmp_path):
    a = make_run(tmp_path, "a")
    for run_b in ("missing", "../a", "", "a/.."):
        res = diff(tmp_path, a, run_b)
        assert (res.cls, res.reason) == (ResultClass.REFUSED, Reason.BAD_ARGUMENT), run_b
    assert diff(tmp_path, a, a, frame_pct=0).reason is Reason.BAD_ARGUMENT
    assert diff(tmp_path, a, a, shot_noise=2.0).reason is Reason.BAD_ARGUMENT


def test_the_percentiles_come_from_the_histogram_by_bin_edge():
    assert percentile_by_bin((0, 0, 0, 0, 0, 0, 0), 50) is None
    assert percentile_by_bin((90, 10, 0, 0, 0, 0, 0), 50) == 15000
    assert percentile_by_bin((90, 10, 0, 0, 0, 0, 0), 99) == 17500
    assert percentile_by_bin((0, 0, 0, 0, 0, 0, 5), 50) == 50000


class Guard:
    async def status(self) -> GuardStatus:
        return GuardStatus(True, 2, True, 50.0, None)


def test_run_end_writes_results_json_from_the_probe_histogram(tmp_path):
    run = RunStore(tmp_path, FakeClock(), inflight=lambda: 0)
    probe = Counters(0, 1, 100, 16600, 41000, 0, (50, 40, 9, 1, 0, 0, 0), (), (Span("draw", 268_111_856, 10, 900),))
    ctx = ResultsContext(build_id="abc", route="hardware", tags=("catch on",), counters=probe, elapsed_s=4.0, log_errors=2)
    specs = {s.name: s for s in build_run_tools(SimpleNamespace(run=run, guard=Guard()), lambda: None, lambda: ctx)}
    anyio.run(lambda: specs["n3ds_run_start"].fn(None, label="r"))
    shot = png(still)
    (Path(run.current().folder) / "boot.png").write_bytes(shot)
    ended = anyio.run(lambda: specs["n3ds_run_end"].fn(None, verdict="FAIL"))
    assert ended.cls is ResultClass.OK and "not written" not in ended.text
    doc = read_results(Path(ended.data["folder"]))
    assert doc["schema"] == 1 and doc["build_id"] == "abc" and doc["tags"] == ["catch on"]
    assert doc["counters"] | {"spans": {}} == {
        "frame_p50_us": 15000, "frame_p99_us": 20000, "frame_max_us": 41000, "spans": {}, "mem_free": None,
        "log_errors": 2, "by_bin": True,
    }  # fmt: skip
    assert doc["counters"]["spans"] == {"draw": 0.25}
    assert doc["shots"][0]["name"] == "boot" and len(doc["shots"][0]["sha256"]) == 64
