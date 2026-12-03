"""LF-4 test rig: a real ``GdbClient`` on the BASE stub plus a second stub on Luma's next-application port (BASE+3)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio

from tests.catch_support import catch_client
from tests.fakes.gdb import FakeNextAppStub, StubProcess
from threeds_mcp.gdb.client import AppStart, GdbClient

TITLE = "000400000F3DE700"  # the test app's title id (an application: high word 00040000)


@dataclass
class NextAppRig:
    g: object
    next: FakeNextAppStub
    latches: list
    order: list[str] = field(default_factory=list)  # "frame" and "connect" in the order they happened
    closed: int = 0

    @property
    def client(self) -> GdbClient:
        return self.g.client  # type: ignore[attr-defined]

    def frame(self, *, caught: bool = True, pid: int = 77, add_process: bool = True, listed: int | None = None, error: BaseException | None = None):
        """An APP_LAUNCH stand-in: the module starts the app (it appears in the BASE stub's process list) and answers."""

        async def run() -> AppStart:
            self.order.append("frame")
            if error is not None:
                raise error
            if add_process:
                self.g.stub.processes.append(StubProcess(pid, "0MCPTEST"))  # type: ignore[attr-defined]
            if listed is not None:  # the process the module started, listed under a pid the frame did not report (pid unknown)
                self.g.stub.processes.append(StubProcess(listed, "0MCPTEST"))  # type: ignore[attr-defined]
            return AppStart(caught=caught, pid=pid)

        return run

    def close_app(self, *, remove: bool = True, then: bytes | None = None, error: BaseException | None = None):
        """An APP_CLOSE stand-in: the app leaves the list; ``then`` is the ``W``/``X`` Luma pushes on BASE+3."""

        async def run() -> None:
            self.closed += 1
            if error is not None:
                raise error
            if remove:
                self.g.stub.processes[:] = [p for p in self.g.stub.processes if p.name != "0MCPTEST"]  # type: ignore[attr-defined]
            if then is not None:
                await self.next.app_exits(then)

        return run


@asynccontextmanager
async def next_app_rig(tmp_path: Path, monkeypatch, *, flag: bool = True) -> AsyncIterator[NextAppRig]:
    """``link_launch_app`` is on (a cleared flag in the calibration); the BASE+3 connection goes to the second stub."""
    nxt = FakeNextAppStub()
    async with nxt.serving(), catch_client(tmp_path, flags=("gdb_attach", "link_launch_app") if flag else ("gdb_attach",)) as rig:
        out = NextAppRig(rig.g, nxt, rig.latches)
        client = rig.g.client
        real = client._connector

        async def connector(host: str, port: int):
            if port == client.next_app_port:
                out.order.append("connect")
                return await anyio.connect_tcp(host, nxt.port)
            return await real(host, port)

        client._connector = connector
        yield out
