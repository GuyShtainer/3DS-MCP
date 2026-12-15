"""KIT-PLAN R15 IP2: no effect module fetches anything. An AST walk over the listed modules; planted fixtures fail it."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
#: The effect modules (IP revision 2, S1). Each later effect lane adds its own in its first commit (K19 ``threeds_mcp/gdb/memtools.py``,
#: K11 ``threeds_mcp/kit/``); the test asserts every listed path exists, so a rename cannot pass by being absent.
EFFECT_MODULES = ("threeds_mcp/run/effects.py", "threeds_mcp/gdb/breaks.py", "threeds_mcp/kit/tools.py", "threeds_mcp/kit/client.py")

BANNED_IMPORTS = frozenset({"urllib", "http", "requests", "httpx", "aiohttp", "ftplib", "socket", "ssl", "webbrowser"})
BANNED_NAMES = frozenset({"open_connection", "connect_tcp", "create_connection", "open_unix_connection", "connect_unix"})
URL_PREFIXES = ("http://", "https://", "ftp://", "file://")
FETCHERS = frozenset({"curl", "wget"})


def findings(source: str) -> list[str]:
    """What in ``source`` would fetch: a banned import, a banned connect name, a ``curl``/``wget`` argument, a URL constant."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [f"import {a.name}" for a in node.names if a.name.split(".")[0] in BANNED_IMPORTS]
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] in BANNED_IMPORTS:
            found.append(f"from {node.module}")
        elif isinstance(node, ast.Attribute) and node.attr in BANNED_NAMES:
            found.append(f"attribute {node.attr}")
        elif isinstance(node, ast.Name) and node.id in BANNED_NAMES:
            found.append(f"name {node.id}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.startswith(URL_PREFIXES):
                found.append(f"url {node.value[:12]}")
            if node.value in FETCHERS:  # a subprocess argument naming a fetcher
                found.append(f"fetcher {node.value}")
    return found


def test_every_listed_module_exists() -> None:
    assert EFFECT_MODULES[:2] == ("threeds_mcp/run/effects.py", "threeds_mcp/gdb/breaks.py")
    assert [m for m in EFFECT_MODULES if not (ROOT / m).is_file()] == []


@pytest.mark.parametrize("module", EFFECT_MODULES)
def test_no_effect_module_fetches(module: str) -> None:
    assert findings((ROOT / module).read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "source",
    [
        "import urllib.request", "import requests", "from http import client", "import socket", "import ssl", "import webbrowser",
        "import httpx", "import aiohttp", "from ftplib import FTP", "import anyio\nanyio.connect_tcp('h', 1)",
        "import asyncio\nasyncio.open_connection('h', 1)", "x.create_connection(1)", "x.open_unix_connection('p')", "connect_unix('p')",
        "import subprocess\nsubprocess.run(['curl', 'x'])", "import subprocess\nsubprocess.run(['wget', 'x'])",
        "U = 'http://a'", "U = 'https://a'", "U = 'ftp://a'", "U = 'file:///a'",
    ],
)
def test_a_planted_fixture_fails_the_walk(source: str) -> None:
    assert findings(source), source


def test_a_clean_fixture_passes() -> None:
    assert findings("import json\nfrom pathlib import Path\nx = 'a local file only'\nprint(json.dumps({}), Path('.'))") == []
