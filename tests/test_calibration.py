"""The calibration loader: defaults, safety ranges (edges), flags, inert."""

import pytest

from tests.fakes.calibration import loaded
from threeds_mcp.calibration import FLAG_NAMES, PARAM_SPECS, load_calibration


def test_no_file_is_inert(isolated_env):
    cal = load_calibration()
    assert cal.inert and "no calibration file" in cal.reason
    assert cal.param("press_hold_ms") == 120 and cal.flag("camera") is False


def test_empty_file_is_accepted_with_defaults(isolated_env):
    cal = loaded(isolated_env / "st", "")
    assert not cal.inert and cal.reason == ""
    assert all(v["source"] == "default" for v in cal.describe()["params"].values())
    assert not any(cal.flag(n) for n in FLAG_NAMES)


def _edges(spec):
    """(value, accepted) pairs at and just outside each bound."""
    step = 1 if spec.integer else 0.001
    cases = []
    if spec.low is not None:
        cases += [(spec.low, True), (spec.low - step, False)]
    if spec.high is not None:
        cases += [(spec.high, True), (spec.high + step, False)]
    return cases


@pytest.mark.parametrize("name", sorted(PARAM_SPECS))
def test_every_parameter_edge(name, isolated_env):
    spec = PARAM_SPECS[name]
    assert spec.low is not None or spec.high is not None
    for value, accepted in _edges(spec):
        cal = loaded(isolated_env / "st", f"[params]\n{name} = {value}\n")
        assert cal.inert is (not accepted), (name, value, cal.reason)
        if accepted:
            assert cal.param(name) == value
            assert cal.describe()["params"][name]["source"] == "file"
        else:
            assert "safety range" in cal.reason and name in cal.reason


def test_defaults_are_inside_their_ranges():
    for spec in PARAM_SPECS.values():
        assert spec.low is None or spec.default >= spec.low
        assert spec.high is None or spec.default <= spec.high


@pytest.mark.parametrize("body, fragment", [
    ("[params]\nnot_a_param = 1\n", "unknown parameter"),
    ("[params]\npress_hold_ms = true\n", "must be a number"),
    ("[params]\npress_hold_ms = \"120\"\n", "must be a number"),
    ("[params]\npress_hold_ms = 120.5\n", "whole number"),
    ("[params]\nvfile_timeout_s = nan\n", "not finite"),
    ("[mystery]\nx = 1\n", "unknown top-level"),
    ("[flags.not_a_flag]\non = true\n", "unknown flag"),
    ("[flags]\ncamera = true\n", "must be a table"),
    ("[flags.camera]\non = true\nextra = 1\n", "unknown keys"),
    ("this is = not toml [", "not valid TOML"),
])  # fmt: skip
def test_malformed_files_refuse_the_whole_file(body, fragment, isolated_env):
    cal = loaded(isolated_env / "st", body)
    assert cal.inert and fragment in cal.reason


def test_one_bad_value_refuses_everything_even_good_ones(isolated_env):
    cal = loaded(isolated_env / "st", "[params]\npress_hold_ms = 100\nhalt_budget_s = 3\n")
    assert cal.inert and cal.param("press_hold_ms") == 120  # the good value is not applied either


def test_flag_needs_literal_true_and_cleared(isolated_env):
    st = isolated_env / "st"
    on = loaded(st, '[flags.camera]\non = true\ncleared = "RESULTS.md 2026-10-25"\n')
    assert not on.inert and on.flag("camera") and on.describe()["flags"]["camera"]["cleared"] == "RESULTS.md 2026-10-25"
    for body in (
        "[flags.camera]\non = true\n",                                       # no cleared
        '[flags.camera]\non = true\ncleared = ""\n',                         # empty
        '[flags.camera]\non = true\ncleared = "yes"\n',                      # wrong shape
        '[flags.camera]\non = true\ncleared = "RESULTS.md soon"\n',          # no date
        '[flags.camera]\non = "true"\ncleared = "RESULTS.md 2026-10-25"\n',  # string, not literal true
        '[flags.camera]\non = 1\ncleared = "RESULTS.md 2026-10-25"\n',       # int, not literal true
        '[flags.camera]\non = false\ncleared = "RESULTS.md 2026-10-25"\n',
        '[flags.camera]\ncleared = "RESULTS.md 2026-10-25"\n',               # no `on`
    ):
        cal = loaded(st, body)
        assert not cal.inert and cal.flag("camera") is False, body
    note = loaded(st, "[flags.camera]\non = true\n").describe()["flags"]["camera"]["note"]
    assert "without cleared" in note


