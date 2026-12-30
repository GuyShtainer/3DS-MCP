"""A stuck console: what may be done with it, and one restart done right (brief UN-U3b; UNATTENDED-PLAN 6.1 rows F1 to F4).

Fakes only: ``Parts`` with a clock that only its ``sleep`` moves, a list of STATUS answers and a ``reboot`` that writes down
``force`` and whether the note was on disk at that moment. Each test names the change that must turn it red."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests import test_reboot_caught as caught
from tests.fakes.errflink import FakeClock, World
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from tests.test_unattended_policy import FIXTURE, TITLE_ID, edit, parse
from threeds_mcp.config import state_dir
from threeds_mcp.gdb import catchrecord
from threeds_mcp.link import client as link
from threeds_mcp.rosalina.ledger import LEDGER_FILE
from threeds_mcp.server import poweroff, radiorecord, releaserecord
from threeds_mcp.server.latchfiles import write_pending
from threeds_mcp.server.routing import RouteTable
from threeds_mcp.unattended import freeze
from threeds_mcp.unattended import positions as switches
from threeds_mcp.unattended.park import HAND_STEPS
from threeds_mcp.unattended.policy import PolicyError

WALL = 1_700_000_000.0
LISTED = int(TITLE_ID, 16)
UNLISTED = LISTED + 1
ROW = '"W-H1" = { date = 2027-01-10, build = 5004 }\n'
YES = parse(edit("reboot_open_app = false", "reboot_open_app = true",
                 edit(ROW, ROW + '"SN-B9" = { date = 2027-01-10, build = 5004 }\n', FIXTURE)))
NO = parse()
OK = link.Settled(link.ResultKind.OK, "ok", "boot_count+1")


def status(up: int = 500, title: int | None = 0, arm: int | None = 0, boot: int = 7) -> Any:
    return SimpleNamespace(uptime_s=up, running_title=title, debugger_arm=arm, boot_count=boot, input_arm=0)


class Fake:
    """The parts of one call. ``answers`` are the looks in order, the last one repeating."""

    def __init__(self, directory: Path, *answers: Any, console: str = "n1", policy: Any = YES, connects: bool = False,
                 settled: link.Settled = OK) -> None:
        self.directory, self.clock = directory, FakeClock()
        self.answers, self.policy, self.connect_answer, self.settled = list(answers or [None]), policy, connects, settled
        self.looks, self.connect_calls = 0, 0
        self.reboots: list[tuple[bool, bool]] = []  # (force, the note was on disk)
        self.on_sleep: Any = None
        self.parts = freeze.Parts(directory, console, load=self.load, look=self.look, connect=self.connect, reboot=self.reboot,
                                  sleep=self.sleep, clock=self.clock.now, wall=self.wall)

    def wall(self) -> float:
        return WALL + self.clock.t

    def load(self) -> Any:
        if isinstance(self.policy, Exception):
            raise self.policy
        return self.policy

    def look(self) -> Any:
        self.looks += 1
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def connect(self) -> bool:
        self.connect_calls += 1
        return self.connect_answer

    def reboot(self, force: bool, boot_count: int) -> link.Settled:
        self.reboots.append((force, freeze.read_note(self.directory) is not None))
        return self.settled

    def sleep(self, seconds: float) -> None:
        self.clock.sleep(seconds)
        assert self.clock.t < 10 * freeze.CALL_CAP_S, "the call never ends"  # a lost cap fails instead of hanging
        if self.on_sleep:
            self.on_sleep()

    def run(self, needed: bool = True) -> freeze.Outcome:
        return freeze.restart_console(self.parts, needed=needed)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    path = tmp_path / "n1"
    path.mkdir()
    return path


def parked(fake: Fake, reason: str) -> None:
    assert reason in HAND_STEPS
    assert fake.run() == freeze.Outcome("park", park=reason) and fake.reboots == []


# ---- F1: an app may stand stopped --------------------------------------------------------------------------------------
def test_f1a_a_catch_record_of_a_running_app_stops_every_restart(folder):
    """Red when only ``stopped_like`` counts."""
    catchrecord.write("n1", 5, "running", directory=folder)
    fake = Fake(folder, status(title=0))
    parked(fake, "debugger_stopped")
    assert fake.looks == 0


def test_f1b_an_unreadable_catch_record_counts(folder):
    """Red when ``catchrecord.read`` giving None means "none"."""
    catchrecord.record_path("n1", folder).write_text("{", encoding="utf-8")
    parked(Fake(folder, status(title=0)), "debugger_stopped")


def test_f1c_the_stopped_class_as_the_second_reason_counts(folder):
    """Red when only the first reason is read."""
    (folder / "latch.json").write_text('{"reason": "other"}', encoding="utf-8")
    write_pending("catch_lost_stopped: the server ended with the app stopped", folder)
    parked(Fake(folder, status(title=0)), "debugger_stopped")


def test_f1_another_latch_is_no_stopped_app(folder):
    write_pending("catch_lost: a running app", folder)
    assert Fake(folder, status()).run().kind == "restarted"


# ---- F2: the forced restart --------------------------------------------------------------------------------------------
def test_f2a_listed_app_yes_proof_and_debugger_off_is_one_forced_restart(folder):
    fake = Fake(folder, status(title=LISTED))
    assert fake.run() == freeze.Outcome("restarted", boot_before=7, boot_after=8)
    assert fake.reboots == [(True, True)] and freeze.read_note(folder) is None


@pytest.mark.parametrize(("policy", "console", "title"), [
    (NO, "n1", LISTED),
    (YES, "o3", LISTED),
    (YES, "n1", UNLISTED),
    (YES, "n1", None),
    (PolicyError("expired", "x"), "n1", LISTED),
], ids=["yes-off", "no-proof", "not-listed", "title-unknown", "no-policy"])
def test_f2b_each_part_of_the_yes_missing_parks_app_open(folder, policy, console, title):
    """Red when it always forces."""
    parked(Fake(folder, status(title=title), policy=policy, console=console), "app_open")


@pytest.mark.parametrize("arm", [1, None])
def test_f2c_the_debugger_service_on_or_unknown_parks(folder, arm):
    """Red when the byte is not read."""
    parked(Fake(folder, status(title=LISTED, arm=arm)), "debugger_stopped")


@pytest.mark.parametrize(("full_control", "click", "forced"), [
    (True, None, False), (True, "ask", False), (True, "on", True), (True, "broken", False), (False, "off", False),
], ids=["not-set", "ask", "on", "broken", "off-without-full-control"])
def test_the_switch_for_restarting_with_an_app_open_must_be_on(folder, full_control, click, forced):
    """Red when a forced restart is sent though Guy's switch is not On. No file without full control is F2a above."""
    if click is not None:
        switches.save(switches.Positions(levels={} if click == "broken" else {"restart_open": click}))
    if click == "broken":
        (state_dir() / switches.POSITIONS_FILE).write_text("{")
    fake = Fake(folder, status(title=LISTED), policy=replace(YES, full_control=full_control))
    if forced:
        assert fake.run().kind == "restarted" and fake.reboots == [(True, True)]
    else:
        parked(fake, "app_open")


