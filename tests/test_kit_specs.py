"""KIT-PLAN R12: each kit tool's built ``ToolSpec`` equals its row of §5.4, parsed from the plan.

``MERGED_STEPS`` lists the steps whose lane has merged; every §5.4 row of a listed step must be built and must match
(a lane adds its steps in the commit that builds its tools). A built tool that has a row is checked whether or not its
step is listed. Fails the first time a merged lane forgets a tool, gives it another group, kind, ``needs_gdb`` or flag.
"""

from __future__ import annotations

import inspect
import re

from tests.kitplan import PLAN, Row, plan_rows, section
from tests.test_tool_groups import selection_for, wired
from threeds_mcp.server.groups import TOOL_GROUP
from threeds_mcp.server.spec import Kind, ToolSpec

MERGED_STEPS: frozenset[str] = frozenset()
"""Step ids as §5.4's last column writes them (``K1``, ``K6-1``, ``K9b``, ...); a lane adds its own."""

CONSOLE_ARG_LANDED = False
"""MC-1b1 gives every console tool the ``console`` argument; until then no kit tool takes it, so that column is not checked."""

KIND = {"C": Kind.CONSOLE, "L": Kind.LOCAL}


def steps_of(row: Row) -> set[str]:
    return {s.strip() for s in row.step.split(",")}


def mismatches(rows: list[Row], specs: dict[str, ToolSpec], groups: dict[str, str], merged: frozenset[str]) -> list[str]:
    """Return one line per difference between the plan's rows and the built specs."""
    out = []
    for row in rows:
        spec = specs.get(row.tool)
        if spec is None:
            if steps_of(row) & merged:
                out.append(f"{row.tool}: its step is merged but the tool is not built")
            continue
        if groups.get(row.tool) != row.group:
            out.append(f"{row.tool}: group {groups.get(row.tool)!r}, the plan says {row.group!r}")
        if spec.kind is not KIND[row.gate]:
            out.append(f"{row.tool}: kind {spec.kind.value}, the plan says {row.gate}")
        if spec.needs_gdb != row.needs_gdb:
            out.append(f"{row.tool}: needs_gdb {spec.needs_gdb}, the plan says {row.needs_gdb}")
        flags = spec.required_flags
        if flags != ((row.requires_flag,) if row.requires_flag else ()):
            out.append(f"{row.tool}: requires_flag {flags}, the plan says {row.requires_flag}")
        if CONSOLE_ARG_LANDED and ("console" in inspect.signature(spec.fn).parameters) != row.console:
            out.append(f"{row.tool}: takes console {not row.console}, the plan says {row.console}")
    return out


def built_specs() -> dict[str, ToolSpec]:
    return dict(wired(selection_for("all"))._specs)  # noqa: SLF001


def test_the_parser_reads_the_plans_table():
    rows = plan_rows()
    assert len(rows) == 34 and len({r.tool for r in rows}) == 34
    counts = {g: sum(r.group == g for r in rows) for g in ("default", "all", "core")}
    assert counts == {"default": 5, "all": 25, "core": 4}
    assert sum(r.console for r in rows) == 28
    by = {r.tool: r for r in rows}
    assert by["n3ds_break"].requires_flag == "gdb_break" and by["n3ds_break"].needs_gdb
    assert by["n3ds_catch_end"].requires_flag is None and by["n3ds_catch_attach"].requires_flag == "gdb_attach"
    assert by["n3ds_run_diff"].gate == "L" and not by["n3ds_run_diff"].console
    assert by["n3ds_recipe_next"].group == "core" and not by["n3ds_recipe_next"].console
    text = PLAN.read_text(encoding="utf-8")
    assert "34 new tools" in section(text, "### 5.4 ")


def test_kit_specs_match_plan():
    found = mismatches(plan_rows(), built_specs(), {k: v.value for k, v in TOOL_GROUP.items()}, MERGED_STEPS)
    assert not found, found


def test_every_kit_row_of_a_step_with_a_group_entry_is_in_the_table():
    """A lane that builds a kit tool also adds its ``TOOL_GROUP`` entry (R12); a plan row with no entry is a step not merged."""
    for row in plan_rows():
        if row.tool in built_specs():
            assert row.tool in TOOL_GROUP, row.tool


def noop(*_args, **_kwargs):
    return None


def test_the_check_fails_on_each_kind_of_difference():
    rows = [r for r in plan_rows() if r.tool in {"n3ds_break", "n3ds_run_diff", "n3ds_catch_log"}]
    groups = {"n3ds_break": "all", "n3ds_run_diff": "default", "n3ds_catch_log": "default"}
    good = {
        "n3ds_break": ToolSpec("n3ds_break", noop, Kind.CONSOLE, needs_gdb=True, requires_flag="gdb_break"),
        "n3ds_run_diff": ToolSpec("n3ds_run_diff", noop, Kind.LOCAL),
        "n3ds_catch_log": ToolSpec("n3ds_catch_log", noop, Kind.CONSOLE, needs_gdb=True),
    }
    assert mismatches(rows, good, groups, frozenset({"K6-2", "K8", "K1"})) == []
    assert mismatches(rows, {}, groups, frozenset({"K8"})) == ["n3ds_run_diff: its step is merged but the tool is not built"]
    assert mismatches(rows, {}, groups, frozenset()) == []  # nothing merged, nothing built: nothing to say
    bad = dict(good)
    bad["n3ds_break"] = ToolSpec("n3ds_break", noop, Kind.CONSOLE, needs_gdb=True)  # flag forgotten
    bad["n3ds_run_diff"] = ToolSpec("n3ds_run_diff", noop, Kind.CONSOLE)  # wrong kind
    bad["n3ds_catch_log"] = ToolSpec("n3ds_catch_log", noop, Kind.CONSOLE)  # needs_gdb forgotten
    found = mismatches(rows, bad, {**groups, "n3ds_catch_log": "all"}, frozenset())
    assert len(found) == 4 and re.search("requires_flag", " ".join(found)) and "group" in " ".join(found)
