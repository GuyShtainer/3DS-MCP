"""K12: ``n3ds_reset_to`` (KIT-PLAN section 2.K12): the parts, their kinds, the granted-folder wall, ``app_running`` and the uncaught launch."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from threeds_mcp.install.link_tools import APP_UNREPORTED_TEXT
from threeds_mcp.reset_to import RESET_UNREPORTED_STEP, ResetDeps, build_reset_tool, load_profile, under_granted
from threeds_mcp.server.results import Failed, Reason, Refused, ResultClass, ToolResult, Unknown, failed, ok, refused, unknown

pytestmark = pytest.mark.anyio

GRANTED = ["/3ds/demo"]


class Rig:
    """Fake deps that record every call; ``outcome[part]`` replaces a part's answer."""

    def __init__(self, tmp_path: Path, profile: str, *, running: bool = False, held: ToolResult | None = None,
                 console: dict[str, list[dict[str, Any]]] | None = None, save: bool = False, stops_app: bool = False) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.closed: list[bool] = []  # apps_closed of each install call
        self.outcome: dict[str, ToolResult] = {}
        self.console = console or {}
        profiles = self.profiles = tmp_path / "profiles"
        profiles.mkdir()
        (profiles / "p.toml").write_text(profile, encoding="utf-8")
        self.stops_app, self.vanish, self.running_check_raises = stops_app, False, False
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
        if self.running_check_raises and self.names().count("is_running") > 1:
            raise OSError("the process list is unreachable")
        return self.running

    async def reboot(self, session: Any, force: bool) -> ToolResult:
        self.calls.append(("reboot", force))
        if self.stops_app:
            self.running = False
        return self.answer("reboot")

    async def install(self, session: Any, path: str, app: str, apps_closed: bool) -> ToolResult:
        self.calls.append(("install", path, app))
        self.closed.append(apps_closed)
        return self.answer("install")

    async def save(self, session: Any, app: str, seq: int) -> ToolResult:
        self.calls.append(("save", app, seq))
        return self.answer("save")

    async def tree_put(self, session: Any, local: str, path: str) -> ToolResult:
        self.calls.append(("tree_put", local, path))
        if self.vanish:
            shutil.rmtree(local)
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

    async def run(self, name: str = "p") -> ToolResult:
        return await self.spec.fn(None, name)

    def profile(self, name: str, text: str) -> None:
        (self.profiles / f"{name}.toml").write_text(text, encoding="utf-8")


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


async def test_a_held_bulk_lock_refuses_the_reset_before_any_part(tmp_path: Path) -> None:
    from threeds_mcp.server.budgets import bulk_lock  # MC-1b2: one bulk job at a time across all consoles

    rig = Rig(tmp_path, full(tmp_path), save=True)
    with bulk_lock("n2", "n3ds_tree_put"):
        result = await rig.run()
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.BULK_BUSY
    assert rig.names() == ["is_running"]  # only the read-only check ran; no part was sent
    assert (await rig.run()).cls is ResultClass.OK  # the lock is free again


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
    assert result.cls is ResultClass.FAILED and result.reason is Reason.RESET_PART_FAILED  # S3: parts ran, so FAILED naming the refused part
    assert "save was refused" in result.text and "kit app" in result.text
    kinds = parts(result)
    assert kinds["save"] == "REFUSED" and kinds["launch"] == "OK" and kinds["time"] == "OK" and kinds["install"] == "OK"
    assert "save" not in rig.names()


async def test_time_part_refused_without_k9b(tmp_path: Path) -> None:
    rig = Rig(tmp_path, 'app = "demo"\ntime_offset_ms = 1000\n')
    rig.outcome["time"] = refused(Reason.PROBE_ABI, "the app is below ABI 1.2")
    result = await rig.run()
    assert result.cls is ResultClass.FAILED and result.reason is Reason.RESET_PART_FAILED and "time was refused" in result.text
    assert parts(result) == {"launch": "OK", "time": "REFUSED"}


