"""B2 lane X4: the emulator backend of ``n3ds_explore_emu`` on the fake ``lazpy-py --pyjob`` wrapper (no emulator, no PC, no console)."""

from __future__ import annotations

import json

import pytest

from tests.test_emu_batch import PC_HOST, FakeWrapper, config
from threeds_mcp.explore.emulator import EmulatorBackend, log_inputs
from threeds_mcp.explore.model import Action, ExploreLog, GEN_VERSION, Sent
from threeds_mcp.recipes.backend_emu import EmulatorUnavailable
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio

FAULT_PC = 0x100123


def symbolize(pc: int) -> str | None:
    return "kit_crash_here" if 0x100100 <= pc < 0x100200 else None


def press(button: str, gap_ms: int, hold_ms: int = 100) -> Sent:
    return Sent(Action("press", {"buttons": [button], "hold_ms": hold_ms}, gap_ms), 0, "OK")


def touch(x: int, y: int, gap_ms: int, hold_ms: int = 100) -> Sent:
    return Sent(Action("touch", {"x": x, "y": y, "hold_ms": hold_ms}, gap_ms), 0, "OK")


def make_log(*sent: Sent) -> ExploreLog:
    return ExploreLog(7, GEN_VERSION, "cold_boot", tuple(sent))


def backend(tmp_path, wrapper, calls=None, start=None):
    def factory(host, recipe, args):
        if calls is not None:
            calls.append((host, recipe, dict(args)))
        return config(tmp_path, wrapper)

    return EmulatorBackend(factory, {"app": "testapp"}, start, symbolize)


async def test_timeline_carries_exact_inputs_and_stop_on_fault(tmp_path):
    wrapper = FakeWrapper()
    calls: list = []
    log = make_log(press("A", 1000), touch(10, 20, 900, 100))
    out = await backend(tmp_path, wrapper, calls).replay(log, 2.0)
    argv = wrapper.specs[0]["argv"]
    assert "--stop-on-fault" in argv and "--exact-inputs" in argv
    assert wrapper.timelines[0]["inputs"] == [[61, "b", ["A"]], [67, "b", []], [121, "t", 10, 20], [127, "u"]]
    assert out.signature is None and out.kind == "none" and out.stop_class == "none"
    assert calls == [("pc", "explore", {"app": "testapp"})]


async def test_fault_result_becomes_signature(tmp_path):
    reply = {"stopped_by": "fault", "frames": 90, "fault": {"pc": FAULT_PC, "address": 0x10, "frame": 90}}
    out = await backend(tmp_path, FakeWrapper(reply=reply)).replay(make_log(press("A", 1000)), 2.0)
    assert out.signature == ("fault", "kit_crash_here") and out.kind == "fault" and out.at_ms == 1500
    assert out.stop_class == "none" and out.evidence["address"] == 0x10 and out.evidence["frame"] == 90
    unnamed = {"stopped_by": "fault", "frames": 90, "fault": {"pc": 0x2000, "address": 0, "frame": 90}}
    out = await backend(tmp_path, FakeWrapper(reply=unnamed)).replay(make_log(press("A", 1000)), 2.0)
    assert out.signature == ("fault", 0x2000)


async def test_guest_error_becomes_its_first_word(tmp_path):
    reply = {"stopped_by": "guest_error", "frames": 30, "message": "Data abort near x"}
    out = await backend(tmp_path, FakeWrapper(reply=reply)).replay(make_log(press("A", 100)), 1.0)
    assert out.signature == ("guest_error", "Data") and out.kind == "guest_error"


async def test_cut_job_stops_at_failure_plus_watch(tmp_path):
    wrapper = FakeWrapper()
    log = make_log(press("A", 1000), press("B", 1900, 150))  # B is down from frame 181 to 190
    await backend(tmp_path, wrapper).replay(log, 2.0)
    last_release = 190
    assert wrapper.timelines[0]["frames"] == last_release + 2 + 120  # the last input, the settle frames, then 120 watch frames
    await backend(tmp_path, wrapper).replay(log, 0.5)
    assert wrapper.timelines[1]["frames"] == last_release + 2 + 30


async def test_an_empty_log_still_runs_the_watch(tmp_path):
    wrapper = FakeWrapper()
    await backend(tmp_path, wrapper).replay(make_log(), 1.0)
    assert wrapper.timelines[0]["frames"] == 60 and wrapper.timelines[0]["inputs"] == []


async def test_stick_weight_refused(tmp_path):
    stick = Sent(Action("stick", {"steps": [{"cpad": [0.0, 1.0], "ms": 300}, {"buttons": [], "ms": 100}]}, 100), 500, "OK")
    wrapper = FakeWrapper()
    with pytest.raises(Refused) as caught:
        await backend(tmp_path, wrapper).replay(make_log(press("A", 100), stick), 1.0)
    assert caught.value.reason == Reason.BAD_ARGUMENT and "stick" in str(caught.value) and not wrapper.calls


