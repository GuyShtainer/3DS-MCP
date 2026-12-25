"""Lane W2: the run folder and the transcript (PLAN 3.9)."""

from __future__ import annotations

import json
import os
import stat
import threading
from pathlib import Path
from unittest import mock

import anyio
import pytest

from tests.fakes.clock import FakeClock
from tests.fakes.run import crash
from threeds_mcp.run import RecordError, RunRefused, RunStore, sanitise_label
from threeds_mcp.run import transcript as tr
from threeds_mcp.server import latchfiles
from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE, clear_entries, read_entries, write_pending
from threeds_mcp.server.latchlog import HISTORY_FILE, append_event


def make(tmp_path: Path, clock: FakeClock | None = None, **kw) -> RunStore:
    kw.setdefault("inflight", lambda: 0)
    return RunStore(tmp_path, clock or FakeClock(), calibration_digest=lambda: "digest123", luma_version=lambda: "v13.4", **kw)


def lines(store: RunStore) -> list[dict]:
    info = store.current()
    assert info is not None
    return [json.loads(row) for row in (Path(info.folder) / "transcript.jsonl").read_text().splitlines()]


# ---- label, folder, modes ------------------------------------------------------------------
@pytest.mark.parametrize(("raw", "clean"), [("Hello World!", "hello-world"), ("a" * 80, "a" * 40), ("--x--", "x"), ("é.ß", None)])
def test_label_is_sanitised(raw, clean):
    if clean is None:
        with pytest.raises(RunRefused):
            sanitise_label(raw)
    else:
        assert sanitise_label(raw) == clean


@pytest.mark.parametrize("raw", ["", "   ", "../..", "///", "---"])
def test_empty_label_after_cleaning_is_refused(tmp_path, raw):
    with pytest.raises(RunRefused) as err:
        make(tmp_path).start(raw)
    assert err.value.code == "bad_label"


def test_label_cut_does_not_leave_a_trailing_dash():
    assert not sanitise_label("a" * 39 + "-zzz").endswith("-")


def test_folder_name_stamp_modes_and_collision_suffix(tmp_path):
    clock = FakeClock(base_wall=1_800_000_000.0)
    first = make(tmp_path, clock)
    info = first.start("Smoke Test")
    folder = Path(info.folder)
    assert folder.parent == tmp_path / "runs"
    assert folder.name == "20270115T080000Z-smoke-test"
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((folder / "transcript.jsonl").stat().st_mode) == 0o600
    first.end("UNPROVEN")
    second = make(tmp_path, clock).start("smoke test")  # same second, same label
    assert Path(second.folder).name == "20270115T080000Z-smoke-test-2"


def test_second_start_while_open_is_refused_without_ending_the_first(tmp_path):
    store = make(tmp_path)
    first = store.start("one")
    with pytest.raises(RunRefused) as err:
        store.start("two")
    assert err.value.code == "run_open"
    assert store.current() == first
    assert not any(row.get("event") == "end" for row in lines(store))


# ---- header, lines, schema ------------------------------------------------------------------
def test_header_line_has_the_documented_fields(tmp_path):
    store = make(tmp_path, server_version="9.9")
    store.start("hdr")
    head = lines(store)[0]
    assert (head["event"], head["schema"], head["server_version"]) == ("header", "v1", "9.9")
    assert head["calibration_digest"] == "digest123"
    assert head["luma_version"] == "v13.4"
    assert head["started_utc"].endswith("Z")
    assert head["_seq"] == 0


def test_record_keeps_caller_keys_and_adds_namespaced_ones(tmp_path):
    store = make(tmp_path)
    store.start("keys")
    entry = {"tool": "n3ds_press", "args": {"buttons": ["A"]}, "class": "OK", "reason": "", "latch": "", "sent_ms": [0, 100],
             "anchor_wall": 12.5, "artifacts": [{"path": "a.png", "sha1": "ab" * 20}], "lease_left_s": 41.2}
    store.record(entry)
    row = lines(store)[1]
    assert {key: row[key] for key in entry} == entry
    assert row["_seq"] == 1 and row["_v"] == 1 and row["_t"].endswith("Z") and row["_luma"] == "v13.4" and "_hmac" in row


