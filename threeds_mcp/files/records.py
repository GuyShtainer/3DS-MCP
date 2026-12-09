"""What this server created in this run, kept in the run's transcript so a restart does not forget it.

Three kinds of line are written through ``console.run.record`` (the transcript is ``transcript.jsonl``
in the run folder, one JSON object per line):

* ``{"event": "own_file", "action": "created" | "removed", "path": <canonical>}``
* ``{"event": "own_shot", "action": "created" | "deleted", "stem": <stem>}``
* ``{"event": "own_probe", "action": "put" | "asked" | "removed", "path": <canonical>, "route": "stock" | "link"}`` (``removed`` and
  ``asked`` have no route): the fence of the probe folder (SDL-A2). ``put`` is written once ``put_new`` has seen the name absent
  and before it writes; ``asked`` (SDL-A5) before a ``record`` request is sent, for the ``rec-`` name the app will write (the entry's
  route reads ``"app"``); ``removed`` when the name is known not to be ours or is known gone. It is kept in its own dict, never in the own-file one, so
  ``rm``, ``put`` and the policy never see it; only ``delete_probe_own`` reads it.

The server reads them back with :func:`run_record_reader` (wiring): ``RunStore.records(event)``, which
returns only lines whose HMAC verifies and raises ``TranscriptBroken`` when the file cannot be trusted; then
NOTHING is ours (no own file, no own shot) and ``OwnRecords.problem`` says why. It never falls back to
parsing the file. :func:`read_transcript` (the lane-F parser, kept only for its own tests: nothing defaults to it) parses the file
itself and never raises (F5): it reads the tail of the file (at most ``MAX_TRANSCRIPT_BYTES``) in a worker
thread, decodes each line with ``errors="replace"``, skips a line that is too long or does not parse (deep
nesting included) and counts the skipped lines. A recorded file path counts only when it is already in its
canonical spelling (F6); anything else is ignored and counted in ``OwnRecords.rejected``.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

import anyio.to_thread

from threeds_mcp.files.asklog import AskEntry, AskLog, rec_fields
from threeds_mcp.files.paths import PathError, canonical, key
from threeds_mcp.server.facade import RunFacade

LOG = logging.getLogger(__name__)
TRANSCRIPT = "transcript.jsonl"
MAX_TRANSCRIPT_BYTES = 8 << 20  # only the tail is read; an older "created" line that falls off means "not ours" (fails closed)
MAX_LINE_BYTES = 64 << 10

RecordReader = Callable[[str], Iterable[Mapping[str, Any]]]


class Entries(list):
    """The parsed entries, plus how many lines were skipped (too long, torn, unparsable, or cut off the head)
    and, for the verified reader, why the transcript could not be trusted (``broken``)."""

    skipped: int = 0
    truncated: bool = False
    broken: str = ""


def run_record_reader(run: RunFacade) -> RecordReader:
    """A reader over ``run.records`` (verified lines of the open run, in ``_seq`` order).

    ``TranscriptBroken`` gives NO entries and the reason in ``.broken``: nothing is ours. Blocking (the store
    re-reads its file): ``OwnRecords.refresh`` calls it in a worker thread."""
    from threeds_mcp.run import TranscriptBroken  # noqa: PLC0415 - deferred: the run package imports the server package

    def read(folder: str) -> Entries:
        entries = Entries()
        try:
            lines = [*run.records("own_file"), *run.records("own_shot"), *run.records("own_probe")]
        except TranscriptBroken as exc:
            entries.broken = f"the run's transcript cannot be trusted ({exc}); nothing counts as created by this server"
            return entries
        entries.extend(sorted(lines, key=lambda line: int(line.get("_seq", 0))))
        return entries

    read.verified = True  # type: ignore[attr-defined]  # OwnRecords re-reads a verified reader on every refresh
    return read


def read_transcript(folder: str, *, max_bytes: int = MAX_TRANSCRIPT_BYTES, max_line: int = MAX_LINE_BYTES) -> Entries:
    """Read ``<folder>/transcript.jsonl``; a missing folder or file = no records. Never raises.

    Blocking: call it in a worker thread. Lines that cannot be used are skipped and counted in ``.skipped``.
    """
    entries = Entries()
    try:
        with (Path(folder) / TRANSCRIPT).open("rb") as handle:
            start = max(0, handle.seek(0, os.SEEK_END) - max_bytes)
            handle.seek(start)
            blob = handle.read(max_bytes)
    except (OSError, ValueError):
        return entries
    lines = blob.split(b"\n")
    if start > 0:
        lines = lines[1:]  # the first line is cut in the middle (or cannot be told from one)
        entries.skipped += 1
        entries.truncated = True
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if len(line) > max_line or not line.startswith(b"{"):
            entries.skipped += 1
            continue
        if b'"own_' not in line:
            continue  # a well-formed line of some other event: not ours, not an error
        try:
            entry = json.loads(line.decode("utf-8", errors="replace"))
        except (ValueError, RecursionError):
            entries.skipped += 1
            continue
        if isinstance(entry, dict):
            entries.append(entry)
        else:
            entries.skipped += 1
    return entries


class OwnRecords:
    """The set of own files (by case-folded path) and own shot stems of the current run."""

    def __init__(self, run: RunFacade, reader: RecordReader) -> None:
        if not callable(reader):
            raise TypeError("OwnRecords needs a record reader (the run store's verified one); there is no default")
        self._run, self._reader = run, reader
        self._lock = threading.RLock()  # a put records from its worker thread
        self._folder: str | None = "\0unset"
        self._files: dict[str, str] = {}  # key -> canonical spelling
        self._stems: set[str] = set()
        self._probes: dict[str, tuple[str, str]] = {}  # key -> (canonical spelling, route); apart from ``_files`` on purpose
        self.skipped = 0  # transcript lines the reader could not use (for n3ds_status)
        self.rejected = 0  # own_file records whose path was not canonical
        self.problem = ""  # why the transcript could not be trusted (then nothing is ours)
        self._reread = bool(getattr(reader, "verified", False))  # verify the file on every refresh, not once per run
        self.asks = AskLog(self._runs_root)  # the ask log across server sessions (SDL-N9), beside the run folders

    def _runs_root(self) -> Path | None:
        root = getattr(self._run, "runs_root", None)
        if root is not None:
            return Path(root)
        folder = self._current_folder()
        return Path(folder).parent if folder else None

    def _run_name(self) -> str:
        folder = self._current_folder()
        return Path(folder).name if folder else ""

    def _current_folder(self) -> str | None:
        info = self._run.current()
        return info.folder if info else None

    async def refresh(self) -> None:
        """Rebuild from the transcript in a worker thread when the run (folder) changed since the last call."""
        folder = self._current_folder()
        if folder == self._folder and not self._reread:
            return
        entries = await anyio.to_thread.run_sync(self._reader, folder) if folder is not None else []
        self._rebuild(folder, entries)

    def _sync(self) -> None:
        """Fallback for a sync caller that did not ``refresh()`` first: reads inline (once per run folder)."""
        folder = self._current_folder()
        if folder == self._folder:
            return
        self._rebuild(folder, self._reader(folder) if folder is not None else [])

    def _rebuild(self, folder: str | None, entries: Iterable[Mapping[str, Any]]) -> None:
        with self._lock:
            self._folder, self._files, self._stems, self._probes = folder, {}, set(), {}
            self.skipped, self.rejected = getattr(entries, "skipped", 0), 0
            self.problem = getattr(entries, "broken", "")
            for entry in entries:
                self._apply(entry)

    def _apply(self, entry: Mapping[str, Any]) -> None:
        event, action = entry.get("event"), entry.get("action")
        if event == "own_file" and isinstance(entry.get("path"), str):
            path = entry["path"]
            try:
                if canonical(path) != path:
                    raise PathError("not in canonical spelling")
            except PathError:
                self.rejected += 1
                return
            if action == "created":
                self._files[key(path)] = path
            elif action == "removed":
                self._files.pop(key(path), None)
        elif event == "own_probe" and isinstance(entry.get("path"), str):
            self._apply_probe(entry, action)
        elif event == "own_shot" and isinstance(entry.get("stem"), str):
            if action == "created":
                self._stems.add(entry["stem"])
            elif action == "deleted":
                self._stems.discard(entry["stem"])

    def _apply_probe(self, entry: Mapping[str, Any], action: Any) -> None:
        path = entry["path"]
        try:
            if canonical(path) != path:
                raise PathError("not in canonical spelling")
        except PathError:
            self.rejected += 1
            return
        route = entry.get("route")
        if action == "put" and route in ("stock", "link"):
            self._probes[key(path)] = (path, route)
        elif action == "asked":
            self._probes[key(path)] = (path, "app")  # the app writes it, in place: no ``.tmp``, no ``put``
        elif action == "removed":
            self._probes.pop(key(path), None)

    def _write(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._sync()
            self._apply(entry)
            try:
                self._run.record(entry)
            except Exception:
                self._folder = "\0unset"  # the line may not be on disk: the next call rebuilds from what is
                raise

    def is_own_file(self, canon: str) -> bool:
        """True when this run created ``canon``."""
        with self._lock:
            self._sync()
            return key(canon) in self._files

    def spelling(self, canon: str) -> str | None:
        """The spelling this run recorded for own file ``canon`` (any case), or None when it is not ours."""
        with self._lock:
            self._sync()
            return self._files.get(key(canon))

    def probe_entry(self, canon: str) -> dict[str, str] | None:
        """``{"path", "route"}`` of a probe-folder name this run put (route ``stock`` or ``link``) or asked the app to write (route
        ``app``) and has not marked removed, else None.

        Not an own file: ``spelling``, ``is_own_file`` and the policy never see it."""
        with self._lock:
            self._sync()
            found = self._probes.get(key(canon))
            return None if found is None else {"path": found[0], "route": found[1]}

    def ask_open(self, canon: str) -> tuple[AskEntry | None, str]:
        """(entry, "") when the ask log has an OPEN entry for exactly this ``rec-`` path (any server session), else (None, why).

        A damaged log gives (None, why): never an open answer."""
        found = rec_fields(canon)
        if found is None:
            return None, f"{canon} is not a rec- path"
        return self.asks.find_open(found)

    def stems(self) -> set[str]:
        """The screenshot stems this run created and has not deleted."""
        with self._lock:
            self._sync()
            return set(self._stems)

    def file_created(self, canon: str) -> None:
        """Record that this run created ``canon``."""
        self._write({"event": "own_file", "action": "created", "path": canon})

    def file_removed(self, canon: str) -> None:
        """Record that this run deleted its own ``canon``."""
        self._write({"event": "own_file", "action": "removed", "path": canon})

    def shot_created(self, stem: str) -> None:
        """Record a screenshot stem this run created."""
        self._write({"event": "own_shot", "action": "created", "stem": stem})

    def shot_deleted(self, stem: str) -> None:
        """Record that this run deleted the files of its own ``stem``."""
        self._write({"event": "own_shot", "action": "deleted", "stem": stem})

    def probe_put(self, canon: str, route: str) -> None:
        """Record that this run is about to create the probe-folder name ``canon`` over ``route`` ("stock" or "link").

        Call it only after a stat showed the name absent. Raises when the line cannot be written."""
        if route not in ("stock", "link"):
            raise ValueError(f"unknown probe route {route!r}")
        self._write({"event": "own_probe", "action": "put", "path": canon, "route": route})

    def probe_asked(self, canon: str) -> None:
        """Record that this run is about to ask the app to write the probe-folder name ``canon`` (a ``rec-`` file).

        Call it before the request is sent. Raises when the line cannot be written."""
        self._write({"event": "own_probe", "action": "asked", "path": canon})
        if rec_fields(canon) is not None:
            self.asks.asked(canon, self._run_name())  # SDL-N9: the line that outlives this server session; raises when not written

    def probe_removed(self, canon: str) -> None:
        """Record that the probe-folder name ``canon`` is gone, or was never ours (a lost exclusive create)."""
        self._write({"event": "own_probe", "action": "removed", "path": canon})
        if rec_fields(canon) is not None:
            self.asks.removed(canon, self._run_name())  # SDL-N9: closes the ask-log entry
