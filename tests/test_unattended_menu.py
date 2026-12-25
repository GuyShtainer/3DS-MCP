"""The menu's words and the reader that feeds them (brief UN-SW-3; UNATTENDED-SWITCH-PLAN 5, tests 8 to 10).

No keeper starts and nothing reaches the Mac; no real waits. Ids are made up.
"""

import io
import json
import os
import time
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from tests.test_unattended_control import (  # noqa: F401 - no_way_out is a fixture
    FakeClock,
    FakeWay,
    keeper_reply,
    no_way_out,
    park_summary,
    parts,
    refuses,
)
from threeds_mcp import menubar
from threeds_mcp.config import console_state_dir, guard_socket_path, state_dir
from threeds_mcp.unattended import controlcmd, menumodel, switch, watch, windowlock
from threeds_mcp.unattended.menuline import ALIVE
from threeds_mcp.unattended.park import HAND_STEPS
from threeds_mcp.unattended.refused import note_refusal

PAUSED = "Paused until midnight. Nothing to do."


def keeper(**n1):
    return controlcmd.Answer(keeper_reply(**n1), 4242)


WINDOW = controlcmd.Answer({"ok": True, "ids": {"n1": {"latched": False, "send_errors": 0}}}, 4243)
OTHER = controlcmd.Answer({"ok": False}, 4244)

# ---- 8: the states of the table --------------------------------------------------

STATES = [  # name, facts, state, shape, first line, tick, the click's word
    ("switching", {"switching": True}, 1, "busy", "Switching.", False, "off"),
    ("off", {}, 2, "off", "Off.", False, "on"),
    ("off, window", {"answer": WINDOW}, 3, "off", "Off. A guard window is open.", False, "on"),
    ("wanted, not running", {"wanted": True, "refusal": "expired"}, 4, "needs", "Switched on, but not running.",
     True, "off"),
    ("waits for the window", {"keeper_locked": True, "answer": WINDOW}, 5, "needs",
     "On, but it waits until the guard window closes.", True, "off"),
    ("window holds its lock", {"keeper_locked": True, "window_locked": True}, 5, "needs",
     "On, but it waits until the guard window closes.", True, "off"),
    ("not answering", {"keeper_locked": True}, 6, "unknown", controlcmd.NOT_ANSWERING, True, "off"),
    ("not understood", {"answer": OTHER}, 7, "unknown", controlcmd.NOT_UNDERSTOOD, False, "on"),
    ("idle", {"answer": keeper()}, 8, "on", "On. Nothing is playing.", True, "off"),
    ("playing", {"answer": keeper(playing=True)}, 9, "on", "On. Playing on n1.", True, "off"),
    ("cannot send", {"answer": keeper(playing=True), "failing": ("n1",)}, 10, "needs",
     "On, but nothing can be sent to n1.", True, "off"),
    ("parked", {"answer": keeper(park=park_summary("debugger_stopped"))}, 11, "needs", "On, but it needs you.",
     True, "off"),
    ("rules unusable", {"answer": keeper(), "policy_code": "expired"}, 11, "needs", "On, but it needs you.",
     True, "off"),
    ("paused", {"answer": keeper(park=park_summary("recover_cap"))}, 8, "on", "On. Nothing is playing.", True, "off"),
    ("left out by the rules", {"answer": keeper(refused="not_covered: made up")}, 8, "on", "On. Nothing is playing.",
     True, "off"),
    ("refused click", {"clicked": {"on": True, "at": 0, "lines": ["close the guard window first"]}}, 2, "needs",
     "Off.", False, "on"),
]  # fmt: skip


def drawn(facts):
    return json.loads(menumodel.build(facts).dumps())


def texts(line):
    return [row["text"] for row in line["rows"]]


def click(line, text=menumodel.SWITCH_TEXT):
    (row,) = [row for row in line["rows"] if row["text"] == text]
    assert row["kind"] == "click"
    return row


def full(line, rows=None):
    """The wrapped rows back as one text."""
    return " ".join(texts(line)[:rows])


