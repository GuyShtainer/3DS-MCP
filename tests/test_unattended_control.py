"""The keeper's commands (brief UN-U1c-2a; UNATTENDED-PLAN 6.1 row P10).

No keeper starts here against a real folder: the autouse fixture makes every way out raise. Ids are made up.
"""

import errno
import functools
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from tests.test_unattended_keeper import harness  # noqa: F401 - the fixture
from threeds_mcp import cli
from threeds_mcp.config import console_state_dir, guard_socket_path, state_dir
from threeds_mcp.unattended import caller, controlcmd, keeper, launchd, windowlock
from threeds_mcp.unattended.park import HAND_STEPS, read_park, write_park
from threeds_mcp.unattended.policy import PolicyError
from threeds_mcp.unattended.refused import note_refusal, read_refusal

REAL_RUN_KEEPER = keeper.run_keeper


@pytest.fixture(autouse=True)
def no_way_out(monkeypatch):
    """A test that forgets a fake fails; it does not reach the Mac."""

    def forbidden(*args, **kwargs):
        raise AssertionError("a test reached the Mac")

    for owner, name in ((subprocess, "run"), (subprocess, "Popen"), (os, "kill"), (keeper, "run_keeper")):
        monkeypatch.setattr(owner, name, forbidden)


@pytest.fixture
def keeper_calls(monkeypatch):
    calls, guards = [], []
    monkeypatch.setattr(keeper, "run_keeper", lambda *args, **kwargs: calls.append((args, kwargs)) or 0)
    monkeypatch.setattr(cli, "run_guard", lambda *args, **kwargs: guards.append(args) or 0)
    yield calls
    assert guards == []


# ---- guard --unattended ----------------------------------------------------------


def test_start_the_flag_reaches_the_keeper(keeper_calls):
    """Red when the branch comes after resolve_host (no console.toml here), or parts are passed."""
    assert cli.main(["guard", "--unattended"]) == 0
    assert keeper_calls == [((guard_socket_path(),), {})]


@pytest.mark.parametrize("argv", [["guard", "--unattended", "--phase0"], ["--host", "127.0.0.1", "guard", "--unattended"]])
def test_usage_the_flags_do_not_go_together(keeper_calls, argv):
    """Red when one of the two is dropped silently."""
    with pytest.raises(SystemExit) as stop:
        cli.main(argv)
    assert stop.value.code == 2
    assert keeper_calls == []


def test_life_lock_one_keeper_at_a_time(keeper_calls):
    """Red when the lock is not taken."""
    fd = windowlock.take(controlcmd.keeper_lock(guard_socket_path()))
    try:
        assert cli.main(["guard", "--unattended"]) == 3
    finally:
        windowlock.release(fd)
    assert keeper_calls == []
    assert read_refusal() == "already_running"


# ---- the refusal file ------------------------------------------------------------


def test_refused_one_line_per_code(capsys, monkeypatch):
    """Red when the code is kept in memory or not at all."""
    codes = ["absent", "absent", "absent", "expired"]

    def load():
        code = codes.pop(0)
        raise PolicyError(code, "made up")

    for _ in range(4):
        assert REAL_RUN_KEEPER(guard_socket_path(), keeper.KeeperParts(load=load)) == 2
    lines = capsys.readouterr().err.splitlines()
    assert [line.split("keeper: ")[1] for line in lines] == ["not started: absent: made up", "not started: expired: made up"]
    path = state_dir() / "keeper-refused"
    assert path.read_text() == "expired" and path.stat().st_mode & 0o777 == 0o600
    path.write_text("disabled")  # as an earlier process left it: this one has never said it
    codes.append("disabled")
    REAL_RUN_KEEPER(guard_socket_path(), keeper.KeeperParts(load=load))
    assert capsys.readouterr().err == ""
    codes.append("expired")
    REAL_RUN_KEEPER(guard_socket_path(), keeper.KeeperParts(load=load))
    assert "not started: expired" in capsys.readouterr().err
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True, raising=False)
    codes.append("expired")
    REAL_RUN_KEEPER(guard_socket_path(), keeper.KeeperParts(load=load))
    assert "not started: expired" in capsys.readouterr().err


def test_refused_a_start_that_serves_forgets_it(harness):  # noqa: F811
    """Red when clear_refusal is missing."""
    note_refusal("no_console", "made up", log=lambda line: None)
    assert read_refusal() == "no_console"
    harness.start()
    assert harness.end() == 0
    assert read_refusal() is None and not (state_dir() / "keeper-refused").exists()


# ---- status ----------------------------------------------------------------------


