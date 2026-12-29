"""The tests on purpose (guardapp/proofs.py): armed acts only inside the play, a row needs a reading and a Yes.

Every effect is a fake: no process is signalled, Wi-Fi is not touched, no console is opened.
"""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from threeds_mcp.config import console_state_dir
from threeds_mcp.guardapp import proofs
from threeds_mcp.link import client as link
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.unattended import freeze, policy
from threeds_mcp.unattended.controlcmd import Answer

TESTAPP = 0x1122334455667788  # made up
TODAY = date(2030, 1, 2)


def status(pid=100, *, playing=False, latched=False, actions=(), other=None) -> Answer:
    ids = {"n1": {"latched": latched, "playing": playing}}
    if other is not None:
        ids["n2"] = {"latched": False, "playing": other}
        actions = tuple(f"n1: {a}" for a in actions)
    return Answer({"mode": "unattended", "ids": ids, "last_actions": list(actions)}, pid)


def console_status(**kw):
    values = {"build": 42, "boot_count": 7, "running_title": TESTAPP, "debugger_arm": 0, "uptime_s": 900} | kw
    return SimpleNamespace(**values)


class Rig:
    def __init__(self) -> None:
        self.now = 1000.0
        self.killed: list[int] = []
        self.cuts = 0
        self.wifi: bool | None = True
        self.looks = [console_status()]
        self.work: list = []
        self.proofs = proofs.Proofs(proofs.ProofParts(
            clock=lambda: self.now, wall=lambda: self.now, today=lambda: TODAY, kill=self.killed.append,
            cut_wifi=self._cut, wifi_on=lambda: self.wifi, console=lambda: SimpleNamespace(
                directory=console_state_dir("n1"), look=self._look),
            testapp_ids=lambda: (f"{TESTAPP:016X}",), spawn=self.work.append))  # fmt: skip

    def _cut(self) -> bool:
        self.cuts += 1
        return True

    def _look(self):
        return self.looks.pop(0) if len(self.looks) > 1 else self.looks[0]

    def run(self) -> None:
        while self.work:
            self.work.pop(0)()

    def tick(self, answer, after: float = 0.5) -> None:
        self.now += after
        self.proofs.tick(answer)

    def arm(self, kind: str) -> None:
        assert self.proofs.arm(kind)[0]
        self.run()
        if kind != "restart":
            self.tick(status())

    def play(self, seconds: float, answer: Answer | None = None) -> None:
        for _ in range(int(seconds / 0.5) + 1):
            self.tick(answer or status(playing=True))


@pytest.fixture
def rig() -> Rig:
    return Rig()


# -- C1: an armed test acts only inside the play -------------------------------------


@pytest.mark.parametrize("kind", ["kill", "wifi"])
def test_acts_once_four_seconds_into_a_nine_second_play(rig: Rig, kind: str) -> None:
    rig.arm(kind)
    rig.play(3.5)
    assert rig.killed == [] and rig.cuts == 0
    rig.play(5.0)
    assert (rig.killed, rig.cuts) == (([100], 0) if kind == "kill" else ([], 1))


def test_no_play_in_two_minutes_does_nothing(rig: Rig) -> None:
    rig.arm("kill")
    for _ in range(250):
        rig.tick(status())
    assert rig.killed == [] and rig.proofs.phase == "idle" and "Nothing was done" in rig.proofs.text
    rig.play(9)
    assert rig.killed == []


def test_a_play_that_ends_at_three_seconds_does_nothing(rig: Rig) -> None:
    rig.arm("kill")
    rig.play(3.0)
    rig.tick(status(actions=("play: 3 steps, 3000 ms",)))
    rig.play(9)
    assert rig.killed == [] and rig.proofs.phase == "idle"


@pytest.mark.parametrize("end", ["cancel", "stop_locked"])
def test_cancel_and_stop_disarm(rig: Rig, end: str) -> None:
    rig.arm("kill")
    rig.play(2)
    if end == "cancel":
        rig.proofs.click("cancel")
    else:
        rig.tick(status(latched=True))
    rig.play(9)
    assert rig.killed == []


@pytest.mark.parametrize(
    "changed",
    [
        status(101, playing=True),  # another keeper
        status(playing=True, actions=("play: 1 steps, 50 ms",)),  # another play since it was first seen
        None,  # the keeper did not answer
    ],
)
def test_a_play_that_is_not_the_same_does_nothing(rig: Rig, changed) -> None:
    rig.arm("kill")
    rig.play(2)
    rig.tick(changed)
    rig.play(9)
    assert rig.killed == []


def test_a_gap_in_the_readings_does_nothing(rig: Rig) -> None:
    rig.arm("kill")
    rig.play(1)
    rig.tick(status(playing=True), after=5.0)
    assert rig.killed == []


