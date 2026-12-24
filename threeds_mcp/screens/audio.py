"""``n3ds_audio_capture``: record the Mac's audio input through ``ffmpeg`` and measure it (KIT-PLAN section 2.K14).

The same subprocess rule and runner injection as ``screens/camera.py``: ``ffmpeg`` with ``avfoundation``, ``stdin=DEVNULL``,
``stdout=PIPE``; tests inject ``runner`` and never start ffmpeg or open an input. The clip stays in the run folder (R7);
a reply carries numbers only. The analysis is standard library only: peak and RMS in dBFS, a loudness figure per 100 ms,
the strongest frequency (zero crossings, refined by Goertzel), clicks (a sample-to-sample step) and gaps (runs of near
silence inside a tone). The capture takes the Mac's ``audio.lock`` and one stream slot (MULTI-CONSOLE section 2.4).
"""

from __future__ import annotations

import array
import contextlib
import datetime as dt
import fcntl
import json
import math
import os
import re
import subprocess
import sys
import time
import wave
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

import anyio

from threeds_mcp.appprobe.sound import (
    KEEP_WINDOW,
    POLL_S,
    ChunkError,
    Clip,
    SoundLinkError,
    StartAnswer,
    pull_chunks,
    stitch,
    write_clip,
)
from threeds_mcp.appprobe.transport_files import ProbeFailed
from threeds_mcp.config import state_dir
from threeds_mcp.gdb.rawbytes import check_no_raw_bytes
from threeds_mcp.run.evidence import EvidenceRefused, evidence_path
from threeds_mcp.screens.consent import POLICY_REASONS, ROOM_MIC_FLAG, clear_flag, flag_yes, installed_policy, policy_refusal
from threeds_mcp.server.answers import under_keeper
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.fixlines import STIMULUS_BUSY_PREFIX
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Failed, Reason, Refused, ToolResult, Unknown, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.unattended.policy import Policy

MIN_SECONDS = 1.0
MAX_SECONDS = 30.0  # the room microphone's cap
MAX_CABLE_SECONDS = 300.0  # the cable input's cap (K13b: a drift clip needs 120 s or more; about 9.6 MB at 16 kHz mono)
SAMPLE_RATE = 16000  # mono, 16-bit: enough for tone, level, click and gap checks, and cheap to read in pure Python
ENV_AUDIO_DEVICE = "THREEDS_MCP_AUDIO_DEVICE"
BUDGET_FOLDER = "budget"
AUDIO_LOCK = "audio.lock"
STREAM_LOCKS = ("stream-1.lock", "stream-2.lock")
STIMULI_LOCK = "stimuli.lock"  # one picture or sound at a time on the Mac (K15)
LIST_TIMEOUT_S = 8.0
CAPTURE_SLACK_S = 10.0
ANALYSIS_PER_CAPTURE_S = 0.1  # S3: the analysis of a cable clip grows with it (300 s took 11.5 s at load 20); the budget adds this per second
LINK = "link"  # the third input (mcp-336): the app's own sound tap, pulled over the link
SOUND_MODES = ("mono", "stereo", "full")
SOUND_CHUNK_S = {"mono": 2.0, "stereo": 1.0, "full": 0.5}  # one chunk's length in seconds (plan 3.1)
SOUND_START_BUDGET_S = 10.0  # the sound request's own budget when the source does not price it
SOUND_END_SLACK_S = 10.0
SOUND_EDGE_MS = 2.0  # a click this close to a removed span's edge is not counted; a gap this close is "touching"
COVERAGE_PARTIAL = 0.90
NO_DRY = 0xFFFFFFFF  # a chunk's "ran dry" field when the helper could not read it
ROOM_SOUND = "room sound"
FULL_SCALE = 32768.0
FLOOR_DB = -120.0
WINDOW_MS = 100
CLICK_STEP = 0.35 * FULL_SCALE  # a residual above 35 percent of full scale (against the sine's expected next sample, or
# against the previous sample when the clip has no steady tone: a clean tone's own step can pass it at 16 kHz)
RAIL = (32767, -32768)  # a sample here is clipped
CLICK_REL = 0.35  # with a steady tone a click is a residual above this fraction of the tone's amplitude
CLICK_MIN = 0.02  # ... and at least this fraction of full scale
REFINE_STEPS = 50  # the second Goertzel pass: this many steps each way of REFINE_STEP of the first estimate
REFINE_STEP = 0.0002
CLICK_SPREAD = 10.0  # with a steady tone a click is also above this many times the median absolute residual (noise)
RAIL_PASSED = 0.98  # the sine recurrence must predict at least this fraction of full scale for a rail run to be clipping
MIN_TONE_SHARE = 0.2  # the Goertzel peak must hold this share of the chunk's energy (a pure tone holds 0.5)
CLICK_MERGE_MS = 5.0
LOUD = 0.02 * FULL_SCALE  # a sample above this is "in the tone"
QUIET = 0.003 * FULL_SCALE  # a sample at or below this is "near silence"
GAP_MIN_MS = 5.0
SILENCE_PEAK_DB = -60.0
MAX_TEXT_WINDOWS = 50
MAX_LISTED_GAPS = 10
GOERTZEL_SPAN = 5  # candidates at the estimate plus and minus 1 percent steps, up to this many each way


class AudioError(RuntimeError):
    """The clip could not be taken or read; the text says why."""


@dataclass(frozen=True)
class AudioRun:
    """What the runner returns: the exit code and what ffmpeg wrote to stderr."""

    returncode: int
    stderr: str = ""


Runner = Callable[[list[str], float], AudioRun]
DryReader = Callable[[GateSession], Awaitable[int | None]]


