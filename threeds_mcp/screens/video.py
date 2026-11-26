"""``n3ds_record_video``: a finished ``n3ds_record`` folder saved as one mp4 through ``ffmpeg`` (KIT-PORT-AMENDMENT section A9, K24).

The frames' real times come from ``records.jsonl`` through the concat demuxer's durations, so a stall shows as a stall
(``fps=0`` keeps them; ``fps`` above 0 resamples). The same subprocess rule and runner injection as ``screens/camera.py``:
``stdin=DEVNULL``, ``stdout=PIPE``; tests inject ``runner`` and never start ffmpeg. The encode holds the Mac's heavy lock
(``<state>/budget/heavy.lock``, MULTI-CONSOLE section 2.4; created here the way ``audio.py`` made ``audio.lock``, K13 reuses
``heavy_lock``). The video stays in the record folder (R7); a reply carries numbers only.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.config import state_dir
from threeds_mcp.screens.audio import BUDGET_FOLDER, _release, _try_lock
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.results import Reason, Refused, ToolResult, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

HEAVY_LOCK = "heavy.lock"
ENCODE_TIMEOUT_S = 540.0
MIN_FREE_BYTES = 5 * 1024**3
FREE_FACTOR = 3  # the free space must be at least this many times the record folder's size
GROWTH = 1.10  # the video may be the folder's size plus 10 percent
STALL_S = 1.0  # a frame held longer than this (the next frame of the screen came later) counts as a stall
MAX_FPS = 60
SCREENS = ("top", "bottom")
FRAMERATE_OPTION = 1000  # the image demuxer's own grid is 1/25 s; at 1000 the frames keep their times to the ms
TAIL_S = 1.0 / 30.0  # the last frame is shown at least this long


class VideoError(RuntimeError):
    """ffmpeg could not be started; the text says why."""


@dataclass(frozen=True)
class VideoRun:
    """What the runner returns: the exit code and what ffmpeg wrote to stderr."""

    returncode: int
    stderr: str = ""


Runner = Callable[[list[str], float], VideoRun]


def run_ffmpeg(command: list[str], timeout_s: float) -> VideoRun:
    """Run ``command`` under the subprocess rule; a timeout is reported as exit code -1."""
    try:
        done = subprocess.run(  # noqa: S603 - a fixed ffmpeg argv, no shell
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout_s, check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return VideoRun(-1, f"ffmpeg timed out after {timeout_s:g} s")
    except OSError as exc:
        raise VideoError(f"ffmpeg could not be started: {exc.strerror or type(exc).__name__}") from exc
    return VideoRun(done.returncode, done.stderr.decode("utf-8", "replace")[-300:])


@contextlib.contextmanager
def heavy_lock(
    directory: Path, tool: str, console_id: str = "-", also_busy: Callable[[], str | None] | None = None
) -> Iterator[None]:
    """Hold the Mac's ``heavy.lock`` (a ``flock`` file under ``<directory>/budget/``) without waiting; raise ``Refused``
    ``mac_busy`` naming the holder. K13 and the stress runner reuse this. ``also_busy`` (default none) is a check K13 adds,
    for a pytest or a merged gate seen by exact process name: it returns the holder's description, or None when free."""
    record = {"pid": os.getpid(), "console": console_id, "tool": tool, "since": time.time()}
    held = _try_lock(directory / BUDGET_FOLDER, HEAVY_LOCK, record)
    if isinstance(held, str):
        raise Refused(Reason.MAC_BUSY, f"another heavy job holds the Mac ({held})")
    try:
        other = also_busy() if also_busy is not None else None
        if other:
            raise Refused(Reason.MAC_BUSY, f"another heavy job holds the Mac ({other})")
        yield
    finally:
        _release(held)


# ---- the record folder -----------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Frame:
    """One real frame of the chosen screen: its file, its time in the record and how long it is shown."""

    file: str
    t_s: float
    duration_s: float


def read_frames(folder: Path, screen: str) -> tuple[list[Frame], float]:
    """The real frames of ``screen`` in ``records.jsonl`` with their durations (to the next frame of that screen; the last to
    the log's last line, at least ``TAIL_S``), and the log's last time. Raises ``ValueError`` on a log that cannot be read."""
    entries: list[tuple[str, float]] = []
    end = 0.0
    try:
        lines = (folder / "records.jsonl").read_text(encoding="utf-8").splitlines()
        for text in lines:
            if not text:
                continue
            line = json.loads(text)
            if "t_s" in line:
                end = max(end, float(line["t_s"]))
            if line.get("kind") != "real":
                continue
            for image in line.get("images", []):
                if image.get("screen") == screen:
                    entries.append((str(image["file"]), float(line["t_s"])))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"records.jsonl cannot be read: {exc}") from exc
    frames = []
    for i, (name, t) in enumerate(entries):
        nxt = entries[i + 1][1] if i + 1 < len(entries) else max(end, t + TAIL_S)
        frames.append(Frame(name, t, round(max(nxt - t, 0.0), 3)))
    return frames, end


