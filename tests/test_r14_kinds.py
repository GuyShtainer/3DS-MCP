"""R14 (f), K7-0's half (KIT-PLAN 2822): tools/r14_kinds.txt holds exactly the rev3 kinds of Phase 4's step table.

The step table is the block between the step-table markers in docs/phase4/PLAN.md section 4.6; its R14 column says
`rev3` for each kind tools/r14_recipes.py must treat as rev3, and `—` for every other kind (any other cell fails, so a
typo never drops a kind). The kinds file is what public_check.sh's (f) check reads; an entry ending in "*" is a prefix
("mem_*"), matched as tools/r14_recipes.py matches it. While the file is empty every recipe would pass that check, so an
empty file fails here, and tools/r14_recipes.py --recipes fails closed on it too.

Plan v5 (review 3 S8, N2): a rev3 tool may not hide behind a kind whose R14 cell is `—` (v4's `save_copy via = "kit"`
read a listed title through `n3ds_kit_save`; v5 gives it its own kind, `kit_save`), and once K7-1 ships
threeds_mcp/recipes/steps.py, its STEP_TYPES holds every kind of the table and its rev3 flags agree with the file.
"""

import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
PLAN = ROOT / "docs" / "phase4" / "PLAN.md"
KINDS = ROOT / "tools" / "r14_kinds.txt"
HELPER = ROOT / "tools" / "r14_recipes.py"
BEGIN, END = "<!-- step-table:begin -->", "<!-- step-table:end -->"
# R15 IP4's pattern (KIT-PLAN 1288-1300): no step goes online, so no kind may name a network session, trade or match.
ONLINE = re.compile(r"online|multiplayer|matchmak|trade|leaderboard|netplay|friend", re.IGNORECASE)
CELL_SPLIT = re.compile(r"(?<!\\)\|")  # a table cell may hold an escaped "\|"
R14_CELLS = ("rev3", "—")  # the only two values an R14 cell may hold
# r14_recipes.py also reads every "kind" and "op" value, so a listed kind must not equal a value a step key takes
# (n3ds_watchpoint's kinds) or an input kind; either would make an ordinary recipe rev3 by accident.
KEY_VALUES = {"write", "read", "access", "cia", "build_id", "run", "text"}
# A tool name in a Tool(s) cell: a backtick, then n3ds_ and the name (a call's arguments may follow).
TOOL_NAME = re.compile(r"`(n3ds_[a-z0-9_]+)")


def rev3_tools(rows: dict[str, dict[str, str]]) -> set[str]:
    """The tools that act on or read a title we may not own (R14's rev3 cases): every tool a rev3 row's Tool(s) cell
    names (plan v6, review 4 N8). A non-rev3 row that names one of them is an error."""
    return {name for row in rows.values() if row["R14"] == "rev3" for name in TOOL_NAME.findall(row["Tool(s)"])}


