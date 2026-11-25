"""K12: ``n3ds_reset_to`` (KIT-PLAN section 2.K12): the parts, their kinds, the granted-folder wall, ``app_running`` and the uncaught launch."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from threeds_mcp.reset_to import ResetDeps, build_reset_tool, load_profile, under_granted
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok, refused, unknown

pytestmark = pytest.mark.anyio

GRANTED = ["/3ds/demo"]


class Rig:
    """Fake deps that record every call; ``outcome[part]`` replaces a part's answer."""

    def __init__(self, tmp_path: Path, profile: str, *, running: bool = False, held: ToolResult | None = None,
                 console: dict[str, list[dict[str, Any]]] | None = None, save: bool = False) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.outcome: dict[str, ToolResult] = {}
        self.console = console or {}
        profiles = tmp_path / "profiles"
        profiles.mkdir()
        (profiles / "p.toml").write_text(profile, encoding="utf-8")
        self.cia = tmp_path / "app.cia"
        self.cia.write_bytes(b"cia-one")
        self.tree = tmp_path / "tree"
        (self.tree / "keep").mkdir(parents=True)
        (self.tree / "a.bin").write_bytes(b"a")
        self.running, self.held = running, held
        self.deps = ResetDeps(
            catch_held=lambda: self.held, is_running=self.is_running, reboot=self.reboot, install=self.install, tree_put=self.tree_put,
            wait_job=self.wait_job, ls=self.ls, rm=self.rm, launch=self.launch, time_offset=self.time_offset,
            granted=lambda: list(GRANTED), save=self.save if save else None, profiles_dir=lambda: profiles, state_dir=lambda: tmp_path / "state",
        )  # fmt: skip
        self.spec = build_reset_tool(self.deps)

    def answer(self, part: str, default: ToolResult | None = None) -> ToolResult:
        return self.outcome.get(part, default or ok(f"{part} fine"))

    async def is_running(self, app: str) -> bool:
        self.calls.append(("is_running", app))
        return self.running

    async def reboot(self, session: Any, force: bool) -> ToolResult:
        self.calls.append(("reboot", force))
        return self.answer("reboot")

    async def install(self, session: Any, path: str, app: str) -> ToolResult:
        self.calls.append(("install", path, app))
        return self.answer("install")

    async def save(self, session: Any, app: str, seq: int) -> ToolResult:
        self.calls.append(("save", app, seq))
        return self.answer("save")

    async def tree_put(self, session: Any, local: str, path: str) -> ToolResult:
        self.calls.append(("tree_put", local, path))
        return self.answer("sd", ok("started", job_id="tree-1"))

    async def wait_job(self, job_id: str) -> tuple[str, str]:
        self.calls.append(("wait_job", job_id))
        return "done", ""

    async def ls(self, session: Any, path: str) -> ToolResult:
        self.calls.append(("ls", path))
        return ok("listed", entries=self.console.get(path, []))

    async def rm(self, session: Any, path: str, recursive: bool) -> ToolResult:
        self.calls.append(("rm", path, recursive))
        return ok("deleted")

    async def launch(self, session: Any, app: str, catch: bool) -> ToolResult:
        self.calls.append(("launch", app, catch))
        return self.answer("launch")

    async def time_offset(self, session: Any, app: str, ms: int) -> ToolResult:
        self.calls.append(("time", app, ms))
        return self.answer("time")

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]

    async def run(self) -> ToolResult:
        return await self.spec.fn(None, "p")


def full(tmp_path: Path) -> str:
    return (f'app = "demo"\ncia = "{tmp_path / "app.cia"}"\nsave = 3\nreboot_first = true\ntime_offset_ms = 86400000\n'
            f'sd = [{{local = "{tmp_path / "tree"}", console = "/3ds/demo/data"}}]\n')


def parts(result: ToolResult) -> dict[str, str]:
    return {row["part"]: row["kind"] for row in result.data["parts"]}


