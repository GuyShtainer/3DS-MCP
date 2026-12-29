"""Full control, the joined parts (brief FULL-CONTROL-JOIN, rulings 1, 2, 3, 5 and 9). Every id, path and title here is made up.

Each test names the change that must turn it red.
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from tests.fakes.console import make_rig
from tests.next_app_support import TITLE, next_app_rig
from tests.server_helpers import Harness
from tests.test_unattended_fullcontrol import CardOps, card, full_policy, open_app, saving_policy  # noqa: F401 - fixture
from tests.test_unattended_gate import keeper_guard
from tests.test_unattended_oneway import HOME, LISTED, PRESS_A, TOUCH, UNLISTED, bench
from threeds_mcp.config import state_dir
from threeds_mcp.gdb import client as gdb_client
from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.gdb.client import AppStart
from threeds_mcp.gdb.tools import LinkHooks, build_gdb_tools
from threeds_mcp.install import daily_save, link_launch
from threeds_mcp.link import client as link
from threeds_mcp.link.frames import FsEntry
from threeds_mcp.script import Step
from threeds_mcp.server.app import assemble
from threeds_mcp.server.gate import Look, ServerIdentity
from threeds_mcp.server.results import Failed, Reason, Refused, Unknown
from threeds_mcp.unattended import menumodel, positions
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended.toolswitch import SwitchBoard

pytestmark = pytest.mark.anyio
NAME = int(TITLE, 16)
PRESS_B = [Step(("B",), 100)]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# ---- ruling 1: an uncaught open under full control asks for no debugger ----------------------------------------------------------
class Console:
    """What the link answers: the running title, and what an APP_LAUNCH does to it."""

    def __init__(self) -> None:
        self.title: int | None = 0
        self.opens_as: int | None = NAME
        self.fail: BaseException | None = None
        self.frames: list[bool] = []

    async def look(self, session, wants_picture):
        return Look(self.title, None)

    async def launch_app(self, session, title_id_hex, catch) -> AppStart:
        self.frames.append(catch)
        self.title = self.opens_as
        if self.fail is not None:
            raise self.fail
        return AppStart(caught=catch, pid=77)


def hooks_of(console: Console) -> LinkHooks:
    async def nothing(*_args):
        return False

    return LinkHooks(nothing, nothing, nothing, console.launch_app, nothing)


def rules_with_testapp(base: pol.Policy) -> pol.Policy:
    return replace(base, titles={"testapp": replace(base.titles["app1"], title_ids=(TITLE,))})


@asynccontextmanager
async def server(tmp_path, monkeypatch, policy: pol.Policy):
    """The real gate, the real ``n3ds_launch`` and the real client; check 7 is recorded and refuses, the GDB port cannot be opened."""
    monkeypatch.setattr(gdb_client, "LAUNCH_APPEAR_FACTOR", 0.01)
    async with next_app_rig(tmp_path, monkeypatch) as app:
        console, asked = Console(), []

        async def no_debugger_port(host, port):
            raise AssertionError("the debugger port was opened")

        app.client._connector = no_debugger_port
        rig = make_rig(app.client._calibration, fence_allow_all=True)
        rig.console.guard = keeper_guard()
        rig.console.gdb = app.client
        hooks = hooks_of(console)
        specs = build_gdb_tools(rig.console, app.client, link_hooks=hooks, arming=LaunchArming(app.client, hooks))
        launch = [spec for spec in specs if spec.name == "n3ds_launch"]
        registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=launch,
                                  directory=state_dir(), console_id="n1")  # fmt: skip
        gate.bind_validator(registry.validate_args)
        gate.switches = SwitchBoard(lambda: policy, {"testapp": TITLE}.get)
        positions.save(replace(positions.Positions(), levels=dict.fromkeys(positions.SWITCHES, positions.ON)))
        gate.arm_link = console

        async def check_gdb(session=None):
            asked.append(True)
            raise Refused(Reason.DEBUGGER_OFF, "check 7 was asked")

        gate.check_gdb = check_gdb
        yield Harness(rig, registry, gate, registry.build_mcp()), console, asked, specs


async def test_r1_a_listed_app_opens_uncaught_with_no_debugger(isolated_env, tmp_path, monkeypatch):
    """Red when check 7 is asked, or the launch path reads the process list."""
    async with server(tmp_path, monkeypatch, rules_with_testapp(full_policy())) as (h, console, asked, specs):
        reply = await h.text("n3ds_launch", app="testapp", catch=False)
        assert reply.startswith("OK") and "no debugger" in reply, reply
        assert console.frames == [False] and asked == []
        assert [spec.name for spec in specs if spec.gdb_skip] == ["n3ds_launch"]  # every other debugger tool meets check 7


@pytest.mark.parametrize("how", ["catch", "plain-rules", "other-console"])
async def test_r1_everything_else_still_meets_check_7(isolated_env, tmp_path, monkeypatch, how):
    """Red when the skip is taken for a catch, or without full control of this console."""
    base = full_policy(console="n2" if how == "other-console" else "n1")
    if how == "plain-rules":
        base = replace(base, full_control=False)
    async with server(tmp_path, monkeypatch, rules_with_testapp(base)) as (h, console, asked, _):
        reply = await h.text("n3ds_launch", app="testapp", catch=how == "catch")
        assert reply.startswith("REFUSED debugger_off"), reply
        assert asked == [True] and console.frames == []


async def test_r1_an_unlisted_app_is_never_opened(isolated_env, tmp_path, monkeypatch):
    """Red when the skip stands in for the list of apps."""
    async with server(tmp_path, monkeypatch, full_policy()) as (h, console, _, _specs):
        reply = await h.text("n3ds_launch", app="testapp", catch=False)
        assert reply.startswith("REFUSED needs_human") and console.frames == [], reply


@pytest.mark.parametrize(("opens_as", "fail", "expect"), [
    (0, None, "UNKNOWN"), (None, None, "UNKNOWN"), (NAME, Failed(Reason.LINK_ERROR, "ns"), "UNKNOWN"),
    (0, Failed(Reason.LINK_ERROR, "ns"), "FAILED"),
], ids=["not-in-front", "title-unread", "failed-but-running", "failed"])  # fmt: skip
async def test_r1_the_proof_is_the_title_read_in_front(isolated_env, tmp_path, monkeypatch, opens_as, fail, expect):
    """Red when the reply alone proves the open."""
    async with server(tmp_path, monkeypatch, rules_with_testapp(full_policy())) as (h, console, _, _specs):
        console.opens_as, console.fail = opens_as, fail
        reply = await h.text("n3ds_launch", app="testapp", catch=False)
        assert f"{expect} " in reply and console.frames == [False], reply


async def test_r1_an_app_that_already_runs_sends_no_frame(isolated_env, tmp_path, monkeypatch):
    """Red when a title that was there before counts as the proof."""
    async with server(tmp_path, monkeypatch, rules_with_testapp(full_policy())) as (h, console, _, _specs):
        console.title = NAME
        reply = await h.text("n3ds_launch", app="testapp", catch=False)
        assert reply.startswith("REFUSED bad_argument") and "already running" in reply and console.frames == [], reply


# ---- ruling 2: the day's copy before the first press into a listed app -----------------------------------------------------------
def keeping(b, *, fail: bool = False) -> list[int]:
    kept: list[int] = []

    async def keep(session, title):
        kept.append(title)
        if fail:
            raise Refused(Reason.POLICY_REFUSED, "no copy")

    b.oneway.keep_copy = keep
    return kept


@pytest.mark.parametrize("script", [PRESS_B, TOUCH], ids=["a-button", "a-touch"])
async def test_r2_a_press_into_a_listed_app_takes_the_copy_first(script):
    """Red when either path of ``before_play`` leaves the copy out."""
    b = bench()
    b.console.title = LISTED
    kept = keeping(b)
    await b.show()
    await b.press(script)
    assert kept == [LISTED]


async def test_r2_home_alone_and_the_home_menu_take_none():
    """Red when HOME is held back by the copy."""
    b = bench()
    kept = keeping(b, fail=True)
    b.console.title = LISTED
    assert (await b.press(HOME)).startswith("OK")
    b.console.title = 0
    assert (await b.press(PRESS_B)).startswith("OK")
    assert kept == [] and b.plays == 2


@pytest.mark.parametrize("script", [PRESS_B, PRESS_A], ids=["a-button", "A"])
async def test_r2_a_failed_copy_refuses_the_press(script):
    """Red when the press goes on without the copy."""
    b = bench()
    b.console.title = LISTED
    keeping(b, fail=True)
    await b.show()
    reply = await b.press(script)
    assert reply.startswith("REFUSED policy_refused") and b.plays == 0, reply


async def test_r2_the_hook_the_look_calls_is_the_launchs_own_copy(monkeypatch):
    """Red when the hook is not built, or takes another way to the copy."""
    seen: list[str] = []

    async def copy(session, title_id_hex, one):
        seen.append(title_id_hex)

    monkeypatch.setattr(link_launch, "copy_before_open", copy)
    await link_launch.build_link_hooks(None).keep_copy(None, NAME)
    assert seen == [TITLE]


# ---- ruling 3: a save folder that was never made is nothing to copy ---------------------------------------------------------------
class Parent(CardOps):
    """The folder above the save folder lists; ``names`` is what it holds. The save folder itself does not list."""

    names: tuple[str, ...] = ("other",)

    def list(self, path, budget_s=None, max_entries=None):
        self.lk.lists += 1
        if path == "sdmc:/3ds/app1":
            return link.Settled(link.ResultKind.OK, "ok", "test", value=[FsEntry(name, 0, True, 0) for name in self.names])
        return link.Settled(link.ResultKind.FAILED, "not_found", "test")

    def free(self):
        return link.Settled(link.ResultKind.OK, "ok", "test")


async def test_r3_a_folder_never_made_opens_and_is_not_asked_again(tmp_path, monkeypatch, card):
    """Red when a missing folder refuses, or every press lists the card again."""
    monkeypatch.setattr(daily_save, "FsOps", Parent)
    lk = card()
    await open_app(tmp_path, lk, policy=saving_policy(True))
    reads = lk.lists
    await open_app(tmp_path, lk, policy=saving_policy(True))
    assert reads == 1 and lk.lists == 1 and [p.name for p in (tmp_path / "n1" / "app1").iterdir()] == ["2027-01-15.none"]


async def test_r3_a_folder_that_is_there_and_does_not_list_still_refuses(tmp_path, monkeypatch, card):
    """Red when any failed listing counts as never made, or the case of a name decides."""
    monkeypatch.setattr(daily_save, "FsOps", Parent)
    monkeypatch.setattr(Parent, "names", ("SAVE",))
    with pytest.raises(Refused):
        await open_app(tmp_path, card())
    assert list((tmp_path / "n1" / "app1").iterdir()) == []


# ---- rulings 5 and 9 ------------------------------------------------------------------------------------------------------------
async def test_r5_a_refused_press_leaves_the_front_tests_note():
    """Red when the refusal writes no note."""
    b = bench()
    b.console.title = UNLISTED
    note = b.saved.parent / "front-refused.json"
    before = time.time()
    assert (await b.press(PRESS_B)).startswith("REFUSED app_not_listed")
    assert note.exists() and note.stat().st_mtime >= before - 1


def test_r9_a_switch_from_the_app_is_named():
    """Red when the menu says an unknown caller."""
    assert "from the guard app" in menumodel._last_text({"by": "app", "on": True, "at": 0, "folder": ""})  # noqa: SLF001
