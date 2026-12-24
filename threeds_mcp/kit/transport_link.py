"""The kit app's files over the Rosalina link (KIT-PLAN 2.K10, mcp-310; the plan paragraph is Part C of ``K10-HASH-RECHECK.md``).

``LinkKitFiles`` is the ``KitFiles`` of ``threeds_mcp/kit/client.py`` on the server's ``LinkRunner``. It goes link only
(``decide("kit", link_only=True)``): a route refusal ends the call, and the stock vFile road is never taken. Each method
opens a fresh link and closes it after. The names are checked first, with nothing sent for any other name:

* writes: ``/3ds-mcp/kit/req-<n>.txt`` (and its ``.tmp``) only; ``put_file`` (K11, KIT-JOIN2) only ``/3ds-mcp/kit/plugins/<sha256>.3gx`` and
  ``/3ds-mcp/kit/mods/<run>-<8 hex>/romfs/<rel>`` or ``.../code.ips``, through the one put seam of the hbldr route (``LinkHbFiles``:
  a fresh link per call, the effect marked pending (a bulk job: from its start to its end), a file over the link's put cap as a bulk job);
* reads: ``/luma/kit/res-<n>.txt``, ``/luma/kit/res-<n>-replayed.txt`` and ``/luma/kit/journal.txt`` only.

There is no delete: the kit prunes its own results, and a leftover ``.tmp`` is ignored by the kit (it takes only
``req-<digits>.txt``). The wall of the generic file tools is not loosened: this class uses ``FsOps`` with its own exact-name list.

Caps: ``put_request`` 15 s in all (stat 3 s, write 7 s, rename 5 s; ``FS_RENAME`` never replaces, so the rename is the create-
exclusive step); ``read_result`` 8 s, at most 64 KiB; ``read_journal_tail`` 8 s, the last 8 KiB.

Answers on a failure (never weaker than the probe's): a route refusal, or a call the link could not start, is REFUSED
(``link_unreachable`` or the route's own reason) with nothing sent. A name already taken, or a stat or write that failed before the
rename was sent, is ``OSError`` (the client turns it into FAILED ``kit_refused``). A rename that was sent but did not settle is
UNKNOWN ``kit_no_result`` (a request, unlike the probe's inert one, is served by the next kit launch). ``read_result`` returns None
only for ``not_found``; any other failure is UNKNOWN ``kit_no_result``. ``read_journal_tail`` raises ``OSError`` on any failure
other than ``not_found`` (None).
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from typing import Any, Protocol

import anyio
import anyio.to_thread

from threeds_mcp.appprobe.transport_link import BUSY_WIRELESS_OFF
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.kit.client import bad_segment
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.link.frames import FsEntry
from threeds_mcp.server import lastwrite
from threeds_mcp.server.linkrun import LOST_CODES, LinkRunner
from threeds_mcp.server.results import Reason, Refused, Unknown

LOG = logging.getLogger(__name__)
INBOX = "/3ds-mcp/kit"
STATE = "/luma/kit"
TMP_SUFFIX = ".tmp"
JOURNAL = f"{STATE}/journal.txt"
RESULT_CAP_BYTES = 64 * 1024
JOURNAL_TAIL_BYTES = 8 * 1024
PUT_CAP_S, STAT_CAP_S, WRITE_CAP_S, RENAME_CAP_S = 15.0, 3.0, 7.0, 5.0
READ_CAP_S = 8.0
_NOT_STARTED = frozenset({"not_paired", "inert", "bad_key", "unsupported", "unreachable"})  # nothing went out
PLUGIN_PATH = re.compile(re.escape(INBOX) + r"/plugins/[0-9a-f]{64}\.3gx")
MOD_PATH = re.compile(re.escape(INBOX) + r"/mods/[0-9a-z]{1,16}-[0-9a-f]{8}/(?:code\.ips|romfs/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*)")
PUT_PATH = re.compile(f"(?:{PLUGIN_PATH.pattern})|(?:{MOD_PATH.pattern})")
_RESULT_NAME = re.compile(r"res-[0-9]{1,10}(?:-replayed)?\.txt")


class HbFilesPut(Protocol):
    """The put seam ``put_file`` goes through (``LinkHbFiles``)."""

    async def put(self, session: Any, path: str, data: bytes) -> None: ...


class _NotSent(Exception):
    """Internal: the link could not start the call; nothing changed."""


class LinkKitFiles:
    """``KitFiles`` over the link (see the module text)."""

    def __init__(self, runner: LinkRunner, put: HbFilesPut | None = None) -> None:
        self.runner = runner
        self._lock = anyio.Lock()
        self._put_seam = put  # the shared put seam (``LinkHbFiles`` with ``PUT_PATH``); None: put_file is REFUSED

    # ---- the road --------------------------------------------------------------------------------------------------
    async def _road(self) -> None:
        decision = await self.runner.decide("kit", link_only=True)
        if decision.refusal is not None:
            refusal = decision.refusal
            raise Refused(refusal.reason or Reason.LINK_UNREACHABLE, refusal.text or "the link route is refused")
        if decision.route != "link":
            raise Refused(Reason.LINK_UNREACHABLE, "the kit files need the link, and it is not usable; the stock road is never taken for them")

    @staticmethod
    def _unreachable(why: str) -> Refused:
        return Refused(Reason.LINK_UNREACHABLE, f"the link could not be started ({why}); nothing was sent")

    def _drop(self, why: str) -> None:
        self.runner.routes.mark_lost(f"kit files: {why}")

    def _open(self, budget_s: float) -> link.Link:
        fresh = self.runner.open_link()
        if fresh is None:
            raise _NotSent("no link key is stored")
        fresh.set_limit(fresh.clock.now() + budget_s)
        return fresh

    @staticmethod
    def _retrying(lk: link.Link, call: Callable[[], link.Settled]) -> link.Settled:
        """``call`` (read-only) again: once after a lost link, then up to 3 times while the console answers BUSY (a wireless off
        in progress is returned at once)."""
        settled = call()
        if settled.code == "link_lost":
            settled = call()
        for _ in range(3):
            if settled.code != "busy" or settled.detail == BUSY_WIRELESS_OFF:
                break
            lk.close_role(frames.ROLE_BULK)
            lk.clock.sleep(1.0)
            settled = call()
        return settled

    def _lost_check(self, settled: link.Settled) -> None:
        if settled.kind is link.ResultKind.UNKNOWN or settled.code in LOST_CODES:
            self._drop(settled.message or settled.code)

    def _not_started(self, settled: link.Settled) -> None:
        """Raise ``_NotSent`` when ``settled`` is a call the link could not start (or a lost link a retry did not mend)."""
        if settled.code in _NOT_STARTED or settled.code == "link_lost":
            self._drop(settled.message or settled.code)
            raise _NotSent(settled.message or settled.code)

    # ---- put_request -----------------------------------------------------------------------------------------------
    async def put_request(self, n: int, data: bytes) -> None:
        if isinstance(n, bool) or not isinstance(n, int) or not 0 < n < 2**32:
            raise Refused(Reason.PATH_POLICY, "the request number must be a positive 32-bit integer")
        if not data:
            raise Refused(Reason.BAD_ARGUMENT, "an empty request is never written")
        final = f"{INBOX}/req-{n}.txt"
        await self._road()
        try:  # a request can end UNKNOWN, and the kit then changes the card: no check may read the write before it
            lastwrite.note_unknown(lastwrite.here(), lastwrite.FILE_SLOT, "a request to the kit")
        except OSError as exc:
            raise Refused(Reason.STATE_DIR_UNUSABLE, "the note of the last write could not be kept on this Mac, so no request was written") from exc
        try:
            async with self._lock:
                await anyio.to_thread.run_sync(self._put_sync, final, final + TMP_SUFFIX, data)
        except _NotSent as exc:
            raise self._unreachable(str(exc)) from None

    def _put_sync(self, final: str, tmp: str, data: bytes) -> None:
        start = time.monotonic()

        def left(cap: float) -> float:
            return max(min(cap, PUT_CAP_S - (time.monotonic() - start)), 0.0)

        try:
            lk = self._open(PUT_CAP_S)
        except link.LinkError as exc:
            settled = link.settle_connect_error(exc)
            self._not_started(settled)
            raise OSError(f"the link did not connect ({settled.code}: {settled.message})") from exc
        try:
            ops = FsOps(lk)
            before = self._retrying(lk, lambda: ops.stat(final, left(STAT_CAP_S)))
            if before.kind is link.ResultKind.OK:
                raise FileExistsError(f"{final} already exists; the name was not touched")
            if before.code != "not_found":
                self._not_started(before)
                self._lost_check(before)
                raise OSError(f"the stat before the write failed ({before.code}: {before.message}); nothing was written")
            written = ops.write(tmp, data, left(WRITE_CAP_S))
            if written.kind is not link.ResultKind.OK:
                self._lost_check(written)
                raise OSError(f"writing {tmp} failed ({written.code}: {written.message}); the request name was never touched")
            moved = ops.rename(tmp, final, left(RENAME_CAP_S))
            if moved.kind is link.ResultKind.OK:
                return
            if moved.kind is link.ResultKind.FAILED and moved.code == "exists":
                raise FileExistsError(f"{final} was taken by another writer before the rename; the name was not overwritten")
            self._lost_check(moved)
            if moved.kind is link.ResultKind.UNKNOWN or moved.code in LOST_CODES:
                raise Unknown(Reason.KIT_NO_RESULT, f"the rename onto {final} was sent but not settled ({moved.code}: {moved.message}); "
                                                    "the request may exist and the next kit launch would serve it")
            raise OSError(f"the rename onto {final} failed ({moved.code}: {moved.message})")
        finally:
            lk.close()

    # ---- put_file --------------------------------------------------------------------------------------------------
    async def put_file(self, session: Any, path: str, data: bytes) -> None:
        """One plugin or mod file below the kit's inbox; any other name is REFUSED before any send. Route refusal or no link: REFUSED
        (nothing sent); sent but not settled: UNKNOWN (the put seam's own answers, with the effect marked pending on ``session`` for the small put and for a bulk job's whole run)."""
        if not isinstance(path, str) or not PUT_PATH.fullmatch(path) or bad_segment(path) is not None:
            raise Refused(Reason.PATH_POLICY, f"the kit client writes only {INBOX}/plugins/<sha256>.3gx and {INBOX}/mods/<run>-<hash>/romfs/... "
                                              f"or code.ips; {path!r} is outside them")
        if self._put_seam is None:
            raise Refused(Reason.LINK_UNREACHABLE, "no put seam is wired for the kit files; nothing was sent")
        await self._put_seam.put(session, path, data)

    # ---- read_result -----------------------------------------------------------------------------------------------
    async def read_result(self, name: str) -> bytes | None:
        if not isinstance(name, str) or not _RESULT_NAME.fullmatch(name):
            raise Refused(Reason.PATH_POLICY, f"{name!r} is not a kit result name (res-<n>.txt or res-<n>-replayed.txt)")
        await self._road()
        try:
            async with self._lock:
                settled = await anyio.to_thread.run_sync(self._get_sync, f"{STATE}/{name}", RESULT_CAP_BYTES, None)
        except _NotSent as exc:
            raise Unknown(Reason.KIT_NO_RESULT, f"the result could not be read: the link could not be started ({exc})") from None
        if settled.kind is link.ResultKind.OK:
            return bytes(settled.value)  # type: ignore[arg-type]
        if settled.code == "not_found":
            return None
        raise Unknown(Reason.KIT_NO_RESULT, f"reading {name} over the link failed ({settled.code}: {settled.message}); a result may exist")

    # ---- read_journal_tail -----------------------------------------------------------------------------------------
    async def read_journal_tail(self) -> bytes | None:
        await self._road()
        try:
            async with self._lock:
                settled = await anyio.to_thread.run_sync(self._get_sync, JOURNAL, None, JOURNAL_TAIL_BYTES)
        except _NotSent as exc:
            raise OSError(f"the journal could not be read: the link could not be started ({exc})") from None
        if settled.kind is link.ResultKind.OK:
            return bytes(settled.value)  # type: ignore[arg-type]
        if settled.code == "not_found":
            return None
        raise OSError(f"reading the journal over the link failed ({settled.code}: {settled.message})")

    def _get_sync(self, target: str, cap: int | None, tail: int | None) -> link.Settled:
        """Worker thread: one fresh link, closed after. ``cap``: a whole-file get; ``tail``: the last ``tail`` bytes."""
        try:
            lk = self._open(READ_CAP_S)
        except link.LinkError as exc:
            settled = link.settle_connect_error(exc)
            self._not_started(settled)
            return settled
        try:
            ops = FsOps(lk)
            if tail is None:
                settled = self._retrying(lk, lambda: ops.get(target, cap or RESULT_CAP_BYTES, READ_CAP_S))
            else:
                found = self._retrying(lk, lambda: ops.stat(target, READ_CAP_S))
                if found.kind is not link.ResultKind.OK:
                    settled = found
                else:
                    entry: FsEntry = found.value  # type: ignore[assignment]
                    want = min(tail, entry.size)
                    if want == 0:
                        settled = link.Settled(link.ResultKind.OK, "ok", "console_reply", value=b"")
                    else:
                        settled = self._retrying(lk, lambda: ops.read_range(target, entry.size - want, want))
            if settled.kind is not link.ResultKind.OK:
                self._not_started(settled)
                self._lost_check(settled)
            return settled
        finally:
            lk.close()


__all__ = ["LinkKitFiles"]
