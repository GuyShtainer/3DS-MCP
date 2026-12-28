"""The batch emulator runner (KIT-K13-FOLLOW F1, KIT-K13-PYJOB): the emulator half as ONE pyjob through the toolkit's ``tools/pc/lazpy-py`` wrapper.

Every step in ``SUPPORTED_DO`` is open-loop (an input goes in, nothing is read back to decide the next step), so the whole plan
runs in two passes and the wrapper is called once:

1. **Record.** ``run_emulator`` runs the plan against a ``RecordingHarness``. Each ``advance`` / ``hold`` / ``touch`` becomes frames
   on one input timeline, each ``screens()`` a shot frame (it returns a placeholder PNG), and the calls are logged.
2. **The job.** One ``lazpy-py --pyjob spec.json`` call runs ``emu_batch_boot.py`` on the PC under the deployed libazahar-py (owner
   ``3dsmcp``; the script, the app, the timeline and the SD seed go up as content-addressed inputs). It takes the shots and reads the
   ring and counters; the script's stdout comes back as ``stdout.txt`` and the wrapper's own result line carries the exit code and host.
3. **Replay.** ``run_emulator`` runs the plan again, into the real folder, against a ``ReplayHarness`` that hands back the job's
   shots in order and answers ``read_memory`` from the job's reads. A call that differs from the recorded sequence raises
   ``HarnessError`` and the step ends FAILED ``internal`` (never OK); a recording the replay did not use up ends the run FAIL.

``harness_factory`` binding: ``batch_factory`` returns a ``BatchHarness`` (the job's configuration, no boot yet) for every host but
``EMU_HOST=mac``, which gets a ``LazpyHarness``. ``--pyjob`` never runs on the Mac: when the PC cannot take the job the wrapper exits 75
with a ``{"fallback": reason}`` line, and that, like a busy PC or an error result, is an ``EmulatorUnavailable`` (the launch step ends
REFUSED ``emulator_unavailable``, the run UNPROVEN), never a Mac run. ``plant=1`` in the args holds
ZL+ZR+SELECT right after the launch, before any step (on ``EMU_HOST=mac`` it is REFUSED: only the batch path can hold it).

The runner refuses a result whose ``host`` (read from the wrapper's result, not from the script's output) does not start with ``pc``. The folder is removed when the job ends. A job that did not run all of its frames
(wall limit, guest exit, guest break) fails every step that needed a frame past the stop; it is never replayed as OK.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import re
import array
import shutil
import subprocess
import tempfile
import time
import wave
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import anyio.to_thread

from threeds_mcp.recipes.backend_emu import (
    EMU_CLIP_MAX_S,
    FPS,
    AudioClip,
    ClipTooLong,
    EmuRun,
    EmulatorUnavailable,
    HarnessError,
    HarnessFactory,
    Harness,
    LazpyHarness,
    HOST_MAC,
    NetRun,
    SETTLE_FRAMES,
    run_emulator,
)
from threeds_mcp.config import state_dir
from threeds_mcp.manifests import default_recipes_dir
from threeds_mcp.netfix import netlog, script as net_scripts, stub as net_stub
from threeds_mcp.recipes import emu_seed
from threeds_mcp.recipes.emu_states import HasSha, PickedState, StateRow, StatesError, pick, read_row, recipe_sha
from threeds_mcp.server.results import Reason
from threeds_mcp.recipes.plan import NET_TOOL, Plan
from threeds_mcp.run.evidence import write_evidence
from threeds_mcp.screens.image import Pixels, encode_png

BOOT_SCRIPT = Path(__file__).with_name("emu_batch_boot.py")
PLANT_CHORD = ("ZL", "ZR", "SELECT")
PLANT_HOLD_FRAMES = 300  # how long the plant chord is held after the launch (S4: the app's start-up may run past frame 60; the script's held override replaces it once loaded)
MAX_SHOT_FRAMES = 64  # libazahar-py's AZH_MAX_SHOTS
MAX_FRAMES = 1_000_000
MAX_SEED_FILES, MAX_SEED_BYTES = 16, 1 << 20
DEFAULT_WALL_S = 900.0
DEFAULT_BOOT_TIMEOUT_S = 600.0
JOB_GRACE_S = 300.0
STAGE_SLACK_S = 900.0  # on top of the job's deadline: the upload of the inputs and the pull of the results
OWNER = "3dsmcp"  # the pyjob owner: its inputs stage apart from every other owner's on the PC
EXIT_STATE_REFUSED = 4  # emu_batch_boot.py: the saved state was refused (a StateError at the boot, or another core)
EXIT_FALLBACK = 75  # lazpy-py --pyjob: the PC cannot take the job (down, paused, busy, stamp mismatch)
TIMELINE_VERSION = 1
NET_FILES = ("net.jsonl", "net_counts.json")  # B5: what the job's stub leaves in the job's folder
NET_LOG_NAME = "net-emu.jsonl"  # the job's request log in the run folder
_MASK = re.compile(r"[A-Z]{1,6}")
_SECRETS = re.compile(r"(\b\d{1,3}(?:\.\d{1,3}){3}\b|\S+@\S+|\b[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}\b)")


def _scrub(text: object, limit: int = 120) -> str:
    """Wrapper text for a reply: an address, a user@host or a MAC never goes into a message."""
    return _SECRETS.sub("[x]", str(text)).replace("\n", " ")[:limit]


class StateRefused(EmulatorUnavailable):
    """The job's exit 4 with ``state_refused``: the saved state did not load. Only this class starts the one walk (S1); every other job
    error stays a plain ``EmulatorUnavailable`` with no retry."""


def _placeholder_png() -> bytes:
    return encode_png(Pixels(1, 1, b"\x00\x00\x00"))


# ---------------------------------------------------------------------------------------------------- the timeline
@dataclass(frozen=True)
class Timeline:
    """What pass 1 recorded: the frames to run, the input rows, the shot frames and the memory ranges to read at the end."""

    frames: int
    inputs: tuple[tuple[Any, ...], ...]
    shots: tuple[int, ...]
    reads: tuple[tuple[int, int], ...]
    audio: bool = False  # K13b: the job keeps the run's audio out and brings it back as ``audio.wav``
    audio_off: str = ""  # S2: why audio was asked for but is not requested from the job (the run is over the keep-cap)

    def document(self) -> dict[str, Any]:
        doc: dict[str, Any] = {"v": TIMELINE_VERSION, "frames": self.frames, "inputs": [list(r) for r in self.inputs], "shots": list(self.shots)}
        if self.audio:
            doc["audio"] = True
        return doc


def _covers(ranges: Sequence[tuple[int, int]], address: int, length: int) -> bool:
    return any(a <= address and address + length <= a + n for a, n in ranges)


def _listed(row: Sequence[Any]) -> tuple[Any, ...]:
    """A timeline row with its button list as a list (the form the recording makes), whatever the caller's sequence type."""
    return tuple(list(v) if isinstance(v, (tuple, list)) else v for v in row)


