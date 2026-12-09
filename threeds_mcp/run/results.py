"""``results.json``: the machine-readable record of one run that ``n3ds_run_diff`` compares (KIT-PLAN §2.K8).

``n3ds_run_end`` writes it into the run folder after the transcript's end line. It is a summary for comparing two
builds, never evidence: a missing or unwritable file only makes the run incomparable, it never changes a verdict.
Counters come from the probe's frame histogram (ABI.md counters ``0x01C``, seven bins), so p50 and p99 are bin
edges and the file says so with ``"by_bin": true``. Fields K9a's helper v2 adds are read only when present.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from threeds_mcp import __version__
from threeds_mcp.run.evidence import _SAFE
from threeds_mcp.screens.image import MAX_PNG_BYTES

SCHEMA = 1
RESULTS_NAME = "results.json"
TICKS_PER_S = 268_111_856  # the 3DS system tick rate (ABI.md "Choice")
# Upper edge of each histogram bin in microseconds; the last bin has no edge, so its lower edge stands for it.
BIN_EDGES_US = (15_000, 17_500, 20_000, 25_000, 33_500, 50_000, 50_000)
# Bounds a ``results.json`` must keep before it is read as a comparison (B3): it is a file, so it is not trusted.
MAX_RESULTS_BYTES = 1 << 20
MAX_STR = 128
MAX_SHOTS = 64
MAX_STEPS = 256
MAX_TAGS = 64
MAX_SPANS = 64
MAX_REGIONS = 8
_SHOT_FILE = re.compile(r"shot-.*-(\d+)_([A-Za-z0-9_]+)\Z")


@dataclass(frozen=True)
class ResultsContext:
    """What the server knows at run end that the transcript does not carry.

    ``counters`` is a parsed ``appprobe.abi.Counters`` (or None without a probe): the END read. The histogram and the
    span ``busy_ticks`` count from the app's start, so a provider that read the counters at the run's start too hands
    that read over as ``counters_start``; the file then holds the end-minus-start difference (S6). ``frame_max_us`` is
    written only when the start read was made with ``reset_max=True`` (``start_reset_max``) and the end read's
    ``max_epoch`` is the start's plus one (no other reset in between); otherwise null. ``elapsed_s`` is the time
    between the two reads (for the span busy share). ``log_errors`` is the probe log's error-line count. ``steps`` are
    ``{name, verdict, tags}``; ``tags`` are the run's ``Tag`` values.
    """

    build_id: str = ""
    route: str = ""
    tags: tuple[str, ...] = ()
    steps: tuple[Mapping[str, Any], ...] = ()
    counters: Any = None
    counters_start: Any = None
    start_reset_max: bool = False
    elapsed_s: float | None = None
    log_errors: int | None = None
    extras: Mapping[str, Any] = field(default_factory=dict)
    emulator_start: Mapping[str, Any] | None = None  # EMU-STATES: how an emulator run began (a saved state, or a walk from boot); written for route "emulator" only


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
    start = ctx.counters_start
    hist = tuple(probe.hist)
    busy = {span.name: span.busy_ticks for span in probe.spans}
    if start is not None:
        hist = tuple(max(0, e - b) for e, b in zip(hist, tuple(start.hist), strict=False))
        before = {span.name: span.busy_ticks for span in start.spans}
        busy = {name: max(0, ticks - before.get(name, 0)) for name, ticks in busy.items()}
    block["frame_p50_us"] = percentile_by_bin(hist, 50.0)
    block["frame_p99_us"] = percentile_by_bin(hist, 99.0)
    if start is None:
        block["frame_max_us"] = int(probe.frame_us_max) if probe.frame_us_max else None
    elif ctx.start_reset_max and probe.max_epoch == start.max_epoch + 1 and probe.frame_us_max:
        block["frame_max_us"] = int(probe.frame_us_max)
    if ctx.elapsed_s and ctx.elapsed_s > 0:
        block["spans"] = {name: round(ticks / TICKS_PER_S / ctx.elapsed_s, 6) for name, ticks in busy.items()}
    mem = getattr(probe, "mem_free", None)  # K9a v2: absent on a v1 probe
    if mem is not None:
        block["mem_free"] = list(mem) if isinstance(mem, (tuple, list)) else mem
    return block


def read_regular(path: Path, cap: int) -> bytes:
    """Read ``path`` only when it is a regular file of at most ``cap`` bytes, never through a symbolic or hard link and never blocking on a FIFO (``OSError`` otherwise)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"{path.name} is not a regular file")
        if info.st_nlink > 1:
            raise OSError(f"{path.name} has more than one hard link")
        if info.st_size > cap:
            raise OSError(f"{path.name} is larger than {cap} bytes")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(cap + 1)
    finally:
        os.close(fd)
    if len(data) > cap:
        raise OSError(f"{path.name} is larger than {cap} bytes")
    return data


