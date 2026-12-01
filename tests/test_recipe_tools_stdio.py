"""K7-3 Part B: the four recipe tools over the real stdio server (the every-tool test skips them: they need a recipe file). A one-step
recipe goes in the state folder; check, start, next and end run end to end against the loopback console fakes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.fakes.e2e import FLAGS, calibration_toml, data_of, e2e_server, write_state
from tests.test_e2e_stdio import accept_testapp
from threeds_mcp.config import state_dir

pytestmark = pytest.mark.anyio

RECIPE = """format = 1
name = "tap"
revision = 1
app = "testapp"
title_id = "000400000F3DE700"

[build]
expect = "none"

[[step]]
do = "context"
name = "test_app"
[[step]]
do = "press"
buttons = ["Y"]
"""


async def test_a_one_step_recipe_runs_over_stdio_and_ends_pass_with_its_transcript_lines_in_order(isolated_env):
    write_state(calibration=calibration_toml(flags=FLAGS))
    folder = state_dir() / "recipes" / "testapp"
    folder.mkdir(parents=True)
    (folder / "tap.toml").write_text(RECIPE, encoding="utf-8")
    async with e2e_server() as rig:
        await accept_testapp(rig)
        listing = await rig.call("n3ds_recipe_check")
        assert listing.startswith("OK") and "testapp/tap" in listing, listing
        checked = await rig.call("n3ds_recipe_check", recipe="testapp/tap")
        assert checked.startswith("OK") and "n3ds_press" in data_of(checked)["tools_called"], checked
        assert (await rig.call("n3ds_recipe_next")).startswith("REFUSED console_required")  # no run yet
        started = await rig.call("n3ds_recipe_start", recipe="testapp/tap")
        assert started.startswith("OK"), started
        for _ in range(2):  # one step per call: the context proof, then the press
            nxt = await rig.call("n3ds_recipe_next")
            assert nxt.startswith("OK"), nxt
        assert data_of(nxt)["done"] is True, nxt
        end = await rig.call("n3ds_recipe_end", note="e2e")
        assert end.startswith("OK") and data_of(end)["verdict"] == "PASS", end  # the one verdict: expect = "none", nothing left on
        lines = [json.loads(x) for x in (Path(data_of(started)["folder"]) / "transcript.jsonl").read_text(encoding="utf-8").splitlines()]
        recipe_lines = [(i, x) for i, x in enumerate(lines) if x.get("tool", "").startswith("n3ds_recipe_")]
        assert [x["tool"] for _, x in recipe_lines] == ["n3ds_recipe_start", "n3ds_recipe_next", "n3ds_recipe_next"], lines
        assert lines[-1].get("event") == "end" and lines[-1]["verdict"] == "PASS"  # the run's end line comes last (the end call itself is after the close)
        assert [x.get("event") for x in lines].count("end") == 1
        nexts = {x["call_id"]: i for i, x in recipe_lines if x["tool"] == "n3ds_recipe_next"}
        children = [x for x in lines if "parent_call" in x]
        assert "n3ds_press" in [x.get("tool") for x in children], lines
        assert all(x["parent_call"] in nexts for x in children), lines  # each child names its next's call id
        assert all(nexts[x["parent_call"]] > i for i, x in enumerate(lines) if "parent_call" in x), lines  # a child line comes before its next's
        assert (await rig.call("n3ds_recipe_end")).startswith("REFUSED console_required")
