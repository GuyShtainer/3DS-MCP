"""MC-1-FIX S5 and S7: the job tools find the slot that holds the job, and the recipe step tools take ``console`` and refuse
``CONSOLE_REQUIRED`` when two recipe runs are open. Made-up ids and job names; the fakes are those of the dispatcher tests."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.test_mc1b1_dispatch import dispatcher, spec_of
from threeds_mcp.server.results import Reason, ResultClass
from threeds_mcp.server.spec import Kind

pytestmark = pytest.mark.anyio


def holding(d, cid: str, *job_ids: str) -> None:
    """Make ``cid``'s folder-copy registry hold ``job_ids`` (the newest is the last)."""
    held = list(job_ids)
    d.slots[cid].wiring.jobs = SimpleNamespace(get=lambda jid, held=held: (jid if jid in held else None) if jid else (held[-1] if held else None))


def called(d) -> list[str]:
    return [cid for cid, slot in d.slots.items() if slot.registry.calls]


# ------------------------------------------------------------------------------------------------ S5
async def test_job_cancel_and_status_find_the_slot_that_holds_the_job_id():
    for tool in ("n3ds_job_cancel", "n3ds_job_status"):
        d = dispatcher(("n1", "n2"))
        holding(d, "n2", "tree-n2-a")
        holding(d, "n1", "tree-n1-a")
        got = await d.call(spec_of(tool, Kind.LOCAL), {"job_id": "tree-n2-a"}, None, "u")
        assert got.cls is ResultClass.OK and got.data["console"] == "n2" and called(d) == ["n2"], tool


async def test_a_job_tool_with_an_unknown_id_or_two_newest_jobs_is_refused_and_a_named_console_wins():
    d = dispatcher(("n1", "n2"))
    holding(d, "n1", "tree-1")
    holding(d, "n2", "tree-2")
    none = await d.call(spec_of("n3ds_job_cancel", Kind.LOCAL), {"job_id": "tree-zz"}, None, "u")
    assert none.cls is ResultClass.REFUSED and none.reason is Reason.BAD_ARGUMENT and called(d) == []
    both = await d.call(spec_of("n3ds_job_status", Kind.LOCAL), {}, None, "u")  # no id: the newest of which console?
    assert both.reason is Reason.CONSOLE_REQUIRED and called(d) == []
    named = await d.call(spec_of("n3ds_job_status", Kind.LOCAL), {}, "n1", "u")
    assert named.cls is ResultClass.OK and called(d) == ["n1"]


async def test_the_job_tools_carry_the_console_argument():
    d = dispatcher(("n1", "n2"))
    assert d.takes_console(spec_of("n3ds_job_cancel", Kind.LOCAL)) and d.takes_console(spec_of("n3ds_job_status", Kind.LOCAL))


async def test_with_one_console_a_job_tool_goes_to_it_whatever_the_id():
    d = dispatcher(("n1",))
    got = await d.call(spec_of("n3ds_job_status", Kind.LOCAL), {"job_id": "tree-x"}, None, "u")
    assert got.cls is ResultClass.OK and called(d) == ["n1"] and "console" not in got.data


# ------------------------------------------------------------------------------------------------ S7
async def test_two_open_recipe_runs_refuse_console_required_and_a_named_console_steps_its_own():
    for tool, kind in (("n3ds_recipe_next", Kind.CONSOLE), ("n3ds_recipe_end", Kind.SAFETY)):
        d = dispatcher(("n1", "n2"), open_run=("n1", "n2"))
        got = await d.call(spec_of(tool, kind), {}, None, "u")
        assert got.reason is Reason.CONSOLE_REQUIRED and "n1" in got.text and "n2" in got.text and called(d) == [], tool
        second = await d.call(spec_of(tool, kind), {}, "n2", "u")
        assert second.cls is ResultClass.OK and second.data["console"] == "n2" and called(d) == ["n2"], tool
        assert d.takes_console(spec_of(tool, kind))


async def test_one_open_recipe_run_still_needs_no_console_argument():
    d = dispatcher(("n1", "n2"), open_run=("n2",))
    got = await d.call(spec_of("n3ds_recipe_next", Kind.CONSOLE), {}, None, "u")
    assert got.cls is ResultClass.OK and got.data["console"] == "n2"


# ---------------------------------------------------------------- S3: calibration is per console (MULTI-CONSOLE 2.1)
def test_s3_a_second_console_runs_on_defaults_while_the_first_has_flags_on(isolated_env):
    from threeds_mcp.calibration import calibration_path, load_calibration
    from threeds_mcp.config import console_state_dir, state_dir
    from threeds_mcp.server.calaccept import is_accepted, record_acceptance
    from threeds_mcp.server.wiring import build_wiring

    from tests.test_wiring_app import CLEARED

    flags = "".join(f"[flags.{flag}]\non = true\n{CLEARED}\n" for flag in ("gdb_attach", "gdb_kill"))
    state_dir().mkdir(parents=True, exist_ok=True)
    (state_dir() / "calibration.toml").write_text(flags, encoding="utf-8")
    first = load_calibration(calibration_path("n1"))
    record_acceptance(first, state_dir())
    assert calibration_path("n1") == state_dir() / "calibration.toml"
    assert calibration_path("n2") == console_state_dir("n2") / "calibration.toml"

    async def no_neutral() -> int:
        return 0

    from threeds_mcp.config import ConsoleConfig, console_toml_path, write_console_config

    for cid, host in (("n1", "127.0.0.1"), ("n2", "127.0.0.2")):  # both consoles have a host, so neither is inert for that reason
        write_console_config(ConsoleConfig(host, "L+Y"), console_toml_path(cid))
    n2 = build_wiring(neutral=no_neutral, console_id="n2")
    assert n2.console.calibration.path == calibration_path("n2")
    assert not n2.console.calibration.flag("gdb_attach")  # defaults, not n1's flags
    assert not n2.console.calibration.inert  # no file there: the defaults with every flag off (MC-NOW lane 1)
    assert is_accepted(n2.console.calibration, console_state_dir("n2")) is True  # nothing to accept
    assert is_accepted(first, state_dir()) is True  # n1's acceptance record stays n1's
    n1 = build_wiring(neutral=no_neutral, console_id="n1")
    assert n1.console.calibration.flag("gdb_attach")
