"""Fake files: an in-memory SD card, implementing ``FilesFacade``.

Paths and seed files come from probe_fakes.FakeConsole (``BOOT_PATH``, the ``sdmc:/luma``
screenshot dir). No raw write or unlink is exposed, as in the real facade.
"""

from __future__ import annotations

import hashlib
import socket
import threading
import time
from pathlib import Path

from tests.fakes import luma_rules as luma
from tests.fakes.luma_loop import LumaSocketThread
from threeds_mcp.files.ftpls import Listing
from threeds_mcp.files.records import run_record_reader
from threeds_mcp.files.service import SdFiles
from threeds_mcp.files.vfile import checksum, escape, frame, unescape
from threeds_mcp.server.facade import FileInfo, RunInfo

SHOT_DIR = "sdmc:/luma/screenshots"
BOOT_PATH = "sdmc:/3ds-mcp/testapp/boot.txt"
# the real format: one block per start of the app, the LAST block is the running build (every line newline-terminated)
BOOT_TEXT = (
    "build_id=OLDBUILD\nstart_ms=1\ng_frame_addr=0x200000\ng_ms_addr=0x200004\ng_build_id_addr=0x210000\n\n"
    "build_id=TESTBUILD1\nstart_ms=2\ng_frame_addr=0x100000\ng_ms_addr=0x100004\ng_build_id_addr=0x110000\n\n"
)


# Luma's stat reply, byte for byte (sysmodules/rosalina/source/gdb/tio.c, v13.4 and master): it never fills gst_size and
# escapes its own buffer into itself, so for every existing file, folder or not, the body is "F0;" repeated.
LUMA_STAT_REPLY = luma.STAT_REPLY


