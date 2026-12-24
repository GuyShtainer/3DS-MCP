"""The job ``maint recover`` (brief UN-U3c-1; UNATTENDED-PLAN 3.7, 6.1 rows R1, R3 (its input part) and R8).

The ``Fake`` of the freeze tests stands for the console, latch files are written by ``write_pending`` in ``tmp_path`` and a
socket pair stands for the guard's parent. Each test names the change that must turn it red."""

from __future__ import annotations

import json
import os
import socket
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.test_guard_server import LiveGuard
from tests.test_unattended_freeze import NO, Fake, status
from threeds_mcp.cli import main
from threeds_mcp.rosalina.ledger import LEDGER_FILE
from threeds_mcp.server.latchfiles import GUARD_LATCH_FILE, PENDING_LATCH_FILE, write_pending
from threeds_mcp.server.machinelock import LOCK_FILE, MachineLock
from threeds_mcp.unattended import maint
from threeds_mcp.unattended.policy import PolicyError

CONSOLES = ("n1", "o3")


def one_line(text: str) -> dict:
    lines = text.splitlines()
    assert len(lines) == 1, lines
    return json.loads(lines[0])


class Rig:
    """One console's folder, the fake console and the sources of the job. The parent is real: ``peer_pid`` of a socket pair
    is this process, so ``parent`` answers ``os.getpid``."""

    def __init__(self, tmp_path: Path, *answers: Any, console: str = "n1", **fake: Any) -> None:
        self.console, self.folder = console, tmp_path / console
        self.folder.mkdir(exist_ok=True)
        self.tmp = tmp_path
        self.fake = Fake(self.folder, *answers, console=console, policy=NO, **fake)
        self.ends: list[socket.socket] = []
        self.sources = maint.Sources(load=lambda: NO, enabled_ids=lambda: CONSOLES, connect=self.connect,
                                     mode=lambda: "unattended", parent=os.getpid, folder=lambda ident: tmp_path / ident,
                                     wall=self.fake.wall)

    def connect(self) -> socket.socket:
        near, far = socket.socketpair()
        self.ends.append(far)
        return near

    def run(self, neutral: bool | None = True) -> maint.Report:
        report = maint.recover_console(self.console, neutral, self.sources)
        assert MachineLock(self.folder).unheld(), "the job kept the console's lock"
        return report


def latch(rig: Rig, text: str = "guard: the input stalled", cls: str = "input", **kw: Any) -> str:
    """Write one pending latch of the rig's console; returns its serial."""
    write_pending(text, rig.folder, console_id=rig.console, cls=cls, **kw)
    records = json.loads((rig.folder / PENDING_LATCH_FILE).read_text(encoding="utf-8"))["reasons"]
    return next(record["serial"] for record in records if record["text"] == text)


def untouched(rig: Rig) -> None:
    """Nothing was sent to the console."""
    assert rig.fake.looks == 0 and rig.fake.reboots == [] and rig.fake.connect_calls == 0


# ---- V12: who may start it ---------------------------------------------------------------------------------------------
def _no_policy() -> Any:
    raise PolicyError("absent", "the policy file: is not there")


def _no_guard() -> Any:
    raise ConnectionRefusedError


@pytest.mark.parametrize(("change", "reason"), [
    ({"load": lambda: replace(NO, latch=replace(NO.latch, mode="human"))}, "latch_mode"),
    ({"load": _no_policy}, "policy_absent"),
    ({"load": lambda: replace(NO, consoles=("o3",))}, "not_covered"),
    ({"enabled_ids": lambda: ("o3",)}, "not_covered"),
    ({"parent": lambda: os.getpid() + 1}, "not_the_parent"),
    ({"mode": lambda: ""}, "not_a_keeper"),
    ({"connect": _no_guard}, "no_guard"),
], ids=["mode-human", "no-policy", "not-listed", "disabled", "another-parent", "guard-window", "no-guard"])
def test_v12_only_the_keeper_may_start_it(tmp_path, change, reason):
    """Red when that one condition is dropped."""
    rig = Rig(tmp_path, status())
    for name, value in change.items():
        setattr(rig.sources, name, value)
    report = rig.run()
    assert (report.outcome, report.reason) == ("not_started", reason)
    assert not (rig.folder / LOCK_FILE).exists() and report.checks == []
    untouched(rig)


@pytest.mark.parametrize(("console", "reason"), [(None, "no_console_id"), ("N1 !", "bad_console_id")])
def test_v12_a_console_id_is_needed_and_is_not_echoed_when_wrong(tmp_path, console, reason):
    rig = Rig(tmp_path, status())
    report = maint.recover_console(console, True, rig.sources)
    assert (report.outcome, report.reason, report.console) == ("not_started", reason, "")
    untouched(rig)


