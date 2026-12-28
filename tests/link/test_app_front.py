"""``n3ds_app_front`` (APP_LAUNCH mode 2): leave HOME's note, restart once, then prove the title runs. Scripted console, fast clock,
throwaway keys."""

import struct

import pytest

from tests.link.scripted import Conn, status_payload
from tests.link.test_routing import CAPS_ALL, KEY, Rig, anyio_backend, det, make  # noqa: F401 - fixtures
from tests.link.waitclock import WaitClock
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.detect import CAP_APP_FRONT, CAP_NAMES
from threeds_mcp.server.latchfiles import read_latch
from threeds_mcp.server.routing import RouteTable

TID = 0x000400000F3DE700  # the test app (tools/own_title_ids.txt)
OTHER = 0x000400000F3DE701  # tools/r14_fake_ids.txt
CAPS = CAPS_ALL | link.CAP_APP_LAUNCH | link.CAP_APP_FRONT
BOOT = 5


def scenario(*, after=TID, boot_later=BOOT + 1, reply="ok", state=None, seen=None):
    """First connection: STATUS boot 5 and APP_LAUNCH; ``reply`` is "ok" (then the console goes away), "lost", or an (code, detail)
    ERR. Later ones: boot ``boot_later`` and ``after`` as the running title (None: not carried)."""
    seen = {} if seen is None else seen

    def launch(conn: Conn, frame):
        seen.setdefault("frames", []).append(frame.payload)
        if reply == "lost":
            raise ConnectionError
        if reply != "ok":
            conn.err(*reply)
            return
        conn.ok(bytes(15))
        raise ConnectionError

    def run(conn: Conn):
        first = conn.index == 0
        tail = None if first or after is None else {"running_title": after}
        table = {frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=BOOT if first else boot_later, tail=tail))}
        if first:
            table[frames.T_APP_LAUNCH] = launch
        if state is not None:
            table[frames.T_OP_QUERY] = lambda c, f: c.ok(bytes([state[0]]) + (struct.pack("<H", state[1]) if state[0] == 3 else b""))
        conn.serve(table)

    return run, seen


@pytest.fixture
def call(make):
    """``app_front`` on a link to a scripted console; returns (Settled, what the console saw)."""
    links = []

    def run(*, caps=CAPS, budget_s=None, **kw):
        body, seen = scenario(**kw)
        console = make(body, caps=caps)
        lk = link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(200.0), io_timeout=5.0)
        links.append(lk)
        return lk.app_front(TID, budget_s), seen

    yield run
    for lk in links:
        lk.close()


def test_the_frame_is_mode_2_without_catch_or_ns_flags():
    body = frames.encode_app_launch(bytes(16), TID, mode=frames.APP_MODE_FRONT, catch=False, wait_ms=frames.APP_WAIT_MIN_MS)
    assert len(body) == 36 and (body[25], body[26], body[28:32]) == (2, 0, bytes(4))
    for kw in ({"catch": True}, {"catch": False, "ns_flags": 1}):
        with pytest.raises(frames.FrameError):
            frames.encode_app_launch(bytes(16), TID, mode=frames.APP_MODE_FRONT, wait_ms=frames.APP_WAIT_MIN_MS, **kw)
    assert CAP_NAMES[CAP_APP_FRONT] == "app_front" and link.CAP_APP_FRONT == 1 << CAP_APP_FRONT


def test_ok_needs_the_restart_and_the_running_title(call):
    result, seen = call()
    assert (result.kind, result.proof) == (ResultKind.OK, "boot_count+1+status"), result
    assert len(seen["frames"]) == 1 and seen["frames"][0][25] == 2


@pytest.mark.parametrize("after", [OTHER, 0])
def test_restarted_but_another_title_is_failed_not_in_front(call, after):
    result, _ = call(after=after)
    assert (result.kind, result.code) == (ResultKind.FAILED, "not_in_front") and not result.latches


def test_restarted_and_the_title_cannot_be_read_is_unknown(call):
    result, _ = call(after=None)
    assert (result.kind, result.code) == (ResultKind.UNKNOWN, "running_title_unreadable") and result.latches


def test_a_console_without_the_bit_is_sent_nothing(call):
    result, seen = call(caps=CAPS & ~link.CAP_APP_FRONT)
    assert (result.kind, result.code) == (ResultKind.REFUSED, "unsupported") and not seen


