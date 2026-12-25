"""Packets that belong together stay together, whoever else uses the caught app's connection.

Luma keeps ONE selected thread per connection (gdb/thread.c SetThreadId): ``g`` reads it and ``P`` writes it (gdb/regs.c), and a ``c``
clears it (gdb/debug.c GDB_ContinueExecution). It also keeps ONE position in the thread list (gdb/thread.c GDB_SendThreadData). The
background read of a stop runs beside the tools, so its ``Hg`` could land between a tool's ``Hg`` and the packet that needs it.

Each test holds one reply until the second task waits for its turn; from there the session's fair locks give one fixed order. No test
waits for time to pass.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests import catch_support
from tests.catch_support import Rig, catch_rig, run_session
from tests.fakes.gdb import FakeRspStub, frame
from threeds_mcp.gdb.catch import MEM_READ_MAX, STACK_READ_MAX, SVC_ARM, CatchSession
from threeds_mcp.server.results import Failed, Unknown

pytestmark = pytest.mark.anyio

SVC_PC = 0x00117D04
OTHER_PCS = (0x00120000, 0x00130000, 0x00140000)


def _word(value: int) -> str:
    return value.to_bytes(4, "little").hex()


def interrupt_reply(thread: str) -> bytes:
    """Luma's stop reply to a ``\x03``, with ``thread`` as the one that stopped."""
    regs = "".join(f"{i:x}:{_word(0)};" for i in range(15))
    return f"T02thread:{thread};core:0;{regs}f:{_word(SVC_PC)};19:{_word(0x60000010)};".encode()


class ThreadStub(FakeRspStub):
    """Luma's selected thread and thread-list position. Every thread has its own pc."""

    def __init__(self) -> None:
        super().__init__()
        self.pcs: dict[str, int] = {}
        self.stopped_thread = ""  # the thread that stopped (ctx->currentThreadId)
        self.selected_thread = ""  # "" is Luma's 0: the next g or P takes the current thread
        self.running = False
        self.list_left: str | None = None  # None: no list was generated; else the part not yet sent
        self.c_refused = False  # a c answers E01: the app stays stopped, the selected thread is cleared all the same
        self.held: tuple[str, Callable[[], Awaitable[None]]] | None = None  # (packet, what must happen before its reply goes out)

    async def _answer(self, stream: Any, payload: bytes, held: Any) -> Any:
        packet = payload.decode()
        reply = await self._reply(stream, payload, packet, held)
        if self.held is not None and packet == self.held[0]:
            _packet, wait = self.held
            self.held = None
            await wait()
        return reply

    async def _reply(self, stream: Any, payload: bytes, packet: str, held: Any) -> Any:
        if not self.pcs:
            return await super()._answer(stream, payload, held)
        if packet.startswith("Hg"):
            self.selected_thread = packet[2:]
            return b"OK", held
        if packet == "g" or packet.startswith("P"):
            if self.running:
                return b"E01", held  # no registers of a running process
            self.selected_thread = self.selected_thread or self.stopped_thread
            if packet == "g":
                return ("00000000" * 13 + _word(0) * 2 + _word(self.pcs[self.selected_thread]) + _word(0x60000010)).encode(), held
            self.pcs[self.selected_thread] = int.from_bytes(bytes.fromhex(packet.partition("=")[2]), "little")
            return b"OK", held
        if packet == "c":
            self.selected_thread, self.running = "", not self.c_refused
            return b"E01" if self.c_refused else None, held
        if packet == "qfThreadInfo" and self.list_left is None:
            self.list_left = ",".join(self.pcs)
        if packet in ("qfThreadInfo", "qsThreadInfo"):
            if not self.list_left:
                self.list_left = None
                return b"l", held
            listed, self.list_left = self.list_left, ""
            return b"m" + listed.encode(), held
        return await super()._answer(stream, payload, held)

    def event(self, what: str) -> None:
        super().event(what)
        if what == "interrupt":  # a \x03 halts the app and leaves the selected thread alone
            self.running = False

    async def stop(self, *, signal: int, r0: int = 0, sp: int = 0, extra: str = "") -> None:
        """The current thread stops: Luma's ``T`` reply with its registers."""
        self.running = False
        regs = f"0:{_word(r0)};" + "".join(f"{i:x}:{_word(0)};" for i in range(1, 13))
        regs += f"d:{_word(sp)};e:{_word(0)};f:{_word(self.pcs[self.stopped_thread])};19:{_word(0x60000010)};"
        await self._streams[-1].send(frame(f"T{signal:02x}thread:{self.stopped_thread};core:0;{extra}{regs}".encode()))


