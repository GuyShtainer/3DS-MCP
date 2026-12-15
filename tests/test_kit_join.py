"""KIT-JOIN1 (mcp-318): the K4b wiring. The fence the route opens is the client's own, one run of route + real ``GdbClient`` + real
``LaunchArming`` + ``FakeRspStub``, a caught host killed in its own run and refused in another, and the hb put seam's walls.

Host title ids come from ``tools/r14_fake_ids.txt`` only.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from tests.catch_support import catch_client
from tests.fakes.manifests import TESTAPP, FakeManifests
from tests.test_hbldr_route import HOST, HOST_ID, Run
from threeds_mcp.files.treejob import TreeJobs
from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.gdb.hostfence import HostFence
from threeds_mcp.install.hbldr_route import HbldrRoute
from threeds_mcp.install.hbput import LinkHbFiles, raise_for
from threeds_mcp.server.facade import Manifest, ProcessInfo
from threeds_mcp.server.results import Failed, Reason, Refused, ResultClass, Unknown, failed, ok, refused
from threeds_mcp.server.results import ToolResult
from threeds_mcp.server.wiring import _hbldr_route, _run_id_of, _wire_host_fence

pytestmark = pytest.mark.anyio
DATA = b"3dsx-bytes"
SHA = hashlib.sha256(DATA).hexdigest()
SD = f"/3ds-mcp/kit/hb/{SHA}.3dsx"
FLAGS = ("gdb_attach", "gdb_kill")


class FakeKit:
    """The kit client's one call the route makes: it records the target."""

    def __init__(self) -> None:
        self.targets: list[tuple[str, str]] = []

    async def hbldr_target(self, session, path, argv=""):  # noqa: ANN001, ANN201
        self.targets.append((path, argv))


class FakePut:
    def __init__(self) -> None:
        self.puts: list[tuple[str, int]] = []

    async def put(self, session, path, data):  # noqa: ANN001, ANN201
        self.puts.append((path, len(data)))


def wiring_stub():  # noqa: ANN201
    return SimpleNamespace(jobs=TreeJobs(), job_latched=lambda: None, job_latch=lambda reason: None)


def build(client, manifests, run, kit, arming=None):  # noqa: ANN001, ANN201
    return _hbldr_route(kit, client, manifests, arming, run, SimpleNamespace(runner=None), wiring_stub())


# ---- the wiring: one fence, one kit client ----------------------------------------------------------------------------------
async def test_the_route_opens_the_clients_own_fence_and_the_kit_client(tmp_path):
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        client, kit, run = rig.g.client, FakeKit(), Run()
        fence = _wire_host_fence(client, run)
        route = build(client, FakeManifests(TESTAPP, HOST), run, kit)
        assert client.host_fence is fence and route.fence is client.host_fence and route.kit is kit
        assert route.processes == client.processes
        assert isinstance(route, HbldrRoute) and isinstance(route.files, LinkHbFiles)


async def test_no_kit_client_leaves_the_route_unbuilt(tmp_path):
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        assert build(rig.g.client, FakeManifests(TESTAPP, HOST), Run(), None) is None


async def test_the_host_is_exactly_one_accepted_host_manifest(tmp_path):
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        second = Manifest(name="host2", title_id="0004000000123500", process_name="hbhost2", kind=HOST.kind)
        for manifests, expect in ((FakeManifests(TESTAPP), None), (FakeManifests(TESTAPP, HOST), HOST), (FakeManifests(TESTAPP, HOST, second), None)):
            assert build(rig.g.client, manifests, Run(), FakeKit()).host() is expect


async def test_the_run_id_is_the_open_runs_folder_name_and_none_without_a_run():
    info = SimpleNamespace(folder="/x/runs/20261210-030000-label")
    state = {"info": info}
    run_id = _run_id_of(SimpleNamespace(current=lambda: state["info"]))
    assert run_id() == "20261210-030000-label"
    state["info"] = None
    assert run_id() is None and _run_id_of(None)() is None


