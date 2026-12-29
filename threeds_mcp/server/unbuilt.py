"""Placeholders for facade areas whose lane has not landed.

They fail closed or loud, never silently: a missing fence refuses every console call, a
missing run folder answers NOT_BUILT. The lanes replace these in ``app.default_console``.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any, NoReturn

from threeds_mcp.server.facade import (
    ClockSample,
    ConsoleTime,
    ContextState,
    FenceVerdict,
    FileInfo,
    LumaCheck,
    LumaInfo,
    Manifest,
    ProcessInfo,
    RunInfo,
    ShotResult,
    Verdict,
    Which,
)


class NotBuilt(NotImplementedError):
    """The lane that owns this area has not landed."""


def _nope(area: str) -> NoReturn:
    raise NotBuilt(f"{area} is not built yet")


class HostClock:
    """The host half of the clock facade; the console model arrives with lane W2's ClockStore."""

    def wall(self) -> float:
        """Host wall time."""
        return time.time()

    def mono(self) -> float:
        """Host monotonic time."""
        return time.monotonic()

    def console_time(self) -> ConsoleTime | None:
        """No console model yet."""
        return None

    def add_sample(self, sample: ClockSample) -> None:
        """Samples are dropped until the ClockStore exists."""

    def forget(self) -> None:
        """There is no model to drop."""


class UnbuiltFence:
    """Lane H not landed: no allow record can exist, so every console call is refused."""

    async def consume(self, tool: str, tool_use_id: str | None = None) -> FenceVerdict:
        """Refuse."""
        return FenceVerdict(False, "the sub-agent fence is not built yet (lane H)")

    def hint(self) -> str:
        """Say so."""
        return "not built (lane H)"


class UnbuiltGdb:
    """Lane G not landed."""

    unconfirmed_halt: str | None = None
    unconfirmed_halts = 0

    async def processes(self) -> list[ProcessInfo]:
        """Not built."""
        _nope("gdb")

    async def read(self, target: str, where: str | int, length: int) -> bytes:
        """Not built."""
        _nope("gdb")

    def last_luma(self) -> LumaInfo | None:
        """Never seen."""
        return None

    async def check(self) -> LumaCheck:
        """Unavailable."""
        return LumaCheck(False, error="gdb is not built yet (lane G)")


class UnbuiltFiles:
    """Lane F not landed."""

    async def get(self, path: str) -> bytes:
        """Not built."""
        _nope("files")

    async def put(self, path: str, data: bytes) -> FileInfo:
        """Not built."""
        _nope("files")

    async def exists(self, path: str) -> bool:
        """Not built."""
        _nope("files")

    def note_own_shot(self, stem: str) -> None:
        """Not built."""
        _nope("files")

    async def delete_own_shot(self, stem: str) -> bool:
        """Not built."""
        _nope("files")


class UnbuiltScreens:
    """Lane V not landed."""

    async def shot(self, session: Any, which: Which, *, right_eye: bool = False) -> ShotResult:
        """Not built."""
        _nope("screens")


class UnbuiltContext:
    """Lane V not landed: the context stays ``unknown`` (a shot in ``unknown`` is refused)."""

    def current(self) -> ContextState:
        """Always unknown."""
        return ContextState()

    def note_input(self, buttons: Sequence[str], origin: Any = "tool") -> None:
        """Ignored."""

    def set(self, name: str, how: str) -> None:
        """Ignored."""

    def invalidate(self) -> None:
        """Nothing to drop."""

    def admit(self, buttons: Sequence[str], origin: Any) -> None:
        """Fail closed like ``require_closed``: no tracker, so no input is ever admitted."""
        from threeds_mcp.server.results import Reason, Refused

        raise Refused(Reason.MENU_UNPROVEN, "no context tracker is built")

    def menu(self) -> Any:
        """No tracker: the menu is never proven closed."""
        _nope("the context tracker")

    def defer(self, reason: str) -> None:
        """Ignored."""

    def settle_menu(self, effect: str, *, launched_here: bool = False) -> bool:
        """Nothing settles."""
        return False

    def arm_tail(self) -> None:
        """Ignored."""

    def disarm_tail(self) -> None:
        """Ignored."""

    def expect(self, name: str) -> None:
        """Ignored."""

    def prove(self, name: str, template_id: str) -> None:
        """Ignored."""

    def note_template(self, name: str, template_id: str, matched: bool) -> None:
        """Ignored."""

    def note_aprobe(self, bmp: bool) -> None:
        """Ignored."""

    def last_template(self) -> Any:
        """None."""
        return None

    def require_closed(self) -> None:
        """Fail closed: the menu is never proven closed."""
        from threeds_mcp.server.results import Reason, Refused

        raise Refused(Reason.MENU_UNPROVEN, "no context tracker is built")

    def note_process_change(self, name: str, appeared: bool, *, launched_here: bool = False) -> None:
        """Ignored."""


class UnbuiltManifests:
    """Lane W1 not landed: no manifests."""

    def names(self) -> list[str]:
        """None."""
        return []

    def get(self, name: str) -> Manifest | None:
        """None."""
        return None

    def for_process(self, process_name: str) -> Manifest | None:
        """None."""
        return None


class UnbuiltRun:
    """Lane W2 not landed: no run folder, no transcript."""

    def current(self) -> RunInfo | None:
        """No run."""
        return None

    def start(self, label: str) -> RunInfo:
        """Not built."""
        _nope("the run folder")

    def end(self, verdict: Verdict, note: str = "", *, latched: str | None = None) -> RunInfo:
        """Not built."""
        _nope("the run folder")

    def records(self, event: str) -> list[dict[str, Any]]:
        """No run, no records."""
        return []

    def note_latch(self, reason: str) -> None:
        """No run to mark."""

    def unknown_pending(self) -> str:
        """Nothing is counted without the transcript."""
        return ""

    def record(self, entry: Mapping[str, Any]) -> None:
        """Dropped until the transcript exists."""
