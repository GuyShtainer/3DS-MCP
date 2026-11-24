"""R14 (f), K7-0's half (KIT-PLAN 2822): tools/r14_kinds.txt holds exactly the rev3 kinds of Phase 4 v4's step table.

The step table is the block between the step-table markers in docs/phase4/PLAN.md section 4.6; its R14 column says
`rev3` for each kind tools/r14_recipes.py must treat as rev3. The kinds file is what public_check.sh's (f) check reads,
and while it is empty every recipe passes that check, so an empty file fails here.
"""

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLAN = ROOT / "docs" / "phase4" / "PLAN.md"
KINDS = ROOT / "tools" / "r14_kinds.txt"
BEGIN, END = "<!-- step-table:begin -->", "<!-- step-table:end -->"
# R15 IP4's pattern (KIT-PLAN 1288-1300): no step goes online, so no kind may name a network session, trade or match.
ONLINE = re.compile(r"online|multiplayer|matchmak|trade|leaderboard|netplay|friend", re.IGNORECASE)
CELL_SPLIT = re.compile(r"(?<!\\)\|")  # a table cell may hold an escaped "\|"
# r14_recipes.py also reads every "kind" and "op" value, so a listed kind must not equal a value a step key takes
# (n3ds_watchpoint's kinds) or an input kind; either would make an ordinary recipe rev3 by accident.
KEY_VALUES = {"write", "read", "access", "cia", "build_id", "run"}


def table_rows(plan_text: str) -> dict[str, str]:
    """Map each kind of the step table to its R14 cell."""
    if BEGIN not in plan_text or END not in plan_text:
        raise AssertionError("docs/phase4/PLAN.md has no step-table markers")
    block = plan_text.split(BEGIN, 1)[1].split(END, 1)[0]
    lines = [line for line in block.splitlines() if line.startswith("|")]
    header = [cell.strip() for cell in CELL_SPLIT.split(lines[0])[1:-1]]
    r14_column = header.index("R14")
    rows = {}
    for line in lines[2:]:
        cells = [cell.strip() for cell in CELL_SPLIT.split(line)[1:-1]]
        kind = cells[0].strip("`")
        if kind in rows:
            raise AssertionError(f"kind {kind!r} has two rows in the step table")
        rows[kind] = cells[r14_column]
    return rows


def listed_kinds(kinds_text: str) -> list[str]:
    """The kinds file's entries: one per line, "#" starts a comment."""
    entries = (line.split("#", 1)[0].strip() for line in kinds_text.splitlines())
    return [entry for entry in entries if entry]


def problems(plan_text: str, kinds_text: str) -> list[str]:
    """Every way the kinds file and the step table disagree; empty when they agree."""
    rows = table_rows(plan_text)
    rev3 = {kind for kind, cell in rows.items() if cell == "rev3"}
    listed = listed_kinds(kinds_text)
    found = []
    if not rev3:
        found.append("the step table marks no kind rev3")
    if not listed:
        found.append("tools/r14_kinds.txt is empty, so R14 (f) passes every recipe")
    found += [f"rev3 kind {kind!r} is missing from tools/r14_kinds.txt" for kind in sorted(rev3 - set(listed))]
    found += [f"tools/r14_kinds.txt lists {kind!r}, which is not a rev3 kind of the step table"
              for kind in listed if kind not in rev3]
    found += [f"{kind!r} is listed twice" for kind in sorted(set(listed)) if listed.count(kind) > 1]
    found += [f"{kind!r} matches the online pattern" for kind in listed if ONLINE.search(kind)]
    found += [f"{kind!r} equals a key value r14_recipes.py also reads" for kind in listed if kind in KEY_VALUES]
    found += [f"step kind {kind!r} matches the online pattern" for kind in rows if ONLINE.search(kind)]
    return found


def test_kinds_file_holds_the_step_tables_rev3_kinds():
    assert problems(PLAN.read_text(encoding="utf-8"), KINDS.read_text(encoding="utf-8")) == []


def test_an_empty_kinds_file_fails():
    found = problems(PLAN.read_text(encoding="utf-8"), "")
    assert "tools/r14_kinds.txt is empty, so R14 (f) passes every recipe" in found


def test_watchpoint_kinds_are_known_key_values():
    from threeds_mcp.gdb.breaks import WATCH_KINDS

    assert set(WATCH_KINDS) <= KEY_VALUES


def test_recipe_steps_agree_once_built():
    """Once K7-1 ships threeds_mcp/recipes/steps.py, its rev3 flags equal the kinds file."""
    if importlib.util.find_spec("threeds_mcp.recipes") is None:
        return  # K7-1 not merged: the plan's table is the only source
    from threeds_mcp.recipes.steps import STEP_TYPES

    in_code = {kind for kind, step in STEP_TYPES.items() if step.rev3}
    assert in_code == set(listed_kinds(KINDS.read_text(encoding="utf-8")))
