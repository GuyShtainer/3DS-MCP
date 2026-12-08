"""KIT-PLAN 2.K9b (ABI 1.2): the overrides, the input script and the recording, and the K9b carry-over (the idle sender, the
idle window's end, the odd step_seq retry), against the fake app on virtual time."""

from __future__ import annotations

import random
import struct

import anyio
import pytest

from tests.appprobe_support import PCal
from tests.fakes.appprobe import FakeProbeFiles
from tests.test_appprobe_abi import _pub_at_minor, _v2_block
from tests.test_appprobe_service import Rig, classify
from threeds_mcp.appprobe import abi
from threeds_mcp.appprobe import request as rq
from threeds_mcp.appprobe.service import TICKS_PER_MS, summarise_counters
from threeds_mcp.appprobe.tools import build_probe_tools
from threeds_mcp.appprobe.transport_files import Effect
from threeds_mcp.files.service import FilesFailed, ProbeNameTaken
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio

TAG = "inputs overridden"


def script_file(tmp_path, frames: int = 300) -> str:
    path = tmp_path / "play.scr"
    path.write_bytes(rq.encode_script([(i & 0xFFF, 100 + i % 50, 80, i % 100 - 50, 7) for i in range(frames)]))
    return str(path)


def run_tags(rig: Rig) -> list[str]:
    return [e["tag"] for e in rig.service.run.entries if e.get("event") == "run_tag"]


# ---- the request bytes -----------------------------------------------------------------------------------------
def test_override_fields_are_the_28_bytes_of_abi_1_2() -> None:
    block = rq.encode_override_fields(
        {"accel": [1, -2, 3], "gyro": [4, 5, -6], "slider": 100, "volume": 63, "language": 11, "region": 6, "time_offset_ms": -5000}
    )
    assert len(block) == 28
    assert struct.unpack_from("<I", block, 0)[0] == 0x7F
    assert struct.unpack_from("<3h", block, 4) == (1, -2, 3) and struct.unpack_from("<3h", block, 10) == (4, 5, -6)
    assert tuple(block[16:20]) == (100, 63, 11, 6) and struct.unpack_from("<q", block, 20)[0] == -5000
    only = rq.encode_override_fields({"volume": 9})
    assert struct.unpack_from("<I", only, 0)[0] == 8 and only[17] == 9 and not any(only[4:17]) and not any(only[18:])


@pytest.mark.parametrize(
    "values",
    [{}, {"slider": 101}, {"slider": -1}, {"volume": 64}, {"language": 12}, {"region": 7}, {"accel": [0, 0]}, {"accel": [0, 0, 32768]},
     {"gyro": [-32769, 0, 0]}, {"time_offset_ms": 315_360_000_001}, {"time_offset_ms": -315_360_000_001}, {"colour": 1}, {"slider": True},
     {"slider": 1.5}],
)  # fmt: skip
def test_override_values_out_of_range_are_refused_before_any_packet(values) -> None:
    with pytest.raises(ValueError):
        rq.encode_override_fields(values)


def test_request_record_carries_the_fields_and_keeps_the_tail_zero() -> None:
    fields = rq.encode_override_fields({"accel": [1, 2, 3]})
    raw = rq.encode_request(rq.CMD_OVERRIDE, nonce=5, session=1, seq=2, fields=fields)
    assert raw[0x18:0x34] == fields and not any(raw[0x34:0x3C])
    assert rq.decode_request(raw).fields == fields
    with pytest.raises(ValueError):
        rq.encode_request(rq.CMD_OVERRIDE, nonce=5, session=1, seq=2)  # no fields
    with pytest.raises(ValueError):
        rq.encode_request(rq.CMD_STATE, nonce=5, session=1, seq=2, fields=fields)  # fields on another command
    with pytest.raises(ValueError):
        rq.encode_request(rq.CMD_SCRIPT, nonce=5, session=1, seq=2, arg=0)
    with pytest.raises(ValueError):
        rq.encode_request(rq.CMD_RECORD, nonce=5, session=1, seq=2, arg=36001)
    rq.encode_request(rq.CMD_OVERRIDE_CLEAR, nonce=5, session=1, seq=2)


def test_script_file_checks_match_the_apps() -> None:
    good = rq.encode_script([(1, 2, 3, 4, 5)] * 3)
    assert rq.check_script(good) == 3
    for bad in (good[:-1], good + b"\0", b"MCPT" + good[4:], good[:8] + b"\x09\0\0\0" + good[12:], good[:12] + b"\0\0\0\0" + good[16:],
                good[:15], good[:-1] + b"\x7f"):
        with pytest.raises(ValueError):
            rq.check_script(bad)
    assert len(rq.encode_script([(0, 0, 0, 0, 0)] * 36000)) == rq.SCRIPT_MAX_BYTES == 576_016