def test_a_module_update_that_is_open_parks_before_any_restart(folder):
    (folder / LEDGER_FILE).write_text("{", encoding="utf-8")  # unreadable reads as open, as at the gate
    parked(Fake(folder, status()), "module_update_open")


# ---- F3: the start-up time ----------------------------------------------------------------------------------------------
def test_f3_no_restart_before_130_s_up_and_the_facts_are_read_again(folder):
    """Red when it is sent at once, or on the facts from before the wait."""
    fake = Fake(folder, status(up=20, title=0), status(up=130, title=LISTED), policy=NO)
    parked(fake, "app_open")
    assert fake.clock.t == 110 and fake.looks == 2


def test_f3_a_catch_record_that_appears_during_the_wait_is_seen(folder):
    """Red when the folder is read once."""
    fake = Fake(folder, status(up=20), status(up=130))
    fake.on_sleep = lambda: catchrecord.write("n1", 5, "stopped", directory=folder)
    parked(fake, "debugger_stopped")


def test_f3b_up_140_s_with_no_app_restarts_at_once_with_the_note_written_first(folder):
    """Red when the note is written after the send."""
    fake = Fake(folder, status(up=140, title=0))
    assert fake.run().kind == "restarted"
    assert fake.reboots == [(False, True)] and fake.clock.t == 0 and freeze.read_note(folder) is None