@pytest.mark.parametrize("name, facts, state, shape, first, tick, word", STATES, ids=[row[0] for row in STATES])
def test_state(name, facts, state, shape, first, tick, word):
    """Red when `wanted`, a lock or an answer is not looked at, or the order of the states changes."""
    facts = menumodel.Facts(**facts)
    line = drawn(facts)
    assert menumodel.state(facts) == state
    assert line["shape"] == shape and full(line).startswith(first)
    assert line["says"].startswith(f"3ds-mcp unattended: {first}")
    row = click(line)
    assert row["tick"] is tick
    assert row.get("run") == (None if word is None else ["unattended", word, "--by", "menu"])


def test_details_of_the_states():
    """Red when a state loses its reason, its hint or its console line, or says more than it saw."""
    note_refusal("no_console", "made up", log=lambda line: None)
    not_running = drawn(menumodel.Facts(wanted=True, refusal="expired"))
    assert "by the policy (expired)" in full(not_running)
    idle = drawn(menumodel.Facts(answer=keeper()))
    assert idle["rows"][1] == {"kind": "note", "text": menumodel.NOT_CHECKED, "tick": None}
    assert not any(text.startswith(("n1:", "o3:", "Rules file", "Last switched")) for text in texts(idle))
    failing = drawn(menumodel.Facts(answer=keeper(), failing=("n1",), failed_before=("o3",)))
    assert controlcmd.NETWORK_HINT in full(failing) and "Some sends to o3 failed earlier." in texts(failing)
    assert menumodel.NOT_CHECKED not in texts(failing)
    parked = drawn(menumodel.Facts(answer=keeper(park=park_summary("debugger_stopped"))))
    assert f"n1: parked: {HAND_STEPS['debugger_stopped']}" in full(parked)
    paused = drawn(menumodel.Facts(answer=keeper(park=park_summary("recover_cap"), refused=f"parked: {PAUSED}")))
    assert f"n1: parked: {PAUSED}" in full(paused) and "refused:" not in full(paused)
    refused = drawn(menumodel.Facts(clicked={"on": True, "at": 0, "lines": ["made up\x1b one", "two " * 30]}))
    assert texts(refused)[:2] == ["Off.", "made up? one"] and max(map(len, texts(refused))) <= 60


def test_console_lines_without_a_keeper():
    """Red when a window's entry hides the folder's park, or a fine console gets a line."""
    here = {"n1": {"latched": True, "latch_reason": "from the folder", "park": park_summary("app_open")},
            "o3": {"latched": False, "park": park_summary()}}  # fmt: skip
    alone = drawn(menumodel.Facts(here=here))
    assert f"n1: latched: from the folder; parked: {HAND_STEPS['app_open']}" in full(alone)
    assert not any(text.startswith("o3:") for text in texts(alone))
    window = drawn(menumodel.Facts(here=here, answer=WINDOW))  # the window says: not latched
    assert f"n1: parked: {HAND_STEPS['app_open']}" in full(window) and "from the folder" not in full(window)


def test_a_reply_that_does_not_hold_consoles_is_not_understood():
    """Red when a broken reply reads as "nothing is playing"."""
    broken = controlcmd.Answer({"mode": "unattended", "ids": {"n1": "made up"}}, 1)
    assert menumodel.state(menumodel.Facts(answer=broken, keeper_locked=True)) == 7