def test_caller_cannot_forge_reserved_keys(tmp_path):
    """Was: the caller's value was overwritten. Decision 17: a reserved top-level key is refused (RecordError)."""
    store = make(tmp_path)
    store.start("forge")
    for entry in ({"tool": "t", "_seq": 77}, {"tool": "t", "_hmac": "00"}, {"tool": "t", "_v": 9}):
        with pytest.raises(RecordError, match="reserved key"):
            store.record(entry)
    assert len(lines(store)) == 1
    store.record({"tool": "t", "args": {"_seq": 5}})  # inside args they are plain data
    assert lines(store)[1]["args"] == {"_seq": 5} and lines(store)[1]["_seq"] == 1


def test_args_secrets_are_redacted_at_any_depth_and_bytes_summarised(tmp_path):
    store = make(tmp_path)
    store.start("secret")
    store.record({"tool": "t", "args": {"password": "hunter2", "x": {"api_key": "k", "Token": "t", "ok": 1}, "code": "123456",
                                         "data": b"hello"}, "class": "OK"})
    args = lines(store)[1]["args"]
    assert args["password"] == args["code"] == args["x"]["api_key"] == args["x"]["Token"] == "[redacted]"
    assert args["x"]["ok"] == 1
    assert args["data"] == {"bytes": 5, "sha1": "aaf4c61ddcc5e8a2dabede0f3b482cd9aea9434d"}
    assert "hunter2" not in (Path(store.current().folder) / "transcript.jsonl").read_text()


def test_non_finite_floats_and_odd_objects_stay_valid_json(tmp_path):
    store = make(tmp_path)
    store.start("odd")
    store.record({"tool": "t", "x": float("nan"), "y": object, "z": {1: float("inf")}})
    row = lines(store)[1]
    assert row["x"] == "nan" and row["z"] == {"1": "inf"}


# ---- the line cap ---------------------------------------------------------------------------
def test_overlong_entry_is_truncated_with_a_marker_and_stays_valid_json(tmp_path):
    store = make(tmp_path)
    store.start("big")
    store.record({"tool": "n3ds_get", "class": "OK", "args": {"blob": "x" * 100_000}, "note": "short"})
    raw = (Path(store.current().folder) / "transcript.jsonl").read_text().splitlines()[1]
    assert len(raw) < tr.MAX_LINE_BYTES
    row = json.loads(raw)
    assert row["_truncated"] is True and row["tool"] == "n3ds_get" and row["note"] == "short"
    assert "truncated" in str(row["args"])


def test_pathological_entry_falls_back_to_the_core_keys(tmp_path):
    store = make(tmp_path)
    store.start("wide")
    store.record({"tool": "t", "class": "FAILED", **{f"k{i}": "v" * 400 for i in range(200)}})
    raw = (Path(store.current().folder) / "transcript.jsonl").read_text().splitlines()[1]
    row = json.loads(raw)
    assert len(raw) < tr.MAX_LINE_BYTES and row["_truncated"] is True and row["class"] == "FAILED"
    assert store.records("nothing") == []  # still verifiable and readable


# ---- durability and failure -----------------------------------------------------------------
def test_every_record_is_fsynced(tmp_path):
    store = make(tmp_path)
    store.start("fsync")
    with mock.patch.object(tr.os, "fsync", wraps=os.fsync) as spy:
        store.record({"tool": "t"})
        assert spy.call_count == 1
        store.record({"tool": "t"})
        assert spy.call_count == 2