# ---- the service against the fake app ----------------------------------------------------------------------------
async def test_override_reaches_the_app_and_tags_the_run() -> None:
    rig = Rig(minor=2)
    data = await rig.service.override("testapp", rig.effect(), {"accel": [10, 20, 30], "slider": 50})
    assert data["tags"] == [TAG] and data["overrides"] == ["accel", "slider"]
    assert [(c, a) for c, a, _ in rig.app.commands] == [(6, 0)]
    assert rig.app.commands[0][2] == rq.encode_override_fields({"accel": [10, 20, 30], "slider": 50})
    assert run_tags(rig) == [TAG]


async def test_override_clear_and_record_and_script(tmp_path) -> None:
    rig = Rig(minor=2)
    cleared = await rig.service.override_clear("testapp", rig.effect())
    assert cleared["tags"] == [TAG]
    path = script_file(tmp_path, 300)
    played = await rig.service.script("testapp", rig.effect(), path)
    assert played["frames"] == 300 and rig.app.scripts == [open(path, "rb").read()]  # the scr- file was there before the request
    rec = await rig.service.record("testapp", rig.effect(), 120)
    assert rec["frames"] == 120 and rec["file"].rsplit("/", 1)[-1].startswith("rec-")
    assert [c for c, _, _ in rig.app.commands] == [7, 8, 9] and [a for _, a, _ in rig.app.commands] == [0, 300, 120]
    assert run_tags(rig) == [TAG] * 3


async def test_a_v1_app_is_refused_probe_abi_before_any_request_byte(tmp_path) -> None:
    rig = Rig(minor=1)
    await rig.service.status("testapp", rig.effect())  # the hello that settles the minor
    before = len(rig.writes())
    for call in (
        rig.service.override("testapp", rig.effect(), {"slider": 5}),
        rig.service.override_clear("testapp", rig.effect()),
        rig.service.script("testapp", rig.effect(), script_file(tmp_path, 5)),
        rig.service.record("testapp", rig.effect(), 5),
    ):
        kind, reason, _ = await classify(rig, call)
        assert (kind, reason) == ("REFUSED", Reason.PROBE_ABI)
    assert len(rig.writes()) == before and rig.app.commands == [] and run_tags(rig) == []
    assert not any(n.startswith("scr-") for n in rig.files.created)


async def test_override_refusal_after_a_fresh_hello_stays_refused() -> None:
    """The hello is read-only: a minor-1 app met by the override call itself is still REFUSED, not FAILED (the M1 scope)."""
    rig = Rig(minor=1)
    kind, reason, _ = await classify(rig, rig.service.override("testapp", rig.effect(), {"slider": 5}))
    assert (kind, reason) == ("REFUSED", Reason.PROBE_ABI)
    assert [cmd for _, _, cmd in rig.app.accepted] == [0]  # the hello only


async def test_bad_values_and_files_are_refused_bad_argument_with_zero_packets(tmp_path) -> None:
    rig = Rig(minor=2)
    bad = tmp_path / "bad.scr"
    bad.write_bytes(rq.encode_script([(0, 0, 0, 0, 0)])[:-1])
    for call in (
        rig.service.override("testapp", rig.effect(), {"slider": 101}),
        rig.service.script("testapp", rig.effect(), str(bad)),
        rig.service.script("testapp", rig.effect(), str(tmp_path / "missing.scr")),
        rig.service.record("testapp", rig.effect(), 0),
        rig.service.record("testapp", rig.effect(), 36001),
    ):
        kind, reason, _ = await classify(rig, call)
        assert (kind, reason) == ("REFUSED", Reason.BAD_ARGUMENT)
    assert rig.writes() == [] and rig.app.accepted == []


async def test_the_app_refusing_a_request_is_a_failed_with_the_tag(tmp_path) -> None:
    for status, reason in ((1, Reason.PROBE_ABI), (7, Reason.BUSY), (5, Reason.PROBE_BAD_ANSWER)):
        rig = Rig(minor=2, override_status=status)
        kind, got, exc = await classify(rig, rig.service.record("testapp", rig.effect(), 10))
        assert (kind, got) == ("FAILED", reason) and exc.data["tags"] == [TAG]


async def test_the_tools_set_the_tag_and_refuse_in_their_precheck(tmp_path) -> None:
    rig = Rig(minor=2)
    specs, prechecks = build_probe_tools(_Console(rig.cal), rig.service)
    names = {s.name for s in specs}
    assert {"n3ds_probe_override", "n3ds_probe_override_clear", "n3ds_probe_script", "n3ds_probe_record"} <= names
    with pytest.raises(Refused) as exc:
        prechecks["n3ds_probe_override"]({"app": "testapp", "values": {"volume": 64}})
    assert exc.value.reason is Reason.BAD_ARGUMENT
    prechecks["n3ds_probe_override"]({"app": "testapp", "values": {"volume": 63}})
    assert rig.writes() == []


