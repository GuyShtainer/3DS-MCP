"""AT4: ``n3ds_home_and_back`` and ``n3ds_restart`` (T12, T13, T23) through the real gate, the real client and the socket-level stub.

No test sleeps: ``comeback._wait`` is replaced, and the stub's frame word is frozen or freed by the fake guard's ``on_play``."""

from __future__ import annotations

import pytest

from tests.appprobe_support import ProbeManifest, Sym
from tests.fakes.files import BOOT_PATH
from tests.fakes.gdb import StubProcess, gdb_calibration, gdb_rig
from tests.next_app_support import next_app_rig
from tests.server_helpers import Harness
from tests.test_launch_link import counts, hooks
from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config
from threeds_mcp.gdb import comeback
from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.gdb.client import HaltExpired
from threeds_mcp.input import input_specs
from threeds_mcp.input.tools import MAX_GAP_MS, play_budget
from threeds_mcp.server.app import assemble
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio
BOOT_2 = "build_id=TESTBUILD1\nstart_ms=2\ng_frame_addr=0x100000\ng_build_id_addr=0x110000\n\n"
BOOT_5 = BOOT_2.replace("start_ms=2", "start_ms=5")
FLAGS = ("gdb_attach", "link_launch_app")


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(comeback, "_wait", wait)
    return waits


def manifest(**over) -> ProbeManifest:
    fields = dict(
        name="testapp", title_id="000400000F3DE700", process_name="0MCPTEST", logs=(BOOT_PATH,), build_id_symbol="g_build_id",
        frame_symbol="g_frame", regions=((0x100000, 0x40000),), probe=False,
        symbols=(Sym("g_frame", 4, "u32"), Sym("g_build_id", 32)),
    )  # fmt: skip
    return ProbeManifest(**{**fields, **over})


def seed(g, boot: str = BOOT_2, **over) -> None:
    g.rig.files.files[BOOT_PATH] = boot.encode()
    g.rig.manifests._by_name = {"testapp": manifest(**over)}  # noqa: SLF001


def harness(g, extra) -> Harness:
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))  # ``home_script`` reads the menu combo from console.toml
    registry, gate = assemble(
        g.rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=[*input_specs(), *extra], directory=state_dir(),
    )  # fmt: skip
    return Harness(g.rig, registry, gate, registry.build_mcp())


def comeback_tools(g, **kw):
    arming = LaunchArming(g.client, None)
    return comeback.build_comeback_tools(g.client, g.rig.console.calibration, arming, **kw)


# ---- T12: HOME and back
async def test_home_and_back_is_ok_when_the_frames_stop_then_run_again(isolated_env, no_waiting):
    async with gdb_rig(state_dir()) as g:
        seed(g)
        g.stub.frame_ticks = True
        h = harness(g, comeback_tools(g))
        at_play: list[int] = []

        async def on_play(guard, number):
            at_play.append(len(no_waiting))
            g.stub.frame_ticks = number == 2  # the first HOME freezes the app, the second frees it

        g.rig.guard.on_play = on_play
        text = await h.text("n3ds_home_and_back", app="testapp", away_s=7)
        assert text.startswith("OK") and '"start_ms": 2' in text and '"away_ms": 7000' in text and '"pid": 42' in text, text
        assert len(g.rig.guard.plays) == 2 and 7 in no_waiting
        assert [no_waiting[at] for at in at_play] == [comeback.CLOSE_HOME_SETTLE_S] * 2  # a settle wait follows each HOME
        assert g.rig.guard.latch_calls == []


async def test_a_home_that_does_not_take_is_failed_with_one_press_and_no_latch(isolated_env):
    async with gdb_rig(state_dir()) as g:
        seed(g)
        g.stub.frame_ticks = True  # the frames keep advancing after the press
        h = harness(g, comeback_tools(g))
        text = await h.text("n3ds_home_and_back", app="testapp")
        assert text.startswith("FAILED expect_failed") and "HOME did not take" in text and "1 HOME press " in text, text
        assert len(g.rig.guard.plays) == 1 and g.rig.guard.latch_calls == []
        assert not (await h.text("n3ds_status")).count("LATCH")


async def test_an_app_not_advancing_is_refused_and_nothing_is_pressed(isolated_env):
    async with gdb_rig(state_dir()) as g:
        seed(g)  # frame_ticks off: the word stands still
        text = await harness(g, comeback_tools(g)).text("n3ds_home_and_back", app="testapp")
        assert text.startswith("REFUSED app_not_running") and g.rig.guard.plays == []


