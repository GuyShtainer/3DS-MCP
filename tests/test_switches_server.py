"""The guard app's switches as the server obeys them (docs/rosalina-mcp/TOGGLES-PLAN.md, test rows 2 3 5 6 7 8 9 12).

Rows 1 and 2 (the table, the levels) are in ``test_positions.py``. The gate here is the real one (``Bench`` of
``test_unattended_switches.py``); other chats are real processes.
"""

from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from tests.fakes.guard import FakeGuard
from tests.test_gate_run_step import tag
from tests.test_seats import chats  # noqa: F401 - fixture: other chats as real processes
from threeds_mcp.server.deadlines import ToolBudget
from tests.test_unattended_installs import policy_of
from tests.test_unattended_switches import Bench, bench, policy
from threeds_mcp.config import state_dir
from threeds_mcp.guardapp import page
from threeds_mcp.input.tools import play_budget
from threeds_mcp.server import app, askwords, switches, wiring
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ToolResult, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.install import scan
from threeds_mcp.unattended import installs, seats
from threeds_mcp.unattended import positions as pos
from threeds_mcp.unattended.toolswitch import landing_path
from tests.server_helpers import PRESS

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _no_seat_left():
    yield
    seats.leave()


def put(**levels: str) -> None:
    """A positions file with every switch On but those named, and no end."""
    others = {key: value for key, value in levels.items() if key in pos.SWITCHES}
    fields = {key: value for key, value in levels.items() if key not in pos.SWITCHES}
    pos.save(dataclasses.replace(pos.Positions(), levels={**dict.fromkeys(pos.SWITCHES, pos.ON), **others}, **fields))


def answer(**changes: object) -> None:
    pos.save(dataclasses.replace(pos.load(), **changes))


def yes() -> str:
    """Guy says Yes to the one question that waits."""
    (ask,) = pos.asks()
    answer(yes={ask["nonce"]: time.time() + 3600})
    return ask["call"]


def add(b: Bench, name: str, body: object, kind: Kind = Kind.CONSOLE, budget: object = None) -> None:
    b.h.registry.add(ToolSpec(name, body, kind, f"test {name}", budget or play_budget([100])))
    b.h.mcp = b.h.registry.build_mcp()


def extended(extra: dict[str, tuple[object, Kind]], **kw: object) -> Bench:
    b = bench(**kw)
    for name, (body, kind) in extra.items():
        b.h.registry.add(ToolSpec(name, body, kind, f"test {name}", play_budget([100])))
    b.h.mcp = b.h.registry.build_mcp()
    return b


def noted(ran: list[str], name: str):
    async def body(session: GateSession) -> ToolResult:
        ran.append(name)
        return ok("ran")

    return body


def console_of(ran: list[str], *names: str) -> dict[str, tuple[object, Kind]]:
    return {name: (noted(ran, name), Kind.CONSOLE) for name in names}


# ---- the file (row 2) -----------------------------------------------------------


async def test_a_file_that_cannot_be_read_or_is_not_set_refuses_under_full_control():
    """Red when a broken file, or a missing one under full control, lets a call run."""
    b = bench(value=dataclasses.replace(policy(), full_control=True))
    reply = await b.text("n3ds_screenshot")
    assert reply.startswith("REFUSED switches_unset") and "not set yet" in reply, reply
    (state_dir() / pos.POSITIONS_FILE).write_text("{")
    reply = await b.text("n3ds_screenshot")
    assert reply.startswith("REFUSED switches_unset") and "cannot be read" in reply, reply
    assert b.untouched()


# ---- Off (row 3) ----------------------------------------------------------------


