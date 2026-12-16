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
    """Implements ``FenceFacade``. The arm lives in a context variable, so it belongs to the arming task only."""

    def __init__(self) -> None:
        self._box: contextvars.ContextVar[str | None] = contextvars.ContextVar("recipe_runner_arm", default=None)

    def arm(self, tool: str, args: Mapping[str, Any] | None = None) -> None:
        """Allow exactly one ``consume`` of ``tool`` in this task. Raises ``ValueError`` for any other name."""
        if tool not in RUNNER_TOOLS:
            raise ValueError(f"not a recipe runner tool: {tool!r}")
        self._box.set(tool)

    async def consume(self, tool: str, tool_use_id: str | None = None) -> FenceVerdict:
        """Allow and clear the arm when it names ``tool``; refuse otherwise (the arm then stays as it was)."""
        armed = self._box.get()
        if tool in RUNNER_TOOLS and armed == tool:
            self._box.set(None)
            return FenceVerdict(True)
        return FenceVerdict(False, _NOT_A_RUNNER_CALL)

    def hint(self) -> str:
        return "the recipe runner's own fence"
