"""K8: ``results.json`` at run end and ``n3ds_run_diff`` on stored fake runs (KIT-PLAN §2.K8)."""

from __future__ import annotations

import hashlib
import json
import os
import random
from pathlib import Path
from types import SimpleNamespace

import anyio

from tests.fakes.clock import FakeClock
from threeds_mcp.appprobe.abi import Counters, Span
from threeds_mcp.gdb.rawbytes import check_no_raw_bytes
from threeds_mcp.run import RunStore
from threeds_mcp.run.diff import build_diff_tools
from threeds_mcp.run.results import ResultsContext, percentile_by_bin, read_results, shots_block
from threeds_mcp.run.tools import build_run_tools
from threeds_mcp.screens.image import ImageError, Pixels, decode_png, encode_png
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
    res = anyio.run(lambda: spec.fn(a, b, **kw))
    check_no_raw_bytes(res.text)  # R7 (K8 review S5): no reply carries a hex run over 16 bytes
    check_no_raw_bytes(json.dumps(res.data))
    return res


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
    assert picture.parent == (tmp_path / "b" / "diff").resolve() and picture.is_file() and res.data["pictures"] == [str(picture)]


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


# ---------------------------------------------------------------- the fix pass (review KIT-K8-ASBUILT)
def put_doc(root: Path, name: str, doc: dict) -> str:
    """A run folder whose results.json is exactly ``doc`` (written with Python's json, NaN allowed)."""
    (root / name).mkdir(parents=True, exist_ok=True)
    (root / name / "results.json").write_text(json.dumps(doc))
    return name


def base_doc(**over) -> dict:
    doc = {"schema": 1, "build_id": "b", "route": "r", "tags": [], "steps": [], "shots": [],
           "counters": {"frame_p50_us": 17500, "frame_p99_us": 20000, "frame_max_us": 30000, "spans": {}, "mem_free": None,
                        "log_errors": 0, "by_bin": True}}  # fmt: skip
    doc.update(over)
    return doc


def live_run(root: Path, name: str, stamp: str, counter: int, shot: bytes, key: str = "top") -> Path:
    """A run folder holding a shot named the way the screen service names it, then its results.json."""
    folder = root / name
    folder.mkdir(parents=True)
    (folder / f"shot-{stamp}-{counter:03d}_{key}.png").write_bytes(shot)
    from threeds_mcp.run.results import write_results

    write_results(folder, ResultsContext())
    return folder


def test_b1_two_live_runs_with_other_stamps_and_counters_match_their_shots(tmp_path):
    shot = png(still)
    live_run(tmp_path, "a", "20261124T040000123", 7, shot)
    live_run(tmp_path, "b", "20261124T050000999", 1042, shot)
    res = diff(tmp_path, "a", "b")
    assert res.text.startswith("no difference") and res.data["shots_unmatched"] == []
    assert [s["name"] for s in read_results(tmp_path / "a")["shots"]] == ["top-1"]
    moved = live_run(tmp_path, "c", "20261124T060000000", 5, png(lambda x, y: (200, 30, 30) if x < 32 else still(x, y)))
    assert [s["name"] for s in diff(tmp_path, "a", moved.name).data["shots_past_noise"]] == ["top-1"]


def test_b1_counters_past_999_order_numerically_and_unmatched_shots_are_their_own_list(tmp_path):
    folder = tmp_path / "a"
    folder.mkdir()
    for counter in (1000, 999):
        (folder / f"shot-s-{counter:03d}_top.png").write_bytes(png(lambda x, y, c=counter: (c % 256, y, x)))
    (folder / "sheet-20261124T040000000.png").write_bytes(png(still))
    names = {s["name"]: s["path"] for s in shots_block(folder)}
    assert names == {"top-1": "shot-s-999_top.png", "top-2": "shot-s-1000_top.png", "sheet-1": "sheet-20261124T040000000.png"}
    a = put_doc(tmp_path, "ra", base_doc(shots=[{"name": "top-1", "path": "x.png", "sha256": "1"}]))
    b = put_doc(tmp_path, "rb", base_doc())
    res = diff(tmp_path, a, b)
    assert res.data["shots_unmatched"] == [{"name": "top-1", "change": "only in run_a"}]
    assert res.data["shots_past_noise"] == [] and res.text.startswith("no difference") and "only one run" in res.text