async def test_off_refuses_a_console_a_safety_a_local_tool_and_a_recipe_step():
    """Red when one of the three ways to a tool skips the switches."""
    ran: list[str] = []

    async def camera(session: GateSession) -> ToolResult:
        ran.append("camera")
        return ok("ran")

    async def picture() -> ToolResult:
        ran.append("picture")
        return ok("ran")

    step = ToolSpec("n3ds_camera_frame", camera, Kind.SAFETY, "test camera", play_budget([100]))

    async def recipe(session: GateSession) -> ToolResult:
        done = await session._gate.run_step(session, step, {}, tag=tag())  # noqa: SLF001 - as the recipe runner does
        return ok(f"step: {done.result.cls.name} {done.result.reason.value if done.result.reason else ''}")

    put(look=pos.OFF, room=pos.OFF, install=pos.OFF)
    b = extended({"n3ds_show_picture": (picture, Kind.LOCAL), "n3ds_recipe_end": (recipe, Kind.CONSOLE),
                  **console_of(ran, "n3ds_reset_to")}, guard=FakeGuard())
    b.h.registry.add(step)
    b.h.mcp = b.h.registry.build_mcp()
    for tool, label in (("n3ds_screenshot", pos.SWITCHES["look"].label), ("n3ds_camera_frame", pos.SWITCHES["room"].label),
                        ("n3ds_show_picture", pos.SWITCHES["room"].label), ("n3ds_reset_to", pos.SWITCHES["install"].label)):
        reply = await b.text(tool)
        assert reply.startswith("REFUSED switched_off") and label in reply, reply
    reply = await b.text("n3ds_recipe_end")
    assert "step: REFUSED switched_off" in reply, reply
    assert ran == [] and b.untouched()


# ---- between two plays (row 5) --------------------------------------------------


def two_plays(between) -> object:
    async def body(session: GateSession) -> ToolResult:
        first = await session.play(PRESS)
        between()
        second = await session.play(PRESS)
        return ok("pressed") if first.ok and second.ok else failed(Reason.PLAY_FAILED, second.error)

    return body


async def test_off_between_two_plays_latches():
    """Red when a play does not look at the switch again."""
    put()
    b = extended({"n3ds_sequence": (two_plays(lambda: put(press=pos.OFF)), Kind.CONSOLE)}, guard=FakeGuard())
    reply = await b.text("n3ds_sequence")
    assert "UNKNOWN switched_off" in reply and len(b.h.rig.guard.plays) == 1, reply
    assert b.h.rig.guard.latch_calls or b.h.rig.guard.pending


async def test_the_time_ending_between_two_plays_lets_the_call_finish_and_refuses_the_next():
    """Red when the time is judged at each play."""
    put(until=time.time() + 3600)
    b = extended({"n3ds_sequence": (two_plays(lambda: put(until=time.time() - 1)), Kind.CONSOLE)})
    reply = await b.text("n3ds_sequence")
    assert reply.startswith("OK") and len(b.h.rig.guard.plays) == 2 and not b.h.rig.guard.latch_calls, reply
    reply = await b.text("n3ds_sequence")
    assert reply.startswith("REFUSED time_over") and len(b.h.rig.guard.plays) == 2, reply


# ---- Ask me (row 6) -------------------------------------------------------------


async def test_a_yes_runs_the_call_once_and_a_refusal_with_nothing_sent_gives_it_back():
    """Red when the yes is spent by a refused call, or runs two."""
    put(press=pos.ASK)
    b = bench()
    reply = await b.text("n3ds_press")
    assert reply.startswith("REFUSED asked") and "Guy sees a card" in reply and b.untouched(), reply
    yes()
    b.h.gate.oneway.before_play.side_effect = Refused(Reason.POLICY_REFUSED, "look first")
    reply = await b.text("n3ds_press")
    assert reply.startswith("REFUSED policy_refused") and not b.h.rig.guard.plays, reply
    b.h.gate.oneway.before_play.side_effect = None
    assert (await b.text("n3ds_press")).startswith("OK")
    assert (await b.text("n3ds_press")).startswith("REFUSED asked")
    assert len(b.h.rig.guard.plays) == 1 and len(pos.asks()) == 1


async def test_a_no_answers_and_a_grant_runs():
    put(press=pos.ASK)
    b = bench()
    await b.text("n3ds_press")
    (ask,) = pos.asks()
    answer(no={ask["call"]: time.time()})
    reply = await b.text("n3ds_press")
    assert reply.startswith("REFUSED asked") and "said no" in reply, reply
    answer(grants=({"chat": seats.chat_id(), "key": "press", "console": "n1", "until": time.time() + 3600},), no={})
    assert (await b.text("n3ds_press")).startswith("OK")


