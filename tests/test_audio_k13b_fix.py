"""K13b fix round (as-built review KIT-K13B-ASBUILT): each test names the finding it fails without."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from threeds_mcp.appprobe.request import encode_script
from threeds_mcp.recipes import emu_bind
from threeds_mcp.recipes.emu_bind import EmuBinding
from threeds_mcp.server.results import Reason, refused

SCRIPT = encode_script([(0, 0, 0, 0, 0)]) if False else None  # replaced below


def _script_bytes() -> bytes:
    from tests.test_emu_seed import FRAMES  # noqa: PLC0415

    return encode_script(FRAMES)


def test_b2_audio_true_still_seeds_the_script(tmp_path, monkeypatch):
    """B2: ``audio`` (and ``plant``) are factory args, not recipe inputs: a resolve that refuses undeclared inputs must not see them."""
    plan = NS(steps=(NS(calls=(NS(tool="n3ds_probe_script", args={"app": "a", "file": "s.bin"}),)),))
    seen: list[dict] = []

    def resolve(recipe, args):
        seen.append(dict(args))
        return refused(Reason.BAD_ARGUMENT, "input 'audio' is not declared by the recipe") if set(args) & {"audio", "plant"} else plan

    binding = EmuBinding(runs_root=lambda: tmp_path, environ={}, noise=lambda: None, workdir=lambda: tmp_path)
    monkeypatch.setattr(binding, "resolve", resolve)
    got: dict = {}
    monkeypatch.setattr(emu_bind, "batch_factory", lambda **kw: got.update(kw))
    binding.harness_factory()
    script = tmp_path / "s.bin"
    script.write_bytes(_script_bytes())
    plan.steps[0].calls[0].args["file"] = str(script)
    seed = got["seed_files"]("rec", {"audio": "1", "plant": "1", "x": "y"})
    assert seen == [{"x": "y"}] and seed  # the script is in the seed, and the recipe saw only its own input


def test_b2_a_seed_lookup_that_fails_raises_not_empty():
    from threeds_mcp.recipes import emu_seed  # noqa: PLC0415

    bad = emu_seed.script_seed(lambda r, a: refused(Reason.BAD_ARGUMENT, "input 'zz' is not declared"))
    with pytest.raises(ValueError, match="not declared"):
        bad("rec", {"zz": "1"})


# ---- S1: an offset at the search edge or an ambiguous peak is never a number ---------------------------------------------
def _train(seconds, seed=7):
    from tests.test_audio_compare import train  # noqa: PLC0415

    return train(seconds, seed)


def _render(events, seconds, delay_s=0.0, rate=4000):
    from tests.test_audio_compare import render  # noqa: PLC0415

    return render(events, seconds, rate=rate, delay_s=delay_s)


def test_s1_a_lag_past_half_the_clip_is_not_a_number():
    """With the coarse pass a lag is searched wherever half of the shorter clip still overlaps; one beyond that is never a number."""
    from threeds_mcp.recipes.audiocmp import compare_audio  # noqa: PLC0415

    events = _train(40.0)
    got = compare_audio(_render(events, 40.0, delay_s=30.0), 4000, _render(events, 40.0), 4000)  # the console's copy starts 30 s late: most of it is lost
    assert got.differs or got.offset_ms is None  # never a clean measured offset


def test_s1_rest_a_weak_best_lag_at_the_search_edge_is_never_a_number():
    """S1 rest: a best lag at the edge of the search with a coefficient under 0.5 used to come back as +-5000 ms next to "audio differs"."""
    import random  # noqa: PLC0415

    from threeds_mcp.recipes.audiocmp import offset_search  # noqa: PLC0415

    rng = random.Random(5)
    ref = [abs(rng.gauss(0, 1)) for _ in range(3000)]
    edge = 100
    other = [0.0] * edge + [0.38 * v + abs(rng.gauss(0, 1)) for v in ref]  # a weak copy exactly at the edge lag
    offset, corr, _why = offset_search(ref, other, edge)
    assert corr < 0.5 and offset is None


def test_s1_a_periodic_clip_one_loop_away_is_ambiguous():
    from threeds_mcp.recipes.audiocmp import compare_audio

    loop = _render(_train(4.0, seed=3), 4.0)
    looped = loop * 10  # 40 s of a 4 s loop
    got = compare_audio(looped, 4000, looped, 4000)
    assert got.offset_ms is None and "ambiguous" in got.unmeasured


def test_s1_a_clean_offset_still_reads_as_a_number():
    from threeds_mcp.recipes.audiocmp import compare_audio

    events = _train(40.0)
    got = compare_audio(_render(events, 40.0, delay_s=0.5), 4000, _render(events, 40.0), 4000)
    assert got.offset_ms == pytest.approx(500.0, abs=10.0) and not got.unmeasured


# ---- the tool: N1, N2, N4 ------------------------------------------------------------------------------------------
pytestmark = pytest.mark.anyio


async def test_n1_a_silent_console_clip_is_not_compared(tmp_path):
    from tests.test_audio_compare import AudioHarness, plan_of_audio, stereo_clip, train, write_mono_wav  # noqa: PLC0415
    from tests.test_emu_vs_hw import hardware_folder, tool  # noqa: PLC0415
    from threeds_mcp.server.results import ok  # noqa: PLC0415

    plan = plan_of_audio(30)

    async def hardware(session, recipe, inputs):
        run = hardware_folder(tmp_path / "runs", "hw-1", 10)
        write_mono_wav(tmp_path / "runs" / run / "audio" / "audio-1.wav", [0] * (16000 * 30))
        return ok("ran", run=run, audio_steps={plan.steps[-1].step.id: "audio-1.wav"})

    res = await tool(tmp_path, AudioHarness(stereo_clip(train(30.0), 30.0)), hardware=hardware, plan=plan)(None, "mini", audio=True)
    assert res.data["audio_state"].startswith("not compared") and "silent" in res.data["audio_state"] and "audio_differs" not in res.data


async def test_n2_the_clip_is_picked_by_its_step_not_by_size(tmp_path):
    from tests.test_audio_compare import AudioHarness, plan_of_audio, stereo_clip, train, write_mono_wav, render  # noqa: PLC0415
    from tests.test_emu_vs_hw import hardware_folder, tool  # noqa: PLC0415
    from threeds_mcp.server.results import ok  # noqa: PLC0415

    events, plan = train(30.0), plan_of_audio(30)

    async def hardware(session, recipe, inputs):
        run = hardware_folder(tmp_path / "runs", "hw-1", 10)
        folder = tmp_path / "runs" / run / "audio"
        write_mono_wav(folder / "audio-big.wav", render(train(60.0, seed=2), 60.0))  # a bigger clip of a step the emulator never marked
        write_mono_wav(folder / "audio-mine.wav", render(events, 30.0))
        return ok("ran", run=run, audio_steps={"elsewhere": "audio-big.wav", plan.steps[-1].step.id: "audio-mine.wav"})

    res = await tool(tmp_path, AudioHarness(stereo_clip(events, 30.0)), hardware=hardware, plan=plan)(None, "mini", audio=True)
    assert res.data["audio_console_clip"] == "audio-mine.wav" and res.data["audio_differs"] is False


async def test_n4_a_failed_save_of_the_emulator_clip_is_reported(tmp_path, monkeypatch):
    from tests.test_audio_compare import audio_tool, stereo_clip, train  # noqa: PLC0415
    from threeds_mcp.recipes import emu_tool  # noqa: PLC0415

    def boom(*a, **k):
        raise emu_tool.EvidenceRefused("disk full")

    monkeypatch.setattr(emu_tool, "evidence_path", boom)
    events = train(30.0)
    res = await audio_tool(tmp_path, stereo_clip(events, 30.0), 30, events=events)(None, "mini", audio=True)
    assert res.data["audio_state"] == "compared" and "not saved" in res.data["audio_text"] and res.data["audio_emulator_clip"] == ""


# ---- S2: a size guard on the emulator's clip --------------------------------------------------------------------------
def test_s2_a_job_audio_file_over_the_cap_is_refused_from_its_header(tmp_path):
    import wave  # noqa: PLC0415

    from threeds_mcp.recipes import backend_emu  # noqa: PLC0415
    from threeds_mcp.recipes.backend_emu_batch import read_job_audio  # noqa: PLC0415

    path = tmp_path / "audio.wav"
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(100)  # 100 Hz: 61000 frames are 610 s
        handle.writeframes(b"\x00\x00\x00\x00" * 61000)
    with pytest.raises(backend_emu.ClipTooLong):
        read_job_audio(path)


def test_s2_the_lazpy_harness_stops_keeping_audio_past_the_cap(tmp_path, monkeypatch):
    import array  # noqa: PLC0415
    import sys  # noqa: PLC0415

    from threeds_mcp.recipes import backend_emu  # noqa: PLC0415

    class Emu:
        def __init__(self, *a, **kw): ...
        def run(self, frames, **kw):
            return NS(audio=array.array("h", [1, 1] * 100), audio_rate=100)
        def close(self): ...

    monkeypatch.setitem(sys.modules, "libazahar", NS(LibAzaharError=RuntimeError, Emulator=Emu, Buttons=int))
    harness = backend_emu.LazpyHarness(tmp_path / "a.3dsx", tmp_path, audio=True)
    for _ in range(4):
        harness.advance(1)
    assert harness.audio_clip().frames == 4
    monkeypatch.setattr(backend_emu, "EMU_CLIP_MAX_S", 1.0)  # 1 s at 100 Hz stereo 16-bit is 400 bytes; each run adds 400
    harness.advance(1)
    harness.advance(1)
    with pytest.raises(backend_emu.ClipTooLong):
        harness.audio_clip()


# ---- ruling 2: the audio step on the emulator -------------------------------------------------------------------------
async def test_ruling_2_the_audio_step_advances_the_frames_and_marks_its_span():
    from tests.test_audio_compare import AudioHarness, plan_of_audio  # noqa: PLC0415
    from threeds_mcp.recipes.backend_emu import run_emulator, skip_unsupported  # noqa: PLC0415
    import tempfile  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    plan = plan_of_audio(2, 3)
    marked, skipped = skip_unsupported(plan)
    audio_id = plan.steps[-1].step.id
    assert audio_id not in skipped and marked.steps[-1].calls[0].tool == "emu_audio"
    harness = AudioHarness(None)
    with tempfile.TemporaryDirectory() as tmp:
        done = await run_emulator(plan, Path(tmp) / "run", lambda: harness, run_id="emu-t")
    assert harness.log[-1] == ("advance", 120) and done.audio_spans == {audio_id: (180, 300)}  # 3 s of sleep, then 2 s of audio
    assert audio_id not in done.skipped


# ---- fix round 2 ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("late_s", [8, 15, 25])
async def test_b1_c_a_console_clip_that_starts_late_reads_the_right_offset(tmp_path, late_s):
    """B1 (review test c): the same audio on both sides; the console's clip starts ``late_s`` after the emulator's step does (the launch, the
    script's probe, the device listing). It reads that lag, never "audio differs"."""
    from tests.test_audio_compare import RATE, AudioHarness, plan_of_audio, stereo_clip, train, write_mono_wav, render  # noqa: PLC0415
    from tests.test_emu_vs_hw import hardware_folder, tool  # noqa: PLC0415
    from threeds_mcp.server.results import ok  # noqa: PLC0415

    events, plan = train(90.0), plan_of_audio(30, 10)  # the step starts at frame 600 (10 s) and runs 30 s

    async def hardware(session, recipe, inputs):
        run = hardware_folder(tmp_path / "runs", "hw-1", 10)
        whole = render(events, 90.0)
        write_mono_wav(tmp_path / "runs" / run / "audio" / "audio-1.wav", whole[(10 + late_s) * RATE : (40 + late_s) * RATE])
        return ok("ran", run=run, audio_steps={plan.steps[-1].step.id: "audio-1.wav"})

    res = await tool(tmp_path, AudioHarness(stereo_clip(events, 90.0)), hardware=hardware, plan=plan)(None, "mini", audio=True)
    assert res.data["audio_state"] == "compared", res.data
    assert res.data["audio_differs"] is False and res.data["audio_offset_ms"] == pytest.approx(-late_s * 1000.0, abs=20.0)


async def test_b1_c_a_lag_beyond_the_kept_audio_is_not_compared(tmp_path):
    from tests.test_audio_compare import RATE, AudioHarness, plan_of_audio, stereo_clip, train, write_mono_wav, render  # noqa: PLC0415
    from tests.test_emu_vs_hw import hardware_folder, tool  # noqa: PLC0415
    from threeds_mcp.server.results import ok  # noqa: PLC0415

    events, plan = train(200.0), plan_of_audio(30, 10)

    async def hardware(session, recipe, inputs):
        run = hardware_folder(tmp_path / "runs", "hw-1", 10)
        write_mono_wav(tmp_path / "runs" / run / "audio" / "audio-1.wav", render(events, 200.0)[150 * RATE : 180 * RATE])  # 140 s after the step: past the emulator's audio
        return ok("ran", run=run, audio_steps={plan.steps[-1].step.id: "audio-1.wav"})

    res = await tool(tmp_path, AudioHarness(stereo_clip(events, 90.0)), hardware=hardware, plan=plan)(None, "mini", audio=True)
    assert res.data["audio_state"].startswith("not compared") or res.data.get("audio_differs") is True  # never a clean measured offset


def test_b1_the_window_around_a_span_keeps_about_60_s_each_side():
    import array  # noqa: PLC0415

    from threeds_mcp.recipes.backend_emu import AudioClip  # noqa: PLC0415

    clip = AudioClip(array.array("h", [1] * (100 * 2 * 300)), 2, 100, 300 * 60)  # 300 s at 100 Hz stereo
    wide, lead = clip.window_around(100 * 60, 130 * 60)
    assert lead == pytest.approx(60.0) and len(wide.samples) / 2 / 100 == pytest.approx(150.0)
    near, lead = clip.window_around(10 * 60, 40 * 60)  # the run's own start limits the margin before
    assert lead == pytest.approx(10.0) and len(near.samples) / 2 / 100 == pytest.approx(100.0)
    assert clip.window_around(290 * 60, 400 * 60) is None


def test_s2_rest_a_run_over_the_keep_cap_does_not_ask_the_job_for_audio(tmp_path):
    from threeds_mcp.recipes.backend_emu import EMU_CLIP_MAX_S, FPS  # noqa: PLC0415
    from threeds_mcp.recipes.backend_emu_batch import BatchHarness, RecordingHarness  # noqa: PLC0415

    rec = RecordingHarness(audio=True)
    rec.advance(int(EMU_CLIP_MAX_S * FPS) + 60)
    timeline = rec.timeline()
    assert timeline.audio is False and "not kept" in timeline.audio_off and "audio" not in timeline.document()
    batch = BatchHarness(tmp_path / "a.3dsx", tmp_path / "w", tmp_path / "wrap", False, {}, {})
    assert batch.spec(timeline, {})["pull"] == []  # nothing is written or pulled
    short = RecordingHarness(audio=True)
    short.advance(600)
    assert short.timeline().audio is True and batch.spec(short.timeline(), {})["pull"] == ["audio.wav"]


async def test_new1_the_emulator_audio_step_is_ok_only_when_audio_was_kept(tmp_path):
    from tests.test_audio_compare import AudioHarness, plan_of_audio  # noqa: PLC0415
    from threeds_mcp.recipes.backend_emu import run_emulator  # noqa: PLC0415

    plan = plan_of_audio(2, 0)
    audio_id = plan.steps[-1].step.id
    done = await run_emulator(plan, tmp_path / "run", lambda: AudioHarness(None), run_id="emu-n1")  # the harness has no audio
    record = next(r for r in done.records if r.id == audio_id)
    assert record.cls.name == "REFUSED" and "audio was not kept" in record.text and done.verdict != "PASS"


async def test_new1_a_harness_that_says_why_not_gives_that_reason(tmp_path):
    from tests.test_audio_compare import AudioHarness, plan_of_audio  # noqa: PLC0415
    from threeds_mcp.recipes.backend_emu import run_emulator  # noqa: PLC0415

    class Off(AudioHarness):
        def audio_status(self):
            return "the emulator's audio is longer than 600 s: it is not kept"

    plan = plan_of_audio(2, 0)
    done = await run_emulator(plan, tmp_path / "run", lambda: Off(None), run_id="emu-n1b")
    record = next(r for r in done.records if r.id == plan.steps[-1].step.id)
    assert record.cls.name == "REFUSED" and "longer than 600 s" in record.text


async def test_new1_with_audio_kept_the_step_is_ok_and_runs_on_for_the_margin(tmp_path):
    from tests.test_audio_compare import AudioHarness, plan_of_audio, stereo_clip, train  # noqa: PLC0415
    from threeds_mcp.recipes.backend_emu import run_emulator  # noqa: PLC0415

    class On(AudioHarness):
        def audio_status(self):
            return ""

    plan = plan_of_audio(2, 0)
    harness = On(stereo_clip(train(5.0), 5.0))
    done = await run_emulator(plan, tmp_path / "run", lambda: harness, run_id="emu-n1c")
    record = next(r for r in done.records if r.id == plan.steps[-1].step.id)
    assert record.cls.name == "OK" and harness.log[-1] == ("advance", 3600) and harness.log[-2] == ("advance", 120)


def test_new2_the_window_is_decimated_to_16_khz_before_the_analysis():
    import array  # noqa: PLC0415

    from threeds_mcp.recipes.audiocmp import decimate  # noqa: PLC0415

    light, rate = decimate(array.array("d", range(32728)), 32728.0)
    assert rate == pytest.approx(16364.0) and len(light) == 16364 and light[0] == pytest.approx(0.5)
    same, rate = decimate(array.array("d", range(10)), 16000.0)
    assert rate == 16000.0 and len(same) == 10


async def test_new2_the_step_numbers_are_taken_from_the_decimated_window(tmp_path, monkeypatch):
    from tests.test_audio_compare import AudioHarness, plan_of_audio, stereo_clip, train  # noqa: PLC0415
    from threeds_mcp.recipes.backend_emu import run_emulator  # noqa: PLC0415
    from threeds_mcp.screens import audio as console_audio  # noqa: PLC0415

    rates: list[float] = []
    real = console_audio.analyse
    monkeypatch.setattr(console_audio, "analyse", lambda samples, rate, *a, **k: (rates.append(rate), real(samples, rate, *a, **k))[1])
    plan = plan_of_audio(2, 0)
    await run_emulator(plan, tmp_path / "run", lambda: AudioHarness(stereo_clip(train(5.0), 5.0)), run_id="emu-n2")
    from tests.test_audio_compare import EMU_RATE  # noqa: PLC0415

    assert rates and rates[0] == pytest.approx(EMU_RATE / (EMU_RATE // 16000)) and rates[0] <= 16500


def test_b2_rest_the_seed_lookup_refusal_is_bad_argument(tmp_path):
    from threeds_mcp.recipes.backend_emu_batch import batch_factory  # noqa: PLC0415
    from threeds_mcp.recipes import emu_seed  # noqa: PLC0415

    bad = emu_seed.script_seed(lambda r, a: refused(Reason.BAD_ARGUMENT, "input 'zz' is not declared"))
    app = tmp_path / "a.3dsx"
    app.write_bytes(b"x")
    factory = batch_factory(app=lambda recipe: app, seed_files=bad, workdir=lambda: tmp_path, environ={})
    from threeds_mcp.recipes.backend_emu import EmulatorUnavailable  # noqa: PLC0415

    with pytest.raises(EmulatorUnavailable) as raised:
        factory("pc", "rec", {"zz": "1"})
    assert raised.value.reason is Reason.BAD_ARGUMENT


def test_n2_rest_the_clip_of_a_step_is_read_from_real_step_records():
    from threeds_mcp.recipes.emu_bind import audio_files_of  # noqa: PLC0415
    from threeds_mcp.recipes.runner import StepRecord  # noqa: PLC0415
    from threeds_mcp.server.results import ResultClass  # noqa: PLC0415

    records = [
        StepRecord(1, "shot", "screenshot", False, ResultClass.OK, data={"file": "shot.png"}),
        StepRecord(2, "listen", "audio", False, ResultClass.OK, data={"file": "audio-2026.wav"}),
        StepRecord(3, "later", "audio", False, ResultClass.OK, data={}),
        StepRecord(4, "skipped", "audio", False, ResultClass.OK, skipped="not on the emulator"),
    ]
    assert audio_files_of(records) == {"listen": "audio-2026.wav"}


# ---- fix round 3 ---------------------------------------------------------------------------------------------------------
def _looped(loop_s, total_s, rate=2000):
    from tests.test_audio_compare import render  # noqa: PLC0415

    loop = render(_train(loop_s, seed=11), loop_s, rate=rate)
    return (loop * (int(total_s / loop_s) + 2))[: int(total_s * rate)]


@pytest.mark.parametrize("loop_s", [60, 90, 120, 180])
def test_b1_round3_looped_music_with_a_late_console_clip_reads_the_lag(loop_s):
    """B1: the coarse search covers only a console clip starting 10 s before to 60 s after the step, so a copy one loop away is out of range."""
    from threeds_mcp.recipes.audiocmp import compare_audio  # noqa: PLC0415

    rate, whole = 2000, _looped(loop_s, 300.0)
    emu = whole[: 210 * rate]  # 60 s lead, a 90 s step, 60 s tail
    console = whole[(60 + 15) * rate : (60 + 15 + 90) * rate]  # starts 15 s after the step does
    got = compare_audio(console, rate, emu, rate, origin_s=60.0)
    assert not got.unmeasured and got.offset_ms == pytest.approx(-15000.0, abs=30.0) and got.corr > 0.9, got


def test_b1_round3_a_30_s_loop_stays_ambiguous_and_names_lags_from_the_steps_start():
    from threeds_mcp.recipes.audiocmp import compare_audio  # noqa: PLC0415

    rate, whole = 2000, _looped(30, 300.0)
    got = compare_audio(whole[75 * rate : 165 * rate], rate, whole[: 210 * rate], rate, origin_s=60.0)
    assert got.offset_ms is None and "ambiguous" in got.unmeasured
    assert "-15000" in got.unmeasured and "-45000" in got.unmeasured  # the step's frame, not the wide window's raw lags


def test_round3_when_the_audio_differs_there_is_no_offset_and_no_drift():
    from threeds_mcp.recipes.audiocmp import as_data, compare_audio  # noqa: PLC0415

    rate = 2000
    a, b = _looped(300, 150.0), _render(_train(150.0, seed=99), 150.0, rate=rate)
    got = compare_audio(b, rate, a, rate, origin_s=20.0)
    assert got.differs and got.offset_ms is None and got.drift_ppm is None
    data = as_data(got)
    assert data["audio_offset_ms"] is None and data["audio_drift_ppm"] is None and data["audio_differs"] is True


def test_round3_weak_windows_count_from_the_steps_start():
    """A wide window with 20 s of lead lists the same weak seconds as the same clips with the lead cut off."""
    from threeds_mcp.recipes.audiocmp import compare_audio  # noqa: PLC0415

    rate = 2000
    good, other = _render(_train(150.0, seed=5), 150.0, rate=rate), _render(_train(150.0, seed=99), 150.0, rate=rate)
    console = good[20 * rate : 50 * rate] + other[50 * rate : 110 * rate]  # 30 s alike, then different music
    wide = compare_audio(console, rate, good, rate, origin_s=20.0)
    cut = compare_audio(console, rate, good[20 * rate :], rate, origin_s=0.0)
    assert wide.differs and wide.weak_windows_s and wide.weak_windows_s == cut.weak_windows_s


async def test_round3_without_audio_true_the_audio_step_is_a_sleep_listed_as_skipped(tmp_path):
    from tests.test_audio_compare import AudioHarness, plan_of_audio  # noqa: PLC0415
    from threeds_mcp.recipes.backend_emu import run_emulator  # noqa: PLC0415

    plan = plan_of_audio(2, 0)
    audio_id = plan.steps[-1].step.id
    harness = AudioHarness(None)
    done = await run_emulator(plan, tmp_path / "run", lambda: harness, run_id="emu-r3", audio=False)
    record = next(r for r in done.records if r.id == audio_id)
    assert record.cls.name == "OK" and audio_id in done.skipped and done.verdict != "PASS"
    assert harness.log[-1] == ("advance", 120) and ("advance", 3600) not in harness.log and done.audio_spans == {}