class FakeClock:
    """``sleep`` moves the clock; nothing waits."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeWay:
    """A start way that records its calls in ``calls``."""

    def __init__(self, calls=None, *, wanted=False, note=("", True), on_start=None):
        self.calls = [] if calls is None else calls
        self.is_wanted, self.note, self.on_start = wanted, note, on_start

    def wanted(self):
        return self.is_wanted

    def start(self):
        self.calls.append("start")
        self.is_wanted = True  # as the protocol says: `start` wants it
        if self.on_start:
            self.on_start()

    def unwant(self):
        self.calls.append("unwant")
        self.is_wanted = False

    def job_note(self, pid):
        self.calls.append(("job_note", pid))
        return self.note


class StatusServer:
    """A Unix socket that answers every ``status`` with ``reply()``."""

    def __init__(self, reply):
        self.reply = reply
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(guard_socket_path()))
        self.sock.listen()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                assert json.loads(conn.makefile("rb").readline()) == {"op": "status"}
                conn.sendall(json.dumps(self.reply()).encode() + b"\n")

    def close(self):
        self.sock.close()


@pytest.fixture
def serve():
    made = []

    def start(reply):
        made.append(StatusServer(reply))

    yield start
    for server in made:
        server.close()


def valid_policy():
    return SimpleNamespace(expires=date.today() + timedelta(days=12))


def refuses(code):
    def load():
        raise PolicyError(code, "made up text")

    return load


def ps_says(text, returncode=0):
    return lambda pid: subprocess.CompletedProcess([], returncode, text.encode())


def parts(**changes):
    clock = changes.pop("clock", FakeClock())
    given = {"way": None, "load": valid_policy, "consoles": lambda: ["n1", "o3"], "ps": ps_says("made-up time\n"),
             "clock": clock, "sleep": clock.sleep, "out": io.StringIO()}
    return controlcmd.Parts(**{**given, **changes})


def said(made):
    return made.out.getvalue().splitlines()


def park_summary(reason=None):
    return {"parked": reason is not None, "reason": reason, "hand_step": HAND_STEPS.get(reason)}


def keeper_reply(errors=0, **n1):
    entry = {"latched": False, "latch_reason": "", "send_errors": errors, "refused": "", "park": park_summary()}
    return {"ok": True, "mode": "unattended", "policy": {"code": "", "days_left": 12, "warn": False},
            "ids": {"n1": {**entry, **n1}, "o3": {**entry, "send_errors": 0}}}


def test_status_run_the_truth_and_whose_number(serve):
    """Red when the number comes from a file or the hand step is left out."""
    reply = keeper_reply(park=park_summary("debugger_stopped"))
    reply["ids"]["o3"] |= {"latched": True, "latch_reason": "made-up reason", "refused": "disabled: made up"}
    serve(lambda: reply)
    made = parts()
    assert controlcmd.status(made) == 0
    assert said(made) == [
        "the keeper runs",
        f"keeper: process {os.getpid()}, started made-up time",
        "policy: valid, 12 days left",
        f"n1: parked: {HAND_STEPS['debugger_stopped']}",
        "o3: latched: made-up reason; refused: disabled: made up",
        "log: keeper.log in the state folder",
    ]


def test_status_a_hand_step_is_told_once(serve):
    """Red when the keeper's `parked: ...` refusal repeats the hand step."""
    step = HAND_STEPS["debugger_stopped"]
    refused = f"parked: debugger_stopped: {step}"
    serve(lambda: keeper_reply(park=park_summary("debugger_stopped"), refused=refused))
    made = parts()
    assert controlcmd.status(made) == 0
    assert said(made)[3] == f"n1: parked: {step}"


def test_status_window_is_not_the_keeper(serve):
    """Red when the window counts as a keeper."""
    serve(lambda: {"ok": True, "ids": {"n1": {"latched": False, "send_errors": 0}}})
    for wanted, code in ((False, 0), (True, 1)):
        made = parts(way=FakeWay(wanted=wanted))
        assert controlcmd.status(made) == code
        assert said(made)[:3] == ["a guard window is open", "policy: valid, 12 days left", "n1: not latched, not parked"]
        assert not any(line.startswith("keeper:") for line in said(made))


REFUSED_AT = time.mktime((2026, 3, 4, 5, 6, 0, 0, 0, -1))  # local time, made up


@pytest.mark.parametrize("wanted, kept, code, sentence", [
    (False, "expired", 0, None),
    (True, "expired", 1,
     "the last start was refused at 2026-03-04 05:06 by the policy (expired); see: 3ds-mcp policy doctor"),
    (True, "no_console", 1,
     "the last start was refused at 2026-03-04 05:06: no console to serve; pair one: 3ds-mcp pair <console-ip> <code>"),
    (True, "already_running", 1,
     "the last start was refused at 2026-03-04 05:06: another keeper or guard held the socket"),
])
def test_status_none_says_why_not(wanted, kept, code, sentence):
    """Red when `wanted` alone is read, or a refusal is told without its time."""
    note_refusal(kept, "made up", log=lambda line: None)
    os.utime(state_dir() / "keeper-refused", (REFUSED_AT, REFUSED_AT))
    write_park(console_state_dir("n1"), "debugger_stopped")
    (console_state_dir("o3")).mkdir(parents=True)
    (console_state_dir("o3") / "latch.json").write_text(json.dumps({"reason": "made-up reason"}))
    made = parts(way=FakeWay(wanted=wanted), load=refuses("absent"))
    assert controlcmd.status(made) == code
    assert said(made) == [
        f"the keeper does not run ({'wanted' if wanted else 'not wanted'})",
        "policy: absent",
        f"n1: parked: {HAND_STEPS['debugger_stopped']}",
        "o3: latched: made-up reason",
        *([sentence] if sentence else []),
        "log: keeper.log in the state folder",
    ]