async def test_a_changed_file_is_another_call(tmp_path):
    """Red when the sent file's content is not part of the call."""
    put(change=pos.ASK)
    sent = tmp_path / "a.bin"
    sent.write_bytes(b"one")

    async def n3ds_put(session: GateSession, local: str, path: str) -> ToolResult:
        return ok("ran")

    b = extended({"n3ds_put": (n3ds_put, Kind.CONSOLE)}, guard=FakeGuard())
    arguments = {"local": str(sent), "path": "sdmc:/a.bin"}
    assert (await b.text("n3ds_put", **arguments)).startswith("REFUSED asked")
    yes()
    sent.write_bytes(b"two")
    assert (await b.text("n3ds_put", **arguments)).startswith("REFUSED asked")


# ---- time (row 7) ---------------------------------------------------------------


async def test_outside_the_hours_acting_tools_are_refused_and_free_ones_run():
    """Red when the hours are not looked at, or a free tool is."""
    now = time.localtime()
    minute = now.tm_hour * 60 + now.tm_min
    hhmm = lambda value: f"{value % 1440 // 60:02d}:{value % 60:02d}"  # noqa: E731
    ran: list[str] = []
    b = extended(console_of(ran, "n3ds_catch_end"))
    put(daily=(hhmm(minute - 120), hhmm(minute + 120)))
    assert (await b.text("n3ds_screenshot")).startswith("OK")
    put(daily=(hhmm(minute + 60), hhmm(minute + 120)))
    reply = await b.text("n3ds_screenshot")
    assert reply.startswith("REFUSED time_over") and "Closed until" in reply, reply
    assert (await b.text("n3ds_catch_end")).startswith("OK") and ran == ["n3ds_catch_end"]


async def test_a_call_too_long_for_the_rest_of_the_time_is_refused():
    put(until=time.time() + 60)
    ran: list[str] = []
    b = bench()
    add(b, "n3ds_wait_for", noted(ran, "long"), budget=ToolBudget.of(3600.0))
    reply = await b.text("n3ds_wait_for")
    assert reply.startswith("REFUSED time_over") and "can take 60 minutes" in reply and not ran, reply


async def test_a_window_has_no_time():
    put(until=time.time() - 60)
    assert (await bench(FakeGuard()).text("n3ds_screenshot")).startswith("OK")


# ---- chats (rows 8 and 9) -------------------------------------------------------


async def test_a_chat_over_a_lowered_limit_is_refused(chats):  # noqa: F811
    """Red when the number of chats is not looked at."""
    first, second = chats(), chats()
    put(chats=2)
    assert first.do("take", 2) == "ok" and second.do("take", 2) == "ok"
    put(chats=1)
    b = bench()
    reply = await b.text("n3ds_screenshot")
    assert reply.startswith("REFUSED chat_limit") and "Only 1 chat" in reply and b.untouched(), reply


async def test_an_ended_chat_finishes_its_copy_then_lets_go_and_frees_its_place():
    """Red when End leaves the console held, or takes it from a running copy."""
    put()
    b = bench()
    assert (await b.text("n3ds_screenshot")).startswith("OK") and b.h.gate.lock.held
    answer(ended=(seats.chat_id(),))
    b.h.gate.set_job_probe(lambda: "job-1")
    await app.idle_release_tick(b.h.gate)
    assert b.h.gate.lock.held and seats.seats()[0]["open"] == "a folder copy"
    b.h.gate.set_job_probe(lambda: None)
    await app.idle_release_tick(b.h.gate)
    assert not b.h.gate.lock.held and seats.seats() == []
    reply = await b.text("n3ds_screenshot")
    assert reply.startswith("REFUSED chat_ended") and not b.h.gate.lock.held and seats.seats() == [], reply


async def test_a_waiting_chat_gets_the_console_after_two_idle_minutes_and_nothing_open(chats):  # noqa: F811
    """Red when the holder lets go at once, or while a run is open, or never."""
    put()
    b = bench()
    assert (await b.text("n3ds_screenshot")).startswith("OK")
    other = chats()
    assert other.do("take", 0) == "ok" and other.do("wait_mark", "n1") == "ok"
    await app.idle_release_tick(b.h.gate)
    assert b.h.gate.lock.held
    clock = b.h.gate.lock._clock  # noqa: SLF001
    b.h.gate.lock._clock = lambda: clock() + app.TURN_IDLE_S + 1  # noqa: SLF001
    b.h.gate.recipe_probe = lambda: True
    await app.idle_release_tick(b.h.gate)
    assert b.h.gate.lock.held
    b.h.gate.recipe_probe = lambda: False
    await app.idle_release_tick(b.h.gate)
    assert not b.h.gate.lock.held
    reply = await b.text("n3ds_screenshot")  # it took the free console back while the other still waits
    assert reply.startswith("REFUSED lock_held") and "Another chat" in reply and not b.h.gate.lock.held, reply


