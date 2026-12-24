"""``n3ds_show_picture`` and ``n3ds_play_sound``: stimuli for the console's camera and microphone (KIT-PLAN section 2.K15).

Both are LOCAL tools: they act on the Mac only and never send a console packet. A picture goes full screen through
``ffplay -fs`` on the display named by the calibration's ``stimuli_display`` (ffplay's ``-left``/``-top`` take SDL's "centred on
display N" position; which index is the second screen is checked at HK3-2). A picture runs with no ``-autoexit`` and no ``-t``
(a one-frame file would end at once): the runner's timeout is the end, and the player is killed and reaped then. A sound plays
through ``ffplay -nodisp -autoexit``, a tone being written first by our own code (standard library ``wave``) to the run folder. A text for a QR
picture goes through ``qrencode`` when it is on ``PATH``. Every command runs through an injected ``runner`` under the
subprocess rule (a list argv, stdin DEVNULL, stdout and stderr PIPE, a timeout); the tests never start a player.

Both tools are REFUSED ``bad_argument`` (the S11 fix line) unless Guy said yes for this run at the guard
(``n3ds_sitting_consent(what="stimuli")``): the run's ``stimuli-ok`` flag must name the open run. A file is read through the
host-file path policy (``files/local.py``: the run folder or a ``put_sources`` folder) and the bytes are played from a copy
in the run folder, so the file cannot change between the check and the player.
"""

from __future__ import annotations

import array
import datetime as dt
import math
import os
import re
import shutil
import subprocess
import sys
import time
import wave
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.config import state_dir
from threeds_mcp.files.local import default_put_sources, read_local
from threeds_mcp.run.evidence import EvidenceRefused, evidence_path
from threeds_mcp.run.transcript import RecordError
from threeds_mcp.screens.audio import stimulus_lock
from threeds_mcp.screens.consent import (
    POLICY_REASONS,
    STIMULI_FLAG,
    STIMULI_MAX_SECONDS,
    flag_yes,
    installed_policy,
    policy_refusal,
    run_name_of,
)
from threeds_mcp.server.answers import under_keeper
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.results import Reason, Refused, ToolResult, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.unattended.policy import Policy

MIN_SECONDS_EXCLUSIVE = 0.0  # seconds is above this and at most STIMULI_MAX_SECONDS (60 s)
TONE_HZ_MIN = 20
TONE_HZ_MAX = 20000
QR_MAX_CHARS = 256
FILE_MAX_BYTES = 32 << 20  # the largest picture or sound file played (a minute of CD-quality stereo is about 10 MB)
TONE_RATE = 44100  # mono, 16-bit
TONE_AMPLITUDE = 0.5
TONE_FADE_S = 0.01  # a linear fade at each end, so a tone does not click
SLACK_S = 15.0  # the budget past the stimulus: the file copy, qrencode, the player's start
QR_TIMEOUT_S = 10.0
DISPLAY_PARAM = "stimuli_display"
SDL_WINDOWPOS_CENTERED_MASK = 0x2FFF0000  # SDL_WINDOWPOS_CENTERED_DISPLAY(i) = this | i, i counted from 0; stimuli_display counts from 1
EARLY_S = 0.5  # a picture that ends this much before its time was closed early (q or Esc)
_SUFFIX = re.compile(r"\.[A-Za-z0-9]{1,5}$")


class StimulusError(RuntimeError):
    """A command could not be started; the text says why."""


@dataclass(frozen=True)
class CommandRun:
    """What the runner returns: the exit code (-1 after a timeout) and the end of stderr."""

    returncode: int
    stderr: str = ""


Runner = Callable[[Sequence[str], Mapping[str, str], float], CommandRun]
Which = Callable[[str], "str | None"]