def _plain(name: str) -> str:
    """``name`` cut to one plain file-name part (letters, digits, ``._-``; starts with a letter or digit)."""
    clean = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:MAX_STR]
    return clean if clean and clean[0].isalnum() else ("f" + clean)[:MAX_STR]


def shots_block(folder: Path) -> list[dict[str, str]]:
    """The run folder's PNG shots, each with its SHA-256 and a name that is the same in two runs of one script (B1).

    The screen service names a file ``shot-<stamp>-<counter>_<key>.png``: the stamp and the server-wide counter differ
    between runs, so the name here is ``<key>-<n>``, ``n`` being the shot's 1-based place among that key's shots in the
    run (by the counter's number, which can pass 999). A contact sheet ``sheet-<stamp>.png`` becomes ``sheet-<n>`` by its
    stamp. Any other PNG keeps its (sanitised) stem. ``path`` stays the real file name. Links, non-regular files, files
    over ``MAX_PNG_BYTES`` and names that are not one plain part are left out.
    """
    keyed: dict[str, list[tuple[int, str]]] = {}
    sheets: list[str] = []
    others: list[str] = []
    for path in sorted(folder.glob("*.png")):
        file = path.name
        if len(file) > MAX_STR or not _SAFE.match(file):
            continue
        match = _SHOT_FILE.fullmatch(path.stem)
        if match:
            keyed.setdefault(match.group(2), []).append((int(match.group(1)), file))
        elif path.stem.startswith("sheet-"):
            sheets.append(file)
        else:
            others.append(file)
    named: list[tuple[str, str]] = []
    for key in sorted(keyed):
        for n, (_, file) in enumerate(sorted(keyed[key]), start=1):
            named.append((f"{_plain(key)}-{n}", file))
    named += [(f"sheet-{n}", file) for n, file in enumerate(sorted(sheets), start=1)]
    named += [(_plain(file[:-4]), file) for file in others]
    out: list[dict[str, str]] = []
    used: set[str] = set()
    for name, file in named:
        if len(out) >= MAX_SHOTS:
            break
        try:
            digest = hashlib.sha256(read_regular(folder / file, MAX_PNG_BYTES)).hexdigest()
        except OSError:
            continue
        while name in used:
            name = (name + "x")[:MAX_STR]
        used.add(name)
        out.append({"name": name, "path": file, "sha256": digest})
    return out


def build_results(folder: Path, ctx: ResultsContext, verdict: str | None = None) -> dict[str, Any]:
    """The ``results.json`` document for the run in ``folder``. ``verdict`` is the run end's own verdict (N4)."""
    doc = {
        "schema": SCHEMA, "server_version": __version__, "build_id": ctx.build_id, "route": ctx.route,
        "tags": list(ctx.tags), "steps": [dict(s) for s in ctx.steps], "counters": counters_block(ctx),
        "shots": shots_block(folder),
    }  # fmt: skip
    if ctx.emulator_start is not None and ctx.route == "emulator":
        doc["emulator_start"] = dict(ctx.emulator_start)
    if verdict is not None:
        doc["verdict"] = verdict
    return doc


def write_results(folder: Path, ctx: ResultsContext, verdict: str | None = None) -> Path:
    """Write ``results.json`` into ``folder`` (temp file, then rename). Raises ``OSError`` when the disk refuses, ``ResultsError`` when the document is out of bounds."""
    target = folder / RESULTS_NAME
    tmp = folder / (RESULTS_NAME + ".tmp")
    doc = build_results(folder, ctx, verdict)
    check_shape(folder, doc)  # a run never writes a file the diff then refuses
    data = json.dumps(doc, indent=2, sort_keys=True, allow_nan=False) + "\n"
    try:
        tmp.unlink(missing_ok=True)  # a stale one from a crashed run end; O_EXCL below refuses to follow or reuse one
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    dir_fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return target


