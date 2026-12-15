"""Lane H2: the probe service against the fake app (virtual time): happy paths, every REFUSED with its packet count, FAILED
never latches, the three new UNKNOWNs, the verdict never before E + S, the hush window, the clock fit."""

from __future__ import annotations

import random
import struct

import pytest

from tests.appprobe_support import PCal, ProbeManifest, Sym
from tests.fakes.appprobe import FakeApp, FakeGdbList, FakeProbeFiles, Sd, World, pixel
from tests.fakes.manifests import FakeManifests
from tests.fakes.run import FakeRun
from threeds_mcp.appprobe.frame import FORMAT_NAMES
from threeds_mcp.appprobe.hush import HushStateError, HushWindows
from threeds_mcp.appprobe.service import ProbeService, files_deadline_s, frame_estimate_bytes
from threeds_mcp.appprobe.transport_files import Effect, ProbeFailed, Timing
from threeds_mcp.config import state_dir
from threeds_mcp.files.service import FilesFailed
from threeds_mcp.server.results import Reason, Refused, Unknown

pytestmark = pytest.mark.anyio
MANIFEST = ProbeManifest(
    name="testapp", title_id="000400000F3DE700", process_name="0MCPTEST", symbols=(Sym("mcpprobe_mailbox", 300000),),
)  # fmt: skip


class Rig:
    """Everything a service test needs, on one virtual clock."""

    def __init__(self, *, params=None, manifest=MANIFEST, hush_dir=None, **app_kw) -> None:
        self.world = World()
        self.sd = Sd(self.world)
        self.app = FakeApp(self.world, self.sd, **app_kw)
        self.app.start()
        self.files = FakeProbeFiles(self.world, self.sd)
        self.gdb = FakeGdbList()
        self.cal = PCal(params)
        self.hush_dir = hush_dir or state_dir()
        self.hush = self.reopen_hush()
        self.service = ProbeService(
            files=self.files, gdb=self.gdb, manifests=FakeManifests(manifest), calibration=self.cal, run=FakeRun(),
            hush=self.hush, timebase=self.world,
        )  # fmt: skip
        self.pending: list[str] = []  # marks not yet cleared
        self.marks: list[tuple[str, float]] = []
        self.left = 1e9

    def reopen_hush(self) -> HushWindows:
        """A hush record on the virtual clocks (a server restart reopens the same file)."""
        return HushWindows(self.hush_dir, self.world.wall, self.world.mono, "test-boot")

    def effect(self) -> Effect:
        def mark(text: str) -> None:
            self.pending.append(text)
            self.marks.append((text, self.world.t))

        return Effect(mark, self.pending.clear, lambda: self.left)

    def writes(self) -> list[str]:
        return [name for step, name, _ in self.files.log if step in ("req_stat", "go_stat")]


async def classify(rig: Rig, coro) -> tuple[str, Reason | None, object]:
    """('OK' | 'REFUSED' | 'FAILED' | 'UNKNOWN', reason, value) of one service call, as the gate maps the exceptions."""
    try:
        return "OK", None, await coro
    except Refused as exc:
        return "REFUSED", exc.reason, exc
    except Unknown as exc:
        return "UNKNOWN", exc.reason, exc
    except ProbeFailed as exc:
        return "FAILED", exc.reason, exc


async def test_status_sends_a_hello_then_state_and_reports_the_snapshot():
    rig = Rig()
    data = await rig.service.status("testapp", rig.effect())
    assert data["abi"] == "1.0" and data["build_id"] == "0123456789ab+probe" and "ready" in data["state"]
    assert data["fit"]["valid"] and data["fit"]["observations"] == 1
    assert rig.service.hello_seen(MANIFEST, 42) and not rig.service.hello_seen(MANIFEST, 43)
    first = len(rig.writes())
    data = await rig.service.status("testapp", rig.effect())  # a fit exists: no second hello, one state request
    assert len(rig.writes()) - first == 2 and data["fit"]["observations"] == 2
    assert rig.pending == [] and len(rig.marks) == 2
    cmds = [cmd for _, _, cmd in rig.app.accepted]
    assert cmds == [0, 1]


async def test_every_server_write_is_one_of_its_own_req_and_go_names():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    await rig.service.counters("testapp", rig.effect())
    names = {name for _, name, _ in rig.files.log if name}
    session = rig.service.transport.session
    for step, name, _ in rig.files.log:
        if step in ("req_stat", "go_stat"):
            assert name.startswith((f"req-{session:08x}-", f"go-{session:08x}-"))
    assert rig.files.created == {n for n in rig.files.created if n.startswith((f"req-{session:08x}", f"go-{session:08x}"))}
    assert names and all(not n.endswith(".tmp") for n in names)


async def test_counters_report_the_max_with_its_epoch_and_reset_is_its_own_command():
    rig = Rig()
    data = await rig.service.counters("testapp", rig.effect())
    assert data["frame_us_max"] == 49900 and data["max_epoch"] == 0 and data["counters"]["edges"] == 1234
    assert data["hist_ms"]["<17.5"] == 7300 and data["spans"][0]["name"] == "render"
    after = await rig.service.counters("testapp", rig.effect(), reset_max=True)
    assert after["frame_us_max"] == 49900 and after["max_epoch_after_reset"] == 1  # the counters read BEFORE the reset
    assert rig.app.frame_us_max == 0 and rig.app.max_epoch == 1
    assert [c for _, _, c in rig.app.accepted][-2:] == [1, 4]
    later = await rig.service.counters("testapp", rig.effect())
    assert later["frame_us_max"] == 0 and later["max_epoch"] == 1


async def test_log_returns_only_new_lines_and_counts_lost_to_wrap():
    rig = Rig(window_cap=120)
    for index in range(3):
        rig.app.log_line(f"edge {index}")
    first = await rig.service.log("testapp", rig.effect())
    assert [line.split(" ", 1)[1] for line in first["lines"]] == ["edge 0", "edge 1", "edge 2"] and first["lost_to_wrap"] == 0
    rig.app.log_line("edge 3")
    second = await rig.service.log("testapp", rig.effect())
    assert [line.split(" ", 1)[1] for line in second["lines"]] == ["edge 3"]
    for index in range(40):  # far more than the 120-byte window holds
        rig.app.log_line(f"burst {index:03d}")
    third = await rig.service.log("testapp", rig.effect(), max_lines=2)
    assert third["lost_to_wrap"] > 0 and len(third["lines"]) == 2 and third["omitted_older"] >= 0
    assert (await rig.service.log("testapp", rig.effect()))["lines"] == []


async def test_frame_decodes_to_the_apps_pixels_and_the_right_eye_is_no_eye():
    rig = Rig(params={"probe_frame_max_s": 120})
    out = await rig.service.frame("testapp", rig.effect(), screen="bottom", eye="left")
    head, rgb = out.frame.header, out.frame.to_rgb()
    assert (head.width, head.height, FORMAT_NAMES[head.format], head.screen) == (320, 240, "RGB565", 1)
    for x, y in ((0, 0), (319, 239), (17, 99), (200, 3)):
        r, g, b = pixel(1, x, y)
        assert tuple(rgb[(y * 320 + x) * 3 : (y * 320 + x) * 3 + 3]) == (r << 3 | r >> 2, g << 2 | g >> 4, b << 3 | b >> 2)
    assert out.png.startswith(b"\x89PNG")
    kind, reason, _ = await classify(rig, rig.service.frame("testapp", rig.effect(), screen="top", eye="right"))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NO_EYE)
    rig.app.is3d = True
    again = await rig.service.frame("testapp", rig.effect(), screen="top", eye="right")
    assert again.frame.header.eye == 1


