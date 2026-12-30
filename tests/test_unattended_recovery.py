"""The keeper starts ``maint recover``, tries again, and clears by serial when it passes (brief UN-U3c-2 part 2, lane 2b).

Each row names the change that must turn it red. The keeper is built and its looks are called here; ``start_job`` is a fake
that hands out made-up lines, so no row starts ``maint recover``.
"""

import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from threeds_mcp.config import guard_socket_path
from threeds_mcp.ir import NEUTRAL_PACKET
from threeds_mcp.link import client as link
from threeds_mcp.run.unknowns import UNKNOWN_FILE, UnknownLedger
from threeds_mcp.server import lastwrite, radiorecord
from threeds_mcp.server.latchfiles import GUARD_LATCH_FILE, PENDING_LATCH_FILE, read_entries, write_pending
from threeds_mcp.server.latchlog import HISTORY_FILE, append_event, read_history
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.unattended import jobs, maint, restartbound, windowlock
from threeds_mcp.unattended import keeper as keeper_module
from threeds_mcp.unattended import recover as recover_module
from threeds_mcp.unattended import recovery as recovery_module
from threeds_mcp.unattended.freeze import RestartNote, write_note
from threeds_mcp.unattended.park import clear_park, write_park
from threeds_mcp.unattended.policy import PolicyError
from tests.test_guard_engine import FakeClock
from tests.test_guard_server import wait_until
from tests.test_unattended_freeze import NO, Fake, status
from tests.test_unattended_rules import OTHER_ROUTER, ROUTER
from tests.test_unattended_told import Told


class FakeChild:
    """What ``Job`` needs of a ``Popen``; ``hang`` keeps it running, ``stubborn`` ignores the signal to end."""

    def __init__(self, data, events, *, hang=False, stubborn=False):
        self.data, self.events, self.stubborn = data, events, stubborn
        self.done = threading.Event()
        if not hang:
            self.done.set()

    def communicate(self, timeout=None):
        if not self.done.wait(timeout):
            raise subprocess.TimeoutExpired("fake", timeout)
        return self.data, None

    def terminate(self):
        self.events.append("terminate")
        if not self.stubborn:
            self.done.set()

    def wait(self, timeout=None):
        if not self.done.wait(timeout):
            raise subprocess.TimeoutExpired("fake", timeout)

    def kill(self):
        self.events.append("kill")
        self.done.set()


class Recovers(Told):
    """``Told`` with a fake ``start_job``. ``answers`` are the next children: a dict of ``line``'s arguments, or bytes."""

    def __init__(self, tmp_path, capsys, monkeypatch):
        super().__init__(tmp_path, capsys, monkeypatch)
        self.awake = FakeClock()  # moves with the sleep clock, so that nothing looks like a sleep
        self.parts.clock = self.awake
        self.day_offset = 0.0
        self.parts.wall = lambda: time.time() + self.day_offset
        self.parts.start_job = self.start_job
        self.answers: list = []
        self.started: list[SimpleNamespace] = []
        self.children: list[FakeChild] = []
        self.events: list = []
        self.full_control()

    def full_control(self, *consoles):
        """Recovery serves only a console that full control counts for."""
        proofs = replace(self.world.policy.proofs, consoles=consoles or tuple(f"{kind}{n}" for kind in "no" for n in range(1, 7)))
        self.world.policy = replace(self.world.policy, full_control=True, proofs=proofs)

    # -- the fake job ----------------------------------------------------------------
    def serials(self, ident):
        folder = self.world.folder(ident)
        names = (GUARD_LATCH_FILE, PENDING_LATCH_FILE)
        return sorted({entry.serial for name in names for entry in read_entries(folder / name) or []})

    def line(self, ident, outcome="pass", *, park="", reason="", cls="input", boot_count=8, serials=None, ledger_ids=(),
             checks=None):
        ok = {"pass": True, "fail": False}.get(outcome)
        if checks is None:
            checks = [{"class": cls, "name": "restart", "value": "restarted", "ok": ok}]
        return json.dumps({
            "job": "recover", "console": ident, "outcome": outcome, "park": park, "reason": reason,
            "serials": self.serials(ident) if serials is None else serials, "ledger_ids": list(ledger_ids), "ledger": "ok",
            "classes": [cls], "checks": checks, "started": 1.7e9, "ended": 1.7e9, "boot_count": boot_count,
        }).encode()  # fmt: skip

    def start_job(self, job, ident, neutral):
        self.started.append(SimpleNamespace(job=job, ident=ident, neutral=neutral, at=self.world.clock()))
        answer = dict(self.answers.pop(0)) if self.answers else {"outcome": "cannot_run"}
        during = answer.pop("during", None)
        hang, stubborn = answer.pop("hang", False), answer.pop("stubborn", False)
        data = answer.pop("data")() if "data" in answer else self.line(ident, **answer)
        if during is not None:
            during()
        child = FakeChild(data, self.events, hang=hang, stubborn=stubborn)
        self.children.append(child)
        return child

    # -- driving the keeper ----------------------------------------------------------
    def policy_latch(self, **changes):
        self.world.policy = replace(self.world.policy, latch=replace(self.world.policy.latch, **changes))

    def latch_job(self, ident="n1", cls="input", text="made up"):
        folder = self.world.folder(ident)
        folder.mkdir(parents=True, exist_ok=True)
        write_pending(text, folder, console_id=ident, cls=cls)

    def look(self, seconds=2, *, parks=True):
        self.world.clock.advance(seconds)
        self.awake.advance(seconds)
        self.keeper.rules.refresh_gateway()
        if parks:
            self.keeper.look_at_latches()
        self.keeper.recovery.look()
        for thread in self.keeper._telling.values():
            thread.join(10)
        for state in self.keeper.recovery._consoles.values():
            if state.job is not None and self.children and all(child.done.is_set() for child in self.children):
                state.job._reader.join(5)

    def neutral(self, ident="n1"):
        with contextlib.suppress(OSError):
            self.keeper._watched[ident](NEUTRAL_PACKET)

    def begin(self, ident="n1", wait=2, **kwargs):
        """A look that asks for neutral, the neutral, and the look that starts the job."""
        self.look(wait, **kwargs)
        self.neutral(ident)
        self.look(**kwargs)

    def attempt(self, ident="n1", wait=2, **kwargs):
        """``begin`` and the look that takes the line."""
        self.begin(ident, wait, **kwargs)
        self.look(**kwargs)

    def state(self, ident="n1"):
        return self.keeper.recovery._consoles[ident]

    def latched(self, ident="n1"):
        return self.keeper.engine.member(ident).latch_state()[0]

    def clears(self, ident="n1"):
        return [event for event in read_history(self.world.folder(ident)) if event["event"] == "clear"]

    def reason(self, ident="n1"):
        record = self.park(ident)
        return None if record is None else record.reason

    def close(self):
        for child in self.children:
            child.done.set()
        if self.keeper is not None:
            self.keeper.recovery.end_all()
        super().close()


