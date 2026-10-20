"""Regression tests for the opus review of the integrated guard and probe tree (fix round 3).

Each test failed on the tree before the fix: the fakes now model the test app's once-a-second folder scan
(a shot is published after the menu resumes) and a dead process (``m`` answers an error).
"""
from __future__ import annotations

import dataclasses
import struct

import pytest
from probe_fakes import FakeStub
from test_probe_scripts import SYMS, Env, calibrate, clear_census  # noqa: F401  (fixtures and helpers)
from test_probe_shot import build

from probe import _b_api, runenv, shot
from probe.rsp import RspError
from probe.scripts import _common as c
from probe.scripts import p01_count, p01b_drill, p02a_default_combo, p02b_census, p08_fbi


@pytest.fixture
def env(rig, tmp_path):
    runenv.config_dir().mkdir(parents=True, exist_ok=True)
    (runenv.config_dir() / "console.toml").write_text('combo = "L+Y"\n')
    return Env(rig, tmp_path)


def outside(macro, **changes):
    return macro.with_config(dataclasses.replace(macro.cfg, combo_inert=False, **changes), closed_check=lambda: True)


# ---- M-D2: the g_shot ground truth waits for the app's scan --------------------------------------
def test_last_shot_ground_truth_survives_the_apps_scan_cadence(rig, tmp_path):
    macro = build(rig, tmp_path)
    results = [macro.take(f"s{i}") for i in range(6)]
    assert all(r.ok for r in results), [(r.status, r.note) for r in results]
    assert [r.last_shot_match for r in results] == [True] * 6
    assert len(macro.delays_ms) >= 3
    assert all(not r.left_on_sd for r in results), "own shots left on the SD as 'not attributable'"


def test_census_home_context_can_run_after_test_app_shots(rig, tmp_path):
    macro = build(rig, tmp_path)
    for i in range(10):
        macro.take(f"t{i}")
    assert outside(macro).take("home-1").ok          # raised "uncalibrated wide window" before the fix


def test_a_shot_the_app_never_reports_is_no_proof_and_no_contradiction(rig, tmp_path):
    rig.console.scan_delay_s = 60.0                  # the app does not publish within the wait
    macro = build(rig, tmp_path)
    result = macro.take("x")
    assert result.ok and result.last_shot_match is None
    assert result.left_on_sd                         # wide window + no proof: not attributable, left on the SD


# ---- M-D3: a closed test app is not an error ---------------------------------------------------------
def test_fbi_context_shot_survives_a_closed_test_app(rig, tmp_path):
    macro = build(rig, tmp_path)
    for i in range(3):
        assert macro.take(f"t{i}").ok
    rig.console.process_alive = False                # the user closed the test app to open FBI
    with pytest.raises(RspError):
        macro._read_last_shot()                      # the fake now answers E01 like Luma
    result = outside(macro).take("fbi_main-1")       # a raising reader counts as no reader
    assert result.ok and result.last_shot_match is None


def test_p02b_detaches_before_the_first_context_outside_the_test_app(env):
    env.answers = {"Did the screen change": "n", "Did either B": "n"}
    env.rig.console.combo = frozenset({"L", "Y"})
    real_say = env.say

    def say(text):
        real_say(text)
        if "Context home" in text:
            env.rig.console.process_alive = False    # gone as soon as the user leaves the test app

    env.say = say
    argv = env.argv("--contexts", "test_app,home")
    assert p02b_census.main(argv, env.deps()) == 0
    data = env.result("p02b_census")
    assert data["allowed_contexts"] == ["test_app", "home"] and "detach_error" not in data


def test_p02b_asks_the_user_to_confirm_the_console_combo_before_the_first_outside_shot(env):
    env.answers = {"Did the screen change": "n", "Did either B": "n"}
    assert p02b_census.main(env.argv("--contexts", "test_app,home"), env.deps()) == 0
    texts = [t for t in env.said if "EXACTLY" in t]
    assert texts and "L+Y" in texts[0]
    assert env.said.index(texts[0]) > max(i for i, t in enumerate(env.said) if "Context test_app" in t)


def test_census_context_fails_when_b_reached_the_screen(env):
    env.answers = {"Did the screen change": "n", "Did either B": "y"}
    assert p02b_census.main(env.argv("--contexts", "test_app"), env.deps()) == 0
    assert env.result("p02b_census")["allowed_contexts"] == []