class RecordingHarness:
    """Pass 1: a ``Harness`` that runs nothing. It turns each call into frames on one timeline and logs the call. ``lead_frames`` and
    ``lead_inputs`` are a named state's own recipe, replayed first when the run walks to the state's moment (EMU-STATES lead-in)."""

    def __init__(self, *, plant: bool = False, audio: bool = False, lead_frames: int = 0, lead_inputs: Sequence[Sequence[Any]] = ()) -> None:
        self.audio = audio
        self.frame = int(lead_frames)
        self.inputs: list[tuple[Any, ...]] = [_listed(r) for r in lead_inputs]
        self.shot_frames: list[int] = []  # one per screens() call, in order
        self.calls: list[tuple[Any, ...]] = []
        self.call_end: list[int] = []  # the frame each call in ``calls`` ends at (B1: a job that stopped earlier cannot have run it)
        self.read_ranges: list[tuple[int, int]] = []
        self.closed = False
        if plant:  # ruling 5: right after the launch, before the script
            self._hold(PLANT_CHORD, PLANT_HOLD_FRAMES)
        self.initial = self.frame  # where the first recorded call starts (the plant's chord comes before it)

    def position(self) -> int:
        """The frame the recording stands at."""
        return self.frame

    def _hold(self, buttons: Sequence[str], frames: int) -> None:
        self.inputs.append((self.frame + 1, "b", list(buttons)))
        self.inputs.append((self.frame + 1 + frames, "b", []))
        self.frame += frames + SETTLE_FRAMES

    def advance(self, frames: int) -> None:
        self.calls.append(("advance", int(frames)))
        self.frame += int(frames)
        self.call_end.append(self.frame)

    def hold(self, buttons: Sequence[str], frames: int) -> None:
        self.calls.append(("hold", tuple(buttons), int(frames)))
        self._hold(buttons, int(frames))
        self.call_end.append(self.frame)

    def touch(self, points: Sequence[tuple[int, int]], frames_each: int) -> None:
        pts = tuple((int(x), int(y)) for x, y in points)
        self.calls.append(("touch", pts, int(frames_each)))
        for i, (x, y) in enumerate(pts):
            self.inputs.append((self.frame + 1 + i * int(frames_each), "t", x, y))
        self.inputs.append((self.frame + 1 + len(pts) * int(frames_each), "u"))
        self.frame += len(pts) * int(frames_each) + SETTLE_FRAMES
        self.call_end.append(self.frame)

    def screens(self) -> Mapping[str, bytes]:
        self.calls.append(("screens",))
        self.shot_frames.append(max(self.frame, 1))
        self.call_end.append(max(self.frame, 1))
        return {"top": _placeholder_png(), "bottom": _placeholder_png()}

    def read_memory(self, address: int, length: int) -> bytes:
        self.read_ranges.append((int(address), int(length)))
        return bytes(length)  # pass 1's reads only tell the job what to read

    def audio_clip(self) -> AudioClip | None:
        return None  # pass 1 runs nothing: the clip comes from the job

    def audio_status(self) -> str:
        """Pass 1 expects the audio when it was asked for (the job decides later; pass 2 then reports what came back)."""
        return "" if self.audio else "the run was not asked to keep audio (audio=true)"

    def close(self) -> None:
        self.closed = True

    def timeline(self, prefetch: Sequence[tuple[int, int]] = (), min_frames: int = 0) -> Timeline:
        """``min_frames`` is the floor the job must run (S5 a: the emulator plays the seeded script on its own clock, and no step of
        the plan accounts for its frames)."""
        distinct = sorted(set(self.shot_frames))
        if len(distinct) > MAX_SHOT_FRAMES:
            raise HarnessError(f"the plan takes shots at {len(distinct)} frames; one batch holds {MAX_SHOT_FRAMES}")
        frames = max(self.frame, 1, int(min_frames), *distinct)
        if frames > MAX_FRAMES:
            raise HarnessError(f"the plan runs {frames} frames; the batch limit is {MAX_FRAMES}")
        reads = list(prefetch)
        reads += [r for r in dict.fromkeys(self.read_ranges) if not _covers(reads, *r)]
        if self.audio and frames > EMU_CLIP_MAX_S * FPS:  # S2: a run over the keep-cap is not asked for audio: no write, no pull of a file nobody can use
            return Timeline(frames, tuple(self.inputs), tuple(distinct), tuple(reads), False,
                            f"the emulator's audio is longer than {EMU_CLIP_MAX_S:g} s ({frames} frames): it is not kept")
        return Timeline(frames, tuple(self.inputs), tuple(distinct), tuple(reads), self.audio)


