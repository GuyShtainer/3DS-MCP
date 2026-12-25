"""The host side of ``n3ds_probe_override``'s ``mic_file``: a sound file of this computer, converted with ``ffmpeg`` to the
helper's feed file (NOHANDS-PLAN A2). The file follows the same path rule as ``n3ds_play_sound(file=…)``. Nothing is played
and no input of this computer is opened: ``ffmpeg`` reads the bytes from an inherited descriptor of an unnamed temporary
copy and may open pipes only, so it can open no other file (a playlist that names one is an error). Tests inject ``runner``
and ``which``."""

from __future__ import annotations

import os
import shutil
import subprocess  # noqa: S404 - a fixed ffmpeg argv, no shell
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

from threeds_mcp.appprobe.request import MIC_MAX_S, MIC_RATE, MIC_SAMPLES_MAX, build_mic_file
from threeds_mcp.config import state_dir
from threeds_mcp.files.local import default_put_sources, read_local

from threeds_mcp.server.results import Reason, Refused

MIC_INPUT_MAX_BYTES = 32 << 20
MIC_CONVERT_TIMEOUT_S = 15.0

Runner = Callable[[Sequence[str], bytes, float], "tuple[int, bytes, str]"]  # (argv, input, timeout) -> (code, stdout, end of stderr)
INPUT_ARG = "cache:pipe:{input}"  # the runner puts the input's descriptor here


def run_convert(command: Sequence[str], data: bytes, timeout_s: float) -> tuple[int, bytes, str]:
    with tempfile.TemporaryFile() as copy:
        copy.write(data)
        copy.seek(0)
        fd = copy.fileno()
        done = subprocess.run(  # noqa: S603 - a fixed argv, no shell
            [arg.replace("{input}", str(fd)) for arg in command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, pass_fds=(fd,), timeout=timeout_s, check=False,
        )  # fmt: skip
    return done.returncode, done.stdout, done.stderr.decode("utf-8", "replace")[-500:]


def convert_command(ffmpeg: str) -> list[str]:
    """The argv: the input to 16-bit mono samples at ``MIC_RATE`` on standard output, at most ``MIC_SAMPLES_MAX`` of them."""
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "pipe,cache", "-i", INPUT_ARG, "-map", "0:a:0",
            "-ac", "1", "-ar", str(MIC_RATE), "-t", str(MIC_MAX_S), "-f", "s16le", "-acodec", "pcm_s16le",
            "pipe:1"]  # fmt: skip


class MicSource:
    """``check`` reads the named file under the path rule and finds ffmpeg; ``load`` also converts it. Both raise ``Refused``."""

    KEY, WHAT = "mic_file", "a sound"  # the value's name and the kind of file, for the refusals

    def __init__(
        self, run: object, *, runner: Runner = run_convert, which: Callable[[str], str | None] = shutil.which,
        sources: Callable[[], Sequence[str]] = default_put_sources, directory: Callable[[], Path] = state_dir,
    ) -> None:  # fmt: skip
        self.run, self.runner, self.which, self.sources, self.directory = run, runner, which, sources, directory

    def check(self, local: str) -> tuple[str, bytes]:
        """(ffmpeg's path, the file's bytes)."""
        if not isinstance(local, str) or not os.path.isabs(local):
            raise Refused(Reason.BAD_ARGUMENT, f"{self.KEY} must be an absolute path ({self.WHAT} in the run folder or a put_sources folder)")
        ffmpeg = self.which("ffmpeg")
        if ffmpeg is None:
            raise Refused(Reason.BAD_ARGUMENT, f"ffmpeg is not installed: {self.KEY} needs it; nothing was sent")
        current = self.run.current()  # type: ignore[attr-defined]
        folder = None if current is None else self.directory() / current.folder
        try:
            data = read_local(local, 2 * MIC_INPUT_MAX_BYTES, run_folder=folder, sources=self.sources())
        except OSError as exc:
            raise Refused(Reason.PATH_POLICY, f"{self.KEY} cannot be read: {exc.strerror}") from exc
        return ffmpeg, data

    def load(self, local: str) -> bytes:
        """The feed file: the header and at most 4 s of samples."""
        ffmpeg, data = self.check(local)
        try:
            code, pcm, err = self.runner(convert_command(ffmpeg), data, MIC_CONVERT_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refused(Reason.BAD_ARGUMENT, f"ffmpeg could not convert mic_file ({type(exc).__name__}); nothing was sent") from exc
        pcm = pcm[: min(len(pcm) // 2, MIC_SAMPLES_MAX) * 2]
        if code != 0 or not pcm:
            why = err.strip().splitlines()[-1] if err.strip() else "no sound in the file"
            raise Refused(Reason.BAD_ARGUMENT, f"ffmpeg could not convert mic_file: {why}; nothing was sent")
        return build_mic_file(MIC_RATE, pcm)
