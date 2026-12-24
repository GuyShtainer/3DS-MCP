"""The park file and the park notice (UN-U0c, UNATTENDED-PLAN §4.3). Fake clock, fake commands, no real message.

Each test's docstring names the change that must turn it red.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import time

import pytest

from threeds_mcp.unattended import notify, park

NOW = 1_800_000_000.0
# Pressing A on a running link turns it off, so each step that sends a person to the page says which button the page shows.
TURN_ON = "If the page says A: start the link or A: turn on, press A. If it says A: turn off, press B."
BOOT_PAUSED = f"Open the Rosalina menu, choose MCP. {TURN_ON}"
CONSOLE_SILENT = (
    "The console does not answer: check that it is on, charging, and that wireless is on in the HOME menu. If it is on "
    f"and wireless works: open the Rosalina menu, choose MCP. {TURN_ON} If it is frozen, hold POWER, then turn it on."
)


@pytest.fixture(autouse=True)
def no_real_process(monkeypatch):
    """No test here may start a program: a real one would reach the phone or show a banner."""

    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to start a real program")

    monkeypatch.setattr(subprocess, "Popen", refuse)


def parked(folder, reason, **kwargs):
    return park.write_park(folder, reason, clock=lambda: NOW, **kwargs)


def test_round_trip_is_private_and_leaves_no_temp_file(tmp_path):
    """Red when: the mode argument of the write goes."""
    written = parked(tmp_path, "app_open", boot_count=7, detail="local note")
    assert park.read_park(tmp_path) == written
    assert written == park.ParkRecord("app_open", NOW, 7, "local note")
    assert stat.S_IMODE(os.stat(tmp_path / "parked.json").st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["parked.json"]
    assert park.clear_park(tmp_path) is True
    assert park.read_park(tmp_path) is None and park.clear_park(tmp_path) is False


def test_two_consoles_do_not_share_a_park(tmp_path):
    """Red when: both folders lead to one path."""
    parked(tmp_path / "n1", "app_open")
    assert park.read_park(tmp_path / "o3") is None
    assert park.read_park(tmp_path / "n1").reason == "app_open"


def test_the_first_reason_wins_but_a_pause_never_hides_a_freeze(tmp_path):
    """Red when: a write always overwrites, or always keeps."""
    first = parked(tmp_path / "n1", "app_open")
    assert parked(tmp_path / "n1", "console_silent") == first
    assert park.read_park(tmp_path / "n1") == first

    park.save_park(tmp_path / "o3", park.ParkRecord("recover_cap", NOW, notified=True, notify_failed=True))
    second = parked(tmp_path / "o3", "debugger_stopped")
    assert second == park.ParkRecord("debugger_stopped", NOW)
    assert park.read_park(tmp_path / "o3") == second


def test_an_unknown_reason_writes_nothing(tmp_path):
    """Red when: the reason is checked after the write."""
    with pytest.raises(ValueError):
        parked(tmp_path, "nope")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("kind", ["bad_json", "symlink"])
def test_unreadable_means_parked(tmp_path, kind):
    """Red when: read_park answers None on an error."""
    folder = tmp_path / "n1"
    folder.mkdir()
    if kind == "bad_json":
        (folder / "parked.json").write_text("{not json", encoding="utf-8")
        os.chmod(folder / "parked.json", 0o600)
    else:
        parked(tmp_path / "elsewhere", "app_open")  # a good file: following the link would read it
        os.symlink(tmp_path / "elsewhere" / "parked.json", folder / "parked.json")
    assert park.read_park(folder).reason == "park_file_unreadable"


@pytest.mark.parametrize(("seen", "due"), [(8, True), (7, False), (None, False)])
def test_unpark_on_a_boot_needs_a_higher_count(seen, due):
    """Red when: `>` becomes `>=`."""
    record = park.ParkRecord("debugger_stopped", NOW, 7)
    assert park.unpark_due(record, boot_count=seen) is due


@pytest.mark.parametrize(("seen", "due"), [(7, True), (None, False)])
def test_unpark_a_silent_console_as_soon_as_it_answers(seen, due):
    """Red when: it asks for a higher count."""
    record = park.ParkRecord("console_silent", NOW, 7)
    assert park.unpark_due(record, boot_count=seen) is due


@pytest.mark.parametrize(("reason", "due"), [("app_open", True), ("debugger_stopped", False)])
def test_unpark_on_a_passed_check(reason, due):
    """Red when: one rule serves both kinds of reason."""
    assert park.unpark_due(park.ParkRecord(reason, NOW, 7), check_passed=True) is due


@pytest.mark.parametrize(("latched", "due"), [(True, False), (None, False), (False, True)])
def test_unpark_after_a_latch_only_when_known_free(latched, due):
    """Red when: None counts as free."""
    assert park.unpark_due(park.ParkRecord("latched_wait", NOW), latched=latched) is due


def test_a_recovery_pause_ends_at_local_midnight():
    """Red when: hours are compared instead of local dates."""

    def at(day, hour, minute):
        return time.mktime((2026, 12, day, hour, minute, 0, 0, 0, -1))

    record = park.ParkRecord("recover_cap", at(20, 23, 50))
    assert park.unpark_due(record, now=at(20, 23, 59)) is False
    assert park.unpark_due(record, now=at(21, 0, 0)) is True
    assert park.unpark_due(record, now=at(21, 23, 50)) is True  # the same hour, another day


PHONE = ["/fake/phone", "--to", "owner"]
QUIET = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "timeout": 20, "check": False}


class FakeRun:
    """Stands in for ``subprocess.run``: keeps every call, sends nothing."""

    def __init__(self, *, fail=None, returncode=0, on_call=None):
        self.calls, self.kwargs = [], []
        self.fail, self.returncode, self.on_call = fail, returncode, on_call

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        self.kwargs.append(kwargs)
        if self.on_call:
            self.on_call()
        if self.fail:
            raise self.fail
        return subprocess.CompletedProcess(argv, self.returncode)


def test_the_notice_goes_once_phone_then_banner(tmp_path):
    """Red when: the "told" mark is dropped."""
    parked(tmp_path, "boot_paused")
    run = FakeRun()
    assert notify.notify_once(tmp_path, "n1", PHONE, run=run) is True
    assert notify.notify_once(tmp_path, "n1", PHONE, run=run) is False
    text = f"3ds-mcp: console n1 parked (boot_paused). {BOOT_PAUSED}"
    assert run.calls == [
        [*PHONE, text],
        ["/usr/bin/osascript", "-e", f'display notification "{text}" with title "3ds-mcp"'],
    ]
    assert run.kwargs == [QUIET, QUIET]
    record = park.read_park(tmp_path)
    assert record.notified and not record.notify_failed


@pytest.mark.parametrize(
    ("argv", "run_args", "programs"),
    [
        ([], {"fail": OSError("no such program")}, ["/usr/bin/osascript"]),
        (PHONE, {"returncode": 1}, ["/fake/phone", "/usr/bin/osascript"]),
        (PHONE, {"fail": subprocess.TimeoutExpired("phone", 20)}, ["/fake/phone", "/usr/bin/osascript"]),
        (["relative-phone"], {}, ["/usr/bin/osascript"]),
    ],
    ids=["empty_argv_and_oserror", "non_zero_exit", "timeout", "not_absolute"],
)
def test_a_failed_notice_is_marked_and_not_retried(tmp_path, argv, run_args, programs):
    """Red when: the error is let through."""
    parked(tmp_path, "app_open")
    run = FakeRun(**run_args)
    assert notify.notify_once(tmp_path, "n1", argv, run=run) is True
    assert notify.notify_once(tmp_path, "n1", argv, run=run) is False
    assert [call[0] for call in run.calls] == programs
    record = park.read_park(tmp_path)
    assert record.notified and record.notify_failed


def test_the_mark_is_saved_before_anything_is_sent(tmp_path):
    """Red when: the mark is saved after the send."""
    parked(tmp_path, "app_open")
    seen = []
    run = FakeRun(on_call=lambda: seen.append(park.read_park(tmp_path).notified))
    notify.notify_once(tmp_path, "n1", PHONE, run=run)
    assert seen == [True, True]


def test_an_unreadable_park_is_told_once_and_replaced(tmp_path):
    """Red when: the unreadable file is not replaced by a good record."""
    (tmp_path / "parked.json").write_text("{not json", encoding="utf-8")
    os.chmod(tmp_path / "parked.json", 0o600)
    run = FakeRun()
    notify.notify_once(tmp_path, "n1", [], run=run)
    notify.notify_once(tmp_path, "n1", [], run=run)
    assert len(run.calls) == 1
    stored = json.loads((tmp_path / "parked.json").read_text(encoding="utf-8"))
    assert stored["reason"] == "park_file_unreadable" and stored["notified"] is True


def test_a_full_disk_does_not_repeat_the_notice(tmp_path, monkeypatch):
    """Red when: the process-wide set of sent notices goes."""
    parked(tmp_path, "console_silent")

    def full_disk(directory, record):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(notify, "save_park", full_disk)
    run = FakeRun()
    assert notify.notify_once(tmp_path, "f7", [], run=run) is True  # an id of its own: the set outlives the test
    assert notify.notify_once(tmp_path, "f7", [], run=run) is False
    assert len(run.calls) == 1


def test_nothing_private_reaches_a_message_or_a_summary(tmp_path):
    """Red when: ``detail`` is printed."""
    title = "000400000F3DE7E0"
    address = ".".join(["10", "1", "2", "3"])
    record = parked(tmp_path, "app_open", detail=f"{title} Fake Test App at {address}")
    run = FakeRun()
    notify.notify_once(tmp_path, "n1", PHONE, run=run)
    shown = [
        *(part for call in run.calls for part in call),
        notify.notice_text("n1", record),
        json.dumps(park.status_summary(park.read_park(tmp_path))),
    ]
    for private in (title, "Fake Test App", address):
        assert not any(private in text for text in shown)
    assert "console n1 " in shown[3] and "o3" not in " ".join(shown)
    assert park.status_summary(None)["parked"] is False


def test_no_hand_step_turns_a_running_link_off():
    """H2. Red when: a step tells a person to press A without naming what the page shows, or holds a character that
    breaks the osascript string of the banner."""
    assert park.HAND_STEPS["boot_paused"] == BOOT_PAUSED
    assert park.HAND_STEPS["console_silent"] == CONSOLE_SILENT
    for reason, step in park.HAND_STEPS.items():
        if "choose MCP" in step:
            assert "If it says A: turn off, press B" in step, reason
        assert not set(step) & set('"`\\'), reason