async def test_too_big_reports_the_size_the_frame_needs_and_a_malformed_one_is_a_bad_answer():
    rig = Rig(params={"probe_frame_max_s": 120}, too_big=True)
    kind, reason, exc = await classify(rig, rig.service.frame("testapp", rig.effect(), screen="top", eye="left"))
    assert (kind, reason) == ("FAILED", Reason.PROBE_TOO_BIG)
    assert exc.data == {"needed_bytes": 400 * 240 * 4, "capacity_bytes": 288000}
    assert "384000" in exc.text and "288000" in exc.text and "MCPPROBE_FRAME_BYTES" in exc.text
    assert rig.pending == []  # the verdict was reached: the mark is clear, nothing latches
    bad = Rig(params={"probe_frame_max_s": 120}, too_big=True)
    original = bad.app._serve

    def serve_with_an_odd_seq(cand, sample_t):  # noqa: ANN001
        for delay in original(cand, sample_t):
            yield delay
        name = f"rsp-{cand.session:08x}-{cand.seq:08x}.bin"
        raw = bytearray(bad.sd.names[name])
        raw[32:36] = (3).to_bytes(4, "little")  # the payload's seq turns odd (the CRC is fixed up below)
        import zlib

        raw[0x18:0x1C] = (zlib.crc32(bytes(raw[32:])) & 0xFFFFFFFF).to_bytes(4, "little")
        bad.sd.names[name] = bytes(raw)

    bad.app._serve = serve_with_an_odd_seq  # type: ignore[method-assign]
    kind, reason, _ = await classify(bad, bad.service.frame("testapp", bad.effect(), screen="top", eye="left"))
    assert (kind, reason) == ("FAILED", Reason.PROBE_BAD_ANSWER)


async def test_frame_is_refused_at_the_defaults_with_zero_packets_and_the_deadline_matches():
    rig = Rig()
    timing = Timing.of(rig.cal)
    assert files_deadline_s(timing, 2, frame_bytes=320 * 240 * 3) == pytest.approx(88.0)  # PLAN 5: 10 + 25.5 + 52.5
    with pytest.raises(Refused) as exc:
        rig.service.precheck("frame", "testapp", screen="bottom", eye="left")
    assert exc.value.reason is Reason.PROBE_FRAME_TOO_SLOW
    assert "frame capacity (288000 B)" in exc.value.text and "MCPPROBE_FRAME_BYTES" in exc.value.text and "192000" in exc.value.text  # m4
    assert rig.files.log == [] and rig.gdb.calls == 0
    status = files_deadline_s(timing, 1)
    assert status == pytest.approx(86.0, abs=0.01)  # PLAN 5: 10 + 25.5 + 50.5
    # Review M2: a frame is budgeted at the app's CAPACITY (default 288 000 B, 64 + 288 000 B = two whole transfers = 60 s):
    # 10 + 25.5 + (5 + 5 + 5 + 2.5 + 5 + 60) = 118, not the 88 s of a bottom RGB565 screen
    capacity_deadline = files_deadline_s(timing, 2, frame_bytes=frame_estimate_bytes())
    assert capacity_deadline == pytest.approx(118.0)
    with pytest.raises(Refused):
        Rig(params={"probe_frame_max_s": 88.0}).service.precheck("frame", "testapp", screen="bottom", eye="left")
    rig2 = Rig(params={"probe_frame_max_s": 118.0})
    rig2.service.precheck("frame", "testapp", screen="bottom", eye="left")  # the same number: passes at exactly the bound


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"app": "nope"}, Reason.BAD_ARGUMENT),
    ],
)
async def test_precheck_refusals_send_nothing(kwargs, reason):
    rig = Rig()
    with pytest.raises(Refused) as exc:
        rig.service.precheck("status", **kwargs)
    assert exc.value.reason is reason and rig.files.log == [] and rig.gdb.calls == 0


async def test_a_manifest_without_probe_and_bad_arguments_are_refused_before_any_packet():
    plain = ProbeManifest(name="plain", title_id="000400000F3DE700", process_name="0MCPTEST", probe=False)
    rig = Rig(manifest=plain)
    for call in (
        lambda: rig.service.precheck("status", "plain"),
        lambda: rig.service.precheck("hush", "plain", seconds=5),
    ):
        with pytest.raises(Refused) as exc:
            call()
        assert exc.value.reason is Reason.PROBE_ABSENT
    rig = Rig()
    for kwargs, text in (({"seconds": 0}, "seconds"), ({"seconds": 601}, "seconds")):
        with pytest.raises(Refused) as exc:
            rig.service.precheck("hush", "testapp", **kwargs)
        assert exc.value.reason is Reason.BAD_ARGUMENT and text in exc.value.text
    with pytest.raises(Refused):
        rig.service.precheck("frame", "testapp", screen="middle")
    with pytest.raises(Refused):
        rig.service.precheck("frame", "testapp", screen="bottom", eye="right")
    with pytest.raises(Refused):
        rig.service.precheck("log", "testapp", max_lines=0)
    assert rig.files.log == [] and rig.gdb.calls == 0


async def test_console_dependent_refusals_come_after_read_only_packets_only():
    rig = Rig()
    rig.gdb.found = [p for p in rig.gdb.found if p.name != "0MCPTEST"]
    kind, reason, _ = await classify(rig, rig.service.status("testapp", rig.effect()))
    assert (kind, reason) == ("REFUSED", Reason.APP_NOT_RUNNING) and rig.files.log == []
    rig = Rig()
    rig.files.folder_exists = False
    kind, reason, _ = await classify(rig, rig.service.status("testapp", rig.effect()))
    assert (kind, reason) == ("REFUSED", Reason.PROBE_ABSENT)
    assert {step for step, _, _ in rig.files.log} == {"exists_folder"} and rig.writes() == []


async def test_an_unknown_abi_major_after_the_hello_is_failed_not_refused():
    """Review M1: the hello's req- and marker were written, so the call is FAILED (the state is known); never REFUSED."""
    rig = Rig()
    pub_cls = __import__("tests.fakes.appprobe", fromlist=["_hdr"])
    real_hdr = pub_cls._hdr
    pub_cls._hdr = lambda app, t: real_hdr(app, t)[:4] + struct.pack("<H", 2) + real_hdr(app, t)[6:]
    try:
        kind, reason, _ = await classify(rig, rig.service.status("testapp", rig.effect()))
    finally:
        pub_cls._hdr = real_hdr
    assert (kind, reason) == ("FAILED", Reason.PROBE_ABI) and len(rig.writes()) == 2
    assert not rig.service.hello_seen(MANIFEST, 42) and rig.pending == []


async def test_a_taken_req_name_is_refused_renews_the_session_and_sends_no_marker():
    rig = Rig()
    session = rig.service.transport.session
    rig.sd.names[f"req-{session:08x}-00000001.bin"] = b"x"
    kind, reason, _ = await classify(rig, rig.service.status("testapp", rig.effect()))
    assert (kind, reason) == ("REFUSED", Reason.PROBE_NAME_TAKEN)
    assert rig.files.marker_calls == [] and rig.service.transport.session != session
    data = await rig.service.status("testapp", rig.effect())  # the next call hellos on the new session
    assert data["fit"]["valid"]