async def test_refused_comes_back_only_when_no_part_ran(tmp_path: Path) -> None:
    rig = Rig(tmp_path, 'app = "demo"\n')
    rig.outcome["launch"] = refused(Reason.PROBE_ABI, "no launch for this app")
    result = await rig.run()
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.PROBE_ABI
    assert parts(result) == {"launch": "REFUSED"}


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
    assert result.cls is ResultClass.FAILED and parts(result)["sd"] == "REFUSED"  # S3: launch ran, so the call is FAILED naming sd
    assert not {"tree_put", "ls", "rm"} & set(rig.names())


@pytest.mark.parametrize("name", ["..", "../../x", "a/b", "."])
async def test_a_listed_name_that_is_not_plain_is_refused_and_nothing_is_deleted(tmp_path: Path, name: str) -> None:
    rig = Rig(tmp_path, f'app = "demo"\nsd = [{{local = "{tmp_path / "tree"}", console = "/3ds/demo/data"}}]\n',
              console={"/3ds/demo/data": [{"name": "old.bin", "is_dir": False}, {"name": name, "is_dir": True}]})
    result = await rig.run()
    assert parts(result)["sd"] == "REFUSED" and result.data["parts"][0]["reason"] == "path_policy"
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
    assert spec.name == "n3ds_reset_to" and spec.needs_gdb and spec.requires_flag == "link_launch_app"


# ---------------------------------------------------------------- the fix round (as-built review)
async def test_b1_extras_compare_names_without_case_as_tree_put_does(tmp_path: Path) -> None:
    local = tmp_path / "cased"
    (local / "saves").mkdir(parents=True)
    (local / "saves" / "slot.bin").write_bytes(b"1")
    (local / "save.dat").write_bytes(b"1")
    rig = Rig(tmp_path, f'app = "demo"\nsd = [{{local = "{local}", console = "/3ds/demo/data"}}]\n', console={
        "/3ds/demo/data": [{"name": "Save.DAT", "is_dir": False}, {"name": "SAVES", "is_dir": True}],
        "/3ds/demo/data/SAVES": [{"name": "SLOT.BIN", "is_dir": False}],
    })
    result = await rig.run()
    assert result.cls is ResultClass.OK, result.text
    assert "rm" not in rig.names()  # the card holds the same names in other case: nothing is an extra
    assert ("ls", "/3ds/demo/data/SAVES") in rig.calls  # the folder was still walked, under its local name


async def test_s1_the_install_record_belongs_to_the_app_not_to_the_profile_name(tmp_path: Path) -> None:
    rig = Rig(tmp_path, f'app = "demo"\ncia = "{tmp_path / "app.cia"}"\n')
    other = tmp_path / "other.cia"
    other.write_bytes(b"cia-two")
    rig.profile("q", f'app = "demo"\ncia = "{other}"\n')
    await rig.run("p")
    await rig.run("q")
    await rig.run("p")  # the console now holds q's cia, so p's must go in again
    assert rig.names().count("install") == 3


async def test_s1_a_failed_install_clears_the_record_before_it(tmp_path: Path) -> None:
    rig = Rig(tmp_path, f'app = "demo"\ncia = "{tmp_path / "app.cia"}"\n')
    await rig.run()  # records the hash of cia-one
    rig.cia.write_bytes(b"cia-two")
    rig.outcome["install"] = failed(Reason.LINK_ERROR, "half-way")
    await rig.run()  # the old record must not survive an attempt that may have replaced the title
    rig.cia.write_bytes(b"cia-one")
    rig.outcome.clear()
    await rig.run()
    assert rig.names().count("install") == 3


