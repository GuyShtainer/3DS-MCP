import re
import struct
import zlib

import pytest
from probe_fakes import G_FRAME_ADDR, G_LAST_SHOT_ADDR, SHOT_DIR

from probe import shot
from probe.rsp import RspClient
from probe.shot import MacroError, ShotConfig, ShotMacro

COMBO = ("L", "Y")


def build(rig, tmp_path, *, inert=True, fixed=False, closed_check=None, **config):
    client = RspClient("127.0.0.1", 4002, connect=rig.connect)

    def g_ms():
        return struct.unpack("<I", client.read_memory(G_FRAME_ADDR + 4, 4))[0]

    def g_frame():
        return struct.unpack("<I", client.read_memory(G_FRAME_ADDR, 4))[0]

    def last_shot():
        raw = client.read_memory(G_LAST_SHOT_ADDR, 44)
        return struct.unpack("<I", raw[:4])[0] // 2, raw[4:].rstrip(b"\0").decode()

    model = shot.bootstrap_clock(g_ms, rig.clock)
    macro = ShotMacro(guard=rig.guard, vfile=client.vfile, clock=rig.clock,
                      config=ShotConfig(COMBO, combo_inert=inert, fixed_wait=fixed, **config),
                      model=model, run_dir=tmp_path / "run", read_g_frame=g_frame,
                      closed_check=closed_check, read_last_shot=last_shot)
    macro.client = client
    return macro


def test_stem_format_and_inverse():
    stem = shot.shot_name_stem(3_900_000_000_123)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.\d{3}", stem)
    assert ShotMacro._name_ms(stem) == 3_900_000_000_123


def test_hold_time_formula():
    assert shot.b_hold_ms(1000) == 1700
    assert shot.b_hold_ms(5000) == 2000          # capped at one 2000 ms step
    assert shot.b_hold_ms(100, floor_ms=900) == 900
    assert shot.b_hold_ms(1500, floor_ms=100) == 2000


def test_clock_bootstrap_matches_console(rig, tmp_path):
    macro = build(rig, tmp_path)
    assert abs(macro.model.offset_ms - rig.console.offset_ms) < 6
    assert macro.model.rtt_ms >= 2.0


def test_full_macro_wide_then_narrow(rig, tmp_path):
    macro = build(rig, tmp_path)
    first = macro.take("one")
    assert first.ok and first.closed and not first.recovered
    assert first.window_ms == shot.WIDE_WINDOW_MS
    assert first.hold_ms == shot.b_hold_ms(shot.DEFAULT_CONVERT_WRITE_MS)
    assert 280 < first.delay_ms < 360
    for index in range(2, 6):
        result = macro.take(f"s{index}")
        assert result.ok, result.note
    assert result.window_ms < 100                      # narrowed to 3 sigma + 20 ms
    assert len(macro.seen_names) == 5
    names = sorted(p.name for p in (tmp_path / "run").glob("shot-01_*"))
    assert names == ["shot-01_bot.bmp", "shot-01_bot.png", "shot-01_top.bmp", "shot-01_top.png"]
    png = (tmp_path / "run" / "shot-01_top.png").read_bytes()
    assert png.startswith(b"\x89PNG") and zlib.decompress(png[png.index(b"IDAT") + 4:png.index(b"IEND") - 8])


def test_only_own_shots_are_deleted_and_foreign_untouched(rig, tmp_path):
    foreign = "-".join(["1999", "01", "01_00", "00", "00.000"])   # a name from some other run
    rig.console.shot_files[f"{SHOT_DIR}/{foreign}_top.bmp"] = (0.0, b"foreign")
    macro = build(rig, tmp_path)
    for _ in range(2):
        assert macro.take("x").ok
    unlinked = rig.console.unlinked
    assert len(unlinked) == 4 and all(any(s in path for s in macro.seen_names) for path in unlinked)
    assert not any("1999" in path for path in unlinked)


def test_seen_name_is_never_accepted(rig, tmp_path):
    macro = build(rig, tmp_path)
    stale = rig.console.stem_at(rig.clock.mono() + 0.35)
    rig.console.shot_files[f"{SHOT_DIR}/{stale}_top.bmp"] = (0.0, b"stale")
    macro.seen_names.add(stale)
    result = macro.take("with-stale")
    assert result.ok and result.top_name != stale


class TwoHitsVfile:
    """exists_many reports two unseen names in one chunk."""

    def exists_many(self, paths):
        return [True, True] + [False] * (len(paths) - 2)


def test_two_unseen_hits_in_one_chunk_is_ambiguous_and_stops(rig, tmp_path):
    macro = build(rig, tmp_path)
    macro.vfile = TwoHitsVfile()
    result = shot.ShotResult("ok")
    center = macro.model.console_ms(rig.clock.wall()) - 200
    assert macro._find_top(center, 500, result) is None
    assert result.status == "ambiguous" and result.must_stop


