"""SW-2a (mcp-336): host decode of the sound-over-Wi-Fi chunks, against the golden bytes of the plan (3.5)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import struct
import wave
import zlib
from pathlib import Path

import pytest

from threeds_mcp.appprobe import request as rq
from threeds_mcp.appprobe import sound
from threeds_mcp.files.service import _PROBE_NAMES

GOLDEN = Path(__file__).resolve().parent.parent / "debugprobe" / "tests" / "golden"
CHUNK_HEX = (
    "4d435041010040000300000045000000ec3f000001001000080000004001"
    "00001000000001000000efcdab8967452301ffffffff070000002b655241"
    "bdeab9c50000e80318fcff7f00800100ffff3412"
)
ANSWER_HEX = "00000000ec3f000001000000d87f0000100000005544332211000000"
RATE = 16364
TPS = sound.TICKS_PER_SECOND


def build(n: int, samples: list[int], *, flags: int = 0, tick: int = 0, gap: int = 0, rate: int = RATE,
          channels: int = 1, dry: int = 0xFFFFFFFF) -> bytes:
    """A chunk file built from the table of 3.3, independent of sound.py."""
    payload = struct.pack(f"<{len(samples)}h", *samples)
    head = bytearray(64)
    head[0:4] = b"MCPA"
    struct.pack_into("<HHII", head, 4, 1, 64, n, flags)
    struct.pack_into("<IHH", head, 0x10, rate, channels, 16)
    struct.pack_into("<II", head, 0x18, len(samples) // channels, gap)
    struct.pack_into("<QQ", head, 0x20, 0, tick)
    struct.pack_into("<II", head, 0x30, dry, 0)
    struct.pack_into("<I", head, 0x38, zlib.crc32(payload))
    struct.pack_into("<I", head, 0x3C, zlib.crc32(bytes(head[:0x3C])))
    return bytes(head) + payload


def ticks(ms: float) -> int:
    return int(ms * TPS / 1000)


# ---- S1 ----------------------------------------------------------------------------------------------
def test_s1_golden_chunk_parses():
    c = sound.parse_chunk(bytes.fromhex(CHUNK_HEX))
    assert (c.n, c.flags, c.rate, c.channels, c.frames, c.gap_frames_before) == (3, 0x45, 16364, 1, 8, 320)
    assert c.first_frame == 0x0000000100000010 and c.first_tick == 0x0123456789ABCDEF
    assert (c.dry, c.dropped) == (0xFFFFFFFF, 7) and (c.payload_crc, c.header_crc) == (0x4152652B, 0xC5B9EABD)
    assert c.samples == (0, 1000, -1000, 32767, -32768, 1, -1, 4660)
    assert c.last and not c.tap_overrun and c.stopped and not c.suspended and c.closed_early


def test_s1_golden_answer_parses():
    a = sound.parse_start_answer(bytes.fromhex(ANSWER_HEX))
    assert (a.status, a.rate, a.channels, a.chunk_frames, a.keep, a.start_tick) == (0, 16364, 1, 32728, 16, 0x1122334455)


@pytest.mark.parametrize("name,text", [("snd-chunk-v1.hex", CHUNK_HEX), ("snd-answer-v1.hex", ANSWER_HEX)])
def test_s1_golden_files_equal_the_constants(name, text):
    path = GOLDEN / name
    if not path.exists():
        pytest.skip("SW-1a has not merged its golden files yet")
    assert "".join(path.read_text().split()) == text


# ---- S2, S3 ------------------------------------------------------------------------------------------
def _clip(chunks, lost=None, seconds=1.0, **kw):
    return sound.stitch({c.n: c for c in map(sound.parse_chunk, chunks)}, lost or {}, rate=RATE, channels=1,
                        seconds=seconds, start_tick=0, **kw)


def test_s2_missing_n_is_a_link_gap_not_an_audio_gap():
    a = build(0, [100] * (RATE // 2), tick=0)
    c = build(2, [200] * (RATE // 4), tick=ticks(750))
    clip = _clip([a, c], {1: "lost"})
    assert len(clip.link_gaps) == 1 and clip.link_gaps[0]["cause"] == "lost"
    assert abs(clip.link_gaps[0]["start_ms"] - 500) <= 1 and abs(clip.link_gaps[0]["end_ms"] - 750) <= 1
    assert not clip.tap_gaps and not clip.sd_drops
    assert clip.samples[RATE * 6 // 10] == 0 and clip.samples[RATE * 8 // 10] == 200


def test_s2b_a_missing_n_before_a_bit_4_chunk_is_an_sd_drop_not_a_link_gap():
    """m3: the card refused chunk 1; chunk 2 carries SDDROP (bit 4) and the lost frames. The Mac books it ``sd``."""
    a = build(0, [100] * (RATE // 2), tick=0)
    c = build(2, [200] * (RATE // 4), flags=1 << 4, tick=ticks(750), gap=RATE // 4)
    clip = _clip([a, c], {1: "lost"})
    assert not clip.link_gaps and len(clip.sd_drops) == 1
    assert abs(clip.sd_drops[0]["start_ms"] - 500) <= 1 and abs(clip.sd_drops[0]["end_ms"] - 750) <= 1
    assert clip.samples[RATE * 6 // 10] == 0 and clip.samples[RATE * 8 // 10] == 200


def test_s2b_a_busy_missing_n_before_a_bit_4_chunk_stays_a_link_gap():
    a = build(0, [100] * (RATE // 2), tick=0)
    c = build(2, [200] * (RATE // 4), flags=1 << 4, tick=ticks(750))
    clip = _clip([a, c], {1: "busy"})
    assert len(clip.link_gaps) == 1 and clip.link_gaps[0]["cause"] == "busy" and not clip.sd_drops


def test_s3_bad_payload_crc_is_cause_crc_and_wrong_size_too():
    good = build(0, [1, 2, 3, 4])
    bad = bytearray(good)
    bad[-1] ^= 0xFF
    with pytest.raises(sound.ChunkError) as e:
        sound.parse_chunk(bytes(bad))
    assert e.value.cause == "crc"
    with pytest.raises(sound.ChunkError) as e:
        sound.parse_chunk(good + b"\0\0")
    assert e.value.cause == "crc"
    hc = bytearray(good)
    hc[8] ^= 1
    with pytest.raises(sound.ChunkError) as e:
        sound.parse_chunk(bytes(hc))
    assert e.value.cause == "crc"


# ---- S4 ----------------------------------------------------------------------------------------------
def test_s4_rate_or_channels_change_is_an_error():
    a = sound.parse_chunk(build(0, [1] * 16))
    b = sound.parse_chunk(build(1, [1] * 16, rate=32728, tick=ticks(10)))
    with pytest.raises(sound.ChunkError):
        sound.stitch({0: a, 1: b}, {}, rate=RATE, channels=1, seconds=1, start_tick=0)
    c = sound.parse_chunk(build(1, [1] * 16, channels=2, tick=ticks(10)))
    with pytest.raises(sound.ChunkError):
        sound.stitch({0: a, 1: c}, {}, rate=RATE, channels=1, seconds=1, start_tick=0)


# ---- S5 ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("bit,attr", [(1, "tap_gaps"), (2, "stopped"), (3, "suspended"), (4, "sd_drops")])
def test_s5_flag_bits_start_segments_and_name_the_span(bit, attr):
    a = build(0, [100] * (RATE // 4), tick=0)
    b = build(1, [200] * (RATE // 4), flags=1 << bit, tick=ticks(500))
    clip = _clip([a, b])
    spans = getattr(clip, attr)
    inner = [s for s in spans if 200 <= s["start_ms"] < 600]
    assert len(inner) == 1 and abs(inner[0]["start_ms"] - 250) <= 1 and abs(inner[0]["end_ms"] - 500) <= 1
    for other in ("tap_gaps", "stopped", "suspended", "sd_drops", "link_gaps"):
        if other != attr:
            assert not [s for s in getattr(clip, other) if 200 <= s["start_ms"] < 500]


def test_s5_inside_a_segment_chunks_lie_back_to_back_despite_tick_jitter():
    q = RATE // 4
    a = build(0, [100] * q, tick=0)
    b = build(1, [200] * q, tick=ticks(250 + 5))  # 5 ms late
    c = build(2, [300] * q, tick=ticks(500 - 5))  # 5 ms early
    clip = _clip([a, b, c], seconds=0.75)
    assert not (clip.tap_gaps or clip.sd_drops or clip.suspended or clip.link_gaps)
    assert clip.samples[q - 1] == 100 and clip.samples[q] == 200 and clip.samples[2 * q] == 300


# ---- S6 ----------------------------------------------------------------------------------------------
def test_s6_end_chunk_ends_clip_and_wav_has_seconds_times_rate_frames(tmp_path):
    a = build(0, [500] * (RATE // 2), tick=0)
    end = build(1, [], flags=1, tick=ticks(500))
    clip = _clip([a, end], seconds=2.0)
    assert clip.frames == 2 * RATE and len(clip.samples) == 2 * RATE
    assert clip.stopped and abs(clip.stopped[-1]["start_ms"] - 500) <= 1 and abs(clip.stopped[-1]["end_ms"] - 2000) <= 1
    wav, js = tmp_path / "a.wav", tmp_path / "a.json"
    sound.write_clip(clip, wav, js)
    with wave.open(str(wav)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()) == (RATE, 1, 2, 2 * RATE)
    assert stat.S_IMODE(os.stat(wav).st_mode) == 0o600 and stat.S_IMODE(os.stat(js).st_mode) == 0o600
    side = json.loads(js.read_text())
    assert side["input"] == "link" and side["rate"] == RATE and "chunks" in side and "link_gaps" in side
    with pytest.raises(FileExistsError):
        sound.write_clip(clip, wav, js)
    link = tmp_path / "l.wav"
    link.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(OSError):
        sound.write_clip(clip, link, tmp_path / "l.json")


# ---- S7 ----------------------------------------------------------------------------------------------
def test_s7_snd_name_passes_the_probe_pattern():
    pat = _PROBE_NAMES["snd"]
    assert pat.fullmatch("snd-00000001-00000002-0000000a.bin")
    for bad in ("snd-00000001-00000002-0000000A.bin", "snd-1-2-3.bin", "snd-00000001-00000002-0000000a.tmp",
                "snd-00000001-00000002.bin", "snd-00000001-00000002-0000000a.bin.x"):
        assert not pat.fullmatch(bad)


# ---- S8 ----------------------------------------------------------------------------------------------
def test_s8_pack_sound_arg_and_request_encoding():
    assert rq.pack_sound_arg(5, "mono") == 0x00000005
    assert rq.pack_sound_arg(30, "stereo") == 0x0001001E
    assert rq.pack_sound_arg(0, "mono") == 0
    assert rq.pack_sound_arg(600, "full") == 0x00020258
    for secs, mode in ((601, "mono"), (-1, "mono"), (5, "bogus"), (5, 3)):
        with pytest.raises(ValueError):
            rq.pack_sound_arg(secs, mode)
    assert rq.CMD_SOUND == 13 and rq.CMD_NAMES[13] == "sound" and rq.MIN_MINOR[rq.CMD_SOUND] == 4
    raw = rq.encode_request(rq.CMD_SOUND, nonce=7, session=1, seq=1, arg=0x0001001E)
    assert rq.decode_request(raw).cmd == 13
    for arg in (0x00030005, 0x00000259, 0x00040005):
        with pytest.raises(ValueError):
            rq.encode_request(rq.CMD_SOUND, nonce=7, session=1, seq=1, arg=arg)


# ---- S9 ----------------------------------------------------------------------------------------------
class Card:
    """A fake probe folder: ``files`` by n, a scripted busy list, a clock the sleeps advance."""

    def __init__(self, files, busy=()):
        self.files, self.busy, self.t, self.exists_calls, self.gets = dict(files), list(busy), 0.0, 0, []

    def name(self, n):
        return f"snd-00000001-00000002-{n:08x}.bin"

    async def exists(self, name):
        self.exists_calls += 1
        return int(name[-12:-4], 16) in self.files

    async def get(self, name):
        n = int(name[-12:-4], 16)
        self.gets.append(n)
        if self.busy and self.busy[0] == n:
            self.busy.pop(0)
            raise sound.SoundBusy(name)
        return self.files[n]

    async def sleep(self, s):
        self.t += s

    def clock(self):
        return self.t


def _pull(card, seconds=3.0):
    return asyncio.run(sound.pull_chunks(card.exists, card.get, 1, 2, seconds=seconds, chunk_seconds=2.0,
                                         sleep=card.sleep, clock=card.clock))


def test_s9_pull_in_order_until_the_end_chunk():
    card = Card({0: build(0, [1] * 8), 1: build(1, [], flags=1, tick=100)})
    r = _pull(card)
    assert sorted(r.chunks) == [0, 1] and not r.lost and r.ended == "end"


def test_s9_lost_only_when_a_later_one_exists():
    card = Card({0: build(0, [1] * 8), 2: build(2, [], flags=1, tick=100)})
    r = _pull(card)
    assert r.lost == {1: "lost"} and sorted(r.chunks) == [0, 2]


def test_s9_a_gap_with_no_later_chunk_waits_and_no_chunk_timeout_in_silence():
    card = Card({0: build(0, [1] * 8)})
    r = _pull(card, seconds=3.0)
    # waited the whole budget (3 s + chunk 2 s + 10 s), not one timeout per chunk; the tail is lost at the end
    assert r.ended == "deadline" and 14.9 <= card.t <= 15.6 and r.tail_lost == "lost" and not r.lost


def test_s9_busy_is_retried():
    card = Card({0: build(0, [1] * 8), 1: build(1, [], flags=1, tick=1)}, busy=[0])
    r = _pull(card)
    assert sorted(r.chunks) == [0, 1] and card.gets.count(0) == 2 and not r.lost


def test_s9_a_chunk_that_stayed_busy_until_it_left_the_keep_window_is_cause_busy():
    card = Card({0: build(0, [1] * 8), 1: build(1, [2] * 8), 2: build(2, [], flags=1, tick=1)})
    busy_once = {"hit": False}

    async def exists(name):
        if name.endswith("00000001.bin") and busy_once["hit"]:
            return False  # the helper's keep window deleted it
        return await card.exists(name)

    async def get(name):
        if name.endswith("00000001.bin"):
            busy_once["hit"] = True
            raise sound.SoundBusy(name)
        return await card.get(name)

    r = asyncio.run(sound.pull_chunks(exists, get, 1, 2, seconds=3.0, chunk_seconds=2.0, sleep=card.sleep, clock=card.clock))
    assert r.lost == {1: "busy"} and sorted(r.chunks) == [0, 2]


def test_s9_link_trouble_before_the_first_chunk_propagates_after_it_is_a_link_gap():
    async def dead(name):
        raise sound.SoundLinkError("down")

    card = Card({})
    with pytest.raises(sound.SoundLinkError):
        asyncio.run(sound.pull_chunks(dead, card.get, 1, 2, seconds=3.0, chunk_seconds=2.0, sleep=card.sleep, clock=card.clock))
    card2 = Card({0: build(0, [1] * 8)})
    state = {"n": 0}

    async def flaky(name):
        state["n"] += 1
        if state["n"] > 2:
            raise sound.SoundLinkError("down")
        return await card2.exists(name)

    r = asyncio.run(sound.pull_chunks(flaky, card2.get, 1, 2, seconds=3.0, chunk_seconds=2.0, sleep=card2.sleep, clock=card2.clock))
    assert r.ended == "deadline" and r.tail_lost == "link"


# ---- M1 and M2 of SOUND-ASBUILT --------------------------------------------------------------------
def test_s10_two_missing_chunks_in_a_row_do_not_stall_the_pull():
    """M1: chunks 2 and 3 are gone, 4..9 live: the pull must reach them (it used to poll chunk 2 to the deadline)."""
    files = {n: build(n, [n + 1] * 8, tick=n) for n in (0, 1, 4, 5, 6, 7, 8)}
    files[9] = build(9, [], flags=1, tick=9)
    card = Card(files)
    r = _pull(card, seconds=18.0)
    assert sorted(r.chunks) == [0, 1, 4, 5, 6, 7, 8, 9] and r.lost == {2: "lost", 3: "lost"} and r.ended == "end"


def test_s10_a_run_of_k_plus_1_missing_chunks_is_still_crossed():
    gone = range(1, 18)  # K + 1 = 17 numbers missing, the most the keep window can leave
    files = {0: build(0, [1] * 8), 18: build(18, [], flags=1, tick=18)}
    r = _pull(Card(files), seconds=40.0)
    assert sorted(r.chunks) == [0, 18] and sorted(r.lost) == list(gone)


def test_s10_a_busy_exists_is_not_a_loss_and_the_same_chunk_is_asked_again():
    """M2: BUSY on exists(1) while chunk 2 exists must not book chunk 1 lost; chunk 1 is still on the card."""
    card = Card({0: build(0, [1] * 8), 1: build(1, [2] * 8), 2: build(2, [], flags=1, tick=2)})
    state = {"busy": 1}

    async def exists(name):
        if name.endswith("00000001.bin") and state["busy"]:
            state["busy"] -= 1
            raise sound.SoundBusy(name)
        return await card.exists(name)

    r = asyncio.run(sound.pull_chunks(exists, card.get, 1, 2, seconds=3.0, chunk_seconds=2.0, sleep=card.sleep, clock=card.clock))
    assert sorted(r.chunks) == [0, 1, 2] and not r.lost and r.busy_retries == 1


def test_s10_a_busy_probe_ahead_waits_for_a_real_answer_before_booking_the_gap():
    card = Card({0: build(0, [1] * 8), 2: build(2, [3] * 8), 3: build(3, [], flags=1, tick=3)})
    state = {"busy": 1}

    async def exists(name):
        if name.endswith("00000002.bin") and state["busy"] and 1 not in card.files:
            state["busy"] -= 1
            raise sound.SoundBusy(name)
        return await card.exists(name)

    r = asyncio.run(sound.pull_chunks(exists, card.get, 1, 2, seconds=4.0, chunk_seconds=2.0, sleep=card.sleep, clock=card.clock))
    assert r.lost == {1: "lost"} and sorted(r.chunks) == [0, 2, 3] and r.busy_retries == 1  # 1 is booked only after 2 answered for real


def test_s10_the_link_source_raises_busy_for_exists_not_false():
    from tests.fakes.sound import SESSION, SEQ
    from threeds_mcp.appprobe.sound_source import LinkSoundSource
    from threeds_mcp.files.service import FilesFailed
    from threeds_mcp.server.results import Reason

    class Files:
        async def exists(self, path, stock_ok=True):
            raise FilesFailed("busy", Reason.BUSY)

    src = LinkSoundSource(None, Files(), None)  # type: ignore[arg-type]
    start = type("S", (), {"app": "x", "session": SESSION, "seq": SEQ})()
    with pytest.raises(sound.SoundBusy):
        asyncio.run(src.exists(start, "snd-x.bin"))


# ---- M3 of SOUND-ASBUILT ---------------------------------------------------------------------------
def test_s11_an_end_chunk_with_the_exit_flag_books_the_tail_as_exited_not_stopped():
    a = sound.parse_chunk(build(0, [5] * (4 * RATE), tick=0))
    end = sound.parse_chunk(build(1, [], flags=1 | 32, tick=ticks(4000)))
    clip = sound.stitch({0: a, 1: end}, {}, rate=RATE, channels=1, seconds=20, start_tick=0)
    assert clip.exited == [{"start_ms": 4000.0, "end_ms": 20000.0}] and not clip.stopped and not clip.link_gaps


def test_s11_a_plain_end_chunk_still_books_the_tail_as_stopped():
    a = sound.parse_chunk(build(0, [5] * (4 * RATE), tick=0))
    end = sound.parse_chunk(build(1, [], flags=1, tick=ticks(4000)))
    clip = sound.stitch({0: a, 1: end}, {}, rate=RATE, channels=1, seconds=20, start_tick=0)
    assert not clip.exited and len(clip.stopped) == 1


# ---- n4 of SOUND-ASBUILT: group bit 9 on its own -----------------------------------------------------------------------
def _group_source(group):
    from types import SimpleNamespace

    from threeds_mcp.appprobe.sound_source import LinkSoundSource

    calls = []

    class Service:
        manifests = None

        async def sound_group(self, app, effect):
            calls.append("group")
            return group

        async def sound(self, app, effect, seconds, mode="mono"):
            calls.append("sound")
            return object(), 1, 2

        def manifest_of(self, app):
            return SimpleNamespace(name=app)

    session = SimpleNamespace(mark_effect_pending=lambda: None, clear_effect_pending=lambda: None, time_left_s=lambda: 30.0)
    return LinkSoundSource(Service(), None, None), session, calls  # type: ignore[arg-type]


def test_n4_a_counter_block_without_group_bit_9_refuses_before_cmd_13_goes_out():
    from threeds_mcp.server.results import Reason, Refused

    src, session, calls = _group_source(False)
    with pytest.raises(Refused) as caught:
        asyncio.run(src.start(session, "probeapp", 3, "mono"))
    assert caught.value.reason is Reason.SOUND_TAP_ABSENT and calls == ["group"]


def test_n4_a_group_bit_that_cannot_be_read_does_not_block_the_start():
    src, session, calls = _group_source(None)
    try:
        asyncio.run(src.start(session, "probeapp", 3, "mono"))
    except Exception:  # noqa: BLE001 - the fake answer is not a real one; only the order of the calls is under test
        pass
    assert calls == ["group", "sound"]


# ---- R2, R3, R8 of SOUND-RECHECK ---------------------------------------------------------------------------------------
class LiveCard:
    """The helper's card: chunk n is written at t = 2n s, and only the newest K numbers stay (it deletes n - K). ``outage`` is a
    (from, to) time range in which every call raises a link error; ``stat_cost`` is the seconds one stat takes."""

    K = 16

    def __init__(self, total, outage=None, stat_cost=0.0):
        self.total, self.outage, self.stat_cost, self.t, self.stats, self.stat_times = total, outage, stat_cost, 0.0, 0, []

    def newest(self):
        return min(self.total, int(self.t // 2))

    def present(self, n):
        return 0 <= n <= self.newest() and n > self.newest() - self.K

    def _link(self):
        if self.outage and self.outage[0] <= self.t < self.outage[1]:
            raise sound.SoundLinkError("down")

    async def exists(self, name):
        self._link()
        self.stats += 1
        self.stat_times.append(self.t)
        self.t += self.stat_cost
        return self.present(int(name[-12:-4], 16))

    async def get(self, name):
        self._link()
        n = int(name[-12:-4], 16)
        if not self.present(n):
            raise FileNotFoundError(name)
        return build(n, [], flags=1, tick=n) if n == self.total else build(n, [n % 100 + 1] * 8, tick=n)

    async def sleep(self, s):
        self.t += s

    def clock(self):
        return self.t

    async def counter_newest(self):  # snd_seq_next - 1
        return self.newest()


def _live_pull(card, seconds, *, with_counter=False):
    extra = {"newest": card.counter_newest} if with_counter else {}
    return asyncio.run(sound.pull_chunks(card.exists, card.get, 1, 2, seconds=seconds, chunk_seconds=2.0, sleep=card.sleep, clock=card.clock, **extra))


@pytest.mark.parametrize("with_counter", [False, True])
def test_r2_an_80_s_outage_in_a_300_s_capture_pulls_every_chunk_still_on_the_card(with_counter):
    card = LiveCard(150, outage=(40.0, 120.0))
    r = _live_pull(card, 300.0, with_counter=with_counter)
    # at t = 120 the card holds 45..60 and the pull continues with 61.. as they are written: all of 45..150 must come
    assert set(range(45, 151)) <= set(r.chunks) and r.ended == "end" and 0 in r.chunks
    assert all(n in r.lost for n in range(20, 45)) or set(range(20, 45)) <= set(r.lost) | set(r.chunks)


@pytest.mark.parametrize("with_counter", [False, True])
@pytest.mark.parametrize("missing", [18, 17 + 10 + 16])
def test_r2_k_plus_2_and_2k_plus_10_missing_numbers_are_crossed(missing, with_counter):
    """The live window is the newest K numbers: nxt = 1 and the lowest live is 1 + missing (K + 2 = 18; 2K + 10 = 42 + 1)."""
    card = LiveCard(1 + missing + LiveCard.K - 1)
    card.t = 2.0 * card.total  # all written; the card keeps the last K
    first = build(0, [1] * 8, tick=0)
    base_get = card.get

    async def get(name):
        return first if int(name[-12:-4], 16) == 0 else await base_get(name)

    async def exists(name):
        return int(name[-12:-4], 16) == 0 or await LiveCard.exists(card, name)

    extra = {"newest": card.counter_newest} if with_counter else {}
    r = asyncio.run(sound.pull_chunks(exists, get, 1, 2, seconds=2.0 * card.total, chunk_seconds=2.0, sleep=card.sleep, clock=card.clock, **extra))
    assert 0 in r.chunks and card.total in r.chunks and min(n for n in r.chunks if n) == card.total - LiveCard.K + 1
    assert sorted(r.lost) == list(range(1, card.total - LiveCard.K + 1))


def test_r2_a_gap_free_run_costs_a_few_stats_per_chunk():
    card = LiveCard(30)
    r = _live_pull(card, 60.0)
    assert r.ended == "end" and sorted(r.chunks) == list(range(31)) and not r.lost
    assert card.stats / 31 <= 10  # the old scan: 70 per chunk; one stat per miss: about 8


def test_r2_the_scan_stops_at_the_deadline():
    card = LiveCard(400, stat_cost=1.0)  # one stat takes 1 s; deadline = 3 + 2 + 10 = 15 s
    card.present = lambda n: n == 0  # chunk 0 only: after it every poll is a miss and a scan
    r = _live_pull(card, 3.0)
    assert r.ended == "deadline" and sum(t >= 15.0 for t in card.stat_times) <= 1  # only the poll's own last look; no scan runs on


def test_r8_a_busy_at_the_deadline_books_the_tail_as_busy():
    class BusyAfterFirst(Card):
        async def exists(self, name):
            if int(name[-12:-4], 16) >= 1:
                raise sound.SoundBusy(name)
            return await super().exists(name)

    card = BusyAfterFirst({0: build(0, [1] * 8)})
    r = _pull(card)
    assert sorted(r.chunks) == [0] and r.ended == "deadline" and r.tail_lost == "busy"


def test_r3_silence_before_an_exit_chunks_tick_is_a_stop_not_nothing():
    a = sound.parse_chunk(build(0, [5] * (4 * RATE), tick=0))
    end = sound.parse_chunk(build(1, [], flags=1 | 32, tick=ticks(10000)))
    clip = sound.stitch({0: a, 1: end}, {}, rate=RATE, channels=1, seconds=20, start_tick=0)
    assert clip.stopped == [{"start_ms": 4000.0, "end_ms": 10000.0}] and clip.exited == [{"start_ms": 10000.0, "end_ms": 20000.0}]