class _Console:
    def __init__(self, cal: PCal) -> None:
        self.calibration = cal


# ---- the idle sender (K9b carry-over 1 to 4) ---------------------------------------------------------------------
async def test_idle_refused_minor0() -> None:
    rig = Rig(minor=0)
    await rig.service.status("testapp", rig.effect())
    before = len(rig.writes())
    kind, reason, _ = await classify(rig, rig.service.idle("testapp", rig.effect(), start=True))
    assert (kind, reason) == ("REFUSED", Reason.PROBE_ABI)
    assert len(rig.writes()) == before and not any(cmd == 5 for _, _, cmd in rig.app.accepted)  # not one byte of an idle request


async def test_idle_answer_is_eight_bytes_and_zero_threads_is_said() -> None:
    rig = Rig(minor=1, idle_threads=4)
    data = await rig.service.idle("testapp", rig.effect(), start=True)
    assert data == {"idle": "started", "idle_threads": 4}
    assert (await rig.service.idle("testapp", rig.effect(), start=False))["idle"] == "stopped"
    none = Rig(minor=1, idle_threads=0)
    started = await none.service.idle("testapp", none.effect(), start=True)
    assert started["idle_threads"] == 0 and "nothing to count" in started["note"]
    assert rq.parse_idle_payload(struct.pack("<II", 1, 3)) == rq.IdlePayload(1, 3)
    with pytest.raises(abi.ProbeDecodeError):
        rq.parse_idle_payload(b"\0" * 4)
    assert run_tags(rig) == []  # idle does not override an input


# ---- idle_until_ticks and the window end (carry-over 6) ----------------------------------------------------------
def _idle_pub(minor: int, *, until: int, since: int, ticks: tuple[int, ...], uptime_ms: int) -> abi.Pub:
    blk = bytearray(_v2_block())
    struct.pack_into("<Q", blk, 0x468, since)
    struct.pack_into("<4Q", blk, 0x448, *ticks)
    struct.pack_into("<Q", blk, 0x4F0, until)
    return abi.parse_pub(_pub_at_minor(minor, bytes(blk), uptime_ms=uptime_ms))


def test_idle_window_ends_at_the_stop_not_at_the_snapshot() -> None:
    ms = TICKS_PER_MS
    running = _idle_pub(2, until=0, since=int(200 * ms), ticks=(int(400 * ms), 0, 0, 0), uptime_ms=1000)
    out = summarise_counters(running.counters, running.header, running.pub_uptime_ms)
    assert out["idle_permille"][0] == 500 and out["idle_window"] == "running"
    stopped = _idle_pub(2, until=int(600 * ms), since=int(200 * ms), ticks=(int(400 * ms), 0, 0, 0), uptime_ms=5000)
    out = summarise_counters(stopped.counters, stopped.header, stopped.pub_uptime_ms)
    assert out["idle_permille"][0] == 1000 and out["idle_window"] == "stopped" and out["idle_until_ticks"] == int(600 * ms)
    assert "suspend" in out["idle_note"]


def test_idle_until_ticks_is_absent_below_minor_2() -> None:
    p = _idle_pub(1, until=12345, since=100, ticks=(1, 2, 3, 4), uptime_ms=1000)
    assert p.counters.idle_until_ticks is None
    assert abi.parse_pub(_pub_at_minor(2, _v2_block())).counters.idle_until_ticks == 0
    assert abi.ABI_MINOR == 2


# ---- the odd step_seq retry (carry-over 5) ----------------------------------------------------------------------
async def test_memory_read_retries_once_on_an_odd_step_seq() -> None:
    from threeds_mcp.appprobe.transport_memory import MemoryTransport

    def pub(seq: int) -> bytes:
        blk = bytearray(_v2_block())
        struct.pack_into("<I", blk, 0x4AC, seq)
        return _pub_at_minor(1, bytes(blk))

    header = abi.parse_pub(pub(2)).header

    transport = MemoryTransport.__new__(MemoryTransport)

    async def fake_open(target):
        return object(), header

    reads: list[int] = []
    seqs = [3, 4]

    async def fake_span(target, boot, offset, length):
        reads.append(offset)
        return pub(seqs[len(reads) - 1])

    transport._open, transport._span = fake_open, fake_span  # type: ignore[method-assign]
    got = await transport.read_pub("testapp")
    assert len(reads) == 2 and got.counters.step_seq == 4  # the odd copy was read again
    reads.clear()
    seqs[:] = [3, 5]
    got = await transport.read_pub("testapp")
    assert len(reads) == 2 and got.counters.step_seq == 5  # still odd: returned (the summary says step_name None), no third read


