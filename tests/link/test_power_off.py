"""n3ds_power_off over the scripted console (POWER-OFF-PLAN 9, rows B1 to B9). Each test names the fault that turns it red."""

import dataclasses
import json
import struct
import time
from types import SimpleNamespace

import anyio
import pytest

from tests.fakes.guard import FakeGuard  # noqa: F401 - the rig's guard is one
from tests.link.scripted import Conn, status_payload
from tests.link.test_routing import CAPS_ALL, KEY, SCALE, anyio_backend, det, make, rig_for  # noqa: F401 - fixtures
from tests.link.waitclock import WaitClock
from tests.test_switches_server import put
from tests.test_unattended_switches import bench, policy
from threeds_mcp.config import state_dir
from threeds_mcp.server.app import idle_release_tick
from threeds_mcp.server.facade import ConfirmResult
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.detect import CAP_POWER_OFF
from threeds_mcp.server import lastwrite, linktools, poweroff
from threeds_mcp.server.linktools import build_link_tools
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.server.results import Reason, refused
from threeds_mcp.server.routing import RouteTable
from threeds_mcp.unattended import positions as pos
from threeds_mcp.unattended import seats

pytestmark = pytest.mark.anyio

CAPS = CAPS_ALL | 1 << CAP_POWER_OFF
OPEN_APP = 5  # a made-up number


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(poweroff, "ASK_POLL_S", 0.01)
    yield
    seats.leave()


class Unit:
    """A console that answers STATUS, takes the power off, and is silent afterwards (unless a test says otherwise)."""

    def __init__(self, *, status=None, reply="ok", after=None, op=frames.OpState.DONE_OK, boot_after=5,
                 op_code=frames.ErrorCode.RUNNING_TITLE) -> None:
        self.sent: list[bytes] = []
        self.records: list[str] = []  # the record's state when the frame arrived
        self.status = status or (lambda: status_payload(boot=5, tail={"running_title": 0}))
        self.reply, self.after, self.op, self.boot_after, self.op_code = reply, after, op, boot_after, op_code

    def scenario(self, conn: Conn) -> None:
        if self.sent and self.after is None:
            return  # off: the connection closes with no answer

        def reboot(c, f):
            self.sent.append(f.payload)
            record = poweroff.read_record(state_dir())
            self.records.append("" if record is None else record.state)
            if self.reply == "lost":
                raise ConnectionError
            if self.reply != "ok":
                c.err(self.reply)
                return
            c.ok(b"")
            raise ConnectionError

        def status(c, f):
            c.ok(status_payload(boot=self.boot_after, tail={"running_title": 0}) if self.sent else self.status())

        def query(c, f):
            extra = struct.pack("<H", int(self.op_code)) if self.op is frames.OpState.DONE_ERROR else b""
            c.ok(bytes([int(self.op)]) + extra)

        conn.serve({frames.T_REBOOT: reboot, frames.T_STATUS: status, frames.T_OP_QUERY: query})


def answers(guard, *said: tuple[bool | None, str]) -> list[str]:
    """The guard answers each question in turn; returns the questions it got."""
    asked: list[str] = []

    async def confirm(question, tool, timeout_s=None):
        asked.append(question)
        yes, reason = said[len(asked) - 1]
        return ConfirmResult(yes, reason)

    guard.confirm = confirm
    return asked


def classes(guard) -> list[str]:
    """The class of every latch the gate asked the guard for."""
    seen: list[str] = []
    real = guard.latch

    async def latch(console_id, reason, *, cls="other"):
        seen.append(cls)
        return await real(console_id, reason, cls=cls)

    guard.latch = latch
    return seen


YES = (True, "")


def window(make, unit: Unit, *said, caps: int = CAPS):
    rig = rig_for(make(unit.scenario, caps=caps), state_dir(), det(caps=caps))
    guard = rig.rig.guard
    return rig, answers(guard, *(said or (YES, YES))), classes(guard)


