"""SW-2b (mcp-336, M2): ``stock_ok=False`` means a probe-folder read never takes the stock vFile road, and ``snd`` names pass."""

from __future__ import annotations

import pytest

from tests.link.test_probe_over_link import FOLDER, PROC, Rig
from tests.link.test_routing import anyio_backend, det  # noqa: F401 - fixtures
from threeds_mcp.appprobe.sound import chunk_name
from threeds_mcp.link import client as link
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio
NAME = chunk_name(1, 2, 0)


@pytest.fixture
def rig(fake):
    made: list[Rig] = []

    def make(**kw):
        made.append(Rig(fake, **kw))
        return made[-1]

    yield make
    for r in made:
        r.close()


def _stock_must_not_run(r: Rig) -> None:
    r.stock.exists = r.stock.get_probe_answer = pytest.fail  # type: ignore[attr-defined,assignment]


async def test_with_the_link_down_exists_and_get_are_refused_and_no_vfile_call(rig):
    r = rig(detection=False)
    _stock_must_not_run(r)
    assert await r.files.link_up() is False
    for call in (lambda: r.files.exists(f"{FOLDER}/{NAME}", stock_ok=False),
                 lambda: r.files.get_probe_answer(f"{FOLDER}/{NAME}", proc8=PROC, session=1, seq=2, stock_ok=False)):
        with pytest.raises(Refused) as caught:
            await call()
        assert caught.value.reason is Reason.LINK_UNREACHABLE


async def test_the_default_still_falls_back_to_vfile(rig):
    r = rig(detection=False)
    r.stock.files[f"{FOLDER}/{NAME}"] = b"x"
    assert await r.files.exists(f"{FOLDER}/{NAME}") is True


async def test_a_snd_chunk_is_read_over_the_link_and_stat_is_true_only_when_it_exists(rig):
    r = rig()
    _stock_must_not_run(r)
    path = f"{FOLDER}/{NAME}"
    assert await r.files.link_up() is True
    assert await r.files.exists(path, stock_ok=False) is False
    lk = r.files._open(600.0)  # noqa: SLF001
    assert FsOps(lk).write(path.replace("sdmc:", ""), b"chunk").kind is link.ResultKind.OK
    assert await r.files.exists(path, stock_ok=False) is True
    assert await r.files.get_probe_answer(path, proc8=PROC, session=1, seq=2, stock_ok=False) == b"chunk"