def test_digest_changes_with_the_file(isolated_env):
    a = loaded(isolated_env / "st", "")
    b = loaded(isolated_env / "st", "[params]\nconfirm_bound_s = 30\n")
    assert a.digest != b.digest and len(a.digest) == 64


def test_tested_luma_needs_a_versions_list(tmp_path):
    from threeds_mcp.calibration import load_calibration

    base = '[flags.tested_luma]\non = true\ncleared = "RESULTS.md 2026-10-25"\n'
    for bad in ("", 'versions = []\n', 'versions = ["13.5"]\n', 'versions = "v13.5"\n'):
        path = tmp_path / "calibration.toml"
        path.write_text(base + bad)
        assert load_calibration(path).inert, bad
    path.write_text(base + 'versions = ["v13.5", "v13.4.1"]\n')
    assert load_calibration(path).accepted_luma() == ("v13.4", "v13.5", "v13.4.1")
    path.write_text('[flags.gdb_kill]\non = true\ncleared = "RESULTS.md 2026-10-25"\nversions = ["v13.5"]\n')
    assert load_calibration(path).inert


def test_without_the_flag_only_v13_4_is_accepted(tmp_path):
    from threeds_mcp.calibration import load_calibration

    path = tmp_path / "calibration.toml"
    path.write_text("")
    assert load_calibration(path).accepted_luma() == ("v13.4",)


# ---- Phase 3 (PLAN 8.1, 8.2) -----------------------------------------------------------------------------------------
PROBE_DEFAULTS = {
    "probe_answer_ms": 3000, "probe_frame_answer_ms": 5000, "probe_check_ms": 250, "probe_put_s": 5, "probe_chunk_ms": 1000,
    "probe_op_ms": 1000, "probe_clock_margin_ms": 500, "probe_clock_ppm": 200, "probe_frame_max_s": 60, "probe_hush_max_s": 600,
}  # fmt: skip


def test_the_ten_probe_parameters_have_the_plans_defaults_in_the_value_source_shape(isolated_env):
    cal = loaded(isolated_env / "st", "")
    params = cal.describe()["params"]
    for name, default in PROBE_DEFAULTS.items():
        assert cal.param(name) == default and params[name] == {"value": default, "source": "default"}, name


def test_the_probe_flags_exist_and_are_off_by_default_and_turn_on_only_with_a_cleared_stamp(isolated_env):
    assert {"probe_files", "probe_frame", "probe_memory"} <= set(FLAG_NAMES)
    cal = loaded(isolated_env / "st", "")
    assert not any(cal.flag(n) for n in ("probe_files", "probe_frame", "probe_memory"))
    on = '[flags.probe_files]\non = true\ncleared = "RESULTS.md 2026-11-02"\n'
    cal = loaded(isolated_env / "st", on)
    assert cal.flag("probe_files") and not cal.flag("probe_frame")
    cal = loaded(isolated_env / "st", "[flags.probe_frame]\non = true\n")
    assert not cal.flag("probe_frame") and "cleared" in cal.describe()["flags"]["probe_frame"]["note"]


@pytest.mark.parametrize("body, accepted", [
    ("probe_put_s = 2", True), ("probe_put_s = 1.9", False), ("probe_put_s = 30", True), ("probe_put_s = 31", False),
    ("probe_answer_ms = 1000", True), ("probe_answer_ms = 999", False), ("probe_frame_max_s = 120", True),
    ("probe_frame_max_s = 121", False), ("probe_hush_max_s = 601", False),
])  # fmt: skip
def test_the_probe_load_time_bounds(isolated_env, body, accepted):
    cal = loaded(isolated_env / "st", f"[params]\n{body}\n")
    assert cal.inert is (not accepted), cal.reason


def test_the_default_frame_limit_refuses_the_bottom_frame_and_the_range_allows_its_budget(isolated_env):
    """The default (60 s) is below the 118 s a bottom frame needs at the other defaults: refused until calibrated (PLAN 5);
    the range reaches 120, so Guy can allow it without editing code."""
    assert PARAM_SPECS["probe_frame_max_s"].default < 118 <= PARAM_SPECS["probe_frame_max_s"].high