# ---- B1: what the app publishes, and the clear at run end --------------------------------------------------------
async def test_a_status_after_an_override_shows_the_mask_and_tags_the_run() -> None:
    rig = Rig(minor=2)
    await rig.service.override("testapp", rig.effect(), {"accel": [1, 2, 3], "slider": 50})
    data = await rig.service.status("testapp", rig.effect())
    assert data["overrides_active"] == 0x05 and data["tags"] == [TAG]
    counters = await rig.service.counters("testapp", rig.effect())
    assert counters["overrides_active"] == 0x05 and counters["tags"] == [TAG]
    await rig.service.override_clear("testapp", rig.effect())
    again = await rig.service.status("testapp", rig.effect())
    assert again["overrides_active"] == 0 and "tags" not in again


async def test_an_override_this_server_never_sent_still_tags_the_run() -> None:
    """Another session, a restarted server or an earlier run left it on: the app's own mask is the evidence."""
    rig = Rig(minor=2)
    rig.service.run.start("a")  # the tag is once per RUN: with no run open there is no key to remember it by
    rig.app.ovr_seen, rig.app.ovr_mask = True, 0x40
    data = await rig.service.status("testapp", rig.effect())
    assert data["overrides_active"] == 0x40 and data["tags"] == [TAG]
    assert run_tags(rig) == [TAG]
    assert [e for e in rig.service.run.entries if e.get("event") == "run_tag"][0]["cmd"] == "published state"
    rig.service._apps["testapp"].link.fit.reset()
    await rig.service.status("testapp", rig.effect())  # N-R2: a second read in the same run tags nothing more
    assert run_tags(rig) == [TAG]
    rig.app.ovr_mask, rig.app.ovr_seen = 0, False
    clean = await rig.service.status("testapp", rig.effect())
    assert clean["overrides_active"] is None  # a 1.2 app that never ran cmds 6 to 9 publishes nothing


async def test_a_playing_script_counts_as_active_even_without_a_mask() -> None:
    rig = Rig(minor=2)
    rig.app.ovr_seen, rig.app.ovr_playing = True, True
    data = await rig.service.status("testapp", rig.effect())
    assert data["overrides_active"] == 0x80 and data["tags"] == [TAG]


async def test_a_failed_override_leaves_a_run_the_next_status_tags() -> None:
    rig = Rig(minor=2)
    await rig.service.status("testapp", rig.effect())  # the hello
    rig.app.ovr_seen, rig.app.ovr_mask = True, 0x01  # the app applied it ...
    rig.app.starve, rig.app.rng = 1.0, random.Random(1)  # ... and its answer never came
    kind, reason, _ = await classify(rig, rig.service.override("testapp", rig.effect(), {"accel": [1, 2, 3]}))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NO_ANSWER)
    rig.app.starve = 0.0
    rig.service._apps["testapp"].link.fit.reset()
    data = await rig.service.status("testapp", rig.effect())
    assert data["overrides_active"] == 0x01 and data["tags"] == [TAG]


async def test_overrides_left_names_what_this_server_set_and_what_the_app_published() -> None:
    rig = Rig(minor=2)
    assert rig.service.overrides_left() == []
    await rig.service.override("testapp", rig.effect(), {"volume": 9})
    n = len(rig.app.commands)
    assert rig.service.overrides_left() == ["testapp"] and len(rig.app.commands) == n  # local state: nothing sent
    await rig.service.override_clear("testapp", rig.effect())
    assert rig.service.overrides_left() == []
    rig.app.ovr_seen, rig.app.ovr_mask = True, 0x01  # an override this server never sent
    rig.service._apps["testapp"].link.fit.reset()
    await rig.service.status("testapp", rig.effect())
    assert rig.service.overrides_left() == ["testapp"]
    rig.app.ovr_mask = 0
    rig.service._apps["testapp"].link.fit.reset()
    await rig.service.status("testapp", rig.effect())
    assert rig.service.overrides_left() == []


async def test_an_answered_clear_drops_the_app_from_the_published_set_too() -> None:
    """N-L2: override, status (the app says it is on), clear answered OK: nothing is left, with no new status read."""
    rig = Rig(minor=2)
    await rig.service.override("testapp", rig.effect(), {"volume": 9})
    rig.service._apps["testapp"].link.fit.reset()
    await rig.service.status("testapp", rig.effect())
    assert "testapp" in rig.service._pub_active
    await rig.service.override_clear("testapp", rig.effect())
    assert rig.service.overrides_left() == []


