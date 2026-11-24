"""R2.5: the catch connection sends only the whole packets of ``CATCH_PACKET_PATTERNS``; the check runs before any byte goes out."""

from __future__ import annotations

import pytest

from tests.catch_support import catch_rig, run_session
from threeds_mcp.gdb.catch import packet_allowed, packet_head
from threeds_mcp.server.results import Refused

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("packet", ["Maa,1:00", "Xaa,1:00", "G00", "P1=00", "R00", "qRcmd,6d6f6e", "vFile:open:00", "qXfer:osdata:write::0:00",
                                    "c1234", "cdeadbeef", "Z0,100,4", "z1,100,4", "vCont;c:p1.2", "vCont;s", "vCont;s:p1.2", "s", "Dx", "vKill;zz", "m10", "g1", "Hgzz", "qXfer:osdata:read::0,fff;x"])
async def test_banned_packet_refused(tmp_path, packet: str) -> None:
    async with catch_rig(tmp_path) as rig:
        sent_before = len(rig.stub.log)
        with pytest.raises(Refused) as caught:
            await rig.session.request(packet)
        assert caught.value.reason.value == "catch_packet"
        assert len(rig.stub.log) == sent_before  # nothing went out


async def test_every_packet_sent_is_allowed(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        await rig.session.read(0x100000, 8)
        await rig.stub.push_fault()
        import anyio

        await anyio.sleep(0.3)
        assert rig.session.sent and all(packet_allowed(p) for p in rig.session.sent)  # whole packets, not heads
        for packet in rig.stub.log:  # what the stub received, from its side
            assert packet_allowed(packet), packet


def test_heads() -> None:
    assert packet_head("qXfer:threads:read::0,fff") == "qXfer:threads"
    assert packet_head("vCont;c") == "vCont;c" and packet_head("Z0,100,4") == "Z0" and packet_head("Hgp1.2") == "Hg"
    assert packet_head("vKill;2a") == "vKill" and packet_head("qfThreadInfo") == "qfThreadInfo" and packet_head("m10,4") == "m"


def test_whole_packet_match_not_head() -> None:
    """S3: ``c<addr>`` sets the PC and Z/z are K6's; both are refused whole, and the plain forms pass."""
    for ok in ("c", "D", "D;2a", "vKill;2a", "vCont;c", "m10,4", "g", "Hgp1.2", "qfThreadInfo", "F5", "F-1,270f", "\x03"):
        assert packet_allowed(ok), ok
    for bad in ("c1234", "Z0,100,4", "z0,100,4", "vCont;c:p1.2", "D;", "vKill", "m10", "gg", "F-1,zz"):
        assert not packet_allowed(bad), bad


GETMEMREGIONS = "qRcmd,6765746d656d726567696f6e73"


def test_getmemregions_exact_only() -> None:
    """K6 (R2.5a): the one ``qRcmd`` that may go is ``getmemregions``, whole; any other command or a trailing argument is refused."""
    assert packet_allowed(GETMEMREGIONS)
    for bad in ("qRcmd,746f67676c65657874206d656d20616363657373",  # toggleextmemaccess's cousin
                "qRcmd," + "toggleextmemaccess".encode().hex(), GETMEMREGIONS + "20", GETMEMREGIONS + ";", "qRcmd,6765746d656d726567696f6e", "qRcmd"):
        assert not packet_allowed(bad), bad


@pytest.mark.parametrize("packet", ["Z0,100000,4", "z0,100000,4", "Z2,200010,4", "z4,200010,4"])
async def test_z_packets_need_allow_breaks(tmp_path, packet: str) -> None:
    """K6: Z and z are refused whole until the break tools have passed their checks and opened the session."""
    async with catch_rig(tmp_path) as rig:
        assert not packet_allowed(packet) and packet_allowed(packet, breaks=True)
        sent_before = len(rig.stub.log)
        with pytest.raises(Refused) as caught:
            await rig.session.request(packet)
        assert caught.value.reason.value == "catch_packet" and len(rig.stub.log) == sent_before
        rig.session.allow_breaks = True
        reply = await rig.session.request(packet, "any")  # a z of a point never set is the stub's E16, not a refusal here
        assert reply == (b"OK" if packet.startswith("Z") else b"E16")


def test_z_pattern_is_narrow() -> None:
    for bad in ("Z1,100,4", "z1,100,4", "Z5,100,4", "Z0,100", "Z0,100,4,5", "Z0,zz,4", "Z0,100,4;cond", "ZZ0,1,1"):
        assert not packet_allowed(bad, breaks=True), bad
