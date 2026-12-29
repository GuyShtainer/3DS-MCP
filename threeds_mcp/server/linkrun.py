"""``LinkRunner``: how a link-route tool opens the link, reads the console's granted folders and classes the result.

It is the shared body of the file tools and the grant tools (PLAN 6.2, 6.3a, 9.2, 9.3): route (link only, or ``auto`` for a
tool that also has a stock road), open ``Link`` in a worker thread with the gate's time as the budget, read ``GRANT_LIST`` at
every connect (the Mac's second wall, PLAN 6.3a), run the tool's call, and turn the ``Settled`` into OK, REFUSED, FAILED or
UNKNOWN. UNKNOWN is never weakened; the gate latches it.
"""

from __future__ import annotations

import contextlib
import dataclasses
import threading
import time
from collections.abc import Callable
from typing import Any

import anyio

from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.armstate import low_memory_notice
from threeds_mcp.link.detect import CAP_ARM, CAP_FILES, CAP_GRANTS
from threeds_mcp.link.neutral import udp_neutral_step
from threeds_mcp.server import lastwrite
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, ToolResult, failed, refused
from threeds_mcp.server.routing import RouteDecision, RouteTable, settled_result

SETTLE_MARGIN_S = link.CONNECT_TIMEOUT_S + 3 * link.IO_TIMEOUT_S + link.POLL_S
FILE_MARGIN_S = 6.0  # the file tools: a connect and one poll; their budgets are the stock ones (10 s and 30 s)
LOST_CODES = {"link_lost", "unreachable", "not_paired", "inert", "bad_key"}
LinkFactory = Callable[[link.LinkTarget], link.Link]
_REFUSAL_REASONS = {"not_granted": Reason.NOT_GRANTED, "path_policy": Reason.PATH_POLICY, "grant_never": Reason.GRANT_NEVER,
                    "bad_argument": Reason.BAD_ARGUMENT, "preflight": Reason.BAD_ARGUMENT, "battery_low": Reason.BATTERY_LOW}


def default_link_factory(target: link.LinkTarget) -> link.Link:
    """The real ``Link``: with the neutral step to the console's input port, run before an input ``DISARM``, ``NET_RELEASE`` and
    ``REBOOT`` (PLAN 4.3). A test passes its own factory."""
    return link.Link(target, neutral_step=udp_neutral_step(target.host))


class _NoNote(Exception):
    """The note of the write could not be written, so nothing of the call was sent."""


