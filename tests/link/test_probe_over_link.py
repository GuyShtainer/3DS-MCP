"""K5 (mcp-305): the probe's request, marker and answer files over the link, against the real console core (``fakeconsole``).
The same cases run on both routes: the link (LinkProbeFiles) and the vFile stand-in (a dict), and must agree."""

from __future__ import annotations

import tempfile
from types import SimpleNamespace

import pytest

from tests.link.waitclock import WaitClock
from tests.fakes.run import FakeRun
from tests.link._shared import KEY as FAKE_KEY
from tests.link.test_routing import SCALE, anyio_backend, det  # noqa: F401 - fixtures
from threeds_mcp.appprobe import transport_link
from threeds_mcp.appprobe.transport_link import LinkProbeFiles
from threeds_mcp.files.records import OwnRecords, run_record_reader
from threeds_mcp.files.service import PUT_NEW_LIMITS, PUT_NEW_SCRIPT_MAX_BYTES, FilesFailed, ProbeNameTaken
from threeds_mcp.link import client as link
from threeds_mcp.link.detect import Detection
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.results import Reason, Refused, Unknown
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio
PROC = "tapp"
SESSION, SEQ = 0x11, 0x22
FOLDER = f"sdmc:/3ds-mcp/probe/{PROC}"
REQ = f"{FOLDER}/req-{SESSION:08x}-{SEQ:08x}.bin"
GO = f"{FOLDER}/go-{SESSION:08x}-{SEQ:08x}-00000001-00000002"
RSP = f"{FOLDER}/rsp-{SESSION:08x}-{SEQ:08x}.bin"
SCR = f"{FOLDER}/scr-{SESSION:08x}-{SEQ:08x}.bin"
REC = f"{FOLDER}/rec-{SESSION:08x}-{SEQ:08x}.bin"
KW = {"time_cap_s": 20.0, "session": SESSION, "seq": SEQ, "proc8": PROC}


class StockFiles:
    """The vFile route's stand-in: a dict of files with the same four methods and the same refusals for the same names."""

    cap_bytes = 4096

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {FOLDER: b""}
        self.puts: list[str] = []
        self.run = FakeRun()
        self.run.start("t")
        self._root = tempfile.TemporaryDirectory()  # the runs root the ask log lives in (SDL-N9)
        self.run.runs_root = self._root.name
        self.records = OwnRecords(self.run, run_record_reader(self.run))  # the fence records the link route writes (SDL-A2)
        self.deleted: list[str] = []

    async def delete_probe_own(self, path, **_kw):  # noqa: ANN001, ANN003
        self.deleted.append(path)
        return True

    async def exists(self, path: str, *, time_cap_s: float | None = None) -> bool:
        return path in self.files

    async def probe_size(self, path, **_kw):  # noqa: ANN001, ANN003
        return len(self.files[path]) if path in self.files else None

    async def put_new(self, path, data, *, on_sent=None, **_kw):  # noqa: ANN001, ANN003
        if path in self.files:
            raise ProbeNameTaken(path)
        if on_sent:
            on_sent()
        self.files[path] = data
        self.puts.append(path)
        return "stock"

    async def get_probe_answer(self, path, *, offset=0, count=None, **_kw):  # noqa: ANN001, ANN003
        if path not in self.files:
            raise FileNotFoundError(path)
        data = self.files[path]
        return data if count is None else data[offset:offset + count]


# The rig's clock runs 200x fast (SCALE), so a budget of 10 clock-seconds is 50 ms of real time: a loaded machine
# lost the write's connect or its proof inside that (flaked 1 in ~6). 600 clock-seconds is 3 s real.
OPEN_BUDGET_S = 600.0


class Rig:
    def __init__(self, fake, *, detection=True):
        self.fake = fake()
        table = RouteTable((lambda: det()) if detection else None, lambda: 0.0)
        if detection:
            table.refresh()
        target = link.LinkTarget("127.0.0.1", FAKE_KEY, self.fake.port)
        self.links: list[link.Link] = []

        def factory(t):  # noqa: ANN001, ANN202
            lk = link.Link(t, clock=link.Clock(1.0) if SCALE == 1.0 else WaitClock(SCALE), io_timeout=10.0)
            self.links.append(lk)
            return lk

        self.runner = LinkRunner(table, GrantView(), link_target=lambda: target, link_factory=factory)
        self.stock = StockFiles()
        self.records: list[dict] = []
        self.files = LinkProbeFiles(self.runner, self.stock, record=self.records.append)
        with factory(target) as lk:  # the app's probe folder, as the app makes it
            FsOps(lk).mkdir("/3ds-mcp/probe") if FsOps(lk).stat("/3ds-mcp/probe").code == "not_found" else None
            assert FsOps(lk).mkdir(f"/3ds-mcp/probe/{PROC}").kind is link.ResultKind.OK

    def peek(self, console_path: str):
        # the fake serves one connection at a time: look through the link the files object keeps
        lk = self.files._open(OPEN_BUDGET_S)  # noqa: SLF001
        return self.files._retrying(lk, lambda: FsOps(lk).get(console_path, 1 << 20))  # noqa: SLF001

    def close(self):
        self.files.close()
        for lk in self.links:
            lk.close()


@pytest.fixture
def rig(fake):
    made: list[Rig] = []

    def make(**kw):
        made.append(Rig(fake, **kw))
        return made[-1]

    yield make
    for r in made:
        r.close()


