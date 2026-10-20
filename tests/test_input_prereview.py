"""Adversarial pre-review of lane I (docs/phase1/reviews/I-PREREVIEW.md). Each test FAILS on the reviewed code."""

from types import SimpleNamespace

import pytest

from tests.fakes.input_helpers import input_harness
from tests.fakes.manifests import TESTAPP
from threeds_mcp.input import input_specs
from threeds_mcp.input import tools as input_tools
from threeds_mcp.script import ticks_for
from threeds_mcp.server.facade import Manifest

pytestmark = pytest.mark.anyio

WIDE = "[params]\npress_hold_ms = 190\n"  # the widest hold the calibration file may say


async def test_I1_analog_axis_past_half_counts_as_the_dpad_in_the_combo_check(isolated_env):
    """Rosalina's default combo L+DOWN+SELECT; the step holds L+SELECT and the circle pad full down."""
    h = input_harness("R+Y")
    step = {"buttons": ["L", "SELECT"], "ms": 100, "cpad": [0, -1]}
    text = await h.text("n3ds_sequence", steps=[step])
    assert text.startswith("REFUSED bad_argument") and "menu combo" in text, text
    assert h.rig.guard.plays == []


async def test_I2_combo_spelled_with_a_circle_pad_name_is_not_bypassed_by_the_dpad_name(isolated_env):
    """The alias only goes CP_X -> X. A configured combo that names CP_UP is not matched by a plain UP."""
    h = input_harness("R+CP_UP+START")
    text = await h.text("n3ds_press", buttons=["R", "UP", "START"])
    assert text.startswith("REFUSED bad_argument") and "menu combo" in text, text
    assert h.rig.guard.plays == []


async def test_I3_a_two_tick_neutral_does_not_break_a_hold(isolated_env):
    """A 183 ms, 17 ms neutral (2 ticks = 33 ms), 183 ms ... chain is 617 ms; FBI auto-repeats after 500 ms."""
    h = input_harness(calibration_body=WIDE)
    hold = {"buttons": ["DOWN"], "ms": 183}
    gap = {"buttons": [], "ms": 17}
    text = await h.text("n3ds_sequence", steps=[hold, gap, hold, gap, hold])
    assert text.startswith("REFUSED bad_argument"), text
    assert h.rig.guard.plays == []


def _worst_case_args():
    return {"steps": [{"buttons": [], "ms": 17}] * 300}  # legal: 300 x 2 ticks = 600 ticks = 10 s, sum(ms) = 5.1 s


def test_I4a_sequence_deadline_covers_the_real_play_time():
    spec = next(s for s in input_specs() if s.name == "n3ds_sequence")
    args = _worst_case_args()
    real_s = sum(ticks_for(step["ms"]) for step in args["steps"]) / 60
    assert real_s == 10.0
    assert spec.budget_for(args).deadline_s >= real_s + 2.0  # script + the 2 s input margin


async def test_I4b_sequence_lease_covers_the_real_play_time(isolated_env):
    h = input_harness()
    h.rig.guard.lease_s = 12.0  # real play 10 s + 2 s margin + 2 s lease margin = 14 s needed
    text = await h.text("n3ds_sequence", **_worst_case_args())
    assert text.startswith("REFUSED lease_short"), text
    assert h.rig.guard.plays == []


async def test_I5_ir_health_reads_the_test_apps_edge_log_not_any_manifests(isolated_env):
    other = Manifest(name="aaa", title_id="0004000000000001", process_name="OTHERAPP",
                     logs=("sdmc:/3ds-mcp/other/edges.csv",), writable=(), build_id_symbol="", frame_symbol="")  # fmt: skip
    h = input_harness()
    h.rig.manifests._by_name = {"aaa": other, "testapp": TESTAPP}
    session = SimpleNamespace(console=h.rig)
    assert input_tools._edges_path(session) == "sdmc:/3ds-mcp/testapp/edges.csv"
