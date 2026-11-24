"""R2.5: the catch connection sends only the packets of ``CATCH_PACKETS``; the check runs before any byte goes out."""

from __future__ import annotations

import pytest

from tests.catch_support import catch_rig, run_session
from threeds_mcp.gdb.catch import CATCH_PACKETS, packet_head
from threeds_mcp.server.results import Refused

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("packet", ["Maa,1:00", "Xaa,1:00", "G00", "P1=00", "R00", "qRcmd,6d6f6e", "vFile:open:00", "qXfer:osdata:write::0:00"])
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
        assert rig.session.sent and set(rig.session.sent) <= CATCH_PACKETS
        for packet in rig.stub.received:  # what the stub received, from its side
            assert packet_head(packet) in CATCH_PACKETS


def test_heads() -> None:
    assert packet_head("qXfer:threads:read::0,fff") == "qXfer:threads"
    assert packet_head("vCont;c") == "vCont;c" and packet_head("Z0,100,4") == "Z0" and packet_head("Hgp1.2") == "Hg"
    assert packet_head("vKill;2a") == "vKill" and packet_head("qfThreadInfo") == "qfThreadInfo" and packet_head("m10,4") == "m"
