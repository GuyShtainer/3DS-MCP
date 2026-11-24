"""``n3ds_run_diff``: what changed between two runs' ``results.json`` (KIT-PLAN §2.K8). LOCAL: it reads Mac files.

The picture difference works on the pixels ``screens/image.py`` decodes: both shots to grey, 4x4 block means, the share
of blocks whose mean differs by more than ``BLOCK_LEVELS``; a shot is flagged when that share is above
``shot_noise * NOISE_FACTOR``. Until HK1 measures a still screen's noise and stores it in the calibration the value is
``DEFAULT_SHOT_NOISE``, and the reply says so.

Everything read from the two runs is a file, so it is not trusted: a run folder must be a plain folder that sits
directly in the runs folder, ``results.json`` is shape-checked (``run.results.read_results``), shot files are opened
without following links and capped at ``MAX_PNG_BYTES``, and every picture is saved through ``run.evidence.evidence_path``
under a name built from sanitised keys. The CPU work runs off the event loop.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio.to_thread

from threeds_mcp.run.evidence import _SAFE, EvidenceRefused, evidence_path, write_evidence
from threeds_mcp.run.results import BIN_EDGES_US, MAX_STR, ResultsError, read_regular, read_results
from threeds_mcp.screens.image import MAX_PNG_BYTES, ImageError, Pixels, decode_png, encode_png
from threeds_mcp.server.results import Reason, ToolResult, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

DEFAULT_SHOT_NOISE = 0.01
NOISE_FACTOR = 3
BLOCK = 4
BLOCK_LEVELS = 8
FRAME_COUNTERS = ("frame_p50_us", "frame_p99_us", "frame_max_us")
REGIONS = ("application", "system", "base")  # K9a's order for ``mem_free``
BUILD_ID_SHOWN = 16  # characters of a build id in a reply (8 bytes); the full id stays in results.json


class DiffError(ValueError):
    """An argument the diff cannot use (``bad_argument``)."""


def run_folder(root: Path, run_id: str) -> Path:
    """The folder of run ``run_id`` (its folder name) under ``root``; ``DiffError`` for an unknown or unsafe id.

    Refused: a name that is not one plain part, longer than ``MAX_STR``, or starting with ``.`` or ``_``; a link; a
    folder that does not resolve to a direct child of ``root``.
    """
    name = str(run_id)
    if not name or len(name) > MAX_STR or name[0] in "._" or not _SAFE.match(name):
        raise DiffError(f"unknown run {str(run_id)[:40]!r}")
    folder = root / name
    try:
        if folder.is_symlink() or not folder.is_dir() or folder.resolve().parent != root.resolve():
            raise DiffError(f"unknown run {name!r}")
    except OSError as exc:
        raise DiffError(f"unknown run {name!r}") from exc
    return folder


# ---------------------------------------------------------------- pictures
def _grey_blocks(pixels: Pixels) -> list[list[int]]:
    """Mean grey of each BLOCK x BLOCK block (edges that do not fill a block are left out)."""
    width, rgb = pixels.width, pixels.rgb
    grey = [(299 * rgb[i] + 587 * rgb[i + 1] + 114 * rgb[i + 2]) // 1000 for i in range(0, len(rgb), 3)]
    rows = []
    for by in range(pixels.height // BLOCK):
        row = []
        for bx in range(width // BLOCK):
            total = 0
            for dy in range(BLOCK):
                start = (by * BLOCK + dy) * width + bx * BLOCK
                total += sum(grey[start : start + BLOCK])
            row.append(total // (BLOCK * BLOCK))
        rows.append(row)
    return rows


def block_difference(a: Pixels, b: Pixels) -> float:
    """The share (0..1) of 4x4 blocks whose grey mean differs by more than ``BLOCK_LEVELS``. Sizes must match."""
    if (a.width, a.height) != (b.width, b.height):
        raise ImageError("images differ in size")
    blocks_a, blocks_b = _grey_blocks(a), _grey_blocks(b)
    total = sum(len(row) for row in blocks_a)
    if total == 0:
        return 0.0
    moved = sum(1 for ra, rb in zip(blocks_a, blocks_b, strict=True) for x, y in zip(ra, rb, strict=True) if abs(x - y) > BLOCK_LEVELS)
    return moved / total


def side_by_side(a: Pixels, b: Pixels) -> Pixels:
    """``a`` left, a 2 px white gap, ``b`` right (the shorter one is padded with black below)."""
    height = max(a.height, b.height)
    gap = 2

    def row(pix: Pixels, y: int) -> bytes:
        if y < pix.height:
            return pix.rgb[y * pix.width * 3 : (y + 1) * pix.width * 3]
        return bytes(pix.width * 3)

    rows = [row(a, y) + b"\xff" * (gap * 3) + row(b, y) for y in range(height)]
    return Pixels(a.width + gap + b.width, height, b"".join(rows))


def _save_picture(dir_b: Path, run_a: str, name: str, a: Pixels, b: Pixels) -> tuple[str | None, str | None]:
    """Save the side-by-side picture of one shot; ``(path, None)`` or ``(None, why not)``. Never raises."""
    key = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:MAX_STR]
    try:
        target = evidence_path(dir_b, "diff", f"{run_a}--{key}.png")
        write_evidence(target, encode_png(side_by_side(a, b)))
    except (OSError, ImageError, EvidenceRefused) as exc:
        return None, f"picture not saved: {str(exc)[:100]}"
    return str(target), None


def _diff_shots(
    a: dict[str, Any], b: dict[str, Any], dirs: tuple[Path, Path], run_a: str, noise: float
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """``(past the noise, only in one run, saved pictures)``; shots are matched by their stable name."""
    flagged: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []
    saved: list[str] = []
    dir_a, dir_b = dirs
    by_a = {s["name"]: s for s in a.get("shots", [])}
    by_b = {s["name"]: s for s in b.get("shots", [])}
    for name in sorted(set(by_a) | set(by_b)):
        if name not in by_a or name not in by_b:
            unmatched.append({"name": name, "change": "only in run_b" if name in by_b else "only in run_a"})
            continue
        if by_a[name].get("sha256") == by_b[name].get("sha256"):
            continue
        try:
            pa = decode_png(read_regular(dir_a / by_a[name]["path"], MAX_PNG_BYTES))
            pb = decode_png(read_regular(dir_b / by_b[name]["path"], MAX_PNG_BYTES))
        except (OSError, ImageError) as exc:
            flagged.append({"name": name, "change": f"cannot compare: {str(exc)[:100]}"})
            continue
        entry: dict[str, Any]
        if (pa.width, pa.height) != (pb.width, pb.height):
            entry = {"name": name, "change": f"size {pa.width}x{pa.height} -> {pb.width}x{pb.height}"}
        else:
            share = block_difference(pa, pb)
            if share <= noise * NOISE_FACTOR:
                continue
            entry = {"name": name, "changed_block_share": round(share, 4)}
        path, note = _save_picture(dir_b, run_a, name, pa, pb)
        entry["picture"] = path
        if note:
            entry["note"] = note
        else:
            saved.append(str(path))
        flagged.append(entry)
    return flagged, unmatched, saved


# ---------------------------------------------------------------- numbers
def _past(a: float, b: float, pct: float) -> bool:
    """True when ``b`` differs from ``a`` by at least ``pct`` percent of ``a`` (no float division in the test itself).

    The test is exact for the integer frame counters; the span shares are floats rounded to six places, so there it
    holds to that rounding. ``log_errors`` does not use it: any rise is flagged, whatever ``frame_pct`` is.
    """
    if a == b:
        return False
    if a == 0:
        return True
    return abs(b - a) * 100 >= pct * abs(a)


def _flat(counters: dict[str, Any]) -> dict[str, Any]:
    """One key per compared value. ``mem_free`` is one key per region, so a change in the app's own region is not
    hidden by the system and base regions, which move with other processes (S7)."""
    out: dict[str, Any] = {k: counters.get(k) for k in (*FRAME_COUNTERS, "log_errors")}
    mem = counters.get("mem_free")
    if isinstance(mem, (list, tuple)):
        for i, value in enumerate(mem):
            out[f"mem_free:{REGIONS[i] if i < len(REGIONS) else i}"] = value
    else:
        out["mem_free"] = mem
    for name, share in (counters.get("spans") or {}).items():
        out[f"span:{name}"] = share
    return out


def _diff_counters(a: dict[str, Any], b: dict[str, Any], pct: float) -> tuple[list[dict[str, Any]], list[str]]:
    past: list[dict[str, Any]] = []
    missing: list[str] = []
    flat_a, flat_b = _flat(a), _flat(b)
    for key in sorted(set(flat_a) | set(flat_b)):
        va, vb = flat_a.get(key), flat_b.get(key)
        if va is None and vb is None:
            continue
        if va is None or vb is None:
            missing.append(key)
            continue
        if key == "log_errors":
            if vb > va:
                past.append({"counter": key, "a": va, "b": vb})
        elif _past(va, vb, pct):
            past.append({"counter": key, "a": va, "b": vb, "change_pct": None if va == 0 else round((vb - va) * 100 / va, 2)})
    return past, missing


def _diff_steps(a: dict[str, Any], b: dict[str, Any]) -> list[dict[str, Any]]:
    """Step verdicts that differ, plus the run's own verdict as the step ``(run)`` when both files carry one (N4)."""
    by_a = {s["name"]: s["verdict"] for s in a.get("steps", [])}
    by_b = {s["name"]: s["verdict"] for s in b.get("steps", [])}
    if "verdict" in a and "verdict" in b:
        by_a["(run)"], by_b["(run)"] = a["verdict"], b["verdict"]
    return [{"step": name, "a": by_a.get(name), "b": by_b.get(name)} for name in sorted(set(by_a) | set(by_b)) if by_a.get(name) != by_b.get(name)]


