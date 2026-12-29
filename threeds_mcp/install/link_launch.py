"""The link's part of ``n3ds_launch`` and ``n3ds_kill`` for a title the link installed (request X7; PLAN 7.5 steps 3 and 4).

``gdb/`` may not import ``link/``, so the wiring hands it three hooks (``gdb.tools.LinkHooks``) built here:

- ``owned``: does the console's title list show the title, installed by the link? (the launch of any app but the test app needs it)
- ``arm``: ARM the debugger (bit 2) unless it is on. The reply says who started it: state 1 the link, state 2 already on (by
  hand). True only for state 1, so the one ``DISARM`` after the kill is never for a debugger started by hand.
- ``disarm``: DISARM the debugger. A lost-reply settle reads STATUS byte 111 instead (2 = by the link): ``_started_by_link``
  knows both forms.

LF-4 adds two more, ``launch_app`` and ``close_app`` (LAUNCH-FIX-PLAN M6): ``launch_app`` is APP_LAUNCH through ``Link.app_launch`` (LF-3);
``close_app`` sends nothing since LF-CLOSE (4.4): it raises REFUSED ``close_from_home``. ``hand_close`` (CLOSE-SWITCH part B) is the one close that is sent: built only
when ``app_close = true`` in console.toml, and called only by an ``n3ds_kill`` the client made itself (``arming.close_by_hand``). The Settled results of a launch map to the four kinds: OK returns, REFUSED raises ``Refused``, FAILED raises ``Failed``,
UNKNOWN raises ``Unknown`` (latches). The orchestration (the BASE+3 connect, the settle by OP_QUERY) is not here: the Link settles its own
frames, and ``gdb/arming.py`` connects only after an OK with ``caught`` = 1.

The clock lever (a boosted-job launch refusal) is NOT here: H1a-12 did not keep it (PLAN 5.4).
"""

from __future__ import annotations

from collections.abc import Callable

import anyio

from threeds_mcp.gdb.client import AppStart
from threeds_mcp.gdb.tools import LinkHooks
from threeds_mcp.input.tools import home_script
from threeds_mcp.install.daily_save import copy_before_open
from threeds_mcp.install.link_install import LinkTitles
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.armstate import started_by_link as _started_by_link
from threeds_mcp.link.armstate import with_low_memory
from threeds_mcp.link.detect import CAP_APP_LAUNCH, CAP_ARM, CAP_TITLE_LIST
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.lastwrite import NOT_A_WRITE
from threeds_mcp.server.linkrun import FILE_MARGIN_S, LinkRunner
from threeds_mcp.server.results import CLOSE_FROM_HOME_TEXT, MODULE_CLOSE_OFF_TEXT, Failed, Reason, Refused, Unknown, ok
from threeds_mcp.unattended import policy as pol

DEBUGGER_BIT = 2
APP_WAIT_MS = 15000  # the frame's wait (1000..30000): the host deadline is this plus 10 s (plan 4.3)
APP_MODE_NS = 0  # route A: NS LaunchApplication
GDB_PID_OFFSET = 1  # Luma's GDB pid is the kernel pid + 1 on a multiprocess session (sysmodules/rosalina/include/gdb/thread.h:12-20); the host always sends qSupported:multiprocess+
# LF-CLOSE: the one text of every refusal of a close is ``CLOSE_FROM_HOME_TEXT`` (server/results.py).
CLOSE_HOME_SETTLE_S = 1.5  # hand_close: after the HOME press, before the second APP_CLOSE: the app is sent to the background
APP_IO_ORDERED = 0x4503  # APP_CLOSE FAILED io detail: the order was accepted, the title was not gone in 5 s (PROTOCOL.md, LF-7a)
RM_APPLET = 51  # the 3DS result-code module of the APT service (libctru result.h RM_APPLET)
CLOSE_STAYED_FRONT_TEXT = "the app stayed in front after HOME; close it from HOME"
CLOSE_STILL_RUNNING_TEXT = "the app was told to close and is still running: close it from HOME, or hold POWER"
APP_NS_FLAGS = 0x4  # the first value of the R4 sweep; if a sitting finds another winner, change it here


def _gdb_pid(kernel_pid: int) -> int:
    """The module's kernel pid as the GDB stub numbers it; 0 (unknown) stays 0 so the caller matches by osdata."""
    return kernel_pid + GDB_PID_OFFSET if kernel_pid else 0


_KEPT_REFUSALS = {"perm_off": Reason.FLAG_OFF, "not_owned": Reason.NOT_OWNED}  # the console refused before it changed anything