@pytest.fixture
def told(isolated_env, tmp_path, capsys, monkeypatch):
    from threeds_mcp.unattended import notify

    monkeypatch.setattr(notify, "_SENT_UNMARKED", set())
    made = Recovers(tmp_path, capsys, monkeypatch)
    yield made
    made.close()
    text = made.log()
    assert "192.0.2." not in text and "/" not in text and str(os.getpid()) not in text, text


def _unwritable_history(told, ident="n1"):
    """The history can still be read and no line can be added."""
    path = told.world.folder(ident) / HISTORY_FILE
    path.chmod(0o400)


# ---- K1 to K5: the clear -------------------------------------------------------------


def test_k1_a_pass_clears_with_its_evidence(told):
    """Control: red when a pass does not clear."""
    told.answers = [{"outcome": "pass"}]
    told.build()
    told.latch_job()
    told.attempt()
    assert not told.latched() and told.started[0].neutral is True and told.started[0].job == "recover"
    (clear,) = told.clears()
    assert clear["by"] == "maint_recover" and clear["evidence"]["checks"][0]["value"] == "restarted"
    assert told.park("n1") is None and told.sends.phone == [] and told.sends.banners == []
    told.look(599)
    assert len(told.started) == 1


def test_k2_no_clear_without_its_evidence(told):
    """Red when the clear does not go through ``clear_checked``."""
    told.answers = [{"outcome": "pass"}]
    told.build()
    told.latch_job()
    _unwritable_history(told)
    told.attempt()
    assert told.latched() and told.state().fails == 1


def test_k3_only_what_was_checked_is_cleared(told):
    """Red when the clear goes by the texts, not the serials of the line."""
    told.answers = [{"outcome": "pass", "during": lambda: told.latch_job()}]  # the same text again
    told.build()
    told.latch_job()
    told.attempt()
    assert told.latched() and told.clears() == [] and told.state().fails == 1


def _mode_human(told):
    told.policy_latch(mode="human")


def _expired(told):
    told.broken = PolicyError("expired", "made up")


def _other_router(told):
    told.world.router = OTHER_ROUTER


def _cap_reached(told):
    append_event(told.world.folder("n1"), {"event": "clear", "by": "maint_recover"})


@pytest.mark.parametrize("change, wait", [(_mode_human, 2), (_expired, 2), (_other_router, 2), (_cap_reached, 2), (None, 61)],
                         ids=["human", "expired", "router", "cap", "old"])  # fmt: skip
def test_k4_all_is_read_again_before_the_clear(told, change, wait):
    """Red when that check is dropped."""
    told.policy_latch(max_recoveries_per_day=1)
    told.answers = [{"outcome": "pass"}]
    told.build()
    told.latch_job()
    told.begin()
    assert len(told.started) == 1
    if change is not None:
        change(told)
    told.look(wait)
    assert told.latched() and [e for e in told.clears() if "evidence" in e] == [] and told.state().fails == 1


