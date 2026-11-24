"""R2.5: the catch connection sends only the whole packets of ``CATCH_PACKET_PATTERNS``; the check runs before any byte goes out."""

from __future__ import annotations

import pytest

from tests.catch_support import catch_rig, run_session
from threeds_mcp.gdb.catch import packet_allowed, packet_head
from threeds_mcp.server.results import Refused

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("packet", ["Maa,1:00", "Xaa,1:00", "G00", "P1=00", "R00", "qRcmd,6d6f6e", "vFile:open:00", "qXfer:osdata:write::0:00",
                                    "c1234", "cdeadbeef", "Z0,100,4", "z1,100,4", "vCont;c:p1.2", "Dx", "vKill;zz", "m10", "g1", "Hgzz", "qXfer:osdata:read::0,fff;x"])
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
