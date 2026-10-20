"""Lane W2 fix round: the robust clock fit (decisions 18-24)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from tests.fakes.clock import FakeClock
from threeds_mcp.run import ClockStore
from threeds_mcp.run import clock as ck
from threeds_mcp.server.facade import ClockSample


class World:
    def __init__(self, offset_ms: float = 5000.0, drift_ppm: float = 0.0) -> None:
        self.clock = FakeClock()
        self.offset_ms = offset_ms
        self.drift_ppm = drift_ppm

    def store(self, path: Path, boot: str = "boot-A", max_age_s: float = 1800.0) -> ClockStore:
        return ClockStore(path, max_age_s=max_age_s, wall=self.clock.wall, mono=self.clock.mono, boot_id=lambda: boot)

    def sample(self, extra_ms: float = 0.0) -> ClockSample:
        return ClockSample(self.offset_ms + extra_ms, "shot", self.clock.mono())

    def tick(self, seconds: float) -> None:
        self.clock.advance(seconds)
        self.offset_ms += seconds * self.drift_ppm / 1000.0


def err_ms(world: World, est) -> float:
    return abs((est.utc - world.clock.wall()) * 1000.0 - world.offset_ms)


def test_a_1500_ms_outlier_is_excluded_and_the_estimate_stays_on_the_good_fit(tmp_path):
    world = World()
    store = world.store(tmp_path)
    for _ in range(6):
        store.add_sample(world.sample())
        world.tick(5)
    store.add_sample(world.sample(extra_ms=1500.0))
    est = store.console_time()
    assert est is not None and err_ms(world, est) < 1.0 and store.window_ms() < 100.0


def test_a_mid_size_outlier_inside_the_jump_bound_is_excluded_by_the_mad_rule(tmp_path):
    world = World()
    store = world.store(tmp_path)
    for index in range(7):
        store.add_sample(world.sample(extra_ms=400.0 if index == 3 else 0.0))
        world.tick(5)
    est = store.console_time()
    assert est is not None and err_ms(world, est) < 1.0
    assert store.window_ms() < 100.0  # the outlier's 400 ms residual is not in the window


def test_more_than_a_third_outliers_means_no_estimate(tmp_path):
    world = World()
    store = world.store(tmp_path)
    for extra in (0.0, 0.0, 0.0, 0.0, 400.0, 500.0, 450.0):
        store.add_sample(world.sample(extra_ms=extra))
        world.tick(5)
    assert store.console_time() is None and store.window_ms() is None


def test_two_inliers_are_not_enough(tmp_path):
    world = World()
    store = world.store(tmp_path)
    for extra in (0.0, 0.0, 300.0):
        store.add_sample(world.sample(extra_ms=extra))
        world.tick(5)
    assert store.console_time() is None


def test_window_grows_with_the_time_since_the_newest_sample(tmp_path):
    world = World()
    store = world.store(tmp_path)
    for _ in range(3):
        store.add_sample(world.sample())
        world.tick(1)
    base = store.window_ms()
    world.tick(600)
    assert store.window_ms() == pytest.approx(base + ck.DRIFT_BOUND_PPM * 600 / 1000.0)


def test_burst_then_a_late_sample_with_drift_stays_inside_the_window(tmp_path):
    world = World(drift_ppm=150.0)
    store = world.store(tmp_path)
    for _ in range(14):
        store.add_sample(world.sample())
        world.tick(1)
    world.tick(25 * 60)
    est = store.console_time()  # the late sample has not arrived: the burst is all we know
    assert est is not None and err_ms(world, est) <= store.window_ms()
    store.add_sample(world.sample())
    est = store.console_time()
    assert est is not None and err_ms(world, est) <= store.window_ms()


def test_wall_step_drops_the_samples_and_sleep_too(tmp_path):
    for jump in (5.0, 2 * 3600.0):
        world = World()
        store = world.store(tmp_path / str(int(jump)))
        for _ in range(4):
            store.add_sample(world.sample())
            world.tick(2)
        assert store.console_time() is not None
        world.clock.base_wall += jump
        assert store.console_time() is None and store.sample_count() == 0


def test_a_small_wall_wobble_below_the_skew_tolerance_keeps_the_samples(tmp_path):
    world = World()
    store = world.store(tmp_path)
    for _ in range(4):
        store.add_sample(world.sample())
        world.tick(2)
    world.clock.base_wall += 0.02
    assert store.console_time() is not None


def test_near_duplicate_samples_within_1ms_are_ignored(tmp_path):
    world = World()
    store = world.store(tmp_path)
    store.add_sample(world.sample())
    store.add_sample(ClockSample(5000.0, "shot", world.clock.mono() - 0.0005))
    assert store.sample_count() == 1
    store.add_sample(ClockSample(5000.0, "shot", world.clock.mono() - 0.5))
    assert store.sample_count() == 2


def test_loaded_file_keeps_only_the_newest_max_samples_and_never_raises(tmp_path):
    world = World()
    world.store(tmp_path).add_sample(world.sample())
    doc = json.loads((tmp_path / "clock.json").read_text())
    base = doc["samples"][0]
    doc["samples"] = [
        {**base, "at_wall": base["at_wall"] - 60 + index * 0.1, "at_mono": base["at_mono"] - 60 + index * 0.1,
         "offset_ms": 5000.0 + index}
        for index in range(100)
    ] + [{"offset_ms": "x"}, "junk", None, {"offset_ms": 1e30, "source": "s", "at_wall": 1}]
    (tmp_path / "clock.json").write_text(json.dumps(doc))
    store = world.store(tmp_path)
    assert store.sample_count() == ck.MAX_SAMPLES
    assert "corrupt" in store.load_problem
    assert max(h.offset_ms for h in store._samples) == 5099.0  # the newest ones were kept


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 0.0, -5.0, True, "30"])
def test_bad_max_age_raises_at_construction(tmp_path, bad):
    with pytest.raises(ValueError):
        ClockStore(tmp_path, max_age_s=bad)


def test_a_live_max_age_that_goes_bad_means_nothing_is_fresh(tmp_path):
    world = World()
    limit = [1800.0]
    store = ClockStore(tmp_path, max_age_s=lambda: limit[0], wall=world.clock.wall, mono=world.clock.mono,
                       boot_id=lambda: "b")
    for _ in range(3):
        store.add_sample(world.sample())
        world.tick(1)
    assert store.console_time() is not None
    limit[0] = math.nan
    assert store.console_time() is None
