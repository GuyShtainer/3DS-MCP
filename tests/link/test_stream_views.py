"""M8c part B: the contact sheet, watch, record, the stream as a source for the wait tools, and the never-both rule, on the real
console core (the ``fakeconsole`` host tool with its stream switches). The fake serves one connection at a time, so each test
holds only the stream role. Throwaway key, loopback address."""

import json
import threading
import time

import anyio
import pytest

from tests.fakes.screens import make_screen_rig
from tests.link._shared import KEY
from tests.link.test_routing import det
from tests.link.test_stream import wait_until
from threeds_mcp.link import frames, jpegdec, streamview
from threeds_mcp.link.client import LinkTarget, ResultKind, Settled
from threeds_mcp.link.stream import StreamRecord, StreamSession
from threeds_mcp.link.streamhub import StreamHub
from threeds_mcp.screens.image import Pixels
from threeds_mcp.screens.streamtools import build_stream_specs
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Rig:
    def __init__(self, fake, directory, silence=3.0, **ntr):
        self.fake = fake
        self.target = LinkTarget("127.0.0.1", KEY, fake.port)
        self.hub = StreamHub(lambda: self.target, session_factory=lambda t: StreamSession(t, silence_s=silence), **ntr)
        table = RouteTable(lambda: det(), lambda: 0.0)
        table.refresh()
        self.table = table
        self.root = directory / "rec"
        specs = build_stream_specs(self.hub, table, record_root=lambda: self.root, link_target=lambda: self.target)
        self.rig = make_screen_rig(directory, extra_specs=specs, spec_kw={"stream": self.hub})

    async def text(self, tool, **kw):
        return await self.rig.text(tool, **kw)

    async def call(self, tool, **kw):
        return await self.rig.call(tool, **kw)

    def close(self):
        self.hub.stop()


@pytest.fixture
def rig(fake, isolated_env):
    made = []

    def build(*options, **ntr):
        item = Rig(fake(*options), isolated_env, **ntr)
        made.append(item)
        return item

    yield build
    for item in made:
        item.close()


def synthetic(seq, kind="real", arrived=0.0, ref=0):
    if kind == "real":
        return StreamRecord(seq, kind, 1, arrived)
    return StreamRecord(seq, kind, 1, arrived, ref_seq=ref, tick=seq)


# ---- the pure parts -------------------------------------------------------------------------------------------------
def test_same_runs_collapse_into_the_frame_they_follow():
    run = [synthetic(1, "same", 0.1), synthetic(2, arrived=1.0), synthetic(3, "same", 1.5), synthetic(4, "same", 2.0),
           synthetic(5, arrived=2.5), synthetic(6, "stopped", 3.0)]
    got = streamview.segments(run)  # the leading same (a window that began mid-run) and the stopped record belong to no frame
    assert [(s.record.seq, s.same_count, s.held_s) for s in got] == [(2, 2, 1.0), (5, 0, 0.0)]


@pytest.mark.parametrize(("count", "wanted", "expect"), [(3, 6, [0, 1, 2]), (10, 4, [0, 3, 6, 9]), (10, 1, [9]), (10, 2, [0, 9])])
def test_pick_spreads_evenly_and_keeps_first_and_last(count, wanted, expect):
    items = [streamview.Segment(synthetic(i)) for i in range(count)]
    assert [s.record.seq for s in streamview.pick(items, wanted)] == expect


def test_contact_sheet_layout_and_cell_sizes():
    red = Pixels(400, 240, bytes([200, 0, 0]) * (400 * 240))
    half = Pixels(200, 120, bytes([0, 200, 0]) * (200 * 120))
    sheet = streamview.contact_sheet([("top", red), ("top", half), ("top", red), ("top", half)])
    assert (sheet.width, sheet.height) == (3 * 200 + 4 * 4, 2 * 120 + 3 * 4)  # three to a row, both sizes in a 200x120 cell
    px = lambda x, y: tuple(sheet.rgb[(y * sheet.width + x) * 3:][:3])  # noqa: E731
    assert px(4 + 10, 4 + 10) == (200, 0, 0) and px(4 + 200 + 4 + 10, 14) == (0, 200, 0) and px(0, 0) == streamview.BACKGROUND
    assert px(4 + 10, 4 + 120 + 4 + 10) == (0, 200, 0)  # the fourth frame starts the second row
    bottom = streamview.contact_sheet([("bottom", Pixels(320, 240, bytes(3) * (320 * 240)))])
    assert (bottom.width, bottom.height) == (160 + 8, 120 + 8)
    with pytest.raises(ValueError):
        streamview.contact_sheet([])


