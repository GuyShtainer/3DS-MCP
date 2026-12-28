"""Client for the guard's Unix socket (JSON lines).

``status()``, ``play(script)`` and ``abort()`` are the whole API. There is no grant:
only a click in the guard app or a keypress in the guard window grants a lease. All three fail closed: a missing
guard gives ``ok=False`` / ``reachable=False``, never an exception.
"""

from __future__ import annotations

import json
import socket
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from threeds_mcp.config import guard_socket_path
from threeds_mcp.script import (
    SCRIPT_MAX_MS,
    ScriptError,
    Step,
    script_to_json,
    validate_script,
)

CONNECT_TIMEOUT_S = 1.0
REPLY_SLACK_S = 8.0  # a script is at most 10 s; allow the tail of the round trip


@dataclass(frozen=True)
class PlayResult:
    """The outcome of ``play``.

    ``ok`` is True only when the whole script was played to its end. ``sent_ms[i]`` is
    the host ``time.monotonic()`` (in milliseconds) at which step ``i``'s first packet
    was sent; ``anchor_wall`` (``time.time()``) and ``anchor_mono`` (``time.monotonic()``,
    seconds) were sampled together on the guard's first tick, to convert to wall time.
    """

    ok: bool
    error: str = ""
    sent_ms: list[float] = field(default_factory=list)
    anchor_wall: float = 0.0
    anchor_mono: float = 0.0


def _exchange(request: dict[str, Any], timeout: float, path: Path | None) -> dict[str, Any]:
    """Send one request line and read one reply line; raise OSError/ValueError on failure."""
    target = str(path or guard_socket_path())
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(CONNECT_TIMEOUT_S)
        sock.connect(target)
        sock.settimeout(timeout)
        sock.sendall(json.dumps(request).encode("utf-8") + b"\n")
        buffer = b""
        while b"\n" not in buffer:
            chunk = sock.recv(65536)
            if not chunk:
                raise ConnectionError("guard closed the connection without a reply")
            buffer += chunk
    reply = json.loads(buffer.split(b"\n", 1)[0])
    if not isinstance(reply, dict):
        raise ValueError("guard sent a non-object reply")
    return reply


def status(path: Path | None = None) -> dict[str, Any]:
    """Return the guard status dict; ``{"ok": False, "reachable": False, ...}`` if it is gone."""
    try:
        reply = _exchange({"op": "status"}, CONNECT_TIMEOUT_S * 3, path)
    except (OSError, ValueError) as exc:
        return {"ok": False, "reachable": False, "error": f"guard unreachable: {exc}"}
    reply["reachable"] = True
    return reply


def play(script: Iterable[Step], path: Path | None = None, token: str | None = None) -> PlayResult:
    """Play ``script`` on the guard's clock and wait for it to finish.

    ``token`` is the hello reply's token; a strict guard refuses a play without it.

    An invalid script is refused here, whole, before anything is sent. Without a lease,
    or without a guard, the result has ``ok=False`` and an ``error`` text.
    """
    try:
        steps = validate_script(script)
    except ScriptError as exc:
        return PlayResult(False, f"invalid script: {exc}")
    request: dict[str, Any] = {"op": "play", "script": script_to_json(steps)}
    if token is not None:
        request["token"] = token
    try:
        reply = _exchange(request, SCRIPT_MAX_MS / 1000 + REPLY_SLACK_S, path)
    except (OSError, ValueError) as exc:
        return PlayResult(False, f"guard unreachable: {exc}")
    except RecursionError:
        return PlayResult(False, "guard sent an unusable reply")
    try:
        return PlayResult(
            ok=bool(reply.get("ok")),
            error=str(reply.get("error", "")),
            sent_ms=[float(v) for v in reply.get("sent_ms", [])],
            anchor_wall=float(reply.get("anchor_wall", 0.0)),
            anchor_mono=float(reply.get("anchor_mono", 0.0)),
        )
    except (TypeError, ValueError):
        return PlayResult(False, "guard sent an unusable reply")


def abort(path: Path | None = None, console_id: str | None = None) -> dict[str, Any]:
    """Tell the guard to abort and send neutral; ``{"ok": False, ...}`` if unreachable. With ``console_id`` only that console's
    play ends (protocol 3, R2-N1); with none every console's does."""
    request: dict[str, Any] = {"op": "abort"}
    if console_id is not None:
        request["id"] = console_id
    try:
        return _exchange(request, CONNECT_TIMEOUT_S * 3, path)
    except (OSError, ValueError) as exc:
        return {"ok": False, "reachable": False, "error": f"guard unreachable: {exc}"}