def test_the_rows_below():
    """Red when the setting, the rules file, the last switch or the old app is not said, or a broken file has a tick."""
    plain = drawn(menumodel.Facts(days_left=4))
    assert click(plain, menumodel.AGENTS_TEXT)["tick"] is True
    assert click(plain, menumodel.AGENTS_TEXT)["run"] == ["unattended", "agents", "forbid", "--by", "menu"]
    assert menumodel.ONLY_SWITCH in texts(plain) and menumodel.UPDATE_APP not in full(plain)
    assert "Rules file" not in full(plain)
    assert plain["rows"][-2:] == [{"kind": "sep", "text": "", "tick": None},
                                  {"kind": "quit", "text": menumodel.QUIT_TEXT, "tick": None}]  # fmt: skip
    at = time.mktime((2026, 3, 4, 14, 2, 0, 0, 0, -1))
    last = {"on": True, "by": "agent", "at": at, "folder": "made-up"}
    broken = drawn(menumodel.Facts(days_left=3, agents_allowed=False, agents_problem="made-up problem", last=last,
                                   app_old=True))  # fmt: skip
    assert click(broken, menumodel.AGENTS_TEXT)["tick"] is False
    assert click(broken, menumodel.AGENTS_TEXT)["run"] == ["unattended", "agents", "allow", "--by", "menu"]
    for said in ("Rules file: 3 days left.", "made-up problem", menumodel.UPDATE_APP,
                 "Last switched: on, by an agent in made-up, 2026-03-04 14:02."):  # fmt: skip
        assert said in full(broken)
    assert "Rules file cannot be used (absent)" in full(drawn(menumodel.Facts(policy_code="absent")))
    assert "Rules file: today is its last day." in texts(drawn(menumodel.Facts(days_left=0)))


# ---- 9 and 10: the reader --------------------------------------------------------


class World:
    """The reader over the fake clock: ``at[seconds]`` changes the world, the parent is gone after ``until``."""

    def __init__(self, monkeypatch, *, answer=None, load=None, way=None):
        self.answer, self.at, self.clock, self.out = answer, {}, FakeClock(), io.StringIO()
        self.lines, self.alive, self.parent = [], [], os.getppid()
        self.monkeypatch = monkeypatch
        given = {"clock": self.clock, "ask": lambda sock: self.answer, "way": way, "out": io.StringIO()}
        if load is not None:
            given["load"] = load
        self.parts = parts(**given)

    def sleep(self, seconds):
        self.note()
        self.clock.sleep(seconds)
        if self.clock.now in self.at:
            self.at[self.clock.now]()
        if self.clock.now >= self.until:
            self.monkeypatch.setattr(os, "getppid", lambda: self.parent + 1)

    def note(self):
        for text in self.out.getvalue().splitlines():
            if text == ALIVE:
                self.alive.append(self.clock.now)
            else:
                self.lines.append((self.clock.now, json.loads(text)))
        self.out.seek(0)
        self.out.truncate()

    def run(self, until, code_changed=lambda: False):
        self.until = until
        return watch.run(self.parts, out=self.out, clock=self.clock, sleep=self.sleep, parent=self.parent,
                         code_changed=code_changed)  # fmt: skip

    def shapes(self):
        return [(at, line["shape"]) for at, line in self.lines]


def reply(errors, pid=4242):
    return controlcmd.Answer(keeper_reply(errors=errors), pid)


def set_answer(world, answer):
    return lambda: setattr(world, "answer", answer)


def test_reader_failing_sends(monkeypatch):
    """Red when growing errors are ignored, or the first look counts as failing."""
    world = World(monkeypatch, answer=reply(3))
    world.at = {10.0: set_answer(world, reply(4))}
    assert world.run(40) == 0
    assert world.shapes() == [(0.0, "on"), (10.0, "needs"), (35.0, "on")]
    assert "Some sends to n1 failed earlier." in texts(world.lines[0][1])
    assert world.alive == [10.0, 20.0, 30.0]


@pytest.mark.parametrize("later", [reply(2), reply(5, pid=9)], ids=["a smaller number", "another process"])
def test_reader_another_keeper_starts_again(monkeypatch, later):
    """Red when the counts of an earlier keeper are compared with the next one's."""
    world = World(monkeypatch, answer=reply(3))
    world.at = {5.0: set_answer(world, reply(4)), 10.0: set_answer(world, later)}
    world.run(16)
    assert world.shapes() == [(0.0, "on"), (5.0, "needs"), (10.0, "on")]


