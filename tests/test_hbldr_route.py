"""KIT-PLAN 2.K4b: the ``.3dsx`` started by ``hb:ldr``, caught (mcp-318). The host manifest kind, the run-scoped fence, the route.

Host title ids come from ``tools/r14_fake_ids.txt`` only.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from threeds_mcp.manifests.schema import HOST_KIND, ManifestError, parse_manifest, to_facade
from threeds_mcp.server.facade import Manifest

pytestmark = [pytest.mark.anyio, pytest.mark.application_rules]  # the host is an application: the real application rules stay on

HOST_ID = "0004000000123400"
HOST_TOML = f'kind = "{HOST_KIND}"\ntitle_id = "{HOST_ID}"\nprocess_name = "hbhost"\n'
APP_TOML = f'title_id = "{HOST_ID}"\nprocess_name = "hbhost"\n'


# ---- the manifest kind --------------------------------------------------------------------------------------------------
def test_a_host_manifest_parses_with_no_elf_and_no_regions():
    model = parse_manifest("host", HOST_TOML)
    assert model.kind == HOST_KIND and not model.symbols and not model.saves
    facade = Manifest(**to_facade(model))
    assert facade.kind == HOST_KIND and facade.regions == ()


@pytest.mark.parametrize("extra", ['saves = ["sdmc:/3ds-mcp/x/a.sav"]\nsave_copy_kib = 1\n', 'writable = ["sdmc:/3ds-mcp/x/"]\n',
                                   'symbols = ["g_build_id"]\n', 'kill_safe = true\n', 'repo = "r"\n'])
def test_a_host_manifest_with_an_app_key_is_refused(extra):
    with pytest.raises(ManifestError, match="no ELF and no regions"):
        parse_manifest("host", HOST_TOML + extra)


def test_an_unknown_kind_is_refused():
    with pytest.raises(ManifestError, match="kind must be"):
        parse_manifest("host", HOST_TOML.replace(HOST_KIND, "other"))


def test_the_kind_is_widening_so_a_plain_app_keeps_its_digest():
    plain, host = parse_manifest("a", APP_TOML), parse_manifest("a", HOST_TOML)
    assert "kind" not in plain.widening and host.widening["kind"] == HOST_KIND
    assert plain.widening_digest != host.widening_digest


# ---- the fence (gdb/client.py launch and kill, gdb/hostfence.py) -----------------------------------------------------------
from tests.catch_support import catch_client  # noqa: E402
from tests.fakes.gdb import gdb_calibration, gdb_rig  # noqa: E402
from tests.fakes.manifests import FakeManifests, TESTAPP  # noqa: E402
from threeds_mcp.config import state_dir  # noqa: E402
from threeds_mcp.gdb import hostfence  # noqa: E402
from threeds_mcp.gdb.arming import LaunchArming  # noqa: E402
from threeds_mcp.gdb.hostfence import HostFence  # noqa: E402
from threeds_mcp.server.results import Reason, Refused  # noqa: E402

HOST = Manifest(name="host", title_id=HOST_ID, process_name="hbhost", kind=HOST_KIND)
FLAGS = ("gdb_attach", "gdb_kill")  # no gdb_launch_vrun: the host's door is the fence, not the retired flag


class Run:
    """The open run's id, the way the wiring gives it to the fence."""

    def __init__(self, ident: str | None = "run-1") -> None:
        self.ident = ident

    def __call__(self) -> str | None:
        return self.ident


async def host_rig(g, run: Run) -> HostFence:
    g.client._manifests = FakeManifests(TESTAPP, HOST)  # noqa: SLF001 - the rig's registry
    g.stub.app_name = "hbhost"
    g.client.host_fence = fence = HostFence(run)
    return fence


async def test_the_constants_agree_with_the_schema_and_the_put_cap():
    from threeds_mcp.files.tools import LINK_PUT_CAP_BYTES
    from threeds_mcp.install.hbldr_route import TRANSFER_CAP_BYTES

    assert hostfence.HOST_KIND == HOST_KIND and TRANSFER_CAP_BYTES == LINK_PUT_CAP_BYTES


