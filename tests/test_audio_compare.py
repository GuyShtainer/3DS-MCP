"""K13b: the console-against-emulator audio compare (``recipes/audiocmp.py``, KIT-PORT-AMENDMENT A7).

Synthetic tone-burst trains with a known delay and a known stretch pin the offset (ms, sign) and the drift (ppm, sign and
unit); each pin would fail if the sign or the unit were wrong.
"""

from __future__ import annotations

import math
import random
from types import SimpleNamespace

import pytest

from threeds_mcp.recipes import audiocmp
from threeds_mcp.recipes.audiocmp import compare_audio, fit_drift, to_mono

pytestmark = pytest.mark.anyio
RATE = 16000



def train(seconds: float, seed: int = 7) -> list[tuple[float, float, float]]:
    """Irregular bursts ``(start s, length s, amplitude)``: the pattern never repeats, so the correlation has one peak."""
    rng = random.Random(seed)
    events, t = [], 0.3
    while t < seconds - 1.0:
        length = rng.uniform(0.1, 0.6)
        events.append((t, length, rng.uniform(0.2, 0.8)))
        t += length + rng.uniform(0.2, 1.5)
    return events


def render(events, seconds: float, rate: int = RATE, delay_s: float = 0.0, stretch_ppm: float = 0.0, gain: float = 1.0) -> list[int]:
    """A 400 Hz tone in each burst; the clip's own time is the events' time stretched by ``stretch_ppm`` and delayed."""
    cycle_len = round(rate / 400)
    cycle = [int(32767 * math.sin(2 * math.pi * k / cycle_len)) for k in range(cycle_len)]
    out = [0] * int(seconds * rate)
    scale = 1.0 + stretch_ppm * 1e-6
    for start, length, amp in events:
        lo, hi = round((delay_s + start * scale) * rate), round((delay_s + (start + length) * scale) * rate)
        reps = (hi - lo) // cycle_len + 1
        out[lo:hi] = [int(v * amp * gain) for v in (cycle * reps)[: hi - lo]]
    return out


@pytest.fixture(scope="module")
def long_pair():
    events = train(150.0)
    emulator = render(events, 150.0)
    console = render(events, 150.0, delay_s=0.080, stretch_ppm=200.0)
    return emulator, console


def test_a_delay_and_a_stretch_read_as_offset_and_drift(long_pair):
    emulator, console = long_pair
    result = compare_audio(console, RATE, emulator, RATE)
    assert result.offset_ms == pytest.approx(80.0, abs=10.0)
    assert result.drift_ppm == pytest.approx(200.0, abs=50.0)
    assert result.corr > 0.9 and not result.differs
    assert "DAC" in result.drift_note and "not judged on the emulator" in result.drift_note


def test_swapping_the_clips_flips_both_signs(long_pair):
    """Fails when the sign is wrong: the console 80 ms later and stretched is positive, the other way is negative."""
    emulator, console = long_pair
    result = compare_audio(emulator, RATE, console, RATE)
    assert result.offset_ms == pytest.approx(-80.0, abs=10.0)
    assert result.drift_ppm == pytest.approx(-200.0, abs=50.0)


def test_the_drift_is_in_ppm_not_a_fraction_or_per_mille():
    """Fails when the unit is wrong: 1000 ms of lag over 100 s is 10000 ppm."""
    points = [(float(t), 0.1 * t) for t in range(100)]  # 0.1 ms of lag per second
    ppm, start = fit_drift(points)
    assert ppm == pytest.approx(100.0) and start == pytest.approx(0.0, abs=1e-6)
    assert fit_drift(points[:5]) is None


def test_the_fit_drops_a_wild_window():
    points = [(float(t), 80.0 + 0.2 * t) for t in range(100)]
    points[40] = (40.0, 400.0)
    ppm, start = fit_drift(points)
    assert ppm == pytest.approx(200.0, abs=1.0) and start == pytest.approx(80.0, abs=0.5)