async def test_b1_two_yes_is_ok_one_frame_and_the_record_is_on_disk_first(make, isolated_env, monkeypatch):
    unit = Unit()
    rig, asked, latched = window(make, unit)
    lastwrite.note_put(state_dir(), "/3ds-mcp/a.bin", "0" * 64, 1)
    before = lastwrite.read(state_dir())
    text = await rig.text("n3ds_power_off")
    assert text.startswith("OK") and "person_saw_off" in text, text
    assert lastwrite.read(state_dir()) == before  # a power off writes nothing: the last write stays noted as it was
    assert len(unit.sent) == 1 and len(unit.sent[0]) == 17 and unit.sent[0][16] == 2
    assert unit.records == ["sending"]  # red: the record is written after the send
    assert poweroff.read_record(state_dir()).state == "seen"
    assert len(asked) == 2 and asked[1].startswith("SECOND QUESTION") and not latched
    gate = rig.rig.harness.gate
    assert gate.lock.held
    monkeypatch.setattr(gate.lock, "_last_used", gate.lock._last_used - 24 * 3600)  # noqa: SLF001 - the chat is idle
    await idle_release_tick(gate)
    other = MachineLock(state_dir())  # red: the record pins the lock, so no other chat ever gets the console
    assert other.acquire() is None
    other.release()


@pytest.mark.parametrize(("second", "code"), [((None, "timeout"), "off_unproven"), ((False, "no"), "person_says_on")])
async def test_b2_silent_without_a_yes_is_unknown_latched_power(make, isolated_env, second, code):
    """Red: silence alone counts as off, or the UNKNOWN has the class of anything else."""
    unit = Unit()
    rig, _, latched = window(make, unit, YES, second)
    text = await rig.text("n3ds_power_off")
    assert "UNKNOWN link_unsettled" in text and code in text and "LATCH SET" in text, text
    assert latched == ["power"]
    assert poweroff.read_record(state_dir()).state == "sent"


@pytest.mark.parametrize(("boot_after", "code"), [(5, "still_on"), (6, "came_back")])
async def test_b3_a_console_that_answers_is_unknown_and_nobody_is_asked(make, isolated_env, boot_after, code):
    """Red: a console that answers is put to the person, or its record stays."""
    unit = Unit(after="answers", boot_after=boot_after)
    rig, asked, latched = window(make, unit, YES)
    text = await rig.text("n3ds_power_off")
    assert "UNKNOWN link_unsettled" in text and code in text, text
    assert len(asked) == 1 and latched == ["power"] and poweroff.read_record(state_dir()) is None


@pytest.mark.parametrize("op", [frames.OpState.NOT_SEEN, frames.OpState.DONE_ERROR])
async def test_b4_a_lost_reply_the_console_did_not_act_on_is_failed(make, isolated_env, op):
    """Red: a lost reply is called off, or latches although the console says it did nothing."""
    unit = Unit(reply="lost", after="answers", op=op)
    rig, asked, latched = window(make, unit, YES)
    text = await rig.text("n3ds_power_off")
    assert text.startswith("FAILED") and "Not switched off" in text, text
    assert len(asked) == 1 and not latched and poweroff.read_record(state_dir()) is None


REFUSALS = {
    "no_bit": ({}, CAPS_ALL, "LINK", "needs a newer module"),
    "app": ({"tail": {"running_title": OPEN_APP}}, CAPS, "REFUSED", "an app is open"),
    "job": ({"job": 1}, CAPS, "REFUSED", "job is running"),
    "stream": ({"tail": {"stream": 1}}, CAPS, "REFUSED", "a stream runs"),
    "trial": ({"trial": {"trial_state": 1}}, CAPS | 1 << 16, "REFUSED", "on trial"),
    "group": ({}, CAPS, "REFUSED", "n3ds_run_end"),
    "catch": ({}, CAPS, "REFUSED", "n3ds_catch_end"),
    "own_job": ({}, CAPS, "REFUSED", "of this server is running"),
}


@pytest.mark.parametrize("why", list(REFUSALS))
async def test_b5_every_refusal_comes_before_the_card(make, isolated_env, monkeypatch, why):
    """Red: the refusals run after the owner is asked (a card is filed), or one of them is gone (a frame goes)."""
    payload, caps, word, text_part = REFUSALS[why]
    if why == "group":
        monkeypatch.setattr(linktools.groupfiles, "groups_of", lambda console_id: ["g"])
    if why == "catch":
        monkeypatch.setattr(linktools, "catch_guard", lambda client: refused(Reason.CATCH_LIVE, "a catch runs"))
    if why == "own_job":
        real = linktools.build_link_tools
        jobs = SimpleNamespace(running=lambda: "j1")
        monkeypatch.setattr("tests.link.test_routing.build_link_tools", lambda routes, **kw: real(routes, **{**kw, "jobs": jobs}))
    put()  # the switches file is there: the owner's yes is a card
    unit = Unit(status=lambda: status_payload(boot=5, **payload))
    rig, asked, _ = window(make, unit, caps=caps)
    text = await rig.text("n3ds_power_off")
    assert text.startswith("REFUSED") and text_part in text, text
    assert not pos.asks() and not asked and not unit.sent and poweroff.read_record(state_dir()) is None