async def test_a_request_and_a_marker_go_over_the_link_and_the_transcript_says_so(rig):
    r = rig()
    sent: list[int] = []
    done = await r.files.put_new(REQ, b"R" * 64, **KW)
    assert done.size == 64 and r.files.last_route == "link" and not r.stock.puts
    assert r.peek(REQ[5:] ).value == b"R" * 64
    assert r.peek(REQ[5:] + ".tmp").code == "not_found"
    await r.files.put_new(GO, b"\0\0\0\0", on_sent=lambda: sent.append(1), **KW)
    assert sent == [1] and r.peek(GO[5:]).value == b"\0\0\0\0"
    assert [x["route"] for x in r.records] == ["link", "link"] and r.records[0]["outcome"] == "ok" and r.records[0]["kind"] == "req"


async def test_a_script_goes_over_the_link_by_tmp_and_rename_and_the_size_cap_depends_on_the_kind(rig):
    r = rig()
    big = b"S" * (300 * 1024)
    done = await r.files.put_new(SCR, big, **KW)
    assert done.size == len(big) and r.files.last_route == "link" and not r.stock.puts
    assert r.peek(SCR[5:]).value == big and r.peek(SCR[5:] + ".tmp").code == "not_found"
    assert r.records[-1]["kind"] == "scr" and r.records[-1]["route"] == "link"
    with pytest.raises(Refused) as caught:
        await r.files.put_new(REQ, big, **KW)
    assert caught.value.reason is Reason.BAD_ARGUMENT
    with pytest.raises(Refused):
        await r.files.put_new(SCR, b"S" * (PUT_NEW_SCRIPT_MAX_BYTES + 1), **KW)


async def test_a_camera_picture_goes_whole_over_the_link_and_the_room_is_that_of_the_route(rig):
    r = rig()
    frame = b"C" * (32 + 2 * 400 * 240)
    assert await r.files.put_new_room("cam") == len(frame) and await r.files.put_new_room("mic") == PUT_NEW_LIMITS["mic"]
    done = await r.files.put_new(f"{FOLDER}/cam-{SESSION:08x}-{0x22:08x}.bin", frame, **{**KW, "time_cap_s": OPEN_BUDGET_S})
    assert done.size == len(frame) and r.files.last_route == "link" and not r.stock.puts and r.records[-1]["kind"] == "cam"
    off = rig(detection=False)

    async def stock_room(kind: str) -> int:
        return 7

    off.stock.put_new_room = stock_room
    assert await off.files.put_new_room("cam") == 7


async def test_a_taken_name_is_never_overwritten(rig):
    r = rig()
    await r.files.put_new(REQ, b"first", **KW)
    with pytest.raises(ProbeNameTaken):
        await r.files.put_new(REQ, b"second", **KW)
    assert r.peek(REQ[5:]).value == b"first"


async def test_two_writers_racing_on_one_request_name_give_one_ok_and_one_write_race(rig, monkeypatch):
    r = rig()
    real_write = FsOps.write

    def write_then_rival(self, path, data, budget_s=None):  # noqa: ANN001, ANN202
        done = real_write(self, path, data, budget_s)
        if path.endswith(".tmp"):  # the other writer's rename lands between our write and our rename
            assert real_write(self, path[: -len(".tmp")], b"rival", budget_s).kind is link.ResultKind.OK
        return done

    monkeypatch.setattr(FsOps, "write", write_then_rival)
    with pytest.raises(FilesFailed) as lost:
        await r.files.put_new(REQ, b"mine", **KW)
    assert lost.value.reason is Reason.PROBE_WRITE_RACE
    assert r.peek(REQ[5:]).value == b"rival" and r.peek(REQ[5:] + ".tmp").code == "not_found"
    assert r.records[-1]["outcome"] == "failed"
    monkeypatch.undo()
    other = f"{FOLDER}/req-{SESSION:08x}-{0x23:08x}.bin"
    done = await r.files.put_new(other, b"x", **{**KW, "seq": 0x23})  # a free name afterwards: OK on the link, not the old route
    assert done.size == 1 and r.files.last_route == "link" and not r.stock.puts
    assert r.peek(other[5:]).value == b"x"


async def test_a_marker_that_loses_the_race_is_name_taken(rig, monkeypatch):
    r = rig()
    real_write = FsOps.write

    def write_then_rival(self, path, data, budget_s=None):  # noqa: ANN001, ANN202
        done = real_write(self, path, data, budget_s)
        if path.endswith(".tmp"):
            real_write(self, path[: -len(".tmp")], b"\0\0\0\0", budget_s)
        return done

    monkeypatch.setattr(FsOps, "write", write_then_rival)
    sent: list[int] = []
    with pytest.raises(ProbeNameTaken):
        await r.files.put_new(GO, b"\0\0\0\0", on_sent=lambda: sent.append(1), **KW)
    assert sent == [1]


@pytest.mark.parametrize("path", [
    f"{FOLDER}/req-notahex-00000022.bin", f"{FOLDER}/rsp-{SESSION:08x}-{SEQ:08x}.bin", f"{FOLDER}/boot.txt",
    f"{FOLDER}/req-{SESSION:08x}-{SEQ:08x}.bin.tmp", f"{FOLDER}/req-{SESSION + 1:08x}-{SEQ:08x}.bin",
    "sdmc:/3ds-mcp/probe/other/req-00000011-00000022.bin", "sdmc:/3ds-mcp/x.bin", f"{FOLDER}/sub/req-{SESSION:08x}-{SEQ:08x}.bin",
])
async def test_a_write_outside_the_two_name_forms_is_refused_and_nothing_is_sent(rig, path):
    r = rig()
    with pytest.raises(Refused):
        await r.files.put_new(path, b"x", **KW)
    assert not r.stock.puts and not r.records


async def test_with_the_link_down_the_old_route_is_used(rig):
    r = rig(detection=False)
    await r.files.put_new(REQ, b"abc", **KW)
    assert r.files.last_route == "stock" and r.stock.puts == [REQ] and not r.records  # the stock route writes its own transcript line
    assert await r.files.exists(REQ) is True


