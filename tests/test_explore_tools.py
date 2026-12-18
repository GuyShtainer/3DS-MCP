"""``explore.tools``: the two tools ``n3ds_explore`` and ``n3ds_explore_emu`` on stub backends (B2 plan section 8, lane X5a).

The tools are called with a stub session and a stub backend, so no gate, no console and no emulator run. The gate-level facts (kind,
flags, group) are read off the specs themselves. Ids come from ``tools/r14_fake_ids.txt``.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.recipe_rf_support import make_manifest, shipped_manifest
from threeds_mcp.explore import tools as explore_tools
from threeds_mcp.explore.allow import HOME_MENU
from threeds_mcp.explore.console import Finding, RunLog
from threeds_mcp.explore.model import GEN_VERSION, Action, ExploreLog, Outcome, Sent
from threeds_mcp.explore.tools import EXPLORE_CALL_MAX_S, ExploreServices, build_explore_tools, explore_budget
from threeds_mcp.files.service import FilesFailed
from threeds_mcp.screens.image import Pixels, Region
from threeds_mcp.screens.templates import TemplateStore
from threeds_mcp.screens.video import heavy_lock
from threeds_mcp.server.groups import TOOL_GROUP, Group
from threeds_mcp.server.registry import Registry
from threeds_mcp.server.results import Reason, Refused, ResultClass
from threeds_mcp.server.spec import Kind

pytestmark = pytest.mark.anyio

FAKE_ID = "000400000F3DE7E0"  # tools/r14_fake_ids.txt: a made-up id
SAVE = "sdmc:/3ds-mcp/fakeapp/a.sav"
LONG_HEX = re.compile(r"[0-9a-fA-F]{17,}")
SIGNATURE = ("panic", 0, "crash_here")


class Card:
    """An in-memory card: the two reads the backup uses, logged, never written."""

    cap_bytes = 4096

    def __init__(self, files: dict[str, bytes], *, fail_read: bool = False) -> None:
        self.files, self.fail_read = dict(files), fail_read

    async def exists_many(self, paths):
        return [p in self.files for p in paths]

    async def read_chunk(self, path, offset, count):
        if self.fail_read:
            raise FilesFailed("read broke", Reason.SAVE_COPY_SHORT)
        return self.files[path][offset : offset + count]


def action(n: int) -> Action:
    return Action("press", {"buttons": ["A"], "hold_ms": 100}, 100 + n)


class Stub:
    """A stub console or emulator backend: every call is appended to the shared ``order`` list."""

    name = "stub"
    reset_s = 1.0
    input_s = 1.0

    def __init__(self, order: list[str], *, finding: bool = False) -> None:
        self.order, self.finding = order, finding

    def estimate_s(self, last_t_ms: int, n_inputs: int, watch_s: float) -> float:
        return 1.0

    async def explore(self, seconds, gen, *, seed):
        self.order.append("press")  # the first input of the run
        sent = tuple(Sent(action(n), 1000 * n, "OK") for n in range(1, 4))
        log = ExploreLog(seed, GEN_VERSION, "cold_launch_catch", sent)
        found = ()
        if self.finding:
            outcome = Outcome(SIGNATURE, 3000, "panic", {}, "detachable")
            found = (Finding(1, "panic", SIGNATURE, 3000, outcome),)
        return RunLog(log, found, "done", "", len(sent), 2, 1, found[0].outcome if found else None)

    async def reset(self) -> None:
        self.order.append("reset")

    async def replay(self, log, watch_s):
        self.order.append("replay")
        return Outcome(SIGNATURE, 3000, "panic", {}, "detachable")


class World:
    def __init__(self, tmp_path: Path, *, manifest: Any = None, template: bool = True, running: bool = False, card: Card | None = None) -> None:
        self.order: list[str] = []
        self.tmp = tmp_path
        self.running = running
        self.manifest = manifest or make_manifest(kill_safe=True)
        store = TemplateStore(tmp_path / "templates")
        if template:
            store.save(HOME_MENU, "top", Region(0, 0, 4, 4), Pixels(4, 4, bytes(4 * 4 * 3)))
        self.finding = False
        run = SimpleNamespace(current=lambda: None)
        console = SimpleNamespace(manifests=SimpleNamespace(get=lambda name: self.manifest if name == self.manifest.name else None),
                                  files=card or Card({}), run=run, calibration=SimpleNamespace(param=lambda name: 150))
        self.services = ExploreServices(
            console=console, gate=None, registry=SimpleNamespace(active=lambda: []), catch_view=lambda: None,
            templates=lambda: tmp_path / "templates", state=lambda: tmp_path, open_run=self.open_run,
            console_backend=lambda *args: Stub(self.order, finding=self.finding), emulator_backend=lambda *args: Stub(self.order),
            app_running=self.is_running, plan_check=lambda recipe, manifest: None, combos=lambda: None,
        )  # fmt: skip
        self.tools = {spec.name: spec for spec in build_explore_tools(lambda: self.services)}

    @contextlib.contextmanager
    def open_run(self) -> Iterator[Path]:
        folder = self.tmp / "runs" / "now-explore"
        folder.mkdir(parents=True, exist_ok=True)
        yield folder

    async def is_running(self, session: Any, manifest: Any) -> bool:
        return self.running

    async def explore(self, **kw: Any):
        return await self.tools["n3ds_explore"].fn(SimpleNamespace(), manifest_name(self), **kw)

    async def explore_emu(self, **kw: Any):
        return await self.tools["n3ds_explore_emu"].fn(manifest_name(self), **kw)


def manifest_name(world: World) -> str:
    return world.manifest.name


def sent_nothing(world: World) -> bool:
    return "press" not in world.order and "reset" not in world.order and "replay" not in world.order


def saved_manifest(**kw: Any):
    base = {"title_id": FAKE_ID, "kill_safe": True, "save_size": 10000, "saves": (SAVE,), "save_copy_kib": 64}
    base.update(kw)
    return make_manifest(**base)


# ------------------------------------------------------------------------------------------------------------------ registration
def test_both_tools_registered_in_all_only(tmp_path):
    tools = World(tmp_path).tools
    assert set(tools) == {"n3ds_explore", "n3ds_explore_emu"}
    assert {TOOL_GROUP[name] for name in tools} == {Group.ALL}
    assert tools["n3ds_explore"].kind is Kind.CONSOLE and tools["n3ds_explore"].needs_gdb
    assert tools["n3ds_explore"].required_flags == ("gdb_attach", "gdb_kill", "link_launch_app")
    assert tools["n3ds_explore"].is_read_only is False


def test_flags_off_refused_by_gate(tmp_path):
    """With a flag off the registry does not register the console tool (the gate then refuses the name); the emulator tool needs no flag."""
    flags = {"gdb_attach": True, "gdb_kill": True, "link_launch_app": False}
    calibration = SimpleNamespace(inert=False, flag=lambda name: flags[name])
    registry = Registry(SimpleNamespace(), calibration, selection=SimpleNamespace(shows=lambda name: True))
    registry.add(*World(tmp_path).tools.values())
    assert [spec.name for spec in registry.active()] == ["n3ds_explore_emu"]
    flags["link_launch_app"] = True
    assert {spec.name for spec in registry.active()} == {"n3ds_explore", "n3ds_explore_emu"}


# ------------------------------------------------------------------------------------------------------------------ the budget
async def test_total_over_3600_refused(tmp_path):
    world = World(tmp_path)
    assert explore_budget({"seconds": 120, "shrink_s": 900}).deadline_s == 120 + 900 + 180
    assert explore_budget({}).deadline_s == 120 + 900 + 180  # the defaults
    result = await world.explore(seconds=1800, shrink_s=1800)  # 3780 s
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.BAD_ARGUMENT and str(EXPLORE_CALL_MAX_S) in result.text
    assert sent_nothing(world)
    ok_edge = await world.explore(seconds=1800, shrink_s=1620)  # exactly 3600
    assert ok_edge.cls is ResultClass.OK


async def test_bad_arguments_refused_before_anything_is_sent(tmp_path):
    world = World(tmp_path)
    for bad in ({"seconds": 5}, {"shot_every_s": 1}, {"hang_every_s": 5000}, {"max_actions": 0}, {"match": "x"}, {"weights": {"HOME": 1}},
                {"chords": ["ZL+HOME"]}, {"max_replays": 999}, {"seed": -1}):
        result = await world.explore(**bad)
        assert result.cls is ResultClass.REFUSED and result.reason is Reason.BAD_ARGUMENT, bad
    assert sent_nothing(world)


# ------------------------------------------------------------------------------------------------------------------ the refusals
async def test_not_allowlisted_app_refused_zero_packets(tmp_path):
    world = World(tmp_path, manifest=make_manifest(kill_safe=False))
    result = await world.explore()
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.BAD_ARGUMENT and "kill_safe" in result.text
    assert sent_nothing(world)
    unknown = await world.tools["n3ds_explore"].fn(SimpleNamespace(), "nosuchapp")
    assert unknown.reason is Reason.BAD_ARGUMENT and "manifest" in unknown.text


async def test_missing_home_menu_refused(tmp_path):
    world = World(tmp_path, template=False)
    result = await world.explore()
    assert result.cls is ResultClass.REFUSED and HOME_MENU in result.text and sent_nothing(world)
    emu = await world.explore_emu()  # the emulator needs no template
    assert emu.cls is ResultClass.OK


async def test_app_running_refused(tmp_path):
    world = World(tmp_path, running=True)
    result = await world.explore()
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.APP_RUNNING and sent_nothing(world)


# ------------------------------------------------------------------------------------------------------------------ order and backup
async def test_console_explore_checks_app_then_backs_up_before_first_press(tmp_path, monkeypatch):
    world = World(tmp_path, manifest=saved_manifest(), card=Card({SAVE: bytes(range(200))}))
    real_check, real_backup = explore_tools.allow.check_app, explore_tools.allow.backup_save

    def check(*args, **kw):
        world.order.append("check_app")
        return real_check(*args, **kw)

    async def backup(*args, **kw):
        world.order.append("backup_save")
        return await real_backup(*args, **kw)

    monkeypatch.setattr(explore_tools.allow, "check_app", check)
    monkeypatch.setattr(explore_tools.allow, "backup_save", backup)
    result = await world.explore()
    assert result.cls is ResultClass.OK
    assert world.order[:3] == ["check_app", "backup_save", "press"]
    # a refused check_app sends zero presses and never reaches the backup
    for refusing in (saved_manifest(kill_safe=False), None):
        again = World(tmp_path / "b", manifest=refusing or saved_manifest(), card=Card({SAVE: b"x" * 10}, fail_read=refusing is None))
        monkeypatch.setattr(explore_tools.allow, "check_app", lambda *a, **k: (again.order.append("check_app"), real_check(*a, **k))[1])
        monkeypatch.setattr(explore_tools.allow, "backup_save", lambda *a, **k: (again.order.append("backup_save"), real_backup(*a, **k))[1])
        refused_result = await again.explore()
        assert refused_result.cls is ResultClass.REFUSED, refused_result.text
        assert sent_nothing(again)
        if refusing is not None:
            assert "backup_save" not in again.order  # the check came first and stopped it
        else:
            assert again.order == ["check_app", "backup_save"] and "backup" in refused_result.text  # a failed backup sends zero presses


async def test_a_save_less_app_makes_no_backup(tmp_path, monkeypatch):
    world = World(tmp_path, manifest=shipped_manifest())
    calls: list[str] = []
    real = explore_tools.allow.backup_save

    async def backup(*args, **kw):
        calls.append("b")
        return await real(*args, **kw)

    monkeypatch.setattr(explore_tools.allow, "backup_save", backup)
    result = await world.explore()
    assert result.cls is ResultClass.OK and result.data["backup"] is None
    assert not (tmp_path / "runs" / "now-explore" / "save-copy").exists()


async def test_backup_folder_named_in_reply(tmp_path):
    data = bytes(range(256)) * 4
    world = World(tmp_path, manifest=saved_manifest(), card=Card({SAVE: data}))
    result = await world.explore()
    assert result.cls is ResultClass.OK
    backup = result.data["backup"]
    assert backup["folder"].startswith("save-copy/") and backup["files"][0]["length"] == len(data)  # relative to the run folder
    assert (tmp_path / "runs" / "now-explore" / backup["folder"] / "00-a.sav").read_bytes() == data
    assert not LONG_HEX.search(json.dumps(result.data)) and not LONG_HEX.search(result.text)  # the sha1 is cut to 12
    assert str(tmp_path) not in json.dumps(result.data)  # folder names only, never a path


# ------------------------------------------------------------------------------------------------------------------ the emulator tool
async def test_explore_emu_is_local_and_takes_heavy_lock(tmp_path):
    world = World(tmp_path)
    spec = world.tools["n3ds_explore_emu"]
    assert spec.kind is Kind.LOCAL and spec.required_flags == () and spec.is_read_only is False
    held: list[object] = []

    async def replay(log, watch_s):
        with pytest.raises(Refused) as busy:  # a second heavy job cannot start while the explore runs
            with heavy_lock(tmp_path, "other"):
                held.append("got it")
        assert busy.value.reason is Reason.MAC_BUSY
        return Outcome(SIGNATURE, 3000, "fault", {}, "none")

    world.services.emulator_backend = lambda *args: SimpleNamespace(name="emu", replay=replay, reset=Stub(world.order).reset)
    result = await world.explore_emu(seconds=30)
    assert result.cls is ResultClass.OK and not held
    with heavy_lock(tmp_path, "other"):  # and with the Mac busy the tool is REFUSED mac_busy, nothing run
        busy = await world.explore_emu(seconds=30)
    assert busy.cls is ResultClass.REFUSED and busy.reason is Reason.MAC_BUSY
    stick = await world.explore_emu(weights={"stick": 1})
    assert stick.reason is Reason.BAD_ARGUMENT and "stick" in stick.text


# ------------------------------------------------------------------------------------------------------------------ the reply
async def test_reply_shape_and_no_hex_over_16(tmp_path):
    world = World(tmp_path)
    world.finding = True
    result = await world.explore(seed=7, seconds=60)
    assert result.cls is ResultClass.OK
    data = result.data
    assert {"run", "seed", "gen_version", "actions_sent", "shots", "hang_checks", "events", "findings", "stopped_by", "backup"} <= set(data)
    assert data["seed"] == 7 and data["gen_version"] == GEN_VERSION and data["actions_sent"] == 3
    finding = data["findings"][0]
    assert finding["n"] == 1 and finding["kind"] == "panic" and finding["signature"] == list(SIGNATURE) and finding["at_ms"] == 3000
    assert {"from", "to", "replays", "wall_s", "stopped_by", "paced"} <= set(finding["shrink"])
    assert finding["shrink"]["to"] <= finding["shrink"]["from"] == 3
    assert "recipe" in finding or "recipe_note" in finding
    assert not LONG_HEX.search(json.dumps(data)) and not LONG_HEX.search(result.text)
    folder = tmp_path / "runs" / "now-explore" / "explore"
    assert {"session.json", "log.json", "finding-1.json", "shrink-1.json", "min-1.json"} <= {p.name for p in folder.iterdir()}
    assert (folder.stat().st_mode & 0o777) == 0o700


async def test_the_seed_is_drawn_and_reported_when_absent(tmp_path):
    world = World(tmp_path)
    first = await world.explore()
    assert 0 <= first.data["seed"] < 2**31