NOT_ANSWERING = (
    "a keeper process is there but does not answer: it is starting, stopping, or waits for a console or a guard window"
)


@pytest.mark.parametrize("wanted, code", [(False, 0), (True, 1)])
def test_status_none_with_the_lock_held(wanted, code):
    """Red when a keeper that does not answer is said not to run."""
    fd = windowlock.take(controlcmd.keeper_lock(guard_socket_path()))
    try:
        made = parts(way=FakeWay(wanted=wanted), consoles=lambda: [])
        assert controlcmd.status(made) == code
    finally:
        windowlock.release(fd)
    assert said(made) == [NOT_ANSWERING, "policy: valid, 12 days left", "log: keeper.log in the state folder"]


def test_job_note_another_keeper_answers(serve):
    """Red when the answer of job_note is ignored."""
    serve(keeper_reply)
    way = FakeWay(wanted=True, note=("made-up job note", False))
    made = parts(way=way)
    assert controlcmd.status(made) == 1
    assert said(made)[2] == "made-up job note"
    assert way.calls == [("job_note", os.getpid())]


def test_ps_no_start_time(serve):
    """Red when the error of ps ends status."""
    serve(keeper_reply)

    def times_out(pid):
        raise subprocess.TimeoutExpired("ps", 5)

    for ps in (ps_says("", 1), times_out):
        made = parts(ps=ps)
        assert controlcmd.status(made) == 0
        assert said(made)[1] == f"keeper: process {os.getpid()}, started not known"


@pytest.mark.parametrize("first, later, hint", [(3, 4, True), (3, 3, False)])
def test_hint_macos_or_the_console(serve, first, later, hint):
    """Red when any number above 0 gives the hint."""
    clock = FakeClock()
    serve(lambda: keeper_reply(errors=later if clock.now >= 11 else first))
    made = parts(clock=clock)
    assert controlcmd.status(made) == 0
    assert (controlcmd.NETWORK_HINT in said(made)) is hint
    assert clock.now == 11


# ---- on --------------------------------------------------------------------------


def a_keeper(pid=4242, **reply):
    return controlcmd.Answer({**keeper_reply(), **reply}, pid)


def a_window():
    return controlcmd.Answer({"ok": True, "ids": {}}, 77)


def checkout(tmp_path, *, worktree=False, example=True):
    root = tmp_path / "checkout"
    (root / "docs" / "user").mkdir(parents=True)
    if worktree:
        (root / ".git").write_text("gitdir: elsewhere\n")
    else:
        (root / ".git").mkdir()
    if example:
        (root / "docs" / "user" / "unattended-policy.example.toml").write_text("")
    return root


def test_p10_on_needs_a_policy_first(tmp_path):
    """Red when the policy check is not the first: this is a worktree, with a way."""
    way = FakeWay()
    made = parts(way=way, load=refuses("absent"), root=checkout(tmp_path, worktree=True), ask=lambda sock: None)
    assert controlcmd.on(made) == 1
    assert said(made) == [
        "the policy file cannot be used (absent): made up text",
        "write a draft, then: 3ds-mcp policy check <draft>",
        "an example to copy: docs/user/unattended-policy.example.toml",
    ]
    assert way.calls == []


def test_worktree_not_from_here(tmp_path):
    """Red when the check goes."""
    way = FakeWay()
    made = parts(way=way, root=checkout(tmp_path, worktree=True), ask=lambda sock: None)
    assert controlcmd.on(made) == 1
    assert said(made) == ["run it from the main checkout"]
    assert way.calls == []


@pytest.mark.parametrize("case, sentence", [
    ("window", "close the guard window first"),
    ("window_lock", "close the guard window first"),
    ("by_hand", "a keeper that was started by hand runs: 3ds-mcp unattended off first"),
    ("stopping", f"{NOT_ANSWERING}; try again"),
    ("no_way", "nothing on this Mac can start the keeper yet: that waits for the network probe. Nothing was started."),
])
def test_on_stops_at_what_is_in_the_way(tmp_path, case, sentence):
    """Red when one case falls through to start."""
    way = None if case == "no_way" else FakeWay()
    answer = {"window": a_window(), "by_hand": a_keeper()}.get(case)
    lock = {"window_lock": windowlock.lock_path, "stopping": controlcmd.keeper_lock}.get(case)
    fd = windowlock.take(lock(guard_socket_path())) if lock else None
    made = parts(way=way, root=checkout(tmp_path), ask=lambda sock: answer)
    try:
        assert controlcmd.on(made) == 1
    finally:
        if fd is not None:
            windowlock.release(fd)
    assert said(made) == [sentence]
    assert way is None or way.calls == []


def test_on_twice_is_no_error(tmp_path):
    """Red when there is a second start."""
    way = FakeWay(wanted=True)
    made = parts(way=way, root=checkout(tmp_path), ask=lambda sock: a_keeper())
    assert controlcmd.on(made) == 0
    assert said(made) == ["already runs"]
    assert way.calls == []


