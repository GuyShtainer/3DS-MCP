"""The real ``FenceFacade``: the server's per-call proof that the hook allowed this call (PLAN 3.2)."""

from __future__ import annotations

from pathlib import Path

import anyio

from threeds_mcp.config import state_dir
from threeds_mcp.fence import store
from threeds_mcp.fence.setup import SETTINGS_REL, hook_entry_present, hooks_disabled, missing_interpreter
from threeds_mcp.server.facade import FenceVerdict


class HookFence:
    """Implements ``FenceFacade`` over ``fence.log``. Not wired into the app here (the wiring lane does)."""

    def __init__(self, state: Path | None = None, home: Path | None = None) -> None:
        self._state = state
        self._home = home

    async def consume(self, tool: str, tool_use_id: str | None = None) -> FenceVerdict:
        """Consume an unconsumed allow record for ``tool`` (5 s old, or 300 s when the call carries a tool-use id); refuse otherwise."""
        state = self._state or state_dir()
        ok, reason = await anyio.to_thread.run_sync(store.take_allow, state, tool, tool_use_id)
        return FenceVerdict(ok, reason)

    def hint(self) -> str:
        """Whether the user-scope settings hold a working hook entry; informational, the per-call proof decides."""
        home = self._home or Path.home()
        path = home / SETTINGS_REL
        try:
            present = hook_entry_present(path)
            disabled = hooks_disabled(path)
            missing = missing_interpreter(path)
        except (OSError, ValueError):
            return "cannot read ~/.claude/settings.json (informational; the per-call proof decides)"
        if not present:
            return "hook entry NOT found in ~/.claude/settings.json: run `3ds-mcp setup --claude-code`"
        if disabled:
            return ("hook entry found, but disableAllHooks is true in ~/.claude/settings.json: "
                    "every console call will be refused (project and managed settings are not checked)")
        if missing:
            return (f"hook entry found, but its interpreter is missing ({missing}): every console call will be "
                    "refused; re-run `3ds-mcp setup --claude-code`")
        return "hook entry found in ~/.claude/settings.json (informational; the per-call proof decides)"
