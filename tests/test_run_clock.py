"""Lane W2: ClockStore (PLAN 3.9, 3.7, R2-m7) against a drifting fake clock."""

from __future__ import annotations

import json
import random
import stat
from pathlib import Path

import pytest

from tests.fakes.clock import FakeClock
from threeds_mcp.run import ClockStore
from threeds_mcp.run import clock as ck
from threeds_mcp.server.facade import ClockSample

MIN = 60.0


class World:
    """A host clock plus a console clock that is ``offset_ms`` ahead and drifts ``drift_ppm``."""

    def __init__(self, offset_ms: float = 5000.0, drift_ppm: float = 0.0) -> None:
        self.clock = FakeClock()
        self.offset_ms = offset_ms
        self.drift_ppm = drift_ppm
        self.boot = "boot-A"

    def store(self, path: Path, max_age_s: float = 30 * MIN) -> ClockStore:
        return ClockStore(path, max_age_s=max_age_s, wall=self.clock.wall, mono=self.clock.mono, boot_id=lambda: self.boot)

    def sample(self, source: str = "shot", noise_ms: float = 0.0) -> ClockSample:
        return ClockSample(self.offset_ms + noise_ms, source, self.clock.mono())

    def feed(self, store: ClockStore, count: int = 3, source: str = "shot", gap_s: float = 1.0) -> None:
        """Feed ``count`` samples ``gap_s`` apart (the fit needs three distinct ones); time ends at the last sample."""
        for index in range(count):
            store.add_sample(self.sample(source))
            if index + 1 < count:
                self.tick(gap_s)

    def tick(self, seconds: float) -> None:
        self.clock.advance(seconds)
        self.offset_ms += seconds * self.drift_ppm / 1000.0


def test_no_samples_means_no_estimate(tmp_path):
    world = World()
    store = world.store(tmp_path)
    assert store.console_time() is None and store.window_ms() is None


def test_estimate_is_host_wall_plus_offset_and_ages(tmp_path):
    world = World(offset_ms=5000)
    store = world.store(tmp_path)
    world.feed(store, source="gdb")
    world.tick(100)
    est = store.console_time()
    assert est is not None and est.source == "gdb"
    assert est.utc == pytest.approx(world.clock.wall() + 5.0) and est.age_s == pytest.approx(100)


def test_none_when_the_newest_sample_is_older_than_max_age_and_age_counts_from_the_last_good_sample(tmp_path):
    world = World()
    store = world.store(tmp_path, max_age_s=10 * MIN)
    world.feed(store)
    world.tick(9 * MIN)
    world.feed(store)  # refreshed: age restarts from here
    world.tick(9 * MIN)
    assert store.console_time() is not None  # 18 min since the first, 9 since the last
    world.tick(2 * MIN)
    assert store.console_time() is None


def test_max_age_may_be_a_live_calibration_value(tmp_path):
    world = World()
    limit = [5 * MIN]
    store = world.store(tmp_path, max_age_s=lambda: limit[0])
    world.feed(store)
    world.tick(6 * MIN)
    assert store.console_time() is None


def test_no_estimate_and_no_window_until_three_samples_then_the_floor(tmp_path):
    world = World()
    store = world.store(tmp_path)
    store.add_sample(world.sample())
    assert store.console_time() is None and store.window_ms() is None
    world.tick(1)
    store.add_sample(world.sample())
    assert store.console_time() is None and store.window_ms() is None
    world.tick(1)
    store.add_sample(world.sample())  # three identical samples: residuals 0, so exactly the floor
    assert store.window_ms() == ck.MIN_HALF_WINDOW_MS == 50.0
    assert ck.MIN_INLIERS == 3


def test_window_follows_the_largest_inlier_residual(tmp_path):
    world = World()
    store = world.store(tmp_path)
    for noise in (-80.0, 0.0, 80.0):
        store.add_sample(world.sample(noise_ms=noise))
        world.tick(1)
    assert store.window_ms() == pytest.approx(80.0, abs=1.0)  # 80 ms of residual (+ 0.2 ms: 1 s of drift bound)


