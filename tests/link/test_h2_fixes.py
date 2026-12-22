"""H2 fixes (mcp-275): `n3ds_get` reads a range, the grant tools say their route, and the fake console can lose exactly the END
reply of a staged update. Everything here runs against the C fake console, with the detection read from its real HELLO."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from tests.link.waitclock import WaitClock
from tests.fakes.screens import make_screen_rig
from tests.link._shared import KEY
from tests.link.test_routing import SCALE, anyio_backend  # noqa: F401 - fixture
from threeds_mcp.files.grants import GrantLog, build_grant_tools
from threeds_mcp.files.policy import Policy
from threeds_mcp.files.tools import LinkFiles, build_file_tools, build_link_file_tools
from threeds_mcp.link import client as link
from threeds_mcp.link.detect import detect
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio
MIB = 1024 * 1024
BIG = "sdmc:/3ds-mcp/h2/big.bin"


class Rig:
    """The file and grant tools through the gate, routed by the fake console's real HELLO."""

    def __init__(self, fake, directory, tmp_path):
        self.port = fake.port
        table = RouteTable(lambda: detect("127.0.0.1", fake.port, KEY, clock=WaitClock(SCALE), io_timeout=10.0), lambda: 0.0)
        table.refresh()
        self.view = GrantView()
        target = link.LinkTarget("127.0.0.1", KEY, fake.port)
        self.runner = LinkRunner(table, self.view, link_target=lambda: target,
                                 link_factory=lambda t: link.Link(t, clock=link.Clock(1.0), io_timeout=10.0))  # real time: the 4 MiB reads need it
        self.link_files = LinkFiles(self.runner, Policy(lambda: [], lambda: [], lambda: []))
        stub = SimpleNamespace(run=SimpleNamespace(current=lambda: None, record=lambda event: None))
        specs = [*build_file_tools(stub, SimpleNamespace(cap_bytes=1000), put_sources=lambda: [str(tmp_path)], link_files=self.link_files),  # type: ignore[arg-type]
                 *build_link_file_tools(self.link_files, stub), *build_grant_tools(self.runner, self.view, GrantLog(lambda: tmp_path))]
        self.rig = make_screen_rig(directory, extra_specs=specs)

    def put(self, path: str, data: bytes) -> None:
        with link.Link(link.LinkTarget("127.0.0.1", KEY, self.port), clock=WaitClock(SCALE), io_timeout=10.0) as lk:
            ops = FsOps(lk)
            assert ops.mkdir("/3ds-mcp").kind in (link.ResultKind.OK, link.ResultKind.FAILED)
            assert ops.mkdir("/3ds-mcp/h2").kind in (link.ResultKind.OK, link.ResultKind.FAILED)
            done = ops.write(path.removeprefix("sdmc:"), data)
            assert done.kind is link.ResultKind.OK, done

    async def call(self, tool, **kw):
        """(head line, data dict) of the tool's reply: the head starts with the class (OK, REFUSED ...) and the reason."""
        text = await self.rig.text(tool, **kw)
        head, _, body = text.partition("\n")
        return head, (json.loads(body) if body else {})

    async def text(self, tool, **kw):
        return await self.rig.text(tool, **kw)


@pytest.fixture
def rig(fake, isolated_env, tmp_path):
    return Rig(fake(), isolated_env, tmp_path)


# ---- F2: n3ds_get reads a range -------------------------------------------------------------------------------------------
async def test_two_4mib_ranges_of_an_8mb_file_hash_to_the_whole_file(rig):
    data = bytes((i * 7 + (i >> 9)) & 0xFF for i in range(8 * MIB))
    rig.put(BIG, data)
    parts = []
    for offset in (0, 4 * MIB):
        head, got = await rig.call("n3ds_get", path=BIG, offset=offset, length=4 * MIB)
        part = data[offset:offset + 4 * MIB]
        assert head.startswith("OK") and got["route"] == "link" and got["offset"] == offset and got["length"] == 4 * MIB
        assert got["file_size"] == 8 * MIB and got["sha256"] == hashlib.sha256(part).hexdigest() and got["sha256"] in head
        parts.append(part)
    assert hashlib.sha256(b"".join(parts)).hexdigest() == hashlib.sha256(data).hexdigest()


async def test_a_short_range_in_the_middle_is_exact(rig):
    data = bytes(range(256)) * 100
    rig.put("sdmc:/3ds-mcp/h2/small.bin", data)
    head, got = await rig.call("n3ds_get", path="sdmc:/3ds-mcp/h2/small.bin", offset=1000, length=300)
    assert head.startswith("OK") and got["sha256"] == hashlib.sha256(data[1000:1300]).hexdigest() and got["file_size"] == len(data)