class ReplayHarness:
    """Pass 2: hands back the job's results. Every call must equal the recorded one, in order, else ``HarnessError``
    (the step then ends FAILED ``internal``: the two passes disagreed, so nothing here can be called a pass)."""

    def __init__(self, calls: Sequence[tuple[Any, ...]], shot_frames: Sequence[int], shots: Mapping[int, Mapping[str, bytes]],
                 reads: Sequence[tuple[int, bytes | None]], *, call_end: Sequence[int] = (), reached: int | None = None, stop: str = "",
                 audio: AudioClip | None = None, audio_error: str = "", initial: int = 0, start_info: Mapping[str, Any] | None = None) -> None:
        self._audio, self._audio_error, self._initial = audio, audio_error, initial
        self.start_info = None if start_info is None else dict(start_info)  # EMU-STATES: how the job began (the launch step and results say so)
        self._calls, self._shot_frames, self._shots, self._reads = list(calls), list(shot_frames), shots, list(reads)
        self._call_end, self._reached, self._stop = list(call_end), reached, stop  # ``reached`` None: the job ran every frame
        self.at = 0
        self._shot_at = 0
        self.closed = False

    def _expect(self, call: tuple[Any, ...]) -> None:
        if self.at >= len(self._calls) or self._calls[self.at] != call:
            want = self._calls[self.at] if self.at < len(self._calls) else "no more calls"
            raise HarnessError(f"replay differs from the recording at call {self.at}: got {call[0]}, recorded {want if isinstance(want, str) else want[0]}")
        if self._reached is not None and self.at < len(self._call_end) and self._call_end[self.at] > self._reached:
            raise HarnessError(f"the job stopped ({self._stop or 'unknown'}) at frame {self._reached}; this step needed frame {self._call_end[self.at]}")
        self.at += 1

    def advance(self, frames: int) -> None:
        self._expect(("advance", int(frames)))

    def hold(self, buttons: Sequence[str], frames: int) -> None:
        self._expect(("hold", tuple(buttons), int(frames)))

    def touch(self, points: Sequence[tuple[int, int]], frames_each: int) -> None:
        self._expect(("touch", tuple((int(x), int(y)) for x, y in points), int(frames_each)))

    def screens(self) -> Mapping[str, bytes]:
        self._expect(("screens",))
        frame = self._shot_frames[self._shot_at]
        self._shot_at += 1
        if frame not in self._shots:
            raise HarnessError(f"the job returned no shot for frame {frame}")
        return self._shots[frame]

    def read_memory(self, address: int, length: int) -> bytes:
        if self._reached is not None:
            raise HarnessError(f"the job stopped ({self._stop or 'unknown'}) at frame {self._reached}: memory was not read at the end of the plan")
        for start, data in self._reads:
            if data is not None and start <= address and address + length <= start + len(data):
                return data[address - start : address - start + length]
        raise HarnessError(f"the job did not read {length} bytes at {address:#x}")

    def position(self) -> int:
        """The frame the replay stands at: the end of the last call it made, as the recording had it."""
        return self._call_end[self.at - 1] if 0 < self.at <= len(self._call_end) else self._initial

    def audio_clip(self) -> AudioClip | None:
        """The job's audio out (None when it was not asked for or the job brought none back); a clip that was too long was not kept."""
        if self._audio_error:
            raise ClipTooLong(self._audio_error)
        return self._audio

    def audio_status(self) -> str:
        """"" when the job brought the run's audio back, else why not (New 1)."""
        if self._audio_error:
            return self._audio_error
        return "" if self._audio is not None else "the job brought back no audio (audio off, or the job kept none)"

    def close(self) -> None:
        self.closed = True

    @property
    def leftover(self) -> int:
        """Recorded calls the replay never made."""
        return len(self._calls) - self.at


# ---------------------------------------------------------------------------------------------------- the job
@dataclass(frozen=True)
class JobResult:
    shots: Mapping[int, Mapping[str, bytes]]
    reads: tuple[tuple[int, bytes | None], ...]
    stopped_by: str = ""
    frames: int = 0
    host: str = ""
    audio: AudioClip | None = None
    audio_error: str = ""  # S2: why the job's audio was not kept (too long)
    fault: Mapping[str, int] | None = None  # B2 explore: the first memory fault of a ``--stop-on-fault`` job, ``{pc, address, frame}``
    message: str = ""  # B2 explore: the library's message of a ``guest_error`` stop (only a ``--stop-on-fault`` job reports it)
    net: NetRun | None = None  # B5: the stub's counters (None: the job had no network fixture)
    net_log: bytes = b""


WrapperRun = Callable[[Sequence[str], Mapping[str, str], float], "tuple[int, str, str]"]
"""``(argv, env, timeout_s)`` to ``(returncode, stdout, stderr)``; a test passes a fake wrapper process. ``argv`` is
``[lazpy-py, "--pyjob", spec.json]``."""