def log_gaps(folder: Path) -> list[float]:
    """The gaps in seconds between consecutive ``records.jsonl`` lines that carry a time (real, same or stopped records)."""
    times: list[float] = []
    for text in (folder / "records.jsonl").read_text(encoding="utf-8").splitlines():
        if text and "t_s" in (line := json.loads(text)):
            times.append(float(line["t_s"]))
    return [round(b - a, 3) for a, b in zip(times, times[1:], strict=False)]


def concat_text(folder: Path, frames: list[Frame]) -> str:
    """The concat demuxer's list: each file with its duration; the last file is named again with no duration, so ffmpeg keeps
    the last duration (a documented quirk of the demuxer)."""
    out = ["ffconcat version 1.0"]
    for frame in frames:
        path = str(folder / frame.file).replace("'", "'\\''")
        out += [f"file '{path}'", f"option framerate {FRAMERATE_OPTION}", f"duration {frame.duration_s:.3f}"]
    last = str(folder / frames[-1].file).replace("'", "'\\''")
    out += [f"file '{last}'", f"option framerate {FRAMERATE_OPTION}"]
    return "\n".join(out) + "\n"


def folder_bytes(folder: Path) -> int:
    """The size of the record's JPEG frames, log and manifest (a video already made is not counted)."""
    total = 0
    for item in folder.iterdir():
        if item.is_file() and not item.is_symlink() and not item.name.startswith("video-"):
            total += item.stat().st_size
    return total


def video_command(listing: Path, out: Path, fps: int, max_bytes: int) -> list[str]:
    """The argv that encodes ``listing`` to ``out``. The stored JPEGs are a screen turned a quarter (the stored line is a
    column, pixel 0 its bottom), so ``transpose=2`` stands it upright. ``fps=0`` keeps each frame's own duration."""
    chain = ["transpose=2"] + ([f"fps={fps}"] if fps else []) + ["format=yuv420p"]
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
            "-vf", ",".join(chain), "-fps_mode", "cfr" if fps else "vfr", "-c:v", "h264_videotoolbox", "-q:v", "65",
            "-fs", str(max_bytes), "-f", "mp4", "-movflags", "+faststart", "-y", str(out)]  # fmt: skip


def _budget(_args: Any) -> ToolBudget:
    return ToolBudget.of(ENCODE_TIMEOUT_S + 30.0)


