"""A small text reader for a developer's Makefile (B1 plan 2.1, B-1): variables, rule targets, makerom ``-D`` defines.

It never runs ``make``. Expansion knows ``$(VAR)``, ``$(CURDIR)``, ``$(notdir X)`` and ``$(strip X)``, at most 8 deep; anything
else (another function, an undefined name, a cycle) is ``UNKNOWN_VALUE``, never a guess and never an input to a refusal.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp.initcmd.model import UNKNOWN_VALUE, InitRefused, _Unknown

MAX_DEPTH = 8
MAX_MAKEFILE_BYTES = 1 << 20
_ASSIGN = re.compile(r"^(?:export\s+|override\s+)*([A-Za-z_][A-Za-z0-9_.-]*)\s*(:=|::=|\?=|=|\+=)\s*(.*)$")
_COND_OPEN = re.compile(r"^\s*(ifeq|ifneq|ifdef|ifndef)\b")
_COND_CLOSE = re.compile(r"^\s*endif\b")
_RULE = re.compile(r"^([^\s:=#][^:=#]*?)\s*:(?![=:])")
_DEFINE = re.compile(r"-D([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|\S+)")
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_FUNC = re.compile(r"^(notdir|strip)\s+(.*)$", re.DOTALL)


@dataclass(frozen=True)
class MakeVars:
    """What the Makefile says. ``values`` holds the raw text per variable (with ``CURDIR`` pre-seeded, never to be printed);
    ``unknown`` names the variables that do not expand; ``conditional`` those assigned only inside an if-block (not used)."""

    values: dict[str, str]
    unknown: frozenset[str]
    defines: dict[str, str]
    targets: tuple[str, ...]
    mentions_mcpprobe: bool
    conditional: frozenset[str]


def _close_at(text: str, start: int) -> int:
    """The index of the bracket closing the one opened at ``start``, or -1."""
    open_ch = text[start]
    close_ch = ")" if open_ch == "(" else "}"
    depth = 0
    for i in range(start, len(text)):
        if text[i] == open_ch:
            depth += 1
        elif text[i] == close_ch:
            depth -= 1
            if depth == 0:
                return i
    return -1


def expand(text: str, values: Mapping[str, str], _depth: int = 0) -> str | _Unknown:
    """Expand ``text`` against ``values``; ``UNKNOWN_VALUE`` when anything in it cannot be worked out."""
    if _depth > MAX_DEPTH:
        return UNKNOWN_VALUE
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch != "$":
            out.append(ch)
            i += 1
            continue
        nxt = text[i + 1 : i + 2]
        if nxt == "$":
            out.append("$")
            i += 2
            continue
        if nxt not in ("(", "{"):
            return UNKNOWN_VALUE
        end = _close_at(text, i + 1)
        if end < 0:
            return UNKNOWN_VALUE
        inner = text[i + 2 : end].strip()
        func = _FUNC.match(inner)
        if func:
            arg = expand(func.group(2), values, _depth + 1)
            if isinstance(arg, _Unknown):
                return UNKNOWN_VALUE
            out.append(" ".join(w.rsplit("/", 1)[-1] for w in arg.split()) if func.group(1) == "notdir" else " ".join(arg.split()))
        elif _NAME.match(inner) and inner in values:
            val = expand(values[inner], values, _depth + 1)
            if isinstance(val, _Unknown):
                return UNKNOWN_VALUE
            out.append(val)
        else:
            return UNKNOWN_VALUE
        i = end + 1
    return "".join(out)


def _logical_lines(text: str) -> list[str]:
    lines: list[str] = []
    pending = ""
    for raw in text.splitlines():
        line = pending + raw
        if line.endswith("\\"):
            pending = line[:-1] + " "
            continue
        pending = ""
        lines.append(line)
    if pending:
        lines.append(pending)
    return lines


def _resolved_defines(raw: Mapping[str, str], values: Mapping[str, str]) -> dict[str, str]:
    """Each ``-D`` value expanded against the Makefile's own variables (never against the defines, so ``-DX=$(X)`` is not a
    cycle); a value that does not expand is left out."""
    out: dict[str, str] = {}
    for name, value in raw.items():
        expanded = expand(value, values)
        if not isinstance(expanded, _Unknown):
            out[name] = expanded
    return out


def parse_makefile(text: str, curdir: Path) -> MakeVars:
    """Read Makefile ``text``; ``curdir`` seeds ``$(CURDIR)``."""
    values: dict[str, str] = {"CURDIR": str(curdir)}
    seen: set[str] = {"CURDIR"}
    conditional: set[str] = set()
    targets: list[str] = []
    raw_defines: dict[str, str] = {}
    depth = 0
    for line in _logical_lines(text):
        code = line.split("#", 1)[0].rstrip()
        for m in _DEFINE.finditer(code if not line.lstrip().startswith("#") else ""):  # recipe (tab) lines too: makerom runs there
            val = m.group(2)
            raw_defines.setdefault(m.group(1), val[1:-1] if val[:1] in "\"'" and val[-1:] == val[:1] and len(val) >= 2 else val)
        if line.startswith("\t"):
            continue
        if not code.strip():
            continue
        if _COND_OPEN.match(code):
            depth += 1
            continue
        if _COND_CLOSE.match(code):
            depth = max(0, depth - 1)
            continue
        m = _ASSIGN.match(code.strip())
        if m:
            name, op, val = m.group(1), m.group(2), m.group(3).strip()
            if op == "+=":
                continue
            if depth:
                conditional.add(name)
            elif name not in seen:
                values[name] = val
                seen.add(name)
            continue
        r = _RULE.match(code)
        if r:
            for t in r.group(1).split():
                if not t.startswith(".") and t not in targets:
                    targets.append(t)
    unknown = frozenset(n for n, v in values.items() if isinstance(expand(v, values), _Unknown))
    defines = _resolved_defines(raw_defines, values)
    return MakeVars(values, unknown, defines, tuple(targets), "MCPPROBE" in text, frozenset(conditional - seen))


def read_makefile(path: Path, curdir: Path) -> MakeVars:
    """Read the Makefile at ``path`` (a regular file of at most 1 MiB); ``InitRefused`` when it cannot be read."""
    try:
        if not path.is_file() or path.stat().st_size > MAX_MAKEFILE_BYTES:
            raise InitRefused("makefile", "the Makefile is not a regular file of at most 1 MiB")
        data = path.read_bytes()
    except OSError as exc:
        raise InitRefused("makefile", f"cannot read the Makefile ({exc.strerror or 'error'})") from exc
    return parse_makefile(data.decode("utf-8", errors="replace"), curdir)