async def test_a_vrun_of_the_host_without_a_target_in_this_run_is_refused_and_sends_nothing():
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS)) as g:
        await host_rig(g, Run())
        with pytest.raises(Refused, match="target in this run"):
            await g.client.launch("hbhost")
        assert g.stub.sent("vRun") == [] and g.stub.sent("vAttach") == []  # nothing reached the stub
        assert not any(p.name == "hbhost" for p in g.stub.processes)


async def test_a_vrun_of_the_host_after_a_target_set_in_this_run_starts_it_once_only():
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS)) as g:
        fence = await host_rig(g, Run())
        fence.allow_start("hbhost")
        proc = await g.client.launch("hbhost")
        assert proc.name == "hbhost"
        assert await g.client.kill("hbhost")  # the run that started it may kill it
        with pytest.raises(Refused, match="target in this run"):  # one vRun per target set
            await g.client.launch("hbhost")


async def test_a_target_set_by_another_run_allows_no_vrun():
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS)) as g:
        run = Run("run-1")
        fence = await host_rig(g, run)
        fence.allow_start("hbhost")
        run.ident = "run-2"
        with pytest.raises(Refused, match="target in this run"):
            await g.client.launch("hbhost")


async def test_n3ds_kill_of_the_host_is_allowed_in_the_run_and_refused_after_it():
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS)) as g:
        run = Run("run-1")
        fence = await host_rig(g, run)
        fence.allow_start("hbhost")
        await g.client.launch("hbhost")
        run.ident = None  # the run ended
        with pytest.raises(Refused, match="only in the run that started it"):
            await g.client.kill("hbhost")
        run.ident = "run-2"  # a new run owns nothing of the old one
        with pytest.raises(Refused, match="only in the run that started it"):
            await g.client.kill("hbhost")
        assert any(p.name == "hbhost" for p in g.stub.processes)
        run.ident = "run-1"
        assert await g.client.kill("hbhost")


async def test_an_application_manifest_is_still_never_vrun_or_killed():
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS)) as g:
        app = Manifest(name="app", title_id=HOST_ID, process_name="someapp")
        g.client._manifests = FakeManifests(TESTAPP, app)  # noqa: SLF001
        with pytest.raises(Refused) as caught:
            await g.client.kill("someapp")
        assert caught.value.reason is Reason.FLAG_OFF
        with pytest.raises(Refused) as launched:
            await g.client.launch("someapp")
        assert g.stub.sent("vRun") == [] and g.stub.sent("vKill") == [] and launched.value.reason is not None


# ---- M1: the caught host is killed and its catch ended in its run, and only there ------------------------------------------
async def caught_host(g, run: Run):
    fence = await host_rig(g, run)
    fence.allow_start("hbhost")
    await g.client.launch("hbhost", catch=True)
    assert g.client.catch_session is not None and g.client.catch_session.host
    return fence


async def test_a_caught_host_is_killed_in_its_run_and_refused_in_another(tmp_path):
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        g = rig.g
        run = Run("run-1")
        await caught_host(g, run)
        run.ident = "run-2"
        with pytest.raises(Refused, match="only in the run that started it"):
            await g.client.kill("hbhost")
        assert g.stub.sent("vKill") == [] and any(p.name == "hbhost" for p in g.stub.processes)
        run.ident = "run-1"
        assert await g.client.kill("hbhost")
        assert g.stub.sent("vKill") and not any(p.name == "hbhost" for p in g.stub.processes)


async def test_a_caught_host_catch_is_ended_with_kill_in_its_run_and_refused_in_another(tmp_path):
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        g = rig.g
        run = Run("run-1")
        await caught_host(g, run)
        run.ident = "run-2"
        with pytest.raises(Refused, match="only in the run that started it"):
            await g.client.end_catch(kill=True)
        assert g.client.catch_session is not None and g.client.catch_session.ended is None  # the catch is still live
        run.ident = "run-1"
        assert await g.client.end_catch(kill=True) in ("detached", "killed", "exited")  # not refused


