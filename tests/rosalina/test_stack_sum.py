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
        if tail == "triangle":  # an LTO ICF alias: no frame line, shape triangle
            parts.append(f'node: {{ title: "{name}" label: "{name}\\nfixture.c:1:1" shape : triangle }}')
        else:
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


def test_plain_optional_entry_is_checked_in_every_mode_and_skipped_when_absent(tmp_path: Path) -> None:
    """LF-2B F7: `name bytes optional` (disarm_task) is read in release and debug mode, and skipped when its function is not built."""
    entries = tmp_path / "e.txt"
    entries.write_text("root 0x1000\ntask 0x1000 optional\n", encoding="utf-8")
    assert [e[0] for e in stack_sum.read_entries(entries, "release")] == ["root", "task"]
    assert [e[0] for e in stack_sum.read_entries(entries, "debug")] == ["root", "task"]
    assert "task" in stack_sum.OPTIONAL and stack_sum.REQUIRES == {}
    (tmp_path / "a.ci").write_text(ci({"root": frame(8)}, []), encoding="utf-8")
    assert stack_sum.main(["--ci-dir", str(tmp_path), "--entries", str(entries)]) == 0  # absent: skipped
    (tmp_path / "a.ci").write_text(ci({"root": frame(8), "task": frame(0x1000)}, []), encoding="utf-8")
    assert stack_sum.main(["--ci-dir", str(tmp_path), "--entries", str(entries)]) == 1  # built and over 60 percent: checked


def test_a_file_local_static_entry_is_found_by_its_file_prefixed_title(tmp_path: Path) -> None:
    """LF-2B F7: disarm_task is static, so its node is titled `<path>/mcp_app.c:disarm_task`; it must be checked, not skipped."""
    entries = tmp_path / "e.txt"
    entries.write_text("disarm_task 0x1000 optional\n", encoding="utf-8")
    (tmp_path / "a.ci").write_text(ci({"D:/x/glue/mcp_app.c:disarm_task": frame(0x1000)}, []), encoding="utf-8")
    assert stack_sum.main(["--ci-dir", str(tmp_path), "--entries", str(entries)]) == 1  # found and over 60 percent
    (tmp_path / "a.ci").write_text(ci({"D:/x/glue/mcp_app.c:disarm_task": frame(32)}, []), encoding="utf-8")
    assert stack_sum.main(["--ci-dir", str(tmp_path), "--entries", str(entries)]) == 0


def _launch_entries(tmp_path: Path, built: bool, mode: str, switches: str) -> int:
    nodes = {"root": frame(8)}
    if built:
        nodes["D:/x/glue/mcp_app.c:disarm_task"] = frame(32)
    (tmp_path / "a.ci").write_text(ci(nodes, []), encoding="utf-8")
    entries = tmp_path / "e.txt"
    entries.write_text("root 0x1000\ndisarm_task 0x1000 MCP_LAUNCH\n", encoding="utf-8")
    return stack_sum.main(["--ci-dir", str(tmp_path), "--entries", str(entries), "--mode", mode, "--switches", switches])


def test_disarm_task_is_required_when_the_build_holds_mcp_launch(tmp_path: Path) -> None:
    """LF-6b (review minor 8): `name bytes MCP_LAUNCH` holds in release and debug mode; a missing node is an error, not a skip."""
    for mode in ("release", "debug"):
        assert _launch_entries(tmp_path, True, mode, "MCP_A MCP_LAUNCH") == 0
        assert _launch_entries(tmp_path, False, mode, "MCP_A MCP_LAUNCH") == 1  # switch on, node missing: not skipped
        assert _launch_entries(tmp_path, False, mode, "MCP_A") == 0  # switch off, node absent: skipped
        assert _launch_entries(tmp_path, True, mode, "MCP_A") == 1  # built without the switch: an error


def test_the_real_entries_file_ties_disarm_task_to_mcp_launch() -> None:
    real = Path(__file__).resolve().parents[2] / "rosalina-mcp" / "stack-entries.txt"
    stack_sum.read_entries(real, "release")
    assert stack_sum.REQUIRES.get("disarm_task") == "MCP_LAUNCH"
    assert "disarm_task" not in stack_sum.OPTIONAL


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


# --- LTO (WO-2 bytes, C1a): the ltrans graph of the cold files, review S1 (a) to (g) and N5 ---

TMP = "D:\\lazpy\\build\\x\\tmp\\ccX.ltrans0.o:"  # the title prefix GCC gives an ltrans-local function (drive colon, backslashes)


def lt(name: str) -> str:
    return TMP + name


def test_lto_local_entry_resolves_and_a_drive_colon_parses() -> None:
    """(a) An entry LTO localised resolves from its bare name; the path's drive colon does not break the title."""
    graph = stack_sum.parse_ci(ci({lt("Foo"): frame(40), lt("leaf"): frame(8)}, [(lt("Foo"), lt("leaf"))]))
    assert set(graph) == {"lto:Foo", "lto:leaf"}
    assert stack_sum.worst_path(graph, "Foo") == (48, ["lto:Foo", "lto:leaf"])


