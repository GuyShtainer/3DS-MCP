"""The runner's app-state tracker (PLAN 4.6.4 v4, v6)."""

from __future__ import annotations

import pytest

from threeds_mcp.recipes.steps import INPUT_STEPS, STEP_TYPES
from threeds_mcp.recipes.tracker import AppTracker


def run(*steps: tuple, state: str = "unknown") -> AppTracker:
    tr = AppTracker()
    tr.state = state  # type: ignore[assignment]
    for do, cls, sent, *kw in steps:
        tr.after(do, cls, sent, **(kw[0] if kw else {}))
    return tr


@pytest.mark.parametrize("do", ["close", "install"])
def test_proving_steps_make_not_running_only_when_ok(do):
    assert run((do, "OK", True)).state == "not_running"
    assert run((do, "FAILED", True), state="running").state == "running"
    assert run((do, "REFUSED", False), state="running").state == "running"


def test_proving_steps_are_the_table_ones():
    assert {d for d, t in STEP_TYPES.items() if t.proves_closed} >= {"close", "install", "processes"}


def test_processes_follows_the_list():
    assert run(("processes", "OK", False, {"process_listed": False})).state == "not_running"
    assert run(("processes", "OK", False, {"process_listed": True})).state == "running"
    assert run(("processes", "OK", False), state="running").state == "running"


@pytest.mark.parametrize("do", ["launch", "catch"])
def test_launch_that_sent_state_is_running(do):
    assert run((do, "OK", True)).state == "running"
    assert run((do, "FAILED", True), state="not_running").state == "running"
    assert run((do, "REFUSED", False), state="not_running").state == "not_running"


@pytest.mark.parametrize("do", sorted(INPUT_STEPS - {"home_back"}))  # an OK home_back proves the app runs: its own test below
def test_input_while_not_running_is_unknown(do):
    tr = run((do, "OK", True), state="not_running")
    assert tr.state == "unknown" and tr.launch_or_input
    assert run((do, "OK", True), state="running").state == "running"
    assert run((do, "REFUSED", False), state="not_running").state == "not_running"


@pytest.mark.parametrize("cls", ["OK", "REFUSED", "FAILED"])
@pytest.mark.parametrize("do", ["ask_human", "reset", "threedsx", "script", "override", "plugin", "mod", "mem_write", "mem_freeze"])
def test_unsettling_steps_set_unknown_for_every_class(do, cls):
    assert run((do, cls, False), state="not_running").state == "unknown"
    assert run((do, cls, False), state="running").state == "unknown"


def test_any_unknown_is_unknown():
    assert run(("close", "UNKNOWN", True), state="not_running").state == "unknown"


def test_crash_check_errf_leg_only():
    assert run(("crash_check", "OK", False, {"errf_leg": True}), state="running").state == "unknown"
    assert run(("crash_check", "OK", False, {"errf_leg": False}), state="running").state == "running"


def test_catch_end_that_killed():
    assert run(("catch_end", "OK", True, {"killed": True}), state="running").state == "not_running"
    assert run(("catch_end", "OK", True, {"killed": False}), state="running").state == "running"


def test_held_refusal_rules():
    tr = AppTracker()
    assert "may be running" in tr.held_refusal("log.txt", flag_on=False)
    assert tr.held_refusal("log.txt", flag_on=True) == ""
    assert "never read" in tr.held_refusal("sd:/x/fsmatrix.csv", flag_on=True)
    tr.state = "not_running"
    assert tr.held_refusal("sd:/x/fsmatrix.csv", flag_on=False) == ""


def test_close_skip_rule():
    assert run().close_skip_reason()
    assert run(state="running").close_skip_reason() == ""
    assert run(("press", "OK", True)).close_skip_reason() == ""  # unknown with an earlier input
    assert run(("ask_human", "OK", False)).close_skip_reason()  # unknown, nothing sent earlier


@pytest.mark.parametrize("cls, sent, state, want", [
    ("OK", True, "unknown", "running"),
    ("OK", True, "not_running", "running"),
    ("FAILED", True, "running", "unknown"),
    ("UNKNOWN", True, "running", "unknown"),
    ("REFUSED", False, "running", "running"),
])
def test_home_back_is_running_only_when_ok(cls, sent, state, want):
    tr = run(("home_back", cls, sent), state=state)
    assert tr.state == want
    assert tr.launch_or_input is (sent and cls != "UNKNOWN")
