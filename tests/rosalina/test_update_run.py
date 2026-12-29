"""AU4c2: the update run (`autoupdate.run_flow`) against a stateful scripted console (f1 to f9, f11) and `rosalina update --apply`
(f10, in test_update_apply.py). Throwaway keys, loopback only, a fast clock."""

import io
import json
import threading

import pytest

from tests.link.scripted import status_payload
from tests.rosalina.test_cxi import make_file
from tests.rosalina.test_install import pinned_cap  # noqa: F401 - autouse
from tests.link.waitclock import WaitClock, line_now
from tests.rosalina.update_console import SCALE, Sim
from threeds_mcp import config
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.frames import TrialState as S
from threeds_mcp.rosalina import autoupdate, install, updatecmds
from threeds_mcp.rosalina.ledger import BuildRow, LedgerStore, OpenRow
from threeds_mcp.server import latchfiles

OLD_SHA = "ab" * 32
OLD4 = bytes.fromhex("abababab")
FROZEN = "7e" * 32
OLD_BUILD, NEW_BUILD = 266, 267


def write_new_build(directory):
    from tests.rosalina.test_cxi import CAP

    directory.mkdir(parents=True, exist_ok=True)
    data = bytearray(make_file(0x6000))
    data[0x800] = 0x2B
    data = bytes(data)
    (directory / "rosalina-debug-auto-pack.cxi").write_bytes(data)
    import hashlib

    manifest = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "size_cap": CAP, "build_number": NEW_BUILD,
                "debug_switches": ["MCP_AUTO_UPDATE"], "pack": "x", "debug_set": "auto", "host_tests": "ran", "link_tests": "ran",
                "source_commit": "abc123", "tree_clean": "yes", "frozen_missing": [], "frozen_key": FROZEN}
    (directory / "MANIFEST-debug-auto-pack.json").write_text(json.dumps(manifest), encoding="utf-8")
    return install.load_build(directory, False, "auto-pack")


class World:
    def __init__(self, tmp_path, cid=config.ONE_CONSOLE_ID):
        self.cid = cid
        self.build_dir = tmp_path / "build"
        self.build = write_new_build(self.build_dir)
        self.sim = Sim(running=OLD4, build=OLD_BUILD)
        self.store = LedgerStore(config.console_state_dir(cid))
        self.store.add_running(BuildRow(OLD_BUILD, OLD_SHA, FROZEN, "auto-pack", 1.0))
        self.neutral = 0
        self.links: list[link.Link] = []
        self.said: list[str] = []
        self.asked: list[tuple[int, int]] = []

    def link(self):
        def step():
            self.neutral += 1
            return 3

        lk = link.Link(self.sim.target(), clock=WaitClock(SCALE), io_timeout=5.0, neutral_step=step)
        self.links.append(lk)
        return lk

    def run(self, *, sitting=False, no_commit=False, yes=True, lk=None, at_prompt=None):
        def confirm(old, new):
            self.asked.append((old.build, new.build))
            if at_prompt is not None:
                at_prompt(self.sim)  # what happens to the console while the person reads and types
            return yes

        return autoupdate.run_flow(lk or self.link(), self.build, self.store, sitting=sitting, no_commit=no_commit, confirm=confirm,
                                   say=self.said.append, now=lambda: 1_700_000_000.0)

    def ledger(self):
        return self.store.read()

    def latch(self):
        return latchfiles.read_latch(config.console_state_dir(self.cid))


@pytest.fixture(autouse=True)
def short_watch(monkeypatch):
    """The watch's 660 s (and 300 s more) are 120 s and 30 s here; every other wait keeps its own length."""
    monkeypatch.setattr(autoupdate, "WATCH_S", 120.0)
    monkeypatch.setattr(autoupdate, "WATCH_MORE_S", 30.0)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    for lk in w.links:
        lk.close()
    w.sim.stop()


def test_f1_a_good_run_sends_the_frames_in_order_and_ends_with_the_new_module_running(world):
    out = world.run()
    sim = world.sim
    sent = [n for n in sim.seen if n not in ("STATUS", "PING", "FS_STAT", "FS_READ")]
    assert (out.kind, out.code) == (ResultKind.OK, "updated"), (out, sim.seen, sim.staged is None, sim.new_sha4)
    assert sent[:5] == ["SELF_UPDATE", "KEEP_AWAKE", "APPLY", "REBOOT", "KEEP_AWAKE"], sent
    assert sent[-1] == "COMMIT" and [n for n in sent if n in ("APPLY", "COMMIT", "REBOOT")] == ["APPLY", "REBOOT", "COMMIT"]
    assert sent.count("FS_WRITE") == 1 and {"SHOT", "ARM", "DISARM", "FS_HASH", "FS_DELETE"} <= set(sent)
    ledger = world.ledger()
    assert ledger.open is None and ledger.running.build == NEW_BUILD and world.latch() is None
    assert world.asked == [(OLD_BUILD, NEW_BUILD)]


def ends_with(world, out, kind, code):
    assert (out.kind, out.code) == (kind, code), out


def times(sim, name):
    return sim.times.get(name, [])


