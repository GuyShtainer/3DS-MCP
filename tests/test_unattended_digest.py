"""The keeper's daily digest (brief UN-U3d-2; UNATTENDED-PLAN 4.3, rows D1 and N1).

Each test names the change that must turn it red. Every id, path and address is made up; no test sends a real message: the
keeper is ``Told``, whose phone command and banner are fakes.
"""

import dataclasses
import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from datetime import time as clock_time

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


G1_TEXT = ("3ds-mcp daily: full control is off; n1: 2 recoveries, 1 park (no answer from the console), "
           "1 question answered by the rules, 4 refusals (needed you 2, console busy 1, others 1); o3: nothing")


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
    assert "n1: recoveries not known, 0 parks, 0 questions answered by the rules, 0 refusals; o3: nothing" in said(world, evidence)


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
    assert f"{field if field != 'answers' else 'questions answered by the rules'} not known" in said(world, evidence)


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
    assert "1 park (others)" in message and "2 refusals (needed you 1, others 1)" in message
    assert not any(private in message for private in PRIVATE), message
    many = {f"n{number}": evidence.collect() for number in range(20)}
    cut = digest.text(TODAY, many, world.policy, {})
    assert len(cut) <= 600 and cut.endswith(" ...")


def test_more_refusals_than_the_side_log_keeps_are_not_known(world, monkeypatch):
    """Red when what is left of a side log that lost lines of the span is counted as the whole."""
    evidence = Evidence(world.folder("n1"))
    monkeypatch.setattr(os, "fsync", lambda fd: None)
    padded = {"call_id": "x" * 60, "args": {"buttons": ["A"], "frames": 4}}
    evidence.calls(evidence.now, [("REFUSED", "needs_human", padded)] * 5000)
    assert "refusals not known" in said(world, evidence)


def test_a_long_text_is_cut_between_words_and_says_so(world, monkeypatch):
    """Red when the text is cut through a number or a code word, or without a sign."""
    codes = {"park_file_unreadable": 1234, "module_update_open": 1234, "debugger_stopped": 1234}
    refused = {"needs_human": 3702, "busy": 3702, "parked": 3702, digest.OTHERS: 3702}
    counts = digest.Counts(1234, codes, 1234, refused, parked="park_file_unreadable")
    many = {ident: counts for ident in ("n1", "o3", "n2")}
    cut = digest.text(TODAY, many, world.policy, {})
    monkeypatch.setattr(digest, "MAX_TEXT", 10_000)
    whole = digest.text(TODAY, many, world.policy, {})
    assert len(whole) > 600 >= len(cut) and cut.endswith(" ...")
    kept = cut.removesuffix(" ...")
    assert whole.startswith(kept) and whole[len(kept)] in " ,;"


