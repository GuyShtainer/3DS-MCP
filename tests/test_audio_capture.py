"""K14: ``n3ds_audio_capture`` on tones made by our own code, through an injected runner (KIT-PLAN section 2.K14).

Fails on today's main: ``screens/audio.py`` does not exist. No real ffmpeg (S13): the autouse fixture makes
``subprocess`` inside ``screens/audio.py`` raise, so a path that skipped the injected runner fails.
"""

from __future__ import annotations

import math
import random
import struct
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from threeds_mcp.gdb.rawbytes import check_no_raw_bytes
from threeds_mcp.screens import audio, consent
from threeds_mcp.screens.audio import AudioRun, analyse, build_audio_tools, capture_locks
from threeds_mcp.server.results import Reason, ResultClass, Refused

pytestmark = pytest.mark.anyio

RATE = audio.SAMPLE_RATE
CABLE = "[AVFoundation indev @ 0x1] AVFoundation audio devices:\n[AVFoundation indev @ 0x1] [0] MacBook Pro Microphone\n[AVFoundation indev @ 0x1] [1] USB Audio Device\n"
ROOM_ONLY = "[AVFoundation indev @ 0x1] AVFoundation audio devices:\n[AVFoundation indev @ 0x1] [0] MacBook Pro Microphone\n"
NONE = "[AVFoundation indev @ 0x1] AVFoundation audio devices:\n"
NO_AUDIO_HEADER = "[AVFoundation indev @ 0x1] AVFoundation video devices:\n[AVFoundation indev @ 0x1] [0] Camera\n"


def listing_of(*names):
    return "[AVFoundation indev @ 0x1] AVFoundation audio devices:\n" + "".join(
        f"[AVFoundation indev @ 0x1] [{i}] {n}\n" for i, n in enumerate(names))


RUN = SimpleNamespace(folder="runs/r1")


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _boom(*_a, **_k):
    raise AssertionError("ffmpeg must come through the injected runner")


@pytest.fixture(autouse=True)
def no_real_ffmpeg(monkeypatch):
    stub = SimpleNamespace(run=_boom, Popen=_boom, DEVNULL=-3, PIPE=-1, TimeoutExpired=TimeoutError)
    monkeypatch.setattr(audio, "subprocess", stub)


@pytest.fixture(autouse=True)
def cable_name(monkeypatch):
    """HK3-0 sets the variable once; each test that wants it unset deletes it."""
    monkeypatch.setenv(audio.ENV_AUDIO_DEVICE, "USB Audio Device")


def sine(seconds=2.0, hz=440.0, amp=0.5, silent_every=0, buf=1600):
    out = []
    for i in range(int(seconds * RATE)):
        gap = silent_every and (i // buf) % silent_every == silent_every - 1
        out.append(0 if gap else int(amp * 32767 * math.sin(2 * math.pi * hz * i / RATE)))
    return out


def write_wav(path: Path, samples):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))


class Runner:
    """Records every command; the capture command writes ``samples`` to its output path."""

    def __init__(self, samples, listing=CABLE, code=0):
        self.samples, self.listing, self.code, self.commands = samples, listing, code, []

    def __call__(self, command, timeout):
        self.commands.append((list(command), timeout))
        if "-list_devices" in command:
            return AudioRun(1, self.listing)
        if self.code == 0:
            write_wav(Path(command[-1]), self.samples)
        return AudioRun(self.code, "")


def rig(tmp_path, samples=None, current=None, **kw):
    runner = Runner(sine() if samples is None else samples, **{k: kw.pop(k) for k in ("listing", "code") if k in kw})
    console = SimpleNamespace(run=SimpleNamespace(current=lambda: current))
    spec = build_audio_tools(console, runner=runner, platform="darwin", directory=lambda: tmp_path, **kw)[0]
    return spec, runner


async def call(spec, **kw):
    return await spec.fn(SimpleNamespace(), **kw)