def subprocess_wrapper(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> tuple[int, str, str]:
    try:
        done = subprocess.run(list(argv), env=dict(env), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL)  # noqa: S603
    except (OSError, subprocess.SubprocessError) as exc:
        raise EmulatorUnavailable(f"the wrapper did not run: {type(exc).__name__}") from exc
    return done.returncode, done.stdout, done.stderr


def clean_seed(files: Mapping[str, bytes]) -> dict[str, bytes]:
    """The seed's file map checked: relative POSIX names, no ``..``, bytes only, a few small files."""
    if len(files) > MAX_SEED_FILES:
        raise EmulatorUnavailable(f"the SD seed holds {len(files)} files; the limit is {MAX_SEED_FILES}")
    out: dict[str, bytes] = {}
    for name, data in files.items():
        path = PurePosixPath(name)
        if not isinstance(name, str) or not name or "\\" in name or path.is_absolute() or ".." in path.parts or "\0" in name:
            raise EmulatorUnavailable(f"the SD seed name {_scrub(name, 40)!r} is not a plain relative path")
        if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_SEED_BYTES:
            raise EmulatorUnavailable(f"the SD seed file {_scrub(name, 40)!r} is not bytes of at most {MAX_SEED_BYTES}")
        out[str(path)] = bytes(data)
    return out


def write_seed(sdmc: Path, files: Mapping[str, bytes]) -> None:
    for name, data in clean_seed(files).items():
        target = sdmc / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def parse_job(stdout: str, rc: int, reads: Sequence[tuple[int, int]], host: str) -> JobResult:
    """The script's last JSON line (its ``stdout.txt``) as a ``JobResult``. ``rc`` is the script's exit code and ``host`` the one the
    wrapper's result named (neither is in the script's output). Anything that is not a clean run on a PC is ``EmulatorUnavailable``."""
    if not host.startswith("pc"):  # S1 c: the Mac must never run this (and a result that names no host is not trusted)
        raise EmulatorUnavailable(f"the emulator job ran on host {_scrub(host or 'unknown', 20)!r}, not on the PC")
    line = next((ln for ln in reversed(stdout.splitlines()) if ln.lstrip().startswith("{")), None)
    if line is None:
        raise EmulatorUnavailable(f"the job printed no result (rc {rc})")
    try:
        doc = json.loads(line)
    except ValueError as exc:
        raise EmulatorUnavailable(f"the job's result is not JSON (rc {rc})") from exc
    if not isinstance(doc, dict):
        raise EmulatorUnavailable(f"the job's result is not an object (rc {rc})")
    if doc.get("busy"):
        raise EmulatorUnavailable(f"the emulator host is busy: {_scrub(doc['busy'])}")
    if rc == EXIT_STATE_REFUSED and doc.get("state_refused"):  # S1: keyed on the exit code and the key, never on error text; only this starts a walk
        raise StateRefused(f"the saved state was refused: {_scrub(doc['state_refused'], 200)}")
    if rc != 0 or doc.get("stopped_by") == "error" or doc.get("error"):
        raise EmulatorUnavailable(f"the emulator job failed (rc {rc}): {_scrub(doc.get('error') or doc.get('stopped_by') or 'no reason')}")
    try:
        shots = {int(f): {k: base64.b64decode(v[k], validate=True) for k in ("top", "bottom")} for f, v in (doc.get("shots") or {}).items()}
        got = doc.get("reads")
        data = [(a, bytes.fromhex(h) if isinstance(h, str) else None) for (a, _n), h in zip(reads, got or [None] * len(reads), strict=True)]
    except (ValueError, KeyError, TypeError) as exc:
        raise EmulatorUnavailable(f"the job's result is malformed: {type(exc).__name__}") from exc
    frames = doc.get("frames")
    return JobResult(shots, tuple(data), str(doc.get("stopped_by") or ""), frames if isinstance(frames, int) and not isinstance(frames, bool) else 0, host,
                     fault=_read_fault(doc.get("fault")), message=_scrub(doc.get("message") or "", 300))


def _read_fault(raw: object) -> dict[str, int] | None:
    """The job's ``fault`` line as three plain ints (``pc``, ``address``, ``frame``); None when the job reported none."""
    if raw is None:
        return None
    keys = ("pc", "address", "frame")
    if not isinstance(raw, dict) or any(type(raw.get(k)) is not int for k in keys):
        raise EmulatorUnavailable("the job's fault line is malformed")
    return {k: raw[k] for k in keys}


def read_job_audio(path: Path, frames: int = 0) -> AudioClip | None:
    """The job's ``audio.wav`` (16-bit PCM) as a clip; None when the file is not there (the job captured nothing). A file that
    is there but unreadable is ``EmulatorUnavailable``: the compare must not read as "no audio" when the job's output is bad."""
    if not path.is_file():
        return None
    try:
        with wave.open(str(path), "rb") as handle:
            if handle.getsampwidth() != 2 or handle.getnchannels() not in (1, 2) or handle.getframerate() <= 0:
                raise EmulatorUnavailable("the job's audio is not 16-bit mono or stereo")
            channels, rate = handle.getnchannels(), handle.getframerate()
            if handle.getnframes() > EMU_CLIP_MAX_S * rate:  # S2: from the header, before any sample is read
                raise ClipTooLong(f"the emulator's audio is longer than {EMU_CLIP_MAX_S:g} s: it is not kept")
            raw = handle.readframes(handle.getnframes())
    except (wave.Error, EOFError, OSError) as exc:
        raise EmulatorUnavailable(f"the job's audio is not a readable WAV ({type(exc).__name__})") from exc
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) // 2 * 2])
    return AudioClip(samples, channels, rate, frames) if len(samples) else None


def net_of(plan: Plan) -> tuple[str, str] | None:
    """B5: ``(the script's JSON plan, the address file's SD-relative path)`` of the plan's ``net_fixture`` step; None without one. The
    script is found as ``n3ds_net_fixture`` finds it; the planner has already required the manifest's own-build ``net`` key."""
    for item in plan.steps:
        if item.step.do != "net_fixture" or "script" not in item.step.params or len(item.calls) != 2 or item.calls[0].tool != NET_TOOL:
            continue
        app, name = str(item.calls[0].args["app"]), str(item.calls[0].args["script"])
        for path in (default_recipes_dir() / app / "net" / f"{name}.toml", state_dir() / "net" / f"{name}.toml"):
            if re.fullmatch(r"[A-Za-z0-9_-]+", name) and path.is_file():
                try:
                    text = json.dumps(net_scripts.load(path))
                except Exception as exc:  # noqa: BLE001 - any unreadable or refused script: the job cannot be made
                    raise EmulatorUnavailable(f"the network script {name!r} is not usable: {_scrub(exc, 100)}") from exc
                return text, str(item.calls[1].args["path"]).removeprefix("sdmc:/")
        raise EmulatorUnavailable(f"there is no network script {name!r} for this app")
    return None


