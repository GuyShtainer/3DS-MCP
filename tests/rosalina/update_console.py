"""A stateful scripted console for the update run (AU4c2): it keeps a module state, so one run goes through the whole sequence
(stage, apply, restart, check, commit) the way the plan's table says. Written from PROTOCOL.md and AUTO-UPDATE-PLAN only. A test
changes what happens by setting ``modes`` (what each frame gets), ``hooks`` (a function run at a frame, to move the state) or
``status_fn`` (what STATUS answers, replacing the state). ``seen`` lists the frame names, in order, as the console read them."""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Callable

from tests.link import waitclock
from tests.link.scripted import Conn, ScriptedConsole, status_payload
from threeds_mcp.link import frames
from threeds_mcp.link.frames import TrialState as S

KEY = bytes(range(70, 102))
CAPS = 3 | 1 << 16
SCALE = 40.0  # the client's WaitClock factor: a counted wait of 30 clock s for a silent console takes 0.75 s real
NAMES = {frames.T_STATUS: "STATUS", frames.T_KEEP_AWAKE: "KEEP_AWAKE", frames.T_SELF_UPDATE: "SELF_UPDATE",
         frames.T_UPDATE_APPLY: "APPLY", frames.T_UPDATE_COMMIT: "COMMIT", frames.T_REBOOT: "REBOOT", frames.T_OP_QUERY: "OP_QUERY",
         frames.T_SHOT: "SHOT", frames.T_ARM: "ARM", frames.T_DISARM: "DISARM", frames.T_FS_STAT: "FS_STAT", frames.T_FS_READ: "FS_READ",
         frames.T_FS_HASH: "FS_HASH", frames.T_FS_WRITE_BEGIN: "FS_WRITE", frames.T_FS_DELETE: "FS_DELETE", frames.T_PING: "PING"}
NOT_READ_U64 = 0xFFFFFFFFFFFFFFFF
SHOT_BYTES = (400 + 320) * 240 * 4  # raw format 0: four bytes a pixel