# f2: "updated" only from a fresh read
def test_f2_a_commit_that_is_never_confirmed_by_a_read_is_unknown_and_latches(world):
    sim = world.sim
    sim.hooks["COMMIT"] = lambda s: setattr(s, "status_fn", lambda _s: None)  # every later STATUS is lost
    out = world.run()
    ends_with(world, out, ResultKind.UNKNOWN, "silent")
    assert world.ledger().open is not None and world.ledger().running.build == OLD_BUILD
    assert world.latch() is not None and sim.count("COMMIT") == 1


# f3: the restart the console owes
def test_f3_a_rollback_that_owes_a_restart_asks_twice_and_stays_open(world):
    sim = world.sim
    sim.title = None  # an auto build never shows the title: the answer "running_title" is not believed at once

    def rolled_back(s):
        s.state, s.running, s.build, s.result, s.boots = int(S.ROLLED_BACK), OLD4, OLD_BUILD, 2, 0

    sim.after_reboot = rolled_back
    sim.modes["REBOOT"] = ["ok", "running_title"]
    out = world.run()
    ends_with(world, out, ResultKind.FAILED, "restart_owed")
    assert sim.count("REBOOT") == 3 and 55 <= times(sim, "REBOOT")[2] - times(sim, "REBOOT")[1] <= 75
    assert world.ledger().open is not None and world.latch() is None


def test_f3_rollback_owed_that_restarts_by_itself_sends_no_reboot_and_is_a_rollback(world):
    sim = world.sim
    owed = {}

    def going_back(s):
        s.state, s.result = int(S.ROLLBACK_OWED), 0
        owed["at"] = line_now()

    def status(s):
        if "at" in owed and line_now() - owed["at"] >= 30 and s.state == int(S.ROLLBACK_OWED):
            s.state, s.running, s.build, s.result, s.boots, s.boot = int(S.NONE), OLD4, OLD_BUILD, 2, 0, s.boot + 1
        return s.payload()

    sim.after_reboot = going_back
    sim.status_fn = status
    out = world.run()
    ends_with(world, out, ResultKind.FAILED, "rolled_back")
    assert sim.count("REBOOT") == 1
    assert [r.cause for r in world.ledger().rollbacks] == ["timer"] and world.ledger().open is None


# f4
@pytest.mark.parametrize("state, code, stop", [(S.STUCK, "trial_stuck", True), (S.ESCAPED, "trial_escaped", False)])
def test_f4_stuck_and_escaped_end_by_their_code_and_no_commit_is_sent(world, state, code, stop):
    def moved(s):
        s.state = int(state)
        s.stuck = 2

    world.sim.after_reboot = moved
    out = world.run()
    ends_with(world, out, ResultKind.FAILED, code)
    assert world.sim.count("COMMIT") == 0
    assert (world.ledger().stop is not None) is stop


def test_f4_a_module_that_is_neither_old_nor_new_is_foreign_and_unknown(world):
    def moved(s):
        s.state, s.running = int(S.NONE), bytes.fromhex("01020304")

    world.sim.after_reboot = moved
    out = world.run()
    ends_with(world, out, ResultKind.UNKNOWN, "other_module")
    assert world.sim.count("COMMIT") == 0 and world.latch() is not None


# 0 boots straight after the restart
def test_a_fresh_pending_with_zero_boots_is_read_again_and_not_judged_at_once(world):
    sim = world.sim
    sim.boots_after_restart = 0
    reads = {"n": 0}

    def count(s):
        if s.state == int(S.PENDING) and s.boots == 0:
            reads["n"] += 1
            if reads["n"] >= 3:
                s.boots = 1  # the console counts the boot a little late

    sim.hooks["STATUS"] = count
    out = world.run()
    ends_with(world, out, ResultKind.OK, "updated")
    assert reads["n"] >= 3 and sim.count("COMMIT") == 1


def pending_forever(s):
    s.status_fn = lambda sim: (setattr(sim, "state", int(S.PENDING)), setattr(sim, "boots", 1), sim.payload())[-1]


# f5: a break after the apply
def test_f5_a_break_after_the_apply_is_unknown_latches_keeps_open_and_a_second_run_sends_no_stage(world, monkeypatch):
    real = autoupdate.FsOps.update_apply

    def broken(self, *a, **k):
        real(self, *a, **k)
        raise RuntimeError("boom")

    with monkeypatch.context() as m:
        m.setattr(autoupdate.FsOps, "update_apply", broken)
        out = world.run()
    ends_with(world, out, ResultKind.UNKNOWN, "interrupted")
    sim = world.sim
    assert world.latch() is not None and world.ledger().open is not None
    assert sim.count("APPLY") == 1 and sim.count("REBOOT") == 0
    again = world.run()  # the console reads APPLIED: the update record is open, nothing new is sent
    ends_with(world, again, ResultKind.FAILED, "restart_owed_new")
    assert sim.count("SELF_UPDATE") == 1 and sim.count("APPLY") == 1 and sim.count("REBOOT") == 0 and world.asked == [(OLD_BUILD, NEW_BUILD)]