def read_job_net(folder: Path) -> tuple[NetRun, bytes]:
    """The job's counters and request log. A missing or torn file makes a ``NetRun`` whose checks are skipped, never an error."""
    read = netlog.read_log(str(folder / NET_FILES[0]))
    if not read.ok:
        return NetRun(why="did not come back: the request log is missing or torn"), b""
    try:
        counts = json.loads((folder / NET_FILES[1]).read_text(encoding="utf-8"))
        numbers = [counts["unexpected"], counts["rejected"], *(row[k] for row in counts["routes"].values() for k in ("requests", "faults_served"))]
        if not all(type(n) is int for n in numbers):
            raise ValueError("a counter is not an integer")
        log = (folder / NET_FILES[0]).read_bytes()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return NetRun(why="did not come back: the counters are missing or torn"), b""
    return NetRun(counts), log


def wrapper_result(out: str, rc: int) -> dict[str, Any]:
    """The wrapper's one JSON line. Exit 75 (or a ``fallback`` key) and an error result are ``EmulatorUnavailable``: ``--pyjob`` has no
    Mac run, so a PC that cannot take the job means no emulator run at all."""
    line = next((ln for ln in reversed(out.splitlines()) if ln.lstrip().startswith("{")), None)
    try:
        doc = json.loads(line) if line is not None else None
    except ValueError:
        doc = None
    if rc == EXIT_FALLBACK or (isinstance(doc, dict) and "fallback" in doc):
        why = doc.get("fallback") if isinstance(doc, dict) else None
        raise EmulatorUnavailable(f"the PC cannot take the emulator job: {_scrub(why or f'wrapper exit {rc}')}")
    if not isinstance(doc, dict):
        raise EmulatorUnavailable(f"the wrapper printed no result (rc {rc})")
    if doc.get("busy"):
        raise EmulatorUnavailable(f"the emulator host is busy: {_scrub(doc['busy'])}")
    if rc != 0 or doc.get("stopped_by") == "error" or doc.get("error"):
        raise EmulatorUnavailable(f"the emulator job failed (rc {rc}): {_scrub(doc.get('error') or doc.get('stopped_by') or 'no reason')}")
    return doc


