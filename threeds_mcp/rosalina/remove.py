"""`3ds-mcp rosalina remove`: ask the console to rename its module to ``rosalina.cxi.off`` (PLAN 6.4, SELF_REMOVE).

Human-only (never an agent tool). It can only make the console more stock, and it takes effect at the next boot: run it
before updating Luma (PLAN 3.4). Exit code: 0 done, 1 the console did not do it or the outcome is unknown, 2 a local problem
(nothing was sent). The key is never printed.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from threeds_mcp.config import state_dir
from threeds_mcp.guardapp import words
from threeds_mcp.link import client as link
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.frames import TrialState
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.rosalina.update import TRIAL_TEXT
from threeds_mcp.server import latchfiles
from threeds_mcp.server.consolehold import console_hold

ASK = "Rename the module on the console to rosalina.cxi.off (stock Rosalina from the next boot)? [y/N] "


def _has_trial_cap(lk: link.Link) -> bool:
    """True when the console's HELLO says it has the trial-update capability (so a STATUS without the trial state is a misread)."""
    try:
        hello = lk.client().hello
    except (AttributeError, link.LinkError):
        return False
    return hello is not None and bool(hello.caps & link.CAP_TRIAL_UPDATE)


def run_remove(
    out: TextIO,
    err: TextIO,
    *,
    target: link.LinkTarget | None,
    assume_yes: bool = False,
    is_tty: bool = False,
    ask: Callable[[str], str] = input,
    link_factory: Callable[[link.LinkTarget], link.Link] = link.Link,
    latch_dir: Path | None = None,
    console_id: str | None = None,
) -> int:
    """Send SELF_REMOVE on the bulk connection and report. ``target`` is None when this Mac holds no key. ``latch_dir`` is the
    state folder of the console (``--console``); None is today's single state folder."""
    if target is None:
        print("3ds-mcp rosalina remove: no link key is stored; pair first (`3ds-mcp pair`), or remove rosalina.cxi from "
              "the SD card by hand.", file=err)
        return 2
    if not assume_yes:
        if not is_tty:
            print("3ds-mcp rosalina remove: needs a terminal to ask, or --yes.", file=err)
            return 2
        if ask(ASK).strip().lower() not in ("y", "yes"):
            print("nothing was sent", file=out)
            return 2
    with console_hold(latch_dir or state_dir()) as refusal:
        if refusal is not None:
            print(f"3ds-mcp rosalina remove: {refusal}", file=err)
            return 2
        return _remove(out, err, target, link_factory, latch_dir, console_id)


def _remove(out: TextIO, err: TextIO, target: link.LinkTarget, link_factory, latch_dir: Path | None, console_id: str | None) -> int:
    """Ask the console and report; the caller holds the console's lock."""
    try:
        with link_factory(target) as lk:
            read = FsOps(lk).status()  # a trial in progress or an unreadable STATUS: nothing is sent
            if read.kind is not ResultKind.OK:
                print(f"3ds-mcp rosalina remove: the console's state could not be read ({read.code}); nothing was sent. "
                      f"Try again.", file=err)
                return 2
            if read.value.trial_state is None and _has_trial_cap(lk):  # the module would refuse by itself; the Mac does not send (m12)
                print("3ds-mcp rosalina remove: the console's update state could not be read; nothing was sent. Try again.", file=err)
                return 2
            if read.value.trial_state not in (None, TrialState.NONE):
                print(f"3ds-mcp rosalina remove: {TRIAL_TEXT} Nothing was sent.", file=err)
                return 2
            settled = lk.self_remove()
    except KeyboardInterrupt:  # s3: the human cut the settle short; the request may have gone out, so latch (safe side)
        return _unknown(err, "interrupted", "the run was interrupted (Ctrl-C) while the answer was awaited.", latch_dir, console_id)
    if settled.kind is ResultKind.OK:
        print("done: the module is renamed to rosalina.cxi.off; it takes effect at the next boot. (An older .off file was "
              "replaced.)", file=out)
        return 0
    if settled.kind is ResultKind.REFUSED:
        print(f"3ds-mcp rosalina remove: refused ({settled.code}); nothing was sent: {settled.message}", file=err)
        return 2
    if settled.kind is ResultKind.FAILED:
        if settled.proof == "console_reply":
            print(f"3ds-mcp rosalina remove: the console answered with the code {settled.code} after the request: "
                  f"{settled.message}", file=err)
        else:
            print(f"3ds-mcp rosalina remove: the console did not do it ({settled.code}): {settled.message}", file=err)
        return 1
    return _unknown(err, settled.code, settled.message, latch_dir, console_id)


def _unknown(err: TextIO, code: str, message: str, latch_dir: Path | None = None, console_id: str | None = None) -> int:
    try:  # N10: an UNKNOWN latches the server too; the guard loads this record at its start
        latchfiles.write_pending(f"rosalina remove: {code}", latch_dir, console_id=console_id or latchfiles.ONE_CONSOLE_ID)
        latched = f"the server is latched: after the check, {words.UNLOCK}."
    except OSError as exc:
        latched = f"the latch record could not be written ({exc.__class__.__name__}); latch the server by hand."
    print(f"3ds-mcp rosalina remove: UNKNOWN ({code}): {message} Check the SD card for "
          f"/luma/sysmodules/rosalina.cxi and rosalina.cxi.off (`3ds-mcp rosalina check --sd <mount>`). {latched}", file=err)
    return 1