def test_a_30_s_pair_gives_the_offset_and_says_the_drift_was_not_measured():
    events = train(30.0)
    result = compare_audio(render(events, 30.0, delay_s=0.080), RATE, render(events, 30.0), RATE)
    assert result.offset_ms == pytest.approx(80.0, abs=10.0)
    assert result.drift_ppm is None and result.drift_note.startswith("not measured")
    assert "120" in result.drift_note


def test_white_noise_against_silence_is_audio_differs():
    rng = random.Random(3)
    noise = [rng.randint(-8000, 8000) for _ in range(RATE * 20)]
    result = compare_audio(noise, RATE, [0] * (RATE * 20), RATE)
    assert result.differs and result.corr == 0.0 and result.offset_ms is None and result.drift_ppm is None
    assert audiocmp.describe(result).startswith("audio differs")


def test_two_different_trains_differ_and_the_windows_are_named():
    result = compare_audio(render(train(30.0, seed=1), 30.0), RATE, render(train(30.0, seed=2), 30.0), RATE)
    assert result.differs and result.corr < audiocmp.MIN_CORR
    assert result.weak_windows_s and audiocmp.as_data(result)["audio_weak_windows_s"]


def test_the_level_difference_is_console_minus_emulator():
    events = train(30.0)
    result = compare_audio(render(events, 30.0, gain=0.5), RATE, render(events, 30.0), RATE)
    assert result.level_diff_db == pytest.approx(-6.0, abs=0.3)  # half the amplitude: minus 6 dB, not plus
    assert result.offset_ms == pytest.approx(0.0, abs=10.0)


def test_a_stereo_clip_at_another_rate_aligns_on_time():
    """The emulator's audio is stereo at its own rate; the envelope follows time, not the sample count."""
    events = train(30.0)
    emu_rate = 32728
    mono = render(events, 30.0, rate=emu_rate)
    stereo = [v for s in mono for v in (s, s)]
    result = compare_audio(render(events, 30.0, delay_s=0.120), RATE, to_mono(stereo, 2), emu_rate)
    assert result.offset_ms == pytest.approx(120.0, abs=10.0)
    assert result.corr > 0.9


def test_the_reply_keys_and_an_empty_clip():
    events = train(30.0)
    data = audiocmp.as_data(compare_audio(render(events, 30.0), RATE, render(events, 30.0), RATE))
    assert set(data) >= {"audio_offset_ms", "audio_corr", "audio_drift_ppm", "audio_level_diff_db"}
    with pytest.raises(audiocmp.AudioCompareError):
        compare_audio([], RATE, render(events, 30.0), RATE)


# ---- the emulator side and the tool (K13b step 3) ------------------------------------------------------------------
import base64  # noqa: E402
import json  # noqa: E402
import wave  # noqa: E402
from pathlib import Path  # noqa: E402

from tests.test_emu_batch import FULL, PC_HOST, config, plan_of as batch_plan  # noqa: E402
from tests.test_emu_vs_hw import FakeHarness, hardware_folder, tool  # noqa: E402
from threeds_mcp.recipes import backend_emu  # noqa: E402
from threeds_mcp.recipes.backend_emu import AudioClip  # noqa: E402
from threeds_mcp.recipes.backend_emu_batch import RecordingHarness, read_job_audio, run_emulator_batch  # noqa: E402
from threeds_mcp.server.results import ResultClass, ok  # noqa: E402

EMU_RATE = 32000


def write_mono_wav(path: Path, samples, rate: int = RATE) -> None:
    import array

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(array.array("h", samples).tobytes())