def build_link_hooks(runner: LinkRunner, *, app_close: bool = False, load: Callable[[], pol.Policy] | None = None) -> LinkHooks:
    """The hooks of the link route. ``app_close`` (``app_close = true`` in console.toml, read once by the wiring) adds ``hand_close``; off, the field is None. ``load``: the rules the
    day's save copy is judged by (None: the installed ones)."""
    rules = {} if load is None else {"load": load}
    async def one(session: GateSession, tool: str, bit: int, call, effect: str | None) -> link.Settled | None:  # noqa: ANN001
        """One link call, or None when the link route is not there for it (a stock console, no capability)."""
        decision = await runner.decide(tool, bit=bit, link_only=True)
        if decision.refusal is not None or decision.route != "link":
            return None
        box: list[link.Settled] = []

        def with_box(lk: link.Link, budget_s: float) -> link.Settled:
            got = call(lk, budget_s)
            box.append(with_low_memory(got, lk.last_status))  # S-2: the cause and the way out ride on the outcome's text
            return got

        await runner.run(session, tool, tool, with_box, decision=decision, render_with=lambda _s: ok(""), margin_s=FILE_MARGIN_S,
                         effect=effect, notices=False, wrote=NOT_A_WRITE)
        return box[0] if box else None

    async def owned(session: GateSession, title_id_hex: str) -> bool:
        got = await one(session, "n3ds_launch", CAP_TITLE_LIST, lambda lk, b: LinkTitles(lk).list(b), None)
        if got is None or got.kind is not link.ResultKind.OK:
            return False
        entry = got.value.find(int(title_id_hex, 16))  # type: ignore[union-attr]
        return entry is not None and entry.owned

    async def arm(session: GateSession) -> bool:
        got = await one(session, "n3ds_launch", CAP_ARM, lambda lk, b: lk.arm(DEBUGGER_BIT, budget_s=b), "ARM the debugger")
        if got is None:
            return False  # no link ARM: the debugger is on by hand, as before
        if got.kind is link.ResultKind.UNKNOWN:
            raise Unknown(Reason.LINK_UNSETTLED, f"ARM of the debugger could not be proven: {got.message or got.code}")
        if got.kind is not link.ResultKind.OK:
            return False
        # Check 7 may have started the debugger in this very call (its ARM answered state 1); this ARM then reads "already on", but
        # the service is still the link's to stop after the kill (S2, PLAN 2.5).
        return _started_by_link(got) or bool(getattr(session, "debugger_started_by_link", False))

    async def disarm(session: GateSession) -> str:
        got = await one(session, "n3ds_kill", CAP_ARM, lambda lk, b: lk.arm(DEBUGGER_BIT, disarm=True, budget_s=b), "DISARM the debugger")
        if got is None:
            return "the link could not be reached to stop the debugger it started"
        if got.kind is link.ResultKind.UNKNOWN:
            raise Unknown(Reason.LINK_UNSETTLED, f"DISARM of the debugger could not be proven: {got.message or got.code}")
        if got.kind is not link.ResultKind.OK:
            return f"DISARM of the debugger did not complete ({got.message or got.code}); it may still be on"
        return ""

    def raise_for(got: link.Settled | None, what: str) -> link.Settled:
        """The four kinds of a settled app frame as the tool-side outcomes; the returned Settled is OK."""
        if got is None:
            raise Refused(Reason.LINK_UNSUPPORTED, f"{what}: the link route is not there (a stock console, or no app-launch capability)")
        text = f"{what}: {got.message or got.code}"
        if got.kind is link.ResultKind.OK:
            return got
        kept = _KEPT_REFUSALS.get(got.code)  # the module's own refusal keeps its reason (LF-6a minor 9), whichever kind carried it
        if kept is not None:
            raise Refused(kept, text)
        if got.kind is link.ResultKind.REFUSED:
            raise Refused(Reason.BAD_ARGUMENT, text)
        if got.kind is link.ResultKind.FAILED:
            raise Failed(Reason.LINK_ERROR, text)
        raise Unknown(Reason.LINK_UNSETTLED, f"{text} (the outcome could not be proven)")

    async def launch_app(session: GateSession, title_id_hex: str, catch: bool) -> AppStart:
        title = int(title_id_hex, 16)
        await copy_before_open(session, title_id_hex, one, **rules)  # full control: today's copy of the save folder, or no open
        got = raise_for(
            await one(session, "n3ds_launch", CAP_APP_LAUNCH,
                      lambda lk, b: lk.app_launch(title, catch=catch, mode=APP_MODE_NS, wait_ms=APP_WAIT_MS, ns_flags=APP_NS_FLAGS, budget_s=b),
                      "launch the application"),
            "APP_LAUNCH",
        )  # fmt: skip
        value = got.value
        if value is None and catch:  # OP_QUERY done-ok settled a lost reply: the title is held, its pid unknown (LF-6a, review finding 1)
            return AppStart(caught=True, pid=0)  # the caller matches the BASE+3 stop pid against osdata, else UNKNOWN
        return AppStart(caught=bool(getattr(value, "caught", False)), pid=_gdb_pid(int(getattr(value, "pid", 0))))

    async def keep_copy(session: GateSession, title_id: int) -> None:
        await copy_before_open(session, f"{title_id:016X}", one, **rules)

    async def close_app(session: GateSession, title_id_hex: str) -> None:
        """LF-CLOSE: no close is sent behind HOME's back, no HOME is pressed; the human closes the app from HOME."""
        raise Refused(Reason.CLOSE_FROM_HOME, CLOSE_FROM_HOME_TEXT)

    def is_ns_refusal(got: link.Settled | None) -> bool:
        """APP_CLOSE FAILED ``NS`` whose detail is an APT result (failure bit set, module RM_APPLET): the module's APT order was refused
        because the app is in front (LF-7a; LF-7c1 B5). Any other NS failure (a service that would not open, a bad handle) is not this
        refusal: no HOME press, it is reported as it is."""
        if got is None or got.kind is not link.ResultKind.FAILED or got.code != "ns":
            return False
        return bool(got.detail & 0x80000000) and ((got.detail >> 10) & 0xFF) == RM_APPLET

    def is_module_close_off(got: link.Settled | None) -> bool:
        """APP_CLOSE FAILED ``policy`` 0x4504: the module answered every close with its refusal, so it was built without the close switch."""
        return got is not None and got.kind is link.ResultKind.FAILED and got.code == "policy" and got.detail == frames.APP_REFUSE_HOME

    def check_still_running(got: link.Settled | None) -> None:
        """FAILED ``io`` 0x4503: the order was accepted and the app did not go within 5 s (LF-7a); the host cannot kill it."""
        if got is not None and got.kind is link.ResultKind.FAILED and got.code == "io" and got.detail == APP_IO_ORDERED:
            raise Failed(Reason.LINK_ERROR, f"APP_CLOSE: {CLOSE_STILL_RUNNING_TEXT}")

    async def close_once(session: GateSession, title: int) -> link.Settled | None:
        return await one(session, "n3ds_kill", CAP_APP_LAUNCH, lambda lk, b: lk.app_close(title, budget_s=b), "close the application")

    async def hand_close(session: GateSession, title_id_hex: str) -> None:
        """CLOSE-SWITCH part B: APP_CLOSE; if the module's order is refused (the app is in front), one HOME press and one more APP_CLOSE
        (at most one HOME and two close frames). Returns when the order was accepted: the module's answer is UNKNOWN ``home_unproven``
        (the process ending proves nothing about HOME's card), and the caller proves "gone" with a fresh process list. Every other
        UNKNOWN is raised as ``Unknown``; a module without the switch (POLICY 0x4504) is REFUSED with no HOME press and no second frame."""
        title = int(title_id_hex, 16)
        got = await close_once(session, title)
        if is_module_close_off(got):
            raise Refused(Reason.CLOSE_FROM_HOME, MODULE_CLOSE_OFF_TEXT)
        if is_ns_refusal(got):
            outcome = await session.play(home_script(session))
            if not outcome.ok:
                raise Failed(Reason.PLAY_FAILED, f"APP_CLOSE was refused and the HOME press failed: {outcome.error}")
            await anyio.sleep(CLOSE_HOME_SETTLE_S)
            got = await close_once(session, title)
            if is_ns_refusal(got):
                raise Failed(Reason.LINK_ERROR, f"APP_CLOSE: {CLOSE_STAYED_FRONT_TEXT}")
        check_still_running(got)
        if got is not None and got.kind is link.ResultKind.UNKNOWN and got.code == "home_unproven":
            return
        raise_for(got, "APP_CLOSE")

    return LinkHooks(owned=owned, arm=arm, disarm=disarm, launch_app=launch_app, close_app=close_app, close_refusal=CLOSE_FROM_HOME_TEXT,
                     keep_copy=keep_copy, hand_close=hand_close if app_close else None)


__all__ = ["build_link_hooks"]