def test_human_closed_check_reads_no_app_memory(env):
    probe = c.Probe("x", __import__("argparse").Namespace(
        host="127.0.0.1", run_dir=str(env.run_dir), ir_port=4950, gdb_port=4000, vfile_port=4002, debug=False),
        env.deps())
    vclient = probe.vfile_client()
    mem = c.AppMemory(None, {})
    (env.run_dir).mkdir(parents=True, exist_ok=True)
    (env.run_dir / "clock.json").write_text('{"offset_ms": 0.0}')
    macro = c.make_macro(probe, vclient, mem, combo_inert=False, closed_check=lambda: True)
    assert macro._read_g_frame is None and macro._read_last_shot is None


# ---- M-S2 / M-S1 ---------------------------------------------------------------------------------------------
def test_non_inert_macro_refuses_a_combo_outside_one_shoulder_plus_y(rig, tmp_path):
    macro = build(rig, tmp_path)
    for i in range(3):
        assert macro.take(f"t{i}").ok
    home = macro.with_config(dataclasses.replace(macro.cfg, combo=("L", "DOWN", "SELECT"), combo_inert=False),
                             closed_check=lambda: True)
    before = len(rig.guard.plays)
    with pytest.raises(shot.MacroError):
        home.take("home-1")
    assert len(rig.guard.plays) == before


def test_the_default_combo_is_still_fine_in_the_inert_test_app(rig, tmp_path):
    rig.console.combo = frozenset(runenv.DEFAULT_COMBO)
    macro = build(rig, tmp_path)
    macro.cfg = dataclasses.replace(macro.cfg, combo=runenv.DEFAULT_COMBO)
    assert macro.take("d").ok


def test_setup_then_p02a_uses_the_rosalina_default_combo(rig, env):
    from threeds_mcp import cli
    (runenv.config_dir() / "console.toml").unlink()
    assert cli.main(["setup", "--host", "127.0.0.1"]) == 0
    assert runenv.combo_from_config() == ("L", "DOWN", "SELECT")


def test_p02a_plays_the_default_combo_even_when_console_toml_says_otherwise(env):
    env.rig.console.combo = frozenset(runenv.DEFAULT_COMBO)
    assert p02a_default_combo.main(env.argv(), env.deps()) == 0
    assert env.rig.guard.plays[0][0]["buttons"] == list(runenv.DEFAULT_COMBO)


def test_p08_asks_the_combo_confirmation_before_any_input(env):
    calibrate(env)
    plays = len(env.rig.guard.plays)
    seen = []
    real = env.say
    env.say = lambda t: (real(t), seen.append((t, len(env.rig.guard.plays) - plays)))
    env.answers = {"touch x": "100", "touch y": "120", "Marked Close point": "100 120"}
    assert p08_fbi.main(env.argv("--stage", "close", "--close-x", "100", "--close-y", "120"), env.deps()) == 0
    first = next(n for t, n in seen if "EXACTLY" in t)
    assert first == 0


# ---- M-T0 / before_close -------------------------------------------------------------------------------------
def test_a_zero_or_missing_reading_never_seeds_T(rig, tmp_path):
    macro = build(rig, tmp_path)
    with pytest.raises(shot.MacroError):
        macro.seed_result_lines(0.0, 0.0)
    with pytest.raises(shot.MacroError):
        macro.seed_result_lines(900.0, 20_000.0)
    assert macro.max_convert_write_ms == shot.DEFAULT_CONVERT_WRITE_MS


def test_growth_after_a_miss_never_multiplies_a_tiny_value(rig, tmp_path):
    macro = build(rig, tmp_path, closed_check=lambda: False)
    macro.max_convert_write_ms = 0.0
    macro.take("x")                                   # the closed check fails: growth runs
    assert shot.b_hold_ms(macro.max_convert_write_ms) > 1000


def test_p02a_asks_the_times_before_any_b_and_none_after_a_miss(env):
    env.rig.console.combo = frozenset(runenv.DEFAULT_COMBO)
    at_prompt = []
    real_ask = env.ask

    def ask(prompt):
        if "converting" in prompt:
            at_prompt.append(len(env.rig.guard.plays))
        return real_ask(prompt)

    env.ask = ask
    assert p02a_default_combo.main(env.argv(), env.deps()) == 0
    assert at_prompt == [1, 3, 5]                     # asked after combo+A only, before each closing script
    closing = env.rig.guard.plays[1]
    assert [(s["buttons"], s["ms"]) for s in closing] == [(["B"], 500), ([], 300), (["B"], 100)]
    assert env.result("p02a_default_combo")["seeded_T_ms"] >= 1000


