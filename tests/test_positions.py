"""The switches and the questions of the guard app (TOGGLES-PLAN, test rows 1, 2, 6 and 7: the positions module alone).

Every id, path and address here is made up.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from types import MappingProxyType

import pytest

from tests.test_tool_groups import wired
from tests.test_unattended_switches import policy
from threeds_mcp.config import state_dir
from threeds_mcp.guardapp.pagefiles import PageFiles
from threeds_mcp.unattended import positions as pos

CARD = "sdmc:/3ds/fake/save"


@pytest.fixture
def clock(monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(pos.time, "time", lambda: now[0])
    return now


def put(**changes) -> pos.Positions:
    value = dataclasses.replace(pos.Positions(), **changes)
    pos.save(value)
    return value


def at(hour: int, minute: int = 0, day: int = 12) -> float:
    return datetime(2027, 1, day, hour, minute).timestamp()


# ------------------------------------------------------------------------------------------------ row 1: the table
def test_every_tool_has_one_switch_or_is_free():
    assert set(pos.TOOL_KEY) == set(wired()._specs)  # noqa: SLF001
    # three switches are only ever added to a call: by its arguments, its paths or the scan
    assert set(pos.TOOL_KEY.values()) == {*pos.SWITCHES, "free"} - {"saves", "restart_open", "uncommitted"}
    assert sum(key == "free" for key in pos.TOOL_KEY.values()) == 31


def test_the_start_values():
    assert {key: s.start for key, s in pos.SWITCHES.items() if s.start != "on"} == {
        "room": "ask", "uncommitted": "ask", "saves": "ask", "restart_open": "ask", "power_off": "ask", "clock": "ask", "wifi": "ask",
        "debugger": "ask", "kit": "ask", "update": "off"}
    assert len(pos.SWITCHES) == 17
    assert {key for key, s in pos.SWITCHES.items() if not s.hour} == {"install", "uncommitted", "saves", "restart_open", "power_off", "clock", "update"}


@pytest.mark.parametrize(("tool", "args", "unattended", "keys"), [
    ("n3ds_status", {}, True, ()),
    ("n3ds_press", {}, True, ("press",)),
    ("n3ds_audio_capture", {"input": "room"}, True, ("look", "room")),
    ("n3ds_kill", {}, True, ("open", "press")),
    ("n3ds_reset_to", {}, True, ("kit", "restart", "open", "change", "install")),
    ("n3ds_errf_check", {}, False, ("look", "restart")),
    ("n3ds_errf_check", {}, True, ("look",)),
    ("n3ds_reboot", {"force": False}, True, ("restart",)),
    ("n3ds_reboot", {"force": True}, True, ("restart", "restart_open")),
    ("n3ds_title_delete", {}, True, ("install",)),
    ("n3ds_title_delete", {"app_has_saves": True}, True, ("install", "saves")),
    ("n3ds_put", {"path": "sdmc:/3DS/Fake/save/slot1"}, True, ("change", "saves")),
    ("n3ds_put", {"path": "sdmc:/3ds/fake/saves"}, True, ("change",)),
    ("n3ds_mkdir", {"path": "sdmc:/3ds"}, True, ("change",)),
    ("n3ds_rm", {"path": "sdmc:/3ds"}, True, ("change", "saves")),
    ("n3ds_rename", {"source": "sdmc:/a", "target": f"{CARD}/x"}, True, ("change", "saves")),
    ("n3ds_get", {"path": f"{CARD}/x"}, True, ("read",)),
])  # fmt: skip
def test_the_switches_of_a_call(tool, args, unattended, keys):
    assert pos.keys_of(tool, args, (CARD + "/", ""), unattended) == keys


def test_an_unknown_tool_is_an_error():
    with pytest.raises(KeyError):
        pos.keys_of("n3ds_new", {}, (), True)


# ------------------------------------------------------------------------------------------------ row 2: the lower one
def with_titles(value, **flags):
    title = next(iter(value.titles.values()))
    return dataclasses.replace(value, titles=MappingProxyType({"fake-app": dataclasses.replace(title, **flags)}))


def tops(value, console="n1", unattended=True) -> dict[str, str]:
    return {key: pos.ceiling(value, console, key, unattended)[0] for key in pos.SWITCHES}


def test_app_mode_allows_all_but_update_without_a_policy():
    assert tops(None, unattended=False) == {key: {"update": "off"}.get(key, "on") for key in pos.SWITCHES}


def test_the_keeper_ceiling_follows_the_rules():
    plain = tops(policy())  # no full control, no title may save or install uncommitted
    assert plain == {"press": "on", "look": "on", "room": "on", "open": "on", "install": "on", "uncommitted": "off",
                     "saves": "off", "read": "on", "change": "on", "restart": "off", "restart_open": "ask", "power_off": "ask", "clock": "off",
                     "wifi": "on",
                     "debugger": "on", "kit": "ask", "update": "off"}  # fmt: skip
    off = tops(policy(input=False, screens=False, room_mic=False, install_own=False, files_own=False,
                      wireless_off=False, debugger_own=False))  # fmt: skip
    assert [off[k] for k in ("press", "look", "room", "install", "read", "change")] == ["off"] * 6
    assert [off[k] for k in ("wifi", "debugger")] == ["ask"] * 2
    full = with_titles(dataclasses.replace(policy(), full_control=True), chats_may_save=True, install_uncommitted=True)
    assert [tops(full)[k] for k in ("restart", "saves", "uncommitted", "clock")] == ["on"] * 4
    assert tops(full)["update"] == "off"  # it has a line of its own (T7 below)
    # a console without the proofs: the proven switches fall, saves does not
    assert [tops(full, "n2")[k] for k in ("restart", "wifi", "debugger", "restart_open", "saves")] == [
        "off", "ask", "ask", "ask", "on"]
    assert pos.ceiling(None, "n1", "press", True)[0] == "off"


def test_power_off_is_on_only_by_guys_click_and_without_him_only_under_full_control():
    """Red when full control alone lifts it above Ask me, or On counts under rules without full control (POWER-OFF-PLAN 7)."""
    value = put(levels={"power_off": "on"})
    full = dataclasses.replace(policy(), full_control=True)
    assert pos.level(value, None, "n1", "power_off", False) == "on"
    assert pos.level(value, policy(), "n1", "power_off", True) == "ask" and pos.level(value, full, "n1", "power_off", True) == "on"
    assert pos.level(put(), full, "n1", "power_off", True) == "ask"  # not clicked: it asks
    assert pos.level(value, None, "n1", "power_off", True) == "off"  # the keeper with no rules


def test_level_is_the_lower_of_rules_and_click():
    value = put(levels={"press": "ask", "restart": "on", "debugger": "ask", "saves": "on"})
    assert pos.level(value, policy(), "n1", "press", True) == "ask"
    assert pos.level(value, policy(), "n1", "restart", True) == "off"  # the rules win
    assert pos.level(value, None, "n1", "debugger", False) == "on"  # app mode: the minutes are the yes
    assert pos.level(value, policy(), "n1", "debugger", True) == "ask"
    assert pos.level(value, None, "n1", "look", False) == "ask"  # missing in the file
    assert pos.level(value, None, "n1", "update", False) == "off"
    assert pos.level(pos.Positions(state="broken"), None, "n1", "press", False) == "off"


def test_the_file_states():
    assert pos.load() == pos.Positions(state="missing")
    assert pos.load().levels["press"] == "on" and pos.load().chats == 0 and pos.load().until is None
    value = put(levels={"press": "off"}, until=5.0, daily=("08:00", "23:00"), chats=2, ended=("9f31c2aa",),
                saves=(CARD,), yes={"a": 1.0}, no={"b": 2.0},
                grants=({"chat": "c", "key": "press", "console": "n1", "until": 9},))  # fmt: skip
    assert pos.load() == value
    path = state_dir() / "positions.json"
    assert path.stat().st_mode & 0o777 == 0o600
    good = json.loads(path.read_text())
    assert set(good) == {"v", "levels", "until", "daily", "chats", "ended", "saves", "yes", "no", "grants"}
    for bad in ({"v": 2}, {"levels": {"press": "maybe"}}, {"daily": ["8", "23:00"]}, {"chats": True}, {"yes": []}):
        path.write_text(json.dumps({**good, **bad}))
        assert pos.load().state == "broken", bad
    path.write_text("{")
    assert pos.load().state == "broken"
    path.unlink()
    (state_dir() / "real.json").write_text(json.dumps(good))
    path.symlink_to(state_dir() / "real.json")
    assert pos.load().state == "broken"


# ------------------------------------------------------------------------------------------------ row 6: ask me
def ask(call: str, chat: str = "c1") -> str:
    return pos.file_ask(chat, 1.0, "n1", "n3ds_press", ("press",), call, "press A")


def answer(**changes) -> None:
    pos.save(dataclasses.replace(pos.load(), **changes))


def test_a_yes_runs_the_call_once_and_comes_back_when_nothing_was_sent(clock):
    call = pos.call_id("c1", "n1", "n3ds_press", {"b": "A"})
    assert len(call) == 16 and call != pos.call_id("c1", "n1", "n3ds_press", {"b": "A"}, "digest-of-a-file")
    assert ask(call) == "asked"
    assert ask(call) == "asked" and len(pos.asks()) == 1  # one card
    waiting = pos.asks()[0]
    assert set(waiting) == {"v", "nonce", "call", "chat", "opened", "pid", "console", "tool", "keys", "text", "filed"}
    assert len(waiting["nonce"]) == 16 and waiting["pid"] == os.getpid()
    assert pos.take_yes(call) is None  # not answered yet
    answer(yes={waiting["nonce"]: clock[0] + pos.YES_S})
    assert pos.asks() == []
    nonce = pos.take_yes(call)
    assert nonce == waiting["nonce"] and pos.take_yes(call) is None
    pos.give_back(nonce)
    assert pos.take_yes(call) == nonce  # given back, taken again
    assert ask(call) == "asked" and pos.asks()[0]["nonce"] != nonce  # spent: a new question


def test_a_yes_runs_out_and_the_call_asks_anew(clock):
    ask("call")
    first = pos.asks()[0]["nonce"]
    answer(yes={first: clock[0] + pos.YES_S})
    clock[0] += pos.YES_S
    assert pos.take_yes("call") is None
    assert ask("call") == "asked" and pos.asks()[0]["nonce"] != first


def test_a_no_answers_for_ten_minutes(clock):
    ask("call")
    answer(no={"call": clock[0]})
    assert pos.asks() == [] and ask("call") == "answered_no"
    clock[0] += pos.NO_S
    assert ask("call") == "asked" and len(pos.asks()) == 1


def test_at_most_five_per_chat_and_twenty_in_all(clock):
    assert [ask(f"a{i}") for i in range(6)] == ["asked"] * 5 + ["full"]
    for chat in ("c2", "c3", "c4"):
        assert [ask(f"{chat}{i}", chat) for i in range(5)] == ["asked"] * 5
    assert ask("late", "c5") == "full" and len(pos.asks()) == 20


def test_a_grant_counts_for_its_chat_switch_console_and_hour():
    value = pos.Positions(grants=tuple({"chat": "c1", "key": k, "console": "n1", "until": 100} for k in ("press", "saves")))
    assert pos.granted(value, "c1", "press", "n1", 99)
    assert not pos.granted(value, "c1", "press", "n1", 100)
    assert not pos.granted(value, "c2", "press", "n1", 99)
    assert not pos.granted(value, "c1", "press", "n2", 99)
    assert not pos.granted(value, "c1", "saves", "n1", 99)  # no "Yes for 1 hour" there


def test_questions_of_dead_processes_and_old_ones_are_dropped(clock):
    ask("mine")
    ask("old")
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    path = next(state_dir() / "asks" / f"{a['nonce']}.json" for a in pos.asks() if a["call"] == "mine")
    path.write_text(json.dumps({**json.loads(path.read_text()), "pid": gone.pid}))
    pos.drop_dead_asks(clock[0])
    assert [a["call"] for a in pos.asks()] == ["old"]
    pos.drop_dead_asks(clock[0] + pos.ASK_LIFE_S + 1)
    assert pos.asks() == []


# ------------------------------------------------------------------------------------------------ row 7: time
def test_the_end_and_a_call_too_long_for_the_rest():
    value = pos.Positions(until=at(23))
    assert pos.time_says(value, at(22), 60) == ""
    assert pos.time_says(value, at(22, 30), 40 * 60) == ""  # within the grace
    assert pos.time_says(value, at(22, 30), 41 * 60) == "This can take 41 minutes and the time ends at 23:00."
    assert pos.time_says(value, at(23), 0) == "The time ended at 23:00."
    assert pos.time_says(pos.Positions(), at(3), 10**6) == ""


def test_daily_hours_also_over_midnight():
    day = pos.Positions(daily=("08:00", "23:00"))
    assert pos.time_says(day, at(8), 1) == ""
    assert pos.time_says(day, at(7, 59), 1) == pos.time_says(day, at(23), 1) == "Closed until 08:00."
    assert pos.time_says(day, at(22, 55), 3600) != ""
    night = pos.Positions(daily=("22:00", "02:00"))
    assert pos.time_says(night, at(23), 3600) == pos.time_says(night, at(1), 60) == ""
    assert pos.time_says(night, at(2), 1) == pos.time_says(night, at(12), 1) == "Closed until 22:00."
    assert pos.time_says(night, at(23), 4 * 3600) == "This can take 240 minutes and the time ends at 02:00."
    assert pos.time_says(pos.Positions(daily=("09:00", "09:00")), at(3), 10**6) == ""


def test_neither_module_imports_mcp():
    code = ("import sys; import threeds_mcp.unattended.positions as p, threeds_mcp.unattended.seats; "
            "p.keys_of('n3ds_put', {'path': 'sdmc:/a/b'}, ('sdmc:/a',), True); sys.exit('mcp' in sys.modules)")
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


def test_a_clock_set_back_makes_nothing_on_and_refuses_the_time():
    """Red when a clock set back over 10 minutes stretches the end, keeps a switch On or a grant alive (m9); or when it
    does not heal once the clock is right."""
    pos.save(pos.Positions(levels={**pos.Positions().levels, "press": pos.ON},
                           grants=({"chat": "c", "key": "press", "console": "n1", "until": time.time() + 3600},)))
    path = state_dir() / pos.POSITIONS_FILE
    ahead = time.time() + 3600  # the same as the clock set back an hour
    os.utime(path, (ahead, ahead))
    behind = pos.load()
    assert pos.time_says(behind, time.time(), 0) == pos.CLOCK_BEHIND
    assert pos.level(behind, None, "n1", "press", False) == pos.ASK
    assert pos.level(behind, None, "n1", "debugger", False) == pos.ASK
    assert not pos.granted(behind, "c", "press", "n1", time.time())
    near = time.time() + 540  # nine minutes: within the slack
    os.utime(path, (near, near))
    healed = pos.load()
    assert pos.time_says(healed, time.time(), 0) == "" and pos.level(healed, None, "n1", "press", False) == pos.ON
    assert pos.granted(healed, "c", "press", "n1", time.time())
    pos.save(pos.Positions(no={"old": 0.0}))  # tidying would drop this answer, and so write the file
    os.utime(path, (ahead, ahead))
    PageFiles(None, lambda: (), clock=time.monotonic, wall=time.time).tidy()
    assert path.stat().st_mtime == pytest.approx(ahead) and pos.load().no == {"old": 0.0}


# ------------------------------------------------------------------------------------------------ T7: the chat's update
def test_t7_the_update_switch_follows_its_own_line_of_the_rules():
    """Red when full control alone, or a latch mode other than recover, lifts the switch, or it can be given for an hour."""
    full = dataclasses.replace(policy(), full_control=True)
    allowed = dataclasses.replace(full, module_update="auto", latch=dataclasses.replace(full.latch, mode="recover"))
    assert tops(allowed)["update"] == "on"
    assert tops(allowed, "n2")["update"] == "off"
    assert tops(full)["update"] == "off"
    assert tops(dataclasses.replace(allowed, latch=dataclasses.replace(full.latch, mode="human")))["update"] == "off"
    assert tops(allowed, unattended=False)["update"] == "off"
    assert not pos.SWITCHES["update"].hour and pos.SWITCHES["update"].start == "off"
    for click in ("off", "ask", "on"):
        value = put(levels={"update": click})
        assert pos.level(value, allowed, "n1", "update", True) == click
        assert pos.level(value, full, "n1", "update", True) == "off"
