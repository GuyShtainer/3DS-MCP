"""The unattended switch (brief UN-SW-1; UNATTENDED-SWITCH-PLAN 5, tests 1 to 6), with the shape of a menu line.

No keeper starts and nothing reaches the Mac: the fixture of the control tests makes every way out raise.
Ids are made up.
"""

import json
import os
import signal
import subprocess
import threading
import time

import pytest

from tests.test_unattended_control import (  # noqa: F401 - no_way_out and serve are fixtures
    FakeClock,
    FakeWay,
    keeper_reply,
    no_way_out,
    parts,
    refuses,
    said,
    serve,
)
from threeds_mcp import cli, menubar
from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.unattended import caller, controlcmd, keeper, launchd, menuline, switch, windowlock
from threeds_mcp.unattended.caller import Caller

FORBIDDEN = ("agents may not use this switch; a person allows it in the menu bar or with "
             "3ds-mcp unattended agents allow")  # fmt: skip
NO_RULES = "the policy file cannot be used (absent): made up text"
EDITOR = "/Applications/Made Up Editor.app/Contents/MacOS/Made Up Editor"
NOT_TAKEN = "the program did not take the click as this menu's; run 3ds-mcp menubar"
CALLED_OFF = "switched off while it was starting; it is not started again"
NOT_HEARD = "the keeper does not answer, so it is not known whether something plays; an agent may not switch it off"


@pytest.fixture(autouse=True)
def not_under_an_agent(monkeypatch):
    """Without this a test of a person passes or fails by who runs the tests."""
    monkeypatch.delenv("CLAUDE_CODE_CHILD_SESSION", raising=False)


def table(*above, pid=None):
    """A process table: ``pid`` (this process), then ``above`` from its direct parent upward."""
    pid = os.getpid() if pid is None else pid
    chain = ["/made/up/python3", *above]
    numbers = [pid, *range(100001, 100001 + len(above))]
    parents = [*numbers[1:], 1]
    return "".join(f"{number:>7} {parent:>7} {name}\n" for number, parent, name in zip(numbers, parents, chain))


def agent_table():
    return table("/bin/zsh", "/made/up/native-binary/claude", EDITOR)


def person_table():
    return table("/bin/zsh", EDITOR)


def menu_table():
    return table(str(menubar.app_exe()))


def asks_as(monkeypatch, text):
    monkeypatch.setattr(caller, "process_table", lambda: text)


def settings_file():
    return state_dir() / "switch-agents.json"


def keeper_answer(reply=None, pid=4242):
    return controlcmd.Answer(keeper_reply() if reply is None else reply, pid)


class World:
    """A keeper that runs after ``way.start()`` and is gone after a SIGTERM."""

    def __init__(self, root):
        self.running, self.signals = False, []
        self.way = FakeWay(on_start=self.started)
        self.root = root

    def started(self):
        self.running = self.way.is_wanted = True

    def parts(self, **changes):
        def kill(pid, number):
            self.signals.append((pid, number))
            self.running = False

        given = {"way": self.way, "root": self.root, "ask": lambda sock: keeper_answer() if self.running else None,
                 "kill": kill, "alive": lambda pid: self.running}  # fmt: skip
        return parts(**{**given, **changes})


# ---- 1: who asks -----------------------------------------------------------------


def test_who_asks_the_four_tables():
    """Red when the variable or the ancestor is not looked at, or CLAUDECODE is taken as the mark."""
    child = {"CLAUDE_CODE_CHILD_SESSION": "1"}
    assert caller.who(False, env=child, table=person_table()) is Caller.AGENT
    assert caller.who(False, env={}, table=agent_table()) is Caller.AGENT
    assert caller.who(False, env={"CLAUDECODE": "1"}, table=person_table()) is Caller.TERMINAL
    assert caller.who(True, env={}, table=menu_table()) is Caller.MENU
    assert caller.who(False, env={"CLAUDE_CODE_CHILD_SESSION": ""}, table=person_table()) is Caller.TERMINAL


def test_who_the_program_name_is_the_last_part_and_not_its_own():
    """Red when a part of the path, a longer name or the own process counts."""
    assert caller.who(False, env={}, table=table("/made/up/claude/bin/zsh", "/made/claude-helper")) is Caller.TERMINAL
    own = f"{os.getpid()} 1 /made/up/claude\n"
    assert caller.who(False, env={}, table=own) is Caller.TERMINAL


@pytest.mark.parametrize(
    "error", [OSError("made up"), subprocess.CalledProcessError(1, "ps"), subprocess.TimeoutExpired("ps", 5)]
)
def test_who_ps_fails_is_an_agent(monkeypatch, error):
    """Red when a failed ``ps`` lets the caller through as a person or as the menu."""

    def fails():
        raise error

    monkeypatch.setattr(caller, "process_table", fails)
    assert caller.who(False, env={}) is Caller.AGENT
    with pytest.raises(caller.CannotSee):
        caller.who(True, env={})


