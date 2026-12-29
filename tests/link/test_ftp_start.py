"""B8 (FULL-FTP-PLAN 4.3, T20's killed server): what an ended server left open in the FTP record, read at the next start, and the
small put's own record. The records are written by hand or taken from the moment of the rename. Loopback only."""

from __future__ import annotations

import os

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from tests.fakes.guard import FakeGuard
from tests.link.test_ftp_put_tool import NEW, OLD, OLDB, X, anyio_backend, at, free_port, rigs  # noqa: F401 - fixtures
from threeds_mcp import consoles
from threeds_mcp.config import ONE_CONSOLE_ID, state_dir
from threeds_mcp.files import ftprecord
from threeds_mcp.server.latchfiles import write_pending

pytestmark = pytest.mark.anyio
TARGET = "/3ds/0004000000AABBCC/app.3dsx"
TEMP = TARGET + ".mcp-ftp-new"


@pytest.fixture(autouse=True)
def durable_pending(monkeypatch):
    """The fake guard's pending record goes to disk too, as the real one does (a start writes nothing else)."""
    fake = FakeGuard.latch_pending

    def both(self, console_id: str, reason: str, **cls: str) -> None:
        fake(self, console_id, reason, **cls)
        write_pending(reason, state_dir(), console_id=console_id, **cls)

    monkeypatch.setattr(FakeGuard, "latch_pending", both)


def record() -> str:
    return str(state_dir() / f"{ftprecord.OPEN_PREFIX}{ONE_CONSOLE_ID}{ftprecord.SUFFIX}")


def left(op: str) -> None:
    ftprecord.write_open(state_dir(), ONE_CONSOLE_ID, ftprecord.OpenStep(ONE_CONSOLE_ID, os.getpid(), "job", op, TARGET, TEMP))


async def test_an_open_rename_latches_before_any_tool_with_the_names_masked(rigs):
    left("rename")
    assert [r.latched for r in consoles.scan_state()] == [True]
    with ModelFtpd({X: OLDB}) as card:
        r = rigs(card.port)
        text = await r.put()
        assert "REFUSED latch_set" in text and card.files == {X: OLDB}, text
        status = await r.h.text("n3ds_status")
        assert "ftp_unsettled" in status and "/3ds/<id>/app.3dsx.mcp-ftp-new" in status and "0004000000AABBCC" not in status, status
        assert not os.path.exists(record())  # the latch is on disk now; a clear must not be undone by the next start


async def test_a_record_nobody_can_read_latches(rigs):
    with open(record(), "w", encoding="utf-8") as handle:
        handle.write("{half")
    r = rigs(free_port())
    status = await r.h.text("n3ds_status")
    assert "ftp_unsettled" in status and "cannot be read" in status, status


async def test_an_open_stor_is_a_note_in_the_status_and_no_latch_and_the_next_put_drops_it(rigs):
    left("stor")
    assert [r.latched for r in consoles.scan_state()] == [False]
    with ModelFtpd({}, {"/3ds"}) as card:
        r = rigs(card.port)
        status = await r.h.text("n3ds_status")
        assert "ftp_left" in status and "/3ds/<id>/app.3dsx.mcp-ftp-new" in status and "ftp_unsettled" not in status, status
        assert (await r.put()).startswith("OK")
        assert not os.path.exists(record())


async def test_the_put_keeps_a_record_through_its_rename_and_a_server_killed_there_latches_the_next_start(rigs):
    seen: list[str] = []

    def look(verb: str, arg: str) -> None:
        if verb == "RNTO" and os.path.exists(record()):
            with open(record(), encoding="utf-8") as handle:
                seen.append(handle.read())

    with ModelFtpd({X: OLDB}, on_command=look) as card:
        assert (await rigs(card.port).put()).startswith("OK")
        assert seen and '"rename"' in seen[0] and X in seen[0] and ".mcp-ftp-" in seen[0], seen
        assert not os.path.exists(record())  # settled
    with open(record(), "w", encoding="utf-8") as handle:  # what a server killed at that moment leaves
        handle.write(seen[0])
    status = await rigs(free_port()).h.text("n3ds_status")
    assert "ftp_unsettled" in status and X in status and ".mcp-ftp-" in status, status


async def test_an_unknown_put_drops_its_record_once_the_latch_is_written(rigs):
    with ModelFtpd({X: OLDB}, cut_at=("RNTO", "after", at(OLD)), refuse_reconnect=True) as card:
        r = rigs(card.port)
        text = await r.put(data=NEW)
        assert "UNKNOWN ftp_unsettled" in text, text
        assert r.rig.guard.latch_reason and not os.path.exists(record()), text
