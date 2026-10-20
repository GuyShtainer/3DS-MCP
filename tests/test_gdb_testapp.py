"""The code constants for the test app agree with recipes/testapp/app.toml, and the fake manifest agrees with both."""

import tomllib
from pathlib import Path

from tests.fakes.manifests import TESTAPP
from threeds_mcp.testapp import TEST_APP_NAME, TEST_APP_TITLE_ID

APP_TOML = Path(__file__).resolve().parent.parent / "recipes" / "testapp" / "app.toml"


def test_constants_match_app_toml():
    recipe = tomllib.loads(APP_TOML.read_text(encoding="utf-8"))
    assert recipe["title_id"] == TEST_APP_TITLE_ID
    assert recipe["process_name"] == TEST_APP_NAME
    assert recipe["title"] == TEST_APP_NAME


def test_fake_manifest_matches():
    assert (TESTAPP.title_id, TESTAPP.process_name) == (TEST_APP_TITLE_ID, TEST_APP_NAME)
