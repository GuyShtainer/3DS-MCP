"""``n3ds_catch_log``, ``n3ds_catch_end``, ``n3ds_catch_attach`` and the status line (KIT-PLAN K1-B, R1.7, R1.9, R1.11, R7)."""

from __future__ import annotations

import dataclasses
from typing import Any

import anyio
import pytest

from tests.catch_support import catch_client
from tests.fakes.gdb import StubProcess
from threeds_mcp.gdb import build_gdb_tools
from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.gdb.catch import Ended
from threeds_mcp.gdb.rawbytes import check_no_raw_bytes
from threeds_mcp.gdb.tools import LinkHooks
from threeds_mcp.server.results import Reason, Refused, Unknown, ok

pytestmark = pytest.mark.anyio


class Hooks:
    """A fake link: counts the ARMs and DISARMs it was asked for."""

    def __init__(self, *, was_on: bool = False) -> None:
        self.was_on, self.arms, self.disarms = was_on, 0, 0

    async def owned(self, session: Any, title: str) -> bool:
        return True

    async def arm(self, session: Any) -> bool:
        self.arms += 1
        return not self.was_on

    async def disarm(self, session: Any) -> str:
        self.disarms += 1
        return ""

    def hooks(self) -> LinkHooks:
        return LinkHooks(self.owned, self.arm, self.disarm)


def tools(rig, hooks: Hooks | None = None, play=None, radio_off=None):
    link = hooks.hooks() if hooks else None
    arming = LaunchArming(rig.g.client, link)
    specs = {s.name: s.fn for s in build_gdb_tools(rig.g.rig.console, rig.g.client, link_hooks=link, arming=arming, play=play, radio_off=radio_off)}
    deps = rig.g.client._catch_deps  # what the wiring does: the session marks, never sends, the DISARM
    rig.g.client.configure_catch(dataclasses.replace(deps, mark_owed=arming.mark_owed, armed_bits=arming.bits))
    return specs, arming


async def _caught(rig, specs) -> None:
    await specs["n3ds_launch"](None, "0MCPTEST", True)


async def _until_ended(rig) -> None:
    with anyio.fail_after(4):
        while rig.g.client.catch_session.ended is None:
            await anyio.sleep(0.02)
        while rig.g.client.catch_session.ended.result == "":  # the loss is marked at once; its resume proof answers later (result "" until then)
            await anyio.sleep(0.02)


