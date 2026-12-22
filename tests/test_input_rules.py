"""Lane I rules, pure part (PLAN 3.4): combo detection, hold limits, builders, the private macro builder."""

import ast
import pathlib

import pytest

from threeds_mcp.input import _rules, input_specs
from threeds_mcp.input._macro import build_menu_script
from threeds_mcp.input.tools import press_steps, stick_steps, swipe_steps, touch_steps
from threeds_mcp.script import SCRIPT_MAX_MS, SCRIPT_MAX_TICKS, Step, neutral_step, ticks_for, validate_script
from threeds_mcp.server.results import Refused

COMBOS = (frozenset({"L", "Y"}), frozenset({"L", "DOWN", "SELECT"}))


def check(steps, cap=150, allow_touch=False, **kw):
    return _rules.check_script(steps, combos=COMBOS, cap_ms=cap, allow_touch=allow_touch, **kw)


@pytest.mark.parametrize("held", [
    ("L", "Y"), ("Y", "L"), ("L", "Y", "A"), ("L", "DOWN", "SELECT"), ("L", "DOWN", "SELECT", "X"),
    ("L", "CP_DOWN", "SELECT"),  # the circle pad counts as the d-pad: conservative
])
def test_a_step_holding_either_combo_is_refused_also_as_a_superset(held):
    with pytest.raises(Refused, match="menu combo"):
        check((Step(held, 100), neutral_step()))


@pytest.mark.parametrize("held", [("L",), ("Y",), ("L", "DOWN"), ("DOWN", "SELECT"), ("L", "A")])
def test_a_strict_part_of_a_combo_is_fine(held):
    check((Step(held, 100), neutral_step()))


def test_combo_split_across_steps_is_fine_but_one_step_is_not():
    check((Step(("L",), 100), Step(("Y",), 100), neutral_step()))


def test_touch_cannot_hide_a_combo_and_is_refused_where_not_allowed():
    with pytest.raises(Refused, match="only available through"):
        check((Step((), 100, touch=(1, 1)), neutral_step()))
    check((Step((), 100, touch=(1, 1)), neutral_step()), allow_touch=True)


def test_power_cannot_be_built():
    with pytest.raises(Refused, match="invalid script"):
        check((Step(("POWER",), 100), neutral_step()))
    assert not _rules.is_button("POWER")


def test_combo_text_parsing_fails_closed():
    assert _rules.parse_combo("l + y") == frozenset({"L", "Y"})
    for bad in ("", "L++Y", "L+POWER"):
        with pytest.raises(ValueError):
            _rules.parse_combo(bad)

    def broken():
        raise _rules.ConfigError("no file")

    with pytest.raises(Refused, match="combo is unknown"):
        _rules.forbidden_combos(broken)
    assert _rules.forbidden_combos(lambda: "L+Y") == COMBOS


def test_hold_limit_edges():
    check((Step(("A",), 150), neutral_step()))
    with pytest.raises(Refused, match="limit is 150"):
        check((Step(("A",), 151), neutral_step()))


def test_hold_never_reaches_200_ms_even_with_a_generous_calibration():
    # 190 ms plays as 12 ticks = 200 ms: refused although the cap says 190 (calibration max).
    assert ticks_for(190) == 12 and ticks_for(183) == 11
    with pytest.raises(Refused, match="under 200 ms"):
        check((Step(("A",), 190), neutral_step()), cap=190)
    check((Step(("A",), 183), neutral_step()), cap=190)


def test_back_to_back_steps_of_one_button_are_one_hold():
    with pytest.raises(Refused, match="A would be held 200 ms"):
        check((Step(("A",), 100), Step(("A", "B"), 100), neutral_step()))
    check((Step(("A",), 100), Step(("B",), 100), neutral_step()))  # different buttons: two holds
    check((Step(("A",), 100), neutral_step(100), Step(("A",), 100), neutral_step()))  # 6 neutral ticks = released
    with pytest.raises(Refused, match="gaps under 6 ticks included"):  # I3: a shorter gap joins the hold
        check((Step(("A",), 100), neutral_step(83), Step(("A",), 100), neutral_step()))