class FakeFiles:
    """``files`` is the card; ``own_shots`` the stems this run created."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {BOOT_PATH: BOOT_TEXT.encode()}
        self.own_shots: set[str] = set()
        self.deleted: list[str] = []

    async def get(self, path: str) -> bytes:
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    async def put(self, path: str, data: bytes) -> FileInfo:
        self.files[path] = data
        return FileInfo(path, len(data), hashlib.sha1(data).hexdigest())  # noqa: S324 - a checksum, as vFile read-back

    async def exists(self, path: str) -> bool:
        return path in self.files

    async def exists_many(self, paths) -> list[bool]:
        return [await self.exists(path) for path in paths]

    def note_own_shot(self, stem: str) -> None:
        self.own_shots.add(stem)

    async def delete_own_shot(self, stem: str) -> bool:
        if stem not in self.own_shots:
            return False
        self.own_shots.discard(stem)
        self.deleted.append(stem)
        for suffix in ("_top.bmp", "_bot.bmp"):
            self.files.pop(f"{SHOT_DIR}/{stem}{suffix}", None)
        return True


# ======================= a socket-level fake vFile stub (lane F) =======================
# Copied from tests/probe/probe_fakes.py (FakeStub's vFile half) and cut down: only the framing and
# vFile, plus the hooks the failure rows need. It is a rule-7 tripwire: ``violations`` lists every
# open without a fresh stat of the path (or of the parent for a create), every failed open, every
# unlink without a stat, and every open of a directory.


class FakeVFileStub:
    """Luma's port-4002 vFile on loopback. ``files`` maps path to bytes, ``dirs`` is the set of directories."""

    def __init__(self, files: dict[str, bytes] | None = None, *, open_limit: int = 32,
                 loop: LumaSocketThread | None = None) -> None:
        self.loop = loop or LumaSocketThread()  # Luma's one socket thread; share it with the GDB stub to model the pin
        self.files: dict[str, bytes] = dict(files or {})
        self.dirs: set[str] = {"sdmc:/", "sdmc:/3ds-mcp", "sdmc:/3ds-mcp/testapp", "sdmc:/luma", SHOT_DIR}
        self.open_limit = open_limit
        self.violations: list[str] = []
        self.log: list[str] = []
        self.unlinked: list[str] = []
        self.connections = 0
        self.noack_requests = 0
        self.max_opens_seen = 0
        self.emfile_next_opens = 0  # answer EMFILE to this many opens (the cannot-happen row)
        self.drop_after_pwrites: int | None = None  # close the connection after this many pwrites (interrupted write)
        self.corrupt_reads_of: set[str] = set()  # after the first pwrite, every read of these paths is wrong
        self.corrupt_readbacks = 0  # after the first pwrite, corrupt this many whole-file reads, then behave
        self.delays: dict[str, float] = {}  # op name -> seconds to wait before answering (a stalling console)
        self.status_reply: bytes = b"W00"  # the reply to the first packet "?" (W0); anything else is a selected process
        self.status_script: list[bytes] = []  # replies to the next "?"s, consumed in order, then ``status_reply``
        self.selected = False  # a process is selected in Rosalina: attached at accept, "?" -> T05, released at close
        self.attached_now = 0  # connections that currently hold the selected process
        self.released = 0  # how many were released by a close
        self.status_raw: list[bytes] | None = None  # raw chunks sent instead of a framed reply to "?"
        self.status_log: list[bytes] = []  # every "?" received
        self.violations_after_status: list[str] = []  # selected mode: packets after a non-W00 "?" reply
        self._pwrites = 0
        self._closing = False
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def connect(self, host: str, port: int, timeout: float) -> socket.socket:
        """Replacement for ``socket.create_connection``: always the stub."""
        sock = socket.create_connection(("127.0.0.1", self.port), timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # no Nagle stalls on Linux loopback
        sock.settimeout(timeout)
        return sock

    def close(self) -> None:
        self._closing = True
        try:
            self.listener.close()
        except OSError:
            pass

    def opens(self) -> list[str]:
        """The log lines of every open request."""
        return [line for line in self.log if line.startswith("vFile:open")]

    def _accept(self) -> None:
        while not self._closing:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _norm(self, path: str) -> str:
        """The stored spelling of ``path``: FAT ignores case, so a path matches an existing name in any case."""
        path = path.rstrip("/") if path != "sdmc:/" else path
        lowered = path.lower()
        for known in (*self.files, *self.dirs):
            if known.lower() == lowered:
                return known
        return path

    def _entry(self, path: str) -> bytes | str | None:
        path = self._norm(path)
        if path in self.dirs:
            return "dir"
        return self.files.get(path)

    def _serve(self, conn: socket.socket) -> None:
        state: dict = {"opens": 0, "fds": {}, "next_fd": 3, "stat": set()}
        ctx = self.loop.take_context()  # server.c:240-252: the lowest free context; its noAckSent is whatever the last owner left
        if self.selected:
            self.attached_now += 1
            state["holds"] = True
        buf = bytearray()
        conn.settimeout(10)
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # no Nagle stalls on Linux loopback
        held = False  # this connection holds Luma's one socket thread (luma_loop.py)
        try:
            while True:
                if not buf:  # an idle connection holds nothing; the select loop wakes when bytes arrive
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    buf.extend(chunk)
                if not held:
                    self.loop.acquire()
                    held = True
                if buf[:1] == b"+":  # net.c:194-213
                    if state.get("noack"):
                        return  # net.c:197-198: a '+' in NoAck mode drops the connection
                    del buf[0]
                    continue  # consumed; with nothing behind it Luma now BLOCKS on this socket, holding the thread (we loop to recv)
                if buf[:1] == b"-":
                    del buf[0]
                    continue
                while b"#" not in buf or len(buf) < buf.index(b"#") + 3:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    buf.extend(chunk)
                start = buf.index(b"$")
                end = buf.index(b"#")
                if not luma.packet_fits(bytes(buf[start:end + 1])):
                    return  # net.c:228-232: the '#' is not inside Luma's 1028-byte receive buffer; the connection is dropped
                payload, got = bytes(buf[start + 1:end]), int(bytes(buf[end + 1:end + 3]), 16)
                del buf[:end + 3]
                if got != checksum(payload):
                    if state.get("noack"):
                        return  # net.c:262-265
                    conn.sendall(b"-")
                    self.loop.release()
                    held = False
                    continue
                if not state.get("noack"):
                    conn.sendall(b"+")  # net.c:243-251
                if self.loop.noack_sent.pop(ctx, False):
                    state["noack"] = True  # net.c:253-257: NoAck starts after the packet that FOLLOWS QStartNoAckMode
                self.loop.release()  # the packet is read and acked; Luma's thread is free to serve other ports
                held = False
                if payload == b"QStartNoAckMode":  # query.c:115-119
                    self.loop.noack_sent[ctx] = True
                    self.noack_requests += 1
                    conn.sendall(frame(b"OK"))
                    continue
                if payload == b"?":
                    self.status_log.append(payload)
                    answer = b"T05thread:p2a.2a;" if self.selected else (
                        self.status_script.pop(0) if self.status_script else self.status_reply)
                    state["status"] = answer
                    if self.status_raw is not None and not self.selected:
                        for chunk in self.status_raw:
                            conn.sendall(chunk)
                            time.sleep(0.01)
                    elif answer is not None:
                        conn.sendall(frame(answer))
                    continue
                if state.get("status", b"W00") != b"W00":
                    self.violations_after_status.append(payload.decode(errors="replace")[:60])
                reply = self._vfile(payload, state)
                if reply is None:  # drop the connection without answering
                    return
                conn.sendall(frame(reply))
        except (OSError, ValueError):
            return
        finally:
            self.loop.free_context(ctx)  # noAckSent stays with the context (server.c:181-215)
            if held:
                self.loop.release()
            if state.get("holds"):
                self.attached_now -= 1
                self.released += 1
            conn.close()

    def _wire_path(self, hex_path: str) -> tuple[str | None, int | None]:
        """(card path, errno): the path as it arrives must be an FS path (tio.c:165-184, Azahar path_parser.cpp:20,28)."""
        wire = bytes.fromhex(hex_path).decode()
        errno = luma.wire_path_errno(wire)
        return (None, errno) if errno else (self._norm(luma.wire_to_card(wire)), None)

    def _vfile(self, payload: bytes, state: dict) -> bytes | None:
        op, _, args = payload[len(b"vFile:"):].partition(b":")
        name = op.decode()
        self.log.append(payload.decode(errors="replace")[:70] if name != "pwrite" else "vFile:pwrite")
        if name in self.delays:
            time.sleep(self.delays[name])
        if name not in luma.TIO_OPS:
            return b""  # tio.c:517-526 -> GDB_HandleUnsupported -> an empty reply (gdb.c:191-194); `vFile:stat` lands here
        if name == "fstat":  # tio.c:380-390: the handler named `fstat` stats a PATH (hex), never a descriptor
            path, errno = self._wire_path(args.decode())
            if errno:
                return luma.reply_errno(errno)
            if self._entry(path) is None:
                state["stat"].discard(path)
                return luma.reply_errno(luma.ENOENT)
            state["stat"].add(path)
            return luma.STAT_REPLY
        if name == "open":
            return self._open(args, state)
        if name == "close":
            fd = int(args, 16)
            if fd not in state["fds"]:
                return luma.reply_errno(luma.EBADF)
            del state["fds"][fd]
            return b"F0"
        if name == "pread":
            fd, count, offset = (int(x, 16) for x in args.decode().split(","))
            if fd not in state["fds"]:
                return luma.reply_errno(luma.EBADF)
            path = state["fds"][fd]
            data = self.files.get(path, b"")
            if self._pwrites > 0 and (path in self.corrupt_reads_of or self.corrupt_readbacks > 0) and data:
                data = data[:-1] + bytes((data[-1] ^ 0xFF,))
                reply = luma.pread_reply(data, offset, count)
                if offset + int(reply[1:9], 16) >= len(data) and self.corrupt_readbacks > 0:
                    self.corrupt_readbacks -= 1  # counted when the reply actually reached the corrupted last byte
                return reply
            return luma.pread_reply(data, offset, count)
        if name == "pwrite":
            self._pwrites += 1
            if self.drop_after_pwrites is not None and self._pwrites > self.drop_after_pwrites:
                return None
            head, _, body = args.partition(b",")
            offset_hex, _, raw = body.partition(b",")
            fd, offset = int(head, 16), int(offset_hex, 16)
            if fd not in state["fds"]:
                return luma.reply_errno(luma.EBADF)
            data = unescape(raw)
            path = state["fds"][fd]
            current = bytearray(self.files.get(path, b""))
            current[offset:offset + len(data)] = data
            self.files[path] = bytes(current)
            return b"F%x" % len(data)
        if name == "unlink":
            path, errno = self._wire_path(args.decode())
            if errno:
                return luma.reply_errno(errno)
            if path not in state["stat"]:
                self.violations.append(f"unlink without a fresh successful stat: {path}")
            state["stat"].discard(path)
            if path not in self.files:
                return luma.reply_errno(luma.ENOENT)
            self.unlinked.append(path)
            self.files.pop(path, None)
            return b"F0"
        return b"F0;" if name == "readlink" else b"F0"  # readlink / setfs: tio.c's stubs

    def _open(self, args: bytes, state: dict) -> bytes:
        hex_path, flags_text, _mode = args.decode().split(",")
        flags = int(flags_text, 16)
        if state["opens"] >= luma.MAX_TIO_OPEN_FILE or state["opens"] >= self.open_limit:
            return luma.reply_errno(luma.EMFILE)  # tio.c:223: numOpenTioFiles is never decremented by a close
        path, errno = self._wire_path(hex_path)
        if errno:
            return luma.reply_errno(errno)
        parent = path.rsplit("/", 1)[0] if path.rsplit("/", 1)[0] != "sdmc:" else "sdmc:/"
        create = bool(flags & 0x200)
        if path not in state["stat"] and not (create and parent in state["stat"]):
            self.violations.append(f"open without a fresh successful stat on this connection: {path}")
        state["stat"].discard(path)
        if self._entry(path) == "dir":
            # Luma cannot tell: the open of a folder FAILS (no EISDIR exists) and leaks an SD archive handle (tio.c:271-273)
            self.violations.append(f"open of a directory: {path}")
            return luma.reply_errno(luma.ENOENT)
        if self._entry(path) is None and not create:
            self.violations.append(f"failed open (leaks an archive handle on a real console): {path}")
            return luma.reply_errno(luma.ENOENT)
        if create and flags & 0x800 and path in self.files:
            self.violations.append(f"failed open (leaks an archive handle on a real console): {path}")
            return luma.reply_errno(luma.EEXIST)  # tio.c:261: O_CREAT|O_EXCL on an existing name
        if self.emfile_next_opens > 0:
            self.emfile_next_opens -= 1
            return luma.reply_errno(luma.EMFILE)
        state["opens"] += 1
        self.max_opens_seen = max(self.max_opens_seen, state["opens"])
        if flags & 0x400 or path not in self.files:
            self.files[path] = b""
        fd = state["next_fd"]
        state["next_fd"] += 1
        state["fds"][fd] = path
        return b"F%x" % fd


class FakeLister:
    """An ``FtpLister`` over a dict of directory -> names; records the paths asked for."""

    def __init__(self, listing: dict[str, list[str]] | None = None) -> None:
        self.listing = listing or {}
        self.asked: list[str] = []

    def list_dir(self, path: str) -> list[str]:
        self.asked.append(path)
        raw = self.listing.get(path, [])
        return raw if isinstance(raw, Listing) else list(raw)  # a Listing keeps its truncated/seen marks


# ======================= wiring helpers for lane F's tests =======================
def open_run(rig: object, folder: Path) -> Path:
    """Point the rig's fake run at a real directory (back-ups and saved gets need one)."""
    folder.mkdir(parents=True, exist_ok=True)
    rig.run._current = RunInfo(str(folder), "files", "2027-01-15T08:00:00Z")  # type: ignore[attr-defined]
    return folder


def build_sdfiles(rig: object, stub: FakeVFileStub, *, read_paths: tuple[str, ...] = (),
                  lister: FakeLister | None = None, record_reader=None, **extra) -> SdFiles:  # fmt: skip
    """A real ``SdFiles`` over the rig's fakes, talking to ``stub`` with no reconnect pause."""
    kwargs = dict(extra)
    kwargs["record_reader"] = record_reader if record_reader is not None else run_record_reader(rig.run)  # type: ignore[attr-defined]
    return SdFiles(
        "127.0.0.1", manifests=rig.manifests, run=rig.run, gdb=rig.gdb, calibration=rig.console.calibration,  # type: ignore[attr-defined]
        connect=stub.connect, read_paths=lambda: read_paths, lister=lister or FakeLister(), pause_s=0.0, **kwargs,
    )  # fmt: skip