def test_who_own_process_missing_and_a_loop_of_parents():
    """Red when a table without this process makes a person, or a loop never ends."""
    assert caller.who(False, env={}, table="1 0 /sbin/launchd\n") is Caller.AGENT
    loop = f"{os.getpid()} 500 /made/python\n500 501 /bin/zsh\n501 500 /bin/zsh\n"
    assert caller.who(False, env={}, table=loop) is Caller.TERMINAL


def test_who_by_menu_from_another_parent():
    """Red when ``--by menu`` is believed for a parent that is not the installed app."""
    elsewhere = table("/made/up/3ds-mcp menu.app/Contents/MacOS/3ds-mcp-menu")
    for text in (person_table(), agent_table(), elsewhere, table("/bin/zsh", str(menubar.app_exe()))):
        with pytest.raises(caller.NotTheMenu):
            caller.who(True, env={}, table=text)


def test_who_ps_is_asked_in_one_way(monkeypatch):
    """Red when stdin, the time limit or the check of the exit code goes."""
    seen = []

    def run(argv, **kwargs):
        seen.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, b"1 0 /sbin/launchd\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert caller.process_table() == "1 0 /sbin/launchd\n"
    argv, kwargs = seen[0]
    assert argv == ["/bin/ps", "-axo", "pid=,ppid=,comm="]
    assert kwargs["stdin"] == subprocess.DEVNULL and kwargs["stdout"] == subprocess.PIPE
    assert kwargs["timeout"] == 5 and kwargs["check"] is True
    assert kwargs["env"]["LC_ALL"] == "en_US.UTF-8"  # or a path with a letter like é is mangled


# ---- 2: the setting --------------------------------------------------------------


def test_setting_no_file_allowed_and_forbidden():
    """Red when a missing file forbids, or a written setting is not read back."""
    assert switch.agents_setting() == (True, "")
    switch.set_agents(False)
    assert switch.agents_setting() == (False, "")
    assert settings_file().stat().st_mode & 0o777 == 0o600
    assert json.loads(settings_file().read_text()) == {"v": 1, "agents": "forbidden"}
    switch.set_agents(True)
    assert switch.agents_setting() == (True, "")
    assert [path.name for path in state_dir().iterdir()] == ["switch-agents.json"]  # no temporary file is left


@pytest.mark.parametrize(
    "text",
    ["{not json", "[]", '{"v":1,"agents":"maybe"}', '{"v":2,"agents":"allowed"}',
     '{"v":1,"agents":"allowed","x":"' + "y" * 5000 + '"}'],
)  # fmt: skip
def test_setting_broken_is_forbidden_and_repaired(text):
    """Red when a broken file counts as allowed."""
    settings_file().write_text(text)
    allowed, problem = switch.agents_setting()
    assert allowed is False and problem.startswith("switch-agents.json cannot be used: ")
    switch.set_agents(True)
    assert switch.agents_setting() == (True, "")


def test_setting_a_link_is_forbidden_and_replaced_itself():
    """Red when the link is followed, or the file it points at is written."""
    target = state_dir() / "made-up-target"
    target.write_text('{"v":1,"agents":"allowed"}')
    settings_file().symlink_to(target)
    assert switch.agents_setting()[0] is False
    switch.set_agents(False)
    assert not settings_file().is_symlink() and switch.agents_setting() == (False, "")
    assert target.read_text() == '{"v":1,"agents":"allowed"}'


def test_setting_of_another_owner_is_forbidden(monkeypatch):
    """Red when the owner is not looked at."""
    switch.set_agents(True)
    mine = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: mine + 1)
    assert switch.agents_setting() == (False, "switch-agents.json cannot be used: it belongs to another user")


# ---- 3: the command follows it ---------------------------------------------------


@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize("command", ["on", "off"])
@pytest.mark.parametrize("agent", [True, False])
def test_command_follows_the_setting(monkeypatch, capsys, allowed, command, agent):
    """Red when an agent passes a forbidding setting, or a person is held by it."""
    monkeypatch.setattr(launchd, "ELSEWHERE", ())  # conftest answers for launchctl
    monkeypatch.setattr(keeper, "installed_policy", refuses("absent"))
    asks_as(monkeypatch, agent_table() if agent else person_table())
    switch.set_agents(allowed)
    code = cli.main(["unattended", command])
    lines = capsys.readouterr().out.splitlines()
    if agent and not allowed:
        assert (code, lines) == (1, [FORBIDDEN])
    elif command == "on":
        assert code == 1 and lines[0] == NO_RULES and lines.count(NO_RULES) == 1
    else:
        assert code == 0 and lines[0] == "the keeper does not run"


