"""FTP-F3 part b: ``n3ds_put`` over FTP through the real gate (FTP-PLAN section 6: T11 wiring rows, T12, T14, T15 and its second input,
T18, the size limit). The put itself is proven in ``tests/files/test_ftp_put.py`` on the model; here only the wiring is: the road, the
fence order, the marks and the latch. The FTP road is the loopback model of ftpd; the stock road is the fake debugger. Loopback only."""

from __future__ import annotations

import dataclasses
import hashlib
import random
import time

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.files import FakeVFileStub, build_sdfiles, open_run
from tests.fakes.ftpd_model import ModelFtpd
from tests.link.test_ftp_exists import free_port, stock_det
from tests.link.test_routing import SCALE, anyio_backend  # noqa: F401 - fixture
from tests.link.waitclock import WaitClock
from tests.server_helpers import CALIBRATED, Harness
from threeds_mcp.config import state_dir
from threeds_mcp.files import ftpput
from threeds_mcp.files.ftpfence import GRANT_FIX, SAVE_FIX
from threeds_mcp.files.policy import Policy
from threeds_mcp.files.tools import LinkFiles, build_file_tools, build_link_file_tools
from threeds_mcp.link import client as link
from threeds_mcp.server.app import assemble
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.ftprun import NO_LOGIN_NOTICE, FtpRunner
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import FtpLook, RouteTable

pytestmark = pytest.mark.anyio
LOG = "sdmc:/3ds-mcp/testapp/boot.txt"
NEW = random.Random(21).randbytes(300 * 1024)
OLDB = random.Random(22).randbytes(70 * 1024)
X = "/3ds/app.3dsx"
OLD = X + ftpput.OLD_SUFFIX
APP = Manifest(
    name="app", title_id="0004000000AABBCC", process_name="APP",
    saves=("sdmc:/3ds/app/save.dat",), logs=("sdmc:/3ds/app/log/",), optional_saves=("sdmc:/3ds/app/opt.bin",), backup=("sdmc:/3ds/app/bak/",),
)


class Rig:
    """The file tools through the gate: stock road (fake debugger), FTP road (the model), no link."""

    def __init__(self, ftp_port: int, source_dir, *, consoles: int = 1, clock=time.monotonic, put_budget_s: float | None = None) -> None:
        where = state_dir()
        self.stub = FakeVFileStub({LOG: b"build-id: X\n"})
        self.rig = make_rig(loaded(where, CALIBRATED))
        open_run(self.rig, where / "runs" / "r1")
        sd = build_sdfiles(self.rig, self.stub)
        self.table = RouteTable(lambda: stock_det(), lambda: 0.0)
        self.runner = LinkRunner(self.table, GrantView(), link_target=lambda: None,
                                 link_factory=lambda t: link.Link(t, clock=WaitClock(SCALE), io_timeout=10.0))
        self.link_files = LinkFiles(self.runner, Policy(lambda: [APP], lambda: [], lambda: []))
        self.look = FtpLook(time.monotonic)
        self.ftp = FtpRunner("127.0.0.1", ftp_port, self.look, self.table, login=None, consoles=lambda: consoles, clock=clock)
        specs = build_file_tools(self.rig.console, sd, link_files=self.link_files, ftp=self.ftp, put_sources=lambda: [str(source_dir)])
        specs += build_link_file_tools(self.link_files, self.rig.console, ftp=self.ftp)  # mkdir, rename and hash (FTP-F4)
        if put_budget_s is not None:
            specs = [dataclasses.replace(s, budget=ToolBudget.of(put_budget_s)) if s.name == "n3ds_put" else s for s in specs]
        registry, gate = assemble(self.rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=specs, directory=where)
        self.h = Harness(self.rig, registry, gate, registry.build_mcp())
        self.source = source_dir / "src.bin"

    async def put(self, data: bytes = NEW, path: str = X, **kw) -> str:
        self.source.write_bytes(data)
        return await self.h.text("n3ds_put", local=str(self.source), path=path, **kw)


@pytest.fixture
def rigs(tmp_path):
    made: list[Rig] = []

    def build(port: int, **kw) -> Rig:
        made.append(Rig(port, tmp_path, **kw))
        return made[-1]

    yield build
    for item in made:
        item.stub.close()


def at(name: str):
    return lambda arg: arg.endswith(name) and (name != X or not arg.endswith(OLD))