# ---- the analysis ---------------------------------------------------------------------------------------------------
def test_a_clean_sine_has_level_frequency_and_no_gaps_or_clicks():
    a = analyse(sine(amp=0.5), RATE)
    assert -6.5 < a.peak_db < -5.5 and -9.5 < a.rms_db < -8.5
    assert a.frequency_hz is not None and abs(a.frequency_hz - 440) < 9
    assert a.gaps == () and a.clicks == 0 and not a.silent and len(a.loudness_db) == 20


def test_silence_every_fourth_buffer_is_found_as_gaps():
    a = analyse(sine(silent_every=4), RATE)
    assert len(a.gaps) >= 4 and all(length >= 90 for _s, length in a.gaps)
    assert a.frequency_hz is not None and abs(a.frequency_hz - 440) < 9
    assert analyse(sine(), RATE).gaps == ()  # the clean tone has none


def test_silence_is_silence():
    a = analyse([0] * RATE, RATE)
    assert a.silent and a.frequency_hz is None and a.gaps == () and a.peak_db == audio.FLOOR_DB


def test_a_click_is_a_step_above_the_threshold():
    clip = sine(amp=0.1)
    clip[8000] = 30000
    assert analyse(clip, RATE).clicks == 1


# ---- the tool -------------------------------------------------------------------------------------------------------
async def test_the_cable_capture_runs_the_exact_commands_and_reports_numbers(tmp_path):
    spec, runner = rig(tmp_path, sine(seconds=3))
    res = await call(spec, seconds=3)
    assert res.cls is ResultClass.OK and res.data["clicks"] == 0 and "0 gap(s)" in res.text
    assert "room sound" not in res.text and "ndsp ran-dry counter not read" in res.text
    check_no_raw_bytes(res.text)
    listing, capture = runner.commands
    assert listing[0] == audio.list_command()
    out = Path(capture[0][-1])
    assert capture[0] == audio.capture_command("USB Audio Device", 3.0, out)
    assert capture[0][capture[0].index("-i") + 1] == ":USB Audio Device"  # by name: an index shifts when a device joins
    assert res.data["input_index"] == 1 and "USB Audio" not in res.text
    assert out.parent == tmp_path / "audio" and out.is_file()  # the clip stays in a state folder; the reply has its name only
    assert str(tmp_path) not in res.text and res.data["file"] == out.name


async def test_gaps_are_found_in_the_second_clip_and_not_the_first(tmp_path):
    clean, _ = rig(tmp_path / "a", sine())
    gappy, _ = rig(tmp_path / "b", sine(silent_every=4))
    assert (await call(clean)).data["gaps"] == 0
    assert (await call(gappy)).data["gaps"] >= 4


async def test_ndsp_counter_before_and_after_sits_beside_the_gaps(tmp_path):
    reads = iter([3, 8])

    async def reader(_session):
        return next(reads)

    spec, _ = rig(tmp_path, sine(silent_every=4), dry_reader=reader)
    res = await call(spec)
    assert "3 to 8 (+5)" in res.text and res.data["ndsp_dry_before"] == 3 and res.data["ndsp_dry_after"] == 8


async def test_a_counter_that_cannot_be_read_is_not_read_not_a_failure(tmp_path):
    async def reader(_session):
        raise OSError("no helper")

    spec, _ = rig(tmp_path, dry_reader=reader)
    res = await call(spec)
    assert res.cls is ResultClass.OK and res.data["ndsp_dry_before"] is None


async def test_room_is_refused_without_the_yes_and_nothing_is_started(tmp_path):
    spec, runner = rig(tmp_path)
    res = await call(spec, input="room")
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.ROOM_MIC_NOT_ALLOWED and runner.commands == []


async def test_room_with_the_yes_says_room_sound_and_uses_the_room_mic(tmp_path):
    consent.write_flag(tmp_path, audio.ROOM_MIC_FLAG, "r1")
    spec, runner = rig(tmp_path, current=RUN)
    res = await call(spec, input="room")
    assert res.cls is ResultClass.OK and res.text.startswith("room sound:") and res.data["room_sound"] is True
    assert runner.commands[1][0][runner.commands[1][0].index("-i") + 1] == ":MacBook Pro Microphone"
    assert audio.clear_room_mic_yes(tmp_path) and not audio.room_mic_yes(tmp_path, "r1")