def test_k5_a_pass_that_did_not_clear_waits_ten_minutes(told):
    """Red when the next run starts at once."""
    told.answers = [{"outcome": "pass"}, {"outcome": "pass"}]
    told.build()
    told.latch_job()
    _unwritable_history(told)
    told.attempt()
    for _ in range(299):  # 598 s of looks, with a neutral ready each time
        told.neutral()
        told.look()
    assert len(told.started) == 1
    told.begin()
    assert len(told.started) == 2 and told.started[1].at - told.started[0].at >= 600


# ---- K6 to K9: tries, the cap, away from home ----------------------------------------


def test_k6_six_failed_tries_park_and_the_tries_go_on(told):
    """Red when the count is wrong, or the park stops the tries."""
    told.answers = [{"outcome": "cannot_run", "boot_count": None}] * 6 + [{"outcome": "pass"}]
    told.build()
    told.latch_job()
    for number in range(6):
        assert told.park("n1") is None, number
        told.attempt(wait=600)
    assert told.reason() == "recover_failed" and len(told.started) == 6
    gaps = [b.at - a.at for a, b in zip(told.started, told.started[1:], strict=False)]
    assert all(gap >= 600 for gap in gaps), gaps
    told.look()
    assert len(told.sends.phone) == 1
    told.attempt(wait=600)
    assert len(told.started) == 7 and not told.latched() and told.park("n1") is None


def test_a_power_off_latch_gets_no_try_and_no_restart(told):
    """Red when the keeper's recovery treats ``power`` as a class a machine may check."""
    told.answers = [{"outcome": "fail"}] * 3
    told.build()
    told.latch_job(cls="power")
    for _ in range(3):
        told.attempt(wait=600)
    assert told.started == [] and told.latched()


def test_k6b_power_would_not_help_another_class(told):
    """Red when the class of the failing check is not looked at."""
    told.answers = [{"outcome": "fail", "cls": "wireless"}] * 7
    told.build()
    told.latch_job(cls="wireless")
    for _ in range(6):
        told.attempt(wait=600)
    assert told.reason() == "latched_wait"
    told.look()
    assert len(told.sends.phone) == 1
    told.attempt(wait=600)
    assert len(told.started) == 7


def test_k7_a_held_console_is_no_try(told):
    """Red when ``lock_held`` counts as a try."""
    told.answers = [{"outcome": "lock_held", "boot_count": None}] * 7 + [{"outcome": "fail"}]
    told.build()
    told.latch_job()
    for _ in range(7):
        told.attempt(wait=60)
    assert len(told.started) == 7 and told.state().fails == 0 and told.park("n1") is None
    gaps = [b.at - a.at for a, b in zip(told.started, told.started[1:], strict=False)]
    assert all(60 <= gap < 80 for gap in gaps), gaps
    told.attempt(wait=60)
    assert told.state().fails == 1


def test_k8_the_cap_is_counted_on_disk_by_day(told):
    """Red when the count is kept in memory, or only lines of today itself count."""
    told.policy_latch(max_recoveries_per_day=2)
    told.latch_job()
    for _ in range(2):
        _cap_reached(told)
    told.build()  # a keeper that cleared nothing itself
    told.attempt()
    assert told.reason() == "recover_cap" and told.started == []
    told.day_offset = 86400.0  # past local midnight
    told.answers = [{"outcome": "lock_held", "boot_count": None}]
    told.attempt()
    assert len(told.started) == 1 and told.park("n1") is None
    for _ in range(2):
        append_event(told.world.folder("n1"), {"event": "clear", "by": "maint_recover", "t": time.time() + 2 * 86400})
    told.attempt(wait=60)
    assert len(told.started) == 1 and told.reason() == "recover_cap"


def test_k9_away_from_home_is_no_try_and_is_said_after_an_hour(told):
    """Red when the router is not looked at, or the silence goes on for ever."""
    told.world.router = OTHER_ROUTER
    told.build()
    told.latch_job()
    told.look()
    told.look(3598)
    assert told.started == [] and told.park("n1") is None
    told.look(2)
    assert told.started == [] and told.reason() == "latched_wait"
    told.world.router = ROUTER
    told.begin()
    assert len(told.started) == 1


# ---- K10 to K12 ----------------------------------------------------------------------


def test_k10_a_persons_case_is_asked_once(told):
    """Red when the tries go on after the park is cleared."""
    told.answers = [{"outcome": "fail", "park": "debugger_stopped", "reason": "needs_person", "boot_count": None,
                     "checks": []}]  # fmt: skip
    told.build()
    told.latch_job("o3", text="first")
    told.latch_job("o3", text="second")
    told.attempt("o3")
    told.look()
    assert told.reason("o3") == "debugger_stopped" and len(told.sends.phone) == 1
    assert clear_park(told.world.folder("o3"))
    for _ in range(4):
        told.attempt("o3", wait=600)
    assert told.reason("o3") == "latched_wait" and len(told.started) == 1