@pytest.mark.parametrize("route", ["link", "stock"])
async def test_the_same_answers_on_both_routes(rig, route):
    r = rig(detection=route == "link")
    path_in_console = RSP[5:]
    if route == "link":
        assert FsOps(r.files._open(OPEN_BUDGET_S)).write(path_in_console, bytes(range(200))).kind is link.ResultKind.OK  # noqa: SLF001
    else:
        r.stock.files[RSP] = bytes(range(200))
    assert await r.files.exists(FOLDER) is True
    assert await r.files.exists(RSP) is True and await r.files.exists(RSP + "x") is False
    assert r.files.last_route == route
    assert await r.files.get_probe_answer(RSP, proc8=PROC, session=SESSION, seq=SEQ) == bytes(range(200))
    assert await r.files.get_probe_answer(RSP, proc8=PROC, session=SESSION, seq=SEQ, offset=10, count=5) == bytes(range(10, 15))
    with pytest.raises(FileNotFoundError):
        await r.files.get_probe_answer(f"{FOLDER}/rsp-{SESSION:08x}-{SEQ + 1:08x}.bin", proc8=PROC, session=SESSION, seq=SEQ + 1)
    with pytest.raises(Refused):
        await r.files.get_probe_answer(REQ, proc8=PROC, session=SESSION, seq=SEQ)  # a request is never read back


# ---- S1 (review KIT-K4A-K5-ASBUILT): the kept link is only for one probe tool call -----------------------------------
async def test_a_connection_closed_between_two_writes_is_retried_on_the_link(rig):
    r = rig()
    await r.files.put_new(REQ, b"R" * 8, **KW)
    r.files._link._clients[link.frames.ROLE_BULK]._sock.close()  # noqa: SLF001 - the console closed it (another tool's AUTH replaced the role)
    await r.files.put_new(GO, b"\0\0\0\0", **KW)
    assert r.files.last_route == "link" and not r.stock.puts and r.runner.routes._stale is False  # noqa: SLF001
    assert r.peek(GO[5:]).value == b"\0\0\0\0"


async def test_the_link_is_closed_when_the_call_ends_and_when_the_route_is_lost(rig):
    r = rig()
    await r.files.put_new(REQ, b"R" * 8, **KW)
    assert r.files._link is not None  # noqa: SLF001
    r.files.end_call()
    assert r.files._link is None  # noqa: SLF001
    await r.files.put_new(GO, b"\0\0\0\0", **KW)  # reopens by itself
    assert r.files._link is not None  # noqa: SLF001
    r.runner.routes.mark_lost("test")  # a reboot or a wireless off: the route table's lost hook
    assert r.files._link is None  # noqa: SLF001


async def test_the_probe_service_scope_ends_the_link_when_a_tool_call_ends(rig):
    from types import SimpleNamespace  # noqa: PLC0415

    from threeds_mcp.appprobe.service import _scoped  # noqa: PLC0415

    r = rig()

    class Svc:
        transport = SimpleNamespace(writes=0)
        files = r.files

        @_scoped
        async def op(self):  # noqa: ANN202
            await self.files.put_new(REQ, b"R" * 8, **KW)
            assert self.files._link is not None  # noqa: SLF001

    await Svc().op()
    assert r.files._link is None  # noqa: SLF001


# ---- S2: a BUSY answer is the console's own, not "the link could not start" --------------------------------------------
def _stat_answers(monkeypatch, settled: link.Settled) -> list[str]:
    calls: list[str] = []

    def stat(self, path, budget_s=None):  # noqa: ANN001, ANN202
        calls.append(path)
        return settled

    monkeypatch.setattr(FsOps, "stat", stat)
    return calls


async def test_a_wireless_off_busy_on_the_stat_is_failed_busy_and_never_sent_down_the_other_road(rig, monkeypatch):
    r = rig()
    calls = _stat_answers(monkeypatch, link.Settled(link.ResultKind.FAILED, "busy", "console_reply", "console error: BUSY (4)", detail=0x1D02))
    with pytest.raises(FilesFailed) as busy:
        await r.files.put_new(REQ, b"R" * 8, **KW)
    assert busy.value.reason is Reason.BUSY and "wireless off is in progress" in busy.value.text
    assert len(calls) == 1  # 0x1D02 is never renewed or retried
    assert not r.stock.puts and r.files.last_route == "link" and r.runner.routes._stale is False  # noqa: SLF001


async def test_a_held_role_busy_is_retried_then_still_failed_busy_without_the_other_road(rig, monkeypatch):
    r = rig()
    calls = _stat_answers(monkeypatch, link.Settled(link.ResultKind.FAILED, "busy", "console_reply", "console error: BUSY (4)"))
    with pytest.raises(FilesFailed) as busy:
        await r.files.put_new(REQ, b"R" * 8, **KW)
    assert busy.value.reason is Reason.BUSY and len(calls) == 4 and not r.stock.puts
    assert r.runner.routes._stale is False  # noqa: SLF001


@pytest.mark.parametrize("code", ["path_policy", "not_granted", "protocol"])
async def test_any_other_stat_answer_is_failed_link_error_without_losing_the_route(rig, monkeypatch, code):
    r = rig()
    _stat_answers(monkeypatch, link.Settled(link.ResultKind.FAILED, code, "console_reply", "no"))
    with pytest.raises(FilesFailed) as failed:
        await r.files.put_new(REQ, b"R" * 8, **KW)
    assert failed.value.reason is Reason.LINK_ERROR and not r.stock.puts and r.runner.routes._stale is False  # noqa: SLF001