@pytest.mark.parametrize("allowed", [True, False])
def test_setting_is_never_open_to_an_agent(monkeypatch, capsys, allowed):
    """Red when an agent can change the setting, at a terminal or by naming the menu."""
    switch.set_agents(allowed)
    before = settings_file().read_bytes()
    asks_as(monkeypatch, agent_table())
    monkeypatch.setattr(os, "isatty", lambda fd: True)
    for word in ("allow", "forbid"):
        assert cli.main(["unattended", "agents", word]) == 1
        assert cli.main(["unattended", "agents", word, "--by", "menu"]) == 2
    monkeypatch.setenv("CLAUDE_CODE_CHILD_SESSION", "1")
    asks_as(monkeypatch, person_table())
    assert cli.main(["unattended", "agents", "allow"]) == 1
    assert settings_file().read_bytes() == before
    capsys.readouterr()
    assert cli.main(["unattended", "agents"]) == 0  # reading it is open to all
    assert capsys.readouterr().out == f"agents: {'allowed' if allowed else 'forbidden'}\n"


def test_setting_a_person_needs_a_terminal_and_the_menu_none(monkeypatch, capsys):
    """Red when a pipe may change the setting, or the menu is asked for a terminal."""
    asks_as(monkeypatch, person_table())
    for closed in (0, 1):
        monkeypatch.setattr(os, "isatty", lambda fd, closed=closed: fd != closed)
        assert cli.main(["unattended", "agents", "forbid"]) == 2
    assert switch.agents_setting() == (True, "")
    monkeypatch.setattr(os, "isatty", lambda fd: True)
    assert cli.main(["unattended", "agents", "forbid"]) == 0
    assert switch.agents_setting() == (False, "")
    asks_as(monkeypatch, menu_table())
    monkeypatch.setattr(os, "isatty", lambda fd: False)
    assert cli.main(["unattended", "agents", "allow", "--by", "menu"]) == 0
    assert switch.agents_setting() == (True, "")


@pytest.mark.parametrize("command", [["on"], ["off"], ["agents", "forbid"]])
def test_command_by_menu_from_elsewhere(monkeypatch, capsys, command):
    """Red when ``--by menu`` from a shell reaches the switch."""
    asks_as(monkeypatch, person_table())
    assert cli.main(["unattended", *command, "--by", "menu"]) == 2
    assert capsys.readouterr().err == "--by menu is for the menu bar icon\n"
    assert sorted(path.name for path in state_dir().iterdir()) == ["switch-last.json", "switch-last.lock"]
    assert switch.last_switch()["refused"]["lines"] == [NOT_TAKEN]
    assert switch.last_switch()["last"] is None


def test_command_watch_and_menubar_reach_their_modules(monkeypatch):
    """Red when a branch of ``main`` is missing."""
    from threeds_mcp.menubar import build
    from threeds_mcp.unattended import watch

    monkeypatch.setattr(watch, "main", lambda: 7)
    monkeypatch.setattr(build, "main", lambda: 8)
    assert cli.main(["unattended", "watch"]) == 7
    assert cli.main(["menubar"]) == 8


# ---- 4: an agent's off in a play -------------------------------------------------


def playing_reply(actions, **o3):
    reply = keeper_reply(playing=True)
    reply["ids"]["o3"] |= o3
    reply["last_actions"] = actions
    return reply


def test_agent_off_in_a_play_is_refused():
    """Red when the play is not asked about, or a signal or `unwant` goes out."""
    reply = playing_reply(["n1: made up first", "o3: made up other", "n1: made up press"])
    way, kills = FakeWay(wanted=True), []
    made = parts(way=way, ask=lambda sock: keeper_answer(reply), kill=lambda *args: kills.append(args))
    result = switch.switch(False, Caller.AGENT, made)
    line = "something is playing, so an agent may not switch it off: n1 (last: made up press)"
    assert result == switch.Result(1, (line,), "playing")
    assert way.calls == [] and kills == []


def test_agent_off_names_every_playing_console():
    """Red when only the first is named, or a console without a kept action breaks the line."""
    reply = playing_reply(["o3: made up other"], playing=True)
    result = switch.switch(False, Caller.AGENT, parts(ask=lambda sock: keeper_answer(reply)))
    assert result.lines[0].endswith(": n1 (last: not known), o3 (last: made up other)")
    one = {"ok": True, "mode": "unattended", "ids": {"n1": {"playing": True}}, "last_actions": ["made up alone"]}
    result = switch.switch(False, Caller.AGENT, parts(ask=lambda sock: keeper_answer(one)))
    assert result.lines[0].endswith(": n1 (last: made up alone)")


@pytest.mark.parametrize("by", [Caller.MENU, Caller.TERMINAL])
def test_a_person_off_in_a_play_goes_through(by, tmp_path):
    """Red when a person is held by a play."""
    world = World(tmp_path)
    world.running = world.way.is_wanted = True
    made = world.parts(ask=lambda sock: keeper_answer(playing_reply([])) if world.running else None)
    assert switch.switch(False, by, made).code == 0
    assert world.signals == [(4242, signal.SIGTERM)]