@pytest.fixture(autouse=True)
def _thread_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catch_support, "FakeRspStub", ThreadStub)


def waiting(session: CatchSession) -> int:
    """How many tasks wait for their turn to send."""
    locks = [session._send_lock, getattr(session, "_group_lock", None)]  # noqa: SLF001
    return sum(lock.statistics().tasks_waiting for lock in locks if lock is not None)


async def until(ready: Callable[[], bool]) -> None:
    with anyio.fail_after(5):
        while not ready():
            await anyio.sleep(0)


@asynccontextmanager
async def threads_rig(tmp_path: Path) -> AsyncIterator[tuple[Rig, ThreadStub, list[str]]]:
    """A running caught app with three other threads and, last in the list, the one that will stop. Yields the ids in list order."""
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        stub: Any = rig.stub
        pid = rig.session.pid
        ids = [f"p{pid:x}.{pid + n:x}" for n in (1, 2, 3, 0)]
        stub.pcs = dict(zip(ids, (*OTHER_PCS, SVC_PC), strict=True))
        stub.stopped_thread, stub.running = ids[-1], True
        stub.text_blocks[SVC_PC] = SVC_ARM.to_bytes(4, "little")
        yield rig, stub, ids


async def beside_the_collect(rig: Rig, stub: ThreadStub, held_packet: str, call: Callable[[], Awaitable[Any]], **stop: Any) -> Any:
    """Stop the app; hold the background read's ``held_packet`` until ``call`` waits behind it. Returns what ``call`` returned once
    the background read has ended too."""
    session = rig.session
    reached = anyio.Event()

    async def second_task_waits() -> None:
        reached.set()
        await until(lambda: waiting(session) > 0)

    stub.held = (held_packet, second_task_waits)
    await stub.stop(**stop)
    with anyio.fail_after(5):
        await reached.wait()
        result = await call()
    await until(lambda: session.stops_collected == 1)
    return result


def recorded_pcs(tmp_path: Path, number: int = 1) -> dict[str, int | None]:
    """Thread id -> the pc in the stop's record (None: no registers)."""
    record = json.loads((tmp_path / "run" / "catch" / f"stop-{number}.json").read_text(encoding="utf-8"))
    return {t["id"]: t.get("registers", {}).get("pc") for t in record["threads"]}


async def test_the_step_past_a_svcbreak_writes_only_the_stopped_threads_pc(tmp_path) -> None:
    async with threads_rig(tmp_path) as (rig, stub, ids):

        async def step() -> None:
            with contextlib.suppress(Unknown):  # a write to another thread fails its read-back; the pcs below say where it went
                await rig.session.step_past_svcbreak()

        await beside_the_collect(rig, stub, "g", step, signal=2, r0=2)
        assert stub.pcs == dict(zip(ids, (*OTHER_PCS, SVC_PC + 4), strict=True))
        assert rig.session.ended is None and rig.latches == []


async def test_a_threads_registers_are_its_own_beside_the_collect(tmp_path) -> None:
    async with threads_rig(tmp_path) as (rig, stub, ids):
        regs = await beside_the_collect(rig, stub, "qsThreadInfo", lambda: rig.session.thread_registers(ids[1]), signal=0x0B)
        assert regs["pc"] == stub.pcs[ids[1]]


