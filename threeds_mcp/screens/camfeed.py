"""The host side of ``n3ds_probe_override``'s ``camera_file``: a picture file of this computer, converted with ``ffmpeg`` to the
helper's feed file (NOHANDS-PLAN A2): one 400x240 RGB565 frame, the whole picture kept, black bars around it. The path rule,
the runner and the way ffmpeg is fed are :mod:`threeds_mcp.screens.mic`'s. No camera of this computer is opened."""

from __future__ import annotations

import subprocess  # noqa: S404 - only its TimeoutExpired

from threeds_mcp.appprobe.request import CAM_BYTES, CAM_H, CAM_W, build_cam_file
from threeds_mcp.screens.mic import INPUT_ARG, MIC_CONVERT_TIMEOUT_S, MicSource
from threeds_mcp.server.results import Reason, Refused

CAM_CONVERT_TIMEOUT_S = MIC_CONVERT_TIMEOUT_S
_FIT = f"scale={CAM_W}:{CAM_H}:force_original_aspect_ratio=decrease,pad={CAM_W}:{CAM_H}:(ow-iw)/2:(oh-ih)/2:black"


def convert_command(ffmpeg: str) -> list[str]:
    """The argv: the input's first picture as one ``CAM_W`` x ``CAM_H`` RGB565 frame on standard output."""
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "pipe,cache", "-i", INPUT_ARG, "-map", "0:v:0",
            "-vf", _FIT, "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb565le", "pipe:1"]  # fmt: skip


class CamSource(MicSource):
    """``MicSource`` for a picture: the same ``check``; ``load`` gives the ``cam-`` file."""

    KEY, WHAT = "camera_file", "a picture"

    def load(self, local: str) -> bytes:
        """The feed file: the header and one frame."""
        ffmpeg, data = self.check(local)
        try:
            code, pixels, err = self.runner(convert_command(ffmpeg), data, CAM_CONVERT_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refused(Reason.BAD_ARGUMENT, f"ffmpeg could not convert camera_file ({type(exc).__name__}); nothing was sent") from exc
        if code != 0 or len(pixels) != CAM_BYTES:
            why = err.strip().splitlines()[-1] if err.strip() else "no picture in the file"
            raise Refused(Reason.BAD_ARGUMENT, f"ffmpeg could not convert camera_file: {why}; nothing was sent")
        return build_cam_file(pixels)
