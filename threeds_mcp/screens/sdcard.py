"""The macro's view of the SD card through the ``files`` facade.

The facade's ``FilesFacade`` has ``get``, ``put``, ``exists`` and ``delete_own_shot`` only. The macro
wants three more things; lane F may offer them as optional methods and this adapter degrades when it
does not (slower, never wrong):

* ``exists_many(paths) -> list[bool]``    pipelined stats (default: one ``exists`` after the other)
* ``read_range(path, offset, count)``      a partial read (default: ``get`` the file once, slice it)
* ``claim_shot(stem)``                     tell F this run created that shot name, so that
  ``delete_own_shot`` accepts it (default: nothing to tell)

SD cleanup goes only through ``delete_own_shot`` (R2-m12): this module never writes or unlinks.

Every call has its own timeout (``SD_CALL_TIMEOUT_S``; a ``TimeoutError``): the macro runs inside a cancel
shield, and a vFile call that never answers must not hold the console mutex for ever (V3).
"""

from __future__ import annotations

from collections.abc import Sequence

import anyio

from threeds_mcp.screens.timing import SD_CALL_TIMEOUT_S, SHOT_DIR
from threeds_mcp.server.facade import FilesFacade


class ShotCard:
    """One macro run's reader of ``sdmc:/luma/screenshots``."""

    def __init__(self, files: FilesFacade) -> None:
        self._files = files
        self._whole: dict[str, bytes] = {}  # fallback cache: one get per path per run

    @staticmethod
    def path(stem: str, suffix: str) -> str:
        """The SD path of a shot file, e.g. ``path(stem, "_top.bmp")``."""
        return f"{SHOT_DIR}/{stem}{suffix}"

    async def exists(self, path: str) -> bool:
        """Stat one path."""
        with anyio.fail_after(SD_CALL_TIMEOUT_S):
            return await self._files.exists(path)

    async def exists_many(self, paths: Sequence[str]) -> list[bool]:
        """Stat several paths (pipelined when lane F offers ``exists_many``)."""
        many = getattr(self._files, "exists_many", None)
        with anyio.fail_after(SD_CALL_TIMEOUT_S):
            if many is not None:
                return list(await many(list(paths)))
            return [await self._files.exists(path) for path in paths]

    async def read_range(self, path: str, offset: int, count: int) -> bytes:
        """Read ``count`` bytes at ``offset`` (partial when lane F offers ``read_range``)."""
        ranged = getattr(self._files, "read_range", None)
        with anyio.fail_after(SD_CALL_TIMEOUT_S):
            if ranged is not None:
                return await ranged(path, offset, count)
            if path not in self._whole:
                self._whole[path] = await self._files.get(path)
        return self._whole[path][offset : offset + count]

    async def claim(self, stem: str) -> None:
        """Tell lane F this run created ``stem`` (a no-op when F does not need telling)."""
        claim = getattr(self._files, "claim_shot", None) or getattr(self._files, "note_own_shot", None)
        if claim is not None:
            with anyio.fail_after(SD_CALL_TIMEOUT_S):
                result = claim(stem)
                if hasattr(result, "__await__"):
                    await result

    async def delete(self, stem: str) -> bool:
        """Delete this run's shot ``stem`` through the facade's only delete."""
        with anyio.fail_after(SD_CALL_TIMEOUT_S):
            return await self._files.delete_own_shot(stem)
