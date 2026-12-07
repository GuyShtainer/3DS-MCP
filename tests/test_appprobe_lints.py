"""Lane H2: the lints of PLAN 7.1 on the server side of the probe: what it may import, which methods of the files and gdb
facades it may call, which names it may write, and the result class of every reason it raises."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.test_appprobe_service import Rig
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio
PACKAGE = Path(__file__).resolve().parents[1] / "threeds_mcp" / "appprobe"
SOURCES = sorted(PACKAGE.glob("*.py"))
FILES_CALLS = {"put_new", "exists", "probe_size", "get_probe_answer", "cap_bytes", "link_up", "end_call"}  # probe_size: allowed, unused since review m15  # link_up, end_call: the sound source (mcp-336)
GDB_CALLS = {"processes"}
CLIENT_CALLS = {"read_boot", "read_symbol_span", "resolve_target"}  # the memory source's whole use of GdbClient
FORBIDDEN_IMPORTS = ("threeds_mcp.ir", "threeds_mcp.guard", "threeds_mcp.guardclient", "threeds_mcp.input", "threeds_mcp.gdb", "socket", "subprocess")
UNKNOWN_REASONS = {"PROBE_HELLO_UNANSWERED", "PROBE_HUSH_UNREADABLE", "PROBE_MARKER_UNSURE"}


def tree(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"))


def test_appprobe_imports_no_input_guard_socket_or_gdb_module():
    for path in SOURCES:
        for node in ast.walk(tree(path)):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            for name in names:
                assert not name.startswith(FORBIDDEN_IMPORTS), f"{path.name} imports {name}"


def attribute_chain(node: ast.AST) -> list[str]:
    out: list[str] = []
    while isinstance(node, ast.Attribute):
        out.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        out.append(node.id)
    return list(reversed(out))


def test_appprobe_touches_the_files_and_gdb_facades_only_through_the_allowed_methods():
    seen: dict[str, set[str]] = {"files": set(), "gdb": set(), "client": set()}
    for path in SOURCES:
        for node in ast.walk(tree(path)):
            if not isinstance(node, ast.Attribute):
                continue
            chain = attribute_chain(node)
            if len(chain) >= 3 and chain[0] == "self" and chain[1] in ("files", "gdb", "_client"):
                seen["client" if chain[1] == "_client" else chain[1]].add(chain[2])
    assert seen["files"] <= FILES_CALLS, seen["files"] - FILES_CALLS
    assert seen["gdb"] <= GDB_CALLS, seen["gdb"] - GDB_CALLS
    assert seen["client"] <= CLIENT_CALLS, seen["client"] - CLIENT_CALLS
    assert {"put_new", "exists", "get_probe_answer"} <= seen["files"]  # the lint sees the real calls


def test_no_module_builds_a_write_into_app_memory():
    for path in SOURCES:
        text = path.read_text(encoding="utf-8")
        for needle in ('"M"', "'M'", '"X"', "write_memory", "_read_checked", "vFile:", "unlink", ".rm("):
            assert needle not in text, f"{path.name} mentions {needle}"


def test_a_reason_is_raised_only_as_the_class_the_plan_gives_it():
    """Unknown only with the three UNKNOWN reasons (or INTERNAL carried over from the files layer); Refused / ProbeFailed never with them."""
    for path in SOURCES:
        for node in ast.walk(tree(path)):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("Unknown", "Refused", "ProbeFailed")):
                continue
            first = node.args[0] if node.args else None
            if not (isinstance(first, ast.Attribute) and isinstance(first.value, ast.Name) and first.value.id == "Reason"):
                continue
            reason = first.attr
            if node.func.id == "Unknown":
                assert reason in UNKNOWN_REASONS, f"{path.name}:{node.lineno}: Unknown({reason})"
            else:
                assert reason not in UNKNOWN_REASONS, f"{path.name}:{node.lineno}: {node.func.id}({reason}) must latch"


def test_every_new_reason_exists_and_the_unknown_ones_are_exactly_three():
    for name in UNKNOWN_REASONS | {"PROBE_NO_ANSWER", "PROBE_BAD_ANSWER", "PROBE_HUSHED", "PROBE_ABSENT", "APP_NOT_RUNNING"}:
        assert Reason[name].value == name.lower()


async def test_the_write_set_of_a_run_is_exactly_the_servers_own_req_and_go_names():
    rig = Rig(params={"probe_frame_max_s": 120})
    from tests.test_appprobe_service import classify

    for call in (
        lambda: rig.service.status("testapp", rig.effect()),
        lambda: rig.service.counters("testapp", rig.effect(), reset_max=True),
        lambda: rig.service.log("testapp", rig.effect()),
        lambda: rig.service.frame("testapp", rig.effect(), screen="top", eye="left"),
        lambda: rig.service.hush("testapp", 5, rig.effect()),
    ):
        await classify(rig, call())
    session = f"{rig.service.transport.session:08x}"
    assert rig.files.created and all(n.startswith((f"req-{session}-", f"go-{session}-")) for n in rig.files.created)
    assert {step for step, _, _ in rig.files.log} <= {
        "exists_folder", "exists", "size", "get", "req_stat", "req_prepare", "req_open_sent", "go_stat", "go_prepare", "go_open_sent",
    }  # fmt: skip
    assert all(read.startswith("rsp-") for read in rig.files.reads)
