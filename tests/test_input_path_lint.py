"""PLAN 7.1: no new way to send input. A module outside ``input/`` and ``screens/macro.py`` (and the few modules that
own the wire format or the guard itself) must not import the IR packet builder or ``guardclient``'s send functions,
and only ``server/gate.py`` (and the stand-alone echo sitting driver ``input/echo.py``) may call ``AsyncGuard.play`` (the real async sender, reached through ``GateSession.play``,
which calls ``ContextTracker.admit()`` first).
"""

from __future__ import annotations

import ast
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "threeds_mcp"
BUILDERS = {"build_packet", "pack_words", "neutral_packet"}  # threeds_mcp.ir: they make the packets
SENDERS = {"play", "abort", "status", "_exchange"}  # threeds_mcp.guardclient: they talk to the guard
WATCHED = {"ir": BUILDERS, "guardclient": SENDERS}
# Allowed importers, relative to the package: input/ and screens/macro.py are the two input paths of the plan; the rest
# own the wire format or the guard (ir, script: compile a script to packets; guard: the guard process; guardclient:
# the sender; cli: the human's `neutral` / `abort` commands; server/asyncguard: the async twin).
ALLOWED_FILES = {"ir.py", "script.py", "guard.py", "guardclient.py", "cli.py", "screens/macro.py", "server/asyncguard.py"}
ALLOWED_DIRS = ("input/",)
# The guard app's STOP button asks the guard that holds the socket to abort. Only `abort` (it ends input, it never sends any),
# only this file; `play`, `status` and the packet builders stay forbidden there.
ABORT_CALLERS = {"guardapp/host.py"}
# `<x>.guard.play(...)`. input/echo.py: the guard's echo test, a stand-alone sitting driver with an injected guard
# (Guy 2026-11-24 good morning, word for word: "Allow as sitting tool (Recommended)"; mcp-275).
PLAY_CALLERS = {"server/gate.py", "server/asyncguard.py", "input/echo.py"}


def _watched_module(name: str) -> str | None:
    """``ir`` / ``guardclient`` for ``threeds_mcp.ir``, ``.ir``, ``ir`` and the same for guardclient."""
    last = name.rsplit(".", 1)[-1]
    return last if last in WATCHED and (name == last or name.startswith("threeds_mcp.")) else None


def lint_source(source: str, filename: str = "<src>") -> list[str]:
    """One problem text per way into an IR builder or a guardclient sender in ``source``."""
    tree = ast.parse(source, filename)
    problems: list[str] = []
    aliases: dict[str, str] = {}  # local name -> "ir" / "guardclient"
    for node in ast.walk(tree):
        where = f"{filename}:{getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            watched = _watched_module(module) if node.level == 0 or module else None
            if node.level and not module:  # `from . import ir` / `from .. import guardclient`
                for alias in node.names:
                    if alias.name in WATCHED:
                        aliases[alias.asname or alias.name] = alias.name
                continue
            if node.level and module:  # `from .ir import x`: a relative import of a sibling module
                watched = module.rsplit(".", 1)[-1] if module.rsplit(".", 1)[-1] in WATCHED else None
            if watched:
                for alias in node.names:
                    if alias.name == "*":
                        problems.append(f"{where}: star import from {watched}")
                    elif alias.name in WATCHED[watched]:
                        problems.append(f"{where}: imports {watched}.{alias.name}")
            elif module == "threeds_mcp":
                for alias in node.names:
                    if alias.name in WATCHED:
                        aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                watched = _watched_module(alias.name)
                if watched and alias.asname:
                    aliases[alias.asname] = watched
                elif watched and alias.name.startswith("threeds_mcp."):
                    aliases[alias.name] = watched  # `import threeds_mcp.ir` then `threeds_mcp.ir.build_packet`
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            dotted = _dotted(node.value)
            watched = aliases.get(dotted) if dotted else None
            if watched and node.attr in WATCHED[watched]:
                problems.append(f"{filename}:{node.lineno}: uses {watched}.{node.attr}")
    return problems