@pytest.mark.parametrize(("reboot_first", "reboot_ok", "told"), [(True, True, True), (True, False, False), (False, True, False)])
async def test_the_install_is_told_no_app_is_open_only_after_a_reboot_that_ended_ok(tmp_path: Path, reboot_first, reboot_ok, told) -> None:
    rig = Rig(tmp_path, f'app = "demo"\ncia = "{tmp_path / "app.cia"}"\nreboot_first = {str(reboot_first).lower()}\n')
    if not reboot_ok:
        rig.outcome["reboot"] = failed(Reason.LINK_ERROR, "did not come back")
    if not told:
        rig.outcome["install"] = refused(Reason.APP_RUNNING, APP_UNREPORTED_TEXT)
    result = await rig.run()
    assert rig.closed == [told]
    assert (RESET_UNREPORTED_STEP in str(result.data["parts"])) is not told


async def test_s1_the_record_is_keyed_by_the_install_key(tmp_path: Path) -> None:
    rig = Rig(tmp_path, f'app = "demo"\ncia = "{tmp_path / "app.cia"}"\n')
    key = ["console-a"]
    rig.deps.install_key = lambda app: key[0]
    await rig.run()
    await rig.run()
    assert rig.names().count("install") == 1
    key[0] = "console-b"  # another console: the record does not carry over
    await rig.run()
    assert rig.names().count("install") == 2


async def test_s2_a_failed_reboot_with_the_app_still_running_skips_install_and_sd(tmp_path: Path) -> None:
    rig = Rig(tmp_path, full(tmp_path).replace("save = 3\n", ""), running=True)
    rig.outcome["reboot"] = failed(Reason.LINK_ERROR, "the reboot was refused by the console")
    result = await rig.run()
    assert not {"install", "tree_put", "rm"} & set(rig.names())
    kinds = parts(result)
    assert kinds["install"] == "SKIPPED" and kinds["sd"] == "SKIPPED" and kinds["reboot"] == "FAILED"
    assert result.cls is ResultClass.FAILED


async def test_s2_a_failed_reboot_with_the_app_gone_goes_on(tmp_path: Path) -> None:
    rig = Rig(tmp_path, full(tmp_path).replace("save = 3\n", ""), running=True, stops_app=True)
    rig.outcome["reboot"] = failed(Reason.LINK_ERROR, "late answer")
    await rig.run()
    assert "install" in rig.names() and "tree_put" in rig.names()


async def test_s2_an_unsure_recheck_counts_as_running(tmp_path: Path) -> None:
    rig = Rig(tmp_path, full(tmp_path).replace("save = 3\n", ""), running=True, stops_app=True)
    rig.running_check_raises = True
    rig.outcome["reboot"] = failed(Reason.LINK_ERROR, "late answer")
    await rig.run()
    assert not {"install", "tree_put"} & set(rig.names())


async def test_s4_bad_profile_and_live_catch_are_precheck_refusals_with_zero_packets(tmp_path: Path) -> None:
    rig = Rig(tmp_path, 'app = "demo"\n')
    with pytest.raises(Refused) as bad:
        rig.spec.precheck({"profile": "../x"})  # type: ignore[misc]
    assert bad.value.reason is Reason.BAD_ARGUMENT
    with pytest.raises(Refused):
        rig.spec.precheck({"profile": "nope"})  # type: ignore[misc]
    rig.held = refused(Reason.CATCH_LIVE, "a catch run holds it")
    with pytest.raises(Refused) as held:
        rig.spec.precheck({"profile": "p"})  # type: ignore[misc]
    assert held.value.reason is Reason.CATCH_LIVE
    assert rig.calls == []


async def test_s4_through_the_real_gate_a_bad_profile_name_sends_nothing(tmp_path: Path) -> None:
    from tests.server_helpers import build  # noqa: PLC0415
    from tests.test_wiring_app import CLEARED  # noqa: PLC0415

    rig = Rig(tmp_path, 'app = "demo"\n')
    harness = build(calibration_body=f"[flags.link_launch_app]\non = true\n{CLEARED}\n", specs=[rig.spec])
    text = await harness.text("n3ds_reset_to", profile="../x")
    assert "REFUSED" in text and "bad_argument" in text, text
    assert harness.rig.gdb.checks == 0 and harness.rig.gdb.reads == [] and rig.calls == []  # check 7 never ran: no packet at all