@pytest.mark.parametrize(
    ("code", "name"),
    [
        (frames.ErrorCode.RUNNING_TITLE, "running_title"),
        (frames.ErrorCode.NOT_FOUND, "not_found"),
        (frames.ErrorCode.PERM_OFF, "perm_off"),
        (frames.ErrorCode.IO, "io"),  # the note did not read back as written: no restart
    ],
)
def test_the_consoles_refusal_is_failed_with_its_code(call, code, name):
    result, seen = call(reply=(int(code), 0x4505 if name == "io" else 0))
    assert (result.kind, result.code) == (ResultKind.FAILED, name) and not result.latches and len(seen["frames"]) == 1


def test_no_answer_and_no_restart_is_unknown_and_latches(call):
    result, seen = call(reply="lost", boot_later=BOOT, state=(int(frames.OpState.PENDING), 0))
    assert result.kind is ResultKind.UNKNOWN and result.latches and len(seen["frames"]) == 1


def test_lost_reply_then_restart_still_needs_the_title(call):
    result, _ = call(reply="lost")
    assert (result.kind, result.proof) == (ResultKind.OK, "boot_count+1+status"), result
    result, _ = call(reply="lost", after=0)
    assert (result.kind, result.code) == (ResultKind.FAILED, "not_in_front")


def test_lost_reply_then_not_seen_is_failed(call):
    result, _ = call(reply="lost", boot_later=BOOT, state=(int(frames.OpState.NOT_SEEN), 0))
    assert (result.kind, result.code) == (ResultKind.FAILED, "not_received") and not result.latches


# ---- the tool, through the gate ---------------------------------------------------------------------------------------
def test_a_second_restart_while_waiting_for_the_title_is_unknown(make):
    """The first restart is proven, then the count rises again before the title shows: never OK, even with the title running."""
    reads = iter([(BOOT + 1, OTHER), (BOOT + 1, OTHER)])

    def run(conn: Conn):
        def status(c, _f):
            boot, title = (BOOT, OTHER) if conn.index == 0 else next(reads, (BOOT + 2, TID))
            c.ok(status_payload(boot=boot, tail={"running_title": title}))

        def launch(c, _f):
            c.ok(bytes(15))
            raise ConnectionError

        conn.serve({frames.T_STATUS: status, frames.T_APP_LAUNCH: launch})

    console = make(run, caps=CAPS)
    lk = link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(200.0), io_timeout=5.0)
    try:
        out = lk.app_front(TID)
    finally:
        lk.close()
    assert (out.kind, out.code) == (ResultKind.UNKNOWN, "boot_count_jump")


def tool_rig(make, directory, caps=CAPS, **kw):
    body, seen = scenario(**kw)
    console = make(body, caps=caps)
    table = RouteTable(lambda: det(caps=caps), lambda: 0.0)
    table.refresh()
    return Rig(console, table, directory), seen


@pytest.mark.anyio
async def test_tool_ok_says_to_look_at_the_screen(make, isolated_env):
    rig, _ = tool_rig(make, isolated_env)
    text = await rig.text("n3ds_app_front", title_id=f"{TID:016X}")
    assert text.startswith("OK") and "n3ds_screenshot" in text and f"{TID:016X}" not in text, text
    assert rig.table.describe()["redetect_due"] and read_latch(isolated_env) is None


@pytest.mark.anyio
async def test_tool_refuses_bad_ids_and_old_builds_with_nothing_sent(make, isolated_env):
    rig, seen = tool_rig(make, isolated_env, caps=CAPS & ~link.CAP_APP_FRONT)
    assert (await rig.text("n3ds_app_front", title_id="nope")).startswith("REFUSED bad_argument")
    assert (await rig.text("n3ds_app_front", title_id="0004001000000000")).startswith("REFUSED bad_argument")
    assert (await rig.text("n3ds_app_front", title_id=f"{TID:016X}")).startswith("REFUSED link_unsupported")
    assert not seen


@pytest.mark.anyio
async def test_tool_no_answer_latches_and_blocks_the_next_call(make, isolated_env):
    rig, seen = tool_rig(make, isolated_env, reply="lost", boot_later=BOOT, state=(int(frames.OpState.PENDING), 0))
    assert (await rig.text("n3ds_app_front", title_id=f"{TID:016X}")).startswith("LATCH SET")
    assert "REFUSED latch_set" in await rig.text("n3ds_app_front", title_id=f"{TID:016X}")
    assert len(seen["frames"]) == 1


@pytest.mark.anyio
async def test_tool_without_a_lease_is_refused_with_nothing_sent(make, isolated_env):
    rig, seen = tool_rig(make, isolated_env)
    rig.rig.guard.lease_s = None
    assert (await rig.text("n3ds_app_front", title_id=f"{TID:016X}")).startswith("REFUSED lease_none")
    assert not seen
