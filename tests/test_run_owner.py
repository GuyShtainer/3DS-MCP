"""Phase 4 lane PF: the RunStore owner tag, ``n3ds_run_end`` on a recipe's run, and ``RunStore.pass_refusal``."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from tests.fakes.clock import FakeClock
from threeds_mcp.run import RunRefused, RunStore
from threeds_mcp.run.tools import build_run_tools
from threeds_mcp.server.facade import GuardStatus
from threeds_mcp.server.results import Reason, ResultClass


def make(tmp_path: Path, inflight=lambda: 0) -> RunStore:
    return RunStore(tmp_path, FakeClock(), inflight=inflight)


class Guard:
    async def status(self) -> GuardStatus:
        return GuardStatus(True, 2, True, 50.0, None)


def specs(run: RunStore):
    return {s.name: s for s in build_run_tools(SimpleNamespace(run=run, guard=Guard()), lambda: None)}


def call(spec, **kw):
    return anyio.run(lambda: spec.fn(None, **kw))


def lines(store: RunStore) -> int:
    info = store.current()
    assert info is not None
    return len((Path(info.folder) / "transcript.jsonl").read_text().splitlines())


# ---- the owner tag --------------------------------------------------------------------------
def test_start_tags_the_run_and_a_plain_run_has_no_owner(tmp_path):
    store = make(tmp_path)
    assert store.start("plain").owner == ""
    assert store.current().owner == ""
    store.end("UNPROVEN")
    assert store.start("recipe-x", owner="recipe").owner == "recipe"
    assert store.current().owner == "recipe"
    assert store.end("UNPROVEN", owner="recipe").owner == "recipe"
    assert store.current() is None


@pytest.mark.parametrize("verdict", ["PASS", "FAIL", "UNPROVEN"])
def test_end_with_the_wrong_owner_is_refused_recipe_owned_and_changes_nothing(tmp_path, verdict):
    store = make(tmp_path)
    store.start("recipe-x", owner="recipe")
    store.record({"tool": "a", "class": "OK"})
    before = lines(store)
    with pytest.raises(RunRefused) as err:
        store.end(verdict)  # the plain caller
    assert err.value.code == "recipe_owned" and "n3ds_recipe_end" in err.value.text
    assert store.current() is not None and lines(store) == before
    assert store.end("PASS", owner="recipe").verdict == "PASS"


def test_a_recipe_cannot_end_a_plain_run(tmp_path):
    store = make(tmp_path)
    store.start("plain")
    with pytest.raises(RunRefused) as err:
        store.end("UNPROVEN", owner="recipe")
    assert err.value.code == "recipe_owned"
    assert store.end("UNPROVEN").verdict == "UNPROVEN"


def test_no_run_is_still_no_run_whatever_the_owner(tmp_path):
    with pytest.raises(RunRefused) as err:
        make(tmp_path).end("UNPROVEN", owner="recipe")
    assert err.value.code == "no_run"


def test_a_run_is_refused_while_a_recipe_run_is_open(tmp_path):
    store = make(tmp_path)
    store.start("recipe-x", owner="recipe")
    for owner in ("", "recipe"):
        with pytest.raises(RunRefused) as err:
            store.start("again", owner=owner)
        assert err.value.code == "run_open"


# ---- n3ds_run_end -----------------------------------------------------------------------------
@pytest.mark.parametrize("verdict", ["PASS", "FAIL", "UNPROVEN"])
def test_run_end_on_a_recipe_run_is_refused_busy(tmp_path, verdict):
    store = make(tmp_path)
    tools = specs(store)
    store.start("recipe-x", owner="recipe")
    store.record({"tool": "n3ds_press", "class": "OK"})
    result = call(tools["n3ds_run_end"], verdict=verdict, note="sneaky")
    assert (result.cls, result.reason) == (ResultClass.REFUSED, Reason.BUSY)
    assert "n3ds_recipe_end" in result.text
    assert store.current() is not None and store.current().owner == "recipe"


def test_run_start_while_a_recipe_run_is_open_is_refused_as_today(tmp_path):
    store = make(tmp_path)
    store.start("recipe-x", owner="recipe")
    result = call(specs(store)["n3ds_run_start"], label="mine")
    assert (result.cls, result.reason) == (ResultClass.REFUSED, Reason.BUSY)


def test_run_end_on_a_plain_run_is_unchanged(tmp_path):
    store = make(tmp_path)
    tools = specs(store)
    call(tools["n3ds_run_start"], label="mine")
    assert store.current().owner == ""
    store.record({"tool": "n3ds_press", "class": "OK"})
    ended = call(tools["n3ds_run_end"], verdict="PASS", note="fine")
    assert ended.cls is ResultClass.OK and ended.data["verdict"] == "PASS" and store.current() is None


# ---- pass_refusal ------------------------------------------------------------------------------
def refusal_of_end(store: RunStore, latched=None) -> tuple[str, str] | None:
    """What ``end("PASS")`` raises, as (code, text); None when it would succeed (then it is undone by the caller)."""
    try:
        store.end("PASS", latched=latched, owner="recipe")
    except RunRefused as exc:
        return exc.code, exc.text
    return None


def snapshot(store: RunStore):
    return (lines(store), store._calls, store._console_calls, dict(store._classes), store._unknown, store._first_latch,
            store.current(), store.integrity())  # fmt: skip


def check_rule(store: RunStore, code: str, latched=None) -> None:
    before = snapshot(store)
    text = store.pass_refusal(latched)
    err = store.pass_refusal_error(latched)
    assert text is not None and err is not None and err.code == code and err.text == text
    assert snapshot(store) == before  # side-effect free
    assert refusal_of_end(store, latched) == (code, text)  # equal to end("PASS")'s refusal
    assert store.current() is not None and snapshot(store) == before


def test_pass_refusal_latched(tmp_path):
    store = make(tmp_path)
    store.start("r", owner="recipe")
    store.record({"tool": "a", "class": "OK"})
    check_rule(store, "latched", latched="guard latch: lost")


def test_pass_refusal_unknown_call_in_this_run(tmp_path):
    store = make(tmp_path)
    store.start("r", owner="recipe")
    store.record({"tool": "a", "class": "UNKNOWN"})
    check_rule(store, "unknown_calls")


def test_pass_refusal_latch_seen_during_the_run(tmp_path):
    store = make(tmp_path)
    store.start("r", owner="recipe")
    store.record({"tool": "a", "class": "OK"})
    store.note_latch("combo lost")
    check_rule(store, "latched_earlier")


def test_pass_refusal_unresolved_ledger_entry_from_an_earlier_run(tmp_path):
    store = make(tmp_path)
    store.start("first")
    store.record({"tool": "a", "class": "UNKNOWN"})
    store.end("UNPROVEN")
    store.start("r", owner="recipe")
    store.record({"tool": "a", "class": "OK"})
    check_rule(store, "unknown_pending")


def test_pass_refusal_call_in_flight_and_unreadable_count(tmp_path):
    flight = [1]
    store = make(tmp_path, inflight=lambda: flight[0])
    store.start("r", owner="recipe")
    store.record({"tool": "a", "class": "OK"})
    check_rule(store, "in_flight")
    flight[0] = "?"  # type: ignore[assignment]
    check_rule(store, "in_flight")


def test_pass_refusal_no_console_call(tmp_path):
    store = make(tmp_path)
    store.start("r", owner="recipe")
    check_rule(store, "no_calls")


def test_pass_refusal_broken_transcript(tmp_path):
    store = make(tmp_path)
    store.start("r", owner="recipe")
    store.record({"tool": "a", "class": "OK"})
    path = Path(store.current().folder) / "transcript.jsonl"
    rows = path.read_text().splitlines()
    path.write_text("\n".join(rows[:-1]) + "\n")  # the last line this server wrote is gone
    text = store.pass_refusal(None)
    err = store.pass_refusal_error(None)
    assert err is not None and err.code == "broken" and err.text == text
    assert refusal_of_end(store) == ("broken", text)


def test_pass_refusal_none_when_pass_is_allowed_and_then_end_passes(tmp_path):
    store = make(tmp_path)
    store.start("r", owner="recipe")
    store.record({"tool": "a", "class": "OK"})
    before = snapshot(store)
    assert store.pass_refusal(None) is None and store.pass_refusal_error(None) is None
    assert snapshot(store) == before
    assert store.end("PASS", owner="recipe").verdict == "PASS"


def test_pass_refusal_does_not_judge_the_owner_and_says_so_without_a_run(tmp_path):
    store = make(tmp_path)
    assert store.pass_refusal(None) == "no run is open"
    store.start("r", owner="recipe")
    store.record({"tool": "a", "class": "OK"})
    assert store.pass_refusal(None) is None  # the caller is the owner; end() judges the owner separately