async def test_the_cable_never_falls_back_to_the_room_mic(tmp_path):
    spec, runner = rig(tmp_path, listing=ROOM_ONLY)
    res = await call(spec)
    assert res.reason is Reason.AUDIO_INPUT_ABSENT and len(runner.commands) == 1  # only the listing ran


async def test_no_audio_device_at_all_is_input_absent(tmp_path):
    spec, _ = rig(tmp_path, listing=NONE)  # a header and no device
    assert (await call(spec)).reason is Reason.AUDIO_INPUT_ABSENT


async def test_bad_arguments_are_refused(tmp_path):
    spec, runner = rig(tmp_path)
    for kw in ({"seconds": 0.5}, {"seconds": 300.5}, {"input": "usb"}):
        res = await call(spec, **kw)
        assert res.reason is Reason.BAD_ARGUMENT
    assert runner.commands == []


async def test_an_ffmpeg_failure_is_failed(tmp_path):
    spec, _ = rig(tmp_path, code=1)
    res = await call(spec)
    assert res.cls is ResultClass.FAILED and "exit 1" in res.text


async def test_another_platform_is_refused(tmp_path):
    console = SimpleNamespace(run=None)
    spec = build_audio_tools(console, runner=Runner([0]), platform="linux", directory=lambda: tmp_path)[0]
    assert (await call(spec)).reason is Reason.AUDIO_INPUT_ABSENT


# ---- the locks ------------------------------------------------------------------------------------------------------
async def test_a_second_capture_is_audio_busy_naming_the_holder_and_the_locks_are_freed(tmp_path):
    spec, _ = rig(tmp_path)
    with capture_locks(tmp_path):
        res = await call(spec)
        assert res.cls is ResultClass.REFUSED and res.reason is Reason.AUDIO_BUSY and f"pid {__import__('os').getpid()}" in res.text
    assert (await call(spec)).cls is ResultClass.OK  # freed
    assert (await call(spec)).cls is ResultClass.OK  # and freed again after a capture


async def test_both_stream_slots_held_is_stream_busy_and_the_audio_lock_is_given_back(tmp_path):
    folder = tmp_path / audio.BUDGET_FOLDER
    held = [audio._try_lock(folder, name, {"pid": 1, "console": "n1", "tool": "stream", "since": 0}) for name in audio.STREAM_LOCKS]
    spec, runner = rig(tmp_path)
    try:
        res = await call(spec)
        assert res.reason is Reason.STREAM_BUSY and runner.commands == []
    finally:
        for h in held:
            audio._release(h)
    assert (await call(spec)).cls is ResultClass.OK  # audio.lock was not left held


def test_one_free_stream_slot_is_enough(tmp_path):
    folder = tmp_path / audio.BUDGET_FOLDER
    first = audio._try_lock(folder, audio.STREAM_LOCKS[0], {"pid": 1, "console": "n1", "tool": "s", "since": 0})
    try:
        with capture_locks(tmp_path):
            pass
    finally:
        audio._release(first)


def test_the_guard_against_real_subprocess_works():
    with pytest.raises(AssertionError):
        audio.run_ffmpeg(["ffmpeg"], 1.0)


def test_the_capture_locks_raise_refused_directly(tmp_path):
    with capture_locks(tmp_path), pytest.raises(Refused):
        with capture_locks(tmp_path):
            pass


# ---- review fixes ----------------------------------------------------------------------------------------------------
# generic product names beside the Mac's own microphone, as ffmpeg lists them with the cable not yet plugged in
WOULD_BE_PICKED = [
    "WH-1000XM4", "Bose QC35 II", "Galaxy Buds2 Pro", "Jabra Evolve2 65", "Powerbeats Pro", "Blue Snowball", "RODE NT-USB",
    "AT2020USB+", "Elgato Wave:3", "HyperX QuadCast", "Shure MV7", "Logitech BRIO", "Micr\u00f3fono USB", "Mikrofon USB",
    "Microfono USB", "USB-Mikrofon", "\u30de\u30a4\u30af USB", "Aggregat-Ger\u00e4t", "Dispositif agr\u00e9g\u00e9",
    "Dispositivo aggregato", "Background Music", "VB-Cable",
]


