"""``n3ds_camera_frame``: one JPEG from the host camera through ``ffmpeg`` (PLAN 3.7).

``ffmpeg`` with ``avfoundation`` (macOS), ``v4l2`` (Linux) or ``dshow`` (Windows), a 5 s timeout,
the subprocess rule (``stdin=DEVNULL``, ``stdout=PIPE``). The JPEG goes to a file in the run folder.
The reply always carries the room-in-view warning: the camera sees the room, not only the console.
Tests inject ``runner``; they never run ffmpeg or open a camera.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

CAMERA_TIMEOUT_S = 5.0
ENV_CAMERA_DEVICE = "THREEDS_MCP_CAMERA_DEVICE"
ROOM_WARNING = (
    "The camera sees the whole room, not only the console: check the frame for people and private "
    "things before sharing or keeping it."
)
MAX_JPEG_BYTES = 8_000_000


class CameraError(RuntimeError):
    """The frame could not be taken; the text says why."""


@dataclass(frozen=True)
class CameraRun:
    """What the runner returns: the exit code and what ffmpeg wrote to stderr."""

    returncode: int
    stderr: str = ""


Runner = Callable[[list[str], float], CameraRun]


def run_ffmpeg(command: list[str], timeout_s: float) -> CameraRun:
    """Run ``command`` under the subprocess rule; a timeout is reported as exit code -1."""
    try:
        done = subprocess.run(  # noqa: S603 - a fixed ffmpeg argv, no shell
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout_s, check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return CameraRun(-1, f"ffmpeg timed out after {timeout_s:g} s")
    except OSError as exc:
        raise CameraError(f"ffmpeg could not be started: {exc.strerror or type(exc).__name__}") from exc
    return CameraRun(done.returncode, done.stderr.decode("utf-8", "replace")[-300:])


def default_device(platform: str) -> str:
    """The default capture device for ``platform`` (override with ``THREEDS_MCP_CAMERA_DEVICE``)."""
    override = os.environ.get(ENV_CAMERA_DEVICE)
    if override:
        return override
    if platform == "darwin":
        return "0"
    if platform.startswith("win"):
        return "video=Integrated Camera"
    return "/dev/video0"


def ffmpeg_command(platform: str, device: str, out: Path) -> list[str]:
    """The argv that grabs one frame from ``device`` into ``out`` on ``platform``."""
    if platform == "darwin":
        source = ["-f", "avfoundation", "-framerate", "30", "-i", device]
    elif platform.startswith("win"):
        source = ["-f", "dshow", "-i", device]
    elif platform.startswith("linux"):
        source = ["-f", "v4l2", "-i", device]
    else:
        raise CameraError(f"no camera support for platform {platform!r}")
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", *source, "-frames:v", "1", "-y", str(out)]


def grab_frame(
    folder: Path, stamp: str, *, platform: str | None = None, runner: Runner = run_ffmpeg
) -> Path:
    """Take one JPEG into ``folder`` as ``camera-<stamp>.jpg`` and return its path; raise ``CameraError``."""
    plat = platform or sys.platform
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"camera-{stamp}.jpg"
    result = runner(ffmpeg_command(plat, default_device(plat), out), CAMERA_TIMEOUT_S)
    if result.returncode != 0:
        raise CameraError(f"ffmpeg failed (exit {result.returncode}): {result.stderr.strip() or 'no message'}")
    if not out.is_file() or not 0 < out.stat().st_size <= MAX_JPEG_BYTES:
        raise CameraError("ffmpeg wrote no usable JPEG")
    return out
