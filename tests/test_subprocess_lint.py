"""Subprocess rule (PLAN 3.1): every subprocess call in threeds_mcp/ passes stdin=subprocess.DEVNULL
and stdout=PIPE or DEVNULL, so a child can never read the MCP stdin or write into the MCP stdout."""

import ast
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "threeds_mcp"
SUBPROCESS_FUNCS = {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
ASYNC_FUNCS = {("asyncio", "create_subprocess_exec"), ("asyncio", "create_subprocess_shell"),
               ("anyio", "run_process"), ("anyio", "open_process"), ("os", "system"), ("os", "popen")}  # fmt: skip


def _is_name(node: ast.AST, names: set[str]) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr in names) or (isinstance(node, ast.Name) and node.id in names)


def lint_source(source: str, filename: str = "<src>") -> list[str]:
    """Return one problem text per offending call in ``source``."""
    tree = ast.parse(source, filename)
    imported = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "subprocess"
                for a in n.names if a.name in SUBPROCESS_FUNCS}  # fmt: skip
    problems = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_sub = (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                  and ((func.value.id == "subprocess" and func.attr in SUBPROCESS_FUNCS)
                       or (func.value.id, func.attr) in ASYNC_FUNCS)) or (isinstance(func, ast.Name) and func.id in imported)  # fmt: skip
        if not is_sub:
            continue
        kwargs = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        where = f"{filename}:{node.lineno}"
        if any(kw.arg is None for kw in node.keywords):
            problems.append(f"{where}: **kwargs hides stdin/stdout")
            continue
        if "stdin" not in kwargs or not _is_name(kwargs["stdin"], {"DEVNULL"}):
            problems.append(f"{where}: missing stdin=subprocess.DEVNULL")
        if "stdout" not in kwargs or not _is_name(kwargs["stdout"], {"PIPE", "DEVNULL"}):
            problems.append(f"{where}: missing stdout=PIPE or DEVNULL")
    return problems


def test_no_subprocess_call_in_the_package_breaks_the_rule():
    problems = []
    for path in sorted(PACKAGE.rglob("*.py")):
        problems += lint_source(path.read_text(encoding="utf-8"), str(path.relative_to(PACKAGE.parent)))
    assert problems == []


def test_the_lint_catches_bad_calls_and_passes_good_ones():
    good = "import subprocess\nsubprocess.run(['x'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)\n"
    good2 = "from subprocess import Popen, DEVNULL, PIPE\nPopen(['x'], stdin=DEVNULL, stdout=DEVNULL)\n"
    assert lint_source(good) == [] and lint_source(good2) == []
    bad = [
        "import subprocess\nsubprocess.run(['x'])\n",
        "import subprocess\nsubprocess.run(['x'], stdout=subprocess.PIPE)\n",
        "import subprocess\nsubprocess.run(['x'], stdin=subprocess.DEVNULL)\n",
        "import subprocess\nsubprocess.check_output(['x'], stdin=subprocess.PIPE, stdout=subprocess.PIPE)\n",
        "import subprocess\nsubprocess.Popen(['x'], stdin=subprocess.DEVNULL, stdout=None)\n",
        "import subprocess\nsubprocess.run(['x'], **opts)\n",
        "from subprocess import run\nrun(['x'])\n",
        "import asyncio\nasyncio.create_subprocess_exec('x')\n",
        "import os\nos.system('x')\n",
    ]
    for source in bad:
        assert lint_source(source), source
