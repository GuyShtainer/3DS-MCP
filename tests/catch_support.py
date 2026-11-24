"""Helpers for the catch-session tests: a ``CatchSession`` on a loopback ``FakeRspStub`` (KIT-PLAN K1 fakes)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio

from tests.fakes.gdb import FakeRspStub
from threeds_mcp.config import state_dir  # noqa: F401 - imported so a test can monkeypatch the state dir
from threeds_mcp.gdb import catchrecord
from threeds_mcp.gdb.catch import CatchSession
from threeds_mcp.gdb.rsp import RspStream
from threeds_mcp.server.results import Reason

STACK_BASE = 0x200000


@dataclass
class Rig:
    stub: FakeRspStub
    session: CatchSession
    latches: list[tuple[Reason, str]] = field(default_factory=list)
    proof_text: str = ""  # what the fake resume proof answers ("" = the frame counter moved)
    proofs: int = 0
    directory: Path | None = None


@asynccontextmanager
async def catch_rig(tmp_path: Path, *, proof_text: str = "", **session_kw: object) -> AsyncIterator[Rig]:
    """A stub with a launched app held by the session (entry stop taken, ``c`` not yet sent) and the reader running."""
    stub = FakeRspStub()
    stub.processes = [p for p in stub.processes if p.name != stub.app_name]  # vRun starts it
    stub.memory[STACK_BASE] = bytes(range(256)) * 64  # 16 KiB of stack above sp
    stub.memory[0x100000] = (7).to_bytes(4, "little") + (1234).to_bytes(4, "little")
    async with stub.serving():
        raw = await anyio.connect_tcp("127.0.0.1", stub.port)
        stream = RspStream(raw)
        await stream.transact("?", 2.0)
        await stream.transact("qSupported:multiprocess+;swbreak+;vContSupported+", 2.0)
        await stream.transact("!", 2.0)
        entry = await stream.transact("vRun;3030;31", 2.0)
        pid = stub.attached.pid  # type: ignore[union-attr]
        rig = Rig(stub, None, directory=tmp_path)  # type: ignore[arg-type]
        rig.proof_text = proof_text

        async def latch(reason: Reason, text: str) -> None:
            rig.latches.append((reason, text))

        async def proof() -> str:
            rig.proofs += 1
            return rig.proof_text

        catchrecord.write("n1", pid, "stopped", directory=tmp_path)
        session = CatchSession(stream, pid=pid, name="0MCPTEST", console_id="n1", latch=latch, proof=proof,
                               run_dir=tmp_path / "run", record_dir=tmp_path, timeout=1.0, halt_budget=1.0, **session_kw)  # type: ignore[arg-type]
        rig.session = session
        async with anyio.create_task_group() as tasks:
            session.bind_spawn(tasks.start_soon)
            session.start(tasks.start_soon)
            await session.on_stop(entry, entry=True)
            try:
                yield rig
            finally:
                with anyio.CancelScope(shield=True):
                    if session.ended is None:
                        await session.stream.aclose()
                tasks.cancel_scope.cancel()


async def run_session(rig: Rig) -> None:
    """Send ``c`` as the launch handover does: the app runs."""
    await rig.session.continue_()
    await anyio.sleep(0.02)


@dataclass
class ClientRig:
    """A real ``GdbClient`` (``g``) with a session over a second connection to the same stub, set as the client's live catch."""

    g: object
    session: CatchSession
    latches: list[tuple[Reason, str]] = field(default_factory=list)


@asynccontextmanager
async def client_with_session(g: object, tmp_path: Path, *, proof_text: str = "") -> AsyncIterator[ClientRig]:
    """Hand-built handover for client-level tests that do not go through ``launch``: vRun on a raw stream, a session on it,
    ``client._catch`` set, the session continued. ``g`` is the ``gdb_rig`` of the test."""
    stub, client = g.stub, g.client  # type: ignore[attr-defined]
    stub.processes = [p for p in stub.processes if p.name != stub.app_name]
    raw = await anyio.connect_tcp("127.0.0.1", stub.port)
    stream = RspStream(raw)
    await stream.transact("?", 2.0)
    await stream.transact("qSupported:multiprocess+;swbreak+;vContSupported+", 2.0)
    await stream.transact("!", 2.0)
    entry = await stream.transact("vRun;3030;31", 2.0)
    pid = stub.attached.pid
    out = ClientRig(g, None)  # type: ignore[arg-type]

    async def latch(reason: Reason, text: str) -> None:
        out.latches.append((reason, text))

    async def proof() -> str:
        return proof_text

    catchrecord.write("n1", pid, "stopped", directory=tmp_path)
    session = CatchSession(stream, pid=pid, name="0MCPTEST", console_id="n1", latch=latch, proof=proof, lock=client._lock,
                           run_dir=tmp_path / "run", record_dir=tmp_path, timeout=1.0, halt_budget=1.0)  # fmt: skip
    out.session = session
    async with anyio.create_task_group() as tasks:
        session.bind_spawn(tasks.start_soon)
        session.start(tasks.start_soon)
        await session.on_stop(entry, entry=True)
        client._catch = session
        client._owned.add("0mcptest")
        await session.continue_()
        await anyio.sleep(0.02)
        try:
            yield out
        finally:
            with anyio.CancelScope(shield=True):
                if session.ended is None:
                    await session.stream.aclose()
            tasks.cancel_scope.cancel()


@asynccontextmanager
async def catch_client(tmp_path: Path, *, spawn: bool = True, flags: tuple[str, ...] = ("gdb_attach", "gdb_kill", "gdb_launch_vrun")) -> AsyncIterator[ClientRig]:
    """A real ``GdbClient`` on a stub with catch wired: deps (latch list, run dir, record dir) and a task group for the reader."""
    from tests.fakes.gdb import gdb_calibration, gdb_rig
    from threeds_mcp.config import state_dir
    from threeds_mcp.gdb.client import CatchDeps

    events: list[str] = []
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=flags), on_event=lambda e, n: events.append(e)) as g:
        g.stub.processes = [p for p in g.stub.processes if p.name != g.stub.app_name]  # vRun starts it
        out = ClientRig(g, None)  # type: ignore[arg-type]
        out.events = events  # type: ignore[attr-defined]

        async def latch(console_id: str, reason: Reason, text: str) -> None:
            out.latches.append((reason, text))

        g.client.configure_catch(CatchDeps(latch=latch, run_dir=lambda: tmp_path / "run", record_dir=tmp_path))
        async with anyio.create_task_group() as tasks:
            if spawn:
                g.client.set_spawn(tasks.start_soon)
            try:
                yield out
            finally:
                session = g.client.catch_session
                with anyio.CancelScope(shield=True):
                    if session is not None and session.ended is None:
                        await session.stream.aclose()
                tasks.cancel_scope.cancel()
