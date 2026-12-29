"""The job ``maint recover`` (brief UN-U3c-1; UNATTENDED-PLAN 3.7, 6.1 rows R1, R3 (its input part) and R8).

The ``Fake`` of the freeze tests stands for the console, latch files are written by ``write_pending`` in ``tmp_path`` and a
socket pair stands for the guard's parent. Each test names the change that must turn it red."""

from __future__ import annotations

import hashlib
import json
import re
import time
import os
import socket
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.cia import sd_title
from tests.link._shared import KEY as FAKE_KEY
from tests.link.conftest import _no_real_build_folder, fake, fakeconsole  # noqa: F401 - fixtures of the real fake console
from tests.link.test_m6c import open_link
from tests.link.waitclock import WaitClock
from tests.test_guard_server import LiveGuard
from tests.test_unattended_freeze import LISTED, NO, OK, UNLISTED, WALL, YES, Fake, status
from threeds_mcp.cli import main
from threeds_mcp.gdb import catchrecord
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.server import lastwrite
from threeds_mcp.unattended import freeze, recover
from threeds_mcp.link import client as link
from threeds_mcp.server import radiorecord
from threeds_mcp.run.unknowns import UnknownLedger
from tests.rosalina.test_autoupdate import opened
from tests.rosalina.test_settle import consoles, factory  # noqa: F401 - fixture
from threeds_mcp.link.frames import TrialState
from threeds_mcp.rosalina.ledger import LEDGER_FILE, LedgerStore
from threeds_mcp.server.latchfiles import GUARD_LATCH_FILE, PENDING_LATCH_FILE, write_pending, read_entries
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
                                     parts=lambda directory, ident: self.fake.parts, wall=self.fake.wall)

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


def good(tmp_path: Path, console: str = "n1", **after: Any) -> Rig:
    """Up 500 s, no app; after the restart the count is one higher. ``after`` changes what that second look says."""
    second = status(boot=8)
    for name, value in after.items():
        setattr(second, name, value)
    return Rig(tmp_path, status(), second, console=console)


def checked(report: maint.Report, cls: str = "input") -> dict[str, tuple[Any, Any]]:
    return {c["name"]: (c["value"], c["ok"]) for c in report.checks if c["class"] == cls}


ALL_GOOD = {"neutral": ("yes", True), "no_debugger": ("none", True), "restart": ("restarted", True),
            "boot_count": (8, True), "running_title": ("none", True), "input_arm": (0, True), "debugger_arm": (0, True)}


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


# ---- V1, V2: the input class -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("console", CONSOLES)
def test_v1_an_input_latch_passes_with_every_check_and_its_value(tmp_path, console):
    rig = good(tmp_path, console)
    serial = latch(rig)
    report = rig.run()
    assert (report.outcome, report.reason, report.park) == ("pass", "", "")
    assert (report.console, report.serials, report.classes) == (console, [serial], ["input"])
    assert checked(report) == ALL_GOOD
    assert rig.fake.reboots == [(False, True)]


def test_v2_catch_lost_is_checked_as_input_and_one_restart_serves_both(tmp_path):
    """Red when each class restarts for itself."""
    rig = good(tmp_path)
    latch(rig)
    latch(rig, "catch_lost: the app runs", "catch_lost")
    report = rig.run()
    assert report.outcome == "pass" and report.classes == ["catch_lost", "input"] and len(rig.fake.reboots) == 1
    assert checked(report, "catch_lost") == checked(report, "input") == ALL_GOOD


def _record(rig: Rig) -> None:
    catchrecord.write(rig.console, 5, "running", directory=rig.folder)


def _damaged_record(rig: Rig) -> None:
    catchrecord.record_path(rig.console, rig.folder).write_text("{", encoding="utf-8")


@pytest.mark.parametrize(("neutral", "setup", "name", "read"), [
    (False, None, "neutral", ("no", False)),
    (None, None, "neutral", ("not given", None)),
    (True, _record, "no_debugger", ("present", False)),
    (True, _damaged_record, "no_debugger", ("unreadable", False)),
], ids=["neutral-no", "neutral-absent", "catch-record", "damaged-record"])
def test_v2_a_part_before_the_restart_stops_it(tmp_path, neutral, setup, name, read):
    """R1. Red when that part is dropped."""
    rig = good(tmp_path)
    latch(rig)
    if setup:
        setup(rig)
    report = rig.run(neutral)
    assert report.outcome == ("cannot_run" if read[1] is None else "fail")
    assert checked(report)[name] == read and checked(report)["restart"] == ("not sent", None)
    untouched(rig)


