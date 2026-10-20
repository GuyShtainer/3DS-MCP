"""Fake run folder: an in-memory transcript, implementing ``RunFacade``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from threeds_mcp.server.facade import RunInfo, Verdict


class FakeRun:
    """``entries`` is every transcript line, in order."""

    def __init__(self) -> None:
        self._current: RunInfo | None = None
        self.entries: list[dict[str, Any]] = []

    def current(self) -> RunInfo | None:
        return self._current

    def start(self, label: str) -> RunInfo:
        self._current = RunInfo(f"runs/fake-{label}", label, "2027-01-15T08:00:00Z")
        return self._current

    def end(self, verdict: Verdict) -> RunInfo:
        if self._current is None:
            raise RuntimeError("no run is open")
        finished = RunInfo(self._current.folder, self._current.label, self._current.started_utc, verdict)
        self._current = None
        return finished

    def record(self, entry: Mapping[str, Any]) -> None:
        self.entries.append(dict(entry))

    def records(self, event: str) -> list[dict[str, Any]]:
        """Like ``RunStore.records``: the recorded lines whose ``event`` matches (the fake trusts all of them)."""
        return [dict(entry) for entry in self.entries if entry.get("event") == event]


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