async def test_a_caught_kill_of_any_other_application_is_refused_as_before():
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS)) as g:
        fence = await host_rig(g, Run())
        other = Manifest(name="app", title_id=HOST_ID, process_name="someapp")
        session = SimpleNamespace(mode="vrun", state="running")
        with pytest.raises(Refused) as caught:
            await g.client._kill_caught(session, other)  # noqa: SLF001
        assert caught.value.reason is Reason.FLAG_OFF and "closes are refused" in str(caught.value) and "close it from HOME" in str(caught.value)
        fence.release("hbhost")  # the host, with no run owning it, is refused the same way
        with pytest.raises(Refused) as unowned:
            await g.client._kill_caught(session, HOST)  # noqa: SLF001
        assert unowned.value.reason is Reason.FLAG_OFF


async def test_the_host_never_takes_the_app_launch_route():
    class Hooks:
        launch_app = close_app = object()

    class Client:
        link_launch_enabled = True

    arming = LaunchArming(Client(), Hooks())  # type: ignore[arg-type]
    assert not arming.link_route(HOST) and arming.link_route(Manifest("a", HOST_ID, "a"))


def test_a_fence_without_a_run_id_is_inert():
    fence = HostFence()
    with pytest.raises(Refused):
        fence.allow_start("hbhost")
    with pytest.raises(Refused):
        fence.take_start("hbhost")
    fence.own("hbhost")
    assert not fence.may_kill("hbhost")


# ---- the kit client's hbldr_target ----------------------------------------------------------------------------------------
from tests.test_kit_client import SESSION, make, ok_script, parse_request  # noqa: E402

SD = "/3ds-mcp/kit/hb/" + "a" * 64 + ".3dsx"


async def test_hbldr_target_sends_path_and_argv_in_the_kit_grammar(tmp_path):
    client, fake = make(tmp_path, ok_script())
    await client.hbldr_target(SESSION, SD, SD + " one two")
    (_, raw), = fake.writes
    keys = parse_request(raw)
    assert keys["op"] == "hbldr_target" and keys["path"] == SD and keys["argv"] == SD + " one two"


@pytest.mark.parametrize("path, argv", [
    ("/3ds/x.3dsx", "x"), ("/3ds-mcp/kit/hb/../x.3dsx", "x"), ("/3ds-mcp/kit/hb/a b.3dsx", "x"), ("/3ds-mcp/kit/hb/a.elf", "x"),
    ("sdmc:/3ds-mcp/kit/hb/a.3dsx", "x"), (SD, "x" * 201), (SD, "café"),
])
async def test_hbldr_target_refuses_a_bad_path_or_argv_before_any_request(tmp_path, path, argv):
    client, fake = make(tmp_path, ok_script())
    with pytest.raises(Refused) as caught:
        await client.hbldr_target(SESSION, path, argv)
    assert caught.value.reason is Reason.BAD_ARGUMENT and not fake.writes and not fake.launches


# ---- the route ------------------------------------------------------------------------------------------------------------
import hashlib  # noqa: E402

from tests.test_3dsx_run_tool import rig, untouched  # noqa: E402
from tests.test_c10_scan import Guard  # noqa: E402
from threeds_mcp.install.hbldr_route import REARM_ALLOWANCE_S, REARM_NOTE, TRANSFER_CAP_BYTES, HbldrRoute, HostRunState, extra_budget_s  # noqa: E402
from threeds_mcp.install.hbtools import run_budget  # noqa: E402
from threeds_mcp.server.linkarm import ARM_STEP_S  # noqa: E402
from threeds_mcp.server.results import Failed, ResultClass  # noqa: E402
from threeds_mcp.server.facade import ProcessInfo  # noqa: E402