def test_missed_combo_sends_nothing_more(rig, tmp_path):
    rig.console.ignore_next_combo = 1
    macro = build(rig, tmp_path)
    result = macro.take("missed")
    assert result.status == "missed" and not result.must_stop
    assert len(rig.guard.plays) == 1                     # no B ever sent


def test_short_hold_misses_the_write_then_recovery_closes(rig, tmp_path):
    macro = build(rig, tmp_path)
    macro.max_convert_write_ms = 100                     # T = 350 ms, shorter than the 600 ms write
    macro.delays_ms = [323.0, 324.0, 325.0]              # narrow window: B starts right after _bot
    result = macro.take("short")
    assert result.ok and result.recovered and result.hold_ms == 350
    assert any(line.endswith("ignored-during-write") for _, line in rig.console.menu_log)
    assert macro.max_convert_write_ms > 100              # grows after a miss
    assert rig.guard.plays[-1] == [{"buttons": ["B"], "ms": shot.RECOVERY_B_MS}]


def test_held_b_is_seen_at_write_end_without_recovery(rig, tmp_path):
    macro = build(rig, tmp_path)
    result = macro.take("held")
    assert not result.recovered
    played = rig.guard.plays[1]
    assert [s["ms"] for s in played] == [result.hold_ms, shot.NEUTRAL_AFTER_B1_MS, shot.B2_HOLD_MS]
    assert played[1]["buttons"] == []


def test_stuck_open_stops_after_one_recovery_b(rig, tmp_path):
    rig.console.b_closes = False
    macro = build(rig, tmp_path)
    result = macro.take("stuck")
    assert result.status == "stuck_open" and result.must_stop
    assert len([p for p in rig.guard.plays if p == [{"buttons": ["B"], "ms": 100}]]) == 1
    assert not (tmp_path / "run" / "shot-01_top.bmp").exists()   # nothing pulled from a stuck menu


def test_outside_test_app_open_menu_stops_without_sending_b(rig, tmp_path):
    macro = build(rig, tmp_path, inert=False)
    macro.delays_ms = [325.0, 326.0, 324.0]              # calibrated, so no wide window needed
    macro.max_convert_write_ms = 100
    result = macro.take("home")
    assert result.status == "open_stop" and result.must_stop and not result.recovered
    assert rig.guard.plays[-1][0]["buttons"] == ["B"] and len(rig.guard.plays) == 2


def test_uncalibrated_wide_window_refused_outside_test_app(rig, tmp_path):
    macro = build(rig, tmp_path, inert=False)
    with pytest.raises(MacroError):
        macro.take("nope")
    assert rig.guard.plays == []


def test_fixed_wait_mode_for_row_6(rig, tmp_path):
    macro = build(rig, tmp_path, fixed=True)
    macro.seed_result_lines(300, 700)
    before = rig.clock.mono()
    result = macro.take("fixed")
    assert result.ok and result.hold_ms == shot.FIXED_B1_MS
    assert [s["ms"] for s in rig.guard.plays[1]] == [500, 300, 100]
    assert rig.clock.mono() - before > 3.0
    assert macro.max_convert_write_ms == 1000


def test_slider_recorded_and_right_eye_deleted(rig, tmp_path):
    rig.console.slider_up = True
    macro = build(rig, tmp_path)
    result = macro.take("3d")
    assert result.slider_up is True
    assert any(path.endswith("_top_right.bmp") for path in rig.console.unlinked)


def test_pull_disabled_leaves_files_and_records_them(rig, tmp_path):
    macro = build(rig, tmp_path, pull=False)
    result = macro.take("nopull")
    assert result.ok and len(result.left_on_sd) == 2 and rig.console.unlinked == []


def test_injected_closed_check_and_last_shot_match(rig, tmp_path):
    calls = []
    macro = build(rig, tmp_path, closed_check=lambda: calls.append(1) or True)
    result = macro.take("injected")
    assert result.ok and calls == [1] and result.last_shot_match is True


def test_guard_refusal_is_reported(rig, tmp_path):
    rig.guard.fail_next = 1
    macro = build(rig, tmp_path)
    assert macro.take("refused").status == "play_failed"


def test_needs_some_closed_check(rig, tmp_path):
    with pytest.raises(MacroError):
        ShotMacro(guard=rig.guard, vfile=None, clock=rig.clock, config=ShotConfig(COMBO),
                  model=shot.ClockModel(0.0), run_dir=tmp_path)


def test_window_scan_uses_pipelined_stats_only(rig, tmp_path):
    macro = build(rig, tmp_path)
    macro.take("x")
    opened = [line for line in rig.stub.log if line.startswith("vFile:open")]
    assert len(opened) == 2        # only the two pulls (top and bot) ever open a file
