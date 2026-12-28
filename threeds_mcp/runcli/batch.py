"""The private batch index and the K8 comparison for ``3ds-mcp run`` (B4 plan sections 2.7 and 2.8).

One index per batch sits at ``<runs root>/_batches/<batch id>/batch.json`` (mode 0600). It holds the private run folder
names, so it is never printed whole and never goes through the report scrubber. The folder name starts with ``_`` so
``run.diff.run_folder`` refuses it as a run. A batch id is ``<UTC stamp>-<mode>``; ids sort by time.

``compare`` pairs recipes only by the same ``app/name`` key and the same recipe sha256, never by position, then lets K8's
``diff_runs`` judge each pair. In emulator mode the result goes through ``sort_diff`` with the stored skipped step ids, so
timing is "not judged". A diff never changes a verdict: this module only reports.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from threeds_mcp.recipes.emu_tool import sort_diff
from threeds_mcp.run.diff import diff_runs
from threeds_mcp.runcli.codes import Outcome, Verdict

MODES = ("hardware", "emulator", "report")
BATCHES_DIR = "_batches"
INDEX_NAME = "batch.json"
_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-(?:hardware|emulator|report)")
_MAX_INDEX_BYTES = 4 << 20


class BatchError(ValueError):
    """A batch id, mode or pairing the index cannot use (the message is safe to print)."""


def _pair_mode(mode: str) -> str:
    """The mode a batch is compared in: a ``report`` batch holds console runs, so it pairs with ``hardware``."""
    return "hardware" if mode == "report" else mode


def _check_id(batch_id: str) -> str:
    if not isinstance(batch_id, str) or not _ID.fullmatch(batch_id):
        raise BatchError(f"unknown batch {str(batch_id)[:40]!r}")
    return batch_id


class BatchIndex:
    """The batch indexes under one runs root."""

    def __init__(self, runs_root: Path) -> None:
        self._dir = runs_root / BATCHES_DIR

    @staticmethod
    def new_id(mode: str, now: datetime) -> str:
        """``<UTC stamp>-<mode>`` for a batch started at ``now`` (a timezone-aware time)."""
        if mode not in MODES:
            raise BatchError(f"unknown mode {mode!r}")
        if now.tzinfo is None:
            raise BatchError("the batch time needs a timezone")
        return f"{now.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')}-{mode}"

    def write(
        self,
        batch_id: str,
        mode: str,
        outcomes: Sequence[Outcome],
        *,
        exit_code: int,
        recipe_sha: Mapping[str, str],
        catalog_kind: str = "",
        build_id: str = "",
        baseline: str = "",
    ) -> Path:
        """Write the index (0600, never over an existing one) and return its path. ``recipe_sha`` maps a key to its sha256."""
        _check_id(batch_id)
        if not batch_id.endswith(f"-{mode}"):
            raise BatchError("the batch id does not match its mode")
        doc = {
            "batch_id": batch_id, "mode": mode, "exit_code": exit_code, "catalog_kind": catalog_kind,
            "build_id": build_id, "baseline": baseline,
            "recipes": [
                {"key": o.key, "sha256": recipe_sha.get(o.key, ""), "source": o.source, "run": o.run_private,
                 "verdict": o.verdict.value, "reason": o.reason, "skipped": list(o.skipped), "unaccepted": o.unaccepted}
                for o in outcomes
            ],
        }  # fmt: skip
        folder = self._dir / batch_id
        self._dir.mkdir(mode=0o700, exist_ok=True)
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise BatchError(f"batch {batch_id} already has an index") from exc
        path = folder / INDEX_NAME
        self._store(path, doc)
        return path

    def rewrite(self, batch_id: str, exit_code: int) -> None:
        """Set the stored ``exit_code`` of an index already written (m-d: the final code can change after the index)."""
        path = self._dir / _check_id(batch_id) / INDEX_NAME
        doc = self.read(batch_id)
        doc["exit_code"] = exit_code
        tmp = path.with_name(INDEX_NAME + ".tmp")
        tmp.unlink(missing_ok=True)
        self._store(tmp, doc)
        os.replace(tmp, path)

    @staticmethod
    def _store(path: Path, doc: Mapping[str, Any]) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, indent=1)

    def read(self, batch_id: str) -> dict[str, Any]:
        """The stored index of ``batch_id``; ``BatchError`` when the id is unsafe, unknown or the file is unusable."""
        path = self._dir / _check_id(batch_id) / INDEX_NAME
        try:
            if path.is_symlink() or path.stat().st_size > _MAX_INDEX_BYTES:
                raise BatchError(f"batch {batch_id} has no usable index")
            doc = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise BatchError(f"unknown batch {batch_id!r}") from exc
        except (OSError, ValueError) as exc:
            raise BatchError(f"batch {batch_id} has no usable index") from exc
        if not isinstance(doc, dict) or doc.get("batch_id") != batch_id or not isinstance(doc.get("recipes"), list):
            raise BatchError(f"batch {batch_id} has no usable index")
        return doc

    def ids(self) -> list[str]:
        """Every stored batch id, oldest first."""
        if not self._dir.is_dir():
            return []
        return sorted(p.name for p in self._dir.iterdir() if _ID.fullmatch(p.name) and (p / INDEX_NAME).is_file())


SKIPPED_KEY = "skipped_unreadable"  # set by find_baseline("last") on the returned copy: the batch ids it passed over


def find_baseline(index: BatchIndex, mode: str, current_id: str, wanted: str) -> dict[str, Any] | None:
    """The baseline batch for a run of ``mode`` with id ``current_id``, or ``None`` ("no baseline").

    ``wanted`` is ``"last"`` (the newest earlier batch of the same mode; a ``report`` run pairs with ``hardware``) or a
    batch id. A named batch of the other kind is refused: the emulator and the console are never diffed here.
    """
    if mode not in MODES:
        raise BatchError(f"unknown mode {mode!r}")
    if wanted == "last":
        skipped: list[str] = []
        for batch_id in reversed(index.ids()):
            if batch_id < current_id and _pair_mode(batch_id.split("-", 1)[1]) == _pair_mode(mode):
                try:
                    doc = index.read(batch_id)
                except BatchError:  # m-d: a half-written index is skipped; the run before it is the baseline
                    skipped.append(batch_id)  # m-j: and the baseline line says so
                    continue
                return {**doc, SKIPPED_KEY: skipped} if skipped else doc
        return None
    doc = index.read(wanted)
    if _pair_mode(str(doc.get("mode"))) != _pair_mode(mode):
        raise BatchError("an emulator batch and a hardware batch are not compared here: use n3ds_emu_vs_hw")
    return doc


def _occurrences(entries: Sequence[Mapping[str, Any]]) -> list[tuple[tuple[str, str, int], Mapping[str, Any]]]:
    """Each entry with ``(key, sha256, n)``, ``n`` counting the earlier entries of the same key and hash (m6: the same recipe
    run twice in one batch is two entries, paired first with first and second with second)."""
    seen: dict[tuple[str, str], int] = {}
    out = []
    for e in entries:
        pair = (e["key"], e.get("sha256", ""))
        out.append(((*pair, seen.get(pair, 0)), e))
        seen[pair] = seen.get(pair, 0) + 1
    return out


def _paired(entries: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str, int], Mapping[str, Any]]:
    """Entries that can be compared (a run folder, a sha256, not NOT_RUN), by ``(key, sha256, occurrence)``."""
    return {k: e for k, e in _occurrences(entries) if e.get("run") and e.get("sha256") and e.get("verdict") != Verdict.NOT_RUN.value}


def _why(entry: Mapping[str, Any]) -> str:
    if not entry.get("run") or entry.get("verdict") == Verdict.NOT_RUN.value:
        return "no run"
    return "no match with the same key and sha256" if entry.get("sha256") else "no recipe sha256"


def _count(data: Mapping[str, Any], emulator: bool) -> int:
    if emulator:
        diffs = data["differences"]
        return len(diffs["shots"]) + len(diffs["steps"]) + len(diffs["tags_added"]) + len(diffs["tags_removed"])
    tags = data.get("tags_changed") or {}
    return sum(len(data.get(k, [])) for k in ("verdicts_changed", "counters_past", "shots_past_noise")) + len(tags.get("added", [])) + len(tags.get("removed", []))


def compare(
    root: Path,
    base: Mapping[str, Any],
    this: Mapping[str, Any],
    *,
    frame_pct: float = 10.0,
    shot_noise: float | None = None,
    calibrated_noise: float | None = None,
) -> dict[str, Any]:
    """K8 over every pair of ``base`` and ``this`` (batch indexes read by ``BatchIndex.read``) whose runs sit under ``root``.

    Returns ``{"pairs": [...], "unpaired": [...], "differences": n}``. Each pair carries K8's data; in emulator mode it is
    ``sort_diff``'s (timing "not judged", skipped steps apart, from the stored ids of both runs). A pair K8 cannot compare
    is listed with ``incomparable`` and is not counted (``main`` prints how many). Raises ``BatchError`` for emulator against hardware.
    """
    if _pair_mode(str(base.get("mode"))) != _pair_mode(str(this.get("mode"))):
        raise BatchError("an emulator batch and a hardware batch are not compared here: use n3ds_emu_vs_hw")
    emulator = this.get("mode") == "emulator"
    base_map, this_map = _paired(base["recipes"]), _paired(this["recipes"])
    pairs: list[dict[str, Any]] = []
    total = 0
    for pair_key, mine in this_map.items():
        theirs = base_map.get(pair_key)
        if theirs is None:
            continue
        head = {"key": mine["key"], "n": pair_key[2], "run_base": theirs["run"], "run_this": mine["run"]}
        res = diff_runs(root, theirs["run"], mine["run"], frame_pct, shot_noise, calibrated_noise)
        if res.is_error:
            pairs.append({**head, "incomparable": res.text})
            continue
        if emulator:
            skipped = tuple(dict.fromkeys([*theirs.get("skipped", []), *mine.get("skipped", [])]))
            data = sort_diff(res.data, skipped)
        else:
            data = dict(res.data)
        count = _count(data, emulator)
        total += count
        pairs.append({**head, **data, "count": count})
    paired_keys = {k for k in this_map if k in base_map}
    unpaired = [
        {"key": e["key"], "side": side, "why": _why(e)}
        for side, batch in (("this", this), ("base", base))
        for k, e in _occurrences(batch["recipes"])
        if k not in paired_keys
    ]
    return {"pairs": pairs, "unpaired": unpaired, "differences": total}