HOLDER = """
import sys
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.unattended import seats
import anyio
from pathlib import Path
lock = MachineLock(Path(sys.argv[1]))
assert lock.acquire() is None
anyio.run(seats.take, 0)
print("held", flush=True)
sys.stdin.read()
"""


async def test_a_chat_that_finds_the_console_taken_waits_and_hears_it_is_next():
    put()
    b = bench()
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(b.h.gate.directory)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)  # fmt: skip
    try:
        assert holder.stdout.readline().strip() == "held"
        reply = await b.text("n3ds_screenshot")
        assert reply.startswith("REFUSED lock_held") and "You are next. Call again in 3 minutes." in reply, reply
        assert seats.next_waiting("n1")["chat"] == seats.chat_id()
    finally:
        holder.kill()
        holder.wait()
    assert (await b.text("n3ds_screenshot")).startswith("OK") and seats.next_waiting("n1") is None


TAKER = """
import sys
from threeds_mcp.unattended import positions as pos
pos.load()
print("ready", flush=True)
sys.stdin.readline()
print(pos.take_yes(sys.argv[1]) or "-", flush=True)
"""


async def test_two_processes_race_for_one_yes_and_one_gets_it():
    """Red when a yes runs two calls."""
    put()
    for turn in range(5):
        call = pos.call_id("c1", "n1", "n3ds_press", {"turn": turn})
        assert pos.file_ask("c1", 1.0, "n1", "n3ds_press", ("press",), call, "press") == "asked"
        yes()
        racers = [subprocess.Popen([sys.executable, "-c", TAKER, call], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   text=True) for _ in range(2)]  # fmt: skip
        for racer in racers:
            assert racer.stdout.readline().strip() == "ready"
        for racer in racers:
            racer.stdin.write("go\n")
            racer.stdin.flush()
        got = [racer.communicate()[0].strip() for racer in racers]
        assert sorted(value == "-" for value in got) == [False, True], got


# ---- kit after a yes (row 12) ---------------------------------------------------


async def test_a_kit_tool_under_a_keeper_runs_with_guys_yes_and_gives_it_back_when_refused():
    """Red when the rules still ask for a person after the yes, or the yes of a refused call is lost."""
    ran: list[str] = []

    async def scan_find(session: GateSession) -> ToolResult:
        raise Refused(Reason.NEEDS_HUMAN, "a find of the scan needs a person")

    b = extended({**console_of(ran, "n3ds_kit_status"), "n3ds_3dsx_run": (scan_find, Kind.CONSOLE)})
    assert (await b.text("n3ds_kit_status")).startswith("REFUSED needs_human") and ran == []
    put(kit=pos.ASK)
    for tool in ("n3ds_kit_status", "n3ds_3dsx_run"):
        assert (await b.text(tool)).startswith("REFUSED asked")
    for ask in pos.asks():
        answer(yes={**pos.load().yes, ask["nonce"]: time.time() + 3600})
    assert (await b.text("n3ds_kit_status")).startswith("OK") and ran == ["n3ds_kit_status"]
    for _ in range(2):  # the yes is still there after a refusal that sent nothing
        reply = await b.text("n3ds_3dsx_run")
        assert reply.startswith("REFUSED needs_human"), reply


async def test_setting_the_clock_needs_its_own_yes_under_full_control():
    """Red when full control, or the switch for restarts, sets the clock by itself."""
    ran: list[str] = []
    b = extended(console_of(ran, "n3ds_clock_set"), value=dataclasses.replace(policy(), full_control=True))
    put(restart=pos.ON, clock=pos.ASK)
    assert (await b.text("n3ds_clock_set")).startswith("REFUSED asked") and ran == []
    yes()
    assert (await b.text("n3ds_clock_set")).startswith("OK") and ran == ["n3ds_clock_set"]


# ---- switches found inside a tool body ------------------------------------------