async def test_no_answer_is_failed_never_before_e_plus_s_and_never_latches_and_drops_the_fit():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    link = rig.service._apps["testapp"].link  # noqa: SLF001
    rig.app.starve = 1.0
    rig.app.rng = random.Random(1)  # the app never polls again
    kind, reason, exc = await classify(rig, rig.service.log("testapp", rig.effect()))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NO_ANSWER) and "orphan" in exc.text
    timing = Timing.of(rig.cal)
    t_go = rig.files.marker_calls[-1]
    assert rig.world.t >= t_go + timing.put_s + timing.answer_ms / 1000 + timing.settle_ms / 1000  # E + S
    assert not link.fit.valid and rig.pending == []  # the verdict was reached: the marking is cleared
    assert rig.marks[-1][1] >= t_go


async def test_an_unanswered_hello_is_unknown_with_a_latch_reason():
    rig = Rig()
    rig.app.starve = 1.0
    rig.app.rng = random.Random(1)
    kind, reason, _ = await classify(rig, rig.service.status("testapp", rig.effect()))
    assert (kind, reason) == ("UNKNOWN", Reason.PROBE_HELLO_UNANSWERED)


async def test_a_lost_marker_reply_still_goes_through_the_verdict_and_an_answer_is_read():
    rig = Rig()
    rig.files.drop_marker_reply = True  # the marker is created, the reply never comes
    data = await rig.service.status("testapp", rig.effect())  # the hello is answered all the same
    assert data["fit"]["valid"]
    assert rig.pending == []


async def test_a_lost_marker_reply_and_a_dead_app_is_failed_not_unknown_when_the_final_stat_works():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    rig.files.drop_marker_reply = True
    rig.app.starve, rig.app.rng = 1.0, random.Random(1)
    kind, reason, _ = await classify(rig, rig.service.counters("testapp", rig.effect()))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NO_ANSWER)


async def test_an_unconfirmed_marker_with_a_failed_final_stat_is_unknown_marker_unsure():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    rig.files.drop_marker_reply = True
    rig.app.starve, rig.app.rng = 1.0, random.Random(1)
    rig.files.exists_error_after = rig.world.t + 0.5  # every stat after the marker fails, the final one too
    kind, reason, _ = await classify(rig, rig.service.counters("testapp", rig.effect()))
    assert (kind, reason) == ("UNKNOWN", Reason.PROBE_MARKER_UNSURE)


async def test_a_confirmed_marker_with_a_failed_final_stat_is_failed_for_state_and_unknown_for_hello():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    rig.app.starve, rig.app.rng = 1.0, random.Random(1)
    rig.files.exists_error_after = rig.world.t + 0.3
    kind, reason, exc = await classify(rig, rig.service.log("testapp", rig.effect()))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NO_ANSWER) and "final stat failed" in exc.text
    rig2 = Rig()
    rig2.app.starve, rig2.app.rng = 1.0, random.Random(1)
    rig2.files.exists_error_after = rig2.world.t + 0.3
    kind, reason, _ = await classify(rig2, rig2.service.status("testapp", rig2.effect()))
    assert (kind, reason) == ("UNKNOWN", Reason.PROBE_HELLO_UNANSWERED)


async def test_a_failure_before_the_marker_packet_leaves_only_an_inert_req_and_is_failed():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    rig.files.fail_next["go_stat"] = FilesFailed("put_new (stat): ConnectionResetError")
    marks = len(rig.marks)
    kind, reason, exc = await classify(rig, rig.service.log("testapp", rig.effect()))
    assert kind == "FAILED" and "inert req-" in exc.text
    assert rig.pending == [] and len(rig.marks) == marks  # no marker packet went out: nothing was marked in this call


async def test_the_pre_marker_budget_check_stops_before_the_marker_with_failed_deadline():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    rig.left = 5.0  # far less than the verdict from the marker's send needs
    marks = len(rig.marks)
    kind, reason, exc = await classify(rig, rig.service.counters("testapp", rig.effect()))
    assert (kind, reason) == ("FAILED", Reason.DEADLINE) and "nothing live" in exc.text
    assert len(rig.marks) == marks and len(rig.files.marker_calls) == 1  # only the first call's hello wrote a marker


async def test_a_cancel_inside_the_verdict_leaves_the_pending_effect_set():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    rig.app.starve, rig.app.rng = 1.0, random.Random(1)
    effect = rig.effect()
    calls = 0
    real_sleep = rig.world.sleep

    async def cancelling(seconds):  # the gate's deadline or a cancel strikes inside the verdict wait
        nonlocal calls
        calls += 1
        if rig.pending and calls > 3:
            raise KeyboardInterrupt("cancel")
        await real_sleep(seconds)

    rig.world.sleep = cancelling  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        await rig.service.counters("testapp", effect)
    assert rig.pending  # NOT cleared: the gate sees the marking and latches


async def test_crossed_bounds_name_the_fault_and_refuse_every_call_until_the_app_restarts():
    rig = Rig(rate=0.8)  # an app clock that runs 20 % slow: expiries would no longer be safe; the fit's bounds cross
    await rig.service.status("testapp", rig.effect())
    rig.world.advance(10.0)
    data = await rig.service.status("testapp", rig.effect())  # this call still returns its answer, with the fault named
    assert "clock_fault" in data
    assert rig.service._apps["testapp"].clock_fault  # noqa: SLF001
    kind, reason, _ = await classify(rig, rig.service.status("testapp", rig.effect()))
    assert (kind, reason) == ("REFUSED", Reason.PROBE_CLOCK)
    from threeds_mcp.server.facade import ProcessInfo

    rig.gdb.found = [ProcessInfo(77, "0MCPTEST")]  # the app restarted: a new pid, a new state
    rig.app.rate = 1.0
    rig.app.boot_t = rig.world.t - 3
    rig.app.nonce = 0xABCDEF01
    kind, reason, _ = await classify(rig, rig.service.status("testapp", rig.effect()))
    assert kind == "OK"


async def test_a_restart_the_server_did_not_see_makes_the_old_nonce_ignored_and_the_next_hello_resyncs():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    rig.app.nonce = 0x11112222  # same pid, new boot nonce (the server cannot tell)
    kind, reason, _ = await classify(rig, rig.service.counters("testapp", rig.effect()))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NO_ANSWER)
    assert rig.app.rejected >= 1
    data = await rig.service.status("testapp", rig.effect())  # the dropped fit sends a hello, which adopts the new nonce
    assert data["boot_nonce"] == "11112222" and data["fit"]["observations"] == 1


async def test_a_wake_makes_the_app_accept_only_a_hello_until_one_is_answered():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    rig.app.wake()
    kind, reason, _ = await classify(rig, rig.service.counters("testapp", rig.effect()))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NO_ANSWER)
    data = await rig.service.counters("testapp", rig.effect())
    assert data["frames"] > 0


async def test_a_response_with_a_bad_crc_is_failed_bad_answer():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    real = rig.app._serve

    def corrupting(cand, sample_t):
        yield from real(cand, sample_t)
        name = f"rsp-{cand.session:08x}-{cand.seq:08x}.bin"
        if name in rig.sd.names:
            data = bytearray(rig.sd.names[name])
            data[-1] ^= 0xFF
            rig.sd.names[name] = bytes(data)

    rig.app._serve = corrupting  # type: ignore[method-assign]
    kind, reason, _ = await classify(rig, rig.service.counters("testapp", rig.effect()))
    assert (kind, reason) == ("FAILED", Reason.PROBE_BAD_ANSWER) and rig.pending == []