# ---- watch, record, sheet from a run --------------------------------------------------------------------------------
async def test_watch_gives_one_sheet_with_the_same_runs_collapsed(rig):
    r = rig("--stream", "--stream-still", "3")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    assert wait_until(lambda: r.hub.session.counts["same"] >= 1)  # the picture is still: same records follow the last frame
    result = await r.call("n3ds_watch", seconds=2, max_frames=2)
    assert any(getattr(b, "type", "") == "image" for b in result.content), result.content
    body = next(b.text for b in result.content if getattr(b, "type", "") == "text")
    assert body.startswith("OK") and "contact sheet of" in body, body
    data = json.loads(body[body.index("{"):])
    assert data["same_records"] >= 1 and data["shown"] == len(data["frames"]) <= 2
    assert data["frames"][0]["same_after"] >= 1 and data["frames"][0]["held_s"] > 0  # the still run is one frame, counted
    assert data["path"].startswith(str(r.root)) and len(data["frames"]) >= 1


async def test_record_writes_the_jpeg_bytes_as_they_came_and_a_line_for_every_record(rig):
    r = rig("--stream", "--stream-still", "2")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    text = await r.text("n3ds_record", seconds=2)
    assert text.startswith("OK"), text
    folder = next(r.root.glob("record-*"))
    manifest = json.loads((folder / "manifest.json").read_text())
    lines = [json.loads(t) for t in (folder / "records.jsonl").read_text().splitlines()]
    assert manifest["status"] == "complete" and manifest["real_frames"] >= 1 and manifest["same_records"] >= 1
    assert len(lines) == manifest["real_frames"] + manifest["same_records"]
    assert {line["kind"] for line in lines} == {"real", "same"}  # the still run is in the clip as records, not as copies
    ring = {rec.seq: rec for rec in r.hub.session.records() if rec.kind == "real"}
    real = next(line for line in lines if line["kind"] == "real")
    image = real["images"][0]
    assert (folder / image["file"]).read_bytes() == ring[real["seq"]].jpegs[0]  # not decoded, not changed
    assert (folder / image["file"]).read_bytes()[:2] == b"\xff\xd8"
    sheet, info = streamview.sheet_from_run(folder, max_frames=2)  # a contact sheet from the recorded run
    assert sheet.width >= 200 and len(info) <= 2 and info[0]["seq"] == real["seq"]
    with pytest.raises(ValueError):
        streamview.sheet_from_run(folder, screen="bottom")


async def test_a_dropped_connection_mid_record_fails_and_keeps_what_was_written(rig):
    r = rig("--stream")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    killer = threading.Timer(1.2, lambda: (r.fake.proc.kill(), r.fake.proc.wait(timeout=5)))
    killer.start()
    started = time.monotonic()
    text = await r.text("n3ds_record", seconds=20)
    killer.cancel()
    assert text.startswith("FAILED") and "stream_lost" in text and "ended early" in text, text
    assert time.monotonic() - started < 10  # it did not sit out the 20 s
    folder = next(r.root.glob("record-*"))
    manifest = json.loads((folder / "manifest.json").read_text())
    assert manifest["status"] == "lost" and manifest["real_frames"] >= 1
    assert len(list(folder.glob("*.jpg"))) == manifest["jpeg_files"] >= 1
    after = await r.text("n3ds_screen")  # a dead stream is not a picture, and not silently a SHOT either
    assert after.startswith("FAILED") and "stream_lost" in after, after
    assert (await r.text("n3ds_watch", seconds=1)).startswith("FAILED")
    assert (await r.text("n3ds_stream_stop")).startswith("OK")


async def test_watch_and_record_need_a_stream(rig):
    r = rig("--stream")
    for tool in ("n3ds_watch", "n3ds_record"):
        assert (await r.text(tool)).startswith("REFUSED no_stream")
    for tool, kw in (("n3ds_watch", {"seconds": 0}), ("n3ds_watch", {"max_frames": 13}), ("n3ds_record", {"seconds": 301})):
        assert (await r.text(tool, **kw)).startswith("REFUSED bad_argument"), (tool, kw)