def test_disk_full_raises_the_defined_error_and_breaks_the_store(tmp_path):
    store = make(tmp_path)
    store.start("full")
    with mock.patch.object(tr.os, "write", side_effect=OSError(28, "No space left on device")):
        with pytest.raises(RecordError, match="No space"):
            store.record({"tool": "t"})
    assert store.write_failures == 1
    # decision 11 (was: the next line was written on a fresh row): the store is broken until a new run
    with pytest.raises(RecordError, match="closed until a new run"):
        store.record({"tool": "after"})
    raw = (Path(store.current().folder) / "transcript.jsonl").read_text().splitlines()
    parsed = [json.loads(row) for row in raw if row]
    assert len(parsed) == 1 and parsed[-1]["event"] == "header"  # the failed line was cut off again


def test_fsync_failure_raises_too(tmp_path):
    store = make(tmp_path)
    store.start("fs")
    with mock.patch.object(tr.os, "fsync", side_effect=OSError(5, "I/O error")), pytest.raises(RecordError):
        store.record({"tool": "t"})


def test_partial_write_is_completed(tmp_path):
    store = make(tmp_path)
    store.start("partial")
    real = os.write
    with mock.patch.object(tr.os, "write", side_effect=lambda fd, data: real(fd, bytes(data[:7]))):
        store.record({"tool": "t", "class": "OK"})
    assert lines(store)[1]["tool"] == "t"


# ---- concurrency ----------------------------------------------------------------------------
def test_many_tasks_record_at_once_and_every_line_parses(tmp_path):
    store = make(tmp_path)
    store.start("tasks")

    async def main() -> None:
        async with anyio.create_task_group() as group:
            for index in range(200):
                group.start_soon(anyio.to_thread.run_sync, lambda i=index: store.record({"tool": "t", "i": i, "class": "OK"}))

    anyio.run(main)
    rows = lines(store)
    assert len(rows) == 201
    assert sorted(row["_seq"] for row in rows) == list(range(201))
    assert len(store.records("nothing")) == 0 and store.integrity()["ok"]