# ---- T12 ------------------------------------------------------------------------------------------------------------------------------
async def test_t12_a_new_file_and_a_replace_are_ok_on_the_ftp_road_with_the_notice_once(rigs):
    with ModelFtpd({}, {"/3ds"}) as card:
        r = rigs(card.port)
        first = await r.put(path="/3ds/new.3dsx")
        assert first.startswith("OK") and '"route": "ftp"' in first and '"replaced": false' in first, first
        assert NO_LOGIN_NOTICE in first and hashlib.sha256(NEW).hexdigest() in first
        assert card.files == {"/3ds/new.3dsx": NEW}
        card.files[X] = OLDB
        second = await r.put()
        assert second.startswith("OK") and '"replaced": true' in second and NO_LOGIN_NOTICE not in second, second
        assert card.files == {"/3ds/new.3dsx": NEW, X: NEW}  # only the new bytes: no Temp, no Old
        assert r.rig.run.records("put")[-1]["route"] == "ftp" and r.rig.run.records("put")[-1]["sha256"] == hashlib.sha256(NEW).hexdigest()
        assert r.stub.log == []  # the stock fake saw nothing, and no debugger was needed
        assert (await r.put(data=b"again")).startswith("OK")  # nothing was left pending or latched


# ---- T14 ------------------------------------------------------------------------------------------------------------------------------
async def test_t14_a_cut_in_step_5_is_failed_with_no_latch_and_the_next_change_goes_through(rigs):
    cut = ("RNTO", "before", lambda a: a.endswith(X) and not a.endswith(OLD))
    with ModelFtpd({X: OLDB}, cut_at=cut) as card:
        r = rigs(card.port)
        text = await r.put()
        assert text.startswith("FAILED") and "old file is back" in text and '"route": "ftp"' in text, text
        assert card.files == {X: OLDB}
        again = await r.put()
        assert again.startswith("OK"), again
        assert card.files == {X: NEW}


# ---- T15 ------------------------------------------------------------------------------------------------------------------------------
async def test_t15_a_cut_with_no_reconnect_is_unknown_latched_and_every_road_refuses_the_next_put(rigs):
    with ModelFtpd({X: OLDB}, cut_at=("RNTO", "after", at(OLD)), refuse_reconnect=True) as card:
        r = rigs(card.port)
        text = await r.put()
        assert "UNKNOWN ftp_unsettled" in text and '"route": "ftp"' in text, text
        assert X in text and ".mcp-ftp-" in text and OLD in text
        for road in ("auto", "ftp", "stock"):
            nxt = await r.put(route=road)
            assert "REFUSED latch_set" in nxt, (road, nxt)
        assert r.stub.log == []  # not one of them reached the stock debugger
        # the brief said the stock path stays usable for reads; the gate refuses every console tool under the latch, a stock read too
        read = await r.h.text("n3ds_get", path=LOG, route="stock")
        assert "REFUSED latch_set" in read and r.stub.log == [], read


async def test_t15_a_budget_that_runs_out_inside_step_5_ends_unknown_and_never_failed_deadline(rigs, monkeypatch):
    """The call has 5 s and the model holds step 5's RNTO for 7 s: the connection's limit (the gate's time left minus 1 s) ends the
    worker with the rename unproven, and the finding out cannot start in what is left. UNKNOWN, latched."""
    monkeypatch.setattr(ftpput, "SWAP_MIN_LEFT_S", 1.0)  # step 3b wants 12 s; this test's whole call has 5
    held = {"done": False}

    def stall(verb: str, arg: str) -> None:
        if verb == "RNTO" and arg.endswith(X) and not arg.endswith(OLD) and not held["done"]:
            held["done"] = True
            time.sleep(7.0)

    with ModelFtpd({X: OLDB}, on_command=stall) as card:
        r = rigs(card.port, put_budget_s=5.0)
        text = await r.put()
        assert "UNKNOWN ftp_unsettled" in text and "FAILED" not in text and not text.startswith("OK"), text
        nxt = await r.put(route="stock")
        assert "REFUSED latch_set" in nxt, nxt