def test_f5_an_open_update_that_the_console_never_applied_is_settled_and_the_run_goes_on(world):
    row = OpenRow("abababab", BuildRow(NEW_BUILD, "cd" * 32, FROZEN, "auto-pack", 1.0), BuildRow(OLD_BUILD, OLD_SHA, FROZEN,
                             "auto-pack", 1.0), 10.0, "apply", False, world.sim.boot, None)
    world.store.open_update(new=row.new, old=row.old, old_sha4=row.old_sha4, now=10.0, step="apply", sitting=False, boot_count=world.sim.boot,
                            result_file=None)
    out = world.run()
    ends_with(world, out, ResultKind.OK, "updated")
    assert world.sim.count("SELF_UPDATE") == 1 and world.sim.count("COMMIT") == 1 and world.ledger().rollbacks == ()


# f6
def test_f6_an_apply_refused_for_the_running_title_says_an_app_may_be_open_clears_open_and_sends_no_restart(world):
    world.sim.title = None
    world.sim.modes["APPLY"] = [("err", int(frames.ErrorCode.RUNNING_TITLE), 0)]
    out = world.run()
    ends_with(world, out, ResultKind.FAILED, "running_title")
    assert "an app is open, or the console could not tell" in out.text
    assert world.ledger().open is None and world.sim.count("REBOOT") == 0 and world.latch() is None


# f7
def test_f7_keep_awake_not_ok_before_the_apply_sends_no_apply_and_writes_no_open_row(world):
    world.sim.modes["KEEP_AWAKE"] = [("err", int(frames.ErrorCode.PERM_OFF), 0)]
    out = world.run()
    assert out.kind in (ResultKind.FAILED, ResultKind.REFUSED), out
    assert world.sim.count("APPLY") == 0 and world.ledger().open is None


def test_f7_keep_awake_not_ok_after_the_restart_sends_no_commit_and_watches(world):
    world.sim.modes["KEEP_AWAKE"] = ["ok", ("err", int(frames.ErrorCode.PERM_OFF), 0)]
    out = world.run()
    assert out.kind is ResultKind.UNKNOWN and world.sim.count("COMMIT") == 0 and world.ledger().open is not None


# f8
def test_f8_a_restart_that_never_arrived_is_asked_once_more(world):
    world.sim.modes["REBOOT"] = ["not_received", "ok"]
    out = world.run()
    ends_with(world, out, ResultKind.OK, "updated")
    assert world.sim.count("REBOOT") == 2


def test_f8_a_restart_the_console_does_not_take_is_failed_and_does_not_speak_of_an_app(world):
    world.sim.modes["REBOOT"] = [("err", int(frames.ErrorCode.IO), 0)]
    out = world.run()
    ends_with(world, out, ResultKind.FAILED, "restart_not_taken")
    assert "app" not in out.text and world.ledger().open is not None and world.sim.count("REBOOT") == 1


# f9
def test_f9_a_commit_whose_reply_is_lost_while_pending_is_sent_twice_and_never_a_third_time(world):
    world.sim.modes["COMMIT"] = ["lost_pending"]
    out = world.run()
    assert out.kind is ResultKind.UNKNOWN, out
    assert world.sim.count("COMMIT") == 2 and world.ledger().open is not None


# f11
def test_f11_a_state_that_stays_pending_ends_at_the_cap_unsettled(world, monkeypatch):
    monkeypatch.setattr(autoupdate, "RUN_CAP_S", 100.0)
    world.sim.hooks["REBOOT"] = pending_forever
    began = line_now()
    out = world.run()
    ends_with(world, out, ResultKind.UNKNOWN, "unsettled")
    assert line_now() - began < 100 + 40 and world.ledger().open is not None and world.latch() is not None


# the real module answers STATUS during an apply with state 7 and a sha of four zero bytes
def applying_zeros(s):
    keep = (s.state, s.running)
    s.state, s.running = int(S.APPLYING), bytes(4)
    try:
        return s.payload()
    finally:
        s.state, s.running = keep


def test_an_apply_that_shows_state_7_with_a_zero_sha_for_a_while_goes_on_and_sends_one_apply(world):
    sim = world.sim
    sim.modes["APPLY"] = ["lost"]
    reads = {"n": 0}

    def status(s):
        if s.state == int(S.APPLIED) and reads["n"] < 2:
            reads["n"] += 1
            return applying_zeros(s)
        return s.payload()

    sim.status_fn = status
    out = world.run()
    ends_with(world, out, ResultKind.OK, "updated")
    assert sim.count("APPLY") == 1 and reads["n"] == 2


def test_an_apply_that_never_leaves_state_7_is_unknown_without_a_restart_and_without_the_power_text(world):
    sim = world.sim
    sim.modes["APPLY"] = ["lost"]
    sim.hooks["APPLY"] = lambda s: setattr(s, "status_fn", applying_zeros)
    out = world.run()
    assert out.kind is ResultKind.UNKNOWN and "POWER" not in out.text, out
    assert sim.count("APPLY") == 1 and sim.count("REBOOT") == 0 and world.ledger().open is not None and world.latch() is not None


def test_a_second_run_that_reads_state_7_with_a_zero_sha_sends_nothing_and_keeps_the_record_open(world):
    sim = world.sim
    world.store.open_update(new=BuildRow(NEW_BUILD, "cd" * 32, FROZEN, "auto-pack", 1.0), old=BuildRow(OLD_BUILD, OLD_SHA, FROZEN,
                            "auto-pack", 1.0), old_sha4="abababab", now=10.0, step="apply", sitting=False, boot_count=sim.boot, result_file=None)
    sim.status_fn = applying_zeros
    out = world.run()
    assert out.code == "unsettled" and "POWER" not in out.text, out
    assert sim.count("SELF_UPDATE") == 0 and sim.count("APPLY") == 0 and sim.count("REBOOT") == 0 and world.ledger().open is not None


