"""Every ``._conn`` attribute and every ``"_conn"`` string in the package sits in a function named in ``tests/fixtures/conn_allowlist.txt``
(KIT-PLAN S1; N6: the whole package, any receiver, and ``getattr``/``setattr`` strings too)."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "threeds_mcp"
ALLOWLIST = ROOT / "tests" / "fixtures" / "conn_allowlist.txt"


def _hits(tree: ast.AST) -> list[ast.AST]:
    return [
        n for n in ast.walk(tree)
        if (isinstance(n, ast.Attribute) and n.attr == "_conn") or (isinstance(n, ast.Constant) and n.value == "_conn")
    ]  # fmt: skip


def scan_source(source: str, module: str) -> dict[str, int]:
    """``{module:Class.function: count}`` for every hit in ``source``."""
    found: dict[str, int] = {}

    def walk(node: ast.AST, stack: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                inner = [*stack, child.name]
                if isinstance(child, ast.ClassDef):
                    walk(child, inner)
                    continue
                count = len(_hits(child))
                if count:
                    key = f"{module}:{'.'.join(inner)}"
                    found[key] = found.get(key, 0) + count
                # nested functions are counted inside their parent's walk
            else:
                walk(child, stack)

    walk(ast.parse(source), [])
    return found


def scan() -> dict[str, int]:
    found: dict[str, int] = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        module = path.relative_to(PACKAGE).with_suffix("").as_posix()
        for name, count in scan_source(path.read_text(), module).items():
            found[name] = found.get(name, 0) + count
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
    assert scan() == allowed(), "a _conn use moved: edit tests/fixtures/conn_allowlist.txt in the same diff"


def test_the_scan_sees_aliases_other_receivers_and_strings() -> None:
    src = (
        "class A:\n"
        "    def f(self, client):\n"
        "        s = self\n"
        "        return s._conn, client._conn, getattr(self, '_conn')\n"
    )
    assert scan_source(src, "m") == {"m:A.f": 3}