def test_another_console_playing_does_nothing(rig: Rig) -> None:
    rig.arm("kill")
    rig.play(9, status(playing=True, other=True))
    assert rig.killed == []


@pytest.mark.parametrize("first", [None, status(latched=True), status(playing=True)])
def test_a_bad_first_reading_disarms(rig: Rig, first) -> None:
    rig.proofs.arm("kill")
    rig.tick(first)
    rig.play(9)
    assert rig.killed == []


# -- C2: a row needs the machine's reading and the owner's Yes -----------------------


def killed(rig: Rig) -> None:
    rig.arm("kill")
    rig.play(4.5)
    assert rig.killed == [100]


def test_kill_row_needs_the_reading_and_the_yes(rig: Rig) -> None:
    killed(rig)
    assert rig.proofs.answer(True)[0] is False  # the click alone: nothing was read yet
    rig.tick(None)
    rig.tick(status(101, latched=True))
    assert rig.proofs.phase == "asking" and proofs.rows() == {}
    assert rig.proofs.click("proof_yes")[0]
    row = proofs.rows()["STOP-KILL"]
    assert row == {"date": TODAY, "build": 42}


@pytest.mark.parametrize("end", ["no", "silence", "cancel"])
def test_no_row_without_a_yes(rig: Rig, end: str) -> None:
    killed(rig)
    rig.tick(status(101, latched=True))
    if end == "no":
        rig.proofs.click("proof_no")
    elif end == "cancel":
        rig.proofs.cancel()
    else:
        rig.tick(None, after=700)
    assert rig.proofs.answer(True)[0] is False
    assert proofs.rows() == {}
    if end != "cancel":
        assert proofs.NO_FULL_CONTROL in rig.proofs.text


@pytest.mark.parametrize(
    "after, words",
    [(status(101), "not locked"), (status(100), "not stopped"), (None, "No new keeper")],
)
def test_a_bad_kill_reading_asks_nothing(rig: Rig, after, words: str) -> None:
    killed(rig)
    for _ in range(160):
        rig.tick(after)
    assert rig.proofs.phase == "idle" and words in rig.proofs.text
    assert proofs.rows() == {}


def test_a_new_failed_try_removes_the_old_pass(rig: Rig) -> None:
    killed(rig)
    rig.tick(status(101, latched=True))
    rig.proofs.answer(True)
    killed_again = Rig()
    killed(killed_again)
    assert proofs.rows() == {}


def test_an_unread_build_is_no_row(rig: Rig) -> None:
    rig.looks = [None]
    killed(rig)
    rig.tick(status(101, latched=True))
    assert rig.proofs.answer(True)[0] is False and proofs.rows() == {}


def test_wifi_row_needs_off_then_on_and_the_lock(rig: Rig) -> None:
    rig.arm("wifi")
    rig.play(4.5)
    rig.wifi = False
    rig.tick(status(latched=True))
    assert rig.proofs.phase == "watching"
    rig.wifi = True
    rig.tick(status(latched=True))
    assert rig.proofs.phase == "asking"
    rig.proofs.answer(True)
    assert set(proofs.rows()) == {"STOP-WIFI"}


@pytest.mark.parametrize(
    "states, latched, words",
    [([True], True, "not seen off"), ([False], True, "not seen on"), ([False, True], False, "not locked")],
)
def test_a_bad_wifi_reading_asks_nothing(rig: Rig, states, latched: bool, words: str) -> None:
    rig.arm("wifi")
    rig.play(4.5)
    for i in range(130):
        rig.wifi = states[min(i, len(states) - 1)]
        rig.tick(status(latched=latched))
    assert rig.proofs.phase == "idle" and words in rig.proofs.text and proofs.rows() == {}


def test_front_row_needs_a_refusal_note_and_no_play(rig: Rig) -> None:
    folder = console_state_dir("n1")
    proofs.note_refused(folder, wall=lambda: rig.now - 50)  # left over from before the click
    rig.arm("front")
    rig.tick(status())
    assert rig.proofs.phase == "armed"
    proofs.note_refused(folder, wall=lambda: rig.now)
    rig.tick(status())
    assert rig.proofs.phase == "asking" and proofs.rows() == {}
    rig.proofs.answer(True)
    assert set(proofs.rows()) == {"STOP-FRONT"}


@pytest.mark.parametrize("answer", [status(playing=True), status(actions=("play: 1 steps, 40 ms",)), status(101)])
def test_front_fails_when_a_press_played(rig: Rig, answer: Answer) -> None:
    rig.arm("front")
    proofs.note_refused(console_state_dir("n1"), wall=lambda: rig.now)
    rig.tick(answer)
    assert rig.proofs.phase == "idle" and proofs.rows() == {}


# -- the restart test ----------------------------------------------------------------