def build_video_tools(
    *,
    record_root: Callable[[], Path],
    runner: Runner = run_ffmpeg,
    directory: Callable[[], Path] = state_dir,
    free_bytes: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
) -> list[ToolSpec]:
    """The ``n3ds_record_video`` spec. ``record_root`` is where ``n3ds_record`` puts its folders (the run folder); ``runner``
    is injected as in ``screens/camera.py``; ``directory`` is the state folder (the lock's home)."""

    def _folder(record: str) -> Path | str:
        """The record folder under ``record_root`` (a name or a path), or the reason it is not one."""
        root = record_root().resolve()
        path = Path(record)
        path = (path if path.is_absolute() else root / path).resolve()
        if path.parent != root or not path.name.startswith("record-") or not path.is_dir():
            return "record is a record-... folder that n3ds_record made in this run's folder"
        return path

    async def n3ds_record_video(record: str, screen: str = "top", fps: int = 0) -> ToolResult:
        """Make video-<screen>.mp4 in a finished n3ds_record folder (`record`: the folder's path from n3ds_record's reply; a record of a run that has closed is REFUSED path_policy),
        for the top or bottom screen, with ffmpeg on the Mac (the encoder's -q:v needs Apple Silicon). Each frame is shown for its real time, so a stall shows as a
        stall (fps=0); fps above 0 (to 60) resamples. A stall is a gap of 1 s or more between records, so a still screen is not one. It holds the Mac's heavy lock for the encode (REFUSED mac_busy while
        another heavy job holds it), is REFUSED record_open while the record is still being written, REFUSED disk_low under
        max(5 GB, 3 times the record's size) free, and FAILED video_too_big if the file grows past the record's size plus
        10 percent. The reply carries length, size, frame count and stalls; the file stays in the run folder."""
        if not isinstance(record, str) or not record:
            return refused(Reason.BAD_ARGUMENT, "record is the folder path n3ds_record replied with")
        if screen not in SCREENS:
            return refused(Reason.BAD_ARGUMENT, 'screen is "top" or "bottom"')
        if isinstance(fps, bool) or not isinstance(fps, int) or not 0 <= fps <= MAX_FPS:
            return refused(Reason.BAD_ARGUMENT, f"fps is 0 (keep the real times) or 1 to {MAX_FPS}")
        folder = _folder(record)
        if isinstance(folder, str):
            return refused(Reason.PATH_POLICY, folder)
        manifest_file = folder / "manifest.json"
        if not manifest_file.is_file():
            return refused(Reason.RECORD_OPEN, "that record has no manifest.json yet: n3ds_record is still writing it")
        try:
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
            status = str(manifest.get("status", ""))
            frames, _end = read_frames(folder, screen)
            size = folder_bytes(folder)
        except (OSError, ValueError, AttributeError) as exc:
            return failed(Reason.INTERNAL, f"the record cannot be read: {exc}")
        if not frames:
            return refused(Reason.SCREEN_ABSENT, f"the record holds no frame of the {screen} screen")
        need = max(MIN_FREE_BYTES, FREE_FACTOR * size)
        free = free_bytes(folder)
        if free < need:
            return refused(Reason.DISK_LOW, f"{free // 1024**2} MB free, the video needs {need // 1024**2} MB free first")
        out = folder / f"video-{screen}.mp4"
        part = folder / f"video-{screen}.mp4.part"
        listing = folder / f"video-{screen}.ffconcat"
        bound = int(size * GROWTH)
        try:
            with heavy_lock(directory(), "n3ds_record_video"):
                try:
                    listing.write_text(concat_text(folder, frames), encoding="utf-8")
                    done = await anyio.to_thread.run_sync(lambda: runner(video_command(listing, part, fps, bound), ENCODE_TIMEOUT_S))
                    await anyio.lowlevel.checkpoint()  # a cancel that came during the encode lands here, not after the rename
                except VideoError as exc:
                    return failed(Reason.INTERNAL, str(exc))
                except BaseException:  # a cancel or an unexpected raise: no half video is left behind
                    part.unlink(missing_ok=True)
                    raise
                except OSError as exc:
                    return failed(Reason.INTERNAL, f"the video could not be prepared: {exc.strerror or type(exc).__name__}")
                finally:
                    with contextlib.suppress(OSError):
                        listing.unlink()
                got = part.stat().st_size if part.is_file() else 0
                if got >= bound:
                    part.unlink(missing_ok=True)
                    return failed(Reason.VIDEO_TOO_BIG, f"the encode reached {got} bytes, the bound is {bound} (the record's size plus 10 percent)")
                if done.returncode != 0:
                    part.unlink(missing_ok=True)
                    return failed(Reason.INTERNAL, f"ffmpeg failed (exit {done.returncode}): {done.stderr.strip()[-200:] or 'no message'}")
                if got == 0:
                    return failed(Reason.INTERNAL, "ffmpeg wrote no video")
                os.replace(part, out)
        except Refused as exc:
            return refused(exc.reason, exc.text)
        stalls = [g for g in log_gaps(folder) if g >= STALL_S]
        length = round(sum(f.duration_s for f in frames), 2)
        missed = int(manifest.get("missed_records", 0) or 0)
        data: dict[str, Any] = {
            "file": out.name, "screen": screen, "fps": fps, "frames": len(frames), "seconds": length,
            "bytes": got, "stalls": len(stalls), "missed_records": missed, "longest_hold_s": max(f.duration_s for f in frames), "record_status": status,
        }  # fmt: skip
        return ok(f"{out.name}: {len(frames)} frames, {length:.1f} s, {got} bytes, {len(stalls)} stalls of {STALL_S:g} s or more, {missed} records missed", **data)

    return [ToolSpec("n3ds_record_video", n3ds_record_video, Kind.LOCAL, n3ds_record_video.__doc__ or "", _budget, read_only=False,
                     reasons=frozenset({Reason.MAC_BUSY, Reason.DISK_LOW, Reason.VIDEO_TOO_BIG, Reason.RECORD_OPEN}))]


__all__ = ["VideoError", "VideoRun", "build_video_tools", "concat_text", "heavy_lock", "read_frames", "run_ffmpeg", "video_command"]
