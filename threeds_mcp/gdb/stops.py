"""Luma's stop replies mapped to stop kinds (KIT-PLAN R2.1), each row citing the Luma line it came from.

Source: ``rosalina-mcp/.upstream/sysmodules/rosalina/source/gdb/debug.c`` at the pinned commit (the lines below are that file's).
Signal numbers are newlib's: SIGINT 2, SIGILL 4, SIGTRAP 5, SIGSEGV 11, SIGSYS 12.

====================  ===========================================  ==========================================
Luma sends            where                                        kind
====================  ===========================================  ==========================================
``T0b``/``T04``/      data abort, prefetch abort, unaligned        ``fault``
``T0c`` + thread      access (SIGSEGV 11), undefined instruction
                      (SIGILL 4), undefined syscall (SIGSYS 12)
                      debug.c:508-523
``T05 ... swbreak:;`` ``bkpt`` and ``svc 0xFF`` stop points        ``breakpoint`` (our Z0/Z1, or a hard-coded
                      (SIGTRAP), debug.c:546-555                   one: the session's own Z table tells)
``T05 ... watch:``    watchpoint hit (``watch:``/``rwatch:``/      ``breakpoint``
                      ``awatch:``), debug.c:557-566
``T02 thread:...``    ``EXCEVENT_USER_BREAK`` (a user ``svcBreak``) ``svcbreak``, unless we sent ``\x03`` and
                      debug.c:572-579; ``EXCEVENT_DEBUGGER_BREAK`` this is its answer: then ``interrupt``
                      (the answer to a debugger break) 582-619
``T00``/``S00``       attach break, signal 0, debug.c:526-541      ``other`` (``entry`` when it is the reply
                                                                   to our own ``vRun``/``vAttach``)
``T02`` first thread  ``ATTACH_THREAD`` of the main thread,        ``entry`` by position (reply to the launch)
                      debug.c:462-473
``T05create:;``       thread created, debug.c:479                  ``other``
``w..;tid``           thread exit, debug.c:489                     ``other``
``W00``, ``X0f``      process exit, debug.c:497-503, 315-319       ``exit``
syscall_entry/return  catch-syscall stops, debug.c:628-641         ``other``
====================  ===========================================  ==========================================

``entry`` is known by when it comes (the reply to ``vRun``/``vAttach``), not by its fields (R2.1), so the caller passes
``entry=True``. A user ``svcBreak`` and our ``\x03`` answer look the same on the wire (both SIGINT), so the caller passes
``interrupt_sent=True`` while a ``\x03`` of ours is unanswered. Anything the table does not know is ``other``: no widened reads.
"""

from __future__ import annotations

from typing import Final, Literal

from threeds_mcp.gdb.rsp import RspError, Stop, is_stop_reply, parse_stop

StopKind = Literal["fault", "svcbreak", "interrupt", "breakpoint", "entry", "exit", "other"]

SIGINT: Final = 2
SIGILL: Final = 4
SIGTRAP: Final = 5
SIGSEGV: Final = 11
SIGSYS: Final = 12
FAULT_SIGNALS: Final = frozenset({SIGILL, SIGSEGV, SIGSYS})
#: The kinds that open the widened reads of R2.2 (entry and other open nothing; an exit leaves nothing to read).
WIDENING_KINDS: Final = frozenset({"fault", "svcbreak", "interrupt", "breakpoint"})
#: The kinds that leave the process stopped for good until the session acts (an interrupt we sent continues after its read).
STAYS_STOPPED: Final = frozenset({"fault", "svcbreak", "breakpoint"})
_WATCH_KEYS: Final = ("watch", "rwatch", "awatch")


def classify(reply: bytes, *, entry: bool = False, interrupt_sent: bool = False) -> tuple[StopKind, Stop | None]:
    """Map one stop reply to ``(kind, parsed stop)``; the stop is None for ``W``/``X`` and for anything unparseable (``other``)."""
    if not is_stop_reply(reply):
        return "other", None
    if reply[:1] in (b"W", b"X"):
        return "exit", None
    try:
        stop = parse_stop(reply)
    except RspError:
        return "other", None
    if entry:
        return "entry", stop
    if reply[:1] != b"T":
        return "other", stop
    if stop.signal in FAULT_SIGNALS:
        return "fault", stop
    if stop.signal == SIGTRAP and ("swbreak" in stop.extra or any(key in stop.extra for key in _WATCH_KEYS)):
        return "breakpoint", stop
    if stop.signal == SIGINT and stop.thread:
        return ("interrupt" if interrupt_sent else "svcbreak"), stop
    return "other", stop