async def test_the_poll_answer_window_must_be_twice_the_app_poll():
    rig = Rig(poll_s=2.0)  # poll_ms 2000 > probe_answer_ms / 2
    kind, reason, exc = await classify(rig, rig.service.status("testapp", rig.effect()))
    assert (kind, reason) == ("FAILED", Reason.BAD_ARGUMENT) and "poll_ms" in exc.text and len(rig.writes()) == 2  # M1: the hello wrote


async def test_a_refusal_after_a_write_in_the_same_call_is_failed_and_one_before_any_write_stays_refused():
    """Review M1 (reproduced): counters with a hello first, then the command's own req- name taken. The hello wrote, so the
    PROBE_NAME_TAKEN of the second request is FAILED. The same name taken on the FIRST request of a call is still REFUSED."""
    rig = Rig()
    session = rig.service.transport.session
    rig.sd.names[f"req-{session:08x}-00000002.bin"] = b"x"  # the second request of this session
    kind, reason, exc = await classify(rig, rig.service.counters("testapp", rig.effect()))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NAME_TAKEN) and "already written" in exc.text
    assert [n for n in rig.writes() if n.startswith(("req-", "go-"))][:2] == [f"req-{session:08x}-00000001.bin", rig.writes()[1]]
    assert rig.pending == []
    rig = Rig()
    session = rig.service.transport.session
    rig.sd.names[f"req-{session:08x}-00000001.bin"] = b"x"
    kind, reason, _ = await classify(rig, rig.service.counters("testapp", rig.effect()))
    assert (kind, reason) == ("REFUSED", Reason.PROBE_NAME_TAKEN) and not any(s in ("req_open_sent", "go_open_sent") for s, _, _ in rig.files.log)


async def test_a_reset_whose_request_name_is_taken_after_the_state_is_failed():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())  # a fit exists: counters sends a state, then the reset
    session = rig.service.transport.session
    rig.sd.names[f"req-{session:08x}-00000003.bin"] = b"x"  # the status was seq 1 (a hello); the state of this call is seq 2, its reset is seq 3
    kind, reason, _ = await classify(rig, rig.service.counters("testapp", rig.effect(), reset_max=True))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NAME_TAKEN)
    assert rig.app.max_epoch == 0  # the reset was never requested


async def test_the_polls_and_the_final_stat_are_capped_at_probe_put_s():
    """Review m3: the formula budgets F = probe_put_s for every stat of the verdict, so the transport passes that cap."""
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    answers = [(name, cap) for name, cap in rig.files.stat_caps if name.startswith("rsp-")]
    assert answers and all(cap == rig.service.transport.timing().put_s for _, cap in answers), answers


# ------------------------------------------------------------------------------------------ hush
async def test_hush_writes_the_precautionary_window_before_the_first_byte_and_narrows_it_on_the_answer():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    seen: list[float | None] = []

    def watch(step: str, name: str) -> None:
        if step == "req_stat" and not seen:
            entry = rig.hush.active("testapp")
            seen.append(None if entry is None else entry.until_wall)

    rig.files.on_step = watch
    begin_wall = rig.world.wall()
    data = await rig.service.hush("testapp", 30, rig.effect())
    assert seen and seen[0] is not None  # the entry was on disk when the request's first packet (its stat) went out
    pessimistic = seen[0]
    timing = Timing.of(rig.cal)
    # E <= begin + 2P + W, until = E + arg + S + margin (review m14: this used to compare with `now + 30 - 30`)
    assert pessimistic >= begin_wall + 2 * timing.put_s + timing.answer_ms / 1000 + 30 + timing.settle_ms / 1000 + timing.margin_ms / 1000
    entry = rig.hush.active("testapp")
    assert entry is not None and entry.until_wall < pessimistic and data["window_narrowed"]
    rig.world.advance(1.0)
    hush_end_wall = rig.world.wall_base + (rig.app.hush_intervals[-1][1] - 1000.0) if rig.app.hush_intervals else None
    assert rig.app.hushed or hush_end_wall is not None
    assert entry.until_wall >= rig.world.wall_base + (rig.app._hush_start_t - 1000.0) + 30 - 0.001  # noqa: SLF001
    assert timing.margin_ms > 0


async def test_hush_refuses_when_the_window_cannot_be_written_and_sends_nothing():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    before = len(rig.writes())

    def broken(self, entries):  # noqa: ANN001
        raise HushStateError("disk full")

    HushWindows._store, original = broken, HushWindows._store  # type: ignore[method-assign]
    try:
        kind, reason, _ = await classify(rig, rig.service.hush("testapp", 10, rig.effect()))
    finally:
        HushWindows._store = original  # type: ignore[method-assign]
    assert (kind, reason) == ("REFUSED", Reason.STATE_DIR_UNUSABLE) and len(rig.writes()) == before
    assert rig.hush.active("testapp") is None


async def test_every_probe_tool_is_refused_while_the_window_is_open_with_zero_packets_and_a_restart_keeps_it():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    await rig.service.hush("testapp", 30, rig.effect())
    ops, calls = len(rig.files.log), rig.gdb.calls
    for tool, extra in (("status", {}), ("counters", {}), ("log", {}), ("frame", {"screen": "top"}), ("hush", {"seconds": 5})):
        with pytest.raises(Refused) as exc:
            rig.service.precheck(tool, "testapp", **extra)
        assert exc.value.reason is Reason.PROBE_HUSHED
    assert len(rig.files.log) == ops and rig.gdb.calls == calls
    reopened = rig.reopen_hush()  # a server restart
    assert reopened.active("testapp") is not None
    rig.world.advance(700.0)
    rig.service.precheck("status", "testapp")  # the window is over


async def test_no_answer_to_a_hush_is_failed_and_keeps_the_pessimistic_window():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    rig.app.starve, rig.app.rng = 1.0, random.Random(1)
    kind, reason, exc = await classify(rig, rig.service.hush("testapp", 20, rig.effect()))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NO_ANSWER) and "no hush is known" in exc.text
    entry = rig.hush.active("testapp")
    timing = Timing.of(rig.cal)
    assert entry is not None and entry.until_wall >= rig.world.wall() - 1  # still open
    assert entry.until_wall > rig.world.wall_base + (rig.files.marker_calls[-1] - 1000.0) + timing.put_s + timing.answer_ms / 1000 + 20


async def test_a_bad_answer_to_a_hush_is_unknown_and_the_window_stays():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    real = rig.app._serve

    def corrupting(cand, sample_t):
        yield from real(cand, sample_t)
        name = f"rsp-{cand.session:08x}-{cand.seq:08x}.bin"
        if name in rig.sd.names:
            rig.sd.names[name] = rig.sd.names[name][:-1] + b"\xee"

    rig.app._serve = corrupting  # type: ignore[method-assign]
    kind, reason, _ = await classify(rig, rig.service.hush("testapp", 20, rig.effect()))
    assert (kind, reason) == ("UNKNOWN", Reason.PROBE_HUSH_UNREADABLE)
    assert rig.hush.active("testapp") is not None


async def test_a_failed_final_stat_after_a_hush_is_failed_with_the_pessimistic_window():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    rig.app.starve, rig.app.rng = 1.0, random.Random(1)
    rig.files.exists_error_after = rig.world.t + 0.3
    kind, reason, _ = await classify(rig, rig.service.hush("testapp", 20, rig.effect()))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NO_ANSWER) and rig.hush.active("testapp") is not None


