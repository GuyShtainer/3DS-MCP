"""``explore.model``: the seeded input generator, its 1:1 map onto tools and recipe steps, and the log (B2 plan sections 2, 6)."""

from __future__ import annotations

import hashlib
import itertools
import json

import pytest

from tests.recipe_rf_support import ALL_FLAGS, MINI, flags_of, make_manifest, make_specs, sdk_validator
from threeds_mcp.config import DEFAULT_COMBO
from threeds_mcp.explore.model import (
    DEFAULT_BUTTONS,
    GEN_VERSION,
    Action,
    Event,
    ExploreLog,
    GenConfig,
    LogError,
    Outcome,
    Sent,
    Weights,
    action_call,
    action_step,
    allowed_buttons,
    draw_seed,
    generate,
)
from threeds_mcp.input._rules import HARD_MAX_TICKS, RELEASE_TICKS, check_script, held_set, parse_combo, to_dpad
from threeds_mcp.input.tools import press_steps, swipe_steps, touch_steps
from threeds_mcp.recipes.plan import plan
from threeds_mcp.recipes.schema import parse_recipe
from threeds_mcp.script import GAP_MS, Step, step_from_dict, ticks_for
from threeds_mcp.server.results import Reason, Refused

COMBOS = (to_dpad(parse_combo(DEFAULT_COMBO)),)
CAP_MS = 150
GOLDEN_SHA_1000_SEED_7 = "0d52a81e9dc22fd489a8f3e945cb78fd8e14d94c28af0e39a6852d6cb2cd9c31"
BUTTONS = allowed_buttons(("START", "SELECT"))
CHORDS = ["ZL+ZR+B", "L+R", "A+B+X"]


def weights(raw=None, chords=CHORDS):
    return Weights.parse(raw or {}, BUTTONS, chords, combos=COMBOS)


def steps_of(action: Action) -> tuple[Step, ...]:
    """The script the matching tool builds for ``action`` (``input/tools.py``), checked as ``play_checked`` does."""
    tool, args = action_call(action)
    if tool == "n3ds_press":
        return press_steps(args["buttons"], args["hold_ms"], GAP_MS)
    if tool == "n3ds_touch":
        return touch_steps(args["x"], args["y"], args["hold_ms"], GAP_MS)
    if tool == "n3ds_swipe":
        return swipe_steps(args["x0"], args["y0"], args["x1"], args["y1"], args["ms"])
    assert tool == "n3ds_sequence"
    return tuple(step_from_dict(item) for item in args["steps"])


def play_check(action: Action) -> None:
    tool, _ = action_call(action)
    check_script(steps_of(action), combos=COMBOS, cap_ms=CAP_MS, allow_touch=tool in ("n3ds_touch", "n3ds_swipe"), touch_drag=tool == "n3ds_swipe")


def take(n, seed=7, raw=None, cfg=None, chords=CHORDS):
    return list(itertools.islice(generate(seed, weights(raw, chords), cfg or GenConfig(hold_cap_ms=CAP_MS)), n))


def refused(callable_, *args, **kw):
    with pytest.raises(Refused) as info:
        callable_(*args, **kw)
    assert info.value.reason is Reason.BAD_ARGUMENT
    return info.value.text


