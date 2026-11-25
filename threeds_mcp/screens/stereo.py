"""``n3ds_stereo_depth``: the horizontal shift per tile between the two eyes of one shot pair (port amendment section A2, K21).

LOCAL: it reads two Mac files (PNG shots, a left and a right eye of one instant) and reports numbers only. Per tile a block
match on luma (sum of absolute differences), coarse to fine so a wide search stays fast in pure Python: a quarter-size pass
over the whole range (its tile is ``tile // 4`` px of the quarter image, the same patch), then +-4 px at full size around its
best, then a parabola over the three costs at the best for the sub-pixel part.

The toolkit's stereo lessons are rules here:

* a tile whose best sits at the search cap (+-``search_px``) is ``capped``, never a value;
* a tile whose best and second-best costs (at least 2 px apart) are within 10 percent is ``ambiguous``, and one with a
  luma spread under 8 levels is ``flat``; none of them enters the numbers;
* a tile whose partner would fall off the 400 px image is matched only over the shifts left inside it; its best at that
  cut, or a window cut to under half its shifts, makes it ``edge`` (counted, never a value); in a cut window a best that
  is not a clear valley (at most 12 percent of the far shifts' mean cost) is ``edge`` too, since its true partner may be
  off the image;
* before the real pair the matcher reads a known shift (``plant = min(20, search_px // 2)`` px) of the left image against
  itself through the same path, and it must read ``plant`` +- 0.5 px on 90 percent of the textured tiles (else FAILED
  ``stereo_selfcheck``).

Sign: a shift ``s`` means the right eye shows at column ``x + s`` what the left eye shows at ``x``.
"""

from __future__ import annotations

import datetime as dt
import json
import operator
import re
import statistics
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio.to_thread

from threeds_mcp.config import state_dir
from threeds_mcp.run.evidence import EvidenceRefused, evidence_path, write_evidence
from threeds_mcp.screens.image import MAX_HEIGHT, MAX_PNG_BYTES, MAX_WIDTH, ImageError, Pixels, decode_png, encode_png
from threeds_mcp.server.results import Reason, ToolResult, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

TILES = (8, 16, 32, 64)
MAX_SEARCH = 128
MIN_SEARCH = 4
FLAT_SPREAD = 8  # a tile whose luma max - min is under this is flat
AMBIGUOUS_RATIO = 1.1  # second best within 10 percent of the best
MIN_APART_PX = 2  # the second best must be at least this far (full-size px) from the best
VALLEY = 0.12  # a tile whose window the image cut needs its best below this share of the far shifts' mean cost
COARSE = 4  # the quarter-size pass
FINE_HALF = 4  # +-4 px at full size around the coarse best
PLANT_TOLERANCE = 0.5
PLANT_SHARE = 0.9
PLANT_CAP = 20
P95 = 0.95
SAME_INSTANT_S = 2.0  # two eyes of one instant are saved within this many seconds of each other

OK, CAPPED, AMBIGUOUS, FLAT, EDGE = "ok", "capped", "ambiguous", "flat", "edge"
STATUSES = (OK, CAPPED, AMBIGUOUS, FLAT, EDGE)
_PNG = re.compile(r".*\.png\Z", re.IGNORECASE)


class StereoError(ValueError):
    """An argument the matcher cannot use (``bad_argument``)."""


@dataclass(frozen=True)
class Tile:
    """One tile's reading: its place, its status, and the shift in pixels (``None`` unless ``status == "ok"``)."""

    x: int
    y: int
    status: str
    shift: float | None = None