@pytest.fixture
def told(isolated_env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(notify, "_SENT_UNMARKED", set())
    made = Told(tmp_path, capsys, monkeypatch)
    yield made
    made.close()


def park_lines(told, ident):
    path = told.world.folder(ident) / digest.PARK_LOG
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_the_message_says_whether_full_control_is_on_and_until_when(world):
    """Red when the line is missing, or names the rules' end although an earlier end time was set."""
    now = datetime(TODAY.year, TODAY.month, TODAY.day, 9).timestamp()
    on = dataclasses.replace(world.policy, full_control=True, expires=TODAY + timedelta(days=30))
    last = f"{on.expires.day} {on.expires:%B}"

    def line(ends=None, policy=on):
        return digest.text(TODAY, {}, policy, {}, ends=ends, now=now).split("; ")[0].removeprefix("3ds-mcp daily: ")

    assert line() == f"full control is on until the end of {last}"
    assert line(now + 3600) == f"full control is on until {TODAY.day} {TODAY:%B} 10:00"
    assert line(now - 1) == "full control is off: the end time you set has passed"
    assert line(now + 90 * 86400) == f"full control is on until the end of {last}"
    assert line(policy=world.policy) == "full control is off"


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


# ---- the keeper's side: when it goes out ---------------------------------------------


def moment(days, hour, minute=0):
    """Epoch seconds of a local time, ``days`` after the policy fixture's day."""
    day = TODAY + timedelta(days=days)
    return datetime(day.year, day.month, day.day, hour, minute).timestamp()


def serve(told, at):
    """A keeper whose wall clock the test sets."""
    told.wall = at
    told.parts.wall = lambda: told.wall
    told.build()


def look(told, at, seconds=60):
    """Set the wall clock, move the sleep clock, let the keeper look, and wait for its thread."""
    told.wall = at
    told.world.clock.advance(seconds)
    told.keeper.look_at_digest()
    if told.keeper._digest_telling is not None:
        told.keeper._digest_telling.join(10)


def marked(told):
    return digest.read_sent(told.parts.digest_folder())


QUIET_DAY = "3ds-mcp daily: full control is off; n1: nothing; o3: nothing"


def test_once_a_day_at_the_end_of_the_quiet_hours(told):
    """Red when it goes out before the end of the quiet hours or in them, or the mark is kept only in memory."""
    digest.write_sent(told.parts.digest_folder(), TODAY, moment(0, 9))
    serve(told, moment(1, 7, 59))
    look(told, moment(1, 7, 59))
    assert told.sends.phone == []
    look(told, moment(1, 8))
    assert told.sends.phone == [QUIET_DAY]
    for at in (moment(1, 12), moment(1, 23, 30)):
        look(told, at)
    told.keeper.close()
    serve(told, moment(1, 9))
    look(told, moment(1, 9))
    assert len(told.sends.phone) == 1
    look(told, moment(2, 8))
    assert len(told.sends.phone) == 2
    assert (told.parts.digest_folder() / digest.SENT_FILE).stat().st_mode & 0o777 == 0o600


def test_a_day_that_is_due_inside_the_quiet_hours_waits_for_their_end(told):
    """Red when only the end hour is asked, or only the quiet hours."""
    digest.write_sent(told.parts.digest_folder(), TODAY, moment(0, 9))
    serve(told, moment(1, 23, 30))
    look(told, moment(1, 23, 30))
    assert told.sends.phone == []
    look(told, moment(2, 8))
    assert len(told.sends.phone) == 1


def test_quiet_hours_within_one_night_do_not_send_before_their_end(told):
    """Red when only the quiet hours are asked: 00:30 is outside 01:00 to 07:00, and before their end."""
    hours = replace(told.world.policy.quiet_hours, start=clock_time(1), end=clock_time(7))
    told.world.policy = replace(told.world.policy, quiet_hours=hours)
    digest.write_sent(told.parts.digest_folder(), TODAY, moment(0, 9))
    serve(told, moment(1, 0, 30))
    look(told, moment(1, 0, 30))
    assert told.sends.phone == []
    look(told, moment(1, 7))
    assert len(told.sends.phone) == 1


def test_an_hour_that_was_slept_through_gives_one_message_with_every_day_in_it(told):
    """Red when there is a message per missed day, or the span starts at today."""
    serve(told, moment(0, 9))
    look(told, moment(0, 9))  # the first start marks the day
    folder = told.world.folder("n1")
    for days in (0, 1):
        append_event(folder, {"t": moment(days, 10), "event": "clear", "by": "maint_recover"})
    look(told, moment(2, 13), seconds=2 * 86400)
    look(told, moment(2, 14))
    assert told.sends.phone == [("3ds-mcp daily: full control is off; n1: 2 recoveries, 0 parks, "
                                 "0 questions answered by the rules, 0 refusals; o3: nothing")]


@pytest.mark.parametrize("content", [None, "torn{", '{"day": "soon", "until": 1}\n', '{"day": "2027-01-15", "until": NaN}\n'])
def test_a_first_start_says_nothing_until_the_next_day(told, content):
    """Red when a missing or damaged mark sends at once, or is not written anew."""
    if content is not None:
        told.parts.digest_folder().mkdir(parents=True, exist_ok=True)
        (told.parts.digest_folder() / digest.SENT_FILE).write_text(content, encoding="utf-8")
    serve(told, moment(0, 14))
    look(told, moment(0, 14))
    assert told.sends.phone == [] and marked(told) == (TODAY, moment(0, 14))
    look(told, moment(1, 8))
    assert told.sends.phone == [QUIET_DAY]


def test_a_console_that_stays_parked_is_said_every_day(told):
    """Red when only the parks that began in the span are told."""
    folder = told.world.folder("n1")
    write_park(folder, "debugger_stopped", clock=lambda: moment(0, 12))
    digest.note_park(folder, "debugger_stopped", moment(0, 12))
    digest.write_sent(told.parts.digest_folder(), TODAY, moment(0, 9))
    serve(told, moment(1, 8))
    for days in (1, 2, 3):
        look(told, moment(days, 8), seconds=86400)
    assert len(told.sends.phone) == 3
    assert all("n1: parked now (debugger stopped), " in message for message in told.sends.phone), told.sends.phone
    assert told.sends.phone[1:] == ["3ds-mcp daily: full control is off; n1: parked now (debugger stopped), nothing; o3: nothing"] * 2


def test_a_failed_digest_is_not_tried_again_in_the_quiet_hours(told):
    """Red when only the first try asks for the quiet hours."""
    digest.write_sent(told.parts.digest_folder(), TODAY, moment(0, 9))
    tries = []
    told.sends.during = lambda: tries.append(datetime.fromtimestamp(told.wall).hour)
    told.sends.phone_fails = 99
    serve(told, moment(1, 8))
    for hours in range(24):  # 08:00 to 07:00 of the next day
        look(told, moment(1, 8) + 3600 * hours, seconds=3600)
    assert tries == list(range(8, 23))


def test_a_mark_far_ahead_is_written_anew(told):
    """Red when a mark of a wrong clock stops the daily message until that clock's day."""
    digest.write_sent(told.parts.digest_folder(), TODAY + timedelta(days=800), moment(800, 8))
    serve(told, moment(1, 9))
    look(told, moment(1, 9))
    assert told.sends.phone == [] and marked(told) == (TODAY + timedelta(days=1), moment(1, 9))
    for days in (2, 3, 4):
        look(told, moment(days, 9))
    assert len(told.sends.phone) == 3


def test_what_happens_after_the_clock_was_ahead_is_counted(told):
    """Red when the next span starts at the wrong clock's second."""
    digest.write_sent(told.parts.digest_folder(), TODAY, moment(0, 9))
    serve(told, moment(1, 8))
    for at in (moment(1, 8), moment(3, 12), moment(1, 13)):  # two days ahead for one look
        look(told, at)
    for days in (1, 2):
        append_event(told.world.folder("n1"), {"t": moment(days, 14), "event": "clear", "by": "maint_recover"})
    for days in (2, 3, 4):
        look(told, moment(days, 8, 30), seconds=86400)
    assert "n1: 2 recoveries," in told.sends.phone[-1], told.sends.phone


def test_a_clock_set_back_waits_until_the_marked_day_has_passed(told):
    """Red when a day before the marked one counts as due."""
    digest.write_sent(told.parts.digest_folder(), TODAY + timedelta(days=3), moment(3, 8))
    serve(told, moment(1, 9))
    for days in (1, 2, 3):
        look(told, moment(days, 9))
    assert told.sends.phone == []
    look(told, moment(4, 9))
    assert len(told.sends.phone) == 1


def test_no_message_while_the_mark_cannot_be_written(told):
    """Red when the message goes out before the mark, or the failure is logged at every look."""
    folder = told.parts.digest_folder()
    digest.write_sent(folder, TODAY, moment(0, 9))
    serve(told, moment(1, 8))
    folder.chmod(0o500)
    try:
        for _ in range(3):
            look(told, moment(1, 8))
    finally:
        folder.chmod(0o700)
    assert told.sends.phone == [] and told.sends.banners == []
    assert told.log().count("the mark of the daily digest could not be written (error 13); nothing was sent") == 1


def test_a_failed_send_is_tried_again_with_the_same_text_after_the_mark(told):
    """Red when the message goes out before the mark, a try makes a new text, or there is no second try."""
    digest.write_sent(told.parts.digest_folder(), TODAY, moment(0, 9))
    seen = []
    told.sends.during = lambda: seen.append(marked(told))
    told.sends.phone_fails = 2
    serve(told, moment(1, 8))
    look(told, moment(1, 8))
    append_event(told.world.folder("n1"), {"t": moment(1, 7), "event": "clear", "by": "maint_recover"})
    for seconds in (29, 1, 120, 3600):
        look(told, moment(1, 8, 5), seconds)
    assert told.sends.phone == [QUIET_DAY] * 3
    assert seen == [(TODAY + timedelta(days=1), moment(1, 8))] * 3
    assert len(told.sends.banners) == 1


def test_a_stop_between_two_files_leaves_the_day_for_the_next_start(told):
    """Red when the stop is not looked at: the digest is then marked and sent while the keeper ends."""
    digest.write_sent(told.parts.digest_folder(), TODAY, moment(0, 9))
    log = told.world.folder("n1") / "runs" / "_norun.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("", encoding="utf-8")
    serve(told, moment(1, 8))
    told.parts.stop.set()
    look(told, moment(1, 8))
    assert told.sends.phone == [] and marked(told) == (TODAY, moment(0, 9))


def test_the_end_of_the_policy_and_proof_rows_of_another_build_are_said(told):
    """Red when one of the two parts is dropped, or a console with no known build is named."""
    proofs = told.world.policy.proofs
    rows = {row: proofs.rows["W-H1"] for row in WIRELESS_ROWS}
    told.world.policy = replace(told.world.policy, tools={**told.world.policy.tools, "wireless_off": True},
                                proofs=replace(proofs, consoles=("n1", "o3"), rows=rows))  # fmt: skip
    row = BuildRow(build=5005, sha256="ab" * 32, frozen_key="cd" * 32, set="made-up", at=1.0)
    LedgerStore(told.world.folder("n1")).add_running(row)
    last = (told.world.policy.expires - TODAY).days
    digest.write_sent(told.parts.digest_folder(), TODAY + timedelta(days=last - 3), moment(last - 3, 9))
    serve(told, moment(last - 2, 8))
    look(told, moment(last - 2, 8))
    assert told.sends.phone == [f"{QUIET_DAY}; policy ends in 2 days; on n1, tests passed on another module build (repeat them): "
                                f"{', '.join(sorted(WIRELESS_ROWS))}"]  # fmt: skip


def test_a_keeper_that_starts_sends_nothing_and_marks_the_day(isolated_env, tmp_path, capsys, monkeypatch):
    """Red when the main loop does not look, or a harness with no mark starts a message."""
    sent = []
    monkeypatch.setattr(keeper_module, "send_message", lambda *args, **kwargs: sent.append(args))
    harness = Harness(tmp_path, capsys)
    try:
        harness.start()
        assert wait_until(lambda: digest.read_sent(harness.parts.digest_folder()) is not None)
        assert harness.end() == 0
    finally:
        harness.close()
    assert sent == []
