"""Lane W0 (menu-proof PLAN section 11.1): the first packet of every control (4000) and vFile (4002) connection is
``?`` and the reply must be exactly ``W00``; anything else closes the socket before ``qSupported`` / any other packet."""

from __future__ import annotations

import time

import anyio
import pytest

from tests.fakes.files import FakeVFileStub
from tests.fakes.gdb import gdb_calibration, gdb_rig
from threeds_mcp.config import state_dir
from threeds_mcp.files import vfile as vfile_module
from threeds_mcp.files.service import FilesFailed
from threeds_mcp.files.vfile import RspError, StatusNotClean, VFileClient
from threeds_mcp.gdb import client as gdb_client_module
from threeds_mcp.gdb.rsp import frame
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio

BAD = [b"T05thread:p2a.2a;", b"S05", b"X09", b"E01", b"", b"W01"]
IDS = ["T05", "S05", "X09", "E01", "empty", "W01"]
TEXT = "a process was selected in Rosalina's debugger (Process list → Debug); Luma released it when the server disconnected; call again"


# ---- control connection (4000) ---------------------------------------------------------------------------
async def test_w00_lets_open_continue_and_status_is_the_first_packet(isolated_env):
    async with gdb_rig(state_dir()) as g:
        check = await g.client.check()
        assert check.ok and check.debugger_on and check.version
        assert g.stub.log[0] == "?" and g.stub.log[1].startswith("qSupported")


@pytest.mark.parametrize("reply", BAD, ids=IDS)
async def test_non_w00_closes_before_qsupported_on_4000(isolated_env, reply):
    async with gdb_rig(state_dir()) as g:
        g.stub.status_reply = reply
        check = await g.client.check()
        assert not check.ok and check.error == TEXT
        await anyio.sleep(0.1)
        assert g.stub.log == ["?"], "nothing but the status query may reach Luma"
        assert g.stub.count("closed") == 1 and g.client._conn is None


async def test_a_timeout_on_the_status_query_is_a_transport_failure_not_a_selection(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(rsp_s=0.2)) as g:
        g.stub.status_reply = None
        check = await g.client.check()
        assert not check.ok and check.error.startswith("GDB handshake failed") and check.error != TEXT
        await anyio.sleep(0.1)
        assert g.stub.log == ["?"] and g.stub.count("closed") == 1