@dataclass
class BatchHarness:
    """What ``batch_factory`` returns for the PC hosts: the job's configuration. Nothing is booted here. ``run_emulator_batch`` takes
    it, records the plan, runs ``run_job`` once and replays. Used as a plain ``Harness`` it refuses, so a caller that does not know
    the batch path can never get a silent no-op."""

    app: Path
    workdir: Path
    wrapper: Path
    plant: bool = False
    seed: Mapping[str, bytes] = field(default_factory=dict)
    environ: Mapping[str, str] = field(default_factory=dict)
    boot: Path = BOOT_SCRIPT
    wall_s: float = DEFAULT_WALL_S
    boot_timeout_s: float = DEFAULT_BOOT_TIMEOUT_S
    run_wrapper: WrapperRun = subprocess_wrapper
    min_frames: int = 0  # the floor of the timeline (the seeded script's own frames, S5 a)
    ran_host: str = ""  # the ``host`` the last job reported (put in the reply, S1 c)
    state: PickedState | None = None  # EMU-STATES: boot from this saved state (its parts are copied under ``state.folder``)
    lead_frames: int = 0  # EMU-STATES lead-in: a walk first replays the named state's own recipe (frames, then its input rows)
    lead_inputs: tuple[tuple[Any, ...], ...] = ()
    start_info: dict[str, Any] | None = None  # how this job begins, for the reply and results.json (None: the recipe named no start state)
    stop_on_fault: bool = False  # B2 explore: end the job at the first memory fault (needs core lazpy.3)
    exact_inputs: bool = False  # B2 explore: every guest read of the pad sees its own frame's input (needs core lazpy.3)
    net_plan: str = ""  # B5: the stub's JSON plan; "" = the recipe has no network fixture
    net_address: str = ""  # B5: the SD-relative address file the job's boot script writes

    @property
    def deadline_s(self) -> int:
        return int(self.wall_s + self.boot_timeout_s + JOB_GRACE_S)

    def spec(self, timeline: Timeline, seed_paths: Mapping[str, Path]) -> dict[str, Any]:
        """The ``lazpy-py --pyjob`` spec: our script and its inputs as content-addressed files (``cas``: name under ``{I}`` to a local
        file), the script's argv with ``{I}`` placeholders, and the folder the script's stdout comes back into."""
        cas = {"emu_batch_boot.py": str(self.boot), "app.3dsx": str(self.app), "timeline.json": str(self.workdir / "timeline.json")}
        argv = ["{I}/emu_batch_boot.py", "--app", "{I}/app.3dsx", "--workdir", "{I}/wd", "--options", "{I}/timeline.json",
                "--wall", repr(self.wall_s), "--cap", str(timeline.frames), "--boot-timeout", repr(self.boot_timeout_s)]
        if self.state is None:
            cas.update({f"wd/sys/Azahar/sdmc/{name}": str(path) for name, path in seed_paths.items()})
        else:  # F4: a state boot clears the SD folder, so the seed goes in after the load (--sd-seed) and the state's parts go up beside it
            if self.state.folder is None:
                raise EmulatorUnavailable("the picked state has no copy of its parts")
            cas.update({f"st/{rel}": str(self.state.folder / rel) for rel in self.state.files})
            cas.update({f"seed/{name}": str(path) for name, path in seed_paths.items()})
            argv += ["--state", "{I}/st/state"]
            if seed_paths:
                argv += ["--sd-seed", "{I}/seed"]
            for rel in self.state.folders:  # S10: a cas input is a file, so the snapshot's empty folders are made by the job
                argv += ["--mkdir", rel]
        pull = ["audio.wav"] if timeline.audio else []
        if self.net_plan:  # B5: the stub runs in the job; the PC has no threeds_mcp, so its two modules go up as files
            cas.update({"stub.py": net_stub.__file__, "netlog.py": netlog.__file__, "net_plan.json": str(self.workdir / "net_plan.json")})
            argv += ["--net-plan", "{I}/net_plan.json", "--net-address", self.net_address]
            pull += NET_FILES
        if self.stop_on_fault:
            argv.append("--stop-on-fault")
        if self.exact_inputs:
            argv.append("--exact-inputs")
        for address, length in timeline.reads:
            argv += ["--read", f"{address:#x}:{length}"]
        return {"id": self.workdir.name, "owner": OWNER, "cas": cas, "argv": argv, "cwd": "{W}", "env": {}, "pull": pull, "copies": 1,
                "deadline": self.deadline_s, "into": str(self.workdir / "pc")}

    def run_job(self, timeline: Timeline) -> JobResult:
        try:  # N1: the folder (its seed, its spec, the pulled results) is the job's alone and goes with it
            self.workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
            seed_paths = {}
            for name in clean_seed(self.seed):
                seed_paths[name] = self.workdir / "seed" / name
            write_seed(self.workdir / "seed", self.seed)
            (self.workdir / "timeline.json").write_text(json.dumps(timeline.document()), encoding="utf-8")
            if self.net_plan:
                (self.workdir / "net_plan.json").write_text(self.net_plan, encoding="utf-8")
            spec_path = self.workdir / "spec.json"
            spec_path.write_text(json.dumps(self.spec(timeline, seed_paths)), encoding="utf-8")
            rc, out, _err = self.run_wrapper([str(self.wrapper), "--pyjob", str(spec_path)], dict(self.environ), self.deadline_s + STAGE_SLACK_S)
            res = wrapper_result(out, rc)
            try:
                text = (self.workdir / "pc" / "stdout.txt").read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                raise EmulatorUnavailable(f"the job's output did not come back: {type(exc).__name__}") from exc
            script_rc = res.get("rc")
            job = parse_job(text, script_rc if isinstance(script_rc, int) and not isinstance(script_rc, bool) else -1, timeline.reads, str(res.get("host") or ""))
            if self.net_plan:
                net, log = read_job_net(self.workdir / "pc")
                job = dataclasses.replace(job, net=net, net_log=log)
            if timeline.audio:
                try:
                    job = dataclasses.replace(job, audio=read_job_audio(self.workdir / "pc" / "audio.wav", job.frames or timeline.frames))
                except ClipTooLong as exc:
                    job = dataclasses.replace(job, audio_error=str(exc))
        finally:
            shutil.rmtree(self.workdir, ignore_errors=True)
            self._drop_state_copy()
        self.ran_host = job.host
        return job

    def _drop_state_copy(self) -> None:
        """The picked state's copy lives beside the job folder (a retry walk gets a fresh harness, and ``run_job`` deletes its own folder),
        so it goes with the job and nowhere else."""
        if self.state is not None and self.state.folder is not None:
            shutil.rmtree(self.state.folder, ignore_errors=True)

    def _refuse(self, *_a: Any) -> Any:
        raise HarnessError("a BatchHarness runs through run_emulator_batch, not step by step")

    advance = hold = touch = screens = read_memory = _refuse

    def close(self) -> None:
        """Nothing is open: the job ended when the wrapper returned. A state copy never used is removed here."""
        self._drop_state_copy()


# ---------------------------------------------------------------------------------------------------- the factory
def find_wrapper(environ: Mapping[str, str]) -> Path | None:
    named = environ.get("LAZPY_PY")
    if named:
        return Path(named)
    for parent in Path(__file__).resolve().parents:  # the toolkit root holds tools/pc/lazpy-py
        if (parent / "tools" / "pc" / "lazpy-py").is_file():
            return parent / "tools" / "pc" / "lazpy-py"
    return None


def lead_of(row: StateRow, root: Path | None, sha: str) -> tuple[int, tuple[tuple[Any, ...], ...]]:
    """The lead-in of a walk to ``row``'s moment: ``(frames, input rows)``. The frames are ``frame_at_save`` (N + k) from the state's own
    ``row.json`` for this build when there is one and it was made from this very row (its ``recipe_sha``), else the recipe's ``frames`` (N alone)."""
    saved = read_row(root / row.set / f"{row.name}-{sha[:12]}") if root is not None and sha else None
    if saved is not None and saved.get("recipe_sha") != recipe_sha(row):  # S-1: an older row's frame_at_save does not fit this row
        saved = None
    at_save = saved.get("frame_at_save") if isinstance(saved, dict) else None
    frames = at_save if isinstance(at_save, int) and not isinstance(at_save, bool) and at_save >= row.frames else row.frames
    return frames, tuple(row.inputs)


SeedSource = Mapping[str, bytes] | Callable[[str, Mapping[str, str]], Mapping[str, bytes]] | None


