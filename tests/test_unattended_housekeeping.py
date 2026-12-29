"""The keeper's two short jobs, ``maint disarm`` and ``maint unpark-check``, and when it runs them (brief UN-U3d-1).

The jobs run over the fake console of ``tests/link/conftest.py`` in this process; the keeper side runs on ``Recovers``, whose
``start_job`` hands out made-up lines, so no row starts a job as a program. Each row names the change that must turn it red.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tests.link._shared import KEY as FAKE_KEY
from tests.link.conftest import _no_real_build_folder, fake, fakeconsole  # noqa: F401 - fixtures of the real fake console
from tests.link.test_m5_1 import neutral_recorder, sent_frames  # noqa: F401 - fixture
from tests.link.waitclock import WaitClock, wait_for_reply
from tests.test_unattended_freeze import NO, WALL, status
from tests.test_unattended_recover import Rig, latch, one_line
from tests.test_unattended_recovery import Recovers
from tests.test_unattended_rules import OTHER_ROUTER, ROUTER
from threeds_mcp.cli import main
from threeds_mcp.gdb import catchrecord
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.server import radiorecord, wiring
from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE, read_entries
from threeds_mcp.server.machinelock import LOCK_FILE, MachineLock
from threeds_mcp.unattended import housekeeping, jobs, maint, restartbound
from threeds_mcp.unattended.freeze import RestartNote, write_note
from threeds_mcp.unattended.park import HAND_STEPS, read_park, write_park

TITLE = 0x000400000F3DE7E0  # a made-up id of tools/r14_fake_ids.txt


class Jobs:
    """``Rig`` with a link to a fake console (or to nothing), and a count of the links opened."""

    def __init__(self, tmp_path, console=None, *, port=None):
        self.rig = Rig(tmp_path, status())
        self.port = console.port if console is not None else port
        self.opened = 0
        self.neutral, self.neutral_times = neutral_recorder()
        self.rig.sources.open_link = self.open_link

    def open_link(self, ident):
        self.opened += 1
        return self.link()

    def link(self):
        target = link.LinkTarget("127.0.0.1", FAKE_KEY, self.port)
        return link.Link(target, clock=WaitClock(), io_timeout=10.0, neutral_step=self.neutral)

    def run(self, job):
        report = maint.run_short_job(job, self.rig.console, self.rig.sources)
        assert MachineLock(self.rig.folder).unheld(), "the job kept the console's lock"
        return report

    def armed(self):
        with self.link() as lk:
            done = lk.read_only(frames.ROLE_CONTROL, lambda client: client.status_info())
        return done.value.input_arm, done.value.debugger_arm

    def waiting(self):
        return read_entries(self.rig.folder / PENDING_LATCH_FILE) or []


# ---- D4: only the link's switches ------------------------------------------------------------------------------------
def test_d4_what_the_link_switched_on_is_switched_off(tmp_path, fake, sent_frames):
    """Red when nothing is sent."""
    console = Jobs(tmp_path, fake("--arm"))
    with console.link() as lk:
        assert lk.arm(1).kind is link.ResultKind.OK
    del sent_frames[:]
    report = console.run("disarm")
    assert (report.outcome, report.bits, report.reason) == ("done", 1, "")
    assert sent_frames.count(frames.T_DISARM) == 1 and console.armed() == (0, 0)
    assert report.boot_count is not None and report.app == "none"


def test_d4_what_a_person_switched_on_stays_on(tmp_path, fake, sent_frames):
    """Red when everything is switched off."""
    console = Jobs(tmp_path, fake("--arm", "--arm-hand", "3"))
    report = console.run("disarm")
    assert (report.outcome, report.bits) == ("done", 0)
    assert frames.T_DISARM not in sent_frames and console.armed() == (1, 1)


# ---- D5: not proven ----------------------------------------------------------------------------------------------------
def _lose_the_disarm(monkeypatch, device):
    """The DISARM goes out, its reply is lost and the console is gone."""
    original = link.LinkClient.call_s

    def lossy(self, frame_type, *args, **kwargs):
        if frame_type != frames.T_DISARM:
            return original(self, frame_type, *args, **kwargs)
        self._send(frame_type, *args[:1])
        wait_for_reply(self)
        device.stop()
        raise link.LinkLost("the reply was lost (test)")

    monkeypatch.setattr(link.LinkClient, "call_s", lossy)


def test_d5_a_disarm_that_cannot_be_proven_latches(tmp_path, fake, monkeypatch):
    """The reply is lost and the console is gone, so nothing can settle it. Red when it is only logged."""
    device = fake("--arm")
    console = Jobs(tmp_path, device)
    with console.link() as lk:
        assert lk.arm(1).kind is link.ResultKind.OK
    _lose_the_disarm(monkeypatch, device)
    report = console.run("disarm")
    assert report.outcome == "latched", report
    (entry,) = console.waiting()
    assert entry.cls == "other" and entry.serial and entry.text.startswith("keeper: DISARM could not be proven: ")


def test_an_unproven_disarm_whose_latch_cannot_be_written_says_so(tmp_path, fake, monkeypatch):
    """Red when the error of the write ends as ``cannot_run``."""
    device = fake("--arm")
    console = Jobs(tmp_path, device)
    with console.link() as lk:
        assert lk.arm(1).kind is link.ResultKind.OK
    _lose_the_disarm(monkeypatch, device)

    def full(*args, **kwargs):
        raise OSError(28, "no space")

    monkeypatch.setattr(maint, "write_pending", full)
    report = console.run("disarm")
    assert (report.outcome, report.reason) == ("unproven", "OSError"), report


def test_arm_bytes_that_cannot_be_read_are_not_done(tmp_path, fake):
    """Red when a console that does not say what is armed counts as switched off."""
    report = Jobs(tmp_path, fake("--arm", "--arm-byte-input", "255")).run("disarm")
    assert (report.outcome, report.reason) == ("none", "arm_unreadable"), report


def test_a_console_that_does_not_answer_is_a_failed_disarm_without_a_latch(tmp_path):
    """Red when every problem latches."""
    console = Jobs(tmp_path, port=1)
    report = console.run("disarm")
    assert (report.outcome, report.reason, report.boot_count, report.app) == ("failed", "unreachable", None, "not reported")
    assert console.waiting() == []


# ---- D6: hands off -----------------------------------------------------------------------------------------------------
def _a_latch(rig):
    latch(rig)


def _a_catch_record(rig):
    catchrecord.write(rig.console, 5, "running", directory=rig.folder)


def _wifi_off(rig):
    radiorecord.write_record(rig.folder, radiorecord.Record(WALL + 3600, 3600, WALL, "0" * 32, 7, (0, 0)))


@pytest.mark.parametrize(("arrange", "reason"), [(_a_latch, "latched"), (_a_catch_record, "stopped"), (_wifi_off, "deliberate")],
                         ids=["a-latch", "a-catch-record", "wifi-off"])
def test_d6_disarm_leaves_it_alone(tmp_path, arrange, reason):
    """Red when that one condition is dropped."""
    console = Jobs(tmp_path, port=1)
    arrange(console.rig)
    report = console.run("disarm")
    assert (report.outcome, report.reason, console.opened) == ("none", reason, 0)


def test_unpark_check_asks_one_status_and_nothing_at_all_while_wifi_is_off(tmp_path, fake, sent_frames):
    """Red when more than the look is sent, or the record of Wi-Fi off is not read."""
    console = Jobs(tmp_path, fake("--arm", "--arm-hand", "1", "--running-title", f"{TITLE:016X}"))
    report = console.run("unpark-check")
    assert (report.outcome, report.app, report.bits) == ("seen", "an app", 0) and report.boot_count is not None
    assert set(sent_frames) <= {frames.T_HELLO, frames.T_AUTH, frames.T_STATUS, frames.T_BYE}, sent_frames
    _wifi_off(console.rig)
    opened = console.opened
    report = console.run("unpark-check")
    assert (report.outcome, report.reason, console.opened) == ("none", "deliberate", opened)


def test_unpark_check_says_silent(tmp_path):
    report = Jobs(tmp_path, port=1).run("unpark-check")
    assert (report.outcome, report.reason, report.boot_count) == ("silent", "unreachable", None)


@pytest.mark.parametrize("job", ["disarm", "unpark-check"])
def test_a_console_that_is_in_use_is_left_alone(tmp_path, job):
    """Red when the lock is not taken."""
    console = Jobs(tmp_path, port=1)
    other = MachineLock(console.rig.folder)
    assert other.acquire() is None
    report = maint.run_short_job(job, "n1", console.rig.sources)
    other.release()
    assert (report.outcome, console.opened) == ("lock_held", 0)


# ---- S1 and S2: who may start them, and the lines ----------------------------------------------------------------------
SHORT = ["disarm", "unpark-check"]


@pytest.mark.parametrize("job", SHORT)
def test_s1_the_latch_mode_is_asked_of_recover_alone(tmp_path, job):
    """Red when the mode is asked of every job."""
    console = Jobs(tmp_path, port=1)
    console.rig.sources.load = lambda: replace(NO, latch=replace(NO.latch, mode="human"))
    assert console.run(job).outcome != "not_started"


@pytest.mark.parametrize("job", SHORT)
def test_s1_only_the_keeper_may_start_them(tmp_path, job):
    """Red when the parent is not asked."""
    console = Jobs(tmp_path, port=1)
    console.rig.sources.parent = lambda: -1
    report = console.run(job)
    assert (report.outcome, report.reason, report.console, console.opened) == ("not_started", "not_the_parent", "", 0)


def test_s2_each_job_gives_one_line_that_the_keeper_takes(tmp_path, fake, capsys, monkeypatch):
    """Red when a print is left in, or the form asked of the line is that of ``recover``."""
    console = Jobs(tmp_path, fake("--arm", "--running-title", f"{TITLE:016X}"))
    monkeypatch.setattr(maint, "default_sources", lambda: console.rig.sources)
    for job, outcome in (("disarm", "done"), ("unpark-check", "seen")):
        assert main(["maint", job, "--console", "n1"]) == 0
        out = capsys.readouterr().out
        line = one_line(out)
        assert line["outcome"] == outcome and jobs._parse_line(out.encode(), job, "n1") == line
        assert set(line) == {"job", "console", "outcome", "reason", "boot_count", "app", "bits", "started", "ended"}
        assert f"{TITLE:016X}" not in out.upper() and "127.0.0.1" not in out
    console.rig.sources.parent = lambda: -1
    assert main(["maint", "disarm", "--console", "n1"]) == 2
    out = capsys.readouterr().out
    assert jobs._parse_line(out.encode(), "disarm", "n1") == one_line(out)


GOOD_LINE = {"job": "disarm", "console": "n1", "outcome": "done", "reason": "", "boot_count": 3, "app": "none", "bits": 1}


@pytest.mark.parametrize("change", [
    {"job": "unpark-check"}, {"console": "o3"}, {"console": ""}, {"outcome": "seen"}, {"reason": None}, {"boot_count": "3"},
    {"app": "a name"}, {"bits": 4}, {"bits": True},
], ids=str)  # fmt: skip
def test_a_line_that_is_not_of_the_jobs_form_is_dropped(change):
    assert jobs._parse_line(json.dumps(GOOD_LINE).encode(), "disarm", "n1") == GOOD_LINE
    assert jobs._parse_line(json.dumps({**GOOD_LINE, **change}).encode(), "disarm", "n1") is None


# ---- the keeper's side -------------------------------------------------------------------------------------------------
DEAD = {"pid": 2_000_000_000, "session_dir": "made-up", "since_wall": 1.0, "last_used_wall": 1.0}


class Keeps(Recovers):
    """``Recovers`` with the two short jobs: every look is followed by the housekeeping's, and ``short`` makes the next
    child's line."""

    def lock(self, record=DEAD, ident="n1"):
        folder = self.world.folder(ident)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / LOCK_FILE).write_text("" if record is None else json.dumps(record), encoding="utf-8")

    def short(self, job, outcome, *, boot_count=None, ident="n1", **child):
        """A child of ``job``. As the real one, it has emptied the lock file when it ends."""
        line = {"job": job, "console": ident, "outcome": outcome, "reason": "", "boot_count": boot_count,
                "app": "not reported", "bits": 0, "started": 1.7e9, "ended": 1.7e9}  # fmt: skip
        during = child.pop("during", lambda: self.lock(None, ident))
        data = b"" if outcome == "no line" else json.dumps(line).encode()
        return {"data": lambda: data, "during": during, **child}

    def look(self, seconds=2, *, parks=True):
        super().look(seconds, parks=parks)
        housekeeping = self.keeper.housekeeping
        housekeeping._next_look = 0.0  # its own pace of looks is the recovery's; a row may step one second
        housekeeping.look()
        if all(child.done.is_set() for child in self.children):
            for state in housekeeping._consoles.values():
                if state.job is not None:
                    state.job._reader.join(5)

    def ran(self, name):
        return [start for start in self.started if start.job == name]

    def close(self):
        for child in self.children:
            child.done.set()
        if self.keeper is not None:
            self.keeper.housekeeping.end_all()
        super().close()