def run_ffmpeg(command: list[str], timeout_s: float) -> AudioRun:
    """Run ``command`` under the subprocess rule; a timeout is reported as exit code -1."""
    try:
        done = subprocess.run(  # noqa: S603 - a fixed ffmpeg argv, no shell
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout_s, check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return AudioRun(-1, f"ffmpeg timed out after {timeout_s:g} s")
    except OSError as exc:
        raise AudioError(f"ffmpeg could not be started: {exc.strerror or type(exc).__name__}") from exc
    return AudioRun(done.returncode, done.stderr.decode("utf-8", "replace")[-4000:])


# ---- the input device ------------------------------------------------------------------------------------------------
def list_command() -> list[str]:
    """The argv that makes ffmpeg print the avfoundation devices (it exits non-zero after printing them; that is normal)."""
    return ["ffmpeg", "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""]


_LINE = re.compile(r"\[[^\]]*\]\s*\[(\d+)\]\s(.*)$")
_HEADER = "AVFoundation audio devices"
_ROOM = re.compile(r"\b(microphone|mic|iphone|ipad|airpods|display|camera|webcam|headset|built-in|macbook|imac|internal)\b", re.I)
_BUILT_IN = re.compile(r"\b(built-in|macbook|imac|internal)\b", re.I)
_VIRTUAL = re.compile(r"blackhole|soundflower|loopback|zoom|teams|aggregate|multi-output", re.I)


def parse_audio_devices(stderr: str) -> list[tuple[int, str]]:
    """The ``(index, name)`` pairs in the "audio devices" part of ffmpeg's avfoundation listing (a left-anchored match, so a
    name holding brackets keeps its own index)."""
    devices: list[tuple[int, str]] = []
    in_audio = False
    for line in stderr.splitlines():
        if _HEADER in line:
            in_audio = True
            continue
        if "AVFoundation video devices" in line:
            in_audio = False
            continue
        match = _LINE.match(line.strip()) if in_audio else None
        if match:
            devices.append((int(match.group(1)), match.group(2).strip()))
    return devices


def is_room_mic(name: str) -> bool:
    """True for a microphone that hears a room: the Mac's own, a phone's, a display's, a camera's, a headset's."""
    return bool(_ROOM.search(name))


def unsafe_name(name: str, devices: Sequence[tuple[int, str]]) -> str:
    """Why ffmpeg's avfoundation would not open exactly the device ``name`` (it cuts the text at a ``:``, reads a leading number
    as an index, opens the default input for ``default`` and nothing for ``none``, and takes the first device whose name
    STARTS with the text); empty when the name opens that device."""
    text = name.lstrip()
    if ":" in name:
        return "its name holds a colon, which ffmpeg cuts the name at"
    if text[:1] in "+-" or text[:1].isdigit():
        return "its name starts with a sign or a digit, which ffmpeg reads as an index"
    if text.casefold().startswith(("default", "none")):
        return 'its name starts with "default" or "none", which ffmpeg treats as a keyword'
    if any(other != name and other.startswith(name) for _i, other in devices):
        return "its name is the start of another input's name, and ffmpeg takes the first that starts with it"
    return ""


def pick_device(devices: Sequence[tuple[int, str]], want: str, override: str | None = None) -> tuple[tuple[int, str] | None, str]:
    """``(device, why)``: the device for ``want``, or None and the reason.

    "room" takes the Mac's own microphone. "cable" takes only the device ``THREEDS_MCP_AUDIO_DEVICE`` names (exact, any case):
    no name list can tell a cable from a headset, a USB microphone or an aggregate device, so there is no fallback. A name
    that classes as a room microphone or a virtual input, or that ffmpeg would not open exactly, is refused."""
    if want == "room":
        found = next((d for d in devices if _BUILT_IN.search(d[1])), None)
        if found is None:
            return None, "ffmpeg lists no built-in microphone"
    else:
        wanted = (override or "").strip()
        if not wanted:
            return None, f"set {ENV_AUDIO_DEVICE} to the cable input's name ({len(devices)} audio inputs listed)"
        named = [d for d in devices if d[1].casefold() == wanted.casefold() and not is_room_mic(d[1]) and not _VIRTUAL.search(d[1])]
        if len(named) != 1:
            return None, f"{ENV_AUDIO_DEVICE} names no usable cable input ({len(devices)} audio inputs listed)"
        found = named[0]
    problem = unsafe_name(found[1], devices)
    return (None, f"the chosen input cannot be opened by name: {problem}") if problem else (found, "")


def capture_command(name: str, seconds: float, out: Path) -> list[str]:
    """The argv that records ``seconds`` of the avfoundation audio input called ``name`` (not its index, which shifts when a
    device joins) as a 16 kHz mono 16-bit WAV."""
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "avfoundation", "-i", f":{name}", "-t", f"{seconds:g}",
            "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", "-y", str(out)]  # fmt: skip


# ---- the room microphone yes -----------------------------------------------------------------------------------------
def room_mic_yes(directory: Path | None = None, run_name: str | None = None) -> bool:
    """True while the flag file the guard's confirm writes names the open run (its folder's base name): a flag left from
    another run, or with no run open, is no yes."""
    return flag_yes(directory, ROOM_MIC_FLAG, run_name)


def clear_room_mic_yes(directory: Path | None = None) -> bool:
    """Remove the flag file (the run's end); True when it was there."""
    return clear_flag(directory, ROOM_MIC_FLAG)


# ---- the Mac-wide budget locks ---------------------------------------------------------------------------------------
@dataclass
class _Held:
    fd: int
    name: str


def _holder_text(path: Path) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
        who = f"pid {int(data['pid'])}, tool {str(data['tool'])[:40]}, console {str(data['console'])[:20]}"
        return f"{who}, for {max(0, int(time.time() - float(data['since'])))} s"
    except (OSError, ValueError, KeyError, TypeError):
        return "another process"


def _try_lock(folder: Path, name: str, record: dict[str, Any]) -> _Held | str:
    """Take the lock file ``name`` without waiting; return the hold, or the holder's description."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return _holder_text(path)
    try:
        os.ftruncate(fd, 0)
        os.pwrite(fd, json.dumps(record).encode("utf-8"), 0)
    except OSError:
        os.close(fd)  # closing drops the flock too
        raise
    return _Held(fd, name)


def _release(held: _Held) -> None:
    with contextlib.suppress(OSError):
        os.ftruncate(held.fd, 0)
        fcntl.flock(held.fd, fcntl.LOCK_UN)
    os.close(held.fd)


_SAFE_ID = re.compile(r"[^A-Za-z0-9_-]")


def sound_lock_name(console_id: str) -> str:
    """The per-console lock of a link sound capture (``sound-<console_id>.lock``; an id with odd characters is made safe)."""
    return f"sound-{_SAFE_ID.sub('_', console_id)[:40] or 'n1'}.lock"


@contextlib.contextmanager
def capture_locks(directory: Path, console_id: str = "n1", *, link: bool = False) -> Iterator[None]:
    """Hold ``audio.lock`` and one stream slot for the capture; raise ``Refused`` ``audio_busy`` or ``stream_busy``. With ``link`` the
    Mac's ``audio.lock`` is not taken (the link capture reads no Mac input): the per-console ``sound-<console_id>.lock`` is, so a
    second link capture of the same console is ``audio_busy`` and a cable capture beside it is not (SOUND-WIFI-PLAN 4.2)."""
    folder = directory / BUDGET_FOLDER
    record = {"pid": os.getpid(), "console": console_id, "tool": "n3ds_audio_capture", "since": time.time()}
    audio = _try_lock(folder, sound_lock_name(console_id) if link else AUDIO_LOCK, record)
    if isinstance(audio, str):
        what = f"another link sound capture of this console is running ({audio})" if link else f"another capture holds the Mac's audio input ({audio})"
        raise Refused(Reason.AUDIO_BUSY, what)
    held = [audio]
    try:
        slot: _Held | str = "none"
        for name in STREAM_LOCKS:
            slot = _try_lock(folder, name, record)
            if not isinstance(slot, str):
                held.append(slot)
                break
        if isinstance(slot, str):
            raise Refused(Reason.STREAM_BUSY, "both of the Mac's stream slots are in use; stop a stream, then ask again")
        yield
    finally:
        for lock in reversed(held):
            _release(lock)


@contextlib.contextmanager
def stimulus_lock(directory: Path, tool: str, console_id: str = "n1") -> Iterator[None]:
    """Hold ``stimuli.lock`` for one picture or sound; raise ``Refused`` ``audio_busy`` (naming the holder) when another holds it."""
    record = {"pid": os.getpid(), "console": console_id, "tool": tool, "since": time.time()}
    held = _try_lock(directory / BUDGET_FOLDER, STIMULI_LOCK, record)
    if isinstance(held, str):
        raise Refused(Reason.AUDIO_BUSY, f"{STIMULUS_BUSY_PREFIX} the Mac's screen and speakers ({held})")
    try:
        yield
    finally:
        _release(held)


# ---- the analysis ----------------------------------------------------------------------------------------------------
def db(value: float) -> float:
    """``value`` (a fraction of full scale, 0 to 1) in dBFS, floored at -120."""
    return FLOOR_DB if value <= 1e-6 else max(FLOOR_DB, 20.0 * math.log10(value))


def goertzel_power(samples: Sequence[int], rate: int, freq: float) -> float:
    """The power of ``freq`` in ``samples`` (the Goertzel recurrence)."""
    coeff = 2.0 * math.cos(2.0 * math.pi * freq / rate)
    s1 = s2 = 0.0
    for x in samples:
        s1, s2 = x + coeff * s1 - s2, s1
    return s1 * s1 + s2 * s2 - coeff * s1 * s2


class AudioRateError(AudioError):
    """The clip's sample rate is not the one the reader was asked for (the cable's reader refuses a link clip's rate and the reverse)."""


@dataclass(frozen=True)
class Analysis:
    """What the clip measured (numbers only)."""

    seconds: float
    rate: int
    peak_db: float
    rms_db: float
    loudness_db: tuple[int, ...]  # one figure per 100 ms, whole dBFS
    silent: bool
    frequency_hz: float | None
    clicks: int
    clipped: int = 0  # samples at the rails
    zero: bool = False  # every sample exactly 0 (what macOS gives when the microphone permission is denied)
    click_ms: tuple[int, ...] = field(default_factory=tuple)
    gaps: tuple[tuple[int, int], ...] = field(default_factory=tuple)  # (start ms, length ms)


def _gaps(samples: Sequence[int], rate: int, first: int, last: int) -> list[tuple[int, int]]:
    """Runs of near silence of at least ``GAP_MIN_MS`` between sample ``first`` and ``last`` (both loud)."""
    minimum = max(1, int(rate * GAP_MIN_MS / 1000))
    found: list[tuple[int, int]] = []
    run_start = -1
    for i in range(first, last + 1):
        if abs(samples[i]) <= QUIET:
            if run_start < 0:
                run_start = i
        elif run_start >= 0:
            if i - run_start >= minimum:
                found.append((run_start, i - run_start))
            run_start = -1
    return found


def _frequency(samples: Sequence[int], rate: int, first: int, last: int, gaps: Sequence[tuple[int, int]]) -> float | None:
    """The strongest frequency in the tone: rising zero crossings outside the gaps, then Goertzel around that estimate."""
    inside = bytearray(b"\x01" * (last - first + 1))
    for start, length in gaps:
        for i in range(start - first, min(start - first + length, len(inside))):
            inside[i] = 0
    crossings = counted = 0
    for k in range(1, len(inside)):
        if inside[k] and inside[k - 1]:
            counted += 1
            if samples[first + k - 1] < 0 <= samples[first + k]:
                crossings += 1
    if crossings < 2 or counted == 0:
        return None
    estimate = crossings / (counted / rate)
    run_end = first
    while run_end <= last and inside[run_end - first]:  # the first unbroken stretch of tone, at most half a second
        run_end += 1
    chunk = samples[first : min(run_end, first + rate // 2)]
    if len(chunk) < rate // 50:
        return round(estimate, 1)
    best = max((estimate * (1 + k * 0.01) for k in range(-GOERTZEL_SPAN, GOERTZEL_SPAN + 1)),
               key=lambda f: goertzel_power(chunk, rate, f))
    best = max((best * (1 + k * REFINE_STEP) for k in range(-REFINE_STEPS, REFINE_STEPS + 1)),
               key=lambda f: goertzel_power(chunk, rate, f))  # the first grid can be off by more than half a bin
    energy = sum(v * v for v in chunk)
    if energy <= 0 or goertzel_power(chunk, rate, best) < MIN_TONE_SHARE * len(chunk) * energy:
        return None  # noise: the zero crossings are not a tone
    return round(best, 1)


def _rail_mask(x: Sequence[float], raw: Sequence[int], c: float | None) -> bytearray:
    """1 for each sample inside a run of two or more samples on ONE rail that a steady tone explains: the sine recurrence
    (``c * x[i-1] - x[i-2]``, ``c`` from the tone) from the two samples before the run, and backwards from the two after
    it, predicts that rail passed (its sign, at least ``RAIL_PASSED`` of full scale). That is a clipped loud tone, which the
    clipping count reports. A lone rail sample, a run the tone does not predict (a spike, a drop to the other rail, a burst
    of digital garbage) and every run without a tone stay visible to the click check."""
    mask = bytearray(len(raw))
    if c is None:
        return mask
    i, n = 0, len(raw)
    reach = RAIL_PASSED * FULL_SCALE
    while i < n:
        if raw[i] not in RAIL:
            i += 1
            continue
        j = i
        while j < n and raw[j] == raw[i]:
            j += 1
        sign = 1 if raw[i] > 0 else -1
        before = i < 2 or sign * (c * x[i - 1] - x[i - 2]) >= reach
        after = j + 2 > n or sign * (c * x[j] - x[j + 1]) >= reach
        if j - i >= 2 and before and after:
            mask[i:j] = b"\x01" * (j - i)
        i = j
    return mask


def _clicks(x: Sequence[float], raw: Sequence[int], rate: int, freq: float | None,
            edges: tuple[int, int] | None = None, gaps: Sequence[tuple[int, int]] = ()) -> list[int]:
    """Indexes of clicks: with a steady tone the residual of the sine recurrence (against its expected next sample), else the
    step from the previous sample. A run of steps closer than ``CLICK_MERGE_MS`` is one click (merged against the last step
    seen). With a tone the threshold follows its level and the residual's own spread (noise); the tone's own start and end
    (``edges``, the first and last loud sample) and the edges of each gap in it (``gaps``) are not counted, one merge window
    each; clipped runs are left to the clipping count."""
    merge = max(1, int(rate * CLICK_MERGE_MS / 1000))
    c = 2.0 * math.cos(2.0 * math.pi * freq / rate) if freq else None
    masked = _rail_mask(x, raw, c)
    skip = bytearray(len(x))
    if c is not None:
        if edges is not None:
            skip[: edges[0] + merge + 1] = b"\x01" * min(len(x), edges[0] + merge + 1)
            skip[max(0, edges[1] - merge) :] = b"\x01" * (len(x) - max(0, edges[1] - merge))
        for start, length in gaps:
            for edge in (start, start + length):
                lo, hi = max(0, edge - merge), min(len(x), edge + merge + 1)
                skip[lo:hi] = b"\x01" * (hi - lo)
    steps: list[tuple[int, float]] = []
    for i in range(2 if c is not None else 1, len(x)):
        if masked[i] or masked[i - 1] or (c is not None and masked[i - 2]) or skip[i]:
            continue
        steps.append((i, abs(x[i] - c * x[i - 1] + x[i - 2]) if c is not None else abs(x[i] - x[i - 1])))
    threshold = CLICK_STEP
    if c is not None:
        loud = [v * v for v in x if abs(v) > LOUD]
        amp = math.sqrt(2.0 * sum(loud) / len(loud)) if loud else 0.0
        threshold = max(CLICK_REL * amp, CLICK_MIN * FULL_SCALE)
        if steps:
            spread = sorted(step for _, step in steps)[len(steps) // 2]
            threshold = max(threshold, CLICK_SPREAD * spread)
    found: list[int] = []
    last = -10**9
    for i, step in steps:
        if step > threshold:
            if i - last > merge:
                found.append(i)
            last = i
    return found


def analyse(samples: Sequence[int], rate: int) -> Analysis:
    """Measure ``samples`` (signed 16-bit mono at ``rate``)."""
    if not samples or rate <= 0:
        raise AudioError("the clip holds no samples")
    seconds = len(samples) / rate
    peak = max(max(samples), -min(samples)) / FULL_SCALE
    rms = math.sqrt(sum(x * x for x in samples) / len(samples)) / FULL_SCALE
    window = max(1, rate * WINDOW_MS // 1000)
    loudness = tuple(
        round(db(math.sqrt(sum(x * x for x in samples[i : i + window]) / len(samples[i : i + window])) / FULL_SCALE))
        for i in range(0, len(samples), window)
    )
    clipped = sum(1 for x in samples if x in RAIL)
    zero = not any(samples)
    mean = sum(samples) / len(samples)  # N6: zero crossings, gaps and clicks are judged around the clip's own centre
    x = [v - mean for v in samples]
    loud = [i for i, v in enumerate(x) if abs(v) > LOUD]
    silent = db(peak) < SILENCE_PEAK_DB or not loud
    if silent:
        found = _clicks(x, samples, rate, None)
        return Analysis(seconds, rate, db(peak), db(rms), loudness, True, None, len(found), clipped, zero,
                        tuple(round(i * 1000 / rate) for i in found))
    first, last = loud[0], loud[-1]
    gaps = _gaps(x, rate, first, last)
    freq = _frequency(x, rate, first, last, gaps)
    found = _clicks(x, samples, rate, freq, (first, last), gaps)
    listed = tuple((round(s * 1000 / rate), round(n * 1000 / rate)) for s, n in gaps)
    return Analysis(seconds, rate, db(peak), db(rms), loudness, False, freq, len(found), clipped, zero,
                    tuple(round(i * 1000 / rate) for i in found), listed)


def max_seconds(input_name: object) -> float:
    """The longest capture for ``input_name``: ``MAX_CABLE_SECONDS`` for "cable" and "link", ``MAX_SECONDS`` for anything else."""
    return MAX_CABLE_SECONDS if input_name in ("cable", LINK) else MAX_SECONDS


def read_wav(path: Path, longest: float = MAX_SECONDS, *, header: bool = False) -> tuple[list[int], int]:
    """The samples and rate of a 16-bit mono WAV of at most about ``longest`` seconds; raise ``AudioError`` for anything else.
    With ``header`` (a link clip, mcp-336) the rate (16,364 or 32,728 Hz) and the channels (1 or 2) are the file's own: a stereo
    clip is returned as the mono mix ``(L + R) // 2`` and the size guard counts the file's own rate and channels."""
    try:
        with wave.open(str(path), "rb") as handle:
            channels, rate = handle.getnchannels(), handle.getframerate()
            if rate not in ((16364, 32728) if header else (SAMPLE_RATE,)):  # first: a stereo link clip is a rate refusal of the cable's reader
                raise AudioRateError("the clip is not at the rate that was asked for")
            if handle.getsampwidth() != 2 or channels not in ((1, 2) if header else (1,)):
                raise AudioError("the clip is not 16-bit mono")
            if handle.getnframes() > (longest + 1) * rate or path.stat().st_size > (longest + 1) * rate * channels * 2 + 4096:
                raise AudioError("the clip is larger than a capture of the longest length can be")
            raw = handle.readframes(handle.getnframes())
    except (wave.Error, EOFError, OSError) as exc:
        raise AudioError(f"the clip is not a readable WAV ({type(exc).__name__})") from exc
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) // (2 * channels) * 2 * channels])
    if sys.byteorder == "big":
        samples.byteswap()
    return (mono_mix(samples, channels) if channels == 2 else samples.tolist()), rate


def mono_mix(samples: Sequence[int], channels: int) -> list[int]:
    """``samples`` (interleaved) as one channel: for two channels ``(L + R) // 2``."""
    if channels == 1:
        return list(samples)
    return [(samples[i] + samples[i + 1]) // 2 for i in range(0, len(samples) - 1, 2)]


def _text_loudness(values: Sequence[int]) -> str:
    """At most ``MAX_TEXT_WINDOWS`` figures (the loudest of each group), joined by ";" (a space-joined list of two-digit
    numbers would read as a hex run to ``check_no_raw_bytes``)."""
    step = max(1, math.ceil(len(values) / MAX_TEXT_WINDOWS))
    return ";".join(str(max(values[i : i + step])) for i in range(0, len(values), step))


def describe(a: Analysis, *, room: bool) -> str:
    """The reply text for ``a``: numbers only."""
    parts = [f"{a.seconds:.1f} s at {a.rate} Hz", f"peak {a.peak_db:.1f} dBFS", f"RMS {a.rms_db:.1f} dBFS"]
    if a.zero:
        parts.append("every sample is exactly 0: check the Mac's microphone permission for the server's terminal")
    elif a.silent:
        parts.append("silence (no tone found)")
    else:
        parts.append(f"strongest frequency {a.frequency_hz:g} Hz" if a.frequency_hz is not None else "no steady frequency")
    if a.clipped:
        parts.append(f"clipping: {a.clipped} sample(s) at full scale")
    parts.append(f"{a.clicks} click(s)" + (f" at ms {';'.join(map(str, a.click_ms[:MAX_LISTED_GAPS]))}" if a.clicks else ""))
    if not a.silent:
        parts.append(f"{len(a.gaps)} gap(s)" + (
            " at ms " + ";".join(f"{s}+{n}" for s, n in a.gaps[:MAX_LISTED_GAPS]) if a.gaps else ""))
    text = ", ".join(parts) + f"; loudness per 100 ms (dBFS): {_text_loudness(a.loudness_db)}"
    return f"{ROOM_SOUND}: {text}" if room else text


def dry_note(before: int | None, after: int | None, gaps: int) -> str:
    """The ndsp "ran dry" counter beside the gaps (K9a); empty when the counter was not read."""
    if before is None or after is None:
        return "ndsp ran-dry counter not read (needs a helper v2 build running)"
    if after < before:
        return "ndsp ran-dry counter went down (the app restarted); not comparable"
    dry = after - before
    return (f"ndsp ran-dry counter {before} to {after} (+{dry}) across the capture, a sound that ends inside it adds 1; "
            f"gaps heard {gaps}")


# ---- the link input (mcp-336, SOUND-WIFI-PLAN 4.1 and 4.2) -------------------------------------------------------------
@dataclass(frozen=True)
class SoundStart:
    """What a sound request returned: the app's 28-byte answer and the session and seq that name the chunk files."""

    answer: StartAnswer
    session: int
    seq: int
    app: str = ""


class SoundSource(Protocol):
    """What the link input needs of the console side (the wiring builds one over the probe service and the link; tests inject a fake).

    No method may take the stock vFile road: a link that is down is ``link_up() -> False`` or a :class:`SoundLinkError` (M2)."""

    def resolve_app(self, requested: str) -> str: ...
    def start_budget_s(self) -> float: ...
    async def link_up(self) -> bool: ...
    async def debugger_on(self) -> bool: ...
    async def start(self, session: GateSession, app: str, seconds: int, mode: str) -> SoundStart: ...
    async def stop(self, session: GateSession, app: str) -> None: ...
    async def snd_counters(self, session: GateSession, app: str) -> tuple[int | None, int | None] | None: ...  # (snd_chunks_dropped, snd_seq_next), None when unreadable; optional (R1, R2)
    async def exists(self, start: SoundStart, name: str) -> bool: ...
    async def get(self, start: SoundStart, name: str) -> bytes: ...
    def close(self) -> None: ...


def _inside(gap: tuple[float, float], span: tuple[float, float]) -> bool:
    return span[0] - SOUND_EDGE_MS <= gap[0] and gap[1] <= span[1] + SOUND_EDGE_MS


def _touches(gap: tuple[float, float], span: tuple[float, float]) -> bool:
    return gap[0] <= span[1] + SOUND_EDGE_MS and span[0] - SOUND_EDGE_MS <= gap[1]


def mask_gaps(a: Analysis, clip: Clip) -> tuple[Analysis, int]:
    """M4: the audio gaps of ``a`` with the capture holes taken out, and how many gaps only touch one.

    A gap wholly inside a ``link_gaps``, ``sd_drops``, ``stopped``, ``suspended`` or ``exited`` span is a hole of the capture, not app sound, and
    is removed; a gap that only touches one is "inconclusive" and is counted apart (not in the gaps). ``tap_gaps`` (a ring
    overrun) never remove or touch-mask a gap: the starve a K14 check looks for stays counted. A click within 2 ms of a removed
    span's edge is not counted."""
    spans = [(row["start_ms"], row["end_ms"]) for name in ("link_gaps", "sd_drops", "stopped", "suspended", "exited") for row in getattr(clip, name)]
    kept: list[tuple[int, int]] = []
    inconclusive = 0
    removed_edges: list[float] = []
    for start, length in a.gaps:
        gap = (float(start), float(start + length))
        inside = next((sp for sp in spans if _inside(gap, sp)), None)
        if inside is not None:
            removed_edges.extend(inside)
        elif any(_touches(gap, sp) for sp in spans):
            inconclusive += 1
        else:
            kept.append((start, length))
    clicks = tuple(ms for ms in a.click_ms if not any(abs(ms - edge) <= SOUND_EDGE_MS for edge in removed_edges))
    return replace(a, gaps=tuple(kept), clicks=len(clicks), click_ms=clicks, zero=False), inconclusive


def _span_ms(rows: Sequence[dict[str, Any]]) -> float:
    return round(sum(r["end_ms"] - r["start_ms"] for r in rows), 1)


def _span_list(rows: Sequence[dict[str, Any]], *, cause: bool = False) -> str:
    return ";".join(f"{r['start_ms']:g}+{round(r['end_ms'] - r['start_ms'], 1):g}" + (f":{r.get('cause', 'lost')}" if cause else "")
                    for r in rows[:MAX_LISTED_GAPS])


def link_coverage(clip: Clip) -> float:
    """Received milliseconds over requested: a link gap, an SD drop, a ring overrun or the time after the app exited is missing; stopped and suspended spans count as received."""
    total = clip.frames * 1000.0 / clip.rate
    missing = _span_ms(clip.link_gaps) + _span_ms(clip.sd_drops) + _span_ms(clip.tap_gaps) + _span_ms(clip.exited)
    return 1.0 if total <= 0 else round(max(0.0, 1.0 - min(missing, total) / total), 3)


HALF_BAND_RATE = 16364  # the rate the helper's half-band filter makes in mono mode (and stereo: both halve the DSP's 32,728 Hz)


def link_budget_s(seconds: float, mode: str, start_s: float = SOUND_START_BUDGET_S) -> float:
    """Seconds, the request's own budget, one chunk length, the end slack and the analysis allowance: 352 s for 300 s of mono."""
    return seconds + start_s + SOUND_CHUNK_S.get(mode, 2.0) + SOUND_END_SLACK_S + seconds * ANALYSIS_PER_CAPTURE_S


# ---- the tool --------------------------------------------------------------------------------------------------------
def _stamp(now: float) -> str:
    moment = dt.datetime.fromtimestamp(now, dt.UTC)
    return moment.strftime("%Y%m%dT%H%M%S") + f"{moment.microsecond // 1000:03d}"


def audio_budget(args: Any, link_start_s: float = SOUND_START_BUDGET_S) -> ToolBudget:
    """Capture length plus the device listing and the analysis; no input is sent to the console (lease 0). The length is
    clamped at the input's own cap (300 s for the cable and the link, 30 s for the room). The cable's analysis is a long one, so it
    gets ``ANALYSIS_PER_CAPTURE_S`` more per second (S3): a 300 s capture gets 358 s, a 30 s room capture 58 s. The link input has
    no device listing: its budget is :func:`link_budget_s` (352 s for 300 s of mono)."""
    raw = args.get("seconds", 5.0)
    seconds = float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else 5.0
    input_name = args.get("input", "cable")
    length = min(max(seconds, MIN_SECONDS), max_seconds(input_name))
    if input_name == LINK:
        mode = args.get("mode", "mono")
        return ToolBudget(link_budget_s(float(math.ceil(length)), mode if mode in SOUND_MODES else "mono", link_start_s), 0.0)
    allowance = length * ANALYSIS_PER_CAPTURE_S if input_name == "cable" else 0.0
    return ToolBudget(length + LIST_TIMEOUT_S + CAPTURE_SLACK_S + 10.0 + allowance, 0.0)


def _link_result(clip: Clip, pulled: Any, out: Path, mode: str, dry_fallback: tuple[int | None, int | None] = (None, None),
                 chunks_dropped: int | None = None) -> ToolResult:
    """The OK reply of a link capture: K14's keys plus the link's (plan 4.2). The tool stays OK on drops, stops and suspends: they are
    counted and named; a coverage under 90 percent says "partial" in the text."""
    mixed = mono_mix(clip.samples, clip.channels)
    raw = analyse(mixed, clip.rate)
    result, inconclusive = mask_gaps(raw, clip)
    chunks = pulled.chunks
    drys = [c.dry for _n, c in sorted(chunks.items()) if c.dry != NO_DRY]
    before, after = (drys[0], drys[-1]) if drys else dry_fallback  # m4: the headers' counter, else K9a's reader before and after
    # R1: header 0x34 is libctru's ndsp dropped-frames counter (cumulative since ndsp init), not the helper's chunk drops: report its
    # delta under its own name; ``chunks_dropped`` is the helper's ``snd_chunks_dropped`` (0x550) delta, None when it could not be read
    frames_seen = [c.dropped for _n, c in sorted(chunks.items())]
    ndsp_dropped = frames_seen[-1] - frames_seen[0] if frames_seen else 0
    coverage = link_coverage(clip)
    seen = any(c.frames for c in chunks.values())
    link_ms, stopped_ms, suspended_ms = _span_ms(clip.link_gaps), _span_ms(clip.stopped), _span_ms(clip.suspended)
    gap_check = "inconclusive" if inconclusive else "ok"
    notes = [f"link sound {mode}, {clip.rate} Hz, {clip.channels} channel(s): {len(chunks)} chunk(s), coverage {coverage:.2f}"]
    if clip.rate == HALF_BAND_RATE:  # n3: the helper's 7-tap 2:1 filter is only about -6 dB at 8.18 kHz, so game audio above that folds back
        notes.append("above about 8 kHz the helper's 2:1 filter aliases (use mode full for spectra there)")
    if not seen:
        notes.append("no sound during the capture")
    if coverage < COVERAGE_PARTIAL:
        notes.append(f"partial: {coverage * clip.frames / clip.rate:.1f} of {clip.frames / clip.rate:.1f} s received")
    if clip.link_gaps or (pulled.lost and not clip.sd_drops):  # m3: numbers the card refused are SD drops, not link gaps
        notes.append(f"{len(clip.link_gaps)} link gap(s) ({link_ms:g} ms)")
    if clip.tap_gaps:
        notes.append(f"{len(clip.tap_gaps)} ring overrun(s)")
    if clip.sd_drops:
        notes.append(f"{len(clip.sd_drops)} SD drop(s)")
    if chunks_dropped:
        notes.append(f"{chunks_dropped} chunk(s) the card refused")
    if clip.exited:
        notes.append(f"the app exited at t = {clip.exited[0]['start_ms'] / 1000:g} s ({_span_ms(clip.exited):g} ms of the clip never came)")
    if clip.bad_chunks:
        notes.append(f"{len(clip.bad_chunks)} bad chunk(s)")
    if inconclusive:
        notes.append(f"gap check inconclusive ({inconclusive} gap(s) touch a capture hole)")
    text = describe(result, room=False) + "; " + dry_note(before, after, len(result.gaps)) + "; " + ", ".join(notes)
    check_no_raw_bytes(text)
    data: dict[str, Any] = {
        "file": out.name, "seconds": round(result.seconds, 2), "rate": result.rate,
        "peak_dbfs": round(result.peak_db, 1), "rms_dbfs": round(result.rms_db, 1),
        "loudness_db_per_100ms": ";".join(map(str, result.loudness_db)),
        "silent": result.silent, "frequency_hz": result.frequency_hz, "clicks": result.clicks, "clipped": result.clipped,
        "gaps": len(result.gaps), "gap_list_ms": ";".join(f"{s}+{n}" for s, n in result.gaps[:MAX_LISTED_GAPS]),
        "ndsp_dry_before": before, "ndsp_dry_after": after, "room_sound": False,
        "input": LINK, "mode": mode, "channels": clip.channels, "chunks": len(chunks), "chunks_dropped": chunks_dropped, "ndsp_dropped_frames": ndsp_dropped,
        "bad_chunks": len(clip.bad_chunks), "coverage": coverage, "gap_check": gap_check, "gaps_inconclusive": inconclusive,
        "tap_gap_list_ms": _span_list(clip.tap_gaps), "ring_overruns": len(clip.tap_gaps), "sd_drops": len(clip.sd_drops),
        "link_gap_ms": link_ms, "link_gap_list_ms": _span_list(clip.link_gaps, cause=True),
        "stopped_ms": stopped_ms, "stopped_list_ms": _span_list(clip.stopped), "suspended_ms": suspended_ms,
        "exited_ms": _span_ms(clip.exited), "exited_at_ms": clip.exited[0]["start_ms"] if clip.exited else None,
        "sound_seen": seen, "tap": "dsp mix",
    }  # fmt: skip
    return ok(text, **data)


def build_audio_tools(
    console: Any,
    *,
    runner: Runner = run_ffmpeg,
    platform: str | None = None,
    dry_reader: DryReader | None = None,
    clock: Callable[[], float] = time.time,
    directory: Callable[[], Path] = state_dir,
    sound_source: SoundSource | None = None,
    sleep: Callable[[float], Awaitable[object]] = anyio.sleep,
    mono: Callable[[], float] = time.monotonic,
    policy: Callable[[], Policy] = installed_policy,
    now: Callable[[], dt.datetime] = dt.datetime.now,
    console_id: str = "n1",
) -> list[ToolSpec]:
    """The ``n3ds_audio_capture`` spec. ``runner`` is injected as in ``screens/camera.py``; ``dry_reader`` reads the ndsp "ran
    dry" counter of the running helper v2 app (None where nothing can); ``directory`` is the state folder. ``sound_source`` is the
    console side of ``input="link"`` (None: that input is refused); ``sleep`` and ``mono`` are the link pull's clock. Under a
    keeper ``policy`` and ``now`` (local time) decide about the room microphone instead of the run's yes. ``console_id`` is the
    console the policy is asked about and the lock files name."""

    def budget(args: Any) -> ToolBudget:
        return audio_budget(args, SOUND_START_BUDGET_S if sound_source is None else sound_source.start_budget_s())

    async def n3ds_audio_capture(session: GateSession, seconds: float = 5.0, input: str = "cable", mode: str = "mono", app: str = "") -> ToolResult:  # noqa: A002
        """Record 1 to 300 s (input="room": 1 to 30 s) from the Mac's audio input (input="cable": the console's headphone socket plugged into a Mac audio input named in THREEDS_MCP_AUDIO_DEVICE)
        with ffmpeg and report numbers: peak and RMS in dBFS, a loudness figure per 100 ms, the strongest frequency, clicks and
        gaps (near-silent stretches inside a tone). With a helper v2 build running the ndsp "ran dry" counter is read before
        and after and put beside the gaps. input="room" uses the Mac's own microphone and is REFUSED unless Guy said yes for
        this run (unattended, the policy's room_mic switch and quiet hours decide); the reply then says "room sound". The clip stays in the run folder; the reply carries numbers only.
        input="link" (1 to 300 s) takes the sound over the link from an MCPPROBE app built with the sound tap (app: its manifest name,
        optional when one manifest has a probe): no cable, no ffmpeg. mode is "mono" (16,364 Hz, the default), "stereo" or "full"
        (32,728 Hz); the last two are REFUSED while the debugger is on. The reply adds the chunks, the coverage, the lists of link,
        tap, SD, stopped and suspended spans and gap_check ("inconclusive" when an audio gap touches a capture hole).
        One capture at a time on the Mac (audio_busy; a link capture holds its console's own lock), and it uses one of the two stream slots (stream_busy)."""
        if input not in ("cable", "room", LINK):
            return refused(Reason.BAD_ARGUMENT, 'input is "cable", "room" or "link"')
        if mode not in SOUND_MODES or (mode != "mono" and input != LINK):
            return refused(Reason.BAD_ARGUMENT, 'mode is "mono", "stereo" or "full", and only input="link" takes more than "mono"')
        longest = max_seconds(input)
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not MIN_SECONDS <= seconds <= longest:
            return refused(Reason.BAD_ARGUMENT, f"seconds is {MIN_SECONDS:g} to {longest:g} for input={input}")
        state = directory()
        room = input == "room"
        run = getattr(console, "run", None)
        current = run.current() if run is not None else None
        run_name = Path(str(current.folder)).name if current is not None else None
        if room and await under_keeper(getattr(console, "guard", None)):
            if (no := policy_refusal(policy, now, console_id, "room_mic", float(seconds))) is not None:
                return no
        elif room and not room_mic_yes(state, run_name):
            return refused(Reason.ROOM_MIC_NOT_ALLOWED, "the room microphone needs Guy's yes for this run")
        if input == LINK:
            if sound_source is None:
                return refused(Reason.AUDIO_INPUT_ABSENT, "this server has no link sound source wired")
        else:
            plat = platform or sys.platform
            if plat != "darwin":
                return refused(Reason.AUDIO_INPUT_ABSENT, "audio capture is wired for the Mac's avfoundation input only")
        try:
            folder = state / current.folder if current is not None else state
            out = evidence_path(folder, "audio", f"audio-{_stamp(clock())}.wav")
            side = evidence_path(folder, "audio", out.with_suffix(".json").name) if input == LINK else None
        except EvidenceRefused as exc:
            return refused(Reason.PATH_POLICY, f"the clip cannot be saved: {exc}")
        try:
            if input == LINK:
                assert sound_source is not None and side is not None  # noqa: S101
                try:
                    with capture_locks(state, console_id, link=True):
                        return await _capture_link(session, sound_source, math.ceil(seconds), mode, app, out, side)
                finally:
                    sound_source.close()
            with capture_locks(state, console_id):
                return await _capture(session, float(seconds), room, out)
        except Refused as exc:
            return refused(exc.reason, exc.text)
        except (AudioError, ChunkError) as exc:
            return failed(Reason.INTERNAL, str(exc))

    async def _stop_quietly(session: GateSession, src: SoundSource, app: str) -> bool:
        """Best effort, shielded from a cancel: ask the app to stop its tap (cmd 13, arg 0). An error here is not the tool's;
        True only when the stop was delivered (no error), so a caller can tell a stopped capture from one that may still run."""
        with anyio.CancelScope(shield=True):
            try:
                await src.stop(session, app)
            except Exception:  # noqa: BLE001 - a stop that cannot be sent is not a second failure; the app ends its own capture
                return False
            return True

    async def _snd_counters(session: GateSession, src: SoundSource, app: str) -> tuple[int | None, int | None] | None:
        """(snd_chunks_dropped, snd_seq_next) of the running helper; None when the source cannot read them. Never fails a capture."""
        reader = getattr(src, "snd_counters", None)
        if reader is None:
            return None
        try:
            return await reader(session, app)
        except Exception:  # noqa: BLE001 - a counter that cannot be read is "not read", never a failed capture
            return None

    async def _capture_link(session: GateSession, src: SoundSource, seconds: int, mode: str, requested_app: str, out: Path, side: Path) -> ToolResult:
        app = src.resolve_app(requested_app)
        if not await src.link_up():  # M2: no stock vFile road for sound, ever
            return refused(Reason.LINK_UNREACHABLE, "the link is not up, and a sound capture never takes the stock vFile road")
        if mode != "mono" and await src.debugger_on():  # byte 111; an unreadable byte counts as on
            return refused(Reason.SOUND_RATE_TOO_HIGH, f"mode {mode} is refused while the debugger is on (or STATUS byte 111 cannot be read)")
        dry_before = await _read_dry(session)  # m4 / R4: read before the start (a failure here leaves nothing running); only used when every header is NO_DRY
        drop_before = await _snd_counters(session, src, app)  # R1: the helper's chunk-drop counter before and after
        try:
            begun = await src.start(session, app, seconds, mode)
        except Refused as exc:
            if exc.reason is Reason.PROBE_ABI:
                return refused(Reason.SOUND_TAP_ABSENT, exc.text)
            raise
        except ProbeFailed as exc:
            await _stop_quietly(session, src, app)
            return failed(exc.reason, f"the sound request was not answered ({exc.text}); it may have started; a stop was sent")
        answer = begun.answer
        if answer.status == 1:
            return refused(Reason.SOUND_TAP_ABSENT, "the app answered that it has no sound tap (built with MCPPROBE_SND 0)")
        if answer.status not in (0, 3) or answer.rate not in (16364, 32728) or answer.channels not in (1, 2):
            await _stop_quietly(session, src, app)
            return failed(Reason.INTERNAL, f"the sound request was answered with status {answer.status}, rate {answer.rate}, {answer.channels} channel(s); a stop was sent")
        finished = False

        async def newest() -> int | None:  # R2: the newest chunk written, from snd_seq_next (the next number)
            read = await _snd_counters(session, src, app)
            return None if read is None or read[1] is None or read[1] < 1 else read[1] - 1

        try:
            try:
                pulled = await pull_chunks(
                    lambda name: src.exists(begun, name), lambda name: src.get(begun, name), begun.session, begun.seq,
                    seconds=float(seconds), chunk_seconds=answer.chunk_frames / answer.rate, sleep=sleep, clock=mono, poll_s=POLL_S, keep=answer.keep or KEEP_WINDOW, newest=newest,
                )  # fmt: skip
            except SoundLinkError as exc:
                finished = True
                # M4: the start was delivered, so the console is capturing; REFUSED ("nothing was sent") would be false and would not latch
                if await _stop_quietly(session, src, app):
                    return failed(Reason.SOUND_STARTED_SILENT, f"the link was lost before the first sound chunk ({exc}); the capture had started and the stop was delivered")
                raise Unknown(Reason.SOUND_NONE_RECEIVED, f"the capture started, the link was lost before the first sound chunk ({exc}) and the stop could not be delivered: the capture may still run")
            finished = True
        finally:
            if not finished:  # a cancel or the budget: the app is told to stop its tap
                await _stop_quietly(session, src, app)
        if not pulled.chunks and not pulled.lost:
            raise Unknown(Reason.SOUND_NONE_RECEIVED, "the sound capture was started and no chunk arrived, not even the end chunk: the app, its card or the link vanished")
        clip = stitch(pulled.chunks, pulled.lost, rate=answer.rate, channels=answer.channels, seconds=float(seconds),
                      start_tick=answer.start_tick, tail_lost=pulled.tail_lost)
        try:
            await anyio.to_thread.run_sync(lambda: write_clip(clip, out, side))
        except OSError as exc:
            return failed(Reason.INTERNAL, f"the clip cannot be written: {exc.strerror or type(exc).__name__}")
        has_header_dry = any(c.dry != NO_DRY for c in pulled.chunks.values())
        dry_after = None if has_header_dry else await _read_dry(session)
        drop_after = await _snd_counters(session, src, app)
        card_drops = None if drop_before is None or drop_after is None or drop_before[0] is None or drop_after[0] is None else max(0, drop_after[0] - drop_before[0])
        return await anyio.to_thread.run_sync(lambda: _link_result(clip, pulled, out, mode, (dry_before, dry_after), card_drops))

    async def _capture(session: GateSession, seconds: float, room: bool, out: Path) -> ToolResult:
        try:
            listing = await anyio.to_thread.run_sync(lambda: runner(list_command(), LIST_TIMEOUT_S))
        except AudioError as exc:
            return failed(Reason.INTERNAL, str(exc))
        if listing.returncode == -1:
            return failed(Reason.INTERNAL, f"ffmpeg's device listing timed out after {LIST_TIMEOUT_S:g} s")
        if _HEADER not in listing.stderr:
            return failed(Reason.INTERNAL, f"ffmpeg printed no avfoundation listing (exit {listing.returncode})")
        found, why = pick_device(parse_audio_devices(listing.stderr), "room" if room else "cable",
                                 os.environ.get(ENV_AUDIO_DEVICE))
        if found is None:
            return refused(Reason.AUDIO_INPUT_ABSENT, why)
        try:  # created here 0600 and never through a link, so ffmpeg's -y truncates it in place
            os.close(os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
        except OSError as exc:
            return refused(Reason.PATH_POLICY, f"the clip cannot be saved: {exc.strerror}")
        before = await _read_dry(session)
        done = await anyio.to_thread.run_sync(lambda: runner(capture_command(found[1], seconds, out), seconds + CAPTURE_SLACK_S))
        after = await _read_dry(session)
        if done.returncode != 0:
            return failed(Reason.INTERNAL, f"ffmpeg failed (exit {done.returncode}): {done.stderr.strip()[-200:] or 'no message'}")
        samples, rate = await anyio.to_thread.run_sync(lambda: read_wav(out, max_seconds("room" if room else "cable")))
        result = await anyio.to_thread.run_sync(lambda: analyse(samples, rate))
        text = describe(result, room=room) + "; " + dry_note(before, after, len(result.gaps))
        check_no_raw_bytes(text)
        data: dict[str, Any] = {
            "file": out.name, "input_index": found[0], "seconds": round(result.seconds, 2), "rate": result.rate,
            "peak_dbfs": round(result.peak_db, 1), "rms_dbfs": round(result.rms_db, 1),
            "loudness_db_per_100ms": ";".join(map(str, result.loudness_db)),
            "silent": result.silent, "frequency_hz": result.frequency_hz, "clicks": result.clicks, "clipped": result.clipped,
            "gaps": len(result.gaps), "gap_list_ms": ";".join(f"{s}+{n}" for s, n in result.gaps[:MAX_LISTED_GAPS]),
            "ndsp_dry_before": before, "ndsp_dry_after": after, "room_sound": room,
        }  # fmt: skip
        return ok(text, **data)

    async def _read_dry(session: GateSession) -> int | None:
        if dry_reader is None:
            return None
        try:
            return await dry_reader(session)
        except (Failed, Unknown):
            raise
        except Exception:  # noqa: BLE001 - a counter that cannot be read (a Refused included) is "not read", never a failed capture
            return None

    # STREAM_BUSY is left out on purpose: it is MULTI-CONSOLE's reason (MC_REASONS), its line is written by MC-1b2.
    return [ToolSpec("n3ds_audio_capture", n3ds_audio_capture, Kind.CONSOLE, n3ds_audio_capture.__doc__ or "", budget,
                     reasons=POLICY_REASONS | {Reason.AUDIO_INPUT_ABSENT, Reason.ROOM_MIC_NOT_ALLOWED, Reason.AUDIO_BUSY, Reason.SOUND_TAP_ABSENT,
                                        Reason.SOUND_RATE_TOO_HIGH, Reason.SOUND_NONE_RECEIVED, Reason.SOUND_STARTED_SILENT})]


__all__ = ["Analysis", "AudioError", "AudioRun", "analyse", "build_audio_tools", "capture_locks", "clear_room_mic_yes", "stimulus_lock"]
