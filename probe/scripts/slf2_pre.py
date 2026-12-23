"""S-LF2 preflight: read the console's state before a sitting row and say, per line, what is wrong and the one step that fixes it.

Usage: ``sh probe/scripts/slf2.sh PRE start`` (HOME in front, no app open) or ``sh probe/scripts/slf2.sh PRE 8b`` (row 8b: the test
app still in front from R2, InputRedirection on).  Exit 0 all lines pass, 1 a line failed, 2 not run (another process holds the console).

It sends HELLO, AUTH and STATUS over the link and the guard's ``status`` op, nothing else.  It reads the machine lock file without
taking the lock, and refuses before any frame when another live process holds it (that process's connection would be replaced;
checked only while the lock is held: an idle MCP server has released it, and its link connection is then replaced, which is
harmless because the server re-detects).  The latch line is the guard's own answer; the guard reads both latch records (``latch.json`` and ``latch-pending.json``) again.
The running title is shown only as "none" or "an app is open", never its id.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from threeds_mcp import guardclient
from threeds_mcp.config import ConfigError
from threeds_mcp.link.client import (
    CAP_APP_LAUNCH,
    LinkBadKey,
    LinkClient,
    LinkError,
    LinkInert,
    LinkNotPaired,
    LinkUnreachable,
    default_link_target,
)
from threeds_mcp.server.machinelock import LockHolder, MachineLock

MODES = ("start", "8b")
EXIT_OK, EXIT_FAIL, EXIT_NOT_RUN = 0, 1, 2

FIX_UNREACHABLE = ("wake the console, open the Rosalina menu, choose MCP... and press A so the page is on (turn Wi-Fi on; "
                   "check the Mac's Local Network permission)")
FIX_NOT_PAIRED = "pair the console first (the MCP page shows a pairing code; run the Mac's pairing step)"
FIX_INERT = "the installed image does not match this console: ask the Mac to install the image the sitting names, then reboot"
FIX_BAD_KEY = "the stored key does not match this console: re-pair it (the Mac does this)"
FIX_NO_KEY = "no link key on the Mac: pair the console first"
FIX_CAP = "the installed image has no app launch: ask the Mac to install the launch image (not a build without MCP_LAUNCH), then reboot"
FIX_INPUT_OFF = "Rosalina menu, turn InputRedirection on and close the menu"
FIX_INPUT_ON = "Rosalina menu, turn InputRedirection off (ftpd is running)"
FIX_DEBUGGER_ON = "Rosalina menu, Debugger options..., Enable debugger"
FIX_HOME = "close the app: press HOME, then HOME's Close, until HOME shows with no app"
FIX_APP = "bring the test app to the front (HOME, touch the app, resume)"
FIX_STATUS = "STATUS did not carry this field: the image is older than the sheet; ask the Mac"
FIX_CONFIG = "write the console's address into the Mac's console.toml (the Mac does this)"
FIX_GUARD = "start the guard window with the Mac's line"
FIX_BOUND = "in the guard window press `g`, type the minutes, then Enter: that binds and grants (or `b`, then `y`)"
FIX_LEASE = "in the guard window press `g`, type the minutes, then Enter"
FIX_LATCH = "in the guard window press `c`, then `y` (only after the Mac says the reason is understood)"


@dataclass
class Deps:
    """Everything the preflight touches outside itself; tests inject fakes."""

    client_factory: Callable[[], Any] | None = None     # a LinkClient-like: connect(), status_info(), close(); None = the real one
    guard_status: Callable[[], dict] = guardclient.status
    lock_holder: Callable[[], LockHolder | None] = lambda: MachineLock().holder()
    say: Callable[[str], None] = print
    lines: list[str] = field(default_factory=list)


def _real_client() -> LinkClient | None:
    target = default_link_target()
    if target is None:
        return None
    return LinkClient(target.host, target.port, target.key)


def _line(deps: Deps, ok: bool, name: str, detail: str, fix: str = "") -> bool:
    deps.say(f"OK   {name}: {detail}" if ok else f"FAIL {name}: {detail} -> {fix}")
    return ok


def _title_word(running: int | None) -> str | None:
    """The running title as a word: never its id."""
    if running is None:
        return None
    return "none" if running == 0 else "an app is open"


def check_link(deps: Deps, mode: str) -> list[bool]:
    """HELLO, AUTH and STATUS: link and build, capability bit 15, the arms, the running title."""
    try:
        client = deps.client_factory() if deps.client_factory is not None else _real_client()
    except ConfigError:
        return [_line(deps, False, "link", "console.toml is missing or unreadable", FIX_CONFIG)]
    if client is None:
        return [_line(deps, False, "link", "no link key", FIX_NO_KEY)]
    try:
        try:
            hello = client.connect()
        except LinkUnreachable:
            return [_line(deps, False, "link", "the console does not answer", FIX_UNREACHABLE)]
        except LinkNotPaired:
            return [_line(deps, False, "link", "the console is not paired", FIX_NOT_PAIRED)]
        except LinkInert:
            return [_line(deps, False, "link", "the console is inert", FIX_INERT)]
        except LinkBadKey:
            return [_line(deps, False, "link", "the key is refused", FIX_BAD_KEY)]
        except LinkError as error:
            return [_line(deps, False, "link", f"the link failed ({type(error).__name__})", FIX_UNREACHABLE)]
        results = [_line(deps, True, "link", f"up, build {hello.build}")]
        results.append(_line(deps, bool(hello.caps & CAP_APP_LAUNCH), "capability 15", "app launch present" if hello.caps & CAP_APP_LAUNCH
                             else "app launch missing", FIX_CAP))
        try:
            status = client.status_info()
        except LinkError as error:
            results.append(_line(deps, False, "status", f"STATUS failed ({type(error).__name__})", FIX_UNREACHABLE))
            return results
        results.extend(_status_lines(deps, mode, status))
        return results
    finally:
        client.close()


def _arm_line(deps: Deps, name: str, value: int | None, want_on: bool, fix_on: str, fix_off: str) -> bool:
    if value is None:
        return _line(deps, False, name, "not carried", FIX_STATUS)
    words = {0: "off", 1: "on by hand", 2: "on by the link"}.get(value, f"value {value}")
    if want_on:
        return _line(deps, value in (1, 2), name, words, fix_on)
    return _line(deps, value == 0, name, words, fix_off)


def _status_lines(deps: Deps, mode: str, status: Any) -> list[bool]:
    results = []
    if mode == "start":    # the sheet's start state: ftpd may run, so the arms are off and HOME is empty
        results.append(_arm_line(deps, "InputRedirection", status.input_arm, False, "", FIX_INPUT_ON))
        results.append(_line(deps, True, "debugger", {None: "not carried", 0: "off"}.get(status.debugger_arm, "on")))
    else:                  # row 8b: InputRedirection on, the debugger on, the test app in front
        results.append(_arm_line(deps, "InputRedirection", status.input_arm, True, FIX_INPUT_OFF, ""))
        results.append(_arm_line(deps, "debugger", status.debugger_arm, True, FIX_DEBUGGER_ON, ""))
    title = _title_word(status.running_title)
    want = "none" if mode == "start" else "an app is open"
    if title is None:
        results.append(_line(deps, False, "running title", "not carried", FIX_STATUS))
    else:
        results.append(_line(deps, title == want, "running title", title, FIX_HOME if mode == "start" else FIX_APP))
    return results


def check_guard(deps: Deps) -> list[bool]:
    """The guard's ``status`` op: running, lease minutes, guard latch clear; the bind line is information only (never fails)."""
    reply = deps.guard_status()
    if reply.get("reachable") is not True or reply.get("ok") is not True:
        return [_line(deps, False, "guard", "not running", FIX_GUARD)]
    results = [_line(deps, True, "guard", "running")]
    # The guard's `bound` answer is true only for the caller's own pid, and this process never says hello, so it can never be
    # bound here: information only, never a failure (the row's own probe still needs `b` + `y`).
    deps.say("INFO guard bound: the guard window shows who is bound; the row's own probe asks for its bind " + FIX_BOUND)
    lease = reply.get("lease_s")
    minutes = int(lease // 60) if isinstance(lease, (int, float)) and lease > 0 else 0
    results.append(_line(deps, minutes > 0, "lease", f"{minutes} min left" if minutes else "no lease", FIX_LEASE))
    latched = reply.get("latched") is True
    results.append(_line(deps, not latched, "guard latch", "set" if latched else "clear", FIX_LATCH))
    return results


def main(argv: list[str] | None = None, deps: Deps | None = None) -> int:
    """Run one preflight mode; returns 0 (all pass), 1 (a line failed) or 2 (not run: another process holds the console)."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=MODES)
    args = parser.parse_args(argv)
    deps = deps or Deps()
    holder = deps.lock_holder()
    if holder is not None and not holder.is_self:
        deps.say("the MCP server holds the console; its connection would be replaced: run PRE when the Mac is idle")
        return EXIT_NOT_RUN
    results = check_link(deps, args.mode) + check_guard(deps)
    failed = results.count(False)
    deps.say(f"PRE {args.mode}: " + ("all lines pass" if not failed else f"{failed} line(s) to fix, one step each"))
    return EXIT_OK if not failed else EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
