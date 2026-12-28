"""The screens window's side of the server (mcp-358): the newest picture of each screen as a file while a stream runs, the
defaults of a "both" stream, and the console's own stop reason in ``n3ds_record`` / ``n3ds_watch``. Fake consoles only."""

import json
import os
import stat
import struct
import threading
import time

import pytest

from tests.link._shared import KEY
from tests.link.scripted import ScriptedConsole
from tests.link.test_stream import _real_payload, wait_until
from tests.link.test_stream_views import Rig
from threeds_mcp.link import frames
from threeds_mcp.link.client import LinkTarget, ResultKind
from threeds_mcp.link.stream import StreamSession
from threeds_mcp.link.streamhub import StreamHub

pytestmark = pytest.mark.anyio
BOTH = frames.SCREEN_TOP | frames.SCREEN_BOTTOM


@pytest.fixture
def anyio_backend():
    return "asyncio"


def hub_for(port, live_dir):
    return StreamHub(lambda: LinkTarget("127.0.0.1", KEY, port), live_dir=live_dir,
                     session_factory=lambda t: StreamSession(t, silence_s=20.0))  # fmt: skip


def pictures(folder):
    return sorted(p.name for p in folder.glob("*.jpg*"))


def test_each_new_frame_replaces_the_file_of_its_screen_and_stop_removes_them(fake, tmp_path):
    folder = tmp_path / "state" / "live"
    folder.mkdir(parents=True, mode=0o755)
    hub = hub_for(fake("--stream").port, folder)
    try:
        assert hub.start(screens=BOTH).kind is ResultKind.OK
        assert wait_until(lambda: pictures(folder) == ["bottom.jpg", "top.jpg"]), pictures(folder)
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        assert stat.S_IMODE((folder / "top.jpg").stat().st_mode) == 0o600
        first = (folder / "top.jpg").read_bytes()
        assert first[:2] == b"\xff\xd8"
        assert wait_until(lambda: (folder / "top.jpg").read_bytes() != first)  # a later frame took its place
        sent = {record.jpegs[0] for record in hub.session.records() if record.kind == "real"}
        assert wait_until(lambda: (folder / "top.jpg").read_bytes() in sent)  # the bytes as the console sent them
    finally:
        hub.stop()
    assert wait_until(lambda: pictures(folder) == []), pictures(folder)


def test_a_still_picture_keeps_the_files_time_fresh(fake, tmp_path):
    folder = tmp_path / "live"
    hub = hub_for(fake("--stream", "--stream-still", "0").port, folder)
    try:
        assert hub.start().kind is ResultKind.OK
        assert wait_until(lambda: pictures(folder) == ["top.jpg"])
        os.utime(folder / "top.jpg", (0, 0))
        assert wait_until(lambda: (folder / "top.jpg").stat().st_mtime > 0)  # a "same" record: the picture is current
    finally:
        hub.stop()


def test_a_dropped_stream_removes_the_files(tmp_path):
    folder = tmp_path / "live"
    gone = threading.Event()

    def scenario(conn):
        conn.read_frame()  # STREAM_START
        conn.ok()
        conn.send(frames.T_FRAME, _real_payload(), 0)
        gone.wait(10.0)  # then the connection ends without a word

    console = ScriptedConsole(KEY, scenario)
    hub = hub_for(console.port, folder)
    try:
        assert hub.start().kind is ResultKind.OK
        assert wait_until(lambda: pictures(folder) == ["top.jpg"])
        gone.set()
        assert wait_until(lambda: hub.session.state == "lost")
        assert wait_until(lambda: pictures(folder) == []), pictures(folder)
    finally:
        hub.stop()
        console.stop()


def test_a_slow_disk_does_not_delay_the_frames(fake, tmp_path, monkeypatch):
    folder = tmp_path / "live"
    release, held = threading.Event(), threading.Event()
    real_replace = os.replace

    def slow(source, target, **kw):
        if str(target).endswith(".jpg"):
            held.set()
            release.wait(30.0)
        return real_replace(source, target, **kw)

    monkeypatch.setattr("threeds_mcp.link.livefiles.os.replace", slow)
    hub = hub_for(fake("--stream").port, folder)
    try:
        assert hub.start().kind is ResultKind.OK
        assert held.wait(10.0)  # a write hangs on the disk
        before = hub.session.counts["real"]
        assert wait_until(lambda: hub.session.counts["real"] >= before + 5), hub.session.counts
        began = time.monotonic()
        assert hub.stop().kind is ResultKind.OK
        assert time.monotonic() - began < 4.0  # a stop does not wait for the disk either
    finally:
        release.set()
        hub.stop()
    assert wait_until(lambda: pictures(folder) == []), pictures(folder)  # the late write is removed too