class Seams:
    """Files, kit client and arming in one fake, in one ordered log; the arming spends the fence the way ``GdbClient.launch`` does."""

    def __init__(self, run: Run, *, existing=(), kit_error=None, launch_error=None, put_error=None) -> None:
        self.log: list[tuple] = []
        self.run, self.fence = run, HostFence(run)
        self.existing, self.kit_error, self.launch_error, self.put_error = list(existing), kit_error, launch_error, put_error
        self.state = HostRunState(run)
        self.route = HbldrRoute(self, self, self, self.fence, lambda: HOST, self.processes, self.state)

    async def put(self, session, path, data):
        if self.put_error:
            raise self.put_error
        self.log.append(("put", path, len(data)))

    async def processes(self):
        self.log.append(("processes",))
        return [ProcessInfo(pid, "menu") for pid in self.existing]

    async def hbldr_target(self, session, path, argv=""):
        self.log.append(("target", path, argv))
        if self.kit_error:
            raise self.kit_error

    async def launch(self, session, manifest, *, catch=False):
        if self.launch_error:
            raise self.launch_error
        self.fence.take_start("hbhost")
        self.fence.own("hbhost")
        self.log.append(("launch", manifest.name, catch))
        return ProcessInfo(77, "hbhost")


async def test_the_sequence_is_put_then_target_then_a_caught_vrun_of_the_host(tmp_path):
    seams = Seams(Run())
    spec, session, binary, _ = rig(tmp_path, hbldr=seams.route)
    result = await spec.fn(session, str(binary), ["x"], route="hbldr")
    sha = hashlib.sha256(b"3dsx-bytes").hexdigest()
    sd = f"/3ds-mcp/kit/hb/{sha}.3dsx"
    assert result.cls is ResultClass.OK and result.data["route"] == "hbldr" and result.data["sd_path"] == "sdmc:" + sd
    assert [e[0] for e in seams.log] == ["put", "processes", "target", "launch"]
    assert seams.log[0] == ("put", sd, 10) and seams.log[2] == ("target", sd, sd + " x") and seams.log[3] == ("launch", "host", True)
    assert REARM_NOTE not in result.text and seams.fence.may_kill("hbhost")


async def test_a_file_failing_the_scan_is_never_put(tmp_path):
    seams = Seams(Run())
    spec, session, binary, _ = rig(tmp_path, hbldr=seams.route, services=("am:u",), guard=Guard(yes=False))
    result = await spec.fn(session, str(binary), route="hbldr")
    assert result.cls is ResultClass.REFUSED and seams.log == []


async def test_without_the_route_wired_hbldr_is_refused_not_built_and_the_other_route_is_unchanged(tmp_path):
    spec, session, binary, _ = rig(tmp_path)
    result = await spec.fn(session, str(binary), route="hbldr")
    assert result.reason is Reason.NOT_BUILT


async def test_no_host_manifest_is_refused_before_any_put(tmp_path):
    seams = Seams(Run())
    seams.route.host = lambda: None
    spec, session, binary, _ = rig(tmp_path, hbldr=seams.route)
    result = await spec.fn(session, str(binary), route="hbldr")
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.BAD_ARGUMENT and seams.log == []


async def test_no_open_run_is_refused_before_any_put(tmp_path):
    seams = Seams(Run(None))
    spec, session, binary, _ = rig(tmp_path, hbldr=seams.route)
    result = await spec.fn(session, str(binary), route="hbldr")
    assert result.cls is ResultClass.REFUSED and seams.log == []


async def test_an_argument_with_a_space_is_refused_before_any_put(tmp_path):
    seams = Seams(Run())
    spec, session, binary, _ = rig(tmp_path, hbldr=seams.route)
    result = await spec.fn(session, str(binary), ["a b"], route="hbldr")
    assert result.reason is Reason.BAD_ARGUMENT and seams.log == []


async def test_a_refused_target_starts_nothing_and_opens_no_permit(tmp_path):
    seams = Seams(Run(), kit_error=Refused(Reason.KIT_REFUSED, "path_not_allowed"))
    spec, session, binary, _ = rig(tmp_path, hbldr=seams.route)
    result = await spec.fn(session, str(binary), route="hbldr")
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.KIT_REFUSED
    assert [e[0] for e in seams.log] == ["put", "processes", "target"]  # the put and the refused target happened; no start
    with pytest.raises(Refused):  # a vRun of the host after a refused target is still refused
        seams.fence.take_start("hbhost")