def test_agent_off_when_idle_goes_through(tmp_path):
    """Red when an idle keeper counts as a play."""
    world = World(tmp_path)
    world.running = world.way.is_wanted = True
    assert switch.switch(False, Caller.AGENT, world.parts()).code == 0
    assert world.signals == [(4242, signal.SIGTERM)]


# ---- 5: one path -----------------------------------------------------------------


@pytest.mark.parametrize("by", [Caller.MENU, Caller.AGENT, Caller.TERMINAL])
def test_one_path_the_rules_file_is_named_first(by):
    """Red when the switch decides a refusal before `on` does."""
    fd = windowlock.take(windowlock.lock_path(guard_socket_path()))
    try:
        made = parts(load=refuses("absent"), ask=lambda sock: None)
        result = switch.switch(True, by, made)
    finally:
        windowlock.release(fd)
    assert result.code == 1 and result.why == "refused" and result.lines[0] == NO_RULES
    assert made.out.getvalue() == ""  # the switch prints into its own buffer


def test_one_path_the_lines_are_passed_on_as_they_come():
    """Red when ``tee`` gets nothing or gets the lines twice."""
    import io

    tee = io.StringIO()
    result = switch.switch(True, Caller.TERMINAL, parts(load=refuses("absent")), tee=tee)
    assert tee.getvalue().splitlines() == list(result.lines)


def test_one_path_a_second_switch_is_told_so(tmp_path):
    """Red when two switches run at once, or the lock stays taken."""
    seen = []
    second = parts(load=refuses("absent"))

    def load():
        seen.append(switch.switch(True, Caller.AGENT, second))
        raise AssertionError("made up end of the first")

    with pytest.raises(AssertionError, match="made up end"):
        switch.switch(True, Caller.TERMINAL, parts(load=load))
    assert seen == [switch.Result(1, ("a switch is already running",), "busy")]
    assert not windowlock.held(state_dir() / "switch.lock")  # freed also when `on` raises


# ---- 6: who switched last --------------------------------------------------------


def test_last_switch_nothing_yet_and_broken():
    """Red when reading raises."""
    nothing = {"last": None, "refused": None}
    assert switch.last_switch() == nothing
    for text in ("{not json", '{"last":{"on":"yes"},"refused":[1]}', "[]"):
        (state_dir() / "switch-last.json").write_text(text)
        assert switch.last_switch() == nothing


def test_last_switch_only_a_real_change_is_kept(tmp_path, monkeypatch):
    """Red when "already runs" or an off of nothing takes the name away, or a folder path is kept."""
    monkeypatch.setattr(time, "time", lambda: 1000.0)
    world = World(tmp_path)
    assert switch.switch(False, Caller.TERMINAL, world.parts()).code == 0
    assert switch.last_switch()["last"] is None  # there was nothing to stop
    assert switch.switch(True, Caller.TERMINAL, world.parts(), folder="/made/up/mine").code == 0
    first = {"on": True, "by": "terminal", "at": 1000.0, "folder": ""}
    assert switch.last_switch() == {"last": first, "refused": None}
    assert (state_dir() / "switch-last.json").stat().st_mode & 0o777 == 0o600
    again = switch.switch(True, Caller.AGENT, world.parts(), folder="/made/up/agents-folder")
    assert again.code == 0 and again.lines == ("already runs",)
    assert switch.last_switch()["last"] == first
    assert switch.switch(False, Caller.AGENT, world.parts(), folder="/made/up/agents-folder").code == 0
    assert switch.last_switch()["last"] == {"on": False, "by": "agent", "at": 1000.0, "folder": "agents-folder"}


def test_last_switch_off_of_a_wanted_keeper_that_is_not_there(tmp_path):
    """Red when only an answering keeper counts as something to stop."""
    way = FakeWay(wanted=True)
    assert switch.switch(False, Caller.MENU, parts(way=way, ask=lambda sock: None)).code == 0
    assert switch.last_switch()["last"]["by"] == "menu"


@pytest.mark.parametrize("by", [Caller.TERMINAL, Caller.AGENT])
def test_last_switch_a_refused_click_is_only_the_menus(tmp_path, by):
    """Red when another caller's refusal is kept, or an older one is not cleared by it."""
    assert switch.switch(True, by, parts(load=refuses("absent"))).code == 1
    assert switch.last_switch() == {"last": None, "refused": None}
    click = switch.switch(True, Caller.MENU, parts(load=refuses("absent")))
    kept = switch.last_switch()["refused"]
    assert kept["on"] is True and kept["lines"] == list(click.lines) and kept["at"] > 0
    assert switch.switch(True, by, parts(load=refuses("absent"))).code == 1
    assert switch.last_switch()["refused"] is None


