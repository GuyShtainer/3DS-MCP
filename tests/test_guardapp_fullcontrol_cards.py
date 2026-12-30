"""Full control in the guard app (GUI-SITTING-PLAN 1.2 to 1.8 and 8: J1, J3): the cards that need all three parts.

Each test names the change that must turn it red.
"""

from __future__ import annotations

import os
import re
import dataclasses
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_guardapp_sign import LoaderFs, ROWS, good, real_osascript, rules, two_consoles  # noqa: F401 - fixtures
from tests.test_unattended_oneway import bench
from tests.test_unattended_policy import TODAY
from threeds_mcp.guardapp import cards, flows, fulltext, pages, proofs, sign
from threeds_mcp.script import Step
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended.switch import Result
from threeds_mcp.unattended.toolswitch import SwitchBoard

SWIFT = Path(flows.__file__).parent / "Guard.swift"
PRESS_B = [Step(("B",), 100)]
needs_mac = pytest.mark.skipif(not hasattr(os, "chflags"), reason="macOS file flags")


def until(check, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return False


class CardTests(proofs.Proofs):
    """The real card and clicks; what talks to a console or the Mac does nothing."""

    def __init__(self) -> None:
        nothing = lambda *a, **k: None  # noqa: E731
        super().__init__(proofs.ProofParts(spawn=nothing, kill=nothing, cut_wifi=lambda: True))
        self.seen: list[object] = []

    def tick(self, status) -> None:
        self.seen.append(status)


def make(*, installed=(True, False), rows=ROWS, build=7, days=None, checked=None, install=None, pages_saved=None, **more):
    calls: list[object] = []
    tests = CardTests()
    state = {"installed": installed}

    def installing(wanted, run=None):
        calls.append(("install", wanted))
        state["installed"] = (True, True)
        return (install or sign.Outcome(True, "installed", sign.INSTALLED))

    def switching(on):
        calls.append(("switch", on))
        return Result(0, ["done"], "")

    def save(console, replace=False):  # noqa: F811 - the name of pages.save's argument
        calls.append(("page", console, replace))
        return pages_saved or pages.Outcome(True, "saved", "Saved.", Path("/nowhere/wireless.png"), None)

    parts = flows.FlowParts(
        switch=switching, check=lambda path: checked, install=installing, off=lambda run=None: sign.Outcome(True, "off", "Off."),
        doctor=lambda: [], installed=lambda: state["installed"], draft=lambda: Path("draft.toml"), days_left=lambda: days,
        proofs=lambda: tests, rows=lambda: rows, build=lambda console: build, today=lambda: TODAY, ask=lambda: "status",
        save_page=save, **more)  # fmt: skip
    made = flows.Flows(parts, clock=time.monotonic, wanted=lambda: False, claimed=lambda: True, claim=lambda over: True,
                       let_go=lambda: None, keeper_answers=lambda: False)  # fmt: skip
    return made, calls, tests


def ids(made) -> list[str]:
    return [button.id for button in made.home().buttons]


def run(made, button: str) -> None:
    """A click, then the loop's turns until the card stands still."""
    assert made.act(button)[0], button
    made.tick()
    assert until(lambda: (made.tick(), not made._busy)[1])  # noqa: SLF001 - the worker's end has no other sign


@pytest.mark.parametrize(("installed", "rows", "offered"), [
    ((True, False), ROWS, True), ((True, False), {"STOP-KILL": ROWS["STOP-KILL"]}, False), ((False, False), ROWS, False),
    ((True, True), ROWS, False),
], ids=["ready", "one-test", "no-rules", "already-on"])  # fmt: skip
def test_full_on_is_offered_only_when_it_can_be_done(installed, rows, offered):
    """Red when the button stands without loading rules or the three tests, or when full control is on already."""
    made, _, _ = make(installed=installed, rows=rows)
    assert made.offer_on is offered and "full_on" not in ids(made)  # it stands on the switches page


def test_full_on_is_offered_again_after_an_off():
    """Red when an Off, which leaves the rules refused, also takes the way back on away."""
    made, _, _ = make(installed=(False, False), only_off=lambda: True)
    assert made.offer_on


@pytest.mark.parametrize(("days", "offered"), [(14, True), (0, True), (-3, True), (15, False)])
def test_renew_stands_from_14_days_before_the_end(days, offered):
    """Red when Renew comes late, stays away after the end, or stands all the time."""
    made, _, _ = make(installed=(days >= 0, True), days=days)
    assert made.renew_due is offered and "renew" not in ids(made)  # it stands on the switches page


@needs_mac
def test_turning_full_control_on_shows_what_is_given_up_then_installs_and_switches_on(good):
    """Red when the card leaves a sentence out, the password comes before the card, or the switch-on does not follow."""
    made, calls, _ = make(checked=good)
    told: list[bool] = []
    made.full_installed = lambda: told.append(True)  # the switches page sets the time again
    run(made, "full_on")
    card = made.sheet
    text = "\n".join(card.lines)
    assert [button.id for button in card.buttons] == ["sign", "close"] and calls == []
    order = ["These rules are the widest limit", "Nobody looks before an app is installed", "Builds do not have to be committed", "waits for you",
             "This goes on when you are away", "a chat may write the save files of", "Consoles: n3dsxl (n1)",
             "Runs until the end of 15 Apr", "Never sent while ", "Test passed", "The whole file:", "full_control = true", "SHA-256:"]  # fmt: skip
    places = [text.index(piece) for piece in order]
    assert places == sorted(places), places
    assert "Full control: yes" in text and "Runs until the end of 2027-04-15" in text and "Proof rows: 0" not in text  # not the draft's
    run(made, "sign")
    assert until(lambda: (made.tick(), ("switch", True) in calls)[1])
    assert calls[0][0] == "install" and b"full_control = true" in calls[0][1].data and told == [True]


@pytest.mark.parametrize(("rows", "build", "title"), [
    ({}, 7, flows.NEEDS_TESTS), (ROWS, 8, flows.REPEAT_TESTS),
], ids=["no-tests", "other-build"])  # fmt: skip
def test_full_control_is_not_offered_to_sign_without_proof(good, rows, build, title):
    """Red when rows are missing, or were made on another module build, and a Sign button stands."""
    made, calls, _ = make(checked=good, rows=rows, build=build)
    run(made, "full_on")
    assert made.sheet.title == title and [b.id for b in made.sheet.buttons] == ["tests", "close"] and calls == []


def test_off_says_what_stays(good):
    """Red when the Off card says nothing about an accepted manifest (ruling 7), or that what runs may finish (m7)."""
    made, _, _ = make(installed=(True, True))
    run(made, "full_off")
    assert made.sheet.body == (f"{flows.STAYS_ACCEPTED} A play, folder copy or stream that runs now may still finish.")


def test_m5_m6_off_stops_the_keeper_first_and_withdraws_the_click_that_waits(good):
    """Red when Off asks for a password before the keeper is told to stop, or an On that waits keeps its ticket."""
    made, calls, _ = make(installed=(True, True), checked=good)

    def turning_off(run=None):
        calls.append(("off", run.ticket is not None and run.ticket.exists()))
        return sign.Outcome(True, "off", "Off.")

    made.parts = dataclasses.replace(made.parts, off=turning_off)
    made.window.arm()
    run(made, "full_off")
    assert calls == [("switch", False), ("off", False)]


def test_m8_a_stop_keeps_an_off_that_was_clicked_just_before():
    """Red when a Stop in the same pass of the loop drops the Off."""
    made, calls, _ = make(installed=(True, True))
    assert made.act("full_off")[0]
    made.stopped()
    run_pending(made)
    assert ("switch", False) in calls


def run_pending(made) -> None:
    made.tick()
    assert until(lambda: (made.tick(), not made._busy)[1])  # noqa: SLF001 - the worker's end has no other sign


def test_m18_m19_m23_the_card_says_only_what_is_true_of_copies_saves_and_who_goes_on():
    """Red when a copy is promised that may not exist, an app with no known save folder is passed over, or the button does
    not say that the chats go on."""
    titles = {"known": SimpleNamespace(save_folder="/x", chats_may_save=False),
              "unknown": SimpleNamespace(save_folder="", chats_may_save=False)}  # fmt: skip
    policy = SimpleNamespace(titles=titles, latch=SimpleNamespace(reboot_open_app=False))
    text = "\n".join([*fulltext._given_up(policy), *fulltext._saves(policy)])  # noqa: SLF001 - two parts of the card
    assert "from today" not in text and "from each day" not in text and fulltext.COPIES in text
    assert "does not know where unknown keeps its save" in text and "cannot change the save files" not in text
    assert flows.GIVE_BACK.label == flows.GO_ON.label == "Let the chats go on"


def test_the_tests_card_arms_ticks_from_a_worker_and_follows():
    """Red when a click does not reach the tests, no status is read, or the card keeps the old words."""
    made, _, tests = make()
    assert made.act("tests")[0] and [b.id for b in made.sheet.buttons][:1] == ["test_front"]
    assert made.act("test_kill")[0] and tests.phase == "armed"
    assert [b.id for b in made.sheet.buttons] == ["cancel"]
    made.tick()
    assert until(lambda: tests.seen == ["status"])
    tests._go("asking", "Does it stand?")  # noqa: SLF001 - what a good reading does
    made.tick()
    assert made.sheet.body == "Does it stand?" and [b.id for b in made.sheet.buttons] == ["proof_yes", "proof_no"]


@pytest.mark.parametrize("how", ["stopped", "close", "full_off"])
def test_stop_off_and_quit_cancel_a_running_test(how):
    """Red when a test goes on after Stop, Off or Quit and can still write a row."""
    made, _, tests = make(installed=(True, True))
    made.act("tests")
    made.act("test_kill")
    if how == "full_off":
        run(made, "full_off")
    else:
        getattr(made, how)()
    assert tests.phase == "idle"


def test_a_wireless_page_is_saved_shown_and_saved_again():
    """Red when the card shows no picture, or Save again does not replace."""
    made, calls, _ = make(keep_page=lambda console: True)
    assert made.act("save_page")[0] and [b.id for b in made.sheet.buttons] == ["page_n1", "page_n2", "page_o1", "close"]
    run(made, "page_n1")
    assert made.sheet.picture == "/nowhere/wireless.png" and calls == [("page", "n1", False)]
    run(made, "save_again")
    assert calls[-1] == ("page", "n1", True)
    assert made.act("page_ok")[0] and made.sheet is None


def test_j3_every_acting_button_is_a_yes_button_on_both_sides():
    """J3. Red when a button that gives, signs, tests or restarts can be clicked at once."""
    plain = {"close", "more", "not_now", "no", "leave", "not_yet", "cancel", "proof_no", "check_rules", "switch_off", "tests",
             "save_page", "full_on", "full_off", "record"}  # fmt: skip
    found = {b.id: b for module in (cards, flows) for b in vars(module).values() if isinstance(b, cards.Button)}
    tests = CardTests()
    for phase in ("idle", "asking"):
        tests.phase = phase
        found.update({b.id: b for b in tests.view()["buttons"]})
    for outcome in (pages.Outcome(True, "saved", "s", Path("x.png"), None), pages.Outcome(False, "torn", "t")):
        found.update({b.id: b for b in pages.view("n1", outcome)["buttons"]})
    made, _, _ = make()
    made.act("save_page")
    found.update({b.id: b for b in made.sheet.buttons})
    acting = {ident for ident in found if ident not in plain}
    assert {ident for ident in acting if not found[ident].yes} == set()
    listed = set(re.findall(r'"([a-z0-9_]+)"', re.search(r"yesIDs: Set<String> = \[(.*?)\]", SWIFT.read_text(), re.S)[1]))
    assert acting - listed == set() and listed & plain == set()


class Keeper:
    """One keeper's gate and look, reading the installed rules at every use."""

    def __init__(self) -> None:
        self.bench = bench(load=self.load)
        board = SwitchBoard(self.load, lambda name: None)
        switches = self.bench.h.gate.switches
        switches.check.side_effect = lambda console, tool, args: board.check(
            console, "n3ds_press" if tool == "n3ds_t_script" else tool, args)  # the bench's tool stands for a press
        switches.check_switch.side_effect = board.check_switch

    @staticmethod
    def load() -> pol.Policy:
        return pol.load_installed(today=TODAY, fs=LoaderFs())


@needs_mac
@pytest.mark.anyio
async def test_j1_on_off_on_again_through_to_a_press(rules, good):
    """J1. Red when a press asks for a yes, goes on after Off, or comes back without a new password."""
    checked = sign.full(good, ROWS, 90, today=TODAY)
    assert sign.install(checked, run=real_osascript([]), fs=LoaderFs(), today=TODAY).ok
    keeper = Keeper()
    assert (await keeper.bench.press(PRESS_B)).startswith("OK")
    assert sign.off().code == "off"
    for _ in range(2):  # the second time after an agent switched unattended mode on again: the rules still do not load
        reply = await keeper.bench.press(PRESS_B)
        assert reply.startswith("REFUSED") and keeper.bench.plays == 1, reply
    assert sign.install(checked, run=real_osascript([]), fs=LoaderFs(), today=TODAY).ok
    assert (await keeper.bench.press(PRESS_B)).startswith("OK") and keeper.bench.plays == 2


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
