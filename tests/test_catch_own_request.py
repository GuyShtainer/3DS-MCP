"""The caught app's own file requests (Luma's HIO, ``F<func>,..``) and the pauses, reads and ends that cross them.

Luma halts the app when it passes a request on (gdb/debug.c GDB_HandleDebugEvents) and the answer, ``F<n>``, is what resumes it
(gdb/hio.c). A ``\\x03`` that finds the app halted so is answered with a bare ``S02``. A ``c`` in that state would run the app on with
its request unanswered, so exactly one packet may let it go: the answer.

``RequestStub`` keeps that state. The order of the packets is set by what the stub sends before it takes the next one, never by time.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests import catch_support
from tests.catch_support import Rig, catch_rig, run_session
from tests.fakes.gdb import FakeRspStub
from tests.test_catch_packet_groups import until, waiting
from threeds_mcp.gdb.catch import CatchSession

pytestmark = pytest.mark.anyio

TEXT_AT = 0x300000
TEXT = b"hello from the app"
READ = f"m{TEXT_AT:x},{len(TEXT):x}"  # what the session reads to answer the request
ANSWER = f"F{len(TEXT):x}"


class RequestStub(FakeRspStub):
    """The app's own request as Luma keeps it: who halted the app and what may resume it."""

    def __init__(self) -> None:
        super().__init__()
        self.memory[TEXT_AT] = TEXT
        self.s02_when_stopped = True
        self.on_request = False
        self.resumes: list[str] = []  # every packet that let a halted app go, in order
        self.wrong: list[str] = []  # a c while the request is open, an answer with no open request
        self.ask_after_the_c = False  # the app prints as soon as the next c has run it
        self.held: tuple[str, Callable[[], Awaitable[None]]] | None = None  # (packet, what must happen before its reply goes out)

    async def ask(self) -> None:
        """The app prints: its request is on the wire and it is halted until the answer."""
        self.on_request = self._halted = True
        await self.push_hio("write", "1", f"{TEXT_AT:x}", f"{len(TEXT):x}")

    async def _answer(self, stream: Any, payload: bytes, held: Any) -> Any:
        packet = payload.decode()
        if self.held is not None and packet == self.held[0]:
            _packet, wait = self.held
            self.held = None
            await wait()
        if packet[:1] == "F":  # no reply; the answer resumes the app
            self._let_go(packet, allowed=self.on_request)
            return None, held
        if packet == "c":
            self._let_go(packet, allowed=not self.on_request)
            if self.ask_after_the_c:
                self.ask_after_the_c = False
                await self.ask()
                return None, held  # the fake's own c would mark the app as running again
        elif packet[:1] == "D":
            self.on_request = False  # GDB_DetachFromProcess drops the request and continues the app
        return await super()._answer(stream, payload, held)

    def _let_go(self, packet: str, *, allowed: bool) -> None:
        self.on_request = self._halted = False
        (self.resumes if allowed else self.wrong).append(packet)


@asynccontextmanager
async def request_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Rig, Any]]:
    """A running caught app on a ``RequestStub``; ``resumes`` starts empty."""
    monkeypatch.setattr(catch_support, "FakeRspStub", RequestStub)
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        stub: Any = rig.stub
        stub.resumes.clear()
        yield rig, stub


def ask_before(session: CatchSession, stub: RequestStub, packet: str) -> None:
    """The app's request reaches the wire just before the session's next ``packet`` does."""
    send = session._send  # noqa: SLF001

    async def ask_then_send(out: bytes | str) -> None:
        if out == packet:
            session._send = send  # type: ignore[method-assign]  # noqa: SLF001
            await stub.ask()
        await send(out)

    session._send = ask_then_send  # type: ignore[method-assign]  # noqa: SLF001


def printed(session: CatchSession) -> list[str]:
    return [row["text"] for row in session.log.tail if row["kind"] == "stdout"]


async def _read(session: CatchSession) -> None:
    assert await session.read(0x100000, 4) == (7).to_bytes(4, "little")


