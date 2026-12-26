"""The newest stream picture of each screen as a file, for the Mac's screens window (mcp-358).

The stream's receiver thread only hands a record over (``put``); a writer thread of its own does the disk work, so a slow
disk drops in-between pictures and never delays the stream. One file per screen (``top.jpg``, ``bottom.jpg``; the JPEG as
the console sent it), in a folder of mode 0700, replaced atomically. A "same" record only refreshes the file's time, so the
file's age is the age of the picture on the console. No history; ``close`` removes the files. Nothing of a picture or a
path is ever logged.
"""

from __future__ import annotations

import atexit
import logging
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from threeds_mcp.link.stream import StreamRecord

LOG = logging.getLogger(__name__)
FOLDER_NAME = "live"  # under the console's state folder
SCREEN_FILES = ("top", "bottom", "right")
CLOSE_WAIT_S = 1.0  # close() waits this long for the writer; a disk slower than that removes the files when it gets there
FRESH_S = 3.0  # a file touched within this is of a running stream (the console sends a record at least every 500 ms)


def showing(folder: Path) -> bool:
    """True while some stream, of this process or another, keeps a picture in ``folder`` fresh."""
    for name in SCREEN_FILES:
        try:
            if time.time() - (folder / f"{name}.jpg").stat().st_mtime < FRESH_S:
                return True
        except OSError:
            continue
    return False


class LiveFiles:
    """One stream's files in ``folder``. ``put`` and ``close`` never raise and never wait on the disk (``close`` waits for
    the writer at most ``CLOSE_WAIT_S``). A write that fails is logged once, by its error number only."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._cond = threading.Condition()
        self._pending: dict[str, bytes] = {}  # screen name -> the newest JPEG not yet written
        self._shown: tuple[str, ...] = ()  # the screens of the newest real record
        self._touch = False
        self._closed = False
        self._failed = False
        self._thread: threading.Thread | None = None

    def put(self, record: StreamRecord) -> None:
        """Take a "real" record (its pictures) or a "same" record (the newest pictures are still current)."""
        with self._cond:
            if self._closed or record.kind not in ("real", "same"):
                return
            if record.kind == "real":
                self._shown = record.screens
                self._pending.update(zip(record.screens, record.jpegs, strict=True))
            else:
                self._touch = True
            if self._thread is None:
                self._thread = threading.Thread(target=self._write_loop, name="stream-live-files", daemon=True)
                self._thread.start()
                atexit.register(self.close)  # a server that ends with a stream running leaves no picture behind
            self._cond.notify()

    def close(self) -> None:
        """No more records: the writer removes the files and ends."""
        with self._cond:
            self._closed = True
            self._cond.notify()
            thread = self._thread
        if thread is not None:
            thread.join(CLOSE_WAIT_S)
            atexit.unregister(self.close)

    def _write_loop(self) -> None:
        self._guard(self._prepare)
        while True:
            with self._cond:
                while not (self._closed or self._pending or self._touch):
                    self._cond.wait()
                if self._closed:
                    break
                pending, self._pending = self._pending, {}
                touch, self._touch = self._touch, False
                shown = self._shown
            for name, data in pending.items():
                self._guard(self._write, name, data)
            if touch:
                for name in shown:
                    if name not in pending:
                        self._guard(os.utime, self.folder / f"{name}.jpg")
        self._guard(self._remove)

    def _guard(self, work, *args) -> None:  # noqa: ANN001 - a disk call and its arguments
        try:
            work(*args)
        except OSError as exc:
            if not self._failed:
                self._failed = True
                LOG.warning("the screens window's files cannot be written (%s, error %s)", type(exc).__name__, exc.errno)

    def _prepare(self) -> None:
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.folder, 0o700)
        self._remove()  # a dead server's pictures

    def _write(self, name: str, data: bytes) -> None:
        part = self.folder / f"{name}.jpg.part"
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(part, self.folder / f"{name}.jpg")

    def _remove(self) -> None:
        for name in SCREEN_FILES:
            (self.folder / f"{name}.jpg").unlink(missing_ok=True)
            (self.folder / f"{name}.jpg.part").unlink(missing_ok=True)
