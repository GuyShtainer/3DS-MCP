"""``explore.recipe_out``: a finding's minimal log written as a K7 recipe (B2 plan sections 6, 7)."""

from __future__ import annotations

import re
import tomllib
from datetime import datetime
from pathlib import Path

import pytest

from tests.recipe_rf_support import ALL_FLAGS, TESTAPP_TITLE_ID, flags_of, make_manifest, make_specs, sdk_validator
from threeds_mcp.explore.model import Action, ExploreLog, Sent
from threeds_mcp.explore.recipe_out import Finding, RecipeOut, write_recipe
from threeds_mcp.recipes.loader import RecipeLoader
from threeds_mcp.recipes.plan import plan, tool_parameters
from threeds_mcp.recipes.schema import MAX_STEPS, Recipe

NOW = datetime(2026, 12, 15, 9, 30)
OWN_IDS = Path(__file__).resolve().parent.parent / "tools" / "own_title_ids.txt"


def press(button: str = "A", gap_ms: int = 100) -> Action:
    return Action("press", {"buttons": [button], "hold_ms": 50}, gap_ms)


def chord(gap_ms: int = 100) -> Action:
    return Action("chord", {"buttons": ["L", "R"], "hold_ms": 60}, gap_ms)


def touch(gap_ms: int = 100) -> Action:
    return Action("touch", {"x": 10, "y": 20, "hold_ms": 50}, gap_ms)


def swipe(gap_ms: int = 100) -> Action:
    return Action("swipe", {"x0": 1, "y0": 2, "x1": 30, "y1": 40, "ms": 200}, gap_ms)


def stick(gap_ms: int = 100) -> Action:
    return Action("stick", {"steps": [{"cpad": [1.0, 0.0], "ms": 300}, {"buttons": [], "ms": 100}]}, gap_ms)


def log_of(*actions: Action) -> ExploreLog:
    return ExploreLog(7, 1, "cold_launch_catch", tuple(Sent(a, i * 500, "OK") for i, a in enumerate(actions)))


FAULT = Finding(1, "fault", ("fault", "SIGSEGV", "kit_crash_here"), "kit_crash_here")
HANG = Finding(2, "hang", ("hang", "probe", ("kit_deadlock_a", "kit_deadlock_b")), "kit_deadlock_a")


def checker(manifest=None):
    """The plan self-check as the tool wires it: plan the parsed recipe against the manifest and the (fake) specs."""
    specs, flags = make_specs(), flags_of(*ALL_FLAGS, "log_read_running")
    registered = {n for n, s in specs.items() if all(flags(f) for f in s.required_flags)}

    def check(recipe: Recipe) -> object:
        return plan(recipe, manifest or make_manifest(), specs, registered, sdk_validator(), flags, {}, parameters=tool_parameters)

    return check


def write(tmp_path, log, finding=FAULT, **kw) -> RecipeOut:
    kw.setdefault("check", checker())
    return write_recipe(log, finding, make_manifest(), tmp_path / "state", now=NOW, **kw)


def steps_of(out: RecipeOut) -> list[dict]:
    assert out.path is not None, out.note
    return tomllib.loads(out.path.read_text())["step"]


def test_written_recipes_parse_and_plan(tmp_path):
    assert TESTAPP_TITLE_ID in OWN_IDS.read_text()
    log = log_of(press(), chord(), touch(), swipe(), stick(), press("B", 1200), press("X"))
    for finding in (FAULT, HANG):
        out = write(tmp_path, log, finding)
        assert out.note is None and re.fullmatch(rf"testapp/x261215093000-{finding.n}-[0-9a-f]{{4}}", out.recipe)
        found = RecipeLoader(None, tmp_path / "state").find("testapp", out.recipe.split("/")[1])
        assert found.recipe.title_id == TESTAPP_TITLE_ID and found.source == "state"
        planned = plan(found.recipe, make_manifest(), make_specs(), set(make_specs()), sdk_validator(), flags_of(*ALL_FLAGS, "log_read_running"), {})
        assert planned.steps


def test_starts_processes_then_launch_catch(tmp_path):
    out = write(tmp_path, log_of(press()))
    steps = steps_of(out)
    assert [s["do"] for s in steps[:2]] == ["processes", "launch"] and steps[1]["catch"] is True
    table = tomllib.loads(out.path.read_text())
    assert table["catch"] is True and table["title"] == "explore fault kit_crash_here"
    assert table["finally"] == [{"do": "catch_end"}]


def test_crash_and_hang_check_steps(tmp_path):
    crash = steps_of(write(tmp_path, log_of(press()), FAULT))
    assert crash[-1] == {"do": "crash_check"}
    hang = steps_of(write(tmp_path, log_of(press()), HANG))
    assert hang[-1] == {"do": "hang", "seconds": 3, "source": "probe", "expect": "alive"}


def test_presses_pack_and_touches_never_do(tmp_path):
    steps = steps_of(write(tmp_path, log_of(press(), chord(), stick(), touch(), press("B"), press("Y"), swipe(), press("X"))))
    kinds = [s["do"] for s in steps[2:-1]]
    assert kinds == ["sequence", "touch", "sequence", "swipe", "sequence"]
    first = steps[2]["steps"]
    assert first[0] == {"buttons": ["A"], "ms": 50} and first[1] == {"buttons": [], "ms": 100}  # a release between two presses
    assert len(first) == 2 + 2 + 2
    assert len(steps[4]["steps"]) == 4