def test_neutral_and_analog_steps_may_be_long():
    # I1: a circle pad under half deflection and a C-stick are not a d-pad; past half the circle pad is held-limited
    check((Step((), 2000, cpad=(0.4, 0.0)), Step((), 2000, cstick=(0.0, -1.0)), neutral_step(2000)))
    with pytest.raises(Refused, match="RIGHT would be held"):
        check((Step((), 2000, cpad=(1.0, 0.0)), neutral_step()))
    # but an analog step that also holds a button is a button step
    with pytest.raises(Refused):
        check((Step(("A",), 2000, cpad=(1.0, 0.0)), neutral_step()))


def test_script_must_end_neutral():
    with pytest.raises(Refused, match="end neutral"):
        check((Step(("A",), 100),))
    with pytest.raises(Refused, match="end neutral"):
        check((Step((), 100), Step((), 100, cpad=(0.5, 0.0))))


def test_script_length_limit_is_the_ten_second_one():
    check(tuple(Step((), 2000) for _ in range(5)))
    with pytest.raises(Refused, match="limit is 10000"):
        check(tuple(Step((), 2000) for _ in range(6)))


# ---- builders
def test_swipe_steps_are_bounded_short_and_end_neutral():
    for ms in (100, 101, 1234, 9800):
        steps = swipe_steps(0, 0, 319, 239, ms)
        validate_script(steps)
        body, tail = steps[:-1], steps[-1]
        assert sum(s.ms for s in body) == ms and tail == neutral_step(100)
        assert all(s.ms <= 50 and ticks_for(s.ms) <= 3 for s in body)
        assert body[0].touch == (0, 0) and body[-1].touch == (319, 239)
        assert sum(ticks_for(s.ms) for s in steps) <= SCRIPT_MAX_TICKS
        check(steps, allow_touch=True, touch_drag=True)


def test_a_long_touch_that_is_not_a_swipe_is_refused():
    with pytest.raises(Refused, match="TOUCH would be held"):
        check(swipe_steps(0, 0, 10, 10, 1000), allow_touch=True)  # without touch_drag: one long hold


def test_stick_steps_split_long_moves_and_stay_inside_limits():
    steps = stick_steps("cpad", 1.0, -1.0, 9800)
    validate_script(steps)
    assert sum(s.ms for s in steps) == 9900 <= SCRIPT_MAX_MS
    assert all(s.ms <= 2000 for s in steps) and steps[-1] == neutral_step(100)
    assert sum(ticks_for(s.ms) for s in steps) <= SCRIPT_MAX_TICKS
    with pytest.raises(Refused, match="would be held"):  # I1: full deflection is a d-pad hold, 183 ms at most
        check(steps)
    check(stick_steps("cpad", 0.4, 0.0, 9800))


def test_press_and_touch_steps_end_neutral():
    assert press_steps(("A",), 120, 150) == (Step(("A",), 120), neutral_step(150))
    assert touch_steps(5, 6, 120, 150)[0].touch == (5, 6)


def test_note_names():
    steps = (Step(("A",), 100), Step((), 100, touch=(1, 2)), Step((), 100, cpad=(0.0, -1.0)),
             Step((), 100, cstick=(0.4, 0.0)), neutral_step())  # fmt: skip
    assert _rules.note_names(steps) == ("A", "TOUCH", "CP_DOWN")


# ---- the private macro builder
def test_macro_builder_builds_the_combo_the_public_rules_refuse():
    script = build_menu_script("L+DOWN+SELECT")
    assert script[0].buttons == ("DOWN", "L", "SELECT") and script[0].ms == 120 and script[-1] == neutral_step()
    with pytest.raises(Refused, match="menu combo"):
        check(script)
    with pytest.raises(ValueError):
        build_menu_script("L+POWER")


def test_public_tools_cannot_reach_the_macro_builder():
    import threeds_mcp.input as package

    assert "build_menu_script" not in dir(package) and "_macro" not in vars(package).get("__all__", [])
    for module in pathlib.Path(package.__file__).parent.glob("*.py"):
        if module.name == "_macro.py":
            continue
        tree = ast.parse(module.read_text())
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(alias.name for alias in node.names)]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            assert not any("_macro" in n or "build_menu_script" in n for n in names), (module.name, names)
    for spec in input_specs():
        assert "build_menu_script" not in spec.fn.__globals__
        assert "build_menu_script" not in spec.fn.__code__.co_names


