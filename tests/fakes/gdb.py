"""Fake GDB stub: in-memory processes and memory, implementing ``GdbFacade``.

The process list and Luma version imitate probe_fakes.FakeStub's ``osdata`` answers
(``0MCPTEST`` pid 42, ``menu`` pid 11, ``Luma3DS v13.4``); memory is a dict instead of RSP.
"""

from __future__ import annotations

from threeds_mcp.server.facade import LumaCheck, LumaInfo, ProcessInfo


class FakeGdb:
    """Set ``memory[(target, where)]`` to bytes; ``check_result`` to change what gate step 7 sees."""

    def __init__(self, now: float = 1000.0) -> None:
        self.process_list = [ProcessInfo(42, "0MCPTEST"), ProcessInfo(11, "menu")]
        self.memory: dict[tuple[str, str | int], bytes] = {}
        self.luma = LumaInfo("v13.4", True, now)
        self.check_result = LumaCheck(True, "v13.4", True)
        self.checks = 0
        self.reads: list[tuple[str, str | int, int]] = []

    async def processes(self) -> list[ProcessInfo]:
        return list(self.process_list)

    async def read(self, target: str, where: str | int, length: int) -> bytes:
        self.reads.append((target, where, length))
        return self.memory.get((target, where), b"\0" * length)[:length]

    def last_luma(self) -> LumaInfo | None:
        return self.luma

    async def check(self) -> LumaCheck:
        self.checks += 1
        return self.check_result