async def test_a_busy_read_is_failed_busy_on_exists_and_get(rig, monkeypatch):
    r = rig()
    _stat_answers(monkeypatch, link.Settled(link.ResultKind.FAILED, "busy", "console_reply", "x", detail=0x1D02))
    with pytest.raises(FilesFailed) as busy:
        await r.files.exists(RSP)
    assert busy.value.reason is Reason.BUSY and r.runner.routes._stale is False  # noqa: SLF001
    with pytest.raises(FilesFailed) as busy2:
        await r.files.get_probe_answer(RSP, proc8=PROC, session=SESSION, seq=SEQ, count=4)
    assert busy2.value.reason is Reason.BUSY


# ---- S3: the transport round on both routes, the UNKNOWN marker branch, the start-failure fallback ----------------------
NONCE = 0x5EED1234


class AppTime:
    """Virtual time for ``FilesTransport``; every ``sleep`` is the app's turn: it answers a request whose ``go-`` marker is there."""

    def __init__(self, app) -> None:  # noqa: ANN001
        self.t, self.app = 5000.0, app

    def mono(self) -> float:
        return self.t

    def wall(self) -> float:
        return 1.8e9 + self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds
        self.app()


def _transport_rig(r: Rig, route: str, cal=None):  # noqa: ANN001, ANN202
    from tests.appprobe_support import PCal  # noqa: PLC0415
    from threeds_mcp.appprobe.clock import ClockFit  # noqa: PLC0415
    from threeds_mcp.appprobe.request import CMD_HELLO, encode_response, response_name  # noqa: PLC0415
    from threeds_mcp.appprobe.transport_files import AppLink, Effect, FilesTransport  # noqa: PLC0415

    answered: list[str] = []
    session = 0x0A0B0C0D

    def names() -> list[str]:
        if route == "stock":
            return [p.rsplit("/", 1)[1] for p in r.stock.files if p.startswith(FOLDER + "/")]
        lk = r.files._open(OPEN_BUDGET_S)  # noqa: SLF001
        return [e.name for e in FsOps(lk).list(f"/3ds-mcp/probe/{PROC}").value]

    def app() -> None:  # the app: a marker for seq 1 is there and no answer yet: write the hello answer
        rsp = response_name(session, 1)
        if answered or not any(n.startswith("go-") for n in names()):
            return
        data = encode_response(CMD_HELLO, 0, nonce=NONCE, session=session, seq=1, payload=b"hello")
        if route == "stock":
            r.stock.files[f"{FOLDER}/{rsp}"] = data
        else:
            assert FsOps(r.files._open(OPEN_BUDGET_S)).write(f"/3ds-mcp/probe/{PROC}/{rsp}", data).kind is link.ResultKind.OK  # noqa: SLF001
        answered.append(rsp)

    transport = FilesTransport(r.files, cal or PCal({"probe_put_s": 30.0}), AppTime(app), session=session)
    app_link = AppLink("tapp", FOLDER, 42, ClockFit(50.0, 5.0))
    effect = Effect(lambda _text: None, lambda: None, lambda: 1e9)
    return transport, app_link, effect, CMD_HELLO, answered


@pytest.mark.parametrize("route", ["link", "stock"])
async def test_one_transport_round_gives_the_same_answer_on_both_routes(rig, route):
    r = rig(detection=route == "link")
    transport, app_link, effect, cmd, answered = _transport_rig(r, route)
    answer = await transport.exchange(app_link, cmd, effect=effect, answer_bytes=64)
    assert answered and answer.response.nonce == NONCE and answer.response.payload == b"hello" and answer.seq == 1
    assert r.files.last_route == route and transport.writes == 2  # the request and the marker
    assert bool(r.stock.puts) is (route == "stock")


async def test_a_marker_rename_sent_but_not_settled_is_unknown_and_latches_the_route(rig, monkeypatch):
    r = rig()
    sent: list[int] = []
    monkeypatch.setattr(FsOps, "rename", lambda self, a, b, budget_s=None: link.Settled(link.ResultKind.UNKNOWN, "not_received", "none", "cut"))
    with pytest.raises(Unknown) as cut:
        await r.files.put_new(GO, b"\0\0\0\0", on_sent=lambda: sent.append(1), **KW)
    assert cut.value.reason is Reason.PROBE_MARKER_UNSURE and sent == [1]
    assert cut.value.open_sent is True and cut.value.open_confirmed is False  # the gate ends the call UNKNOWN and latches it
    assert r.runner.routes._stale is True and r.records[-1]["outcome"] == "failed"  # noqa: SLF001


async def test_a_request_rename_sent_but_not_settled_is_failed_not_unknown(rig, monkeypatch):
    r = rig()
    monkeypatch.setattr(FsOps, "rename", lambda self, a, b, budget_s=None: link.Settled(link.ResultKind.UNKNOWN, "not_received", "none", "cut"))
    with pytest.raises(FilesFailed) as cut:
        await r.files.put_new(REQ, b"R" * 8, **KW)
    assert cut.value.open_sent is True and cut.value.open_confirmed is False and cut.value.reason is Reason.LINK_ERROR


async def test_a_link_that_cannot_start_hands_the_call_to_the_old_route_and_loses_the_route(rig):
    r = rig()
    r.fake.stop()  # the console is gone: the connect is refused before anything is sent
    await r.files.put_new(REQ, b"abc", **KW)
    assert r.files.last_route == "stock" and r.stock.puts == [REQ] and r.runner.routes._stale is True  # noqa: SLF001
    assert not r.records  # the stock route writes its own transcript line


# ---- SDL-A2: the own_probe fence and delete_probe_own over the link ---------------------------------------------
def fence(r) -> list[dict]:
    return [e for e in r.stock.run.entries if e.get("event") == "own_probe"]


