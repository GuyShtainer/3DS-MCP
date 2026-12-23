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
import os
from collections.abc import Callable
from dataclasses import replace

from threeds_mcp.link import frames
from threeds_mcp.link.client import (
    LOST_S,
    POLL_S,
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
from threeds_mcp.link.frames import FrameError, FsEntry, TrialResult, TrialState

MAX_RESUMES = 3
RESUMABLE = frozenset({"cancelled", "not_in_place", "not_received"})  # the target is unchanged and the part file may be kept
BUSY_RETRY_S = 10.0  # a role still held by a dead session answers BUSY for a moment
MAX_LIST_ENTRIES = 20000
IO_STUCK_BIT = 0x100  # ERR IO detail bit: the step failed and the console's trial state is now STUCK (AUTO-UPDATE-PLAN 4.10)
DRAIN_PATH = "/3ds-mcp"  # the drain check's stat: the bulk worker answers it only after an apply that is still running
UPLOAD_END_MARGIN_S = 5.0  # the time FS_WRITE_END (the console's hash and replace) and a settle need before the budget ends


class SourceChanged(Exception):
    """The host file an upload streams from is no longer what was hashed (shorter, or unreadable): the upload stops."""


class BytesSource:
    """An upload source held in memory."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.size = len(data)
        self.sha = hashlib.sha256(data).digest()

    def prefix_sha(self, count: int) -> bytes:
        return hashlib.sha256(self.data[:count]).digest()

    def read(self, pos: int, length: int) -> bytes:
        return self.data[pos : pos + length]


class FileSource:
    """An upload source streamed from a host file of known size and SHA-256 (a 512 MB file is never held whole).

    ``read`` and ``prefix_sha`` raise ``SourceChanged`` when the file is shorter than the size it was scanned with. Use as a
    context manager: the descriptor is closed on every path."""

    def __init__(self, path: str, size: int, sha256_hex: str, *, fd: int | None = None) -> None:
        self._fd = -1
        if fd is not None:  # a descriptor the caller opened and checked: it is adopted (and closed by ``close``), never reopened by name
            self._fd = fd
        try:
            self.path, self.size, self.sha = path, size, bytes.fromhex(sha256_hex)
        except ValueError:
            self.close()
            raise
        if fd is not None:
            return
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            self._fd = os.open(path, flags)
        except OSError as exc:
            raise SourceChanged(f"cannot open {path}: {exc.strerror}") from exc

    def __enter__(self) -> FileSource:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def read(self, pos: int, length: int) -> bytes:
        want = min(length, self.size - pos)
        try:
            data = os.pread(self._fd, want, pos)
        except OSError as exc:
            raise SourceChanged(f"cannot read {self.path}: {exc.strerror}") from exc
        if len(data) != want:
            raise SourceChanged(f"{self.path} is shorter than the {self.size} bytes it was scanned with")
        return data

    def prefix_sha(self, count: int) -> bytes:
        digest, pos = hashlib.sha256(), 0
        while pos < count:
            piece = self.read(pos, min(1 << 20, count - pos))
            digest.update(piece)
            pos += len(piece)
        return digest.digest()


class FsOps:
    """The file commands over one ``Link``."""

    def __init__(self, link: Link, *, upload_end_margin_s: float = UPLOAD_END_MARGIN_S) -> None:
        self.link = link
        self.upload_end_margin_s = upload_end_margin_s  # a short-budget caller (the probe put, 5 s) passes a smaller one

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

    def list(self, path: str, budget_s: float | None = None, max_entries: int | None = None) -> Settled:
        """``value`` is the list of ``FsEntry`` (every page). ``max_entries`` stops the page reads once that many entries
        arrived (the last page may carry more); None reads up to ``MAX_LIST_ENTRIES``. A caller may ask for one more than
        ``MAX_LIST_ENTRIES`` (find does: the extra entry proves the folder goes on)."""
        cap = MAX_LIST_ENTRIES if max_entries is None else max(1, min(max_entries, MAX_LIST_ENTRIES + 1))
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
                if not more or not page or len(entries) >= cap:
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
                budget_s: float | None, reconnect_s: float | None = None) -> Settled:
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
        window = {} if reconnect_s is None else {"reconnect_s": reconnect_s}
        op = Op(op_id, name, frame_type, role=frames.ROLE_BULK, check=lambda _lk: check(budget_end), budget_end=budget_end, **window)
        return self.link.run(op, body)

    def mkdir(self, path: str, budget_s: float | None = None, reconnect_s: float | None = None) -> Settled:
        def check(end: float | None) -> bool | None:
            entry = self._probe(path, end)
            return None if entry is None else entry.is_dir

        return self._change("FS_MKDIR", frames.T_FS_MKDIR, lambda i: frames.encode_fs_one(i, path), check, budget_s, reconnect_s)

    def delete(self, path: str, budget_s: float | None = None, reconnect_s: float | None = None) -> Settled:
        return self._change("FS_DELETE", frames.T_FS_DELETE, lambda i: frames.encode_fs_one(i, path),
                            lambda end: self._probe(path, end) is None, budget_s, reconnect_s)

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
        return self.write_source(path, BytesSource(data), budget_s)

    def write_source(self, path: str, source: BytesSource | FileSource, budget_s: float | None = None, *, resume_first: bool = False,
                     max_resumes: int = MAX_RESUMES, reconnect_s: float | None = None, stop: Callable[[], bool] | None = None,
                     progress: Callable[[int], None] | None = None) -> Settled:
        """``write`` for any source. ``resume_first`` sends the first attempt with the resume flag (a folder copy: a part file
        left by an earlier run is continued; with none the console starts at 0). ``reconnect_s`` is the window for settling a
        lost reply (a folder copy passes 600). ``stop()`` true ends the upload at the next piece: the connection is closed, the
        console keeps the part file and writes ``cancel``, and the settled answer is returned without a resume. ``progress(pos)``
        is called after each piece sent. A source that changed ends FAILED ``source_changed``."""
        if budget_s is not None and budget_s <= 0:
            return _refused("no_budget", "FS_WRITE_BEGIN was not sent: the tool's time is used up")
        clock = self.link.clock
        budget_end = None if budget_s is None else clock.now() + budget_s
        sha, size = source.sha, source.size
        resume, resumes = resume_first, 0
        earlier: Settled | None = None  # the settled answer of the attempt before (set once a resume is wanted)
        window = {} if reconnect_s is None else {"reconnect_s": reconnect_s}

        def valued(settled: Settled) -> Settled:
            """The proven OK of a settle carries the same value as a plain OK (the tool reads it)."""
            if settled.kind is ResultKind.OK and settled.value is None:
                return replace(settled, value={"size": size, "sha256": sha.hex(), "resumes": resumes})
            return settled

        while True:
            try:
                op_id = self.link.new_op_id()
                body = frames.encode_write_begin(op_id, path, size, sha)
            except FrameError as exc:
                return earlier or _refused("bad_request", str(exc))
            except LinkError as exc:
                return earlier or settle_connect_error(exc)
            op = Op(op_id, "FS_WRITE", frames.T_FS_WRITE_BEGIN, role=frames.ROLE_BULK, budget_end=budget_end,
                    check=lambda _lk: self._hash_matches(path, sha, budget_end), **window)
            try:
                deadline = clock.now() + 30.0 if budget_end is None else min(clock.now() + 30.0, budget_end)
                client = self._bulk_client(deadline)
            except LinkError as exc:
                return earlier or settle_connect_error(exc)
            if client is None:
                return earlier or _failed("link_lost", "nothing_sent", "no bulk connection")
            try:
                outcome = self._upload_once(client, op, body, source, resume, budget_end, stop, progress)
            except SourceChanged as exc:
                self.link.close_role(frames.ROLE_BULK)  # the console keeps the part file and writes `cancel`; the target is unchanged
                return _failed("source_changed", "console_reply", str(exc))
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
                out_of_time = budget_end is not None and clock.now() + self.upload_end_margin_s > budget_end
                stopped = stop is not None and stop()
                if (settled.kind is ResultKind.FAILED and settled.code in RESUMABLE and resumes < max_resumes and not out_of_time
                        and not stopped):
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

    def _upload_once(self, client, op: Op, body: bytes, source: BytesSource | FileSource, resume: bool,  # noqa: ANN001
                     budget_end: float | None, stop: Callable[[], bool] | None = None,
                     progress: Callable[[int], None] | None = None, begin_type: int = frames.T_FS_WRITE_BEGIN) -> str:
        clock = self.link.clock
        silence = self._silence(budget_end)
        size = source.size
        reply = client.call_s(begin_type, body, silence_s=silence, deadline=budget_end,
                              flags=frames.FLAG_RESUME if resume else 0)
        try:
            offset, prefix = frames.decode_write_begin_reply(reply)
        except FrameError as exc:
            raise LinkProtocolError(str(exc)) from exc
        if offset > size or (not resume and offset != 0):
            raise LinkProtocolError("the console offered an offset the upload cannot use")
        if offset and source.prefix_sha(offset) != prefix:
            client.call_s(frames.T_ABORT, b"", silence_s=silence, deadline=budget_end)  # the part file is deleted
            return "restart"
        pos = offset
        if progress is not None:
            progress(pos)
        while pos < size:
            if budget_end is not None and clock.now() + self.upload_end_margin_s > budget_end:
                client.close()  # the rest cannot be sent in time: the console writes `cancel` for a drop before WRITE_END
                raise LinkLost("the tool's time ends before the upload can finish")
            if stop is not None and stop():
                client.close()  # a stop: the console writes `cancel` and keeps the part file
                raise LinkLost("the upload was stopped by the caller")
            client.poll_console_error()  # an ERR the console already sent settles the upload: no more DATA, no WRITE_END
            piece = source.read(pos, frames.MAX_LEN_BULK)
            client.send_data(piece, timeout_s=self._silence(budget_end))
            pos += len(piece)
            if progress is not None:
                progress(pos)
        if budget_end is not None and clock.now() + self.upload_end_margin_s > budget_end:
            client.close()
            raise LinkLost("the tool's time ends before FS_WRITE_END can be answered")
        client.poll_console_error()
        client.call_s(frames.T_FS_WRITE_END, b"", silence_s=self._silence(budget_end), deadline=budget_end)
        return "done"

    def self_update(self, data: bytes, build_number: int = 0, budget_s: float | None = None) -> Settled:
        """SELF_UPDATE (PROTOCOL 0x50): stage ``data`` as the console's next module. One attempt, never resumed: a staged
        update that is cut is deleted by the console, so a drop settles FAILED (or OK when OP_QUERY proves it finished). OK
        means the console read the file back from its card and every check passed (SHA-256, NCCH magic, exheader title,
        size = contentSize x 0x200, size <= cap); nothing is renamed until a human presses A on the console's page. A
        ``bad_module`` answer means the console deleted the file."""
        if budget_s is not None and budget_s <= 0:
            return _refused("no_budget", "SELF_UPDATE was not sent: the time is used up")
        clock = self.link.clock
        budget_end = None if budget_s is None else clock.now() + budget_s
        source = BytesSource(data)
        try:
            op_id = self.link.new_op_id(fresh=True)
            body = frames.encode_self_update(op_id, source.size, source.sha, build_number)
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        except LinkError as exc:
            return settle_connect_error(exc)
        op = Op(op_id, "SELF_UPDATE", frames.T_SELF_UPDATE, role=frames.ROLE_BULK, budget_end=budget_end)
        try:
            client = self._bulk_client(clock.now() + 30.0 if budget_end is None else min(clock.now() + 30.0, budget_end))
        except LinkError as exc:
            return settle_connect_error(exc)
        if client is None:
            return _failed("link_lost", "nothing_sent", "no bulk connection")
        try:
            self._upload_once(client, op, body, source, False, budget_end, begin_type=frames.T_SELF_UPDATE)
        except ConsoleError as exc:
            self.link.close_role(frames.ROLE_BULK)
            return settle_console_error(exc)
        except (LinkLost, LinkProtocolError):
            lost_at = clock.now()
            self.link.close_role(frames.ROLE_BULK)
            try:
                return self.link.settle(op, since=lost_at)
            except Exception as exc:  # noqa: BLE001 - the frame went out: never FAILED
                return _unknown("internal_after_send", f"SELF_UPDATE may have run; unexpected {type(exc).__name__} while settling")
        except Exception as exc:  # noqa: BLE001
            self.link.close_role(frames.ROLE_BULK)
            return _unknown("internal_after_send", f"SELF_UPDATE may have run; unexpected {type(exc).__name__} after the send")
        return replace(_ok("console_reply", "the module is staged and read back by the console"),
                       value={"size": source.size, "sha256": source.sha.hex()})

    # ---- the trial update commands (AUTO-UPDATE-PLAN 4.10, 6.2): neither frame is ever sent twice -------------------------
    def update_apply(self, sha4: bytes, key8: bytes, before: frames.Status, budget_s: float = 60.0) -> Settled:
        """UPDATE_APPLY (0x52): apply the staged module as a trial. ``before`` is a STATUS the caller read just now. One attempt
        on the bulk role, no op id. REFUSED (nothing sent) unless ``before`` shows the trial state NONE and the running sha4.
        A lost reply is settled by STATUS after a fresh bulk session (its AUTH ends the old one), never by sending again; a
        STATUS that still reads NONE with the stage in place is checked once more after a ``stat`` on the new bulk session,
        because the worker answers it only after an apply that is still running (the ``job`` byte does not show that apply)."""
        if budget_s <= 0:
            return _refused("no_budget", "UPDATE_APPLY was not sent: the time is used up")
        if before.trial_state != TrialState.NONE or before.running_sha4 is None:
            return _refused("not_ready", "UPDATE_APPLY was not sent: the console shows no idle trial state and its running build")
        try:
            body = frames.encode_update_apply(sha4, key8)
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        end = self.link.clock.now() + budget_s
        sent = self._trial_send("UPDATE_APPLY", frames.T_UPDATE_APPLY, body, end)
        if sent is not None:
            return sent
        return self._settle_apply(bytes(sha4), before, end)

    def update_commit(self, sha4: bytes, budget_s: float = 30.0) -> Settled:
        """UPDATE_COMMIT (0x53): keep the module on trial. One attempt on the bulk role. A lost reply is settled by STATUS after a
        fresh bulk session: NONE with the running sha4 equal is OK (``value`` is the result byte). Never sent twice."""
        if budget_s <= 0:
            return _refused("no_budget", "UPDATE_COMMIT was not sent: the time is used up")
        try:
            body = frames.encode_update_commit(sha4)
        except FrameError as exc:
            return _refused("bad_request", str(exc))
        end = self.link.clock.now() + budget_s
        sent = self._trial_send("UPDATE_COMMIT", frames.T_UPDATE_COMMIT, body, end)
        if sent is not None:
            return sent
        return self._settle_commit(bytes(sha4), end)

    def _trial_send(self, name: str, frame_type: int, body: bytes, end: float) -> Settled | None:
        """Send one trial frame on the bulk role. A Settled for every outcome but a lost reply, which is None (the frame went out)."""
        clock = self.link.clock
        try:
            client = self._bulk_client(min(clock.now() + 30.0, end))
        except LinkError as exc:
            return settle_connect_error(exc)
        if client is None:
            return _failed("link_lost", "nothing_sent", "no bulk connection")
        try:
            reply = client.call_s(frame_type, body, silence_s=self._silence(end), deadline=end)
        except ConsoleError as exc:
            self.link.close_role(frames.ROLE_BULK)
            settled = settle_console_error(exc)
            if exc.code == frames.ErrorCode.IO and exc.detail & IO_STUCK_BIT:
                return replace(settled, code="trial_stuck", message=f"{name} failed and the console reports the trial STUCK")
            return settled
        except (LinkLost, LinkProtocolError):
            self.link.close_role(frames.ROLE_BULK)
            return None
        except Exception as exc:  # noqa: BLE001 - the frame went out: never FAILED
            self.link.close_role(frames.ROLE_BULK)
            return _unknown("internal_after_send", f"{name} may have run; unexpected {type(exc).__name__} after the send")
        return _ok("console_reply", reply=reply)

    def _reopen_bulk(self, end: float):  # noqa: ANN202
        """After a lost reply: close the bulk role and open it again with a PING. The new AUTH ends the old session, and the
        console drops what that session had queued. None when it cannot be done now."""
        self.link.close_role(frames.ROLE_BULK)
        try:
            client = self._bulk_client(min(self.link.clock.now() + BUSY_RETRY_S, end))
            if client is not None:
                client.ping()
            return client
        except LinkError:
            self.link.close_role(frames.ROLE_BULK)
            return None

    def _poll_status(self) -> frames.Status | None:
        """One STATUS on the control role; None when it cannot be read now."""
        try:
            return self.link.client(frames.ROLE_CONTROL).status_info()
        except LinkError:
            self.link.close_role(frames.ROLE_CONTROL)
            return None

    def _wait_or_end(self, end: float) -> bool:
        """Wait ``POLL_S``; False (without waiting) when another poll no longer fits in the budget."""
        clock = self.link.clock
        if clock.now() + POLL_S > end:
            return False
        clock.sleep(POLL_S)
        return True

    def _settle_apply(self, sha4: bytes, before: frames.Status, end: float) -> Settled:
        bulk = None
        while True:
            if bulk is None:
                bulk = self._reopen_bulk(end)
            status = self._poll_status() if bulk is not None else None
            if status is not None:
                row = self._apply_row(status, sha4, before)
                if row == "drain":
                    row = self._drain_check(bulk, sha4, before, end)
                if isinstance(row, Settled):
                    return row
            if not self._wait_or_end(end):
                return _unknown("apply_unsettled", "UPDATE_APPLY went out and the console did not show what became of it in time")

    @staticmethod
    def _apply_row(status: frames.Status, sha4: bytes, before: frames.Status) -> Settled | str:
        """The STATUS table of a lost UPDATE_APPLY reply: a Settled, ``wait`` (read again) or ``drain`` (the drain check)."""
        if status.boot_count != before.boot_count:
            return _unknown("restarted", "the console restarted after UPDATE_APPLY was sent; what it did is not known")
        state = status.trial_state
        if state == TrialState.APPLYING:
            return "wait"
        if state == TrialState.APPLIED and status.old_sha4 == before.running_sha4:
            return _ok("status:applied", "the console shows the trial applied over the build that was running")
        if state == TrialState.STUCK:
            return _failed("trial_stuck", "status:stuck", "the console reports the trial STUCK")
        if state == TrialState.NONE:
            # A defence: in the module as built, no lost apply of the same boot leads to NONE with result 5 (AU4 review m11).
            if status.trial_result == TrialResult.NOT_APPLIED and before.trial_result != TrialResult.NOT_APPLIED:
                return _failed("not_applied", "status:result_5", "the console reports the apply was not done")
            if status.staged_update and status.staged_sha4 == sha4:
                return "drain"
        return _unknown("apply_unsettled", "UPDATE_APPLY went out and the console shows a state that does not settle it")

    def _drain_check(self, bulk, sha4: bytes, before: frames.Status, end: float) -> Settled | str:  # noqa: ANN001
        """A ``stat`` on the new bulk session, then STATUS once more: a Settled, or ``wait`` (BUSY, or STATUS not readable)."""
        try:
            bulk.call_s(frames.T_FS_STAT, frames.encode_path(DRAIN_PATH), silence_s=self._silence(end), deadline=end)
        except ConsoleError as exc:
            if exc.code == frames.ErrorCode.BUSY:
                return "wait"
            if exc.code != frames.ErrorCode.NOT_FOUND:
                self.link.close_role(frames.ROLE_BULK)
                return _unknown("apply_unsettled", "UPDATE_APPLY went out and the worker answered the check after it with an error")
        except LinkError:
            self.link.close_role(frames.ROLE_BULK)
            return _unknown("apply_unsettled", "UPDATE_APPLY went out and the worker did not answer the check after it")
        again = self._poll_status()
        if again is None:
            return "wait"
        row = self._apply_row(again, sha4, before)
        if row == "drain":  # still NONE, the same boot, the same stage, and the worker has answered: it was not applied
            return _failed("not_applied", "status:drained", "the console answered after any running apply and shows nothing applied")
        return row

    def _settle_commit(self, sha4: bytes, end: float) -> Settled:
        bulk = None
        while True:
            if bulk is None:
                bulk = self._reopen_bulk(end)
            status = self._poll_status() if bulk is not None else None
            if status is not None:
                row = self._commit_row(status, sha4)
                if row.proof != "status:pending":
                    return row
                # A commit still in the worker's queue would land after this STATUS: ask the worker first, then read again (m2)
                again = settle_by_stat(self.link, max(end - self.link.clock.now(), 0.0))
                if again is None:
                    return _unknown("commit_unsettled", "UPDATE_COMMIT went out and the worker did not answer the check after it")
                return self._commit_row(again, sha4)
            if not self._wait_or_end(end):
                return _unknown("commit_unsettled", "UPDATE_COMMIT went out and the console could not be asked in time")

    @staticmethod
    def _commit_row(status: frames.Status, sha4: bytes) -> Settled:
        """The STATUS table of a lost UPDATE_COMMIT reply."""
        state = status.trial_state
        if state == TrialState.NONE and status.running_sha4 == sha4:
            return replace(_ok("status:committed", "the console shows no trial open and the new build running"), value=status.trial_result)
        if state == TrialState.PENDING:
            return _failed("not_committed", "status:pending", "the console still shows the trial pending")
        if state in (TrialState.ROLLBACK_OWED, TrialState.ROLLED_BACK):
            return _failed("rolled_back", "status:rolled_back", "the console shows the trial rolled back")
        if state == TrialState.STUCK:
            return _failed("trial_stuck", "status:stuck", "the console reports the trial STUCK")
        return _unknown("commit_unsettled", "UPDATE_COMMIT went out and the console shows a state that does not settle it")

    def status(self) -> Settled:
        """``value`` is the console's ``Status`` (read-only; a lost reply is FAILED ``link_lost``)."""
        return self.link.read_only(frames.ROLE_CONTROL, lambda c: c.status_info())


SETTLE_STAT_BUDGET_S = 30.0


def settle_by_stat(link: Link, budget_s: float = SETTLE_STAT_BUDGET_S) -> frames.Status | None:
    """One ``stat`` on a new bulk session, then STATUS again; the STATUS, or None when the console did not answer in ``budget_s``.

    The worker answers the stat only after the command it is running (an apply or a commit sent before, whose reply was lost or never
    awaited), so a STATUS read after it shows what that command did. The new session's AUTH ends the old one. Reads and sends nothing
    that changes the console. A missing ``/3ds-mcp`` is an answer too. Used by ``--settle`` for ``not_applied`` (m1), by the lost
    commit before ``not_committed`` (m2) and, later, by the update run before it sends a second file."""
    ops = FsOps(link)
    end = link.clock.now() + budget_s
    bulk = ops._reopen_bulk(end)
    while bulk is not None:
        try:
            bulk.call_s(frames.T_FS_STAT, frames.encode_path(DRAIN_PATH), silence_s=ops._silence(end), deadline=end)
        except ConsoleError as exc:
            if exc.code == frames.ErrorCode.BUSY and ops._wait_or_end(end):
                continue
            if exc.code != frames.ErrorCode.NOT_FOUND:
                link.close_role(frames.ROLE_BULK)
                return None
        except LinkError:
            link.close_role(frames.ROLE_BULK)
            return None
        return ops._poll_status()
    return None