async def test_the_window_is_dropped_when_another_tools_osdata_no_longer_lists_the_pid():
    from threeds_mcp.server.facade import ProcessInfo

    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    await rig.service.hush("testapp", 30, rig.effect())
    assert rig.service.note_processes([ProcessInfo(42, "0MCPTEST")]) == []  # same pid: kept
    assert rig.hush.active("testapp") is not None
    assert rig.service.note_processes([ProcessInfo(99, "0MCPTEST")]) == ["testapp"]  # a restarted app is not hushed
    assert rig.hush.active("testapp") is None


async def test_the_first_status_after_a_hush_proves_it_and_names_the_window_it_covered():
    rig = Rig(poll_s=0.25)
    await rig.service.status("testapp", rig.effect())
    await rig.service.hush("testapp", 20, rig.effect())
    rig.world.advance(25.0)  # the hush is over; the window of the SERVER stays until later, so go around the precheck
    data = await rig.service.status("testapp", rig.effect())
    proof = data["hush_proof"]
    assert proof["polls_frozen"] and proof["fs_calls_frozen"] and proof["hush_count_advanced_by_one"]
    start_wall, end_wall = proof["covered_server_wall"]
    assert 19.0 < end_wall - start_wall < 21.5
    assert rig.app.hush_intervals and abs((start_wall - rig.world.wall_base) - (rig.app.hush_intervals[0][0] - 1000.0)) < 1.0


# ------------------------------------------------------------------------------------------ H1's contract (fix notes, "For lane H2")
async def test_an_expiry_of_exactly_zero_sends_a_hello_first_and_writes_nothing_for_the_failed_try():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    link = rig.service._apps["testapp"].link  # noqa: SLF001
    real, calls = link.fit.expiry, {"n": 0}

    def zero_once(expiry_server_ms, now_ms):  # noqa: ANN001 - the masked expiry lands on exactly 0 for the first estimate
        calls["n"] += 1
        return 0 if calls["n"] == 1 else real(expiry_server_ms, now_ms)

    link.fit.expiry = zero_once  # type: ignore[method-assign]
    before = [cmd for _, _, cmd in rig.app.accepted]
    writes = len(rig.writes())
    data = await rig.service.counters("testapp", rig.effect())
    assert data["frames"] > 0
    assert [cmd for _, _, cmd in rig.app.accepted][len(before):] == [0, 1]  # a hello, then the state
    assert len(rig.writes()) - writes == 4  # two exchanges; the try that found the 0 wrote nothing
    assert link.fit.valid


async def test_a_log_cursor_ahead_of_the_head_is_dropped_and_read_again_from_the_start():
    rig = Rig()
    rig.app.log_line("one")
    first = await rig.service.log("testapp", rig.effect())
    assert len(first["lines"]) == 1
    rig.service._apps["testapp"].log_to = 0x7FFF0000  # noqa: SLF001 - a cursor far ahead of the ring (e.g. a restarted ring)
    again = await rig.service.log("testapp", rig.effect())
    assert [line.split(" ", 1)[1] for line in again["lines"]] == ["one"]


async def test_the_log_reports_lost_bytes_in_bytes():
    rig = Rig(window_cap=80)
    rig.app.log_line("a" * 30)
    await rig.service.log("testapp", rig.effect())
    for index in range(10):
        rig.app.log_line(f"burst {index:02d} " + "b" * 20)
    data = await rig.service.log("testapp", rig.effect())
    assert data["lost_to_wrap"] > 0 and data["lost_to_wrap_unit"] == "bytes"


def test_probe_bad_request_never_reaches_a_tool_result():
    from threeds_mcp.appprobe.abi import REASON_BAD_REQUEST, ProbeDecodeError
    from threeds_mcp.appprobe.transport_files import decode_failure

    with pytest.raises(AssertionError):
        decode_failure(ProbeDecodeError(REASON_BAD_REQUEST, "x"), "test")


def test_decoder_error_classes_map_to_the_plans_result_classes():
    from threeds_mcp.appprobe.abi import REASON_ABI, REASON_BAD_ANSWER, REASON_HUSH_UNREADABLE, REASON_TORN, ProbeDecodeError
    from threeds_mcp.appprobe.transport_files import decode_failure

    assert isinstance(decode_failure(ProbeDecodeError(REASON_ABI, "x", result_class="REFUSED"), "w"), Refused)
    assert isinstance(decode_failure(ProbeDecodeError(REASON_HUSH_UNREADABLE, "x", result_class="UNKNOWN"), "w"), Unknown)
    for reason, expected in ((REASON_BAD_ANSWER, Reason.PROBE_BAD_ANSWER), (REASON_TORN, Reason.PROBE_TORN)):
        failure = decode_failure(ProbeDecodeError(reason, "x"), "w")
        assert isinstance(failure, ProbeFailed) and failure.reason is expected


# ------------------------------------------------------------------------------------------ the fix round (PRE-REVIEW-H2)
def _wall(rig: Rig, server_t: float) -> float:
    return rig.world.wall_base + (server_t - 1000.0)


def _late_polls(rig: Rig, until_t: float) -> None:
    """The app skips every poll before server time ``until_t`` (a starved probe thread), then polls normally."""
    rig.app.starve = 1.0
    rig.app.rng = type("Late", (), {"random": lambda _self: 0.0 if rig.world.t < until_t else 1.0})()


async def test_b1_the_window_follows_the_real_expiry_when_the_req_put_stalls_past_p():
    """B1: the pessimistic window assumed t_go <= begin + P. The hook extends it to the real E + arg + S + margin."""
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    rig.files.stalls["req_stat"] = 12.0  # the req- put takes 12 s, P is 5 s (a lock wait; the fake ignores the cap)
    seen: dict[str, float] = {}

    def watch(step: str, name: str) -> None:
        if step == "go_stat" and not seen:
            entry = rig.hush.active("testapp")
            seen.update(t_go=rig.world.t, until=-1.0 if entry is None else entry.until_wall)

    rig.files.on_step = watch
    await rig.service.hush("testapp", 10, rig.effect())
    timing = Timing.of(rig.cal)
    needed = _wall(rig, seen["t_go"]) + timing.put_s + timing.answer_ms / 1000 + 10 + timing.settle_ms / 1000  # E + arg + S
    assert seen["until"] >= needed, f"the window on disk when the marker went out ends {needed - seen['until']:.1f} s short of E + arg + S"


async def test_b1_a_late_check_after_a_stalled_req_put_is_inside_the_window_when_the_answer_is_lost():
    """B1 against the fake app: the app checks as late as it can (just before E); the answer cannot be read, so the window
    stays as the hook left it, and it must cover the app's true hush end."""
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    rig.files.stalls["req_stat"] = 12.0
    _late_polls(rig, rig.world.t + 19.0)  # E = t_go + 8 = begin + about 20
    rig.files.fail_next["get"] = FilesFailed("get: ConnectionResetError")
    kind, reason, _ = await classify(rig, rig.service.hush("testapp", 10, rig.effect()))
    assert (kind, reason) == ("UNKNOWN", Reason.PROBE_HUSH_UNREADABLE)
    assert rig.app.hush_spans, "the app set its hush"
    entry = rig.hush.active("testapp")
    true_end = _wall(rig, rig.app.hush_spans[-1][2])
    assert entry is not None and entry.until_wall >= true_end, f"the window ends {true_end - entry.until_wall:.1f} s before the real hush"


