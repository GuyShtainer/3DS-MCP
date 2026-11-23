"""KIT-PLAN R8 (S13): the one way to say "works on hardware" is ``run/claims.py::hardware_claim``.

Fails on today's main: ``run/claims.py`` does not exist.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from threeds_mcp.run.claims import ClaimRefused, hardware_claim

PHRASE = "works on hardware"
GOOD = {"route": "hardware", "verdict": "PASS", "build_id": "abc123", "console_id": "n1"}
MANIFEST = "abc123"  # the caller reads it from manifests/, never from the record


def test_a_good_record_gets_the_claim():
    claim = hardware_claim(GOOD, manifest_build_id=MANIFEST)
    assert PHRASE in claim and "abc123" in claim and "n1" in claim


@pytest.mark.parametrize(
    "change",
    [
        {"route": "emulator"},
        {"route": "vrun"},   # a launch route is never a back end
        {"route": "3dslink"},
        {"route": None},
        {"verdict": "FAIL"},
        {"verdict": "UNPROVEN"},
        {"build_id": "other"},
        {"build_id": ""},
        {"console_id": None},
        {"console_id": ""},
    ],
)
def test_hardware_claim_raises_when_the_record_does_not_support_it(change):
    with pytest.raises(ClaimRefused):
        hardware_claim({**GOOD, **change}, manifest_build_id=MANIFEST)


def test_the_manifest_id_is_an_argument_and_must_match_and_be_set():
    with pytest.raises(ClaimRefused):
        hardware_claim(GOOD, manifest_build_id="other")
    with pytest.raises(ClaimRefused):
        hardware_claim(GOOD, manifest_build_id="")
    with pytest.raises(ClaimRefused):   # a field of the record itself is no proof
        hardware_claim({**GOOD, "manifest_build_id": "abc123", "build_id": "zzz"}, manifest_build_id="other")


def test_hardware_claim_raises_on_a_missing_key():
    for key in GOOD:
        with pytest.raises(ClaimRefused):
            hardware_claim({k: v for k, v in GOOD.items() if k != key}, manifest_build_id=MANIFEST)


def phrase_sites(root: Path) -> list[str]:
    """Every string constant under ``root`` holding the phrase, as ``file:line`` (an AST walk, so a comment is no hit)."""
    sites = []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and PHRASE in node.value.lower():
                sites.append(f"{path.relative_to(root.parent)}:{node.lineno}")
    return sites


def test_no_free_text_hardware_claim():
    import threeds_mcp

    root = Path(threeds_mcp.__file__).parent
    allowed = {path for path in phrase_sites(root) if path.startswith("threeds_mcp/run/claims.py:")}
    assert not [s for s in phrase_sites(root) if s not in allowed], phrase_sites(root)
    assert allowed, "the walk must see the one place that says it (else it checks nothing)"


def test_the_structural_check_can_fail(tmp_path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "mod.py").write_text('def f():\n    return "It Works on Hardware"\n# works on hardware in a comment\n')
    assert phrase_sites(pkg) == ["pkg/mod.py:2"]
