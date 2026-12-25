"""The keeper's two short jobs, ``maint disarm`` and ``maint unpark-check``, and when it runs them (brief UN-U3d-1).

The jobs run over the fake console of ``tests/link/conftest.py`` in this process; the keeper side runs on ``Recovers``, whose
``start_job`` hands out made-up lines, so no row starts a job as a program. Each row names the change that must turn it red.
"""

from __future__ import annotations

import fcntl
import json
import os
from dataclasses import replace

import pytest

from tests.link._shared import KEY as FAKE_KEY
from tests.link.conftest import _no_real_build_folder, fake, fakeconsole  # noqa: F401 - fixtures of the real fake console
from tests.link.test_m5_1 import neutral_recorder, sent_frames  # noqa: F401 - fixture
from tests.link.waitclock import WaitClock, wait_for_reply
from tests.test_unattended_freeze import NO, WALL, status
from tests.test_unattended_recover import Rig, latch, one_line
from tests.test_unattended_recovery import Recovers
from threeds_mcp.cli import main
from threeds_mcp.gdb import catchrecord
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.server import radiorecord
from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE, read_entries
from threeds_mcp.server.machinelock import LOCK_FILE, MachineLock
from threeds_mcp.unattended import jobs, maint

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
def test_d5_a_disarm_that_cannot_be_proven_latches(tmp_path, fake, monkeypatch):
    """The reply is lost and the console is gone, so nothing can settle it. Red when it is only logged."""
    device = fake("--arm")
    console = Jobs(tmp_path, device)
    with console.link() as lk:
        assert lk.arm(1).kind is link.ResultKind.OK
    original = link.LinkClient.call_s

    def lossy(self, frame_type, *args, **kwargs):
        if frame_type != frames.T_DISARM:
            return original(self, frame_type, *args, **kwargs)
        self._send(frame_type, *args[:1])
        wait_for_reply(self)
        device.stop()
        raise link.LinkLost("the reply was lost (test)")

    monkeypatch.setattr(link.LinkClient, "call_s", lossy)
    report = console.run("disarm")
    assert report.outcome == "latched", report
    (entry,) = console.waiting()
    assert entry.cls == "other" and entry.serial and entry.text.startswith("keeper: DISARM could not be proven: ")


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


@pytest.mark.parametrize("outcome", ["done", "none", "latched", "lock_held"])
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