def tidy_lines(r) -> list[dict]:
    return [e for e in r.records if e.get("event") == "probe_tidy"]


async def test_a_script_put_over_the_link_writes_a_put_line_with_the_link_route_before_the_tmp_is_written(rig, monkeypatch):
    r = rig()
    seen: list[int] = []
    real_write = FsOps.write

    def watch(self, path, data, budget_s=None):  # noqa: ANN001, ANN202
        seen.append(len(fence(r)))
        return real_write(self, path, data, budget_s)

    monkeypatch.setattr(FsOps, "write", watch)
    await r.files.put_new(SCR, b"S" * 100, **KW)
    assert seen == [1]  # the line was already on the transcript when the .tmp went out
    assert fence(r) == [{"event": "own_probe", "action": "put", "path": SCR, "route": "link"}]


async def test_a_taken_name_on_the_link_writes_no_own_probe_line(rig):
    r = rig()
    lk = r.files._open(OPEN_BUDGET_S)  # noqa: SLF001
    assert FsOps(lk).write(REQ[5:], b"someone else", 60.0).kind is link.ResultKind.OK
    with pytest.raises(ProbeNameTaken):
        await r.files.put_new(REQ, b"mine", **KW)
    assert fence(r) == []


@pytest.mark.parametrize(("path", "raises"), [(REQ, FilesFailed), (GO, ProbeNameTaken)])
async def test_a_lost_rename_race_on_the_link_writes_put_then_removed(rig, monkeypatch, path, raises):
    r = rig()
    real_write = FsOps.write

    def write_then_rival(self, p, data, budget_s=None):  # noqa: ANN001, ANN202
        done = real_write(self, p, data, budget_s)
        if p.endswith(".tmp"):
            real_write(self, p[: -len(".tmp")], b"rival", budget_s)
        return done

    monkeypatch.setattr(FsOps, "write", write_then_rival)
    with pytest.raises(raises):
        await r.files.put_new(path, b"mine" if path == REQ else b"\0\0\0\0", **KW)
    assert [e["action"] for e in fence(r)] == ["put", "removed"]


async def test_a_rename_sent_but_not_settled_keeps_the_put_line(rig, monkeypatch):
    r = rig()
    monkeypatch.setattr(FsOps, "rename", lambda self, a, b, budget_s=None: link.Settled(link.ResultKind.UNKNOWN, "not_received", "none", "cut"))
    with pytest.raises(FilesFailed):
        await r.files.put_new(SCR, b"S" * 50, **KW)
    assert [e["action"] for e in fence(r)] == ["put"]


async def test_a_script_put_over_the_link_is_deleted_final_and_tmp_with_the_lines_around_the_packets(rig, monkeypatch):
    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    lk = r.files._open(OPEN_BUDGET_S)  # noqa: SLF001
    assert FsOps(lk).write(SCR[5:] + ".tmp", b"left over", 60.0).kind is link.ResultKind.OK  # a lost put's leftover
    real_delete = FsOps.delete
    at_packet: list[tuple[str, int]] = []

    def watch(self, path, budget_s=None, reconnect_s=None):  # noqa: ANN001, ANN202
        at_packet.append((path, len(tidy_lines(r))))
        return real_delete(self, path, budget_s, reconnect_s)

    monkeypatch.setattr(FsOps, "delete", watch)
    assert await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=60.0) is True
    assert at_packet == [(SCR[5:], 1), (SCR[5:] + ".tmp", 1)]  # the deleting line came first
    assert r.peek(SCR[5:]).code == "not_found" and r.peek(SCR[5:] + ".tmp").code == "not_found"
    assert [e["action"] for e in fence(r)] == ["put", "removed"] and tidy_lines(r)[0]["phase"] == "deleting"
    assert not r.stock.deleted


async def test_a_delete_with_the_link_down_and_a_link_entry_sends_nothing_and_keeps_the_record(rig):
    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    r.runner.routes.mark_lost("test")
    r.fake.stop()
    assert await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=5.0) is False
    assert not r.stock.deleted and [e["action"] for e in fence(r)] == ["put"]  # no fallback, the record stays


async def test_a_delete_with_the_link_down_and_a_stock_entry_goes_to_the_vfile_route(rig):
    r = rig(detection=False)
    r.stock.records.probe_put(SCR, "stock")
    assert await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=5.0) is True
    assert r.stock.deleted == [SCR]


@pytest.mark.parametrize("name", [f"req-{SESSION:08x}-{SEQ:08x}.bin", f"go-{SESSION:08x}-{SEQ:08x}-00000001-00000002", f"rsp-{SESSION:08x}-{SEQ:08x}.bin", "boot.txt"])
async def test_the_link_deletes_only_a_scr_name(rig, monkeypatch, name):
    r = rig()
    path = f"{FOLDER}/{name}"
    r.stock.records.probe_put(path, "link")
    monkeypatch.setattr(FsOps, "delete", lambda *a, **k: pytest.fail("a packet went out"))
    with pytest.raises(Refused):
        await r.files.delete_probe_own(path, proc8=PROC, session=SESSION, cap_s=5.0)


@pytest.mark.parametrize("kwargs", [{"proc8": "other"}, {"session": 0x99}])
async def test_the_link_refuses_another_process_or_session_and_an_unrecorded_name(rig, monkeypatch, kwargs):
    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    monkeypatch.setattr(FsOps, "delete", lambda *a, **k: pytest.fail("a packet went out"))
    with pytest.raises(Refused):
        await r.files.delete_probe_own(SCR, **{"proc8": PROC, "session": SESSION, "cap_s": 5.0, **kwargs})
    other = f"{FOLDER}/scr-{SESSION:08x}-{0x23:08x}.bin"
    with pytest.raises(Refused):
        await r.files.delete_probe_own(other, proc8=PROC, session=SESSION, cap_s=5.0)