def run_command(command: Sequence[str], env: Mapping[str, str], timeout_s: float) -> CommandRun:
    """Run ``command`` under the subprocess rule with ``env`` added to this process's; a timeout is exit code -1."""
    try:
        done = subprocess.run(  # noqa: S603 - a fixed argv, no shell
            list(command), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout_s, check=False, env={**os.environ, **env},
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return CommandRun(-1, f"{command[0]} was still running after {timeout_s:g} s")
    except OSError as exc:
        raise StimulusError(f"{command[0]} could not be started: {exc.strerror or type(exc).__name__}") from exc
    return CommandRun(done.returncode, done.stderr.decode("utf-8", "replace")[-4000:])


# ---- commands --------------------------------------------------------------------------------------------------------
def picture_command(path: Path, display: int, player: str = "ffplay") -> list[str]:
    """The argv that shows ``path`` full screen on the 1-based ``display`` and stays up until the runner's timeout kills it
    (no ``-autoexit``, no ``-t``: ffplay keeps the last frame of a still picture on screen)."""
    pos = str(SDL_WINDOWPOS_CENTERED_MASK | (display - 1))
    return [player, "-hide_banner", "-loglevel", "error", "-left", pos, "-top", pos, "-fs", str(path)]


def sound_command(path: Path, seconds: float, player: str = "ffplay") -> list[str]:
    """The argv that plays ``path`` (at most ``seconds`` of it) with no window and exits."""
    return [player, "-hide_banner", "-loglevel", "error", "-nodisp", "-autoexit", "-t", f"{seconds:g}", str(path)]


def qr_command(qrencode: str, text: str, out: Path) -> list[str]:
    """The argv that writes a QR picture of ``text`` to ``out`` (``--`` so a text starting with a dash is a text)."""
    return [qrencode, "-t", "PNG", "-s", "12", "-m", "4", "-o", str(out), "--", text]


# ---- the tone --------------------------------------------------------------------------------------------------------
def tone_samples(hz: int, seconds: float) -> bytes:
    """Little-endian 16-bit mono PCM of a ``hz`` sine for ``seconds`` at ``TONE_RATE``, with a short fade at each end."""
    count = int(seconds * TONE_RATE)
    fade = max(1, int(TONE_FADE_S * TONE_RATE))
    peak = TONE_AMPLITUDE * 32767
    step = 2 * math.pi * hz / TONE_RATE
    values = array.array("h")  # two bytes a sample (a 60 s tone is 5 MB, not a list of millions of ints)
    for i in range(count):
        edge = min(1.0, (i + 1) / fade, (count - i) / fade)
        values.append(int(peak * edge * math.sin(step * i)))
    if sys.byteorder == "big":
        values.byteswap()
    return values.tobytes()


def write_tone(path: Path, hz: int, seconds: float) -> None:
    """Write the tone as a WAV file at ``path``, created here 0600 and never through a link; raises OSError."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle, wave.open(handle, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(TONE_RATE)
        out.writeframes(tone_samples(hz, seconds))


def _stamp(now: float) -> str:
    moment = dt.datetime.fromtimestamp(now, dt.UTC)
    return moment.strftime("%Y%m%dT%H%M%S") + f"{moment.microsecond // 1000:03d}"


# ---- the tools -------------------------------------------------------------------------------------------------------
def _seconds_ok(seconds: Any) -> bool:
    return (not isinstance(seconds, bool) and isinstance(seconds, (int, float)) and math.isfinite(seconds)
            and MIN_SECONDS_EXCLUSIVE < seconds <= STIMULI_MAX_SECONDS)  # fmt: skip


def stimulus_budget(args: Mapping[str, Any]) -> ToolBudget:
    """The stimulus's length (clamped to the cap) plus ``SLACK_S``; no lease, nothing is sent to the console."""
    raw = args.get("seconds", 0.0)
    seconds = float(raw) if _seconds_ok(raw) else STIMULI_MAX_SECONDS
    return ToolBudget(seconds + SLACK_S, 0.0)


def build_stimuli_tools(
    console: Any,
    *,
    runner: Runner = run_command,
    which: Which = shutil.which,
    directory: Callable[[], Path] = state_dir,
    sources: Callable[[], Sequence[str]] = default_put_sources,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    policy: Callable[[], Policy] = installed_policy,
    now: Callable[[], dt.datetime] = dt.datetime.now,
    console_id: str = "n1",
) -> list[ToolSpec]:
    """The ``n3ds_show_picture`` and ``n3ds_play_sound`` specs bound to ``console`` (its ``run`` and ``calibration``).

    ``runner`` runs every command (injected by the tests), ``which`` finds ``qrencode``, ``directory`` returns the state
    folder, ``sources`` the host folders a file may be read from besides the run folder. Under a keeper ``policy`` and
    ``now`` (local time) decide instead of the run's yes; ``console_id`` is the console the policy is asked about."""

    async def need_yes(seconds: float) -> ToolResult | None:
        if await under_keeper(getattr(console, "guard", None)):
            return policy_refusal(policy, now, console_id, "stimuli", seconds)
        if flag_yes(directory(), STIMULI_FLAG, run_name_of(console)):
            return None
        return refused(Reason.BAD_ARGUMENT, f"your Mac's second screen goes full screen for {seconds:g} s: Guy must say yes first "
                       'for this run (n3ds_sitting_consent what="stimuli")')  # fmt: skip

    def run_folder() -> Path:
        current = console.run.current()
        if current is None:
            raise Refused(Reason.BAD_ARGUMENT, "the run ended during the call; start a run first (n3ds_run_start)")
        return directory() / current.folder

    def record(entry: dict[str, Any]) -> None:
        """Sign the stimulus into the run record (numbers and kinds only) before the player starts; raises StimulusError,
        or Refused when the run is gone (a line would go to the no-run log, which is not evidence)."""
        run_folder()
        try:
            console.run.record({"event": "stimulus", **entry})
        except (RecordError, OSError) as exc:
            raise StimulusError(f"the stimulus could not be recorded in the run, so it was not played: {exc}") from exc

    def need_player() -> str | ToolResult:
        """The path ``which`` found for ffplay, or the REFUSED result when it is not installed."""
        found = which("ffplay")
        if found is None:
            return refused(Reason.BAD_ARGUMENT, "ffplay is not installed: install ffmpeg (it ships ffplay)")
        return found

    def copy_in(local: str, kind: str) -> Path:
        """Read host file ``local`` under the path policy and keep a private copy in the run folder; raises Refused."""
        if not os.path.isabs(local):
            raise Refused(Reason.BAD_ARGUMENT, "file must be an absolute path (a picture or sound in the run folder or a put_sources folder)")
        try:
            data = read_local(local, 2 * FILE_MAX_BYTES, run_folder=run_folder(), sources=sources())
        except Refused as exc:
            raise Refused(exc.reason, _stimulus_text(exc.text)) from exc
        except OSError as exc:
            raise Refused(Reason.PATH_POLICY, f"the file cannot be read: {exc.strerror}") from exc
        suffix = match.group(0) if (match := _SUFFIX.search(local)) else ".bin"
        return _write_copy(data, kind, suffix)

    def _write_copy(data: bytes, kind: str, suffix: str) -> Path:
        try:
            out = evidence_path(run_folder(), "stimuli", f"{kind}-{_stamp(clock())}{suffix}")
            fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except EvidenceRefused as exc:
            raise Refused(Reason.PATH_POLICY, f"the stimulus cannot be kept in the run folder: {exc}") from exc
        except OSError as exc:
            raise Refused(Reason.PATH_POLICY, f"the stimulus cannot be kept in the run folder: {exc.strerror}") from exc
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        return out

    async def n3ds_show_picture(file: str = "", qr_text: str = "", seconds: float = 10.0) -> ToolResult:
        """Show a picture full screen on the Mac display the console's outer camera faces, for 0 to 60 s (default 10), with ffplay
        -fs. Pass exactly one of file (an absolute path to a picture in the run folder or a put_sources folder) or qr_text (1 to 256 characters,
        made into a QR picture with qrencode when it is installed). REFUSED display_absent until the calibration's stimuli_display
        (1 to 8, the display to use; 0 = none) is set. The Mac's screen is taken over for that time, so it is REFUSED unless Guy
        said yes for this run (n3ds_sitting_consent with what="stimuli"); unattended, the policy's stimuli switch and quiet hours decide.
        Nothing is sent to the console."""
        for name, value in (("file", file), ("qr_text", qr_text)):
            if not isinstance(value, str):
                return refused(Reason.BAD_ARGUMENT, f"{name} is text")
        if bool(file) == bool(qr_text):
            return refused(Reason.BAD_ARGUMENT, "pass exactly one of file or qr_text")
        if len(qr_text) > QR_MAX_CHARS or "\0" in qr_text:
            return refused(Reason.BAD_ARGUMENT, f"qr_text is 1 to {QR_MAX_CHARS} characters, no NUL")
        if not _seconds_ok(seconds):
            return refused(Reason.BAD_ARGUMENT, f"seconds is above 0 and at most {STIMULI_MAX_SECONDS:g}")
        if (no := await need_yes(float(seconds))) is not None:
            return no
        display = _display_of(console)
        if display < 1:
            return refused(Reason.DISPLAY_ABSENT, "stimuli_display is 0 in the calibration")
        player = need_player()
        if not isinstance(player, str):
            return player
        qrencode = None
        if qr_text:
            qrencode = which("qrencode")
            if qrencode is None:
                return refused(Reason.BAD_ARGUMENT, "install qrencode, or pass a picture")
        length = float(seconds)

        def show() -> tuple[Path, CommandRun, float]:
            with stimulus_lock(directory(), "n3ds_show_picture", console_id):
                if qr_text:
                    assert qrencode is not None
                    shown = _make_qr(qrencode, qr_text)
                else:
                    shown = copy_in(file, "picture")
                record({"tool": "n3ds_show_picture", "source": "qr" if qr_text else "file", "seconds": length, "display": display})
                began = monotonic()
                done = runner(picture_command(shown, display, player), {}, length)  # the timeout is the end: the runner kills and reaps it
                return shown, done, monotonic() - began

        try:
            shown, done, elapsed = await anyio.to_thread.run_sync(show)
        except Refused as exc:
            return refused(exc.reason, exc.text)
        except StimulusError as exc:
            return failed(Reason.INTERNAL, str(exc))
        if done.returncode == -1:  # the time ran out: the normal end of a picture
            return ok(f"showed {shown.name} full screen on display {display} for {length:g} s", file=shown.name, seconds=length,
                      display=display, qr=bool(qr_text))  # fmt: skip
        if done.returncode != 0:
            return failed(Reason.INTERNAL, f"ffplay failed (exit {done.returncode}): {done.stderr.strip()[-200:] or 'no message'}")
        if (message := _player_message(done)) is not None:  # ffplay exits 0 when it cannot open or decode the file
            return failed(Reason.INTERNAL, f"ffplay could not show the picture: {message}")
        return ok(f"the picture {shown.name} was closed after {elapsed:.1f} s (asked for {length:g} s)", file=shown.name,
                  seconds=round(elapsed, 3), display=display, qr=bool(qr_text), closed_early=elapsed < length - EARLY_S)  # fmt: skip

    def _make_qr(qrencode: str, text: str) -> Path:
        out = _write_copy(b"", "qr", ".png")
        done = runner(qr_command(qrencode, text, out), {}, QR_TIMEOUT_S)
        try:
            size = out.stat().st_size
        except OSError:
            size = 0
        if done.returncode != 0 or size == 0:
            raise StimulusError(f"qrencode failed (exit {done.returncode}): {done.stderr.strip()[-200:] or 'no picture written'}")
        return out

    async def n3ds_play_sound(file: str = "", tone_hz: int = 0, seconds: float = 3.0) -> ToolResult:
        """Play a sound through the Mac's speakers for 0 to 60 s (default 3) with ffplay -nodisp -autoexit. Pass exactly one of file
        (an absolute path to a sound in the run folder or a put_sources folder; at most the first seconds of it play) or tone_hz (a sine tone of 20 to
        20000 Hz, written to the run folder first). REFUSED unless Guy said yes for this run (n3ds_sitting_consent with
        what="stimuli"); unattended, the policy's stimuli switch and quiet hours decide. Nothing is sent to the console."""
        if not isinstance(file, str):
            return refused(Reason.BAD_ARGUMENT, "file is text")
        if isinstance(tone_hz, bool) or not isinstance(tone_hz, int):
            return refused(Reason.BAD_ARGUMENT, "tone_hz is a whole number")
        if bool(file) == bool(tone_hz):
            return refused(Reason.BAD_ARGUMENT, "pass exactly one of file or tone_hz")
        if tone_hz and not TONE_HZ_MIN <= tone_hz <= TONE_HZ_MAX:
            return refused(Reason.BAD_ARGUMENT, f"tone_hz is {TONE_HZ_MIN} to {TONE_HZ_MAX}")
        if not _seconds_ok(seconds):
            return refused(Reason.BAD_ARGUMENT, f"seconds is above 0 and at most {STIMULI_MAX_SECONDS:g}")
        if (no := await need_yes(float(seconds))) is not None:
            return no
        player = need_player()
        if not isinstance(player, str):
            return player
        length = float(seconds)

        def play() -> tuple[Path, CommandRun]:
            with stimulus_lock(directory(), "n3ds_play_sound", console_id):
                heard = _make_tone(tone_hz, length) if tone_hz else copy_in(file, "sound")
                record({"tool": "n3ds_play_sound", "source": "tone" if tone_hz else "file", "seconds": length, "tone_hz": tone_hz})
                return heard, runner(sound_command(heard, length, player), {}, length + 5.0)

        try:
            heard, done = await anyio.to_thread.run_sync(play)
        except Refused as exc:
            return refused(exc.reason, exc.text)
        except StimulusError as exc:
            return failed(Reason.INTERNAL, str(exc))
        if done.returncode != 0:
            return failed(Reason.INTERNAL, f"ffplay failed (exit {done.returncode}): {done.stderr.strip()[-200:] or 'no message'}")
        if (message := _player_message(done)) is not None:
            return failed(Reason.INTERNAL, f"ffplay could not play the sound: {message}")
        return ok(f"played {heard.name} for up to {seconds:g} s", file=heard.name, seconds=float(seconds), tone_hz=tone_hz)

    def _make_tone(hz: int, seconds: float) -> Path:
        try:
            out = evidence_path(run_folder(), "stimuli", f"tone-{hz}hz-{_stamp(clock())}.wav")
            write_tone(out, hz, seconds)
        except EvidenceRefused as exc:
            raise Refused(Reason.PATH_POLICY, f"the tone cannot be kept in the run folder: {exc}") from exc
        except OSError as exc:
            raise Refused(Reason.PATH_POLICY, f"the tone cannot be kept in the run folder: {exc.strerror}") from exc
        return out

    return [
        ToolSpec("n3ds_show_picture", n3ds_show_picture, Kind.LOCAL, n3ds_show_picture.__doc__ or "", stimulus_budget, read_only=False,
                 reasons=POLICY_REASONS | {Reason.DISPLAY_ABSENT, Reason.AUDIO_BUSY}),
        ToolSpec("n3ds_play_sound", n3ds_play_sound, Kind.LOCAL, n3ds_play_sound.__doc__ or "", stimulus_budget, read_only=False,
                 reasons=POLICY_REASONS | {Reason.AUDIO_BUSY}),
    ]  # fmt: skip


_PUT_WORDS = (  # files/local.py words its refusals for n3ds_put; a stimulus is not a put
    ("a put reads host files", "a stimulus reads host files"),
    ("put does not read from", "a stimulus does not read from"),
    ("a put refuses a multiply linked file", "a stimulus refuses a multiply linked file"),
    ("the largest put is", "the largest stimulus file is"),
    (" (a put moves its bytes twice in 30 s)", ""),
    ("-byte put limit", "-byte limit"),
)


def _stimulus_text(text: str) -> str:
    """``read_local``'s refusal text with the put wording made a stimulus's."""
    for old, new in _PUT_WORDS:
        text = text.replace(old, new)
    return text


def _player_message(done: CommandRun) -> str | None:
    """The first non-blank stderr line (at most 200 characters) of a player that exited 0, or None when it said nothing.
    ffplay's ``do_exit`` calls ``exit(0)`` even when it cannot open or decode the file, and ``-loglevel error`` keeps its
    stderr empty on a good run."""
    for line in done.stderr.splitlines():
        if line.strip():
            return line.strip()[:200]
    return None


def _display_of(console: Any) -> int:
    """The calibration's ``stimuli_display`` (0 when there is no calibration)."""
    calibration = getattr(console, "calibration", None)
    return int(calibration.param(DISPLAY_PARAM)) if calibration is not None else 0


__all__ = ["CommandRun", "StimulusError", "build_stimuli_tools", "picture_command", "qr_command", "sound_command",
           "tone_samples", "write_tone"]