def test_threads_record_at_once(tmp_path):
    store = make(tmp_path)
    store.start("threads")
    workers = [threading.Thread(target=lambda: [store.record({"tool": "t"}) for _ in range(50)]) for _ in range(8)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert len(lines(store)) == 401 and store.integrity()["ok"]


# ---- no run open ----------------------------------------------------------------------------
def test_record_without_a_run_goes_to_the_norun_file(tmp_path):
    store = make(tmp_path)
    store.record({"tool": "t", "class": "REFUSED"})
    store.record({"tool": "u"})
    rows = [json.loads(row) for row in (tmp_path / "runs" / "_norun.jsonl").read_text().splitlines()]
    assert [row["tool"] for row in rows] == ["t", "u"] and [row["_seq"] for row in rows] == [0, 1]
    assert stat.S_IMODE((tmp_path / "runs" / "_norun.jsonl").stat().st_mode) == 0o600
    assert store.records("own_file") == []


# ---- records() and Lane F's shapes ----------------------------------------------------------
LANE_F = [
    {"event": "own_file", "action": "created", "path": "sdmc:/3ds-mcp/a.bin"},
    {"event": "own_file", "action": "removed", "path": "sdmc:/3ds-mcp/a.bin"},
    {"event": "own_shot", "action": "created", "stem": "top_0001"},
    {"event": "own_shot", "action": "deleted", "stem": "top_0001"},
]


def test_lane_f_lines_round_trip_unchanged_at_the_top_level(tmp_path):
    store = make(tmp_path)
    store.start("lf")
    for entry in LANE_F:
        store.record(entry)
    raw = lines(store)[1:]
    for entry, row in zip(LANE_F, raw, strict=True):
        assert {key: row[key] for key in entry} == entry
    got = store.records("own_file") + store.records("own_shot")
    assert [{k: v for k, v in g.items() if not k.startswith("_")} for g in got] == [LANE_F[0], LANE_F[1], LANE_F[2], LANE_F[3]]
    assert all("_hmac" not in g and "_seq" in g for g in got)


def test_forged_lines_are_ignored_by_records_but_an_edited_genuine_line_breaks_it(tmp_path):
    store = make(tmp_path)
    store.start("forge")
    store.record(LANE_F[0])
    path = Path(store.current().folder) / "transcript.jsonl"
    with path.open("a") as handle:
        handle.write(json.dumps({"event": "own_file", "action": "created", "path": "sdmc:/title/evil", "_seq": 50}) + "\n")
        handle.write(json.dumps({"event": "own_file", "action": "created", "path": "sdmc:/x", "_seq": 51, "_hmac": "ab" * 32}) + "\n")
        handle.write("{not json\n")
    assert [r["path"] for r in store.records("own_file")] == ["sdmc:/3ds-mcp/a.bin"]  # extras grant nothing
    report = store.integrity()
    assert report["ok"] is False and report["rejected"] == 3 and report["gaps"] == []
    # an edited genuine line is a missing line: records() fails closed (was: it returned only the survivors)
    path.write_text(path.read_text().replace("sdmc:/3ds-mcp/a.bin", "sdmc:/3ds-mcp/OTHER"))
    with pytest.raises(tr.TranscriptBroken):
        store.records("own_file")
    assert store.integrity()["gaps"] == [1]


def test_a_replayed_valid_line_counts_once(tmp_path):
    store = make(tmp_path)
    store.start("replay")
    store.record(LANE_F[0])
    path = Path(store.current().folder) / "transcript.jsonl"
    rows = path.read_text().splitlines()
    with path.open("a") as handle:
        handle.write(rows[1] + "\n")
    assert len(store.records("own_file")) == 1


def test_deleted_line_shows_up_as_a_gap(tmp_path):
    store = make(tmp_path)
    store.start("gap")
    for entry in LANE_F[:3]:
        store.record(entry)
    path = Path(store.current().folder) / "transcript.jsonl"
    rows = path.read_text().splitlines()
    path.write_text("\n".join(rows[:2] + rows[3:]) + "\n")
    assert store.integrity()["gaps"] == [2]


def test_lines_of_another_server_instance_are_not_verified(tmp_path):
    """A restart loses the key: a second store opening the same folder cannot verify the first one's lines."""
    first = make(tmp_path)
    first.start("restart")
    first.record(LANE_F[0])
    other = make(tmp_path)
    other._info, other._sink = first._info, tr._Sink(Path(first._info.folder) / "transcript.jsonl")
    assert other.records("own_file") == []


# ---- crash recovery -------------------------------------------------------------------------
def test_run_left_open_by_a_dead_process_is_ended_unproven_on_next_start(tmp_path):
    clock = FakeClock()
    crashed = make(tmp_path, clock, pid=111)
    info = crashed.start("crash")
    crashed.record({"tool": "t", "class": "OK"})
    crash(crashed)
    survivor = make(tmp_path, clock, pid=222)
    new = survivor.start("after")
    old_rows = [json.loads(r) for r in (Path(info.folder) / "transcript.jsonl").read_text().splitlines()]
    assert old_rows[-1]["event"] == "end" and old_rows[-1]["verdict"] == "UNPROVEN" and old_rows[-1]["recovered"] is True
    assert "pid 111" in old_rows[-1]["reason"] and old_rows[-1]["_seq"] == 2
    assert new.folder != info.folder and survivor.current() == new


def test_run_open_in_a_live_other_server_is_refused(tmp_path):
    make(tmp_path, pid=111).start("live")
    with pytest.raises(RunRefused) as err:
        make(tmp_path, pid=222).start("mine")
    assert err.value.code == "run_owned" and "pid 111" in err.value.text


def test_recovery_ignores_a_garbage_marker(tmp_path):
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / ".open.json").write_text("garbage")
    assert make(tmp_path).start("fine").label == "fine"