@pytest.mark.parametrize("kw", [{"offset": 0}, {"length": 10}, {"offset": -1, "length": 10}, {"offset": 0, "length": 0},
                                {"offset": 0, "length": -5}, {"offset": 0, "length": 4 * MIB + 1}])
async def test_a_bad_range_is_refused_before_anything_is_sent(rig, kw):
    head, _ = await rig.call("n3ds_get", path=BIG, **kw)
    assert head.startswith("REFUSED bad_argument"), head


async def test_a_range_past_the_end_is_refused(rig):
    rig.put("sdmc:/3ds-mcp/h2/small.bin", b"x" * 1000)
    head, _ = await rig.call("n3ds_get", path="sdmc:/3ds-mcp/h2/small.bin", offset=900, length=101)
    assert head.startswith("REFUSED bad_argument") and "1000 bytes" in head, head
    head, _ = await rig.call("n3ds_get", path="sdmc:/3ds-mcp/h2/small.bin", offset=900, length=100)
    assert head.startswith("OK"), head


async def test_the_stock_road_refuses_a_range_with_a_clear_reason(isolated_env):
    from tests.test_files_tools import LOG, Setup  # noqa: PLC0415

    s = Setup()
    try:
        text = await s.h.text("n3ds_get", path=LOG, offset=0, length=4)
        assert text.startswith("REFUSED bad_argument") and "needs the Rosalina link" in text, text
        assert s.stub.log == []
    finally:
        s.stub.close()


# ---- F4: the grant tools say their route ----------------------------------------------------------------------------------
async def test_the_grant_tools_carry_the_route_on_the_real_hello(rig):
    head, got = await rig.call("n3ds_grant_folder", folders=["/h2stuff"], user_words="yes, let it write to h2stuff")
    assert head.startswith("OK") and got["route"] == "link" and "/h2stuff" in got["folders"], (head, got)
    head, got = await rig.call("n3ds_grants")
    assert head.startswith("OK") and got["route"] == "link"
    head, got = await rig.call("n3ds_grant_revoke", folder="/h2stuff", user_words="yes, take h2stuff back")
    assert head.startswith("OK") and got["route"] == "link" and got["folders"] == [], (head, got)
    head, got = await rig.call("n3ds_grant_folder", folders=["/luma"], user_words="try luma")
    assert head.startswith("REFUSED grant_never")  # refused before anything is sent: no route to report


# ---- F1: the fake loses exactly the END reply of a staged update ----------------------------------------------------------
def _update(fake_port, build_dir):
    import io  # noqa: PLC0415

    from threeds_mcp.rosalina.update import run_update  # noqa: PLC0415

    out, err = io.StringIO(), io.StringIO()
    code = run_update(out, err, target=link.LinkTarget("127.0.0.1", KEY, fake_port), build_dir=build_dir,
                      link_factory=lambda t: link.Link(t, clock=WaitClock(200.0), io_timeout=5.0))
    return code, out.getvalue(), err.getvalue()


def _module_build(tmp_path):
    from tests.rosalina.test_cxi import make_file  # noqa: PLC0415
    from tests.rosalina.test_install import write_build  # noqa: PLC0415

    return write_build(tmp_path / "b", make_file(), build_number=432)


@pytest.fixture
def pinned(tmp_path, monkeypatch):
    from tests.rosalina.test_cxi import CAP  # noqa: PLC0415
    from threeds_mcp.rosalina import install  # noqa: PLC0415

    pins = tmp_path / "pins.env"
    pins.write_text(f"LUMA_TAG=v13.4\nSIZE_CAP={CAP}\n", encoding="utf-8")
    monkeypatch.setattr(install, "PINS_FILE", pins)


def test_the_fake_stages_an_update_when_nothing_is_dropped(fake, tmp_path, pinned, isolated_env):
    code, out, err = _update(fake().port, _module_build(tmp_path))
    assert code == 0 and "staged:" in out, (out, err)


def test_a_lost_end_reply_is_settled_ok_by_proof_while_the_console_can_vouch(fake, tmp_path, pinned, isolated_env):
    from threeds_mcp.config import state_dir  # noqa: PLC0415
    from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE  # noqa: PLC0415

    code, out, err = _update(fake("--drop-update-end").port, _module_build(tmp_path))
    assert code == 0 and "staged:" in out, (out, err)  # the journal's done ok proves the stage ran: no latch
    assert not (state_dir() / PENDING_LATCH_FILE).exists()


def test_a_lost_end_reply_of_a_staged_update_is_unknown_and_latched(fake, tmp_path, pinned, isolated_env):
    from threeds_mcp.config import state_dir  # noqa: PLC0415
    from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE  # noqa: PLC0415

    code, out, err = _update(fake("--drop-update-end-gone").port, _module_build(tmp_path))
    assert code == 1 and "UNKNOWN" in err and "staged:" not in out, (out, err)
    assert (state_dir() / PENDING_LATCH_FILE).exists()
