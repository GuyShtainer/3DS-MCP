"""The async guard client: against a stub socket (cancel closes it) and against the real guard."""

import json
import os

import anyio
import pytest

from tests.test_guard_engine import type_keys
from tests.test_guard_server import LiveGuard
from threeds_mcp.config import guard_socket_path
from threeds_mcp.guard import KeyHandler, format_screen
from threeds_mcp.script import Step
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE, read_latch

pytestmark = pytest.mark.anyio

PRESS = [Step(("A",), 100)]


async def test_unreachable_guard_never_raises(isolated_env):
    guard = AsyncGuard()
    status = await guard.status()
    assert not status.reachable and "unreachable" in status.error
    outcome = await guard.play(PRESS)
    assert not outcome.ok and not outcome.reached and not outcome.lost
    assert await guard.abort() is False and await guard.latch("n1", "x") is False
    assert (await guard.confirm("q?", "t")).yes is False
    assert await guard.hello(pid=1, name="n", code="ABCD") is False


async def test_cancelling_a_play_closes_the_socket(isolated_env):
    """The guard aborts a script whose client disconnects: the client must really close."""
    seen = {}

    async def serve(stream):
        async with stream:
            seen["request"] = json.loads((await stream.receive(65536)).split(b"\n")[0])
            try:
                await stream.receive(1)  # blocks until the client goes away
            except anyio.EndOfStream:
                seen["eof"] = True

    async with await anyio.create_unix_listener(str(guard_socket_path())) as listener:
        async with anyio.create_task_group() as tg:
            async def serve_one():
                await listener.serve(serve)

            tg.start_soon(serve_one)
            async with anyio.create_task_group() as client_tg:
                client_tg.start_soon(AsyncGuard().play, PRESS)
                with anyio.fail_after(3):
                    while "request" not in seen:
                        await anyio.sleep(0.005)
                client_tg.cancel_scope.cancel()
            with anyio.fail_after(3):
                while "eof" not in seen:
                    await anyio.sleep(0.005)
            tg.cancel_scope.cancel()
    assert seen["request"]["op"] == "play" and seen["eof"] is True


async def test_a_reply_that_never_comes_is_lost_not_unreachable(isolated_env):
    async def serve(stream):
        async with stream:
            await stream.receive(65536)  # read the request, then die without a reply

    async with await anyio.create_unix_listener(str(guard_socket_path())) as listener:
        async with anyio.create_task_group() as tg:
            tg.start_soon(listener.serve, serve)
            outcome = await AsyncGuard().play(PRESS)
            tg.cancel_scope.cancel()
    assert outcome.lost and outcome.reached and not outcome.ok


async def test_against_the_real_guard_before_any_hello(udp_receiver, isolated_env):
    """Wire compatibility with the real guard: protocol 2, no lease, unbound, play refused (not bound)."""
    with LiveGuard(udp_receiver, guard_socket_path()):
        guard = AsyncGuard()
        status = await guard.status()
        assert status.reachable and status.protocol == 2 and status.lease_s is None and not status.bound
        assert status.latch is None
        outcome = await guard.play(PRESS)
        assert not outcome.ok and outcome.reached and not outcome.lost and "bound" in outcome.error.lower()  # strict binding refuses before the lease check
        assert await guard.abort() is True
        assert (await guard.confirm("q?", "t")).yes is False  # not the bound client: a plain no
        assert await guard.hello(pid=1, name="n", code="ABCD") is False  # claimed pid is not the peer pid
        assert await guard.latch("n1", "x") is True


async def test_hello_bind_play_confirm_latch_against_the_real_guard(udp_receiver, isolated_env):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        guard = AsyncGuard()
        assert await guard.hello(pid=os.getpid(), name="3ds-mcp serve", code="KQZT") is True
        assert (await guard.status()).bound is False  # said hello, but the user has not bound it
        handler = KeyHandler(live.engine)
        type_keys(handler, "g5\r")  # the grant prompt names the client and binds it
        status = await guard.status()
        assert status.bound and status.protocol == 2 and status.lease_s and status.lease_s > 0
        outcome = await guard.play(PRESS)
        assert outcome.ok and outcome.reached
        # confirm: the user answers y in the window, after the question has been on screen 300 ms
        async def user_answers() -> None:
            while live.engine.active_confirm() is None:
                await anyio.sleep(0.01)
            format_screen(live.engine, handler)
            await anyio.sleep(0.45)
            handler.handle("y")

        async with anyio.create_task_group() as tg:
            tg.start_soon(user_answers)
            with anyio.fail_after(10):
                assert (await guard.confirm("menu closed?", "n3ds_shot")).yes is True
        assert await guard.latch("n1", "macro died") is True
        status = await guard.status()
        assert status.latch == "macro died"
        refused = await guard.play(PRESS)
        assert not refused.ok and "latched" in refused.error
        await guard.aclose()  # closing the hello connection unbinds
        with anyio.fail_after(3):
            while live.engine.bound_client() is not None:
                await anyio.sleep(0.01)
        assert (await guard.status()).bound is False


async def test_the_gate_refuses_the_real_guard_until_it_is_bound(udp_receiver, isolated_env):
    from tests.server_helpers import build

    h = build()
    h.rig.console.guard = AsyncGuard()
    with LiveGuard(udp_receiver, guard_socket_path()):
        text = await h.text("n3ds_t_press")
    assert "REFUSED guard_not_bound" in text and udp_receiver.drain(0.05) == []  # no packet reached the UDP port


def test_latch_pending_writes_the_record_once(isolated_env):
    guard = AsyncGuard()
    assert read_latch() is None
    guard.latch_pending("n1", "first")
    guard.latch_pending("n1", "second")  # the first reason stands
    record = isolated_env / "st" / PENDING_LATCH_FILE
    assert json.loads(record.read_text())["reason"] == "first" and read_latch() == "first"
