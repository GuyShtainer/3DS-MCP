"""Fake files: an in-memory SD card, implementing ``FilesFacade``.

Paths and seed files come from probe_fakes.FakeConsole (``BOOT_PATH``, the ``sdmc:/luma``
screenshot dir). No raw write or unlink is exposed, as in the real facade.
"""

from __future__ import annotations

import hashlib

from threeds_mcp.server.facade import FileInfo

SHOT_DIR = "sdmc:/luma/screenshots"
BOOT_PATH = "sdmc:/3ds-mcp/testapp/boot.txt"


class FakeFiles:
    """``files`` is the card; ``own_shots`` the stems this run created."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {BOOT_PATH: b"build-id: TESTBUILD1\n"}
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

    async def delete_own_shot(self, stem: str) -> bool:
        if stem not in self.own_shots:
            return False
        self.own_shots.discard(stem)
        self.deleted.append(stem)
        for suffix in ("_top.bmp", "_bot.bmp"):
            self.files.pop(f"{SHOT_DIR}/{stem}{suffix}", None)
        return True
