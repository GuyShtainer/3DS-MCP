"""Reads the tables of ``docs/rosalina-mcp/KIT-PLAN.md`` for the tests that hold the code to the plan (R11, R12)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

PLAN = Path(__file__).resolve().parents[1] / "docs" / "rosalina-mcp" / "KIT-PLAN.md"


def section(text: str, heading_start: str) -> str:
    """Return the text from the heading line starting with ``heading_start`` to the next heading of the same or higher level."""
    lines = text.splitlines()
    for start, line in enumerate(lines):
        if line.startswith(heading_start):
            level = len(line) - len(line.lstrip("#"))
            break
    else:
        raise LookupError(heading_start)
    end = len(lines)
    for index in range(start + 1, len(lines)):
        stripped = lines[index].lstrip("#")
        if lines[index].startswith("#") and stripped.startswith(" ") and len(lines[index]) - len(stripped) <= level:
            end = index
            break
    return "\n".join(lines[start:end])


def table_rows(text: str) -> list[list[str]]:
    """Return the cells of every row of every pipe table in ``text`` (header and rule rows left out)."""
    rows: list[list[str]] = []
    for line in (raw.strip() for raw in text.splitlines()):
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
            continue
        rows.append(cells)
    return rows


def plan_reasons(text: str | None = None) -> set[str]:
    """The reason values in the first column of §2.0's reason table (a backticked lower-case name)."""
    text = PLAN.read_text(encoding="utf-8") if text is None else text
    found = set()
    for cells in table_rows(section(text, "### 2.0 ")):
        match = re.fullmatch(r"`([a-z][a-z0-9_]*)`", cells[0])
        if match and len(cells) >= 4:
            found.add(match.group(1))
    return found


def plan_kinds(text: str | None = None) -> dict[str, set[str]]:
    """Reason value -> the result kinds (REFUSED, FAILED, UNKNOWN) its Kind cell in §2.0's table names."""
    text = PLAN.read_text(encoding="utf-8") if text is None else text
    found: dict[str, set[str]] = {}
    for cells in table_rows(section(text, "### 2.0 ")):
        match = re.fullmatch(r"`([a-z][a-z0-9_]*)`", cells[0])
        if match and len(cells) >= 4:
            found[match.group(1)] = set(re.findall(r"REFUSED|FAILED|UNKNOWN", cells[1]))
    return found


@dataclass(frozen=True)
class Row:
    """One row of §5.4's tool table."""

    tool: str
    group: str
    gate: str
    console: bool
    needs_gdb: bool
    requires_flag: str | None
    step: str


def plan_rows(text: str | None = None) -> list[Row]:
    """The kit tool rows of §5.4 (``n3ds_`` put back on the name)."""
    text = PLAN.read_text(encoding="utf-8") if text is None else text
    rows = []
    for cells in table_rows(section(text, "### 5.4 ")):
        match = re.fullmatch(r"`([a-z0-9_]+)`", cells[0])
        if not match or len(cells) != 8:
            continue
        flag = re.match(r"`([a-z_]+)`", cells[6])
        rows.append(
            Row(
                tool=f"n3ds_{match.group(1)}",
                group=cells[1],
                gate=cells[2],
                console=cells[3].startswith("yes"),
                needs_gdb=cells[5] == "yes",
                requires_flag=flag.group(1) if flag else None,
                step=cells[7],
            )
        )
    return rows
