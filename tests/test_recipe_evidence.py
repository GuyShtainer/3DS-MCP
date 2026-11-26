"""The pure evidence builders (PLAN 5.10)."""

from __future__ import annotations

import json

from threeds_mcp.recipes import evidence as ev


def test_sha256_hex_known_value():
    assert ev.sha256_hex(b"") == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def test_shorten_cuts_strings_lists_and_depth():
    long = "x" * (ev.STR_MAX + 5)
    out = ev.shorten({"a": long, "b": list(range(ev.LIST_MAX + 3))})
    assert out["a"].endswith(f"({len(long)} chars)") and len(out["a"]) < len(long) + 20
    assert out["b"][-1] == "...(3 more)" and len(out["b"]) == ev.LIST_MAX + 1
    deep: object = 1
    for _ in range(ev.DEPTH_MAX + 2):
        deep = {"k": deep}
    assert "..." in json.dumps(ev.shorten(deep))


def test_first_line_forms():
    assert ev.first_line("PASS", "", "abc", "peek") == "PASS - build abc (proven by peek)"
    assert ev.first_line("PASS", "", None, None) == "PASS (build not identified)"
    assert ev.first_line("FAIL", "expect failed", "abc", "peek") == "FAIL (expect failed) - build abc (proven by peek)"
    assert ev.first_line("UNPROVEN", "x", None, None) == "UNPROVEN (x) - build not identified"


def test_jsonl_line_is_one_sorted_ascii_line():
    line = ev.jsonl_line({"b": 1, "a": "é"})
    assert line.endswith(b"\n") and line.count(b"\n") == 1 and line.isascii()
    assert line.index(b'"a"') < line.index(b'"b"')


def test_markdown_starts_with_first_line_and_lists_sections():
    md = ev.render_markdown({"first_line": "FAIL (x)", "recipe": "r", "revision": 2, "verdict": "FAIL", "why": "w",
                             "counts": {"OK": 2}, "taint": ["t"]})
    assert md.split("\n")[0] == "FAIL (x)" and "steps: OK 2" in md and "taint:" in md and "timed windows" not in md
