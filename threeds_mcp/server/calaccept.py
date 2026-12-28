"""Accepting a calibration file (PLAN 2.1, R2-m6): its changes from the defaults are used only after a human
said yes to them in the guard window.

The server never waits for a human at start (an MCP client times out). Instead:

* a file that changes nothing (every parameter at its default, every flag off) is accepted as is;
* any other file is used only when ``<state>/calibration-accepted.json`` names its digest. Otherwise the server
  stays inert and ``n3ds_status`` says to run ``python -m threeds_mcp accept-calibration``;
* that command binds to the guard like a server (hello, then the user binds its code with ``g``), asks one
  ``confirm`` that lists every change, and writes the record (0600, atomic) only on an explicit yes.

Honest limit: the record is a file owned by the user, so any process running as the user (the assistant's own
shell included) can write it without asking. The confirm makes the normal path visible; it is not a lock.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import string
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

import anyio

from threeds_mcp.calibration import PARAM_SPECS, Calibration
from threeds_mcp.guard import MAX_QUESTION
from threeds_mcp.server.asyncguard import AsyncGuard

ACCEPT_FILE = "calibration-accepted.json"
BIND_WAIT_S = 120.0
COMMAND = "python -m threeds_mcp accept-calibration"


def changes(calibration: Calibration) -> list[str]:
    """Every change from the defaults, one short line each: parameters not at their default, flags on."""
    described = calibration.describe()
    lines = [
        f"{name}={value['value']:g} (default {PARAM_SPECS[name].default:g})"
        for name, value in described["params"].items()
        if value["value"] != PARAM_SPECS[name].default
    ]
    lines += [
        f"flag {name} ON" + (f" {','.join(flag['versions'])}" if flag["versions"] else "")
        for name, flag in described["flags"].items()
        if flag["on"]
    ]
    return lines


def accepted_digest(directory: Path) -> str:
    """The digest the record names, or "" when there is no usable record."""
    try:
        data = json.loads((directory / ACCEPT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    digest = data.get("digest") if isinstance(data, dict) else None
    return digest if isinstance(digest, str) else ""


def is_accepted(calibration: Calibration, directory: Path) -> bool:
    """True when ``calibration`` may be used: it changes nothing, or its digest was accepted."""
    if calibration.inert:
        return False
    return not changes(calibration) or accepted_digest(directory) == calibration.digest


def not_accepted_reason(calibration: Calibration) -> str:
    """The inert reason for a file that was not accepted (names the changes and the command)."""
    listed = "; ".join(changes(calibration))
    return f"calibration {calibration.digest[:12]} is not accepted ({listed}): run `{COMMAND}` with the guard open, then restart the server"


def question(calibration: Calibration) -> str:
    """The guard question; ``ValueError`` when it does not fit the guard's confirm cap."""
    text = f"Use calibration {calibration.digest[:12]}? Changes: " + "; ".join(changes(calibration))
    if len(text) > MAX_QUESTION:
        raise ValueError(f"the change list is {len(text)} characters; the guard shows at most {MAX_QUESTION}")
    return text


def record_acceptance(calibration: Calibration, directory: Path, now: Callable[[], float] = time.time) -> Path:
    """Write the record for ``calibration`` (0600, temp file + fsync + replace). Returns its path."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = directory / ACCEPT_FILE
    temp = target.with_name(f"{ACCEPT_FILE}.{os.getpid()}.tmp")
    body: dict[str, Any] = {"digest": calibration.digest, "changes": changes(calibration), "accepted_at": now()}
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(body) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    return target


async def confirm_and_record(
    calibration: Calibration,
    directory: Path,
    out: TextIO,
    *,
    guard: AsyncGuard | None = None,
    bind_wait_s: float = BIND_WAIT_S,
) -> int:
    """The ``accept-calibration`` command: returns the exit code (0 accepted, 1 not accepted, 2 unusable)."""
    if calibration.inert:
        print(f"the calibration file is not usable: {calibration.reason}", file=out)
        return 2
    if not changes(calibration):
        print("the calibration file changes nothing from the defaults; no confirmation is needed", file=out)
        return 0
    try:
        ask = question(calibration)
    except ValueError as exc:
        print(f"cannot ask: {exc}", file=out)
        return 2
    client = guard or AsyncGuard()
    code = "".join(secrets.choice(string.ascii_uppercase) for _ in range(4))
    try:
        if not await client.hello(pid=os.getpid(), name="3ds-mcp accept-calibration", code=code):
            print("the guard is not running: start `python -m threeds_mcp guard` first", file=out)
            return 1
        print(f"bind code {code}: click \"Let it ask\" in the guard app, or press g in the guard window; then answer the question there", file=out)
        with anyio.move_on_after(bind_wait_s):
            while not (await client.status()).bound:
                await anyio.sleep(0.2)
        if not (await client.status()).bound:
            print("not bound in time; nothing was accepted", file=out)
            return 1
        answer = await client.confirm(ask, "accept-calibration")
    finally:
        with anyio.CancelScope(shield=True):
            await client.aclose()
    if not answer.yes:
        print(f"not accepted ({answer.reason})" if answer.reason else "not accepted", file=out)
        return 1
    path = record_acceptance(calibration, directory)
    print(f"accepted; recorded in {path}. Restart the MCP server to use it.", file=out)
    return 0
