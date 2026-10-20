"""Lane W2 adversarial pre-review: one failing test per finding (docs/phase1/reviews/W2-PREREVIEW.md).

Every test here fails on the reviewed code (d7d4cb0). Nothing was fixed.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from tests.fakes.clock import FakeClock
from tests.fakes.run import crash
from threeds_mcp.run import ClockStore, RecordError, RunRefused, RunStore, TranscriptBroken
from threeds_mcp.run import clock as ck
from threeds_mcp.run.tools import build_run_tools
from threeds_mcp.server.facade import ClockSample, GuardStatus
from threeds_mcp.server.results import ResultClass


def make(tmp_path: Path, clock: FakeClock | None = None, **kw) -> RunStore:
    kw.setdefault("inflight", lambda: 0)
    return RunStore(tmp_path, clock or FakeClock(), calibration_digest=lambda: "d", luma_version=lambda: "v13.4", **kw)


def tpath(store: RunStore) -> Path:
    return Path(store.current().folder) / "transcript.jsonl"


class Guard:
    def __init__(self, status: GuardStatus | None = None) -> None:
        self.s = status or GuardStatus(True, 2, True, 50.0, None)

    async def status(self) -> GuardStatus:
        return self.s


def rig(tmp_path: Path, guard: Guard | None = None, local=lambda: None):
    run = make(tmp_path)
    specs = {s.name: s for s in build_run_tools(SimpleNamespace(run=run, guard=guard or Guard()), local)}
    return run, specs


def call(spec, **kw):
    return anyio.run(lambda: spec.fn(None, **kw))


# ---- decision 3: PASS rules and laundering -------------------------------------------------
def test_w2_01_pass_is_refused_when_the_guard_is_unreachable(tmp_path):
    """Guard down => its latch is unknowable (status.latch is None by default). PASS must not be granted."""
    _, specs = rig(tmp_path, Guard(GuardStatus(False, error="no answer")))
    call(specs["n3ds_run_start"], label="a")
    assert call(specs["n3ds_run_end"], verdict="PASS").cls is ResultClass.REFUSED


def test_w2_02_unknown_cannot_be_laundered_by_ending_unproven_and_starting_a_fresh_run(tmp_path):
    run, specs = rig(tmp_path)
    call(specs["n3ds_run_start"], label="a")
    run.record({"tool": "n3ds_press", "class": "UNKNOWN", "reason": "deadline", "latch": ""})
    call(specs["n3ds_run_end"], verdict="UNPROVEN")
    call(specs["n3ds_run_start"], label="b")
    run.record({"tool": "n3ds_status", "class": "OK", "reason": "", "latch": ""})
    assert call(specs["n3ds_run_end"], verdict="PASS").cls is ResultClass.REFUSED


def test_w2_03_unknown_recorded_between_runs_is_not_forgotten_by_the_next_pass(tmp_path):
    run, specs = rig(tmp_path)
    run.record({"tool": "n3ds_press", "class": "UNKNOWN", "reason": "deadline", "latch": ""})  # no run open: _norun
    call(specs["n3ds_run_start"], label="b")
    run.record({"tool": "n3ds_status", "class": "OK", "reason": "", "latch": ""})
    assert call(specs["n3ds_run_end"], verdict="PASS").cls is ResultClass.REFUSED


def test_w2_04_a_latch_that_was_set_and_cleared_inside_the_run_still_blocks_pass(tmp_path):
    run, specs = rig(tmp_path)
    call(specs["n3ds_run_start"], label="a")
    run.record({"tool": "n3ds_press", "class": "FAILED", "reason": "x", "latch": "combo lost"})
    run.record({"tool": "n3ds_status", "class": "OK", "reason": "", "latch": ""})  # user cleared it with c
    assert call(specs["n3ds_run_end"], verdict="PASS").cls is ResultClass.REFUSED


def test_w2_05_local_latch_has_no_fail_open_default():
    import inspect

    default = inspect.signature(build_run_tools).parameters["local_latch"].default
    assert default is inspect.Parameter.empty, "a wiring that forgets local_latch silently never sees the on-disk latch"


# ---- decision 1: crash recovery ------------------------------------------------------------
def test_w2_06_marker_identifies_its_owner_beyond_a_bare_pid(tmp_path):
    """pid reuse: a dead server's pid taken by an unrelated live process blocks every run forever."""
    store = make(tmp_path, pid=4242)
    store.start("a")
    marker = json.loads((tmp_path / "runs" / ".open.json").read_text())
    assert set(marker) - {"folder", "pid"}, f"marker {marker} has only the pid: nothing tells a reused pid from the owner"