def test_p02a_stop_at_the_times_sends_no_b(env):
    env.rig.console.combo = frozenset(runenv.DEFAULT_COMBO)
    env.answers = {"converting": "stop"}
    assert p02a_default_combo.main(env.argv(), env.deps()) == 1
    assert len(env.rig.guard.plays) == 1


def test_p02a_asks_no_times_after_a_missed_shot(env):
    env.rig.console.combo = frozenset({"L", "Y"})     # the console does not hear the default combo
    assert p02a_default_combo.main(env.argv(), env.deps()) == 0
    assert not any("converting" in p for p in env.prompts)
    data = env.result("p02a_default_combo")
    assert data["seeded_T_ms"] == shot.b_hold_ms(shot.DEFAULT_CONVERT_WRITE_MS)


def test_p02a_unparsable_readings_do_not_seed_T(env):
    env.rig.console.combo = frozenset(runenv.DEFAULT_COMBO)
    env.answers = {"converting": "1,2 s"}
    assert p02a_default_combo.main(env.argv(), env.deps()) == 0
    assert env.result("p02a_default_combo")["seeded_T_ms"] == shot.b_hold_ms(shot.DEFAULT_CONVERT_WRITE_MS)


# ---- M-C1 ---------------------------------------------------------------------------------------------------------
def test_stale_clock_model_is_refused_before_input_outside_the_test_app(rig, tmp_path):
    macro = build(rig, tmp_path)
    for i in range(3):
        assert macro.take(f"t{i}").ok
    macro.model.taken_utc -= 2 * 3600
    before = len(rig.guard.plays)
    with pytest.raises(shot.MacroError):
        outside(macro).take("fbi-1")
    assert len(rig.guard.plays) == before
    assert macro.take("still-fine-in-the-test-app").ok


def test_clock_json_keeps_the_time_it_was_taken(env):
    from probe.scripts import p03_gdb_clock
    assert p03_gdb_clock.main(env.argv("--build-id", "TESTBUILD1"), env.deps()) == 0
    import json
    assert json.loads((env.run_dir / "clock.json").read_text())["taken_utc"] > 0


# ---- M-F1 ---------------------------------------------------------------------------------------------------------
def test_p01_count_stops_when_edges_stop_growing(env):
    plays = []
    real = env.rig.guard.play

    def play(script):
        plays.append(1)
        if len(plays) == 2:
            env.rig.console.app_in_front = False      # the app is gone: the presses go elsewhere
        return real(script)

    env.rig.guard.play = play
    assert p01_count.main(env.argv("--phase", "sweep", "--presses", "600", "--pairs", "50/50"), env.deps()) == 1
    assert "stopped growing" in env.result("p01_count-sweep")["outcome"]
    assert len(plays) == 2          # the chunk the gone app ignored, then the stop


# ---- minors ---------------------------------------------------------------------------------------------------------
def test_slider_state_is_recorded_even_when_the_menu_will_not_close(rig, tmp_path):
    rig.console.slider_up = True
    macro = build(rig, tmp_path, closed_check=lambda: False)
    result = macro.take("x")
    assert result.status == "stuck_open" and result.slider_up is True


def test_census_pass_needs_b_not_to_have_reached_the_screen():
    assert "b_reached" in __import__("inspect").getsource(p02b_census.run)


def test_raw_hold_handles_a_suspend_signal(env, monkeypatch):
    import signal
    seen = []
    real = signal.signal
    monkeypatch.setattr(signal, "signal", lambda n, h: (seen.append(n), real(n, h))[1])
    probe = c.Probe("x", __import__("argparse").Namespace(
        host="127.0.0.1", run_dir=str(env.run_dir), ir_port=4950, gdb_port=4000, vfile_port=4002, debug=False),
        env.deps())
    p01b_drill.raw_hold(probe)
    assert signal.SIGTSTP in seen and signal.SIGTERM in seen
    assert struct.unpack("<5I", env.udp[-1][0]) == struct.unpack("<5I", _b_api.ir.neutral_packet())