def test_recovery_does_not_follow_a_marker_path_out_of_runs(tmp_path):
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / ".open.json").write_text(json.dumps({"folder": "../victim", "pid": 5}))
    (tmp_path / "victim").mkdir()
    (tmp_path / "victim" / "transcript.jsonl").write_text("x\n")
    make(tmp_path).start("ok")
    assert (tmp_path / "victim" / "transcript.jsonl").read_text() == "x\n"


# ---- end, summary, PASS rules ---------------------------------------------------------------
def test_end_line_carries_counts_and_latch_history(tmp_path):
    store = make(tmp_path)
    info = store.start("sum")
    store.record({"tool": "a", "class": "OK", "latch": ""})
    store.record({"tool": "b", "class": "FAILED", "latch": ""})
    store.record({"tool": "c", "class": "UNKNOWN", "latch": "combo lost"})
    store.record({"tool": "d", "class": "REFUSED", "latch": "combo lost"})
    finished = store.end("FAIL", "bad day")
    assert finished.verdict == "FAIL" and store.current() is None
    end = [json.loads(r) for r in (Path(info.folder) / "transcript.jsonl").read_text().splitlines()][-1]
    assert end["event"] == "end" and end["verdict"] == "FAIL" and end["note"] == "bad day"
    assert end["summary"]["classes"] == {"OK": 1, "FAILED": 1, "UNKNOWN": 1, "REFUSED": 1}
    assert end["summary"]["calls"] == 4 and end["summary"]["unknown"] == 1
    assert end["summary"]["latch_history"] == [{"seq": 3, "latch": "combo lost"}]


def test_pass_is_refused_while_latched(tmp_path):
    store = make(tmp_path)
    store.start("latched")
    store.record({"tool": "a", "class": "OK"})
    with pytest.raises(RunRefused) as err:
        store.end("PASS", latched="guard latch: lost")
    assert err.value.code == "latched" and store.current() is not None
    assert store.end("PASS").verdict == "PASS"


def test_pass_is_refused_after_an_unknown_call_but_fail_and_unproven_are_not(tmp_path):
    store = make(tmp_path)
    store.start("unk")
    store.record({"tool": "a", "class": "UNKNOWN"})
    with pytest.raises(RunRefused) as err:
        store.end("PASS")
    assert err.value.code == "unknown_calls"
    assert store.end("UNPROVEN").verdict == "UNPROVEN"


def test_end_without_a_run_and_a_bad_verdict_are_refused(tmp_path):
    store = make(tmp_path)
    with pytest.raises(RunRefused):
        store.end("PASS")
    store.start("x")
    with pytest.raises(RunRefused):
        store.end("MAYBE")  # type: ignore[arg-type]


def test_after_end_a_new_run_can_start_and_the_marker_is_gone(tmp_path):
    store = make(tmp_path)
    store.start("one")
    store.end("UNPROVEN")
    assert not (tmp_path / "runs" / ".open.json").exists()
    assert store.start("two").label == "two"


def test_start_failure_leaves_no_open_run(tmp_path):
    store = make(tmp_path)
    with mock.patch.object(tr.os, "fsync", side_effect=OSError(28, "full")), pytest.raises(RecordError):
        store.start("nope")
    assert store.current() is None
    assert store.start("again").label == "again"


# ---- no PASS across a latch or a clear (brief UN-U3a-2b, R5) ----------------------------------


def passing(tmp_path: Path, label: str = "r") -> RunStore:
    """A run with one good console call: nothing else refuses its PASS."""
    store = make(tmp_path)
    store.start(label)
    store.record({"tool": "a", "class": "OK"})
    return store


def latch_and_clear(directory: Path) -> None:
    """A latch and the machine's own clear: the live latch is gone again, two lines of the history stay."""
    write_pending("lost a play", directory, console_id="n1")
    assert clear_entries(directory, read_entries(directory / PENDING_LATCH_FILE))
    append_event(directory, {"event": "clear"})
    assert not (directory / PENDING_LATCH_FILE).exists()


