"""KIT-K13-BIND S2: the batch path of ``n3ds_emu_vs_hw`` end to end, over a fake wrapper process (no emulator, no PC, no console).

Kills the review's M1 (``emu_ring.clear()`` removed), M2 (the batch branch never taken) and M10 (the prefetch not passed).
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from tests.test_emu_batch import FakeWrapper
from tests.test_emu_ring_compare import COUNTERS_AT, RING_AT, WHERE, RingHarness, frames, hw_dump
from tests.test_emu_vs_hw import hardware_folder, plan_of, png
from threeds_mcp.recipes.backend_emu_batch import batch_factory
from threeds_mcp.recipes.emu_tool import Seams, build_emu_tools
from threeds_mcp.server.results import ResultClass, ok

pytestmark = pytest.mark.anyio


class RingWrapper(FakeWrapper):
    """A wrapper whose guest memory is a ring harness's: it serves every ``--read`` from it (short ranges are zero padded)."""

    def __init__(self, emu_entries, **kw) -> None:
        super().__init__(**kw)
        self.mem = RingHarness(emu_entries).mem

    def __call__(self, argv, env, timeout):
        self.calls.append((list(argv), dict(env)))
        doc = json.loads(Path(argv[argv.index("--options") + 1]).read_text())
        self.timelines.append(doc)
        reads = []
        for i, arg in enumerate(argv):
            if arg == "--read":
                addr, _, n = argv[i + 1].partition(":")
                base = next((b for b, d in self.mem.items() if b <= int(addr, 0) < b + len(d)), None)
                chunk = b"" if base is None else self.mem[base][int(addr, 0) - base : int(addr, 0) - base + int(n)]
                reads.append(chunk.ljust(int(n), b"\0").hex())
        shots = {str(f): {k: base64.b64encode(png(f % 250)).decode() for k in ("top", "bottom")} for f in doc["shots"]}
        out = {"stopped_by": "frames", "frames": doc["frames"], "host": "pcn", "error": None, "reads": reads, "shots": shots}
        return 0, json.dumps(out) + "\n", ""


def batch_tool(tmp_path: Path, wrapper: RingWrapper, hw_entries, *, ring: bool = True):
    root = tmp_path / "runs"
    root.mkdir(exist_ok=True)
    app = tmp_path / "app.3dsx"
    app.write_bytes(b"x")
    script = tmp_path / "lazpy-py"
    script.write_text("#!/bin/sh\n")

    async def hardware(session, recipe, inputs):
        return ok("ran on the console", run=hardware_folder(root, "hw-1", 10))

    factory = batch_factory(app=lambda recipe: app, workdir=lambda: tmp_path / "jobs", wrapper=script, environ={"EMU_HOST": "auto"},
                            run_wrapper=wrapper)
    spec, = build_emu_tools(runs_root=lambda: root, seams=Seams(lambda recipe, inputs: plan_of(), hardware), harness_factory=factory,
                            directory=lambda: tmp_path / "state", also_busy=None, environ={"EMU_HOST": "auto"},
                            ring_where=(lambda: WHERE) if ring else None, hardware_ring=(lambda run: hw_dump(hw_entries)) if ring else None)
    return spec.fn


async def test_the_batch_path_makes_one_wrapper_call_and_compares_the_ring_from_the_jobs_bytes(tmp_path):
    wrapper = RingWrapper(frames(40))
    res = await batch_tool(tmp_path, wrapper, frames(40))(None, "mini")
    assert res.cls is ResultClass.OK, res.text
    assert len(wrapper.calls) == 1  # M2: the batch branch was taken, once
    argv = wrapper.calls[0][0]
    assert f"{COUNTERS_AT:#x}:{0x524}" in argv and f"{RING_AT:#x}:{4096 * 40}" in argv  # M10: the prefetch reached the job
    ring = res.data["ring_compare"]
    assert ring["state"] == "compared", ring  # M1: pass 1's "not read" text was cleared, the job's bytes were compared
    assert ring["slots"][0]["frames_equal"] == 40 and ring["frames_emulator"] == 40
    assert res.data["emulator_host"] == "pcn" and "emulator_reason" in res.data and res.data["host"] == "pc"


async def test_a_plant_on_the_batch_path_is_proven_by_the_constant_delta(tmp_path):
    wrapper = RingWrapper(frames(40, plant_from=0))
    res = await batch_tool(tmp_path, wrapper, frames(40))(None, "mini", emu_only={"plant": "1"})
    assert res.cls is ResultClass.OK, res.text
    assert res.data["ring_compare"]["plant_frames_seen"] == 40
    assert wrapper.timelines[0]["inputs"][0][2] == ["ZL", "ZR", "SELECT"]  # the chord is the job's first input


async def test_a_plant_the_ring_never_shows_is_refused(tmp_path):
    res = await batch_tool(tmp_path, RingWrapper(frames(40)), frames(40))(None, "mini", emu_only={"plant": "1"})
    assert res.cls is ResultClass.REFUSED and "plant was not seen" in res.text
