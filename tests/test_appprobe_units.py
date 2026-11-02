"""Lane H2: the clock fit and the hush window record, in isolation."""

from __future__ import annotations

from pathlib import Path

import pytest

from threeds_mcp.appprobe.clock import U32, ClockFit
from threeds_mcp.appprobe.hush import FILE_NAME, HushEntry, HushStateError, HushWindows
from threeds_mcp.config import state_dir


# ------------------------------------------------------------------------------------------ the fit
def fit(**kw) -> ClockFit:
    return ClockFit(kw.pop("ppm", 200.0), kw.pop("margin_ms", 500.0), **kw)


def test_one_answer_bounds_the_offset_by_the_marker_start_and_the_time_it_was_seen():
    f = fit()
    f.observe(app_ms=50_000, t_go_ms=10_000.0, t_seen_ms=10_400.0)  # sampled between t_go and t_seen: offset in [39 600, 40 000]
    assert f.bounds(10_400.0) == (50_000 - 10_400.0, 50_000 - 10_000.0)
    assert f.uncertainty(10_400.0) == 400.0 and f.valid


def test_the_largest_lower_bound_and_smallest_upper_bound_win():
    f = fit()
    f.observe(50_000, 10_000.0, 10_400.0)  # offset in [39600, 40000]
    f.observe(50_500, 10_600.0, 10_700.0)  # offset in [39800, 39900]
    lo, hi = f.bounds(10_700.0)
    assert (lo, hi) == (39_800.0, 39_900.0)
    f.observe(51_000, 10_900.0, 11_300.0)  # [39700, 40100]: looser, changes nothing
    assert f.bounds(11_300.0)[1] - f.bounds(11_300.0)[0] <= 100.0 + 2 * 11_300 * 200 / 1e6


def test_bounds_widen_by_ppm_of_their_age():
    f = fit(ppm=200.0)
    f.observe(50_000, 10_000.0, 10_000.0)
    lo0, hi0 = f.bounds(10_000.0)
    lo1, hi1 = f.bounds(10_000.0 + 1_000_000.0)  # 1000 s later
    assert (lo0 - lo1) == pytest.approx(200.0) and (hi1 - hi0) == pytest.approx(200.0)


def test_bounds_that_cross_by_more_than_the_margin_mark_the_fit_crossed_for_good():
    f = fit(margin_ms=500.0)
    f.observe(50_000, 10_000.0, 10_100.0)  # offset ~ 40 000
    f.observe(50_300, 20_000.0, 20_100.0)  # an app clock 10 s behind: offset ~ 30 200, far below the old lower bound
    assert f.crossed and not f.valid
    f.observe(50_500, 30_000.0, 30_100.0)
    assert f.crossed  # crossing is sticky until reset
    f.reset()
    assert not f.crossed and f.bounds(0.0) is None and f.uncertainty(0.0) is None


def test_a_crossing_inside_the_margin_is_tolerated():
    f = fit(margin_ms=500.0)
    f.observe(50_000, 10_000.0, 10_000.0)
    f.observe(50_000 + 5_000 - 300, 15_000.0, 15_000.0)  # the clock is 300 ms slow over 5 s: inside the margin
    assert not f.crossed


def test_an_answer_cannot_be_seen_before_its_marker_started():
    with pytest.raises(ValueError):
        fit().observe(1, 10.0, 5.0)


def test_the_expiry_is_e_plus_the_lower_bound_masked_to_32_bits_and_zero_is_reported_as_zero():
    f = fit(ppm=0.0)
    f.observe(50_000, 10_000.0, 10_000.0)  # offset exactly 40 000
    assert f.expiry(20_000.0, 10_000.0) == 60_000  # app time at server time E = 20 000
    assert f.server_ms_at_least(60_000, 10_000.0) == pytest.approx(20_000.0)
    assert f.server_ms_at_most(60_000, 10_000.0) == pytest.approx(20_000.0)
    f2 = fit(ppm=0.0)
    f2.observe(5, 10_000.0, 10_000.0)  # offset -9 995
    assert f2.expiry(9_995.0, 10_000.0) == 0  # exactly 0: a marker cannot carry it for a non-hello, the caller sends a hello first
    f3 = fit(ppm=0.0)
    f3.observe(U32 - 100, 0.0, 0.0)
    assert f3.expiry(1_000.0, 0.0) == (U32 - 100 + 1_000) % U32
    with pytest.raises(ValueError):
        fit().expiry(1.0, 0.0)