async def test_a_short_pause_of_the_frame_counter_is_not_proof_that_home_took(isolated_env, monkeypatch):
    async with gdb_rig(state_dir()) as g:
        seed(g)
        g.stub.frame_ticks = True
        waits: list[float] = []

        async def wait(seconds: float) -> None:  # the app pauses to load, then moves again before a second has passed
            waits.append(seconds)
            if len(waits) == 3:  # the settle wait, then two look gaps
                g.stub.frame_ticks = True

        monkeypatch.setattr(comeback, "_wait", wait)

        async def on_play(guard, number):
            g.stub.frame_ticks = False  # the pause starts with the press

        g.rig.guard.on_play = on_play
        text = await harness(g, comeback_tools(g)).text("n3ds_home_and_back", app="testapp")
        assert text.startswith("FAILED expect_failed") and "HOME did not take" in text, text
        assert len(g.rig.guard.plays) == 1 and g.rig.guard.latch_calls == []  # no second press on a pause


async def test_a_start_ms_that_cannot_be_read_is_not_proof_of_the_same_run(isolated_env):
    async with gdb_rig(state_dir()) as g:
        seed(g, "build_id=TESTBUILD1\ng_frame_addr=0x100000\ng_build_id_addr=0x110000\n\n")  # no start_ms line
        g.stub.frame_ticks = True

        async def on_play(guard, number):
            g.stub.frame_ticks = number == 2

        g.rig.guard.on_play = on_play
        text = await harness(g, comeback_tools(g)).text("n3ds_home_and_back", app="testapp")
        assert text.startswith("FAILED expect_failed") and "not proven to be the same run" in text, text


async def test_the_frames_standing_still_at_the_home_menu_are_failed_and_not_settled(isolated_env):
    async with gdb_rig(state_dir()) as g:
        seed(g)
        g.stub.frame_ticks = True

        async def on_play(guard, number):
            g.stub.frame_ticks = False  # neither press brings the frames back

        g.rig.guard.on_play = on_play
        h = harness(g, comeback_tools(g))
        text = await h.text("n3ds_home_and_back", app="testapp")
        assert text.startswith("FAILED expect_failed") and "still at the HOME menu" in text and "2 HOME presses" in text, text
        assert "the next input goes to the HOME menu" in text and g.rig.guard.latch_calls == []
        assert len(g.rig.guard.plays) == 2


async def test_another_pid_or_start_ms_is_failed_as_started_anew(isolated_env):
    async with gdb_rig(state_dir()) as g:
        seed(g)
        g.stub.frame_ticks = True

        async def on_play(guard, number):
            g.stub.frame_ticks = number == 2
            if number == 2:
                g.rig.files.files[BOOT_PATH] = BOOT_5.encode()  # the boot file of a new start

        g.rig.guard.on_play = on_play
        text = await harness(g, comeback_tools(g)).text("n3ds_home_and_back", app="testapp")
        assert text.startswith("FAILED expect_failed") and "started anew" in text, text
        assert g.rig.guard.latch_calls == []  # the frames advance: settled


async def test_a_second_home_refused_after_the_first_is_unknown_and_latches(isolated_env):  # T23
    async with gdb_rig(state_dir()) as g:
        seed(g)
        g.stub.frame_ticks = True
        h = harness(g, comeback_tools(g))

        async def on_play(guard, number):
            g.stub.frame_ticks = False
            h.gate.link.due = "the console link was lost"  # the next play is refused HEALTH_DUE

        g.rig.guard.on_play = on_play
        text = await h.text("n3ds_home_and_back", app="testapp")
        assert text.startswith("LATCH SET") and "UNKNOWN health_due" in text and "one HOME sent" in text, text
        assert len(g.rig.guard.plays) == 1 and g.rig.guard.latch_calls


async def test_a_refused_read_after_a_press_is_unknown_naming_the_presses(isolated_env):
    async with gdb_rig(state_dir()) as g:
        seed(g)
        g.stub.frame_ticks = True
        h = harness(g, comeback_tools(g))

        async def on_play(guard, number):
            g.rig.manifests._by_name = {"testapp": manifest(frame_symbol="")}  # noqa: SLF001 - the next frame read is refused

        g.rig.guard.on_play = on_play
        text = await h.text("n3ds_home_and_back", app="testapp")
        assert text.startswith("LATCH SET") and "UNKNOWN bad_argument" in text and "1 HOME press " in text, text
        assert "suspended" in text and g.rig.guard.latch_calls


async def test_away_s_outside_one_to_sixty_is_refused_before_anything(isolated_env):
    async with gdb_rig(state_dir()) as g:
        seed(g)
        h = harness(g, comeback_tools(g))
        for bad in (0, 61):
            assert (await h.text("n3ds_home_and_back", app="testapp", away_s=bad)).startswith("REFUSED bad_argument")
        assert g.rig.guard.plays == [] and g.stub.sent("vAttach") == []