def restart(rig: Rig, monkeypatch: pytest.MonkeyPatch, kind: str = "restarted") -> list:
    sent: list = []

    def fake(parts, *, title_ids, status):
        sent.append(True)
        return freeze.Outcome(kind, boot_before=7)

    monkeypatch.setattr(freeze, "restart_for_proof", fake)
    rig.arm("restart")
    return sent


class FakeLink:
    """One login: the STATUS of the last look, and a REBOOT that is written down."""

    def __init__(self, status) -> None:
        self.status, self.reboots = status, []

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        return None

    def read_only(self, role, call):
        return SimpleNamespace(kind=link.ResultKind.OK, code="ok", value=self.status)

    def reboot(self, force):
        self.reboots.append(force)
        return link.Settled(link.ResultKind.OK, "ok", "boot_count+1")


@pytest.mark.parametrize(("open_now", "sends"), [
    ({}, [True]), ({"running_title": TESTAPP + 1}, []), ({"debugger_arm": 1}, []), ({"boot_count": 8}, []),
    ({"uptime_s": 10}, []),
], ids=["testapp", "not-listed", "debugger-on", "started-again", "just-started"])  # fmt: skip
def test_the_restart_test_passes_the_real_last_look_only_for_a_listed_app(monkeypatch, open_now, sends) -> None:
    """The real ``freeze`` path: no rules allow a forced restart before this test, and the last look must not ask them."""

    def no_rules():
        raise policy.PolicyError("no rules")

    lk = FakeLink(console_status(**open_now))
    monkeypatch.setattr(freeze, "default_link_factory", lambda target: lk)
    monkeypatch.setattr(freeze.link, "default_link_target", lambda console: object())
    monkeypatch.setattr(freeze, "_may_force", lambda *_arguments: False)  # as without any rules
    rig = Rig()
    looks = [console_status(), console_status(boot_count=8, running_title=0)]
    rig.proofs.parts = replace(rig.proofs.parts, console=lambda: freeze.Parts(
        console_state_dir("n1"), "n1", load=no_rules, look=lambda: looks.pop(0) if len(looks) > 1 else looks[0]))
    rig.arm("restart")
    assert lk.reboots == sends
    assert (rig.proofs.phase == "asking") is bool(sends)


def test_only_the_tests_on_purpose_ask_for_that_way_in() -> None:
    root = Path(proofs.__file__).parent.parent
    named = {path.name for path in root.rglob("*.py") if "restart_for_proof" in path.read_text(encoding="utf-8")}
    assert named == {"freeze.py", "proofs.py"}


def test_restart_row(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.looks = [console_status(), console_status(boot_count=8, running_title=0)]
    assert restart(rig, monkeypatch) == [True]
    assert rig.proofs.phase == "asking"
    rig.proofs.answer(True)
    assert set(proofs.rows()) == {"SN-B9"}
    assert MachineLock(console_state_dir("n1")).acquire() is None  # the console was let go


@pytest.mark.parametrize(
    "after",
    [{"boot_count": 7, "running_title": 0}, {"boot_count": 8}, {"boot_count": 8, "running_title": 0, "debugger_arm": 1}],
)
def test_restart_bad_reading_asks_nothing(rig: Rig, monkeypatch: pytest.MonkeyPatch, after: dict) -> None:
    rig.looks = [console_status(), console_status(**after)]
    restart(rig, monkeypatch)
    assert rig.proofs.phase == "idle" and proofs.rows() == {}


@pytest.mark.parametrize("before", [{"running_title": 0}, {"debugger_arm": 1}, {"uptime_s": 20}])
def test_restart_sends_nothing_unless_testapp_is_open(rig: Rig, monkeypatch, before: dict) -> None:
    rig.looks = [console_status(**before)]
    assert restart(rig, monkeypatch) == []
    assert "Nothing was done" in rig.proofs.text


def test_restart_sends_nothing_while_a_chat_holds_the_console(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    held = MachineLock(console_state_dir("n1"))
    assert held.acquire() is None
    try:
        assert restart(rig, monkeypatch) == []
    finally:
        held.release()


def test_the_card(rig: Rig) -> None:
    buttons = rig.proofs.view()["buttons"]
    assert [b.id for b in buttons] == ["test_front", "test_kill", "test_wifi", "test_restart"]
    assert all(b.yes for b in buttons)
    rig.proofs.click("test_kill")
    assert [(b.id, b.yes) for b in rig.proofs.view()["buttons"]] == [("cancel", False)]
    assert rig.proofs.arm("wifi")[0] is False
    assert os.getpid() not in rig.killed


@pytest.mark.parametrize("pid", [-1, 0, 1, "own"])
def test_only_a_keepers_process_is_signalled(monkeypatch: pytest.MonkeyPatch, pid: int) -> None:
    sent: list = []
    monkeypatch.setattr(proofs.os, "kill", lambda *a: sent.append(a))
    with pytest.raises(OSError):
        proofs._kill(os.getpid() if pid == "own" else pid)
    assert sent == []
