"""K15 part 2: ``n3ds_show_picture`` and ``n3ds_play_sound`` through an injected runner (KIT-PLAN section 2.K15).

Fails on today's main: ``screens/stimuli.py`` does not exist. No real ffplay or qrencode (the autouse fixture makes
``subprocess`` inside ``screens/stimuli.py`` raise), no display, no speaker; the console fake raises on any use besides
``run`` and ``calibration``, so a console packet would fail a test.
"""

from __future__ import annotations

import math
import os
import re
import struct
import wave
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from tests.fakes.clock import FakeClock
from threeds_mcp.run import RunStore
from threeds_mcp.screens import consent, stimuli
from threeds_mcp.screens.stimuli import CommandRun, build_stimuli_tools
from threeds_mcp.server.results import Reason, ResultClass


class Console:
    """Only ``run`` and ``calibration`` exist; anything else (a packet path) raises."""

    def __init__(self, run, display):
        self.run = run
        self.console_id = "n1"
        self.guard = None
        self.calibration = SimpleNamespace(param=lambda name: {"stimuli_display": display}[name])

    def __getattr__(self, name):
        raise AssertionError(f"a stimulus touched the console: {name}")


class Runner:
    def __init__(self, code=0, qr_writes=True, qr_code=0, stderr=None):
        self.calls: list[tuple[list[str], dict[str, str], float]] = []
        self.code, self.qr_writes, self.qr_code = code, qr_writes, qr_code
        self.stderr = stderr if stderr is not None else ("boom" if code else "")  # a good ffplay run says nothing

    def __call__(self, argv, env, timeout_s):
        self.calls.append((list(argv), dict(env), timeout_s))
        if argv[0].endswith("qrencode"):
            if self.qr_writes:
                Path(argv[argv.index("-o") + 1]).write_bytes(b"\x89PNG")
            return CommandRun(self.qr_code, "boom")
        return CommandRun(self.code, self.stderr)