@pytest.mark.parametrize("other", WOULD_BE_PICKED)
async def test_cable_with_no_variable_set_never_picks_whatever_is_left(tmp_path, monkeypatch, other):
    monkeypatch.delenv(audio.ENV_AUDIO_DEVICE)
    spec, runner = rig(tmp_path, listing=listing_of("MacBook Pro Microphone", other))
    res = await call(spec)
    assert res.reason is Reason.AUDIO_INPUT_ABSENT and len(runner.commands) == 1 and audio.ENV_AUDIO_DEVICE in res.text


@pytest.mark.parametrize("names", [
    ("MacBook Pro Microphone", "Guy's iPhone Microphone"), ("iMac Microphone",), ("Studio Display Microphone",),
    ("Logitech Webcam C920",), ("AirPods Pro",), ("BlackHole 2ch",), ("Zoom Audio Device",),
])
async def test_an_override_naming_a_room_or_virtual_input_is_refused(tmp_path, monkeypatch, names):
    monkeypatch.setenv(audio.ENV_AUDIO_DEVICE, names[-1])
    spec, runner = rig(tmp_path, listing=listing_of(*names))
    res = await call(spec)
    assert res.reason is Reason.AUDIO_INPUT_ABSENT and len(runner.commands) == 1


async def test_a_phone_mic_beside_the_named_cable_does_not_confuse_the_pick(tmp_path):
    spec, runner = rig(tmp_path, listing=listing_of("Guy's iPhone Microphone", "USB Audio Device"))
    res = await call(spec)
    assert res.cls is ResultClass.OK and ":USB Audio Device" in runner.commands[1][0]


async def test_the_override_names_the_cable_and_a_stale_one_is_refused(tmp_path, monkeypatch):
    both = listing_of("USB Audio Device", "Scarlett 2i2 USB")
    monkeypatch.setenv(audio.ENV_AUDIO_DEVICE, "scarlett 2i2 usb")
    spec, runner = rig(tmp_path, listing=both)
    assert (await call(spec)).cls is ResultClass.OK and ":Scarlett 2i2 USB" in runner.commands[1][0]
    monkeypatch.setenv(audio.ENV_AUDIO_DEVICE, "Gone Device")
    spec, runner = rig(tmp_path / "b", listing=both)
    assert (await call(spec)).reason is Reason.AUDIO_INPUT_ABSENT and len(runner.commands) == 1
    monkeypatch.setenv(audio.ENV_AUDIO_DEVICE, "   ")  # blank is unset
    spec, runner = rig(tmp_path / "c", listing=both)
    assert (await call(spec)).reason is Reason.AUDIO_INPUT_ABSENT and len(runner.commands) == 1


@pytest.mark.parametrize(("chosen", "others"), [
    ("Elgato Wave:3", ()),                     # ffmpeg cuts the name at the colon
    ("4K Capture Audio", ()),                  # a leading number is an index
    ("+1 Line In", ()), ("-1 Line In", ()), (" 7 Line In", ()),
    ("Default Output Cable", ()), ("NONE cable", ()), ("default", ()),   # keywords, any case
    ("USB Audio", ("USB Audio Microphone",)),  # the first device that starts with the text wins
])
async def test_a_name_ffmpeg_would_not_open_exactly_starts_no_capture(tmp_path, monkeypatch, chosen, others):
    monkeypatch.setenv(audio.ENV_AUDIO_DEVICE, chosen)
    spec, runner = rig(tmp_path, listing=listing_of(*others, chosen))
    res = await call(spec)
    assert res.reason is Reason.AUDIO_INPUT_ABSENT and "cannot be opened by name" in res.text and len(runner.commands) == 1


def test_a_prefix_is_judged_case_sensitively_like_strncmp():
    devices = [(0, "usb audio"), (1, "USB Audio Microphone")]
    assert audio.unsafe_name("usb audio", devices) == ""
    assert audio.unsafe_name("USB Audio", devices) != ""  # but it does start the other one


