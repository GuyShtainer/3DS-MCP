"""Fake run folder: an in-memory transcript, implementing ``RunFacade``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from threeds_mcp.run import TranscriptBroken
from threeds_mcp.server.facade import RunInfo, Verdict


class FakeRun:
    """``entries`` is every transcript line, in order."""

    def __init__(self) -> None:
        self._current: RunInfo | None = None
        self.entries: list[dict[str, Any]] = []
        self.latches: list[str] = []
        self.pending = ""
        self.broken = ""  # set a reason to make ``records`` behave like a store whose transcript cannot be trusted

    def current(self) -> RunInfo | None:
        return self._current

    def start(self, label: str, *, owner: str = "", gid: str | None = None) -> RunInfo:
        self._current = RunInfo(f"runs/fake-{label}", label, "2027-01-15T08:00:00Z")
        return self._current

    def end(self, verdict: Verdict, note: str = "", *, latched: str | None = None) -> RunInfo:
        if self._current is None:
            raise RuntimeError("no run is open")
        finished = RunInfo(self._current.folder, self._current.label, self._current.started_utc, verdict)
        self._current = None
        return finished

    def record(self, entry: Mapping[str, Any]) -> None:
        self.entries.append(dict(entry))

    def note_latch(self, reason: str) -> None:
        self.latches.append(reason)

    def unknown_pending(self) -> str:
        return self.pending

    def records(self, event: str) -> list[dict[str, Any]]:
        """Like ``RunStore.records``: the lines of the OPEN run whose ``event`` matches, each with its ``_seq``.

        No run open -> ``[]``; ``self.broken`` set -> ``TranscriptBroken`` (nothing is anyone's). Never invents a line.
        """
        if self._current is None:
            return []
        if self.broken:
            raise TranscriptBroken(self.broken)
        return [{**entry, "_seq": seq} for seq, entry in enumerate(self.entries, 1) if entry.get("event") == event]


def crash(store: object) -> None:
    """Simulate the death of the process that owns ``store``'s open run: the kernel drops its lock, nothing else.

    The marker, the folder and the transcript stay exactly as a crash leaves them.
    """
    import os

    fd = getattr(store, "_owner_fd", None)
    if fd is not None:
        os.close(fd)
        store._owner_fd = None  # type: ignore[attr-defined]
    sink = getattr(store, "_sink", None)
    if sink is not None:
        sink.close()
