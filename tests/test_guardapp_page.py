"""The switches page (item mcp-357, TOGGLES-PLAN rows 10 and the host half of 4): the rows and clicks of the pure page,
and the clicks through the app's host with real pipes and a loopback console."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from tests.test_guardapp_host import apps, claimed, playing, wait_until  # noqa: F401  (apps is a fixture)
from threeds_mcp.config import state_dir
from threeds_mcp.guardapp import host, page
from threeds_mcp.guardapp.pagefiles import PageFiles
from threeds_mcp.ir import NEUTRAL_PACKET
from threeds_mcp.unattended import positions as pos

NOW = datetime(2026, 12, 29, 18, 0).timestamp()
HOUR = 3600


def a_state(**changes) -> page.State:
    changes.setdefault("positions", replace(pos.Positions(), state=pos.SET))
    return page.State(now=NOW, consoles=("n1",), **changes)


def full_state(**changes) -> page.State:
    return a_state(app_holds=False, full=True, expires=date(2027, 3, 29), **changes)


def buttons(state: page.State) -> dict[str, dict]:
    return {button["id"]: button for row in page.rows(state) for button in row["buttons"]}


def words(state: page.State) -> str:
    return "\n".join(row["text"] for row in page.rows(state))


def picked(state: page.State) -> set[str]:
    return {ident for ident, button in buttons(state).items() if button["picked"]}


def ask(nonce: str = "q1", keys: tuple = ("room",)) -> dict:
    return {"nonce": nonce, "call": "c-" + nonce, "chat": "x", "opened": NOW - HOUR, "console": "n2",
            "keys": list(keys), "text": "one picture"}


# -- the rows ---------------------------------------------------------------------
def test_every_switch_stands_on_the_page_and_more_needs_a_hand():
    shown = buttons(a_state())
    assert {f"sw:{key}:{level}" for key in pos.SWITCHES for level in ("off", "ask", "on")} <= set(shown)
    assert shown["sw:press:on"]["picked"] and not shown["sw:press:ask"]["yes"] and not shown["sw:press:off"]["yes"]
    assert shown["sw:room:on"]["yes"] and not shown["sw:room:off"]["yes"] and shown["sw:room:ask"]["picked"]
    assert shown["sw:update:on"]["off"] and shown["sw:update:ask"]["off"] and shown["sw:update:off"]["picked"]
    assert not any(ident.startswith(("time:", "day:", "from:")) for ident in shown)  # no time without full control


def test_full_control_on_renew_and_off():
    assert not buttons(a_state(offer_on=True))["full_on"]["yes"]  # the password on the next card is the hand
    assert "full_on" not in buttons(a_state())
    on = buttons(full_state(renew_due=True))
    assert on["renew"]["yes"] and not on["full_off"]["yes"] and "renew" not in buttons(full_state())
    assert page.click(a_state(offer_on=True), "full_on") == page.Click(False, page.NOT_COUNTED)  # the app's own act


def test_a_missing_file_under_full_control_and_a_damaged_one_pick_nothing_and_need_a_hand():
    state = full_state(positions=pos.Positions(state=pos.MISSING))
    shown = buttons(state)
    assert not picked(state) and ("The switches file is missing. Everything is as it was before you set switches. "
                                  "Unattended chats stay stopped until you click a switch.") in words(state)
    assert shown["sw:press:off"]["yes"] and shown["chats:1"]["yes"] and shown["time:1h"]["yes"]
    assert "count from your first click" in words(a_state(positions=pos.Positions(state=pos.MISSING)))


def test_with_a_damaged_file_only_the_big_on_writes_and_end_and_no_still_work():
    broken = pos.Positions(state=pos.BROKEN)
    seat = {"chat": "c1", "since": NOW, "opened": NOW, "consoles": ["n1"]}
    for changes, on in (({}, "fresh"), ({"offer_on": True}, "full_on"), ({"full": True, "renew_due": True}, "fresh")):
        state = a_state(positions=broken, asks=[ask()], seats=[seat], **changes)
        shown = buttons(state)
        usable = {ident for ident, button in shown.items() if not button["off"]}
        assert usable - {"full_off", "tests"} == {on, "end:c1", "ask:q1:no"}, usable
        assert "damaged" in words(state) and "Turn it on" in words(state) and not picked(state)
    state = a_state(positions=broken, seats=[seat], asks=[ask()])
    assert page.click(state, "sw:press:off") == page.Click(False, page.NOT_COUNTED)
    assert page.click(state, "fresh").positions == pos.Positions()


def test_time_rows_say_the_end_and_shorter_is_free():
    state = full_state(positions=replace(pos.Positions(), state=pos.SET, until=NOW + 5 * HOUR))
    shown = buttons(state)
    assert "Until 23:00 today" in words(state) and "All day" in shown["hours:all"]["label"]
    assert not shown["time:1h"]["yes"] and shown["time:night"]["yes"] and shown["time:end"]["yes"]
    assert page.click(state, "time:1h").positions.until == NOW + HOUR
    assert page.click(state, "time:night").positions.until == datetime(2026, 12, 30).timestamp()
    assert page.click(state, "time:end").positions.until is None


def test_the_last_day_moves_by_days_and_stops_at_the_rules():
    state = full_state()
    assert buttons(state)["day:1"]["off"]
    shorter = page.click(state, "day:-1").positions
    assert shorter.until == datetime(2027, 3, 29).timestamp()
    assert page.click(full_state(positions=shorter), "day:1").positions.until is None
    today = full_state(positions=replace(pos.Positions(), state=pos.SET, until=NOW + HOUR))
    assert buttons(today)["day:-1"]["off"] and not page.click(today, "day:-1").ok


def test_daily_hours_more_is_a_hand_click():
    first = page.click(full_state(), "from:1")
    assert first.positions.daily == ("08:00", "23:00") and not buttons(full_state())["from:1"]["yes"]
    state = full_state(positions=first.positions)
    shown = buttons(state)
    assert shown["from:-1"]["yes"] and not shown["from:1"]["yes"]
    assert shown["to:1"]["yes"] and not shown["to:-1"]["yes"] and shown["hours:all"]["yes"]
    assert page.click(state, "to:1").positions.daily == ("08:00", "00:00")
    closed = full_state(positions=replace(first.positions, daily=("08:00", "17:00")))
    assert "Closed until 08:00" in words(closed)
    narrow = full_state(positions=replace(first.positions, daily=("08:00", "09:00")))
    assert buttons(narrow)["from:1"]["off"]


def test_chats_the_limit_and_the_old_one():
    seats = [{"chat": "x", "pid": 1, "opened": NOW - HOUR, "since": NOW - HOUR, "consoles": ["n1"], "open": ""},
             {"chat": "y", "pid": 2, "opened": NOW, "since": NOW, "consoles": [], "open": "a folder copy"},
             {"chat": "", "old": True, "pid": 3, "since": NOW, "consoles": ["n2"]}]
    state = full_state(seats=seats, waiting=[{"chat": "y", "console": "n1", "first": NOW}],
                       positions=replace(pos.Positions(), state=pos.SET, chats=1))
    said = words(state)
    assert "opened at 17:00 uses n3dsxl" in said and "opened at 18:00 is not let in" in said
    assert "does not know the switches" in said.replace("It does not know", "does not know")
    assert set(ident for ident in buttons(state) if ident.startswith("end:")) == {"end:x", "end:y"}
    assert buttons(state)["chats:0"]["yes"] and buttons(state)["chats:2"]["yes"]
    ended = page.click(state, "end:y")
    assert ended.ended == "y" and ended.positions.ended == ("y",) and page.WILL_FINISH in ended.text
    assert "is finishing: a folder copy" in words(replace(state, positions=ended.positions))


def test_answers_to_a_question():
    state = a_state(asks=[ask(), ask("q2", ("install",))])
    shown = buttons(state)
    assert shown["ask:q1:yes"]["yes"] and shown["ask:q1:hour"]["yes"] and not shown["ask:q1:no"]["yes"]
    assert "ask:q2:hour" not in shown  # installing has no yes for an hour
    assert page.rows(state)[0]["kind"] == "ask" and "asks, for n3ds" in words(state)
    once = page.click(state, "ask:q1:yes").positions
    assert once.yes == {"q1": NOW + pos.YES_S} and once.grants == ()
    hour = page.click(state, "ask:q1:hour").positions
    assert hour.grants == ({"chat": "x", "key": "room", "console": "n2", "until": NOW + HOUR},)
    said_no = page.click(state, "ask:q1:no")
    assert said_no.positions.no == {"c-q1": NOW} and said_no.drop == "q1"
    assert page.click(a_state(), "ask:q1:yes") == page.Click(False, page.NOT_COUNTED)


def test_the_second_power_card_names_no_switch_and_only_thanks():
    """Red when "is it off?" reads as a question for leave."""
    proof = {**ask(keys=("power_off",)), "proof": True, "once": True, "text": "SECOND QUESTION: is it off?"}
    state = a_state(asks=[proof])
    card = page.rows(state)[0]["text"]
    assert pos.SWITCHES["power_off"].label not in card and "SECOND QUESTION" in card
    for button in ("ask:q1:yes", "ask:q1:no"):
        assert page.click(state, button).text == "Thank you. The chat is told."
    assert pos.SWITCHES["power_off"].label in page.rows(a_state(asks=[ask(keys=("power_off",))]))[0]["text"]


def test_what_is_used_up_goes():
    old = replace(pos.Positions(), yes={"gone": NOW, "on": NOW + 5}, no={"a": NOW - pos.NO_S, "b": NOW},
                  grants=({"until": NOW - 1}, {"until": NOW + 1}), ended=tuple(str(i) for i in range(150)))
    new, gone = page.prune(old, NOW)
    assert gone == ("gone",) and new.yes == {"on": NOW + 5} and new.no == {"b": NOW}
    assert new.grants == ({"until": NOW + 1},) and len(new.ended) == page.MAX_ENDED


def test_only_the_choice_that_stands_is_marked():
    plain = full_state()
    assert picked(plain) >= {"time:end"} and buttons(plain)["time:end"]["label"] == "Until 29 March"
    four = page.click(plain, "time:4h")
    marked = full_state(positions=four.positions, quick=four.quick)
    assert "time:4h" in picked(marked) and "time:end" not in picked(marked)
    by_day = page.click(plain, "day:-1")
    assert not any(i.startswith("time:") for i in picked(full_state(positions=by_day.positions, quick=by_day.quick)))
    hours = full_state(positions=replace(pos.Positions(), state=pos.SET, daily=("08:00", "23:00")))
    assert not any(i.startswith("time:") for i in picked(hours))
    assert "Until the end of 29 March, each day 08:00 to 23:00" in words(hours)


def test_the_headline_says_the_most_important_first():
    idle, busy = ("Nothing waits for you.", "calm", False), ("2 chats are working.", "run", False)
    assert page.takes_over("Ready. Nobody has time on the console.", idle)
    assert not page.takes_over(page.KEPT_HEADLINE, idle) and page.takes_over(page.KEPT_HEADLINE, busy)
    assert not page.takes_over("The chat opened at 17:23 has the console until 19:40.", busy)
    seat = {"chat": "x", "pid": 1, "opened": NOW - HOUR, "since": NOW - HOUR, "consoles": ["n1"], "open": ""}
    assert page.headline(a_state(asks=[ask()], seats=[seat])) == ("A chat asks you something.", "warn", True)
    assert page.headline(a_state(seats=[seat]))[0] == "The chat opened at 17:00 uses n3dsxl."
    assert page.headline(a_state(seats=[{**seat, "consoles": []}])) == ("Nothing waits for you.", "calm", False)


# -- through the host -------------------------------------------------------------
def shown(app) -> dict[str, dict]:
    states = [line for line in app.of("state") if "page" in line]
    rows = states[-1]["page"]["rows"] if states else []
    return {button["id"]: button for row in rows for button in row["buttons"]}


def press(app, button: str) -> dict:
    return app.click(button, card=page.PAGE_ID)


def on_page(app, button: str) -> None:
    assert wait_until(lambda: button in shown(app))


def test_less_at_once_more_a_second_after_it_showed(apps):
    app = claimed(apps())
    on_page(app, "sw:press:ask")
    assert press(app, "sw:press:ask")["ok"] and pos.load().levels["press"] == "ask"
    assert wait_until(lambda: shown(app)["sw:press:on"]["yes"])
    assert press(app, "sw:press:on") == {"t": "result", "card": page.PAGE_ID, "button": "sw:press:on", "ok": False,
                                         "text": host.PAGE_TOO_EARLY}
    assert pos.load().levels["press"] == "ask"
    time.sleep(host.CLICK_GRACE_S + 0.1)
    assert press(app, "sw:press:on")["ok"] and pos.load().levels["press"] == "on"
    assert press(app, "sw:nothing:on")["text"] == host.GONE_CARD
    assert (state_dir() / pos.ASKS_DIR / pos.SEEN_FILE).is_file()


def test_the_full_control_buttons_go_to_the_apps_acts_and_the_switches_stay(apps):
    app = claimed(apps())
    on_page(app, "sw:press:ask")
    press(app, "sw:press:ask")
    before = pos.load()
    assert press(app, "full_off")["text"] == host.GONE_CARD  # not on the page while full control is off
    assert pos.load() == before


def test_on_sets_the_time_again_and_keeps_the_rest(apps, monkeypatch):
    hosts = []
    real = host.Host.__init__

    def keep(self, *arguments, **named):
        real(self, *arguments, **named)
        hosts.append(self)

    monkeypatch.setattr(host.Host, "__init__", keep)
    pos.save(replace(pos.Positions(), levels={"press": "ask"}, until=NOW, chats=2, state=pos.SET))
    claimed(apps())
    hosts[0].flows.full_installed()
    after = pos.load()
    assert after.until is None and after.chats == 2 and after.levels["press"] == "ask"


def test_a_question_is_answered_once_and_no_removes_its_file(apps):
    folder = state_dir() / pos.ASKS_DIR
    folder.mkdir(mode=0o700, parents=True)
    pos.file_ask("x", NOW, "n1", "n3ds_record", ["room"], "call7", "one recording")
    nonce = pos.asks()[0]["nonce"]
    app = claimed(apps())
    on_page(app, f"ask:{nonce}:no")
    assert press(app, f"ask:{nonce}:no")["ok"]
    assert "call7" in pos.load().no and not list(folder.glob("*.json"))


def test_the_headline_of_the_window_names_the_question(apps):
    pos.file_ask("x", NOW, "n1", "n3ds_record", ["room"], "call7", "one recording")
    app = claimed(apps())
    on_page(app, "chats:1")
    assert wait_until(lambda: app.of("state")[-1]["headline"] == "A chat asks you something.")


def test_off_during_a_press_ends_in_neutral_without_a_latch(apps, udp_receiver):
    app = claimed(apps())
    on_page(app, "sw:press:off")
    engine = playing(app, udp_receiver)
    time.sleep(1.0)
    udp_receiver.drain(0.05)
    started = time.monotonic()
    app.send(t="click", card=page.PAGE_ID, button="sw:press:off")
    assert wait_until(lambda: not engine.status()["playing"], 0.3)
    assert time.monotonic() - started < 0.3
    assert udp_receiver.drain(0.3)[-1] == NEUTRAL_PACKET
    assert engine.status()["latched"] in (None, "", False) and not (state_dir() / "latch.json").is_file()


def test_off_on_an_idle_console_aborts_nothing(apps, monkeypatch):
    app = claimed(apps())
    on_page(app, "sw:press:off")
    app.cards.engine.grant(1)
    aborted: list[str] = []
    monkeypatch.setattr(app.cards.engine, "abort", lambda reason, *_: aborted.append(reason))
    assert press(app, "sw:press:off")["ok"]
    assert aborted == [] and app.cards.engine.lease_remaining() is not None  # the person's minutes still run
    monkeypatch.undo()


def test_the_state_line_carries_the_page(apps):
    app = claimed(apps())
    on_page(app, "chats:1")
    line = [each for each in app.of("state") if "page" in each][-1]
    assert line["page"]["id"] == page.PAGE_ID and line["page"]["note"] == ""
    assert json.dumps(line).count("sw:press:") == 3
    press(app, "chats:1")
    assert wait_until(lambda: app.of("state")[-1]["page"]["note"] == "Chats at once: 1.")


def test_the_first_click_under_full_control_takes_the_save_folders_from_the_rules(isolated_env):
    title = SimpleNamespace(save_folder="/3ds/myapp/saves")
    flows = SimpleNamespace(full_on=lambda: True, offer_on=False, renew_due=False, days=None, parts=SimpleNamespace(today=date.today),
                            policy=SimpleNamespace(titles={"t": title}, consoles={}, switches={}, module_update="off"))  # fmt: skip
    files = PageFiles(flows, lambda: [], clock=time.monotonic, wall=time.time)
    assert files.click("sw:press:ask", False).ok
    assert pos.load().saves == ("/3ds/myapp/saves",) and pos.load().levels["press"] == "ask"


@pytest.mark.parametrize(("rules", "note"), [("off", "The signed rules do not let a chat do this."), ("auto", "")])
def test_the_update_switch_says_when_the_signed_rules_refuse(rules, note):
    """Red when the switch can be On while the rules still refuse, and the page is silent; or when it says so without need."""
    shown = page._switch_rows(full_state(policy=SimpleNamespace(module_update=rules)), "update")
    assert ("The signed rules do not let a chat do this." in json.dumps(shown)) is bool(note)


def test_end_and_no_leave_a_damaged_settings_file_as_it_is(isolated_env):
    path = state_dir() / pos.POSITIONS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{")
    pos.say(("old",), {})
    flows = SimpleNamespace(full_on=lambda: False, offer_on=False, renew_due=False, days=None, policy=None)
    files = PageFiles(flows, lambda: (), clock=lambda: 0.0, wall=lambda: NOW)
    nonce = "0123456789abcdef"
    assert pos.file_ask("c1", NOW, "n1", "n3ds_press", ["press"], "call1", "It wants to press buttons.") == "asked"
    (waiting,) = pos.asks()
    assert files.click(f"ask:{waiting['nonce']}:no", True).ok
    assert path.read_text() == "{" and pos.asks() == [] and "call1" in pos.load().no and pos.load().state == pos.BROKEN
    path.unlink()  # End on a file that is gone writes no settings either
    files._flows.full_on = lambda: True
    real = page.click(full_state(positions=pos.load(), seats=[{"chat": "c2", "since": NOW, "consoles": ["n1"]}]), "end:c2")
    assert real.ok
    path.write_text("{")
    assert files.click("fresh", True).ok
    assert pos.load().state == pos.SET and "old" in pos.load().ended and "call1" in pos.load().no
    assert not (state_dir() / pos.SAID_FILE).exists()
