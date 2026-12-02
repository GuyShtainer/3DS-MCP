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


def test_s1_a_best_lag_at_the_search_edge_is_not_measured():
    import math  # noqa: PLC0415

    from threeds_mcp.recipes.audiocmp import compare_audio  # noqa: PLC0415

    def swell(delay_s):  # a slow 20 s swell: the overlap at 5 s still correlates well, and the true lag (6 s) lies past the search
        return [int(12000 * (1 + math.sin(2 * math.pi * (i / 4000 - delay_s) / 20)) / 2 * math.sin(i * 0.4)) for i in range(4000 * 40)]

    got = compare_audio(swell(6.0), 4000, swell(0.0), 4000)
    assert got.offset_ms is None and "edge" in got.unmeasured and got.differs is False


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