@pytest.mark.parametrize(("after", "name", "read", "outcome"), [
    ({"boot_count": 9}, "boot_count", (9, False), "fail"),
    ({"running_title": LISTED}, "running_title", ("an app", False), "fail"),
    ({"running_title": None}, "running_title", ("not reported", None), "cannot_run"),
    ({"input_arm": 1}, "input_arm", (1, False), "fail"),
    ({"input_arm": None}, "input_arm", ("not reported", None), "cannot_run"),
    ({"debugger_arm": 2}, "debugger_arm", (2, False), "fail"),
    ({"debugger_arm": None}, "debugger_arm", ("not reported", None), "cannot_run"),
], ids=["boot-plus-2", "an-app-runs", "title-not-reported", "input-on", "input-unknown", "debugger-on", "debugger-unknown"])
def test_v2_each_part_after_the_restart_alone_stops_a_pass(tmp_path, after, name, read, outcome):
    """R1. Red when that part is dropped."""
    rig = good(tmp_path, **after)
    latch(rig)
    report = rig.run()
    assert report.outcome == outcome
    assert {key: value for key, value in checked(report).items() if value[1] is not True} == {name: read}


def test_v2_a_console_that_is_silent_after_the_restart_passes_nothing(tmp_path):
    rig = Rig(tmp_path, status(), None)
    latch(rig)
    report = rig.run()
    assert report.outcome == "cannot_run" and checked(report)["boot_count"] == ("not reported", None)


def test_a_park_of_the_restart_fails_and_hands_on_its_key(tmp_path):
    """Red when a park counts as a part that could not run."""
    rig = Rig(tmp_path, status(title=LISTED))
    latch(rig)
    report = rig.run()
    assert (report.outcome, report.park) == ("fail", "app_open") and rig.fake.reboots == []
    assert checked(report)["restart"] == ("park: app_open", False)


# ---- V7: no restart came of it -----------------------------------------------------------------------------------------
def _off(rig: Rig) -> None:
    radiorecord.write_record(rig.folder, radiorecord.Record(WALL + 3600, 3600, WALL, "0" * 32, 7, (0, 0)))


@pytest.mark.parametrize(("settled", "setup", "value"), [
    (link._unknown("no_reconnect", "x"), None, "silent"),
    (OK, _off, "none"),
    (link._failed("running_title", "console_reply", "x"), None, "failed"),
], ids=["does-not-come-back", "off-on-purpose", "refused"])
def test_v7_without_a_proven_restart_it_cannot_run(tmp_path, settled, setup, value):
    """Red when one of the three counts as passed."""
    rig = Rig(tmp_path, status(), status(boot=8), settled=settled)
    latch(rig)
    if setup:
        setup(rig)
    report = rig.run()
    assert (report.outcome, report.park) == ("cannot_run", "")
    assert checked(report)["restart"] == (value, None) and "boot_count" not in checked(report)


# ---- V8: wireless ------------------------------------------------------------------------------------------------------
def answer(radio_end: int | None, **kw: Any) -> Any:
    one = status(**kw)
    one.radio_end = radio_end
    return one


@pytest.mark.parametrize(("seen", "outcome", "read"), [
    (answer(1), "pass", (1, True)),
    (answer(0), "fail", (0, False)),
    (answer(4), "fail", (4, False)),
    (answer(None), "cannot_run", ("not reported", None)),
    (None, "cannot_run", ("not reported", None)),
], ids=["ended", "none-this-boot", "not-confirmed", "not-reported", "no-login"])
def test_v8_wireless_passes_on_a_login_and_a_confirmed_end_only(tmp_path, seen, outcome, read):
    rig = Rig(tmp_path, seen)
    latch(rig, "wireless: the off was not confirmed", "wireless")
    report = rig.run(None)  # no neutral packet is part of this class
    assert report.outcome == outcome and checked(report, "wireless")["radio_end"] == read
    assert rig.fake.reboots == []


def test_v8_wireless_is_read_before_the_restart_of_another_class(tmp_path):
    """Red when the classes run in their listed order: a restart sets ``radio_end`` to 0."""
    rig = Rig(tmp_path, answer(1), status(), answer(0, boot=8))
    latch(rig)
    latch(rig, "wireless: the off was not confirmed", "wireless")
    report = rig.run()
    assert (report.outcome, report.classes) == ("pass", ["input", "wireless"])