def test_last_switch_a_long_refusal_can_be_read_back():
    """Red when the file grows past what is read."""

    def load():
        raise keeper.PolicyError("absent", "é" * 4000)

    for _ in range(2):
        switch.switch(True, Caller.MENU, parts(load=load))
    assert (state_dir() / "switch-last.json").stat().st_size <= 4096
    assert switch.last_switch()["refused"] is not None


def test_status_fields():
    """Red when a field is missing or the problem of the setting file is not told."""
    assert switch.status_fields(parts()) == {"agents": "allowed", "wanted": False, "switching": False, "last": None}
    settings_file().write_text("{broken")
    switch.switch(False, Caller.MENU, parts(way=FakeWay(wanted=True), ask=lambda sock: None))
    fields = switch.status_fields(parts(way=FakeWay(wanted=True)))
    assert fields["agents"] == "forbidden" and fields["wanted"] is True and fields["last"]["on"] is False
    assert fields["agents_problem"].startswith("switch-agents.json cannot be used")


# ---- the shape of a line ---------------------------------------------------------


def test_menu_line_shape():
    """Red when a field is renamed, ``run`` is written empty, or a line breaks in two."""
    rows = (menuline.Row("text", "made\nup"), menuline.Row("click", "Unattended mode", True, ("unattended", "off")),
            menuline.Row("click", "greyed", False), menuline.Row("sep"))  # fmt: skip
    text = menuline.Line("on", "says", rows).dumps()
    assert "\n" not in text
    assert json.loads(text) == {"v": 1, "shape": "on", "says": "says", "rows": [
        {"kind": "text", "text": "made\nup", "tick": None},
        {"kind": "click", "text": "Unattended mode", "tick": True, "run": ["unattended", "off"]},
        {"kind": "click", "text": "greyed", "tick": False},
        {"kind": "sep", "text": "", "tick": None}]}  # fmt: skip
    assert menuline.ALIVE == '{"v":1,"alive":true}'


@pytest.mark.parametrize(
    "line",
    [menuline.Line("odd", "", ()), menuline.Line("on", "", (menuline.Row("odd"),)),
     menuline.Line("on", "", (menuline.Row("text", run=("x",)),))],
)  # fmt: skip
def test_menu_line_refuses(line):
    """Red when an unknown shape or kind, or ``run`` on no click, is written."""
    with pytest.raises(ValueError):
        line.dumps()


def test_menu_wrap():
    """Red when a word is cut."""
    assert menuline.wrap("aaa bbb ccc", 7) == ["aaa bbb", "ccc"]
    assert menuline.wrap("x" * 70) == ["x" * 70]
    assert menuline.wrap("") == []


def test_menubar_places():
    """Red when a path is fixed at import or the digest of a missing source raises."""
    assert menubar.app_exe() == menubar.app_dir() / "Contents" / "MacOS" / "3ds-mcp-menu"
    assert menubar.app_dir().name == "3ds-mcp menu.app" and menubar.app_dir().parent.name == "Applications"
    assert str(menubar.app_dir()).startswith(os.environ["HOME"])
    assert menubar.config_file() == state_dir() / "menubar.json"
    assert menubar.source_file().name == "Menu.swift" and menubar.APP_ID == "org.threeds-mcp.menu"


def test_menubar_source_digest(monkeypatch, tmp_path):
    """Red when the digest is not of the file, or a missing file raises."""
    source = tmp_path / "Menu.swift"
    monkeypatch.setattr(menubar, "source_file", lambda: source)
    assert menubar.source_sha() is None
    source.write_bytes(b"abc")
    assert menubar.source_sha() == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


# ---- off is always possible ------------------------------------------------------


class Slow:
    """An `on` whose keeper does not answer. ``during`` runs once, at the first wait of the `on`."""

    def __init__(self, root, during=lambda: None, way=None):
        self.clock, self.during, self.said = FakeClock(), during, []
        self.way = FakeWay() if way is None else way
        self.root = root

    def sleep(self, seconds):
        self.clock.sleep(seconds)
        during, self.during = self.during, lambda: None
        during()

    def parts(self, **changes):
        given = {"way": self.way, "root": self.root, "ask": lambda sock: None, "clock": self.clock,
                 "sleep": self.sleep}  # fmt: skip
        return parts(**{**given, **changes})


def off_by(by, slow, results):
    return lambda: results.append(switch.switch(False, by, parts(way=slow.way, ask=lambda sock: None)))


@pytest.mark.parametrize("by", [Caller.MENU, Caller.TERMINAL])
def test_a_person_off_ends_a_running_on(tmp_path, by):
    """Red when a person's `off` is refused as busy, or the `on` waits on after it."""
    offs: list = []
    slow = Slow(tmp_path)
    slow.during = off_by(by, slow, offs)
    result = switch.switch(True, Caller.AGENT, slow.parts())
    assert offs[0].code == 0 and offs[0].lines[0] == "the keeper does not run"
    assert result == switch.Result(1, (CALLED_OFF,), "refused")
    assert slow.way.calls == ["start", "unwant"] and not slow.way.is_wanted and slow.clock.now < 1
    assert switch.last_switch()["last"]["by"] == by.value and switch.last_switch()["last"]["on"] is False