def _helper():
    spec = importlib.util.spec_from_file_location("r14_recipes_under_test", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


IS_REV3 = _helper().is_rev3  # the one matcher: an exact name, or a "prefix*" entry


def table_rows(plan_text: str) -> dict[str, dict[str, str]]:
    """Map each kind of the step table to its cells, by column name."""
    if BEGIN not in plan_text or END not in plan_text:
        raise AssertionError("docs/phase4/PLAN.md has no step-table markers")
    block = plan_text.split(BEGIN, 1)[1].split(END, 1)[0]
    lines = [line for line in block.splitlines() if line.startswith("|")]
    header = [cell.strip() for cell in CELL_SPLIT.split(lines[0])[1:-1]]
    for column in ("`do`", "Tool(s)", "R14"):
        if column not in header:
            raise AssertionError(f"the step table has no {column} column")
    rows: dict[str, dict[str, str]] = {}
    for line in lines[2:]:
        cells = [cell.strip() for cell in CELL_SPLIT.split(line)[1:-1]]
        if len(cells) != len(header):
            raise AssertionError(f"a step-table row has {len(cells)} cells, the header {len(header)}: {line[:60]}")
        kind = cells[0].strip("`")
        if kind in rows:
            raise AssertionError(f"kind {kind!r} has two rows in the step table")
        rows[kind] = dict(zip(header, cells))
    return rows


def listed_kinds(kinds_text: str) -> list[str]:
    """The kinds file's entries: one per line, "#" starts a comment."""
    entries = (line.split("#", 1)[0].strip() for line in kinds_text.splitlines())
    return [entry for entry in entries if entry]


def problems(plan_text: str, kinds_text: str) -> list[str]:
    """Every way the kinds file and the step table disagree; empty when they agree."""
    rows = table_rows(plan_text)
    found = [f"kind {kind!r} has R14 cell {row['R14']!r}; it must be one of {R14_CELLS}"
             for kind, row in rows.items() if row["R14"] not in R14_CELLS]
    rev3 = {kind for kind, row in rows.items() if row["R14"] == "rev3"}
    tools = rev3_tools(rows)
    found += [f"kind {kind!r} calls a rev3 tool ({', '.join(sorted(hits))}) but is not rev3"
              for kind, row in rows.items() if kind not in rev3
              for hits in [set(TOOL_NAME.findall(row["Tool(s)"])) & tools] if hits]
    if rev3 and not tools:
        found.append("no rev3 row of the step table names a tool, so no plain kind can be checked against them")
    listed = listed_kinds(kinds_text)
    if not rev3:
        found.append("the step table marks no kind rev3")
    if not listed:
        found.append("tools/r14_kinds.txt is empty, so R14 (f) passes every recipe")
    found += [f"rev3 kind {kind!r} is missing from tools/r14_kinds.txt"
              for kind in sorted(rev3) if not IS_REV3(kind, listed)]
    for entry in listed:
        hits = {kind for kind in rows if IS_REV3(kind, [entry])}
        if not hits & rev3:
            found.append(f"tools/r14_kinds.txt lists {entry!r}, which matches no rev3 kind of the step table")
        found += [f"tools/r14_kinds.txt entry {entry!r} makes the non-rev3 kind {kind!r} rev3"
                  for kind in sorted(hits - rev3)]
        if ONLINE.search(entry):
            found.append(f"{entry!r} matches the online pattern")
        found += [f"{entry!r} matches the key value {value!r} r14_recipes.py also reads"
                  for value in sorted(KEY_VALUES) if IS_REV3(value, [entry])]
    found += [f"{entry!r} is listed twice" for entry in sorted(set(listed)) if listed.count(entry) > 1]
    found += [f"step kind {kind!r} matches the online pattern" for kind in rows if ONLINE.search(kind)]
    return found


def code_problems(plan_text: str, kinds_text: str, step_types) -> list[str]:
    """Once K7-1 is built: STEP_TYPES holds exactly the table's kinds, and its rev3 flags are the kinds file's."""
    rows = table_rows(plan_text)
    listed = listed_kinds(kinds_text)
    found = [f"STEP_TYPES has {kind!r}, which has no step-table row" for kind in sorted(set(step_types) - set(rows))]
    found += [f"the step table has {kind!r}, which STEP_TYPES lacks" for kind in sorted(set(rows) - set(step_types))]
    found += [f"STEP_TYPES[{kind!r}].rev3 is {step.rev3}, the kinds file says {IS_REV3(kind, listed)}"
              for kind, step in sorted(step_types.items()) if bool(step.rev3) != IS_REV3(kind, listed)]
    return found


def _plan() -> str:
    return PLAN.read_text(encoding="utf-8")


def _kinds() -> str:
    return KINDS.read_text(encoding="utf-8")


def _row_line(plan_text: str, kind: str) -> str:
    return next(line for line in plan_text.splitlines() if line.startswith(f"| `{kind}` |"))


def _with_r14_cell(plan_text: str, kind: str, cell: str) -> str:
    """A copy of the plan whose row for ``kind`` has ``cell`` in the R14 column."""
    line = _row_line(plan_text, kind)
    cells = CELL_SPLIT.split(line)
    header = [c.strip() for c in CELL_SPLIT.split(plan_text.split(BEGIN, 1)[1].splitlines()[1])]
    cells[header.index("R14")] = f" {cell} "
    return plan_text.replace(line, "|".join(cells), 1)


@pytest.mark.notes
def test_kinds_file_holds_the_step_tables_rev3_kinds():
    assert problems(_plan(), _kinds()) == []


@pytest.mark.notes
def test_an_empty_kinds_file_fails():
    found = problems(_plan(), "")
    assert "tools/r14_kinds.txt is empty, so R14 (f) passes every recipe" in found


@pytest.mark.notes
def test_a_misspelt_r14_cell_fails():
    bad = _with_r14_cell(_plan(), "break", "Rev3")
    assert any("'break' has R14 cell 'Rev3'" in line for line in problems(bad, _kinds()))


@pytest.mark.notes
def test_a_rev3_tool_behind_a_plain_kind_fails():
    """v4's save_copy row named n3ds_kit_save with R14 `—`: a recipe's `via` chose the rev3 tool unseen (S8)."""
    plan_text = _plan()
    line = _row_line(plan_text, "save_copy")
    bad = plan_text.replace(line, line.replace("`n3ds_save_copy(app)`", "`n3ds_save_copy(app)` or `n3ds_kit_save`", 1), 1)
    assert bad != plan_text
    assert any("'save_copy' calls a rev3 tool" in found for found in problems(bad, _kinds()))


@pytest.mark.notes
def test_the_rev3_tools_come_from_the_rev3_rows():
    """N8: the set is derived, not hard-coded; it is not empty and every name in it is a rev3 row's tool."""
    rows = table_rows(_plan())
    tools = rev3_tools(rows)
    assert {"n3ds_kit_save", "n3ds_break", "n3ds_watchpoint"} <= tools
    assert all(name.startswith("n3ds_") for name in tools)
    plain = {name for row in rows.values() if row["R14"] != "rev3" for name in TOOL_NAME.findall(row["Tool(s)"])}
    assert not tools & plain


@pytest.mark.notes
def test_a_prefix_that_catches_a_plain_kind_fails():
    found = problems(_plan(), _kinds() + "s*\n")
    assert any("entry 's*' makes the non-rev3 kind 'sleep' rev3" in line for line in found)


@pytest.mark.notes
def test_a_prefix_that_catches_a_key_value_fails():
    found = problems(_plan(), _kinds() + "wr*\n")
    assert any("'wr*' matches the key value 'write'" in line for line in found)


def test_watchpoint_kinds_are_known_key_values():
    from threeds_mcp.gdb.breaks import WATCH_KINDS

    assert set(WATCH_KINDS) <= KEY_VALUES


@pytest.mark.notes
def test_step_types_must_equal_the_table():
    """The check K7-1's STEP_TYPES meets, shown on fakes: an extra kind, a missing kind and a wrong rev3 flag each fail."""
    rows = table_rows(_plan())
    listed = listed_kinds(_kinds())
    good = {kind: SimpleNamespace(rev3=IS_REV3(kind, listed)) for kind in rows}
    assert code_problems(_plan(), _kinds(), good) == []
    extra = dict(good, teleport=SimpleNamespace(rev3=False))
    assert code_problems(_plan(), _kinds(), extra) == ["STEP_TYPES has 'teleport', which has no step-table row"]
    missing = {kind: step for kind, step in good.items() if kind != "cheats"}
    assert code_problems(_plan(), _kinds(), missing) == ["the step table has 'cheats', which STEP_TYPES lacks"]
    flipped = dict(good, mem_write=SimpleNamespace(rev3=False))
    assert code_problems(_plan(), _kinds(), flipped) == ["STEP_TYPES['mem_write'].rev3 is False, the kinds file says True"]


@pytest.mark.notes
def test_recipe_steps_agree_once_built():
    """Once K7-1 ships threeds_mcp/recipes/steps.py, STEP_TYPES equals the table and its rev3 flags the kinds file."""
    if importlib.util.find_spec("threeds_mcp.recipes") is None:
        pytest.skip("threeds_mcp.recipes is not built (K7-1): the plan's table is the only source until then")
    from threeds_mcp.recipes.steps import STEP_TYPES

    assert code_problems(_plan(), _kinds(), STEP_TYPES) == []


def test_the_helper_fails_closed_on_an_empty_kinds_file(tmp_path):
    kinds, own, listing, recipe = (tmp_path / name for name in ("kinds", "own", "list", "run.toml"))
    kinds.write_text("# nothing listed\n")
    own.write_text("")
    recipe.write_text('app = "demo"\n[[step]]\ndo = "break"\n')
    listing.write_text(f"recipes/demo/run.toml\t{recipe}\n")
    run = subprocess.run([sys.executable, "-I", str(HELPER), "--recipes", str(kinds), str(own), str(listing)],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 1 and "fail closed" in run.stdout, (run.stdout, run.stderr)