def test_a_bracketed_name_keeps_its_own_index():
    text = "[AVFoundation indev @ 0x1] AVFoundation audio devices:\n[AVFoundation indev @ 0x1] [2] USB Audio [Line] [7] x\n"
    assert audio.parse_audio_devices(text) == [(2, "USB Audio [Line] [7] x")]


async def test_the_clip_goes_through_evidence_path_into_the_run_folder_private(tmp_path):
    spec, _ = rig(tmp_path, current=RUN)
    res = await call(spec)
    clip = tmp_path / "runs" / "r1" / "audio" / res.data["file"]
    assert res.cls is ResultClass.OK and clip.is_file()
    assert (clip.stat().st_mode & 0o777) == 0o600 and (clip.parent.stat().st_mode & 0o777) == 0o700


async def test_a_link_at_the_audio_folder_is_refused_before_any_command(tmp_path):
    (tmp_path / "runs" / "r1").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "runs" / "r1" / "audio").symlink_to(tmp_path / "elsewhere")
    spec, runner = rig(tmp_path, current=RUN)
    res = await call(spec)
    assert res.reason is Reason.PATH_POLICY and runner.commands == [] and not list((tmp_path / "elsewhere").iterdir())


async def test_the_room_yes_must_name_the_open_run(tmp_path):
    consent.write_flag(tmp_path, audio.ROOM_MIC_FLAG, "r0-older")
    spec, runner = rig(tmp_path, current=RUN)
    assert (await call(spec, input="room")).reason is Reason.ROOM_MIC_NOT_ALLOWED  # another run's yes
    consent.write_flag(tmp_path, audio.ROOM_MIC_FLAG, "r1")
    spec, runner2 = rig(tmp_path / "x", current=None)
    (tmp_path / "x").mkdir(exist_ok=True)
    consent.write_flag(tmp_path / "x", audio.ROOM_MIC_FLAG, "r1")
    assert (await call(spec, input="room")).reason is Reason.ROOM_MIC_NOT_ALLOWED  # no run open
    assert runner.commands == [] and runner2.commands == []


@pytest.mark.parametrize(("hz", "amp"), [(1000, 0.95), (2000, 0.5)])
def test_a_clean_loud_tone_has_no_clicks(hz, amp):
    a = analyse(sine(seconds=1.0, hz=hz, amp=amp), RATE)
    assert a.clicks == 0 and a.frequency_hz is not None and abs(a.frequency_hz - hz) < hz * 0.02


def test_a_clipped_tone_reports_clipping_not_clicks():
    clipped = [max(-32768, min(32767, int(x * 3))) for x in sine(seconds=1.0, hz=440, amp=0.5)]
    a = analyse(clipped, RATE)
    assert a.clipped > 100 and a.clicks == 0


def test_digital_zero_names_the_permission():
    assert "microphone permission" in audio.describe(analyse([0] * RATE, RATE), room=False)


def test_a_dc_offset_does_not_hide_the_tone():
    a = analyse([x + 12000 for x in sine(seconds=1.0, amp=0.3)], RATE)
    assert a.frequency_hz is not None and abs(a.frequency_hz - 440) < 9


async def test_a_listing_timeout_and_a_missing_avfoundation_are_failed_not_absent(tmp_path):
    class Slow(Runner):
        def __call__(self, command, timeout):
            self.commands.append((list(command), timeout))
            return AudioRun(-1, "ffmpeg timed out after 8 s")
    console = SimpleNamespace(run=SimpleNamespace(current=lambda: None))
    timed = build_audio_tools(console, runner=Slow([0]), platform="darwin", directory=lambda: tmp_path / "t")[0]
    res = await call(timed)
    assert res.cls is ResultClass.FAILED and "timed out" in res.text
    spec, runner = rig(tmp_path / "n", listing=NO_AUDIO_HEADER)
    res = await call(spec)
    assert res.cls is ResultClass.FAILED and "no avfoundation listing" in res.text and len(runner.commands) == 1