# AU4-JOIN: the places the review's fixes (m1, m3) meet the update run
def break_after_apply(monkeypatch):
    real = autoupdate.FsOps.update_apply

    def broken(self, *a, **k):
        real(self, *a, **k)
        raise RuntimeError("boom")

    monkeypatch.setattr(autoupdate.FsOps, "update_apply", broken)


def test_the_open_row_keeps_the_result_byte_read_before_the_apply(world, monkeypatch):
    world.sim.result = 3
    break_after_apply(monkeypatch)
    ends_with(world, world.run(), ResultKind.UNKNOWN, "interrupted")
    assert world.ledger().open.before_trial_result == 3


def open_not_applied(world):
    world.store.open_update(new=BuildRow(NEW_BUILD, "cd" * 32, FROZEN, "auto-pack", 1.0), old=BuildRow(OLD_BUILD, OLD_SHA, FROZEN,
                            "auto-pack", 1.0), old_sha4="abababab", now=10.0, step="apply", sitting=False, boot_count=world.sim.boot,
                            result_file=None)


def test_an_open_update_that_reads_not_applied_is_settled_by_a_stat_before_anything_is_staged(world, monkeypatch):
    open_not_applied(world)
    real = autoupdate.settle_by_stat
    calls = []

    def spy(lk, *a, **k):
        calls.append(list(world.sim.seen))
        return real(lk, *a, **k)

    monkeypatch.setattr(autoupdate, "settle_by_stat", spy)
    ends_with(world, world.run(), ResultKind.OK, "updated")
    assert len(calls) == 1 and "SELF_UPDATE" not in calls[0] and world.sim.count("SELF_UPDATE") == 1


def test_a_stat_that_gets_no_answer_ends_unsettled_latches_and_sends_nothing(world, monkeypatch):
    open_not_applied(world)
    monkeypatch.setattr(autoupdate, "settle_by_stat", lambda lk, *a, **k: None)
    out = world.run()
    ends_with(world, out, ResultKind.UNKNOWN, "unsettled")
    sim = world.sim
    assert sim.count("SELF_UPDATE") == 0 and sim.count("APPLY") == 0 and world.ledger().open is not None and world.latch() is not None


