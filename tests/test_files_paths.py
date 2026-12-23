"""Lane F: canonical SD paths. Property-style: hand-written generators over a seeded RNG, no extra dependency."""

from __future__ import annotations

import random
import string

import pytest

from threeds_mcp.files.paths import MAX_PATH_CHARS, MAX_SEGMENT_CHARS, PathError, canonical, is_image_path, is_under, key, parent, strip_put_suffix

SEGMENT_ALPHABET = string.ascii_letters + string.digits + "_-+,;=[]@!#$%&'()^{}`"
RNG_SEED = 20261020
CASES = 400


def random_segment(rng: random.Random) -> str:
    """A segment that is valid by itself: no leading/trailing space or dot, no ~digit, not . or .."""
    while True:
        body = "".join(rng.choice(SEGMENT_ALPHABET + ". ") for _ in range(rng.randint(1, 12)))
        body = body.strip(" .")
        if body and "~" not in body:
            return body


def random_path(rng: random.Random, depth: int | None = None) -> str:
    return "sdmc:/" + "/".join(random_segment(rng) for _ in range(depth or rng.randint(1, 6)))


def test_valid_paths_are_accepted_and_canonical_is_idempotent():
    rng = random.Random(RNG_SEED)
    for _ in range(CASES):
        path = random_path(rng)
        once = canonical(path)
        assert canonical(once) == once
        assert once.startswith("sdmc:/") and "//" not in once[6:] and not once.endswith("/")


@pytest.mark.parametrize("bad", ["", "/3ds-mcp/a", "3ds-mcp/a", "SDMC:/a", "sdmc:a", "sdmc:", "sdmc:/", "sd:/a", "file:///a"])
def test_prefix_is_required_and_exact(bad):
    with pytest.raises(PathError):
        canonical(bad)


def test_every_injected_defect_is_rejected_at_every_position():
    rng = random.Random(RNG_SEED + 1)
    defects = {
        "dotdot": "..", "dot": ".", "empty": "", "backslash": "a\\b", "nul": "a\0b",
        "trailing dot": "name.", "trailing space": "name ", "leading space": " name",
        "short alias": "PROGRA~1", "star": "a*b", "question": "a?b", "colon": "a:b", "quote": 'a"b',
        "lt": "a<b", "gt": "a>b", "pipe": "a|b", "non-ascii": "café", "bidi": "a‮b", "del": "a\x7fb",
    }  # fmt: skip
    for _ in range(60):
        segments = [random_segment(rng) for _ in range(rng.randint(1, 5))]
        for name, defect in defects.items():
            index = rng.randrange(len(segments))
            broken = list(segments)
            broken[index] = defect
            path = "sdmc:/" + "/".join(broken)
            with pytest.raises(PathError):
                canonical(path)
            assert name  # the parametrised name shows in a failure of the loop body above


def test_every_control_character_is_rejected():
    for code in [*range(0, 32), 127, 128, 159]:
        with pytest.raises(PathError):
            canonical(f"sdmc:/3ds-mcp/a{chr(code)}b")


def test_trailing_slash_and_empty_segments():
    with pytest.raises(PathError):
        canonical("sdmc:/3ds-mcp/a/")
    with pytest.raises(PathError):
        canonical("sdmc:/3ds-mcp//a")
    assert canonical("sdmc:/3ds-mcp/a/", allow_trailing_slash=True) == "sdmc:/3ds-mcp/a"
    with pytest.raises(PathError):
        canonical("sdmc:/3ds-mcp/a//", allow_trailing_slash=True)


def test_length_limits_are_enforced_and_stated():
    exact = "sdmc:/" + "a" * 100 + "/" + "b" * (MAX_PATH_CHARS - 6 - 101)
    assert len(exact) == MAX_PATH_CHARS and canonical(exact) == exact
    with pytest.raises(PathError, match=str(MAX_PATH_CHARS)):
        canonical("sdmc:/" + "/".join(["abcdefghij"] * 30))
    with pytest.raises(PathError, match=str(MAX_SEGMENT_CHARS)):
        canonical("sdmc:/" + "x" * (MAX_SEGMENT_CHARS + 1))
    boundary = "sdmc:/" + "a" * (MAX_PATH_CHARS - 6)
    # one segment of 234 chars: inside the segment limit, exactly the path limit
    assert canonical(boundary) == boundary
    with pytest.raises(PathError):
        canonical(boundary + "a")


def test_the_own_directory_has_one_spelling():
    rng = random.Random(RNG_SEED + 2)
    for _ in range(100):
        spelled = "".join(rng.choice((c.lower(), c.upper())) for c in "3ds-mcp")
        assert canonical(f"sdmc:/{spelled}/testapp/boot.txt") == "sdmc:/3ds-mcp/testapp/boot.txt"
    assert canonical("sdmc:/3DS-MCP") == "sdmc:/3ds-mcp"


def test_comparison_key_is_case_folded():
    rng = random.Random(RNG_SEED + 3)
    for _ in range(CASES):
        path = canonical(random_path(rng))
        swapped = "sdmc:/" + "".join(rng.choice((c.lower(), c.upper())) for c in path[6:])
        assert key(canonical(swapped)) == key(path)


def test_a_canonical_path_never_holds_a_traversal_segment():
    rng = random.Random(RNG_SEED + 4)
    hostile = ["..", ".", "...", ". .", ".. ", " ..", "%2e%2e", "..\\", "a/../b", "a/./b", "./a", "../a"]
    for _ in range(CASES):
        candidate = random_path(rng) if rng.random() < 0.5 else "sdmc:/3ds-mcp/" + rng.choice(hostile) + "/" + random_segment(rng)
        try:
            result = canonical(candidate)
        except PathError:
            continue
        assert ".." not in result[6:].split("/") and "." not in result[6:].split("/")
        assert "\\" not in result


def test_is_under_respects_segment_boundaries():
    assert is_under("sdmc:/3ds-mcp/a", "sdmc:/3ds-mcp")
    assert is_under("sdmc:/3ds-mcp", "sdmc:/3ds-mcp")
    assert not is_under("sdmc:/3ds-mcpx/a", "sdmc:/3ds-mcp")
    assert not is_under("sdmc:/3ds", "sdmc:/3ds-mcp")


def test_parent():
    assert parent("sdmc:/a/b") == "sdmc:/a"
    assert parent("sdmc:/a") == "sdmc:/"


def test_t22_the_extra_names_of_an_ftp_put_stay_images():
    assert is_image_path("sdmc:/r.gba.mcp-ftp-old")
    assert is_image_path("sdmc:/r.gba.mcp-ftp-1a2b3c")
    assert is_image_path("sdmc:/r.gba.mcp-ftp-old.mcp-ftp-old")
    assert not is_image_path("sdmc:/notes.txt.mcp-ftp-old")


def test_strip_put_suffix_takes_only_the_two_forms():
    assert strip_put_suffix("sdmc:/a.3dsx.mcp-ftp-old/") == "sdmc:/a.3dsx"
    assert strip_put_suffix("sdmc:/a.mcp-ftp-1A2B3C") == "sdmc:/a"
    assert strip_put_suffix("sdmc:/a.mcp-ftp-12345") == "sdmc:/a.mcp-ftp-12345"
    assert strip_put_suffix("sdmc:/a.mcp-ftp-zzzzzz") == "sdmc:/a.mcp-ftp-zzzzzz"