def test_w2_07_a_second_store_in_the_same_process_does_not_end_the_first_ones_run(tmp_path):
    first = make(tmp_path)
    first.start("a")
    first.record({"tool": "t", "class": "OK"})
    second = make(tmp_path)  # same os.getpid(): "owner != self._pid" is False, so the live run is treated as stale
    with pytest.raises(RunRefused):
        second.start("b")
    assert '"event":"end"' not in tpath(first).read_text()


@pytest.mark.parametrize("pid", [10**30, -(10**30), True, 2**31])
def test_w2_08_a_corrupt_marker_pid_never_crashes_start(tmp_path, pid):
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / ".open.json").write_text(json.dumps({"folder": "x", "pid": pid}))
    try:
        make(tmp_path).start("fine")
    except RunRefused:
        pass  # a refusal is acceptable; an OverflowError out of os.kill is not


def test_w2_09_run_owned_refusal_names_the_marker_so_the_user_can_clear_it(tmp_path):
    make(tmp_path, pid=111).start("live")
    with pytest.raises(RunRefused) as err:
        make(tmp_path, pid=222).start("mine")
    assert ".open.json" in err.value.text


def test_w2_10_recovery_appends_the_end_line_on_a_fresh_row_after_a_torn_tail(tmp_path):
    clock = FakeClock()
    crashed = make(tmp_path, clock, pid=111)
    crashed.start("crash")
    path = tpath(crashed)
    with path.open("a") as handle:
        handle.write('{"event":"own_file","act')  # the process died mid-line: no newline
    crash(crashed)
    make(tmp_path, clock, pid=222).start("after")
    last = path.read_text().splitlines()[-1]
    assert json.loads(last)["event"] == "end"


def test_w2_11_recovery_is_not_fooled_by_an_end_event_text_inside_call_args(tmp_path):
    clock = FakeClock()
    crashed = make(tmp_path, clock, pid=111)
    crashed.start("crash")
    crashed.record({"tool": "n3ds_write", "args": {"note": {"event": "end"}}, "class": "OK"})
    crash(crashed)
    make(tmp_path, clock, pid=222).start("after")
    verdicts = [json.loads(r) for r in tpath(crashed).read_text().splitlines() if r.strip()]
    assert verdicts[-1].get("event") == "end"


# ---- decision 4: durability, tamper detection -----------------------------------------------
def test_w2_12_a_transcript_deleted_mid_run_is_not_silently_replaced_by_an_unlinked_inode(tmp_path):
    store = make(tmp_path)
    store.start("a")
    path = tpath(store)
    path.unlink()  # e.g. a sub-agent's `rm -rf runs/*`
    try:
        store.record({"tool": "t", "class": "UNKNOWN"})
    except RecordError:
        return
    assert path.exists() and "UNKNOWN" in path.read_text(), "the line went to a deleted inode and nobody was told"


def test_w2_13_truncating_the_last_lines_is_detected_by_integrity(tmp_path):
    store = make(tmp_path)
    store.start("a")
    for n in range(3):
        store.record({"event": "own_file", "action": "created", "path": f"sdmc:/3ds-mcp/{n}"})
    path = tpath(store)
    path.write_text("\n".join(path.read_text().splitlines()[:-2]) + "\n")  # drop the last two lines
    assert store.integrity()["ok"] is False


def test_w2_14_records_fails_closed_when_a_line_was_deleted(tmp_path):
    """Deleting the 'removed' line of a file makes lane F believe the file is still its own."""
    store = make(tmp_path)
    store.start("a")
    store.record({"event": "own_file", "action": "created", "path": "sdmc:/3ds-mcp/a"})
    store.record({"event": "own_file", "action": "removed", "path": "sdmc:/3ds-mcp/a"})
    store.record({"event": "own_file", "action": "created", "path": "sdmc:/3ds-mcp/b"})
    path = tpath(store)
    rows = path.read_text().splitlines()
    path.write_text("\n".join(rows[:2] + rows[3:]) + "\n")  # drop seq 2, the 'removed'
    assert store.integrity()["gaps"] == [2]
    with pytest.raises(TranscriptBroken):  # was: returned []; decision 10 makes the refusal explicit
        store.records("own_file")


