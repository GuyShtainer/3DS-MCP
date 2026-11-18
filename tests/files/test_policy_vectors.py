"""The shared policy vectors (rosalina-mcp/host/policy_vectors.txt) through the Mac's wall, ``wall_allows``.

The console's C test reads the same file, so the two walls are held to the same answer on every line.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote_to_bytes

import pytest

from threeds_mcp.files.policy import wall_allows

VECTORS = Path(__file__).resolve().parents[2] / "rosalina-mcp" / "host" / "policy_vectors.txt"
OPS = {"read", "write", "mkdir", "delete", "rename", "grant", "grantfile"}


def _field(text: str) -> str:
    return unquote_to_bytes(text).decode("latin-1")


def _load() -> list[tuple[int, str, str, bool, list[str], list[str]]]:
    rows = []
    for number, raw in enumerate(VECTORS.read_text(encoding="ascii").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(" ")
        assert 4 <= len(parts) <= 5, f"line {number}: bad field count"
        op, verdict, grants, *paths = parts
        assert op in OPS, f"line {number}: unknown op {op}"
        assert verdict in ("allow", "deny"), f"line {number}: unknown verdict"
        folders = [] if grants == "-" else [_field(g) for g in grants.split(",")]
        rows.append((number, op, verdict, verdict == "allow", folders, [_field(p) for p in paths]))
    return rows


ROWS = _load()


def test_the_file_has_enough_vectors() -> None:
    assert len(ROWS) >= 170
    assert {r[1] for r in ROWS} == OPS


@pytest.mark.parametrize("number,op,verdict,want,grants,paths", ROWS, ids=[f"L{r[0]}" for r in ROWS])
def test_vector(number: int, op: str, verdict: str, want: bool, grants: list[str], paths: list[str]) -> None:
    if op == "grantfile":
        got = wall_allows("grant", paths[0], grants, is_file=True)
    else:
        got = wall_allows(op, paths[0], grants, paths[1] if len(paths) > 1 else None)
    assert got == want, f"line {number}: {op} {paths} with grants {grants}"