def _diff_tags(a: dict[str, Any], b: dict[str, Any]) -> dict[str, list[str]]:
    ta, tb = set(a.get("tags", [])), set(b.get("tags", []))
    for step in a.get("steps", []):
        ta |= {f"{step['name']}: {t}" for t in step.get("tags", [])}
    for step in b.get("steps", []):
        tb |= {f"{step['name']}: {t}" for t in step.get("tags", [])}
    return {"added": sorted(tb - ta), "removed": sorted(ta - tb)}


def diff_runs(root: Path, run_a: str, run_b: str, frame_pct: float, shot_noise: float | None, calibrated_noise: float | None) -> ToolResult:
    """Compare two runs under ``root``. ``calibrated_noise`` is the calibration's measured value (None until HK1).

    Any exception that gets past the checks is returned as FAILED ``internal``: nothing escapes to the SDK.
    """
    try:
        return _diff_runs(root, run_a, run_b, frame_pct, shot_noise, calibrated_noise)
    except Exception as exc:  # noqa: BLE001 - a LOCAL tool is not wrapped by the registry, so this is the last net
        return failed(Reason.INTERNAL, f"run diff failed: {type(exc).__name__}: {str(exc)[:100]}")


def _short(build: Any) -> str:
    return str(build)[:BUILD_ID_SHOWN]


