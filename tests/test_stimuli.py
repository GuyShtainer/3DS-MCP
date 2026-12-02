"""K15 part 2: ``n3ds_show_picture`` and ``n3ds_play_sound`` through an injected runner (KIT-PLAN section 2.K15).

Fails on today's main: ``screens/stimuli.py`` does not exist. No real ffplay or qrencode (the autouse fixture makes
``subprocess`` inside ``screens/stimuli.py`` raise), no display, no speaker; the console fake raises on any use besides
``run`` and ``calibration``, so a console packet would fail a test.
"""

from __future__ import annotations

import math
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
        self.calibration = SimpleNamespace(param=lambda name: {"stimuli_display": display}[name])

    def __getattr__(self, name):
        raise AssertionError(f"a stimulus touched the console: {name}")


class Runner:
    def __init__(self, code=0, qr_writes=True, qr_code=0):
        self.calls: list[tuple[list[str], dict[str, str], float]] = []
        self.code, self.qr_writes, self.qr_code = code, qr_writes, qr_code

    def __call__(self, argv, env, timeout_s):
        self.calls.append((list(argv), dict(env), timeout_s))
        if argv[0].endswith("qrencode"):
            if self.qr_writes:
                Path(argv[argv.index("-o") + 1]).write_bytes(b"\x89PNG")
            return CommandRun(self.qr_code, "boom")
        return CommandRun(self.code, "boom")


@pytest.fixture(autouse=True)
def no_real_player(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("a player must come through the injected runner")

    monkeypatch.setattr(stimuli, "subprocess", SimpleNamespace(run=boom, Popen=boom, DEVNULL=-3, PIPE=-1, TimeoutExpired=TimeoutError))


def rig(tmp_path, *, display=2, mark=True, runner=None, qrencode="/bin/qrencode", open_run=True, sources=()):
    run = RunStore(tmp_path / "runs", FakeClock(), inflight=lambda: 0)
    if open_run:
        run.start("sit")
    state = tmp_path / "state"
    console = Console(run, display)
    if mark and open_run:
        consent.write_flag(state, consent.STIMULI_FLAG, Path(str(run.current().folder)).name)
    runner = runner or Runner()
    specs = {s.name: s for s in build_stimuli_tools(console, runner=runner, which=lambda _n: qrencode, directory=lambda: state,
                                                  sources=lambda: tuple(sources), clock=lambda: 1_700_000_000.0)}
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
    assert argv[:2] == ["ffplay", "-hide_banner"] and "-fs" in argv and "-autoexit" in argv
    assert argv[argv.index("-t") + 1] == "7" and env == {"SDL_VIDEO_FULLSCREEN_DISPLAY": "1"} and timeout == 9.0
    played = Path(argv[-1])
    assert played.read_bytes() == b"\x89PNG-bytes" and played.parent.name == "stimuli" and played != pic
    assert argv[-1].endswith(".png")


def test_a_qr_text_goes_through_qrencode_then_ffplay(tmp_path):
    specs, runner, _s, _c = rig(tmp_path, display=1)
    res = call(specs["n3ds_show_picture"], qr_text="-hello world")
    assert res.cls is ResultClass.OK, res.text
    qr, show = runner.calls
    assert qr[0][0] == "/bin/qrencode" and qr[0][-2:] == ["--", "-hello world"] and qr[0][qr[0].index("-t") + 1] == "PNG"
    assert show[0][-1] == qr[0][qr[0].index("-o") + 1] and show[1] == {"SDL_VIDEO_FULLSCREEN_DISPLAY": "0"}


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
    assert runner.calls == []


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
    assert argv[0] == "ffplay" and "-nodisp" in argv and "-autoexit" in argv and "-fs" not in argv and env == {}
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
    assert call(specs["n3ds_show_picture"], qr_text="x").cls is ResultClass.OK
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
    assert seen["stdin"] == -3 and seen["stdout"] == -1 and seen["timeout"] == 4.0 and seen["env"]["A"] == "1" and "shell" not in seen


def test_stimuli_display_is_a_calibration_param_defaulting_to_none():
    from threeds_mcp.calibration import PARAM_SPECS

    spec = PARAM_SPECS["stimuli_display"]
    assert (spec.default, spec.low, spec.high, spec.integer) == (0, 0, 8, True)
