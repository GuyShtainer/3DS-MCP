"""A probe app for the stdio end-to-end test: a thread that plays the app's side of PLAN 3 on the fake vFile's file dict, in
real time. It is NOT the C core (tests/test_hostprobe_core.py drives that) and not the virtual-time model of
tests/fakes/appprobe.py (whose byte builders it reuses): it only lets every probe tool answer over the real stdio server."""

from __future__ import annotations

import re
import struct
import threading
import time
import zlib

from tests.fakes.appprobe import FakeApp, Sd, World, _pub, frame_payload, response

FOLDER = "sdmc:/3ds-mcp/probe/0MCPTEST"
_REQ = re.compile(r"req-([0-9a-f]{8})-([0-9a-f]{8})\.bin")
_GO = re.compile(r"go-([0-9a-f]{8})-([0-9a-f]{8})-([0-9a-f]{8})-([0-9a-f]{8})")
POLL_S = 0.05


class E2EProbeApp:
    """Polls ``files`` for a ``req-``/``go-`` pair of its folder, answers it with the fake app's byte builders and ignores
    anything stale. ``accepted`` lists the (cmd, session, seq) it answered. ``too_big`` answers a frame TOO_BIG."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.world = World()
        self.app = FakeApp(self.world, Sd(self.world))
        self.app.log_line("probe line one")
        self.app.log_line("probe line two")
        self._t0, self._w0 = time.monotonic(), self.world.t
        self.nonce = self.app.nonce
        self.accepted: list[tuple[int, int, int]] = []
        self.too_big = False
        self._done: set[tuple[int, int]] = set()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(2)

    def _tick(self) -> float:
        self.world.t = self._w0 + (time.monotonic() - self._t0)
        return self.world.t

    def _run(self) -> None:
        while not self._stop.wait(POLL_S):
            try:
                self._poll()
            except Exception:  # noqa: BLE001 - a test double: a bad moment is skipped, the server's wait then times out
                continue

    def _poll(self) -> None:
        names = [n[len(FOLDER) + 1 :] for n in list(self.files) if n.startswith(FOLDER + "/")]
        gos = {}
        for name in names:
            m = _GO.fullmatch(name)
            if m:
                gos[(int(m.group(1), 16), int(m.group(2), 16))] = (int(m.group(3), 16), int(m.group(4), 16))
        for name in sorted(names):
            m = _REQ.fullmatch(name)
            if m is None:
                continue
            key = (int(m.group(1), 16), int(m.group(2), 16))
            if key in self._done or key not in gos or len(self.files.get(f"{FOLDER}/{name}", b"")) != 64:
                continue
            self._done.add(key)
            self._answer(key, gos[key][0], self.files[f"{FOLDER}/{name}"])

    def _answer(self, key: tuple[int, int], exp: int, raw: bytes) -> None:
        t = self._tick()
        now_ms = self.app.app_ms(t)
        session, seq = key
        if raw[:4] != b"MCPQ" or zlib.crc32(raw[:0x3C]) & 0xFFFFFFFF != struct.unpack_from("<I", raw, 0x3C)[0]:
            return
        cmd, screen, eye = raw[5], raw[6], raw[7]
        nonce, _s, _q, arg = struct.unpack_from("<IIII", raw, 8)
        if cmd != 0 and (nonce != self.nonce or exp == 0 or (exp - now_ms) & 0xFFFFFFFF >= 1 << 31):
            return  # a stale or foreign request: the real app counts it and says nothing
        self.accepted.append((cmd, session, seq))
        self.app.session, self.app.last_seq = session, seq
        result, payload = 0, b""
        if cmd in (0, 1):
            payload = _pub(self.app, t)
            if cmd == 1:
                start, end, lines, body = self.app._log_window()  # noqa: SLF001
                payload += struct.pack("<IIII", start, end, lines, 0) + body
        elif cmd == 2:
            if self.too_big:
                w, h = (400, 240) if screen == 0 else (320, 240)
                payload = struct.pack("<IIIBBHHHHHII", 2, session, seq, screen, eye, 0, w, h, 0, 0, w * h * 4, self.app.frames_at(t))
                result = 3
            elif eye == 1:
                result = 2
            else:
                payload = frame_payload(self.app, screen, eye, t)
        elif cmd == 3:
            until = (now_ms + arg * 1000) & 0xFFFFFFFF
            payload, result = struct.pack("<II", until, self.app.clock_epoch), 5
        elif cmd == 4:
            self.app.max_epoch += 1
            payload = struct.pack("<I", self.app.max_epoch)
        data = response(cmd, result, self.nonce, session, seq, payload, self.app.app_ms(self._tick()))
        tmp = f"{FOLDER}/rsp-{session:08x}-{seq:08x}.tmp"
        self.files[tmp] = data
        self.files[f"{FOLDER}/rsp-{session:08x}-{seq:08x}.bin"] = self.files.pop(tmp)