@pytest.mark.parametrize("case", ["human", "no_start_job", "cap_0", "no_serial"])
def test_k11_no_recovery_parks_as_before(told, case):
    """Red when a cap of 0 parks ``recover_cap``, or a job is started for a latch without a serial."""
    if case == "human":
        told.policy_latch(mode="human")
    elif case == "cap_0":
        told.policy_latch(max_recoveries_per_day=0)
    elif case == "no_start_job":
        told.parts.start_job = None
    told.build()
    if case == "no_serial":
        told.latch("n1")  # a record without a serial, class other
    else:
        told.latch_job()
    told.look()
    assert told.reason() == "latched_wait" and told.started == []
    for _ in range(4):
        told.attempt(wait=600)
    assert told.reason() == "latched_wait" and told.started == []


def test_k11b_back_to_human_parks_and_tells_again(told):
    """Red when the keeper still holds the console's park as written after the recovery removed it."""
    told.policy_latch(mode="human")
    told.answers = [{"outcome": "cannot_run", "boot_count": 8}] * 6 + [{"outcome": "fail", "boot_count": 9}]
    told.build()
    told.latch_job()
    told.look()
    told.policy_latch(mode="recover")
    for _ in range(6):
        told.attempt(wait=600, parks=False)
    assert told.reason() == "recover_failed"
    told.attempt(wait=600, parks=False)
    assert told.park("n1") is None
    told.policy_latch(mode="human")
    before = len(told.sends.phone)
    told.look()
    assert told.reason() == "latched_wait" and len(told.sends.phone) == before + 1


@pytest.mark.parametrize("case", ["send_fails", "left_before"])
def test_k12_only_a_neutral_that_left_after_the_asking_counts(told, case):
    """Red when "the last send was fine" is enough."""
    told.build()
    told.latch_job()
    if case == "send_fails":
        told.down.add("n1")
    else:
        told.neutral()
    told.look()
    if case == "send_fails":
        told.neutral()
    told.look()
    assert told.started == []  # not yet 3 s
    told.look()
    assert [job.neutral for job in told.started] == [False]


# ---- K13, K14: the children ----------------------------------------------------------


def test_k14_a_pass_of_a_job_the_machine_slept_through_is_not_used(told):
    """Red when ``slept()`` is not looked at."""
    told.answers = [{"outcome": "pass"}]
    told.build()
    told.latch_job()
    told.begin()
    told.world.clock.advance(30)  # only the clock that goes on in a sleep
    told.look()
    assert told.latched() and told.clears() == []


def test_k14_no_job_while_a_rebuild_is_due(told):
    """Red when ``rebuild_due`` is not looked at."""
    told.build()
    told.latch_job()
    told.keeper.rebuild_due = True
    told.attempt()
    assert told.started == []


def test_k14_stubborn_children_are_ended_side_by_side(told, monkeypatch):
    """Red when they are waited for one after the other."""
    monkeypatch.setattr(jobs, "TERMINATE_WAIT_S", 1.0)
    told.answers = [{"outcome": "pass", "hang": True, "stubborn": True}] * 2
    told.build()
    told.latch_job("n1")
    told.latch_job("o3")
    told.look()
    told.neutral("n1")
    told.neutral("o3")
    told.look()
    assert len(told.started) == 2
    told.keeper.recovery.terminate_all()
    began = time.monotonic()
    told.keeper.recovery.end_all()
    assert time.monotonic() - began < 1.8 and told.events.count("kill") == 2
    assert all(state.job is None and state.fails == 0 for state in told.keeper.recovery._consoles.values())


@pytest.mark.parametrize("how", ["stop", "window"])
def test_k14_a_stop_and_a_window_signal_the_child_before_the_last_neutral(told, monkeypatch, how):
    """Red when the children are signalled after ``close``, or are left to run."""
    monkeypatch.setattr(keeper_module, "LATCH_LOOK_S", 0.05)
    monkeypatch.setattr(recovery_module, "NEUTRAL_WAIT_S", 0.1)
    told.parts.clock = told.parts.sleep_clock = time.monotonic
    plain = told.parts.sender

    def sender(host):
        send, udp = plain(host)

        def recorded(packet):
            told.events.append(("packet", told.ident_of[host], packet == NEUTRAL_PACKET))
            send(packet)

        return recorded, udp

    told.parts.sender = sender
    told.answers = [{"outcome": "pass", "hang": True}]
    told.latch_job()
    told.start()
    assert wait_until(lambda: told.children, 10), told.log()
    fd = None
    try:
        if how == "window":
            fd = windowlock.take(windowlock.lock_path(guard_socket_path()))
            assert wait_until(lambda: "stepped aside" in told.log(), 10)
        else:
            told.end()
        assert wait_until(lambda: "terminate" in told.events, 10)
        after = told.events[told.events.index("terminate") + 1 :]
        packets = [event for event in after if event[0] == "packet" and event[1] == "n1"]
        assert packets and all(event[2] for event in packets), after
        assert told.children[0].done.is_set() and "did not clear" not in told.log()
    finally:
        if fd is not None:
            windowlock.release(fd)
    if how == "window":
        told.end()
    assert len(told.clears()) == 0