def test_an_agent_off_waits_behind_a_running_on(tmp_path):
    """Red when an agent's `off` goes past the lock."""
    offs: list = []
    slow = Slow(tmp_path)
    slow.during = off_by(Caller.AGENT, slow, offs)
    switch.switch(True, Caller.TERMINAL, slow.parts())
    assert offs == [switch.Result(1, (switch.BUSY,), "busy")]
    assert slow.way.calls == ["start"] and slow.way.is_wanted
    assert not (state_dir() / "switch-off.json").exists()


def test_a_person_off_before_start_is_not_forgotten(tmp_path):
    """Red when `on` starts the keeper although a person has switched off since it began, while nothing was wanted."""
    offs: list = []
    slow = Slow(tmp_path)

    def load():
        off_by(Caller.MENU, slow, offs)()

    result = switch.switch(True, Caller.AGENT, slow.parts(load=load))
    assert offs[0].code == 0 and result.lines == (CALLED_OFF,)
    assert slow.way.calls == ["unwant"]


def test_a_wanted_keeper_unwanted_before_start_is_not_started(tmp_path):
    """Red when `wanted` is not looked at once more right before `start`."""
    slow = Slow(tmp_path, way=FakeWay(wanted=True))

    def load():
        slow.way.is_wanted = False  # by something that is not the switch

    result = switch.switch(True, Caller.TERMINAL, slow.parts(load=load))
    assert result.lines == (CALLED_OFF,) and slow.way.calls == []


def test_a_person_off_that_start_overtakes_is_done_again(tmp_path):
    """Red when an `off` between the last look and `start` leaves the keeper wanted."""
    offs: list = []

    class Late(FakeWay):
        def start(self):
            off_by(Caller.MENU, slow, offs)()
            super().start()

    slow = Slow(tmp_path, way=Late())
    result = switch.switch(True, Caller.AGENT, slow.parts())
    assert result.code == 1 and result.lines[-1] == CALLED_OFF
    assert slow.way.calls == ["unwant", "start", "unwant"] and not slow.way.is_wanted


def test_a_running_on_ends_when_the_keeper_is_unwanted(tmp_path):
    """Red when only a person's note ends the wait, and not `wanted` turned False."""
    slow = Slow(tmp_path)
    slow.during = slow.way.unwant
    result = switch.switch(True, Caller.TERMINAL, slow.parts())
    assert result.lines == (CALLED_OFF,) and slow.way.calls == ["start", "unwant"] and slow.clock.now < 1


def test_a_running_on_ends_while_it_watches_the_sends(tmp_path):
    """Red when the watch of failed sends goes on after the `off`."""
    reply = keeper_reply()
    reply["ids"]["n1"]["send_errors"] = 1
    slow = Slow(tmp_path)
    slow.during = slow.way.unwant
    result = switch.switch(True, Caller.TERMINAL, slow.parts(
        ask=lambda sock: keeper_answer(reply) if slow.way.calls else None))
    assert result.code == 1 and result.lines[-1] == CALLED_OFF and slow.clock.now < 1


def test_an_agent_forbidden_during_its_on_does_not_start(tmp_path):
    """Red when the setting is not read once more right before `start`."""
    way = FakeWay()
    made = parts(way=way, root=tmp_path, ask=lambda sock: None, load=lambda: switch.set_agents(False))
    assert switch.switch(True, Caller.AGENT, made) == switch.Result(1, (FORBIDDEN,), "forbidden")
    assert way.calls == []


@pytest.mark.parametrize(("on", "by", "code"), [(False, Caller.MENU, 0), (False, Caller.TERMINAL, 0),
                                                (False, Caller.AGENT, 1), (True, Caller.MENU, 1)])  # fmt: skip
def test_a_lock_that_cannot_be_opened_never_holds_a_person_off(on, by, code):
    """Red when a person's `off` needs `switch.lock`, or an `on` or an agent goes on without it."""
    (state_dir() / "switch.lock").mkdir()
    way = FakeWay(wanted=True)
    result = switch.switch(on, by, parts(way=way, ask=lambda sock: None))
    assert result.code == code and way.is_wanted is bool(code)
    if code:
        assert result.why == "refused" and result.lines[0].startswith("switch.lock cannot be taken (error ")
        kept = switch.last_switch()["refused"]
        assert (kept["lines"] == list(result.lines)) if by is Caller.MENU else (kept is None)
    assert switch.status_fields(parts())["switching"] is False  # nothing is switching