async def test_the_collects_last_select_stays_out_of_a_tools_group(tmp_path) -> None:
    async with threads_rig(tmp_path) as (rig, stub, ids):
        last_read = f"m{catch_support.STACK_BASE + STACK_READ_MAX - MEM_READ_MAX:x},{MEM_READ_MAX:x}"  # then only the Hg back is left
        regs = await beside_the_collect(rig, stub, last_read, lambda: rig.session.thread_registers(ids[1]), signal=0x0B, sp=catch_support.STACK_BASE)
        assert regs["pc"] == stub.pcs[ids[1]]


async def test_the_stops_record_holds_each_threads_own_registers(tmp_path) -> None:
    async with threads_rig(tmp_path) as (rig, stub, ids):
        await beside_the_collect(rig, stub, f"Hg{ids[0]}", lambda: rig.session.thread_registers(ids[1]), signal=0x0B)
        assert recorded_pcs(tmp_path) == stub.pcs


async def test_a_continue_waits_for_the_registers_being_read(tmp_path) -> None:
    async with threads_rig(tmp_path) as (rig, stub, ids):
        await beside_the_collect(rig, stub, f"Hg{ids[0]}", rig.session.continue_, signal=5, extra="watch:200000;")
        assert recorded_pcs(tmp_path)[ids[0]] == stub.pcs[ids[0]]


async def test_a_continue_that_waits_for_its_stop_waits_for_them_too(tmp_path) -> None:
    async with threads_rig(tmp_path) as (rig, stub, ids):
        stub.c_refused = True
        answer = await beside_the_collect(rig, stub, f"Hg{ids[0]}", rig.session.continue_and_wait, signal=5, extra="watch:200000;")
        assert answer == (None, b"E01") and recorded_pcs(tmp_path) == stub.pcs


async def test_a_samples_registers_are_its_threads_own_beside_an_old_collect(tmp_path) -> None:
    async with threads_rig(tmp_path) as (rig, stub, ids):
        session = rig.session
        session._sample_n = 1  # noqa: SLF001 - not a refresh turn: the thread list given here is used
        stub.interrupt_reply = interrupt_reply(ids[-1])

        async def continue_and_sample() -> Any:
            await session.continue_()
            return await session.sample_interrupted(ids, 0, None, lambda: True)

        read = await beside_the_collect(rig, stub, f"Hg{ids[0]}", continue_and_sample, signal=5, extra="watch:200000;")
        assert read.outcome == "taken" and {t.tid: t.registers["pc"] for t in read.threads} == stub.pcs


@pytest.mark.parametrize("reader", ["list_threads", "_sample_threads"])
async def test_the_thread_list_is_whole_beside_the_collect(tmp_path, reader) -> None:
    async with threads_rig(tmp_path) as (rig, stub, ids):
        listed = await beside_the_collect(rig, stub, "qXfer:threads:read::0,fff", getattr(rig.session, reader), signal=0x0B)
        assert listed == ids and set(recorded_pcs(tmp_path)) == set(ids)


async def test_a_cancel_inside_a_group_frees_the_next_one(tmp_path) -> None:
    async with threads_rig(tmp_path) as (rig, stub, ids):
        session = rig.session
        cancelled = anyio.Event()
        async with anyio.create_task_group() as tasks:

            async def cancel_the_reader() -> None:
                tasks.cancel_scope.cancel()
                await cancelled.wait()

            stub.held = (f"Hg{ids[1]}", cancel_the_reader)
            await stub.stop(signal=0x0B)
            await until(lambda: session.stops_collected == 1 or stub.held is None)
            tasks.start_soon(session.thread_registers, ids[1])
        cancelled.set()
        with anyio.fail_after(5):
            assert (await session.thread_registers(ids[2]))["pc"] == stub.pcs[ids[2]]
        await until(lambda: session.stops_collected == 1)
        assert session.ended is None and rig.latches == []