HOLDER = """
import sys
from pathlib import Path
from threeds_mcp.server.machinelock import MachineLock
lock = MachineLock(Path(sys.argv[1]))
assert lock.acquire() is None
print("held", flush=True)
sys.stdin.read()
"""


def test_k14_a_console_another_process_holds_answers_lock_held(told):
    """Red when ``lock_held`` is taken as a failed try (the second keeper after a killed one)."""
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)

    def answer():
        sources = maint.Sources(
            load=lambda: told.world.policy, enabled_ids=lambda: told.world.consoles, connect=ours.dup,
            mode=lambda: "unattended", parent=os.getpid, folder=told.world.folder, parts=MagicMock(),
        )  # fmt: skip
        report = maint.recover_console("n1", True, sources)
        assert report.outcome == maint.LOCK_HELD, (report.outcome, report.reason)
        return report.line().encode()

    told.answers = [{"data": answer}]
    told.build()
    told.latch_job()
    child = subprocess.Popen([sys.executable, "-c", HOLDER, str(told.world.folder("n1"))], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])})  # fmt: skip
    try:
        assert child.stdout.readline().strip() == b"held"
        assert MachineLock(told.world.folder("n1")).acquire() is not None
        told.attempt()
        assert len(told.started) == 1 and told.state().fails == 0 and told.latched() and told.park("n1") is None
    finally:
        child.stdin.close()
        child.wait(10)
        child.stdout.close()
        ours.close()
        theirs.close()


# ---- K15 to K18: parks ---------------------------------------------------------------


def test_k15a_an_answer_ends_console_silent(told):
    """Red when the park waits for a pass."""
    told.answers = [{"outcome": "fail"}]
    told.build()
    told.latch_job()
    write_park(told.world.folder("n1"), "console_silent")
    told.attempt()
    assert told.park("n1") is None and told.latched()


@pytest.mark.parametrize("note, count", [(7, 7), (None, None)], ids=["note", "none"])
def test_k15bc_a_park_gets_the_count_that_is_known(told, note, count):
    """Red when the restart note is not read, or a count is made up."""
    told.answers = [{"outcome": "fail", "park": "boot_paused", "boot_count": None}]
    told.build()
    told.latch_job()
    if note is not None:
        write_note(told.world.folder("n1"), RestartNote(time.time(), note))
    told.attempt()
    assert told.reason() == "boot_paused" and told.park("n1").boot_count == count


def test_k15d_the_park_that_is_over_goes_before_the_new_one_is_written(told):
    """Red when the line's park is written first."""
    told.answers = [{"outcome": "fail", "park": "app_open", "boot_count": 8}]
    told.build()
    told.latch_job()
    write_park(told.world.folder("n1"), "app_open", boot_count=7)
    told.attempt()
    assert told.reason() == "app_open" and told.park("n1").boot_count == 8


@pytest.mark.parametrize("reason, stays", [("recover_failed", False), ("app_open", False), ("recover_cap", False),
                                           ("debugger_stopped", True)])  # fmt: skip
def test_k16_a_persons_clear_ends_these_parks_at_the_next_serve(told, reason, stays):
    """Red when the list of parks that end with the latch is wrong."""
    write_park(told.world.folder("n1"), reason)
    told.build()
    told.keeper.serve()
    assert (told.reason() == reason) is stays


@pytest.mark.parametrize("case", ["ok", "damaged", "refused"])
def test_k17_the_unknown_calls_go_only_after_the_clear(told, case):
    """Red when the list is recovered before the clear."""
    folder = told.world.folder("n1")
    told.build()
    told.latch_job()
    ledger = UnknownLedger(folder)
    ledger.add("made_up", "run", time.time())
    ident = ledger.state().entries[0]["id"]
    answer = {"outcome": "pass", "ledger_ids": [ident]}
    if case == "refused":
        answer["during"] = lambda: told.latch_job()
    if case == "damaged":
        (folder / UNKNOWN_FILE).write_text("{", encoding="utf-8")
    told.answers = [answer]
    told.attempt()
    if case == "ok":
        assert not told.latched() and ledger.state().count == 0
    elif case == "damaged":
        assert not told.latched() and (folder / UNKNOWN_FILE).read_text(encoding="utf-8") == "{"
    else:
        assert told.latched() and [entry["id"] for entry in ledger.state().entries] == [ident]