def test_w2_15_a_failed_fsync_does_not_leave_a_visible_line_with_a_reused_seq(tmp_path, monkeypatch):
    store = make(tmp_path)
    store.start("a")
    real = os.fsync
    state = {"n": 0}

    def flaky(fd):
        state["n"] += 1
        if state["n"] == 1:
            raise OSError(5, "EIO")
        return real(fd)

    monkeypatch.setattr(os, "fsync", flaky)
    with pytest.raises(RecordError):
        store.record({"event": "own_file", "action": "created", "path": "sdmc:/3ds-mcp/a"})
    with pytest.raises(RecordError):  # decision 11 (was: the second record succeeded): the store is broken
        store.record({"event": "own_file", "action": "created", "path": "sdmc:/3ds-mcp/b"})
    monkeypatch.setattr(os, "fsync", real)
    seqs = [json.loads(r)["_seq"] for r in tpath(store).read_text().splitlines() if r.strip()]
    assert len(seqs) == len(set(seqs)), f"seq reused after a failed record: {seqs}; the second line is dropped by records()"


def test_w2_16_creating_the_run_fsyncs_the_directory(tmp_path, monkeypatch):
    kinds: list[bool] = []
    real = os.fsync

    def spy(fd):
        kinds.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        return real(fd)

    monkeypatch.setattr(os, "fsync", spy)
    make(tmp_path).start("a")
    assert any(kinds), "no directory fsync: after power loss the run folder / .open.json entry can vanish"