# ---- V9: group ---------------------------------------------------------------------------------------------------------
MIRRORED = "group member o3 latched in group g-pair"


@pytest.mark.parametrize(("own", "text", "outcome", "read"), [
    (None, MIRRORED, "pass", ("free", True)),
    ("input", MIRRORED, "fail", ("latched", False)),
    ("group", MIRRORED, "pass", ("free", True)),
    (None, "group member o3 is away", "cannot_run", ("no member named", None)),
    (None, "group member n1 latched in group g-pair", "cannot_run", ("no member named", None)),
    (None, "group member o3 latched in group g-else", "cannot_run", ("no member named", None)),
    ("damaged", MIRRORED, "cannot_run", ("unreadable", None)),
    ("no-folder", MIRRORED, "cannot_run", ("unreadable", None)),
], ids=["free", "own-latch", "only-a-group-one", "names-no-member", "names-itself", "another-group", "damaged", "no-folder"])
def test_v9_group_passes_when_the_named_member_holds_no_latch_of_its_own(tmp_path, own, text, outcome, read):
    rig = Rig(tmp_path, status())
    member = tmp_path / "o3"
    if own != "no-folder":
        member.mkdir()
    if own == "damaged":
        (member / "latch.json").write_text("{", encoding="utf-8")
    elif own in ("input", "group"):
        write_pending("something of its own", member, console_id="n1", gid="g-pair", cls=own)
    latch(rig, text, "group", gid="g-pair")
    report = rig.run(None)
    assert report.outcome == outcome and checked(report, "group") == {"member_free": read}
    assert rig.fake.reboots == []


# ---- V13: the unknown list ---------------------------------------------------------------------------------------------
def test_v13_the_ids_listed_since_the_earliest_latch(tmp_path):
    rig = good(tmp_path)
    latch(rig)
    ledger = UnknownLedger(rig.folder)
    now = time.time()
    ledger.add("old_tool", "run1", now - 3600)
    ledger.add("new_tool", "run1", read_entries(rig.folder / PENDING_LATCH_FILE)[0].time)  # the latch's own second
    old, new = [row["id"] for row in ledger.state().entries]
    report = rig.run()
    assert (report.ledger, report.ledger_ids) == ("ok", [new]) and old != new


def test_v13_a_damaged_list_gives_no_ids_and_says_so(tmp_path):
    rig = good(tmp_path)
    latch(rig)
    path = UnknownLedger(rig.folder).path
    path.write_text("{", encoding="utf-8")
    path.chmod(0o600)
    report = rig.run()
    assert (report.ledger, report.ledger_ids) == ("corrupt", [])


def test_v13_a_latch_without_a_time_claims_no_call(tmp_path):
    rig = good(tmp_path)
    rig.folder.mkdir(exist_ok=True)
    (rig.folder / "latch.json").write_text(json.dumps({"reason": "x", "serial": "s1", "class": "input"}), encoding="utf-8")
    UnknownLedger(rig.folder).add("a_tool", "run1", time.time())
    report = rig.run()
    assert (report.ledger, report.ledger_ids) == ("ok", [])


# ---- V10: a class with no check ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("cls", ["network_fix"])
def test_v10_a_class_with_no_check_cannot_run_and_restarts_nothing(tmp_path, cls):
    """Red when the input part passes it."""
    rig = good(tmp_path)
    latch(rig, "something else", cls)
    report = rig.run()
    assert report.outcome == "cannot_run" and checked(report, cls) == {"not_built": ("no check for this class yet", None)}
    untouched(rig)


# ---- V3, and any exception ---------------------------------------------------------------------------------------------
def test_v3_the_same_text_latched_again_during_the_restart_is_a_change(tmp_path):
    """Red when the texts are compared, not the serials."""
    rig = good(tmp_path)
    first = latch(rig)

    def again(*args: Any) -> link.Settled:
        latch(rig)  # same text, gid and id: a new serial
        return rig.fake.reboot(*args)

    rig.fake.parts.reboot = again
    report = rig.run()
    assert (report.outcome, report.reason, report.serials) == ("fail", "changed", [first])


def test_an_exception_anywhere_cannot_run_and_names_only_its_type(tmp_path, capsys):
    rig = good(tmp_path)
    latch(rig)

    def broken(*args: Any) -> None:
        raise RuntimeError("the console at a secret place said no")

    rig.fake.parts.look = broken
    report = rig.run()
    assert (report.outcome, report.reason) == ("cannot_run", "RuntimeError")
    assert "secret place" not in report.line() + capsys.readouterr().err