def stereo_clip(events, seconds: float, lead_s: float = 0.0, frames: int | None = None) -> AudioClip:
    """The emulator's clip: ``lead_s`` of a steady tone (the boot, before the audio step) then the events; ``frames`` is the run's frames."""
    import array

    mono = render(events, seconds, rate=EMU_RATE)
    if lead_s:
        mono = [int(8000 * math.sin(i * 0.31)) for i in range(int(lead_s * EMU_RATE))] + mono
    return AudioClip(array.array("h", [v for s in mono for v in (s, s)]), 2, EMU_RATE, round((seconds + lead_s) * 60) if frames is None else frames)


class AudioHarness(FakeHarness):
    """A fake that counts the frames it runs (``position``) and hands back ``clip`` (its ``frames`` set to what was run)."""

    def __init__(self, clip: AudioClip | None) -> None:
        super().__init__()
        self.clip, self.at = clip, 0

    def advance(self, frames):
        super().advance(frames)
        self.at += frames

    def position(self):
        return self.at

    def audio_clip(self):
        return self.clip


AUDIO_PLAN = lambda seconds, sleep=0: plan_of_audio(seconds, sleep)  # noqa: E731


def plan_of_audio(seconds: float, sleep: int = 0):
    from tests.test_emu_vs_hw import SHOTS, plan_of  # noqa: PLC0415

    text = SHOTS + (f'\n[[step]]\ndo = "sleep"\nseconds = {sleep}\n' if sleep else "") + f'\n[[step]]\ndo = "audio"\nseconds = {seconds}\n'
    return plan_of(text)


def hardware_with_clip(root: Path, events, seconds: float, delay_s: float, step: str | None = None):
    async def hardware(session, recipe, inputs):
        run = hardware_folder(root, "hw-1", 10)
        name = "audio-20260101T000000000.wav"
        write_mono_wav(root / run / "audio" / name, render(events, seconds, delay_s=delay_s))
        return ok("ran on the console", run=run, audio_steps={step or plan_of_audio(seconds).steps[-1].step.id: name})

    return hardware


def audio_tool(tmp_path, clip, seconds, *, sleep=0, seen=None, hardware=None, events=None, delay_s=0.0):
    plan = plan_of_audio(seconds, sleep)
    hw = hardware or hardware_with_clip(tmp_path / "runs", events, seconds, delay_s, plan.steps[-1].step.id)
    return tool(tmp_path, AudioHarness(clip), seen=seen, hardware=hw, plan=plan)


async def test_the_tool_with_audio_reports_the_offset_and_asks_the_factory_for_audio(tmp_path):
    events, seen = train(30.0), []
    fn = audio_tool(tmp_path, stereo_clip(events, 30.0), 30, seen=seen, events=events, delay_s=0.080)
    res = await fn(None, "mini", audio=True)
    assert res.cls is ResultClass.OK, res.text
    assert res.data["audio_state"] == "compared" and res.data["audio_offset_ms"] == pytest.approx(80.0, abs=10.0)
    assert res.data["audio_drift_ppm"] is None and "not measured" in res.data["audio_drift_note"]  # a 30 s clip
    assert ("factory", "pc", {"audio": "1"}) in seen and "audio offset" in res.text
    saved = tmp_path / "runs" / res.data["emulator_run"] / "audio" / res.data["audio_emulator_clip"]
    assert saved.is_file() and (saved.stat().st_mode & 0o077) == 0  # the clip stays in the run folder, private
    assert plan_of_audio(30).steps[-1].step.id not in {row["step"] for row in res.data["skipped_on_emulator"]}  # ruling 2: the audio step ran on the emulator, so the run is no longer UNPROVEN for it


async def test_b1_the_compare_cuts_the_emulator_clip_to_the_audio_steps_frames(tmp_path):
    """B1: the emulator clip starts at boot (10 s of other sound, then the 30 s step); the console clip is the step's 30 s. Without the
    cut the whole emulator clip is searched against the console clip and no offset near 80 ms is found."""
    events = train(30.0)
    fn = audio_tool(tmp_path, stereo_clip(events, 30.0, lead_s=10.0), 30, sleep=10, events=events, delay_s=0.080)
    res = await fn(None, "mini", audio=True)
    assert res.data["audio_state"] == "compared", res.data
    assert res.data["audio_offset_ms"] == pytest.approx(80.0, abs=10.0) and res.data["audio_differs"] is False
    assert res.data["audio_seconds"] == pytest.approx(30.0, abs=0.2)  # only the step's span was compared


