"""``results.json``: the machine-readable record of one run that ``n3ds_run_diff`` compares (KIT-PLAN §2.K8).

``n3ds_run_end`` writes it into the run folder after the transcript's end line. It is a summary for comparing two
builds, never evidence: a missing or unwritable file only makes the run incomparable, it never changes a verdict.
Counters come from the probe's frame histogram (ABI.md counters ``0x01C``, seven bins), so p50 and p99 are bin
edges and the file says so with ``"by_bin": true``. Fields K9a's helper v2 adds are read only when present.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from threeds_mcp import __version__

SCHEMA = 1
RESULTS_NAME = "results.json"
TICKS_PER_S = 268_111_856  # the 3DS system tick rate (ABI.md "Choice")
# Upper edge of each histogram bin in microseconds; the last bin has no edge, so its lower edge stands for it.
BIN_EDGES_US = (15_000, 17_500, 20_000, 25_000, 33_500, 50_000, 50_000)


@dataclass(frozen=True)
class ResultsContext:
    """What the server knows at run end that the transcript does not carry.

    ``counters`` is a parsed ``appprobe.abi.Counters`` (or None without a probe). ``log_errors`` is the probe log's
    error-line count, ``elapsed_s`` the time the counters cover (for the span busy share). ``steps`` are
    ``{name, verdict, tags}``; ``tags`` are the run's ``Tag`` values.
    """

    build_id: str = ""
    route: str = ""
    tags: tuple[str, ...] = ()
    steps: tuple[Mapping[str, Any], ...] = ()
    counters: Any = None
    elapsed_s: float | None = None
    log_errors: int | None = None
    extras: Mapping[str, Any] = field(default_factory=dict)


class ResultsError(ValueError):
    """``results.json`` is missing, unreadable or of another schema."""


def percentile_by_bin(hist: tuple[int, ...] | list[int], pct: float) -> int | None:
    """The upper edge (us) of the bin holding the ``pct`` percentile, or None for an empty histogram."""
    total = sum(hist)
    if total <= 0:
        return None
    need = total * pct / 100.0
    seen = 0
    for edge, count in zip(BIN_EDGES_US, hist, strict=False):
        seen += count
        if seen >= need and count:
            return edge
    return BIN_EDGES_US[-1]


def counters_block(ctx: ResultsContext) -> dict[str, Any]:
    """The ``counters`` object: frame times by bin edge, span busy shares, and K9a's fields when the probe has them."""
    block: dict[str, Any] = {
        "frame_p50_us": None, "frame_p99_us": None, "frame_max_us": None, "spans": {},
        "mem_free": None, "log_errors": ctx.log_errors, "by_bin": True,
    }  # fmt: skip
    probe = ctx.counters
    if probe is None:
        return block
    block["frame_p50_us"] = percentile_by_bin(tuple(probe.hist), 50.0)
    block["frame_p99_us"] = percentile_by_bin(tuple(probe.hist), 99.0)
    block["frame_max_us"] = int(probe.frame_us_max) if probe.frame_us_max else None
    if ctx.elapsed_s and ctx.elapsed_s > 0:
        block["spans"] = {
            span.name: round(span.busy_ticks / TICKS_PER_S / ctx.elapsed_s, 6) for span in probe.spans
        }
    mem = getattr(probe, "mem_free", None)  # K9a v2: absent on a v1 probe
    if mem is not None:
        block["mem_free"] = list(mem) if isinstance(mem, (tuple, list)) else mem
    return block


def shots_block(folder: Path) -> list[dict[str, str]]:
    """The run folder's PNG shots, by name, each with its SHA-256."""
    out = []
    for path in sorted(folder.glob("*.png")):
        if path.name.startswith("diff-"):
            continue  # the diff tool's own side-by-side pictures
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
        out.append({"name": path.stem, "path": path.name, "sha256": digest})
    return out


def build_results(folder: Path, ctx: ResultsContext) -> dict[str, Any]:
    """The ``results.json`` document for the run in ``folder``."""
    return {
        "schema": SCHEMA, "server_version": __version__, "build_id": ctx.build_id, "route": ctx.route,
        "tags": list(ctx.tags), "steps": [dict(s) for s in ctx.steps], "counters": counters_block(ctx),
        "shots": shots_block(folder),
    }  # fmt: skip


def write_results(folder: Path, ctx: ResultsContext) -> Path:
    """Write ``results.json`` into ``folder`` (temp file, then rename). Raises ``OSError`` when the disk refuses."""
    target = folder / RESULTS_NAME
    tmp = folder / (RESULTS_NAME + ".tmp")
    data = json.dumps(build_results(folder, ctx), indent=2, sort_keys=True) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, target)
    return target


def read_results(folder: Path) -> dict[str, Any]:
    """Read ``results.json`` from ``folder``; raise ``ResultsError`` when missing, broken or another schema."""
    try:
        doc = json.loads((folder / RESULTS_NAME).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ResultsError(f"{folder.name} has no {RESULTS_NAME}") from exc
    except (OSError, ValueError) as exc:
        raise ResultsError(f"{folder.name}: {RESULTS_NAME} is unreadable ({exc})") from exc
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        found = doc.get("schema") if isinstance(doc, dict) else None
        raise ResultsError(f"{folder.name}: {RESULTS_NAME} has schema {found!r}, this server reads {SCHEMA}")
    return doc