async def _snapshot(session: CatchSession) -> None:
    taken = await session.snapshot_interrupted()  # the stop names no thread: every thread is read by its id
    assert taken is not None and [t["registers"]["sp"] for t in taken[1]] == [catch_support.STACK_BASE]


async def _osdata(session: CatchSession) -> None:
    assert "0MCPTEST" in await session.osdata()


async def _sample(session: CatchSession) -> None:
    assert (await session.sample_interrupted(None, 0, None, lambda: True)).outcome == "skipped"


@pytest.mark.parametrize("pause", [_read, _snapshot, _osdata, _sample])
async def test_a_pause_that_finds_the_app_in_its_request_lets_the_answer_resume_it(tmp_path, monkeypatch, pause) -> None:
    async with request_rig(tmp_path, monkeypatch) as (rig, stub):
        session = rig.session
        ask_before(session, stub, "\x03")
        await pause(session)
        assert session.state == "running" and session.ended is None
        await until(lambda: bool(stub.resumes or stub.wrong))
        assert (stub.resumes, stub.wrong, printed(session)) == ([ANSWER], [], [TEXT.decode()])
        await _read(session)  # the next pause is an ordinary one: T02, and its own c
        await until(lambda: len(stub.resumes) == 2)
        assert (stub.resumes, stub.wrong, rig.latches) == ([ANSWER, "c"], [], [])


async def test_a_request_after_the_pause_is_answered_after_the_c(tmp_path, monkeypatch) -> None:
    """The other order: our halt came first, so Luma passes the request on only once the ``c`` has run the app."""
    async with request_rig(tmp_path, monkeypatch) as (rig, stub):
        stub.ask_after_the_c = True
        await _read(rig.session)
        await until(lambda: len(stub.resumes) == 2)
        assert (stub.resumes, stub.wrong, printed(rig.session)) == (["c", ANSWER], [], [TEXT.decode()])
        assert rig.session.state == "running" and rig.session.ended is None and rig.latches == []


async def test_a_pause_waits_for_the_answer_that_is_on_its_way(tmp_path, monkeypatch) -> None:
    """The session is reading the printed text when a tool wants to pause the app: the ``\\x03`` goes out after the answer."""
    async with request_rig(tmp_path, monkeypatch) as (rig, stub):
        session = rig.session
        reached = anyio.Event()

        async def the_pause_waits() -> None:
            reached.set()
            await until(lambda: waiting(session) > 0 or "\x03" in session.sent)

        stub.held = (READ, the_pause_waits)
        await stub.ask()
        with anyio.fail_after(5):
            await reached.wait()
            await _read(session)
        await until(lambda: len(stub.resumes) == 2)
        assert (stub.resumes, stub.wrong, printed(session)) == ([ANSWER, "c"], [], [TEXT.decode()])
        assert session.ended is None and rig.latches == []


@pytest.mark.parametrize(("kill", "packet"), [(False, "D;"), (True, "\x03")])
async def test_an_end_that_crosses_a_request_is_a_clean_end(tmp_path, monkeypatch, kill, packet) -> None:
    """The detach (or the kill) lets go of the request too; an ``m`` for its text after that would find no process."""
    async with request_rig(tmp_path, monkeypatch) as (rig, stub):
        session = rig.session
        ask_before(session, stub, packet if kill else f"D;{session.pid:x}")
        assert await session.end(kill=kill) == ("killed" if kill else "detached")
        assert session.ended is not None and session.ended.result == "ok" and rig.latches == []
        assert READ not in stub.received and stub.wrong == [] and stub.resumes == []


async def test_a_cancelled_step_that_finds_a_request_stays_stopped_until_the_continue(tmp_path, monkeypatch) -> None:
    async with request_rig(tmp_path, monkeypatch) as (rig, stub):
        session = rig.session
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(session.continue_and_wait)
            await until(lambda: stub.resumes == ["c"])
            ask_before(session, stub, "\x03")
            tasks.cancel_scope.cancel()
        assert (session.state, session.kind) == ("stopped", "interrupt") and stub.resumes == ["c"]
        await session.continue_()
        await until(lambda: len(stub.resumes) == 2)
        assert (stub.resumes, stub.wrong, session.state) == (["c", ANSWER], [], "running")