# ---- n3ds_catch_log -------------------------------------------------------------------------------------------------------------
async def test_log_not_caught(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, _ = tools(rig)
        with pytest.raises(Refused) as caught:
            await specs["n3ds_catch_log"](None)
        assert caught.value.reason is Reason.NOT_CAUGHT


async def test_log_lines_and_arguments(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, _ = tools(rig)
        await _caught(rig, specs)
        await rig.g.stub.push_output("hello from the app\n")
        await anyio.sleep(0.2)
        result = await specs["n3ds_catch_log"](None, "all", 50, 0)
        assert not result.is_error and "catch: 0MCPTEST running since" in result.text
        assert "; last heard from the console " in result.text.splitlines()[0] + result.text.splitlines()[1]  # as-built m7: an age, not a present fact
        check_no_raw_bytes(result.text)
        for bad in (("nope", 10, 0), ("all", 0, 0), ("all", 5000, 0), ("all", 5, -1)):
            with pytest.raises(Refused) as caught:
                await specs["n3ds_catch_log"](None, *bad)
            assert caught.value.reason is Reason.BAD_ARGUMENT


async def test_log_hides_long_hex(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, _ = tools(rig)
        await _caught(rig, specs)
        await rig.g.stub.push_output("dump " + "ab" * 40 + "\n")
        await anyio.sleep(0.2)
        result = await specs["n3ds_catch_log"](None)
        check_no_raw_bytes(result.text)
        assert "ab" * 40 not in result.text


async def test_log_after_a_latched_loss_is_ok_with_the_loss_line(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, _ = tools(rig)
        await _caught(rig, specs)
        await rig.g.stub.push_fault()  # stopped on a fault, then the socket goes
        await anyio.sleep(0.2)
        await rig.g.stub.drop_socket()
        await _until_ended(rig)
        assert rig.g.client.catch_session.ended.latched  # B1: the latch is the loss's one UNKNOWN; the tool never raises a second
        for _ in range(2):
            result = await specs["n3ds_catch_log"](None)
            assert not result.is_error and result.text.startswith("the catch was lost: lost:")


async def test_log_after_a_failed_latch_write_raises_unknown_once(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, _ = tools(rig)
        await _caught(rig, specs)
        await rig.g.stub.push_fault()
        await anyio.sleep(0.2)
        live = rig.g.client.catch_session

        async def broken(_cid: Any, _reason: Any, _text: Any) -> None:
            raise OSError("no disk")

        live._latch = lambda reason, text: broken(None, reason, text)  # noqa: SLF001
        await rig.g.stub.drop_socket()
        await _until_ended(rig)
        assert not live.ended.latched
        with pytest.raises(Unknown) as caught:
            await specs["n3ds_catch_log"](None)
        assert caught.value.reason is Reason.CATCH_LOST_STOPPED
        assert not (await specs["n3ds_catch_log"](None)).is_error  # once


async def test_log_while_the_resume_proof_is_pending_is_busy(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, _ = tools(rig)
        await _caught(rig, specs)
        live = rig.g.client.catch_session
        live.ended = Ended("lost: x")  # N3: the loss is marked, the proof has not answered
        with pytest.raises(Refused) as caught:
            await specs["n3ds_catch_log"](None)
        assert caught.value.reason is Reason.BUSY


async def test_log_after_loss_failed_when_the_app_runs_on(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, _ = tools(rig)
        await _caught(rig, specs)
        await rig.g.stub.drop_socket()  # running, then lost; the frame counter moves in the fake
        await _until_ended(rig)
        live = rig.g.client.catch_session
        if live.ended.result == "failed":
            result = await specs["n3ds_catch_log"](None)
            assert result.is_error and result.reason is Reason.CATCH_LOST
        else:
            assert live.ended.latched and not (await specs["n3ds_catch_log"](None)).is_error  # B1: the latch was the UNKNOWN


# ---- n3ds_catch_end -------------------------------------------------------------------------------------------------------------
async def test_end_not_caught(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, _ = tools(rig)
        with pytest.raises(Refused) as caught:
            await specs["n3ds_catch_end"](None)
        assert caught.value.reason is Reason.NOT_CAUGHT


async def test_end_running_detaches_and_disarms_once(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        link = Hooks()
        specs, arming = tools(rig, link)
        await _caught(rig, specs)
        assert link.arms == 1 and link.disarms == 0
        result = await specs["n3ds_catch_end"](None)
        assert not result.is_error and "catch ended" in result.text
        assert link.disarms == 1 and arming.bits() == 0
        assert rig.g.stub.sent("D") != [] or rig.g.stub.attached is None


async def test_end_after_a_clean_exit_says_exited(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, _ = tools(rig, Hooks())
        await _caught(rig, specs)
        await rig.g.client.catch_session.end_exited(b"W00")
        result = await specs["n3ds_catch_end"](None)
        assert not result.is_error and "the app exited" in result.text  # N4


async def test_end_stopped_is_refused_without_kill(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, _ = tools(rig)
        await _caught(rig, specs)
        await rig.g.stub.push_fault()
        await anyio.sleep(0.2)
        with pytest.raises(Refused) as caught:
            await specs["n3ds_catch_end"](None)
        assert caught.value.reason is Reason.CATCH_STOPPED


async def test_end_stopped_with_kill(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        link = Hooks()
        specs, _ = tools(rig, link)
        await _caught(rig, specs)
        await rig.g.stub.push_fault()
        await anyio.sleep(0.2)
        result = await specs["n3ds_catch_end"](None, True)
        assert not result.is_error and "killed" in result.text and link.disarms == 1


async def test_end_running_with_kill_if_stopped_is_detached_not_killed(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        link = Hooks()
        specs, _ = tools(rig, link)
        await _caught(rig, specs)  # running
        result = await specs["n3ds_catch_end"](None, True)  # S1
        assert not result.is_error and "killed" not in result.text and link.disarms == 1
        assert rig.g.stub.sent("vKill") == [] and rig.g.stub.sent("D;") != []


async def test_end_kill_needs_the_flag(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=("gdb_attach", "link_launch_app")) as rig:
        specs, _ = tools(rig)
        await _caught(rig, specs)
        with pytest.raises(Refused) as caught:
            await specs["n3ds_catch_end"](None, True)
        assert caught.value.reason is Reason.FLAG_OFF
        assert "power button" in caught.value.text  # S3: the text names a way that works


async def test_end_after_loss_still_owes_the_disarm(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        link = Hooks()
        specs, arming = tools(rig, link)
        await _caught(rig, specs)
        await rig.g.stub.drop_socket()
        await _until_ended(rig)
        assert link.disarms == 0 and arming.left_on  # N4: the loss marked the DISARM, never sent it
        result = await specs["n3ds_catch_end"](None)  # B1: the latch was the UNKNOWN; this is the first call after the clear
        assert not result.is_error and "had already ended" in result.text and "lost" in result.text
        assert link.disarms == 1  # sent exactly once
        again = await specs["n3ds_catch_end"](None)
        assert link.disarms == 1 and again is not None


def _play(rig, *, spawn: bool = True):
    async def play(session: Any, steps: list[dict[str, Any]]):
        if spawn:
            rig.g.stub.processes.append(StubProcess(77, rig.g.stub.app_name))
        return ok("played")

    return play


async def test_attach_new_process_ok(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        link = Hooks()
        specs, arming = tools(rig, link, _play(rig))
        result = await specs["n3ds_catch_attach"](None, "0MCPTEST", [{"tap": 1}])
        assert not result.is_error and "attached" in result.text
        assert rig.g.client.catch_session.pid == 77 and link.arms == 1 and arming.bits() == 1


async def test_attach_preexisting_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        rig.g.stub.processes.append(StubProcess(77, rig.g.stub.app_name))  # ran before the start steps
        specs, _ = tools(rig, None, _play(rig, spawn=False))
        result = await specs["n3ds_catch_attach"](None, "0MCPTEST", [{"tap": 1}])
        assert result.is_error and rig.g.client.catch_session is None  # no NEW process: nothing is attached


async def test_attach_other_run_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        _specs, _ = tools(rig)  # no play service: the start steps cannot be recorded in this run
        with pytest.raises(Refused) as caught:
            await _specs["n3ds_catch_attach"](None, "0MCPTEST", [{"tap": 1}])
        assert caught.value.reason is Reason.BAD_ARGUMENT
        with pytest.raises(Refused) as caught:
            await tools(rig, None, _play(rig))[0]["n3ds_catch_attach"](None, "0MCPTEST", [])
        assert caught.value.reason is Reason.BAD_ARGUMENT


async def test_catch_refused_under_radio_off(isolated_env, tmp_path) -> None:
    """R1.8: while the off-until record is in force, launch(catch=True) and attach are REFUSED catch_wireless_off; a plain launch is not."""
    import time

    from threeds_mcp.server.radiorecord import Record, off_in_force, write_record

    directory = tmp_path / "state"
    async with catch_client(tmp_path) as rig:
        specs, _ = tools(rig, None, _play(rig), radio_off=lambda: off_in_force(directory))
        await specs["n3ds_launch"](None, "0MCPTEST", True)  # no record: caught as always
        assert rig.g.client.catch_session is not None
    async with catch_client(tmp_path) as rig:
        now = time.time()
        write_record(directory, Record(now + 600, 600, now, "ab" * 16, 1, (None, None)))
        specs, _ = tools(rig, None, _play(rig), radio_off=lambda: off_in_force(directory))
        for call in (specs["n3ds_launch"](None, "0MCPTEST", True), specs["n3ds_catch_attach"](None, "0MCPTEST", [{"tap": 1}])):
            with pytest.raises(Refused) as caught:
                await call
            assert caught.value.reason is Reason.CATCH_WIRELESS_OFF and "wireless off" in str(caught.value)
        assert rig.g.client.catch_session is None
        assert not (await specs["n3ds_launch"](None, "0MCPTEST", False)).is_error  # without catch the launch is the route gate's business


# ---- the status line ------------------------------------------------------------------------------------------------------------
async def test_status_line_and_wiring_section(isolated_env, tmp_path) -> None:
    from threeds_mcp.server.wiring import _catch_status

    async with catch_client(tmp_path) as rig:
        specs, arming = tools(rig, Hooks())
        assert _catch_status(rig.g.client, arming) == {}
        await _caught(rig, specs)
        data = _catch_status(rig.g.client, arming)
        assert data["catch"].startswith("catch: 0MCPTEST running since")
        await rig.g.stub.push_fault()
        await anyio.sleep(0.2)
        assert "STOPPED on" in _catch_status(rig.g.client, arming)["catch"]
