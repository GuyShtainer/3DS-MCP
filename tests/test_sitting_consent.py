"""K15 part 1: ``n3ds_sitting_consent`` writes the sitting's yes flags only on Guy's yes at the guard (KIT-PLAN section 2.K15).

Fails on today's main: ``screens/consent.py`` does not exist. The guard is a fake that records every question; nothing here
starts a player, a display or a microphone.
"""

from __future__ import annotations

import os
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


def _flag_dir(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    return state


def test_a_symlinked_flag_is_no_yes(tmp_path):
    state = _flag_dir(tmp_path)
    (tmp_path / "real").write_text("r1")
    os.symlink(tmp_path / "real", state / consent.STIMULI_FLAG)
    assert not consent.flag_yes(state, consent.STIMULI_FLAG, "r1")


def test_a_fifo_flag_is_no_yes_and_does_not_block(tmp_path):
    import signal

    state = _flag_dir(tmp_path)
    os.mkfifo(state / consent.STIMULI_FLAG, 0o600)
    def hung(_signum, _frame):
        raise TimeoutError("flag_yes blocked on a fifo")

    old = signal.signal(signal.SIGALRM, hung)  # a blocking read fails this test, it does not hang the run
    signal.alarm(5)
    try:
        assert not consent.flag_yes(state, consent.STIMULI_FLAG, "r1")
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_a_group_or_world_writable_flag_is_no_yes(tmp_path):
    state = _flag_dir(tmp_path)
    consent.write_flag(state, consent.STIMULI_FLAG, "r1")
    assert consent.flag_yes(state, consent.STIMULI_FLAG, "r1")
    os.chmod(state / consent.STIMULI_FLAG, 0o666)
    assert not consent.flag_yes(state, consent.STIMULI_FLAG, "r1")


def test_a_big_flag_is_no_yes(tmp_path):
    state = _flag_dir(tmp_path)
    (state / consent.STIMULI_FLAG).write_text("r1" + " " * 1000)
    os.chmod(state / consent.STIMULI_FLAG, 0o600)
    assert not consent.flag_yes(state, consent.STIMULI_FLAG, "r1")


def test_write_flag_is_atomic_0600_and_replaces_a_wider_file(tmp_path):
    state = _flag_dir(tmp_path)
    old = state / consent.STIMULI_FLAG
    old.write_text("old")
    os.chmod(old, 0o666)
    consent.write_flag(state, consent.STIMULI_FLAG, "r2")
    assert (old.stat().st_mode & 0o777) == 0o600 and old.read_text() == "r2"
    assert [p.name for p in state.iterdir()] == [consent.STIMULI_FLAG]  # no temp file left


def test_a_guard_error_with_no_answer_is_needs_confirm_but_a_no_is_a_no(tmp_path):
    spec, _, _, state = rig(tmp_path, Guard(ConfirmResult(False, "guard gave no usable reply: OSError()")))
    res = call(spec, what="stimuli")
    assert res.reason is Reason.NEEDS_CONFIRM and not list(state.glob("*"))
    for why in ("key n", "timeout", "no"):
        spec, _, _, _ = rig(tmp_path / why.replace(" ", ""), Guard(ConfirmResult(False, why)))
        assert call(spec, what="stimuli").reason is Reason.ANSWERED_NO


def test_the_question_names_no_total_cap(tmp_path):
    spec, _, guard, _ = rig(tmp_path)
    call(spec, what="stimuli")
    assert "no total cap per run" in guard.asked[0][0]


def test_the_yes_is_signed_into_the_run_record_and_a_failed_record_voids_it(tmp_path):
    from threeds_mcp.run.transcript import RecordError

    spec, console, _, state = rig(tmp_path)
    assert call(spec, what="stimuli").cls is ResultClass.OK
    (line,) = console.run.records("consent")
    assert line["what"] == "stimuli"
    real = console.run

    def boom(_entry):
        raise RecordError("full")

    console.run = SimpleNamespace(current=real.current, record=boom)
    consent.clear_flags(state)
    res = call(spec, what="stimuli")
    assert res.cls is ResultClass.FAILED and not consent.flag_yes(state, consent.STIMULI_FLAG, run_name(console))


def test_a_recipe_run_end_clears_both_flags(tmp_path):
    from threeds_mcp.recipes.runner import store_hooks

    store = RunStore(tmp_path / "runs", FakeClock(), inflight=lambda: 0)
    hooks = store_hooks(store, "recipe-x", lambda: None)
    hooks.open_run()
    state = state_dir()
    name = Path(str(store.current().folder)).name
    consent.write_flag(state, consent.STIMULI_FLAG, name)
    consent.write_flag(state, consent.ROOM_MIC_FLAG, name)
    hooks.end_run("UNPROVEN", "n")
    assert not (state / consent.STIMULI_FLAG).exists() and not (state / consent.ROOM_MIC_FLAG).exists()


@pytest.mark.parametrize("after", ["ended", "another run"])
def test_a_yes_that_arrives_after_the_run_changed_or_ended_writes_no_flag(tmp_path, after):
    spec, console, guard, state = rig(tmp_path)
    real = console.run

    async def answer_late(question, tool, timeout_s=None):  # Guy's yes comes while the run is gone or replaced
        console.run = SimpleNamespace(
            current=(lambda: None) if after == "ended" else (lambda: SimpleNamespace(folder="runs/other-run")), record=real.record)
        return ConfirmResult(True)

    guard.confirm = answer_late
    res = call(spec, what="stimuli")
    assert res.cls is ResultClass.REFUSED and "nothing was written" in res.text
    assert not (state / consent.STIMULI_FLAG).exists()