async def test_a_deleting_line_that_cannot_be_written_sends_no_packet_over_the_link(rig, monkeypatch):
    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)

    def refuse(entry):  # noqa: ANN001, ANN202
        raise OSError("disk full")

    r.files._record = refuse  # noqa: SLF001
    monkeypatch.setattr(FsOps, "delete", lambda *a, **k: pytest.fail("a packet went out"))
    with pytest.raises(FilesFailed):
        await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=5.0)
    assert [e["action"] for e in fence(r)] == ["put"]


async def test_a_delete_that_is_not_settled_keeps_the_record_and_is_not_a_removed(rig, monkeypatch):
    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    monkeypatch.setattr(FsOps, "delete", lambda self, p, b=None, rc=None: link.Settled(link.ResultKind.UNKNOWN, "not_received", "none", "cut"))
    with pytest.raises(FilesFailed):
        await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=5.0)
    assert [e["action"] for e in fence(r)] == ["put"]


# ---- SDL-A4 A4-1: the tidy never starts a route detection ---------------------------------------------------------
async def test_a_stock_entry_is_tidied_by_the_fallback_when_the_stock_detection_is_old(rig):  # as-built MIN-3
    r = rig(detection=False)
    table = r.runner.routes
    table._detector = lambda: Detection("stock", "unreachable", "", 0.0)  # noqa: SLF001
    table._now = lambda: 11.0  # noqa: SLF001  older than REDETECT_FAST_S
    table.refresh()
    table._now = lambda: 30.0  # noqa: SLF001
    assert r.files._route_is_stale()  # noqa: SLF001
    r.stock.records.probe_put(SCR, "stock")
    refreshes = table.refreshes
    assert await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=5.0) is True
    assert r.stock.deleted == [SCR] and table.refreshes == refreshes  # no detection ran


async def test_a_delete_after_a_lost_link_runs_no_detection_and_sends_nothing(rig, monkeypatch):
    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    second = f"{FOLDER}/scr-{SESSION:08x}-{0x23:08x}.bin"
    await r.files.put_new(second, b"S" * 100, **{**KW, "seq": 0x23})
    monkeypatch.setattr(FsOps, "delete", lambda self, p, b=None, rc=None: link.Settled(link.ResultKind.FAILED, "link_lost", "none", "gone"))
    with pytest.raises(FilesFailed):
        await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=5.0)  # the first delete loses the link: the route is stale
    refreshes = r.runner.routes.refreshes
    monkeypatch.setattr(FsOps, "delete", lambda *a, **k: pytest.fail("a packet went out"))
    assert await r.files.delete_probe_own(second, proc8=PROC, session=SESSION, cap_s=5.0) is False  # skipped, kept carried
    assert r.runner.routes.refreshes == refreshes  # no HELLO/AUTH/STATUS detection ran
    assert [e["action"] for e in fence(r)] == ["put", "put"]  # both records stay


# ---- SDL-A4: the rest of the review fixes and the real-cap tests --------------------------------------------------
async def test_the_ctor_needs_a_record_callback(rig):  # A4-4
    r = rig()
    with pytest.raises(TypeError):
        LinkProbeFiles(r.runner, r.stock)  # type: ignore[call-arg]


async def test_the_deleting_line_names_both_paths(rig):  # A4-5
    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    assert await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=60.0) is True
    assert tidy_lines(r)[0]["paths"] == [SCR, SCR + ".tmp"]


async def test_a_delete_that_could_not_start_leaves_last_route_as_it_was(rig, monkeypatch):  # A4-7
    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    assert r.files.last_route == "link"
    monkeypatch.setattr(FsOps, "delete", lambda self, p, b=None, rc=None: link.Settled(link.ResultKind.FAILED, "unreachable", "none", "no route"))
    assert await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=5.0) is False  # _NotSent: nothing went out
    assert r.files.last_route == "link"  # nothing was sent on stock either
    assert [e["action"] for e in fence(r)] == ["put"]


async def test_the_transcript_refresh_is_part_of_the_cap_over_the_link(rig, monkeypatch):  # A4-2
    import anyio  # noqa: PLC0415

    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    real = r.stock.records.refresh

    async def slow_refresh():
        await anyio.sleep(0.4)
        await real()

    r.stock.records.refresh = slow_refresh
    monkeypatch.setattr(FsOps, "delete", lambda *a, **k: pytest.fail("a packet went out"))
    with pytest.raises(FilesFailed, match="no time is left"):
        await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=0.3)
    assert tidy_lines(r) == []  # no line, no packet


def _slow_delete(monkeypatch, *, takes_s: float, budgets: list[float]) -> list[float]:
    """A console that is slow to answer a delete: it honours the budget it is GIVEN (as the real link does) and no more.
    Returns the module's time as a one-item list: only this delete moves it."""
    now = [100.0]
    monkeypatch.setattr(transport_link, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def slow(self, path, budget_s=None, reconnect_s=None):  # noqa: ANN001, ANN202
        asked = 3600.0 if budget_s is None else budget_s
        budgets.append(asked)
        now[0] += min(takes_s, asked)
        if takes_s > asked:
            return link.Settled(link.ResultKind.UNKNOWN, "no_budget", "none", "the budget ended")
        return link.Settled(link.ResultKind.OK, "ok", "proof", "")

    monkeypatch.setattr(FsOps, "delete", slow)
    return now


async def test_a_slow_real_link_delete_ends_inside_the_cap_and_the_gate_deadline(rig, monkeypatch):  # A4-9
    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    budgets: list[float] = []
    now = _slow_delete(monkeypatch, takes_s=30.0, budgets=budgets)
    gate_left_s = 0.8  # the caller's time (the tidy passes min(its cap, what the gate has)): the real code must end inside it
    began = now[0]
    with pytest.raises(FilesFailed) as caught:
        await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=gate_left_s)
    assert now[0] - began <= gate_left_s
    assert budgets and max(budgets) <= gate_left_s  # the real code handed the transport a budget inside the cap
    assert caught.value.reason.name == "DEADLINE"
    assert [e["action"] for e in fence(r)] == ["put"]  # the record stays


