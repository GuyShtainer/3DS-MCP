"""C1-B (bug 4): continue and catch_end past the deliberate ``svcBreak``.

Luma reports a user break with the pc AT the ``svc 0x3c`` (debug.c:575-579), so a bare ``c`` re-executes it and stops again. The
session moves the pc past it with ``P`` (regs.c:102-150), only for a user break (r0 == 2) at an aligned pc that holds the svc.
The fake is a ``FakeRspStub`` subclass that copies Luma's ``P`` rules; it lives here so ``tests/fakes/*`` stays as it is.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager

import anyio
import pytest

from tests import catch_support
from tests.catch_support import catch_client
from tests.fakes import gdb as fakes_gdb
from tests.fakes.gdb import FakeRspStub
from tests.h1_support import reply_once
from tests.kit6_support import caught, kit_tools, make_source
from threeds_mcp.gdb.catch import packet_allowed
from threeds_mcp.server.results import Failed, Reason, Refused, Unknown

pytestmark = pytest.mark.anyio

FLAGS = ("gdb_attach", "gdb_kill", "link_launch_app", "gdb_break")
SVC_PC = 0x00117D04
ARM_SVC = (0xEF00003C).to_bytes(4, "little")
THUMB_SVC = (0xDF3C).to_bytes(2, "little")
_P_RE = re.compile(r"P([0-9a-f]+)=([0-9a-f]+)")


def _word(value: int) -> str:
    return value.to_bytes(4, "little").hex()  # the fake's own convention (``push_fault``)


class SvcStub(FakeRspStub):
    """Luma's ``P`` and the svc re-execution. ``self.pc`` is the app's pc; it re-stops while it is still ``svc_pc``."""

    def __init__(self) -> None:
        super().__init__()
        self.svc_pc: int | None = None
        self.r0 = 2
        self.cpsr = 0x60000010
        self.p_reply: bytes | None = None  # None: Luma's rules; else this answer, nothing changed
        self.readback_pc: int | None = None  # ``g`` lies about the pc (a P that did not stick)
        self.always_restop = False
        self.drop_on_p = False
        self.drop_on_c = False  # the link breaks right after the c (a loss during the watch)

    def svc_reply(self) -> bytes:
        pid = self.attached.pid if self.attached else 1
        regs = f"0:{_word(self.r0)};" + "".join(f"{i:x}:{_word(0)};" for i in range(1, 13))
        regs += f"d:{_word(0x200000)};e:{_word(0)};f:{_word(self.svc_pc or 0)};19:{_word(self.cpsr)};"
        return f"T02thread:p{pid:x}.{pid:x};core:0;{regs}".encode()

    async def _answer(self, stream, payload, held):  # type: ignore[no-untyped-def]
        if payload.startswith(b"P"):
            if self.drop_on_p:
                await self.drop_connections()
                return None, held
            if self.p_reply is not None:
                return self.p_reply, held
            match = _P_RE.fullmatch(payload.decode())
            if match is None or len(match.group(2)) != 8:  # regs.c:111-129: exactly 8 hex digits, little endian
                return b"E16", held
            if int(match.group(1), 16) == 0xF:
                self.pc = int.from_bytes(bytes.fromhex(match.group(2)), "little")
            return b"OK", held
        if payload == b"g" and self.svc_pc is not None:
            pc = self.pc if self.readback_pc is None else self.readback_pc
            text = f"0:{_word(self.r0)}"[2:] + _word(0) * 12 + _word(0x200000) + _word(0) + _word(pc or 0) + _word(self.cpsr)
            return text.encode(), held
        if payload == b"c" and self.drop_on_c:
            await self.drop_connections()
            return None, held
        if payload == b"c" and self.svc_pc is not None and not self.c_replies and (self.always_restop or self.pc == self.svc_pc):
            self.event("continue")
            self.resumed = True
            return self.svc_reply(), held  # the thread re-executes the svc: the same stop again
        return await super()._answer(stream, payload, held)


@pytest.fixture(autouse=True)
def _svc_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fakes_gdb, "FakeRspStub", SvcStub)
    monkeypatch.setattr(catch_support, "FakeRspStub", SvcStub)


@asynccontextmanager
async def svc_stop(tmp_path, *, r0=2, pc=SVC_PC, cpsr=0x60000010, code=ARM_SVC):
    """A caught app that ran, then stopped on a user break at ``pc``. Yields ``(rig, specs, live, stub)``."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        stub, live = rig.g.stub, rig.g.client.catch_session
        await anyio.sleep(0.1)  # the launch's own ``c`` is still on its way: it must not meet the svc model
        stub.svc_pc, stub.pc, stub.r0, stub.cpsr = pc, pc, r0, cpsr
        stub.text_blocks[pc] = code
        serial = live._stop_serial  # noqa: SLF001
        await stub.push_stop(stub.svc_reply())
        with anyio.fail_after(3):
            while live.state != "stopped" or live._stop_serial == serial:  # noqa: SLF001
                await anyio.sleep(0.02)
        assert live.kind == "svcbreak"
        yield rig, specs, live, stub


