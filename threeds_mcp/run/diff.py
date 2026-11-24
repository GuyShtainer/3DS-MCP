"""``n3ds_run_diff``: what changed between two runs' ``results.json`` (KIT-PLAN §2.K8). LOCAL: it reads Mac files.

The picture difference works on the pixels ``screens/image.py`` decodes: both shots to grey, 4x4 block means, the share
of blocks whose mean differs by more than ``BLOCK_LEVELS``; a shot is flagged when that share is above
``shot_noise * NOISE_FACTOR``. Until HK1 measures a still screen's noise and stores it in the calibration the value is
``DEFAULT_SHOT_NOISE``, and the reply says so.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from threeds_mcp.run.results import ResultsError, read_results
from threeds_mcp.screens.image import ImageError, Pixels, decode_png, encode_png
from threeds_mcp.server.results import Reason, ToolResult, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

DEFAULT_SHOT_NOISE = 0.01
NOISE_FACTOR = 3
BLOCK = 4
BLOCK_LEVELS = 8
FRAME_COUNTERS = ("frame_p50_us", "frame_p99_us", "frame_max_us")


class DiffError(ValueError):
    """An argument the diff cannot use (``bad_argument``)."""


def run_folder(root: Path, run_id: str) -> Path:
    """The folder of run ``run_id`` (its folder name) under ``root``; ``DiffError`` for an unknown or unsafe id."""
    name = str(run_id)
    if not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
        raise DiffError(f"unknown run {run_id!r}")
    folder = root / name
    if not folder.is_dir():
        raise DiffError(f"unknown run {run_id!r}")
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


def _diff_shots(a: dict[str, Any], b: dict[str, Any], dir_a: Path, dir_b: Path, noise: float) -> tuple[list[dict[str, Any]], list[str]]:
    flagged: list[dict[str, Any]] = []
    saved: list[str] = []
    by_a = {s["name"]: s for s in a.get("shots", [])}
    by_b = {s["name"]: s for s in b.get("shots", [])}
    for name in sorted(set(by_a) | set(by_b)):
        if name not in by_a or name not in by_b:
            flagged.append({"name": name, "change": "only in run_b" if name in by_b else "only in run_a"})
            continue
        if by_a[name].get("sha256") == by_b[name].get("sha256"):
            continue
        try:
            pa = decode_png((dir_a / by_a[name]["path"]).read_bytes())
            pb = decode_png((dir_b / by_b[name]["path"]).read_bytes())
            share = block_difference(pa, pb)
        except (OSError, ImageError) as exc:
            flagged.append({"name": name, "change": f"cannot compare: {exc}"})
            continue
        if share > noise * NOISE_FACTOR:
            target = dir_b / f"diff-{name}.png"
            target.write_bytes(encode_png(side_by_side(pa, pb)))
            saved.append(str(target))
            flagged.append({"name": name, "changed_block_share": round(share, 4), "picture": str(target)})
    return flagged, saved


# ---------------------------------------------------------------- numbers
def _past(a: float, b: float, pct: float) -> bool:
    """True when ``b`` differs from ``a`` by at least ``pct`` percent of ``a`` (exact, no float division)."""
    if a == b:
        return False
    if a == 0:
        return True
    return abs(b - a) * 100 >= pct * abs(a)


def _flat(counters: dict[str, Any]) -> dict[str, Any]:
    out = {k: counters.get(k) for k in (*FRAME_COUNTERS, "mem_free", "log_errors")}
    for name, share in (counters.get("spans") or {}).items():
        out[f"span:{name}"] = share
    return out


def _total(value: Any) -> Any:
    """A list-valued counter (K9a's three memory regions) is compared as its sum."""
    return sum(value) if isinstance(value, (list, tuple)) else value


def _diff_counters(a: dict[str, Any], b: dict[str, Any], pct: float) -> tuple[list[dict[str, Any]], list[str]]:
    past: list[dict[str, Any]] = []
    missing: list[str] = []
    flat_a, flat_b = _flat(a), _flat(b)
    for key in sorted(set(flat_a) | set(flat_b)):
        va, vb = _total(flat_a.get(key)), _total(flat_b.get(key))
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
    by_a = {s["name"]: s for s in a.get("steps", [])}
    by_b = {s["name"]: s for s in b.get("steps", [])}
    out = []
    for name in sorted(set(by_a) | set(by_b)):
        va = by_a.get(name, {}).get("verdict")
        vb = by_b.get(name, {}).get("verdict")
        if va != vb:
            out.append({"step": name, "a": va, "b": vb})
    return out


def _diff_tags(a: dict[str, Any], b: dict[str, Any]) -> dict[str, list[str]]:
    ta, tb = set(a.get("tags", [])), set(b.get("tags", []))
    for step in a.get("steps", []):
        ta |= {f"{step['name']}: {t}" for t in step.get("tags", [])}
    for step in b.get("steps", []):
        tb |= {f"{step['name']}: {t}" for t in step.get("tags", [])}
    return {"added": sorted(tb - ta), "removed": sorted(ta - tb)}


def diff_runs(root: Path, run_a: str, run_b: str, frame_pct: float, shot_noise: float | None, calibrated_noise: float | None) -> ToolResult:
    """Compare two runs under ``root``. ``calibrated_noise`` is the calibration's measured value (None until HK1)."""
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
    shots, saved = _diff_shots(res_a, res_b, dir_a, dir_b, noise)
    verdicts = _diff_steps(res_a, res_b)
    tags = _diff_tags(res_a, res_b)
    by_bin = bool(res_a.get("counters", {}).get("by_bin") or res_b.get("counters", {}).get("by_bin"))
    same = not (verdicts or counters or shots or tags["added"] or tags["removed"])
    head = "no difference past the thresholds" if same else (
        f"{len(verdicts)} verdict(s) changed, {len(counters)} counter(s) past {frame_pct}%, "
        f"{len(shots)} shot(s) past the noise, {len(tags['added']) + len(tags['removed'])} tag change(s)")
    text = f"{head}; {noise_note}" + ("; frame p50 and p99 are histogram bin edges" if by_bin else "")
    return ok(
        text, verdicts_changed=verdicts, counters_past=counters, counters_missing_in_one_run=missing, shots_past_noise=shots,
        tags_changed=tags, pictures=saved, shot_noise=noise, shot_noise_is_default=shot_noise is None and calibrated_noise is None,
        frame_pct=frame_pct, by_bin=by_bin, build_a=res_a.get("build_id", ""), build_b=res_b.get("build_id", ""),
    )  # fmt: skip


def build_diff_tools(runs_root: Callable[[], Path], calibrated_noise: Callable[[], float | None]) -> list[ToolSpec]:
    """The ``n3ds_run_diff`` tool. ``runs_root`` is the folder holding the run folders; ``calibrated_noise`` the measured value."""

    async def n3ds_run_diff(run_a: str, run_b: str, frame_pct: float = 10.0, shot_noise: float | None = None) -> ToolResult:
        """Compare two finished runs (their folder names) by results.json: verdicts changed, frame and memory counters past
        frame_pct percent, shots that differ by more than 3 times the shot noise, tags changed. Side-by-side pictures of
        changed shots are saved in run_b's folder. Frame p50 and p99 come from histogram bins, so they move in steps."""
        try:
            noise = calibrated_noise()
        except Exception:  # noqa: BLE001 - a calibration without the value means "not measured yet"
            noise = None
        return diff_runs(runs_root(), run_a, run_b, frame_pct, shot_noise, noise)

    return [ToolSpec("n3ds_run_diff", n3ds_run_diff, Kind.LOCAL, n3ds_run_diff.__doc__ or "",
                     reasons=frozenset({Reason.RUN_INCOMPARABLE}))]