async def test_b1_no_span_to_match_is_not_compared_never_a_measured_offset(tmp_path):
    events = train(30.0)
    plan = plan_of_audio(30, 0)
    hw = hardware_with_clip(tmp_path / "runs", events, 30.0, 0.0, step="some_other_step")  # the console's clip belongs to a step the emulator never ran
    res = await tool(tmp_path, AudioHarness(stereo_clip(events, 30.0)), hardware=hw, plan=plan)(None, "mini", audio=True)
    assert res.data["audio_state"].startswith("not compared") and "audio_offset_ms" not in res.data
    (tmp_path / "b").mkdir()
    short = tool(tmp_path / "b", AudioHarness(stereo_clip(events, 5.0, frames=300)), plan=plan, hardware=hardware_with_clip(tmp_path / "b" / "runs", events, 30.0, 0.0, plan.steps[-1].step.id))
    res = await short(None, "mini", audio=True)  # the clip's run is 5 s long and the step ran 30 s: the span is not covered
    assert res.data["audio_state"].startswith("not compared") and "cover" in res.data["audio_state"] and "audio_offset_ms" not in res.data


async def test_a_drift_is_filed_under_timing_and_a_weak_match_under_differences(tmp_path):
    events = train(150.0)
    res = await audio_tool(tmp_path, stereo_clip(events, 150.0), 150, events=events)(None, "mini", audio=True)
    assert res.data["audio_drift_ppm"] == pytest.approx(0.0, abs=50.0)
    assert any(row["counter"] == "audio_drift_ppm" for row in res.data["timing_not_judged"])
    (tmp_path / "b").mkdir()
    other = audio_tool(tmp_path / "b", stereo_clip(train(30.0, seed=9), 30.0), 30, events=train(30.0, seed=4))
    res = await other(None, "mini", audio=True)
    assert res.data["audio_differs"] is True and res.data["differences"]["audio"] and "audio differs" in res.text


async def test_without_the_flag_nothing_asks_for_audio_and_no_audio_key_is_replied(tmp_path):
    seen = []
    res = await tool(tmp_path, AudioHarness(None), seen=seen)(None, "mini")
    assert ("factory", "pc", {}) in seen and not [k for k in res.data if k.startswith("audio")]


async def test_missing_audio_is_not_compared_with_its_reason_never_a_pass(tmp_path):
    events = train(30.0)
    res = await audio_tool(tmp_path, None, 30, events=events)(None, "mini", audio=True)
    assert res.data["audio_state"].startswith("not compared") and "no audio" in res.data["audio_state"]
    (tmp_path / "c").mkdir()
    (tmp_path / "d").mkdir()
    res = await tool(tmp_path / "c", FakeHarness())(None, "mini", audio=True)  # a console run with no clip, and a harness with no audio_clip
    assert res.data["audio_state"].startswith("not compared") and "no audio step clip" in res.data["audio_state"]
    assert (await tool(tmp_path / "d", FakeHarness())(None, "mini", audio="yes")).reason.name == "BAD_ARGUMENT"


def test_the_batch_timeline_carries_the_audio_flag_only_when_asked():
    plain, audio = RecordingHarness(), RecordingHarness(audio=True)
    for rec in (plain, audio):
        rec.advance(10)
    assert "audio" not in plain.timeline().document() and audio.timeline().document()["audio"] is True
    assert plain.audio_clip() is None and audio.audio_clip() is None  # pass 1 runs nothing