async def test_s6_the_budget_is_built_from_the_profiles_planned_parts(tmp_path: Path) -> None:
    small = Rig(tmp_path, 'app = "demo"\n')
    small.profile("big", full(tmp_path))
    budget = small.spec.budget
    assert callable(budget)
    little, big = budget({"profile": "p"}), budget({"profile": "big"})
    assert little.deadline_s < 120.0 and big.deadline_s > 1800.0  # launch only is short; reboot, install, save, sd and time add up
    assert big.lease_required_s > big.deadline_s
    small.profile("inst", f'app = "demo"\ncia = "{tmp_path / "app.cia"}"\n')
    assert budget({"profile": "inst"}).deadline_s == little.deadline_s + 900.0
    assert budget({"profile": "missing"}).deadline_s <= 60.0  # an unreadable profile is refused by the precheck; its budget stays small


async def test_n2_a_part_that_raises_unknown_keeps_the_rows_already_gathered(tmp_path: Path) -> None:
    rig = Rig(tmp_path, full(tmp_path).replace("save = 3\n", ""))

    async def boom(session: Any, path: str, app: str, apps_closed: bool) -> ToolResult:
        raise Unknown(Reason.LINK_UNSETTLED, "the install is not proven")

    rig.deps.install = boom
    result = await rig.run()
    assert result.cls is ResultClass.UNKNOWN and result.latch
    assert parts(result)["reboot"] == "OK" and parts(result)["install"] == "UNKNOWN" and parts(result)["sd"] == "SKIPPED"


async def test_n2_a_part_that_raises_failed_keeps_the_rows_and_the_rest_runs(tmp_path: Path) -> None:
    rig = Rig(tmp_path, 'app = "demo"\ntime_offset_ms = 5\n')

    async def boom(session: Any, app: str, catch: bool) -> ToolResult:
        raise Failed(Reason.LINK_ERROR, "launch broke")

    rig.deps.launch = boom
    result = await rig.run()
    assert result.cls is ResultClass.FAILED and result.reason is Reason.RESET_PART_FAILED
    assert parts(result) == {"launch": "FAILED", "time": "OK"}


async def test_n3_a_raised_refusal_does_not_repeat_the_reason_in_its_text(tmp_path: Path) -> None:
    rig = Rig(tmp_path, 'app = "demo"\n')

    async def boom(session: Any, app: str, catch: bool) -> ToolResult:
        raise Refused(Reason.BAD_ARGUMENT, "no such app here")

    rig.deps.launch = boom
    result = await rig.run()
    row = result.data["parts"][0]
    assert row["text"].startswith("no such app here") and "bad_argument:" not in row["text"]


async def test_n5_every_pair_is_judged_before_the_first_copy(tmp_path: Path) -> None:
    rig = Rig(tmp_path, f'app = "demo"\nsd = [{{local = "{tmp_path / "tree"}", console = "/3ds/demo/a"}}, '
                        f'{{local = "{tmp_path / "tree"}", console = "/3ds/other"}}]\n')
    result = await rig.run()
    assert parts(result)["sd"] == "REFUSED"
    assert "tree_put" not in rig.names()  # the second pair is bad, so the first was not copied either


async def test_n6_an_unreadable_local_folder_deletes_nothing(tmp_path: Path) -> None:
    rig = Rig(tmp_path, f'app = "demo"\nsd = [{{local = "{tmp_path / "tree"}", console = "/3ds/demo/data"}}]\n',
              console={"/3ds/demo/data": [{"name": "old.bin", "is_dir": False}]})
    rig.vanish = True  # the local folder cannot be listed any more when the extras walk looks at it
    result = await rig.run()
    assert "rm" not in rig.names()
    assert parts(result)["sd"] == "REFUSED" and "cannot be listed" in result.data["parts"][0]["text"]


def test_n8_the_docstring_says_a_forced_reboot_ends_the_app_without_saving(tmp_path: Path) -> None:
    spec = Rig(tmp_path, 'app = "demo"\n').spec
    assert "without saving" in spec.description
