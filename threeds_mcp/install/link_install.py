"""Titles over the Rosalina-MCP link (PROTOCOL.md 4, 6.3, 11; PLAN 7.2, 7.3, 9.3), blocking, one thread at a time.

``LinkTitles`` wraps a ``Link``. Every method returns a ``Settled`` (the answer in ``value``):

- ``list``: ``TITLE_LIST`` paged (read-only; a lost reply is FAILED ``link_lost``). ``value`` is a ``TitleListing``. The console's AM
  scan stops at 512 SD titles and answers ``more = 0`` (re-check 2, N-G), so 512 entries mean the list can be incomplete.
- ``delete``: ``TITLE_DELETE`` (state-changing). A lost reply goes to ``OP_QUERY``; ``started`` is UNKNOWN (PROTOCOL.md 11), and so
  latches. After an ``OK`` the title list must no longer hold the title, else UNKNOWN.
- ``install``: ``INSTALL_BEGIN`` in two phases, the rest as DATA, ``INSTALL_END``. A lost reply goes to ``OP_QUERY``; ``started``
  is UNKNOWN. After an ``OK`` the title list must hold the title ID with the TMD's version (the proof kind of request X7).
  ``AM_BUSY`` at the start (nothing changed) is tried again a few times, then FAILED naming the causes (re-check 2, N-A).
  A failed replace says whether the old copy is gone, read from ``OP_QUERY`` and the title list (review N10); when neither can
  say, the result is UNKNOWN.

``decide_replace`` is the ``replace`` table of PLAN 7.2 step 1.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from threeds_mcp.install.cia import InstallFacts
from threeds_mcp.link import frames
from threeds_mcp.link.client import (
    ConsoleError,
    Link,
    LinkBadKey,
    LinkError,
    LinkInert,
    LinkLost,
    LinkNotPaired,
    LinkProtocolError,
    LinkUnreachable,
    Op,
    ResultKind,
    Settled,
    _failed,
    _ok,
    _refused,
    _unknown,
    settle_connect_error,
    settle_console_error,
)
from threeds_mcp.link.frames import FrameError, TitleEntry

LIST_PAGES_MAX = 40  # 28 entries a page: more than the console's 512 scan cap can ever fill
MAX_BUSY_RETRIES = 3  # AM_BUSY at INSTALL_BEGIN: nothing changed, so it is asked again this many times, then FAILED
BUSY_WAIT_S = 1.0
DROP_SETTLE_S = 4.0  # a dropped install: the console cancels it a moment after the drop; ask OP_QUERY again this long (review S6)
END_MARGIN_S = 5.0  # the time INSTALL_END (the console's hash, AM finish) and a settle need before the budget ends
REBOOT_HINT = "if AM refused a cancel, a reboot is needed before the next install: call n3ds_reboot (offered in the tools group all)"
BUSY_CAUSES = ("a lock the link or another installer left (a reboot clears it: call n3ds_reboot, offered in the tools group all), or more than "
               f"{frames.TITLE_SCAN_MAX} SD titles on the card (the console's AM scan stops there)")
NOTHING_CHANGED = frozenset({frames.ErrorCode.BAD_CIA, frames.ErrorCode.JOURNAL})  # an ERR after phase 1 that changed nothing

Mode = Literal["never", "own", "any"]
MODES: tuple[str, ...] = ("never", "own", "any")


@dataclass(frozen=True)
class TitleListing:
    """The SD titles the console listed. ``truncated`` when the list holds the scan cap or more: AM stops there with ``more = 0``."""

    entries: tuple[TitleEntry, ...]

    @property
    def truncated(self) -> bool:
        return len(self.entries) >= frames.TITLE_SCAN_MAX

    def find(self, title_id: int) -> TitleEntry | None:
        return next((e for e in self.entries if e.title_id == title_id), None)


@dataclass(frozen=True)
class ReplaceDecision:
    """``action`` is ``install`` (with ``replace``), ``ask`` (a human must say yes, then ``replace`` = 1) or ``refuse`` (``code``)."""

    action: Literal["install", "ask", "refuse"]
    replace: bool = False
    code: str = ""
    message: str = ""


def decide_replace(mode: str, entry: TitleEntry | None) -> ReplaceDecision:
    """The table of PLAN 7.2 step 1. ``entry`` is the title as the console lists it, or None when it is not installed."""
    if mode not in MODES:
        raise ValueError(f"replace is one of {', '.join(MODES)}")
    if entry is None:
        return ReplaceDecision("install", False)
    if mode == "never":
        return ReplaceDecision("refuse", code="exists", message="the title is installed and replace is never")
    if entry.owned:
        return ReplaceDecision("install", True)
    if mode == "own":
        return ReplaceDecision("refuse", code="not_owned",
                               message="the title is installed and the link did not install it: replace=any asks a human at the guard")
    return ReplaceDecision("ask", True)


def _bulk_client(link: Link, deadline: float):  # noqa: ANN202
    """A bulk connection, trying again every second until ``deadline`` (a role still held by a dead session answers BUSY)."""
    while True:
        try:
            return link.client(frames.ROLE_BULK)
        except (LinkNotPaired, LinkInert, LinkBadKey):
            raise
        except ConsoleError as exc:
            if exc.code != frames.ErrorCode.BUSY:
                raise
        except (LinkUnreachable, LinkLost, LinkProtocolError):
            pass
        if link.clock.now() + 1.0 > deadline:
            return None
        link.clock.sleep(1.0)


class LinkTitles:
    """The title commands over one ``Link``."""

    def __init__(self, link: Link) -> None:
        self.link = link

    def _end(self, budget_s: float | None) -> float | None:
        return None if budget_s is None else self.link.clock.now() + budget_s

    def _silence(self, end: float | None) -> float:
        from threeds_mcp.link.client import LOST_S  # noqa: PLC0415

        return LOST_S if end is None else min(LOST_S, max(end - self.link.clock.now(), 0.0))

    # ---- TITLE_LIST ---------------------------------------------------------------------------------------------
    def list(self, budget_s: float | None = None) -> Settled:
        """``value`` is a ``TitleListing`` (every page)."""
        end = self._end(budget_s)

        def read(client):  # noqa: ANN001, ANN202
            entries: list[TitleEntry] = []
            for _page in range(LIST_PAGES_MAX):
                page, more = frames.decode_title_list(client.call_s(
                    frames.T_TITLE_LIST, frames.encode_title_list(len(entries)), silence_s=self._silence(end), deadline=end))
                entries += page
                if not more or not page:
                    break
            return TitleListing(tuple(entries))

        return self.link.read_only(frames.ROLE_CONTROL, read)

    def _listed(self, budget_end: float | None) -> TitleListing | None:
        """A title list for a proof, or None when it cannot be read (the proof then says so)."""
        budget = None if budget_end is None else max(budget_end - self.link.clock.now(), 0.0)
        got = self.list(budget)
        return got.value if got.kind is ResultKind.OK else None  # type: ignore[return-value]

    # ---- TITLE_DELETE -------------------------------------------------------------------------------------------
    def delete(self, title_id: int, also_ticket: bool, budget_s: float | None = None) -> Settled:
        """TITLE_DELETE. OK means the console said so (or ``OP_QUERY`` did) and the title list no longer holds the title."""
        if budget_s is not None and budget_s <= 0:
            return _refused("no_budget", "TITLE_DELETE was not sent: the tool's time is used up")
        try:
            op_id = self.link.new_op_id()
            body = frames.encode_title_delete(op_id, title_id, also_ticket)
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        except LinkError as exc:
            return settle_connect_error(exc)
        end = self._end(budget_s)
        op = Op(op_id, "TITLE_DELETE", frames.T_TITLE_DELETE, role=frames.ROLE_BULK, budget_end=end)
        settled = self.link.run(op, body)  # `started` has no check: UNKNOWN (PROTOCOL.md 11)
        if settled.kind is not ResultKind.OK:
            return settled
        listing = self._listed(end)
        if listing is None:
            if settled.proof.startswith("op_query"):
                return settled  # the console's own journal already said done ok
            return _unknown("proof_unreadable", "TITLE_DELETE was answered OK and the title list could not be read to prove it")
        if listing.find(title_id) is not None:
            return _unknown("proof_mismatch", "TITLE_DELETE was answered OK and the title is still listed")
        return replace(settled, proof="title_list", message="deleted; the title list no longer holds it")

    # ---- INSTALL ------------------------------------------------------------------------------------------------
    def install(self, data: bytes, facts: InstallFacts, *, replace_old: bool, before: TitleEntry | None,
                budget_s: float | None = None) -> Settled:
        """Install ``data`` (the CIA ``facts`` describe). ``before`` is the title as listed before (None: not installed); a failed
        replace reads the list to say whether the old copy is gone. OK carries ``value`` = the listed ``TitleEntry``."""
        if budget_s is not None and budget_s <= 0:
            return _refused("no_budget", "INSTALL_BEGIN was not sent: the tool's time is used up")
        clock = self.link.clock
        end = self._end(budget_s)
        sha = bytes.fromhex(facts.sha256)
        busy = 0
        while True:
            try:
                op_id = self.link.new_op_id()
                body = frames.encode_install_begin(op_id, len(data), sha, facts.title_id, replace_old)
            except FrameError as exc:
                return _refused("bad_request", str(exc))
            except LinkError as exc:
                return settle_connect_error(exc)
            op = Op(op_id, "INSTALL", frames.T_INSTALL_BEGIN, role=frames.ROLE_BULK, budget_end=end,
                    started_wait_s=DROP_SETTLE_S)  # no check: `started` is UNKNOWN
            try:
                deadline = clock.now() + 30.0 if end is None else min(clock.now() + 30.0, end)
                client = _bulk_client(self.link, deadline)
            except LinkError as exc:
                return settle_connect_error(exc)
            if client is None:
                return _failed("link_lost", "nothing_sent", "no bulk connection")
            stage = ["begin"]
            try:
                self._send(client, body, data, end, stage)
            except ConsoleError as exc:
                if stage[0] == "begin" and exc.code == frames.ErrorCode.AM_BUSY:
                    self.link.close_role(frames.ROLE_BULK)  # an ERR leaves the connection usable, but a clean one is cheap
                    busy += 1
                    if busy > MAX_BUSY_RETRIES or self._past(end):
                        return _failed("am_busy", "console_reply", f"AM answered busy {busy} times (detail {exc.detail:#x}); nothing "
                                       f"was changed. Causes: {BUSY_CAUSES}")
                    clock.sleep(BUSY_WAIT_S)
                    continue
                self.link.close_role(frames.ROLE_BULK)
                failure = settle_console_error(exc)
                # BAD_CIA / JOURNAL change nothing only as the answer to the `begin` line (the header stage); at INSTALL_END a
                # JOURNAL error is the `commit` line, which cancels an install whose delete-old already ran (review S1)
                changed = stage[0] != "begin" and not (stage[0] == "header" and exc.code in NOTHING_CHANGED)
                return self._after_failure(op, failure, replace_old, before, end, changed=changed)
            except (LinkLost, LinkProtocolError):
                lost_at = clock.now()
                self.link.close_role(frames.ROLE_BULK)
                try:
                    settled = self.link.settle(op, since=lost_at)
                except Exception as exc:  # noqa: BLE001 - the frame went out: never FAILED
                    return _unknown("internal_after_send", f"INSTALL may have run; unexpected {type(exc).__name__} while settling")
                if settled.kind is ResultKind.OK:
                    return self._prove_installed(settled, facts, before, end, op_query=True)
                changed = not (settled.kind is ResultKind.FAILED and settled.code == "not_received")
                return self._after_failure(op, settled, replace_old, before, end, changed=changed, settled_already=True)
            except Exception as exc:  # noqa: BLE001
                self.link.close_role(frames.ROLE_BULK)
                return _unknown("internal_after_send", f"INSTALL may have run; unexpected {type(exc).__name__} after the send")
            return self._prove_installed(_ok("console_reply", f"{facts.title_id:016X} installed"), facts, before, end, op_query=False)

    def _past(self, end: float | None) -> bool:
        return end is not None and self.link.clock.now() + BUSY_WAIT_S > end

    def _send(self, client, body: bytes, data: bytes, end: float | None, stage: list[str]) -> None:  # noqa: ANN001
        """The whole exchange of PROTOCOL.md 6.3. ``stage`` says how far it got: begin, header, data."""
        clock = self.link.clock
        size = len(data)
        reply = client.call_s(frames.T_INSTALL_BEGIN, body, silence_s=self._silence(end), deadline=end)
        try:
            phase, header_len = frames.decode_install_phase(reply)
        except FrameError as exc:
            raise LinkProtocolError(str(exc)) from exc
        if phase != 1 or header_len != min(size, frames.TITLE_HEADER_MAX):
            raise LinkProtocolError("the console wants another header length than min(size, 16384)")
        stage[0] = "header"
        pos = 0
        while pos < header_len:
            piece = data[pos : min(pos + frames.MAX_LEN_BULK, header_len)]
            client.send_data(piece, timeout_s=self._silence(end))
            pos += len(piece)
        reply = client.await_ok(silence_s=self._silence(end), deadline=end)
        try:
            phase, _ignored = frames.decode_install_phase(reply)
        except FrameError as exc:
            raise LinkProtocolError(str(exc)) from exc
        if phase != 2:
            raise LinkProtocolError("the console did not answer phase 2 after the header")
        stage[0] = "data"
        while pos < size:
            if end is not None and clock.now() + END_MARGIN_S > end:
                client.close()  # the rest cannot be sent in time: the console cancels the install on a drop
                raise LinkLost("the tool's time ends before the install can finish")
            client.poll_console_error()
            piece = data[pos : pos + frames.MAX_LEN_BULK]
            client.send_data(piece, timeout_s=self._silence(end))
            pos += len(piece)
        if end is not None and clock.now() + END_MARGIN_S > end:
            client.close()
            raise LinkLost("the tool's time ends before INSTALL_END can be answered")
        client.poll_console_error()
        client.call_s(frames.T_INSTALL_END, b"", silence_s=self._silence(end), deadline=end)

    # ---- proofs and the N10 reading --------------------------------------------------------------------------------
    def _prove_installed(self, settled: Settled, facts: InstallFacts, before: TitleEntry | None, end: float | None,
                         *, op_query: bool) -> Settled:
        """After an OK: the title list must hold the title ID with the TMD's version (request X7's proof kind) and the
        ``owned`` flag the PLAN 7.2 rule gives (owned if it was not installed before, or was owned)."""
        listing = self._listed(end)
        if listing is None:
            if op_query:
                return replace(settled, message=f"{settled.message}; the title list could not be read to confirm it")
            return _unknown("proof_unreadable", "INSTALL was answered OK and the title list could not be read to prove it")
        entry = listing.find(facts.title_id)
        expect_owned = before is None or before.owned
        if entry is None or entry.version != facts.version or entry.owned != expect_owned:
            seen = "absent" if entry is None else f"version {entry.version}, owned {entry.owned}"
            return _unknown("proof_mismatch", f"INSTALL was answered OK but the title list shows it {seen} (expected version "
                            f"{facts.version}, owned {expect_owned})")
        via = " (INSTALL_END reply lost; settled by OP_QUERY)" if op_query else ""
        return Settled(ResultKind.OK, "ok", "title_list",
                       f"{facts.title_id:016X} installed{via}; the title list shows version {entry.version}", value=entry)

    def _after_failure(self, op: Op, failure: Settled, replace_old: bool, before: TitleEntry | None, end: float | None, *,
                       changed: bool, settled_already: bool = False) -> Settled:
        """A failed install. Without a replace, or when the console changed nothing, ``failure`` stands (with the reboot hint
        when AM was involved). After a failed replace the Mac reads ``OP_QUERY`` (unless it already did) and the title list
        to learn whether delete-old ran (review N10); it never guesses."""
        hint = REBOOT_HINT if failure.code in ("am", "cancelled", "am_busy") else ""
        if not changed or failure.kind is not ResultKind.FAILED:
            return failure if not hint else replace(failure, message=f"{failure.message}; {hint}")
        if not replace_old or before is None:
            return failure if not hint else replace(failure, message=f"{failure.message}; {hint}")
        if not settled_already:
            asked = self.link.settle(op)
            if asked.kind is ResultKind.FAILED and asked.code == "not_received":
                return failure  # the console never journaled it: nothing ran, the old copy stands
            if asked.kind is not ResultKind.FAILED:
                return asked if asked.kind is ResultKind.UNKNOWN else _unknown(
                    "op_unknown", f"INSTALL failed ({failure.code}) yet OP_QUERY says it finished: not provable")
        listing = self._listed(end)
        suffix = f"; {hint}" if hint else ""
        if listing is None or listing.truncated and listing.find(before.title_id) is None:
            return _unknown("old_copy_unknown", "a replace failed after the install began, and the title list cannot say whether the "
                            "old copy was removed")
        entry = listing.find(before.title_id)
        if entry is None:
            return Settled(ResultKind.FAILED, failure.code, "title_list",
                           f"the old copy was removed and the new one is not installed{suffix}", value="old_copy_removed")
        if (entry.version, entry.size) == (before.version, before.size):
            return Settled(ResultKind.FAILED, failure.code, "title_list", f"the old copy is still installed{suffix}", value="old_copy_kept")
        return _unknown("old_copy_changed", "a replace failed and the title list shows the old copy changed (another installer?)")


__all__ = ["LinkTitles", "MODES", "ReplaceDecision", "TitleListing", "decide_replace"]