async def test_every_part_ok_runs_in_order_and_launches_uncaught(tmp_path: Path) -> None:
    rig = Rig(tmp_path, full(tmp_path), save=True)
    result = await rig.run()
    assert result.cls is ResultClass.OK, result.text
    assert [r["part"] for r in result.data["parts"]] == ["reboot", "install", "save", "sd", "launch", "time"]
    assert ("launch", "demo", False) in rig.calls  # N8: the launch part carries catch=false
    assert ("reboot", False) in rig.calls  # the app was not running: no force


async def test_the_launch_call_carries_catch_false(tmp_path: Path) -> None:
    rig = Rig(tmp_path, 'app = "demo"\n')
    await rig.run()
    assert [c for c in rig.calls if c[0] == "launch"] == [("launch", "demo", False)]


@pytest.mark.parametrize("part", ["reboot", "install", "sd", "launch", "time"])
async def test_each_part_failing_alone_gives_its_kind_and_the_others_results(tmp_path: Path, part: str) -> None:
    rig = Rig(tmp_path, full(tmp_path).replace("save = 3\n", ""))
    rig.outcome[part] = failed(Reason.LINK_ERROR, f"{part} broke")
    result = await rig.run()
    assert result.cls is ResultClass.FAILED and result.reason is Reason.RESET_PART_FAILED
    assert f"reset part {part} failed" in result.text
    kinds = parts(result)
    assert kinds[part] == "FAILED"
    assert all(kind == "OK" for name, kind in kinds.items() if name != part) and len(kinds) == 5  # the others ran and are listed


async def test_save_part_is_refused_kit_absent_and_the_rest_runs(tmp_path: Path) -> None:
    rig = Rig(tmp_path, full(tmp_path))
    result = await rig.run()
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.KIT_ABSENT
    kinds = parts(result)
    assert kinds["save"] == "REFUSED" and kinds["launch"] == "OK" and kinds["time"] == "OK" and kinds["install"] == "OK"
    assert "save" not in rig.names()


async def test_time_part_refused_without_k9b(tmp_path: Path) -> None:
    rig = Rig(tmp_path, 'app = "demo"\ntime_offset_ms = 1000\n')
    rig.outcome["time"] = refused(Reason.PROBE_ABI, "the app is below ABI 1.2")
    result = await rig.run()
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.PROBE_ABI
    assert parts(result) == {"launch": "OK", "time": "REFUSED"}


async def test_app_running_without_reboot_first_is_refused_before_any_part(tmp_path: Path) -> None:
    rig = Rig(tmp_path, full(tmp_path).replace("reboot_first = true\n", ""), running=True)
    result = await rig.run()
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.APP_RUNNING
    assert rig.names() == ["is_running"]  # no part ran
    assert "kill it first" in result.text.lower() or "reboot_first" in result.text


async def test_app_running_with_reboot_first_forces_the_reboot(tmp_path: Path) -> None:
    rig = Rig(tmp_path, 'app = "demo"\nreboot_first = true\n', running=True)
    result = await rig.run()
    assert result.cls is ResultClass.OK
    assert rig.calls[1] == ("reboot", True)


async def test_catch_live_is_refused_first(tmp_path: Path) -> None:
    rig = Rig(tmp_path, 'app = "demo"\n', held=refused(Reason.CATCH_LIVE, "a catch run holds it"))
    result = await rig.run()
    assert result.reason is Reason.CATCH_LIVE and rig.calls == []


async def test_unknown_part_latches_and_nothing_more_is_sent(tmp_path: Path) -> None:
    rig = Rig(tmp_path, full(tmp_path).replace("save = 3\n", ""))
    rig.outcome["install"] = unknown(Reason.LINK_UNSETTLED, "the install is not proven", latch="install unproven")
    result = await rig.run()
    assert result.cls is ResultClass.UNKNOWN and result.latch == "install unproven"
    assert rig.names() == ["is_running", "reboot", "install"]
    assert parts(result)["sd"] == "SKIPPED" and parts(result)["launch"] == "SKIPPED"


async def test_install_only_when_the_hash_differs(tmp_path: Path) -> None:
    rig = Rig(tmp_path, f'app = "demo"\ncia = "{tmp_path / "app.cia"}"\n')
    await rig.run()
    await rig.run()
    assert rig.names().count("install") == 1  # the second reset saw the same hash
    rig.cia.write_bytes(b"cia-two")
    await rig.run()
    assert rig.names().count("install") == 2