class Sim:
    """The state of the console and the handlers. ``trial`` fields use ``TrialState`` numbers."""

    def __init__(self, *, running: bytes, build: int, boot: int = 5, key: bytes = KEY) -> None:
        self.running, self.build, self.boot = running, build, boot
        self.state, self.result, self.boots, self.stuck = int(S.NONE), 0, 0, 0
        self.old_sha4 = bytes(4)
        self.flags = 1  # trial_flags: bit 0 is auto-update on
        self.title: int | None = 0  # running_title: None is "not read"
        self.job = 0
        self.battery: dict[str, int] = {}  # ``battery_pct`` and ``charging`` of STATUS; empty: not reported
        self.uptime = 3600
        self.staged: bytes | None = None
        self.new_sha4: bytes | None = None
        self.new_build = 0
        self.files: dict[str, bytes] = {}
        self.seen: list[str] = []
        self.times: dict[str, list[float]] = {}
        self.stat_paths: dict[int, str] = {}  # index in ``seen`` of an FS_STAT -> the path asked for
        self.modes: dict[str, list] = {}  # frame name -> one mode per frame; the last one repeats
        self.hooks: dict[str, Callable[[Sim], None]] = {}
        self.status_fn: Callable[[Sim], bytes | None] | None = None
        self.after_reboot: Callable[[Sim], None] | None = None  # moves the state once the restart took place
        self.boots_after_restart = 1
        self.op_state = frames.OpState.NOT_SEEN
        self.console = ScriptedConsole(key, lambda conn: conn.serve(self.table()), caps=CAPS)

    # ---- helpers ----
    def mode(self, name: str, default: object = "ok") -> object:
        queue = self.modes.get(name)
        if not queue:
            return default
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def count(self, name: str) -> int:
        return self.seen.count(name)

    def note(self, frame_type: int) -> str:
        name = NAMES.get(frame_type, hex(frame_type))
        self.seen.append(name)
        self.times.setdefault(name, []).append(waitclock.line_now())
        hook = self.hooks.get(name)
        if hook is not None:
            hook(self)
        return name

    def stop(self) -> None:
        self.console.stop()

    def target(self):  # noqa: ANN201
        from threeds_mcp.link import client as link

        return link.LinkTarget("127.0.0.1", self.console.key, self.console.port)

    def payload(self) -> bytes:
        tail: dict[str, int | bytes] = {"running_title": NOT_READ_U64 if self.title is None else self.title, "permissions": 1}
        tail.update(self.battery)
        if self.staged is not None:
            tail.update(staged_update=1, staged_sha4=self.new_sha4)
        else:
            tail.update(staged_update=0)
        trial = {"trial_state": self.state, "trial_result": self.result, "trial_boots": self.boots, "stuck_reason": self.stuck,
                 "old_sha4": self.old_sha4, "running_sha4": self.running, "trial_flags": self.flags}
        out = bytearray(status_payload(boot=self.boot, job=self.job, tail=tail, trial=trial))
        struct.pack_into("<H", out, 0, self.build)
        struct.pack_into("<I", out, 8, self.uptime)
        return bytes(out)

    # ---- handlers ----
    def table(self) -> dict[int, Callable[[Conn, frames.Frame], None]]:
        return {frames.T_STATUS: self.on_status, frames.T_KEEP_AWAKE: self.on_keep, frames.T_SELF_UPDATE: self.on_self_update,
                frames.T_DATA: self.on_data, frames.T_FS_WRITE_END: self.on_write_end, frames.T_FS_WRITE_BEGIN: self.on_write_begin,
                frames.T_UPDATE_APPLY: self.on_apply, frames.T_UPDATE_COMMIT: self.on_commit, frames.T_REBOOT: self.on_reboot,
                frames.T_OP_QUERY: self.on_query, frames.T_SHOT: self.on_shot, frames.T_ARM: self.on_arm, frames.T_DISARM: self.on_arm,
                frames.T_FS_STAT: self.on_stat, frames.T_FS_READ: self.on_read, frames.T_FS_HASH: self.on_hash,
                frames.T_FS_DELETE: self.on_delete}

    def answer(self, conn: Conn, how: object, reply: bytes = b"") -> bool:
        """``how``: ``ok`` (True is returned and the caller does its effect and replies), ``drop`` (no reply, the connection ends),
        ``("err", code, detail)``. Returns True when the caller should go on."""
        if how == "drop":
            raise ConnectionError
        if isinstance(how, tuple):
            conn.err(how[1], how[2] if len(how) > 2 else 0)
            return False
        return True

    def on_status(self, conn: Conn, _f: frames.Frame) -> None:
        self.note(frames.T_STATUS)
        if self.status_fn is not None:
            payload = self.status_fn(self)
            if payload is None:
                raise ConnectionError
            conn.ok(payload)
            return
        if self.mode("STATUS") == "drop":
            raise ConnectionError
        conn.ok(self.payload())

    def on_keep(self, conn: Conn, _f: frames.Frame) -> None:
        self.note(frames.T_KEEP_AWAKE)
        if self.answer(conn, self.mode("KEEP_AWAKE")):
            conn.ok()

    def on_self_update(self, conn: Conn, f: frames.Frame) -> None:
        self.note(frames.T_SELF_UPDATE)
        how = self.mode("SELF_UPDATE")
        if not self.answer(conn, how):
            return
        self.size = int.from_bytes(f.payload[16:24], "little")
        self.sha = f.payload[24:56]
        self.new_build = int.from_bytes(f.payload[56:60], "little")
        self.buffer = bytearray()
        self.target_path = None
        conn.ok(bytes(8) + bytes(32))

    def on_write_begin(self, conn: Conn, f: frames.Frame) -> None:
        self.note(frames.T_FS_WRITE_BEGIN)
        if not self.answer(conn, self.mode("FS_WRITE")):
            return
        n = struct.unpack_from("<H", f.payload, 16)[0]
        self.target_path = f.payload[18:18 + n].decode("ascii")
        self.buffer = bytearray()
        conn.ok(bytes(8) + bytes(32))

    def on_data(self, _conn: Conn, f: frames.Frame) -> None:
        self.buffer += f.payload

    def on_write_end(self, conn: Conn, _f: frames.Frame) -> None:
        if self.target_path is not None:
            self.files[self.target_path] = bytes(self.buffer)
            conn.ok()
            return
        self.staged = bytes(self.buffer)
        self.new_sha4 = hashlib.sha256(self.staged).digest()[:4]
        conn.ok(b"\x01")

    def on_apply(self, conn: Conn, f: frames.Frame) -> None:
        self.note(frames.T_UPDATE_APPLY)
        how = self.mode("APPLY")
        if how == "lost_before":
            raise ConnectionError
        if not self.answer(conn, "ok" if how == "lost" else how):
            return
        self.state, self.old_sha4 = int(S.APPLIED), self.running
        if how == "lost":
            raise ConnectionError
        conn.ok()

    def on_commit(self, conn: Conn, _f: frames.Frame) -> None:
        self.note(frames.T_UPDATE_COMMIT)
        how = self.mode("COMMIT")
        if how == "lost_pending":
            raise ConnectionError
        if not self.answer(conn, "ok" if how == "lost_done" else how):
            return
        self.state, self.result, self.boots = int(S.NONE), 1, 0
        if how == "lost_done":
            raise ConnectionError
        conn.ok(b"\x01")

    def on_reboot(self, conn: Conn, _f: frames.Frame) -> None:
        self.note(frames.T_REBOOT)
        how = self.mode("REBOOT")
        if how == "not_received":
            self.op_state = frames.OpState.NOT_SEEN
            raise ConnectionError
        if how == "running_title":
            self.op_state = frames.OpState.DONE_ERROR
            conn.err(frames.ErrorCode.RUNNING_TITLE, 0)
            return
        if not self.answer(conn, how):
            return
        self.boot += 1
        self.op_state = frames.OpState.DONE_OK
        if self.state == int(S.APPLIED):
            self.state, self.boots = int(S.PENDING), self.boots_after_restart
            self.running, self.build = self.new_sha4, self.new_build
        if self.after_reboot is not None:
            self.after_reboot(self)
        conn.ok()

    def on_query(self, conn: Conn, _f: frames.Frame) -> None:
        self.note(frames.T_OP_QUERY)
        extra = struct.pack("<H", int(frames.ErrorCode.RUNNING_TITLE)) if self.op_state == frames.OpState.DONE_ERROR else b""
        conn.ok(bytes([int(self.op_state)]) + extra)

    def on_shot(self, conn: Conn, _f: frames.Frame) -> None:
        self.note(frames.T_SHOT)
        if not self.answer(conn, self.mode("SHOT")):
            return
        heads = b"".join(frames.encode_image_header(frames.ImageHeader(screen, 0, 240, lines, 960, 0, lines * 960, 1))
                         for screen, lines in ((0, 400), (1, 320)))
        body = bytes(SHOT_BYTES)
        conn.ok(heads)
        for at in range(0, len(body), 16384):
            conn.send(frames.T_DATA, body[at:at + 16384])
        conn.send(frames.T_END, len(body).to_bytes(8, "little") + hashlib.sha256(body).digest(), frames.END_FLAG_HASH)

    def on_arm(self, conn: Conn, f: frames.Frame) -> None:
        name = self.note(f.type)
        if self.answer(conn, self.mode(name)):
            conn.ok(struct.pack("<BiBi", 1, 0, 0, 0))

    def on_stat(self, conn: Conn, f: frames.Frame) -> None:
        self.note(frames.T_FS_STAT)
        if not self.answer(conn, self.mode("FS_STAT")):  # AU4d: a test may make this frame answer BUSY, or drop
            return
        path = f.payload[2:2 + struct.unpack_from("<H", f.payload)[0]].decode("ascii")
        self.stat_paths[len(self.seen) - 1] = path
        if path not in self.files:
            conn.err(frames.ErrorCode.NOT_FOUND)
            return
        conn.ok(frames.encode_path(path) + struct.pack("<QBQ", len(self.files[path]), 0, 0))

    def on_read(self, conn: Conn, f: frames.Frame) -> None:
        self.note(frames.T_FS_READ)
        if not self.answer(conn, self.mode("FS_READ")):  # AU4d: a test may make this frame answer BUSY, or drop
            return
        path = f.payload[2:2 + struct.unpack_from("<H", f.payload)[0]].decode("ascii")
        data = self.files.get(path)
        if data is None:
            conn.err(frames.ErrorCode.NOT_FOUND)
            return
        conn.ok(struct.pack("<I", len(data)))
        conn.send(frames.T_DATA, data)
        conn.send(frames.T_END, len(data).to_bytes(8, "little") + hashlib.sha256(data).digest(), frames.END_FLAG_HASH)

    def on_hash(self, conn: Conn, f: frames.Frame) -> None:
        self.note(frames.T_FS_HASH)
        if not self.answer(conn, self.mode("FS_HASH")):  # AU4d: a test may make this frame answer BUSY, or drop
            return
        path = f.payload[2:2 + struct.unpack_from("<H", f.payload)[0]].decode("ascii")
        data = self.files.get(path)
        if data is None:
            conn.err(frames.ErrorCode.NOT_FOUND)
            return
        conn.ok(hashlib.sha256(data).digest() + struct.pack("<Q", len(data)))

    def on_delete(self, conn: Conn, f: frames.Frame) -> None:
        self.note(frames.T_FS_DELETE)
        if not self.answer(conn, self.mode("FS_DELETE")):  # AU4d: a test may make this frame answer BUSY, or drop
            return
        n = struct.unpack_from("<H", f.payload, 16)[0]
        self.files.pop(f.payload[18:18 + n].decode("ascii"), None)
        conn.ok()