def refused_pass(store: RunStore) -> None:
    with pytest.raises(RunRefused) as err:
        store.end("PASS")
    assert err.value.code == "latched_earlier" and store.current() is not None


def last_summary(folder: str) -> dict:
    return json.loads((Path(folder) / "transcript.jsonl").read_text().splitlines()[-1])["summary"]


def test_p1_a_latch_that_was_cleared_again_still_refuses_pass(tmp_path):
    """Red when only the live latch is read."""
    store = passing(tmp_path)
    folder = store.current().folder
    latch_and_clear(tmp_path)
    refused_pass(store)
    store.end("UNPROVEN")
    assert last_summary(folder)["latch_events"] == 2


def test_p2_another_servers_latch_and_clear_refuse_pass_and_the_next_run_passes(tmp_path):
    """Red when the count is not compared."""
    other = tmp_path / "b"
    store = make(other)
    store.start("b")
    store.record({"tool": "a", "class": "OK"})
    latch_and_clear(other)  # what another server on the same state folder writes
    refused_pass(store)
    store.end("UNPROVEN")
    store.start("after")
    store.record({"tool": "a", "class": "OK"})
    folder = store.current().folder
    assert store.end("PASS").verdict == "PASS"
    assert last_summary(folder)["latch_events"] == 0


@pytest.mark.parametrize("torn", ["at the start", "at the end"])
def test_p3_a_history_that_cannot_be_read_refuses_pass(tmp_path, torn):
    """Red when the error counts as 0."""
    history = tmp_path / HISTORY_FILE
    if torn == "at the start":
        history.write_bytes(b'{"event": "latch"')
    store = passing(tmp_path)
    folder = store.current().folder
    if torn == "at the start":
        history.unlink()  # readable again, and empty: what it held at the start is still not known
    else:
        history.write_bytes(b'{"event": "latch"')
    refused_pass(store)
    store.end("FAIL")
    assert last_summary(folder)["latch_events"] == -1


def test_p4_lines_are_counted_whatever_time_they_carry(tmp_path):
    """Red when times are compared: a clock step must not hide a latch."""
    store = passing(tmp_path)
    append_event(tmp_path, {"event": "latch", "t": 1.0})
    refused_pass(store)
    assert store.end("UNPROVEN").verdict == "UNPROVEN"


# ---- PASS sees a latch the line count misses (brief UN-U3c-2, N1 to N3; review UN-REVIEW-C N4) -----------------------------


def test_n1_a_history_that_grew_back_to_the_same_count_refuses_pass(tmp_path):
    """Red when only lines are counted."""
    latch_and_clear(tmp_path)
    store = passing(tmp_path)
    (tmp_path / HISTORY_FILE).unlink()
    latch_and_clear(tmp_path)  # as many lines as before
    refused_pass(store)
    store.end("UNPROVEN")


def test_n2_a_latch_whose_writes_all_failed_refuses_pass(tmp_path, monkeypatch):
    """Red when the old serial stays in place. No latch ever on this console; the disk is full at the latch, and the latch
    is then gone as after a person's clear whose line was lost too."""
    store = passing(tmp_path)

    def full(*_args, **_kwargs):
        raise OSError(28, "full")

    with monkeypatch.context() as patch:
        patch.setattr(latchfiles, "append_event", full)
        patch.setattr(latchfiles, "write_last_latch", full)
        write_pending("lost a play", tmp_path, console_id="n1")
    assert clear_entries(tmp_path, read_entries(tmp_path / PENDING_LATCH_FILE))
    assert not (tmp_path / PENDING_LATCH_FILE).exists() and not (tmp_path / HISTORY_FILE).exists()
    refused_pass(store)
    store.end("UNPROVEN")


