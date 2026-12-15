"""``RunnerFence`` and the TTY rule (R2-S4, MULTI-CONSOLE 4.2).

The real ``HookFence`` needs an allow record only the Claude Code hook writes, so the runner's calls would all be REFUSED. An allow-all
fence would let a sub-agent's Bash call drive six consoles, which is what the fence exists to stop. So the runner's fence allows a frozen
list of tool names, ``n3ds_put`` and ``n3ds_rm`` only for names with the runner's prefix, and the runner refuses to start without a TTY.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from typing import Any

from threeds_mcp.server.facade import FenceVerdict

ALLOWED_TOOLS = frozenset({"n3ds_status", "n3ds_screenshot", "n3ds_get", "n3ds_put", "n3ds_rm", "n3ds_stream_start", "n3ds_stream_stop",
                           "n3ds_neutral"})  # fmt: skip
NAME_CHECKED = frozenset({"n3ds_put", "n3ds_rm"})
LINK_ONLY = frozenset({"n3ds_screenshot"})  # tools whose ``route`` must be "link": any other road can play the menu macro, which is input (M3-2)
NAME_ARGUMENTS = ("path", "name", "dest", "to", "target")  # the argument names a file tool may carry its file name in


class NoTty(Exception):
    """The runner was started without a terminal."""


def require_tty(stdin_fd: int | None = None, stdout_fd: int | None = None, *, isatty: Callable[[int], bool] = os.isatty) -> None:
    """Refuse to start unless stdin AND stdout are terminals (a sub-agent's Bash has neither)."""
    ins = 0 if stdin_fd is None else stdin_fd
    outs = 1 if stdout_fd is None else stdout_fd
    if not (isatty(ins) and isatty(outs)):
        raise NoTty("the stress runner needs a terminal on stdin and stdout; Guy starts it, never an agent")


class RunnerFence:
    """Implements the fence facade. ``arm(tool, args)`` is called by the runner just before each call; ``consume`` then allows the call
    only if the tool is on the frozen list and, for put and rm, every file-name argument starts with ``prefix``. Any other call
    (or a call made without ``arm``) is refused with the reason ``fence_no_record``. A screenshot is allowed only with ``route == "link"``
    (the stock route sends input through the runner's lease; the plan forbids it). One arm covers one consume, and the armed call is kept
    per task (a context variable), so two tasks that arm before either consumes never take each other's call (m3-7)."""

    def __init__(self, prefix: str) -> None:
        if not prefix:
            raise ValueError("the runner's file-name prefix is empty")
        self._prefix = prefix
        self._armed: ContextVar[list[tuple[str, Mapping[str, Any]]]] = ContextVar("runner_fence_armed")

    def arm(self, tool: str, args: Mapping[str, Any]) -> None:
        self._armed.set([(tool, dict(args))])  # a box: a copy of this context (a child task) shares it, so one arm is one consume everywhere

    async def consume(self, tool: str, tool_use_id: str | None = None) -> FenceVerdict:
        box = self._armed.get([])
        armed = box.pop() if box else None
        if tool not in ALLOWED_TOOLS:
            return FenceVerdict(False, "fence_no_record: the stress runner may not call this tool")
        if armed is None or armed[0] != tool:
            return FenceVerdict(False, "fence_no_record: the runner did not arm this call")
        if tool in LINK_ONLY and armed[1].get("route") != "link":
            return FenceVerdict(False, "fence_no_record: the runner's screenshots must say route=link (the stock route is input)")
        if tool in NAME_CHECKED and not self._names_ok(armed[1]):
            return FenceVerdict(False, "fence_no_record: the runner touches only names with its own prefix")
        return FenceVerdict(True, "")

    def _names_ok(self, args: Mapping[str, Any]) -> bool:
        names = [str(args[key]) for key in NAME_ARGUMENTS if key in args]
        if not names:
            return False
        return all(_base(name).startswith(self._prefix) and ".." not in name and "*" not in name for name in names)

    def hint(self) -> str:
        return "the stress runner's own fence (a frozen allow list)"


def _base(name: str) -> str:
    return name.rsplit("/", 1)[-1]
