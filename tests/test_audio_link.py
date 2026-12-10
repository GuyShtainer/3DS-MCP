"""SW-2b (mcp-336): ``n3ds_audio_capture(input="link")`` on a fake sound source (SOUND-WIFI-PLAN SW-2b, L1-L11).

Fails on main: the tool has no ``input="link"``, no ``mode``, no ``sound_source``, and ``capture_locks`` no ``link`` lock.
No real ffmpeg: the autouse fixture makes ``subprocess`` inside ``screens/audio.py`` raise.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes import sound as fake
from tests.fakes.sound import Clock, FakeSoundSource, chunk, start_answer, tone, two_second_chunks
from threeds_mcp.appprobe.transport_files import ProbeFailed
from threeds_mcp.screens import audio
from threeds_mcp.screens.audio import build_audio_tools, capture_locks
from threeds_mcp.server.results import Reason, ResultClass, Refused, Unknown

pytestmark = pytest.mark.anyio
RATE = fake.RATE
BLOCK = RATE // 10  # 100 ms; 2 s is 20 blocks, so a block never straddles a chunk edge


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _boom(*_a, **_k):
    raise AssertionError("ffmpeg must not run for the link input")


@pytest.fixture(autouse=True)
def no_real_ffmpeg(monkeypatch):
    monkeypatch.setattr(audio, "subprocess", SimpleNamespace(run=_boom, Popen=_boom, DEVNULL=-3, PIPE=-1, TimeoutExpired=TimeoutError))


def rig(tmp_path: Path, source: FakeSoundSource | None):
    clock = Clock()
    console = SimpleNamespace(run=SimpleNamespace(current=lambda: None), console_id="n1")
    spec = build_audio_tools(console, platform="darwin", directory=lambda: tmp_path, sound_source=source, sleep=clock.sleep, mono=clock)[0]
    return spec


async def call(spec, **kw):
    kw.setdefault("input", "link")
    return await spec.fn(SimpleNamespace(), **kw)


# ---- L1 -------------------------------------------------------------------------------------------------------------
async def test_l1_a_tone_reads_1_khz(tmp_path):
    src = FakeSoundSource(two_second_chunks(tone(4)))
    res = await call(rig(tmp_path, src), seconds=4)
    assert res.cls is ResultClass.OK
    assert res.data["input"] == "link" and res.data["mode"] == "mono" and res.data["rate"] == RATE and res.data["sound_seen"] is True
    assert abs(res.data["frequency_hz"] - 1000) < 20 and res.data["gaps"] == 0 and res.data["coverage"] == 1.0
    assert src.starts == [("probeapp", 4, "mono")] and src.stock_calls == 0 and src.closed == 1
    assert list(tmp_path.glob("audio-*.wav")) or list(tmp_path.rglob("audio-*.wav"))


# ---- L2 -------------------------------------------------------------------------------------------------------------
async def test_l2_starve_gives_seven_gaps_and_a_ran_dry_match(tmp_path):
    starved = tuple(range(2, 30, 4))  # 7 silent blocks of 100 ms inside 4 s of tone
    src = FakeSoundSource(two_second_chunks(tone(4, starve=starved, block=BLOCK), dry=(0, 7)))
    res = await call(rig(tmp_path, src), seconds=4)
    assert res.cls is ResultClass.OK and res.data["gaps"] == 7
    assert res.data["ndsp_dry_before"] == 0 and res.data["ndsp_dry_after"] == 7 and "(+7)" in res.text and "gaps heard 7" in res.text
    assert res.data["gap_check"] == "ok" and res.data["gaps_inconclusive"] == 0


# ---- L3 / L3b -------------------------------------------------------------------------------------------------------
async def test_l3_a_lost_chunk_is_a_link_gap_not_an_audio_gap(tmp_path):
    files = two_second_chunks(tone(6))
    del files[1]
    res = await call(rig(tmp_path, FakeSoundSource(files)), seconds=6)
    assert res.cls is ResultClass.OK and res.data["gaps"] == 0 and res.data["gaps_inconclusive"] == 0
    assert 1990 <= res.data["link_gap_ms"] <= 2010 and ":lost" in res.data["link_gap_list_ms"] and res.data["gap_check"] == "ok"
    assert res.data["coverage"] < 0.7 and "partial" in res.text


async def test_l3_an_audio_gap_touching_a_hole_is_inconclusive(tmp_path):
    files = two_second_chunks(tone(6, starve=(19,), block=BLOCK))  # the last 100 ms of chunk 0 are silent
    del files[1]
    res = await call(rig(tmp_path, FakeSoundSource(files)), seconds=6)
    assert res.cls is ResultClass.OK and res.data["gaps"] == 0 and res.data["gaps_inconclusive"] == 1
    assert res.data["gap_check"] == "inconclusive" and "inconclusive" in res.text


async def test_l3b_a_ring_overrun_over_a_starve_gap_leaves_the_gap_counted(tmp_path):
    per = 2 * RATE
    body = tone(2)
    files = {0: chunk(0, body, tick_ms=0), 1: chunk(1, tone(2, offset=per), flags=fake.TAP, tick_ms=2500),
             2: chunk(2, [], flags=fake.LAST, tick_ms=4500)}
    res = await call(rig(tmp_path, FakeSoundSource(files)), seconds=4.5)
    assert res.cls is ResultClass.OK and res.data["ring_overruns"] == 1 and "2000+" in res.data["tap_gap_list_ms"]
    assert res.data["gaps"] == 1 and res.data["gaps_inconclusive"] == 0 and res.data["gap_check"] == "ok"


# ---- L4 -------------------------------------------------------------------------------------------------------------
async def test_l4_no_chunk_after_started_is_unknown_sound_none_received(tmp_path):
    src = FakeSoundSource({})
    with pytest.raises(Unknown) as caught:  # the gate turns a raised Unknown into the latch
        await call(rig(tmp_path, src), seconds=4)
    assert caught.value.reason is Reason.SOUND_NONE_RECEIVED and src.closed == 1


async def test_l4_an_end_chunk_alone_is_ok_with_no_sound_seen(tmp_path):
    src = FakeSoundSource({0: chunk(0, [], flags=fake.LAST, tick_ms=0)})
    res = await call(rig(tmp_path, src), seconds=4)
    assert res.cls is ResultClass.OK and res.data["sound_seen"] is False and "no sound" in res.text


def test_l4_the_reason_is_unknown_class_in_the_ledger():
    from threeds_mcp.server import fixlines

    assert fixlines.FIX_LINES[Reason.SOUND_NONE_RECEIVED][1] == frozenset({ResultClass.UNKNOWN})


# ---- L5 -------------------------------------------------------------------------------------------------------------
async def test_l5_the_tap_absent_is_refused(tmp_path):
    src = FakeSoundSource(answer=start_answer(status=1))
    res = await call(rig(tmp_path, src), seconds=4)
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.SOUND_TAP_ABSENT and src.gets == []
    old = FakeSoundSource(start_error=Refused(Reason.PROBE_ABI, "ABI 1.3"))
    res = await call(rig(tmp_path, old), seconds=4)
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.SOUND_TAP_ABSENT


async def test_l5_a_capture_started_before_any_sound_is_ok(tmp_path):
    files = {0: chunk(0, [], flags=fake.LAST, tick_ms=0)}
    res = await call(rig(tmp_path, FakeSoundSource(files)), seconds=3)
    assert res.cls is ResultClass.OK and res.data["sound_seen"] is False  # M3


# ---- L6 -------------------------------------------------------------------------------------------------------------
async def test_l6_stereo_is_refused_with_the_debugger_on_or_byte_111_unreadable(tmp_path):
    for kw in ({"debugger": True}, {"status_unreadable": True}):
        src = FakeSoundSource(**kw)
        res = await call(rig(tmp_path, src), seconds=4, mode="stereo")
        assert res.cls is ResultClass.REFUSED and res.reason is Reason.SOUND_RATE_TOO_HIGH and src.starts == []
        res = await call(rig(tmp_path, FakeSoundSource(**kw)), seconds=4, mode="full")
        assert res.reason is Reason.SOUND_RATE_TOO_HIGH


async def test_l6_with_only_input_redirection_on_stereo_runs(tmp_path):
    pairs = [s for s in tone(4) for _ in (0, 1)]
    per = 2 * RATE * 2
    files = {n: chunk(n, pairs[at : at + per], channels=2, tick_ms=at / 2 * 1000 / RATE) for n, at in enumerate(range(0, len(pairs), per))}
    files[len(files)] = chunk(len(files), [], channels=2, flags=fake.LAST, tick_ms=4000)
    src = FakeSoundSource(files, answer=start_answer(channels=2))
    res = await call(rig(tmp_path, src), seconds=4, mode="stereo")
    assert res.cls is ResultClass.OK and res.data["channels"] == 2 and res.data["mode"] == "stereo" and src.starts[0][2] == "stereo"
    assert abs(res.data["frequency_hz"] - 1000) < 20


# ---- L7 -------------------------------------------------------------------------------------------------------------
async def test_l7_a_second_link_capture_of_the_console_is_audio_busy_and_a_cable_capture_is_not(tmp_path):
    with capture_locks(tmp_path, "n1", link=True):
        src = FakeSoundSource(two_second_chunks(tone(2)))
        res = await call(rig(tmp_path, src), seconds=2)
        assert res.cls is ResultClass.REFUSED and res.reason is Reason.AUDIO_BUSY and src.starts == []
        with capture_locks(tmp_path, "n1"):  # the cable takes audio.lock, and the second stream slot
            pass
        with capture_locks(tmp_path, "n2", link=True):  # another console's link capture
            pass
    with capture_locks(tmp_path, "n1"):  # the cable holds audio.lock: a link capture still runs
        res = await call(rig(tmp_path, FakeSoundSource(two_second_chunks(tone(2)))), seconds=2)
        assert res.cls is ResultClass.OK


# ---- L8 -------------------------------------------------------------------------------------------------------------
async def test_l8_300_s_is_accepted_and_300_5_is_bad_argument(tmp_path):
    src = FakeSoundSource(answer=start_answer(status=1))
    res = await call(rig(tmp_path, src), seconds=300)
    assert res.reason is Reason.SOUND_TAP_ABSENT and src.starts == [("probeapp", 300, "mono")]  # it got as far as the start
    res = await call(rig(tmp_path, src), seconds=300.5)
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.BAD_ARGUMENT
    res = await call(rig(tmp_path, src), seconds=5, input="room")
    assert res.reason is not Reason.BAD_ARGUMENT or "input" not in res.text
    assert (await call(rig(tmp_path, src), seconds=5, mode="loud")).reason is Reason.BAD_ARGUMENT
    assert (await call(rig(tmp_path, src), seconds=5, input="cable", mode="stereo")).reason is Reason.BAD_ARGUMENT


# ---- L9 -------------------------------------------------------------------------------------------------------------
async def test_l9_the_link_down_before_the_start_is_refused_and_nothing_is_sent(tmp_path):
    src = FakeSoundSource(two_second_chunks(tone(4)), up=False)
    res = await call(rig(tmp_path, src), seconds=4)
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.LINK_UNREACHABLE
    assert src.starts == [] and src.gets == [] and src.stock_calls == 0


async def test_l9_the_link_lost_before_the_first_chunk_with_no_stop_delivered_is_unknown_and_latches(tmp_path):
    """M4: the start was delivered, so the console captures; REFUSED ("nothing was sent") was false and never latched."""
    src = FakeSoundSource(two_second_chunks(tone(4)), die_after_gets=0, stop_fails=True)
    with pytest.raises(Unknown) as caught:
        await call(rig(tmp_path, src), seconds=4)
    assert caught.value.reason is Reason.SOUND_NONE_RECEIVED and src.stops == []


async def test_l9_the_link_lost_before_the_first_chunk_with_the_stop_delivered_is_failed(tmp_path):
    src = FakeSoundSource(two_second_chunks(tone(4)), die_after_gets=0)
    res = await call(rig(tmp_path, src), seconds=4)
    assert res.cls is ResultClass.FAILED and res.reason is Reason.SOUND_STARTED_SILENT and src.stops == ["probeapp"]


async def test_l9_the_link_lost_mid_capture_is_ok_partial_with_link_gaps_cause_link(tmp_path):
    src = FakeSoundSource(two_second_chunks(tone(6)), die_after_gets=1)
    res = await call(rig(tmp_path, src), seconds=6)
    assert res.cls is ResultClass.OK and res.data["coverage"] < 0.9 and "partial" in res.text
    assert ":link" in res.data["link_gap_list_ms"] and src.stock_calls == 0


# ---- L10 ------------------------------------------------------------------------------------------------------------
def test_l10_the_budget_numbers():
    spec = rig(Path("."), FakeSoundSource())
    bud = lambda **a: spec.budget(a)  # noqa: E731
    assert bud(seconds=300, input="link").deadline_s == pytest.approx(352.0)  # 300 + 10 + 2 + 10 + 0.1 * 300
    assert bud(seconds=300, input="link", mode="full").deadline_s == pytest.approx(300 + 10 + 0.5 + 10 + 30)
    assert bud(seconds=400, input="link").deadline_s == pytest.approx(352.0)  # clamped at 300
    assert bud(seconds=5, input="link").lease_required_s == 0.0
    assert audio.audio_budget({"seconds": 5, "input": "cable"}).deadline_s != bud(seconds=5, input="link").deadline_s
    assert audio.max_seconds("link") == 300 and audio.max_seconds("room") == 30


# ---- L11 ------------------------------------------------------------------------------------------------------------
async def test_l11_no_answer_to_the_start_is_failed_and_a_stop_was_sent(tmp_path):
    src = FakeSoundSource(start_error=ProbeFailed(Reason.INTERNAL, "no answer"))
    res = await call(rig(tmp_path, src), seconds=4)
    assert res.cls is ResultClass.FAILED and "may have started" in res.text and "a stop was sent" in res.text
    assert src.stops == ["probeapp"] and src.gets == []


# ---- the pieces -----------------------------------------------------------------------------------------------------
def test_read_wav_by_header_returns_rate_and_channels(tmp_path):
    from threeds_mcp.appprobe.sound import write_clip
    from threeds_mcp.appprobe.sound import stitch, parse_chunk

    c = parse_chunk(chunk(0, tone(1), tick_ms=0))
    clip = stitch({0: c}, {}, rate=RATE, channels=1, seconds=1.0, start_tick=0)
    write_clip(clip, tmp_path / "a.wav", tmp_path / "a.json")
    samples, rate = audio.read_wav(tmp_path / "a.wav", 300, header=True)
    assert rate == RATE and len(samples) == RATE


# ---- M3 of SOUND-ASBUILT: an app exit mid-capture is not a clean full clip ----------------------------------------
async def test_l12_an_app_exit_mid_capture_counts_as_missing_and_is_named(tmp_path):
    files = two_second_chunks(tone(4), end=False)
    files[len(files)] = chunk(len(files), [], flags=fake.LAST | 32, tick_ms=4000)
    res = await call(rig(tmp_path, FakeSoundSource(files)), seconds=20)
    assert res.cls is ResultClass.OK and res.data["coverage"] == pytest.approx(0.2, abs=0.01)
    assert res.data["exited_at_ms"] == 4000.0 and res.data["exited_ms"] == 16000.0
    assert "the app exited at t = 4 s" in res.text and "partial" in res.text


# ---- m3 and m4 of SOUND-ASBUILT ---------------------------------------------------------------------------------------
async def test_l13_chunks_dropped_is_the_helpers_counter_delta_not_header_0x34(tmp_path):
    """R1: header 0x34 is libctru's ndsp dropped-frames counter; the card's chunk drops are ``snd_chunks_dropped`` before and after."""
    per = 2 * RATE
    s = tone(6)
    files = {0: chunk(0, s[:per], tick_ms=0, dropped=40), 1: chunk(1, s[per : 2 * per], flags=fake.SD, tick_ms=4000, dropped=43),
             2: chunk(2, [], flags=fake.LAST, tick_ms=6000, dropped=43)}
    src = FakeSoundSource(files, counter_reads=[(5, 0), (8, 3)])
    res = await call(rig(tmp_path, src), seconds=6)
    assert res.data["sd_drops"] == 1 and res.data["chunks_dropped"] == 3 and res.data["ndsp_dropped_frames"] == 3


async def test_l13_a_nonzero_header_0x34_leaves_chunks_dropped_at_zero(tmp_path):
    files = two_second_chunks(tone(4))
    files = {n: chunk(n, list(parse_samples(raw)), tick_ms=n * 2000, flags=fake.LAST if n == len(files) - 1 else 0, dropped=9) for n, raw in files.items()}
    res = await call(rig(tmp_path, FakeSoundSource(files, counter_reads=[(7, 0), (7, 2)])), seconds=4)
    assert res.data["chunks_dropped"] == 0 and res.data["ndsp_dropped_frames"] == 0


async def test_l13_unreadable_counters_say_none_not_zero(tmp_path):
    res = await call(rig(tmp_path, FakeSoundSource(two_second_chunks(tone(4)))), seconds=4)
    assert res.data["chunks_dropped"] is None


def parse_samples(raw: bytes):
    import struct

    return struct.unpack(f"<{(len(raw) - 64) // 2}h", raw[64:])


async def test_l14_no_dry_headers_fall_back_to_the_dry_reader_before_and_after(tmp_path):
    reads = iter([4, 9])

    async def reader(_session):
        return next(reads)

    clock = Clock()
    console = SimpleNamespace(run=SimpleNamespace(current=lambda: None), console_id="n1")
    spec = build_audio_tools(console, platform="darwin", directory=lambda: tmp_path, sound_source=FakeSoundSource(two_second_chunks(tone(4))),
                             dry_reader=reader, sleep=clock.sleep, mono=clock)[0]
    res = await call(spec, seconds=4)
    assert res.data["ndsp_dry_before"] == 4 and res.data["ndsp_dry_after"] == 9 and "4 to 9 (+5)" in res.text


async def test_l14_headers_with_a_dry_counter_win_over_the_reader(tmp_path):
    reads = []

    async def reader(_session):
        reads.append(1)
        return 99

    clock = Clock()
    console = SimpleNamespace(run=SimpleNamespace(current=lambda: None), console_id="n1")
    src = FakeSoundSource(two_second_chunks(tone(4), dry=(2, 5)))
    spec = build_audio_tools(console, platform="darwin", directory=lambda: tmp_path, sound_source=src, dry_reader=reader, sleep=clock.sleep, mono=clock)[0]
    res = await call(spec, seconds=4)
    assert (res.data["ndsp_dry_before"], res.data["ndsp_dry_after"]) == (2, 5)
    assert len(reads) == 1  # R6: only the "before" read (taken before the start); the "after" read is skipped, and a 99 never shows


async def test_r4_a_failing_dry_read_leaves_nothing_started(tmp_path):
    """R4: the K9a "before" read comes before the start, so its failure cannot strand a running capture with no stop."""
    from threeds_mcp.server.results import Failed

    async def reader(_session):
        raise Failed(Reason.INTERNAL, "counter read failed")

    clock = Clock()
    console = SimpleNamespace(run=SimpleNamespace(current=lambda: None), console_id="n1")
    src = FakeSoundSource(two_second_chunks(tone(4)))
    spec = build_audio_tools(console, platform="darwin", directory=lambda: tmp_path, sound_source=src, dry_reader=reader, sleep=clock.sleep, mono=clock)[0]
    with pytest.raises(Failed):
        await call(spec, seconds=4)
    assert src.starts == [] and src.stops == []


# ---- n3 of SOUND-ASBUILT: the half-band filter's aliasing limit is named on a 16,364 Hz clip ------------------------------
async def test_n3_a_mono_link_clip_names_the_half_band_aliasing_limit(tmp_path):
    res = await call(rig(tmp_path, FakeSoundSource(two_second_chunks(tone(4)))), seconds=4)
    assert res.cls is ResultClass.OK and "aliases" in res.text and "mode full" in res.text
