"""Lane W2: n3ds_run_start / n3ds_run_end."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from tests.fakes.clock import FakeClock
from threeds_mcp.run import RunStore
from threeds_mcp.run.tools import build_run_tools
from threeds_mcp.server.facade import GuardStatus
from threeds_mcp.server.results import ResultClass, Reason
from threeds_mcp.server.spec import Kind


class Guard:
    def __init__(self) -> None:
        self.latch: str | None = None

    async def status(self) -> GuardStatus:
        return GuardStatus(True, 2, True, 50.0, self.latch)


def rig(tmp_path: Path):
    run = RunStore(tmp_path, FakeClock(), inflight=lambda: 0)
    guard = Guard()
    local = [None]
    specs = {s.name: s for s in build_run_tools(SimpleNamespace(run=run, guard=guard), lambda: local[0])}
    return run, guard, local, specs


def call(spec, **kw):
    return anyio.run(lambda: spec.fn(None, **kw))


def test_specs_are_safety_kind_and_inert_ok(tmp_path):
    _, _, _, specs = rig(tmp_path)
    assert set(specs) == {"n3ds_run_start", "n3ds_run_end"}
    assert all(s.kind is Kind.SAFETY and s.inert_ok and not s.is_read_only for s in specs.values())


def test_start_then_end_pass(tmp_path):
    run, _, _, specs = rig(tmp_path)
    started = call(specs["n3ds_run_start"], label="My Run")
    assert started.cls is ResultClass.OK and started.data["label"] == "my-run"
    run.record({"tool": "n3ds_status", "class": "OK", "reason": "", "latch": ""})  # PASS needs a console call
    ended = call(specs["n3ds_run_end"], verdict="PASS", note="all fine")
    assert ended.cls is ResultClass.OK and ended.data["verdict"] == "PASS" and run.current() is None


def test_start_while_open_and_bad_label_are_refused(tmp_path):
    _, _, _, specs = rig(tmp_path)
    assert call(specs["n3ds_run_start"], label="a").cls is ResultClass.OK
    again = call(specs["n3ds_run_start"], label="b")
    assert (again.cls, again.reason) == (ResultClass.REFUSED, Reason.BUSY)
    bad = call(specs["n3ds_run_end"], verdict="MAYBE")
    assert bad.cls is ResultClass.REFUSED


def test_pass_refused_while_guard_or_local_latch_set_and_fail_allowed(tmp_path):
    run, guard, local, specs = rig(tmp_path)
    call(specs["n3ds_run_start"], label="a")
    guard.latch = "combo lost"
    refused = call(specs["n3ds_run_end"], verdict="PASS")
    assert (refused.cls, refused.reason) == (ResultClass.REFUSED, Reason.LATCH_SET) and "combo lost" in refused.text
    guard.latch, local[0] = None, "latch-pending.json present"
    assert call(specs["n3ds_run_end"], verdict="PASS").reason is Reason.LATCH_SET
    assert call(specs["n3ds_run_end"], verdict="FAIL").cls is ResultClass.OK and run.current() is None


def test_pass_refused_after_an_unknown_call(tmp_path):
    run, _, _, specs = rig(tmp_path)
    call(specs["n3ds_run_start"], label="a")
    run.record({"tool": "n3ds_press", "class": "UNKNOWN", "latch": "x"})
    refused = call(specs["n3ds_run_end"], verdict="PASS")
    assert refused.cls is ResultClass.REFUSED and "UNKNOWN" in refused.text
    assert call(specs["n3ds_run_end"], verdict="UNPROVEN", note="n").cls is ResultClass.OK
    last = json.loads((Path(run._root) / sorted(p.name for p in Path(run._root).iterdir() if p.is_dir())[0] / "transcript.jsonl").read_text().splitlines()[-1])
    assert last["verdict"] == "UNPROVEN" and last["summary"]["unknown"] == 1