def test_long_gap_becomes_a_sleep_and_short_gap_is_dropped(tmp_path):
    steps = steps_of(write(tmp_path, log_of(press(gap_ms=1000), press(gap_ms=900), press(gap_ms=1500))))
    assert [s["do"] for s in steps[2:-1]] == ["sleep", "sequence", "sleep", "sequence"]
    assert steps[2]["seconds"] == 1.0 and steps[4]["seconds"] == 1.5
    assert len(steps[3]["steps"]) == 4  # the 900 ms gap joined the pack


def test_a_pack_ends_at_32_sub_steps(tmp_path):
    steps = steps_of(write(tmp_path, log_of(*[press() for _ in range(17)])))
    sizes = [len(s["steps"]) for s in steps[2:-1]]
    assert sizes == [32, 2]


def test_a_pack_ends_at_the_tool_time_bound(tmp_path):
    steps = steps_of(write(tmp_path, log_of(*[stick() for _ in range(30)])))
    assert all(sum(sub["ms"] for sub in s["steps"]) <= 10_000 for s in steps[2:-1]) and len(steps) > 4


def test_step_formula_refuses_65(tmp_path):
    fits = [touch() for _ in range(MAX_STEPS - 3)]  # 2 + 61 + 1 = 64
    assert write(tmp_path, log_of(*fits)).recipe is not None
    out = write(tmp_path, log_of(*fits, touch()))
    assert out.recipe is None and out.path is None and out.note == f"too long for a recipe: {MAX_STEPS + 1} steps"
    assert not list((tmp_path / "state").rglob("*.toml")) or out.path is None


def test_hostile_symbol_is_escaped(tmp_path):
    evil = 'f"\n[[step]]\ndo = "close"\\ \x00é\U0001f600#'
    finding = Finding(1, "fault", ("fault", "SIGSEGV", evil), evil)
    out = write(tmp_path, log_of(press()), finding)
    text = out.path.read_text()
    table = tomllib.loads(text)
    assert [s["do"] for s in table["step"]] == ["processes", "launch", "sequence", "crash_check"]
    assert all(0x20 <= ord(c) < 0x7F for c in table["title"]) and len(table["title"]) <= 80
    assert text.count("\n") == len(text.splitlines())
    assert all(line.startswith("#") or "=" in line or line.startswith("[") or not line for line in text.splitlines())


def test_lands_in_state_dir_and_refuses_a_git_tree(tmp_path):
    out = write(tmp_path, log_of(press()))
    assert out.path.parent == tmp_path / "state" / "recipes" / "testapp" and re.fullmatch(r"x261215093000-1-[0-9a-f]{4}\.toml", out.path.name)
    assert out.path.stat().st_mode & 0o777 == 0o600 and out.path.parent.stat().st_mode & 0o777 == 0o700
    inside = tmp_path / "repo"
    (inside / ".git").mkdir(parents=True)
    refused = write_recipe(log_of(press()), FAULT, make_manifest(), inside / "state", now=NOW, check=checker())
    assert refused.recipe is None and refused.path is None and "git" in refused.note
    assert not (inside / "state").exists()


def test_no_needs_header(tmp_path):
    out = write(tmp_path, log_of(press()))
    table = tomllib.loads(out.path.read_text())
    assert "needs" not in table and "reset" not in {s["do"] for s in table["step"]} | {s["do"] for s in table["finally"]}
    assert "close" not in {s["do"] for s in table["step"]}


def test_a_failing_plan_check_saves_nothing(tmp_path):
    def reject(recipe):
        from threeds_mcp.recipes.schema import RecipeError

        raise RecipeError("invalid", "the plan refused it")

    out = write(tmp_path, log_of(press()), check=reject)
    assert out.recipe is None and out.path is None and "plan refused" in out.note
    assert not list((tmp_path / "state").rglob("*.toml"))


def test_user_break_is_saved_without_a_check_step_and_says_so(tmp_path):
    out = write(tmp_path, log_of(press()), Finding(3, "user_break", ("user_break", "kit_break"), "kit_break"))
    assert out.recipe is not None and "no check step" in out.note
    assert steps_of(out)[-1]["do"] == "sequence"


def test_an_existing_file_is_never_overwritten(tmp_path):
    first = write(tmp_path, log_of(press()))
    again = write(tmp_path, log_of(press("B")))
    assert again.path != first.path and "A" in first.path.read_text() and "B" in again.path.read_text()


def test_two_recipes_in_the_same_second_both_survive(tmp_path):
    first, second = write(tmp_path, log_of(press())), write(tmp_path, log_of(press()))
    assert first.path and second.path and first.path != second.path and first.path.exists() and second.path.exists()


def test_a_taken_name_retries_and_never_loses_the_recipe(tmp_path, monkeypatch):
    from threeds_mcp.explore import recipe_out

    names = iter(["aaaa", "aaaa", "aaaa", "bbbb"])
    monkeypatch.setattr(recipe_out.secrets, "token_hex", lambda n: next(names))
    first = write(tmp_path, log_of(press()))
    second = write(tmp_path, log_of(press("B")))  # draws aaaa (taken, O_EXCL), aaaa again, then bbbb
    assert first.path.name.endswith("-aaaa.toml") and second.path.name.endswith("-bbbb.toml") and second.note is None
    assert "A" in first.path.read_text() and "B" in second.path.read_text()