@pytest.fixture(autouse=True)
def no_real_player(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("a player must come through the injected runner")

    monkeypatch.setattr(stimuli, "subprocess", SimpleNamespace(run=boom, Popen=boom, DEVNULL=-3, PIPE=-1, TimeoutExpired=TimeoutError))


class Ticker:
    """A monotonic clock that moves ``step`` seconds on each read, so the elapsed time of a runner call is ``step``."""

    def __init__(self, step=0.0):
        self.now, self.step = 0.0, step

    def __call__(self):
        self.now += self.step
        return self.now


def which_of(qrencode="/bin/qrencode", ffplay="/bin/ffplay"):
    return lambda name: {"qrencode": qrencode, "ffplay": ffplay}.get(name)


def rig(tmp_path, *, display=2, mark=True, runner=None, qrencode="/bin/qrencode", open_run=True, sources=(), ffplay="/bin/ffplay",
        monotonic=None):
    run = RunStore(tmp_path / "runs", FakeClock(), inflight=lambda: 0)
    if open_run:
        run.start("sit")
    state = tmp_path / "state"
    console = Console(run, display)
    if mark and open_run:
        consent.write_flag(state, consent.STIMULI_FLAG, Path(str(run.current().folder)).name)
    runner = runner or Runner()
    specs = {s.name: s for s in build_stimuli_tools(console, runner=runner, which=which_of(qrencode, ffplay), directory=lambda: state,
                                                  sources=lambda: tuple(sources), clock=lambda: 1_700_000_000.0,
                                                  monotonic=monotonic or Ticker())}
    return specs, runner, state, console


def call(spec, **kw):
    return anyio.run(lambda: spec.fn(**kw))


def test_a_picture_file_runs_ffplay_full_screen_on_the_configured_display(tmp_path):
    specs, runner, state, console = rig(tmp_path, display=2)
    pic = Path(str(console.run.current().folder)) / "shot.png"
    pic.write_bytes(b"\x89PNG-bytes")
    res = call(specs["n3ds_show_picture"], file=str(pic), seconds=7)
    assert res.cls is ResultClass.OK, res.text
    (argv, env, timeout), = runner.calls
    centred_on_display_2 = str(0x2FFF0000 | 1)  # SDL_WINDOWPOS_CENTERED_DISPLAY(1): stimuli_display 2 is SDL index 1
    assert argv[:-1] == ["/bin/ffplay", "-hide_banner", "-loglevel", "error", "-left", centred_on_display_2, "-top", centred_on_display_2, "-fs"]
    assert "-autoexit" not in argv and "-t" not in argv and env == {} and timeout == 7.0  # B2: the timeout is the end
    played = Path(argv[-1])
    assert played.read_bytes() == b"\x89PNG-bytes" and played.parent.name == "stimuli" and played != pic
    assert argv[-1].endswith(".png")


def test_a_qr_text_goes_through_qrencode_then_ffplay(tmp_path):
    specs, runner, _s, _c = rig(tmp_path, display=1)
    res = call(specs["n3ds_show_picture"], qr_text="-hello world")
    assert res.cls is ResultClass.OK, res.text
    qr, show = runner.calls
    assert qr[0][0] == "/bin/qrencode" and qr[0][-2:] == ["--", "-hello world"] and qr[0][qr[0].index("-t") + 1] == "PNG"
    assert show[0][-1] == qr[0][qr[0].index("-o") + 1] and show[1] == {} and show[0][show[0].index("-left") + 1] == str(0x2FFF0000)


def test_a_qr_text_without_qrencode_is_refused_with_the_fix_line(tmp_path):
    specs, runner, _s, _c = rig(tmp_path, qrencode=None)
    res = call(specs["n3ds_show_picture"], qr_text="x")
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.BAD_ARGUMENT and "install qrencode, or pass a picture" in res.text
    assert runner.calls == []


def test_a_failed_qrencode_fails_before_any_player(tmp_path):
    specs, runner, _s, _c = rig(tmp_path, runner=Runner(qr_code=1))
    res = call(specs["n3ds_show_picture"], qr_text="x")
    assert res.cls is ResultClass.FAILED and [c[0][0] for c in runner.calls] == ["/bin/qrencode"]


@pytest.mark.parametrize("tool, args", [("n3ds_show_picture", {"qr_text": "x"}), ("n3ds_play_sound", {"tone_hz": 440})])
def test_without_the_sitting_mark_both_tools_refuse_with_the_s11_line(tmp_path, tool, args):
    specs, runner, state, _c = rig(tmp_path, mark=False)
    res = call(specs[tool], seconds=12, **args)
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.BAD_ARGUMENT
    assert "your Mac's second screen goes full screen for 12 s" in res.text
    assert runner.calls == [] and not list(tmp_path.rglob("stimuli/*"))  # a refused call copies no file


@pytest.mark.parametrize("tool, args", [("n3ds_show_picture", {"qr_text": "x"}), ("n3ds_play_sound", {"tone_hz": 440})])
def test_no_open_run_is_the_same_refusal(tmp_path, tool, args):
    specs, runner, _s, _c = rig(tmp_path, open_run=False)
    res = call(specs[tool], **args)
    assert res.reason is Reason.BAD_ARGUMENT and "second screen" in res.text and runner.calls == []


def test_a_mark_from_another_run_is_no_mark(tmp_path):
    specs, runner, state, _c = rig(tmp_path)
    consent.write_flag(state, consent.STIMULI_FLAG, "some-other-run")
    assert call(specs["n3ds_play_sound"], tone_hz=440).reason is Reason.BAD_ARGUMENT and runner.calls == []


def test_display_absent_without_a_configured_display(tmp_path):
    specs, runner, _s, _c = rig(tmp_path, display=0)
    res = call(specs["n3ds_show_picture"], qr_text="x")
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.DISPLAY_ABSENT and runner.calls == []
    assert call(specs["n3ds_play_sound"], tone_hz=440).cls is ResultClass.OK  # a sound needs no display


def test_a_tone_file_is_written_to_the_run_folder_and_played_without_a_window(tmp_path):
    specs, runner, state, console = rig(tmp_path)
    res = call(specs["n3ds_play_sound"], tone_hz=1000, seconds=1.5)
    assert res.cls is ResultClass.OK, res.text
    (argv, env, timeout), = runner.calls
    assert argv[0] == "/bin/ffplay" and "-nodisp" in argv and "-autoexit" in argv and "-fs" not in argv and env == {}
    path = Path(argv[-1])
    assert path.parent == (state / console.run.current().folder).resolve() / "stimuli" and path.name.startswith("tone-1000hz-")
    with wave.open(str(path), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, stimuli.TONE_RATE)
        assert w.getnframes() == int(1.5 * stimuli.TONE_RATE)
        samples = struct.unpack(f"<{w.getnframes()}h", w.readframes(w.getnframes()))
    assert max(samples) > 0.45 * 32767 and abs(samples[0]) < 0.05 * 32767  # amplitude, and the fade at the start
    crossings = sum(1 for a, b in zip(samples, samples[1:]) if a < 0 <= b)
    assert math.isclose(crossings, 1000 * 1.5, rel_tol=0.02)  # the frequency


def test_a_sound_file_is_played_from_a_private_copy(tmp_path):
    specs, runner, _s, console = rig(tmp_path)
    wav = Path(str(console.run.current().folder)) / "in.wav"
    wav.write_bytes(b"RIFFdata")
    assert call(specs["n3ds_play_sound"], file=str(wav), seconds=2).cls is ResultClass.OK
    played = Path(runner.calls[0][0][-1])
    assert played != wav and played.read_bytes() == b"RIFFdata" and played.suffix == ".wav" and (played.stat().st_mode & 0o777) == 0o600


def test_a_file_outside_the_allowed_folders_is_refused_by_the_path_policy(tmp_path):
    specs, runner, _s, _c = rig(tmp_path)
    outside = tmp_path / "elsewhere.png"
    outside.write_bytes(b"x")
    res = call(specs["n3ds_show_picture"], file=str(outside))
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.BAD_ARGUMENT and "outside the allowed host directories" in res.text
    assert runner.calls == []  # files/local.py refuses with bad_argument
    assert "outside the allowed" in call(specs["n3ds_play_sound"], file=str(outside)).text


@pytest.mark.parametrize("args", [{}, {"file": "a", "qr_text": "b"}, {"qr_text": "x" * 257}, {"qr_text": "x", "seconds": 0},
                                  {"qr_text": "x", "seconds": 60.5}, {"qr_text": "x", "seconds": float("nan")},
                                  {"qr_text": "x", "seconds": float("inf")}, {"qr_text": "x", "seconds": True}, {"qr_text": 5}])
def test_picture_bounds_refuse_before_anything_runs(tmp_path, args):
    specs, runner, _s, _c = rig(tmp_path)
    res = call(specs["n3ds_show_picture"], **args)
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.BAD_ARGUMENT and runner.calls == []


@pytest.mark.parametrize("args", [{}, {"file": "a", "tone_hz": 440}, {"tone_hz": 19}, {"tone_hz": 20001}, {"tone_hz": True},
                                  {"tone_hz": 440.5}, {"tone_hz": 440, "seconds": -1}, {"tone_hz": 440, "seconds": 61},
                                  {"tone_hz": 440, "seconds": float("nan")}, {"tone_hz": 440, "seconds": False}])
def test_sound_bounds_refuse_before_anything_runs(tmp_path, args):
    specs, runner, state, _c = rig(tmp_path)
    res = call(specs["n3ds_play_sound"], **args)
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.BAD_ARGUMENT and runner.calls == []
    assert not list(tmp_path.rglob("tone-*"))


def test_the_edges_are_accepted(tmp_path):
    specs, runner, _s, _c = rig(tmp_path)
    for hz in (20, 20000):
        assert call(specs["n3ds_play_sound"], tone_hz=hz, seconds=0.01).cls is ResultClass.OK
    assert call(specs["n3ds_show_picture"], qr_text="x" * 256, seconds=60).cls is ResultClass.OK


def test_a_player_that_fails_is_failed_and_a_picture_timeout_is_the_normal_end(tmp_path):
    specs, _r, _s, _c = rig(tmp_path, runner=Runner(code=3))
    assert call(specs["n3ds_play_sound"], tone_hz=440).cls is ResultClass.FAILED
    assert call(specs["n3ds_show_picture"], qr_text="x").cls is ResultClass.FAILED
    specs, _r, _s, _c = rig(tmp_path / "t", runner=Runner(code=-1))
    res = call(specs["n3ds_show_picture"], qr_text="x", seconds=4)
    assert res.cls is ResultClass.OK and res.data["seconds"] == 4.0 and "for 4 s" in res.text
    assert call(specs["n3ds_play_sound"], tone_hz=440).cls is ResultClass.FAILED


def test_the_tools_are_local_group_all_and_never_touch_the_console(tmp_path):
    from threeds_mcp.server.groups import TOOL_GROUP, Group

    specs, runner, _s, _c = rig(tmp_path)  # the Console fake raises on any attribute but run and calibration
    for name, spec in specs.items():
        assert spec.kind.name == "LOCAL" and TOOL_GROUP[name] is Group.ALL
    assert specs["n3ds_show_picture"].budget_for({"seconds": 10}).deadline_s == 10 + stimuli.SLACK_S
    assert Reason.DISPLAY_ABSENT in specs["n3ds_show_picture"].reasons
    assert call(specs["n3ds_play_sound"], tone_hz=440).cls is ResultClass.OK


def test_the_real_runner_follows_the_subprocess_rule(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen.update(kw, argv=argv)
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(stimuli, "subprocess", SimpleNamespace(run=fake_run, DEVNULL=-3, PIPE=-1, TimeoutExpired=TimeoutError))
    stimuli.run_command(["ffplay", "x"], {"A": "1"}, 4.0)
    assert seen["stdin"] == -3 and seen["stdout"] == -1 and seen["stderr"] == -1 and seen["timeout"] == 4.0 and seen["env"]["A"] == "1" and "shell" not in seen


def test_stimuli_display_is_a_calibration_param_defaulting_to_none():
    from threeds_mcp.calibration import PARAM_SPECS

    spec = PARAM_SPECS["stimuli_display"]
    assert (spec.default, spec.low, spec.high, spec.integer) == (0, 0, 8, True)


# ---- the fix round (KIT-K15-FIX) -------------------------------------------------------------------------------------
def test_the_picture_argv_has_no_fullscreen_env_and_no_autoexit(tmp_path):
    assert stimuli.picture_command(Path("/x/a.png"), 1)[4:9] == ["-left", str(0x2FFF0000), "-top", str(0x2FFF0000), "-fs"]
    assert "SDL_VIDEO_FULLSCREEN_DISPLAY" not in vars(stimuli).values()
    assert "-autoexit" in stimuli.sound_command(Path("/x/a.wav"), 3) and "-nodisp" in stimuli.sound_command(Path("/x/a.wav"), 3)


def test_a_picture_closed_at_once_reports_the_measured_time_not_the_asked_time(tmp_path):
    specs, runner, _s, _c = rig(tmp_path, runner=Runner(code=0), monotonic=Ticker(step=1.5))
    res = call(specs["n3ds_show_picture"], qr_text="x", seconds=10)
    assert res.cls is ResultClass.OK and res.data["seconds"] == 1.5 and res.data["closed_early"] is True
    assert "closed after 1.5 s" in res.text and "showed" not in res.text


def test_a_picture_that_times_out_is_the_normal_end_with_the_asked_time(tmp_path):
    specs, runner, _s, _c = rig(tmp_path, runner=Runner(code=-1), monotonic=Ticker(step=10.0))
    res = call(specs["n3ds_show_picture"], qr_text="x", seconds=10)
    assert res.cls is ResultClass.OK and res.data["seconds"] == 10.0 and "for 10 s" in res.text and "closed_early" not in res.data
    assert runner.calls[-1][2] == 10.0


def test_the_whole_chain_consent_picture_run_end_picture_refused(tmp_path):
    from threeds_mcp.config import state_dir
    from threeds_mcp.run.tools import build_run_tools
    from threeds_mcp.server.facade import ConfirmResult

    class Guard:
        async def confirm(self, question, tool, timeout_s=None):
            return ConfirmResult(True)

    run = RunStore(tmp_path / "runs", FakeClock(), inflight=lambda: 0)
    run.start("sit")
    console = SimpleNamespace(run=run, guard=Guard(), calibration=SimpleNamespace(param=lambda name: 2))
    state = state_dir()  # the one folder the run end clears
    runner = Runner()
    shared = lambda: state  # noqa: E731
    pic = {s.name: s for s in build_stimuli_tools(console, runner=runner, which=which_of(), directory=shared, monotonic=Ticker(1.0))}
    consenting = consent.build_consent_tools(console, directory=shared)[0]
    ends = {s.name: s for s in build_run_tools(console, lambda: None)}
    assert call(pic["n3ds_show_picture"], qr_text="x").reason is Reason.BAD_ARGUMENT  # no yes yet
    assert call(consenting, what="stimuli").cls is ResultClass.OK
    assert call(pic["n3ds_show_picture"], qr_text="x").cls is ResultClass.OK
    kinds = run.records("consent") + run.records("stimulus")
    assert [r["event"] for r in kinds] == ["consent", "stimulus"]
    assert anyio.run(lambda: ends["n3ds_run_end"].fn(None, verdict="UNPROVEN", note="n")).cls is ResultClass.OK
    run.start("next")
    refused_now = call(pic["n3ds_show_picture"], qr_text="x")
    assert refused_now.cls is ResultClass.REFUSED and refused_now.reason is Reason.BAD_ARGUMENT and len(runner.calls) == 2


def test_the_stimulus_record_line_holds_numbers_and_kinds_never_a_name_or_the_qr_text(tmp_path):
    specs, _r, _s, console = rig(tmp_path)
    call(specs["n3ds_show_picture"], qr_text="SECRET-QR-TEXT", seconds=5)
    call(specs["n3ds_play_sound"], tone_hz=440, seconds=2)
    lines = console.run.records("stimulus")
    assert [(l["tool"], l["source"], l["seconds"]) for l in lines] == [("n3ds_show_picture", "qr", 5.0), ("n3ds_play_sound", "tone", 2.0)]
    blob = repr(lines)
    assert "SECRET-QR-TEXT" not in blob and ".png" not in blob and ".wav" not in blob and lines[0]["display"] == 2 and lines[1]["tone_hz"] == 440


def test_a_stimulus_whose_record_fails_is_not_played(tmp_path):
    from threeds_mcp.run.transcript import RecordError

    specs, runner, _s, console = rig(tmp_path)

    def boom(_entry):
        raise RecordError("disk full")

    console.run = SimpleNamespace(current=console.run.current, record=boom)
    res = call(specs["n3ds_play_sound"], tone_hz=440)
    assert res.cls is ResultClass.FAILED and "not played" in res.text and runner.calls == []


def test_a_second_stimulus_while_one_is_playing_is_refused_busy_naming_the_holder(tmp_path):
    specs, runner, state, _c = rig(tmp_path)
    from threeds_mcp.screens.audio import stimulus_lock

    with stimulus_lock(state, "n3ds_show_picture"):
        res = call(specs["n3ds_play_sound"], tone_hz=440)
        pic = call(specs["n3ds_show_picture"], qr_text="x")
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.AUDIO_BUSY and "n3ds_show_picture" in res.text and "pid" in res.text
    assert pic.reason is Reason.AUDIO_BUSY and runner.calls == []
    assert call(specs["n3ds_play_sound"], tone_hz=440).cls is ResultClass.OK  # the lock is released after the call


def test_a_run_ended_mid_call_is_a_refusal_not_an_exception(tmp_path):
    specs, runner, _s, console = rig(tmp_path)
    real = console.run
    ended = SimpleNamespace(current=lambda: None, record=real.record)
    state_ok = {"n": 0}

    def current():  # the yes check sees the run; the worker thread finds it gone
        state_ok["n"] += 1
        return real.current() if state_ok["n"] <= 1 else None

    console.run = SimpleNamespace(current=current, record=ended.record)
    res = call(specs["n3ds_play_sound"], tone_hz=440)
    assert res.cls is ResultClass.REFUSED and "run ended" in res.text and runner.calls == []


def test_a_qr_picture_that_vanishes_is_failed_not_a_raw_error(tmp_path, monkeypatch):
    specs, runner, _s, _c = rig(tmp_path)
    real_stat = Path.stat

    def stat(self, *a, **k):
        found = real_stat(self, *a, **k)  # a file not there yet says so itself: up to Python 3.13 exists() asks here too
        if self.suffix == ".png":
            raise OSError("gone")
        return found

    monkeypatch.setattr(Path, "stat", stat)
    assert call(specs["n3ds_show_picture"], qr_text="x").cls is ResultClass.FAILED


def test_a_missing_ffplay_is_refused_with_the_install_line_before_any_copy(tmp_path):
    specs, runner, _s, _c = rig(tmp_path, ffplay=None)
    for res in (call(specs["n3ds_play_sound"], tone_hz=440), call(specs["n3ds_show_picture"], qr_text="x")):
        assert res.cls is ResultClass.REFUSED and res.reason is Reason.BAD_ARGUMENT and "install ffmpeg (it ships ffplay)" in res.text
    assert runner.calls == [] and not list(tmp_path.rglob("stimuli/*"))


def test_stimulus_refusal_texts_name_an_absolute_path_and_never_a_put(tmp_path):
    specs, runner, _s, console = rig(tmp_path)
    relative = call(specs["n3ds_show_picture"], file="shot.png")
    assert relative.reason is Reason.BAD_ARGUMENT and "absolute path" in relative.text
    outside = tmp_path / "elsewhere.png"
    outside.write_bytes(b"x")
    big = Path(str(console.run.current().folder)) / "big.wav"
    big.write_bytes(b"\0" * (stimuli.FILE_MAX_BYTES + 10))
    for res in (call(specs["n3ds_show_picture"], file=str(outside)), call(specs["n3ds_play_sound"], file=str(big))):
        assert res.cls is ResultClass.REFUSED and not re.search(r"\bput\b", res.text), res.text
    assert "the largest stimulus file is" in call(specs["n3ds_play_sound"], file=str(big)).text


def test_a_tone_is_built_in_two_bytes_a_sample_little_endian():
    raw = stimuli.tone_samples(1000, 0.5)
    assert len(raw) == 2 * int(0.5 * stimuli.TONE_RATE)
    step = 2 * math.pi * 1000 / stimuli.TONE_RATE
    for i in (1000, 1001, 5000):  # past the fade: a known sample, its two bytes low then high
        expected = struct.pack("<h", int(stimuli.TONE_AMPLITUDE * 32767 * math.sin(step * i)))
        assert raw[2 * i:2 * i + 2] == expected and expected[0] != expected[1]
    assert max(struct.unpack(f"<{len(raw) // 2}h", raw)) > 0.45 * 32767


def test_the_stimuli_tools_list_audio_busy_among_their_reasons(tmp_path):
    specs, _r, _s, _c = rig(tmp_path)
    assert all(Reason.AUDIO_BUSY in spec.reasons for spec in specs.values())


# ---- the re-check round (KIT-K15-FIX2) -------------------------------------------------------------------------------
def test_a_picture_that_ffplay_could_not_open_is_failed_though_it_exits_zero(tmp_path):
    specs, _r, _s, _c = rig(tmp_path, runner=Runner(code=0, stderr="\n  bad.png: Invalid data found when processing input\nmore"))
    res = call(specs["n3ds_show_picture"], qr_text="x")
    assert res.cls is ResultClass.FAILED and "Invalid data found" in res.text and "more" not in res.text
    specs, _r, _s, _c = rig(tmp_path / "ok", runner=Runner(code=0, stderr="  \n"))
    assert call(specs["n3ds_show_picture"], qr_text="x").cls is ResultClass.OK


def test_a_sound_that_ffplay_could_not_decode_is_failed_though_it_exits_zero(tmp_path):
    specs, _r, _s, _c = rig(tmp_path, runner=Runner(code=0, stderr="a.wav: Invalid data found when processing input"))
    res = call(specs["n3ds_play_sound"], tone_hz=440)
    assert res.cls is ResultClass.FAILED and "Invalid data found" in res.text
    specs, _r, _s, _c = rig(tmp_path / "ok", runner=Runner(code=0, stderr=""))
    assert call(specs["n3ds_play_sound"], tone_hz=440).cls is ResultClass.OK


def test_the_picture_record_line_exists_before_the_runner_is_called(tmp_path):
    seen: list[int] = []

    class Watching(Runner):
        def __call__(self, argv, env, timeout_s):
            if not argv[0].endswith("qrencode"):
                seen.append(len(console.run.records("stimulus")))
            return super().__call__(argv, env, timeout_s)

    specs, runner, _s, console = rig(tmp_path, runner=Watching())
    assert call(specs["n3ds_show_picture"], qr_text="x").cls is ResultClass.OK and seen == [1]


def test_a_picture_whose_record_fails_is_not_played(tmp_path):
    from threeds_mcp.run.transcript import RecordError

    specs, runner, _s, console = rig(tmp_path)

    def boom(_entry):
        raise RecordError("disk full")

    console.run = SimpleNamespace(current=console.run.current, record=boom)
    res = call(specs["n3ds_show_picture"], qr_text="x")
    assert res.cls is ResultClass.FAILED and "not played" in res.text
    assert [c[0][0] for c in runner.calls] == ["/bin/qrencode"]  # only the QR maker ran, never the player


def test_the_player_that_which_found_is_the_one_that_runs(tmp_path):
    specs, runner, _s, _c = rig(tmp_path, ffplay="/opt/av/bin/ffplay")
    assert call(specs["n3ds_play_sound"], tone_hz=440).cls is ResultClass.OK
    assert call(specs["n3ds_show_picture"], qr_text="x").cls is ResultClass.OK
    assert runner.calls[0][0][0] == "/opt/av/bin/ffplay" and runner.calls[2][0][0] == "/opt/av/bin/ffplay"


@pytest.mark.parametrize("tool, args", [("n3ds_play_sound", {"tone_hz": 440}), ("n3ds_show_picture", {"qr_text": "x"})])
def test_a_run_gone_at_record_time_is_refused_and_nothing_plays(tmp_path, tool, args):
    specs, runner, state, console = rig(tmp_path)
    real, calls = console.run, {"n": 0}

    def current():  # the yes check and the file copy see the run; the record step finds it gone
        calls["n"] += 1
        return real.current() if calls["n"] <= 2 else None

    console.run = SimpleNamespace(current=current, record=real.record)
    res = call(specs[tool], **args)
    assert res.cls is ResultClass.REFUSED and "run ended" in res.text
    assert [c[0][0] for c in runner.calls if not c[0][0].endswith("qrencode")] == [] and not (state / "runs" / "_norun.jsonl").exists()