def test_v12_the_real_sources_refuse_a_guard_window(monkeypatch, udp_receiver, isolated_env):
    """The wiring: a real socket, a real ``peer_pid`` and the real status. Red when the mode is not asked."""
    path = isolated_env / "st" / "g.sock"
    monkeypatch.setattr(os, "getppid", os.getpid)
    monkeypatch.setattr(maint.unattended_policy, "load_installed", lambda **kw: NO)
    monkeypatch.setattr(maint.consoles, "enabled_ids", lambda: list(CONSOLES))
    with LiveGuard(udp_receiver, path, phase0=True):
        report = maint.recover_console("n1", True, maint.default_sources())
    assert (report.outcome, report.reason) == ("not_started", "not_a_keeper")


def test_v12_without_a_console_the_command_still_gives_its_line(capsys, monkeypatch, tmp_path):
    rig = Rig(tmp_path, status())
    monkeypatch.setattr(maint, "default_sources", lambda: rig.sources)
    assert main(["maint", "recover"]) == 2
    line = one_line(capsys.readouterr().out)
    assert (line["outcome"], line["reason"]) == ("not_started", "no_console_id")


# ---- V11: the console's lock ---------------------------------------------------------------------------------------------
def test_v11_a_console_that_is_in_use_is_left_alone(tmp_path):
    """Red when the lock is not taken."""
    rig = Rig(tmp_path, status())
    other = MachineLock(rig.folder)  # its own open file: the kernel lock excludes it as it would another process
    assert other.acquire() is None
    report = maint.recover_console("n1", True, rig.sources)
    assert (report.outcome, report.reason, report.checks) == ("lock_held", "", [])
    untouched(rig)
    other.release()


# ---- what waits --------------------------------------------------------------------------------------------------------
def test_no_latch_is_the_outcome_none(tmp_path):
    rig = Rig(tmp_path, status())
    report = rig.run()
    assert (report.outcome, report.serials, report.classes, report.checks) == ("none", [], [], [])
    untouched(rig)


@pytest.mark.parametrize(("text", "cls"), [
    ("the server ended with the app stopped", "catch_lost_stopped"),
    ("catch_lost_stopped: the server ended with the app stopped", "other"),
], ids=["by-class", "an-old-record-by-its-text"])
def test_v4_a_stopped_app_among_several_is_a_persons(tmp_path, text, cls):
    """Red when only the first entry is looked at, or the class alone."""
    rig = Rig(tmp_path, status(), console="o3")
    serials = sorted([latch(rig), latch(rig, text, cls)])
    report = rig.run()
    assert (report.outcome, report.reason, report.park) == ("fail", "needs_person", "debugger_stopped")
    assert report.serials == serials and report.checks == []
    untouched(rig)


def _no_serial(rig: Rig) -> None:
    (rig.folder / GUARD_LATCH_FILE).write_text('{"reason": "guard: the input stalled", "class": "input"}', encoding="utf-8")


def _unreadable(rig: Rig) -> None:
    (rig.folder / GUARD_LATCH_FILE).write_text("{", encoding="utf-8")


@pytest.mark.parametrize("record", [_no_serial, _unreadable], ids=["no-serial", "unreadable"])
def test_v5_a_record_a_person_must_clear_sends_nothing(tmp_path, record):
    """Red when that entry is skipped."""
    rig = Rig(tmp_path, status())
    latch(rig)  # a good one beside it
    record(rig)
    report = rig.run()
    assert (report.outcome, report.reason, report.park, report.checks) == ("fail", "needs_person", "", [])
    untouched(rig)


@pytest.mark.parametrize("answer", [status(), None], ids=["answers", "silent"])
def test_v6_an_open_module_update_is_read_before_the_console_is_asked(tmp_path, answer):
    """Red when the read is left to ``freeze.py``."""
    rig = Rig(tmp_path, answer)
    latch(rig)
    (rig.folder / LEDGER_FILE).write_text("{", encoding="utf-8")  # unreadable reads as open, as at the gate
    report = rig.run()
    assert (report.outcome, report.reason, report.park) == ("fail", "module_update_open", "module_update_open")
    assert report.checks == []
    untouched(rig)


# ---- the command -------------------------------------------------------------------------------------------------------
def test_the_command_is_not_listed_in_the_help(capsys):
    """Red when the subparser gets a help text."""
    try:
        main(["--help"])
    except SystemExit:
        pass
    listed = [line.split()[0] for line in capsys.readouterr().out.splitlines() if line.startswith("    ") and line.split()]
    assert "guard" in listed and "maint" not in listed