def _wire(stub, mark):
    return [p for p in stub.log[mark:] if p[:1] in "HPgcD" and not p.startswith("qf")]


async def test_continue_steps_the_pc_then_continues(isolated_env, tmp_path) -> None:
    async with svc_stop(tmp_path) as (rig, specs, live, stub):
        mark = len(stub.log)
        result = await specs["n3ds_continue"](None)
        assert not result.is_error and "continued past the svcBreak" in result.text
        tid = f"p{stub.attached.pid:x}.{stub.attached.pid:x}"
        assert _wire(stub, mark) == [f"Hg{tid}", "Pf=087d1100", f"Hg{tid}", "g", "c"]  # 0x117d08, little-endian bytes
        assert live.state == "running" and stub.pc == SVC_PC + 4 and rig.latches == []


async def test_thumb_steps_by_two(isolated_env, tmp_path) -> None:
    async with svc_stop(tmp_path, pc=0x00117D02, cpsr=0x60000030, code=THUMB_SVC) as (_rig, specs, live, stub):
        mark = len(stub.log)
        await specs["n3ds_continue"](None)
        assert "Pf=047d1100" in stub.log[mark:] and live.state == "running"  # 0x117d04


@pytest.mark.parametrize("r0", [0, 1])
async def test_panic_and_assert_breaks_stay_stopped(isolated_env, tmp_path, r0) -> None:
    async with svc_stop(tmp_path, r0=r0) as (_rig, specs, live, stub):
        mark = len(stub.log)
        with pytest.raises(Refused) as exc:
            await specs["n3ds_continue"](None)
        assert exc.value.reason is Reason.CATCH_STOPPED and ("panic" if r0 == 0 else "assert") in exc.value.text
        assert not any(p[:1] in "PcH" for p in stub.log[mark:]) and live.state == "stopped"


@pytest.mark.parametrize(("pc", "cpsr"), [(SVC_PC + 2, 0x60000010), (SVC_PC + 1, 0x60000030)])
async def test_misaligned_pc_stays_stopped(isolated_env, tmp_path, pc, cpsr) -> None:
    """ARM at pc % 4 != 0, Thumb at an odd pc."""
    async with svc_stop(tmp_path, pc=pc, cpsr=cpsr) as (_rig, specs, live, stub):
        mark = len(stub.log)
        with pytest.raises(Refused) as exc:
            await specs["n3ds_continue"](None)
        assert exc.value.reason is Reason.CATCH_STOPPED
        assert not any(p[:1] in "PcH" for p in stub.log[mark:]) and live.state == "stopped"


async def test_word_at_pc_not_an_svc_stays_stopped(isolated_env, tmp_path) -> None:
    """H1-4: the ``m`` went out (and answered), so the answer is FAILED, never REFUSED; no P, c or H follows."""
    async with svc_stop(tmp_path, code=(0xE1A00000).to_bytes(4, "little")) as (_rig, specs, live, stub):
        mark = len(stub.log)
        with pytest.raises(Failed) as exc:
            await specs["n3ds_continue"](None)
        assert exc.value.reason is Reason.CATCH_STOPPED
        assert not any(p[:1] in "PcH" for p in stub.log[mark:]) and live.state == "stopped"


async def test_unreadable_word_at_pc_stays_stopped(isolated_env, tmp_path) -> None:
    """H1-4: the ``m`` answered an error: bytes went out, so FAILED catch_stopped; nothing else is sent."""
    async with svc_stop(tmp_path) as (_rig, specs, live, stub):
        reply_once(stub, b"m", b"E01")
        mark = len(stub.log)
        with pytest.raises(Failed) as exc:
            await specs["n3ds_continue"](None)
        assert exc.value.reason is Reason.CATCH_STOPPED and "could not be read" in exc.value.text
        assert not any(p[:1] in "PcH" for p in stub.log[mark:]) and live.state == "stopped"


async def test_catch_end_steps_continues_then_detaches(isolated_env, tmp_path) -> None:
    async with svc_stop(tmp_path) as (_rig, specs, live, stub):
        mark = len(stub.log)
        result = await specs["n3ds_catch_end"](None)
        assert not result.is_error and "catch ended" in result.text and "killed" not in result.text
        wire = _wire(stub, mark)
        assert wire[1].startswith("Pf=") and wire[-2:] == ["c", f"D;{live.pid:x}"], wire  # the app runs when D goes, no vKill
        assert not any(p.startswith("vKill") for p in stub.log[mark:]) and live.ended is not None and live.ended.result == "ok"


def test_p_packet_is_allowed_only_inside_the_step() -> None:
    assert not packet_allowed("Pf=087d1100")
    assert packet_allowed("Pf=087d1100", pc_write=True)
    for bad in ("P0=087d1100", "Pe=087d1100", "Pf=087d11", "Pf=087d110000", "Pf=087D1100", "G00"):
        assert not packet_allowed(bad, pc_write=True), bad