def test_golden_sha_of_1000_actions_seed_7():
    actions = take(1000, raw={"stick": 1, "cstick": 1})  # every kind appears
    assert {a.kind for a in actions} == {"press", "chord", "touch", "swipe", "stick", "cstick"}
    text = json.dumps([a.to_json() for a in actions], sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(text.encode()).hexdigest() == GOLDEN_SHA_1000_SEED_7
    assert GEN_VERSION == 1


def test_10000_actions_pass_check_script_with_default_combos():
    previous = None
    for action in take(10_000, raw={"stick": 1, "cstick": 1}):
        play_check(action)
        assert ticks_for(action.gap_ms) >= RELEASE_TICKS
        assert 100 <= action.gap_ms <= 1500
        if previous is not None:  # the previous action, the neutral gap, this action: no input joins into one long hold
            joined = (*steps_of(previous), Step((), action.gap_ms), *steps_of(action))
            check_script((*joined, Step((), 100)), combos=COMBOS, cap_ms=CAP_MS, allow_touch=True, touch_drag=True)
            assert HARD_MAX_TICKS == 11
        previous = action


def test_home_combo_chord_and_all_zero_are_refused():
    assert "HOME" in refused(Weights.parse, {"HOME": 1}, BUTTONS, [], combos=COMBOS)
    assert "HOME" in refused(Weights.parse, {}, BUTTONS, ["HOME+A"], combos=COMBOS)
    assert "HOME" in refused(Weights.parse, {"home": 0}, BUTTONS, [], combos=COMBOS)  # even at weight 0, any case
    assert "L+DOWN+SELECT" in refused(Weights.parse, {}, allowed_buttons(()), ["L+DOWN+SELECT"], combos=COMBOS)
    other = (to_dpad(parse_combo("START+SELECT")),)
    assert "menu combo" in refused(Weights.parse, {}, allowed_buttons(()), ["START+SELECT"], combos=other)
    assert "menu combo" in refused(Weights.parse, {}, allowed_buttons(()), ["A+START+SELECT"], combos=other)  # a superset counts
    zero = dict.fromkeys(("press", "chord", "touch", "swipe", "stick", "cstick"), 0)
    assert "zero" in refused(Weights.parse, zero, BUTTONS, CHORDS, combos=COMBOS)
    assert "zero" in refused(Weights.parse, {"touch": 0, "swipe": 0, "chord": 0, "press": 0, "stick": 0}, BUTTONS, [], combos=COMBOS)


def test_weights_validation():
    for bad in (float("nan"), float("inf"), -1, 100.5, True, "3", None):
        refused(Weights.parse, {"press": bad}, BUTTONS, [], combos=COMBOS)
    refused(Weights.parse, {"bogus": 1}, BUTTONS, [], combos=COMBOS)
    refused(Weights.parse, {"START": 1}, BUTTONS, [], combos=COMBOS)  # banned in this table
    refused(Weights.parse, {"chord": 2}, BUTTONS, [], combos=COMBOS)  # a chord weight needs chords
    refused(Weights.parse, {}, BUTTONS, ["A+B+X+Y"], combos=COMBOS)  # 4 buttons
    refused(Weights.parse, {}, BUTTONS, ["A"], combos=COMBOS)  # 1 button
    refused(Weights.parse, {}, BUTTONS, ["A+A"], combos=COMBOS)
    refused(Weights.parse, {}, BUTTONS, ["A+START"], combos=COMBOS)  # a banned button in a chord
    refused(Weights.parse, {}, BUTTONS, ["A+TOUCH"], combos=COMBOS)
    refused(Weights.parse, {}, BUTTONS, [f"A+{b}" for b in ("B", "X", "Y", "L", "R", "UP", "DOWN", "LEFT", "RIGHT")], combos=COMBOS)  # 9 chords
    refused(Weights.parse, {"A": 0, "B": 0, "X": 0, "Y": 0, "L": 0, "R": 0, "ZL": 0, "ZR": 0, "UP": 0, "DOWN": 0, "LEFT": 0, "RIGHT": 0, "touch": 0, "swipe": 0, "chord": 0, "stick": 0}, BUTTONS, [], combos=COMBOS)
    w = weights()
    assert dict(w.kinds)["press"] == 5 and dict(w.kinds)["chord"] == 0.5 and dict(w.kinds)["cstick"] == 0
    assert dict(Weights.parse({}, BUTTONS, [], combos=COMBOS).kinds)["chord"] == 0


def test_a_hard_ban_stays_banned_in_the_button_table():
    assert "HOME" not in DEFAULT_BUTTONS and "TOUCH" not in DEFAULT_BUTTONS
    assert "START" not in BUTTONS and "SELECT" not in BUTTONS and "A" in BUTTONS
    refused(allowed_buttons, ("NOPE",))
    assert allowed_buttons(("HOME",)) == allowed_buttons(())  # banning HOME is harmless: it was never there


def test_singles_never_hold_two_buttons():
    for action in take(10_000, raw={"chord": 0}):
        if action.kind == "press":
            assert len(action.args["buttons"]) == 1
            assert action.args["buttons"][0] in BUTTONS
    chords = [a for a in take(5000) if a.kind == "chord"]
    assert chords and all(2 <= len(a.args["buttons"]) <= 3 for a in chords)
    assert {tuple(a.args["buttons"]) for a in chords} <= {("ZL", "ZR", "B"), ("L", "R"), ("A", "B", "X")}


def test_same_seed_same_actions_and_different_seed_differs():
    assert take(300, seed=3) == take(300, seed=3)
    assert take(300, seed=3) != take(300, seed=4)
    assert take(300, seed=0)
    assert take(10, seed=2**31 - 1)
    for bad in (-1, 2**31, True, 1.5, "7", None):
        refused(generate, bad, weights(), GenConfig())
    assert 0 <= draw_seed() < 2**31


def test_button_weights_steer_the_draw():
    only_a = take(500, raw={"A": 50, **dict.fromkeys(("B", "X", "Y", "L", "R", "ZL", "ZR", "UP", "DOWN", "LEFT", "RIGHT"), 0)}, cfg=None)
    presses = [a.args["buttons"][0] for a in only_a if a.kind == "press"]
    assert presses and set(presses) == {"A"}


def test_holds_and_gaps_stay_in_bounds():
    for action in take(5000, raw={"stick": 1, "cstick": 1}):
        hold = action.args.get("hold_ms")
        if hold is not None:
            assert 34 <= hold <= CAP_MS
        assert 100 <= action.gap_ms <= 1500
        if action.kind == "swipe":
            assert 100 <= action.args["ms"] <= 600
    long_weak = [a for a in take(20_000, raw={"stick": 20, "press": 1}) if a.kind == "stick" and a.args["steps"][0]["ms"] > CAP_MS]
    assert long_weak, "a stick under half deflection may last longer than a button hold"
    for action in long_weak:  # past half deflection it is a button-style hold (the cap above), so a long one is under half
        assert not held_set(step_from_dict(action.args["steps"][0]))


def test_touch_stays_on_screen_and_off_the_mask():
    cfg = GenConfig(hold_cap_ms=CAP_MS, touch_mask=((0, 0, 160, 240),))
    seen = [a for a in take(3000, raw={"touch": 20, "swipe": 20}, cfg=cfg) if a.kind in ("touch", "swipe")]
    assert seen
    for action in seen:
        points = [(action.args["x"], action.args["y"])] if action.kind == "touch" else [(action.args["x0"], action.args["y0"]), (action.args["x1"], action.args["y1"])]
        for x, y in points:
            assert 0 <= x <= 319 and 0 <= y <= 239
            assert x >= 160  # the masked left half is never touched
    refused(GenConfig, hold_cap_ms=CAP_MS, touch_mask=((0, 0, 320, 240),))  # nothing left to touch
    refused(GenConfig, hold_cap_ms=CAP_MS, touch_grid=(0, 6))
    refused(GenConfig, hold_cap_ms=CAP_MS, touch_grid=(321, 6))
    refused(GenConfig, hold_cap_ms=10)  # under the 34 ms floor


def test_action_call_equals_plan_calls_of_action_step_for_every_kind():
    actions = {}
    for action in take(4000, raw={"stick": 5, "cstick": 5}):
        actions.setdefault(action.kind, []).append(action)
    assert set(actions) == {"press", "chord", "touch", "swipe", "stick", "cstick"}
    chosen = [a for kind in actions for a in actions[kind][:6]]
    steps = [action_step(a) for a in chosen]
    assert all(s["do"] in ("press", "touch", "swipe", "sequence") for s in steps)
    header = MINI.split("[[step]]")[0]
    text = header + "".join("[[step]]\n" + "".join(f"{k} = {toml_value(v)}\n" for k, v in step.items()) for step in steps)
    specs, flags = make_specs(), flags_of(*ALL_FLAGS)
    registered = {n for n, s in specs.items() if all(flags(f) for f in s.required_flags)}
    recipe = parse_recipe("mini", text.encode(), log_read_running=flags("log_read_running"))
    planned = plan(recipe, make_manifest(), specs, registered, sdk_validator(), flags, {})
    assert len(planned.steps) == len(chosen)
    for action, item in zip(chosen, planned.steps, strict=True):
        tool, args = action_call(action)
        assert len(item.calls) == 1
        assert (item.calls[0].tool, dict(item.calls[0].args)) == (tool, args), action.kind


def toml_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    return "{ " + ", ".join(f"{k} = {toml_value(v)}" for k, v in value.items()) + " }"


def sample_log() -> ExploreLog:
    actions = take(3, raw={"touch": 5, "swipe": 5, "stick": 5})
    return ExploreLog(
        seed=7,
        gen_version=GEN_VERSION,
        start="cold_launch_catch",
        sent=tuple(Sent(a, t_ms=1000 * i, result="OK") for i, a in enumerate(actions)),
        events=(Event("shot", 500, {"route": "link", "name": "shot-1"}), Event("hang_check", 1500, {"hung": False})),
    )


def test_log_json_round_trips_and_refuses_unknown_keys():
    log = sample_log()
    assert ExploreLog.from_json(log.to_json()) == log
    assert ExploreLog.from_json(json.dumps(log.to_json())) == log
    data = log.to_json()
    for mutate in (
        lambda d: d.update(extra=1),
        lambda d: d["sent"][0].update(extra=1),
        lambda d: d["sent"][0]["action"].update(extra=1),
        lambda d: d["sent"][0]["action"]["args"].update(extra=1),
        lambda d: d["events"][0].update(extra=1),
        lambda d: d.pop("seed"),
        lambda d: d.update(gen_version="1"),
        lambda d: d["sent"][0]["action"].update(kind="teleport"),
        lambda d: d["sent"][0]["action"].update(gap_ms=-5),
        lambda d: d["events"][0].update(info={"deep": {"nested": 1}}),
    ):
        copy = json.loads(json.dumps(data))
        mutate(copy)
        with pytest.raises(LogError):
            ExploreLog.from_json(copy)
    with pytest.raises(LogError):
        ExploreLog.from_json("not json")
    press = json.loads(json.dumps(Action("press", {"buttons": ["HOME"], "hold_ms": 100}, 200).to_json()))
    with pytest.raises(LogError, match="HOME"):
        Action.from_json(press)  # a log can never smuggle HOME back in


def test_actions_hash_and_compare_by_value():
    a, b = take(2, seed=9)
    assert a == Action.from_json(a.to_json()) and hash(a) == hash(Action.from_json(a.to_json()))
    assert len({a, b, a}) == 2
    assert Outcome(("fault", 11, "f"), 5, "fault", {}, "stuck").stop_class == "stuck"
