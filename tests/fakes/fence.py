"""Fake fence: a queue of hook ``allow`` records, implementing ``FenceFacade``.

One record serves one call (PLAN 3.2). ``allow_all`` is for tests that are not about the fence.
"""

from __future__ import annotations

from collections import Counter

from threeds_mcp.server.facade import FenceVerdict


class FakeFence:
    """Call ``allow('n3ds_press')`` once per expected call; or set ``allow_all``."""

    def __init__(self, *, allow_all: bool = True) -> None:
        self.allow_all = allow_all
        self.records: Counter[str] = Counter()
        self.consumed: list[str] = []
        self.ids: list[str | None] = []
        self.denied: list[str] = []

    def allow(self, tool: str, times: int = 1) -> None:
        self.records[tool] += times

    async def consume(self, tool: str, tool_use_id: str | None = None) -> FenceVerdict:
        self.ids.append(tool_use_id)
        if self.records[tool] > 0:
            self.records[tool] -= 1
            self.consumed.append(tool)
            return FenceVerdict(True)
        if self.allow_all:
            self.consumed.append(tool)
            return FenceVerdict(True)
        self.denied.append(tool)
        return FenceVerdict(False, "no unconsumed allow record for this call")

    def hint(self) -> str:
        return "fake fence"