async def test_b1_a_zero_expiry_and_a_slow_re_hello_inside_a_hush_still_get_the_real_window():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    link = rig.service._apps["testapp"].link  # noqa: SLF001
    real, calls = link.fit.expiry, {"n": 0}

    def zero_once(expiry_server_ms, now_ms):  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] == 1:
            rig.files.stalls["req_stat"] = 6.0  # the re-hello's req- and then the hush's req- both take 6 s (> P)
            return 0
        return real(expiry_server_ms, now_ms)

    link.fit.expiry = zero_once  # type: ignore[method-assign]
    goes: list[tuple[float, float]] = []

    def watch(step: str, name: str) -> None:
        if step == "go_stat":
            entry = rig.hush.active("testapp")
            goes.append((rig.world.t, -1.0 if entry is None else entry.until_wall))

    rig.files.on_step = watch
    await rig.service.hush("testapp", 10, rig.effect())
    assert len(goes) == 2  # the re-hello's marker, then the hush's
    timing = Timing.of(rig.cal)
    t_go, until = goes[-1]
    assert t_go - 1000.0 > 12.0  # the re-hello and the hush's own req- really did take the time
    assert until >= _wall(rig, t_go) + timing.put_s + timing.answer_ms / 1000 + 10 + timing.settle_ms / 1000


async def test_b1_a_window_that_cannot_be_extended_stops_before_the_marker_with_failed_and_keeps_the_old_entry():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    real_begin, calls = HushWindows.begin, {"n": 0}

    def second_fails(self, app, pid, nonce, until):  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] == 2:
            raise HushStateError("disk full")
        return real_begin(self, app, pid, nonce, until)

    markers = len(rig.files.marker_calls)
    HushWindows.begin = second_fails  # type: ignore[method-assign]
    try:
        kind, reason, exc = await classify(rig, rig.service.hush("testapp", 10, rig.effect()))
    finally:
        HushWindows.begin = real_begin  # type: ignore[method-assign]
    assert (kind, reason) == ("FAILED", Reason.STATE_DIR_UNUSABLE) and "inert req-" in exc.text
    assert len(rig.files.marker_calls) == markers and rig.pending == []  # no marker packet, nothing marked
    assert rig.hush.active("testapp") is not None  # the pre-written entry stays


async def test_b2_a_crossed_fit_never_narrows_the_window_it_extends_it_and_the_result_is_unknown():
    """B2: a 2 s lag of the app clock crosses the fit with the hush answer itself; the stale lower bound would narrow the
    window below the real end and return OK."""
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    rig.world.advance(5.0)
    rig.app.boot_t += 2.0  # the app's tick clock lost 2 s (an unseen pause)
    kind, reason, exc = await classify(rig, rig.service.hush("testapp", 10, rig.effect()))
    assert (kind, reason) == ("UNKNOWN", Reason.PROBE_HUSH_UNREADABLE) and "crossed" in exc.text
    assert rig.service._apps["testapp"].clock_fault  # noqa: SLF001
    assert rig.app.hush_spans
    entry = rig.hush.active("testapp")
    true_end = _wall(rig, rig.app.hush_spans[-1][2])
    assert entry is not None and entry.until_wall >= true_end, f"the window ends {true_end - entry.until_wall:.2f} s before the real hush"
    assert rig.pending == []  # the verdict was reached: the marking is cleared (the UNKNOWN is the hush's own)


async def test_m3_a_hush_answer_whose_end_is_impossible_is_unknown_and_never_narrows(monkeypatch):
    """Review m3 (bound corrected by RECHECK Rm1): hush_until - app_ms must lie in
    [arg - ((SWEEP_TMPS_MAX + 1) * op + margin), (exp - app_ms) + arg]; anything else is an app bug."""
    from threeds_mcp.appprobe import service as service_module
    from threeds_mcp.appprobe.request import HushPayload
    from threeds_mcp.appprobe.service import SWEEP_TMPS_MAX

    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    real = service_module.parse_hush_payload

    gap = round((SWEEP_TMPS_MAX + 1) * rig.cal.param("probe_op_ms") + rig.cal.param("probe_clock_margin_ms"))
    seen: dict[str, int] = {}
    exchange = rig.service.transport.exchange

    async def spy(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        answer = await exchange(*args, **kwargs)
        seen["app_ms"] = answer.response.app_ms                         # the sample the span is counted from
        return answer

    monkeypatch.setattr(rig.service.transport, "exchange", spy)

    def span_of(target: int):  # noqa: ANN202
        def forged(payload):  # noqa: ANN001, ANN202
            return HushPayload((seen["app_ms"] + target) % (1 << 32), real(payload).clock_epoch)
        return forged

    lowest = 20_000 - gap                                              # the shortest span the real core can answer with
    for target in (lowest - 1, 0, 20_000 + 10_000_000):                # one ms past the gap; all the way down; far past the request's own expiry
        monkeypatch.setattr(service_module, "parse_hush_payload", span_of(target))
        rig.world.advance(700.0)  # outwait the previous window
        kind, reason, _ = await classify(rig, rig.service.hush("testapp", 20, rig.effect()))
        assert (kind, reason) == ("UNKNOWN", Reason.PROBE_HUSH_UNREADABLE), target
        entry = rig.hush.active("testapp")
        assert entry is not None and entry.until_wall > rig.world.wall() + 5, "not narrowed to anything the forged end says"
    monkeypatch.setattr(service_module, "parse_hush_payload", span_of(lowest))
    rig.world.advance(700.0)
    kind, reason, _ = await classify(rig, rig.service.hush("testapp", 20, rig.effect()))
    assert (kind, reason) == ("OK", None), "exactly the largest gap the core can have between its check and its sample is sane"


async def test_m4_the_answer_window_rule_is_checked_on_every_call_not_only_in_the_hello():
    rig = Rig(poll_s=1.2)  # poll_ms 1200: 2400 <= probe_answer_ms 3000, so the hello passes
    await rig.service.status("testapp", rig.effect())
    rig.cal.params["probe_answer_ms"] = 2000.0  # < 2 x 1200
    writes = len(rig.writes())
    kind, reason, exc = await classify(rig, rig.service.counters("testapp", rig.effect()))  # a valid fit: no hello would run
    assert (kind, reason) == ("REFUSED", Reason.BAD_ARGUMENT) and "poll_ms" in exc.text
    assert len(rig.writes()) == writes  # nothing was sent


async def test_m5_a_hello_that_crosses_the_fit_stops_the_call_with_its_answer_and_sends_nothing_more():
    rig = Rig(rate=0.8)  # an app clock 20 % slow
    await rig.service.status("testapp", rig.effect())
    rig.world.advance(10.0)
    state = rig.service._apps["testapp"]  # noqa: SLF001
    state.link.hello_session = None  # the app is on another session: this call must hello first
    writes = len(rig.writes())
    data = await rig.service.counters("testapp", rig.effect(), reset_max=True)
    assert data["frames"] > 0 and "clock_fault" in data and "not sent" in data["reset"]
    assert len(rig.writes()) - writes == 2  # the hello's req- and go-, and nothing after the crossing
    log = await classify(rig, rig.service.log("testapp", rig.effect()))
    assert log[:2] == ("REFUSED", Reason.PROBE_CLOCK)  # the latched fault refuses the next call before any packet


async def test_m6_a_state_answer_with_an_unknown_abi_is_failed_bad_answer_not_refused():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())  # the hello settles the ABI of this boot
    fakes = __import__("tests.fakes.appprobe", fromlist=["_hdr"])
    real_hdr = fakes._hdr
    fakes._hdr = lambda app, t: real_hdr(app, t)[:4] + struct.pack("<H", 2) + real_hdr(app, t)[6:]
    try:
        kind, reason, _ = await classify(rig, rig.service.counters("testapp", rig.effect()))
    finally:
        fakes._hdr = real_hdr
    assert (kind, reason) == ("FAILED", Reason.PROBE_BAD_ANSWER)