def luma_rows(pixels: Pixels) -> list[list[int]]:
    """Integer luma of every pixel, one list per row."""
    rgb, width = pixels.rgb, pixels.width
    flat = [(299 * rgb[i] + 587 * rgb[i + 1] + 114 * rgb[i + 2]) // 1000 for i in range(0, len(rgb), 3)]
    return [flat[y * width : (y + 1) * width] for y in range(pixels.height)]


def quarter(rows: list[list[int]]) -> list[list[int]]:
    """Box mean of each 4x4 block (the coarse image)."""
    out = []
    for by in range(len(rows) // COARSE):
        band = rows[by * COARSE : (by + 1) * COARSE]
        out.append([sum(sum(r[bx * COARSE : (bx + 1) * COARSE]) for r in band) // (COARSE * COARSE)
                    for bx in range(len(rows[0]) // COARSE)])
    return out


def shifted(rows: list[list[int]], plant: int) -> list[list[int]]:
    """``rows`` moved ``plant`` px to the right (a known shift); the columns that come in take the edge value."""
    if plant >= 0:
        return [[r[0]] * plant + r[: len(r) - plant] for r in rows]
    return [r[-plant:] + [r[-1]] * -plant for r in rows]


def _sad(lt: list[list[int]], rows: list[list[int]], y: int, x: int, size: int) -> int:
    """Sum of absolute differences of the left tile ``lt`` against the ``size`` square of ``rows`` at (x, y)."""
    total = 0
    for dy, lrow in enumerate(lt):
        total += sum(map(abs, map(operator.sub, lrow, rows[y + dy][x : x + size])))
    return total


def _second(costs: dict[int, int], best: int, apart: int) -> int | None:
    """The lowest cost among shifts at least ``apart`` from ``best`` (``None``: there is no such shift)."""
    rest = [c for s, c in costs.items() if abs(s - best) >= apart]
    return min(rest) if rest else None


def _ambiguous(best_cost: int, second: int | None) -> bool:
    return second is not None and second <= best_cost * AMBIGUOUS_RATIO


def _valley(costs: dict[int, int], best: int) -> bool:
    """The best is a real valley: at most ``VALLEY`` of the mean cost of the shifts 3 px or more away from it."""
    far = [c for s, c in costs.items() if abs(s - best) >= 3]
    return not far or costs[best] <= VALLEY * (sum(far) / len(far))


def _parabola(costs: dict[int, int], best: int) -> float:
    """The sub-pixel offset of the minimum from ``best`` (0 when a neighbour is missing or the three are not a valley)."""
    lo, hi = costs.get(best - 1), costs.get(best + 1)
    if lo is None or hi is None:
        return 0.0
    denom = lo - 2 * costs[best] + hi
    if denom <= 0:
        return 0.0
    return max(-0.5, min(0.5, 0.5 * (lo - hi) / denom))


def _match_tile(
    left: list[list[int]], right: list[list[int]], left_q: list[list[int]], right_q: list[list[int]],
    x0: int, y0: int, tile: int, search_px: int,
) -> Tile:
    width = len(left[0])
    lt = [row[x0 : x0 + tile] for row in left[y0 : y0 + tile]]
    if max(map(max, lt)) - min(map(min, lt)) < FLAT_SPREAD:
        return Tile(x0, y0, FLAT)
    # coarse pass over the whole range, on the quarter image
    size = max(tile // COARSE, 1)
    qx0, qy0, qwidth = x0 // COARSE, y0 // COARSE, len(left_q[0])
    qmax = -(-search_px // COARSE)
    lo, hi = max(-qmax, -qx0), min(qmax, qwidth - size - qx0)  # the shifts left inside the image
    total = 2 * qmax + 1
    if hi < lo or hi - lo + 1 < total / 2:
        return Tile(x0, y0, EDGE)
    lq = [row[qx0 : qx0 + size] for row in left_q[qy0 : qy0 + size]]
    coarse = {q: _sad(lq, right_q, qy0, qx0 + q, size) for q in range(lo, hi + 1)}
    best_q = min(coarse, key=lambda q: (coarse[q], abs(q)))
    if best_q == lo and lo > -qmax or best_q == hi and hi < qmax:
        return Tile(x0, y0, EDGE)  # the image's edge acted as the search cap
    if best_q in (-qmax, qmax):
        return Tile(x0, y0, CAPPED)
    # fine pass at full size around the coarse best (one more px each side for the parabola)
    flo, fhi = max(-search_px, -x0), min(search_px, width - tile - x0)
    around = range(max(COARSE * best_q - FINE_HALF - 1, flo), min(COARSE * best_q + FINE_HALF + 1, fhi) + 1)
    fine = {s: _sad(lt, right, y0, x0 + s, tile) for s in around}
    window = [s for s in fine if abs(s - COARSE * best_q) <= FINE_HALF]
    best = min(window, key=lambda s: (fine[s], abs(s)))
    cut_by_image = (best == flo and flo > -search_px) or (best == fhi and fhi < search_px)
    if cut_by_image and (best == window[0] or best == window[-1]):
        return Tile(x0, y0, EDGE)
    if abs(best) == search_px:
        return Tile(x0, y0, CAPPED)
    if (hi < qmax or lo > -qmax) and not _valley(fine, best):
        return Tile(x0, y0, EDGE)  # its true partner may lie beyond the image's edge: a shallow best is not a reading
    if _ambiguous(fine[best], _second(fine, best, MIN_APART_PX)):
        return Tile(x0, y0, AMBIGUOUS)
    # the best rival of the coarse pass (two quarter px or more away), refined at full size, must not be as good
    rivals = [q for q in coarse if abs(q - best_q) >= 2]
    if rivals:
        rival_q = min(rivals, key=lambda q: coarse[q])
        rival = [s for s in range(max(COARSE * rival_q - FINE_HALF, flo), min(COARSE * rival_q + FINE_HALF, fhi) + 1)]
        if rival and _ambiguous(fine[best], min(_sad(lt, right, y0, x0 + s, tile) for s in rival)):
            return Tile(x0, y0, AMBIGUOUS)
    return Tile(x0, y0, OK, best + _parabola(fine, best))


def match_tiles(left: list[list[int]], right: list[list[int]], tile: int, search_px: int) -> list[Tile]:
    """Match every tile of ``left`` against ``right``; the reading of each tile in reading order."""
    left_q, right_q = quarter(left), quarter(right)
    height, width = len(left), len(left[0])
    return [
        _match_tile(left, right, left_q, right_q, x0, y0, tile, search_px)
        for y0 in range(0, height - tile + 1, tile)
        for x0 in range(0, width - tile + 1, tile)
    ]


def plant_for(search_px: int) -> int:
    """The known shift of the self-check: ``min(20, search_px // 2)``."""
    return min(PLANT_CAP, search_px // 2)


def self_check(left: list[list[int]], tile: int, search_px: int) -> tuple[bool, dict[str, Any]]:
    """Plant a known shift in ``left``, match it against itself and count the tiles that read it back.

    Passes when at least ``PLANT_SHARE`` of the textured, non-edge tiles read ``plant`` +- ``PLANT_TOLERANCE``.
    Returns ``(passed, reading)``; the reading holds the plant, the tiles judged, how many read it, and the median read.
    """
    plant = plant_for(search_px)
    tiles = match_tiles(left, shifted(left, plant), tile, search_px)
    judged = [t for t in tiles if t.status not in (FLAT, EDGE)]
    good = sum(1 for t in judged if t.shift is not None and abs(t.shift - plant) <= PLANT_TOLERANCE)
    reads = [t.shift for t in judged if t.shift is not None]
    reading = {
        "plant_px": plant, "textured_tiles": len(judged), "read_back": good,
        "median_read_px": round(statistics.median(reads), 2) if reads else None,
    }
    return bool(judged) and good >= PLANT_SHARE * len(judged), reading


def _percentile(sorted_values: list[float], fraction: float) -> float:
    return sorted_values[min(len(sorted_values) - 1, int(fraction * len(sorted_values)))]


def summarise(tiles: list[Tile], limit_px: float) -> dict[str, Any]:
    """Counts per status and the numbers of the measured tiles."""
    counts = {name: sum(1 for t in tiles if t.status == name) for name in STATUSES}
    values = sorted(t.shift for t in tiles if t.shift is not None)
    over = sum(1 for v in values if abs(v) > limit_px)
    out: dict[str, Any] = {
        "tiles": len(tiles), "measured": counts[OK], "capped": counts[CAPPED], "ambiguous": counts[AMBIGUOUS],
        "flat": counts[FLAT], "edge": counts[EDGE], "over_limit": over,
        "shift_min": None, "shift_max": None, "shift_median": None, "shift_p95": None,
    }
    if values:
        out.update(shift_min=round(values[0], 2), shift_max=round(values[-1], 2),
                   shift_median=round(statistics.median(values), 2), shift_p95=round(_percentile(values, P95), 2))
    out["within_limit"] = bool(values) and over == 0  # nothing measured is not a pass
    return out


COLOURS = {CAPPED: (220, 40, 40), AMBIGUOUS: (230, 200, 40), FLAT: (70, 70, 70), EDGE: (60, 90, 220)}


def map_picture(tiles: list[Tile], tile: int, search_px: int) -> bytes:
    """A 400x240 PNG, one square per tile: grey from black (-search) to white (+search) for a value, a colour per other status."""
    pixels = bytearray(MAX_WIDTH * MAX_HEIGHT * 3)
    for t in tiles:
        if t.shift is not None:
            level = max(0, min(255, round(127.5 + 127.5 * t.shift / search_px)))
            colour = (level, level, level)
        else:
            colour = COLOURS[t.status]
        row = bytes(colour) * tile
        for dy in range(tile):
            start = ((t.y + dy) * MAX_WIDTH + t.x) * 3
            pixels[start : start + tile * 3] = row
    return encode_png(Pixels(MAX_WIDTH, MAX_HEIGHT, bytes(pixels)))


def _check_args(tile: object, limit_px: object, search_px: object) -> None:
    if isinstance(tile, bool) or tile not in TILES:
        raise StereoError("tile is 8, 16, 32 or 64")
    if isinstance(search_px, bool) or not isinstance(search_px, int) or not MIN_SEARCH <= search_px <= MAX_SEARCH:
        raise StereoError(f"search_px is a whole number from {MIN_SEARCH} to {MAX_SEARCH}")
    if isinstance(limit_px, bool) or not isinstance(limit_px, (int, float)) or not 0 < limit_px < search_px:
        raise StereoError("limit_px is above 0 and below search_px")


def _read_eye(path: str, which: str) -> tuple[Pixels, float]:
    """Decode one eye's PNG; returns the pixels and the file's time. ``FileNotFoundError`` when it is absent."""
    if not isinstance(path, str) or not path or not _PNG.match(path):
        raise StereoError(f"{which} is the path of a PNG shot")
    from threeds_mcp.run.results import read_regular  # here: run.results imports screens.image (import cycle)

    where = Path(path).expanduser()
    try:
        data = read_regular(where, MAX_PNG_BYTES)
        stamp = where.stat().st_mtime
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise StereoError(f"{which} cannot be read as a plain file: {exc}") from exc
    try:
        pixels = decode_png(data)
    except ImageError as exc:
        raise StereoError(f"{which} is not a PNG this tool can read: {exc}") from exc
    if (pixels.width, pixels.height) != (MAX_WIDTH, MAX_HEIGHT):
        raise StereoError(f"{which} is {pixels.width}x{pixels.height}, not {MAX_WIDTH}x{MAX_HEIGHT}")
    return pixels, stamp


def _instant(stamp: float) -> str:
    return dt.datetime.fromtimestamp(stamp, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def stereo_depth(left: str, right: str, tile: int, limit_px: float, search_px: int) -> tuple[ToolResult, list[Tile] | None]:
    """The whole measurement (blocking): the result and, when it reached the numbers, the tiles for the map."""
    try:
        _check_args(tile, limit_px, search_px)
    except StereoError as exc:
        return refused(Reason.BAD_ARGUMENT, str(exc)), None
    eyes = []
    for which, path in (("left", left), ("right", right)):
        try:
            eyes.append(_read_eye(path, which))
        except FileNotFoundError:
            return refused(Reason.STEREO_PAIR_MISSING, f"the {which} eye's file {Path(str(path)).name} is absent"), None
        except StereoError as exc:
            return refused(Reason.BAD_ARGUMENT, str(exc)), None
    (left_px, left_t), (right_px, right_t) = eyes
    lrows, rrows = luma_rows(left_px), luma_rows(right_px)
    passed, reading = self_check(lrows, tile, search_px)
    if not passed:
        return failed(Reason.STEREO_SELFCHECK,
                      f"the planted {reading['plant_px']} px shift read back on {reading['read_back']} of "
                      f"{reading['textured_tiles']} textured tiles (median read {reading['median_read_px']} px)",
                      **reading), None
    tiles = match_tiles(lrows, rrows, tile, search_px)
    numbers = summarise(tiles, float(limit_px))
    gap = abs(left_t - right_t)
    numbers.update(left_instant=_instant(left_t), right_instant=_instant(right_t), instant_gap_s=round(gap, 3),
                   same_instant=gap <= SAME_INSTANT_S, tile=tile, search_px=search_px, limit_px=limit_px,
                   plant_px=reading["plant_px"])
    text = (f"{numbers['measured']} of {numbers['tiles']} tiles measured ({numbers['capped']} capped, "
            f"{numbers['ambiguous']} ambiguous, {numbers['flat']} flat, {numbers['edge']} edge)")
    if numbers["measured"]:
        text += (f"; shift min {numbers['shift_min']}, max {numbers['shift_max']}, median {numbers['shift_median']}, "
                 f"p95 {numbers['shift_p95']} px; {numbers['over_limit']} over {limit_px:g} px, "
                 f"within_limit {str(numbers['within_limit']).lower()}")
    else:
        text += "; nothing measured, so within_limit is false"
    if not numbers["same_instant"]:
        text += f"; the two files are {gap:.1f} s apart, not one instant"
    return ok(text, **numbers), tiles


def _next_name(folder: Path) -> int:
    """The first ``n`` such that ``stereo-<n>.png`` is not in ``folder``."""
    taken = {int(m.group(1)) for p in folder.glob("stereo-*.png") if (m := re.fullmatch(r"stereo-(\d+)\.png", p.name))} \
        if folder.is_dir() else set()
    return max(taken, default=0) + 1


def save_evidence(root: Path, tiles: list[Tile], result: ToolResult, tile: int, search_px: int) -> dict[str, str] | str:
    """Write ``stereo-<n>.png`` and ``stereo-<n>.json`` into ``<root>/stereo/``; the file names, or the reason it could not."""
    try:
        probe = evidence_path(root, "stereo", "stereo-0.png")
        n = _next_name(probe.parent)
        png, table = evidence_path(root, "stereo", f"stereo-{n}.png"), evidence_path(root, "stereo", f"stereo-{n}.json")
        write_evidence(png, map_picture(tiles, tile, search_px))
        body = {"summary": {k: v for k, v in result.data.items()},
                "tiles": [{"x": t.x, "y": t.y, "status": t.status, "shift": None if t.shift is None else round(t.shift, 3)}
                          for t in tiles]}
        write_evidence(table, json.dumps(body, indent=1).encode())
    except (EvidenceRefused, OSError) as exc:
        return str(exc)
    return {"map": png.name, "table": table.name}


def build_stereo_tools(console: Any, *, directory: Callable[[], Path] = state_dir) -> list[ToolSpec]:
    """The ``n3ds_stereo_depth`` spec. The map and table go into the console's current run folder (else the state folder)."""

    async def n3ds_stereo_depth(left: str, right: str, tile: int = 16, limit_px: float = 12, search_px: int = 32) -> ToolResult:
        """Measure the horizontal shift per tile between the two eyes of one shot pair (the left and right PNG of one
        instant of n3ds_screenshot right_eye=true, or two run-folder paths). Per tile a block match on luma, coarse to fine,
        with a parabola for the sub-pixel part. A tile whose best is at the search cap (search_px, up to 128) is counted
        "capped", never a value; "ambiguous" (two equal matches), "flat" (no texture) and "edge" (its partner would be off
        the image) tiles are counted and never enter the numbers. Before the real pair the matcher reads a planted shift
        of the left image against itself and must read it back (FAILED stereo_selfcheck otherwise). The reply is numbers
        only: tiles measured, capped, ambiguous, flat, edge; shift min, max, median and p95 in pixels; the tiles over
        limit_px and within_limit (true when none; false when nothing was measured). Which instant each file is from
        is in the reply; take the pair again if they are not one instant. The map picture and per-tile table go into the
        run folder."""
        result, tiles = await anyio.to_thread.run_sync(stereo_depth, left, right, tile, limit_px, search_px)
        if tiles is None or result.cls.value != "OK":
            return result
        run = getattr(console, "run", None)
        current = run.current() if run is not None else None
        state = directory()
        root = Path(str(current.folder)) if current is not None else state / "stereo-runs"
        if current is not None and not root.is_absolute():
            root = state / root
        saved = await anyio.to_thread.run_sync(save_evidence, root, tiles, result, tile, search_px)
        if isinstance(saved, str):
            return ok(f"{result.text}; the map was not saved ({saved})", **result.data, saved=False)
        return ok(f"{result.text}; saved {saved['map']} and {saved['table']} in the run folder", **result.data, saved=True,
                  **saved)

    return [ToolSpec("n3ds_stereo_depth", n3ds_stereo_depth, Kind.LOCAL, n3ds_stereo_depth.__doc__ or "", read_only=False,
                     reasons=frozenset({Reason.STEREO_SELFCHECK, Reason.STEREO_PAIR_MISSING}))]