def test_lto_alias_with_one_edge_costs_its_target_and_two_edges_fail() -> None:
    """(b) A triangle alias has frame 0 and one edge; any other edge count fails."""
    one = stack_sum.parse_ci(ci({"entry": frame(8), lt("a.lto_priv.1"): "triangle", lt("a.lto_priv.0"): frame(32)},
                                [("entry", lt("a.lto_priv.1")), (lt("a.lto_priv.1"), lt("a.lto_priv.0"))]))
    assert stack_sum.worst_path(one, "entry")[0] == 40
    two = stack_sum.parse_ci(ci({"entry": frame(8), lt("a.lto_priv.1"): "triangle", lt("a.lto_priv.0"): frame(32), lt("b"): frame(4)},
                                [("entry", lt("a.lto_priv.1")), (lt("a.lto_priv.1"), lt("a.lto_priv.0")), (lt("a.lto_priv.1"), lt("b"))]))
    with pytest.raises(stack_sum.StackError, match="alias"):
        stack_sum.worst_path(two, "entry")


def test_lto_suffixes_stay_separate_nodes_and_an_ambiguous_entry_fails() -> None:
    """(c) put_dec.lto_priv.0 and .1 are two nodes; an entry that matches both is a FAIL."""
    graph = stack_sum.parse_ci(ci({lt("put_dec.lto_priv.0"): frame(16), lt("put_dec.lto_priv.1"): frame(24)}, []))
    assert set(graph) == {"lto:put_dec.lto_priv.0", "lto:put_dec.lto_priv.1"}
    assert graph["lto:put_dec.lto_priv.1"].frame == 24
    with pytest.raises(stack_sum.StackError, match="ambiguous"):
        stack_sum.worst_path(graph, "put_dec")
    one = stack_sum.parse_ci(ci({lt("put_dec.lto_priv.0"): frame(16)}, []))
    assert stack_sum.worst_path(one, "put_dec")[0] == 16  # a unique suffixed match resolves


def _recover(extra: dict[str, str]) -> stack_sum.Graph:
    nodes = {"entry": frame(8), lt("fsseq_list_recover.constprop.0"): frame(8), **extra}
    edges = [("entry", lt("fsseq_list_recover.constprop.0")), (lt("fsseq_list_recover.constprop.0"), stack_sum.INDIRECT)]
    return stack_sum.parse_ci(ci({**nodes, stack_sum.INDIRECT: "x"}, edges))


def test_lto_allow_indirect_matches_the_base_name_only_when_it_is_unique() -> None:
    """(d) fsseq_list_recover is allowed as lto:fsseq_list_recover.constprop.0; a second node with that base breaks it."""
    assert stack_sum.worst_path(_recover({}), "entry")[0] == 16
    with pytest.raises(stack_sum.StackError, match="indirect"):
        stack_sum.worst_path(_recover({lt("fsseq_list_recover.isra.0"): frame(4)}), "entry")


def test_two_ltrans_files_or_a_later_partition_fail(tmp_path: Path) -> None:
    """(e) -flto-partition=one: one ltrans .ci, and only ltrans0."""
    entries = tmp_path / "entries.txt"
    entries.write_text("entry 0x1000\n", encoding="utf-8")
    text = ci({"entry": frame(8)}, [])
    one = tmp_path / "one"
    one.mkdir()
    (one / "rosalina.elf.ltrans0.ltrans.ci").write_text(text, encoding="utf-8")
    assert stack_sum.main(["--ci-dir", str(one), "--entries", str(entries)]) == 0
    (one / "rosalina.elf.ltrans1.ltrans.ci").write_text(text, encoding="utf-8")
    assert stack_sum.main(["--ci-dir", str(one), "--entries", str(entries)]) == 1
    two = tmp_path / "two"
    (two / "a").mkdir(parents=True)
    (two / "b").mkdir()
    for sub in ("a", "b"):
        (two / sub / "rosalina.elf.ltrans0.ltrans.ci").write_text(text, encoding="utf-8")
    assert stack_sum.main(["--ci-dir", str(two), "--entries", str(entries)]) == 1
    with pytest.raises(stack_sum.StackError, match="ltrans1"):
        stack_sum.parse_ci(ci({"D:\\t\\ccX.ltrans1.o:Foo": frame(8)}, []))


def test_an_lto_node_with_no_frame_that_is_not_an_alias_fails() -> None:
    """(f) A defined ltrans node must have a frame or be an alias; the bare external allow list does not cover it."""
    graph = stack_sum.parse_ci(ci({"entry": frame(8), lt("svcSleepThread"): "x"}, [("entry", lt("svcSleepThread"))]))
    with pytest.raises(stack_sum.StackError, match="no frame figure"):
        stack_sum.worst_path(graph, "entry")


def test_a_dynamic_frame_in_an_lto_node_fails() -> None:
    """N5: the ltrans label is read like any other, and a dynamic frame fails."""
    graph = stack_sum.parse_ci(ci({"entry": frame(8), lt("f"): "32 bytes (dynamic)\\n0 dynamic objects"}, [("entry", lt("f"))]))
    with pytest.raises(stack_sum.StackError, match="dynamic"):
        stack_sum.worst_path(graph, "entry")
    ok = stack_sum.parse_ci(ci({"entry": frame(8), lt("f"): frame(32)}, [("entry", lt("f"))]))
    assert stack_sum.worst_path(ok, "entry")[0] == 40


def test_lto_reports_print_the_name_with_its_suffix() -> None:
    """(g) The report names the lto: node with its suffix, so two runs diff cleanly."""
    graph = stack_sum.parse_ci(ci({"entry": frame(8), lt("f.isra.0"): frame(8)}, [("entry", lt("f.isra.0"))]))
    assert "via entry -> lto:f.isra.0" in stack_sum.check(graph, [("entry", 1000)], 60)[0]