async def test_m8_the_clock_observation_uses_the_stat_that_saw_the_answer_not_the_end_of_a_long_read():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    link = rig.service._apps["testapp"].link  # noqa: SLF001
    rig.files.stalls["get"] = 20.0  # a slow read of a small answer
    from threeds_mcp.appprobe.request import CMD_STATE
    from threeds_mcp.appprobe.service import STATE_FILE_BYTES

    answer = await rig.service.transport.exchange(link, CMD_STATE, effect=rig.effect(), answer_bytes=STATE_FILE_BYTES + 16400)
    assert answer.t_seen_ms - answer.t_go_ms < 5_000.0, "t_seen includes the whole read"


async def test_m10_a_second_process_with_the_same_name_does_not_drop_a_live_entry():
    from threeds_mcp.server.facade import ProcessInfo

    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    await rig.service.hush("testapp", 30, rig.effect())
    assert rig.service.note_processes([ProcessInfo(42, "0MCPTEST"), ProcessInfo(77, "0mcptest ")]) == []  # either order, either case
    assert rig.service.note_processes([ProcessInfo(77, "0MCPTEST"), ProcessInfo(42, "0MCPTEST")]) == []
    assert rig.hush.active("testapp") is not None
    assert rig.service.note_processes([ProcessInfo(77, "0MCPTEST")]) == ["testapp"]


async def test_m2_the_frame_budget_is_the_apps_capacity_in_the_precheck_the_tool_budget_and_the_body():
    import dataclasses

    rig = Rig(params={"probe_frame_max_s": 150.0})
    await rig.service.status("testapp", rig.effect())
    state = rig.service._apps["testapp"]  # noqa: SLF001
    assert rig.service.frame_capacity("testapp") == 288_000
    state.header = dataclasses.replace(state.header, frame_bytes=32 + 576_000)  # a wide top screen / RGBA8 app
    assert rig.service.frame_capacity("testapp") == 576_000
    timing = Timing.of(rig.cal)
    wide = files_deadline_s(timing, 2, frame_bytes=frame_estimate_bytes(576_000))
    assert wide == pytest.approx(10 + 25.5 + (5 + 5 + 5 + 2.5 + 5 + 90))  # three whole transfers
    rig.service.precheck("frame", "testapp", screen="top", eye="left")  # 148 s <= 150 s
    rig.cal.params["probe_frame_max_s"] = 140.0
    with pytest.raises(Refused) as exc:
        rig.service.precheck("frame", "testapp", screen="top", eye="left")  # the default capacity (118 s) would have passed it
    assert exc.value.reason is Reason.PROBE_FRAME_TOO_SLOW


class GateDeadline(BaseException):
    """The gate's deadline or a client cancel: like ``CancelledError`` it is not an ``Exception``, so no ``except Exception``
    in the transport may swallow it."""


@pytest.mark.parametrize("step", ["go_open", "go_write", "poll", "final_stat", "read"])
async def test_a_deadline_inside_any_step_after_the_markers_open_packet_is_never_a_result_and_leaves_the_marking_set(step):
    """Review m14 / B2.3: a deterministic matrix of 'a stall at this step, the gate's deadline strikes inside it'. Whatever the
    step, the exception is not turned into FAILED (or anything else) by the transport, and the pending-effect marking stays
    set, so the gate makes it UNKNOWN + latch."""
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    if step == "final_stat":
        rig.app.starve, rig.app.rng = 1.0, random.Random(1)  # no answer: the wait runs to E + S and the final stat
    timing = Timing.of(rig.cal)
    sent_before = len(rig.files.marker_sent)
    hits: list[str] = []

    def strike(name_step: str, name: str) -> None:
        if len(rig.files.marker_sent) == sent_before:
            return  # the marker's open packet has not gone out yet
        final_from = rig.files.marker_sent[-1] + timing.put_s + timing.answer_ms / 1000  # inside the last stretch: E + S is later
        want = {
            "go_open": name_step == "go_open" and name.startswith("go-"),
            "go_write": name_step == "go_write" and name.startswith("go-"),
            "poll": name_step == "exists" and not hits and rig.world.t < final_from,
            "final_stat": name_step == "exists" and rig.world.t >= final_from + timing.settle_ms / 1000,
            "read": name_step == "get",
        }[step]
        if want:
            hits.append(name_step)
            raise GateDeadline(step)

    rig.files.on_step = strike
    rig.files.stalls[{"go_open": "go_open", "go_write": "go_write"}.get(step, "exists")] = 0.4  # a stall at that step
    with pytest.raises(GateDeadline):
        await rig.service.counters("testapp", rig.effect())
    assert hits and rig.pending, f"{step}: the marking must stay set when the deadline strikes inside the verdict"
    assert len(rig.marks) == 2  # the hello's and this call's marker


async def test_the_pending_marking_is_cleared_only_by_a_finished_verdict_and_the_wait_never_ends_before_e_plus_s():
    """The other side of the matrix: with no deadline, every one of those stalls still ends in a verdict (never earlier than
    E + S for a missing answer) and clears the marking."""
    for stalled in ("go_open", "go_write", "exists", "get"):
        rig = Rig()
        await rig.service.status("testapp", rig.effect())
        rig.files.stalls[stalled] = 0.4
        rig.app.starve, rig.app.rng = 1.0, random.Random(1)
        kind, reason, _ = await classify(rig, rig.service.counters("testapp", rig.effect()))
        timing = Timing.of(rig.cal)
        assert (kind, reason) == ("FAILED", Reason.PROBE_NO_ANSWER), stalled
        assert rig.world.t >= rig.files.marker_calls[-1] + timing.put_s + timing.answer_ms / 1000 + timing.settle_ms / 1000 - 1e-6, stalled  # E + S
        assert rig.pending == [], stalled


# ------------------------------------------------------------------------------------------ PM8's hostile requests (review B2)
async def test_a_stale_nonce_request_goes_through_put_new_and_the_full_verdict_and_is_counted_by_the_app():
    rig = Rig()
    before = await rig.service.status("testapp", rig.effect())
    await rig.service.status("testapp", rig.effect())  # a state request: the fit now exists
    stats = (rig.app.rejected, rig.app.expired)
    writes_before = len(rig.writes())
    sent_at = rig.world.t
    kind, reason, exc = await classify(rig, rig.service.submit_raw("testapp", rig.effect(), stale_nonce=0x0BADBEEF))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NO_ANSWER), exc
    assert len(rig.writes()) - writes_before == 2, "both names were put with put_new (req- and go-)"
    window = 3.0 + 5.0 + Timing.of(rig.cal).settle_ms / 1000  # W + P + S: the verdict went through E + S
    assert rig.world.t - rig.files.marker_calls[-1] >= window and rig.world.t > sent_at
    assert rig.pending == [] and (rig.app.rejected, rig.app.expired) == (stats[0] + 1, stats[1])
    after = await rig.service.status("testapp", rig.effect())  # the fit was dropped by the NO_ANSWER: a hello, then the proof
    assert after["rejected"] == before["rejected"] + 1 and after["expired"] == before["expired"]


async def test_an_expired_request_is_never_answered_and_is_counted_expired_by_exactly_one():
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    await rig.service.status("testapp", rig.effect())
    stats = (rig.app.rejected, rig.app.expired)
    answers_before = sum(1 for _t, what in rig.app.effects if what.startswith("answer"))
    kind, reason, exc = await classify(rig, rig.service.submit_raw("testapp", rig.effect(), expired=True))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NO_ANSWER), exc
    assert (rig.app.rejected, rig.app.expired) == (stats[0], stats[1] + 1)
    assert sum(1 for _t, what in rig.app.effects if what.startswith("answer")) == answers_before
    assert rig.pending == []