def test_k18b_the_program_as_it_runs_has_a_recovery(isolated_env, monkeypatch):
    """Red when ``run_keeper``'s own parts have no ``start_job``."""
    seen = []

    def fake_keeper(sock_path, parts):
        seen.append(parts)
        made = MagicMock()
        made.build.return_value = False
        return made

    monkeypatch.setattr(keeper_module, "Keeper", fake_keeper)
    monkeypatch.setattr(keeper_module, "load_installed", lambda **kwargs: None)
    monkeypatch.setattr(keeper_module, "audit", lambda: SimpleNamespace(problems=[]))
    assert keeper_module.run_keeper(guard_socket_path()) == keeper_module.EXIT_NOT_STARTED
    assert seen[0].start_job is jobs.start_child
    assert keeper_module.KeeperParts().start_job is None


# ---- K20, K21 ------------------------------------------------------------------------


def test_k20_our_own_late_restart_is_not_a_persons_start(told):
    """Red when the plain count ends the park, or a person's start does not."""
    told.answers = [{"outcome": "cannot_run", "boot_count": None}] * 6 + [
        {"outcome": "fail", "boot_count": 8}, {"outcome": "fail", "boot_count": 9}]  # fmt: skip
    told.build()
    told.latch_job()
    folder = told.world.folder("n1")
    write_note(folder, RestartNote(time.time(), 7))
    restartbound._write(folder / restartbound.RECORD_FILE, restartbound._Record(told.serials("n1"), 7, 1))  # noqa: SLF001
    for _ in range(6):
        told.attempt(wait=600)
    assert told.reason() == "recover_failed" and told.park("n1").boot_count == 7
    told.attempt(wait=600)
    assert told.reason() == "recover_failed" and told.state().fails == 7
    told.attempt(wait=600)
    assert told.park("n1") is None and told.state().fails == 1


def test_k21_a_history_that_cannot_be_read_is_no_try(told, monkeypatch):
    """Red when it counts towards ``recover_failed``, or is read again at once."""
    reads = []
    plain = recovery_module.read_history
    monkeypatch.setattr(recovery_module, "read_history", lambda folder: reads.append(1) or plain(folder))
    told.build()
    told.latch_job()
    with open(told.world.folder("n1") / HISTORY_FILE, "ab") as out:
        out.write(b'{"torn"')
    told.look()
    assert told.reason() == "latched_wait" and told.started == [] and len(reads) == 1
    told.look(2)
    told.look(596)
    assert len(reads) == 1
    told.look(2)
    assert len(reads) == 2 and told.started == [] and told.state().fails == 0


# ---- R1 to R9: the cure of the as-built review (brief UN-U3c-2c) ----------------------


def test_r1_a_job_of_another_console_behind_the_id_is_dropped(told):
    """Red when the console's host is not kept with its job."""
    told.answers = [{"outcome": "pass", "hang": True}]
    told.build()
    told.latch_job()
    told.begin()
    told.ident_of["192.0.2.77"] = "n1"
    told.world.consoles = {**told.world.consoles, "n1": "192.0.2.77"}
    told.world.clock.advance(60)
    told.awake.advance(60)
    told.keeper.look_at_consoles()
    assert told.keeper.rebuild_due
    told.keeper.close()
    assert told.keeper.build()
    told.children[0].done.set()
    told.look()
    assert told.latched() and told.clears() == [] and told.state().fails == 0 and told.park("n1") is None


def _checks(restart, ok=None):
    return [{"class": "input", "name": "no_debugger", "value": "a debugger", "ok": False},
            {"class": "input", "name": "restart", "value": restart, "ok": ok}]  # fmt: skip


def test_r2_nothing_was_sent_so_power_would_not_help(told):
    """Red when the value of the ``restart`` check is not read. A later try that did restart still says POWER."""
    told.answers = [{"outcome": "cannot_run", "checks": _checks("not sent")}] * 6 + [
        {"outcome": "fail", "checks": _checks("restarted", True)}]  # fmt: skip
    told.build()
    told.latch_job()
    for _ in range(6):
        told.attempt(wait=600)
    assert told.reason() == "latched_wait"
    told.attempt(wait=600)
    assert told.reason() == "recover_failed"


@pytest.mark.parametrize("case", ["cannot_start", "no_line"])
def test_r3_a_job_that_never_ran_parks_no_power(told, case):
    """Red when a try without a line parks ``recover_failed``, or the log does not say there was no line."""
    if case == "cannot_start":

        def broken(*_args):
            raise OSError(2, "made up")

        told.parts.start_job = broken
    else:
        told.answers = [{"data": lambda: b""}] * 6
    told.build()
    told.latch_job()
    for _ in range(6):
        told.attempt(wait=600)
    assert told.reason() == "latched_wait" and "(6 in a row; no line)" in told.log()


def test_r3b_only_a_code_word_of_the_line_is_logged(told):
    """Red when the reason is logged as it is, or not at all."""
    told.answers = [{"outcome": "not_started", "reason": "policy_expired"}, {"outcome": "fail", "reason": "made up/words"}]
    told.build()
    told.latch_job()
    told.attempt()
    told.attempt(wait=600)
    log = told.log()
    assert "(1 in a row; not_started policy_expired)" in log and "(2 in a row; fail)" in log and "made up" not in log


