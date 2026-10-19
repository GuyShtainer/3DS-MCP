import math

import pytest

from threeds_mcp.script import (
    COMBO_HOLD_MS,
    GAP_MS,
    HOLD_MS,
    ScriptError,
    Step,
    combo,
    hold,
    neutral_step,
    press,
    script_from_json,
    script_to_json,
    ticks_for,
    total_ms,
    validate_script,
)


def test_tick_rounding_is_ceil_ms_over_16_667_with_a_floor_of_one():
    assert [ticks_for(ms) for ms in (17, 33, 34, 100, 120, 1000, 2000)] == [2, 2, 3, 6, 8, 60, 120]
    assert ticks_for(1) == 1 and ticks_for(0) == 1
    for ms in range(17, 2001):
        assert ticks_for(ms) == max(1, math.ceil(ms / 16.667)), ms


def test_ms_bounds():
    for ms in (0, 16, 2001, -5):
        with pytest.raises(ScriptError):
            validate_script([Step(("A",), ms)])
    validate_script([Step(("A",), 17)])
    validate_script([Step(("A",), 2000)])


def test_total_bound():
    validate_script([Step((), 2000)] * 5)  # exactly 10 000
    with pytest.raises(ScriptError):
        validate_script([Step((), 2000)] * 5 + [Step((), 17)])


def test_invalid_scripts_are_refused_whole():
    good = Step(("A",), 100)
    for bad in (
        Step(("POWER",), 100),
        Step(("TOUCH",), 100),  # no coordinates
        Step(("A",), 100, touch=(999, 1)),
        Step(("A",), 100, cpad=(2, 0)),
        Step(("A",), 100.5),  # type: ignore[arg-type]
        Step(("A",), True),  # type: ignore[arg-type]
    ):
        with pytest.raises(ScriptError):
            validate_script([good, bad, good])
    with pytest.raises(ScriptError):
        validate_script([])


def test_helpers_use_the_plan_constants():
    assert (HOLD_MS, GAP_MS, COMBO_HOLD_MS) == (100, 100, 120)
    assert press("A") == (Step(("A",), 100), neutral_step(100))
    assert combo("L", "Y") == (Step(("L", "Y"), 120), neutral_step(100))
    assert hold("B", ms=2000)[0].ms == 2000
    with pytest.raises(ScriptError):
        hold("B", ms=2001)
    assert total_ms(press("A")) == 200
    validate_script(press("A") + combo("L", "Y") + hold("B", ms=1500))


def test_json_round_trip_and_rejections():
    script = press("A") + (Step((), 50, touch=None, cstick=(0.5, 0.0)),)
    assert script_from_json(script_to_json(script)) == script
    for bad in (
        "A",
        [{"buttons": ["A"]}],  # no ms
        [{"buttons": "A", "ms": 100}],
        [{"buttons": ["A"], "ms": 100, "grant": True}],
        [{"buttons": ["A"], "ms": "100"}],
        [{"buttons": ["A"], "ms": 100, "touch": [1.5, 2]}],
        [{"buttons": ["A"], "ms": 100, "cpad": [1]}],
        [{"buttons": ["NOPE"], "ms": 100}],
        [{"buttons": [], "ms": True}],
        [5],
    ):
        with pytest.raises(ScriptError):
            script_from_json(bad)