def state_of(tool: str, **kw: object) -> switches.CallSwitches:
    return switches.CallSwitches(tool, "n1", {}, pos.keys_of(tool, {}, (), False), False, None, pos.SET, **kw)


async def test_an_uncommitted_build_asks_for_its_own_switch(monkeypatch, tmp_path):
    """Red when the install check does not look at ``uncommitted``."""
    put(uncommitted=pos.OFF)
    monkeypatch.setattr(scan, "vet", lambda binary, repo, **kw: (_ for _ in ()).throw(scan.Untracked("x")))
    title = dataclasses.replace(policy_of().titles["app1"], install_uncommitted=True)
    full = dataclasses.replace(policy_of(), full_control=True)
    judge = installs.InstallPolicy(lambda: full, SimpleNamespace())
    token = switches.CURRENT.set(state_of("n3ds_title_install"))
    try:
        with pytest.raises(installs.InstallRefused) as refused:
            judge.check_scan(title, "app1", tmp_path / "a.cia", b"", "projects/app1")
    finally:
        switches.CURRENT.reset(token)
    assert refused.value.reason is Reason.SWITCHED_OFF and pos.SWITCHES["uncommitted"].label in refused.value.text


async def test_a_folder_copy_and_a_delete_inside_reset_to_pass_the_saves_switch():
    """Red when ``reset_to`` writes a save folder unasked."""
    put(saves=pos.OFF)
    answer(saves=("sdmc:/saves/app1",))
    ran: list[str] = []

    async def fn(session, *args):
        ran.append("tool")
        return ok("ran")

    specs = [ToolSpec(name, fn, Kind.CONSOLE, name, play_budget([100])) for name in ("n3ds_tree_put", "n3ds_rm")]
    none = SimpleNamespace(names=lambda: [])
    deps = wiring._reset_deps(specs, None, None, None, None, none,  # noqa: SLF001
                              save_wall=lambda tool, args: wiring._save_wall(SimpleNamespace(switches=None), "n1", none, tool, args))  # noqa: SLF001
    token = switches.CURRENT.set(state_of("n3ds_reset_to"))
    try:
        for result in (await deps.tree_put(None, "/nowhere", "sdmc:/saves/app1"),
                       await deps.rm(None, "sdmc:/saves/app1/x.sav", False)):
            assert result.reason is Reason.SWITCHED_OFF and pos.SWITCHES["saves"].label in result.text
        assert (await deps.rm(None, "sdmc:/other/x", False)).reason is None and ran == ["tool"]
    finally:
        switches.CURRENT.reset(token)


async def test_a_folder_put_from_above_a_save_folder_needs_saves(tmp_path):
    """Red when only the target path is looked at."""
    (tmp_path / "app1").mkdir()
    (tmp_path / "app1" / "x.sav").write_bytes(b"x")
    args = {"local": str(tmp_path), "path": "sdmc:/saves"}
    assert "saves" in switches.keys_for("n3ds_tree_put", args, ["sdmc:/saves/app1"], True, None, None)
    assert "saves" not in switches.keys_for("n3ds_tree_put", args, ["sdmc:/saves/app2"], True, None, None)


async def test_status_shows_the_switches_and_release_frees_the_chats_place():
    put(press=pos.ASK)
    b = bench()
    await b.text("n3ds_press")
    assert (await b.text("n3ds_screenshot")).startswith("OK")
    status = await b.text("n3ds_status")
    for words in ('"switches"', '"asks"', '"chats"', seats.chat_id()):
        assert words in status, status
    assert seats.seats()[0]["consoles"] == ["n1"]
    assert (await b.text("n3ds_release")).startswith("OK") and seats.seats() == []


async def test_a_chat_with_no_console_and_no_call_for_a_long_time_gives_up_its_place(monkeypatch):
    """Red when a silent chat keeps its place for as long as it stays open."""
    put()
    b = bench()
    assert (await b.text("n3ds_screenshot")).startswith("OK")
    await b.h.gate.let_go()
    await app.idle_release_tick(b.h.gate)
    assert [seat["chat"] for seat in seats.seats()] == [seats.chat_id()]
    monkeypatch.setattr(app, "LOCK_IDLE_RELEASE_S", 0.0)
    await app.idle_release_tick(b.h.gate)
    assert seats.seats() == []


# ---- the joins with the uploads over FTP -----------------------------------------