async def test_the_budget_is_a_function_of_away_s_and_covers_both_presses(isolated_env):
    async with gdb_rig(state_dir()) as g:
        seed(g)
        spec = next(s for s in comeback_tools(g) if s.name == "n3ds_home_and_back")
        home = play_budget([199, MAX_GAP_MS]).deadline_s
        reads = 10.0 + 30.0 + 10 * (0.5 + 1.0) + 1.0  # rsp 1.0 s, halt 0.5 s in the rig's calibration
        fixed = 2 * home + 2 * 1.5 + reads + 2 * 1.0 + 3 * 0.35 + 2.0
        assert spec.budget_for({"away_s": 60}).deadline_s == pytest.approx(60 + fixed)
        assert spec.budget_for({"away_s": 1}).deadline_s == pytest.approx(1 + fixed)
        assert spec.requires_flag == "gdb_attach"


async def test_the_tools_are_hidden_without_their_flags(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=())) as g:
        assert not {"n3ds_home_and_back", "n3ds_restart"} & set(harness(g, comeback_tools(g)).registry.names())
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=("gdb_attach",))) as g:
        names = set(harness(g, comeback_tools(g)).registry.names())
        assert "n3ds_home_and_back" in names and "n3ds_restart" not in names


async def test_a_halt_that_expires_after_the_first_home_with_frames_still_is_unknown(isolated_env, monkeypatch):
    async with gdb_rig(state_dir()) as g:
        seed(g)
        g.stub.frame_ticks = True

        async def expired(*_args):
            raise HaltExpired(1.0, True)

        monkeypatch.setattr(comeback, "_stood_still", expired)

        async def on_play(guard, number):
            g.stub.frame_ticks = False

        g.rig.guard.on_play = on_play
        text = await harness(g, comeback_tools(g)).text("n3ds_home_and_back", app="testapp")
        assert text.startswith("LATCH SET") and "UNKNOWN deadline" in text and "not proven running again" in text, text
        assert len(g.rig.guard.plays) == 1 and g.rig.guard.latch_calls


async def test_a_second_home_that_answers_not_ok_is_failed_play_failed(isolated_env):
    async with gdb_rig(state_dir()) as g:
        seed(g)
        g.stub.frame_ticks = True

        async def on_play(guard, number):
            g.stub.frame_ticks = False
            guard.fail_next = 1 if number == 2 else 0

        g.rig.guard.on_play = on_play
        text = await harness(g, comeback_tools(g)).text("n3ds_home_and_back", app="testapp")
        assert text.startswith("FAILED play_failed") and "2 HOME presses sent" in text, text


# ---- T13: restart, the start half
async def restart_rig(tmp_path, monkeypatch, *, listed: bool, new_boot: str | None):
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        g = rig.g
        seed(g)
        g.stub.frame_ticks = True
        c = counts()
        base = hooks(rig, c)

        async def launch_app(s, title, catch):
            c["launch"].append((title, catch))
            if new_boot is not None:
                g.rig.files.files[BOOT_PATH] = new_boot.encode()  # the app writes its boot file as it starts
            return await rig.frame(caught=False)()

        if listed:
            g.stub.processes.append(StubProcess(77, "0MCPTEST"))
        g.stub.processes[:] = [p for p in g.stub.processes if p.name != "0MCPTEST" or listed]
        link = type(base)(base.owned, base.arm, base.disarm, launch_app, base.close_app)
        arming = LaunchArming(rig.client, link)
        h = harness(g, comeback.build_comeback_tools(rig.client, g.rig.console.calibration, arming, link))
        yield h, c, g


async def test_restart_is_ok_when_the_start_ms_changed(isolated_env, tmp_path, monkeypatch):
    async for h, c, g in restart_rig(tmp_path, monkeypatch, listed=False, new_boot=BOOT_5):
        text = await h.text("n3ds_restart", app="testapp")
        assert text.startswith("OK") and '"start_ms": 5' in text and '"build_id": "TESTBUILD1"' in text and '"pid": 77' in text, text
        assert len(c["launch"]) == 1 and c["launch"][0][1] is False and c["close"] == []


async def test_restart_with_the_app_listed_is_refused_and_sends_nothing(isolated_env, tmp_path, monkeypatch):
    async for h, c, g in restart_rig(tmp_path, monkeypatch, listed=True, new_boot=BOOT_5):
        text = await h.text("n3ds_restart", app="testapp")
        assert text.startswith("REFUSED close_from_home") and "close it from HOME" in text, text
        assert c["launch"] == [] and c["close"] == [] and g.rig.guard.plays == []


async def test_restart_with_the_same_boot_text_is_failed(isolated_env, tmp_path, monkeypatch):
    async for h, c, g in restart_rig(tmp_path, monkeypatch, listed=False, new_boot=None):
        text = await h.text("n3ds_restart", app="testapp")
        assert text.startswith("FAILED expect_failed") and "boot file did not change" in text, text
        assert len(c["launch"]) == 1