async def test_p_is_refused_outside_a_svcbreak_step(isolated_env, tmp_path) -> None:
    async with svc_stop(tmp_path) as (_rig, _specs, live, stub):
        mark = len(stub.log)
        with pytest.raises(Refused) as exc:
            await live.request("Pf=087d1100", "any")
        assert exc.value.reason is Reason.CATCH_PACKET and not any(p[:1] == "P" for p in stub.log[mark:])


async def test_p_error_reply_fails_without_latch(isolated_env, tmp_path) -> None:
    async with svc_stop(tmp_path) as (rig, specs, live, stub):
        stub.p_reply = b"E16"
        with pytest.raises(Failed) as exc:
            await specs["n3ds_continue"](None)
        assert exc.value.reason is Reason.CATCH_STOPPED
        assert live.state == "stopped" and live.ended is None and rig.latches == [] and stub.pc == SVC_PC


async def test_readback_mismatch_latches_lost_stopped(isolated_env, tmp_path) -> None:
    async with svc_stop(tmp_path) as (rig, specs, live, stub):
        stub.readback_pc = SVC_PC  # the pc did not move
        mark = len(stub.log)
        with pytest.raises(Unknown) as exc:
            await specs["n3ds_continue"](None)
        assert exc.value.reason is Reason.CATCH_LOST_STOPPED
        with anyio.fail_after(3):
            while not rig.latches:
                await anyio.sleep(0.02)
        assert [r for r, _ in rig.latches] == [Reason.CATCH_LOST_STOPPED] and "c" not in stub.log[mark:]


async def test_transport_break_during_the_step_latches(isolated_env, tmp_path) -> None:
    async with svc_stop(tmp_path) as (rig, specs, _live, stub):
        stub.drop_on_p = True
        with pytest.raises(Unknown):
            await specs["n3ds_continue"](None)
        with anyio.fail_after(3):
            while not rig.latches:
                await anyio.sleep(0.02)
        assert [r for r, _ in rig.latches] == [Reason.CATCH_LOST_STOPPED]


async def test_restop_at_once_is_failed_not_continued(isolated_env, tmp_path) -> None:
    async with svc_stop(tmp_path) as (_rig, specs, live, stub):
        stub.always_restop = True
        with pytest.raises(Failed) as exc:
            await specs["n3ds_continue"](None)
        assert "re-stopped at the same svcBreak" in exc.value.text and live.state == "stopped"


async def test_restop_blocks_catch_end(isolated_env, tmp_path) -> None:
    async with svc_stop(tmp_path) as (_rig, specs, live, stub):
        stub.always_restop = True
        mark = len(stub.log)
        with pytest.raises(Failed) as exc:  # H1-3: the P and c went out, so FAILED, never REFUSED
            await specs["n3ds_catch_end"](None)
        assert exc.value.reason is Reason.CATCH_STOPPED and live.ended is None and not any(p.startswith("D") for p in stub.log[mark:])


async def test_a_different_stop_in_the_window_is_reported_as_that_stop(isolated_env, tmp_path) -> None:
    async with svc_stop(tmp_path) as (_rig, specs, live, stub):
        stub.c_replies = [b"T0bthread:p%x.%x;core:0;" % (stub.attached.pid, stub.attached.pid)]  # a fault right after the c
        result = await specs["n3ds_continue"](None)
        assert "continued, then stopped: fault" in result.text and live.kind == "fault" and live.state == "stopped"


# ---- C1-E finding 1: a catch lost or exited during the 300 ms watch is never "detached" ------------------------------------------------
async def test_catch_end_when_the_link_drops_after_the_c_is_not_ok(isolated_env, tmp_path) -> None:
    async with svc_stop(tmp_path) as (_rig, specs, live, stub):
        stub.drop_on_c = True
        mark = len(stub.log)
        with pytest.raises(Unknown) as exc:
            await specs["n3ds_catch_end"](None)
        assert exc.value.reason in (Reason.CATCH_LOST, Reason.CATCH_LOST_STOPPED) and "lost" in exc.value.text
        assert not any(p.startswith("D") for p in stub.log[mark:]) and live.ended is not None and live.ended.why.startswith("lost")


async def test_continue_when_the_link_drops_after_the_c_goes_through_the_loss_report(isolated_env, tmp_path) -> None:
    async with svc_stop(tmp_path) as (_rig, specs, live, stub):
        stub.drop_on_c = True
        with pytest.raises(Unknown) as exc:
            await specs["n3ds_continue"](None)
        assert exc.value.reason in (Reason.CATCH_LOST, Reason.CATCH_LOST_STOPPED) and live.ended is not None


async def test_catch_end_when_the_app_exits_after_the_c_says_exited_not_detached(isolated_env, tmp_path) -> None:
    async with svc_stop(tmp_path) as (_rig, specs, live, stub):
        stub.c_replies = [b"W00"]
        mark = len(stub.log)
        result = await specs["n3ds_catch_end"](None)
        assert not result.is_error and "exited" in result.text and "detached" not in result.text
        assert not any(p.startswith("D") for p in stub.log[mark:]) and live.ended is not None and live.ended.why == "exited"