def test_status_says_that_a_switch_runs():
    """Red when "look at n3ds_status" shows nothing of it."""
    fd = windowlock.take(state_dir() / switch.SWITCH_LOCK)
    try:
        assert switch.status_fields(parts())["switching"] is True
    finally:
        windowlock.release(fd)


# ---- an agent never stops a play -------------------------------------------------


def keeper_lock_fd():
    return windowlock.take(controlcmd.keeper_lock(guard_socket_path()))


def answers(*first, then):
    left = list(first)
    return lambda sock: left.pop(0) if left else then


def test_agent_off_of_a_keeper_that_does_not_answer_is_refused():
    """Red when no answer counts as "plays nothing"."""
    way, kills = FakeWay(wanted=True), []
    made = parts(way=way, ask=answers(None, then=keeper_answer(playing_reply([]))),
                 kill=lambda *args: kills.append(args))  # fmt: skip
    fd = keeper_lock_fd()
    try:
        result = switch.switch(False, Caller.AGENT, made)
    finally:
        windowlock.release(fd)
    assert result == switch.Result(1, (NOT_HEARD,), "playing")
    assert way.calls == [] and kills == []


@pytest.mark.parametrize(("idle", "calls"), [(2, []), (3, ["unwant", "start"])])
def test_agent_off_is_checked_on_the_answer_it_goes_by(idle, calls):
    """Red when a play that begins after the first look is stopped: at the answer before `unwant` (the third), or at the
    one the signal would go out on (the fourth)."""
    way, kills = FakeWay(wanted=True), []
    made = parts(way=way, ask=answers(*[keeper_answer()] * idle, then=keeper_answer(playing_reply([]))),
                 kill=lambda *args: kills.append(args))  # fmt: skip
    result = switch.switch(False, Caller.AGENT, made)
    assert result.code == 1 and result.why == "playing" and result.lines[0].startswith("something is playing")
    assert way.calls == calls and kills == [] and way.is_wanted


@pytest.mark.parametrize(("wanted", "person_off"), [(False, False), (True, True)])
def test_a_refused_agent_off_wants_nothing_that_is_not_wanted(wanted, person_off):
    """Red when the refusal wants a keeper that nobody wanted, or one that a person switched off meanwhile."""
    way, kills = FakeWay(wanted=wanted), []
    looks = iter([keeper_answer()] * 3)

    def ask(sock):
        answer = next(looks, None)
        if answer is not None:
            return answer
        if person_off:
            switch._note_off()
        return keeper_answer(playing_reply([]))

    result = switch.switch(False, Caller.AGENT, parts(way=way, ask=ask, kill=lambda *args: kills.append(args)))
    assert result.code == 1 and way.calls == ["unwant"] and not way.is_wanted and kills == []


def test_two_writers_of_the_last_click_keep_both(monkeypatch):
    """Red when an `off` and an `on` that write `switch-last.json` at once lose one of the two clicks."""
    real, first_read, second_done = switch.last_switch, threading.Event(), threading.Event()

    def slow():
        before = real()
        if threading.current_thread().name == "first":
            first_read.set()
            second_done.wait(0.2)  # without the lock the second one is done by now
        return before

    monkeypatch.setattr(switch, "last_switch", slow)
    now = time.time()
    first = threading.Thread(target=switch._keep, args=(True, Caller.MENU, "", True, 0, (), now), name="first")
    first.start()
    assert first_read.wait(2)
    switch.keep_refused(False, "made up")
    second_done.set()
    first.join(2)
    kept = real()
    assert kept["last"]["on"] is True and kept["refused"]["lines"] == ["made up"]


# ---- no click is lost in silence -------------------------------------------------


@pytest.mark.parametrize("command", [["on"], ["off"], ["agents", "forbid"]])
def test_a_click_when_who_asks_cannot_be_seen(monkeypatch, capsys, command):
    """Red when a failed ``ps`` makes the owner's click an agent's, or nobody is told."""

    def fails():
        raise subprocess.TimeoutExpired("ps", 5)

    monkeypatch.setattr(caller, "process_table", fails)
    assert cli.main(["unattended", *command, "--by", "menu"]) == 1
    line = "could not see who asks; click again"
    assert capsys.readouterr().out == line + "\n"
    assert switch.last_switch()["refused"]["lines"] == [line] and switch.last_switch()["last"] is None
    assert sorted(path.name for path in state_dir().iterdir()) == ["switch-last.json", "switch-last.lock"]


def test_a_setting_click_that_cannot_be_written_is_kept(monkeypatch, capsys):
    """Red when the failure is only printed."""

    def full(allowed):
        raise OSError(28, "made up")

    monkeypatch.setattr(switch, "set_agents", full)
    asks_as(monkeypatch, menu_table())
    assert cli.main(["unattended", "agents", "forbid", "--by", "menu"]) == 1
    assert switch.last_switch()["refused"]["lines"] == ["the setting could not be written (error 28)"]


