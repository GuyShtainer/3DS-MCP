"""stack_sum.py on small hand-written call-graph fixtures: a chain, a cycle, and the other refusals."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[2] / "rosalina-mcp" / "tools" / "stack_sum.py"
_spec = importlib.util.spec_from_file_location("stack_sum", TOOL)
assert _spec is not None and _spec.loader is not None
stack_sum = importlib.util.module_from_spec(_spec)
sys.modules["stack_sum"] = stack_sum  # dataclasses looks the module up by name
_spec.loader.exec_module(stack_sum)


def ci(nodes: dict[str, str], edges: list[tuple[str, str]]) -> str:
    """A .ci file in GCC's VCG layout. `nodes` maps a function to the part of its label after the name."""
    parts = ['graph: { title: "fixture.c"']
    for name, tail in nodes.items():
        parts.append(f'node: {{ title: "{name}" label: "{name}\\nfixture.c:1:1\\n{tail}" }}')
    for src, dst in edges:
        parts.append(f'edge: {{ sourcename: "{src}" targetname: "{dst}" label: "fixture.c:2:3" }}')
    parts.append("}")
    return "\n".join(parts)


def frame(size: int) -> str:
    return f"{size} bytes (static)\\n0 dynamic objects"


def test_chain_adds_frames_and_takes_the_worst_branch() -> None:
    text = ci(
        {"entry": frame(40), "mid": frame(24), "leaf_a": frame(8), "leaf_b": frame(100)},
        [("entry", "mid"), ("mid", "leaf_a"), ("entry", "leaf_b")],
    )
    worst, path = stack_sum.worst_path(stack_sum.parse_ci(text), "entry")
    assert (worst, path) == (140, ["entry", "leaf_b"])


def test_cycle_fails() -> None:
    text = ci({"entry": frame(8), "a": frame(8), "b": frame(8)}, [("entry", "a"), ("a", "b"), ("b", "a")])
    with pytest.raises(stack_sum.StackError, match="cycle"):
        stack_sum.worst_path(stack_sum.parse_ci(text), "entry")


def test_direct_self_call_fails() -> None:
    text = ci({"entry": frame(8)}, [("entry", "entry")])
    with pytest.raises(stack_sum.StackError, match="cycle"):
        stack_sum.worst_path(stack_sum.parse_ci(text), "entry")


def test_unknown_external_callee_fails_and_allowed_one_counts() -> None:
    text = ci({"entry": frame(8), "mystery_call": "x"}, [("entry", "mystery_call")])
    # a node whose label has no frame figure is an external callee
    with pytest.raises(stack_sum.StackError, match="mystery_call"):
        stack_sum.worst_path(stack_sum.parse_ci(text), "entry")
    known = ci({"entry": frame(8)}, [("entry", "svcSleepThread")])
    worst, _ = stack_sum.worst_path(stack_sum.parse_ci(known), "entry")
    assert worst == 8 + stack_sum.ALLOW_EXTERNAL["svcSleepThread"][0]


def test_indirect_call_fails_unless_the_caller_is_allowed() -> None:
    text = ci({"entry": frame(8), stack_sum.INDIRECT: "x"}, [("entry", stack_sum.INDIRECT)])
    with pytest.raises(stack_sum.StackError, match="indirect"):
        stack_sum.worst_path(stack_sum.parse_ci(text), "entry")
    allowed = ci({"McpProbe_ThreadMain": frame(8), stack_sum.INDIRECT: "x"}, [("McpProbe_ThreadMain", stack_sum.INDIRECT)])
    assert stack_sum.worst_path(stack_sum.parse_ci(allowed), "McpProbe_ThreadMain")[0] == 8


def test_dynamic_frame_and_dynamic_objects_fail() -> None:
    dyn = ci({"entry": "32 bytes (dynamic)\\n0 dynamic objects"}, [])
    with pytest.raises(stack_sum.StackError, match="dynamic"):
        stack_sum.worst_path(stack_sum.parse_ci(dyn), "entry")
    alloca = ci({"entry": "32 bytes (static)\\n1 dynamic objects"}, [])
    with pytest.raises(stack_sum.StackError, match="dynamic"):
        stack_sum.worst_path(stack_sum.parse_ci(alloca), "entry")


def test_missing_entry_fails() -> None:
    with pytest.raises(stack_sum.StackError, match="not in the call graph"):
        stack_sum.worst_path(stack_sum.parse_ci(ci({"a": frame(8)}, [])), "entry")