def _at_least_50ms(res_a: dict[str, Any], res_b: dict[str, Any]) -> list[str]:
    """The frame percentiles that fall in the open last bin (50 ms or more) in either run."""
    found = []
    for key, label in (("frame_p50_us", "p50"), ("frame_p99_us", "p99")):
        if any((res.get("counters") or {}).get(key) == BIN_EDGES_US[-1] for res in (res_a, res_b)):
            found.append(label)
    return found


def _diff_runs(root: Path, run_a: str, run_b: str, frame_pct: float, shot_noise: float | None, calibrated_noise: float | None) -> ToolResult:
    if isinstance(frame_pct, bool) or not isinstance(frame_pct, (int, float)) or not 0 < frame_pct <= 1000:
        return refused(Reason.BAD_ARGUMENT, "frame_pct must be a number above 0 and at most 1000")
    if shot_noise is not None and (isinstance(shot_noise, bool) or not isinstance(shot_noise, (int, float)) or not 0 <= shot_noise <= 1):
        return refused(Reason.BAD_ARGUMENT, "shot_noise must be a share from 0 to 1")
    try:
        dir_a, dir_b = run_folder(root, run_a), run_folder(root, run_b)
    except DiffError as exc:
        return refused(Reason.BAD_ARGUMENT, str(exc))
    try:
        res_a, res_b = read_results(dir_a), read_results(dir_b)
    except ResultsError as exc:
        return refused(Reason.RUN_INCOMPARABLE, str(exc))

    if shot_noise is not None:
        noise, noise_note = float(shot_noise), "shot noise as given"
    elif calibrated_noise is not None:
        noise, noise_note = float(calibrated_noise), "shot noise from the calibration"
    else:
        noise, noise_note = DEFAULT_SHOT_NOISE, f"shot noise {DEFAULT_SHOT_NOISE} is a default: HK1 has not measured it yet"
    counters, missing = _diff_counters(res_a.get("counters", {}), res_b.get("counters", {}), float(frame_pct))
    shots, unmatched, saved = _diff_shots(res_a, res_b, (dir_a, dir_b), dir_a.name, noise)
    verdicts = _diff_steps(res_a, res_b)
    tags = _diff_tags(res_a, res_b)
    by_bin = bool(res_a.get("counters", {}).get("by_bin") or res_b.get("counters", {}).get("by_bin"))
    same = not (verdicts or counters or shots or tags["added"] or tags["removed"])
    head = "no difference past the thresholds" if same else (
        f"{len(verdicts)} verdict(s) changed, {len(counters)} counter(s) past {frame_pct}%, "
        f"{len(shots)} shot(s) past the noise, {len(tags['added']) + len(tags['removed'])} tag change(s)")
    if unmatched:
        head += f"; {len(unmatched)} shot(s) in only one run (not counted)"
    text = f"{head}; {noise_note}" + ("; frame p50 and p99 are histogram bin edges" if by_bin else "")
    for label in _at_least_50ms(res_a, res_b):
        text += f"; {label} at least 50 ms (the last bin is open)"
    return ok(
        text, verdicts_changed=verdicts, counters_past=counters, counters_missing_in_one_run=missing, shots_past_noise=shots,
        shots_unmatched=unmatched, tags_changed=tags, pictures=saved, shot_noise=noise,
        shot_noise_is_default=shot_noise is None and calibrated_noise is None, frame_pct=frame_pct, by_bin=by_bin,
        build_a=_short(res_a.get("build_id", "")), build_b=_short(res_b.get("build_id", "")),
    )  # fmt: skip


