"""Every ``self._conn`` use in ``gdb/client.py`` sits in a function named in ``tests/fixtures/conn_allowlist.txt`` (KIT-PLAN S1)."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLIENT = ROOT / "threeds_mcp" / "gdb" / "client.py"
ALLOWLIST = ROOT / "tests" / "fixtures" / "conn_allowlist.txt"


def scan() -> dict[str, int]:
    found: dict[str, int] = {}

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[str] = []

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.stack.append(node.name)
            name = ".".join(self.stack)
            for sub in ast.walk(node):
                if isinstance(sub, ast.Attribute) and sub.attr == "_conn" and isinstance(sub.value, ast.Name) and sub.value.id == "self":
                    found[name] = found.get(name, 0) + 1
            self.stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    Visitor().visit(ast.parse(CLIENT.read_text()))
    return found


def allowed() -> dict[str, int]:
    out: dict[str, int] = {}
    for line in ALLOWLIST.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            name, count = line.split()
            out[name] = int(count)
    return out


def test_conn_touched_only_in_allowlist() -> None:
    assert scan() == allowed(), "a self._conn use moved: edit tests/fixtures/conn_allowlist.txt in the same diff"