def test_w2_17_symlinked_runs_dir_and_folder_names_are_not_followed(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    (state / "runs").symlink_to(elsewhere)
    with pytest.raises((RunRefused, RecordError)):
        make(state).start("a")
    assert list(elsewhere.iterdir()) == []


# ---- decision 5: redaction, decision 6: truncation -----------------------------------------
def test_w2_18_secret_named_keys_the_substring_list_misses(tmp_path):
    store = make(tmp_path)
    store.start("a")
    secrets_ = {"passphrase": "p1", "api-key": "p2", "pwd": "p3", "cookie": "p4", "bearer": "p5", "ftp_url": "ftp://u:p6@h/x"}
    store.record({"tool": "t", "args": secrets_, "params": {"pin": {"value": "p7", "source": "caller"}}})
    text = tpath(store).read_text()
    leaked = [f"p{n}" for n in range(1, 8) if f'"p{n}"' in text or f"p{n}@" in text]
    assert leaked == [], f"unredacted: {leaked}"


def test_w2_19_redaction_does_not_hide_evidence_in_innocent_keys(tmp_path):
    store = make(tmp_path)
    store.start("a")
    keep = {"exit_code": 1, "status_code": 404, "opcode": 7, "barcode": "123", "author": "me", "auth_ok": True, "tokens": 5}
    store.record({"tool": "t", "args": keep, "params": {}})
    row = json.loads(tpath(store).read_text().splitlines()[-1])
    assert {k: v for k, v in row["args"].items() if v == "[redacted]"} == {}, "evidence replaced by [redacted]"


def test_w2_20_the_real_home_path_and_username_are_not_written(tmp_path, monkeypatch):
    home = tmp_path / "Users" / "zzuser"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    store = make(tmp_path)
    store.start("a")
    store.record({"tool": "n3ds_install", "args": {"path": str(home / "build" / "app.cia")}, "class": "OK"})
    assert "zzuser" not in tpath(store).read_text()


def test_w2_21_truncating_big_args_keeps_the_scalar_keys_that_say_what_was_touched(tmp_path):
    store = make(tmp_path)
    store.start("a")
    store.record({"tool": "n3ds_put", "args": {"path": "sdmc:/3ds-mcp/f.bin", "a": "x" * 20000}, "class": "OK"})
    row = json.loads(tpath(store).read_text().splitlines()[-1])
    assert "sdmc:/3ds-mcp/f.bin" in json.dumps(row["args"]), f"the whole args dict became {row['args']!r}"


def test_w2_22_caller_cannot_set_the_truncation_markers(tmp_path):
    store = make(tmp_path)
    store.start("a")
    # decision 17 (was: silently overwritten): a reserved top-level key is refused, and nothing reaches the file
    for forged in ({"_truncated": True}, {"_original_bytes": 1}, {"_luma": "forged"}):
        with pytest.raises(RecordError):
            store.record({"tool": "t", "class": "OK", **forged})
    rows = [json.loads(r) for r in tpath(store).read_text().splitlines()]
    assert len(rows) == 1 and "_truncated" not in rows[0] and rows[0].get("_luma") != "forged"


# ---- clock: decisions 7 and 8 ---------------------------------------------------------------
class World:
    def __init__(self, offset_ms: float = 5000.0, drift_ppm: float = 0.0) -> None:
        self.clock = FakeClock()
        self.offset_ms = offset_ms
        self.drift_ppm = drift_ppm

    def store(self, path: Path, boot: str = "boot-A") -> ClockStore:
        return ClockStore(path, max_age_s=1800.0, wall=self.clock.wall, mono=self.clock.mono, boot_id=lambda: boot)

    def sample(self, extra_ms: float = 0.0) -> ClockSample:
        return ClockSample(self.offset_ms + extra_ms, "shot", self.clock.mono())

    def tick(self, seconds: float) -> None:
        self.clock.advance(seconds)
        self.offset_ms += seconds * self.drift_ppm / 1000.0


def err_ms(world: World, est) -> float:
    return abs((est.utc - world.clock.wall()) * 1000.0 - world.offset_ms)


def test_w2_23_one_outlier_below_the_jump_bound_must_not_wipe_a_good_fit_and_mislead_the_window(tmp_path):
    world = World()
    store = world.store(tmp_path)
    for _ in range(6):
        store.add_sample(world.sample())
        world.tick(5)
    store.add_sample(world.sample(extra_ms=1500.0))  # one misread name: > JUMP_MS, < 366 days
    est = store.console_time()
    assert est is not None and err_ms(world, est) <= store.window_ms()


def test_w2_24_window_covers_drift_since_the_last_sample(tmp_path):
    world = World(drift_ppm=100.0)
    store = world.store(tmp_path)
    for _ in range(15):  # a burst of shots
        store.add_sample(world.sample())
        world.tick(1)
    world.tick(28 * 60)
    store.add_sample(world.sample())  # one late sample; the mean is still dominated by the burst
    est = store.console_time()
    assert est is not None and err_ms(world, est) <= store.window_ms()


def test_w2_25_a_host_wall_step_does_not_leave_a_narrow_window_on_a_wrong_estimate(tmp_path):
    world = World()
    store = world.store(tmp_path)
    for _ in range(5):
        store.add_sample(world.sample())
        world.tick(2)
    world.clock.base_wall += 5.0  # NTP step / user set the time: wall moves, monotonic does not
    est = store.console_time()
    # the console clock did not move, so its true time is still the un-stepped wall plus the offset
    truth_utc = world.clock.wall() - 5.0 + world.offset_ms / 1000.0
    assert est is None or abs(est.utc - truth_utc) * 1000.0 <= (store.window_ms() or 0.0)


def test_w2_26_host_sleep_makes_the_samples_stale_even_though_monotonic_stood_still(tmp_path):
    """macOS time.monotonic is mach_absolute_time (no sleep time). After a 2 h sleep the samples look 0 s old."""
    world = World()
    store = world.store(tmp_path)
    for _ in range(4):
        store.add_sample(world.sample())
        world.tick(2)
    world.clock.base_wall += 2 * 3600.0
    assert store.console_time() is None


def test_w2_27_three_copies_of_one_measurement_do_not_narrow_the_window(tmp_path):
    world = World()
    store = world.store(tmp_path)
    one = world.sample()
    for _ in range(3):
        store.add_sample(one)
    # decision 18/21: copies are deduplicated to one sample, and fewer than three inliers means NO estimate
    # (was: the wide window). The old expectation described the pre-fix model.
    assert store.sample_count() == 1 and store.window_ms() is None and store.console_time() is None


def test_w2_28_a_loaded_file_is_capped_to_max_samples(tmp_path):
    world = World()
    world.store(tmp_path).add_sample(world.sample())
    doc = json.loads((tmp_path / "clock.json").read_text())
    doc["samples"] = [dict(doc["samples"][0]) for _ in range(500)]
    (tmp_path / "clock.json").write_text(json.dumps(doc))
    assert world.store(tmp_path).sample_count() <= ck.MAX_SAMPLES