async def test_the_two_deletes_of_one_call_share_one_cap(rig, monkeypatch):  # A4-9
    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    budgets: list[float] = []
    _slow_delete(monkeypatch, takes_s=0.3, budgets=budgets)
    assert await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=1.0) is True
    assert len(budgets) == 2 and budgets[0] <= 1.0 and budgets[1] <= 1.0 - 0.3 + 1e-6  # the final's time came off the .tmp's


async def test_a_cancelled_real_delete_propagates_and_the_deleting_line_is_there(rig, monkeypatch):  # A4-9
    import anyio  # noqa: PLC0415

    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    scope = anyio.CancelScope()

    def cancelled_meanwhile(self, path, budget_s=None, reconnect_s=None):  # noqa: ANN001, ANN202
        anyio.from_thread.run_sync(scope.cancel)  # the cancel comes while the packet is on its way
        return link.Settled(link.ResultKind.OK, "ok", "proof", "")

    monkeypatch.setattr(FsOps, "delete", cancelled_meanwhile)
    with scope:
        await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=5.0)  # the worker thread is not cut: it ends, then...
        await anyio.sleep(0)  # ...the cancel lands at the next checkpoint
    assert scope.cancelled_caught  # the delete did not swallow the cancel
    assert [e["phase"] for e in tidy_lines(r)] == ["deleting"]  # the line went out before the packet
    assert [e["action"] for e in fence(r)] == ["put", "removed"]  # the packet was sent and settled, so its record is settled too


# ---- SDL-A5: the link reads and deletes a ``rec-`` the app wrote ----------------------------------------------------
async def put_rec_on_the_console(r, data: bytes = b"R" * 300) -> None:
    lk = r.files._open(OPEN_BUDGET_S)  # noqa: SLF001
    assert FsOps(lk).write(REC[5:], data, 60.0).kind is link.ResultKind.OK  # the app writes it in place


async def test_a_rec_is_read_and_sized_over_the_link(rig):  # [F] (S5: it was REFUSED before)
    r = rig()
    await put_rec_on_the_console(r)
    own = {"proc8": PROC, "session": SESSION, "seq": SEQ}
    assert await r.files.probe_size(REC, **own) == 300
    assert await r.files.get_probe_answer(REC, **own) == b"R" * 300
    assert r.files.last_route == "link" and r.stock.puts == []
    assert await r.files.probe_size(f"{FOLDER}/rec-{SESSION:08x}-00000099.bin", **{**own, "seq": 0x99}) is None


async def test_a_rec_size_with_the_link_down_goes_to_the_vfile_route(rig):  # [F]
    r = rig(detection=False)
    r.stock.files[REC] = b"R" * 7
    assert await r.files.probe_size(REC, proc8=PROC, session=SESSION, seq=SEQ) == 7


async def test_an_asked_rec_over_the_link_is_deleted_with_one_packet_and_a_removed_line(rig, monkeypatch):  # [F]
    r = rig()
    await put_rec_on_the_console(r)
    r.stock.records.probe_asked(REC)
    real_delete = FsOps.delete
    at_packet: list[tuple[str, int]] = []

    def watch(self, path, budget_s=None, reconnect_s=None):  # noqa: ANN001, ANN202
        at_packet.append((path, len(tidy_lines(r))))
        return real_delete(self, path, budget_s, reconnect_s)

    monkeypatch.setattr(FsOps, "delete", watch)
    assert await r.files.delete_probe_own(REC, proc8=PROC, session=SESSION, cap_s=60.0) is True
    assert at_packet == [(REC[5:], 1)]  # no .tmp of a file the app writes in place
    assert tidy_lines(r)[0]["paths"] == [REC]
    assert r.peek(REC[5:]).code == "not_found" and [e["action"] for e in fence(r)] == ["asked", "removed"]


async def test_an_asked_rec_with_the_link_down_goes_to_the_vfile_route(rig):  # [F]
    r = rig(detection=False)
    r.stock.records.probe_asked(REC)
    assert await r.files.delete_probe_own(REC, proc8=PROC, session=SESSION, cap_s=5.0) is True
    assert r.stock.deleted == [REC]


async def test_an_older_sessions_rec_with_an_open_ask_entry_is_deleted_over_the_link_only_with_the_proof(rig, monkeypatch):  # [F]
    from threeds_mcp.files.asklog import rec_fields

    r = rig()
    await put_rec_on_the_console(r)
    r.stock.records.asks.asked(REC, "an-older-run")  # the ask log only: this run's transcript has no line for it
    assert r.stock.records.probe_entry(REC) is None
    ask = rec_fields(REC)
    real_delete, sent = FsOps.delete, []
    monkeypatch.setattr(FsOps, "delete", lambda *a, **k: sent.append(a) or pytest.fail("a packet went out"))
    with pytest.raises(Refused):  # no `ask` handed over: no proof, no packet
        await r.files.delete_probe_own(REC, proc8=PROC, session=SESSION, cap_s=5.0)
    monkeypatch.setattr(FsOps, "delete", real_delete)
    assert await r.files.delete_probe_own(REC, proc8=PROC, session=SESSION, cap_s=60.0, ask=ask) is True
    assert r.peek(REC[5:]).code == "not_found" and r.stock.records.asks.find_open(ask)[0] is None  # gone and closed


