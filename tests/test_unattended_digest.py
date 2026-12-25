"""The keeper's daily digest (brief UN-U3d-2; UNATTENDED-PLAN 4.3, rows D1 and N1).

Each test names the change that must turn it red. Every id, path and address is made up; no test sends a real message: the
keeper is ``Told``, whose phone command and banner are fakes.
"""

import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from tests.fakes.clock import FakeClock
from tests.test_guard_server import wait_until
from threeds_mcp.rosalina.ledger import BuildRow, LedgerStore
from threeds_mcp.run import RunStore
from threeds_mcp.server.latchlog import HISTORY_FILE, append_event
from threeds_mcp.standing.log import StandingLog
from threeds_mcp.unattended import digest
from threeds_mcp.unattended import installs, notify
from threeds_mcp.unattended import keeper as keeper_module
from threeds_mcp.unattended.park import clear_park, write_park
from tests.test_unattended_keeper import Harness
from tests.test_unattended_policy import TODAY, WIRELESS_ROWS
from tests.test_unattended_rules import HOSTS, World
from tests.test_unattended_told import Told

PRIVATE = ("fake-app", "000400000F3DE7E0", "/tmp/fake-project/app.cia", HOSTS["n1"])


class Evidence:
    """One console's state folder, filled by the code that fills it in real life. ``now`` is the real second, so that the
    files' change times fall inside the span."""

    def __init__(self, folder):
        self.folder = folder
        self.now = int(time.time())
        self.since, self.until = self.now - 100, self.now + 100

    def clear(self, at, by="maint_recover"):
        append_event(self.folder, {"t": at, "event": "clear", "by": by})

    def answer(self, at):
        log = StandingLog(self.folder / digest.INSTALL_LOG)
        judge = installs.InstallPolicy(lambda: None, log, clock=lambda: datetime.fromtimestamp(at, UTC))
        judge.write_line("install_own", "ab" * 32, "n3ds_title_install", "n1")

    def calls(self, at, entries, label=""):
        """Transcript lines written at ``at``: in a run of that ``label``, or without one in the side log."""
        store = RunStore(self.folder, FakeClock(base_wall=at), inflight=lambda: 0)
        if label:
            store.start(label)
        for cls, reason, extra in entries:
            store.record({"tool": "n3ds_press", "class": cls, "reason": reason, **extra})
        if label:
            store.end("UNPROVEN")

    def collect(self):
        return digest.collect(self.folder, self.since, self.until)


def one_day(evidence):
    """G1's evidence: what falls in the span, and one more of each before it."""
    now, early = evidence.now, evidence.since - 50
    for at in (now, now + 1, early):
        evidence.clear(at)
    evidence.clear(now, by="person")
    digest.note_park(evidence.folder, "console_silent", now)
    digest.note_park(evidence.folder, "console_silent", now)  # a restarted keeper notes it again
    digest.note_park(evidence.folder, "app_open", early)
    evidence.answer(now)
    evidence.answer(early)
    evidence.calls(early, [("REFUSED", "latch_set", {})], label="old")
    refusals = [("REFUSED", "needs_human", {}), ("REFUSED", "busy", {}), ("REFUSED", "", {}), ("OK", "", {})]
    evidence.calls(now, refusals, label="day")
    evidence.calls(now, [("REFUSED", "needs_human", {})])


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def said(world, evidence, builds=None, day=TODAY):
    per_console = {"n1": evidence.collect(), "o3": digest.collect(world.folder("o3"), evidence.since, evidence.until)}
    return digest.text(day, per_console, world.policy, builds or {})


G1_TEXT = ("3ds-mcp daily: n1: 2 recoveries, 1 park (console_silent), 1 policy answer, "
           "4 refusals (needs_human 2, busy 1, others 1); o3: nothing")


# ---- G1 to G3: the counts and the words ----------------------------------------------


def test_the_counts_of_a_day(world):
    """Red when a source or the span is dropped, a person's clear counts, or a park noted twice counts twice."""
    evidence = Evidence(world.folder("n1"))
    one_day(evidence)
    assert said(world, evidence) == G1_TEXT


def test_the_span_holds_its_start_and_not_its_end(world):
    """Red when a bound of the span is the wrong way round."""
    evidence = Evidence(world.folder("n1"))
    for at in (evidence.since, evidence.until):
        evidence.clear(at)
    assert evidence.collect().recoveries == 1