@pytest.mark.parametrize(
    ("kwargs", "max_fps", "pin"),
    [
        ({"screens": "both"}, 8, 1 << 6),
        ({"screens": "both", "scale": 2}, 10, 1 << 6),
        ({"screens": "both", "max_fps": 0}, 0, 1 << 6),
        ({"screens": "both", "max_fps": 20, "pin_rungs": [2]}, 20, 1 << 2),
        ({"screens": "both", "pin_rungs": []}, 8, 0),
        ({"screens": "top"}, 0, 0),
        ({"screens": "bottom", "scale": 2}, 0, 0),
    ],
)
async def test_the_defaults_of_a_stream_of_both_screens(fake, isolated_env, kwargs, max_fps, pin):
    rig = Rig(fake("--stream"), isolated_env)
    asked = {}
    real = rig.hub.start
    rig.hub.start = lambda source, **kw: asked.update(kw) or real(source, **kw)
    try:
        assert (await rig.text("n3ds_stream_start", **kwargs)).startswith("OK")
    finally:
        rig.close()
    assert (asked["max_fps"], asked["pin"]) == (max_fps, pin)


def gives_up_after_3_s(conn):
    """One frame, then nothing until the console's own 3 s no-frame stop: its record names the reason (replaced 37)."""
    conn.read_frame()  # STREAM_START
    conn.ok()
    conn.send(frames.T_FRAME, _real_payload(), 0)
    time.sleep(3.0)
    conn.send(frames.T_FRAME, struct.pack("<HI", frames.ErrorCode.TOO_BIG, (3 << 24) | 37), frames.STREAM_F_STOPPED)
    time.sleep(3.0)


@pytest.mark.parametrize("tool", ["n3ds_record", "n3ds_watch"])
async def test_record_and_watch_give_the_consoles_own_stop_reason_not_stale(isolated_env, tool):
    console = ScriptedConsole(KEY, gives_up_after_3_s)
    rig = Rig(console, isolated_env, silence=20.0)
    try:
        assert (await rig.text("n3ds_stream_start")).startswith("OK")
        assert wait_until(lambda: rig.hub.session.counts["real"] >= 1)
        text = await rig.text(tool, seconds=8)
        assert text.startswith("FAILED") and "stream_stopped" in text and "replaced 37" in text, text
        assert "stale_frame" not in text, text
        if tool == "n3ds_record":
            manifest = json.loads((next(rig.root.glob("record-*")) / "manifest.json").read_text())
            assert manifest["status"] == "stopped" and "replaced 37" in manifest["cause"], manifest
    finally:
        rig.close()
        console.stop()


@pytest.mark.parametrize("resumes", [False, True])
async def test_a_gap_with_no_stop_from_the_console_is_still_stale(isolated_env, resumes):
    """Silent past the wait for the console's note, or pictures again after a gap over 2 s: never passed off as a full window."""
    done = threading.Event()

    def scenario(conn):
        conn.read_frame()  # STREAM_START
        conn.ok()
        conn.send(frames.T_FRAME, _real_payload(), 0)
        if resumes:
            time.sleep(2.8)
            conn.send(frames.T_FRAME, _real_payload(), 0)
        done.wait(15.0)

    console = ScriptedConsole(KEY, scenario)
    rig = Rig(console, isolated_env, silence=20.0)
    try:
        assert (await rig.text("n3ds_stream_start")).startswith("OK")
        assert wait_until(lambda: rig.hub.session.counts["real"] >= 1)
        text = await rig.text("n3ds_record", seconds=8)
        assert text.startswith("FAILED") and "stale_frame" in text, text
    finally:
        done.set()
        rig.close()
        console.stop()