async def test_the_batch_job_brings_the_audio_back_into_the_replay(tmp_path):
    seen = {}

    def wrapper(argv, env, timeout):
        spec = json.loads(Path(argv[2]).read_text())
        doc = json.loads(Path(spec["cas"]["timeline.json"]).read_text())
        seen.update(pull=spec["pull"], audio=doc.get("audio"))
        into = Path(spec["into"])
        into.mkdir(parents=True, exist_ok=True)
        with wave.open(str(into / "audio.wav"), "wb") as handle:
            handle.setnchannels(2)
            handle.setsampwidth(2)
            handle.setframerate(EMU_RATE)
            handle.writeframes(b"\x01\x00\x03\x00" * 100)
        shots = {str(f): {k: base64.b64encode(b"x").decode() for k in ("top", "bottom")} for f in doc["shots"]}
        out = {"stopped_by": "frames", "frames": doc["frames"], "error": None, "reads": None, "shots": shots}
        (into / "stdout.txt").write_text(json.dumps(out) + "\n")
        return 0, json.dumps({"stopped_by": "exit", "rc": 0, "host": PC_HOST, "kind": "pyjob"}) + "\n", ""

    clips = []
    cfg = config(tmp_path, wrapper)
    await run_emulator_batch(batch_plan(FULL), tmp_path / "run", lambda: cfg, run_id="emu-b", audio=True,
                             before_close=lambda harness: clips.append(harness.audio_clip() if harness is not None else None))
    assert seen == {"pull": ["audio.wav"], "audio": True}
    clip = clips[-1]  # the second pass: the replay hands back the job's clip
    assert clip is not None and (clip.channels, clip.rate, list(clip.samples[:4])) == (2, EMU_RATE, [1, 3, 1, 3])


def test_a_job_audio_file_that_is_there_but_bad_is_unavailable_not_silence(tmp_path):
    assert read_job_audio(tmp_path / "none.wav") is None
    bad = tmp_path / "audio.wav"
    bad.write_bytes(b"not a wav")
    with pytest.raises(backend_emu.EmulatorUnavailable):
        read_job_audio(bad)


def test_the_boot_script_keeps_audio_only_when_the_timeline_asks(tmp_path, monkeypatch):
    from tests.test_emu_batch import load_boot
    import array

    boot = load_boot()
    monkeypatch.chdir(tmp_path)
    got = []

    class Emu:
        def run(self, frames, **kw):
            got.append(kw)
            return SimpleNamespace(stopped_by="frames", frames=frames, frame_total=frames, vblanks=frames, wall_s=1.0, shots={},
                                   audio=array.array("h", [5, 6, 7, 8]), audio_rate=EMU_RATE)

    lib = SimpleNamespace(Buttons=int, Touch=None)
    plain = boot.run_timeline(lib, Emu(), {"frames": 3, "inputs": [], "shots": []}, 30.0, [])
    asked = boot.run_timeline(lib, Emu(), {"frames": 3, "inputs": [], "shots": [], "audio": True}, 30.0, [])
    assert "audio" not in got[0] and got[1]["audio"] is True and "audio_rate" not in plain
    assert (asked["audio_rate"], asked["audio_frames"]) == (EMU_RATE, 2) and (tmp_path / "audio.wav").is_file()


def test_the_lazpy_harness_keeps_the_audio_of_every_run_only_when_asked(tmp_path, monkeypatch):
    import array
    import sys

    calls = []

    class Emu:
        def __init__(self, *a, **kw): pass

        def run(self, frames, **kw):
            calls.append(kw)
            return SimpleNamespace(audio=array.array("h", [frames, -frames]), audio_rate=EMU_RATE)

        def close(self): pass

    lib = SimpleNamespace(LibAzaharError=RuntimeError, Emulator=Emu, Buttons=int)
    monkeypatch.setitem(sys.modules, "libazahar", lib)
    plain = backend_emu.LazpyHarness(tmp_path / "a.3dsx", tmp_path)
    plain.advance(3)
    assert calls == [{}] and plain.audio_clip() is None  # nothing is asked for and nothing is paid
    calls.clear()
    loud = backend_emu.LazpyHarness(tmp_path / "a.3dsx", tmp_path, audio=True)
    loud.advance(3)
    loud.advance(4)
    clip = loud.audio_clip()
    assert calls == [{"audio": True}, {"audio": True}]
    assert (clip.channels, clip.rate, list(clip.samples)) == (2, EMU_RATE, [3, -3, 4, -4])