async def test_the_locks_are_freed_after_a_failed_capture_and_after_a_bad_wav(tmp_path, monkeypatch):
    spec, _ = rig(tmp_path, code=1)
    assert (await call(spec)).cls is ResultClass.FAILED
    spec, _ = rig(tmp_path / "b")
    monkeypatch.setattr(audio, "read_wav", lambda _p, _longest=0: (_ for _ in ()).throw(audio.AudioError("bad")))
    assert (await call(spec)).cls is ResultClass.FAILED
    monkeypatch.undo()
    with capture_locks(tmp_path / "b"):  # both would raise if a lock were still held
        pass
    with capture_locks(tmp_path):
        pass


async def test_a_refused_after_read_is_not_read_not_a_refused_capture(tmp_path):
    reads = iter([1])

    async def reader(_s):
        try:
            return next(reads)
        except StopIteration:
            raise Refused(Reason.BUSY, "x") from None

    spec, _ = rig(tmp_path, dry_reader=reader)
    res = await call(spec)
    assert res.cls is ResultClass.OK and res.data["ndsp_dry_after"] is None


def test_an_oversize_wav_is_not_read(tmp_path):
    big = tmp_path / "big.wav"
    write_wav(big, [0] * (RATE * 40))
    with pytest.raises(audio.AudioError):
        audio.read_wav(big)


def _spiked(positions, value, amp=0.5, width=1):
    clip = sine(seconds=1.0, hz=440, amp=amp)
    for p in positions:
        for k in range(width):
            clip[p + k] = value
    return clip


SPOTS = [2000, 4000, 6000, 8000, 10000, 12000]


def test_full_scale_spikes_on_a_half_tone_are_clicks_not_just_clipping():
    a = analyse(_spiked(SPOTS, 32767), RATE)
    assert a.clicks == 6 and a.clipped == 6


def test_rail_to_rail_bursts_on_a_half_tone_are_clicks():
    clip = _spiked(SPOTS, 32767, width=20)
    for p in SPOTS:
        clip[p + 10 : p + 20] = [-32768] * 10
    assert analyse(clip, RATE).clicks == 6


@pytest.mark.parametrize("amp", [0.2, 0.05])
def test_sign_flips_on_a_quiet_tone_are_clicks_above_the_absolute_step(amp):
    clip = sine(seconds=1.0, hz=440, amp=amp)
    for spot in SPOTS:
        peak = max(range(spot, spot + 36), key=lambda i: abs(clip[i]))  # a flip at a crest is the biggest step
        clip[peak] = -clip[peak]
    assert analyse(clip, RATE).clicks == 6


@pytest.mark.parametrize("amp", [0.2, 0.1])
def test_clicks_on_a_quiet_tone_are_found_relative_to_its_level(amp):
    clip = _spiked(SPOTS, int(0.9 * 32767), amp=amp)
    assert analyse(clip, RATE).clicks == 6
    assert analyse(sine(seconds=1.0, hz=440, amp=amp), RATE).clicks == 0  # and the clean quiet tone has none


@pytest.mark.parametrize(("hz", "amp", "n"), [(1000, 0.95, 16000), (440, 0.5, 15800)])
def test_a_tones_own_start_and_end_are_not_clicks(hz, amp, n):
    tone = [int(amp * 32767 * math.sin(2 * math.pi * hz * i / RATE)) for i in range(n)]
    a = analyse([0] * 4000 + tone + [0] * 4000, RATE)
    assert a.clicks == 0 and a.frequency_hz is not None


def test_white_noise_has_no_steady_frequency():
    import random

    rng = random.Random(1)
    a = analyse([int(max(-1, min(1, rng.gauss(0, 0.1))) * 32767) for _ in range(RATE)], RATE)
    assert a.frequency_hz is None and "no steady frequency" in audio.describe(a, room=False)


