"""AT7 (mcp-353): the link road changes no save while its app runs. The file, folder-copy and rename tools go through the real gate over
the C fake console; the running-app check is the real ``SdFiles.check_saves`` over a fake process list."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.files import FakeVFileStub, build_sdfiles, open_run
from tests.fakes.manifests import FakeManifests
from tests.link.conftest import _no_real_build_folder, fake, fakeconsole  # noqa: F401 - fixtures
from tests.link.test_m6c import Rig, wait_for_job
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config
from threeds_mcp.files import treejob, treetools
from threeds_mcp.server import wiring
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.facade import LumaCheck, Manifest, ProcessInfo
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, Unknown

pytestmark = pytest.mark.anyio

SAVE = "/3ds/demo/state.bin"  # not named .sav: the suffix rule would hide a wrong path form
README = "/3ds/demo/readme.txt"
RUNNING = "demo (demo) is running"
DEMO = Manifest("demo", "0004000000ABCDEF", "demo", saves=(f"sdmc:{SAVE}",), backup=("sdmc:/3ds/demo-backup",))


class World:
    """The ``Rig`` of the folder-copy tests with one app that owns a save, and a card that holds it."""

    def __init__(self, fake_console, directory, tmp: Path, *, listed: bool = True) -> None:
        base = make_rig(loaded(tmp / "cal", ""))
        base.manifests = FakeManifests(DEMO)
        self.stub = FakeVFileStub({})
        self.sd = build_sdfiles(base, self.stub)
        self.t = Rig(fake_console, directory, tmp, policy=self.sd.policy)
        self.gdb = self.t.rig.gdb
        self.sd._gdb = self.gdb  # noqa: SLF001 - one debugger for the gate and the process list, as in the real wiring
        self.t.link_files.save_check = getattr(self.sd, "check_saves", None)
        self.gdb.process_list = [ProcessInfo(11, "menu"), *([ProcessInfo(42, "demo")] if listed else [])]
        self.lists = 0
        self.list_delay_s = 0.0
        self.during_list = lambda: None
        real = self.gdb.processes

        async def processes():
            self.lists += 1
            await anyio.sleep(self.list_delay_s)
            self.during_list()
            return await real()

        self.gdb.processes = processes
        self.source = tmp / "up.bin"
        self.source.write_bytes(b"new state")
        self.folder = tmp / "copy"
        self.folder.mkdir()
        (self.folder / "state.bin").write_bytes(b"copied state")
        self.plain = tmp / "plain"
        self.plain.mkdir()
        (self.plain / "notes.txt").write_bytes(b"notes")
        ops = self.t.ops()
        for folder in ("/3ds", "/3ds/demo", "/3ds/demo-backup"):
            ops.mkdir(folder)
        for name in (SAVE, README, "/3ds/demo-backup/old.bin"):
            assert ops.write(name, b"old").kind.name == "OK", name
        ops.link.close()

    def manifests(self, *apps: Manifest) -> None:
        self.sd.policy._manifests = lambda: list(apps)  # noqa: SLF001 - what the registry holds from now on

    def card(self, path: str) -> bool:
        ops = self.t.ops()
        try:
            return ops.stat(path).kind.name == "OK"
        finally:
            ops.link.close()

    async def call(self, tool: str, **args) -> str:
        args = {k: str(getattr(self, v[1:])) if isinstance(v, str) and v.startswith("@") else v for k, v in args.items()}
        text = await self.t.text(tool, **args)
        if tool == "n3ds_tree_put" and text.startswith("OK"):
            wait_for_job(self.t.jobs.get(None))
        return text

    def session(self) -> GateSession:
        spec = SimpleNamespace(name="n3ds_reset_to")
        return GateSession(self.t.gate, spec, ToolBudget.of(60.0))  # type: ignore[arg-type]


@pytest.fixture
def world(fake, isolated_env, tmp_path, monkeypatch):
    monkeypatch.setattr(treejob, "tree_problems", lambda status: [])  # the C fake console does not report battery or the arming
    made: list[World] = []

    def build(**kw) -> World:
        made.append(World(fake, isolated_env, tmp_path, **kw))
        return made[-1]

    yield build
    for one in made:
        one.stub.close()


CHANGES = {
    "put": ("n3ds_put", {"local": "@source", "path": SAVE}),
    "rm": ("n3ds_rm", {"path": SAVE}),
    "rm_folder": ("n3ds_rm", {"path": "/3ds/demo", "recursive": True}),
    "rename_from": ("n3ds_rename", {"source": SAVE, "target": "/3ds/demo/state.old"}),
    "rename_onto": ("n3ds_rename", {"source": README, "target": SAVE}),
    "tree_put": ("n3ds_tree_put", {"local": "@folder", "path": "/3ds/demo", "replace": "yes"}),
    "put_backup": ("n3ds_put", {"local": "@source", "path": "/3ds/demo-backup/new.bin"}),
}


@pytest.mark.parametrize("name", CHANGES)
async def test_a_save_change_is_refused_with_nothing_sent_while_the_app_runs(world, name):
    w = world()
    tool, args = CHANGES[name]
    before = len(w.t.links)
    text = await w.call(tool, **args)
    assert text.startswith("REFUSED") and RUNNING in text, text
    assert len(w.t.links) == before and w.t.jobs.get(None) is None  # no link was opened for it
    assert w.card(SAVE) and not w.card("/3ds/demo-backup/new.bin")


@pytest.mark.parametrize("name", CHANGES)
async def test_the_same_change_is_sent_when_the_app_does_not_run(world, name):
    w = world(listed=False)
    if name == "rename_onto":
        assert (await w.call("n3ds_rm", path=SAVE)).startswith("OK")  # a rename never replaces a file
    tool, args = CHANGES[name]
    text = await w.call(tool, **args)
    assert text.startswith("OK"), text
    assert w.lists >= 1


@pytest.mark.parametrize("path", ["/3DS/Demo/STATE.BIN", f"sdmc:{SAVE}"])
async def test_any_letter_case_and_the_sdmc_form_name_the_same_save(world, path):
    w = world()
    text = await w.call("n3ds_rm", path=path)
    assert text.startswith("REFUSED") and RUNNING in text, text


@pytest.mark.parametrize(("tool", "args"), [("n3ds_put", {"local": "@source", "path": README}), ("n3ds_tree_put", {"local": "@plain", "path": "/3ds/demo"})])
async def test_a_change_beside_a_save_asks_nothing(world, tool, args):
    w = world()
    text = await w.call(tool, **args)
    assert text.startswith("OK"), text
    assert w.lists == 0 and w.gdb.checks == 0


@pytest.mark.parametrize(("name", "way_out"), [("put", "switch the debugger on"), ("tree_put", "copy the save files one by one with n3ds_put")])
async def test_with_the_debugger_off_and_no_arm_a_save_is_refused_and_the_text_says_the_way(world, name, way_out):
    w = world(listed=False)
    w.gdb.check_result = LumaCheck(True, "v13.4", False)
    tool, args = CHANGES[name]
    before = len(w.t.links)
    text = await w.call(tool, **args)
    assert text.startswith("REFUSED") and Reason.DEBUGGER_OFF.value in text, text
    assert f"the running apps cannot be listed, so a save is not touched; {way_out}" in text, text
    assert len(w.t.links) == before and w.lists == 0


async def test_an_arm_that_cannot_be_proven_stays_unknown(world):
    w = world(listed=False)
    w.gdb.check_result = LumaCheck(True, "v13.4", False)

    async def arm_debugger(session):
        return SimpleNamespace(kind="unknown", text="the reply was lost")

    w.t.gate.arm_link = SimpleNamespace(arm_debugger=arm_debugger)
    text = await w.call("n3ds_put", local="@source", path=SAVE)
    assert "UNKNOWN link_unsettled" in text and "not touched" not in text, text
    assert w.t.rig.guard.latch_calls or w.t.rig.guard.pending  # latched, as every UNKNOWN is


async def test_a_process_list_that_cannot_be_read_is_refused(world):
    w = world(listed=False)

    async def broken():
        raise OSError("gdb link down")

    w.gdb.processes = broken
    text = await w.call("n3ds_rm", path=SAVE)
    assert text.startswith("REFUSED") and "cannot tell what is running" in text, text
    assert w.card(SAVE)


async def test_the_check_does_not_take_the_link_calls_time(world):
    w = world(listed=False)
    w.list_delay_s = 3.0
    spent: list[float] = []
    real = w.t.runner.run

    async def run(session, *args, **kw):
        spent.append(session.budget.deadline_s - session.time_left_s())
        return await real(session, *args, **kw)

    w.t.runner.run = run  # type: ignore[method-assign]
    assert (await w.call("n3ds_put", local="@source", path=SAVE)).startswith("OK")
    assert w.lists == 1 and spent[0] < 2.5, spent


@pytest.mark.parametrize(("name", "attr", "value", "reason"), [("put", "lease_s", None, Reason.LEASE_NONE), ("tree_put", "lease_s", None, Reason.LEASE_NONE),
                                                              ("rename_from", "reachable", False, Reason.GUARD_UNREACHABLE)])  # fmt: skip
async def test_a_guard_window_that_ends_during_the_save_check_stops_the_change(world, name, attr, value, reason):
    w = world(listed=False)
    w.during_list = lambda: setattr(w.t.rig.guard, attr, value)
    tool, args = CHANGES[name]
    before = len(w.t.links)
    text = await w.call(tool, **args)
    assert w.lists == 1 and text.startswith("REFUSED") and reason.value in text, text
    assert len(w.t.links) == before and w.t.jobs.get(None) is None
    assert w.card(SAVE) and not w.card("/3ds/demo/state.old")


async def test_a_change_that_names_no_save_reads_the_guard_no_more_than_without_the_check(world, monkeypatch):
    w = world()
    reads: list[None] = []
    real = w.t.rig.guard.status

    async def status():
        reads.append(None)
        return await real()

    monkeypatch.setattr(w.t.rig.guard, "status", status)
    assert (await w.call("n3ds_put", local="@source", path=README)).startswith("OK")
    with_check, w.t.link_files.save_check = len(reads), None
    reads.clear()
    assert (await w.call("n3ds_put", local="@source", path=README)).startswith("OK")
    assert with_check == len(reads) > 0


async def test_after_a_copy_released_the_debugger_the_next_save_asks_again(world, monkeypatch):
    w = world(listed=False)
    specs = w.t.rig.harness.registry
    session = w.session()
    monkeypatch.setattr(treetools, "release_link_armed_bits", lambda lk, budget_s, arm_carried=False: (None, 2))
    rm, tree_put = (specs.spec(name).fn for name in ("n3ds_rm", "n3ds_tree_put"))
    assert (await rm(session, path=SAVE)).cls.value == "OK"
    assert (await rm(session, path=SAVE)).cls.value == "OK" and w.gdb.checks == 1  # once per call, as before
    assert (await tree_put(session, local=str(w.plain), path="/3ds-mcp/beside")).cls.value == "OK"
    wait_for_job(w.t.jobs.get(None))
    assert (await rm(session, path=SAVE)).cls.value == "OK" and w.gdb.checks == 2


async def test_the_stock_put_covers_optional_saves_and_backup(tmp_path):
    app = Manifest("demo", "0004000000ABCDEF", "demo", writable=("sdmc:/3ds-mcp/demo/",),
                   optional_saves=("sdmc:/3ds-mcp/demo/extra.bin",), backup=("sdmc:/3ds-mcp/demo/bak",))
    base = make_rig(loaded(tmp_path / "cal", ""))
    base.manifests = FakeManifests(app)
    base.gdb.process_list = [ProcessInfo(42, "demo")]
    stub = FakeVFileStub({})
    try:
        sd = build_sdfiles(base, stub)
        for path in ("sdmc:/3ds-mcp/demo/extra.bin", "sdmc:/3ds-mcp/demo/bak/a.bin"):
            with pytest.raises(Refused, match=r"save-file put refused: demo \(demo\) is running; close the app, then do this again$"):
                await sd.put(path, b"x")
        assert stub.log == []
    finally:
        stub.close()


def test_change_owners_reads_both_directions_and_a_loose_sav(tmp_path):
    app = Manifest("demo", "0004000000ABCDEF", "demo", saves=(f"sdmc:{SAVE}",), optional_saves=("sdmc:/3ds/demo/extra.bin",),
                   backup=("sdmc:/3ds/demo-backup",), writable=("sdmc:/3ds/other/",))
    base = make_rig(loaded(tmp_path / "cal", ""))
    base.manifests = FakeManifests(app)
    stub = FakeVFileStub({})
    try:
        policy = build_sdfiles(base, stub).policy
        for path in (f"sdmc:{SAVE}", "sdmc:/3ds/demo/EXTRA.bin", "sdmc:/3ds/demo-backup/a/b", "sdmc:/3ds/demo", "sdmc:/3ds", "sdmc:/3ds/other/x.sav"):
            assert [m.name for m in policy.change_owners(path)] == ["demo"], path
        for path in (f"sdmc:{README}", "sdmc:/3ds/demo-back", "sdmc:/3ds/demo/state.bin2", "sdmc:/3ds/other/x.bin"):
            assert policy.change_owners(path) == [], path
    finally:
        stub.close()


def test_the_wiring_hands_the_link_tools_the_real_check(isolated_env, monkeypatch):
    seen: list[dict] = []
    real = wiring.LinkFiles

    def link_files(*args, **kw):
        seen.append(kw)
        return real(*args, **kw)

    monkeypatch.setattr(wiring, "LinkFiles", link_files)
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))

    async def neutral() -> int:
        raise AssertionError("no test here sends neutral")

    wiring.build_wiring(neutral=neutral)
    assert seen and seen[0]["save_check"].__name__ == "check_saves"


@pytest.mark.parametrize("listed_in", ["saves", "optional_saves", "backup"])
async def test_the_stock_rm_asks_the_running_app_check(isolated_env, tmp_path, listed_in):
    path = "sdmc:/3ds/demo/state.bin"
    base = make_rig(loaded(tmp_path / "cal", ""))
    base.manifests = FakeManifests(Manifest("demo", "0004000000ABCDEF", "demo", writable=("sdmc:/3ds/demo/",), **{listed_in: (path,)}))
    stub = FakeVFileStub({})
    try:
        sd = build_sdfiles(base, stub)
        base.gdb.process_list = [ProcessInfo(11, "menu")]
        sd._gdb = base.gdb  # noqa: SLF001
        stub.dirs.update({"sdmc:/3ds", "sdmc:/3ds/demo"})
        open_run(base, tmp_path / "run")
        await sd.put(path, b"new state")
        base.gdb.process_list.append(ProcessInfo(42, "demo"))
        with pytest.raises(Refused, match="is running"):
            await sd.rm(path)
        assert not stub.unlinked and path in stub.files
        base.gdb.process_list.pop()
        assert await sd.rm(path) is True and path not in stub.files
    finally:
        stub.close()


# ---- M2: an app run as .3dsx is listed under the loader's host, or under no name of its own -----------------------------------
HOST = Manifest("host", "0004000000123400", "3dsx_app", kind="hbldr_host")
OTHER_SAVE = "/3ds/other/state.bin"
OTHER = Manifest("other", "0004000000ABCD00", "other", saves=(f"sdmc:{OTHER_SAVE}",))


@pytest.mark.parametrize("name", ["put", "rm", "rename_from", "tree_put"])
async def test_a_listed_hbldr_host_stops_every_save_change(world, name):
    w = world(listed=False)
    w.manifests(DEMO, HOST)
    w.gdb.process_list.append(ProcessInfo(50, "3dsx_app"))
    tool, args = CHANGES[name]
    before = len(w.t.links)
    text = await w.call(tool, **args)
    assert text.startswith("REFUSED") and "a .3dsx may be running in host (3dsx_app)" in text and "close it" in text, text
    assert len(w.t.links) == before and w.t.jobs.get(None) is None
    w.gdb.process_list.pop()
    assert (await w.call(tool, **args)).startswith("OK")


async def test_a_3dsx_this_server_started_counts_as_running_while_its_process_is_listed(world):
    w = world(listed=False)
    w.manifests(DEMO, OTHER)
    ops = w.t.ops()
    ops.mkdir("/3ds/other")
    ops.link.close()
    started = ProcessInfo(60, "takeover")
    w.gdb.process_list.append(started)
    w.sd.note_started(["demo"], [started])
    text = await w.call("n3ds_put", local="@source", path=SAVE)
    assert text.startswith("REFUSED") and "demo was started as a .3dsx" in text and "close the app" in text, text
    assert (await w.call("n3ds_put", local="@source", path=OTHER_SAVE)).startswith("OK")


@pytest.mark.parametrize("now", [[], [ProcessInfo(60, "other_nm")]], ids=["gone", "another_name"])
async def test_a_started_3dsx_is_forgotten_once_its_process_is_not_listed_as_it_was(world, now):
    w = world(listed=False)
    w.sd.note_started(["demo"], [ProcessInfo(60, "takeover")])
    w.gdb.process_list = [ProcessInfo(11, "menu"), *now]
    assert (await w.call("n3ds_put", local="@source", path=SAVE)).startswith("OK")
    w.gdb.process_list.append(ProcessInfo(60, "takeover"))  # a later process with those numbers is not the app
    assert (await w.call("n3ds_put", local="@source", path=SAVE)).startswith("OK")


async def test_an_unreadable_list_keeps_a_started_3dsx(world):
    w = world(listed=False)
    w.sd.note_started(["demo"], [ProcessInfo(60, "takeover")])
    readable = w.gdb.processes

    async def broken():
        raise OSError("gdb link down")

    w.gdb.processes = broken
    assert "cannot tell what is running" in await w.call("n3ds_put", local="@source", path=SAVE)
    w.gdb.processes = readable
    w.gdb.process_list.append(ProcessInfo(60, "takeover"))
    assert "started as a .3dsx" in await w.call("n3ds_put", local="@source", path=SAVE)


def test_the_wiring_hands_the_3dsx_tool_the_real_check(isolated_env, monkeypatch):
    seen: list[dict] = []
    real = wiring.build_hb_tools

    def build(*args, **kw):
        seen.append(kw)
        return real(*args, **kw)

    monkeypatch.setattr(wiring, "build_hb_tools", build)
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))

    async def neutral() -> int:
        raise AssertionError("no test here sends neutral")

    wiring.build_wiring(neutral=neutral)
    assert seen and type(seen[0]["saves"]).__name__ == "SdFiles"


@pytest.mark.parametrize(("manifest_name", "listed_name"), [("longappname", "longappn"), ("longappn", "longappname")],
                         ids=["the_manifests_cut", "the_lists_cut"])
async def test_a_process_name_longer_than_8_characters_is_matched_by_its_first_8(world, manifest_name, listed_name):
    w = world(listed=False)
    w.manifests(Manifest("demo", "0004000000ABCDEF", manifest_name, saves=(f"sdmc:{SAVE}",)))
    w.gdb.process_list.append(ProcessInfo(42, listed_name))
    text = await w.call("n3ds_put", local="@source", path=SAVE)
    assert text.startswith("REFUSED") and "is running" in text, text


@pytest.mark.parametrize("path", ["/3ds/demo/a.srm", "/3ds/demo/a.DSV", "/3ds/demo/a.sav.bak", "/3ds/demo/saves/slot1", "/3ds/demo/ExtData/a"])
async def test_a_save_by_its_name_alone_waits_for_the_app_to_close(world, path):
    w = world()
    before = len(w.t.links)
    text = await w.call("n3ds_put", local="@source", path=path)
    assert text.startswith("REFUSED") and RUNNING in text and len(w.t.links) == before, text


@pytest.mark.parametrize("started", [True, False], ids=["the_check_switched_it_on", "it_was_on_already"])
async def test_a_refusal_after_the_check_says_when_it_left_the_debugger_on(world, started):
    w = world(listed=False)
    w.gdb.check_result = LumaCheck(True, "v13.4", False)

    async def arm_debugger(session):
        w.gdb.check_result = LumaCheck(True, "v13.4", True)
        return SimpleNamespace(kind="ok", started=started, text="")

    w.t.gate.arm_link = SimpleNamespace(arm_debugger=arm_debugger)
    w.during_list = lambda: setattr(w.t.rig.guard, "lease_s", None)
    text = await w.call("n3ds_put", local="@source", path=SAVE)
    assert text.startswith("REFUSED") and Reason.LEASE_NONE.value in text, text
    assert ("the debugger on and it is on now" in text) is started, text