def test_uncertainty_widens_the_window(tmp_path):
    world = World()
    store = world.store(tmp_path)
    for _ in range(3):
        store.add_sample(world.sample(), uncertainty_ms=17.0)
        world.tick(1)
    assert store.window_ms() == pytest.approx(ck.MIN_HALF_WINDOW_MS + 17.0 + ck.DRIFT_BOUND_PPM / 1000.0)


def test_offset_drift_is_tracked_and_stays_inside_the_window(tmp_path):
    world = World(offset_ms=5000, drift_ppm=40)  # 40 us per second
    rnd = random.Random(1)
    store = world.store(tmp_path)
    for _ in range(12):
        store.add_sample(world.sample(noise_ms=rnd.uniform(-5, 5)))
        world.tick(120)
    est = store.console_time()
    assert est is not None
    err_ms = abs((est.utc - world.clock.wall()) * 1000.0 - world.offset_ms)
    assert err_ms <= store.window_ms()


def test_a_jump_restarts_the_fit_only_when_two_samples_agree(tmp_path):
    world = World(offset_ms=5000)
    store = world.store(tmp_path)
    for _ in range(4):
        store.add_sample(world.sample())
        world.tick(10)
    world.offset_ms += 3_600_000  # someone set the console clock an hour ahead
    store.add_sample(world.sample())  # one far sample: quarantined, the old fit stays
    assert store.sample_count() == 4
    world.tick(10)
    store.add_sample(world.sample())  # a second one agrees: the clock really moved
    assert store.sample_count() == 2 and store.window_ms() is None
    world.tick(10)
    store.add_sample(world.sample())
    est = store.console_time()
    assert est is not None and (est.utc - world.clock.wall()) * 1000.0 == pytest.approx(world.offset_ms)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), 1e15, -1e15, ck.MAX_ABS_OFFSET_MS * 2])
def test_non_finite_or_absurd_offsets_are_rejected(tmp_path, bad):
    world = World()
    store = world.store(tmp_path)
    with pytest.raises(ValueError):
        store.add_sample(world.sample(noise_ms=0.0).__class__(bad, "shot", world.clock.mono()))
    assert store.sample_count() == 0 and not (tmp_path / "clock.json").exists()


def test_future_or_stale_sample_times_are_rejected(tmp_path):
    world = World()
    store = world.store(tmp_path, max_age_s=MIN)
    with pytest.raises(ValueError):
        store.add_sample(ClockSample(1.0, "shot", world.clock.mono() + 5))
    with pytest.raises(ValueError):
        store.add_sample(ClockSample(1.0, "shot", world.clock.mono() - 2 * MIN))


def test_file_has_the_documented_fields_and_mode(tmp_path):
    world = World()
    store = world.store(tmp_path)
    world.feed(store, source="gdb")
    path = tmp_path / "clock.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    doc = json.loads(path.read_text())
    assert doc["taken_utc"].endswith("Z") and doc["source"] == "gdb" and doc["boot_id"] == "boot-A"
    assert doc["samples"][0]["skew"] == pytest.approx(world.clock.wall() - world.clock.mono() )
    assert doc["samples"][0]["offset_ms"] == 5000.0 and doc["samples"][0]["at_wall"] > 0
    assert not list(tmp_path.glob("*.tmp"))


def test_reload_in_the_same_boot_keeps_the_samples(tmp_path):
    world = World()
    world.feed(world.store(tmp_path), source="shot")
    world.tick(60)
    again = world.store(tmp_path)
    est = again.console_time()
    assert est is not None and est.age_s == pytest.approx(60 + 0)  # the newest sample was taken at the last feed