class GrantView:
    """The console's granted folders as the Mac last read them (``/folder`` form). The console's file is the one that counts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._folders: list[str] = []
        self.known = False
        self.last: link.Settled | None = None  # the newest GRANT_LIST answer; None after a clear (a lost route, a failed read)

    @property
    def folders(self) -> list[str]:
        with self._lock:
            return list(self._folders)

    def set(self, folders: list[str]) -> None:
        with self._lock:
            self._folders, self.known = list(folders), True

    def clear(self) -> None:
        """Forget every grant (PLAN 6.3a): a grant has no meaning when the list could not be read or the route is not the link."""
        with self._lock:
            self._folders, self.known = [], False
            self.last = None

    def refresh(self, lk: link.Link) -> link.Settled:
        """GRANT_LIST over the control connection (read-only). A failed read empties the view (never keeps the old list).
        The answer is kept in ``last`` for a tool that only wants the list read at this connect."""
        settled = lk.read_only(frames.ROLE_CONTROL, lambda c: frames.decode_grant_list(c.call_s(frames.T_GRANT_LIST, b"")))
        if settled.kind is link.ResultKind.OK:
            self.set(settled.value)  # type: ignore[arg-type]
        else:
            self.clear()
        self.last = settled
        return settled


def render(settled: link.Settled, what: str, **data: Any) -> ToolResult:
    """``settled_result`` plus the refusal codes of the file and grant tools (``not_granted`` and the like)."""
    if settled.kind is link.ResultKind.REFUSED and settled.code in _REFUSAL_REASONS:
        return refused(_REFUSAL_REASONS[settled.code], f"{what}: {settled.message}")
    return settled_result(settled, what, route="link", **data)


KEPT_S = 3.0  # a connection kept between two questions of one play lives this long at most, counted from its connect
KEPT_STATUS_S = 2.0  # the silence a STATUS may keep on a reused connection (a fresh one has the link's usual 10 s)


@dataclasses.dataclass
class _Kept:
    link: link.Link
    owner: object  # the session whose play it is
    end: float  # monotonic
    timer: threading.Timer


@contextlib.contextmanager
def quick_status(lk: link.Link, reused: bool) -> Iterator[None]:
    """On a reused connection the STATUS inside this block may be silent for ``KEPT_STATUS_S`` only: a connection that died
    while it waited is found fast. A reply to a state-changing command has its own silence time and is not touched."""
    if not reused:
        yield
        return
    client = lk.client(frames.ROLE_CONTROL)
    usual, client._io_timeout = client._io_timeout, KEPT_STATUS_S
    try:
        yield
    finally:
        client._io_timeout = usual


def _close(lk: link.Link) -> None:
    """Leave a link as ``with`` would (a stand-in link may have no ``close``)."""
    lk.__exit__(None, None, None)


def _died_waiting(settled: link.Settled) -> bool:
    """A loss that proves no command went out: the connect or the STATUS before it failed, or a read was lost."""
    return settled.kind is link.ResultKind.FAILED and settled.code in ("link_lost", "unreachable") and settled.proof in ("nothing_sent", "read_only")


class LinkRunner:
    """Runs one call on the link for a console tool. ``grants`` is read at every connect when the fork reports grants."""

    def __init__(self, routes: RouteTable, grants: GrantView, *, link_target: Callable[[], Any] | None = None,
                 link_factory: LinkFactory | None = None) -> None:
        self.routes, self.grants = routes, grants
        routes.add_lost_hook(grants.clear)  # a lost link or a reboot: the view is read again at the next connect
        self._target = link_target or link.default_link_target
        self._factory = link_factory or default_link_factory
        self._status_observers: list[Callable[[Any], None]] = []  # a catch session's boot-count watch (KIT-PLAN S5, N8)
        self._kept: _Kept | None = None  # the connection one play carries from one question to the next
        self._kept_lock = threading.Lock()
        self._drops = 0  # counts ``drop_kept``: a connection taken before a drop is never kept after it
        routes.add_lost_hook(self.drop_kept)  # a lost link, a reboot, or the machine lock was away

    def drop_kept(self) -> None:
        """Close the kept connection (safe when there is none). Every other link call of this console runs this first: the
        console gives a role to its newest sign-in, so two connections would push each other off."""
        with self._kept_lock:
            self._drops += 1
            kept, self._kept = self._kept, None
        if kept is not None:
            kept.timer.cancel()
            _close(kept.link)

    def _take(self, owner: object) -> tuple[link.Link | None, float, int]:
        """The kept connection when it is ``owner``'s and young enough: ``(link or None, its end, the drop count now)``. Any
        other one is closed."""
        with self._kept_lock:
            kept = self._kept
            if kept is not None and kept.owner is owner and time.monotonic() < kept.end:
                self._kept = None
                kept.timer.cancel()
                return kept.link, kept.end, self._drops
        self.drop_kept()
        return None, 0.0, self._drops

    def _keep(self, lk: link.Link, owner: object, end: float, drops: int) -> bool:
        """Keep ``lk`` for ``owner``'s next question. False (the caller closes it) when its time is over or a drop came meanwhile."""
        left = end - time.monotonic()
        with self._kept_lock:
            if left <= 0 or drops != self._drops or self._kept is not None:
                return False
            timer = threading.Timer(left, self._expire, args=(lk,))
            timer.daemon = True
            self._kept = _Kept(lk, owner, end, timer)
            timer.start()
        return True

    def _expire(self, lk: link.Link) -> None:
        with self._kept_lock:
            if self._kept is None or self._kept.link is not lk:
                return
            self._kept = None
        _close(lk)

    @property
    def arm_carried(self) -> bool:
        """True when the console the route table knows has CAP_ARM (STATUS bytes 110 and 111 are then expected)."""
        detection = self.routes.detection
        return detection is not None and detection.has(CAP_ARM)

    def add_status_observer(self, callback: Callable[[Any], None]) -> Callable[[], None]:
        """Call ``callback(status)`` with each STATUS any link of this runner reads (every call makes its own ``Link``, so the
        observer rides on each one). Returns the remover (safe twice)."""
        self._status_observers.append(callback)

        def remove() -> None:
            if callback in self._status_observers:
                self._status_observers.remove(callback)

        return remove

    def _observe(self, lk: link.Link) -> link.Link:
        for callback in list(self._status_observers):
            lk.add_status_observer(callback)
        return lk

    def open_link(self) -> link.Link | None:
        """A new ``Link`` for a job that outlives one tool call (a folder copy), or None when no key is stored. The caller closes it."""
        self.drop_kept()
        target = self._target()
        return None if target is None else self._observe(self._factory(target))

    async def decide(self, tool: str, *, bit: int = CAP_FILES, link_only: bool = False, requested: str = "auto") -> RouteDecision:
        """The road for ``tool``: link, or stock for a tool that has one (``auto``), or the road ``requested`` names (``ftp`` is
        answered for every tool: the FTP runner makes the look)."""
        return await self.routes.resolve(requested, bit=bit, link_only=link_only, tool=tool)

    async def run(self, session: GateSession, tool: str, what: str, call: Callable[[link.Link, float], link.Settled], *,
                  decision: RouteDecision | None = None, render_with: Callable[[link.Settled], ToolResult] | None = None,
                  margin_s: float = SETTLE_MARGIN_S, effect: str | None = None, own_budget_s: float | None = None, notices: bool = True, wrote: lastwrite.Wrote | None = None,
                  look: Callable[[link.Link, float], None] | None = None, grants: bool = True,
                  play: bool = False, keep: Callable[[link.Settled], bool] | None = None,
                  reused: Callable[[bool], None] | None = None) -> ToolResult:
        """Resolve (link only unless ``decision`` is passed), connect, read the grants, run ``call`` and class its ``Settled``.
        ``effect`` (a text) marks the call as state-changing: the gate's effect-pending mark is set in the worker thread once the
        grant list is read (before ``call`` and its wall) and cleared on the async side once the thread has returned, so a gate cut
        or an exception after that can only end UNKNOWN (PLAN 3.4). A failure of the read-only grant list sends nothing and is not marked.
        ``wrote`` writes the note of the write (``lastwrite``) directly before the mark, or says ``NOT_A_WRITE``; with ``effect``
        and no ``wrote`` both slots are noted as not known. A note that cannot be written ends the call FAILED, nothing sent.
        ``look(link, budget_s)`` runs directly before the note, for what the note must read first; it changes nothing.
        ``own_budget_s`` gives the call its own time instead of the gate's time left minus ``margin_s`` (the arming step of the gate,
        which the caller has made room for in the gate's deadline). The first result after a loss carries the arm notice, and a
        call that ends short of OK with the console low on memory says so and how to fix it (PLAN 4.4, S3); ``notices=False`` for a
        step whose result is thrown away (it must not use the notice up).
        ``grants=False`` asks no grant list: a STATUS or an ARM opens no folder. ``play`` marks a question of one play of input:
        it may go on the connection ``session``'s last question kept, and ``reused`` is told which it was, before ``call``.
        ``keep`` says of an OK answer whether to leave the connection open for the next question (``KEPT_S`` at most). Every
        call without ``play`` closes a kept connection first. A kept connection found dead before any command went out is
        replaced once and ``call`` runs again; a command that went out is never sent twice."""
        if decision is None:
            decision = await self.decide(tool, link_only=True)
        if decision.refusal is not None or decision.route != "link":
            self.grants.clear()  # a grant widens the link route only
        if decision.refusal is not None:
            return decision.refusal
        target = self._target()
        if target is None:
            return refused(Reason.LINK_NOT_PAIRED, "no link key is stored; install the fork and pair first")
        t0 = time.monotonic()
        budget_s = own_budget_s if own_budget_s is not None else max(session.time_left_s() - margin_s, 0.0)  # read here: the worker thread cannot be cut
        detection = self.routes.detection
        has_grants = detection is not None and detection.has(CAP_GRANTS)
        if not has_grants:
            self.grants.clear()

        last_status: list[Any] = []

        def work() -> link.Settled:
            lk, end, drops = self._take(session) if play else (None, 0.0, 0)
            old = lk is not None
            if not play:
                self.drop_kept()
            kept = False

            def left_s() -> float:
                return max(budget_s - (time.monotonic() - t0), 0.0)

            def fresh() -> tuple[link.Link, float, int]:
                return self._observe(self._factory(target)).__enter__(), time.monotonic() + KEPT_S, self._drops

            if lk is None:
                lk, end, drops = fresh()
            try:
                lk.set_limit(lk.clock.now() + left_s())  # every wait of this call, the connect and the grant list included, ends with its budget (M6 re-check 3 N2)
                if has_grants and grants:
                    self.grants.refresh(lk)  # read-only: nothing changes on the console, so no mark yet (M6b re-check 2 S2)
                if look is not None:
                    look(lk, left_s())
                note = wrote
                if note is None and effect:  # a caller that says nothing about its write: no check may read the write before it
                    note = lambda: lastwrite.note_both_unknown(lastwrite.here(), effect)  # noqa: E731
                if callable(note):
                    try:
                        note()
                    except OSError as error:
                        raise _NoNote from error
                if effect:
                    session.mark_effect_pending(effect)  # a plain attribute write: from here a frame may go out
                if reused is not None:
                    reused(old)
                settled = call(lk, left_s())
                if old and _died_waiting(settled):  # nothing that changes the console went out: once more, on a new one
                    _close(lk)
                    lk, end, drops = fresh()
                    lk.set_limit(lk.clock.now() + left_s())
                    if reused is not None:
                        reused(False)
                    settled = call(lk, left_s())
                self.routes.note_status(lk.last_status)
                last_status.append(lk.last_status)
                if keep is not None and settled.kind is link.ResultKind.OK and keep(settled):
                    kept = self._keep(lk, session, end, drops)
                return settled
            finally:
                if not kept:
                    _close(lk)

        try:
            settled = await anyio.to_thread.run_sync(work)  # an exception here leaves a set mark in place: the gate ends it UNKNOWN
        except _NoNote:
            return failed(Reason.STATE_DIR_UNUSABLE, f"{what}: the note of the last write could not be kept on this Mac, so nothing was sent")
        if effect:
            session.clear_effect_pending()  # the thread returned a verdict; an UNKNOWN verdict is latched by the gate itself
        if settled.kind is link.ResultKind.UNKNOWN or settled.code in LOST_CODES:
            self.routes.mark_lost(f"{what}: the connection was lost")
        result = render_with(settled) if render_with else render(settled, what)
        return self._with_notices(result, settled, last_status[0] if last_status else None) if notices else result

    def _with_notices(self, result: ToolResult, settled: link.Settled, status: Any) -> ToolResult:
        """Add to the result's text and data, once: the arm notice of a link that came back with a service still on, and (for a call
        that did not end OK) the low-memory words with the way out. Nothing about the result's class changes."""
        notes = [n for n in (self.routes.take_notice(),
                             low_memory_notice(status) if settled.kind is not link.ResultKind.OK else None) if n]
        if not notes:
            return result
        text = " ".join(notes)
        return dataclasses.replace(result, text=f"{result.text}. {text}" if result.text else text, data={**result.data, "notice": text})


__all__ = ["GrantView", "LinkFactory", "LinkRunner", "default_link_factory", "quick_status", "render"]