async def test_an_older_sessions_rec_with_the_link_down_hands_the_ask_proof_to_the_vfile_route(rig):  # [F]
    from threeds_mcp.files.asklog import rec_fields

    r = rig(detection=False)
    r.stock.records.asks.asked(REC, "an-older-run")
    ask = rec_fields(REC)
    with pytest.raises(Refused):
        await r.files.delete_probe_own(REC, proc8=PROC, session=SESSION, cap_s=5.0)
    assert r.stock.deleted == []
    assert await r.files.delete_probe_own(REC, proc8=PROC, session=SESSION, cap_s=5.0, ask=ask) is True
    assert r.stock.deleted == [REC]


async def test_a_rec_with_no_asked_line_or_a_put_line_is_refused_before_any_packet(rig, monkeypatch):  # [F]
    r = rig()
    await put_rec_on_the_console(r)
    monkeypatch.setattr(FsOps, "delete", lambda *a, **k: pytest.fail("a packet went out"))
    with pytest.raises(Refused):
        await r.files.delete_probe_own(REC, proc8=PROC, session=SESSION, cap_s=5.0)
    r.stock.records.probe_put(REC, "link")  # a put line is a script's fence, not a recording's
    with pytest.raises(Refused):
        await r.files.delete_probe_own(REC, proc8=PROC, session=SESSION, cap_s=5.0)


async def test_a_scr_with_only_an_asked_line_is_refused(rig, monkeypatch):  # [F]
    r = rig()
    r.stock.records.probe_asked(SCR)
    monkeypatch.setattr(FsOps, "delete", lambda *a, **k: pytest.fail("a packet went out"))
    with pytest.raises(Refused):
        await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=5.0)


# ---- SDL-A5F: a skipped tidy leaves a transcript note --------------------------------------------------------------
def skipped_lines(r) -> list[dict]:
    return [e for e in tidy_lines(r) if e.get("phase") == "skipped"]


async def test_a_stale_route_delete_writes_a_skipped_note(rig, monkeypatch):  # [F]
    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    r.runner.routes.mark_lost("test")
    monkeypatch.setattr(FsOps, "delete", lambda *a, **k: pytest.fail("a packet went out"))
    assert await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=5.0) is False
    (note,) = skipped_lines(r)
    assert "stale" in note["error"] and note["path"] == SCR


async def test_a_link_down_delete_of_a_link_entry_writes_a_skipped_note(rig):  # [F]
    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    r.fake.stop()
    r.runner.routes.mark_lost("test")
    assert await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=5.0) is False
    assert skipped_lines(r)


async def test_a_delete_that_could_not_start_writes_a_skipped_note(rig, monkeypatch):  # [F]
    r = rig()
    await r.files.put_new(SCR, b"S" * 100, **KW)
    monkeypatch.setattr(FsOps, "delete", lambda self, p, b=None, rc=None: link.Settled(link.ResultKind.FAILED, "unreachable", "none", "no route"))
    assert await r.files.delete_probe_own(SCR, proc8=PROC, session=SESSION, cap_s=5.0) is False
    (note,) = skipped_lines(r)
    assert "could not be started" in note["error"]


# ---- the 5 s probe put budget at the real clock (the fake rig's clock is 200x fast and hid this) -----------------------
@pytest.mark.parametrize("cap_s", [5.0, 2.0])
@pytest.mark.parametrize("path, data", [(REQ, b"R" * 64), (GO, b"\0\0\0\0")])
@pytest.mark.real_time
async def test_a_request_and_a_marker_put_inside_a_short_budget_at_the_real_clock(rig, monkeypatch, path, data, cap_s):
    import tests.link.test_probe_over_link as me  # noqa: PLC0415

    monkeypatch.setattr(me, "SCALE", 1.0)
    r = rig()
    done = await r.files.put_new(path, data, **{**KW, "time_cap_s": cap_s})
    assert done.size == len(data) and r.peek(path[5:]).value == data and r.files.last_route == "link"


@pytest.mark.real_time
async def test_the_short_budget_put_sends_a_data_piece(rig, monkeypatch):
    import tests.link.test_probe_over_link as me  # noqa: PLC0415

    monkeypatch.setattr(me, "SCALE", 1.0)
    r = rig()
    seen: list[int] = []
    real = FsOps._upload_once  # noqa: SLF001

    def spy(self, client, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN202
        orig = client.send_data

        def send(piece, **kw):  # noqa: ANN001, ANN003, ANN202
            seen.append(len(piece))
            return orig(piece, **kw)

        client.send_data = send
        try:
            return real(self, client, *a, **k)
        finally:
            client.send_data = orig

    monkeypatch.setattr(FsOps, "_upload_once", spy)
    await r.files.put_new(REQ, b"R" * 64, **{**KW, "time_cap_s": 5.0})
    assert seen and sum(seen) == 64


@pytest.mark.real_time
async def test_a_transport_round_works_with_the_default_calibration_at_the_real_clock(rig, monkeypatch):
    import tests.link.test_probe_over_link as me  # noqa: PLC0415
    from tests.appprobe_support import PCal  # noqa: PLC0415

    monkeypatch.setattr(me, "SCALE", 1.0)
    r = rig()
    transport, app_link, effect, cmd, answered = _transport_rig(r, "link", PCal({}))
    answer = await transport.exchange(app_link, cmd, effect=effect, answer_bytes=64)
    assert answered and answer.response.payload == b"hello" and transport.writes == 2