def test_a_ledger_write_that_fails_after_the_new_module_runs_is_settled_by_reading_in_the_next_run(world, monkeypatch):
    real = autoupdate.write_end
    monkeypatch.setattr(autoupdate, "write_end", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    out = world.run()
    ends_with(world, out, ResultKind.FAILED, "ledger")
    assert world.latch() is None and world.ledger().open is not None
    sim = world.sim
    sent = (sim.count("SELF_UPDATE"), sim.count("APPLY"), sim.count("COMMIT"))
    monkeypatch.setattr(autoupdate, "write_end", real)
    again = world.run()
    assert (sim.count("SELF_UPDATE"), sim.count("APPLY")) == sent[:2], again  # settled by reading, never applied a second time
    assert world.ledger().open is None


# AU4d: the module answers BUSY (nothing done) to a file command sent right after another transfer; the health check asks again
BUSY = ("err", frames.ErrorCode.BUSY, 0)


@pytest.mark.parametrize("frame", ["FS_STAT", "FS_READ", "FS_HASH", "FS_DELETE"])
def test_a_health_file_call_that_gets_busy_twice_is_asked_again_and_the_run_goes_on(world, frame):
    world.sim.modes[frame] = [BUSY, BUSY, "ok"]
    out = world.run()
    ends_with(world, out, ResultKind.OK, "updated")
    assert world.sim.count("COMMIT") == 1


@pytest.fixture
def health_says(monkeypatch):
    """What each health check of the run returned (None = all passed)."""
    said: list[str | None] = []
    real = autoupdate._Run._health

    def spy(self, began):
        said.append(real(self, began))
        return said[-1]

    monkeypatch.setattr(autoupdate._Run, "_health", spy)
    return said


def test_a_health_file_call_that_stays_busy_fails_after_the_limit_with_its_name_and_no_commit(world, health_says):
    world.sim.modes["FS_HASH"] = [BUSY]
    world.run()
    assert health_says == ["the test file hash"]
    assert world.sim.count("COMMIT") == 0
    asked = world.sim.count("FS_HASH")
    assert 2 <= asked <= int(autoupdate.BUSY_WAIT_S / autoupdate.BUSY_POLL_S) + 2, asked  # asked again, but only for the limit


def test_a_lost_connection_in_a_health_file_call_is_not_asked_again(world, health_says):
    world.sim.modes["FS_HASH"] = ["drop"]
    world.run()
    assert health_says == ["the test file hash"]
    assert world.sim.count("COMMIT") == 0 and world.sim.count("FS_HASH") <= 2, world.sim.count("FS_HASH")


# AU4FIX2: the second review's majors
def went_back(s):
    """The console went back to the old module by itself: the timer ran out and it restarted."""
    s.state, s.running, s.build, s.result, s.boots = int(S.NONE), OLD4, OLD_BUILD, 2, 0
    s.boot += 2


def test_m1_a_restart_whose_fate_is_unknown_is_watched_to_its_end(world):
    sim = world.sim
    sim.op_state = frames.OpState.UNKNOWN
    sim.modes["REBOOT"] = ["drop"]
    sim.hooks["REBOOT"] = went_back
    out = world.run()
    ends_with(world, out, ResultKind.FAILED, "rolled_back")
    assert sim.count("REBOOT") == 1 and world.ledger().open is None and world.latch() is None
    assert [r.cause for r in world.ledger().rollbacks] == ["timer"]


def test_m1_a_refused_restart_and_then_silence_is_watched_and_ends_silent(world):
    sim = world.sim
    sim.modes["REBOOT"] = [("err", int(frames.ErrorCode.IO), 0)]
    sim.hooks["REBOOT"] = lambda s: setattr(s, "status_fn", lambda _s: None)
    out = world.run()
    ends_with(world, out, ResultKind.UNKNOWN, "silent")
    assert world.latch() is not None and world.ledger().open is not None and sim.count("REBOOT") == 1


IO_ERR = ("err", frames.ErrorCode.IO, 5)  # an apply error that does not say whether the apply ran


def test_m2_an_apply_that_never_left_the_mac_sends_no_restart_and_records_no_rollback(world, monkeypatch):
    sim = world.sim
    real = autoupdate.FsOps.update_apply

    def no_bulk(self, *a, **k):
        with monkeypatch.context() as m:
            m.setattr(self, "_bulk_client", lambda _end: None)
            got = real(self, *a, **k)
        lost = {"n": 0}

        def lose_one(s):
            lost["n"] += 1
            return None if lost["n"] == 1 else s.payload()

        sim.status_fn = lose_one
        return got

    monkeypatch.setattr(autoupdate.FsOps, "update_apply", no_bulk)
    out = world.run()
    ends_with(world, out, ResultKind.FAILED, "link_lost")
    assert "was not sent; nothing was replaced" in out.text
    assert sim.count("APPLY") == 0 and sim.count("REBOOT") == 0
    assert world.ledger().open is None and world.ledger().rollbacks == () and world.latch() is None


def on_apply_error(world, hook):
    world.sim.modes["APPLY"] = [IO_ERR]
    world.sim.hooks["APPLY"] = hook


def lose_status(s):
    s.status_fn = lambda _s: None


@pytest.mark.parametrize("seen", ["applying", "silent", "other_boot"])
def test_m2_an_apply_error_that_status_cannot_settle_is_unknown_and_sends_no_restart(world, seen):
    hook = {"applying": lambda s: setattr(s, "status_fn", applying_zeros), "silent": lose_status,
            "other_boot": lambda s: setattr(s, "boot", s.boot + 1)}[seen]
    on_apply_error(world, hook)
    out = world.run()
    ends_with(world, out, ResultKind.UNKNOWN, "apply_unsettled")
    assert world.sim.count("REBOOT") == 0 and world.ledger().open is not None and world.latch() is not None


def test_m2_an_apply_error_with_the_console_stuck_ends_stuck_and_sends_no_restart(world):
    on_apply_error(world, lambda s: (setattr(s, "state", int(S.STUCK)), setattr(s, "stuck", 2)))
    out = world.run()
    ends_with(world, out, ResultKind.FAILED, "trial_stuck")
    assert world.sim.count("REBOOT") == 0 and world.ledger().stop is not None


def applied(s):
    s.state, s.old_sha4 = int(S.APPLIED), s.running


def test_m2_an_apply_error_with_the_apply_in_place_goes_on_to_one_restart(world):
    on_apply_error(world, applied)
    out = world.run()
    ends_with(world, out, ResultKind.OK, "updated")
    assert world.sim.count("REBOOT") == 1 and world.sim.count("APPLY") == 1


@pytest.mark.parametrize("queued", [False, True])
def test_m2_an_apply_error_with_an_untouched_console_is_judged_after_a_stat(world, monkeypatch, queued):
    real = autoupdate.settle_by_stat
    calls = []

    def spy(lk, *a, **k):
        calls.append(world.sim.count("APPLY"))
        if queued:
            applied(world.sim)  # the apply was still in the worker's queue when the first STATUS was read
        return real(lk, *a, **k)

    monkeypatch.setattr(autoupdate, "settle_by_stat", spy)
    on_apply_error(world, None)
    out = world.run()
    assert calls == [1]
    if queued:
        ends_with(world, out, ResultKind.OK, "updated")
        assert world.sim.count("REBOOT") == 1
    else:
        ends_with(world, out, ResultKind.FAILED, "not_applied")
        assert world.sim.count("REBOOT") == 0 and world.ledger().open is None and world.latch() is None


def another_module(s):
    s.running, s.build, s.boot = bytes.fromhex("01020304"), 400, s.boot + 1


@pytest.mark.parametrize("change, code", [(another_module, "other_module"), (lambda s: setattr(s, "flags", 0), "auto_off"),
                                          (lambda s: setattr(s, "uptime", 5), "too_early")])
def test_m3_the_guards_are_checked_again_after_the_prompt(world, change, code):
    out = world.run(at_prompt=change)
    ends_with(world, out, ResultKind.REFUSED, code)
    assert "Nothing was sent" in out.text and world.sim.count("SELF_UPDATE") == 0 and world.ledger().open is None


def test_m3_a_console_that_no_longer_answers_after_the_prompt_is_sent_nothing(world):
    out = world.run(at_prompt=lose_status)
    ends_with(world, out, ResultKind.REFUSED, "status_unreadable")
    assert world.sim.count("SELF_UPDATE") == 0


def test_m3_a_module_that_changes_after_the_stage_is_not_applied_over(world):
    world.sim.hooks["KEEP_AWAKE"] = another_module
    out = world.run()
    ends_with(world, out, ResultKind.FAILED, "other_module")
    assert "nothing was replaced" in out.text and world.sim.count("APPLY") == 0 and world.ledger().open is None


def test_a_new_build_whose_first_digits_equal_the_running_ones_is_refused(world):
    shared = world.build.sha256[:8]
    world.sim.running = bytes.fromhex(shared)
    world.store.add_running(BuildRow(OLD_BUILD, shared + "0" * 56, FROZEN, "auto-pack", 1.0))
    out = world.run()
    ends_with(world, out, ResultKind.REFUSED, "same_digits")
    assert world.asked == [] and world.sim.count("SELF_UPDATE") == 0 and world.ledger().rollbacks == ()


# AU4FIX2 step 7 (minors 1 to 3): a BUSY is the console saying it did nothing
def busy_once(sim, frame, *after):
    """``frame`` is answered BUSY the next time it comes once the new module is on trial (then ``after``, or "ok")."""
    armed = []

    def arm(s):
        if s.state == int(S.PENDING) and not armed:
            armed.append(True)
            s.modes[frame] = [BUSY, *(after or ("ok",))]

    sim.hooks[frame] = arm


def before_frame(sim, name):
    """For every ``name`` frame: what came just before it, STATUS apart (an FS_STAT with its path)."""
    out = []
    for i, seen in enumerate(sim.seen):
        if seen == name:
            j = next(k for k in range(i - 1, -1, -1) if sim.seen[k] != "STATUS")
            out.append((sim.seen[j], sim.stat_paths.get(j)))
    return out


@pytest.mark.parametrize("frame", ["SELF_UPDATE", "APPLY", "COMMIT"])
def test_m7_a_drain_stat_comes_right_before_the_frame(world, frame):
    ends_with(world, world.run(), ResultKind.OK, "updated")
    assert before_frame(world.sim, frame) == [("FS_STAT", "/3ds-mcp")]


@pytest.mark.parametrize("frame, comes_after", [("APPLY", ("FS_STAT", "FS_READ")), ("COMMIT", ("DISARM",))])
def test_m7_the_drain_is_asked_again_while_busy_and_then_the_frame_goes_once(world, frame, comes_after):
    armed = []

    def on_the_drain(s):  # the FS_STAT that follows the digit file (APPLY) or the last check (COMMIT) is the drain
        last = ([""] + [n for n in s.seen[:-1] if n != "STATUS"])[-1]
        if s.staged is not None and last in comes_after and not armed:
            armed.append(True)
            s.modes["FS_STAT"] = [BUSY, BUSY, "ok"]

    world.sim.hooks["FS_STAT"] = on_the_drain
    ends_with(world, world.run(), ResultKind.OK, "updated")
    sim = world.sim
    at = sim.seen.index(frame)
    assert armed and sim.count(frame) == 1 and [n for n in sim.seen[:at] if n != "STATUS"][-3:] == ["FS_STAT"] * 3


@pytest.mark.parametrize("frame", ["APPLY", "COMMIT"])
def test_m7_an_answered_busy_is_drained_and_sent_once_more(world, frame):
    world.sim.modes[frame] = [BUSY, "ok"]
    ends_with(world, world.run(), ResultKind.OK, "updated")
    assert world.sim.count(frame) == 2 and before_frame(world.sim, frame) == [("FS_STAT", "/3ds-mcp")] * 2


def test_m7_a_second_busy_to_the_apply_is_final(world):
    world.sim.modes["APPLY"] = [BUSY]
    out = world.run()
    ends_with(world, out, ResultKind.FAILED, "busy")
    assert world.sim.count("APPLY") == 2 and world.sim.count("REBOOT") == 0 and world.ledger().open is None


def test_m7_a_second_busy_to_the_commit_is_final(world):
    world.sim.modes["COMMIT"] = [BUSY]
    world.run()
    assert world.sim.count("COMMIT") == 2


@pytest.mark.parametrize("modes, frame", [(["lost"], "APPLY"), (["lost_done"], "COMMIT")])
def test_m7_a_lost_reply_is_never_followed_by_a_second_send(world, modes, frame):
    world.sim.modes[frame] = list(modes)
    ends_with(world, world.run(), ResultKind.OK, "updated")
    assert world.sim.count(frame) == 1


def test_m7_a_busy_and_then_a_lost_commit_is_not_sent_a_third_time(world):
    world.sim.modes["COMMIT"] = [BUSY, "lost_pending"]
    world.run()
    assert world.sim.count("COMMIT") == 2


def test_m7_self_update_answered_busy_is_never_sent_again(world):
    world.sim.modes["SELF_UPDATE"] = [BUSY, "ok"]
    out = world.run()
    ends_with(world, out, ResultKind.FAILED, "busy")
    assert world.sim.count("SELF_UPDATE") == 1 and world.sim.count("APPLY") == 0


@pytest.mark.parametrize("frame", ["SHOT", "FS_WRITE", "FS_DELETE", "FS_STAT", "ARM", "DISARM", "KEEP_AWAKE", "FS_HASH", "FS_READ"])
def test_m7_one_busy_in_the_health_check_keeps_the_good_trial(world, health_says, frame):
    busy_once(world.sim, frame)
    out = world.run()
    ends_with(world, out, ResultKind.OK, "updated")
    assert health_says == [None] and world.sim.count("COMMIT") == 1


def restarted_with_the_digit(s):
    """The console went back and only the update-result file still says why."""
    s.state, s.running, s.build, s.result, s.boots = int(S.NONE), OLD4, OLD_BUILD, 0, 0
    s.boot += 1
    s.files[autoupdate.RESULT_FILE] = b"2"
    s.modes["FS_STAT"] = [BUSY, "ok"]


def test_m7_a_busy_read_of_the_result_file_is_asked_again_in_the_run(world):
    world.sim.after_reboot = restarted_with_the_digit
    ends_with(world, world.run(), ResultKind.FAILED, "rolled_back")
    assert [r.cause for r in world.ledger().rollbacks] == ["timer"]


def test_m7_settle_reads_a_busy_result_file_again(world):
    open_not_applied(world)
    restarted_with_the_digit(world.sim)
    out, err = io.StringIO(), io.StringIO()
    updatecmds.run_settle(out, err, target=world.sim.target(), is_tty=True, link_factory=lambda _t: world.link(), now=lambda: 1_700_000_000.0)
    assert [r.cause for r in world.ledger().rollbacks] == ["timer"], err.getvalue()


# AU4FIX2 step 8 (minor 4): the watch's ``not_applied`` rests on a stat too
def old_module_no_restart(world):
    """The restart's fate is unknown and STATUS then reads the old module with the same boot count."""
    sim = world.sim
    sim.op_state = frames.OpState.UNKNOWN
    sim.modes["REBOOT"] = ["drop"]
    sim.hooks["REBOOT"] = lambda s: (setattr(s, "state", int(S.NONE)), setattr(s, "running", OLD4), setattr(s, "build", OLD_BUILD))


def test_m8_a_silent_stat_in_the_watch_is_unknown_and_keeps_the_record(world, monkeypatch):
    old_module_no_restart(world)
    monkeypatch.setattr(autoupdate, "settle_by_stat", lambda lk, *a, **k: None)
    ends_with(world, world.run(), ResultKind.UNKNOWN, "unsettled")
    assert world.ledger().open is not None and world.latch() is not None


def test_m8_the_watch_judges_again_after_the_stat(world, monkeypatch):
    old_module_no_restart(world)
    real = autoupdate.settle_by_stat

    def spy(lk, *a, **k):
        applied(world.sim)  # the apply was still queued when the first STATUS was read
        return real(lk, *a, **k)

    monkeypatch.setattr(autoupdate, "settle_by_stat", spy)
    ends_with(world, world.run(), ResultKind.FAILED, "restart_owed_new")
    assert world.ledger().open is not None and world.sim.count("REBOOT") == 1


# AU4FIX2 step 9 (minors 6 and 7): the commit is for the checked start only; an UNKNOWN in the health check latches
def restarted_again(s):
    s.boot += 1


@pytest.mark.parametrize("frame,modes,commits", [("FS_HASH", {}, 0), ("COMMIT", {"COMMIT": ["lost_pending"]}, 1)])
def test_m9_a_restart_during_the_trial_stops_the_commit(world, frame, modes, commits):
    world.sim.modes.update(modes)
    world.sim.hooks[frame] = restarted_again
    out = world.run()
    assert out.kind is not ResultKind.OK and world.sim.count("COMMIT") == commits, (out, world.sim.seen)
    assert world.ledger().open is not None or out.code == "rolled_back"


@pytest.mark.parametrize("frame", ["ARM", "DISARM"])
def test_m9_an_unknown_arm_or_disarm_latches_and_no_commit_follows(world, health_says, frame):
    sim = world.sim
    sim.modes[frame] = ["drop"]
    sim.hooks[frame] = lambda s: setattr(s, "op_state", frames.OpState.UNKNOWN)

    def back_after(s):  # the watch then ends FAILED, so only the health check can have latched
        if frame in s.seen and s.state == int(S.PENDING):
            went_back(s)

    sim.hooks["STATUS"] = back_after
    out = world.run()
    assert health_says and health_says[0] is not None and sim.count("COMMIT") == 0, (out, sim.seen)
    assert sim.count(frame) == 1 and world.latch() is not None  # never sent again after an UNKNOWN
    ends_with(world, out, ResultKind.FAILED, "rolled_back")
    assert autoupdate.LATCH_NOTE in out.text


@pytest.mark.parametrize("modes", [[("err", frames.ErrorCode.IO, 0), "ok"], [("err", frames.ErrorCode.IO, 0)]])
def test_m9_a_failed_disarm_is_sent_once_more_and_the_check_still_fails(world, health_says, modes):
    world.sim.modes["DISARM"] = list(modes)
    world.run()
    assert health_says == ["the input disarm"]
    assert world.sim.count("DISARM") == 2 and world.sim.count("COMMIT") == 0


# AU4FIX2 step 11 (minor 15 and the breaks that stayed green)
def status_lost_after_the_stage(sim, times):
    """STATUS gets no answer ``times`` times once the module is staged."""
    left = [times]

    def status(s):
        if s.staged is not None and s.state == int(S.NONE) and left[0]:
            left[0] -= 1
            return None
        return s.payload()

    sim.status_fn = status


def test_m15_a_status_lost_after_the_stage_is_asked_again(world):
    status_lost_after_the_stage(world.sim, 2)
    ends_with(world, world.run(), ResultKind.OK, "updated")


def test_m15_a_console_silent_after_the_stage_is_unreadable_and_not_not_staged(world):
    status_lost_after_the_stage(world.sim, 10**6)
    ends_with(world, world.run(), ResultKind.FAILED, "status_unreadable")
    assert world.sim.count("APPLY") == 0


def test_k3_a_break_at_the_stage_frame_is_unknown_and_latches(world, monkeypatch):
    def cut(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(autoupdate.FsOps, "self_update", cut)
    ends_with(world, world.run(), ResultKind.UNKNOWN, "interrupted")
    assert world.latch() is not None


def test_k5_another_staged_file_than_the_one_sent_is_not_applied(world):
    def other(s):
        if s.staged is not None:
            s.new_sha4 = bytes.fromhex("deadbeef")

    world.sim.hooks["STATUS"] = other
    ends_with(world, world.run(), ResultKind.FAILED, "not_staged")
    assert world.sim.count("APPLY") == 0


def test_k6_an_unknown_restart_is_never_followed_by_another(world):
    sim = world.sim
    sim.op_state = frames.OpState.UNKNOWN
    sim.modes["REBOOT"] = ["drop"]
    sim.hooks["REBOOT"] = lambda s: setattr(s, "state", int(S.ROLLED_BACK))
    ends_with(world, world.run(), ResultKind.FAILED, "restart_owed")
    assert sim.count("REBOOT") == 1


def test_k13_no_commit_sends_no_commit_even_in_a_sitting(world):
    disarmed = []

    def back_later(s):  # the timer runs out well after a commit would have gone
        if "DISARM" in s.seen and s.state == int(S.PENDING):
            disarmed.append(line_now())
            if line_now() - disarmed[0] >= 30:
                went_back(s)

    world.sim.hooks["STATUS"] = back_later
    ends_with(world, world.run(sitting=True, no_commit=True), ResultKind.FAILED, "rolled_back")
    assert world.sim.count("COMMIT") == 0


def test_k14_the_read_after_the_commit_is_on_a_new_session(world):
    at_commit = []
    roles = world.sim.console.roles
    world.sim.hooks["COMMIT"] = lambda _s: at_commit.append(roles.count(frames.ROLE_CONTROL))
    ends_with(world, world.run(), ResultKind.OK, "updated")
    assert roles.count(frames.ROLE_CONTROL) > at_commit[0]


@pytest.mark.parametrize("frame", ["SELF_UPDATE", "KEEP_AWAKE"])
def test_k15_a_lost_and_unsettled_reply_before_the_apply_is_unknown_and_latches(world, frame):
    sim = world.sim
    sim.op_state = frames.OpState.UNKNOWN
    sim.modes[frame] = ["drop"]
    out = world.run()
    assert out.kind is ResultKind.UNKNOWN and world.latch() is not None and sim.count("APPLY") == 0, out


def test_k16_a_restart_owed_again_after_a_restart_is_asked_for_again(world):
    def owed_twice(s):
        if s.count("REBOOT") < 3:
            s.state = int(S.ROLLED_BACK)
        else:
            went_back(s)

    world.sim.after_reboot = owed_twice
    ends_with(world, world.run(), ResultKind.FAILED, "rolled_back")
    assert world.sim.count("REBOOT") == 3  # the run's own, then one for each start that still owed it


def test_k17_an_apply_that_says_stuck_with_a_silent_console_is_unknown(world):
    world.sim.modes["APPLY"] = [("err", frames.ErrorCode.IO, 0x100)]
    world.sim.hooks["APPLY"] = lose_status
    ends_with(world, world.run(), ResultKind.UNKNOWN, "trial_stuck")
    assert world.latch() is not None and world.ledger().open is not None


def test_l5_the_state_after_the_stat_is_judged_again_in_an_earlier_open_update(world, monkeypatch):
    open_not_applied(world)
    real = autoupdate.settle_by_stat

    def spy(lk, *a, **k):
        applied(world.sim)
        return real(lk, *a, **k)

    monkeypatch.setattr(autoupdate, "settle_by_stat", spy)
    ends_with(world, world.run(), ResultKind.FAILED, "restart_owed_new")
    assert world.ledger().open is not None and world.sim.count("SELF_UPDATE") == 0


def test_l9_a_refused_restart_with_a_new_boot_count_is_watched(world):
    world.sim.modes["REBOOT"] = [("err", frames.ErrorCode.POLICY, 0)]
    world.sim.hooks["REBOOT"] = lambda s: setattr(s, "boot", s.boot + 1)
    ends_with(world, world.run(), ResultKind.FAILED, "restart_owed_new")
