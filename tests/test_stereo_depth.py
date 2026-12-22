"""K21: ``n3ds_stereo_depth`` on made-up frames (port amendment section A2). No console, nothing from a game.

Fails on today's main: ``screens/stereo.py`` does not exist. The textures are random smooth fields made here; a pair is
built by pasting regions of the left eye into the right eye at known shifts.
"""

from __future__ import annotations

import random
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from threeds_mcp.screens import stereo
from threeds_mcp.screens.image import Pixels, encode_png
from threeds_mcp.server.results import Reason, ResultClass

pytestmark = pytest.mark.anyio
W, H = 400, 240


@pytest.fixture
def anyio_backend():
    return "asyncio"


def texture(seed=1, cell=4):
    """A random smooth luma field (bilinear over a coarse random grid), rows of ints 0..255."""
    rng = random.Random(seed)
    gw, gh = W // cell + 2, H // cell + 2
    grid = [[rng.randrange(256) for _ in range(gw)] for _ in range(gh)]
    rows = []
    for y in range(H):
        gy, fy = divmod(y, cell)
        row = []
        for x in range(W):
            gx, fx = divmod(x, cell)
            top = grid[gy][gx] * (cell - fx) + grid[gy][gx + 1] * fx
            bot = grid[gy + 1][gx] * (cell - fx) + grid[gy + 1][gx + 1] * fx
            row.append((top * (cell - fy) + bot * fy) // (cell * cell))
        rows.append(row)
    return rows


def paste(left, regions):
    """The right eye: another texture, with each ``(x0, x1, y0, y1, shift)`` block moved by its shift (clipped to the image)."""
    right = texture(999)  # the right eye's background is another texture, so only the pasted blocks match
    for x0, x1, y0, y1, s in regions:
        for y in range(y0, y1):
            for x in range(x0, x1):
                if 0 <= x + s < W:
                    right[y][x + s] = left[y][x]
    return right


def save(rows, path: Path):
    rgb = bytearray()
    for r in rows:
        for v in r:
            rgb += bytes((v, v, v))
    path.write_bytes(encode_png(Pixels(W, H, bytes(rgb))))
    return str(path)


def pair(tmp_path, left, right):
    return save(left, tmp_path / "left.png"), save(right, tmp_path / "right.png")


def run_tool(tmp_path, left, right, **kw):
    spec = stereo.build_stereo_tools(SimpleNamespace(run=SimpleNamespace(current=lambda: None)),
                                     directory=lambda: tmp_path / "state")[0]
    return spec, kw


async def call(tmp_path, left, right, **kw):
    spec, kw = run_tool(tmp_path, left, right, **kw)
    return await spec.fn(left=left, right=right, **kw)


def readings(left, right, tile=16, search=32):
    tiles = stereo.match_tiles(stereo.luma_rows(_px(left)), stereo.luma_rows(_px(right)), tile, search)
    return tiles


def _px(rows):
    return Pixels(W, H, b"".join(bytes((v, v, v)) for r in rows for v in r))


def inside(tiles, x0, x1, y0, y1, tile=16):
    return [t for t in tiles if t.x >= x0 and t.x + tile <= x1 and t.y >= y0 and t.y + tile <= y1]


def test_three_regions_read_within_half_a_pixel():
    left = texture(1)
    bands = [(40, 360, 0, 80, 4), (40, 360, 80, 160, -6), (40, 360, 160, 240, 10)]
    tiles = readings(left, paste(left, bands))
    for x0, x1, y0, y1, s in bands:
        got = inside(tiles, x0 + 16, x1 - 16, y0, y1)
        assert got and sum(t.status == "ok" for t in got) >= 0.9 * len(got), (s, sorted({t.status for t in got}))
        assert all(abs(t.shift - s) <= 0.5 for t in got if t.status == "ok"), s


def test_a_plus_96_region_reads_96_at_search_128_and_its_right_edge_tiles_are_edge_not_values():
    left = texture(2)
    right = paste(left, [(200, 400, 0, 240, 96)])
    tiles = readings(left, right, search=128)
    full = [t for t in inside(tiles, 200, 400, 0, 240) if t.x + 16 + 96 < W]
    assert full and all(t.status == "ok" and abs(t.shift - 96) <= 0.5 for t in full)
    off = [t for t in inside(tiles, 200, 400, 0, 240) if t.x + 16 + 96 >= W]  # the partner is off the image or flush with it
    assert off and sum(t.status == "edge" for t in off) >= 0.95 * len(off), sorted({t.status for t in off})
    assert not [t for t in off if t.shift is not None]  # never a value for these
    assert all(t.shift is None for t in tiles if t.status == "edge")


def test_a_region_at_plus_40_with_search_32_is_capped_not_32():
    left = texture(3)
    tiles = readings(left, paste(left, [(40, 360, 0, 240, 40)]), search=32)
    got = inside(tiles, 56, 344, 0, 240)
    capped = [t for t in got if t.status == "capped"]
    assert len(capped) >= 0.3 * len(got) and all(t.shift is None for t in capped), sorted({t.status for t in got})
    assert not [t for t in got if t.shift is not None and abs(t.shift - 32) <= 1]  # never "32"


def test_search_8_plants_4_and_passes():
    assert stereo.plant_for(8) == 4 and stereo.plant_for(128) == 20 and stereo.plant_for(32) == 16
    left = texture(4)
    passed, reading = stereo.self_check(left, 16, 8)
    assert passed and reading["plant_px"] == 4


def test_a_repeating_stripe_is_ambiguous():
    stripe = [[255 if (x // 12) % 2 else 0 for x in range(W)] for _ in range(H)]
    tiles = readings(stripe, stripe)
    inner = [t for t in tiles if 48 <= t.x <= 320]
    assert inner and all(t.status in ("ambiguous", "flat") for t in inner)
    assert any(t.status == "ambiguous" for t in inner)


def test_a_flat_sky_is_flat():
    sky = [[120] * W for _ in range(H)]
    assert {t.status for t in readings(sky, sky)} == {"flat"}


def test_summary_counts_and_limit_flags_the_plus_10_region_only():
    left = texture(5)
    bands = [(40, 360, 0, 80, 4), (40, 360, 80, 160, -6), (40, 360, 160, 240, 10)]
    tiles = readings(left, paste(left, bands))
    tiles = [t for t in tiles if 56 <= t.x <= 328]  # the tiles inside the pasted blocks
    low = stereo.summarise(tiles, 8.0)
    assert low["over_limit"] == len([t for t in tiles if t.shift is not None and abs(t.shift) > 8]) > 0
    assert all(t.y >= 160 for t in tiles if t.shift is not None and abs(t.shift) > 8) and not low["within_limit"]
    assert stereo.summarise(tiles, 11.0)["within_limit"] is True
    assert low["measured"] + low["capped"] + low["ambiguous"] + low["flat"] + low["edge"] == low["tiles"]


async def test_the_tool_limit_8_flags_only_the_plus_10_region(tmp_path):
    left = texture(6)
    bands = [(40, 360, 0, 80, 4), (40, 360, 80, 160, -6), (40, 360, 160, 240, 10)]
    lp, rp = pair(tmp_path, left, paste(left, bands))
    res = await call(tmp_path, lp, rp, limit_px=8)
    assert res.cls is ResultClass.OK and res.data["within_limit"] is False
    every = readings(left, paste(left, bands))
    flagged = [t for t in every if t.shift is not None and abs(t.shift) > 8]
    assert res.data["over_limit"] == len(flagged)
    inner = [t for t in flagged if 56 <= t.x <= 328]  # inside the pasted blocks (outside them the right eye is another texture)
    assert inner and all(t.y >= 160 for t in inner)
    assert res.data["shift_median"] is not None and -6.6 <= res.data["shift_median"] <= 10.6
    ok = await call(tmp_path, lp, rp, limit_px=12)
    assert ok.data["over_limit"] == len([t for t in every if t.shift is not None and abs(t.shift) > 12])
    assert not [t for t in every if t.shift is not None and abs(t.shift) > 12 and 56 <= t.x <= 328]  # none inside the blocks
    assert (tmp_path / "state" / "stereo-runs" / "stereo").is_dir()


async def test_the_selfcheck_fails_when_the_matcher_halves_shifts(tmp_path, monkeypatch):
    left = texture(7)
    lp, rp = pair(tmp_path, left, paste(left, [(40, 360, 0, 240, 4)]))
    real = stereo.match_tiles

    def halved(a, b, tile, search):
        return [stereo.Tile(t.x, t.y, t.status, None if t.shift is None else t.shift / 2) for t in real(a, b, tile, search)]

    monkeypatch.setattr(stereo, "match_tiles", halved)
    res = await call(tmp_path, lp, rp)
    assert res.cls is ResultClass.FAILED and res.reason is Reason.STEREO_SELFCHECK


async def test_a_flat_pair_fails_the_selfcheck(tmp_path):
    sky = [[90] * W for _ in range(H)]
    lp, rp = pair(tmp_path, sky, sky)
    res = await call(tmp_path, lp, rp)
    assert res.cls is ResultClass.FAILED and res.reason is Reason.STEREO_SELFCHECK


async def test_a_missing_eye_is_refused_naming_the_file(tmp_path):
    left = texture(8)
    lp = save(left, tmp_path / "left.png")
    res = await call(tmp_path, lp, str(tmp_path / "gone.png"))
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.STEREO_PAIR_MISSING and "gone.png" in res.text
    res = await call(tmp_path, str(tmp_path / "nolefty.png"), lp)
    assert res.reason is Reason.STEREO_PAIR_MISSING and "left" in res.text


@pytest.mark.parametrize("kw", [
    {"tile": 12}, {"tile": 4}, {"tile": 128}, {"search_px": 3}, {"search_px": 129}, {"limit_px": 0}, {"limit_px": 32},
    {"limit_px": -1}, {"search_px": True},
])
async def test_bad_arguments_are_refused(tmp_path, kw):
    left = texture(9)
    lp, rp = pair(tmp_path, left, left)
    res = await call(tmp_path, lp, rp, **kw)
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.BAD_ARGUMENT


async def test_wrong_size_and_non_png_are_refused(tmp_path):
    small = Pixels(100, 60, bytes(100 * 60 * 3))
    (tmp_path / "s.png").write_bytes(encode_png(small))
    lp = save(texture(10), tmp_path / "l.png")
    assert (await call(tmp_path, lp, str(tmp_path / "s.png"))).reason is Reason.BAD_ARGUMENT
    (tmp_path / "x.png").write_bytes(b"not a png")
    assert (await call(tmp_path, lp, str(tmp_path / "x.png"))).reason is Reason.BAD_ARGUMENT
    (tmp_path / "x.txt").write_text("a")
    assert (await call(tmp_path, lp, str(tmp_path / "x.txt"))).reason is Reason.BAD_ARGUMENT


async def test_the_run_folder_gets_the_map_and_the_table_and_the_reply_is_numbers(tmp_path):
    left = texture(11)
    lp, rp = pair(tmp_path, left, paste(left, [(40, 360, 0, 240, 6)]))
    run = tmp_path / "run1"
    console = SimpleNamespace(run=SimpleNamespace(current=lambda: SimpleNamespace(folder=run)))
    spec = stereo.build_stereo_tools(console, directory=lambda: tmp_path)[0]
    first = await spec.fn(left=lp, right=rp)
    second = await spec.fn(left=lp, right=rp)
    assert first.data["map"] == "stereo-1.png" and second.data["map"] == "stereo-2.png"
    assert (run / "stereo" / "stereo-1.png").read_bytes()[:4] == b"\x89PNG" and (run / "stereo" / "stereo-1.json").is_file()
    assert first.data["same_instant"] is True and "left_instant" in first.data
    assert str(tmp_path) not in first.render()


@pytest.mark.real_time
async def test_one_call_at_search_128_ends_within_10_seconds(tmp_path):
    left = texture(12)
    lp, rp = pair(tmp_path, left, paste(left, [(0, 280, 0, 240, 96)]))
    start = time.monotonic()
    res = await call(tmp_path, lp, rp, search_px=128, limit_px=100)
    assert time.monotonic() - start < 10
    assert res.cls is ResultClass.OK and res.data["shift_median"] == pytest.approx(96, abs=0.6)


# ---- the as-built review's fix round (S1 to S5, N3, N5, call 6) ----


def _repeat(seed, period=32, sigma=0.0):
    """A texture that repeats every ``period`` px along x (row noise included), plus noise of ``sigma`` levels."""
    rng = random.Random(seed)
    base = texture(seed)
    noise = random.Random(seed + 1)
    return [[max(0, min(255, base[y][x % period] + round(noise.gauss(0, sigma)))) for x in range(W)] for y in range(H)]


def test_a_32_px_repeating_texture_is_never_ok_with_a_false_shift():  # S1
    left = _repeat(21, sigma=3)
    right = [[left[y][(x - 6) % W] for x in range(W)] for y in range(H)]  # right(x + 6) = left(x), to the noise
    right = [[max(0, min(255, v + round(random.Random(y).gauss(0, 3)))) for v in row] for y, row in enumerate(right)]
    tiles = readings(left, right, tile=16, search=64)
    ok = [t for t in tiles if t.status == "ok"]
    assert all(abs(t.shift - 6) <= 1 for t in ok), sorted({round(t.shift) for t in ok})  # no false shift
    assert sum(t.status == "ambiguous" for t in tiles) >= 0.5 * len(tiles), sorted({t.status for t in tiles})


def test_the_rival_rule_is_best_plus_0_4_of_the_gap_to_the_median():  # S1
    assert stereo.rival_ambiguous(0, 4, 10) and stereo.rival_ambiguous(100, 140, 200)
    assert not stereo.rival_ambiguous(0, 5, 10) and not stereo.rival_ambiguous(100, 141, 200)
    assert stereo.RIVAL_APART == 8 and stereo.RIVAL_SHARE == 0.4


@pytest.mark.parametrize("count, within", [(0, False), (1, False), (7, False), (8, True)])
def test_within_limit_needs_8_measured_tiles(count, within):  # S1
    tiles = [stereo.Tile(16 * i, 0, "ok", 1.0) for i in range(count)]
    assert stereo.summarise(tiles, 5.0)["within_limit"] is within


def test_one_over_limit_tile_among_many_is_not_within_limit():
    tiles = [stereo.Tile(16 * i, 0, "ok", 1.0) for i in range(10)] + [stereo.Tile(0, 16, "ok", 9.0)]
    assert stereo.summarise(tiles, 5.0)["within_limit"] is False


async def test_a_pair_with_no_textured_overlap_is_ok_and_not_within_limit(tmp_path):  # S5
    left = texture(31)
    lp, rp = pair(tmp_path, left, texture(998))  # nothing in the right eye matches the left
    res = await call(tmp_path, lp, rp)
    assert res.cls is ResultClass.OK and res.data["within_limit"] is False and res.data["measured"] < 8


@pytest.mark.parametrize("shift, search", [(40, 32), (140, 128)])
def test_a_pair_beyond_the_cap_never_comes_back_ok(shift, search):  # S2
    left = texture(32)
    right = paste(left, [(0, 400 - shift, 0, 240, shift)])
    tiles = readings(left, right, search=search)
    assert not [t for t in tiles if t.status == "ok"], sorted({(t.status, t.shift) for t in tiles if t.status == "ok"})


def test_an_interior_tile_with_no_clear_valley_is_ambiguous_not_edge_or_ok():  # S2
    tiles = readings(texture(33), texture(998))
    middle = [t for t in tiles if 80 <= t.x <= 300]
    assert middle and all(t.status in ("ambiguous", "capped") for t in middle)
    assert any(t.status == "ambiguous" for t in middle)


def test_the_valley_test_runs_on_the_interior_too(monkeypatch):  # S2
    monkeypatch.setattr(stereo, "_valley", lambda costs, best: True)
    tiles = readings(texture(33), texture(998))
    assert [t for t in tiles if 80 <= t.x <= 300 and t.status == "ok"]  # shallow guesses leak through without the test


def test_the_selfcheck_plants_the_cap_and_one_less(monkeypatch):  # S3
    seen = []
    real = stereo.shifted
    monkeypatch.setattr(stereo, "shifted", lambda rows, plant: (seen.append(plant), real(rows, plant))[1])
    passed, _ = stereo.self_check(texture(34), 16, 32)
    assert passed and seen == [16, 15]


def test_the_selfcheck_fails_when_the_fine_pass_is_removed(monkeypatch):  # S3
    real = stereo.match_tiles
    coarse_only = lambda a, b, tile, search: [  # noqa: E731
        stereo.Tile(t.x, t.y, t.status, None if t.shift is None else round(t.shift / 4) * 4) for t in real(a, b, tile, search)]
    monkeypatch.setattr(stereo, "match_tiles", coarse_only)
    passed, reading = stereo.self_check(texture(34), 16, 32)
    assert not passed and reading["plant_px"] == 15


def test_a_half_pixel_shift_needs_the_parabola(monkeypatch):
    left = texture(35, cell=14)
    a, b = paste(left, [(0, 400, 0, 240, 4)]), paste(left, [(0, 400, 0, 240, 5)])
    half = [[(p + q + 1) // 2 for p, q in zip(ra, rb)] for ra, rb in zip(a, b)]  # 4.5 px

    def error():
        got = [t.shift for t in inside(readings(left, half), 40, 340, 0, 240) if t.status == "ok"]
        assert len(got) >= 20
        return sum(abs(v - 4.5) for v in got) / len(got)

    assert error() <= 0.3
    monkeypatch.setattr(stereo, "_parabola", lambda costs, best: 0.0)
    assert error() >= 0.49  # whole pixels only: half a pixel off every time


@pytest.mark.parametrize("search", [4, 8, 12])
def test_a_shift_within_2_px_of_a_small_cap_is_read(search):  # S4
    left = texture(36)
    for shift in (search - 2, search - 1):
        tiles = readings(left, paste(left, [(0, 400 - shift, 0, 240, shift)]), search=search)
        got = inside(tiles, 24, 360 - shift, 0, 240)
        reads = [t for t in got if t.status == "ok"]
        assert reads and len(reads) >= 0.8 * len(got), (search, shift, sorted({t.status for t in got}))
        assert all(abs(t.shift - shift) <= 0.5 for t in reads), (search, shift)


def test_the_coarse_cap_rules():  # S5
    assert stereo.coarse_status(9, -9, 9, 9) == "capped" and stereo.coarse_status(-9, -9, 9, 9) == "capped"
    assert stereo.coarse_status(9, -9, 10, 10) is None  # inside the cap
    assert stereo.coarse_status(5, -9, 5, 9) == "edge" and stereo.coarse_status(-4, -4, 9, 9) == "edge"  # the image's cut
    assert stereo.coarse_status(0, -9, 9, 9) is None


def test_the_fine_cap_rules():  # S5
    window = list(range(10, 19))
    assert stereo.fine_status(32, window, -40, 32, 32) == "capped"
    assert stereo.fine_status(18, window, -40, 18, 32) == "edge" and stereo.fine_status(10, window, 10, 40, 32) == "edge"
    assert stereo.fine_status(14, window, -40, 40, 32) is None


def test_a_tile_cut_to_under_half_its_shifts_is_edge():  # S5
    assert stereo.window_cut(5, 4, 8) and stereo.window_cut(-2, 5, 8) and not stereo.window_cut(-8, 8, 8)


def test_a_tile_near_the_image_cut_with_a_shallow_best_is_edge_and_not_a_value():  # S5
    tiles = readings(texture(37), texture(998), search=128)
    right_edge = [t for t in tiles if t.x >= 400 - 16 - 8]
    assert right_edge and all(t.status in ("edge", "capped", "ambiguous") and t.shift is None for t in right_edge)
    assert any(t.status == "edge" for t in tiles)


def test_shift_p95_is_not_the_max():  # S5
    tiles = [stereo.Tile(16 * i, 0, "ok", float(i % 10)) for i in range(99)] + [stereo.Tile(0, 16, "ok", 100.0)]
    got = stereo.summarise(tiles, 50.0)
    assert got["shift_max"] == 100.0 and got["shift_p95"] == 9.0


def test_a_plant_read_back_on_85_percent_of_tiles_fails(monkeypatch):  # S5
    left = texture(38)
    real = stereo.match_tiles

    def wrong(share):
        def run(a, b, tile, search):
            tiles = real(a, b, tile, search)
            bad = int(len(tiles) * share)
            return [stereo.Tile(t.x, t.y, t.status, None if i < bad or t.shift is None else t.shift) for i, t in enumerate(tiles)]
        return run

    monkeypatch.setattr(stereo, "match_tiles", wrong(0.15))
    passed, reading = stereo.self_check(left, 16, 32)
    assert not passed and 0.8 <= reading["read_back"] / reading["textured_tiles"] <= 0.9
    monkeypatch.setattr(stereo, "match_tiles", wrong(0.05))
    assert stereo.self_check(left, 16, 32)[0]


async def test_two_files_5_seconds_apart_are_not_one_instant(tmp_path):  # S5
    import os

    left = texture(39)
    lp, rp = pair(tmp_path, left, paste(left, [(0, 400, 0, 240, 4)]))
    near = await call(tmp_path, lp, rp)
    assert near.data["same_instant"] is True
    stamp = Path(rp).stat().st_mtime
    os.utime(rp, (stamp - 5, stamp - 5))
    far = await call(tmp_path, lp, rp)
    assert far.data["same_instant"] is False and far.data["instant_gap_s"] == pytest.approx(5, abs=0.2)
    assert "not one instant" in far.text


async def test_a_run_folder_in_a_git_tree_still_gives_the_numbers(tmp_path):  # S5, coder's call 6
    left = texture(40)
    lp, rp = pair(tmp_path, left, paste(left, [(0, 400, 0, 240, 4)]))
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    console = SimpleNamespace(run=SimpleNamespace(current=lambda: SimpleNamespace(folder=tmp_path / "repo" / "run")))
    res = await stereo.build_stereo_tools(console, directory=lambda: tmp_path)[0].fn(left=lp, right=rp)
    assert res.cls is ResultClass.OK and res.data["saved"] is False and res.data["measured"] > 0
    assert "not saved" in res.text and not (tmp_path / "repo" / "run" / "stereo").exists()


async def test_a_write_error_does_not_fail_the_measurement(tmp_path, monkeypatch):  # coder's call 6
    left = texture(41)
    lp, rp = pair(tmp_path, left, paste(left, [(0, 400, 0, 240, 4)]))

    def broken(path, data):
        raise OSError("disk full")

    monkeypatch.setattr(stereo, "write_evidence", broken)
    res = await call(tmp_path, lp, rp)
    assert res.cls is ResultClass.OK and res.data["saved"] is False and "disk full" in res.text


async def test_the_reply_says_run_folder_only_when_a_run_is_open(tmp_path):  # N3
    left = texture(42)
    lp, rp = pair(tmp_path, left, paste(left, [(0, 400, 0, 240, 4)]))
    none = await call(tmp_path, lp, rp)
    assert "saved stereo-1.png" in none.text and "run folder" not in none.text
    console = SimpleNamespace(run=SimpleNamespace(current=lambda: SimpleNamespace(folder=tmp_path / "run")))
    some = await stereo.build_stereo_tools(console, directory=lambda: tmp_path)[0].fn(left=lp, right=rp)
    assert "in the run folder" in some.text


def test_the_description_says_the_instants_are_the_macs_file_times():  # N5
    spec = stereo.build_stereo_tools(SimpleNamespace(run=None))[0]
    assert "Mac's file times" in spec.description and "not the console's" in spec.description