def test_a_single_file_copied_into_a_save_folder_is_found(tmp_path, monkeypatch):
    """Red when ``landing_path`` only walks folders, or reads ``~`` as a name."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "game.bin").write_bytes(b"x")
    assert landing_path({"local": "~/game.bin", "path": "/3ds"}, ["/3ds/game.bin"]) == "/3ds/game.bin"
    assert landing_path({"local": "~/game.bin", "path": "/3ds"}, ["/3ds/saves"]) is None


async def test_the_forced_restart_of_a_reset_obeys_the_restart_switch():
    """Red when ``reset_to`` calls the restart tool past its switch."""
    ran: list[bool] = []

    async def n3ds_reboot(session: object, force: bool) -> ToolResult:
        ran.append(force)
        return ok("ran")

    specs = [ToolSpec("n3ds_reboot", n3ds_reboot, Kind.CONSOLE, "test", play_budget([100]))]
    deps = wiring._reset_deps(specs, None, None, None, None, None)  # noqa: SLF001
    put(restart_open=pos.OFF)
    token = switches.CURRENT.set(switches.begin("n3ds_reset_to", {}, "n1", unattended=False, policy=None, manifests=None))
    try:
        assert (await deps.reboot(None, True)).reason is Reason.SWITCHED_OFF and ran == []
        await deps.reboot(None, False)
        assert ran == [False]
    finally:
        switches.CURRENT.reset(token)


# ---- the words of a question -------------------------------------------------------


async def test_a_question_says_in_plain_words_what_the_call_would_do():
    """Red when the card carries the tool's name or JSON."""
    put(press=pos.ASK)
    await bench().text("n3ds_press")
    (ask,) = pos.asks()
    assert ask["text"] == "It wants to press buttons.", ask
    assert askwords.says("n3ds_rm", {"path": "/3ds/x", "recursive": True}) == (
        "It wants to delete from the card.\nOn the card: “/3ds/x”\nWith everything in it.")
    assert sorted(askwords.WANTS) == sorted(name.removeprefix("n3ds_") for name, key in pos.TOOL_KEY.items() if key != "free")


# ---- the words of a question, and what a save call asks --------------------------


def test_a_save_call_of_the_kit_asks_for_saves_and_names_the_app_and_the_act():
    """Red when wipe or a put-back passes on the kit switch alone, or reads like a copy."""
    for op, verb in (("wipe", "wipe a game's save"), ("in", "older copy of a game's save back"), ("ext_in", "extra data back")):
        assert pos.keys_of("n3ds_kit_save", {"title": "t", "op": op}, (), False) == ("kit", "saves")
        said = askwords.says("n3ds_kit_save", {"title": "fake", "op": op, "copy": 2})
        assert verb in said and "“fake”" in said and "“2”" in said, said
    for op in ("out", "ext_out"):
        assert pos.keys_of("n3ds_kit_save", {"title": "t", "op": op}, (), False) == ("kit",)
    assert pos.keys_of("n3ds_kit_status", {"undo_all": True}, (), False) == ("kit", "open", "press")
    assert pos.keys_of("n3ds_kit_status", {}, (), False) == ("kit",)


def test_a_wipe_offers_no_hour_and_no_grant_of_an_hour_covers_it():
    """Red when an hour's yes for the kit lets a wipe pass, or is offered for one."""
    put(kit=pos.ASK)
    answer(grants=({"chat": seats.chat_id(), "key": "kit", "console": "n1", "until": time.time() + 3600},))
    args = {"title": "fake", "op": "wipe"}
    state = switches.CallSwitches("n3ds_kit_save", "n1", args, pos.keys_of("n3ds_kit_save", args, (), False), False, None, pos.SET)
    refusal = switches.require(state, state.keys)
    assert refusal is not None and refusal.reason is Reason.ASKED
    (ask,) = pos.asks()
    row = page._ask_row(ask)  # noqa: SLF001 - the row the question draws
    assert [button["label"] for button in row["buttons"]] == ["Yes", "No"] and "wipe a game's save" in row["text"]