def test_reload_after_a_reboot_never_uses_the_old_monotonic_time(tmp_path):
    world = World()
    world.feed(world.store(tmp_path), source="shot")
    world.tick(5 * MIN)
    world.boot = "boot-B"
    world.clock._base_mono = 3.0  # the new boot's monotonic clock restarted near zero
    again = world.store(tmp_path)
    est = again.console_time()
    assert est is not None and est.age_s == pytest.approx(5 * MIN)  # aged by the wall anchor, not by mono
    assert again._samples[0].at_mono is None


def test_reload_after_a_reboot_drops_samples_older_than_max_age(tmp_path):
    world = World()
    world.feed(world.store(tmp_path, max_age_s=10 * MIN))
    world.tick(11 * MIN)
    world.boot = "boot-B"
    assert world.store(tmp_path, max_age_s=10 * MIN).console_time() is None


def test_unknown_boot_id_falls_back_to_the_wall_anchor(tmp_path):
    world = World()
    world.boot = "unknown"
    world.feed(world.store(tmp_path))
    world.tick(60)
    again = world.store(tmp_path)
    assert again._samples[0].at_mono is None and again.console_time().age_s == pytest.approx(60)


def test_a_stored_sample_from_the_hosts_future_is_dropped(tmp_path):
    world = World()
    world.store(tmp_path).add_sample(world.sample())
    world.clock.base_wall -= 3600  # the host clock was set back an hour
    world.boot = "boot-B"
    assert world.store(tmp_path).console_time() is None


@pytest.mark.parametrize(
    "content",
    ["not json", "[]", '"x"', "{}", json.dumps({"schema": 1, "boot_id": "boot-A", "samples": [{"offset_ms": "x"}]}),
     json.dumps({"schema": 1, "boot_id": "boot-A", "samples": [{"offset_ms": 1e30, "source": "s", "at_wall": 1}]}),
     json.dumps({"schema": 99, "boot_id": "boot-A", "samples": []}), "\x00\x01"],
)
def test_corrupt_clock_json_starts_empty_and_says_why(tmp_path, content):
    (tmp_path / "clock.json").write_text(content)
    world = World()
    store = world.store(tmp_path)
    assert store.console_time() is None and store.sample_count() == 0
    assert "corrupt" in store.load_problem
    store.add_sample(world.sample())  # and recovers by overwriting
    assert json.loads((tmp_path / "clock.json").read_text())["samples"]


def test_unreadable_clock_json_is_reported(tmp_path):
    (tmp_path / "clock.json").mkdir()
    store = World().store(tmp_path)
    assert "unreadable" in store.load_problem


def test_save_failure_keeps_the_model_and_is_reported(tmp_path):
    world = World()
    blocker = tmp_path / "state"
    blocker.write_text("a file where the directory should be")
    store = world.store(blocker)
    world.feed(store)
    assert store.console_time() is not None and "not saved" in store.save_error


def test_boot_id_default_reads_a_string():
    assert isinstance(ck.system_boot_id(), str) and ck.system_boot_id()


def test_sample_list_is_capped(tmp_path):
    world = World()
    store = world.store(tmp_path)
    for _ in range(ck.MAX_SAMPLES + 5):
        store.add_sample(world.sample())
        world.tick(1)
    assert store.sample_count() == ck.MAX_SAMPLES


def test_forget_drops_the_model_so_three_new_samples_are_right_at_once(tmp_path):
    """Red when samples from before a clock set still shape the estimate, here or after a reload."""
    world = World()
    store = world.store(tmp_path)
    for _ in range(4):
        store.add_sample(world.sample())
        world.clock.advance(10)
    store.forget()
    assert store.sample_count() == 0 and world.store(tmp_path).sample_count() == 0
    world.offset_ms += 3_600_000
    for _ in range(3):
        store.add_sample(world.sample(noise_ms=0.0))
        world.clock.advance(10)
    est = store.console_time()
    assert est is not None and (est.utc - world.clock.wall()) * 1000.0 == pytest.approx(world.offset_ms, abs=50)
