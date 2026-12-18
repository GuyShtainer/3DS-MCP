"""MC-1b2 (MULTI-CONSOLE 2.5 L5, R2-S3, B3): ``release-pending.json``. Fake consoles and a fake wall clock; ids are made up."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes.console import make_rig
from tests.fakes.calibration import loaded
from threeds_mcp import config
from threeds_mcp.link import client as link
from threeds_mcp.server.app import assemble, judge_release_at_start
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.linktools import build_link_tools
from threeds_mcp.server.releaserecord import (AGREED, RELEASE_FILE, SENDING, ReleaseUnreadable, ReleaseWatch, StatusProbe, make_record, read_record,
                                              write_record)
from threeds_mcp.server.results import Reason, ResultClass
from threeds_mcp.server.routing import RouteTable
from threeds_mcp.server.spec import Kind, ToolSpec
from tests.link.test_routing import det

pytestmark = pytest.mark.anyio
T0 = 1_800_000_000.0


class Wall:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Probe:
    """A scripted STATUS: ``answer`` is the StatusProbe the console gives, or None for no answer."""

    def __init__(self, wall: Wall, answer: StatusProbe | None = None) -> None:
        self.wall, self.answer, self.calls = wall, answer, 0

    async def __call__(self, budget_s: float) -> StatusProbe:
        self.calls += 1
        if self.answer is None:
            return StatusProbe(False, None, self.wall(), "link_lost")
        return StatusProbe(self.answer.authenticated, self.answer.release_ms_left, self.wall(), self.answer.error)


def watch(tmp_path: Path, wall: Wall, probe: Probe, latch=None) -> ReleaseWatch:
    return ReleaseWatch("n2", lambda: tmp_path, probe, latch, wall=wall)


class Latches:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def __call__(self, text: str) -> None:
        self.texts.append(text)


class NetLink:
    """A link whose NET_RELEASE answers ``kind``; it records what it was asked."""

    def __init__(self, kind: link.ResultKind, code: str = "ok", seen: list | None = None, record_dir: Path | None = None) -> None:
        self.kind, self.code, self.seen, self.record_dir = kind, code, seen if seen is not None else [], record_dir
        self.last_status = None

    def __enter__(self) -> NetLink:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def net_release(self, minutes: int, budget_s: float) -> link.Settled:
        on_disk = read_record(self.record_dir) if self.record_dir is not None else None
        self.seen.append((minutes, on_disk.state if on_disk else None))  # what the record said at the moment the frame went out
        return link.Settled(self.kind, self.code, "console_reply")


class Session:
    def time_left_s(self) -> float:
        return 190.0


def net_release_tool(tmp_path: Path, kind: link.ResultKind, code: str = "ok", seen: list | None = None):
    wall = Wall()
    rel = watch(tmp_path, wall, Probe(wall))
    table = RouteTable(lambda: det(caps=0x1FFF), lambda: 0.0)
    table.refresh()
    target = link.LinkTarget("127.0.0.1", b"k" * 32, 1)
    specs = {s.name: s for s in build_link_tools(table, link_target=lambda: target, release=rel,
                                                 link_factory=lambda t: NetLink(kind, code, seen, tmp_path))}
    return specs["n3ds_net_release"], rel


# ------------------------------------------------------------------------------------------------ the writes
async def test_the_record_is_down_before_the_frame_goes_out_and_agreed_after_ok(tmp_path):
    seen: list = []
    tool, _ = net_release_tool(tmp_path, link.ResultKind.OK, seen=seen)
    result = await tool.fn(Session(), 5)
    assert seen == [(5, SENDING)]  # the frame went out with a ``sending`` record on disk
    record = read_record(tmp_path)
    assert result.cls is ResultClass.OK and record is not None and record.state == AGREED and record.minutes == 5
    assert record.due == record.sent + 5 * 60 + 60


@pytest.mark.parametrize(("kind", "code"), [(link.ResultKind.REFUSED, "busy"), (link.ResultKind.FAILED, "running_title")])
async def test_a_refused_or_failed_release_leaves_no_record(tmp_path, kind, code):
    tool, _ = net_release_tool(tmp_path, kind, code)
    result = await tool.fn(Session(), 5)
    assert result.cls in (ResultClass.REFUSED, ResultClass.FAILED) and not (tmp_path / RELEASE_FILE).exists()


async def test_a_lost_reply_leaves_the_sending_record(tmp_path):
    tool, _ = net_release_tool(tmp_path, link.ResultKind.UNKNOWN, "not_received")
    await tool.fn(Session(), 5)
    record = read_record(tmp_path)
    assert record is not None and record.state == SENDING


async def test_a_record_that_cannot_be_written_sends_nothing(tmp_path):
    seen: list = []
    tool, rel = net_release_tool(tmp_path, link.ResultKind.OK, seen=seen)

    def broken(minutes, gid=None):
        raise OSError("disk full")

    rel.before_send = broken
    result = await tool.fn(Session(), 5)
    assert result.cls is ResultClass.REFUSED and seen == []


async def test_a_refusal_before_any_frame_deletes_the_record(tmp_path):
    """No key stored: the tool refuses before a frame; the record written ahead of it must not stand."""
    wall = Wall()
    rel = watch(tmp_path, wall, Probe(wall))
    table = RouteTable(lambda: det(caps=0x1FFF), lambda: 0.0)
    table.refresh()
    specs = {s.name: s for s in build_link_tools(table, link_target=lambda: None, release=rel)}
    result = await specs["n3ds_net_release"].fn(Session(), 5)
    assert result.cls is ResultClass.REFUSED and not (tmp_path / RELEASE_FILE).exists()


# ------------------------------------------------------------------------------------------------ R2-S3: the four rules
async def test_a_restart_after_the_consoles_return_deletes_the_record_and_latches_nothing(tmp_path):
    wall, latches = Wall(), Latches()
    write_record(tmp_path, make_record(5, T0))
    wall.now = T0 + 5 * 60 + 10  # the console is back and the minutes are over
    rel = watch(tmp_path, wall, Probe(wall, StatusProbe(True, 0, 0.0)), latches)
    assert await rel.judge() is None
    assert not (tmp_path / RELEASE_FILE).exists() and latches.texts == []


async def test_a_quick_reconnect_before_the_drop_keeps_the_record(tmp_path):
    """An agreed STATUS that arrives early (the link had not dropped yet) proves nothing: the record stays and calls are REFUSED."""
    wall, latches = Wall(), Latches()
    write_record(tmp_path, make_record(5, T0))
    wall.now = T0 + 2
    rel = watch(tmp_path, wall, Probe(wall, StatusProbe(True, 299_000, 0.0)), latches)
    got = await rel.judge()
    assert got is not None and got.reason is Reason.RELEASED and read_record(tmp_path) is not None and latches.texts == []


async def test_an_unauthenticated_answer_never_deletes(tmp_path):
    wall, latches = Wall(), Latches()
    write_record(tmp_path, make_record(5, T0))
    wall.now = T0 + 5 * 60 + 10
    rel = watch(tmp_path, wall, Probe(wall, StatusProbe(False, 0, 0.0)), latches)
    got = await rel.judge()  # not yet due (the due time is a minute after the minutes): refused, and nothing deleted
    assert got.reason is Reason.RELEASED and read_record(tmp_path) is not None


async def test_a_console_that_never_returns_latches_at_its_due_time(tmp_path):
    wall, latches = Wall(), Latches()
    write_record(tmp_path, make_record(5, T0))
    wall.now = T0 + 5 * 60 + 30
    rel = watch(tmp_path, wall, Probe(wall), latches)  # no answer
    got = await rel.judge()
    assert got is None or got.reason is Reason.RELEASED  # a minute of grace for the return
    wall.now = T0 + 5 * 60 + 61
    got = await rel.judge()
    assert got.cls is ResultClass.UNKNOWN and got.reason is Reason.LINK_UNSETTLED
    assert len(latches.texts) == 1 and "did not return" in latches.texts[0]
    assert not (tmp_path / RELEASE_FILE).exists()  # the latch is down: the record ended after it


async def test_the_record_stays_if_the_latch_cannot_be_written(tmp_path):
    wall = Wall()
    write_record(tmp_path, make_record(5, T0))
    wall.now = T0 + 5 * 60 + 61

    async def broken(text: str) -> None:
        raise OSError("no latch")

    rel = watch(tmp_path, wall, Probe(wall), broken)
    with pytest.raises(OSError):
        await rel.judge()
    assert read_record(tmp_path) is not None  # a crash between the two keeps the record: the next start judges it again


async def test_the_next_start_latches_a_console_that_never_returned(isolated_env, tmp_path):
    """B3: the server was killed while the console was away and the due time passed; the start-up judge latches it, once."""
    rig = make_rig(loaded(tmp_path / "n2", ""))
    folder = config.console_state_dir("n2")
    registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), directory=folder, console_id="n2")
    wall = Wall(T0 + 3600)
    write_record(folder, make_record(5, T0))
    rel = watch(folder, wall, Probe(wall))
    slot = SimpleNamespace(console_id="n2", gate=gate, wiring=SimpleNamespace(release=rel))
    await judge_release_at_start(slot)
    assert "did not return" in (rig.console.guard.latch_reason or "")
    assert not (folder / RELEASE_FILE).exists()
    before = rig.console.guard.latch_reason
    await judge_release_at_start(slot)  # a second start finds no record and does nothing more
    assert rig.console.guard.latch_reason == before


async def test_b3_killed_before_the_frame_the_console_never_left(tmp_path):
    """B3, way one: the kill came after the write and before the send. The console answers STATUS with no release in force: no latch."""
    wall, latches = Wall(T0 + 20), Latches()
    write_record(tmp_path, make_record(5, T0))
    rel = watch(tmp_path, wall, Probe(wall, StatusProbe(True, 0, 0.0)), latches)
    assert await rel.judge() is None
    assert not (tmp_path / RELEASE_FILE).exists() and latches.texts == []


async def test_b3_killed_after_the_frame_the_console_is_away(tmp_path):
    """B3, way two: the kill came after the send. Before the due time the console is away: REFUSED released, the record stands."""
    wall, latches = Wall(T0 + 20), Latches()
    write_record(tmp_path, make_record(5, T0))
    rel = watch(tmp_path, wall, Probe(wall), latches)  # unreachable
    got = await rel.judge()
    assert got.reason is Reason.RELEASED and read_record(tmp_path) is not None and latches.texts == []
    assert rel.away() and rel.away_until() == T0 + 5 * 60 + 60


# ------------------------------------------------------------------------------------------------ the clock
async def test_a_clock_that_runs_backwards_fails_closed(tmp_path):
    wall, latches = Wall(T0 - 3600), Latches()
    write_record(tmp_path, make_record(5, T0))
    rel = watch(tmp_path, wall, Probe(wall, StatusProbe(True, None, 0.0)), latches)  # authenticated, but no counter to read
    got = await rel.judge()
    assert got.cls is ResultClass.UNKNOWN and len(latches.texts) == 1  # the time says nothing: past due


async def test_a_backwards_clock_is_settled_only_by_the_consoles_own_counter(tmp_path):
    wall, latches = Wall(T0 - 3600), Latches()
    write_record(tmp_path, make_record(5, T0))
    rel = watch(tmp_path, wall, Probe(wall, StatusProbe(True, 0, 0.0)), latches)
    assert await rel.judge() is None and latches.texts == [] and not (tmp_path / RELEASE_FILE).exists()


async def test_an_unreadable_record_counts_as_away_and_is_judged(tmp_path):
    (tmp_path / RELEASE_FILE).write_text("{not json", encoding="utf-8")
    with pytest.raises(ReleaseUnreadable):
        read_record(tmp_path)
    wall, latches = Wall(), Latches()
    rel = watch(tmp_path, wall, Probe(wall), latches)
    assert rel.away()
    got = await rel.judge()
    assert got.cls is ResultClass.UNKNOWN and "unreadable" in latches.texts[0]


async def test_the_record_holds_exactly_its_keys(tmp_path):
    write_record(tmp_path, make_record(7, T0, "g1"))
    assert set(json.loads((tmp_path / RELEASE_FILE).read_text())) == {"minutes", "sent", "due", "state", "gid"}


# ------------------------------------------------------------------------------------------------ the gate
async def test_the_gate_refuses_a_console_tool_while_away_but_not_stop(isolated_env, tmp_path):
    rig = make_rig(loaded(tmp_path / "n2", ""))
    folder = config.console_state_dir("n2")
    registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), directory=folder, console_id="n2")
    wall = Wall()
    probe = Probe(wall)
    gate.release = watch(folder, wall, probe)
    write_record(folder, make_record(5, T0))
    ran: list[str] = []

    async def body(session):
        ran.append("ran")
        from threeds_mcp.server.results import ok
        return ok("done")

    tool = ToolSpec("n3ds_ghost", body, Kind.CONSOLE, "g")
    safe = ToolSpec("n3ds_ghost_stop", body, Kind.SAFETY, "s")
    registry.add(tool, safe)
    got = await gate.run(tool, {}, body)
    assert got.reason is Reason.RELEASED and ran == []
    got = await gate.run(safe, {}, body)
    assert got.cls is ResultClass.OK and ran == ["ran"]