def on_after(tmp_path, clock, answer_at, errors=lambda now: 0, way=None):
    """``on`` against a keeper that first answers at ``answer_at`` seconds with ``errors(now)`` failed sends."""

    def answer(sock):
        if answer_at is None or clock.now < answer_at:
            return None
        return controlcmd.Answer(keeper_reply(errors=errors(clock.now)), 4242)

    way = way or FakeWay()
    made = parts(way=way, clock=clock, root=checkout(tmp_path), ask=answer)
    return controlcmd.on(made), made, way


def test_seconds_counted_from_the_start_of_the_command(tmp_path):
    """Red when the clock starts at the answer. The policy load takes 2 of the 7 s."""
    clock = FakeClock()

    def slow_load():
        clock.sleep(2)
        return valid_policy()

    way = FakeWay()
    made = parts(way=way, clock=clock, load=slow_load, root=checkout(tmp_path),
                 ask=lambda sock: a_keeper() if clock.now >= 7 else None)
    assert controlcmd.on(made) == 0
    assert said(made) == ["running after 7 s"]
    assert way.calls == ["start"]


def test_seconds_never_an_answer(tmp_path):
    """Red when the refusal of this start is not read, or anything is signalled (os.kill raises here)."""
    note_refusal("already_running", "made up", log=lambda line: None)  # an old one: `on` forgets it first
    way = FakeWay(on_start=lambda: note_refusal("no_console", "made up", log=lambda line: None))
    clock = FakeClock()
    code, made, _ = on_after(tmp_path, clock, None, way=way)
    assert code == 1 and clock.now == 30
    at = time.strftime("%Y-%m-%d %H:%M", time.localtime((state_dir() / "keeper-refused").stat().st_mtime))
    assert said(made) == [
        f"the keeper did not answer in 30 s: the last start was refused at {at}: no console to serve; pair one: "
        "3ds-mcp pair <console-ip> <code>",
        "log: keeper.log in the state folder",
    ]


def test_seconds_no_answer_and_no_reason(tmp_path):
    """Red when a reason kept from an earlier start is still told."""
    note_refusal("expired", "made up", log=lambda line: None)
    code, made, _ = on_after(tmp_path, FakeClock(), None)
    assert code == 1
    assert said(made)[0] == "the keeper did not answer in 30 s: no reason was kept"