async def test_a_stop_inside_a_group_is_collected_after_it(tmp_path) -> None:
    async with threads_rig(tmp_path) as (rig, stub, ids):
        session = rig.session
        await stub.stop(signal=0x0B)
        await until(lambda: session.stops_collected == 1)

        async def another_stop() -> None:
            await stub.stop(signal=0x0B)

        stub.held = (f"Hg{ids[0]}", another_stop)
        with pytest.raises(Failed):
            await session.thread_registers(ids[0])
        await until(lambda: session.stops_collected == 2)
        assert recorded_pcs(tmp_path, 2) == stub.pcs and session.ended is None


async def test_a_continue_that_waited_through_a_loss_says_so_and_the_session_stays_ended(tmp_path) -> None:
    async with threads_rig(tmp_path) as (rig, stub, ids):
        session = rig.session
        stub.held = (f"Hg{ids[0]}", anyio.sleep_forever)  # no reply: the background read's request times out, the session is lost
        await stub.stop(signal=5, extra="watch:200000;")
        await until(lambda: stub.held is None)
        mark = len(session.sent)
        with pytest.raises(Unknown):
            await session.continue_()
        assert "c" not in session.sent[mark:] and session.state == "ended"
        await until(lambda: bool(rig.latches))


def collected(session: CatchSession) -> list[str]:
    """The kind of each background read that ended, in the order they ended."""
    return [row["text"].split()[0] for row in session.log.lines("stops") if " collected: " in row["text"]]


async def test_a_read_that_a_continue_overtakes_keeps_only_its_own_stops_threads(tmp_path) -> None:
    """A continue while the first stop is still being read, then a second stop. What the first read asks after that is answered from the
    second stop, so it ends there and its file says so; each file holds the bytes of its own stop."""
    async with threads_rig(tmp_path) as (rig, stub, ids):
        session = rig.session
        at_the_first_stop = dict(stub.pcs)

        async def second_stop() -> None:
            stub.pcs = {tid: pc + 0x100 for tid, pc in stub.pcs.items()}  # the app ran: every thread is elsewhere now
            await stub.stop(signal=0x0B)

        async def the_continue_waits() -> None:
            stub.held = (f"Hg{ids[1]}", second_stop)  # the first read's next thread
            await until(lambda: waiting(session) > 0)

        mark = len(session.sent)
        stub.held = (f"Hg{ids[0]}", the_continue_waits)
        await stub.stop(signal=5, extra="watch:200000;")
        await until(lambda: stub.held is not None and stub.held[0] == f"Hg{ids[1]}")
        await session.continue_()
        await until(lambda: len(collected(session)) == 2)
        sent = session.sent[mark:]
        assert sent.index("c") < sent.index(f"Hg{ids[1]}")  # the first read went on after the c: its packet was already in the queue
        assert recorded_pcs(tmp_path, 1) == {ids[0]: at_the_first_stop[ids[0]]}
        assert recorded_pcs(tmp_path, 2) == stub.pcs
        first, second = (json.loads((tmp_path / "run" / "catch" / f"stop-{n}.json").read_text(encoding="utf-8")) for n in (1, 2))
        assert (first["kind"], second["kind"]) == ("breakpoint", "fault")
        assert "continued" in first["partial"] and "1 of 4" in first["partial"] and "partial" not in second
        assert [("partial" in row["text"]) for row in session.log.lines("stops") if " collected: " in row["text"]] == [True, False]
        assert session.stops_collected == 2 and session.ended is None and rig.latches == []


