"""D20: the step-type table names no online step, and a recipe that asks for one is refused (R15 IP4's pattern)."""

import pytest

from tests.recipe_rf_support import MINI
from threeds_mcp.recipes.schema import RecipeError, parse_recipe
from threeds_mcp.recipes.steps import ONLINE_DO, STEP_TYPES

NEVER_A_STEP = ("online_play", "multiplayer", "matchmaking", "trade", "leaderboard", "netplay", "friend_list")


def test_no_kind_or_key_matches_the_online_pattern():
    for kind, row in STEP_TYPES.items():
        assert not ONLINE_DO.search(kind), kind
        for key in row.keys:
            assert not ONLINE_DO.search(key), f"{kind}.{key}"


@pytest.mark.parametrize("name", NEVER_A_STEP)
def test_an_online_do_is_invalid(name):
    text = MINI.replace('do = "launch"', f'do = "{name}"', 1)
    with pytest.raises(RecipeError) as err:
        parse_recipe("mini", text.encode())
    assert err.value.code == "invalid"
    assert "online" in str(err.value).lower() or "no such step" in str(err.value)


def test_the_online_names_are_refused_not_merely_unknown():
    text = MINI.replace('do = "launch"', 'do = "online_play"', 1)
    with pytest.raises(RecipeError) as err:
        parse_recipe("mini", text.encode())
    assert "no step goes online" in str(err.value)
