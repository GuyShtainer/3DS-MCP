"""The file commands on the Rosalina-MCP link (PROTOCOL.md 4, 6.1, 6.2; PLAN 6.2, 9.3), blocking, one thread at a time.

``FsOps`` wraps a ``Link``. Every method returns a ``Settled`` (result kind, code, proof; the answer in ``value``):

- Read-only commands (``FS_LIST``, ``FS_STAT``, ``FS_HASH``, ``FS_READ``, ``FS_FREE``) lose a reply as FAILED ``link_lost``.
- ``FS_MKDIR``, ``FS_DELETE``, ``FS_RENAME`` are state-changing: a lost reply goes to ``OP_QUERY``, and a ``started`` answer is
  settled by ``FS_STAT`` of the paths named (PROTOCOL.md 11).
- ``FS_WRITE_BEGIN`` .. ``FS_WRITE_END`` is an upload. A drop is settled by ``OP_QUERY`` (a dropped upload is ``cancelled``, which
  keeps its part file), then the upload is resumed (PROTOCOL.md 6.2) up to ``MAX_RESUMES`` times. ``started`` is settled by
  ``FS_HASH`` of the target. The hash the Mac compares is of the bytes it holds, so the file on the card is proven by the console's
  own check at ``FS_WRITE_END``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import replace

from threeds_mcp.link import frames
from threeds_mcp.link.client import (
    LOST_S,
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
from threeds_mcp.link.frames import FrameError, FsEntry

MAX_RESUMES = 3
RESUMABLE = frozenset({"cancelled", "not_in_place", "not_received"})  # the target is unchanged and the part file may be kept
BUSY_RETRY_S = 10.0  # a role still held by a dead session answers BUSY for a moment
MAX_LIST_ENTRIES = 20000
UPLOAD_END_MARGIN_S = 5.0  # the time FS_WRITE_END (the console's hash and replace) and a settle need before the budget ends


class FsOps:
    """The file commands over one ``Link``."""

    def __init__(self, link: Link) -> None:
        self.link = link

    # ---- read-only ----------------------------------------------------------------------------------------------
    def _call(self, role: int, frame_type: int, payload: bytes, silence_s: float = LOST_S) -> bytes:
        return self.link.client(role).call_s(frame_type, payload, silence_s=silence_s)

    def _end(self, budget_s: float | None) -> float | None:
        """Clock time at which a call with ``budget_s`` must be over (None: no budget)."""
        return None if budget_s is None else self.link.clock.now() + budget_s

    def _silence(self, budget_end: float | None) -> float:
        """The silence a reply may last: the lost-reply rule, cut at the budget (PROTOCOL.md 6.4)."""
        return LOST_S if budget_end is None else min(LOST_S, max(budget_end - self.link.clock.now(), 0.0))

    def stat(self, path: str, budget_s: float | None = None) -> Settled:
        """``value`` is a ``FsEntry``. A missing path is FAILED ``not_found``."""
        try:
            payload = frames.encode_path(path)
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        end = self._end(budget_s)
        return self.link.read_only(frames.ROLE_BULK, lambda c: frames.decode_entry(
            c.call_s(frames.T_FS_STAT, payload, silence_s=self._silence(end), deadline=end)))

    def list(self, path: str, budget_s: float | None = None) -> Settled:
        """``value`` is the list of ``FsEntry`` (every page)."""
        try:
            frames.encode_path(path)
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        end = self._end(budget_s)

        def read(client):  # noqa: ANN001, ANN202
            entries: list[FsEntry] = []
            while True:
                page, more = frames.decode_entries(client.call_s(
                    frames.T_FS_LIST, frames.encode_fs_list(path, len(entries)), silence_s=self._silence(end), deadline=end))
                entries += page
                if not more or not page or len(entries) >= MAX_LIST_ENTRIES:
                    return entries

        return self.link.read_only(frames.ROLE_BULK, read)

    def hash(self, path: str, budget_s: float | None = None) -> Settled:
        """``value`` is ``(sha256 hex, size)``, read back from the card."""
        try:
            payload = frames.encode_path(path)
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        end = self._end(budget_s)

        def read(client):  # noqa: ANN001, ANN202
            digest, size = frames.decode_hash_reply(client.call_s(frames.T_FS_HASH, payload, silence_s=self._silence(end), deadline=end))
            return digest.hex(), size

        return self.link.read_only(frames.ROLE_BULK, read)

    def free(self) -> Settled:
        """``value`` is ``(free bytes, total bytes)``."""
        return self.link.read_only(frames.ROLE_CONTROL, lambda c: frames.decode_free(c.call_s(frames.T_FS_FREE, b"")))

    def get(self, path: str, cap: int, budget_s: float | None = None) -> Settled:
        """Download a whole file (at most ``cap`` bytes); ``value`` is the bytes, verified against the console's hash."""
        end = self._end(budget_s)
        found = self.stat(path, None if end is None else max(end - self.link.clock.now(), 0.0))
        if found.kind is not ResultKind.OK:
            return found
        entry: FsEntry = found.value  # type: ignore[assignment]
        if entry.is_dir:
            return _failed("is_dir", "console_reply", f"{path} is a folder")
        if entry.size > cap:
            return _failed("too_big", "console_reply", f"{path} is {entry.size} bytes; one read is at most {cap}")
        payload = frames.encode_fs_read(path, 0, entry.size)
        return self.link.read_only(frames.ROLE_BULK, lambda c: c.fs_download(payload, deadline=end, silence_s=self._silence(end)))

    def read_range(self, path: str, offset: int, length: int) -> Settled:
        payload = frames.encode_fs_read(path, offset, length)
        return self.link.read_only(frames.ROLE_BULK, lambda c: c.fs_download(payload))

    # ---- state-changing, one path or two ------------------------------------------------------------------------
    def _probe(self, path: str, budget_end: float | None = None) -> FsEntry | None:
        """FS_STAT for a proof: the entry, or None when the path is absent. Raises ``LinkError`` when it cannot be read.
        Cut at ``budget_end`` (a clock time): the BUSY retry stops there and a reply is waited for no longer."""
        waited = 0.0
        while True:
            try:
                client = self.link.client(frames.ROLE_BULK)
                return frames.decode_entry(client.call_s(frames.T_FS_STAT, frames.encode_path(path), silence_s=self._silence(budget_end),
                                                         deadline=budget_end))
            except ConsoleError as exc:
                if exc.code == frames.ErrorCode.NOT_FOUND:
                    return None
                if exc.code != frames.ErrorCode.BUSY or waited >= BUSY_RETRY_S or self._past(budget_end):
                    raise
            except FrameError as exc:
                raise LinkProtocolError(str(exc)) from exc
            self.link.close_role(frames.ROLE_BULK)
            self.link.clock.sleep(1.0)
            waited += 1.0

    def _past(self, budget_end: float | None) -> bool:
        """True when another second does not fit before ``budget_end``."""
        return budget_end is not None and self.link.clock.now() + 1.0 > budget_end

    def _change(self, name: str, frame_type: int, build: Callable[[bytes], bytes], check: Callable[[float | None], bool | None],
                budget_s: float | None) -> Settled:
        if budget_s is not None and budget_s <= 0:
            return _refused("no_budget", f"{name} was not sent: the tool's time is used up")
        try:
            op_id = self.link.new_op_id()
            body = build(op_id)
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        except LinkError as exc:
            return settle_connect_error(exc)
        budget_end = None if budget_s is None else self.link.clock.now() + budget_s
        op = Op(op_id, name, frame_type, role=frames.ROLE_BULK, check=lambda _lk: check(budget_end), budget_end=budget_end)
        return self.link.run(op, body)

    def mkdir(self, path: str, budget_s: float | None = None) -> Settled:
        def check(end: float | None) -> bool | None:
            entry = self._probe(path, end)
            return None if entry is None else entry.is_dir

        return self._change("FS_MKDIR", frames.T_FS_MKDIR, lambda i: frames.encode_fs_one(i, path), check, budget_s)

    def delete(self, path: str, budget_s: float | None = None) -> Settled:
        return self._change("FS_DELETE", frames.T_FS_DELETE, lambda i: frames.encode_fs_one(i, path),
                            lambda end: self._probe(path, end) is None, budget_s)

    def rename(self, source: str, target: str, budget_s: float | None = None) -> Settled:
        def check(end: float | None) -> bool | None:
            src, dst = self._probe(source, end), self._probe(target, end)
            if src is not None:
                return False
            return True if dst is not None else None

        return self._change("FS_RENAME", frames.T_FS_RENAME, lambda i: frames.encode_fs_rename(i, source, target), check, budget_s)

    # ---- upload -------------------------------------------------------------------------------------------------
    def _hash_matches(self, path: str, sha: bytes, budget_end: float | None = None) -> bool | None:
        waited = 0.0
        while True:
            try:
                client = self.link.client(frames.ROLE_BULK)
                digest, _size = frames.decode_hash_reply(client.call_s(
                    frames.T_FS_HASH, frames.encode_path(path), silence_s=self._silence(budget_end), deadline=budget_end))
                return digest == sha
            except ConsoleError as exc:
                if exc.code == frames.ErrorCode.NOT_FOUND:
                    return False
                if exc.code != frames.ErrorCode.BUSY or waited >= BUSY_RETRY_S or self._past(budget_end):
                    raise
            except FrameError as exc:
                raise LinkProtocolError(str(exc)) from exc
            self.link.close_role(frames.ROLE_BULK)
            self.link.clock.sleep(1.0)
            waited += 1.0

    def _bulk_client(self, deadline: float):  # noqa: ANN202
        """A bulk connection, trying again every second until ``deadline`` (a role held by the dead session is BUSY)."""
        while True:
            try:
                return self.link.client(frames.ROLE_BULK)
            except (LinkNotPaired, LinkInert, LinkBadKey):
                raise
            except ConsoleError as exc:
                if exc.code != frames.ErrorCode.BUSY:
                    raise
            except (LinkUnreachable, LinkLost, LinkProtocolError):
                pass
            if self.link.clock.now() + 1.0 > deadline:
                return None
            self.link.clock.sleep(1.0)

    def write(self, path: str, data: bytes, budget_s: float | None = None) -> Settled:
        """Upload ``data`` to ``path`` and replace the target. OK means the console's SHA-256 check passed and the replace
        sequence ran, or that a lost reply was settled OK by proof (``OP_QUERY`` done ok, or ``FS_HASH`` equal); either way
        ``value`` is a dict with the size, the SHA-256 and the number of resumes. A drop is resumed (up to ``MAX_RESUMES``
        times). After the first attempt no REFUSED is returned: a failed reconnect gives the earlier settled answer. Every
        blocking step is cut at the budget."""
        if budget_s is not None and budget_s <= 0:
            return _refused("no_budget", "FS_WRITE_BEGIN was not sent: the tool's time is used up")
        clock = self.link.clock
        budget_end = None if budget_s is None else clock.now() + budget_s
        sha = hashlib.sha256(data).digest()
        resume, resumes = False, 0
        earlier: Settled | None = None  # the settled answer of the attempt before (set once a resume is wanted)

        def valued(settled: Settled) -> Settled:
            """The proven OK of a settle carries the same value as a plain OK (the tool reads it)."""
            if settled.kind is ResultKind.OK and settled.value is None:
                return replace(settled, value={"size": len(data), "sha256": sha.hex(), "resumes": resumes})
            return settled

        while True:
            try:
                op_id = self.link.new_op_id()
                body = frames.encode_write_begin(op_id, path, len(data), sha)
            except FrameError as exc:
                return earlier or _refused("bad_request", str(exc))
            except LinkError as exc:
                return earlier or settle_connect_error(exc)
            op = Op(op_id, "FS_WRITE", frames.T_FS_WRITE_BEGIN, role=frames.ROLE_BULK, budget_end=budget_end,
                    check=lambda _lk: self._hash_matches(path, sha, budget_end))
            try:
                deadline = clock.now() + 30.0 if budget_end is None else min(clock.now() + 30.0, budget_end)
                client = self._bulk_client(deadline)
            except LinkError as exc:
                return earlier or settle_connect_error(exc)
            if client is None:
                return earlier or _failed("link_lost", "nothing_sent", "no bulk connection")
            try:
                outcome = self._upload_once(client, op, body, data, sha, resume, budget_end)
            except ConsoleError as exc:
                self.link.close_role(frames.ROLE_BULK)  # an upload the console stopped is closed, not reused; its ERR settles it
                return settle_console_error(exc)
            except (LinkLost, LinkProtocolError):
                lost_at = clock.now()
                self.link.close_role(frames.ROLE_BULK)
                try:
                    settled = self.link.settle(op, since=lost_at)
                except Exception as exc:  # noqa: BLE001 - the frame went out: never FAILED
                    return _unknown("internal_after_send", f"FS_WRITE may have run; unexpected {type(exc).__name__} while settling")
                out_of_time = budget_end is not None and clock.now() + 5.0 > budget_end
                if (settled.kind is ResultKind.FAILED and settled.code in RESUMABLE and resumes < MAX_RESUMES and not out_of_time):
                    resumes += 1
                    resume = True
                    earlier = settled  # settled: the target is unchanged
                    continue
                return valued(settled)
            except Exception as exc:  # noqa: BLE001
                self.link.close_role(frames.ROLE_BULK)
                return _unknown("internal_after_send", f"FS_WRITE may have run; unexpected {type(exc).__name__} after the send")
            if outcome == "restart":
                resume, earlier = False, None
                continue
            return valued(_ok("console_reply", f"{path} written and checked by the console"))

    def _upload_once(self, client, op: Op, body: bytes, data: bytes, sha: bytes, resume: bool, budget_end: float | None) -> str:  # noqa: ANN001
        clock = self.link.clock
        silence = self._silence(budget_end)
        reply = client.call_s(frames.T_FS_WRITE_BEGIN, body, silence_s=silence, deadline=budget_end,
                              flags=frames.FLAG_RESUME if resume else 0)
        try:
            offset, prefix = frames.decode_write_begin_reply(reply)
        except FrameError as exc:
            raise LinkProtocolError(str(exc)) from exc
        if offset > len(data) or (not resume and offset != 0):
            raise LinkProtocolError("the console offered an offset the upload cannot use")
        if offset and hashlib.sha256(data[:offset]).digest() != prefix:
            client.call_s(frames.T_ABORT, b"", silence_s=silence, deadline=budget_end)  # the part file is deleted
            return "restart"
        pos = offset
        while pos < len(data):
            if budget_end is not None and clock.now() + UPLOAD_END_MARGIN_S > budget_end:
                client.close()  # the rest cannot be sent in time: the console writes `cancel` for a drop before WRITE_END
                raise LinkLost("the tool's time ends before the upload can finish")
            client.poll_console_error()  # an ERR the console already sent settles the upload: no more DATA, no WRITE_END
            client.send_data(data[pos : pos + frames.MAX_LEN_BULK], timeout_s=self._silence(budget_end))
            pos += frames.MAX_LEN_BULK
        if budget_end is not None and clock.now() + UPLOAD_END_MARGIN_S > budget_end:
            client.close()
            raise LinkLost("the tool's time ends before FS_WRITE_END can be answered")
        client.poll_console_error()
        client.call_s(frames.T_FS_WRITE_END, b"", silence_s=self._silence(budget_end), deadline=budget_end)
        return "done"