@pytest.mark.parametrize(("table_of", "by", "kept"), [(menu_table, ["--by", "menu"], True), (person_table, [], False)])
def test_a_switch_that_raises_is_told_to_the_menu(monkeypatch, table_of, by, kept):
    """Red when the icon's click ends in a traceback that nobody reads."""

    def broken(*args, **kwargs):
        raise RuntimeError("made up")

    monkeypatch.setattr(switch, "switch", broken)
    asks_as(monkeypatch, table_of())
    with pytest.raises(RuntimeError):
        cli.main(["unattended", "off", *by])
    refused = switch.last_switch()["refused"]
    assert (refused["lines"] == ["the switch failed (RuntimeError)"]) if kept else (refused is None)


def test_a_switch_does_not_clear_a_click_refused_while_it_ran():
    """Red when an older `on` that ends takes away what a later click was told."""

    def load():
        switch.keep_refused(False, "made up: refused meanwhile")
        raise keeper.PolicyError("absent", "made up text")

    assert switch.switch(True, Caller.AGENT, parts(load=load)).code == 1
    assert switch.last_switch()["refused"]["lines"] == ["made up: refused meanwhile"]


@pytest.mark.parametrize("command", ["on", "off"])
def test_a_removed_working_folder(monkeypatch, capsys, tmp_path, command):
    """Red when a switch ends in a traceback because its terminal's folder is gone."""
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    monkeypatch.setattr(keeper, "installed_policy", refuses("absent"))
    asks_as(monkeypatch, person_table())
    monkeypatch.setattr(launchd, "ELSEWHERE", ())  # conftest answers for launchctl
    assert cli.main(["unattended", command]) == (1 if command == "on" else 0)
    assert switch.folder_here() == ""


def test_who_by_menu_through_a_link(monkeypatch, tmp_path):
    """Red when only one side has its links followed: ``ps`` shows the real path of the app."""
    real = tmp_path / "real é"
    real.mkdir()
    (tmp_path / "linked").symlink_to(real)
    monkeypatch.setenv("HOME", str(tmp_path / "linked"))
    shown = str(menubar.app_exe()).replace(str(tmp_path / "linked"), os.path.realpath(real))
    assert shown != str(menubar.app_exe())
    assert caller.who(True, env={}, table=table(shown)) is Caller.MENU
    assert caller.who(True, env={}, table=table(str(menubar.app_exe()))) is Caller.MENU
    with pytest.raises(caller.NotTheMenu):
        caller.who(True, env={}, table=table("3ds-mcp-menu"))


# ---- what is kept of a switch that did not end well ------------------------------


def test_last_switch_an_on_that_gave_up_is_kept(tmp_path):
    """Red when the keeper is left wanted and the older name stays."""
    slow = Slow(tmp_path)
    assert switch.switch(True, Caller.AGENT, slow.parts(), folder="/made/up/mine").code == 1
    assert slow.way.is_wanted
    last = switch.last_switch()["last"]
    assert (last["on"], last["by"], last["folder"]) == (True, "agent", "mine")


def test_last_switch_an_off_that_unwanted_and_failed_is_kept():
    """Red when only an `off` that ended well is recorded."""
    way, clock = FakeWay(wanted=True), FakeClock()
    made = parts(way=way, ask=lambda sock: keeper_answer(), kill=lambda *args: None, alive=lambda pid: True,
                 clock=clock, sleep=clock.sleep)  # fmt: skip
    assert switch.switch(False, Caller.TERMINAL, made).code == 1
    assert not way.is_wanted and switch.last_switch()["last"]["on"] is False


def test_last_switch_off_of_a_silent_keeper_that_is_not_wanted():
    """Red when a held ``keeper.lock`` does not count as something to stop."""
    fds = [keeper_lock_fd()]
    clock = FakeClock()

    def sleep(seconds):
        clock.sleep(seconds)
        while fds:
            windowlock.release(fds.pop())

    made = parts(way=FakeWay(), ask=lambda sock: None, clock=clock, sleep=sleep)
    assert switch.switch(False, Caller.MENU, made).code == 0
    assert switch.last_switch()["last"]["on"] is False


def test_the_guard_app_counts_as_a_person_and_its_refusals_are_kept(tmp_path):
    """Red when the app's click is taken as an agent's: refused under the setting, or its refusal dropped."""
    switch.set_agents(False)
    refused = switch.switch(True, Caller.APP, parts(load=refuses("absent")))
    assert refused.why == "refused" and switch.last_switch()["refused"]["lines"] == list(refused.lines)
    way = FakeWay(wanted=True)
    assert switch.switch(False, Caller.APP, parts(way=way, ask=lambda sock: None)).code == 0
    assert switch.last_switch()["last"] == {"on": False, "by": "app", "at": switch.last_switch()["last"]["at"], "folder": ""}