def test_b2_a_linked_run_folder_is_refused_and_nothing_is_written_outside(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    shot = png(still)
    make_run(root, "a", shot=shot)
    make_run(tmp_path, "elsewhere", shot=png(lambda x, y: (9, 9, 9)))
    os.symlink(tmp_path / "elsewhere", root / "link")
    before = sorted(p.name for p in (tmp_path / "elsewhere").iterdir())
    res = diff(root, "a", "link")
    assert (res.cls, res.reason) == (ResultClass.REFUSED, Reason.BAD_ARGUMENT)
    assert sorted(p.name for p in (tmp_path / "elsewhere").iterdir()) == before
    for odd in (".hidden", "_norun", "x" * 200, "a b"):
        assert diff(root, "a", odd).reason is Reason.BAD_ARGUMENT, odd


def test_b2_a_shot_path_or_name_that_leaves_its_folder_is_refused(tmp_path):
    secret = tmp_path / "secret.png"
    secret.write_bytes(png(lambda x, y: (1, 2, 3)))
    a = make_run(tmp_path, "a", shot=png(still))
    for bad in ({"path": str(secret)}, {"path": "../secret.png"}, {"path": "sub/x.png"}, {"name": "../../x"}, {"name": "a/b"}, {"name": ""}):
        shot = {"name": "boot", "path": "boot.png", "sha256": "0"} | bad
        b = put_doc(tmp_path, "b", base_doc(shots=[shot]))
        res = diff(tmp_path, a, b)
        assert (res.cls, res.reason) == (ResultClass.REFUSED, Reason.RUN_INCOMPARABLE), bad
    assert not (tmp_path / "b" / "diff").exists() and sorted(p.name for p in tmp_path.iterdir()) == ["a", "b", "secret.png"]


def test_b2_the_write_name_comes_from_the_key_not_from_the_file(tmp_path):
    a = make_run(tmp_path, "a", shot=png(still))
    b = make_run(tmp_path, "b", shot=png(lambda x, y: (200, 30, 30)))
    res = diff(tmp_path, a, b)
    picture = Path(res.data["shots_past_noise"][0]["picture"])
    assert picture.name == "a--boot.png" and picture.parent.name == "diff"
    (tmp_path / "b" / "results.json").write_text(json.dumps(base_doc(shots=[{"name": "boot", "path": "boot.png", "sha256": "0"}])))
    assert diff(tmp_path, a, b).data["shots_past_noise"][0]["picture"] == str(picture)


def test_b3_a_badly_shaped_results_file_is_refused_incomparable_never_raised(tmp_path):
    a = make_run(tmp_path, "a")
    ok_shot = {"name": "n", "path": "n.png", "sha256": "0"}
    bad_docs = {
        "shots dict": base_doc(shots={"x": 1}), "shot empty": base_doc(shots=[{}]), "shot int name": base_doc(shots=[ok_shot | {"name": 5}]),
        "counters list": base_doc(counters=[]), "tags unhashable": base_doc(tags=[{}]), "tags not list": base_doc(tags="x"),
        "step no name": base_doc(steps=[{"verdict": "PASS", "tags": []}]), "step not object": base_doc(steps=[1]),
        "string counter": base_doc(counters=base_doc()["counters"] | {"frame_p99_us": "slow"}),
        "bool counter": base_doc(counters=base_doc()["counters"] | {"log_errors": True}),
        "mem not numbers": base_doc(counters=base_doc()["counters"] | {"mem_free": ["a"]}),
        "spans list": base_doc(counters=base_doc()["counters"] | {"spans": []}),
        "span string": base_doc(counters=base_doc()["counters"] | {"spans": {"d": "x"}}),
        "long string": base_doc(build_id="x" * 500), "too many shots": base_doc(shots=[ok_shot | {"name": f"s{i}"} for i in range(65)]),
        "too many tags": base_doc(tags=["t"] * 65), "huge float": base_doc(counters=base_doc()["counters"] | {"frame_p99_us": 1e999}),
    }  # fmt: skip
    for label, doc in bad_docs.items():
        b = put_doc(tmp_path, "b", doc)
        res = diff(tmp_path, a, b)
        assert (res.cls, res.reason) == (ResultClass.REFUSED, Reason.RUN_INCOMPARABLE), label


def test_b3_nan_and_infinity_and_an_oversized_or_linked_file_are_refused(tmp_path):
    a = make_run(tmp_path, "a")
    for literal in ("NaN", "Infinity", "-Infinity"):
        (tmp_path / "n").mkdir(exist_ok=True)
        text = json.dumps(base_doc()).replace("17500", literal)
        (tmp_path / "n" / "results.json").write_text(text)
        assert diff(tmp_path, a, "n").reason is Reason.RUN_INCOMPARABLE, literal
    (tmp_path / "big").mkdir()
    (tmp_path / "big" / "results.json").write_text(json.dumps(base_doc(route="r")) + " " * (1 << 20))
    assert diff(tmp_path, a, "big").reason is Reason.RUN_INCOMPARABLE
    (tmp_path / "lnk").mkdir()
    os.symlink(tmp_path / "a" / "results.json", tmp_path / "lnk" / "results.json")
    assert diff(tmp_path, a, "lnk").reason is Reason.RUN_INCOMPARABLE


def test_b3_an_exception_inside_the_diff_is_failed_internal(tmp_path, monkeypatch):
    a, b = make_run(tmp_path, "a"), make_run(tmp_path, "b")
    import threeds_mcp.run.diff as module

    monkeypatch.setattr(module, "_diff_counters", lambda *args: 1 / 0)
    res = diff(tmp_path, a, b)
    assert (res.cls, res.reason) == (ResultClass.FAILED, Reason.INTERNAL) and "ZeroDivisionError" in res.text


def test_s1_a_png_that_inflates_past_its_geometry_is_refused():
    import struct
    import zlib

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + b"\0\0\0\0"

    ihdr = struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    bomb = zlib.compress(bytes(50_000_000), 9)
    data = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", bomb) + chunk(b"IEND", b"")
    try:
        decode_png(data)
    except ImageError as exc:
        assert "larger than its geometry" in str(exc)
    else:
        raise AssertionError("a bomb decoded")
    assert decode_png(png(still)).width == W


def test_s2_s3_the_picture_goes_through_evidence_path_and_a_failed_write_keeps_the_entry(tmp_path):
    a = make_run(tmp_path, "a", shot=png(still))
    b = make_run(tmp_path, "b", shot=png(lambda x, y: (200, 30, 30)))
    (tmp_path / "b" / "diff").mkdir(mode=0o700)
    (tmp_path / "b" / "diff" / "a--boot.png").mkdir()  # a directory at the picture's name: the write fails
    res = diff(tmp_path, a, b)
    entry = res.data["shots_past_noise"][0]
    assert res.cls is ResultClass.OK and entry["picture"] is None and "not saved" in entry["note"] and res.data["pictures"] == []
    spec = build_diff_tools(lambda: tmp_path, lambda: None)[0]
    assert spec.read_only is False


def test_s5_a_build_id_is_cut_in_the_reply_and_strings_stay_bounded(tmp_path):
    long_id = "ab" * 20  # 40 hex characters
    a, b = make_run(tmp_path, "a", build=long_id), make_run(tmp_path, "b", build=long_id)
    res = diff(tmp_path, a, b)
    assert res.data["build_a"] == long_id[:16] and long_id not in json.dumps(res.data) and long_id not in res.text


def test_s6_counters_cover_the_run_not_the_app_lifetime(tmp_path):
    def snap(hist, busy, epoch, mx):
        return Counters(0, 1, sum(hist), 16000, mx, epoch, hist, (), (Span("draw", busy, 10, 900),))

    start = snap((100, 0, 0, 0, 0, 0, 0), 268_111_856, 3, 90000)
    end = snap((100, 5, 5, 0, 0, 0, 0), 268_111_856 * 3, 4, 41000)
    from threeds_mcp.run.results import counters_block

    run = counters_block(ResultsContext(counters=end, counters_start=start, start_reset_max=True, elapsed_s=4.0))
    assert run["frame_p50_us"] == 17500 and run["frame_p99_us"] == 20000 and run["spans"] == {"draw": 0.5}
    assert run["frame_max_us"] == 41000
    for ctx in (ResultsContext(counters=end, counters_start=start, elapsed_s=4.0),  # the start read did not reset the max
                ResultsContext(counters=snap(end.hist, 0, 5, 41000), counters_start=start, start_reset_max=True, elapsed_s=4.0)):
        assert counters_block(ctx)["frame_max_us"] is None  # another reset happened in the run


def test_s7_memory_is_compared_per_region(tmp_path):
    def with_mem(name, mem):
        doc = base_doc()
        doc["counters"]["mem_free"] = mem
        return put_doc(tmp_path, name, doc)

    a = with_mem("a", [1000, 5000, 9000])
    b = with_mem("b", [800, 5200, 8800])  # the sum moved 0 percent; the app's own region moved 20
    res = diff(tmp_path, a, b)
    assert [c["counter"] for c in res.data["counters_past"]] == ["mem_free:application"]


def test_s4_a_failed_results_write_still_ends_the_run_ok(tmp_path):
    run = RunStore(tmp_path, FakeClock(), inflight=lambda: 0)

    def broken():
        raise OSError("disk full")

    specs = {s.name: s for s in build_run_tools(SimpleNamespace(run=run, guard=Guard()), lambda: None, broken)}
    anyio.run(lambda: specs["n3ds_run_start"].fn(None, label="r"))
    ended = anyio.run(lambda: specs["n3ds_run_end"].fn(None, verdict="FAIL"))
    assert ended.cls is ResultClass.OK and "results.json not written" in ended.text
    lines = (Path(ended.data["folder"]) / "transcript.jsonl").read_text().splitlines()
    assert json.loads(lines[-1])["event"] == "end"
    # results.json is a directory: os.replace fails, the run end is still OK and no .tmp is left behind
    anyio.run(lambda: specs["n3ds_run_start"].fn(None, label="r2"))
    (Path(run.current().folder) / "results.json").mkdir()
    ended = anyio.run(lambda: specs["n3ds_run_end"].fn(None, verdict="FAIL"))
    assert ended.cls is ResultClass.OK and "results.json not written" in ended.text
    assert not (Path(ended.data["folder"]) / "results.json.tmp").exists()


def test_s4_percent_of_zero_a_size_change_and_the_block_size(tmp_path):
    zero, some = base_doc(), base_doc()
    zero["counters"]["log_errors"] = 0
    zero["counters"]["spans"], some["counters"]["spans"] = {"draw": 0.0}, {"draw": 0.3}
    res = diff(tmp_path, put_doc(tmp_path, "a", zero), put_doc(tmp_path, "b", some))
    assert res.data["counters_past"] == [{"counter": "span:draw", "a": 0.0, "b": 0.3, "change_pct": None}]
    small = make_run(tmp_path, "s", shot=png(still))
    folder = tmp_path / "wide"
    folder.mkdir()
    wide = encode_png(Pixels(W + 8, H, bytes(3 * (W + 8) * H)))
    (folder / "boot.png").write_bytes(wide)
    put_doc(tmp_path, "wide", base_doc(shots=[{"name": "boot", "path": "boot.png", "sha256": hashlib.sha256(wide).hexdigest()}]))
    res = diff(tmp_path, small, "wide")
    entry = res.data["shots_past_noise"][0]
    assert entry["change"] == f"size {W}x{H} -> {W + 8}x{H}" and entry["picture"] and Path(entry["picture"]).is_file()
    from threeds_mcp.run.diff import block_difference

    one = png(lambda x, y: (255, 255, 255) if x < 4 and y < 4 else still(x, y))
    assert block_difference(decode_png(png(still)), decode_png(one)) == 1 / 192


def test_n4_the_run_verdict_is_in_results_and_diffed_as_the_step_run(tmp_path):
    a = put_doc(tmp_path, "a", base_doc(verdict="PASS"))
    b = put_doc(tmp_path, "b", base_doc(verdict="FAIL"))
    assert diff(tmp_path, a, b).data["verdicts_changed"] == [{"step": "(run)", "a": "PASS", "b": "FAIL"}]
    old = put_doc(tmp_path, "old", base_doc())  # a file without the key is not a change
    assert diff(tmp_path, a, old).data["verdicts_changed"] == []
    run = RunStore(tmp_path / "live", FakeClock(), inflight=lambda: 0)
    specs = {s.name: s for s in build_run_tools(SimpleNamespace(run=run, guard=Guard()), lambda: None, lambda: ResultsContext())}
    anyio.run(lambda: specs["n3ds_run_start"].fn(None, label="r"))
    ended = anyio.run(lambda: specs["n3ds_run_end"].fn(None, verdict="UNPROVEN"))
    assert read_results(Path(ended.data["folder"]))["verdict"] == "UNPROVEN"


def test_n2_a_p99_in_the_open_last_bin_says_at_least_50_ms(tmp_path):
    a, b = make_run(tmp_path, "a", p99=50000), make_run(tmp_path, "b", p99=20000)
    assert "p99 at least 50 ms" in diff(tmp_path, a, b).text
    assert "at least 50 ms" not in diff(tmp_path, b, b).text



def test_s_k8_1_a_key_with_an_underscore_gets_its_stable_name(tmp_path):
    shot = png(still)
    for run, stamp, counter in (("a", "s1", 8), ("b", "s2", 311)):
        folder = tmp_path / run
        folder.mkdir()
        (folder / f"shot-{stamp}-{counter:03d}_top_right.png").write_bytes(shot)
    names = [s["name"] for s in shots_block(tmp_path / "a")]
    assert names == ["top_right-1"] == [s["name"] for s in shots_block(tmp_path / "b")]


def _planted(tmp_path):
    a = make_run(tmp_path, "a", shot=png(still))
    b = make_run(tmp_path, "b", shot=png(lambda x, y: (200, 30, 30)))
    outside = tmp_path / "outside"
    outside.mkdir()
    return a, b, outside


def test_s_k8_2_a_linked_diff_folder_in_run_b_is_refused_and_nothing_outside_changes(tmp_path):
    a, b, outside = _planted(tmp_path)
    os.symlink(outside, tmp_path / "b" / "diff")
    res = diff(tmp_path, a, b)
    entry = res.data["shots_past_noise"][0]
    assert res.cls is ResultClass.OK and entry["picture"] is None and "not saved" in entry["note"]
    assert list(outside.iterdir()) == []


def test_s_k8_2_a_linked_picture_file_in_run_b_is_refused_and_the_victim_is_unchanged(tmp_path):
    a, b, _ = _planted(tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    (tmp_path / "b" / "diff").mkdir(mode=0o700)
    os.symlink(victim, tmp_path / "b" / "diff" / "a--boot.png")
    res = diff(tmp_path, a, b)
    entry = res.data["shots_past_noise"][0]
    assert entry["picture"] is None and "not saved" in entry["note"] and res.data["pictures"] == []
    assert victim.read_text() == "keep"


def test_n_k8_1_a_fifo_png_or_results_file_does_not_block_the_run_end_or_the_diff(tmp_path):
    import threading

    folder = tmp_path / "a"
    folder.mkdir()
    os.mkfifo(folder / "x.png")
    out: list = []
    worker = threading.Thread(target=lambda: out.append(shots_block(folder)), daemon=True)
    worker.start()
    worker.join(3)
    assert not worker.is_alive() and out == [[]]
    (tmp_path / "c").mkdir()
    os.mkfifo(tmp_path / "c" / "results.json")
    reader = threading.Thread(target=lambda: out.append(_try_read(tmp_path / "c")), daemon=True)
    reader.start()
    reader.join(3)
    assert not reader.is_alive() and out[1] == "refused"


def _try_read(folder: Path) -> str:
    from threeds_mcp.run.results import ResultsError

    try:
        read_results(folder)
    except ResultsError:
        return "refused"
    return "read"


def test_n_k8_2_a_hard_linked_shot_or_results_file_is_refused(tmp_path):
    folder = tmp_path / "a"
    folder.mkdir()
    (tmp_path / "orig.png").write_bytes(png(still))
    os.link(tmp_path / "orig.png", folder / "boot.png")
    assert shots_block(folder) == []
    write_doc = tmp_path / "doc.json"
    write_doc.write_text(json.dumps(base_doc()))
    os.link(write_doc, folder / "results.json")
    assert _try_read(folder) == "refused"


def test_n_k8_3_a_run_never_writes_a_results_file_the_diff_would_refuse(tmp_path):
    from threeds_mcp.run.results import ResultsError, write_results

    folder = tmp_path / "a"
    folder.mkdir()
    ctx = ResultsContext(tags=tuple(f"t{i}" for i in range(200)))
    try:
        write_results(folder, ctx)
        raise AssertionError("expected ResultsError")
    except ResultsError:
        pass
    assert sorted(p.name for p in folder.iterdir()) == []
