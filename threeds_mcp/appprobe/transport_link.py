"""Probe data over the link (KIT-PLAN 2.K5, mcp-305): the ``files`` object of ``FilesTransport`` on the Rosalina link.

``LinkProbeFiles`` has the methods the transport calls (``put_new``, ``exists``, ``get_probe_answer``, ``cap_bytes``) and
sends them as the link's file commands when the route table says the link is up; otherwise (and for a call the link
could not even start) it hands the call to ``fallback``, the vFile ``SdFiles``, unchanged.

The write is create-exclusive without an exclusive flag (Q4 of KIT-PLAN, "the write check"): the console's ``FS_RENAME``
never replaces (``plat_fs_rename`` returns EXISTS before it calls ``FSUSER_RenameFile``), so the bytes go to
``<name>.tmp`` with the link's ordinary write and are then renamed onto the final name. A rename that finds the name taken
lost a race: a request is FAILED ``probe_write_race`` (never a silent overwrite), a marker is ``ProbeNameTaken`` (the same
marker name is the same request CRC, so the marker the transport wanted exists). Only the names of PLAN 3.2/3.3 (``req-*.bin``,
``scr-*.bin`` (an input script, up to ``PUT_NEW_SCRIPT_MAX_BYTES``), ``mic-*.bin``, ``cam-*.bin`` and ``go-*`` for writes, ``rsp-*.bin`` and ``boot.txt`` for reads) in the caller's own probe folder pass; the generic file tools still
may only STAT there.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import anyio
import anyio.to_thread

from threeds_mcp.files.asklog import AskEntry
from threeds_mcp.files.policy import PROBE_ROOT, in_probe_tree, wall_allows
from threeds_mcp.files.service import _PROBE_NAMES, _PROBE_PROC8, PUT_NEW_MAX_BYTES, PUT_NEW_LIMITS, PROBE_DELETE_CAP_S, FilesFailed, PutNewResult, ProbeNameTaken, _tag, ask_proof_entry, probe_delete_kind, probe_delete_route_ok, probe_seq_of, sha1
from threeds_mcp.link import client as link
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.link import frames
from threeds_mcp.link.frames import FsEntry
from threeds_mcp.server.linkrun import LOST_CODES, LinkRunner
from threeds_mcp.server.results import Reason, Refused, Unknown

LOG = logging.getLogger(__name__)
LINK_CAP_BYTES = 4 * 1024 * 1024  # one link read (the same cap as the file tools' link get)
TMP_SUFFIX = ".tmp"
PROBE_PUT_END_MARGIN_S = 1.0  # a probe put has a 5 s budget: the default 5 s end margin would leave no time to send data
BUSY_WIRELESS_OFF = 0x1D02  # the console's BUSY detail while a wireless off is in progress (PROTOCOL, RADIO_OFF)
BUSY_TEXT = "a wireless off is in progress; ask again after it"
_SCHEME = "sdmc:"
OWN_ROOT = "sdmc:/3ds-mcp"  # the app-owned files ``get_own`` may read (outside the probe tree)
_NOT_STARTED = frozenset({"not_paired", "inert", "bad_key", "unsupported", "unreachable"})  # nothing went out: the old route may be used


def _console_path(canon: str) -> str:
    """``sdmc:/3ds-mcp/...`` as the link names it (``/3ds-mcp/...``)."""
    return canon[len(_SCHEME):] if canon.lower().startswith(_SCHEME) else canon


class _NotSent(Exception):
    """Internal: the link could not start the call; nothing changed, so the caller may use the old route."""


class LinkProbeFiles:
    """``FilesTransport``'s ``files`` over the link, with ``fallback`` (the vFile ``SdFiles``) as the other route."""

    def __init__(self, runner: LinkRunner, fallback: Any, *, record: Callable[[dict[str, Any]], None]) -> None:
        self.runner, self.fallback = runner, fallback
        self._record = record  # required: the ``deleting`` line (S7) must have somewhere to go
        self._lock = anyio.Lock()
        self._link: link.Link | None = None
        self.last_route = ""  # "link" or "stock": the road the latest call took (tests, status)
        runner.routes.add_lost_hook(self._close_link)  # a lost link or a reboot leaves the kept connection stale (review S1b)

    def _close_link(self) -> None:
        link_, self._link = self._link, None
        if link_ is not None:
            link_.close()

    def end_call(self) -> None:
        """A probe tool call ended: close the link. It is kept only within one call (the poll loop); every other link tool opens
        its own and the console's AUTH replaces the role, so a connection kept longer would be dead (PROTOCOL 1, review S1c)."""
        self._close_link()

    def __getattr__(self, name: str) -> Any:  # everything the probe service reads off ``files`` besides the four methods
        return getattr(self.fallback, name)

    @property
    def cap_bytes(self) -> int:
        """The most one read returns: the link's cap when the link route is current, else the fallback's."""
        return LINK_CAP_BYTES if self.last_route == "link" else int(self.fallback.cap_bytes)

    def close(self) -> None:
        self._close_link()
        close = getattr(self.fallback, "close", None)
        if close is not None:
            close()

    # ---- the road ------------------------------------------------------------------------------------
    async def _on_link(self) -> bool:
        decision = await self.runner.decide("probe", link_only=False)
        up = decision.refusal is None and decision.route == "link"
        self.last_route = "link" if up else "stock"
        return up

    def _route_is_stale(self) -> bool:
        """True when ``decide`` would run a detection (after a ``mark_lost``, or an old cached no): 0.3 s + 3 s per op, outside any
        cap. Only the tidy asks: it never starts a detection (SDL-A4 A4-1)."""
        return self.runner.routes.redetect_due()

    def _drop(self, why: str) -> None:
        """The link was lost or is unusable: close it, and have the route table detect again before the next call."""
        self._close_link()
        self.runner.routes.mark_lost(f"probe files: {why}")

    def _open(self, budget_s: float) -> link.Link:
        """The kept link (opened on first use), limited to ``budget_s`` seconds from now."""
        if self._link is None:
            fresh = self.runner.open_link()
            if fresh is None:
                raise _NotSent("no link key is stored")
            self._link = fresh
        self._link.set_limit(self._link.clock.now() + budget_s)
        return self._link

    def _retrying(self, lk: link.Link, call: Callable[[], link.Settled]) -> link.Settled:
        """``call`` (a read-only command) again: once after a lost link (``read_only`` has closed the role, so the retry
        reconnects; the call changes nothing), then up to 3 times, the bulk connection renewed, a second apart, while the console
        answers BUSY because a role is still held. A BUSY from a wireless off in progress (``BUSY_WIRELESS_OFF``) is the console's
        own answer on a working link: it is returned at once, never renewed or retried."""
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

    @staticmethod
    def _busy(settled: link.Settled, what: str) -> FilesFailed:
        text = BUSY_TEXT if settled.detail == BUSY_WIRELESS_OFF else f"the console is busy ({settled.message})"
        return FilesFailed(f"{what} over the link was refused: {text}", Reason.BUSY)

    def _settle_read(self, settled: link.Settled, what: str) -> None:
        """Raise for a read-only call that did not end OK: ``_NotSent`` when it could not start, ``FilesFailed`` otherwise."""
        if settled.code in _NOT_STARTED:
            self._drop(settled.message or settled.code)
            raise _NotSent(settled.message or settled.code)
        if settled.code == "busy":
            raise self._busy(settled, what)
        if settled.code in LOST_CODES:
            self._drop(settled.message or settled.code)
        raise FilesFailed(f"{what} over the link failed: {settled.code}: {settled.message}", Reason.LINK_ERROR)

    # ---- names -----------------------------------------------------------------------------------------
    @staticmethod
    def _canon(path: str) -> str:
        from threeds_mcp.files.paths import PathError, canonical  # noqa: PLC0415

        try:
            return canonical(path)
        except PathError as exc:
            raise Refused(Reason.PATH_POLICY, f"path refused: {exc}") from exc

    @staticmethod
    def _name(canon: str, kinds: tuple[str, ...], *, proc8: str, session: int | None, seq: int | None) -> str:
        """The kind (``req``, ``go``, ``scr``, ``rsp`` or ``boot``) of a probe name in the caller's own folder, else ``Refused``."""
        head, _, name = canon.rpartition("/")
        root, _, folder = head.rpartition("/")
        if root != PROBE_ROOT or not _PROBE_PROC8.fullmatch(folder):
            raise Refused(Reason.PATH_POLICY, f"{canon} is not a file directly in {PROBE_ROOT}/<process>/")
        if not _PROBE_PROC8.fullmatch(proc8) or folder != proc8:
            raise Refused(Reason.PATH_POLICY, f"{canon} is not in the caller's own probe folder {PROBE_ROOT}/{proc8}/")
        if "boot" in kinds and name == "boot.txt":
            if session is not None or seq is not None:
                raise Refused(Reason.PATH_POLICY, "the boot file belongs to no session or seq")
            return "boot"
        for kind in kinds:
            pattern = _PROBE_NAMES.get(kind)
            found = pattern.fullmatch(name) if pattern is not None else None
            if found:
                fields = tuple(int(g, 16) for g in found.groups())
                if session is None or seq is None or fields[0] != session or fields[1] != seq:
                    raise Refused(Reason.PATH_POLICY, f"{canon} is not the caller's own session and seq")
                return kind
        raise Refused(Reason.PATH_POLICY, f"{name!r} is not a probe file name this call may use ({', '.join(kinds)})")

    # ---- exists ----------------------------------------------------------------------------------------
    @staticmethod
    def _no_stock(what: str) -> Refused:
        """``stock_ok=False`` (sound over the link, mcp-336 M2): a call that would take the vFile road is REFUSED instead."""
        return Refused(Reason.LINK_UNREACHABLE, f"{what} needs the link, and the link is not usable; the stock vFile road is never taken for it")

    async def link_up(self) -> bool:
        """True when the route table says the link is up now (no packet to the console, no stock call)."""
        return await self._on_link()

    async def exists(self, path: str, *, time_cap_s: float | None = None, stock_ok: bool = True) -> bool:
        canon = self._canon(path)
        if not await self._on_link():
            if not stock_ok:
                raise self._no_stock(f"exists {canon}")
            return bool(await self.fallback.exists(path, time_cap_s=time_cap_s))
        if not (in_probe_tree(canon) and wall_allows("read", _console_path(canon))):
            raise Refused(Reason.PATH_POLICY, f"exists of {canon} refused: the link stats only the probe folders here")
        cap = 30.0 if time_cap_s is None else max(time_cap_s, 0.1)
        try:
            async with self._lock:
                settled = await anyio.to_thread.run_sync(self._stat_sync, _console_path(canon), cap)
        except _NotSent:
            self.last_route = "stock"
            if not stock_ok:
                raise self._no_stock(f"exists {canon}") from None
            return bool(await self.fallback.exists(path, time_cap_s=time_cap_s))
        if settled.kind is link.ResultKind.OK:
            return True
        if settled.code == "not_found":
            return False
        try:
            self._settle_read(settled, f"exists {canon}")
        except _NotSent:
            self.last_route = "stock"
            if not stock_ok:
                raise self._no_stock(f"exists {canon}") from None
            return bool(await self.fallback.exists(path, time_cap_s=time_cap_s))
        return False  # unreachable: _settle_read always raises

    def _stat_sync(self, target: str, cap_s: float) -> link.Settled:
        try:
            lk = self._open(cap_s)
        except link.LinkError as exc:
            return link.settle_connect_error(exc)
        return self._retrying(lk, lambda: FsOps(lk).stat(target, cap_s))

    # ---- get_probe_answer ------------------------------------------------------------------------------
    async def get_probe_answer(
        self, path: str, *, proc8: str, session: int | None = None, seq: int | None = None, offset: int = 0, count: int | None = None,
        stock_ok: bool = True,
    ) -> bytes:  # fmt: skip
        canon = self._canon(path)
        self._name(canon, ("rsp", "rec", "boot", "snd"), proc8=proc8, session=session, seq=seq)
        if offset < 0 or (count is not None and (count < 0 or count > LINK_CAP_BYTES)):
            raise Refused(Reason.BAD_ARGUMENT, "get_probe_answer needs a non-negative offset and a count within the transfer cap")
        if not await self._on_link():
            if not stock_ok:
                raise self._no_stock(f"read {canon}")
            return bytes(await self.fallback.get_probe_answer(path, proc8=proc8, session=session, seq=seq, offset=offset, count=count))
        target = _console_path(canon)
        try:
            async with self._lock:
                settled = await anyio.to_thread.run_sync(self._get_sync, target, offset, count)
        except _NotSent:
            self.last_route = "stock"
            if not stock_ok:
                raise self._no_stock(f"read {canon}") from None
            return bytes(await self.fallback.get_probe_answer(path, proc8=proc8, session=session, seq=seq, offset=offset, count=count))
        if settled.kind is link.ResultKind.OK:
            return bytes(settled.value)  # type: ignore[arg-type]
        if settled.code == "not_found":
            raise FileNotFoundError(canon)
        try:
            self._settle_read(settled, f"read {canon}")
        except _NotSent:
            self.last_route = "stock"
            if not stock_ok:
                raise self._no_stock(f"read {canon}") from None
            return bytes(await self.fallback.get_probe_answer(path, proc8=proc8, session=session, seq=seq, offset=offset, count=count))
        raise AssertionError("unreachable")  # noqa: EM101

    async def probe_size(
        self, path: str, *, proc8: str, session: int | None = None, seq: int | None = None, stock_ok: bool = True
    ) -> int | None:  # fmt: skip
        """The size of a probe answer, recording or boot file over the link (None when absent); the stock road when the link is not
        usable (SDL-A5: before this the call went to the stock road through ``__getattr__`` even with the link up)."""
        canon = self._canon(path)
        self._name(canon, ("rsp", "rec", "boot"), proc8=proc8, session=session, seq=seq)
        if not await self._on_link():
            if not stock_ok:
                raise self._no_stock(f"size of {canon}")
            return await self.fallback.probe_size(path, proc8=proc8, session=session, seq=seq)
        try:
            async with self._lock:
                settled = await anyio.to_thread.run_sync(self._stat_sync, _console_path(canon), 30.0)
        except _NotSent:
            self.last_route = "stock"
            if not stock_ok:
                raise self._no_stock(f"size of {canon}") from None
            return await self.fallback.probe_size(path, proc8=proc8, session=session, seq=seq)
        if settled.kind is link.ResultKind.OK:
            return int(settled.value.size)  # type: ignore[union-attr]
        if settled.code == "not_found":
            return None
        try:
            self._settle_read(settled, f"size of {canon}")
        except _NotSent:
            self.last_route = "stock"
            if not stock_ok:
                raise self._no_stock(f"size of {canon}") from None
            return await self.fallback.probe_size(path, proc8=proc8, session=session, seq=seq)
        raise AssertionError("unreachable")  # noqa: EM101

    def _get_sync(self, target: str, offset: int, count: int | None) -> link.Settled:
        try:
            lk = self._open(30.0)
        except link.LinkError as exc:
            return link.settle_connect_error(exc)
        ops = FsOps(lk)
        if count is None:
            return self._retrying(lk, lambda: ops.get(target, LINK_CAP_BYTES, 30.0))
        found = self._retrying(lk, lambda: ops.stat(target, 30.0))
        if found.kind is not link.ResultKind.OK:
            return found
        entry: FsEntry = found.value  # type: ignore[assignment]
        want = max(min(count, entry.size - offset), 0)
        if want == 0:
            return link.Settled(link.ResultKind.OK, "ok", "console_reply", value=b"")
        return self._retrying(lk, lambda: ops.read_range(target, offset, want))

    # ---- get_own ---------------------------------------------------------------------------------------
    async def get_own(self, path: str) -> bytes:
        """Read a file the app itself keeps under ``sdmc:/3ds-mcp/`` (its boot file) over the link: no debug context is used.
        Paths in the probe tree (those have their own checks) and paths outside ``sdmc:/3ds-mcp/`` are REFUSED; with the link
        down, or a call the link could not start, the vFile ``get`` answers."""
        canon = self._canon(path)
        if not canon.lower().startswith(OWN_ROOT.lower() + "/") or in_probe_tree(canon) or not wall_allows("read", _console_path(canon)):
            raise Refused(Reason.PATH_POLICY, f"get_own reads only files under {OWN_ROOT}/ outside the probe folders, not {canon}")
        if not await self._on_link():
            return bytes(await self.fallback.get(path))
        try:
            async with self._lock:
                settled = await anyio.to_thread.run_sync(self._get_sync, _console_path(canon), 0, None)
        except _NotSent:
            self.last_route = "stock"
            return bytes(await self.fallback.get(path))
        if settled.kind is link.ResultKind.OK:
            return bytes(settled.value)  # type: ignore[arg-type]
        if settled.code == "not_found":
            raise FileNotFoundError(canon)
        try:
            self._settle_read(settled, f"read {canon}")
        except _NotSent:
            self.last_route = "stock"
            return bytes(await self.fallback.get(path))
        raise AssertionError("unreachable")  # noqa: EM101

    # ---- put_new ---------------------------------------------------------------------------------------
    async def put_new_room(self, kind: str) -> int:
        """``SdFiles.put_new_room`` of the route the next ``put_new`` takes: the link has no half-cap rule."""
        if await self._on_link():
            return PUT_NEW_LIMITS.get(kind, PUT_NEW_MAX_BYTES)
        return int(await self.fallback.put_new_room(kind))

    async def put_new(
        self, path: str, data: bytes, *, time_cap_s: float, session: int, seq: int, proc8: str,
        on_sent: Callable[[], None] | None = None,
    ) -> PutNewResult:  # fmt: skip
        """Create a request (``req-``) or marker (``go-``) file that does not exist yet, over the link (see the module text).
        ``on_sent`` runs immediately before the rename packet goes out (from a worker thread; it only sets a flag)."""
        canon = self._canon(path)
        kind = self._name(canon, ("req", "go", "scr", "mic", "cam"), proc8=proc8, session=session, seq=seq)
        biggest = PUT_NEW_LIMITS.get(kind, PUT_NEW_MAX_BYTES)
        if not data or len(data) > biggest:
            raise Refused(Reason.BAD_ARGUMENT, f"put_new takes 1 to {biggest} bytes, got {len(data)}")
        if not await self._on_link():
            return await self.fallback.put_new(path, data, time_cap_s=time_cap_s, session=session, seq=seq, proc8=proc8, on_sent=on_sent)
        final, tmp = _console_path(canon), _console_path(canon) + TMP_SUFFIX
        if not (wall_allows("write", tmp) and wall_allows("rename", tmp, path2=final)):  # the console's own wall, mirrored
            raise Refused(Reason.PATH_POLICY, f"the console's wall does not allow writing {canon}")
        outcome: list[str] = []
        try:
            async with self._lock:
                result = await anyio.to_thread.run_sync(self._put_sync, final, tmp, data, kind, max(time_cap_s, 0.1), on_sent, outcome, canon)
            outcome.append("ok")
            return PutNewResult(canon, len(data), result)
        except _NotSent:
            self.last_route = "stock"
            outcome[:] = ["stock"]
            return await self.fallback.put_new(path, data, time_cap_s=time_cap_s, session=session, seq=seq, proc8=proc8, on_sent=on_sent)
        except ProbeNameTaken:
            outcome.append("name_taken")
            raise
        except (Refused, FilesFailed, Unknown):
            outcome.append(outcome[-1] if outcome else "failed")
            raise
        except BaseException:
            outcome.append("interrupted")
            raise
        finally:
            if outcome[-1:] != ["stock"]:
                self._record({"event": "put_new", "path": canon, "kind": kind, "outcome": outcome[-1] if outcome else "failed",
                              "size": len(data), "sha1": sha1(data), "route": "link"})  # fmt: skip

    def _fence(self, canon: str, action: str) -> None:
        """The ``own_probe`` line (``put`` with the route ``link``, or ``removed``) on the fallback's records, the one fence both
        roads share. A fallback without records (a test stand-in) has no fence; a line that cannot be written is logged and the
        name is then never deleted (safe)."""
        records = getattr(self.fallback, "records", None)
        if records is None:
            return
        try:
            if action == "put":
                records.probe_put(canon, "link")
            else:
                records.probe_removed(canon)
        except Exception:  # noqa: BLE001 - the fence is best effort; a missing line only means "never deleted"
            LOG.warning("own_probe %s line for %s could not be written", action, canon, exc_info=True)

    def _put_sync(self, final: str, tmp: str, data: bytes, kind: str, cap_s: float, on_sent: Callable[[], None] | None,
                  outcome: list[str], canon: str) -> str:  # fmt: skip
        """Worker thread. Returns the SHA-1 of ``data``. ``_NotSent`` only before anything was written."""
        start = time.monotonic()

        def left() -> float:
            return max(cap_s - (time.monotonic() - start), 0.0)

        try:
            lk = self._open(cap_s)
        except link.LinkError as exc:
            self._start_failure(link.settle_connect_error(exc))
            raise AssertionError from exc  # unreachable
        ops = FsOps(lk, upload_end_margin_s=PROBE_PUT_END_MARGIN_S)
        before = self._retrying(lk, lambda: ops.stat(final, left()))
        if before.kind is link.ResultKind.OK:
            raise ProbeNameTaken(final)
        if before.code != "not_found":
            self._start_failure(before)
        self._fence(canon, "put")  # the stat showed the name absent; the first byte goes out next
        written = ops.write(tmp, data, left())
        if written.kind is not link.ResultKind.OK:
            outcome.append("failed")
            self._lost_check(written)
            reason = {"no_budget": Reason.DEADLINE, "busy": Reason.BUSY}.get(written.code, Reason.LINK_ERROR)
            raise FilesFailed(f"writing the temporary file {tmp} over the link failed ({written.code}: {written.message}); "
                              "the request name was never touched", reason)
        if on_sent is not None:
            on_sent()  # the rename packet goes out next: from here the file may exist under its final name
        moved = ops.rename(tmp, final, left())
        if moved.kind is link.ResultKind.OK:
            return sha1(data)
        if moved.kind is link.ResultKind.FAILED and moved.code == "exists":
            ops.delete(tmp, 5.0)  # best effort: the loser's temporary file
            self._fence(canon, "removed")  # the name is the other writer's, never ours
            if kind == "go":
                raise ProbeNameTaken(final)  # the same marker name is the same request CRC
            failure = FilesFailed(f"{final} was taken by another writer between the stat and the rename; the name was not overwritten",
                                  Reason.PROBE_WRITE_RACE)
            _tag(failure, sent=True, confirmed=True)
            raise failure
        self._lost_check(moved)
        if moved.kind is link.ResultKind.UNKNOWN or moved.code in LOST_CODES:
            text = f"the rename onto {final} was sent but not settled ({moved.code}: {moved.message}); it may exist"
            if kind == "go":  # a marker that may exist may be acted on by the app
                unknown = Unknown(Reason.PROBE_MARKER_UNSURE, text)
                _tag(unknown, sent=True, confirmed=False)
                raise unknown
            failure = FilesFailed(text + " (a request alone is inert until its marker)", Reason.LINK_ERROR)
            _tag(failure, sent=True, confirmed=False)
            raise failure
        failure = FilesFailed(f"the rename onto {final} failed ({moved.code}: {moved.message})", Reason.LINK_ERROR)
        _tag(failure, sent=True, confirmed=moved.kind is link.ResultKind.FAILED)
        raise failure

    def _lost_check(self, settled: link.Settled) -> None:
        if settled.kind is link.ResultKind.UNKNOWN or settled.code in LOST_CODES:
            self._drop(settled.message or settled.code)

    def _start_failure(self, settled: link.Settled) -> None:
        """The first call (before any write) did not work and nothing changed. Only a call the link could not start (a not-started
        code, or a lost link that one retry did not mend) goes to the old route and marks the route lost. BUSY is the console's
        own answer on a working link: FAILED ``busy``. Any other answer is FAILED ``link_error``; neither is sent down the other
        road, which would go around the console's refusal."""
        if settled.code in _NOT_STARTED or settled.code == "link_lost":
            self._drop(settled.message or settled.code)
            raise _NotSent(settled.message or settled.code)
        if settled.code == "busy":
            raise self._busy(settled, "the stat before the write")
        raise FilesFailed(f"the stat before the write over the link failed: {settled.code}: {settled.message}", Reason.LINK_ERROR)

    # ---- delete_probe_own -----------------------------------------------------------------------------------
    async def delete_probe_own(self, path: str, *, proc8: str, session: int, cap_s: float, ask: AskEntry | None = None) -> bool:
        """Delete a ``scr-`` file this run put into its own probe folder (SDL-A2; the stock twin is ``SdFiles.delete_probe_own``).

        The same fence as the stock road (exact ``scr-`` name, own ``proc8`` and current ``session``, an ``own_probe put`` line
        with no ``removed``; or, for a ``rec-`` only, an open ask-log entry passed as ``ask``, any session), checked before any packet. With the link up: a ``probe_tidy`` ``deleting`` line (no line, no packet),
        then ``FS_DELETE`` of the final name and of ``<name>.tmp``, together within ``min(cap_s, 5 s)``; ``not_found`` counts as
        gone. True and a ``removed`` line only when both are gone. A delete that does not settle is FAILED (never UNKNOWN: it is a
        tidy, plan section 1) and keeps the record. With the link down: an entry of route ``stock`` goes to the vFile road; an
        entry of route ``link`` (a ``.tmp`` may exist that only the link can reach) sends nothing, keeps its record and returns False."""
        started = time.monotonic()
        canon = self._canon(path)
        seq = probe_seq_of(canon)
        kind = probe_delete_kind(canon)
        self._name(canon, (kind,), proc8=proc8, session=session, seq=seq)
        records = getattr(self.fallback, "records", None)
        if records is None:
            raise Refused(Reason.PATH_POLICY, "there is no own_probe fence to check this name against")
        await records.refresh()
        entry = records.probe_entry(canon) or ask_proof_entry(records, canon, kind, proc8, session, seq, ask)
        if entry is None or not probe_delete_route_ok(kind, entry["route"]):
            raise Refused(Reason.PATH_POLICY, f"{canon} has no own_probe put or asked line in this run (or its transcript cannot be trusted)")
        final = _console_path(canon)
        tmp = final + TMP_SUFFIX if kind != "rec" else ""  # a ``rec-`` is written in place by the app: no ``.tmp``
        if not (wall_allows("delete", final) and (not tmp or wall_allows("delete", tmp))):
            raise Refused(Reason.PATH_POLICY, f"the console's wall does not allow deleting {canon}")
        cap = max(0.0, min(cap_s, PROBE_DELETE_CAP_S) - (time.monotonic() - started))  # the transcript refresh above is part of the cap (A4-2)
        if cap <= 0:
            raise FilesFailed("delete_probe_own was not sent: no time is left for it", Reason.DEADLINE)
        if self._route_is_stale():
            found = self.runner.routes.detection
            if entry["route"] == "stock" and found is not None and found.route == "stock":
                # a file put over the stock route needs no detection to tidy: the fallback road is the one that made it
                return bool(await self.fallback.delete_probe_own(path, proc8=proc8, session=session, cap_s=cap, ask=ask))
            self._skipped_note(canon, "the route is stale (a tidy starts no route detection); nothing was sent")
            return False  # a tidy never starts a route detection: nothing is sent, the record stays, a later call tries again
        decision = await self.runner.decide("probe", link_only=False)  # not stale: a cached decision, no I/O
        if decision.refusal is not None or decision.route != "link":
            if entry["route"] == "link":
                self._skipped_note(canon, "the link is down and the file was put over the link (a .tmp may exist only the link can reach); nothing was sent")
                return False
            return bool(await self.fallback.delete_probe_own(path, proc8=proc8, session=session, cap_s=cap, ask=ask))
        try:
            async with self._lock:
                gone = await anyio.to_thread.run_sync(self._delete_sync, canon, final, tmp, cap)
        except _NotSent:
            self._skipped_note(canon, "the link could not be started; nothing was sent")
            return False  # nothing went out: last_route stays as it was (A4-7); the record stays and a later call tries again
        if gone:
            self._fence(canon, "removed")
        return gone

    def _skipped_note(self, canon: str, why: str) -> None:
        """A transcript note that a tidy delete was skipped and why; a note that cannot be written is only logged (the tidy never changes the result)."""
        try:
            self._record({"event": "probe_tidy", "path": canon, "phase": "skipped", "route": "link", "error": why})
        except Exception:  # noqa: BLE001 - the note is the least important line there is
            LOG.warning("probe tidy skip note could not be written: %s", canon, exc_info=True)

    def _delete_sync(self, canon: str, final: str, tmp: str, cap_s: float) -> bool:
        """Worker thread: the line, then both deletes (only the final name when ``tmp`` is empty) inside one ``cap_s`` clock. Raises ``FilesFailed`` when a delete does not
        settle; ``_NotSent`` only before anything went out."""
        start = time.monotonic()
        try:
            self._record({"event": "probe_tidy", "path": canon, "phase": "deleting", "route": "link", "paths": [canon, canon + TMP_SUFFIX] if tmp else [canon]})
        except Exception as exc:  # noqa: BLE001 - no line, no packet (SDL-A2 S7)
            raise FilesFailed(f"delete_probe_own of {canon}: the transcript line could not be written ({type(exc).__name__}); nothing was sent") from exc
        try:
            lk = self._open(cap_s)
        except link.LinkError as exc:
            self._start_failure(link.settle_connect_error(exc))
            raise AssertionError from exc  # unreachable
        ops = FsOps(lk)
        for target in (final, tmp) if tmp else (final,):
            left = cap_s - (time.monotonic() - start)
            if left <= 0:
                raise FilesFailed(f"delete_probe_own of {canon} ran out of its {cap_s:g} s cap before {target}", Reason.DEADLINE)
            settled = ops.delete(target, left)
            if settled.kind is link.ResultKind.OK or settled.code == "not_found":
                continue
            if target == final and settled.code in _NOT_STARTED:
                self._drop(settled.message or settled.code)
                raise _NotSent(settled.message or settled.code)  # nothing went out: the record stays, a later call tries again
            self._lost_check(settled)
            reason = {"no_budget": Reason.DEADLINE, "busy": Reason.BUSY}.get(settled.code, Reason.LINK_ERROR)
            raise FilesFailed(f"deleting {target} over the link did not settle ({settled.code}: {settled.message}); the record stays", reason)
        return True