async def test_failed_install_is_not_remembered(tmp_path: Path) -> None:
    rig = Rig(tmp_path, f'app = "demo"\ncia = "{tmp_path / "app.cia"}"\n')
    rig.outcome["install"] = failed(Reason.LINK_ERROR, "no")
    await rig.run()
    rig.outcome.clear()
    await rig.run()
    assert rig.names().count("install") == 2


async def test_extras_are_deleted_inside_the_granted_folder(tmp_path: Path) -> None:
    rig = Rig(tmp_path, f'app = "demo"\nsd = [{{local = "{tmp_path / "tree"}", console = "/3ds/demo/data"}}]\n', console={
        "/3ds/demo/data": [{"name": "a.bin", "is_dir": False}, {"name": "old.bin", "is_dir": False}, {"name": "keep", "is_dir": True},
                           {"name": "oldfolder", "is_dir": True}],
        "/3ds/demo/data/keep": [{"name": "stale", "is_dir": False}],
    })
    result = await rig.run()
    assert result.cls is ResultClass.OK, result.text
    removed = [c for c in rig.calls if c[0] == "rm"]
    assert sorted(removed) == sorted([("rm", "/3ds/demo/data/old.bin", False), ("rm", "/3ds/demo/data/oldfolder", True),
                                      ("rm", "/3ds/demo/data/keep/stale", False)])
    assert all(c[1].startswith("/3ds/demo/") for c in removed)


@pytest.mark.parametrize("bad", ["/3ds/demo/../other", "/3ds/other", "3ds/demo/data", "/3ds/demo/a//b", "/3ds/demo/./x", "/3ds/demonic"])
async def test_a_console_path_outside_the_granted_folder_or_with_dots_is_refused_with_nothing_sent(tmp_path: Path, bad: str) -> None:
    rig = Rig(tmp_path, f'app = "demo"\nsd = [{{local = "{tmp_path / "tree"}", console = "{bad}"}}]\n')
    result = await rig.run()
    assert result.cls is ResultClass.REFUSED and parts(result)["sd"] == "REFUSED"
    assert not {"tree_put", "ls", "rm"} & set(rig.names())


@pytest.mark.parametrize("name", ["..", "../../x", "a/b", "."])
async def test_a_listed_name_that_is_not_plain_is_refused_and_nothing_is_deleted(tmp_path: Path, name: str) -> None:
    rig = Rig(tmp_path, f'app = "demo"\nsd = [{{local = "{tmp_path / "tree"}", console = "/3ds/demo/data"}}]\n',
              console={"/3ds/demo/data": [{"name": "old.bin", "is_dir": False}, {"name": name, "is_dir": True}]})
    result = await rig.run()
    assert parts(result)["sd"] == "REFUSED" and result.reason is Reason.PATH_POLICY
    assert "rm" not in rig.names()


async def test_bad_profiles_are_refused(tmp_path: Path) -> None:
    rig = Rig(tmp_path, 'app = "demo"\nbogus = 1\n')
    assert (await rig.run()).reason is Reason.BAD_ARGUMENT
    assert (await rig.spec.fn(None, "../p")).reason is Reason.BAD_ARGUMENT
    assert (await rig.spec.fn(None, "missing")).reason is Reason.BAD_ARGUMENT
    assert rig.calls == []


def test_helpers(tmp_path: Path) -> None:
    assert under_granted("/3ds/demo", GRANTED) == "/3ds/demo" and under_granted("/3ds/demo/x/", GRANTED) == "/3ds/demo/x"
    assert under_granted("/3ds/demo/..", GRANTED) is None
    (tmp_path / "q.toml").write_text('app = "x"\nsave = {seq = 2}\n', encoding="utf-8")
    assert load_profile("q", tmp_path).save_seq == 2


def test_the_spec_row() -> None:
    spec = build_reset_tool(ResetDeps(*([None] * 10), granted=lambda: []))  # type: ignore[arg-type]
    assert spec.name == "n3ds_reset_to" and spec.needs_gdb and spec.requires_flag == "gdb_launch_vrun"
