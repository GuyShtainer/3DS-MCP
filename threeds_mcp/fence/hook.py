"""``3ds-mcp hook pretooluse``: the Claude Code PreToolUse hook that fences sub-agents.

Facts relied on from the Claude Code hooks reference (https://code.claude.com/docs/en/hooks,
read 2026-10-20):
- The hook gets one JSON object on stdin: common fields (``session_id``, ``cwd``,
  ``hook_event_name``, ...) plus ``tool_name``, ``tool_input`` and ``tool_use_id`` for tool events.
- ``agent_id`` ("unique identifier for the subagent or in-process teammate") is present at the top
  level when the hook fires inside a sub-agent; ``agent_type`` also appears for a ``--agent``
  session, which is a main loop and is allowed.
- Exit 2 blocks the tool call and stderr is the reason; exit 0 lets it through.
- Matchers containing a character other than letters, digits, ``_``, ``-``, space, ``,``, ``|``
  are unanchored JavaScript regexes; MCP tools are named ``mcp__<server>__<tool>``.
- ``onFailure: "block"`` (Claude Code >= 2.1.295) turns any hook failure (crash, timeout, bad
  exit code) into the exit-2 behaviour; older versions ignore it.

The decision uses only the top-level key set, ``hook_event_name`` and ``tool_name``. The tool's
own input is never read for the decision and never logged. Stdlib only: this module (and
``store``) must not import the MCP SDK.
"""

from __future__ import annotations

import contextlib
import json
import sys
import time
from typing import Any, BinaryIO, TextIO

from threeds_mcp.config import state_dir
from threeds_mcp.fence import store

MAX_STDIN_BYTES = 1024 * 1024
EVENT = "PreToolUse"

# LOCAL tools that never reach the console and only read a regular file of the host: a sub-agent may call them
# (PLAN 7.1). The name is the part after ``mcp__<server>__``. Every other n3ds_ tool is refused to a sub-agent.
SUB_AGENT_OK = frozenset({"n3ds_cia_inspect"})
DENY_SUB_AGENT = "3ds-mcp fence: the console may only be driven by the main Claude Code agent, not a sub-agent."
DENY_BAD_INPUT = "3ds-mcp fence: the hook input was not understood, so the call is blocked."
DENY_TOO_BIG = "3ds-mcp fence: the hook input was too large, so the call is blocked."
DENY_INTERNAL = "3ds-mcp fence: internal error in the hook, so the call is blocked."
DENY_LOG = "3ds-mcp fence: the allow record could not be written, so the call is blocked."


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def _sub_agent_ok(tool_name: str) -> bool:
    """True for ``mcp__<server>__<tool>`` where ``<tool>`` is in ``SUB_AGENT_OK``. ``tool_name`` is the UNCLIPPED name:
    a name longer than the log's clip is never exempt (its clipped prefix could read like the exempt tool)."""
    if len(tool_name) > store.MAX_FIELD_CHARS:
        return False
    parts = tool_name.split("__")
    return len(parts) == 3 and parts[0] == "mcp" and bool(parts[1]) and parts[2] in SUB_AGENT_OK


def _decide(raw: bytes) -> tuple[bool, str, str, str | None, list[str]]:
    """Return ``(allow, reason, tool, tool_use_id, keys)`` for the raw stdin bytes."""
    if len(raw) > MAX_STDIN_BYTES:
        return False, DENY_TOO_BIG, "", None, []
    try:
        payload = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
        return False, DENY_BAD_INPUT, "", None, []
    if not isinstance(payload, dict):
        return False, DENY_BAD_INPUT, "", None, []
    keys = [store.clip(str(key)) for key in list(payload)[: store.MAX_KEYS]]
    tool, event = payload.get("tool_name"), payload.get("hook_event_name")
    tool_text = store.clip(tool) if isinstance(tool, str) else ""
    use_id = payload.get("tool_use_id")
    use_id_text = store.clip(use_id) if isinstance(use_id, str) and use_id else None
    if "agent_id" in payload and not (event == EVENT and _sub_agent_ok(tool if isinstance(tool, str) else "")):
        return False, DENY_SUB_AGENT, tool_text, use_id_text, keys
    if event != EVENT or not tool_text:
        return False, DENY_BAD_INPUT, tool_text, use_id_text, keys
    return True, "", tool_text, use_id_text, keys


def _run(stdin: BinaryIO, stderr: TextIO) -> int:
    raw = stdin.read(MAX_STDIN_BYTES + 1)
    allow, reason, tool, use_id, keys = _decide(raw)
    entry: dict[str, Any] = {
        "decision": "allow" if allow else "deny",
        "id": store.new_record_id(),
        "tool": tool,
        "tool_use_id": use_id,
        "mono": time.monotonic(),
        "wall": time.time(),
        "keys": keys,
    }
    if reason:
        entry["reason"] = reason
    try:
        store.append_log(state_dir(), entry)
    except OSError:
        if allow:  # the server could not find the proof anyway; say why now
            print(DENY_LOG, file=stderr)
            return 2
    if not allow:
        print(reason, file=stderr)
        return 2
    return 0


def run(stdin: BinaryIO, stderr: TextIO) -> int:
    """Decide for one hook invocation; return the exit code (0 allow, 2 deny).

    Any exception at all (state-dir resolution included) becomes exit 2 with a fixed reason: an
    uncaught one would exit 1, which does not block on Claude Code versions without ``onFailure``.
    """
    try:
        return _run(stdin, stderr)
    except Exception:  # noqa: BLE001 - the fence must fail closed on every error
        with contextlib.suppress(Exception):
            print(DENY_INTERNAL, file=stderr)
        return 2


def main() -> int:
    """Entry for ``3ds-mcp hook pretooluse``; never exits 1."""
    try:
        return run(sys.stdin.buffer, sys.stderr)
    except BaseException:  # noqa: BLE001 - last resort (e.g. KeyboardInterrupt)
        return 2
