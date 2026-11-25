"""The recipe constants and the three gate bounds that moved into server/deadlines.py (K7-1, N1)."""

from __future__ import annotations

from threeds_mcp.server import deadlines, gate


def test_the_gate_bounds_moved_with_equal_values_and_gate_imports_them_back():
    assert (deadlines.ABORT_ACK_S, deadlines.CLEANUP_TIMEOUT_S, deadlines.RECORD_BOUND_S) == (0.5, 3.0, 1.0)
    assert gate.ABORT_ACK_S is deadlines.ABORT_ACK_S
    assert gate.CLEANUP_TIMEOUT_S is deadlines.CLEANUP_TIMEOUT_S
    assert gate.RECORD_BOUND_S is deadlines.RECORD_BOUND_S


def test_the_recipe_constants_are_the_plans_and_the_overhead_is_built_from_the_gate_bounds():
    assert deadlines.RECIPE_STEP_OVERHEAD_S == 9.5
    assert deadlines.RECIPE_STEP_OVERHEAD_S == (
        deadlines.ABORT_ACK_S + 2 * deadlines.CLEANUP_TIMEOUT_S + deadlines.RECORD_BOUND_S + deadlines.RECIPE_HOST_S + 1.0
    )
    assert (deadlines.RECIPE_STEP_MAX_S, deadlines.RECIPE_FINALLY_MAX_S, deadlines.RECIPE_BOUNDARY_MARGIN_S) == (1800.0, 180.0, 10.0)
    assert (deadlines.RECIPE_RUN_MAX_S, deadlines.RECIPE_RUN_MAX_CAP_S) == (3600.0, 10800.0)
    assert (deadlines.ASK_HUMAN_TIMEOUT_MAX_S, deadlines.ASK_HUMAN_TIMEOUT_DEFAULT_S, deadlines.ASK_HUMAN_REPLY_MARGIN_S) == (120.0, 120.0, 10.0)
    assert (deadlines.DROPS_LINK_WAIT_S, deadlines.DROPS_LINK_TRY_EVERY_S) == (120.0, 5.0)
    assert not hasattr(deadlines, "RECIPE_SEGMENT_MAX_S")  # v5 removed it


def test_n1_the_overhead_follows_the_gate_bounds_when_they_are_retuned():
    """The overhead is built from the names, not their values: load deadlines.py again with a retuned ack and record bound."""
    import importlib.util
    import pathlib
    import sys

    source = pathlib.Path(deadlines.__file__).read_text(encoding="utf-8")
    source = source.replace("ABORT_ACK_S = 0.5", "ABORT_ACK_S = 0.75", 1).replace("RECORD_BOUND_S = 1.0  #", "RECORD_BOUND_S = 2.0  #", 1)
    spec = importlib.util.spec_from_loader("deadlines_retuned", loader=None)
    module = importlib.util.module_from_spec(spec)
    sys.modules["deadlines_retuned"] = module  # dataclasses look the module up by name
    try:
        exec(compile(source, "deadlines_retuned", "exec"), module.__dict__)  # noqa: S102 - our own file, patched in memory
    finally:
        del sys.modules["deadlines_retuned"]
    assert module.RECIPE_STEP_OVERHEAD_S == 0.75 + 2 * 3.0 + 2.0 + module.RECIPE_HOST_S + 1.0