# ---- n3ds_screen: the stream, and the SHOT without one ---------------------------------------------------------------
async def test_screen_reads_the_stream_then_shoots_when_none_runs(rig):
    r = rig("--stream", "--fmt", "2")
    assert (await r.text("n3ds_screen")).startswith("OK") and r.fake.proc.poll() is None
    assert (await r.text("n3ds_stream_start", quality="best")).startswith("OK")
    assert (await r.text("n3ds_stream_start")).startswith("REFUSED stream_running")
    text = await r.text("n3ds_screen", scale=2)
    assert text.startswith("OK") and '"source": "stream"' in text and '"inline_scale": 2' in text, text
    assert (await r.text("n3ds_stream_stop")).startswith("OK")
    again = await r.text("n3ds_screen")  # the stream is idle again: the SHOT road
    assert again.startswith("OK") and '"source": "shot"' in again, again


# ---- the wait tools on the stream -------------------------------------------------------------------------------------
async def test_wait_for_change_ends_on_a_stream_frame(rig):
    r = rig("--stream")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    text = await r.text("n3ds_wait_for_change", region=[0, 0, 100, 100], timeout=12, threshold=0.5)
    assert text.startswith("OK") and "the region changed" in text, text
    assert r.hub.session.counts["real"] >= 2 and r.fake.proc.poll() is None  # no shot was taken: the stream connection is the only one


async def test_wait_for_change_on_a_still_stream_times_out_as_failed_not_ok(rig):
    r = rig("--stream", "--stream-still", "0")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    text = await r.text("n3ds_wait_for_change", region=[0, 0, 100, 100], timeout=2, threshold=0.5)
    assert text.startswith("FAILED") and "deadline" in text, text


async def test_a_stream_that_dies_mid_wait_ends_the_wait_as_failed(rig):
    r = rig("--stream", "--stream-still", "0")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    killer = threading.Timer(1.0, lambda: (r.fake.proc.kill(), r.fake.proc.wait(timeout=5)))
    killer.start()
    text = await r.text("n3ds_wait_for_change", region=[0, 0, 100, 100], timeout=12, threshold=0.5)
    killer.cancel()
    assert text.startswith("FAILED") and "stream_lost" in text, text  # the road was fixed at the start: no fallback to shots


async def test_with_the_stream_gone_the_wait_tool_takes_its_old_road(rig):
    r = rig("--stream")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    assert (await r.text("n3ds_stream_stop")).startswith("OK")
    text = await r.text("n3ds_wait_for_change", region=[0, 0, 10, 10], timeout=2)  # no stream: the shot road, which needs a context
    assert text.startswith("REFUSED"), text


# ---- never both streams ------------------------------------------------------------------------------------------------
async def test_the_two_streams_never_run_together(rig):
    started = []
    r = rig("--stream", ntr_starter=lambda: (started.append(1), Settled(ResultKind.OK, "ok", "console_reply", ""))[1])
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    assert (await r.text("n3ds_stream_start", source="ntr")).startswith("REFUSED stream_running") and not started
    assert (await r.text("n3ds_stream_stop")).startswith("OK")
    assert (await r.text("n3ds_stream_start", source="ntr")).startswith("OK") and started == [1]
    assert (await r.text("n3ds_stream_start")).startswith("REFUSED ntr_running")  # nothing sent: the fake saw no new connection
    assert (await r.text("n3ds_stream_stop")).startswith("OK")
    assert (await r.text("n3ds_stream_start")).startswith("OK")


async def test_ntr_without_a_receiver_is_refused(rig):
    r = rig("--stream")
    assert (await r.text("n3ds_stream_start", source="ntr")).startswith("REFUSED link_unsupported")
    assert (await r.text("n3ds_stream_start", max_fps=300)).startswith("REFUSED bad_argument")
    assert (await r.text("n3ds_stream_start", pin_rungs=[7])).startswith("REFUSED bad_argument")


# ---- the review fixes (M8c follow-up) -----------------------------------------------------------------------------------
async def test_watch_and_record_on_a_stalled_stream_are_stale_never_ok(rig, monkeypatch):
    monkeypatch.setattr(streamview, "STOP_NOTE_S", 0.0)  # no wait for the console's note (test_live_view.py): this fake closes at 3 s
    r = rig("--stream", "--stream-stall-after", "1", "--stream-stall-for", "9000", silence=20.0)
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    assert wait_until(lambda: r.hub.session.counts["real"] >= 1)
    text = await r.text("n3ds_watch", seconds=6)  # falls into the gap inside the window
    assert text.startswith("FAILED") and "stale_frame" in text and "contact sheet" not in text, text
    again = await r.text("n3ds_watch", seconds=2)  # starts on a frame that is already old
    assert again.startswith("FAILED") and "stale_frame" in again, again
    assert (await r.text("n3ds_screen")).startswith("FAILED")  # the same rule as n3ds_screen
    rec = await r.text("n3ds_record", seconds=3)
    assert rec.startswith("FAILED") and "stale_frame" in rec, rec
    folder = next(r.root.glob("record-*"))
    assert json.loads((folder / "manifest.json").read_text())["status"] == "stale"