@pytest.mark.parametrize(("reply", "op", "words"), [
    ("ok", frames.OpState.DONE_ERROR, "could not stop its link before switching off"),
    (frames.ErrorCode.IO, frames.OpState.DONE_OK, "could not tell whether an app is open"),
], ids=["after-the-ok", "instead-of-the-ok"])
async def test_io_says_what_failed(make, isolated_env, reply, op, words):
    """Red: an app is looked for that is not there, after the stop path failed."""
    unit = Unit(reply=reply, after="answers", op=op, op_code=frames.ErrorCode.IO)
    rig, _, latched = window(make, unit, YES)
    text = await rig.text("n3ds_power_off")
    assert text.startswith("FAILED") and words in text and "still on" in text, text
    assert not latched and poweroff.read_record(state_dir()) is None


async def test_a_module_that_lost_the_call_is_refused_before_the_card(make, isolated_env):
    """Red: the cached look decides, so the person is asked about a power off that cannot be sent."""
    put()
    unit = Unit()
    rig = rig_for(make(unit.scenario, caps=CAPS_ALL), state_dir(), det(caps=CAPS))  # an older module than the look remembers
    text = await rig.text("n3ds_power_off")
    assert text.startswith("REFUSED") and "needs a newer module" in text, text
    assert not pos.asks() and not unit.sent and poweroff.read_record(state_dir()) is None


@pytest.mark.parametrize("why", ["downgraded", "no_hello"])
async def test_the_connection_that_sends_must_show_the_capability(make, isolated_env, monkeypatch, why):
    """Red: only the first connection's HELLO is read, or a missing one passes."""
    unit = Unit()
    console = make(unit.scenario, caps=CAPS)
    rig = rig_for(console, state_dir(), det(caps=CAPS))
    answers(rig.rig.guard, YES, YES)
    real = link.Link._run_neutral_step

    def step(self) -> None:
        real(self)
        if why == "downgraded":
            console.caps = CAPS_ALL
            self.close()
        else:
            self.client().hello = None

    monkeypatch.setattr(link.Link, "_run_neutral_step", step)
    text = await rig.text("n3ds_power_off")
    assert "needs a newer module" in text, text
    assert not unit.sent and poweroff.read_record(state_dir()) is None


async def test_the_console_is_this_calls_alone_while_the_second_question_is_open(make, isolated_env):
    """Red: the lock is let go while nobody knows yet whether the console is off."""
    unit = Unit()
    rig = rig_for(make(unit.scenario, caps=CAPS), state_dir(), det(caps=CAPS))
    seen: list[bool] = []

    async def confirm(question, tool, timeout_s=None):
        if question.startswith("SECOND"):
            await idle_release_tick(rig.rig.harness.gate)
            seen.append(MachineLock(state_dir()).acquire() is not None)
        return ConfirmResult(True, "")

    rig.rig.guard.confirm = confirm
    assert (await rig.text("n3ds_power_off")).startswith("OK")
    assert seen == [True]


async def test_b6_an_app_the_status_did_not_show_is_refused_by_the_module_in_plain_words(make, isolated_env):
    """Red: the module's refusal reads as an UNKNOWN, or leaves a record."""
    unit = Unit(status=lambda: status_payload(boot=5), reply=frames.ErrorCode.RUNNING_TITLE)
    rig, _, latched = window(make, unit, YES)
    text = await rig.text("n3ds_power_off")
    assert text.startswith("FAILED") and "may hold unsaved data" in text and "still on" in text, text
    assert len(unit.sent) == 1 and not latched and poweroff.read_record(state_dir()) is None


async def test_b8_without_a_switches_file_a_no_sends_nothing(make, isolated_env):
    """Red: the first question is skipped or its no is not obeyed."""
    unit = Unit()
    rig, asked, _ = window(make, unit, (False, "no"))
    text = await rig.text("n3ds_power_off")
    assert text.startswith("REFUSED needs_human") and "said no" in text, text
    assert len(asked) == 1 and not unit.sent and poweroff.read_record(state_dir()) is None