def test_the_lock_fd_is_closed_when_the_holder_record_cannot_be_written(tmp_path, monkeypatch):
    opened = []
    real_open = audio.os.open

    def spy(*a, **k):
        opened.append(real_open(*a, **k))
        return opened[-1]

    monkeypatch.setattr(audio.os, "open", spy)
    monkeypatch.setattr(audio.os, "pwrite", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        audio._try_lock(tmp_path, "x.lock", {"pid": 1})
    with pytest.raises(OSError):
        audio.os.fstat(opened[0])  # closed: EBADF


def test_a_clip_at_another_rate_is_not_read(tmp_path):
    path = tmp_path / "slow.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 800)
    with pytest.raises(audio.AudioError, match="rate"):
        audio.read_wav(path)


async def test_with_no_run_open_the_clip_goes_to_one_audio_folder(tmp_path):
    spec, _ = rig(tmp_path)
    res = await call(spec)
    assert (tmp_path / "audio" / res.data["file"]).is_file() and not (tmp_path / "audio" / "audio").exists()


def test_the_fix_lines_name_the_variable_and_this_run():
    from threeds_mcp.server.fixlines import FIX_LINES

    assert audio.ENV_AUDIO_DEVICE in FIX_LINES[Reason.AUDIO_INPUT_ABSENT][0]
    assert "this run" in FIX_LINES[Reason.ROOM_MIC_NOT_ALLOWED][0]


# ---- fix pass 3: the refined tone, the rail only when the tone predicts it, noise, gap edges ----------------------------
def _tone(hz, seconds, amp=0.5, lead=0.25, total=1.1):
    n = int(seconds * RATE)
    tone = [int(amp * 32767 * math.sin(2 * math.pi * hz * i / RATE)) for i in range(n)]
    return [0] * int(lead * RATE) + tone + [0] * (int(total * RATE) - int(lead * RATE) - n)


@pytest.mark.parametrize(("hz", "seconds"), [(2000, 0.6), (2000, 0.8), (3000, 0.6), (3000, 0.8), (4000, 0.6), (6000, 0.6)])
def test_a_short_clean_tone_reads_its_frequency_and_no_clicks(hz, seconds):
    a = analyse(_tone(hz, seconds), RATE)
    assert a.frequency_hz is not None and abs(a.frequency_hz - hz) < hz * 0.01 and a.clicks == 0


def test_rail_to_rail_bursts_on_a_loud_one_khz_tone_are_six_clicks():
    clip = sine(seconds=1.0, hz=1000, amp=0.95)
    for p in SPOTS:
        clip[p : p + 10] = [32767] * 10
        clip[p + 10 : p + 20] = [-32768] * 10
    assert analyse(clip, RATE).clicks == 6


def test_drops_to_the_other_rail_at_a_crest_are_clicks():
    clip = sine(seconds=2.0, hz=440, amp=0.9)
    for k in range(6):
        crest = int((k * 0.3 + 0.1) * RATE) + 9  # sin peaks every 36.4 samples; find the nearest crest of the positive half
        crest = max(range(crest, crest + 37), key=lambda i: clip[i])
        clip[crest : crest + 2] = [-32768, -32768]
    assert analyse(clip, RATE).clicks == 6


@pytest.mark.parametrize("gain", [1.02, 1.5, 3.0, 5.0])
def test_a_hard_clipped_tone_reads_at_most_one_click(gain):
    clipped = [max(-32768, min(32767, int(gain * 32767 * math.sin(2 * math.pi * 440 * i / RATE))))
               for i in range(2 * RATE)]
    a = analyse(clipped, RATE)
    assert a.clicks <= 1


def test_a_hard_clipped_tone_at_a_drifting_phase_reads_at_most_one_click():
    """The old rail rule alone read 159 here (the sample grid drifts under the flat tops); only the sine-predicted rail rule passes."""
    clipped = [max(-32768, min(32767, int(3.0 * 32767 * math.sin(2 * math.pi * 440 * i / RATE + 1.0))))
               for i in range(2 * RATE)]
    assert analyse(clipped, RATE).clicks <= 1


def test_six_short_drops_at_crests_of_a_loud_one_khz_tone_are_six_clicks():
    """With the tone refinement reverted (REFINE_STEPS = 0) the drops read 1 click."""
    clip = sine(seconds=2.0, hz=1000, amp=0.95)
    for k in range(6):
        start = int((k * 0.3 + 0.1) * RATE)
        crest = max(range(start, start + 16), key=lambda i: clip[i])  # 1 kHz is 16 samples a period
        clip[crest : crest + 2] = [-32768, -32768]
    assert analyse(clip, RATE).clicks == 6


def test_a_quiet_tone_over_noise_reads_no_clicks():
    rng = random.Random(3)
    clip = [int(0.03 * 32767 * math.sin(2 * math.pi * 1000 * i / RATE) + rng.gauss(0, 0.003 * 32767))
            for i in range(2 * RATE)]
    assert analyse(clip, RATE).clicks == 0


@pytest.mark.parametrize("hz", [440, 1000, 2000])
def test_a_dropout_is_a_gap_not_two_clicks(hz):
    clip = sine(seconds=5.0, hz=hz, amp=0.5)
    for start in (0.8, 2.3, 3.9):
        clip[int(start * RATE) : int((start + 0.02) * RATE)] = [0] * int(0.02 * RATE)
    a = analyse(clip, RATE)
    assert len(a.gaps) == 3 and a.clicks == 0


# ---- the cable cap (K13b): 300 s for the cable, 30 s for the room -----------------------------------------------------
async def test_the_cable_takes_300_s_and_refuses_300_5(tmp_path):
    spec, runner = rig(tmp_path)
    assert (await call(spec, seconds=300, input="cable")).cls is ResultClass.OK
    assert runner.commands[-1][0][runner.commands[-1][0].index("-t") + 1] == "300"
    runner.commands.clear()
    res = await call(spec, seconds=300.5, input="cable")
    assert res.reason is Reason.BAD_ARGUMENT and runner.commands == []


async def test_the_room_stays_at_30_s_even_with_the_yes(tmp_path):
    consent.write_flag(tmp_path, audio.ROOM_MIC_FLAG, "r1")
    spec, runner = rig(tmp_path, current=RUN)
    res = await call(spec, seconds=31, input="room")
    assert res.reason is Reason.BAD_ARGUMENT and runner.commands == []
    assert (await call(spec, seconds=30, input="room")).cls is ResultClass.OK


def test_the_budget_follows_the_inputs_own_cap():
    assert audio.audio_budget({"seconds": 300, "input": "cable"}).deadline_s == 300 + 8 + 10 + 10 + 30  # S3: the analysis allowance, 0.1 s per second
    assert audio.audio_budget({"seconds": 300}).deadline_s == 358  # the default input is the cable
    assert audio.audio_budget({"seconds": 300, "input": "room"}).deadline_s == 30 + 8 + 10 + 10  # the room's analysis is short: no allowance
    assert audio.audio_budget({"seconds": 5, "input": "cable"}).deadline_s == 5 + 28 + 0.5


def test_s3_the_300_s_analysis_fits_the_budget_with_room_to_spare():
    """S3: ``analyse`` of 300 s took 21.2 s at load 25 (11.5 s at load 20): what the budget leaves after the capture, the listing and ffmpeg's
    slack (the fixed 10 s plus the allowance) must be at least that, and the whole step must fit a recipe step."""
    from threeds_mcp.server.deadlines import RECIPE_STEP_MAX_S

    deadline = audio.audio_budget({"seconds": 300, "input": "cable"}).deadline_s
    left_for_analysis = deadline - (300 + audio.LIST_TIMEOUT_S + audio.CAPTURE_SLACK_S)
    assert left_for_analysis >= 2 * 11.5 and deadline < RECIPE_STEP_MAX_S



def test_the_size_guard_follows_the_cable_cap(tmp_path):
    cable_cap = audio.MAX_CABLE_SECONDS
    ok_clip, big_clip = tmp_path / "ok.wav", tmp_path / "big.wav"
    write_wav(ok_clip, [0] * int(RATE * cable_cap))
    write_wav(big_clip, [0] * int(RATE * 301.5))
    assert len(audio.read_wav(ok_clip, cable_cap)[0]) == RATE * 300
    with pytest.raises(audio.AudioError):
        audio.read_wav(big_clip, cable_cap)
    with pytest.raises(audio.AudioError):  # the room's own cap still refuses the 300 s clip
        audio.read_wav(ok_clip, audio.MAX_SECONDS)