async def test_settle_completes_when_the_picture_comes_to_rest(rig):
    r = rig("--stream", "--stream-still", "8", "--stream-load", "300")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    text = await r.text("n3ds_wait_for_change", region=[0, 0, 400, 240], timeout=10, threshold=0.3, settle=True)
    assert text.startswith("OK") and "settled" in text, text
    assert r.hub.session.counts["same"] >= 1


async def test_wait_for_reads_the_stream(rig, isolated_env):
    from threeds_mcp.config import state_dir  # noqa: PLC0415
    from threeds_mcp.screens.image import Region  # noqa: PLC0415
    from threeds_mcp.screens.templates import TemplateStore  # noqa: PLC0415

    r = rig("--stream", "--stream-still", "0")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    got = r.hub.session.screen(("top",)).value.pixels["top"]
    region = Region.parse([0, 0, 40, 40], "top")
    TemplateStore(state_dir() / "templates").save("corner", "top", region, got.crop(region))
    text = await r.text("n3ds_wait_for", template="corner", timeout=8)
    assert text.startswith("OK") and "seen" in text, text
    assert r.fake.proc.poll() is None


async def test_stream_stop_passes_a_latch_and_ends_the_stream(rig):
    r = rig("--stream")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    r.rig.harness.gate.memory_latch = "a test latch"
    assert "REFUSED latch_set" in await r.text("n3ds_stream_start")  # CONSOLE tools are refused under the latch
    assert (await r.text("n3ds_stream_stop")).startswith("OK")  # SAFETY: it passes
    assert r.hub.session.state == "idle" and r.hub.live() is None


async def test_both_screens_need_both_and_a_top_stream_leaves_the_bottom_to_the_shot_road(rig):
    r = rig("--stream", "--stream-still", "0")
    assert (await r.text("n3ds_stream_start", screens="both")).startswith("OK")
    session = r.hub.session
    assert wait_until(lambda: session.counts["real"] >= 1)
    assert session.screen(("top", "bottom")).kind is ResultKind.OK
    with session._cond:  # what rung 6 leaves: the top screen only
        session._latest_by.pop("bottom")
    absent = session.screen(("top", "bottom"))
    assert (absent.kind, absent.code) == (ResultKind.FAILED, "screen_absent")
    assert session.screen(("top",)).kind is ResultKind.OK
    assert (await r.text("n3ds_stream_stop")).startswith("OK")
    assert (await r.text("n3ds_stream_start", screens="top")).startswith("OK")
    text = await r.text("n3ds_wait_for_change", screen="bottom", region=[0, 0, 10, 10], timeout=2)
    assert text.startswith("REFUSED") and "screen_absent" not in text, text  # the shot road, which needs a context



# ---- the second review round (M8c re-check: S6, N11 to N13, S4) ---------------------------------------------------------
async def test_a_stop_behind_a_start_in_progress_is_refused_and_sends_nothing(rig):
    r = rig("--stream")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    holder_ready, release = threading.Event(), threading.Event()

    def hold():  # a start that is still connecting holds the hub lock
        with r.hub._lock:
            holder_ready.set()
            release.wait(30)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert holder_ready.wait(5)
        began = time.monotonic()
        text = await r.text("n3ds_stream_stop")
        assert time.monotonic() - began < 3.0 and text.startswith("REFUSED start_in_progress"), text
        assert r.hub.live() is not None  # nothing was sent: the fake's stream still runs
    finally:
        release.set()
        thread.join()
    assert (await r.text("n3ds_stream_stop")).startswith("OK") and r.hub.live() is None


async def test_record_keeps_the_start_checks_own_code(rig, monkeypatch):
    r = rig("--stream", "--stream-still", "0")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    session = r.hub.session
    assert wait_until(lambda: session.counts["real"] >= 1)
    monkeypatch.setattr(session, "screen", lambda *a, **k: Settled(ResultKind.FAILED, "stream_lost", "stream", "the stream was lost"))
    text = await r.text("n3ds_record", seconds=2)
    assert text.startswith("FAILED") and "stream_lost" in text and "stale_frame" not in text, text
    folder = next(r.root.glob("record-*"))
    assert json.loads((folder / "manifest.json").read_text())["status"] == "lost"