async def test_t15_a_worker_that_ends_without_a_verdict_while_step_5s_mark_is_set_is_unknown_through_the_pending_mark(rigs, monkeypatch):
    """The gate's own exits (an exception, or its deadline) read the effect mark: with step 5's mark set they end UNKNOWN with the latch
    (``_pending_unknown``); without it this would be FAILED ``internal``. The gate's deadline itself cannot cut the shielded worker
    thread, so the exit that is reachable is the worker raising: it is the one tested (the mutation of step 5's mark turns it red)."""
    from threeds_mcp.files.ftpconn import FtpConn  # noqa: PLC0415

    real = FtpConn.rename_raw

    def boom(self, source: str, target: str):
        if target == X and source.startswith(X + ftpput.TEMP_MARK) and not source.endswith(ftpput.OLD_SUFFIX):
            raise RuntimeError("worker died inside step 5")
        return real(self, source, target)

    monkeypatch.setattr(FtpConn, "rename_raw", boom)
    with ModelFtpd({X: OLDB}) as card:
        r = rigs(card.port)
        text = await r.put()
        assert "UNKNOWN ftp_unsettled" in text and "FAILED" not in text, text
        assert f"may have been renamed to {X} over FTP" in text, text  # step 5's own mark, not step 4's (which names the Old copy)
        nxt = await r.put(route="stock")
        assert "REFUSED latch_set" in nxt, nxt


# ---- T18 ------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/3ds/app/save.dat", "/3ds/app/opt.bin", "/3ds/app/bak/one.bin", "/3ds/other/x.sav", "/3ds/other/X.SAV"])
async def test_t18_a_save_is_refused_with_no_path_command(rigs, path):
    with ModelFtpd({}, {"/3ds"}) as card:
        r = rigs(card.port)
        text = await r.put(path=path)
        assert text.startswith("REFUSED path_policy") and SAVE_FIX in text, text
        assert card.path_commands() == []  # auto looks for ftpd first: a connection is made, no command names a path
        assert (await r.put(path="/3ds/ok.3dsx")).startswith("OK")  # a refusal latches nothing


async def test_t18_with_two_consoles_a_put_is_not_proven_and_a_read_is_ok_with_the_note(rigs):
    with ModelFtpd({X: OLDB, "/3ds/app/log/a.txt": b"abc"}) as card:
        r = rigs(card.port, consoles=2)
        text = await r.put()
        assert text.startswith("REFUSED ftp_not_proven") and '"route": "ftp"' in text, text
        assert card.path_commands() == [] and card.files[X] == OLDB
        read = await r.h.text("n3ds_exists", path="/3ds/app/log/a.txt")
        assert read.startswith("OK") and '"exists": true' in read and '"notice"' in read and "cannot prove which console" in read, read


# ---- T11: one wiring row per fence -----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path,word", [("/luma/mcp/x.bin", "folder"), ("/3ds-mcp/kit/req-1.txt", "kit"), ("/roms/game.3dsx", GRANT_FIX)])
async def test_t11_each_fence_is_wired_before_any_command(rigs, path, word):
    with ModelFtpd({}, {"/3ds"}) as card:
        r = rigs(card.port)
        text = await r.put(path=path)
        assert text.startswith("REFUSED path_policy") and word in text, text
        assert "n3ds_grant_folder" not in text
        assert card.path_commands() == []  # auto looks for ftpd first: a connection is made, no command names a path


# ---- size and the local file ----------------------------------------------------------------------------------------------------------
async def test_four_mib_plus_one_byte_is_refused_with_size_and_limit_and_no_path_command(rigs):
    with ModelFtpd({}, {"/3ds"}) as card:
        r = rigs(card.port)
        text = await r.put(data=b"x" * (ftpput.FTP_PUT_CAP_BYTES + 1))
        assert text.startswith("REFUSED") and str(ftpput.FTP_PUT_CAP_BYTES + 1) in text and str(ftpput.FTP_PUT_CAP_BYTES) in text, text
        assert "ftpd" not in text.replace("over FTP", "")  # an FTP put points nowhere else for bulk files
        assert card.path_commands() == []
        assert (await r.put(data=b"x" * ftpput.FTP_PUT_CAP_BYTES)).startswith("OK")  # exactly 4 MiB goes through


async def test_a_missing_local_file_is_refused_before_any_path_command(rigs, tmp_path):
    with ModelFtpd({X: OLDB}) as card:
        r = rigs(card.port)
        text = await r.h.text("n3ds_put", local=str(tmp_path / "nope.bin"), path=X)
        assert text.startswith("REFUSED"), text
        assert card.path_commands() == [] and card.files == {X: OLDB}


async def test_route_ftp_with_nothing_on_the_port_is_refused_and_never_falls_back_to_stock(rigs):
    r = rigs(free_port())
    text = await r.put(route="ftp")
    assert text.startswith("REFUSED ftp_unreachable") and r.stub.log == [], text


async def test_auto_with_nothing_on_the_port_falls_back_to_stock_with_its_road_named(rigs, tmp_path):
    r = rigs(free_port())
    text = await r.put(data=b"hello", path="sdmc:/3ds-mcp/up.txt")
    assert '"route": "stock"' in text, text