# ---- one run: route, real client, real arming, the stub -------------------------------------------------------------------------
async def test_the_route_starts_the_host_caught_through_the_real_client_and_a_kill_is_run_scoped(tmp_path):
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        g, run, kit, files = rig.g, Run("run-1"), FakeKit(), FakePut()
        g.client._manifests = FakeManifests(TESTAPP, HOST)  # noqa: SLF001 - the rig's registry
        g.stub.app_name = "hbhost"
        _wire_host_fence(g.client, run)
        route = build(g.client, g.client._manifests, run, kit, LaunchArming(g.client, None))  # noqa: SLF001
        route.files = files  # the put seam is its own test; here the bytes go nowhere
        result = await route.run(SimpleNamespace(), DATA, [], "demo.3dsx")
        assert result.cls is ResultClass.OK, result.render()
        assert files.puts == [(SD, len(DATA))] and kit.targets == [(SD, SD)]
        assert g.stub.sent("vRun") and g.client.catch_session is not None  # the host was started, caught, by the client itself
        assert any(p.name == "hbhost" for p in g.stub.processes)
        run.ident = "run-2"  # another run: the host is not its to kill
        with pytest.raises(Refused, match="only in the run that started it"):
            await g.client.kill("hbhost")
        run.ident = "run-1"  # M1: the run that caught it ends it
        assert await g.client.kill("hbhost")
        assert not any(p.name == "hbhost" for p in g.stub.processes)


async def test_a_second_start_in_the_same_run_needs_a_new_target(tmp_path):
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        g, run = rig.g, Run("run-1")
        g.client._manifests = FakeManifests(TESTAPP, HOST)  # noqa: SLF001
        g.stub.app_name = "hbhost"
        fence = _wire_host_fence(g.client, run)
        route = build(g.client, g.client._manifests, run, FakeKit(), LaunchArming(g.client, None))  # noqa: SLF001
        route.files = FakePut()
        assert (await route.run(SimpleNamespace(), DATA, [], "d.3dsx")).cls is ResultClass.OK
        with pytest.raises(Refused, match="target in this run"):
            fence.take_start("hbhost")  # the permit was spent by the one vRun


# ---- the put seam ---------------------------------------------------------------------------------------------------------------
class NoRunner:
    def __init__(self) -> None:
        self.decided = 0

    async def decide(self, *_a, **_k):  # noqa: ANN201
        self.decided += 1
        raise AssertionError("a refused path must send nothing, not even ask for the road")


@pytest.mark.parametrize("path", ["/3ds/x.3dsx", "/3ds-mcp/kit/hb/x.3dsx", f"/3ds-mcp/kit/hb/../{SHA}.3dsx", f"/3ds-mcp/kit/inbox/{SHA}.3dsx",
                                  f"/3ds-mcp/kit/hb/{SHA}.elf", f"sdmc:/3ds-mcp/kit/hb/{SHA}.3dsx", f"/3ds-mcp/kit/hb/{SHA.upper()}.3dsx"])
async def test_the_put_seam_writes_only_the_hb_folder_and_sends_nothing_otherwise(path):
    runner = NoRunner()
    files = LinkHbFiles(SimpleNamespace(runner=runner), TreeJobs(), stage_dir=lambda: None)  # type: ignore[arg-type]
    with pytest.raises(Refused) as caught:
        await files.put(SimpleNamespace(), path, DATA)
    assert caught.value.reason is Reason.PATH_POLICY and runner.decided == 0


async def test_an_empty_file_is_never_put():
    files = LinkHbFiles(SimpleNamespace(runner=NoRunner()), TreeJobs(), stage_dir=lambda: None)  # type: ignore[arg-type]
    with pytest.raises(Refused) as caught:
        await files.put(SimpleNamespace(), SD, b"")
    assert caught.value.reason is Reason.BAD_ARGUMENT


def test_a_result_class_ends_as_its_exception():
    raise_for(ok("fine"))
    with pytest.raises(Refused):
        raise_for(refused(Reason.PATH_POLICY, "no"))
    with pytest.raises(Failed):
        raise_for(failed(Reason.LINK_ERROR, "no"))
    with pytest.raises(Unknown):
        raise_for(ToolResult(ResultClass.UNKNOWN, Reason.LINK_UNSETTLED, "unsettled"))
