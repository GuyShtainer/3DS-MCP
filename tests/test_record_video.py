"""K24: ``n3ds_record_video`` on hand-made record folders, through an injected runner (KIT-PORT-AMENDMENT section A9).

Fails on today's main: ``screens/video.py`` does not exist. No real ffmpeg: the autouse fixture makes ``subprocess`` inside
``screens/video.py`` raise, so a path that skipped the injected runner fails.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from threeds_mcp.screens import video
from threeds_mcp.screens.video import VideoRun, build_video_tools, concat_text, heavy_lock, read_frames, video_command
from threeds_mcp.server.results import Reason, ResultClass

pytestmark = pytest.mark.anyio

GB = 1024**3


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _boom(*_a, **_k):
    raise AssertionError("ffmpeg must come through the injected runner")


@pytest.fixture(autouse=True)
def no_real_ffmpeg(monkeypatch):
    stub = SimpleNamespace(run=_boom, Popen=_boom, DEVNULL=-3, PIPE=-1, TimeoutExpired=TimeoutError)
    monkeypatch.setattr(video, "subprocess", stub)


def make_record(root: Path, name="record-1", *, manifest=True, lines=None, jpeg_bytes=100):
    """A record folder as ``RecordWriter`` writes it: top frames at 0, 0.5 and 3.0 s (one 2.5 s stall), a bottom frame at 1.0 s,
    a same record at 3.5 s."""
    folder = root / name
    folder.mkdir(parents=True)
    log = lines or [
        {"n": 0, "seq": 1, "kind": "real", "t_s": 0.0, "images": [{"file": "00000-s1-top.jpg", "screen": "top"}, {"file": "00000-s1-bottom.jpg", "screen": "bottom"}]},
        {"n": 1, "seq": 2, "kind": "real", "t_s": 0.5, "images": [{"file": "00001-s2-top.jpg", "screen": "top"}]},
        {"n": 2, "seq": 3, "kind": "gap", "first_seq": 3, "last_seq": 4, "missed": 2},
        {"n": 3, "seq": 5, "kind": "real", "t_s": 3.0, "images": [{"file": "00002-s5-top.jpg", "screen": "top"}]},
        {"n": 4, "seq": 6, "kind": "same", "t_s": 3.5},
    ]
    (folder / "records.jsonl").write_text("".join(json.dumps(x) + "\n" for x in log), encoding="utf-8")
    for entry in log:
        for image in entry.get("images", []):
            (folder / image["file"]).write_bytes(b"j" * jpeg_bytes)
    if manifest:
        (folder / "manifest.json").write_text(json.dumps({"status": "complete"}), encoding="utf-8")
    return folder


class Runner:
    """Records every command; writes ``size`` bytes to the output (the argv's last path) when ``code`` is 0."""

    def __init__(self, size=50, code=0):
        self.commands = []
        self.size = size
        self.code = code
        self.listing = None

    def __call__(self, command, timeout):
        self.commands.append((list(command), timeout))
        self.listing = Path(command[command.index("-i") + 1]).read_text(encoding="utf-8")
        if self.code == 0:
            Path(command[-1]).write_bytes(b"v" * self.size)
        return VideoRun(self.code, "boom" if self.code else "")


def rig(tmp_path, runner=None, free=100 * GB):
    runner = runner or Runner()
    root = tmp_path / "run"
    root.mkdir(parents=True, exist_ok=True)
    spec = build_video_tools(record_root=lambda: root, runner=runner, directory=lambda: tmp_path / "state", free_bytes=lambda _p: free)[0]
    return spec, runner, root


async def call(spec, **kw):
    return await spec.fn(**kw)


# ---- the concat times -------------------------------------------------------------------------------------------------
def test_the_concat_durations_are_the_real_gaps_so_a_stall_shows(tmp_path):
    folder = make_record(tmp_path)
    frames, last = read_frames(folder, "top")
    assert [(f.file, f.t_s, f.duration_s) for f in frames] == [
        ("00000-s1-top.jpg", 0.0, 0.5), ("00001-s2-top.jpg", 0.5, 2.5), ("00002-s5-top.jpg", 3.0, 0.5)]  # the last runs to the same record
    assert last == 3.5
    text = concat_text(folder, frames)
    assert text.splitlines()[0] == "ffconcat version 1.0"
    assert text.count("duration 2.500") == 1 and text.count("file '") == 4  # the last file is named again, with no duration
    assert text.rstrip().splitlines()[-2].endswith("00002-s5-top.jpg'")
    bottom, _ = read_frames(folder, "bottom")
    assert [(f.file, f.duration_s) for f in bottom] == [("00000-s1-bottom.jpg", 3.5)]


def test_the_command_stands_the_screen_upright_and_uses_the_hardware_encoder():
    keep = video_command(Path("l.ffconcat"), Path("o.part"), 0, 999)
    assert "h264_videotoolbox" in keep and "transpose=2,format=yuv420p" in keep and "fps=" not in " ".join(keep)
    assert keep[keep.index("-fps_mode") + 1] == "vfr" and keep[keep.index("-fs") + 1] == "999" and keep[0] == "ffmpeg"
    resampled = video_command(Path("l.ffconcat"), Path("o.part"), 15, 999)
    assert "transpose=2,fps=15,format=yuv420p" in resampled and resampled[resampled.index("-fps_mode") + 1] == "cfr"


# ---- the tool ---------------------------------------------------------------------------------------------------------
async def test_a_finished_record_becomes_a_video_with_its_numbers(tmp_path):
    spec, runner, root = rig(tmp_path)
    folder = make_record(root)
    result = await call(spec, record=str(folder))
    assert result.cls is ResultClass.OK, result.text
    assert (folder / "video-top.mp4").read_bytes() == b"v" * 50
    assert not list(folder.glob("*.part")) and not list(folder.glob("*.ffconcat"))
    assert result.data["frames"] == 3 and result.data["bytes"] == 50 and result.data["stalls"] == 1
    assert result.data["seconds"] == 3.5 and result.data["longest_hold_s"] == 2.5
    command, timeout = runner.commands[0]
    assert len(runner.commands) == 1 and timeout == video.ENCODE_TIMEOUT_S and "duration 2.500" in runner.listing
    assert command[command.index("-fs") + 1] == str(int(folder_size(folder) * 1.1))
    assert not (tmp_path / "state" / "budget" / "heavy.lock").read_bytes()  # the lock is freed and emptied


def folder_size(folder):
    return sum(p.stat().st_size for p in folder.iterdir() if p.is_file() and not p.name.startswith("video-"))


async def test_a_bare_folder_name_and_the_bottom_screen_work(tmp_path):
    spec, _runner, root = rig(tmp_path)
    folder = make_record(root)
    result = await call(spec, record=folder.name, screen="bottom", fps=10)
    assert result.cls is ResultClass.OK and (folder / "video-bottom.mp4").is_file() and result.data["frames"] == 1


async def test_refused_mac_busy_names_the_holder_and_nothing_runs(tmp_path):
    spec, runner, root = rig(tmp_path)
    folder = make_record(root)
    with heavy_lock(tmp_path / "state", "n3ds_emu_vs_hw"):
        result = await call(spec, record=str(folder))
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.MAC_BUSY
    assert "n3ds_emu_vs_hw" in result.text and f"pid {__import__('os').getpid()}" in result.text
    assert runner.commands == [] and not (folder / "video-top.mp4").exists()
    again = await call(spec, record=str(folder))  # freed on leaving the with block
    assert again.cls is ResultClass.OK


async def test_refused_disk_low_below_five_gb_or_three_times_the_record(tmp_path, monkeypatch):
    spec, runner, root = rig(tmp_path, free=4 * GB)
    folder = make_record(root)
    result = await call(spec, record=str(folder))
    assert result.reason is Reason.DISK_LOW and result.cls is ResultClass.REFUSED and runner.commands == []
    big, runner2, root2 = rig(tmp_path / "b", free=8 * GB)  # a record of 3 GB wants 9 GB free, more than the 5 GB floor
    folder2 = make_record(root2)
    monkeypatch.setattr(video, "folder_bytes", lambda _f: 3 * GB)
    result2 = await call(big, record=str(folder2))
    assert result2.reason is Reason.DISK_LOW and runner2.commands == []


async def test_refused_record_open_without_a_manifest(tmp_path):
    spec, runner, root = rig(tmp_path)
    folder = make_record(root, manifest=False)
    result = await call(spec, record=str(folder))
    assert result.reason is Reason.RECORD_OPEN and result.cls is ResultClass.REFUSED and runner.commands == []


async def test_failed_video_too_big_when_the_file_reaches_the_bound(tmp_path):
    spec, runner, root = rig(tmp_path, Runner(size=10_000))
    folder = make_record(root)  # 5 jpgs... the bound is the record's size plus 10 percent
    result = await call(spec, record=str(folder))
    assert result.cls is ResultClass.FAILED and result.reason is Reason.VIDEO_TOO_BIG
    assert not list(folder.glob("video-*"))


async def test_ffmpeg_exit_code_fails_and_leaves_no_video(tmp_path):
    spec, _runner, root = rig(tmp_path, Runner(code=1))
    folder = make_record(root)
    result = await call(spec, record=str(folder))
    assert result.cls is ResultClass.FAILED and "exit 1" in result.text and not list(folder.glob("video-*"))


async def test_arguments_paths_and_missing_screens_are_refused(tmp_path):
    spec, runner, root = rig(tmp_path)
    folder = make_record(root)
    outside = make_record(tmp_path / "elsewhere", name="record-9")
    assert (await call(spec, record=str(folder), screen="left")).reason is Reason.BAD_ARGUMENT
    assert (await call(spec, record=str(folder), fps=-1)).reason is Reason.BAD_ARGUMENT
    assert (await call(spec, record=str(folder), fps=61)).reason is Reason.BAD_ARGUMENT
    assert (await call(spec, record=str(folder), fps=True)).reason is Reason.BAD_ARGUMENT
    assert (await call(spec, record=str(outside))).reason is Reason.PATH_POLICY
    assert (await call(spec, record="../elsewhere/record-9")).reason is Reason.PATH_POLICY
    assert (await call(spec, record="record-none")).reason is Reason.PATH_POLICY
    only_top = make_record(root, name="record-2", lines=[{"n": 0, "seq": 1, "kind": "real", "t_s": 0.0, "images": [{"file": "a-top.jpg", "screen": "top"}]}])
    assert (await call(spec, record=str(only_top), screen="bottom")).reason is Reason.SCREEN_ABSENT
    assert runner.commands == []


def test_the_spec_is_local_and_declares_its_reasons(tmp_path):
    spec, _runner, _root = rig(tmp_path)
    assert spec.name == "n3ds_record_video" and spec.kind.value == "local" and not spec.read_only
    assert spec.reasons == {Reason.MAC_BUSY, Reason.DISK_LOW, Reason.VIDEO_TOO_BIG, Reason.RECORD_OPEN}


# ---- the fix round (Opus review of the first build) ---------------------------------------------------------------------
def frame_log(times, still_until=None, step=0.5):
    """Real top frames at ``times``; with ``still_until`` a "same" record every ``step`` s after the last frame."""
    log = [{"n": i, "seq": i + 1, "kind": "real", "t_s": t, "images": [{"file": f"{i:05d}-top.jpg", "screen": "top"}]} for i, t in enumerate(times)]
    t = times[-1]
    while still_until is not None and t + step <= still_until + 1e-9:
        t = round(t + step, 3)
        log.append({"n": len(log), "seq": len(log) + 1, "kind": "same", "t_s": t})
    return log


def test_every_file_line_carries_the_framerate_option_and_30_frames_keep_the_stall(tmp_path):
    """S1: without ``option framerate`` the image demuxer's 1/25 s grid drops fast frames and moves the stall."""
    times = [round(i / 30, 3) for i in range(15)] + [round(14 / 30 + 1.0 + i / 30, 3) for i in range(1, 16)]
    folder = make_record(tmp_path, lines=frame_log(times))
    frames, _ = read_frames(folder, "top")
    text = concat_text(folder, frames).splitlines()
    files = [i for i, line in enumerate(text) if line.startswith("file '")]
    assert len(frames) == 30 and len(files) == 31  # the last file is named again
    assert all(text[i + 1] == "option framerate 1000" for i in files)
    stall = next(f for f in frames if f.duration_s > 1.0)
    assert stall.duration_s == pytest.approx(1.033, abs=0.0006) and sum(f.duration_s > 0.5 for f in frames) == 1
    assert sum(f.duration_s for f in frames) == pytest.approx(times[-1] + video.TAIL_S, abs=0.03)


async def test_a_still_screen_is_not_a_stall_and_a_one_second_gap_is(tmp_path):
    """S2: "same" records every 0.5 s over a 3 s still picture are no stall; a silence of exactly 1.0 s is one."""
    spec, _runner, root = rig(tmp_path)
    still = make_record(root, name="record-still", lines=frame_log([0.0, 0.5], still_until=3.5))
    result = await call(spec, record=str(still))
    assert result.cls is ResultClass.OK and result.data["stalls"] == 0 and result.data["longest_hold_s"] == 3.5 - 0.5 + 0.0
    one = make_record(root, name="record-one", lines=frame_log([0.0, 0.5, 1.5, 2.0]))
    assert (await call(spec, record=str(one))).data["stalls"] == 1  # 0.5 to 1.5 is exactly 1.0 s
    near = make_record(root, name="record-near", lines=frame_log([0.0, 0.5, 1.499, 2.0]))
    assert (await call(spec, record=str(near))).data["stalls"] == 0


async def test_the_reply_carries_the_manifest_missed_records(tmp_path):
    spec, _runner, root = rig(tmp_path)
    folder = make_record(root)
    (folder / "manifest.json").write_text(json.dumps({"status": "complete", "missed_records": 7}), encoding="utf-8")
    result = await call(spec, record=str(folder))
    assert result.data["missed_records"] == 7 and "7 records missed" in result.text


async def test_a_failed_re_encode_keeps_the_old_video(tmp_path):
    """N1: the old video is not deleted before the encode."""
    spec, _runner, root = rig(tmp_path, Runner(code=1))
    folder = make_record(root)
    (folder / "video-top.mp4").write_bytes(b"old")
    assert (await call(spec, record=str(folder))).cls is ResultClass.FAILED
    assert (folder / "video-top.mp4").read_bytes() == b"old" and not list(folder.glob("*.part"))


async def test_the_part_file_is_removed_on_a_cancel_and_on_an_unexpected_raise(tmp_path):
    """N2."""
    import anyio

    class Boom(Runner):
        def __call__(self, command, timeout):
            Path(command[-1]).write_bytes(b"half")
            raise RuntimeError("runner broke")

    spec, _r, root = rig(tmp_path, Boom())
    folder = make_record(root)
    with pytest.raises(RuntimeError):
        await call(spec, record=str(folder))
    assert not list(folder.glob("video-*")) and not list(folder.glob("*.ffconcat"))

    class Slow(Runner):
        def __call__(self, command, timeout):
            Path(command[-1]).write_bytes(b"half")
            import time

            time.sleep(0.3)
            return VideoRun(0, "")

    spec2, _r2, root2 = rig(tmp_path / "c", Slow())
    folder2 = make_record(root2)
    with anyio.move_on_after(0.1) as scope:
        await call(spec2, record=str(folder2))
    assert scope.cancelled_caught
    assert not list(folder2.glob("*.part")) and not (folder2 / "video-top.mp4").exists()
    again = await call(spec2, record=str(folder2))  # the lock was freed by the cancel
    assert again.reason is not Reason.MAC_BUSY


def test_heavy_lock_takes_an_also_busy_check_and_frees_the_lock(tmp_path):
    """N4: K13 adds the pytest / merged-gate check through ``also_busy``; the default adds none."""
    from threeds_mcp.server.results import Refused

    with heavy_lock(tmp_path, "t"):
        pass
    with pytest.raises(Refused) as caught, heavy_lock(tmp_path, "t", also_busy=lambda: "a merged gate is running"):
        pass
    assert caught.value.reason is Reason.MAC_BUSY and "merged gate" in caught.value.text
    with heavy_lock(tmp_path, "t", also_busy=lambda: None):  # the failed check released the lock
        pass


async def test_the_disk_and_size_fix_lines_and_the_text_say_what_to_do(tmp_path):
    """N6."""
    from threeds_mcp.server.fixlines import FIX_LINES

    assert "fps=0" in FIX_LINES[Reason.VIDEO_TOO_BIG][0]
    spec, _runner, _root = rig(tmp_path)
    assert "Apple Silicon" in spec.description and "path_policy" in spec.description and "still screen" in spec.description
