"""KIT-PLAN R12: each kit tool's built ``ToolSpec`` equals its row of §5.4, parsed from the plan.

``MERGED_STEPS`` lists the steps whose lane has merged; every §5.4 row of a listed step must be built and must match
(a lane adds its steps in the commit that builds its tools). A built tool that has a row is checked whether or not its
step is listed. Fails the first time a merged lane forgets a tool, gives it another group, kind, ``needs_gdb`` or flag.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

import pytest
from mcp.server import MCPServer

from tests.kitplan import PLAN, Row, plan_rows, section
from tests.test_tool_groups import selection_for, wired
from threeds_mcp.server.groups import TOOL_GROUP
from threeds_mcp.server.registry import Registry
from threeds_mcp.server.spec import Kind, ToolSpec

# Step ids as §5.4's last column writes them (``K1``, ``K6-1``, ``K9b``, ...). A lane adds its own steps, one per line,
# in sorted order, so two lanes that merge in parallel do not conflict on one line.
# (A list inside, because an empty ``{}`` would be a dict; a lane writes ``"K1",`` on a line of its own.)
MERGED_STEPS: frozenset[str] = frozenset(
    [
        "K12",
        "K13",
        "K14",
        "K21",
        "K2",
        "K22",
        "K24",
        "K3",
        "K4a",
        "K6-1",
        "K6-2",
        "K7",
        "K8",
        "K9b",
        "K9c",
    ]
)

pytestmark = pytest.mark.anyio

KIND = {"C": Kind.CONSOLE, "L": Kind.LOCAL, "S": Kind.SAFETY}


def steps_of(row: Row) -> set[str]:
    return {s.strip() for s in row.step.split(",")}


def console_arg_landed(published: Mapping[str, set[str]]) -> bool:
    """``console`` is in ``n3ds_screenshot``'s published input schema (MC-1b1 gave every console tool the argument)."""
    return "console" in published.get("n3ds_screenshot", set())


def mismatches(
    rows: list[Row],
    specs: dict[str, ToolSpec],
    groups: dict[str, str],
    merged: frozenset[str],
    published: Mapping[str, set[str]] | None = None,
) -> list[str]:
    """Return one line per difference between the plan's rows and the built specs.

    ``published`` maps each tool to the argument names of its published input schema (what the AI sees). The ``console``
    column is checked only once ``n3ds_screenshot`` publishes ``console``; before MC-1b1 no tool does, so it is not.
    """
    check_console = published is not None and console_arg_landed(published)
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
        if check_console and published is not None and ("console" in published.get(row.tool, set())) != row.console:
            out.append(f"{row.tool}: publishes console {not row.console}, the plan says {row.console}")
    return out


def built_specs() -> dict[str, ToolSpec]:
    return dict(wired(selection_for("all"))._specs)  # noqa: SLF001


async def published_arguments(registry: Registry) -> dict[str, set[str]]:
    """The argument names of each built tool's published input schema, from the SDK server the registry would build."""
    server = MCPServer("kit-specs", log_level="WARNING")
    for spec in registry._specs.values():  # noqa: SLF001
        server.add_tool(registry._callable(spec), name=spec.name, description=spec.description or spec.fn.__doc__, structured_output=False)  # noqa: SLF001
    return {tool.name: set(tool.input_schema.get("properties", {})) for tool in await server.list_tools()}


@pytest.mark.notes
def test_the_parser_reads_the_plans_table():
    rows = plan_rows()
    # rev3 added six rows (K19's four, K20's two), all in group `all`, each taking console;
    # the port added five (K21, K9c, K22, K23, K24), all in `all`, two taking console
    assert len(rows) == 45 and len({r.tool for r in rows}) == 45
    counts = {g: sum(r.group == g for r in rows) for g in ("default", "all", "core")}
    assert counts == {"default": 5, "all": 36, "core": 4}
    assert sum(r.console for r in rows) == 36
    by = {r.tool: r for r in rows}
    assert by["n3ds_break"].requires_flag == "gdb_break" and by["n3ds_break"].needs_gdb
    assert by["n3ds_catch_end"].requires_flag is None and by["n3ds_catch_attach"].requires_flag == "gdb_attach"
    assert by["n3ds_run_diff"].gate == "L" and not by["n3ds_run_diff"].console
    assert by["n3ds_recipe_next"].group == "core" and not by["n3ds_recipe_next"].console
    text = PLAN.read_text(encoding="utf-8")
    assert "34 new tools" in section(text, "### 5.4 ")


@pytest.mark.notes
async def test_kit_specs_match_plan():
    registry = wired(selection_for("all"))
    published = await published_arguments(registry)
    assert "n3ds_screenshot" in published, "the detection reads n3ds_screenshot's schema, so it must be built"
    found = mismatches(plan_rows(), dict(registry._specs), {k: v.value for k, v in TOOL_GROUP.items()}, MERGED_STEPS, published)  # noqa: SLF001
    assert not found, found


@pytest.mark.notes
def test_every_built_kit_tool_has_a_group_entry():
    """A lane that builds a kit tool also adds its ``TOOL_GROUP`` entry (R12); a plan row with no entry is a step not merged."""
    for row in plan_rows():
        if row.tool in built_specs():
            assert row.tool in TOOL_GROUP, row.tool


def noop(*_args, **_kwargs):
    return None


@pytest.mark.notes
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


@pytest.mark.notes
def test_the_console_column_is_checked_only_once_screenshot_publishes_console():
    rows = [r for r in plan_rows() if r.tool in {"n3ds_break", "n3ds_run_diff"}]
    specs = {
        "n3ds_break": ToolSpec("n3ds_break", noop, Kind.CONSOLE, needs_gdb=True, requires_flag="gdb_break"),
        "n3ds_run_diff": ToolSpec("n3ds_run_diff", noop, Kind.LOCAL),
    }
    groups = {"n3ds_break": "all", "n3ds_run_diff": "default"}
    before = {"n3ds_screenshot": {"name"}, "n3ds_break": set(), "n3ds_run_diff": set()}
    assert not console_arg_landed(before)
    assert mismatches(rows, specs, groups, frozenset(), before) == []  # no kit tool takes console yet: unchecked
    after = {"n3ds_screenshot": {"name", "console"}, "n3ds_break": set(), "n3ds_run_diff": set()}
    assert console_arg_landed(after)
    found = mismatches(rows, specs, groups, frozenset(), after)
    assert found == ["n3ds_break: publishes console False, the plan says True"]
    after["n3ds_break"] = {"console"}
    assert mismatches(rows, specs, groups, frozenset(), after) == []
