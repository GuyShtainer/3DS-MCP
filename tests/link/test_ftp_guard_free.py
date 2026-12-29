"""T17 (FULL-FTP-PLAN 4.7): a read with ``route="ftp"`` needs no guard. Three findings are waived (the guard does not answer, does
not admit this server, gives no lease); every latch, a keeper and a wrong host still refuse, and no change is guard-free."""

from __future__ import annotations

import pytest

from tests.link.test_ftp_read import Rig, rigs  # noqa: F401 - fixture
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from tests.fakes.ftpd_model import ModelFtpd
from tests.test_server_gate import open_module_update
from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio
FILES = {"/luma/readme.txt": b"hello"}
READS = [("n3ds_ls", "sdmc:/luma"), ("n3ds_exists", "sdmc:/luma/readme.txt"), ("n3ds_get", "sdmc:/luma/readme.txt"), ("n3ds_hash", "sdmc:/luma/readme.txt")]


def unreachable(guard):
    guard.reachable = False


def not_admitted(guard):
    guard.bound, guard.hello_binds = False, False


def no_lease(guard):
    guard.lease_s = None


def short_lease(guard):
    guard.lease_s = 0.1


WAIVED = [unreachable, not_admitted, no_lease, short_lease]


@pytest.mark.parametrize("finding", WAIVED)
@pytest.mark.parametrize("tool,path", READS)
async def test_t17_a_read_over_ftp_goes_on_without_the_guard_and_shows_no_preview(rigs, finding, tool, path):
    with ModelFtpd(dict(FILES)) as fake:
        rig = rigs(fake.port)
        finding(rig.h.rig.guard)
        text = await rig.text(tool, path=path, route="ftp")
        assert text.startswith("OK") and '"preview"' not in text, text
        assert rig.h.rig.guard.plays == []


@pytest.mark.parametrize("finding", WAIVED)
async def test_t17_without_route_ftp_the_guard_is_still_needed(rigs, finding):
    with ModelFtpd(dict(FILES)) as fake:
        rig = rigs(fake.port)
        finding(rig.h.rig.guard)
        text = await rig.text("n3ds_get", path="sdmc:/luma/readme.txt")
        assert text.startswith("REFUSED"), text
        assert fake.verbs == []


@pytest.mark.parametrize("finding", [unreachable, no_lease])
async def test_t17_no_change_is_guard_free(rigs, finding):
    with ModelFtpd(dict(FILES)) as fake:
        rig = rigs(fake.port)
        finding(rig.h.rig.guard)
        text = await rig.text("n3ds_mkdir", path="sdmc:/3ds/new", route="ftp")
        assert text.startswith("REFUSED"), text
        assert fake.verbs == []


def memory_latch(rig):
    rig.h.gate.memory_latch = "in memory"


def group_latch(rig):
    rig.h.gate.group_latch = lambda console_id: "the group is latched"


def latch_file(rig):
    (rig.h.gate.directory / PENDING_LATCH_FILE).write_text("not json")


def module_update(rig):
    open_module_update()


def dead_keeper(rig):
    rig.h.rig.guard.last_mode = "unattended"


@pytest.mark.parametrize("block", [memory_latch, group_latch, latch_file, module_update, dead_keeper])
async def test_t17_a_latch_or_a_lost_keeper_refuses_with_the_guard_gone(rigs, block):
    with ModelFtpd(dict(FILES)) as fake:
        rig = rigs(fake.port)
        unreachable(rig.h.rig.guard)
        block(rig)
        text = await rig.text("n3ds_get", path="sdmc:/luma/readme.txt", route="ftp")
        assert "REFUSED" in text and not text.startswith("OK"), text
        assert fake.verbs == []


def guard_latch(guard):
    guard.latch_reason = "the guard's own latch"


def wrong_host(guard):
    guard.host_mismatch = lambda console_id: "the guard holds another address"


def old_protocol(guard):
    guard.protocol = 1


def keeper(guard):
    guard.mode = "unattended"


def parked(guard):
    guard.mode, guard.parks = "unattended", {"n1": {"parked": True, "reason": "test", "hand_step": "test"}}


@pytest.mark.parametrize("block", [guard_latch, wrong_host, old_protocol])
@pytest.mark.parametrize("finding", [no_lease, not_admitted])
async def test_t17_what_the_guard_answers_still_counts(rigs, finding, block):
    with ModelFtpd(dict(FILES)) as fake:
        rig = rigs(fake.port)
        finding(rig.h.rig.guard)
        block(rig.h.rig.guard)
        text = await rig.text("n3ds_get", path="sdmc:/luma/readme.txt", route="ftp")
        assert "REFUSED" in text and fake.verbs == [], text


@pytest.mark.parametrize("block", [keeper, parked])
async def test_t17_a_keeper_waives_nothing(rigs, block):
    with ModelFtpd(dict(FILES)) as fake:
        rig = rigs(fake.port)
        block(rig.h.rig.guard)
        not_admitted(rig.h.rig.guard)
        text = await rig.text("n3ds_get", path="sdmc:/luma/readme.txt", route="ftp")
        assert "REFUSED" in text and fake.verbs == [], text


async def test_t17_a_call_that_went_on_without_the_guard_never_reaches_the_debugger(rigs):
    async def needs_debugger(session, route: str = "auto"):
        await session.require_gdb()
        raise AssertionError("reached the debugger")

    with ModelFtpd(dict(FILES)) as fake:
        rig = rigs(fake.port, extra=[ToolSpec("n3ds_t_debug", needs_debugger, Kind.CONSOLE, "test", guard_free=lambda args: True)])
        unreachable(rig.h.rig.guard)
        text = await rig.text("n3ds_t_debug")
        assert "never uses the debugger" in text, text


async def test_t17_the_guard_unreachable_text_names_the_ftp_reads(rigs):
    with ModelFtpd(dict(FILES)) as fake:
        rig = rigs(fake.port)
        unreachable(rig.h.rig.guard)
        assert 'route="ftp"' in await rig.text("n3ds_get", path="sdmc:/luma/readme.txt")