async def test_b9_an_app_opened_between_the_yes_and_the_send_is_refused(make, isolated_env):
    """Red: STATUS is not asked again after the record is written."""

    def status():
        app = 0 if poweroff.read_record(state_dir()) is None else OPEN_APP
        return status_payload(boot=5, tail={"running_title": app})

    unit = Unit(status=status)
    rig, _, _ = window(make, unit, YES)
    text = await rig.text("n3ds_power_off")
    assert text.startswith("REFUSED app_running"), text
    assert not unit.sent and poweroff.read_record(state_dir()) is None


# ---- the keeper (B7, B8) ------------------------------------------------------------------------------------------
def keeper(make, unit: Unit, full: bool = False):
    """The real gate with the keeper's guard and loaded rules (``Bench``), carrying the real tool."""
    b = bench(value=dataclasses.replace(policy(), full_control=full))
    console = make(unit.scenario, caps=CAPS)
    table = RouteTable(lambda: det(caps=CAPS), lambda: 0.0)
    table.refresh()
    target = link.LinkTarget("127.0.0.1", KEY, console.port)
    specs = build_link_tools(table, link_target=lambda: target,
                             link_factory=lambda t: link.Link(t, clock=WaitClock(SCALE), io_timeout=10.0))  # fmt: skip
    b.h.registry.add(next(spec for spec in specs if spec.name == "n3ds_power_off"))
    b.h.mcp = b.h.registry.build_mcp()
    return b


async def first_yes(b) -> None:
    """The first call files the owner's card; the owner says yes."""
    text = await b.text("n3ds_power_off")
    assert text.startswith("REFUSED asked"), text
    (ask,) = pos.asks()
    assert not ask.get("proof")
    pos.save(dataclasses.replace(pos.load(), yes={ask["nonce"]: time.time() + 3600}))


async def test_b7_under_the_keeper_the_second_card_yes_is_ok(make, isolated_env):
    put()
    unit = Unit()
    b = keeper(make, unit)
    await first_yes(b)
    seen: list[str] = []

    async def owner() -> None:
        while True:
            for ask in pos.asks():
                if ask.get("proof"):
                    seen.append(json.dumps(ask))
                    pos.save(dataclasses.replace(pos.load(), yes={ask["nonce"]: time.time() + 3600}))
                    return
            await anyio.sleep(0.01)

    async with anyio.create_task_group() as group:
        group.start_soon(owner)
        with anyio.fail_after(30):
            text = await b.text("n3ds_power_off")
        group.cancel_scope.cancel()
    assert text.startswith("OK") and "person_saw_off" in text, text
    assert seen and "SECOND QUESTION" in seen[0] and len(unit.sent) == 1


@pytest.mark.parametrize("full", [True, False])
async def test_the_switch_on_is_the_yes_beforehand_under_full_control(make, isolated_env, monkeypatch, full):
    """Red: On still asks under full control, On sends without full control, or an unanswered second question reads as off."""
    monkeypatch.setattr(poweroff, "ASK_OFF_S", 0.05)
    put()  # every switch On
    unit = Unit()
    b = keeper(make, unit, full=full)
    text = await b.text("n3ds_power_off")
    if full:
        assert "UNKNOWN" in text and "off_unproven" in text and len(unit.sent) == 1, text  # latched: nobody saw it off
    else:
        assert text.startswith("REFUSED asked") and unit.sent == [], text


async def test_b7_an_unanswered_second_card_is_unknown_and_goes(make, isolated_env, monkeypatch):
    """Red: the card stays, so a late yes could be read as "it is off"."""
    monkeypatch.setattr(poweroff, "ASK_OFF_S", 0.2)
    put()
    unit = Unit()
    b = keeper(make, unit)
    await first_yes(b)
    text = await b.text("n3ds_power_off")
    assert "UNKNOWN link_unsettled" in text and "off_unproven" in text, text
    assert not pos.asks() and poweroff.read_record(state_dir()).state == "sent"


async def test_b8_the_keeper_without_a_switches_file_is_refused(make, isolated_env):
    """Red: under the keeper the window's question is put, or the call goes on."""
    unit = Unit()
    b = keeper(make, unit)
    text = await b.text("n3ds_power_off")
    assert text.startswith("REFUSED") and not unit.sent and "confirm" not in b.h.rig.guard.log, text


