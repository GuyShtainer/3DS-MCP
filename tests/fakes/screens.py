"""Fake screens: scripted ``ShotResult``s, implementing ``ScreensFacade``."""

from __future__ import annotations

from collections import deque

from threeds_mcp.server.facade import ShotResult, Which

PNG_STUB = b"\x89PNG\r\n\x1a\nfake"


class FakeScreens:
    """Queue ``results`` to script outcomes; the default is an OK shot of the requested screens."""

    def __init__(self) -> None:
        self.results: deque[ShotResult] = deque()
        self.calls: list[tuple[Which, bool]] = []

    async def shot(self, session: object, which: Which, *, right_eye: bool = False) -> ShotResult:
        self.calls.append((which, right_eye))
        if self.results:
            return self.results.popleft()
        names = ("top", "bottom") if which == "both" else (which,)
        return ShotResult("ok", {name: PNG_STUB for name in names})