def test_the_expiry_rounds_a_negative_sum_down_and_widens_the_bound_at_e_not_at_now():
    """Review m7: ``int()`` truncates toward zero (a negative sum would round UP, i.e. later: unsafe) and the lower bound is
    widened at the moment it is used (E), not at "now"."""
    f = fit(ppm=0.0)
    f.observe(0, 20.5, 20.5)  # offset -20.5
    assert f.expiry(10.0, 0.0) == U32 - 11  # floor(10 - 20.5) = -11, not int(-10.5) = -10
    g = fit(ppm=1_000.0)
    g.observe(50_000, 10_000.0, 10_000.0)  # offset exactly 40 000 at stamp 10 000
    assert g.expiry(20_000.0, 10_000.0) == 20_000 + 40_000 - 10  # widened by 1000 ppm of the 10 000 ms between the stamp and E
    assert g.expiry(20_000.0, 10_000.0) == g.expiry(20_000.0, 19_999.0)  # the "now" argument no longer matters


def test_a_slow_app_clock_is_the_unsafe_direction_and_a_fast_one_the_safe_direction():
    """The expiry is E + lo. A FAST app reaches it early (the request dies sooner than the server waits: safe); a SLOW app
    reaches it late (unsafe) - and that is exactly what the crossing detects over time."""
    f = fit()
    f.observe(1_000, 0.0, 0.0)
    exp = f.expiry(10_000.0, 0.0)
    fast = lambda server_ms: 1_000 + server_ms * 1.5  # noqa: E731
    slow = lambda server_ms: 1_000 + server_ms * 0.5  # noqa: E731
    assert fast(10_000.0) > exp and slow(10_000.0) < exp
    f.observe(int(slow(20_000.0)), 20_000.0, 20_000.0)
    assert f.crossed  # 10 s of a half-speed clock cannot hide


# ------------------------------------------------------------------------------------------ the hush record
class Wall:
    """The wall clock; ``mono`` moves with it (a constant offset) unless a test steps the wall alone."""

    def __init__(self) -> None:
        self.now = 1_000.0
        self.mono_offset = 500.0

    def __call__(self) -> float:
        return self.now

    def mono(self) -> float:
        return self.now - self.mono_offset


def windows() -> tuple[HushWindows, Wall]:
    wall = Wall()
    return HushWindows(state_dir(), wall, wall.mono, "boot-1"), wall


def test_begin_writes_the_entry_and_it_ends_by_itself():
    hush, wall = windows()
    assert hush.active("app") is None
    hush.begin("app", 42, 0xBEEF, 1_060.0)
    entry = hush.active("app")
    assert entry == HushEntry("app", 42, 0xBEEF, 1_060.0, 560.0, "boot-1")
    wall.now = 1_061.0
    assert hush.active("app") is None
    assert (state_dir() / FILE_NAME).is_file()


def test_the_record_survives_a_restart():
    hush, wall = windows()
    hush.begin("app", 42, None, 1_500.0)
    again = HushWindows(state_dir(), wall, wall.mono, "boot-1")
    assert again.active("app") is not None and again.active("other") is None


def test_begin_never_shortens_an_open_entry_of_the_same_pid_and_narrow_never_lengthens():
    hush, _ = windows()
    hush.begin("app", 42, None, 2_000.0)
    hush.begin("app", 42, None, 1_500.0)
    assert hush.active("app").until_wall == 2_000.0
    assert hush.narrow("app", 42, None, 1_800.0) and hush.active("app").until_wall == 1_800.0
    assert hush.narrow("app", 42, None, 1_900.0) and hush.active("app").until_wall == 1_800.0  # not lengthened
    hush.begin("app", 43, None, 1_700.0)  # another pid replaces the entry
    assert hush.active("app").pid == 43


