"""K9c (mcp-326): a ring dump's answer file over the link route, read in chunks through the real ``get_probe_answer`` name
check; a ``ring-`` name is refused ``path_policy`` there too."""

from __future__ import annotations

import pytest

from tests.link.test_probe_over_link import FOLDER, OPEN_BUDGET_S, PROC, SEQ, SESSION, Rig, rig  # noqa: F401 - fixtures
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from tests.test_probe_ring import frames600
from threeds_mcp.appprobe import request as rq
from threeds_mcp.appprobe import ring
from threeds_mcp.link import client as link
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio


async def test_the_link_route_reads_the_dump_in_chunks_and_refuses_a_ring_name(rig):  # noqa: F811
    r = rig()
    rsp = f"{FOLDER}/rsp-{SESSION:08x}-{SEQ:08x}.bin"
    data = rq.encode_response(rq.CMD_DUMP_FRAMES, 0, nonce=5, session=SESSION, seq=SEQ, payload=frames600())
    assert FsOps(r.files._open(OPEN_BUDGET_S)).write(rsp[5:], data).kind is link.ResultKind.OK  # noqa: SLF001
    out = b""
    while len(out) < len(data):
        out += await r.files.get_probe_answer(rsp, proc8=PROC, session=SESSION, seq=SEQ, offset=len(out), count=4096)
    assert r.files.last_route == "link" and out == data
    got = rq.decode_response(out, cmd=rq.CMD_DUMP_FRAMES, session=SESSION, seq=SEQ, nonce=5)
    assert ring.parse_ring_dump(got.payload, "frames").count == 600
    with pytest.raises(Refused) as exc:
        await r.files.get_probe_answer(f"{FOLDER}/ring-{SESSION:08x}-{SEQ:08x}.bin", proc8=PROC, session=SESSION, seq=SEQ)
    assert exc.value.reason is Reason.PATH_POLICY
