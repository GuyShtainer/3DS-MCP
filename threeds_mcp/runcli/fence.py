"""The recipe runner's own fence (B4 plan 3.4): three tools, each only after one arm in the same task.

Pure: no I/O. The runner calls ``arm`` right before it dispatches a recipe tool; the gate's fence step calls
``consume``. Anything else (another name, a call nobody armed, a second consume) is refused."""

from __future__ import annotations

import contextvars
from collections.abc import Mapping
from typing import Any

from threeds_mcp.server.facade import FenceVerdict

RUNNER_TOOLS = frozenset({"n3ds_recipe_start", "n3ds_recipe_next", "n3ds_recipe_end"})

_NOT_A_RUNNER_CALL = "fence_no_record: not a runner call"


class RecipeRunnerFence:
    """Implements ``FenceFacade``. The arm is a one-item box in a context variable: a child task shares the box, so one arm is
    one consume everywhere, and every consume (a wrong tool's too) empties it (the stress fence's pattern)."""

    def __init__(self) -> None:
        self._box: contextvars.ContextVar[list[str]] = contextvars.ContextVar("recipe_runner_arm")

    def arm(self, tool: str, args: Mapping[str, Any] | None = None) -> None:
        """Allow exactly one ``consume`` of ``tool`` in this task. Raises ``ValueError`` for any other name."""
        if tool not in RUNNER_TOOLS:
            raise ValueError(f"not a recipe runner tool: {tool!r}")
        self._box.set([tool])  # a box: a copy of this context (a child task) shares the list

    async def consume(self, tool: str, tool_use_id: str | None = None) -> FenceVerdict:
        """Take the arm out of the box on every call; allow only when it named ``tool`` (a wrong tool empties the box too)."""
        box = self._box.get([])
        armed = box.pop() if box else None
        if tool in RUNNER_TOOLS and armed == tool:
            return FenceVerdict(True)
        return FenceVerdict(False, _NOT_A_RUNNER_CALL)

    def hint(self) -> str:
        return "the recipe runner's own fence"