def test_a_restart_the_console_refuses_drops_the_note_and_says_the_code(folder):
    fake = Fake(folder, status(), settled=link._failed("running_title", "console_reply", "x"))
    assert fake.run() == freeze.Outcome("failed", detail="running_title", boot_before=7)
    assert freeze.read_note(folder) is None and len(fake.reboots) == 1


def test_a_lost_restart_keeps_the_note_and_is_not_sent_twice(folder):
    fake = Fake(folder, status(), settled=link._unknown("no_reconnect", "x"))
    assert fake.run() == freeze.Outcome("silent", boot_before=7)
    assert freeze.read_note(folder) == freeze.RestartNote(WALL, 7) and len(fake.reboots) == 1


def test_a_call_ends_after_600_s(folder):
    fake = Fake(folder, status(up=0))  # an uptime that never grows
    assert fake.run().kind == "failed" and fake.clock.t <= freeze.CALL_CAP_S and fake.reboots == []


def test_no_restart_is_sent_that_could_not_settle_inside_the_call(folder):
    fake = Fake(folder, status(up=0), status(up=0), status(up=0), status(up=0), status())  # 520 s of waits, then restartable
    assert fake.run().kind == "failed" and fake.reboots == []


# ---- F4: a silent console ------------------------------------------------------------------------------------------------
def test_f4a_silent_after_our_own_restart_is_boot_paused(folder):
    """Red when the note is dropped."""
    freeze.write_note(folder, freeze.RestartNote(WALL - 181, 7))
    fake = Fake(folder, None)
    parked(fake, "boot_paused")
    assert fake.connect_calls == 0 and fake.clock.t == 0


def test_f4a_a_young_note_is_waited_out(folder):
    freeze.write_note(folder, freeze.RestartNote(WALL - 100, 7))
    fake = Fake(folder, None)
    parked(fake, "boot_paused")
    assert fake.clock.t == 80


@pytest.mark.parametrize(("connects", "waited"), [(False, 120), (True, 130)], ids=["no-connect", "connect-no-login"])
def test_f4b_silent_without_a_note_is_one_connect_then_console_silent(folder, connects, waited):
    fake = Fake(folder, None, connects=connects)
    parked(fake, "console_silent")
    assert fake.clock.t == waited and fake.connect_calls == 1


def _off(folder: Path) -> Path:
    radiorecord.write_record(folder, radiorecord.Record(WALL + 3600, 3600, WALL, "0" * 32, 7, (0, 0)))
    return folder / radiorecord.RECORD_FILE


def _released(folder: Path) -> Path:
    releaserecord.write_record(folder, releaserecord.make_record(30, WALL))
    return releaserecord.path_of(folder)


def _powered(folder: Path) -> Path:
    poweroff.write_record(folder, poweroff.PowerRecord("0" * 32, 7, WALL, 1, poweroff.SENT))
    return folder / poweroff.POWER_FILE


@pytest.mark.parametrize(("age", "on_purpose"), [(30, True), (700, False)], ids=["young", "old"])
def test_a_power_off_still_being_sent_is_on_purpose_only_while_young(folder, age, on_purpose):
    """Red when a ``sending`` record a dead server left keeps the keeper away for good."""
    poweroff.write_record(folder, poweroff.PowerRecord("0" * 32, 7, WALL - age, 1, poweroff.SENDING))
    fake = Fake(folder, None)
    if on_purpose:
        assert fake.run() == freeze.Outcome("none") and fake.looks == 0
    else:
        parked(fake, "console_silent")


@pytest.mark.parametrize("record", [_off, _released, _powered], ids=["wifi-off", "release", "power-off"])
def test_f4c_off_on_purpose_is_left_alone_and_a_damaged_record_is_not(folder, record):
    """Red when the damaged one counts as off for ever."""
    path = record(folder)
    fake = Fake(folder, None)
    assert fake.run() == freeze.Outcome("none") and fake.looks == 0
    path.write_text("{", encoding="utf-8")
    parked(fake, "console_silent")
    parked(fake, "console_silent")  # also the second time, when the damaged off record has been set aside