# ---- V14, V15: the line, and nothing written ---------------------------------------------------------------------------
def _through_cli(rig: Rig, monkeypatch, capsys) -> str:
    look = rig.fake.parts.look

    def noisy() -> Any:
        print("noise from something below")
        return look()

    rig.fake.parts.look = noisy
    monkeypatch.setattr(maint, "default_sources", lambda: rig.sources)
    assert main(["maint", "recover", "--console", rig.console, "--neutral", "yes"]) == 0
    return capsys.readouterr().out


@pytest.mark.parametrize("outcome", ["pass", "cannot_run"])
def test_v14_stdout_is_exactly_the_one_line(tmp_path, monkeypatch, capsys, outcome):
    """V1 and V7 through ``cli.main``. Red when a print is left in."""
    rig = good(tmp_path) if outcome == "pass" else Rig(tmp_path, status(), None, settled=link._unknown("no_reconnect", "x"))
    latch(rig)
    out = _through_cli(rig, monkeypatch, capsys)
    line = one_line(out)
    assert line["outcome"] == outcome and set(line) == {
        "job", "console", "outcome", "park", "reason", "serials", "ledger_ids", "ledger", "classes", "checks", "started",
        "ended", "boot_count"}
    assert f"{LISTED:016X}" not in out.upper() and "stalled" not in out
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", out)