async def test_watch_on_a_screen_the_stream_did_not_ask_for_is_refused_at_once(rig):
    r = rig("--stream")
    assert (await r.text("n3ds_stream_start", screens="top")).startswith("OK")
    began = time.monotonic()
    text = await r.text("n3ds_watch", screen="bottom", seconds=5)
    assert text.startswith("REFUSED screen_absent") and time.monotonic() - began < 2.0, text


async def test_follow_measures_quiet_time_on_the_session_clock():
    class Fast:
        def real(self, seconds):
            return seconds / 100.0

    class Quiet:
        stale_s = 2.0  # clock seconds: 0.02 real seconds on the fast clock
        state = "running"

        def __init__(self):
            self._clock = Fast()

        def real(self, seconds):
            return self._clock.real(seconds)

        def quiet_s(self):
            return 0.0

        def records(self):
            return []

        def wait_for_record(self, after, timeout):
            time.sleep(timeout)
            return None

    began = time.monotonic()
    assert streamview.follow(Quiet(), 5.0, lambda record: None) == "stale"
    assert time.monotonic() - began < 1.0  # 0.02 real seconds, not the 2 real seconds a mixed-up unit would wait


async def test_screen_without_a_stream_keeps_the_routes_own_refusal(rig):
    r = rig("--stream")
    r.table._detector = lambda: det("stock", "not_paired")
    r.table.refresh()
    text = await r.text("n3ds_screen")
    assert text.startswith("REFUSED link_not_paired"), text


# ---- N4 and N5 (M8c re-check) ---------------------------------------------------------------------------------------------
class _Ring:
    """A session stand-in: ``wait_for_record`` hands out the scripted records in order (seqs may skip)."""

    stale_s = 2.0
    state = "running"

    def __init__(self, items):
        self.items = list(items)

    def real(self, seconds):
        return seconds

    def quiet_s(self):
        return 0.0

    def records(self):
        return []

    def wait_for_record(self, after, timeout):
        for item in self.items:
            if item.seq > after:
                return item
        time.sleep(min(timeout, 0.05))
        return None


def test_follow_reports_a_seq_gap_and_the_record_writer_notes_it(tmp_path):
    items = [synthetic(0), synthetic(1, "same", 0.1), synthetic(5, "same", 0.2), synthetic(6, "same", 0.3)]
    writer = streamview.RecordWriter(tmp_path / "rec")
    seen = []
    streamview.follow(_Ring(items), 0.3, lambda r: (seen.append(r.seq), writer.add(r)), writer.note_gap)
    writer.finish("done")
    assert seen == [0, 1, 5, 6]
    lines = [json.loads(t) for t in (tmp_path / "rec" / "records.jsonl").read_text().splitlines()]
    gaps = [ln for ln in lines if ln["kind"] == "gap"]
    assert gaps == [{"n": 2, "kind": "gap", "first_seq": 2, "last_seq": 4, "missed": 3}]
    manifest = json.loads((tmp_path / "rec" / "manifest.json").read_text())
    assert manifest["missed_records"] == 3 and manifest["seq_gaps"] == [{"first_seq": 2, "last_seq": 4}]


def test_a_gapless_run_notes_no_gap(tmp_path):
    writer = streamview.RecordWriter(tmp_path / "rec")
    streamview.follow(_Ring([synthetic(0), synthetic(1, "same"), synthetic(2, "same")]), 0.2, writer.add, writer.note_gap)
    writer.finish("complete")
    manifest = json.loads((tmp_path / "rec" / "manifest.json").read_text())
    assert manifest["missed_records"] == 0 and manifest["seq_gaps"] == []


def test_segment_collector_keeps_real_frames_only():
    got = streamview.SegmentCollector()
    for rec in [synthetic(0, "same", 0.0), synthetic(1, "real", 1.0), synthetic(2, "same", 1.5), synthetic(3, "same", 2.0), synthetic(4, "real", 3.0)]:
        got.add(rec)
    assert [s.record.seq for s in got.segments] == [1, 4] and got.real == 2 and got.same == 3
    assert [(s.same_count, s.held_s) for s in got.segments] == [(2, 1.0), (0, 0.0)]
    assert got.first_arrived == 0.0
    assert not hasattr(got, "records") and len(got.segments) == got.real  # no same record is held