@pytest.mark.parametrize("errors, hint", [
    (lambda now: 1 + int(now // 10), True),  # grows to second 30
    (lambda now: 2 if now >= 12 else 1, False),  # a no that became a yes
])
def test_denied_a_no_that_may_become_a_yes(tmp_path, errors, hint):
    """Red when `on` gives up at the first error."""
    clock = FakeClock()
    code, made, way = on_after(tmp_path, clock, 1, errors)
    assert code == 0 and way.calls == ["start"]
    assert said(made) == ["running after 1 s", *([controlcmd.NETWORK_HINT] if hint else [])]
    assert clock.now == (30 if hint else 23)


# ---- off -------------------------------------------------------------------------


class OffWorld:
    """A keeper that answers as 4242 and ends ``ends_after`` s after its SIGTERM (or after ``unwant``)."""

    def __init__(self, *, ends_after=3.0, gone_after_unwant=False):
        self.calls, self.clock, self.ends_after = [], FakeClock(), ends_after
        self.gone_after_unwant, self.ends_at = gone_after_unwant, None
        self.way = FakeWay(self.calls, wanted=True)

    def ask(self, sock):
        self.calls.append("ask")
        if self.gone_after_unwant and "unwant" in self.calls:
            self.ends_at = self.ends_at if self.ends_at is not None else self.clock.now + self.ends_after
            return None
        return a_keeper()

    def kill(self, pid, signum):
        self.calls.append(("kill", pid, signum))
        self.ends_at = self.clock.now + self.ends_after

    def alive(self, pid):
        assert pid == 4242
        return self.ends_at is None or self.clock.now < self.ends_at

    def parts(self):
        def never():
            raise AssertionError("off needs no policy")

        return parts(way=self.way, load=never, clock=self.clock, ask=self.ask, kill=self.kill, alive=self.alive)


def test_off_stopped_for_good():
    """Red when the signal goes before unwant."""
    world = OffWorld()
    made = world.parts()
    assert controlcmd.off(made) == 0
    assert world.calls == ["ask", "unwant", "ask", ("kill", 4242, signal.SIGTERM)]
    assert said(made) == ["the keeper has stopped", "delete the policy file to forbid it for good"]
    assert world.clock.now == 3


def test_off_gone_no_signal_to_a_stranger():
    """Red when the old number is signalled."""
    world = OffWorld(gone_after_unwant=True)
    made = world.parts()
    assert controlcmd.off(made) == 0
    assert [call for call in world.calls if call != "ask"] == ["unwant"]
    assert world.clock.now == 3


def test_off_slow_it_does_not_end():
    """Red when off returns at once, or signals twice."""
    world = OffWorld(ends_after=1000)
    made = world.parts()
    assert controlcmd.off(made) == 1
    assert said(made) == ["the keeper has not ended after 60 s; run 3ds-mcp unattended off again"]
    assert world.calls == ["ask", "unwant", "ask", ("kill", 4242, signal.SIGTERM)]
    assert world.clock.now == 60


def test_off_nothing_runs():
    """Red when a second off is an error, or a keeper waiting behind the window is missed."""
    for _ in range(2):
        made = parts(ask=lambda sock: None)  # no way: os.kill raises here
        assert controlcmd.off(made) == 0
        assert said(made) == ["the keeper does not run", "delete the policy file to forbid it for good"]
    window = windowlock.take(windowlock.lock_path(guard_socket_path()))
    waiting = windowlock.take(controlcmd.keeper_lock(guard_socket_path()))
    try:
        made = parts(ask=lambda sock: a_window())
        assert controlcmd.off(made) == 1
    finally:
        windowlock.release(window)
        windowlock.release(waiting)
    assert said(made) == ["close the guard window, then run off again"]


def test_off_a_wanted_keeper_behind_a_window_was_asked_to_end_so_it_is_waited_for():
    """Red when `off` says it failed although taking the job away ends the keeper."""
    world = LateWorld(lambda now, question: a_window())
    world.ends_at = 3
    assert world.off() == (0, STOPPED)
    assert world.kills == [] and world.clock.now == 3


class LateWorld:
    """``keeper.lock`` is held; ``answers(now, question)`` says what is on the socket. After a SIGTERM the keeper frees the
    lock 3 s later, and its process ends ``lingers`` s after that."""

    def __init__(self, answers):
        self.answers, self.clock, self.kills, self.ends_at, self.asked = answers, FakeClock(), [], None, 0
        self.lingers = 0
        self.fd = windowlock.take(controlcmd.keeper_lock(guard_socket_path()))

    def ask(self, sock):
        self.asked += 1
        return self.answers(self.clock.now, self.asked)

    def kill(self, pid, signum):
        self.kills.append((pid, signum, self.clock.now))
        self.ends_at = self.clock.now + 3

    def sleep(self, seconds):
        self.clock.sleep(seconds)
        if self.ends_at is not None and self.clock.now >= self.ends_at:
            self.close()

    def close(self):
        if self.fd is not None:
            windowlock.release(self.fd)
            self.fd = None

    def off(self):
        made = parts(way=FakeWay(wanted=True), clock=self.clock, sleep=self.sleep, ask=self.ask, kill=self.kill,
                     alive=lambda pid: self.ends_at is None or self.clock.now < self.ends_at + self.lingers)  # fmt: skip
        try:
            return controlcmd.off(made), said(made)
        finally:
            self.close()


STOPPED = ["the keeper has stopped", "delete the policy file to forbid it for good"]


def test_off_a_keeper_that_answers_late_is_signalled_once():
    """Red when `off` asks only at the start, or does not wait for the process it signalled."""
    world = LateWorld(lambda now, question: a_keeper() if now >= 1 else None)
    world.lingers = 2  # the lock is free at second 4, the process has ended at second 6
    assert world.off() == (0, STOPPED)
    assert world.kills == [(4242, signal.SIGTERM, 1)]
    assert world.clock.now == 6


def test_off_a_late_answer_is_checked_twice_too():
    """Red when the wait signals on one answer."""
    world = LateWorld(lambda now, question: {2: a_keeper(4242), 3: a_keeper(5555)}.get(question))
    world.ends_at = 5  # it ends by itself, after both answers
    assert world.off() == (0, STOPPED)
    assert world.kills == []


def test_off_a_window_that_opens_between_ends_the_wait():
    """Red when the window between the two questions is waited out."""
    world = LateWorld(lambda now, question: a_keeper() if question == 1 else a_window())
    assert world.off() == (1, ["close the guard window, then run off again"])
    assert world.kills == [] and world.clock.now == 1


def test_off_never_an_answer_names_the_causes():
    """Red when the 60 s sentence does not say what a silent keeper may be doing."""
    world = LateWorld(lambda now, question: None)
    assert world.off() == (1, [f"the keeper has not ended after 60 s: {NOT_ANSWERING}; run 3ds-mcp unattended off again"])
    assert world.kills == [] and world.clock.now == 60


def test_the_real_socket_with_the_life_lock_held(serve):
    """Red when a held keeper.lock is read before the socket is asked: the common path of a keeper that serves."""
    serve(keeper_reply)
    fd = windowlock.take(controlcmd.keeper_lock(guard_socket_path()))
    kills = []

    def kill(pid, signum):
        kills.append((pid, signum))
        windowlock.release(fd)

    made = parts(way=FakeWay(wanted=True), ask=controlcmd.ask, kill=kill, alive=lambda pid: False)
    assert controlcmd.status(made) == 0
    assert said(made)[0] == "the keeper runs" and NOT_ANSWERING not in said(made)
    made = parts(way=FakeWay(wanted=True), ask=controlcmd.ask, kill=kill, alive=lambda pid: False)
    assert controlcmd.off(made) == 0
    assert kills == [(os.getpid(), signal.SIGTERM)] and said(made) == STOPPED


# ---- unpark ----------------------------------------------------------------------


@pytest.fixture
def pty_fds():
    master, slave = os.openpty()
    yield slave, slave
    os.close(master)
    os.close(slave)


def unpark_parts(fds, answer="y\n", before=None):
    def read_line():
        if before:
            before()
        return answer

    return parts(fds=fds, read_line=read_line)


def parked(reason="debugger_stopped", *, latch=False):
    folder = console_state_dir("n1")
    record = write_park(folder, reason)
    if latch:
        (folder / "latch.json").write_text(json.dumps({"reason": "made-up reason"}))
    return folder, record


def test_unpark_a_persons_yes(pty_fds):
    """Red when `n` clears."""
    folder, record = parked()
    made = unpark_parts(pty_fds, "n\n")
    assert controlcmd.unpark(made, "n1") == 1
    assert said(made) == [
        "n1 is parked: debugger_stopped",
        HAND_STEPS["debugger_stopped"],
        "have you done this? y/N not cleared: the answer was not y; n1 stays parked",
    ]
    assert read_park(folder) == record
    made = unpark_parts(pty_fds)
    assert controlcmd.unpark(made, "n1") == 0
    assert said(made)[-1] == "have you done this? y/N n1 is no longer parked"
    assert read_park(folder) is None
    made = unpark_parts(pty_fds)
    assert controlcmd.unpark(made, "n1") == 0
    assert said(made) == ["n1 is not parked"]


def test_unpark_latch_never(pty_fds):
    """Red when the reason is not read."""
    folder, _ = parked("latched_wait", latch=True)
    before = [(folder / name).read_bytes() for name in ("parked.json", "latch.json")]
    made = unpark_parts(pty_fds)
    assert controlcmd.unpark(made, "n1") == 1
    assert said(made)[-1] == ("this command never clears a latch and does not remove this park: "
                              "unlock it in the guard app (click \"Take over\" first if it shows that), or open 3ds-mcp guard and press c")
    assert [(folder / name).read_bytes() for name in ("parked.json", "latch.json")] == before


def test_unpark_latched_wait_with_the_latch_gone(pty_fds):
    """Red when a person is told to clear a latch that is not there."""
    folder, record = parked("latched_wait")
    made = unpark_parts(pty_fds)
    assert controlcmd.unpark(made, "n1") == 1
    assert said(made)[-1] == "there is no latch any more: the keeper removes this park itself when it runs"
    assert read_park(folder) == record


def test_unpark_recover_cap_is_not_asked_about(pty_fds):
    """Red when a person is asked to confirm a pause, and it is removed on a yes."""
    folder, record = parked("recover_cap", latch=True)
    made = unpark_parts(pty_fds)
    assert controlcmd.unpark(made, "n1") == 1
    assert said(made) == ["n1 is parked: recover_cap", HAND_STEPS["recover_cap"], "nothing to confirm"]
    assert read_park(folder) == record


def test_unpark_latch_stays_behind_another_park(pty_fds):
    """Red when the latch goes with the park, or is not spoken of."""
    folder, _ = parked(latch=True)
    latch = (folder / "latch.json").read_bytes()
    made = unpark_parts(pty_fds)
    assert controlcmd.unpark(made, "n1") == 0
    assert read_park(folder) is None and (folder / "latch.json").read_bytes() == latch
    assert said(made)[-1] == "n1 is still latched: this command never clears a latch; unlock it in the guard app (click \"Take over\" first if it shows that), or open 3ds-mcp guard and press c"


def test_unpark_tty_no_terminal(pty_fds):
    """Red when the check goes: a pipe says y."""
    folder, record = parked()
    read_end, write_end = os.pipe()
    try:
        os.write(write_end, b"y\n")
        made = unpark_parts((read_end, pty_fds[1]))
        assert controlcmd.unpark(made, "n1") == 2
    finally:
        os.close(read_end)
        os.close(write_end)
    assert said(made) == ["unpark needs a terminal: a person answers it"]
    assert read_park(folder) == record


def test_unpark_race_only_what_was_shown(pty_fds):
    """Red when `only=` is dropped."""
    folder, _ = parked()

    def replace_park():
        (folder / "parked.json").unlink()
        write_park(folder, "app_open")

    made = unpark_parts(pty_fds, before=replace_park)
    assert controlcmd.unpark(made, "n1") == 1
    assert said(made)[-1].endswith("not cleared: the park of n1 changed while you were reading; run it again")
    assert read_park(folder).reason == "app_open"


def test_unpark_folder_lock_held(pty_fds, monkeypatch):
    """Red when a held folder lock ends the command with a traceback."""
    folder, record = parked()

    def held(*args, **kwargs):
        raise OSError(errno.ETIMEDOUT, "made up")

    monkeypatch.setattr(controlcmd, "clear_park", held)
    made = unpark_parts(pty_fds)
    assert controlcmd.unpark(made, "n1") == 1
    assert said(made)[-1].endswith("not cleared: the folder of n1 is held by another process; run it again")
    assert read_park(folder) == record


def test_unpark_a_park_that_cannot_be_removed(pty_fds):
    """Red when every error is told as a held folder. ``parked.json`` is a folder here."""
    folder = console_state_dir("n1")
    (folder / "parked.json").mkdir(parents=True)
    made = unpark_parts(pty_fds)
    assert controlcmd.unpark(made, "n1") == 1
    line = said(made)[-1].removeprefix("have you done this? y/N ")
    assert re.fullmatch(r"not cleared: the park cannot be removed \(error \d+\)", line), line
    assert (folder / "parked.json").is_dir()


def test_unpark_a_key_typed_before_the_question_is_no_answer():
    """Red when what waits in the terminal is read as the answer. The person types ``n`` after the question."""
    folder, record = parked()
    master, slave = os.openpty()

    def read_line():
        os.write(master, b"n\n")
        return os.read(slave, 100).decode()

    read_end, write_end = os.pipe()
    try:
        os.write(master, b"y\n")
        made = parts(fds=(slave, slave), read_line=read_line)
        assert controlcmd.unpark(made, "n1") == 1
        controlcmd._drop_typed(read_end)  # not a terminal: left alone
    finally:
        for fd in (master, slave, read_end, write_end):
            os.close(fd)
    assert read_park(folder) == record


NOT_UNDERSTOOD = "something answers on the guard's socket that is not understood"
ODD_REPLIES = [{"ok": False, "error": "internal error: OSError"}, {"ok": True, "mode": "made-up mode"}]


def an_odd_answer(reply=ODD_REPLIES[0]):
    return controlcmd.Answer(reply, 4242)


@pytest.mark.parametrize("reply", ODD_REPLIES)
def test_status_an_odd_answer_is_no_window(reply):
    """Red when every answer that is not a keeper's is a window."""
    made = parts(ask=lambda sock: an_odd_answer(reply), consoles=lambda: ["n1"])
    assert controlcmd.status(made) == 0
    assert said(made) == [NOT_UNDERSTOOD, "policy: valid, 12 days left", "n1: not latched, not parked",
                          "log: keeper.log in the state folder"]


def test_on_an_odd_answer_is_no_window(tmp_path):
    """Red when `on` says to close a window that nobody saw, or goes on to start."""
    way = FakeWay(wanted=True)
    made = parts(way=way, root=checkout(tmp_path), ask=lambda sock: an_odd_answer())
    assert controlcmd.on(made) == 1
    assert said(made) == [NOT_UNDERSTOOD]
    assert way.calls == []


def test_off_an_odd_answer_is_no_window():
    """Red when `off` says to close a window that nobody saw."""
    world = LateWorld(lambda now, question: an_odd_answer())
    assert world.off() == (1, [f"the keeper has not ended after 60 s: {NOT_UNDERSTOOD}; run 3ds-mcp unattended off again"])
    assert world.kills == []


def test_status_a_missing_policy_is_not_known(serve):
    """Red when no `policy` in the reply reads as a valid one."""
    reply = keeper_reply()
    del reply["policy"]
    serve(lambda: reply)
    made = parts()
    assert controlcmd.status(made) == 0
    assert said(made)[2] == "policy: not known"


def test_status_a_missing_latch_is_not_known(serve):
    """Red when no `latched` in a console's entry reads as not latched."""
    reply = keeper_reply()
    del reply["ids"]["n1"]["latched"]
    serve(lambda: reply)
    made = parts()
    assert controlcmd.status(made) == 0
    assert said(made)[3:5] == ["n1: latch: not known", "o3: not latched, not parked"]


def test_steps_hand_steps_can_be_typed():
    """Red when a command named in a hand step is not in the parser."""
    found = [words.split() for text in HAND_STEPS.values()
             for words in re.findall(r"3ds-mcp((?: (?:--)?[a-z]+(?:-[a-z]+)*)+)", text)]
    assert found
    for words in found:
        cli._build_parser().parse_args(words)


# ---- the branches no row above reaches -------------------------------------------


def test_a_start_way_that_fails_says_why(tmp_path):
    """Red when a StartError ends a command with a traceback, or `off` goes on to signal after it."""

    def fails(sentence):
        def raise_it():
            raise controlcmd.StartError(sentence)

        return raise_it

    way = FakeWay(on_start=fails("made up start sentence"))
    made = parts(way=way, root=checkout(tmp_path), ask=lambda sock: None)
    assert controlcmd.on(made) == 1
    assert said(made) == ["made up start sentence"]
    way.unwant = fails("made up unwant sentence")
    made = parts(way=way, ask=lambda sock: a_keeper())  # os.kill raises here
    assert controlcmd.off(made) == 1
    assert said(made) == ["made up unwant sentence"]


def test_a_keeper_with_no_readable_number():
    """Red when a signal is sent to no number, or `off` says that it stopped."""
    made = parts(ask=lambda sock: a_keeper(None))  # os.kill raises here
    assert controlcmd.off(made) == 1
    assert said(made) == ["the keeper answers but its process number cannot be read; it was not stopped"]
    made = parts(ask=lambda sock: a_keeper(None))
    assert controlcmd.status(made) == 0
    assert said(made)[1] == "keeper: process not known"


def test_off_waits_for_a_keeper_that_does_not_answer_yet():
    """Red when a held keeper.lock with no answer counts as stopped."""
    clock = FakeClock()
    fd = windowlock.take(controlcmd.keeper_lock(guard_socket_path()))

    def sleep(seconds):
        nonlocal fd
        clock.sleep(seconds)
        if clock.now >= 2 and fd is not None:
            windowlock.release(fd)
            fd = None

    made = parts(clock=clock, sleep=sleep, ask=lambda sock: None)
    assert controlcmd.off(made) == 0
    assert clock.now == 2
    assert said(made) == ["the keeper has stopped", "delete the policy file to forbid it for good"]


def test_the_command_line_reaches_each_command(monkeypatch, capsys):
    """Red when a branch of ``main`` calls the wrong command. The loader is replaced, so nothing starts; conftest answers for launchctl."""
    monkeypatch.setattr(launchd, "ELSEWHERE", ())
    monkeypatch.delenv("CLAUDE_CODE_CHILD_SESSION", raising=False)
    monkeypatch.setattr(caller, "process_table", lambda: f"{os.getpid()} 1 /made/up/python3\n")  # who asks: a person
    monkeypatch.setattr(keeper, "installed_policy", refuses("absent"))
    monkeypatch.setattr(os, "isatty", lambda fd: False)
    for argv, code, first in (
        (["unattended", "status"], 0, "the keeper does not run (not wanted)"),
        (["unattended", "on"], 1, "the policy file cannot be used (absent): made up text"),
        (["unattended", "off"], 0, "the keeper does not run"),
        (["unpark"], 2, "unpark needs a terminal: a person answers it"),
    ):
        assert cli.main(argv) == code, argv
        assert capsys.readouterr().out.splitlines()[0] == first
    assert cli.main(["unpark", "--console", "Not An Id"]) == 2
    assert capsys.readouterr().err.startswith("3ds-mcp: a console id is")


def test_ps_is_asked_for_one_process_in_the_c_locale(monkeypatch):
    """Red when the locale, the closed stdin or the time limit goes."""
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: seen.append((argv, kw)))
    controlcmd._ps_start_time(4242)
    argv, kw = seen[0]
    assert argv == ["/bin/ps", "-o", "lstart=", "-p", "4242"]
    assert kw["env"]["LC_ALL"] == "C" and kw["stdin"] == subprocess.DEVNULL and kw["timeout"] == 5


# ---- the lines `off`, the life lock and `unpark` rest on --------------------------


def off_after(*answers):
    """``off`` against a keeper that gives ``answers`` and then is gone; returns (exit code, signals sent)."""
    left, kills = iter(answers), []
    made = parts(way=FakeWay(wanted=True), ask=lambda sock: next(left, None), kill=lambda *args: kills.append(args),
                 alive=lambda pid: False)  # fmt: skip
    return controlcmd.off(made), kills


def test_off_second_answer_from_another_number():
    """Red when the second number is not compared with the first."""
    assert off_after(a_keeper(4242), a_keeper(5555)) == (0, [])


def test_off_second_answer_from_a_window():
    """Red when the second answer is not checked to be a keeper's. The window has the same number, so only that shows it."""
    assert off_after(a_keeper(4242), controlcmd.Answer({"ok": True, "ids": {}}, 4242)) == (0, [])


def test_life_lock_held_while_the_keeper_runs(monkeypatch):
    """Red when the lock is freed before the keeper runs, or not freed after it."""
    lock, seen = controlcmd.keeper_lock(guard_socket_path()), []
    monkeypatch.setattr(keeper, "run_keeper", lambda sock: seen.append(windowlock.held(lock)) or 0)
    assert controlcmd.run_unattended(guard_socket_path()) == 0
    assert seen == [True] and not windowlock.held(lock)


def test_life_lock_two_starts_at_once(monkeypatch):
    """Red when both run. The one that runs stays until the other has returned."""
    other_returned, ran, codes = threading.Event(), [], []

    def run(sock):
        ran.append(sock)
        other_returned.wait(10)
        return 0

    def start():
        codes.append(controlcmd.run_unattended(guard_socket_path()))
        other_returned.set()

    monkeypatch.setattr(keeper, "run_keeper", run)
    threads = [threading.Thread(target=start) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sorted(codes) == [0, 3] and len(ran) == 1


def test_unpark_only_the_named_console(pty_fds, monkeypatch):
    """Red when `--console` does not reach the command: the park of the one-console id would go."""
    for ident in (cli.ONE_CONSOLE_ID, "o3"):
        write_park(console_state_dir(ident), "debugger_stopped")
    monkeypatch.setattr(controlcmd, "Parts", functools.partial(controlcmd.Parts, fds=pty_fds, read_line=lambda: "y\n"))
    assert cli.main(["unpark", "--console", "o3"]) == 0
    assert read_park(console_state_dir("o3")) is None
    assert read_park(console_state_dir(cli.ONE_CONSOLE_ID)) is not None


def test_unpark_a_pending_latch_is_spoken_of(pty_fds):
    """Red when only `latch.json` is read: a latch that could not be saved there is in `latch-pending.json`."""
    folder, _ = parked()
    (folder / "latch-pending.json").write_text(json.dumps({"reason": "made-up reason"}))
    made = unpark_parts(pty_fds)
    assert controlcmd.unpark(made, "n1") == 0
    assert said(made)[-1] == "n1 is still latched: this command never clears a latch; unlock it in the guard app (click \"Take over\" first if it shows that), or open 3ds-mcp guard and press c"