# ---------------------------------------------------------------- the read side: shape and size checks (B3)
def _bad(folder: Path, why: str) -> ResultsError:
    return ResultsError(f"{folder.name}: {RESULTS_NAME} {why}")


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _check_str(folder: Path, value: Any, what: str, *, plain: bool = False) -> None:
    if not isinstance(value, str) or len(value) > MAX_STR or (plain and not _SAFE.match(value)):
        raise _bad(folder, f"has {what} that is not {'a plain name' if plain else 'a short string'}")


def _check_counters(folder: Path, counters: Any) -> None:
    if not isinstance(counters, dict):
        raise _bad(folder, "has counters that are not an object")
    for key in ("frame_p50_us", "frame_p99_us", "frame_max_us", "log_errors"):
        if counters.get(key) is not None and not _is_number(counters[key]):
            raise _bad(folder, f"has {key} that is not a finite number")
    mem = counters.get("mem_free")
    if isinstance(mem, list):
        if len(mem) > MAX_REGIONS or not all(item is None or _is_number(item) for item in mem):
            raise _bad(folder, "has mem_free that is not a short list of numbers")
    elif mem is not None and not _is_number(mem):
        raise _bad(folder, "has mem_free that is not a number or a list")
    spans = counters.get("spans", {})
    if not isinstance(spans, dict) or len(spans) > MAX_SPANS:
        raise _bad(folder, "has spans that are not a short object")
    for name, share in spans.items():
        _check_str(folder, name, "a span name")
        if not _is_number(share):
            raise _bad(folder, "has a span share that is not a finite number")


def check_shape(folder: Path, doc: dict[str, Any]) -> None:
    """Raise ``ResultsError`` unless ``doc`` has the shape and sizes ``write_results`` produces (strings, lists, numbers)."""
    for key in ("build_id", "route", "verdict", "server_version"):
        if key in doc:
            _check_str(folder, doc[key], key)
    tags = doc.get("tags", [])
    if not isinstance(tags, list) or len(tags) > MAX_TAGS:
        raise _bad(folder, "has tags that are not a short list")
    for tag in tags:
        _check_str(folder, tag, "a tag")
    steps = doc.get("steps", [])
    if not isinstance(steps, list) or len(steps) > MAX_STEPS:
        raise _bad(folder, "has steps that are not a short list")
    for step in steps:
        if not isinstance(step, dict):
            raise _bad(folder, "has a step that is not an object")
        _check_str(folder, step.get("name"), "a step name")
        _check_str(folder, step.get("verdict"), "a step verdict")
        step_tags = step.get("tags", [])
        if not isinstance(step_tags, list) or len(step_tags) > MAX_TAGS:
            raise _bad(folder, "has step tags that are not a short list")
        for tag in step_tags:
            _check_str(folder, tag, "a step tag")
    shots = doc.get("shots", [])
    if not isinstance(shots, list) or len(shots) > MAX_SHOTS:
        raise _bad(folder, "has shots that are not a short list")
    for shot in shots:
        if not isinstance(shot, dict):
            raise _bad(folder, "has a shot that is not an object")
        _check_str(folder, shot.get("name"), "a shot name", plain=True)
        _check_str(folder, shot.get("path"), "a shot path", plain=True)
        _check_str(folder, shot.get("sha256"), "a shot hash")
    _check_counters(folder, doc.get("counters", {}))


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def read_results(folder: Path) -> dict[str, Any]:
    """Read ``results.json`` from ``folder``; raise ``ResultsError`` when missing, broken, too big, mis-shaped or another schema."""
    try:
        raw = read_regular(folder / RESULTS_NAME, MAX_RESULTS_BYTES)
        doc = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
    except FileNotFoundError as exc:
        raise ResultsError(f"{folder.name} has no {RESULTS_NAME}") from exc
    except (OSError, ValueError, RecursionError) as exc:
        raise ResultsError(f"{folder.name}: {RESULTS_NAME} is unreadable ({str(exc)[:100]})") from exc
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        found = doc.get("schema") if isinstance(doc, dict) else None
        raise ResultsError(f"{folder.name}: {RESULTS_NAME} has schema {str(found)[:40]!r}, this server reads {SCHEMA}")
    check_shape(folder, doc)
    return doc