def test_a_torn_history_is_not_known_and_no_file_is_nothing(world):
    """Red when an unreadable source counts as 0, or a missing one as not known."""
    evidence = Evidence(world.folder("n1"))
    empty = evidence.collect()
    assert (empty.recoveries, empty.parks, empty.answers, empty.refusals) == (0, {}, 0, {})
    evidence.folder.mkdir(parents=True)
    (evidence.folder / HISTORY_FILE).write_text('{"t": 1.0, "event": "clear"}', encoding="utf-8")
    assert evidence.collect().recoveries is None
    assert "n1: recoveries not known, 0 parks, 0 policy answers, 0 refusals; o3: nothing" in said(world, evidence)


@pytest.mark.parametrize(("name", "field"), [(digest.PARK_LOG, "parks"), (digest.INSTALL_LOG, "answers"),
                                             ("runs/_norun.jsonl", "refusals")])  # fmt: skip
def test_a_file_that_cannot_be_read_makes_only_its_own_count_not_known(world, name, field):
    """Red when the error counts as 0, or ends the whole reading. A link is not followed."""
    evidence = Evidence(world.folder("n1"))
    path = evidence.folder / name
    path.parent.mkdir(parents=True)
    path.symlink_to(world.tmp / "elsewhere")
    counts = evidence.collect()
    assert getattr(counts, field) is None
    assert sum(getattr(counts, other) is None for other in ("recoveries", "parks", "answers", "refusals")) == 1
    assert f"{field if field != 'answers' else 'policy answers'} not known" in said(world, evidence)


def test_only_files_changed_in_the_span_are_opened(world):
    """Red when every transcript is read: an old file that cannot be read would make the count not known."""
    evidence = Evidence(world.folder("n1"))
    old = evidence.folder / "runs" / "old" / "transcript.jsonl"
    old.mkdir(parents=True)  # opening it would fail
    os.utime(old, (evidence.since - 50, evidence.since - 50))
    assert evidence.collect().refusals == {}


def test_the_text_holds_code_words_and_counts_only(world):
    """Red when another field than the code is read, or a word that is no code is passed on; or the text is not cut."""
    evidence = Evidence(world.folder("n1"))
    words = " ".join(PRIVATE)
    extra = {"detail": words, "latch": words, "args": {"path": words}}
    evidence.calls(evidence.now, [("REFUSED", "needs_human", extra), ("REFUSED", words, {})], label="day")
    digest.note_park(evidence.folder, words, evidence.now)
    message = said(world, evidence)
    assert "1 park (others)" in message and "2 refusals (needs_human 1, others 1)" in message
    assert not any(private in message for private in PRIVATE), message
    many = {f"n{number}": evidence.collect() for number in range(20)}
    assert len(digest.text(TODAY, many, world.policy, {})) == 600


@pytest.fixture
def told(isolated_env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(notify, "_SENT_UNMARKED", set())
    made = Told(tmp_path, capsys, monkeypatch)
    yield made
    made.close()


def park_lines(told, ident):
    path = told.world.folder(ident) / digest.PARK_LOG
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


# ---- G9: a park leaves one line ------------------------------------------------------


def test_a_park_leaves_one_line_and_the_latch_history_is_left_alone(told):
    """Red when the line is written at every look, or goes into the latch history."""
    told.build()
    told.latch("n1")
    write_park(told.world.folder("n1"), "app_open", clock=lambda: 1000.0)  # as the recovery writes it
    history = told.world.folder("n1") / HISTORY_FILE
    history.write_text('{"t": 1.0, "event": "latch"}\n', encoding="utf-8")
    for _ in range(20):
        told.look()
    assert park_lines(told, "n1") == [{"t": 1000.0, "reason": "app_open"}]
    assert history.read_text(encoding="utf-8") == '{"t": 1.0, "event": "latch"}\n'
    assert (told.world.folder("n1") / digest.PARK_LOG).stat().st_mode & 0o777 == 0o600
    assert park_lines(told, "o3") == []


def test_a_park_log_that_cannot_be_written_is_logged_once_and_stops_nothing(told, monkeypatch):
    """Red when the error ends the look, or is logged at every look."""
    told.build()

    def full(folder, reason, since):
        raise OSError(28, "no space")

    monkeypatch.setattr(keeper_module, "note_park", full)
    told.latch("n1")
    for _ in range(3):
        told.look()
    assert len(told.sends.phone) == 1
    assert told.log().count("the park of n1 could not be noted (error 28)") == 1
    clear_park(told.world.folder("n1"))