def test_f4d_a_console_nobody_uses_is_not_looked_at(folder):
    fake = Fake(folder, None)
    assert fake.run(needed=False) == freeze.Outcome("none") and fake.looks == 0 and fake.connect_calls == 0


# ---- N: the note ---------------------------------------------------------------------------------------------------------
def test_n1_no_note_no_restart(folder):
    (folder / freeze.NOTE_FILE).mkdir()  # the rename onto a folder fails
    fake = Fake(folder, status())
    assert fake.run() == freeze.Outcome("failed", detail="the restart note could not be written")
    assert fake.reboots == [] and sorted(p.name for p in folder.iterdir()) == [freeze.NOTE_FILE]


@pytest.mark.parametrize(("boot", "age", "kept"), [(7, 10, True), (8, 10, False), (7, 181, False), (None, 10, True)])
def test_a_note_is_settled_by_a_higher_count_or_by_age(folder, boot, age, kept):
    freeze.write_note(folder, freeze.RestartNote(WALL - age, 7))
    assert (folder / freeze.NOTE_FILE).stat().st_mode & 0o777 == 0o600
    freeze.settle_note(folder, boot, WALL)
    assert (freeze.read_note(folder) is not None) is kept


def test_an_answer_drops_an_old_note_so_a_later_silence_is_not_called_a_paused_start(folder):
    """Red when only the server's status hook settles a note."""
    freeze.write_note(folder, freeze.RestartNote(WALL - 1000, 7))
    parked(Fake(folder, status(title=UNLISTED)), "app_open")  # an answer and no restart: the note is not rewritten
    assert freeze.read_note(folder) is None


def _tool(monkeypatch: pytest.MonkeyPatch, world: World) -> tuple[Any, RouteTable, list[bool]]:
    """``n3ds_reboot`` over the fake link, its route table, and whether the note was on disk at each send."""
    tables: list[RouteTable] = []

    class Kept(RouteTable):
        def __init__(self, *args: Any, **kw: Any) -> None:
            super().__init__(*args, **kw)
            tables.append(self)

    on_disk: list[bool] = []
    send = caught.OrderedLink.reboot

    def noted(self: Any, force: bool = False, budget_s: float | None = None) -> link.Settled:
        on_disk.append(freeze.read_note(state_dir()) is not None)
        return send(self, force, budget_s)

    monkeypatch.setattr(caught, "RouteTable", Kept)
    monkeypatch.setattr(caught.OrderedLink, "reboot", noted)
    rig = SimpleNamespace(g=SimpleNamespace(client=None))
    return caught.reboot_tool(rig, caught.Order(rig), world, with_end=False), tables[0], on_disk


@pytest.mark.anyio
async def test_n2_the_tool_leaves_a_note_and_a_later_login_drops_it(monkeypatch):
    """Red when the hook is not added."""
    world = World()
    world.reboot_result = link._unknown("no_reconnect", "x")
    tool, table, on_disk = _tool(monkeypatch, world)
    table.note_status(status(boot=7))
    result = await tool.fn(caught.Session(), False)
    assert result.cls.name == "UNKNOWN"
    note = freeze.read_note(state_dir())
    assert on_disk == [True] and note is not None and note.boot_count == 7
    table.note_status(status(boot=8))
    assert freeze.read_note(state_dir()) is None


@pytest.mark.anyio
@pytest.mark.parametrize("settled", [OK, link._failed("running_title", "console_reply", "x")], ids=["ok", "failed"])
async def test_the_tool_drops_its_note_when_the_outcome_is_known(monkeypatch, settled):
    world = World()
    world.reboot_result = settled
    tool, _table, on_disk = _tool(monkeypatch, world)
    await tool.fn(caught.Session(), False)
    assert on_disk == [True] and freeze.read_note(state_dir()) is None


@pytest.mark.anyio
async def test_the_tool_restarts_even_when_the_note_cannot_be_written(monkeypatch):
    world = World()
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / freeze.NOTE_FILE).mkdir()
    tool, _table, on_disk = _tool(monkeypatch, world)
    result = await tool.fn(caught.Session(), False)
    assert on_disk == [False] and world.reboots == [False] and result.text.startswith("reboot: done")