def test_r5_all_passed_and_the_clear_failed_is_no_case_for_power(told):
    """Red when a ``pass`` that could not clear parks ``recover_failed``."""
    told.answers = [{"outcome": "pass"}] * 6
    told.build()
    told.latch_job()
    _unwritable_history(told)
    for _ in range(6):
        told.attempt(wait=600)
    assert told.latched() and told.reason() == "latched_wait"


def test_r6_a_park_that_could_not_be_removed_goes_at_a_later_look(told, monkeypatch):
    """Red when the parks are judged only at a build."""
    told.answers = [{"outcome": "fail"}] * 6 + [{"outcome": "pass"}]
    told.build()
    told.latch_job()
    for _ in range(6):
        told.attempt(wait=600)
    assert told.reason() == "recover_failed"
    failed = []

    def once(folder, **kwargs):
        if not failed:
            failed.append(folder)
            raise OSError(60, "made up")
        return clear_park(folder, **kwargs)

    monkeypatch.setattr(recovery_module, "clear_park", once)
    told.attempt(wait=600)
    assert failed and not told.latched() and told.reason() == "recover_failed"
    told.look()
    assert told.park("n1") is None


def _persons_clear(told, ident="n1"):
    """As a person's clear in the guard window: the keeper steps aside, the latch files go, and it builds again."""
    told.keeper.close()
    for name in (GUARD_LATCH_FILE, PENDING_LATCH_FILE):
        (told.world.folder(ident) / name).unlink(missing_ok=True)
    assert told.keeper.build()


@pytest.mark.parametrize("case", ["in_a_row", "another_line", "latch_gone"])
def test_r7_a_lock_held_for_an_hour_is_said(told, case):
    """Red when the time is not counted, or is not started again by another line or by the latch's end."""
    held = {"outcome": "lock_held", "boot_count": None}
    told.answers = [held] * 57 + ([{"outcome": "fail"}] if case == "another_line" else []) + [held] * 5
    told.build()
    told.latch_job()
    told.attempt()
    since = told.world.clock()
    for _ in range(56):
        told.attempt(wait=60)
    assert 59 * 60 < told.world.clock() - since < 3600 and told.park("n1") is None
    if case == "another_line":
        told.attempt(wait=60)  # the fail
        told.attempt(wait=600)  # held again: the hour starts anew
    elif case == "latch_gone":
        _persons_clear(told)
        told.look()
        assert not told.latched()
        told.latch_job(text="another")
    for _ in range(4):
        told.attempt(wait=60)
    if case == "in_a_row":
        assert told.world.clock() - since > 61 * 60 and told.reason() == "latched_wait"
    else:
        assert told.park("n1") is None


def test_r8_a_second_day_is_logged_again(told):
    """Red when a failed try or a clear is logged only once in the keeper's life."""
    told.answers = [{"outcome": "fail"}, {"outcome": "pass"}] * 2
    told.build()
    for day in (0, 1):
        told.day_offset = day * 86400.0
        told.latch_job(text=f"day {day}")
        told.attempt(wait=600)
        told.attempt(wait=600)
        assert not told.latched()
        told.look()
    log = told.log()
    assert log.count("did not clear the latch (1 in a row; fail)") == 2
    assert log.count("was cleared after its checks passed (1 today)") == 2


def test_r9_a_new_latch_does_not_wait_for_the_old_ones_retry(told):
    """Red when ``due`` outlives the latch."""
    told.answers = [{"outcome": "fail"}]
    told.build()
    told.latch_job()
    told.attempt()
    _persons_clear(told)
    told.look()
    assert not told.latched()
    told.latch_job(text="another")
    since = told.world.clock()
    told.attempt()
    assert len(told.started) == 2 and told.started[1].at - since <= 10


# -- the second check of the cure: what the owner is told after six tries, with the real job code over fake parts ---------


def _real_tries(told, count, looks, *, neutral=True, settled=None):
    """Make the next ``count`` jobs the real ``recover_console`` over ``Fake`` parts; the fakes of the jobs that ran."""
    ran = []

    def job():
        kwargs = {} if settled is None else {"settled": settled}
        fake = Fake(told.world.folder("n1"), *looks(len(ran)), console="n1", policy=NO, **kwargs)
        fake.parts.wall = time.time
        ends = []

        def connect():
            ours, other = socket.socketpair()
            ends.append(other)
            return ours

        sources = maint.Sources(
            load=lambda: NO, enabled_ids=lambda: ("n1", "o3"), connect=connect, mode=lambda: "unattended", parent=os.getpid,
            folder=told.world.folder, parts=lambda policy, ident: restartbound.bounded(fake.parts),
        )  # fmt: skip
        fake.report = maint.recover_console("n1", neutral, sources)
        ran.append(fake)
        return fake.report.line().encode()

    told.answers = [{"data": job}] * count
    return ran