def test_reader_asks_at_once_when_a_lock_or_the_wanted_keeper_changes(monkeypatch):
    """Red when an answer of before is shown beside what the files say now."""
    way = FakeWay(wanted=True)
    world = World(monkeypatch, answer=reply(0), way=way)
    held = [windowlock.take(controlcmd.keeper_lock(guard_socket_path()))]

    def stop():
        windowlock.release(held.pop())
        world.answer, way.is_wanted = None, False

    world.at = {2.0: stop}
    world.run(4)
    assert world.shapes() == [(0.0, "on"), (2.0, "off")]


def test_reader_the_three_locks(monkeypatch):
    """Red when one of the lock files is not looked at."""
    world = World(monkeypatch)
    sock = guard_socket_path()
    held = []

    def take(path):
        return lambda: held.append(windowlock.take(path))

    world.at = {1.0: take(controlcmd.keeper_lock(sock)), 2.0: take(windowlock.lock_path(sock)),
                3.0: take(state_dir() / switch.SWITCH_LOCK)}  # fmt: skip
    try:
        world.run(5)
    finally:
        for fd in held:
            windowlock.release(fd)
    assert [(at, line["rows"][0]["text"][:10]) for at, line in world.lines] == [
        (0.0, "Off."), (1.0, controlcmd.NOT_ANSWERING[:10]), (2.0, "On, but it"), (3.0, "Switching.")]  # fmt: skip


def keep_click(line="made-up refusal", at=None):
    value = {"last": None, "refused": {"on": True, "at": time.time() if at is None else at, "lines": [line]}}
    switch._replace_file(switch.LAST_FILE, value)


class Rules:
    """A rules file that is expired until ``renew``."""

    def __init__(self):
        self.good = False

    def __call__(self):
        if not self.good:
            refuses("expired")()
        return SimpleNamespace(expires=date.today() + timedelta(days=12))

    def renew(self):
        self.good = True


def test_reader_a_renewed_rules_file_takes_the_triangle_away(monkeypatch):
    """Red when a refused click stays after the facts changed, or goes before."""
    rules = Rules()
    world = World(monkeypatch, load=rules)
    world.at = {2.0: keep_click, 8.0: rules.renew}
    world.run(14)
    assert world.shapes() == [(0.0, "off"), (2.0, "needs"), (12.0, "off")]
    assert "made-up refusal" in texts(world.lines[1][1])


def test_reader_a_click_right_after_the_rules_changed_stays(monkeypatch):
    """Red when a new click is compared with a rules file read before it."""
    rules = Rules()
    rules.good = True
    world = World(monkeypatch, load=rules)

    def expire_and_click():
        rules.good = False
        keep_click()

    world.at = {2.0: expire_and_click}
    world.run(9)
    assert world.shapes() == [(0.0, "off"), (2.0, "needs")]


def test_reader_a_click_is_judged_after_the_switch_has_ended(monkeypatch):
    """Red when the look during the switch is what the later facts are compared with."""
    world = World(monkeypatch)
    held = []

    def begin():
        held.append(windowlock.take(state_dir() / switch.SWITCH_LOCK))
        keep_click()

    world.at = {1.0: begin, 3.0: lambda: windowlock.release(held.pop())}
    world.run(9)
    assert world.shapes() == [(0.0, "off"), (1.0, "busy"), (3.0, "needs")]


@pytest.mark.parametrize("age, shape", [(5, "needs"), (3600, "off")])
def test_reader_an_old_click_at_the_start(monkeypatch, age, shape):
    """Red when a reader that starts again shows a refusal of long ago as if it still held."""
    keep_click(at=time.time() - age)
    world = World(monkeypatch)
    world.run(2)
    assert world.shapes() == [(0.0, shape)]


def test_reader_the_keeper_rules_code_wins(monkeypatch):
    """Red when the keeper's own refusal of the rules file is not shown."""
    answer = reply(0)
    answer.reply["policy"] = {"code": "rules_error", "days_left": None}
    world = World(monkeypatch, answer=answer)
    world.run(2)
    assert world.shapes() == [(0.0, "needs")]


