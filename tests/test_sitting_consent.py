"""K15 part 1: ``n3ds_sitting_consent`` writes the sitting's yes flags only on Guy's yes at the guard (KIT-PLAN section 2.K15).

Fails on today's main: ``screens/consent.py`` does not exist. The guard is a fake that records every question; nothing here
starts a player, a display or a microphone.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from tests.fakes.clock import FakeClock
from threeds_mcp.config import state_dir
from threeds_mcp.run import RunStore
from threeds_mcp.run.tools import build_run_tools
from threeds_mcp.screens import audio, consent
from threeds_mcp.screens.consent import build_consent_tools
from threeds_mcp.server.facade import ConfirmResult, GuardStatus
from threeds_mcp.server.results import Reason, ResultClass


class Guard:
    def __init__(self, answer: ConfirmResult | Exception = ConfirmResult(True)) -> None:
        self.answer = answer
        self.asked: list[tuple[str, str]] = []

    async def confirm(self, question: str, tool: str, timeout_s: float | None = None) -> ConfirmResult:
        self.asked.append((question, tool))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    async def status(self) -> GuardStatus:
        return GuardStatus(True, 2, True, 50.0, None)


def rig(tmp_path: Path, guard: Guard | None = None, *, open_run: bool = True):
    run = RunStore(tmp_path / "runs", FakeClock(), inflight=lambda: 0)
    if open_run:
        run.start("sit")
    guard = guard if guard is not None else Guard()
    console = SimpleNamespace(run=run, guard=guard)
    state = tmp_path / "state"
    spec = build_consent_tools(console, directory=lambda: state)[0]
    return spec, console, guard, state


def call(spec, **kw):
    return anyio.run(lambda: spec.fn(**kw))


def run_name(console) -> str:
    return Path(str(console.run.current().folder)).name


def test_a_yes_for_stimuli_writes_the_flag_named_for_the_run(tmp_path):
    spec, console, guard, state = rig(tmp_path)
    res = call(spec, what="stimuli")
    assert res.cls is ResultClass.OK
    assert (state / consent.STIMULI_FLAG).read_text() == run_name(console)
    assert not (state / consent.ROOM_MIC_FLAG).exists()
    assert consent.flag_yes(state, consent.STIMULI_FLAG, run_name(console))
    assert len(guard.asked) == 1 and guard.asked[0][1] == "n3ds_sitting_consent" and "second screen" in guard.asked[0][0]


def test_a_yes_for_the_room_mic_writes_the_flag_k14_reads(tmp_path):
    spec, console, guard, state = rig(tmp_path)
    assert call(spec, what="room_mic").cls is ResultClass.OK
    assert (state / "room-mic-yes").read_text() == run_name(console)
    assert audio.room_mic_yes(state, run_name(console)) and not (state / "stimuli-ok").exists()
    assert guard.asked[0][0] == "May the Mac's room microphone record sound during this run?"


@pytest.mark.parametrize("answer", [ConfirmResult(False, "timed out"), ConfirmResult(False), OSError("gone")])
def test_a_no_or_a_guard_error_writes_nothing_and_refuses(tmp_path, answer):
    spec, _, guard, state = rig(tmp_path, Guard(answer))
    res = call(spec, what="stimuli")
    assert res.cls is ResultClass.REFUSED and res.reason in (Reason.ANSWERED_NO, Reason.NEEDS_CONFIRM)
    assert not state.exists() or list(state.iterdir()) == []
    assert len(guard.asked) == 1


def test_no_guard_refuses_and_writes_nothing(tmp_path):
    spec, console, _, state = rig(tmp_path)
    console.guard = None
    assert call(spec, what="room_mic").reason is Reason.NEEDS_CONFIRM and not state.exists()


def test_no_open_run_refuses_before_any_confirm(tmp_path):
    spec, _, guard, state = rig(tmp_path, open_run=False)
    res = call(spec, what="stimuli")
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.BAD_ARGUMENT and "n3ds_run_start" in res.text
    assert guard.asked == [] and not state.exists()


def test_a_bad_kind_refuses_before_any_confirm(tmp_path):
    spec, _, guard, _ = rig(tmp_path)
    for bad in ("", "camera", "STIMULI"):
        assert call(spec, what=bad).reason is Reason.BAD_ARGUMENT
    assert guard.asked == []


def test_a_flag_from_another_run_is_no_yes(tmp_path):
    spec, console, _, state = rig(tmp_path)
    call(spec, what="stimuli")
    other = "some-other-run"
    assert consent.flag_yes(state, consent.STIMULI_FLAG, run_name(console))
    assert not consent.flag_yes(state, consent.STIMULI_FLAG, other)
    assert not consent.flag_yes(state, consent.STIMULI_FLAG, None)  # no run open
    assert not consent.flag_yes(state, "missing-flag", run_name(console))


def test_the_question_is_asked_once_per_call(tmp_path):
    spec, _, guard, _ = rig(tmp_path)
    call(spec, what="stimuli")
    call(spec, what="room_mic")
    assert [tool for _q, tool in guard.asked] == ["n3ds_sitting_consent"] * 2


def test_clear_flags_removes_both_and_reports_what_was_there(tmp_path):
    spec, _, _, state = rig(tmp_path)
    call(spec, what="stimuli")
    call(spec, what="room_mic")
    assert sorted(consent.clear_flags(state)) == ["room-mic-yes", "stimuli-ok"]
    assert consent.clear_flags(state) == [] and list(state.iterdir()) == []


def test_the_run_end_clears_both_flags_and_never_fails_on_them(tmp_path):
    spec, console, _, _ = rig(tmp_path)
    ends = {s.name: s for s in build_run_tools(console, lambda: None)}
    state = state_dir()  # the run tools clear the server's own state folder (the conftest points it at a temp folder)
    consent.write_flag(state, consent.STIMULI_FLAG, run_name(console))
    consent.write_flag(state, consent.ROOM_MIC_FLAG, run_name(console))
    res = anyio.run(lambda: ends["n3ds_run_end"].fn(None, verdict="UNPROVEN", note="n"))
    assert res.cls is ResultClass.OK
    assert not (state / consent.STIMULI_FLAG).exists() and not (state / consent.ROOM_MIC_FLAG).exists()


def test_a_flag_that_cannot_be_removed_does_not_fail_the_run_end(tmp_path):
    _, console, _, _ = rig(tmp_path)
    ends = {s.name: s for s in build_run_tools(console, lambda: None)}
    state = state_dir()
    state.mkdir(parents=True, exist_ok=True)
    (state / consent.STIMULI_FLAG).mkdir()  # unlink on a directory raises OSError (not FileNotFoundError)
    res = anyio.run(lambda: ends["n3ds_run_end"].fn(None, verdict="UNPROVEN", note="n"))
    assert res.cls is ResultClass.OK


def test_the_spec_is_a_local_tool_in_group_all():
    from threeds_mcp.server.groups import TOOL_GROUP, Group

    spec = build_consent_tools(SimpleNamespace(run=None, guard=None))[0]
    assert spec.name == "n3ds_sitting_consent" and spec.kind.name == "LOCAL" and TOOL_GROUP["n3ds_sitting_consent"] is Group.ALL
