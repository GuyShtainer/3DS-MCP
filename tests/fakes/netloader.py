"""A fake Homebrew Menu network loader: listens on a free local port and plays the 3dslink protocol's receiving side."""

from __future__ import annotations

import socket
import struct
import threading
import zlib


CHUNK_CAP = 16 * 1024


class FakeNetloader:
    """``answer`` is the first answer (0 go, -1..-3 refuse); ``cut_after`` ends the connection after that stage:
    ``None`` normal, ``"name"`` after reading the name, ``"file"`` after the file bytes (before the second answer)."""

    def __init__(self, answer: int = 0, cut_after: str | None = None, stall_s: float = 0.0) -> None:
        self.answer, self.cut_after, self.stall_s = answer, cut_after, stall_s
        self.connections = 0
        self.name = b""
        self.length = 0
        self.file = b""
        self.args: list[str] = []
        self.oversize = 0  # the size of the first chunk over the cap (the connection is closed on it)
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.close()

    def _read(self, conn: socket.socket, n: int) -> bytes:
        out = b""
        while len(out) < n:
            got = conn.recv(n - len(out))
            if not got:
                raise ConnectionError
            out += got
        return out

    def _run(self) -> None:
        try:
            conn, _ = self.server.accept()
        except OSError:
            return
        self.connections += 1
        with conn:
            try:
                (n,) = struct.unpack("<I", self._read(conn, 4))
                self.name = self._read(conn, n)
                (self.length,) = struct.unpack("<I", self._read(conn, 4))
                if self.cut_after == "name":
                    return
                conn.sendall(struct.pack("<i", self.answer))
                if self.answer != 0:
                    return
                dec = zlib.decompressobj()
                while not dec.eof:  # the real loader reads until Z_STREAM_END
                    (c,) = struct.unpack("<I", self._read(conn, 4))
                    if c == 0 or c > CHUNK_CAP:  # a 0-byte chunk reads as "closed"; more than the buffer is a memory overwrite  # the real loader reads into a 16 KiB buffer: more is a memory overwrite
                        self.oversize = c or -1
                        return
                    self.file += dec.decompress(self._read(conn, c))
                if self.cut_after == "file":
                    return
                if self.stall_s:
                    threading.Event().wait(self.stall_s)  # slow to settle: the answer comes late
                conn.sendall(struct.pack("<i", 0))
                (m,) = struct.unpack("<I", self._read(conn, 4))
                parts = self._read(conn, m).split(b"\0")[:-1]
                self.args = [p.decode() for p in parts]
            except (ConnectionError, OSError):
                return