async def test_a_failed_target_is_failed_and_starts_nothing(tmp_path):
    seams = Seams(Run(), kit_error=Failed(Reason.KIT_REFUSED, "write"))
    spec, session, binary, _ = rig(tmp_path, hbldr=seams.route)
    result = await spec.fn(session, str(binary), route="hbldr")
    assert result.cls is ResultClass.FAILED and "launch" not in [e[0] for e in seams.log]


async def test_a_refused_start_gives_the_permit_back(tmp_path):
    seams = Seams(Run(), launch_error=Refused(Reason.BAD_ARGUMENT, "x is already running"))
    spec, session, binary, _ = rig(tmp_path, hbldr=seams.route)
    result = await spec.fn(session, str(binary), route="hbldr")
    assert result.cls is ResultClass.REFUSED
    with pytest.raises(Refused):
        seams.fence.take_start("hbhost")


async def test_a_failed_arm_before_the_start_gives_the_permit_back(tmp_path):
    seams = Seams(Run(), launch_error=Failed(Reason.INTERNAL, "arm step failed"))
    spec, session, binary, _ = rig(tmp_path, hbldr=seams.route)
    result = await spec.fn(session, str(binary), route="hbldr")
    assert result.cls is ResultClass.FAILED
    with pytest.raises(Refused):
        seams.fence.take_start("hbhost")


# ---- route 2: attach after a start by HOME --------------------------------------------------------------------------------
async def test_a_process_that_existed_before_the_target_set_is_refused_for_attach(tmp_path):
    seams = Seams(Run(), existing=(11, 42))
    spec, session, binary, _ = rig(tmp_path, hbldr=seams.route)
    await spec.fn(session, str(binary), route="hbldr")
    with pytest.raises(Refused) as caught:
        seams.state.check_attach(42)
    assert caught.value.reason is Reason.CATCH_ATTACH_OLD
    seams.state.check_attach(99)  # a process that appeared after the target set may be attached


async def test_another_runs_process_is_refused_for_attach(tmp_path):
    run = Run("run-1")
    seams = Seams(run)
    spec, session, binary, _ = rig(tmp_path, hbldr=seams.route)
    await spec.fn(session, str(binary), route="hbldr")
    run.ident = "run-2"  # no target was set in this run
    with pytest.raises(Refused) as caught:
        seams.state.check_attach(99)
    assert caught.value.reason is Reason.CATCH_ATTACH_OLD and seams.state.before() is None


# ---- N8: a bulk put adds two re-arms to the budget ------------------------------------------------------------------------
def test_bulk_put_budget_adds_rearm(tmp_path):
    small, big = tmp_path / "s.3dsx", tmp_path / "b.3dsx"
    small.write_bytes(b"x" * TRANSFER_CAP_BYTES)  # exactly the cap is not a bulk job
    big.write_bytes(b"x" * (TRANSFER_CAP_BYTES + 1))
    assert REARM_ALLOWANCE_S == 2 * ARM_STEP_S == 80.0
    assert extra_budget_s(TRANSFER_CAP_BYTES) == 0.0 and extra_budget_s(TRANSFER_CAP_BYTES + 1) == 80.0
    stock = run_budget({"local_file": str(big), "route": "3dslink"}).deadline_s
    assert run_budget({"local_file": str(big)}).deadline_s - stock == pytest.approx(80.0)
    assert run_budget({"local_file": str(small)}).deadline_s == pytest.approx(run_budget({"local_file": str(small), "route": "3dslink"}).deadline_s)


async def test_a_bulk_put_says_it_re_armed_after_the_put(tmp_path):
    seams = Seams(Run())
    result = await seams.route.run(object(), b"x" * (TRANSFER_CAP_BYTES + 1), [], "big.3dsx")
    assert result.cls is ResultClass.OK and REARM_NOTE in result.text and result.data["bulk"] is True
    kinds = [e[0] for e in seams.log]
    assert kinds.index("put") < kinds.index("launch") and seams.log[-1] == ("launch", "host", True)  # the arming's caught launch came after the put
    small = await Seams(Run()).route.run(object(), b"x" * TRANSFER_CAP_BYTES, [], "s.3dsx")
    assert REARM_NOTE not in small.text and small.data["bulk"] is False