def _files(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def test_v15_a_pass_clears_and_writes_nothing_of_the_latch(tmp_path):
    """Red when a latch is cleared: ``clear_checked`` or a recovery is called."""
    rig = good(tmp_path)
    latch(rig)
    UnknownLedger(rig.folder).add("a_tool", "run1", WALL)
    (rig.folder / "latch.json").write_text(json.dumps(
        {"reason": "guard: the input stalled", "wall": WALL, "pid": 1, "serial": "s1", "class": "input"}), encoding="utf-8")
    before = _files(rig.folder)
    assert rig.run().outcome == "pass"
    after = _files(rig.folder)
    assert {name: after.get(name) for name in before} == before
    assert set(after) - set(before) <= {"restart-note.json", "latch.lock", "console.lock"}


# ---- the command -------------------------------------------------------------------------------------------------------
def test_the_command_is_not_listed_in_the_help(capsys):
    """Red when the subparser gets a help text."""
    try:
        main(["--help"])
    except SystemExit:
        pass
    listed = [line.split()[0] for line in capsys.readouterr().out.splitlines() if line.startswith("    ") and line.split()]
    assert "guard" in listed and "maint" not in listed


# ---- W1 to W6: the writes, read from the note of the last write (brief UN-U3c-1b) --------------------------------------
TID = sd_title(0x5000)
FILE = "/3ds-mcp/w.bin"
DATA = b"made-up bytes " * 40


@pytest.fixture
def console(fake, monkeypatch):
    """The real fake console; the checks reach it as they reach a console, through the stored target."""

    def start(*options: str) -> Any:
        item = fake("--titles", *options)
        monkeypatch.setattr(link, "default_link_target", lambda console_id: link.LinkTarget("127.0.0.1", FAKE_KEY, item.port))
        monkeypatch.setattr(recover, "default_link_factory", lambda target: link.Link(target, clock=WaitClock(5.0), io_timeout=10.0))
        return item

    return start


def put_on(item: Any, data: bytes, path: str = FILE) -> None:
    lk = open_link(item)
    assert FsOps(lk).write(path, data).kind is link.ResultKind.OK
    lk.close()


def note_put(rig: Rig, data: bytes = DATA, path: str = FILE, before: str = lastwrite.BEFORE_NO) -> None:
    lastwrite.note_put(rig.folder, path, hashlib.sha256(data).hexdigest(), len(data), before)


@pytest.mark.parametrize(("there", "outcome", "read"), [
    (DATA, "pass", ("whole", True)),
    (None, "pass", ("absent", True)),
    (DATA[:100], "fail", (f"not whole; part file: {FILE}.mcp-part", False)),
    (DATA[::-1], "fail", (f"not whole; part file: {FILE}.mcp-part", False)),
], ids=["whole", "absent", "cut-off", "same-size"])
def test_w1_a_put_passes_when_the_file_is_whole_or_absent(tmp_path, console, there, outcome, read):
    """R2. Red when any answer passes, or only the size is compared."""
    item = console()
    if there is not None:
        put_on(item, there)
    rig = good(tmp_path)
    note_put(rig)
    latch(rig, "a put was not answered", "link_write")
    report = rig.run()
    assert (report.outcome, checked(report, "link_write")) == (outcome, {"file": read})
    assert rig.fake.reboots == []


def _unknown_note(rig: Rig) -> None:
    note_put(rig)
    lastwrite.note_unknown(rig.folder, lastwrite.FILE_SLOT, "a write over FTP")


def _damaged_note(rig: Rig) -> None:
    (rig.folder / lastwrite.LAST_WRITE_FILE).write_text("{", encoding="utf-8")


@pytest.mark.parametrize(("note", "after", "why"), [
    (_unknown_note, None, "not known"),
    (lambda rig: lastwrite.begin(rig.folder), None, "no write noted"),
    (_damaged_note, None, "no note"),
    (None, note_put, "younger than the latch"),
], ids=["unknown", "none-yet", "damaged", "younger"])
def test_w2_a_note_that_does_not_fit_cannot_run(tmp_path, console, note, after, why):
    """R2. Red when that one condition is dropped. The file is whole, so a read would pass."""
    put_on(console(), DATA)
    rig = good(tmp_path)
    if note is not None:
        note(rig)
    latch(rig, "a put was not answered", "link_write")
    if after is not None:
        time.sleep(0.01)
        after(rig)
    report = rig.run()
    assert (report.outcome, checked(report, "link_write")) == ("cannot_run", {"file": (why, None)})


@pytest.mark.parametrize(("cls", "slot"), [("link_write", "file"), ("install", "title")])
def test_w2_without_a_note_nothing_is_read(tmp_path, cls, slot):
    """Red when a check with no note opens the link."""
    rig = good(tmp_path)
    latch(rig, "a write was not answered", cls)
    report = rig.run()
    assert (report.outcome, checked(report, cls)) == ("cannot_run", {slot: ("no note", None)})
    untouched(rig)


CUT = ("--title-fill", "600", "--am-scan-cap", "512")


def _title(version: int, owned: str = ":o") -> tuple[str, str]:
    return ("--title", f"{TID:016X}:{version}:5000{owned}")


@pytest.mark.parametrize(("options", "outcome", "read"), [
    (_title(3), "pass", ("new version", True)),
    (_title(2), "pass", ("old version", True)),
    (_title(7), "fail", ("another version", False)),
    (_title(3, ""), "fail", ("not ours", False)),
    ((), "cannot_run", ("absent", None)),
    (CUT, "cannot_run", ("not in a list that is cut short", None)),
], ids=["new", "old", "another", "not-ours", "absent", "cut-list"])
def test_w3_an_install_passes_on_ours_at_the_new_or_the_old_version(tmp_path, console, options, outcome, read):
    """R2. Red when absent passes, or ``truncated`` is not read."""
    console(*options)
    rig = good(tmp_path)
    lastwrite.note_title(rig.folder, lastwrite.INSTALL, TID, 2, 3)
    latch(rig, "an install was not answered", "install")
    report = rig.run()
    assert (report.outcome, checked(report, "install")) == (outcome, {"title": read})
    assert rig.fake.reboots == [] and f"{TID:016X}" not in report.line().upper()


@pytest.mark.parametrize(("options", "outcome", "read"), [
    ((), "pass", ("absent", True)),
    (_title(2), "pass", ("old version", True)),
    (_title(7), "fail", ("another version", False)),
    (CUT, "cannot_run", ("not in a list that is cut short", None)),
], ids=["absent", "still-there", "another", "cut-list"])
def test_w4_a_delete_passes_on_absent_or_the_old_copy(tmp_path, console, options, outcome, read):
    """Red when it is judged as an install, or a cut list counts as absent."""
    console(*options)
    rig = good(tmp_path)
    lastwrite.note_title(rig.folder, lastwrite.DELETE, TID, 2, None)
    latch(rig, "a delete was not answered", "install")
    report = rig.run()
    assert (report.outcome, checked(report, "install")) == (outcome, {"title": read})


@pytest.mark.parametrize(("bad", "outcome"), [
    ("", "pass"), ("input", "fail"), ("title", "fail"), ("file", "fail"), ("unknown-title", "cannot_run"), ("unknown-file", "cannot_run"),
])
def test_w5_other_needs_the_input_the_title_and_the_file(tmp_path, console, bad, outcome):
    """R3. Red when the input part alone passes it."""
    put_on(console(*(_title(7) if bad == "title" else ())), DATA)
    rig = good(tmp_path, **({"running_title": 5} if bad == "input" else {}))
    note_put(rig, DATA[::-1] if bad == "file" else DATA)
    lastwrite.note_title(rig.folder, lastwrite.DELETE, TID, 2, None)
    if bad.startswith("unknown"):
        lastwrite.note_unknown(rig.folder, bad.split("-")[1], "a write over FTP")
    latch(rig, "something else", "other")
    report = rig.run()
    assert report.outcome == outcome, report.checks
    assert len(rig.fake.reboots) == (0 if bad.startswith("unknown") else 1)  # a slot that cannot speak: no restart (F2)
    assert {"neutral", "restart", "title", "file"} <= set(checked(report, "other"))


def test_w5_other_passes_when_nothing_was_written_since_notes_exist(tmp_path):
    """Red when "none yet" is not true for its part."""
    rig = good(tmp_path)
    lastwrite.begin(rig.folder)
    latch(rig, "something else", "other")
    report = rig.run()
    assert report.outcome == "pass" and checked(report, "other")["title"] == checked(report, "other")["file"] == ("none yet", True)


def test_w6_one_good_class_is_not_enough(tmp_path, console):
    """Red when one passing class passes the run."""
    put_on(console(), DATA)
    rig = good(tmp_path, running_title=5)
    note_put(rig)
    latch(rig, "a put was not answered", "link_write")
    latch(rig)
    report = rig.run()
    assert report.outcome == "fail" and checked(report, "link_write") == {"file": ("whole", True)}
    assert len(rig.fake.reboots) == 1


# ---- the review's fixes (brief UN-FC4; review UN-REVIEW-C F1, F2, N1, N5) ------------------------------------------------
def test_f1_a_put_that_lost_the_old_file_does_not_pass(tmp_path, console):
    """Red when "absent" passes whatever stood there."""
    item = console()
    put_on(item, b"the old file")
    rig = good(tmp_path)
    note_put(rig, before=lastwrite.BEFORE_YES)
    lk = open_link(item)
    assert FsOps(lk).delete(FILE).kind is link.ResultKind.OK
    lk.close()
    latch(rig, "a put was not answered", "link_write")
    report = rig.run()
    assert (report.outcome, checked(report, "link_write")) == ("fail", {"file": ("the old file is gone", False)})


def _not_known(rig: Rig) -> None:
    note_put(rig, before=lastwrite.BEFORE_UNKNOWN)


def _old_note(rig: Rig) -> None:
    """A note written before this field existed."""
    note_put(rig)
    path = rig.folder / lastwrite.LAST_WRITE_FILE
    slots = json.loads(path.read_text(encoding="utf-8"))
    del slots[lastwrite.FILE_SLOT]["before"]
    path.write_text(json.dumps(slots), encoding="utf-8")


@pytest.mark.parametrize("note", [_not_known, _old_note], ids=["not-known", "old-note"])
def test_f1_absent_after_a_put_that_says_nothing_of_the_old_file_cannot_run(tmp_path, console, note):
    """Red when only "yes" is barred."""
    console()
    rig = good(tmp_path)
    note(rig)
    latch(rig, "a put was not answered", "link_write")
    report = rig.run()
    assert (report.outcome, checked(report, "link_write")) == ("cannot_run", {"file": ("absent; not known whether a file stood there", None)})


def _no_path(rig: Rig) -> None:
    lastwrite._note(rig.folder, {lastwrite.FILE_SLOT: lastwrite._slot(lastwrite.PUT)})  # noqa: SLF001 - a note no code writes today


def test_f2_a_slot_that_names_nothing_to_read_holds_the_restart_back(tmp_path):
    """Red when only a missing, younger or unknown slot counts."""
    rig = good(tmp_path)
    lastwrite.begin(rig.folder)
    _no_path(rig)
    latch(rig, "something else", "other")
    report = rig.run()
    assert report.outcome == "cannot_run" and checked(report, "other")["file"] == ("no write noted", None)
    untouched(rig)


@pytest.mark.parametrize(("cls", "text"), [("network_fix", "a listener was not proven stopped"),
                                           ("link_write", "a put was not answered"), ("install", "an install was not answered"),
                                           ("other", "something else")])
def test_f2_no_restart_beside_a_class_that_cannot_pass(tmp_path, cls, text):
    """Red when the input class restarts although another class is bound to keep the latch."""
    rig = good(tmp_path)
    latch(rig)
    latch(rig, text, cls)
    report = rig.run()
    assert report.outcome == "cannot_run" and checked(report)["restart"] == ("not sent", None)
    untouched(rig)


@pytest.mark.parametrize("code", ["io", "policy"])
def test_n1_only_not_found_is_absent(tmp_path, console, monkeypatch, code):
    """Red when any FAILED hash counts as absent."""
    console()
    monkeypatch.setattr(FsOps, "hash", lambda self, path, budget_s=None: link._failed(code, "console_reply", "made up"))  # noqa: SLF001
    rig = good(tmp_path)
    note_put(rig)
    latch(rig, "a put was not answered", "link_write")
    report = rig.run()
    assert (report.outcome, checked(report, "link_write")["file"][1]) == ("fail", False)


@pytest.mark.parametrize(("moved", "up", "kind", "sent"), [(1, 500, "changed", []), (0, 129, "changed", []), (0, 130, "restarted", [False])],
                         ids=["another-boot", "just-started", "the-one-looked-at"])
def test_n5_the_restart_is_sent_only_to_the_start_that_was_looked_at(tmp_path, console, monkeypatch, moved, up, kind, sent):
    """Red when the send does not read STATUS itself, or reads it on another login. The look saw boot 7; at the send the
    console says ``7 + moved``. The STATUS is the fake console's own with these two numbers put in; no REBOOT reaches it."""
    console()
    reboots: list[bool] = []
    logins: list[Any] = []
    read_on: list[Any] = []

    class Spy(link.Link):
        def read_only(self, role: int, call: Any) -> link.Settled:
            settled = super().read_only(role, call)
            read_on.append(self.client(role))
            return replace(settled, value=replace(settled.value, boot_count=7 + moved, uptime_s=up))

        def reboot(self, force: bool = False, budget_s: float | None = None) -> link.Settled:
            assert self.client() is read_on[-1], "another login than the one the STATUS was read on"
            reboots.append(force)
            return OK

    def factory(target: Any) -> Spy:
        logins.append(Spy(target, clock=WaitClock(5.0), io_timeout=10.0))
        return logins[-1]

    monkeypatch.setattr(freeze, "default_link_factory", factory)
    rig = good(tmp_path)
    rig.fake.parts.reboot = rig.fake.parts._real_reboot  # noqa: SLF001 - the real send, behind the faked looks
    latch(rig)
    report = rig.run()
    assert (checked(report)["restart"][0], reboots, len(logins)) == (kind, sent, 1)
    assert report.outcome == ("pass" if sent else "cannot_run") and freeze.read_note(rig.folder) is None


# ---- the job's side of the keeper's recovery (brief UN-U3c-2, G1 to G3) --------------------------------------------------
@pytest.mark.parametrize(("setup", "boot"), [
    (lambda rig: None, 8),
    (lambda rig: latch(rig, "catch_lost_stopped: the app stands", "catch_lost_stopped"), None),
], ids=["looked", "a-persons"])
def test_g3_the_line_says_the_boot_count_of_the_last_look(tmp_path, setup, boot):
    """Red when the first look is reported (7), or a 0 is made up where none was taken."""
    rig = good(tmp_path)
    latch(rig)
    setup(rig)
    report = rig.run()
    assert report.boot_count == boot
    assert json.loads(report.line())["boot_count"] == boot


def test_g1_a_failing_check_of_another_class_holds_the_restart_back(tmp_path):
    """Red when only a class that cannot pass holds it: the named member has a latch of its own, so nothing is restarted."""
    rig = good(tmp_path)
    latch(rig)
    latch(rig, "group member o3 latched in group g-test-0001", "group", gid="g-test-0001")
    (tmp_path / "o3").mkdir()
    write_pending("guard: the input stalled", tmp_path / "o3", console_id="o3", cls="input")
    report = rig.run()
    assert checked(report, "group") == {"member_free": ("latched", False)}
    assert report.outcome == "fail" and checked(report)["restart"] == ("not sent", None)
    untouched(rig)


@pytest.mark.parametrize(("title", "arm", "kind", "sent"), [
    (UNLISTED, 0, "changed", []), (LISTED, 1, "changed", []), (LISTED, 0, "restarted", [True]),
], ids=["another-app", "debugger-on", "the-same-app"])
def test_g2_a_forced_restart_looks_again_at_all_it_was_allowed_for(tmp_path, console, monkeypatch, title, arm, kind, sent):
    """Red when the title, or the debugger, is not asked again on the sending login. The look saw a listed app."""
    console()
    reboots: list[bool] = []

    class Spy(link.Link):
        def read_only(self, role: int, call: Any) -> link.Settled:
            settled = super().read_only(role, call)
            return replace(settled, value=replace(settled.value, boot_count=7, uptime_s=500, running_title=title,
                                                  debugger_arm=arm))

        def reboot(self, force: bool = False, budget_s: float | None = None) -> link.Settled:
            reboots.append(force)
            return OK

    monkeypatch.setattr(freeze, "default_link_factory", lambda target: Spy(target, clock=WaitClock(5.0), io_timeout=10.0))
    rig = Rig(tmp_path, status(title=LISTED), status(boot=8))
    rig.fake.policy = YES
    rig.fake.parts.reboot = rig.fake.parts._real_reboot  # noqa: SLF001 - the real send, behind the faked looks
    latch(rig)
    report = rig.run()
    assert (checked(report)["restart"][0], reboots) == (kind, sent)
    assert report.outcome == ("pass" if sent else "cannot_run")


def test_g1b_could_not_look_holds_the_restart_back(tmp_path):
    """Red when only a check that is False holds it: the console does not say whether the off ended."""
    rig = Rig(tmp_path, answer(None), status(), status(boot=8))
    latch(rig)
    latch(rig, "wireless: the off was not confirmed", "wireless")
    report = rig.run()
    assert checked(report, "wireless")["radio_end"] == ("not reported", None)
    assert report.outcome == "cannot_run" and checked(report)["restart"] == ("not sent", None)
    assert rig.fake.reboots == []


# ---- T14: the latch a chat's module update leaves ----------------------------------------------------------------------
def dead_update(tmp_path: Path, monkeypatch, *answers: Any, sim: Any = None, **row: Any) -> Rig:
    """An open update in the console's ledger and the latch of class ``module_update`` beside it, as a job that died leaves."""
    rig = Rig(tmp_path, *(answers or (status(),)))
    opened_row = opened(**row)
    LedgerStore(rig.folder).open_update(new=opened_row.new, old=opened_row.old, old_sha4=opened_row.old_sha4, now=10.0,
                                        step=opened_row.step, sitting=False, boot_count=opened_row.boot_count,
                                        result_file=opened_row.result_file)
    latch(rig, "module update from a chat: started", "module_update")
    monkeypatch.setattr(recover, "_opened", lambda run: factory(sim.target()))
    return rig


def test_t14_a_dead_run_is_settled_and_its_latch_passes(tmp_path, monkeypatch, consoles):
    sim = consoles(boot=7, file=b"2\n")  # the Mac died before the apply: the old module runs
    rig = dead_update(tmp_path, monkeypatch, sim=sim, boot=7, result_file=2)
    report = rig.run()
    assert (report.outcome, report.park) == ("pass", ""), (report.reason, report.checks)
    assert {name: ok for name, (_value, ok) in checked(report, "module_update").items()} == {
        "update_row": True, "trial_state": True, "running_build": True}
    assert LedgerStore(rig.folder).read().open is None and rig.fake.reboots == []


@pytest.mark.parametrize("seen", [{"state": TrialState.STUCK, "stuck": 1}, {"running": bytes(range(4))}], ids=["stuck", "another"])
def test_t14_a_console_in_a_bad_state_keeps_its_latch(tmp_path, monkeypatch, consoles, seen):
    sim = consoles(boot=7, **seen)
    rig = dead_update(tmp_path, monkeypatch, sim=sim, boot=7)
    report = rig.run()
    assert report.outcome != "pass", report.checks
    assert read_entries(rig.folder / PENDING_LATCH_FILE)


def test_t14_an_unreadable_record_keeps_the_latch(tmp_path, monkeypatch, consoles):
    sim = consoles()
    rig = dead_update(tmp_path, monkeypatch, sim=sim)
    (rig.folder / LEDGER_FILE).write_text("{", encoding="utf-8")
    report = rig.run()
    assert report.outcome == "cannot_run" and checked(report, "module_update") == {"update_record": ("unreadable", None)}
    assert sim.seen == []


def test_t14_a_console_that_is_in_use_is_left_alone_and_not_parked(tmp_path, monkeypatch, consoles):
    rig = dead_update(tmp_path, monkeypatch, sim=consoles())
    other = MachineLock(rig.folder)
    assert other.acquire() is None
    report = maint.recover_console("n1", True, rig.sources)
    assert (report.outcome, report.park, report.checks) == ("lock_held", "", [])
    other.release()