def batch_factory(
    *,
    app: Callable[[str], Path | None],
    workdir: Callable[[], Path],
    environ: Mapping[str, str] | None = None,
    seed_files: SeedSource = None,
    wrapper: Path | None = None,
    run_wrapper: WrapperRun = subprocess_wrapper,
    wall_s: float = DEFAULT_WALL_S,
    start: Callable[[str, Mapping[str, str]], str | None] | None = None,
    pinned: Callable[[], HasSha | None] | None = None,
    states: Callable[[], Path | None] | None = None,
    rows: Sequence[StateRow] | None = None,
) -> HarnessFactory:
    """The ``harness_factory`` of ``build_emu_tools``. ``app(recipe)`` names the test app's build for the emulator (None = none),
    ``workdir()`` the folder jobs get their own sub-folders in. ``seed_files`` is a map (or a function of recipe and args) of files put
    into the job's SD seed before the boot (F2 fills it). Raises ``EmulatorUnavailable``, never a library error.

    EMU-STATES: ``start(recipe, args)`` is the recipe's ``emu_start`` header (None: no start state), ``pinned()`` the pinned emulator build
    (its ``sha``), ``states()`` the states folder (None: none found), ``rows`` the ``states.toml`` rows (None: the shipped file). Without
    ``start`` nothing here changes. The ``emu_start`` argument is ``walk`` or nothing; anything else is ``EmulatorUnavailable`` with
    ``bad_argument``."""
    import os  # noqa: PLC0415

    env_in = os.environ if environ is None else environ

    def factory(host: str, recipe: str, args: Mapping[str, str]) -> Harness:
        build = app(recipe)
        if build is None or not Path(build).is_file():
            raise EmulatorUnavailable("no test app build is known for the emulator")
        plant = str(args.get("plant", "")).strip() == "1"
        if plant and host == HOST_MAC:  # S3: only the batch path holds the chord
            raise EmulatorUnavailable("plant=1 needs the PC batch runner: EMU_HOST=mac cannot hold the plant chord")
        try:
            seed = seed_files(recipe, args) if callable(seed_files) else dict(seed_files or {})
        except (ValueError, OSError) as exc:  # N8: a bad, oversize or unreadable script is a refusal here, not a late failure in kit.log
            reason = Reason.BAD_ARGUMENT if isinstance(exc, emu_seed.UnresolvedRecipe) else Reason.EMULATOR_UNAVAILABLE
            raise EmulatorUnavailable(f"the script for the emulator's SD seed is not usable: {_scrub(exc, 100)}", reason) from exc
        stamp = time.time_ns()
        folder = Path(workdir()) / f"job-{stamp}"
        chosen = None
        built = pinned() if pinned is not None else None
        root = states() if states is not None else None
        if start is not None:  # EMU-STATES: a named start state, or the walk to its moment
            try:
                chosen = pick(start(recipe, args), str(args.get("emu_start", "")).strip() or None, built, emu_seed.SEED_FLAG_PATH in seed, host, root,
                              dest=Path(workdir()) / f"st-{stamp}", rows=rows)
            except StatesError as exc:
                raise EmulatorUnavailable(str(exc), Reason.BAD_ARGUMENT) from exc
        lead_frames, lead_inputs, info = 0, (), None
        if chosen is not None and chosen.row is not None:
            if chosen.from_state:
                got = chosen.state
                assert got is not None  # noqa: S101 - from_state carries its state
                info = {"from": "state", "name": f"{got.set}/{got.name}", "app_sha12": got.app_sha12, "state_sha12": got.state_sha12, "made": got.made,
                        "frame_at_save": got.frame_at_save}
            else:  # a walk to the state's own moment: its recipe first, and its seed flag in the SD
                lead_frames, lead_inputs = lead_of(chosen.row, root, built.sha if built is not None else "")
                info = {"from": "walk", "why": chosen.why, "lead_frames": lead_frames}
                if chosen.row.seed_flag and emu_seed.SEED_FLAG_PATH not in seed:
                    seed = {**seed, emu_seed.SEED_FLAG_PATH: b"1\n"}
        if host == HOST_MAC:  # EMU_HOST=mac, by hand: libazahar-py in this process, step by step
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            seed_dir = folder / "seed"
            write_seed(seed_dir, seed)
            return LazpyHarness(Path(build), folder, sd_seed=seed_dir if seed else None, **({"lead_frames": lead_frames, "lead_inputs": lead_inputs, "start_info": info} if info is not None else {}),
                                **({"audio": True} if str(args.get("audio", "")).strip() == "1" else {}))
        picked = chosen.state if chosen is not None and chosen.from_state else None
        try:
            wrap = wrapper or find_wrapper(env_in)
            if wrap is None or not Path(wrap).is_file():
                raise EmulatorUnavailable("the toolkit's lazpy-py wrapper was not found")
            clean = clean_seed(seed)
            try:
                floor = lead_frames + emu_seed.run_frames(clean, PLANT_HOLD_FRAMES + SETTLE_FRAMES if plant else 0)
            except ValueError as exc:
                raise EmulatorUnavailable(f"the seeded script is not usable: {_scrub(exc, 100)}") from exc
        except EmulatorUnavailable:
            if picked is not None and picked.folder is not None:  # the copy pick made is nobody's now
                shutil.rmtree(picked.folder, ignore_errors=True)
            raise
        return BatchHarness(Path(build), folder, Path(wrap), plant, clean, {k: v for k, v in env_in.items() if isinstance(v, str)},
                            wall_s=wall_s, run_wrapper=run_wrapper, min_frames=floor, state=picked, lead_frames=lead_frames,
                            lead_inputs=tuple(tuple(r) for r in lead_inputs), start_info=info)

    return factory


