"""K7-3 Part A (K7-1 rulings): the recipe loader the server builds reads the calibration's ``log_read_running`` flag and the live recipe
sources; the flag is a real calibration flag; a loader error maps to its reason."""

from __future__ import annotations

import types

import pytest

from tests.recipe_rf_support import EDGES, MINI
from threeds_mcp.calibration import FLAG_NAMES, load_calibration
from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config
from threeds_mcp.recipes.schema import RecipeError
from threeds_mcp.recipes.session import recipe_loader

HELD = MINI.replace('"mini"', '"held"') + f'[[step]]\ndo = "mark"\nlog = "{EDGES}"\n'  # a log read while the app may be running


def put(text: str, name: str = "held", app: str = "testapp", folder=None) -> None:
    where = (folder or state_dir() / "recipes") / app
    where.mkdir(parents=True, exist_ok=True)
    (where / f"{name}.toml").write_text(text, encoding="utf-8")


def calibration(on: bool):
    return types.SimpleNamespace(flag=lambda name: on and name == "log_read_running")


def test_the_flag_off_loader_refuses_a_log_read_the_flag_on_loader_loads(isolated_env):
    put(HELD)
    with pytest.raises(RecipeError, match="proven closed") as info:
        recipe_loader(calibration(False)).find("testapp", "held")
    assert info.value.code == "invalid"
    assert recipe_loader(calibration(True)).find("testapp", "held").recipe.name == "held"


def _status(loader, name: str) -> str:
    """The listing status of the state-folder recipe ``name`` (the repo's shipped recipes sit in the same listing)."""
    return next(entry.status for entry in loader.listing() if entry.name == name and entry.source == "state")


def test_a_calibration_that_changed_after_the_wiring_is_read_as_it_is_now(isolated_env):
    put(HELD)
    live = types.SimpleNamespace(on=False, flag=lambda name: live.on)
    assert _status(recipe_loader(live), "held") == "invalid"
    live.on = True
    assert _status(recipe_loader(live), "held") == "ok"


def test_log_read_running_is_a_calibration_flag_and_turns_on_with_a_cleared_stamp(isolated_env):
    assert "log_read_running" in FLAG_NAMES
    target = state_dir() / "calibration.toml"
    target.write_text('[flags.log_read_running]\non = true\ncleared = "RESULTS.md 2026-11-26"\n', encoding="utf-8")
    cal = load_calibration(target)
    assert not cal.inert and cal.flag("log_read_running")
    put(HELD)
    assert recipe_loader(cal).find("testapp", "held")


def test_the_console_tomls_recipe_dirs_are_a_source(isolated_env, tmp_path):
    extra = tmp_path / "mine"
    extra.mkdir(mode=0o700)
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y", recipe_dirs=(str(extra),)))
    put(MINI.replace('"mini"', '"extra"'), "extra", folder=extra)
    assert recipe_loader(calibration(False)).find("testapp", "extra").source == "dir"