async def test_restart_with_a_new_start_ms_and_still_frames_is_failed(isolated_env, tmp_path, monkeypatch):
    async for h, c, g in restart_rig(tmp_path, monkeypatch, listed=False, new_boot=BOOT_5):
        g.stub.frame_ticks = False
        text = await h.text("n3ds_restart", app="testapp")
        assert text.startswith("FAILED expect_failed") and "frame counter does not advance" in text, text


async def test_restart_polls_one_second_apart_for_at_most_twenty_reads(isolated_env, tmp_path, monkeypatch, no_waiting):
    async for h, c, g in restart_rig(tmp_path, monkeypatch, listed=False, new_boot=None):
        await h.text("n3ds_restart", app="testapp")
        assert no_waiting == [1.0] * (comeback.RESTART_POLL_MAX - 1)


async def test_restart_checks_the_target_like_launch(isolated_env, tmp_path, monkeypatch):
    async for h, c, g in restart_rig(tmp_path, monkeypatch, listed=False, new_boot=BOOT_5):
        assert (await h.text("n3ds_restart", app="nosuch")).startswith("REFUSED")
        assert c["launch"] == []


def test_the_copied_link_step_agrees_with_the_launch_tool():
    from threeds_mcp.gdb import tools

    assert comeback.LINK_STEP_S == tools.LINK_STEP_S
    assert Refused and Reason  # imported for the reasons the tests name


# ---- the second HOME asks only for the lease of what is still ahead
def _runs_down_the_lease(monkeypatch, g, *, drop_to: float | None = None) -> None:
    """Each wait of the tool takes that long from the guard's lease; ``drop_to``: the lease the away time leaves."""

    async def wait(seconds: float) -> None:
        g.rig.guard.lease_s -= seconds
        if drop_to is not None and seconds == 60:
            g.rig.guard.lease_s = drop_to

    monkeypatch.setattr(comeback, "_wait", wait)


async def _home_and_back_with_a_lease(g, monkeypatch, over_s: float, **kw) -> tuple[Harness, str]:
    seed(g)
    g.stub.frame_ticks = True
    tools = comeback_tools(g)
    spec = next(s for s in tools if s.name == "n3ds_home_and_back")
    g.rig.guard.lease_s = spec.budget_for({"away_s": 60}).lease_required_s + over_s

    async def on_play(guard, number):
        g.stub.frame_ticks = number == 2

    g.rig.guard.on_play = on_play
    _runs_down_the_lease(monkeypatch, g, **kw)
    h = harness(g, tools)
    return h, await h.text("n3ds_home_and_back", app="testapp", away_s=60)


@pytest.mark.parametrize("over_s", [0, 59])
async def test_a_lease_that_was_enough_at_the_start_is_enough_for_the_second_home(isolated_env, monkeypatch, over_s):
    async with gdb_rig(state_dir()) as g:
        _h, text = await _home_and_back_with_a_lease(g, monkeypatch, over_s)
        assert text.startswith("OK"), text
        assert len(g.rig.guard.plays) == 2 and g.rig.guard.latch_calls == []


async def test_a_lease_that_ran_out_during_the_away_time_is_still_unknown(isolated_env, monkeypatch):
    async with gdb_rig(state_dir()) as g:
        _h, text = await _home_and_back_with_a_lease(g, monkeypatch, 0, drop_to=5.0)
        assert "UNKNOWN lease_short" in text and g.rig.guard.latch_calls, text
        assert len(g.rig.guard.plays) == 1


@pytest.mark.parametrize("after", [0, 1, 2])
async def test_a_read_that_fails_after_a_home_press_is_unknown_and_latches(isolated_env, monkeypatch, after):
    """``after``: the number of HOME presses sent when the debugger stops answering; before any press it is as before."""
    async with gdb_rig(state_dir()) as g:
        seed(g)
        g.stub.frame_ticks = True
        real = comeback.front.read_frame

        async def read(*args):
            if len(g.rig.guard.plays) >= after:
                raise comeback.GdbError("the debugger did not answer")
            return await real(*args)

        monkeypatch.setattr(comeback.front, "read_frame", read)

        async def on_play(guard, number):
            g.stub.frame_ticks = False

        g.rig.guard.on_play = on_play
        text = await harness(g, comeback_tools(g)).text("n3ds_home_and_back", app="testapp")
        assert len(g.rig.guard.plays) == after, text
        if after:
            assert text.startswith("LATCH SET") and "UNKNOWN gdb_unavailable" in text and "may be suspended" in text, text
            assert g.rig.guard.latch_calls
        else:
            assert text.startswith("FAILED gdb_unavailable") and g.rig.guard.latch_calls == [], text