async def test_the_last_stop_is_the_newest_one_whichever_read_ends_last(tmp_path) -> None:
    """The first stop's read is inside a long stack when the app goes on and stops again; the second read is short and ends first."""
    async with threads_rig(tmp_path) as (rig, stub, ids):
        session = rig.session
        stub.pcs = {ids[-1]: SVC_PC}  # one thread, the stopped one: its registers come with the stop

        async def second_stop() -> None:
            await until(lambda: waiting(session) > 0)  # the first read's next packet is in the queue behind the c
            await stub.stop(signal=0x0B)  # sp is 0: no stack to read

        async def the_continue_waits() -> None:
            stub.held = ("c", second_stop)
            await until(lambda: waiting(session) > 0)

        stub.held = (f"m{catch_support.STACK_BASE:x},{MEM_READ_MAX:x}", the_continue_waits)
        await stub.stop(signal=5, extra="watch:200000;", sp=catch_support.STACK_BASE)
        await until(lambda: stub.held is not None and stub.held[0] == "c")
        await session.continue_and_wait()
        await until(lambda: len(collected(session)) == 2)
        assert collected(session) == ["fault", "breakpoint"]  # the older stop's read ended last
        assert session.last_summary["kind"] == "fault"
        assert recorded_pcs(tmp_path, 1) == {}  # its one thread was not whole when the app went on


async def _cancelled_list(session: CatchSession, stub: ThreadStub) -> None:
    """A thread list whose caller is cancelled while its first packet is out."""
    cancelled = anyio.Event()
    async with anyio.create_task_group() as tasks:

        async def cancel_the_caller() -> None:
            tasks.cancel_scope.cancel()
            await cancelled.wait()

        stub.held = ("qfThreadInfo", cancel_the_caller)
        tasks.start_soon(session.list_threads)
    cancelled.set()


async def _capped_list(session: CatchSession, stub: ThreadStub) -> None:
    """A thread list that stops at 64 ids, before the stub said it was the end."""
    stub.pcs = {f"p{session.pid:x}.{session.pid + n:x}": SVC_PC for n in range(70)}
    assert len(await session.list_threads()) == 64


@pytest.mark.parametrize("leave_early", [_cancelled_list, _capped_list])
async def test_a_thread_list_left_early_does_not_empty_the_next_one(tmp_path, leave_early) -> None:
    async with threads_rig(tmp_path) as (rig, stub, _ids):
        session = rig.session
        await stub.stop(signal=0x0B)
        await until(lambda: session.stops_collected == 1)
        await leave_early(session, stub)
        with anyio.fail_after(5):
            assert await session.list_threads() == list(stub.pcs)[:64]
        assert session.ended is None and rig.latches == []


async def test_a_thread_list_read_whole_costs_the_next_one_no_packet(tmp_path) -> None:
    async with threads_rig(tmp_path) as (rig, stub, ids):
        session = rig.session
        await stub.stop(signal=0x0B)
        await until(lambda: session.stops_collected == 1)
        for _ in range(2):
            mark = len(session.sent)
            assert await session.list_threads() == ids
            assert session.sent[mark:] == ["qXfer:threads:read::0,fff", "qfThreadInfo", "qsThreadInfo"]


async def test_every_packet_of_a_group_is_sent_by_the_holder_of_the_group_lock(tmp_path) -> None:
    """The rule itself, for the orders the tests above do not force: no select, register, list or continue packet without the lock."""
    async with threads_rig(tmp_path) as (rig, stub, ids):
        session, send = rig.session, rig.session._send  # noqa: SLF001
        seen: set[str] = set()
        without_the_lock: list[str] = []

        async def checked_send(packet: bytes | str) -> None:
            text = packet if isinstance(packet, str) else packet.decode()
            if text in ("g", "c", "qfThreadInfo", "qsThreadInfo") or text.startswith(("Hg", "Pf=")):
                seen.add(text[:2])
                owner = session._group_lock.statistics().owner  # noqa: SLF001
                if owner is None or owner.id != anyio.get_current_task().id:
                    without_the_lock.append(text)
            await send(packet)

        session._send = checked_send  # type: ignore[method-assign]  # noqa: SLF001
        stub.interrupt_reply = interrupt_reply(ids[-1])
        await stub.stop(signal=2, r0=2)
        await until(lambda: session.stops_collected == 1)
        await session.thread_registers(ids[0])
        await session.step_past_svcbreak()
        await session.continue_()
        assert (await session.sample_interrupted([], 0, None, lambda: True)).outcome == "taken"
        assert without_the_lock == [] and seen == {"Hg", "g", "Pf", "qf", "qs", "c"}