def test_same_name_in_two_files_takes_the_larger_frame() -> None:
    graph = stack_sum.parse_ci(ci({"f": frame(8)}, []))
    stack_sum.parse_ci(ci({"f": frame(64)}, []), graph)
    assert graph["f"].frame == 64


def test_limit_is_a_percent_of_the_stack() -> None:
    graph = stack_sum.parse_ci(ci({"entry": frame(60)}, []))
    assert stack_sum.check(graph, [("entry", 100)], 60)[0].startswith("ok")
    assert stack_sum.check(graph, [("entry", 99)], 60)[0].startswith("FAIL")


def test_command_line_exit_codes(tmp_path: Path) -> None:
    (tmp_path / "a.ci").write_text(ci({"entry": frame(8), "x": frame(8)}, [("entry", "x")]), encoding="utf-8")
    entries = tmp_path / "entries.txt"
    entries.write_text("entry 0x1000  # a thread\nonly_debug 0x1000 debug\n", encoding="utf-8")
    assert stack_sum.main(["--ci-dir", str(tmp_path), "--entries", str(entries)]) == 0
    assert stack_sum.main(["--ci-dir", str(tmp_path), "--entries", str(entries), "--mode", "debug"]) == 1  # no such entry
    (tmp_path / "b.ci").write_text(ci({"entry": frame(8), "y": frame(8)}, [("entry", "y"), ("y", "entry")]), encoding="utf-8")
    assert stack_sum.main(["--ci-dir", str(tmp_path), "--entries", str(entries)]) == 1  # cycle
    empty = tmp_path / "empty"
    empty.mkdir()
    assert stack_sum.main(["--ci-dir", str(empty), "--entries", str(entries)]) == 1  # no .ci files


def test_entries_file_rejects_a_bad_line(tmp_path: Path) -> None:
    bad = tmp_path / "e.txt"
    bad.write_text("entry\n", encoding="utf-8")
    with pytest.raises(stack_sum.StackError):
        stack_sum.read_entries(bad, "release")


def _switch_fixture(tmp_path: Path, built: bool) -> tuple[Path, Path]:
    nodes = {"root": frame(8)}
    if built:
        nodes["tied"] = frame(8)
    (tmp_path / "a.ci").write_text(ci(nodes, []), encoding="utf-8")
    entries = tmp_path / "entries.txt"
    entries.write_text("root 0x1000\ntied 0x1000 debug MCP_TOOL_X\nplain 0x1000 debug optional\n", encoding="utf-8")
    return tmp_path, entries


def _run(tmp_path: Path, built: bool, switches: str | None) -> int:
    ci_dir, entries = _switch_fixture(tmp_path, built)
    argv = ["--ci-dir", str(ci_dir), "--entries", str(entries), "--mode", "debug"]
    if switches is not None:
        argv += ["--switches", switches]
    return stack_sum.main(argv)


def test_switch_entry_is_required_when_the_set_holds_it(tmp_path: Path) -> None:
    assert _run(tmp_path, True, "MCP_TOOL_X MCP_OTHER") == 0
    assert _run(tmp_path, False, "MCP_TOOL_X") == 1  # on but not built


def test_switch_entry_is_skipped_when_off_and_absent(tmp_path: Path) -> None:
    assert _run(tmp_path, False, "MCP_OTHER") == 0
    assert _run(tmp_path, False, "") == 0


def test_switch_entry_built_while_off_is_an_error(tmp_path: Path) -> None:
    assert _run(tmp_path, True, "MCP_OTHER") == 1


def test_switch_entry_without_switches_is_required(tmp_path: Path) -> None:
    assert _run(tmp_path, True, None) == 0
    assert _run(tmp_path, False, None) == 1


def test_old_debug_forms_are_unchanged(tmp_path: Path) -> None:
    entries = tmp_path / "e.txt"
    entries.write_text("a 0x100\nb 0x100 debug\nc 0x100 debug optional\n", encoding="utf-8")
    assert [e[0] for e in stack_sum.read_entries(entries, "release")] == ["a"]
    assert [e[0] for e in stack_sum.read_entries(entries, "debug")] == ["a", "b", "c"]
    assert "c" in stack_sum.OPTIONAL and stack_sum.REQUIRES == {}
    bad = tmp_path / "bad.txt"
    bad.write_text("a 0x100 debug lowercase\n", encoding="utf-8")
    with pytest.raises(stack_sum.StackError):
        stack_sum.read_entries(bad, "debug")
