"""What a tool is, without any SDK import: ``ToolSpec`` and its kind."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

from threeds_mcp.server.deadlines import LOCAL_BUDGET, ToolBudget
from threeds_mcp.server.results import Reason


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
    ``inert_ok`` tools are registered even without a calibration file; ``requires_flag`` (one flag
    name or a tuple of them) hides the tool until EVERY named flag is cleared.
    """

    name: str
    fn: Callable[..., Awaitable[Any]]
    kind: Kind = Kind.LOCAL
    description: str = ""
    budget: ToolBudget | Callable[[Mapping[str, Any]], ToolBudget] = LOCAL_BUDGET
    needs_gdb: bool = False
    # ``gdb_skip(session, args)``: True when this one call of a ``needs_gdb`` tool uses no debugger, so check 7 is not asked;
    # the gate marks ``session.gdb_skipped`` and the body takes its no-debugger path. It reads local state only.
    gdb_skip: Callable[[Any, Mapping[str, Any]], bool] | None = None
    requires_flag: str | tuple[str, ...] | None = None
    inert_ok: bool = False
    read_only: bool | None = None  # None: CONSOLE and SAFETY are never read-only; LOCAL is
    # CONSOLE only: ``precheck(args)`` runs inside the gate after checks 5 and 6 and BEFORE check 7 (``check_gdb``), so a
    # ``Refused`` it raises sends no packet to the console (PLAN 5). It must only decide from the arguments and local state.
    precheck: Callable[[Mapping[str, Any]], None] | None = None
    # The kit reasons this tool can return (KIT-PLAN R11, R12): tests/test_fixlines.py checks that every kit reason is
    # declared by some tool. Empty for a tool with no kit reason.
    reasons: frozenset[Reason] = frozenset()
    # R2-N10: a CONSOLE-kind tool that takes no ``console`` names its slot here. ``resolver(slots)`` gets the dispatcher's slots by id and
    # returns the ids it means (the recipe run's pinned console, a group's members); none found is REFUSED ``CONSOLE_REQUIRED``.
    resolver: Callable[[Mapping[str, Any]], Sequence[str]] | None = None
    # CONSOLE only: ``guard_free(args)`` says this call only reads the card over FTP and needs no guard (FULL-FTP-PLAN 4.7). The
    # gate then goes on when the guard does not answer, does not admit this server or gives no lease; every latch still refuses.
    guard_free: Callable[[Mapping[str, Any]], bool] | None = None
    # CONSOLE only: ``before_ask(session)`` runs after the gate's local checks and before the switches ask the person, so a question is
    # filed only for a call that can go. A result it returns ends the call; it sends nothing that changes the console.
    before_ask: Callable[[Any], Awaitable[Any]] | None = None

    def __post_init__(self) -> None:
        if not self.name.startswith("n3ds_"):
            raise ValueError(f"tool name {self.name!r} must start with n3ds_")
        if self.inert_ok and self.kind is Kind.CONSOLE:
            raise ValueError(f"console tool {self.name!r} cannot be inert_ok: an inert server has no live-console tool")
        if self.kind is not Kind.LOCAL and self.read_only:
            raise ValueError(f"console tool {self.name!r} must carry readOnlyHint false")
        if self.precheck is not None and self.kind is not Kind.CONSOLE:
            raise ValueError(f"tool {self.name!r}: only a console tool passes the gate's checks, so only it can have a precheck")
        if isinstance(self.requires_flag, tuple) and not self.requires_flag:
            raise ValueError(f"tool {self.name!r}: an empty requires_flag tuple would hide nothing; use None")

    @property
    def required_flags(self) -> tuple[str, ...]:
        """Every flag that must be cleared before the tool is registered (empty: none)."""
        if self.requires_flag is None:
            return ()
        if isinstance(self.requires_flag, str):
            return (self.requires_flag,)
        return self.requires_flag

    def budget_for(self, args: Mapping[str, Any]) -> ToolBudget:
        """Return the budget for a call with ``args``."""
        return self.budget(args) if callable(self.budget) else self.budget

    @property
    def is_read_only(self) -> bool:
        """The ``readOnlyHint`` this tool is registered with."""
        if self.kind is not Kind.LOCAL:
            return False
        return True if self.read_only is None else self.read_only