def _dotted(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def play_calls(source: str, filename: str = "<src>") -> list[str]:
    """One problem text per ``<something>.guard.play(...)`` call (the async sender) in ``source``."""
    out = []
    for node in ast.walk(ast.parse(source, filename)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "play"
                and (_dotted(node.func.value) or "").rsplit(".", 1)[-1] in ("guard", "_guard")):  # fmt: skip
            out.append(f"{filename}:{node.lineno}: calls the guard's play directly")
    return out


def _allowed(relative: str) -> bool:
    return relative in ALLOWED_FILES or relative.startswith(ALLOWED_DIRS)


def test_only_the_input_paths_import_the_packet_builder_or_the_guard_senders():
    problems = []
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(PACKAGE).as_posix()
        if not _allowed(relative):
            found = lint_source(path.read_text(encoding="utf-8"), relative)
            problems += [p for p in found if not (relative in ABORT_CALLERS and p.endswith(": uses guardclient.abort"))]
    assert problems == []


def test_only_the_gate_calls_the_async_guards_play():
    problems = []
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(PACKAGE).as_posix()
        if relative not in PLAY_CALLERS and relative != "guard.py":
            problems += play_calls(path.read_text(encoding="utf-8"), relative)
    assert problems == []
    assert play_calls((PACKAGE / "server/gate.py").read_text(encoding="utf-8")), "the gate is the one caller; the lint sees it"


def test_the_allow_list_names_files_that_exist():
    for name in ALLOWED_FILES | PLAY_CALLERS:
        assert (PACKAGE / name).is_file(), name
    for name in ALLOWED_DIRS:
        assert (PACKAGE / name).is_dir(), name


def test_the_lint_catches_each_way_in_and_passes_constants():
    bad = [
        "from threeds_mcp.ir import build_packet\n",
        "from threeds_mcp.ir import TOUCH_WIDTH, neutral_packet\n",
        "from threeds_mcp.guardclient import play\n",
        "from threeds_mcp import guardclient\nguardclient.abort()\n",
        "from threeds_mcp import ir\nir.pack_words(0, 0, 0, 0, 0)\n",
        "from .ir import build_packet\n",
        "from . import ir\nir.build_packet(['A'])\n",
        "from .. import guardclient as g\ng.play([])\n",
        "from threeds_mcp import ir as r\nr.neutral_packet()\n",
        "import threeds_mcp.ir as x\nx.build_packet([])\n",
        "import threeds_mcp.ir\nthreeds_mcp.ir.build_packet([])\n",
        "from threeds_mcp.guardclient import *\n",
        "from threeds_mcp.ir import *\n",
        "from .guardclient import abort\n",
    ]
    for source in bad:
        assert lint_source(source), source
    good = ("from threeds_mcp.ir import TOUCH_HEIGHT, TOUCH_WIDTH\nfrom threeds_mcp.guardclient import CONNECT_TIMEOUT_S\n"
            "from threeds_mcp import ir\nprint(ir.TOUCH_WIDTH)\n")
    assert lint_source(good) == []


def test_the_play_lint_catches_direct_calls():
    assert play_calls("async def f(c):\n    await c.guard.play([])\n")
    assert play_calls("async def f(guard):\n    await guard.play([])\n")
    assert play_calls("async def f(s):\n    await s.play([])\n") == []


def test_negative_control_a_planted_violation_fails_the_tree_scan(tmp_path):
    """The scan is real: the same loop over a tree holding a planted bypass reports it."""
    (tmp_path / "files").mkdir()
    (tmp_path / "files" / "sneaky.py").write_text("from threeds_mcp.ir import build_packet\n", encoding="utf-8")
    (tmp_path / "install").mkdir()
    (tmp_path / "install" / "sneaky2.py").write_text("async def go(console):\n    await console.guard.play([])\n", encoding="utf-8")
    found = []
    for path in sorted(tmp_path.rglob("*.py")):
        relative = path.relative_to(tmp_path).as_posix()
        if not _allowed(relative):
            found += lint_source(path.read_text(encoding="utf-8"), relative)
        if relative not in PLAY_CALLERS:
            found += play_calls(path.read_text(encoding="utf-8"), relative)
    assert len(found) == 2, found