async def test_older_core_is_emulator_unavailable(tmp_path):
    failed = json.dumps({"stopped_by": "error", "frames": 0, "error": "NeedsLazpyCore: the call needs our patched core"})
    wrapper = FakeWrapper(script_out=failed, res={"rc": 3})
    with pytest.raises(EmulatorUnavailable) as caught:
        await backend(tmp_path, wrapper).replay(make_log(press("A", 100)), 1.0)
    assert caught.value.reason == Reason.EMULATOR_UNAVAILABLE and "lazpy.3" in str(caught.value)


async def test_a_job_on_another_host_is_unavailable_never_ok(tmp_path):
    with pytest.raises(EmulatorUnavailable):
        await backend(tmp_path, FakeWrapper(res={"host": "mac"})).replay(make_log(press("A", 100)), 1.0)
    assert PC_HOST.startswith("pc")


async def test_a_refused_sent_action_is_not_played(tmp_path):
    wrapper = FakeWrapper()
    refused = Sent(Action("press", {"buttons": ["B"], "hold_ms": 100}, 100), 500, "REFUSED")
    await backend(tmp_path, wrapper).replay(make_log(press("A", 1000), refused), 1.0)
    assert [row for row in wrapper.timelines[0]["inputs"] if row[1] == "b" and row[2]] == [[61, "b", ["A"]]]


async def test_reset_is_a_no_op_and_the_start_name_reaches_the_factory(tmp_path):
    calls: list = []
    back = backend(tmp_path, FakeWrapper(), calls, start="set/menu")
    assert back.name == "emulator" and await back.reset() is None and not calls
    await back.replay(make_log(press("A", 100)), 1.0)
    assert calls[0][2] == {"app": "testapp", "start": "set/menu"}


def test_swipe_and_chord_rows_and_a_clamped_release():
    swipe = Sent(Action("swipe", {"x0": 0, "y0": 0, "x1": 40, "y1": 40, "ms": 100}, 0), 0, "OK")
    chord = Sent(Action("chord", {"buttons": ["ZL", "ZR", "A"], "hold_ms": 100}, 100), 500, "OK")
    rows, end = log_inputs(make_log(swipe, chord))
    touches = [r for r in rows if r[1] == "t"]
    assert touches[0][:2] == (1, "t") and touches[0][2:] == (0, 0) and touches[-1][2:] == (40, 40)
    assert rows[-1] == (end, "b", []) and [r for r in rows if r[1] == "b"][0][2] == ["ZL", "ZR", "A"]
    assert [r[0] for r in rows] == sorted(r[0] for r in rows)


def test_timeline_follows_the_gaps_not_t_ms():
    """M3: t_ms is the first run's time; a shortened gap_ms must move the rows earlier."""
    def at(gap_ms):
        sent = Sent(Action("press", {"buttons": ["A"], "hold_ms": 100}, gap_ms), 6000, "OK")
        return log_inputs(make_log(sent))[0][0][0]

    assert at(6000) == 361 and at(100) == 7


async def test_the_cut_of_a_long_emulator_log_keeps_the_trigger():
    """B2 fix C B2: ``_emulator_run`` records each ``t_ms`` from the emulator's own frame arithmetic, so a fault 2 frames after its input
    is never cut away, however long the log (before: the recorded time ran ~5 ms per action ahead and 619 of 628 triggers were lost)."""
    from types import SimpleNamespace  # noqa: PLC0415

    from tests.test_explore_model import CAP_MS, weights  # noqa: PLC0415
    from threeds_mcp.explore.model import GenConfig, Outcome  # noqa: PLC0415
    from threeds_mcp.explore.tools import _emulator_run, cut_at  # noqa: PLC0415

    class Stub:
        async def reset(self) -> None:
            return None

        async def replay(self, log: ExploreLog, watch_s: float) -> Outcome:
            return Outcome(None, 0, "none", {}, "none")

    plan = SimpleNamespace(seed=7, weights=weights({"press": 5, "touch": 3, "swipe": 1, "chord": 0, "stick": 0}, []), gen=GenConfig(hold_cap_ms=CAP_MS), seconds=600)
    log = (await _emulator_run(Stub(), plan, None)).log
    assert len(log.sent) >= 300
    starts = [r[0] for r in log_inputs(log)[0] if r[1] in ("b", "t")]
    first_rows, seen = [], set()
    cursor = 1
    from threeds_mcp.explore.emulator import _action_rows  # noqa: PLC0415

    for sent in log.sent:  # the real start frame of every action, read from the rows the runner plays
        start = cursor + int(sent.action.gap_ms * 60 / 1000)
        _, cursor = _action_rows(sent.action.kind, sent.action.args, start)
        first_rows.append(start)
    assert set(first_rows) <= set(starts)
    for index in (0, len(log.sent) // 2, len(log.sent) - 1):
        at_ms = int((first_rows[index] + 2) * 1000 / 60)  # a fault 2 frames after the input started
        assert log.sent[index] in cut_at(log, at_ms)