# ---- pre-review fixes (I1-I3, I7)
def test_I1_one_policy_table_maps_the_circle_pad_to_the_dpad_everywhere():
    assert _rules.DPAD_OF == {"CP_UP": "UP", "CP_DOWN": "DOWN", "CP_LEFT": "LEFT", "CP_RIGHT": "RIGHT"}
    assert _rules.held_set(Step(("CP_UP",), 100)) == {"UP"}
    assert _rules.held_set(Step((), 100, cpad=(0.5, 0.0))) == {"RIGHT"}  # exactly half counts
    assert _rules.held_set(Step((), 100, cpad=(0.49, 0.0))) == frozenset()
    assert _rules.held_set(Step((), 100, cpad=(1.0, 1.0))) == {"RIGHT", "UP"}
    assert _rules.held_set(Step((), 100, cstick=(1.0, 0.0))) == frozenset()
    with pytest.raises(Refused, match="menu combo"):
        check((Step(("L", "SELECT"), 100, cpad=(0.0, -1.0)), neutral_step()))
    with pytest.raises(Refused, match="DOWN would be held"):  # a deflected axis then the button is one hold
        check((Step((), 100, cpad=(0.0, -1.0)), Step(("DOWN",), 100), neutral_step()))


def test_I2_the_alias_works_both_ways():
    assert _rules.forbidden_combos(lambda: "R+CP_UP+START")[0] == frozenset({"R", "UP", "START"})
    both = (_rules.forbidden_combos(lambda: "R+CP_UP+START")[0],)
    for held in (("R", "UP", "START"), ("R", "CP_UP", "START")):
        with pytest.raises(Refused, match="menu combo"):
            _rules.check_script((Step(held, 100), neutral_step()), combos=both, cap_ms=150, allow_touch=False)


def test_I3_release_needs_six_neutral_ticks():
    assert _rules.RELEASE_TICKS == 6 and ticks_for(100) == 6 and ticks_for(99) == 6 and ticks_for(83) == 5
    chain = lambda gap: (Step(("DOWN",), 83), neutral_step(gap), Step(("DOWN",), 83), neutral_step())  # noqa: E731
    with pytest.raises(Refused, match="DOWN would be held"):
        check(chain(83), cap=190)  # 5 gap ticks: one hold of 249 ms
    check(chain(84), cap=190)  # 6 ticks: released
    with pytest.raises(Refused):  # two short gaps in a row still add up to one hold
        check((Step(("A",), 50), neutral_step(34), Step(("A",), 50), neutral_step(34), Step(("A",), 50),
               neutral_step()), cap=190)  # fmt: skip


def test_I7_nothing_outside_the_input_package_imports_the_macro_builder():
    root = pathlib.Path(_rules.__file__).parents[1]
    allowed = {root / "input", root / "screens"}
    for module in root.rglob("*.py"):
        if any(parent in allowed for parent in module.parents):
            continue
        text = module.read_text()
        tree = ast.parse(text)
        for node in ast.walk(tree):
            spelled = []
            if isinstance(node, ast.ImportFrom):
                spelled = [node.module or "", *(f"{node.module}.{a.name}" for a in node.names)]
            elif isinstance(node, ast.Import):
                spelled = [a.name for a in node.names]
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                spelled = [node.value]  # import_module("..._macro"), __import__("...")
            assert not any(n.endswith("input._macro") or "input._macro" in n for n in spelled), (module, spelled)
            assert not (isinstance(node, ast.ImportFrom) and node.module == "threeds_mcp.input"
                        and any(a.name == "_macro" for a in node.names)), module  # fmt: skip
        assert "build_menu_script" not in text, module


def test_I7_the_scan_catches_every_spelling(tmp_path):
    for source in ('import importlib; importlib.import_module("threeds_mcp.input._macro")',
                   '__import__("threeds_mcp.input._macro")',
                   "from threeds_mcp.input import _macro",
                   "from threeds_mcp.input._macro import build_menu_script"):  # fmt: skip
        hits = []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                hits += [f"{node.module}.{a.name}" for a in node.names]
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                hits.append(node.value)
        assert any("input._macro" in h for h in hits), source


def test_at1a_a_long_hold_passes_only_with_a_larger_hard_limit_and_the_refusal_names_the_real_one() -> None:
    long_hold = (Step(("A",), 1000), neutral_step())
    check(long_hold, cap=1000, hard_max_ticks=60)  # 1000 ms = 60 ticks
    with pytest.raises(Refused, match="under 200 ms"):
        check(long_hold, cap=1000)  # the default tick limit
    with pytest.raises(Refused, match="at most 60 ticks"):
        check((Step(("A",), 1100), neutral_step()), cap=2000, hard_max_ticks=60)