async def test_non_w00_is_refused_gdb_unavailable_with_the_text(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.stub.status_reply = b"T05"
        with pytest.raises(Refused) as caught:
            await g.client.read("0MCPTEST", "g_frame", 8)
        assert caught.value.reason is Reason.GDB_UNAVAILABLE and caught.value.text == TEXT
        await anyio.sleep(0.1)
        assert g.stub.log == ["?"]


async def test_no_retry_inside_the_call_and_the_next_call_asks_again(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.stub.status_reply = b"T05"
        assert not (await g.client.check()).ok
        assert g.stub.connections == 1  # no retry inside the call
        g.stub.status_reply = b"W00"  # the selection was released at the close
        assert (await g.client.check()).ok
        assert g.stub.connections == 2 and g.stub.log.count("?") == 2


async def test_selected_mode_fake_sees_only_the_status_query(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.stub.selected = True
        with pytest.raises(Refused):
            await g.client.read("0MCPTEST", "g_frame", 8)
        await anyio.sleep(0.1)
        assert g.stub.log == ["?"] and g.stub.violations == []
        assert g.stub.count("attach") == 1 and g.stub.count("resumed_on_close") == 1
        assert g.stub.attached is None, "closing the connection released the selected process"


async def test_the_close_honours_the_reconnect_pause(isolated_env):
    async with gdb_rig(state_dir(), reconnect_pause_s=0.3) as g:
        g.stub.status_reply = b"T05"
        assert not (await g.client.check()).ok
        g.stub.status_reply = b"W00"
        start = anyio.current_time()
        assert (await g.client.check()).ok
        assert anyio.current_time() - start >= 0.25


# ---- vFile connection (4002) -----------------------------------------------------------------------------
@pytest.fixture
def stub():
    s = FakeVFileStub({"sdmc:/3ds-mcp/a.txt": b"hello"})
    yield s
    s.close()


def vclient(stub) -> VFileClient:
    return VFileClient("127.0.0.1", connect=stub.connect, pause_s=0.0, timeout=0.5)


def test_vfile_w00_continues_and_status_is_first(stub):
    client = vclient(stub)
    assert client.stat("sdmc:/3ds-mcp/a.txt").exists
    assert stub.status_log == [b"?"] and stub.log[0].startswith("vFile:fstat")


@pytest.mark.parametrize("reply", BAD, ids=IDS)
def test_vfile_non_w00_raises_status_not_clean_and_nothing_else_is_sent_on_4002(stub, reply):
    stub.status_reply = reply
    client = vclient(stub)
    with pytest.raises(StatusNotClean, match="Process list"):
        client.stat("sdmc:/3ds-mcp/a.txt")
    assert client._sock is None and stub.log == [] and stub.violations_after_status == []


def test_vfile_status_timeout_is_a_transport_error_not_a_selection(stub):
    stub.status_reply = None
    client = vclient(stub)
    with pytest.raises(OSError) as caught:  # socket.timeout, exactly what a silent console gave before W0
        client.reconnect()
    assert not isinstance(caught.value, StatusNotClean)
    assert client._sock is None and stub.log == []


def test_vfile_reconnect_path_asks_again_every_time(stub):
    client = vclient(stub)
    client.reconnect()
    stub.status_reply = b"T05"
    with pytest.raises(StatusNotClean):
        client.reconnect()  # the periodic every-max_opens reconnect
    assert client._sock is None
    stub.status_reply = b"W00"
    client.reconnect()
    assert client._sock is not None and stub.status_log == [b"?"] * 3 and client.opens == 0


def test_both_texts_are_the_plan_text_and_identical():
    assert vfile_module.SELECTED_TEXT == gdb_client_module.SELECTED_TEXT == TEXT


# ---- fix round: framing (m1) -----------------------------------------------------------------------------
def _fr(payload: bytes) -> bytes:
    return frame(payload)


def _bad_sum() -> bytes:
    good = frame(b"W00")
    return good[:-2] + (b"00" if good[-2:] != b"00" else b"01")


WELL_FORMED_NOT_W00 = [(b"W00;", "trailing data"), (b"w00", "lowercase"), (b"W0", "short")]
BROKEN = [([_bad_sum()], "bad checksum")]  # an O packet is read as the (non-W00) reply: conservative, closes at once



@pytest.mark.parametrize("reply", [r for r, _ in WELL_FORMED_NOT_W00], ids=[i for _, i in WELL_FORMED_NOT_W00])
async def test_a_well_formed_near_miss_is_a_selection_on_4000(isolated_env, reply):
    async with gdb_rig(state_dir()) as g:
        g.stub.status_reply = reply
        check = await g.client.check()
        assert check.error == TEXT
        await anyio.sleep(0.05)
        assert g.stub.log == ["?"]


@pytest.mark.parametrize("chunks", [c for c, _ in BROKEN], ids=[i for _, i in BROKEN])
async def test_a_broken_status_frame_is_never_ok_and_never_claims_a_selection_on_4000(isolated_env, chunks):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(rsp_s=0.3)) as g:
        g.stub.status_raw = chunks
        check = await g.client.check()
        assert not check.ok and check.error != TEXT
        await anyio.sleep(0.05)
        assert g.stub.log == ["?"], "closed before qSupported"


async def test_console_output_before_the_reply_is_never_ok_and_closes_before_qsupported(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(rsp_s=0.3)) as g:
        g.stub.status_raw = [b"+" + frame(b"O6869"), frame(b"W00")]
        check = await g.client.check()
        assert not check.ok
        await anyio.sleep(0.05)
        assert g.stub.log == ["?"]


async def test_a_w00_split_byte_by_byte_still_passes_on_4000(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.stub.status_raw = [b"+"] + [bytes([b]) for b in frame(b"W00")]
        check = await g.client.check()
        assert check.ok, check.error


@pytest.mark.parametrize("reply", [r for r, _ in WELL_FORMED_NOT_W00], ids=[i for _, i in WELL_FORMED_NOT_W00])
def test_a_well_formed_near_miss_is_a_selection_on_4002(stub, reply):
    stub.status_reply = reply
    with pytest.raises(StatusNotClean):
        vclient(stub).reconnect()


@pytest.mark.parametrize("chunks", [[b"+" + frame(b"O6869") + frame(b"W00")], [b"+" + _bad_sum()]], ids=["O first", "bad checksum"])
def test_a_broken_status_frame_is_never_ok_on_4002(stub, chunks):
    stub.status_raw = chunks
    client = vclient(stub)
    with pytest.raises((RspError, OSError)):  # StatusNotClean (a non-W00 reply) or a transport error; never a pass
        client.reconnect()
    assert client._sock is None and stub.log == []


def test_a_w00_split_byte_by_byte_still_passes_on_4002(stub):
    stub.status_raw = [b"+"] + [bytes([b]) for b in frame(b"W00")]
    client = vclient(stub)
    client.reconnect()
    assert client._sock is not None


# ---- fix round: selected-mode fakes (m2, m3) -------------------------------------------------------------
async def test_the_selected_gdb_fake_serves_two_connections(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.stub.selected = True
        for _ in range(2):
            with pytest.raises(Refused):
                await g.client.read("0MCPTEST", "g_frame", 8)
            await anyio.sleep(0.05)
        assert g.stub.connections == 2 and g.stub.violations == [] and g.stub.log == ["?", "?"]


def test_the_selected_vfile_fake_attaches_and_releases_at_close(stub):
    stub.selected = True
    client = vclient(stub)
    with pytest.raises(StatusNotClean):
        client.reconnect()
    for _ in range(100):
        if stub.released:
            break
        time.sleep(0.01)
    assert stub.log == [] and stub.violations_after_status == [] and stub.released == 1 and stub.attached_now == 0


# ---- fix round: one ? per call, no automatic retry (m4) --------------------------------------------------
async def test_one_call_sends_exactly_one_status_query_when_selected(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.stub.selected = True
        with pytest.raises(Refused):
            await g.client.read("0MCPTEST", "g_frame", 8)
        with pytest.raises(Refused):
            await g.client.processes()
        assert not (await g.client.check()).ok
        await anyio.sleep(0.05)
        assert g.stub.connections == 3 and g.stub.log == ["?"] * 3


async def test_a_dead_reused_connection_that_reopens_selected_is_not_retried(isolated_env):
    async with gdb_rig(state_dir()) as g:
        assert (await g.client.check()).ok
        await g.stub.drop_connections()
        await anyio.sleep(0.05)
        g.stub.status_reply = b"T05"
        before = g.stub.log.count("?")
        with pytest.raises(Refused):
            await g.client.processes()
        await anyio.sleep(0.05)
        assert g.stub.log.count("?") == before + 1


# ---- fix round: service level (B1) -----------------------------------------------------------------------
from tests.test_files_service import OWN, Env  # noqa: E402
from threeds_mcp.server.results import Unknown  # noqa: E402


@pytest.fixture
def senv(tmp_path):
    e = Env(tmp_path, calibration="[params]\nvfile_opens = 1\n")
    yield e
    e.close()


async def test_put_whose_readback_reconnect_gets_t05_is_unknown_not_refused(senv):
    senv.stub.status_script = [b"W00", b"T05thread:p2a.2a;"]  # the first connect is clean, the read-back reconnect is not
    with pytest.raises(Unknown) as caught:
        await senv.sd.put(OWN, b"new content")
    assert not isinstance(caught.value, Refused) and "read-back failed" in caught.value.text and "StatusNotClean" in caught.value.text
    assert senv.stub.files[OWN] == b"new content", "the console holds the new bytes: the outcome must not read as a clean refusal"
    assert senv.sd._client_cache._sock is None
    assert senv.stub.status_log == [b"?", b"?"]


async def test_put_whose_first_connect_gets_t05_is_refused_with_only_a_status_query(senv):
    senv.stub.status_script = [b"T05thread:p2a.2a;"]
    with pytest.raises(Refused) as caught:
        await senv.sd.put(OWN, b"new content")
    assert caught.value.reason is Reason.GDB_UNAVAILABLE and caught.value.text == TEXT
    assert senv.stub.log == [] and OWN not in senv.stub.files and senv.stub.status_log == [b"?"]


async def test_get_exists_and_rm_first_connect_t05_are_refused(senv):
    for call in (lambda: senv.sd.get(LOG_PATH), lambda: senv.sd.exists(LOG_PATH)):
        senv.stub.status_script = [b"S05"]
        with pytest.raises(Refused) as caught:
            await call()
        assert caught.value.reason is Reason.GDB_UNAVAILABLE
    assert senv.stub.log == []


async def test_a_timeout_on_the_first_status_query_is_failed_not_refused(senv):
    senv.stub.status_reply = None
    with pytest.raises(FilesFailed):
        await senv.sd.exists(LOG_PATH)
    assert senv.stub.log == []


LOG_PATH = "sdmc:/3ds-mcp/testapp/boot.txt"