def test_a_write_failure_on_begin_raises_and_on_narrow_keeps_the_pessimistic_entry(monkeypatch):
    hush, _ = windows()
    hush.begin("app", 42, None, 2_000.0)
    real = HushWindows._store

    def broken(self, entries):  # noqa: ANN001
        raise HushStateError("disk full")

    monkeypatch.setattr(HushWindows, "_store", broken)
    with pytest.raises(HushStateError):
        hush.begin("other", 7, None, 2_000.0)
    assert hush.narrow("app", 42, None, 1_200.0) is False
    monkeypatch.setattr(HushWindows, "_store", real)
    assert hush.active("app").until_wall == 2_000.0 and hush.active("other") is None


def test_an_unwritable_state_directory_fails_closed(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    hush = HushWindows(blocker / "sub", lambda: 1.0)  # the parent is a file
    with pytest.raises(HushStateError):
        hush.begin("app", 1, None, 100.0)


def test_an_unreadable_record_counts_as_a_window_for_every_app_longer_than_any_hush_and_is_never_rewritten():
    """Review m1: 600 s was shorter than a possible hush plus its overhead; and an unreadable item must not be rewritten
    (that would lose a real entry for good)."""
    hush, wall = windows()
    hush.fail_closed_s = 1_500.0
    path = state_dir() / FILE_NAME
    path.write_text("{not json")
    assert hush.active("anything") is not None
    wall.now += 601.0
    assert hush.active("anything") is not None  # the old 600 s window would have lapsed here
    wall.now += 898.0
    assert hush.active("anything") is not None
    wall.now += 2.0
    assert hush.active("anything") is None
    for call in (lambda: hush.begin("app", 1, None, wall.now + 100.0), lambda: hush.narrow("app", 1, None, wall.now + 1.0)):
        try:
            assert call() is False  # narrow refuses
        except HushStateError:
            pass  # begin refuses
    assert hush.observe_processes({"app": None}) == []
    assert path.read_text() == "{not json"
    # an unreadable ITEM (a real entry with a broken field) behaves the same
    path.unlink()
    assert hush.active("anything") is None  # a healthy (absent) record re-arms the fail-closed window for the next damage
    path.write_text('{"good": {"pid": 1, "nonce": null, "until_wall": 99999.0}, "bad": {"pid": "x"}}')
    assert hush.active("anything") is not None
    with pytest.raises(HushStateError):
        hush.begin("app", 1, None, wall.now + 100.0)
    assert "bad" in path.read_text() and "good" in path.read_text()
    assert hush.active("good") is not None  # the readable entry still counts for its own app


def test_a_forward_step_of_the_wall_clock_cannot_shorten_a_window_within_one_boot():
    """Review m2: the entry carries the monotonic end and the boot id; within one boot the later of the two counts."""
    hush, wall = windows()
    hush.begin("app", 42, None, 1_100.0)  # 100 s
    wall.now += 90.0  # a normal 90 s pass
    assert hush.remaining_s(hush.active("app")) == pytest.approx(10.0)
    wall.now = 5_000.0  # the Mac's wall clock jumps FORWARD by an hour, the monotonic clock does not
    wall.mono_offset += 3_910.0  # (mono = now - offset: still 90 s after begin)
    entry = hush.active("app")
    assert entry is not None and hush.remaining_s(entry) == pytest.approx(10.0)
    other_boot = HushWindows(state_dir(), wall, wall.mono, "boot-2")  # another boot: only the wall clock is believed
    assert other_boot.active("app") is None


def test_entries_are_dropped_when_another_tools_osdata_shows_another_pid_or_none():
    hush, _ = windows()
    hush.begin("a", 1, None, 5_000.0)
    hush.begin("b", 2, None, 5_000.0)
    hush.begin("c", 3, None, 5_000.0)
    assert hush.observe_processes({"a": 1, "b": 9, "c": None, "unrelated": 5}) == ["b", "c"]
    assert hush.active("a") is not None and hush.active("b") is None and hush.active("c") is None
    assert Path(state_dir() / FILE_NAME).read_text().count("pid") == 1