@pytest.fixture
def keeps(isolated_env, tmp_path, capsys, monkeypatch):
    from threeds_mcp.unattended import notify

    monkeypatch.setattr(notify, "_SENT_UNMARKED", set())
    made = Keeps(tmp_path, capsys, monkeypatch)
    yield made
    made.close()
    text = made.log()
    assert "192.0.2." not in text and "/" not in text and str(os.getpid()) not in text, text


def test_d1_a_killed_servers_switch_goes_off_once(keeps):
    """Red when the timer is dropped, or when a ``done`` job leaves the console due."""
    keeps.build()
    keeps.lock()
    keeps.look()
    keeps.answers = [keeps.short("disarm", "done")]
    keeps.look(599)
    assert keeps.started == []
    keeps.look(1)
    assert [(s.job, s.ident, s.neutral) for s in keeps.started] == [("disarm", "n1", None)]
    keeps.look()
    for _ in range(20):
        keeps.look(60)
    assert len(keeps.started) == 1


def test_d2_never_while_the_lock_is_held(keeps):
    """The record names a dead process and the flock is held. Red when the pid is believed."""
    keeps.build()
    keeps.lock()
    fd = os.open(keeps.world.folder("n1") / LOCK_FILE, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        keeps.look()
        for _ in range(30):
            keeps.look(60)
        assert keeps.started == []
    finally:
        os.close(fd)
    keeps.answers = [keeps.short("disarm", "done")]
    keeps.look(600)
    assert len(keeps.ran("disarm")) == 1


def test_d3_a_record_that_is_renewed_starts_the_timer_anew(keeps):
    """Red when the timer does not start anew."""
    keeps.build()
    keeps.lock()
    keeps.look()
    keeps.look(500)
    keeps.lock({**DEAD, "last_used_wall": 2.0})
    keeps.look(1)
    keeps.look(99)  # 600 s after the first look; the new bytes are read here, so their 600 s run from here
    assert keeps.started == []
    keeps.look(500)
    assert keeps.started == []
    keeps.look(110)
    assert len(keeps.ran("disarm")) == 1


def test_d3_a_play_starts_the_timer_anew(keeps):
    """Red when a play is not looked at."""
    keeps.build()
    keeps.lock()
    keeps.look()
    member = keeps.keeper.engine.member("n1")
    member._play = object()
    try:
        keeps.look(500, parks=False)
    finally:
        member._play = None
    keeps.look(100)  # 600 s after the first look
    keeps.look(499)
    assert keeps.started == []
    keeps.look(1)
    assert len(keeps.ran("disarm")) == 1


@pytest.mark.parametrize("record", [None, "no file"])
def test_without_a_record_nobody_was_killed(keeps, record):
    """Red when an empty or a missing lock file counts."""
    keeps.build()
    if record is None:
        keeps.lock(None)
    keeps.look()
    for _ in range(20):
        keeps.look(60)
    assert keeps.started == []


def test_a_server_that_ended_and_said_so_switches_the_timer_off(keeps):
    """Red when an emptied file leaves the timer running."""
    keeps.build()
    keeps.lock()
    keeps.look()
    keeps.look(300)
    keeps.lock(None)
    for _ in range(20):
        keeps.look(60)
    assert keeps.started == []


def test_d8_a_latch_in_between_does_not_lose_the_switch_off(keeps):
    """A recovery's job empties the file while the console is latched. Red when the emptied file ends the timer, or when
    a latched console is disarmed."""
    keeps.build()
    keeps.lock()
    keeps.look()
    keeps.look(298)
    keeps.latch_job()
    keeps.answers = [{"outcome": "fail", "during": lambda: keeps.lock(None)}, {"outcome": "pass"}]
    keeps.attempt()
    keeps.look(600 - 2 * 2 - 100)
    keeps.look(100)
    assert keeps.latched() and keeps.ran("disarm") == []
    keeps.answers.append(keeps.short("disarm", "done"))
    keeps.attempt(wait=300)
    assert not keeps.latched()
    keeps.look(60)
    assert len(keeps.ran("disarm")) == 1


@pytest.mark.parametrize("outcome", ["failed", "cannot_run", "no line"])
def test_d7_a_disarm_that_does_not_get_through_is_tried_six_times(keeps, outcome):
    """Red when it is given up at once, or goes on for ever."""
    keeps.build()
    keeps.lock()
    keeps.look()
    keeps.answers = [keeps.short("disarm", outcome) for _ in range(9)]
    keeps.look(600)
    for tries in range(1, 6):
        keeps.look()  # takes the line
        keeps.look(599)
        assert len(keeps.started) == tries
        keeps.look(1)
        assert len(keeps.started) == tries + 1
    for _ in range(30):
        keeps.look(60)
    assert len(keeps.started) == 6 and keeps.park("n1") is None
    assert keeps.log().count("did not get through 6 times") == 1


def test_a_job_that_never_took_the_lock_is_tried_six_times(keeps):
    """It leaves the dead server's record as it was. Red when that record is read as new: the tries then start anew for ever."""
    keeps.build()
    keeps.lock()
    keeps.look()
    keeps.answers = [keeps.short("disarm", "not_started", during=lambda: None) for _ in range(20)]
    for _ in range(150):
        keeps.look(60)
    assert len(keeps.ran("disarm")) == 6
    assert keeps.log().count("did not get through 6 times") == 1


@pytest.mark.parametrize("outcome", ["done", "none", "latched"])
def test_a_disarm_that_is_through_is_not_run_again(keeps, outcome):
    """Red when that outcome counts as a try to repeat."""
    keeps.build()
    keeps.lock()
    keeps.look()
    keeps.answers = [keeps.short("disarm", outcome) for _ in range(3)]
    keeps.look(600)
    keeps.look()
    for _ in range(30):
        keeps.look(60)
    assert len(keeps.started) == 1


def test_a_lock_held_for_a_moment_does_not_end_the_switch_off(keeps):
    """The holder may be a command that switches nothing off. Red when ``lock_held`` ends the timer, or counts as a failed try."""
    keeps.build()
    keeps.lock()
    keeps.look()
    keeps.answers = [*(keeps.short("disarm", "lock_held") for _ in range(7)), keeps.short("disarm", "done")]
    for _ in range(120):
        keeps.look(60)
    assert len(keeps.ran("disarm")) == 8


def test_a_new_address_does_not_lose_the_switch_off(keeps, monkeypatch):
    """The failed ``disarm`` emptied the lock file, so only the timer still knows. Red when a changed host drops it."""
    keeps.build()
    keeps.lock()
    keeps.look()
    keeps.answers = [keeps.short("disarm", "failed"), keeps.short("disarm", "done")]
    keeps.look(600)
    keeps.look()
    member = keeps.keeper.engine.member("n1")
    host, member.host = member.host, "192.0.2.77"
    monkeypatch.setattr(keeps.keeper.engine.rules, "reachable", lambda ident, at: "")  # the list has the new address too
    for _ in range(15):
        keeps.look(60)
    assert len(keeps.ran("disarm")) == 2
    member.host = host


def test_an_unproven_line_latches_the_console(keeps):
    """Red when the keeper takes it as one more try, or drops the line."""
    keeps.build()
    keeps.lock()
    keeps.look()
    keeps.answers = [keeps.short("disarm", "unproven")]
    keeps.look(600)
    keeps.look()
    assert keeps.latched()


@pytest.mark.parametrize("outcome", ["lock_held", "done", "failed"])
def test_a_server_record_written_during_the_job_is_news(keeps, outcome):
    """A server that takes the lock then may be killed without another write. Red when the file as it is at the job's end
    becomes the known record (``lock_held``, ``done``)."""
    keeps.build()
    keeps.lock()
    keeps.look()
    live = {**DEAD, "pid": 2_000_000_001, "since_wall": 5.0}
    keeps.answers = [keeps.short("disarm", outcome, during=lambda: keeps.lock(live)), keeps.short("disarm", "done")]
    keeps.look(600)
    keeps.look()
    for _ in range(30):
        keeps.look(60)
    assert len(keeps.ran("disarm")) == 2


def test_a_new_keeper_still_owes_the_switch_off(keeps):
    """The failed job emptied the lock file. Red when the timer is kept in memory only."""
    keeps.build()
    keeps.lock()
    keeps.look()
    owed = keeps.world.folder("n1") / housekeeping.OWED_FILE
    assert owed.exists()
    keeps.answers = [keeps.short("disarm", "failed"), keeps.short("disarm", "done")]
    keeps.look(600)
    keeps.look()
    keeps.keeper.housekeeping.end_all()
    keeps.keeper.close()
    keeps.build()
    for _ in range(30):
        keeps.look(60)
    assert len(keeps.ran("disarm")) == 2 and not owed.exists()


# ---- P1 to P5: the parks no try looks at -------------------------------------------------------------------------------
def _stopped_app_parked(keeps):
    """An old restart note with count 6, the recovery's line that parks ``debugger_stopped``, and a stopped app's latch;
    the looks then say boot 7, 7 and 8."""
    keeps.build()
    write_note(keeps.world.folder("n1"), RestartNote(1.0, 6))
    keeps.latch_job()  # one the recovery tries; the lost catch comes while its job runs
    lost = lambda: keeps.latch_job(cls="catch_lost_stopped", text="catch_lost_stopped: made up")  # noqa: E731
    keeps.answers = [{"outcome": "fail", "reason": "needs_person", "park": "debugger_stopped", "boot_count": None,
                      "during": lost}]  # fmt: skip
    keeps.answers += [keeps.short("unpark-check", "seen", boot_count=count) for count in (7, 7, 8)]
    keeps.attempt()


def test_p1_hold_power_ends_the_park_and_a_person_is_still_asked(keeps):
    """Red when the restart note's count is taken, the first count is not recorded, or an answer alone ends the park."""
    _stopped_app_parked(keeps)
    assert (keeps.reason(), keeps.park("n1").boot_count) == ("debugger_stopped", None)
    keeps.look()
    assert (keeps.reason(), keeps.park("n1").boot_count) == ("debugger_stopped", 7)
    keeps.look(600)
    keeps.look()
    assert (keeps.reason(), len(keeps.ran("unpark-check"))) == ("debugger_stopped", 2)
    keeps.look(600)
    keeps.look()
    assert keeps.reason() != "debugger_stopped" and keeps.latched() and keeps.clears() == []
    keeps.look(600)
    assert keeps.reason() == "latched_wait" and keeps.latched()


def test_a_hand_step_before_the_first_answer_is_ended_by_a_second(keeps):
    """The start the person made is the first count seen. Red when the message does not ask for a second one."""
    keeps.build()
    write_park(keeps.world.folder("n1"), "debugger_stopped", clock=keeps.parts.wall)
    keeps.answers = [keeps.short("unpark-check", "silent")]
    keeps.answers += [keeps.short("unpark-check", "seen", boot_count=count) for count in (8, 8, 9)]
    keeps.look()
    keeps.look()
    for count in (8, 8):
        keeps.look(600)
        keeps.look()
        assert (keeps.reason(), keeps.park("n1").boot_count) == ("debugger_stopped", count)
    keeps.look(600)
    keeps.look()
    assert keeps.park("n1") is None
    assert "do it once more" in keeps.sends.phone[0], keeps.sends.phone


def test_p2_each_park_is_told_once(keeps):
    """Red when recording the first count loses the mark that the owner was told."""
    _stopped_app_parked(keeps)
    for _ in range(3):
        keeps.look()
        keeps.look()
        keeps.look(600)
    keeps.look()
    keeps.look()
    assert keeps.reason() == "latched_wait"
    assert [HAND_STEPS["debugger_stopped"] in text for text in keeps.sends.phone] == [True, False], keeps.sends.phone
    assert HAND_STEPS["latched_wait"] in keeps.sends.phone[1]


def _silent_park(keeps, mode):
    keeps.policy_latch(mode=mode)
    keeps.build()
    write_park(keeps.world.folder("n1"), "console_silent", clock=keeps.parts.wall)


def test_p3_a_console_the_recovery_tries_is_left_to_it(keeps):
    """Red when a latched console that is served is looked at too."""
    _silent_park(keeps, "recover")
    keeps.latch_job()
    keeps.attempt()
    for _ in range(3):
        keeps.look(600)
    assert keeps.ran("unpark-check") == [] and keeps.ran("recover")


@pytest.mark.parametrize(("mode", "latched"), [("recover", False), ("human", True)], ids=["not-latched", "latched-human"])
def test_p3_a_silent_console_no_try_looks_at_gets_the_look(keeps, mode, latched):
    """Red when that case is left out."""
    _silent_park(keeps, mode)
    if latched:
        keeps.latch_job()
    keeps.answers = [keeps.short("unpark-check", "seen", boot_count=3)]
    keeps.look()
    assert len(keeps.ran("unpark-check")) == 1
    keeps.look()
    keeps.look()  # the answer ends this park; a latch that stands is then a person's
    assert (keeps.reason(), keeps.latched()) == ("latched_wait" if latched else None, latched)


def test_p3_not_while_a_recovery_job_of_before_still_runs(keeps):
    """Red when both looks run on one console."""
    _silent_park(keeps, "recover")
    keeps.latch_job()
    keeps.answers = [{"outcome": "cannot_run", "boot_count": None, "hang": True}, keeps.short("unpark-check", "silent")]
    keeps.begin()
    write_park(keeps.world.folder("n1"), "console_silent", clock=keeps.parts.wall)  # the park as it is while the job runs
    keeps.policy_latch(mode="human")
    keeps.look(60)
    assert [start.job for start in keeps.started] == ["recover"]
    keeps.children[0].done.set()
    keeps.state().job._reader.join(5)
    keeps.look()
    assert [start.job for start in keeps.started] == ["recover", "unpark-check"]


@pytest.mark.parametrize("reason", ["app_open", "recover_failed"])
def test_a_park_of_the_recovery_that_it_no_longer_serves_gets_the_look(keeps, reason):
    """Red when only ``console_silent`` is looked at."""
    keeps.policy_latch(mode="human")
    keeps.build()
    keeps.latch_job()
    write_park(keeps.world.folder("n1"), reason, clock=keeps.parts.wall, boot_count=7)
    keeps.answers = [keeps.short("unpark-check", "seen", boot_count=8)]
    keeps.look()
    keeps.look()
    assert len(keeps.ran("unpark-check")) == 1 and keeps.reason() != reason


def test_our_own_late_restart_is_no_person(keeps):
    """Under ``recover_failed`` one above the count before our last restart is that restart. Red when it ends the park."""
    keeps.policy_latch(mode="human")
    keeps.build()
    keeps.latch_job()
    folder = keeps.world.folder("n1")
    restartbound._write(folder / restartbound.RECORD_FILE, restartbound._Record(keeps.serials("n1"), 7, 1))  # noqa: SLF001
    write_park(folder, "recover_failed", clock=keeps.parts.wall, boot_count=7)
    keeps.answers = [keeps.short("unpark-check", "seen", boot_count=count) for count in (8, 9)]
    keeps.look()
    keeps.look()
    assert keeps.reason() == "recover_failed"
    keeps.look(600)
    keeps.look()
    assert keeps.reason() != "recover_failed"


def test_a_look_that_found_the_console_in_use_comes_again_after_a_minute(keeps):
    """Red when ``lock_held`` counts as a look."""
    _silent_park(keeps, "recover")
    keeps.answers = [keeps.short("unpark-check", "lock_held"), keeps.short("unpark-check", "silent")]
    keeps.look()
    keeps.look()
    keeps.look(59)
    assert len(keeps.started) == 1
    keeps.look(1)
    assert len(keeps.started) == 2
    keeps.look()
    keeps.look(590)
    assert len(keeps.started) == 2 and keeps.reason() == "console_silent"


@pytest.mark.parametrize("between", [False, True], ids=["another-host-now", "one-in-between"])
def test_a_line_for_another_host_is_dropped(keeps, between):
    """Red when the line of a job is taken whatever console is behind the id by now."""
    keeps.build()
    write_park(keeps.world.folder("n1"), "debugger_stopped", clock=keeps.parts.wall, boot_count=5)
    keeps.answers = [keeps.short("unpark-check", "seen", boot_count=9, hang=True)]
    keeps.look()
    member = keeps.keeper.engine.member("n1")
    host = member.host
    member.host = "192.0.2.77"
    keeps.look()
    if between:
        member.host = host
        keeps.look()
    keeps.children[0].done.set()
    keeps.keeper.housekeeping._consoles["n1"].job._reader.join(5)
    keeps.look()
    assert keeps.reason() == "debugger_stopped"
    member.host = host


def test_p4_an_update_that_was_settled_ends_its_park_without_a_job(keeps, monkeypatch):
    """Red when the park waits for a login, or goes while the update is still open."""
    row = ["open"]
    monkeypatch.setattr(housekeeping, "module_update_latch", lambda folder: row[0])
    keeps.build()
    write_park(keeps.world.folder("n1"), "module_update_open", clock=keeps.parts.wall)
    keeps.look()
    keeps.look(600)
    assert keeps.reason() == "module_update_open"
    row[0] = None
    keeps.look(599)
    assert keeps.reason() == "module_update_open"
    keeps.look(1)
    assert keeps.park("n1") is None and keeps.started == []


@pytest.mark.parametrize("away", ["router", "rebuild"])
def test_p5_neither_job_starts_where_the_console_may_not_be_reached(keeps, away):
    """Red when ``reachable`` is not asked, or a rebuild that is due is not waited for."""
    keeps.build()
    keeps.lock()
    write_park(keeps.world.folder("o3"), "debugger_stopped", clock=keeps.parts.wall)
    if away == "router":
        keeps.world.router = OTHER_ROUTER
    else:
        keeps.keeper.rebuild_due = True
    keeps.look()
    for _ in range(12):
        keeps.look(60)
    assert keeps.started == []
    keeps.world.router, keeps.keeper.rebuild_due = ROUTER, False
    keeps.answers = [keeps.short("disarm", "done"), keeps.short("unpark-check", "silent", ident="o3")]
    keeps.look(60)
    assert sorted((start.job, start.ident) for start in keeps.started) == [("disarm", "n1"), ("unpark-check", "o3")]


# ---- S3: stop ----------------------------------------------------------------------------------------------------------
def test_s3_a_stop_ends_the_child_and_nothing_is_unparked(keeps):
    """Red when ``housekeeping`` is not among what a stop ends."""
    folder = keeps.world.folder("n1")
    write_park(folder, "debugger_stopped", clock=keeps.parts.wall, boot_count=5)
    keeps.answers = [keeps.short("unpark-check", "seen", boot_count=9, hang=True)]
    keeps.start()
    deadline = time.monotonic() + 10
    while not keeps.children and time.monotonic() < deadline:
        keeps.world.clock.advance(61)  # the router is read after the first look, so the next one finds it
        time.sleep(0.2)
    assert [start.job for start in keeps.started] == ["unpark-check"]
    assert keeps.end() == 0
    assert "terminate" in keeps.events and keeps.children[0].done.is_set()
    assert read_park(folder).reason == "debugger_stopped"


def test_m17_a_switch_off_that_failed_stays_owed_though_the_server_emptied_the_lock(keeps, monkeypatch):
    """Red when the emptied lock is read as "it switched off itself" after a switch-off that failed."""
    keeps.build()
    keeps.lock()
    keeps.look()
    routes = SimpleNamespace(note_status=lambda status: None, forget_recent=lambda: None)
    lk = SimpleNamespace(clock=SimpleNamespace(now=lambda: 0.0), set_limit=lambda end: None, close=lambda: None, last_status=None)
    server = SimpleNamespace(runner=SimpleNamespace(open_link=lambda: lk, routes=routes, arm_carried=None), console_id="n1")
    failed = SimpleNamespace(code="timeout", message="no answer", kind=link.ResultKind.FAILED)
    monkeypatch.setattr(wiring, "release_link_armed_bits", lambda *a, **k: (failed, 0))
    monkeypatch.setattr(wiring, "console_state_dir", keeps.world.folder)
    assert "not done" in wiring.Wiring.shutdown_disarm(server)
    keeps.lock(None)
    for _ in range(20):
        keeps.look(60)
    assert keeps.started and keeps.started[0].job == "disarm"