def test_reader_the_small_files(monkeypatch):
    """Red when the folder, the setting, the kept refusal or the app's source is not read."""
    note_refusal("no_console", "made up", log=lambda line: None)
    switch.set_agents(False)
    console_state_dir("o3").mkdir(parents=True)
    (console_state_dir("o3") / "latch.json").write_text(json.dumps({"reason": "made-up reason"}))
    menubar.config_file().write_text(json.dumps({"source_sha": "old"}))
    monkeypatch.setattr(menubar, "source_sha", lambda: "new")
    world = World(monkeypatch, way=FakeWay(wanted=True))
    world.run(2)
    (_, line), = world.lines
    for said in ("no console to serve", "o3: latched: made-up reason", menumodel.UPDATE_APP):
        assert said in full(line)
    assert click(line, menumodel.AGENTS_TEXT)["tick"] is False
    menubar.config_file().write_text(json.dumps({"source_sha": "new"}))
    again = World(monkeypatch)
    again.run(2)
    assert menumodel.UPDATE_APP not in full(again.lines[0][1])


def test_reader_facts_that_cannot_be_read(monkeypatch, capsys):
    """Red when one fact ends the reader, or a failed look still says how things are."""

    def fails(*args):
        raise RuntimeError("made up")

    world = World(monkeypatch, load=fails)
    monkeypatch.setattr(controlcmd, "console_here", fails)
    world.run(2)
    line = world.lines[0][1]
    assert line["shape"] == "off" and "Rules file cannot be used (rules_error)" in full(line)
    assert "n1: latch: not known" in texts(line)
    monkeypatch.undo()
    blind = World(monkeypatch)
    blind.parts = parts(clock=blind.clock, ask=fails)
    assert blind.run(3) == 0
    assert blind.shapes() == [(0.0, "unknown")] and texts(blind.lines[0][1])[0] == menumodel.NOT_KNOWN
    assert "RuntimeError" in capsys.readouterr().err


def test_reader_ends_when_the_code_changed(monkeypatch):
    """Red when the code is not looked at, or looked at more than every ten seconds."""
    seen = []
    world = World(monkeypatch)
    assert world.run(100, code_changed=lambda: seen.append(world.clock.now) or len(seen) == 2) == 0
    assert seen == [10.0, 20.0] and world.clock.now == 20.0


def test_reader_ends_on_a_closed_pipe(monkeypatch):
    """Red when a gone app leaves the reader running, or it ends with a traceback."""

    class Closed(io.StringIO):
        def write(self, text):
            raise BrokenPipeError

    world = World(monkeypatch)
    world.out = Closed()
    assert world.run(100) == 0 and world.clock.now == 0.0


def test_main_runs_on_the_parent_it_started_under(monkeypatch):
    """Red when ``main`` does not reach ``run``, or a touched source file is not a change."""
    seen = {}
    stamps = iter([1.0, 1.0, 2.0])
    monkeypatch.setattr(watch, "_code_stamp", lambda: next(stamps))
    monkeypatch.setattr(watch, "run", lambda made, **kwargs: seen.update(kwargs) or 0)
    assert watch.main() == 0
    assert seen["parent"] == os.getppid()
    assert [seen["code_changed"](), seen["code_changed"]()] == [False, True]


def test_reader_a_lock_that_cannot_be_opened_is_no_switch(monkeypatch):
    """Red when the menu says "Switching." for ever and `off` cannot be clicked."""
    (state_dir() / switch.SWITCH_LOCK).mkdir()
    world = World(monkeypatch)
    world.run(2)
    assert world.shapes() == [(0.0, "off")]


def test_reader_a_refused_setting_click_goes_with_the_setting(monkeypatch):
    """Red when "not written" stays up after the setting was changed."""
    world = World(monkeypatch)
    world.at = {2.0: keep_click, 4.0: lambda: switch.set_agents(False)}
    world.run(12)
    assert [shape for _, shape in world.shapes()] == ["off", "needs", "off"]
