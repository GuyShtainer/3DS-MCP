"""What a tool is, without any SDK import: ``ToolSpec`` and its kind."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from threeds_mcp.server.deadlines import LOCAL_BUDGET, ToolBudget


class Kind(str, Enum):
    """How much of the gate a tool passes through.

    ``CONSOLE``  all seven steps (touches the console or the guard's input).
    ``SAFETY``   steps 1 and 2 only (``n3ds_stop``, ``n3ds_neutral``): no lock, no mutex.
    ``LOCAL``    no gate (``n3ds_status``, ``n3ds_now``, ...): never sends anything to the console.
    """

    CONSOLE = "console"
    SAFETY = "safety"
    LOCAL = "local"


@dataclass(frozen=True)
class ToolSpec:
    """One tool.

    ``fn`` is ``async``. For CONSOLE and SAFETY tools its FIRST parameter is the ``GateSession``
    (hidden from the MCP schema); the rest become the tool's arguments. ``budget`` is a fixed
    ``ToolBudget`` or a function of the arguments (``deadlines.input_budget(...)``).
    ``inert_ok`` tools are registered even without a calibration file; ``requires_flag`` hides the
    tool until that flag is cleared.
    """

    name: str
    fn: Callable[..., Awaitable[Any]]
    kind: Kind = Kind.LOCAL
    description: str = ""
    budget: ToolBudget | Callable[[Mapping[str, Any]], ToolBudget] = LOCAL_BUDGET
    needs_gdb: bool = False
    requires_flag: str | None = None
    inert_ok: bool = False
    read_only: bool | None = None  # None: CONSOLE and SAFETY are never read-only; LOCAL is

    def __post_init__(self) -> None:
        if not self.name.startswith("n3ds_"):
            raise ValueError(f"tool name {self.name!r} must start with n3ds_")
        if self.inert_ok and self.kind is Kind.CONSOLE:
            raise ValueError(f"console tool {self.name!r} cannot be inert_ok: an inert server has no live-console tool")
        if self.kind is not Kind.LOCAL and self.read_only:
            raise ValueError(f"console tool {self.name!r} must carry readOnlyHint false")

    def budget_for(self, args: Mapping[str, Any]) -> ToolBudget:
        """Return the budget for a call with ``args``."""
        return self.budget(args) if callable(self.budget) else self.budget

    @property
    def is_read_only(self) -> bool:
        """The ``readOnlyHint`` this tool is registered with."""
        if self.kind is not Kind.LOCAL:
            return False
        return True if self.read_only is None else self.read_only