def build_diff_tools(runs_root: Callable[[], Path], calibrated_noise: Callable[[], float | None]) -> list[ToolSpec]:
    """The ``n3ds_run_diff`` tool. ``runs_root`` is the folder holding the run folders; ``calibrated_noise`` the measured value."""

    async def n3ds_run_diff(run_a: str, run_b: str, frame_pct: float = 10.0, shot_noise: float | None = None) -> ToolResult:
        """Compare two finished runs (their folder names) by results.json: verdicts changed (the run's own verdict as
        the step "(run)"), frame and memory counters past frame_pct percent, shots that differ by more than 3 times the
        shot noise, tags changed. Shots match by a stable name (top-1, bot-2, sheet-1); shots in only one run are listed
        apart and not counted. Side-by-side pictures of changed shots are saved under run_b's diff folder. Frame p50 and
        p99 come from seven histogram bins, so they move in steps of 14 to 49 percent: at 10 percent any change of bin is
        flagged and above 49 percent none is; a p50 or p99 of 50 ms means at least 50 ms (the last bin is open). Memory
        is compared per region."""
        try:
            noise = calibrated_noise()
        except Exception:  # noqa: BLE001 - a calibration without the value means "not measured yet"
            noise = None
        try:
            root = runs_root()
        except Exception as exc:  # noqa: BLE001
            return failed(Reason.INTERNAL, f"run diff failed: {type(exc).__name__}")
        return await anyio.to_thread.run_sync(diff_runs, root, run_a, run_b, frame_pct, shot_noise, noise)

    return [ToolSpec("n3ds_run_diff", n3ds_run_diff, Kind.LOCAL, n3ds_run_diff.__doc__ or "", read_only=False,
                     reasons=frozenset({Reason.RUN_INCOMPARABLE}))]