def _values(fake):
    return {check["name"]: check["value"] for check in fake.report.checks}


@pytest.mark.parametrize("got, park", [("torn", "latched_wait"), ("not read", "recover_failed")])
def test_r12_power_does_not_mend_a_file_that_is_not_whole(told, monkeypatch, got, park):
    """Red when a file that was read after the restart and is not whole counts as a case for POWER."""
    folder = told.world.folder("n1")
    folder.mkdir(parents=True, exist_ok=True)
    told.build()
    lastwrite.begin(folder)
    lastwrite.note_put(folder, "/3ds/a.bin", "aa" * 32, 100, lastwrite.BEFORE_NO)
    time.sleep(0.01)
    told.latch_job(cls="other")
    whole = link.Settled(link.ResultKind.OK, "ok", "console_reply", value=("bb" * 32, 50))
    answer = whole if got == "torn" else link._refused("x", "y")
    monkeypatch.setattr(recover_module, "_opened", lambda run: contextlib.nullcontext(None))
    monkeypatch.setattr(recover_module, "FsOps", lambda opened: SimpleNamespace(hash=lambda path, budget: answer))
    restarted = link.Settled(link.ResultKind.OK, "ok", "boot_count+1")
    ran = _real_tries(told, 6, lambda n: (status(boot=7 + n), status(boot=8 + n)), settled=restarted)
    for _ in range(6):
        told.attempt(wait=600)
    assert any(fake.reboots for fake in ran) and (_values(ran[-1])["file"] == "not read") is (got == "not read")
    assert told.reason() == park


def test_r13_a_console_that_is_off_the_air_on_purpose_is_no_case_for_power(told):
    """Red when the restart value ``none`` (nothing sent, nothing asked) counts as a tried restart."""
    told.build()
    told.latch_job()
    now = time.time()
    radiorecord.write_record(told.world.folder("n1"), radiorecord.Record(now + 86400, 86400, now, "0" * 32, 7, (0, 0)))
    ran = _real_tries(told, 6, lambda n: (None,))
    for _ in range(6):
        told.attempt(wait=600)
    assert _values(ran[-1])["restart"] == "none" and not any(fake.reboots for fake in ran)
    assert told.reason() == "latched_wait"


def test_r14_a_mac_whose_packets_fail_still_names_power(told):
    """Red when a frozen console that this Mac cannot send to is told as an unclear result. Its first answer ends the park."""
    told.build()
    told.latch_job()
    ran = _real_tries(told, 6, lambda n: (None,), neutral=False)
    for _ in range(6):
        told.attempt(wait=600)
    seen = _values(ran[-1])
    assert (seen["neutral"], seen["restart"]) == ("no", "not sent") and not any(fake.looks for fake in ran)
    assert told.reason() == "console_silent"
    assert "hold POWER" in told.park("n1").hand_step
    restarted = link.Settled(link.ResultKind.OK, "ok", "boot_count+1")
    _real_tries(told, 1, lambda n: (status(boot=9), status(boot=10)), settled=restarted)
    told.attempt(wait=600)
    assert told.park("n1") is None and not told.latched()


def _other_host(told, host):
    told.ident_of[host] = "n1"
    told.world.consoles = {**told.world.consoles, "n1": host}
    told.world.clock.advance(60)
    told.awake.advance(60)
    told.keeper.look_at_consoles()
    assert told.keeper.rebuild_due
    told.keeper.close()
    assert told.keeper.build()


def test_r15_a_host_that_changed_and_changed_back_drops_the_job(told):
    """Red when only the hosts at the start and at the end of a job are compared."""
    told.answers = [{"outcome": "pass", "hang": True}]
    told.build()
    told.latch_job()
    told.begin()
    first = told.world.consoles["n1"]
    _other_host(told, "192.0.2.77")
    told.look()
    _other_host(told, first)
    told.children[0].done.set()
    told.look()
    assert told.clears() == [] and told.latched() and told.state().fails == 0


def test_r16_failed_tries_of_the_old_console_do_not_count_for_the_new_one(told):
    """Red when the count of failed tries outlives a change of host."""
    told.answers = [{"outcome": "fail"}] * 6
    told.build()
    told.latch_job()
    for _ in range(5):
        told.attempt(wait=600)
    assert told.state().fails == 5
    _other_host(told, "192.0.2.77")
    told.attempt(wait=600)
    assert told.state().fails == 1 and told.park("n1") is None


@pytest.mark.parametrize(("full", "consoles"), [(False, ("n1",)), (True, ("n2",))])
def test_a_console_without_full_control_is_left_to_a_person(tmp_path, capsys, monkeypatch, full, consoles):
    box = Recovers(tmp_path, capsys, monkeypatch)
    box.build()
    box.full_control(*consoles)
    box.world.policy = replace(box.world.policy, full_control=full)
    assert not box.keeper.recovery.serves("n1")
    box.full_control("n1")
    assert box.keeper.recovery.serves("n1")