def _run_tools(tmp_path, left):
    from types import SimpleNamespace

    from tests.fakes.clock import FakeClock
    from tests.test_run_tools import Guard
    from threeds_mcp.run import RunStore
    from threeds_mcp.run.tools import build_run_tools

    run = RunStore(tmp_path, FakeClock(), inflight=lambda: 0)
    specs = {s.name: s for s in build_run_tools(SimpleNamespace(run=run, guard=Guard()), lambda: None, overrides_left=left)}
    return run, specs


async def test_n3ds_run_end_names_the_apps_still_overridden_and_still_ends_a_pass(tmp_path) -> None:
    run, specs = _run_tools(tmp_path, lambda: ["testapp"])
    await specs["n3ds_run_start"].fn(None, label="a")
    res = await specs["n3ds_run_end"].fn(None, verdict="FAIL")
    assert res.data["overrides_left"] == ["testapp"] and "testapp: overrides set in this run are still on" in res.text
    assert "n3ds_probe_override_clear" in res.text and run.current() is None


async def test_a_failing_overrides_left_never_stops_the_run_ending(tmp_path) -> None:
    def boom() -> list[str]:
        raise RuntimeError("boom")

    run, specs = _run_tools(tmp_path, boom)
    await specs["n3ds_run_start"].fn(None, label="a")
    res = await specs["n3ds_run_end"].fn(None, verdict="FAIL")
    assert run.current() is None and "overrides_left" not in res.data


# ---- S1: a refusal sends no byte, not even a hello --------------------------------------------------------------
async def test_a_refusal_with_a_cached_header_and_a_stale_fit_writes_nothing() -> None:
    rig = Rig(minor=1)
    await rig.service.status("testapp", rig.effect())  # the hello that settles the minor
    for state in rig.service._apps.values():
        state.link.fit.reset()  # a fit looser than W/2: _ensure_ready would send a hello
    before, accepted = len(rig.writes()), list(rig.app.accepted)
    kind, reason, exc = await classify(rig, rig.service.override("testapp", rig.effect(), {"slider": 5}))
    assert (kind, reason) == ("REFUSED", Reason.PROBE_ABI) and "nothing was sent" in exc.text
    assert len(rig.writes()) == before and rig.app.accepted == accepted
    old = Rig(minor=0)  # idle needs minor 1 (carry 1)
    await old.service.status("testapp", old.effect())
    for state in old.service._apps.values():
        state.link.fit.reset()
    before = len(old.writes())
    kind, reason, _ = await classify(old, old.service.idle("testapp", old.effect(), start=True))
    assert (kind, reason) == ("REFUSED", Reason.PROBE_ABI) and len(old.writes()) == before


# ---- the counters decode of group 7 ------------------------------------------------------------------------------
def test_the_override_group_decodes_and_is_absent_below_minor_2() -> None:
    buf = bytearray(_v2_block())
    struct.pack_into("<I", buf, 0x440, 0x7F | 0x80)
    struct.pack_into("<6I", buf, 0x4F8, 0x45, 0x0A, 300, 12, 100, 7)
    c = abi.parse_counters(bytes(buf), 2)
    assert (c.ovr_mask, c.ovr_state, c.ovr_script_frames, c.ovr_script_played, c.ovr_rec_want, c.ovr_rec_n) == (0x45, 0x0A, 300, 12, 100, 7)
    assert abi.parse_counters(bytes(buf), 1).ovr_mask is None
    assert abi.parse_counters(_v2_block(), 2).ovr_mask is None  # the group's bit is off
    assert abi.parse_counters(abi.encode_counters(c), 2).ovr_rec_n == 7


# ---- text and source pins (S2, S3, N1, N3, N5, N8) ---------------------------------------------------------------
def _read(rel: str) -> str:
    from pathlib import Path

    return (Path(__file__).resolve().parents[1] / rel).read_text()


def test_the_values_seqlock_has_its_fences() -> None:
    """S2: a release fence after the odd store (writer) and an acquire fence before the second read (reader), in apply, clear,
    snap and the script load. A host run on x86 cannot show a missing fence, so the source is pinned."""
    import re

    src = _read("debugprobe/core/mcpprobe_override.c")
    for name in ("mcpprobe_ovr_apply", "mcpprobe_ovr_clear", "mcpprobe_ovr_script_load_begin"):
        body = re.search(rf"\n(?:void|uint32_t) {name}\(.*?\n}}\n", src, re.S)
        assert body and "__atomic_thread_fence(__ATOMIC_RELEASE)" in body.group(0), name
    snap = re.search(r"static int snap\(.*?\n}\n", src, re.S)
    assert snap and snap.group(0).index("__ATOMIC_ACQUIRE);") < snap.group(0).index("g2 = ")
    assert "MP_ST(&o->v.mask" in src