def test_n3_two_runs_without_a_latch_both_pass(tmp_path):
    """Red when every run writes a new serial, or when no file at the start refuses."""
    seen = []
    for label in ("one", "two"):
        store = passing(tmp_path, label)
        assert store.end("PASS").verdict == "PASS"
        seen.append((tmp_path / latchfiles.LAST_LATCH_FILE).read_bytes())
    assert seen[0] == seen[1]
    assert stat.S_IMODE((tmp_path / latchfiles.LAST_LATCH_FILE).stat().st_mode) == 0o600


@pytest.mark.parametrize("when", ["at the start", "at the end"])
def test_n3b_a_record_that_cannot_be_read_refuses_pass(tmp_path, when):
    """Red when "cannot be read" at both ends counts as the same."""
    record = tmp_path / latchfiles.LAST_LATCH_FILE
    if when == "at the start":
        record.write_text("{", encoding="utf-8")
    store = passing(tmp_path)
    record.write_text("{", encoding="utf-8")
    refused_pass(store)
    store.end("UNPROVEN")


def test_n3c_a_latch_on_a_record_without_a_serial_is_still_a_new_event(tmp_path):
    """Red when the empty serial is written: two such events would look like none."""
    old = {"reason": "lost a play", "reasons": [{"id": "n1", "gid": None, "text": "lost a play", "time": 1.0}]}
    (tmp_path / PENDING_LATCH_FILE).write_text(json.dumps(old), encoding="utf-8")
    write_pending("lost a play", tmp_path, console_id="n1")
    first = latchfiles.read_last_latch(tmp_path)
    write_pending("lost a play", tmp_path, console_id="n1")
    assert first and latchfiles.read_last_latch(tmp_path) not in (None, first)


def test_n4_a_latch_that_could_not_be_written_refuses_pass(tmp_path, monkeypatch):
    """Red when the failed write is not marked: at the record, then at the lock."""

    def full(*_args, **_kwargs):
        raise OSError(28, "full")

    for label, broken in (("record", "_write_entries"), ("lock", "latch_lock")):
        store = passing(tmp_path, label)
        with monkeypatch.context() as patch:
            patch.setattr(latchfiles, broken, full)
            with pytest.raises(OSError):
                write_pending("lost a play", tmp_path, console_id="n1")
        refused_pass(store)
        store.end("UNPROVEN")
    assert not (tmp_path / HISTORY_FILE).exists()


def test_r10_a_serial_that_lands_as_the_run_starts_stays(tmp_path, monkeypatch):
    """Red when the file is looked for after the read: the run's random serial then replaces a latch's."""
    plain, reads = tr.read_last_latch, []

    def landing(directory):
        reads.append(directory)
        if len(reads) > 1:
            return plain(directory)
        latchfiles.write_last_latch(directory, "of-a-latch")  # just after this read found no file
        return None

    monkeypatch.setattr(tr, "read_last_latch", landing)
    passing(tmp_path)
    assert reads and plain(tmp_path) == "of-a-latch"


@pytest.mark.parametrize("damage", ["text", "dead link"])
def test_n5_an_unreadable_last_latch_is_replaced_at_the_start(tmp_path, damage):
    """Red when a file that is there is left as it is."""
    record = tmp_path / latchfiles.LAST_LATCH_FILE
    if damage == "text":
        record.write_text("{", encoding="utf-8")
    else:
        record.symlink_to(tmp_path / "nowhere")
    store = passing(tmp_path)
    assert store.end("PASS").verdict == "PASS"
    assert latchfiles.read_last_latch(tmp_path)


def test_n6_a_latch_that_lands_before_the_first_serial_keeps_its_own(tmp_path, monkeypatch):
    """Red when ``only_if_absent`` is ignored."""
    real = tr.write_last_latch

    def raced(directory, serial, **kwargs):
        real(directory, "of-another-latch")
        real(directory, serial, **kwargs)

    monkeypatch.setattr(tr, "write_last_latch", raced)
    passing(tmp_path)
    assert latchfiles.read_last_latch(tmp_path) == "of-another-latch"
