"""The JPEG quality a console's screen last fitted in, so the next shot starts there (SPEED-PLAN S4a).

The console answers TOO_BIG when a picture does not fit at the asked quality, and the shot then asks one quality lower.
Without a memory every picture pays that refusal again. One ``JpegMemory`` belongs to one console in one server; its
key is the SHOT's screens bitmask, because a shot of both screens fits or fails as a whole."""

from __future__ import annotations

RETRY_EVERY = 20  # every this many pictures of one screens mask, one quality higher is tried again


class JpegMemory:
    """The best quality that fitted, per screens mask, and when to try one step higher."""

    def __init__(self, best_quality: int) -> None:
        self._best_quality = best_quality
        self._fitted: dict[int, int] = {}
        self._pictures: dict[int, int] = {}
        self._boot: dict[int, int] = {}

    def start(self, screens: int, boot_count: int | None, cap: int) -> int:
        """The quality to ask first for this picture, never above ``cap``. ``boot_count`` is the newest one read from the
        console (None: none yet); a changed one tries one step higher, as every ``RETRY_EVERY``th picture does."""
        count = self._pictures.get(screens, 0) + 1
        self._pictures[screens] = count
        restarted = boot_count is not None and self._boot.get(screens, boot_count) != boot_count
        if boot_count is not None:
            self._boot[screens] = boot_count
        fitted = self._fitted.get(screens, self._best_quality)
        if restarted or count % RETRY_EVERY == 0:
            fitted += 1
        return min(fitted, cap, self._best_quality)

    def fitted(self, screens: int, quality: int) -> None:
        """A shot at ``quality`` fitted with no TOO_BIG before it. A lower quality than the remembered one is the cap's
        choice (a joint step), and a first success under the best quality says nothing about the qualities above it."""
        best = self._fitted.get(screens)
        if best is not None:
            self._fitted[screens] = max(best, quality)
        elif quality == self._best_quality:
            self._fitted[screens] = quality

    def too_big(self, screens: int, quality: int) -> None:
        """A higher quality was refused as TOO_BIG; ``quality`` is what fitted after it (0 also when nothing did)."""
        self._fitted[screens] = quality