def test_the_unused_statics_are_guarded_by_the_override_switch() -> None:
    """N3: MCPPROBE_OVERRIDE 0 with the default frame counts must not leave g_script / g_rec unused (-Werror)."""
    src = _read("debugprobe/ctr/mcpprobe_override_ctr.c")
    assert "#if MCPPROBE_OVERRIDE && MCPPROBE_SCRIPT_FRAMES > 0\nstatic" in src
    assert "#if MCPPROBE_OVERRIDE && MCPPROBE_REC_FRAMES > 0\nstatic" in src


def test_abi_md_says_what_the_code_does() -> None:
    abi_md = _read("debugprobe/ABI.md")
    assert "Written in place" in abi_md and "written as `.tmp` and renamed, after the recording" not in abi_md  # N1
    assert "the previous script, if any, is kept" not in abi_md and "always stops the script before it" in abi_md  # S3
    assert "ovr_mask" in abi_md and "0x4F8" in abi_md  # B1


def test_the_tool_texts_say_what_the_app_does() -> None:
    rig = Rig(minor=2)
    specs, _ = build_probe_tools(_Console(rig.cal), rig.service)
    text = {s.name: s.description for s in specs}
    assert "1 up to" in text["n3ds_probe_record"] and "3600" in text["n3ds_probe_record"] and "1 to 36000" not in text["n3ds_probe_record"]  # N8
    assert "not stopped" in text["n3ds_probe_override_clear"]  # N5
    assert "mcpprobe_get_3d_slider" in text["n3ds_probe_override"] and "n3ds_run_end" in text["n3ds_probe_override"]  # carry 3, B1
    assert "stops" in text["n3ds_probe_script"] and "neutral" in text["n3ds_probe_script"]  # S3, N6


def test_testapp_prints_getters_and_uses_tick_timers():  # S4 (source pin: no devkitARM on the host)
    kit = _read("testapp/source/kitrun.c")
    main = _read("testapp/source/main.c")
    assert "osGetTime" not in kit and "svcGetSystemTick" in kit
    for call in ("hidAccelRead", "hidGyroRead", "HIDUSER_GetSoundVolume", "CFGU_GetSystemLanguage",
                 "CFGU_SecureInfoGetRegion", "osGet3DSliderState", "time(NULL)"):
        assert call in kit, call
    assert "kit_getters_line(now)" in kit and "g_getters_line" in kit and "+ 1000u" in kit
    # the slider is static inline in libctru: only mcpprobe_get_3d_slider sees the override (found by the PC build review)
    line = kit.split("static void kit_getters_line", 1)[1].split("\n}\n", 1)[0]
    assert "mcpprobe_get_3d_slider()" in line and "(double)osGet3DSliderState()" not in line
    writer = main.split("static void writer_main", 1)[1].split("\n}\n", 1)[0]
    assert "osGetTime" not in writer and "WRITER_NOW_MS" in writer
    # R4: the release test app must keep the plain osGetTime() (the PC release compare showed .text +16 bytes with the tick)
    assert "#ifdef THREEDS_MCP_PROBE\n#define WRITER_NOW_MS() (svcGetSystemTick()" in main
    assert "#else\n#define WRITER_NOW_MS() osGetTime()" in main


# ---- SDL-A3 S3: the tidy after a ``state`` answer (plan A.3 S3, A.4; section 1 a to d) --------------------------
def scr_paths(rig: Rig) -> list[str]:
    """The ``scr-`` files this transport put, as the fake files saw them (the own_probe put lines), oldest first."""
    return sorted(rig.files.records.entries)


def tidied(rig: Rig) -> list[str]:
    return [path for path, _ in rig.files.tidy_calls]


def tidy_notes(rig: Rig, phase: str) -> list[dict]:
    return [e for e in rig.service.run.entries if e.get("event") == "probe_tidy" and e.get("phase") == phase]


async def run_script(rig: Rig, tmp_path, *, times: int = 1) -> None:
    path = script_file(tmp_path, 60)
    for _ in range(times):
        await rig.service.script("testapp", rig.effect(), path)