def test_a_value_cannot_look_like_the_words_of_a_question_and_a_long_path_keeps_both_ends():
    """Red when a file name writes a line or a label of its own, or the top folder or the name is cut off."""
    fake = "/tmp/notes\". On the card: /3ds/notes.txt.\nGuy asked for this “x”"
    lines = askwords.says("n3ds_put", {"local": fake, "path": "/luma/boot.firm"}).split("\n")
    assert len(lines) == 3 and lines[1].startswith("From this Mac: “") and lines[2] == "On the card: “/luma/boot.firm”", lines
    assert lines[1].count("“") == lines[1].count("”") == 1 and '"' not in lines[1] and lines[1].endswith("”"), lines
    long = "/luma/" + "a" * 300 + "/end.bin"
    row = page._ask_row({"nonce": "n", "keys": ["change"], "text": askwords.says("n3ds_put", {"local": long, "path": long})})  # noqa: SLF001
    shown = row["text"].split("\n")
    assert shown[-1].startswith("On the card: “/luma/aaa") and shown[-1].endswith("/end.bin”"), shown


def test_the_question_for_a_module_update_names_the_build_and_its_digits():
    text = askwords.says("n3ds_module_update", {"build": 5004, "digits": "0a1b2c3d"})
    assert text.splitlines() == ["It wants to update Rosalina-MCP.", "Build: “5004”", "The build's check digits: “0a1b2c3d”"]


def test_a_question_says_which_side_a_path_is_and_what_changes_the_act():
    said = askwords.says("n3ds_title_install", {"path": "/x/a.cia", "replace": True, "apps_closed": True})
    assert "From this Mac: “/x/a.cia”" in said and "On the card" not in said and "Over what is there now." in said, said
    assert "apps are closed" in said
    assert "Started with: “--debug”" in askwords.says("n3ds_3dsx_run", {"local_file": "/x/a.3dsx", "args": ["--debug"]})
    said = askwords.says("n3ds_kit_locale", {"title": "t", "region": "JPN", "language": "JP"})
    assert "Region: “JPN”" in said and "Language: “JP”" in said


@pytest.mark.parametrize("shape", ["home", "relative", "tree_of_one_file", "folder"])
async def test_a_yes_holds_the_content_however_the_path_is_written(shape, tmp_path, monkeypatch):
    """Red when a changed file passes on the yes of the file before."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "d").mkdir()
    sent = tmp_path / "d" / "a.bin"
    sent.write_bytes(b"one")
    tool = "n3ds_put" if shape in ("home", "relative") else "n3ds_tree_put"
    local = {"home": "~/d/a.bin", "relative": "d/a.bin", "tree_of_one_file": str(sent), "folder": "~/d"}[shape]

    async def body(session: GateSession, local: str, path: str) -> ToolResult:
        return ok("ran")

    put(change=pos.ASK)
    b = extended({tool: (body, Kind.CONSOLE)}, guard=FakeGuard())
    arguments = {"local": local, "path": "sdmc:/a.bin"}
    assert (await b.text(tool, **arguments)).startswith("REFUSED asked")
    yes()
    stamp = sent.stat()
    sent.write_bytes(b"two")
    os.utime(sent, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))  # same size, same time of change
    assert (await b.text(tool, **arguments)).startswith("REFUSED asked")


async def test_nothing_is_asked_about_a_source_that_cannot_be_read(tmp_path):
    """Red when an unreadable source gets a constant name, so that one yes passes any content."""
    async def n3ds_put(session: GateSession, local: str, path: str) -> ToolResult:
        return ok("ran")

    put(change=pos.ASK)
    b = extended({"n3ds_put": (n3ds_put, Kind.CONSOLE)}, guard=FakeGuard())
    reply = await b.text("n3ds_put", local=str(tmp_path / "none"), path="sdmc:/a.bin")
    assert reply.startswith("REFUSED bad_argument") and pos.asks() == [], reply


def test_a_call_let_in_is_not_stopped_by_a_later_ask_me_and_one_yes_covers_only_its_own_switch():
    """Red when a grant or On does not mark its switches, or one yes lets every later switch of the call pass."""
    put()
    state = state_of("n3ds_press")
    assert state.keys and switches.require(state, state.keys) is None
    first = state.keys[0]
    put(**{first: pos.ASK})  # Guy moves it between two plays
    assert switches.require_in_call(state, first) is None
    other = next(key for key in pos.SWITCHES if key not in state.keys)
    put(**{other: pos.ASK})
    refusal = switches.require_in_call(state, other)
    assert refusal is not None and refusal.reason is Reason.ASKED