async def test_a_hostile_request_is_a_state_request_only_and_a_stale_nonce_must_be_stale():
    from threeds_mcp.appprobe.request import CMD_HUSH, CMD_RESET

    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    await rig.service.status("testapp", rig.effect())
    link = rig.service._apps["testapp"].link  # noqa: SLF001
    for cmd, arg in ((CMD_HUSH, 5), (CMD_RESET, 0), (2, 0)):
        for kw in ({"force_nonce": 0x1234}, {"force_exp_past": True}):
            with pytest.raises(Refused) as exc:
                await rig.service.transport.exchange(link, cmd, effect=rig.effect(), answer_bytes=64, arg=arg, **kw)
            assert exc.value.reason is Reason.BAD_ARGUMENT
    with pytest.raises(Refused):
        await rig.service.transport.exchange(link, 1, effect=rig.effect(), answer_bytes=64, force_nonce=link.nonce)
    with pytest.raises(Refused):
        await rig.service.transport.exchange(link, 1, effect=rig.effect(), answer_bytes=64, force_nonce=0)
    kind, reason, _ = await classify(rig, rig.service.submit_raw("testapp", rig.effect()))  # neither hostile option
    assert (kind, reason) == ("REFUSED", Reason.BAD_ARGUMENT)
    assert rig.app.accepted[-1][2] == 1 and len(rig.app.accepted) == 2  # nothing hostile was ever taken as a command
    assert rig.pending == []


async def test_a_hostile_request_with_an_app_that_answers_anyway_comes_back_as_an_answer_not_a_failure():
    """H10 / H12 are the ROW's to fail: an app that answers a stale or expired request gives the script an Answer (OK)."""
    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    await rig.service.status("testapp", rig.effect())
    rig.app.nonce_checked = False  # type: ignore[attr-defined]
    real_parse = rig.app._parse  # noqa: SLF001

    def lax(raw, cand):  # noqa: ANN001, ANN202
        parsed = real_parse(raw, cand)
        return None if parsed is None else (parsed[0], parsed[1], parsed[2], parsed[3], rig.app.nonce)  # the broken app ignores the nonce

    rig.app._parse = lax  # type: ignore[method-assign]
    kind, reason, value = await classify(rig, rig.service.submit_raw("testapp", rig.effect(), stale_nonce=0x0BADBEEF))
    assert kind == "OK" and value.response.cmd == 1


# ------------------------------------------------------------------------------------------ a transcript line that fails after a marker (review m2)
async def test_a_transcript_failure_after_the_marker_runs_the_verdict_then_raises_it_for_the_gate_to_latch():
    """put_new's `finally` records its line; a RecordError there, after the marker was created, must not be swallowed as a plain
    marker failure (the call would end OK or FAILED with its transcript line missing and no latch, SR-5). The verdict still
    runs to its end and clears the mark; then the RecordError is raised."""
    from threeds_mcp.run import RecordError

    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    await rig.service.status("testapp", rig.effect())  # a fit exists
    rig.files.fail_next["go_write"] = RecordError("write_failed", "the transcript line could not be made durable")
    start = rig.world.t
    with pytest.raises(RecordError):
        await rig.service.counters("testapp", rig.effect())
    assert rig.pending == []  # the verdict was reached and the mark cleared before the error went up
    assert rig.world.t - start >= 0.3  # (the verdict waited for the answer or E + S; it did not return at the failure)
    assert rig.app.accepted[-1][2] == 1, "the marker existed and the app answered it"


async def test_a_transcript_failure_at_the_marker_wins_over_an_unreadable_answer_too():
    """RECHECK Rm2: the same RecordError with an answer that exists but cannot be read (the ``get`` fails). The verdict's ProbeFailed
    branch used to drop it: the call ended FAILED PROBE_BAD_ANSWER, the put_new line missing, no latch."""
    from threeds_mcp.run import RecordError

    rig = Rig()
    await rig.service.status("testapp", rig.effect())
    await rig.service.status("testapp", rig.effect())
    rig.files.fail_next["go_write"] = RecordError("write_failed", "the transcript line could not be made durable")
    rig.files.fail_next["get"] = FilesFailed("get: ConnectionResetError: reset")
    with pytest.raises(RecordError) as caught:
        await rig.service.counters("testapp", rig.effect())
    assert isinstance(caught.value.__cause__, ProbeFailed) and caught.value.__cause__.reason is Reason.PROBE_BAD_ANSWER
    assert rig.pending == [], "the verdict was reached and the mark cleared before the error went up"


async def test_the_gate_latches_for_a_transcript_failure_after_a_marker(isolated_env):
    from tests.server_helpers import Harness  # noqa: F401 - the module exists for the other gate tests
    from tests.test_gate_effect_pending import build, spec
    from threeds_mcp.run import RecordError

    async def n3ds_t_marked(session):
        session.mark_effect_pending("the marker may exist")
        session.clear_effect_pending()  # the transport cleared it before it re-raised
        raise RecordError("write_failed", "the transcript line could not be made durable")

    h = build(specs=[spec("n3ds_t_marked", n3ds_t_marked)])
    text = await h.text("n3ds_t_marked")
    assert text.startswith("LATCH SET") and "UNKNOWN" in text and h.rig.guard.latch_reason


async def test_an_app_built_with_the_test_apps_largest_frame_as_its_capacity_prices_a_frame_at_the_plans_88_s():
    """Review m4: the deadline is priced on the capacity. A 192 000-byte frame section (400x240 RGB565, the test app's largest real
    frame) makes T 30 s and the deadline 88 s at the default throughput, so a bottom frame passes probe_frame_max_s = 88."""
    rig = Rig(params={"probe_frame_max_s": 88.0})
    await rig.service.status("testapp", rig.effect())
    state = rig.service._apps["testapp"]  # noqa: SLF001
    import dataclasses

    state.header = dataclasses.replace(state.header, frame_bytes=32 + 192_000)
    assert rig.service.frame_capacity("testapp") == 192_000
    timing = Timing.of(rig.cal)
    assert files_deadline_s(timing, 2, frame_bytes=frame_estimate_bytes(192_000)) == pytest.approx(88.0)
    rig.service.precheck("frame", "testapp", screen="bottom", eye="left")
    rig.cal.params["probe_frame_max_s"] = 87.0
    with pytest.raises(Refused):
        rig.service.precheck("frame", "testapp", screen="bottom", eye="left")


async def test_sound_group_reads_group_bit_9_from_a_state_exchange():
    """n4 of SOUND-ASBUILT: the sound group is a question of its own (``v2_present`` bit 9), asked by a ``state`` before cmd 13 goes out."""
    rig = Rig()
    assert await rig.service.sound_group("testapp", rig.effect()) is False  # the fake app builds no sound group
    assert [cmd for _, _, cmd in rig.app.accepted] == [0, 1]  # a hello and a state: no cmd 13


async def test_sound_counters_is_none_without_the_sound_group_and_sends_no_cmd_13():
    """R1 / R2 of SOUND-RECHECK: the chunk-drop and next-number counters come from one ``state``; no group, no answer."""
    rig = Rig()
    assert await rig.service.sound_counters("testapp", rig.effect()) is None
    assert [cmd for _, _, cmd in rig.app.accepted] == [0, 1]