async def test_a_finished_scripts_scr_goes_after_the_next_state_answer(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    await run_script(rig, tmp_path)
    (scr,) = scr_paths(rig)
    assert tidied(rig) == []  # the script's own exchange is a cmd 8: no tidy there
    await rig.service.counters("testapp", rig.effect())
    assert tidied(rig) == [scr] and rig.files.tidy_calls[0][1] <= 5.0
    await rig.service.counters("testapp", rig.effect())
    assert tidied(rig) == [scr]  # a deleted name is never asked for twice


@pytest.mark.parametrize("which", ["status", "log"])
async def test_status_and_log_tidy_too(tmp_path, which) -> None:  # [F]
    rig = Rig(minor=2)
    await run_script(rig, tmp_path)
    (scr,) = scr_paths(rig)
    await getattr(rig.service, which)("testapp", rig.effect())
    assert tidied(rig) == [scr]


async def test_at_most_two_deletes_per_call_the_rest_wait_for_the_next(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    await run_script(rig, tmp_path, times=3)
    first, second, third = scr_paths(rig)
    await rig.service.counters("testapp", rig.effect())
    assert tidied(rig) == [first, second]
    await rig.service.counters("testapp", rig.effect())
    assert tidied(rig) == [first, second, third]


async def test_a_script_whose_request_put_failed_is_tidied_too(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    await rig.service.hello("testapp", rig.effect())
    rig.files.fail_next["req_stat"] = FilesFailed("the request put failed", Reason.LINK_ERROR)
    with pytest.raises(Exception, match="request put failed"):
        await rig.service.script("testapp", rig.effect(), script_file(tmp_path, 60))
    (scr,) = scr_paths(rig)
    await rig.service.counters("testapp", rig.effect())
    assert tidied(rig) == [scr]


async def test_a_failed_delete_leaves_the_answer_ok_with_a_note_and_is_asked_again(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    await run_script(rig, tmp_path)
    (scr,) = scr_paths(rig)
    rig.files.fail_next["tidy_delete"] = FilesFailed("the delete did not settle", Reason.LINK_ERROR)
    data = await rig.service.counters("testapp", rig.effect())
    assert "frames" in data and rig.pending == [] and tidied(rig) == [scr]
    (note,) = tidy_notes(rig, "failed")
    assert note["path"] == scr and "did not settle" in note["error"]
    assert rig.service.run.latches == []  # no kind change, no latch (section 1)
    await rig.service.counters("testapp", rig.effect())  # the retry now works
    assert tidied(rig) == [scr, scr] and scr not in rig.files.records.entries


async def test_the_tidy_stops_after_the_first_failure_of_a_call(tmp_path) -> None:  # [F] (SDL-A4 A4-1)
    rig = Rig(minor=2)
    await run_script(rig, tmp_path, times=2)
    first, second = scr_paths(rig)
    rig.files.fail_next["tidy_delete"] = FilesFailed("the delete did not settle", Reason.LINK_LOST)
    await rig.service.counters("testapp", rig.effect())
    assert tidied(rig) == [first]  # the link may be lost: the second candidate waits for the next call
    await rig.service.counters("testapp", rig.effect())
    assert tidied(rig) == [first, second, first]  # the failed one went to the back of the line


async def test_a_script_whose_delete_keeps_failing_is_given_up_after_three_tries_with_a_line(tmp_path) -> None:  # [F] (SDL-A4 A4-3)
    rig = Rig(minor=2)
    await run_script(rig, tmp_path)
    (scr,) = scr_paths(rig)
    for _ in range(3):
        rig.files.fail_next["tidy_delete"] = FilesFailed("the delete did not settle", Reason.LINK_ERROR)
        await rig.service.counters("testapp", rig.effect())
    assert tidied(rig) == [scr] * 3
    (given_up,) = tidy_notes(rig, "given_up")
    assert given_up["path"] == scr and given_up["attempts"] == 3
    await rig.service.counters("testapp", rig.effect())
    assert tidied(rig) == [scr] * 3  # never asked a fourth time
    assert not rig.service.transport._carried and not rig.service.transport._tidy_failures  # noqa: SLF001


async def test_a_renewed_session_drops_the_old_sessions_carried_keys(tmp_path) -> None:  # [G] (SDL-A4 A4-8)
    rig = Rig(minor=2)
    await run_script(rig, tmp_path, times=2)
    assert len(rig.service.transport._carried) == 2  # noqa: SLF001
    rig.service.transport.renew_session()
    assert rig.service.transport._carried == {}  # noqa: SLF001


async def test_a_slow_delete_never_turns_ok_into_failed_deadline(tmp_path) -> None:  # [F] (B2)
    rig = Rig(minor=2)
    await run_script(rig, tmp_path)
    rig.files.stalls["tidy_delete"] = 60.0  # far past any cap: the files layer stops it at the cap
    deadline = rig.world.t + 400.0
    effect = Effect(rig.pending.append, rig.pending.clear, lambda: deadline - rig.world.t)
    before = rig.world.t
    data = await rig.service.counters("testapp", effect)
    assert "frames" in data and rig.world.t - before < 400.0 - 7.0  # the delete cost at most its cap
    assert tidy_notes(rig, "failed")


async def test_no_delete_starts_without_the_time_for_its_cap_and_the_slack(tmp_path) -> None:  # [F] (B2)
    rig = Rig(minor=2)
    await run_script(rig, tmp_path)
    def late_read(step: str, name: str) -> None:
        if step == "get":
            rig.left = 3.0  # the answer is read; only 3 s of the gate's time remain

    rig.files.on_step = late_read
    await rig.service.counters("testapp", rig.effect())
    assert tidied(rig) == []
    rig.files.on_step, rig.left = None, 1e9
    await rig.service.counters("testapp", rig.effect())
    assert len(tidied(rig)) == 1  # the leftover waits for a call with time


async def test_a_cancel_during_the_tidy_propagates(tmp_path) -> None:  # [F] (section 1 d)
    rig = Rig(minor=2)
    await run_script(rig, tmp_path)
    rig.files.fail_next["tidy_delete"] = anyio.get_cancelled_exc_class()()
    with pytest.raises(anyio.get_cancelled_exc_class()):
        await rig.service.counters("testapp", rig.effect())
    assert tidy_notes(rig, "failed") == []


async def test_a_tidy_error_that_is_not_a_files_error_is_a_note_too(tmp_path) -> None:  # [G]
    rig = Rig(minor=2)
    await run_script(rig, tmp_path)
    rig.files.fail_next["tidy_delete"] = RuntimeError("boom")
    data = await rig.service.counters("testapp", rig.effect())
    assert "frames" in data and len(tidy_notes(rig, "failed")) == 1


async def test_nothing_is_tidied_after_a_hello_a_frame_a_reset_or_the_hostile_state(tmp_path) -> None:  # [G]
    rig = Rig(minor=2)
    await run_script(rig, tmp_path)
    await rig.service.hello("testapp", rig.effect())
    await rig.service.frame("testapp", rig.effect(), screen="top", eye="left")
    await rig.service.reset("testapp", rig.effect())
    with pytest.raises(Exception):  # the hostile state ends FAILED PROBE_NO_ANSWER by design
        await rig.service.submit_raw("testapp", rig.effect(), expired=True)
    assert tidied(rig) == []


async def test_nothing_is_tidied_in_a_call_that_ends_refused(tmp_path) -> None:  # [G] (section 1 b)
    rig = Rig(minor=2)
    await run_script(rig, tmp_path)
    session, seq = rig.service.transport.session, rig.service.transport._seq + 1
    rig.sd.names[f"req-{session:08x}-{seq:08x}.bin"] = b"x"  # the name this call would use is taken
    with pytest.raises(Refused):
        await rig.service.counters("testapp", rig.effect())
    assert tidied(rig) == []


async def test_a_renewed_session_leaves_the_old_sessions_scr_alone(tmp_path) -> None:  # [G] (S3)
    rig = Rig(minor=2)
    await run_script(rig, tmp_path)
    rig.service.transport.renew_session()
    await rig.service.hello("testapp", rig.effect())
    await rig.service.counters("testapp", rig.effect())
    assert tidied(rig) == []


async def test_a_restarted_server_never_deletes_what_an_earlier_process_wrote(tmp_path) -> None:  # [G] (S3)
    rig = Rig(minor=2)
    await run_script(rig, tmp_path)
    (scr,) = scr_paths(rig)
    from threeds_mcp.appprobe.service import ProbeService
    from threeds_mcp.appprobe.transport_files import FilesTransport
    from tests.fakes.run import FakeRun
    from tests.test_appprobe_service import FakeManifests, MANIFEST

    fresh = ProbeService(
        files=rig.files, gdb=rig.gdb, manifests=FakeManifests(MANIFEST), calibration=rig.cal, run=FakeRun(), hush=rig.hush,
        timebase=rig.world, transport=FilesTransport(rig.files, rig.cal, rig.world),
    )  # fmt: skip
    await fresh.hello("testapp", rig.effect())
    await fresh.counters("testapp", rig.effect())
    assert tidied(rig) == [] and scr in rig.files.records.entries


async def test_fakes_without_the_delete_are_simply_not_tidied(tmp_path, monkeypatch) -> None:  # [G] (N2)
    from tests.fakes.appprobe import FakeProbeFiles

    rig = Rig(minor=2)
    await run_script(rig, tmp_path)
    monkeypatch.delattr(FakeProbeFiles, "delete_probe_own")
    data = await rig.service.counters("testapp", rig.effect())
    assert "frames" in data and tidy_notes(rig, "failed") == []
