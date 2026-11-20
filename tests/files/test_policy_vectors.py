"""The shared policy vectors (rosalina-mcp/host/policy_vectors.txt) through the Mac's wall, ``wall_allows``.

The console's C test reads the same file, so the two walls are held to the same answer on every line.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote_to_bytes

import pytest

from threeds_mcp.files.paths import PathError, canonical
from threeds_mcp.files.policy import Policy, wall_allows
from threeds_mcp.server.facade import Manifest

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
    assert len(ROWS) >= 450
    assert {r[1] for r in ROWS} == OPS


@pytest.mark.parametrize("number,op,verdict,want,grants,paths", ROWS, ids=[f"L{r[0]}" for r in ROWS])
def test_vector(number: int, op: str, verdict: str, want: bool, grants: list[str], paths: list[str]) -> None:
    if op == "grantfile":
        got = wall_allows("grant", paths[0], grants, is_file=True)
    else:
        got = wall_allows(op, paths[0], grants, paths[1] if len(paths) > 1 else None)
    assert got == want, f"line {number}: {op} {paths} with grants {grants}"


def _mac_wall(op: str, paths: list[str], grants: list[str]) -> bool | None:
    """The Mac's real pre-send wall: ``paths.canonical`` plus ``Policy``. The vectors are console paths, so each
    is placed on the card as ``sdmc:<path>``; the grants become one manifest's writable folders. None when the Mac
    has no such operation (grant, grantfile: it never sends a folder to grant)."""
    try:
        canons = [canonical("sdmc:" + p) for p in paths]
    except PathError:
        return False
    if op in ("grant", "grantfile"):
        return None
    manifest = Manifest(name="m", title_id="0", process_name="m", writable=tuple("sdmc:" + g for g in grants))
    policy = Policy(lambda: [manifest], lambda: [], lambda: [])
    if op == "read":
        return policy.can_read(canons[0])
    if op in ("write", "delete", "mkdir"):
        return policy.can_write(canons[0])
    return all(policy.can_write(c) for c in canons)  # rename: source and destination


def _verdicts() -> list[tuple[int, str, bool, bool | None, list[str]]]:
    out = []
    for number, op, _verdict, want, grants, paths in ROWS:
        mac = _mac_wall(op, paths, grants)
        out.append((number, op, want, mac, paths))
    return out


def test_the_mac_wall_never_allows_what_the_console_wall_denies_for_a_leading_space_or_part_file() -> None:
    """S1, S3: the vectors the C wall newly denies. The Mac wall must deny every leading-space path (its canonical()
    refuses the segment), and the console wall's .mcp-part rule is the console's own (see the report test below)."""
    for number, op, want, mac, paths in _verdicts():
        if any(("/ " in p or p.startswith(" ")) for p in paths) and op not in ("grant", "grantfile"):
            assert mac is False, f"line {number}: the Mac wall must deny a leading-space segment {paths}"


def test_the_mac_wall_report() -> None:
    """S2: every vector through the real Mac wall (canonical + Policy). Where the two walls differ is pinned here, by
    cause, so a change in either wall shows up. Neither wall is weakened to match the other.

    * ``mac_stricter``: the Mac says deny, the console says allow. The Mac has no /3ds root (a path is writable
      only below a manifest ``writable`` folder or sdmc:/3ds-mcp), and its read list is manifest-driven.
    * ``mac_looser``: the Mac says allow, the console says deny. Only the .mcp-part rule (the Mac never writes
      part files itself, the console refuses the name), and writes below a manifest folder the console wall
      does not know (the console's roots are /3ds plus its grants file).
    """
    looser: list[int] = []
    stricter: list[int] = []
    same = 0
    for number, op, want, mac, paths in _verdicts():
        if mac is None:
            continue
        if mac == want:
            same += 1
        elif mac and not want:
            looser.append(number)
        else:
            stricter.append(number)
    looser_rows = sorted((r[1], tuple(r[5]), tuple(r[4])) for r in ROWS if r[0] in looser)
    assert looser_rows == sorted(KNOWN_MAC_LOOSER), f"the set of Mac-looser vectors changed: {looser_rows}"
    assert same >= 350


# The vectors where the real Mac wall allows and the console wall denies. Reported, not "fixed" by weakening a wall:
# the Mac wall has no .mcp-part rule (S3 is the console's own: the Mac never names a part file, the console refuses the
# name for every op), M6 step 7 (below), a manifest writable folder written with a trailing slash is canonicalized by the Mac but is not a
# valid grant on the console, and the console denies a write below a folder named like a boot file (x.firm) that the Mac's
# never-write list only matches by exact file name.
KNOWN_MAC_LOOSER = [
    ("write", ("/Photos/a",), ("/Photos/",)),
    ("write", ("/x.firm/a",), ("/x.firm",)),
    ("write", ("/3ds-mcp/x/y.mcp-part",), ()),
    ("write", ("/Photos/a.mcp-part",), ("/Photos",)),
    ("rename", ("/Photos/a", "/Photos/a.mcp-part"), ("/Photos",)),
]


# M6 step 7: the console wall refuses a delete, a rename from or onto, and a file write at exactly /3ds-mcp/testapp and
# /3ds-mcp/fsmatrix (the probe root the Mac's wall refuses already). The Mac knows those two folders only as
# manifest ``logs`` trees, and there are none in this report, so it allows. The console holds the three fixed roots only.
_EVIDENCE_ONLY_CONSOLE = ("/3ds-mcp/testapp", "/3ds-mcp/fsmatrix", "/3DS-MCP/TestApp", "/3ds-MCP/FSMatrix")
KNOWN_MAC_LOOSER += [
    entry
    for root in _EVIDENCE_ONLY_CONSOLE
    for entry in (
        ("delete", (root,), ()),
        ("write", (root,), ()),
        ("rename", (root, "/3ds-mcp/old"), ()),
        ("rename", ("/3ds-mcp/x", root), ()),
    )
]