# ---- SW-2c: a link clip (16,364 Hz, mono) compares, and the drift text says whose clock it is --------------------------
LINK_RATE = 16364


async def test_sw2c_a_link_clip_at_16364_hz_compares_and_the_drift_text_names_the_dsp_clock(tmp_path):
    events = train(130.0)
    plan = plan_of_audio(130, 0)

    async def hardware(session, recipe, inputs):
        run = hardware_folder(tmp_path / "runs", "hw-1", 10)
        write_mono_wav(tmp_path / "runs" / run / "audio" / "audio-1.wav", render(events, 130.0, rate=LINK_RATE, delay_s=0.080), rate=LINK_RATE)
        return ok("ran on the console", run=run, audio_steps={plan.steps[-1].step.id: "audio-1.wav"})

    res = await tool(tmp_path, AudioHarness(stereo_clip(events, 130.0)), hardware=hardware, plan=plan)(None, "mini", audio=True)
    assert res.data["audio_state"] == "compared", res.data
    assert res.data["audio_offset_ms"] == pytest.approx(80.0, abs=10.0) and res.data["audio_differs"] is False
    note = res.data["audio_drift_note"]
    assert "DSP clock" in note and "sample count" in note and "DAC" not in note and "audio input clock" not in note
    assert "DSP clock" in res.data["audio_text"]


def test_sw2c_the_cable_clip_keeps_the_three_clock_drift_text():
    events = train(130.0)
    result = compare_audio(render(events, 130.0), RATE, render(events, 130.0), RATE)
    assert result.drift_note == audiocmp.CLOCKS_NOTE
    link = compare_audio(render(events, 130.0), RATE, render(events, 130.0), RATE, link=True)
    assert link.drift_note == audiocmp.LINK_CLOCKS_NOTE and "DSP clock" in audiocmp.describe(link)


# ---- n1 of SOUND-ASBUILT: only the rate refusal retries as a link clip ---------------------------------------------------
def test_n1_the_cable_and_link_rate_sets_stay_apart():
    from threeds_mcp.appprobe import sound as link_sound
    from threeds_mcp.screens import audio as console_audio

    assert console_audio.SAMPLE_RATE not in link_sound.RATES  # the retry rule tells a link clip by its rate: a shared rate must break loudly


def test_n1_a_corrupt_cable_clip_keeps_its_own_error_and_a_stereo_link_clip_still_reads(tmp_path):
    import wave

    from threeds_mcp.screens import audio as console_audio

    bad = tmp_path / "cable.wav"
    with wave.open(str(bad), "wb") as handle:  # a cable-rate stereo file: not a link clip, so not retried as one
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(console_audio.SAMPLE_RATE)
        handle.writeframes(bytes(400))
    with pytest.raises(console_audio.AudioError, match="16-bit mono") as caught:
        console_audio.read_wav(bad, console_audio.MAX_CABLE_SECONDS)
    assert not isinstance(caught.value, console_audio.AudioRateError)
    link = tmp_path / "link.wav"
    with wave.open(str(link), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(32728)
        handle.writeframes(bytes(400))
    with pytest.raises(console_audio.AudioRateError):  # the cable's reader refuses a link rate with the retry's own error class
        console_audio.read_wav(link, console_audio.MAX_CABLE_SECONDS)
    assert console_audio.read_wav(link, console_audio.MAX_CABLE_SECONDS, header=True)[1] == 32728