# ---------------------------------------------------------------------------------------------------- the run
async def run_emulator_batch(
    plan: Plan,
    folder: Path,
    open_harness: Callable[[], Harness],
    *,
    run_id: str,
    build_id: str = "",
    max_run_s: float | None = None,
    before_close: Callable[[Harness | None], None] | None = None,
    prefetch: Sequence[tuple[int, int]] = (),
    audio: bool = False,
    time_left: Callable[[], float] | None = None,
    retry: Callable[[str], Harness] | None = None,
) -> EmuRun:
    """``run_emulator``'s two-pass twin for a ``BatchHarness`` (see the module doc). ``prefetch`` lists guest ranges the job reads at
    the end besides those pass 1 asked for (the ring and counters: their size depends on a value read first). ``before_close`` is
    called in BOTH passes (the first only finds what to read), so it must be safe to call twice. ``audio`` asks the job to keep the run's
    audio out: the replay harness hands it back through ``audio_clip()``.

    EMU-STATES (S1, S2): a job that ends ``StateRefused`` (exit 4) is run ONCE more as a walk when ``retry`` is given: ``retry(text)``
    returns a fresh ``BatchHarness`` that walks (``run_job`` deletes its own folder, so the first one cannot be reused), the plan is
    recorded again for its lead-in, and its ``start_info`` gains ``state_failed``. That happens only when ``time_left()`` covers a whole job
    (``deadline_s + STAGE_SLACK_S``); otherwise the launch step is REFUSED naming the state failure and "no time left for a walk"."""

    pending = NetRun() if any(item.step.do == "net_fixture" for item in plan.steps) else None

    async def record(opener: Callable[[], Harness]) -> tuple[BatchHarness | None, RecordingHarness | None]:
        seen: dict[str, Any] = {"config": None, "rec": None}

        def record_open() -> Harness:
            if seen["rec"] is not None:
                raise EmulatorUnavailable("a second launch is not supported by the batch runner")
            config = opener()
            if not isinstance(config, BatchHarness):
                raise EmulatorUnavailable("the batch runner was given a harness that is not a BatchHarness")
            seen["config"] = config
            seen["rec"] = RecordingHarness(plant=config.plant, audio=audio, lead_frames=config.lead_frames, lead_inputs=config.lead_inputs)
            return seen["rec"]

        scratch = Path(tempfile.mkdtemp(prefix="emu-pass1-"))
        try:
            await run_emulator(plan, scratch / "run", record_open, run_id=f"{run_id}-rec", build_id=build_id, max_run_s=max_run_s, before_close=before_close, audio=audio, net=pending)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        return seen["config"], seen["rec"]

    config, rec = await record(open_harness)
    first = config
    replay: ReplayHarness | None = None
    net, net_log = (None, b"") if pending is None else (NetRun(why="did not come back: the job did not run"), b"")
    why = ""
    unproven_start: dict[str, Any] | None = None  # S11: how the job began, kept for the reply when no run was proven (the launch step never ran)
    if config is not None and rec is not None:
        try:
            try:
                found = net_of(plan)
                if found is not None:
                    config.net_plan, config.net_address = found
                job = await anyio.to_thread.run_sync(config.run_job, rec.timeline(prefetch, config.min_frames))
            except StateRefused as refused:
                text = str(refused)
                left = time_left() if time_left is not None else None
                if retry is None:
                    raise
                if left is not None and left < config.deadline_s + STAGE_SLACK_S:
                    raise EmulatorUnavailable(f"{text}; no time left for a walk") from refused
                config.close()
                walker = await anyio.to_thread.run_sync(retry, text)  # a fresh harness: this one's folder is gone with its job
                config, rec = await record(lambda: walker)
                if config is None or rec is None:
                    raise EmulatorUnavailable(f"{text}; the walk could not start") from refused
                config.start_info = {**(config.start_info or {"from": "walk", "lead_frames": config.lead_frames}), "why": f"state refused: {text}", "state_failed": text}
                job = await anyio.to_thread.run_sync(config.run_job, rec.timeline(prefetch, config.min_frames))
            timeline = rec.timeline(prefetch, config.min_frames)
            if job.net is not None:
                net, net_log = job.net, job.net_log
            whole = job.stopped_by == "frames" and job.frames == timeline.frames  # B1: the library's own finish value, and every frame
            replay = ReplayHarness(rec.calls, rec.shot_frames, job.shots, job.reads, call_end=rec.call_end,
                                   reached=None if whole else min(job.frames, timeline.frames), stop=job.stopped_by, audio=job.audio, audio_error=job.audio_error or timeline.audio_off, initial=rec.initial,
                                   start_info=config.start_info)
        except (EmulatorUnavailable, HarnessError) as exc:
            why = str(exc)
            if config.start_info:  # launch REFUSED, run UNPROVEN, tool OK (the review's ruling): the reply still says what the start was
                unproven_start = {**config.start_info, **({"state_failed": why} if config.start_info.get("from") == "state" else {})}
        except OSError as exc:
            why = f"the job could not be set up: {type(exc).__name__}"
        finally:
            for left_over in {id(c): c for c in (first, config) if c is not None}.values():
                left_over.close()  # a state copy no job used is nobody's
    elif config is None:
        why = "the app was never launched"

    def replay_open() -> Harness:
        if replay is None:
            raise EmulatorUnavailable(why or "the emulator job did not run")
        return replay

    done = await run_emulator(plan, folder, replay_open, run_id=run_id, build_id=build_id, max_run_s=max_run_s, before_close=before_close, audio=audio, net=net)
    if net_log:
        write_evidence(folder / NET_LOG_NAME, net_log)
    if config is not None:
        done = dataclasses.replace(done, host=config.ran_host)
    if done.start is None and unproven_start is not None:
        done = dataclasses.replace(done, start=unproven_start)
    # A missed network check stops the replay early, as it should: the calls after it are not a difference between the two passes.
    if replay is not None and replay.leftover and not any(r.reason is Reason.NET_CHECK_FAILED for r in done.records):
        return dataclasses.replace(done, verdict="FAIL", reason=f"internal: the replay made {replay.leftover} fewer call(s) than the recording")
    return done


__all__ = [
    "BOOT_SCRIPT", "BatchHarness", "JobResult", "PLANT_CHORD", "PLANT_HOLD_FRAMES", "RecordingHarness", "ReplayHarness", "StateRefused", "Timeline",
    "batch_factory", "find_wrapper", "lead_of", "clean_seed", "parse_job", "run_emulator_batch", "subprocess_wrapper", "write_seed",
]
