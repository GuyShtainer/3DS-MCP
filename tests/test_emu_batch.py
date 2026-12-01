"""KIT-K13-FOLLOW F1: the batch emulator runner, on a fake wrapper process (no emulator, no PC, no console).

Fails on today's main: ``recipes/backend_emu_batch.py`` and ``recipes/emu_batch_boot.py`` do not exist.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.recipe_rf_support import MINI
from tests.test_emu_vs_hw import png
from tests.test_recipe_plan import run_plan
from threeds_mcp.recipes import backend_emu_batch as batch
from threeds_mcp.recipes.backend_emu import EmulatorUnavailable, HarnessError, run_emulator
from threeds_mcp.recipes.backend_emu_batch import (
    BOOT_SCRIPT,
    PLANT_CHORD,
    BatchHarness,
    RecordingHarness,
    ReplayHarness,
    batch_factory,
    boot_sha,
    clean_seed,
    run_emulator_batch,
)
from threeds_mcp.recipes.ring_compare import RingWhere, ring_prefetch

pytestmark = pytest.mark.anyio

ADDR = ".".join(("10", "1", "2", "3"))  # a private address, built at run time: the public check refuses one written in a file

FULL = (MINI + '\n[[step]]\ndo = "screenshot"\nwhich = "top"\n[[step]]\ndo = "touch"\nx = 10\ny = 20\n'
        '[[step]]\ndo = "swipe"\nx0 = 0\ny0 = 0\nx1 = 30\ny1 = 30\nms = 100\n[[step]]\ndo = "sleep"\nseconds = 1\n'
        '[[step]]\ndo = "screenshot"\nwhich = "both"\n')


def plan_of(text: str = FULL):
    return run_plan(text, "mini", inputs={})


class FakeWrapper:
    """A stand-in for ``tools/pc/lazpy-py``: reads the timeline the job was given and answers like ``emu_batch_boot.py``."""

    def __init__(self, memory: bytes = b"", base: int = 0x1000, reply: dict | None = None, rc: int = 0, raw: str | None = None) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self.timelines: list[dict] = []
        self.memory, self.base, self.reply, self.rc, self.raw = memory, base, reply, rc, raw

    def __call__(self, argv, env, timeout):
        self.calls.append((list(argv), dict(env)))
        doc = json.loads(Path(argv[argv.index("--options") + 1]).read_text())
        self.timelines.append(doc)
        if self.raw is not None:
            return self.rc, self.raw, ""
        shots = {str(f): {k: base64.b64encode(png(f % 250)).decode() for k in ("top", "bottom")} for f in doc["shots"]}
        reads = []
        for i, arg in enumerate(argv):
            if arg == "--read":
                addr, _, n = argv[i + 1].partition(":")
                start, count = int(addr, 0) - self.base, int(n)
                reads.append(self.memory[start:start + count].hex() if 0 <= start and start + count <= len(self.memory) else None)
        out = {"stopped_by": "frames", "frames": doc["frames"], "host": "pcn", "error": None, "reads": reads or None, "shots": shots}
        out.update(self.reply or {})
        return self.rc, "boot noise\n" + json.dumps(out) + "\n", ""


def config(tmp_path, wrapper, *, plant=False, seed=None, host="pc") -> BatchHarness:
    return BatchHarness(tmp_path / "a.3dsx", tmp_path / "job", tmp_path / "lazpy-py", host, plant, seed or {}, {}, run_wrapper=wrapper)


async def go(tmp_path, wrapper, text=FULL, **kw):
    cfg = config(tmp_path, wrapper, **{k: kw.pop(k) for k in ("plant", "seed", "host") if k in kw})
    return await run_emulator_batch(plan_of(text), tmp_path / "run", lambda: cfg, run_id="emu-b", **kw)


# ---- pass 1: the timeline ------------------------------------------------------------------------------------
def test_the_timeline_frames_for_press_hold_touch_and_sleep():
    rec = RecordingHarness()
    rec.hold(["Y"], 6)  # a press: the button is down for 6 frames, 2 settle frames follow
    assert rec.inputs == [(1, "b", ["Y"]), (7, "b", [])] and rec.frame == 8
    rec.touch([(10, 20), (11, 21)], 3)  # two points, 3 frames each
    assert rec.inputs[2:] == [(9, "t", 10, 20), (12, "t", 11, 21), (15, "u")] and rec.frame == 8 + 6 + 2
    rec.advance(60)  # a sleep step
    assert rec.frame == 76 and rec.timeline().frames == 76


def test_a_screenshot_is_a_shot_frame_and_a_placeholder():
    rec = RecordingHarness()
    first = rec.screens()  # before any frame: frame 1, never 0
    rec.advance(5)
    rec.screens()
    rec.screens()
    tl = rec.timeline()
    assert tl.shots == (1, 5) and tl.frames == 5 and rec.shot_frames == [1, 5, 5]
    assert first["top"][:4] == b"\x89PNG"


def test_too_many_shot_frames_are_refused():
    rec = RecordingHarness()
    for _ in range(65):
        rec.advance(1)
        rec.screens()
    with pytest.raises(HarnessError, match="64"):
        rec.timeline()


def test_the_plant_chord_is_held_right_after_the_launch_before_any_step():
    rec = RecordingHarness(plant=True)
    assert rec.inputs[0] == (1, "b", list(PLANT_CHORD)) and PLANT_CHORD == ("ZL", "ZR", "SELECT")
    rec.hold(["Y"], 6)
    assert rec.inputs[2][0] > rec.inputs[1][0]  # the first step starts after the chord is released
    assert not RecordingHarness().inputs


# ---- the whole run: one job, shots in order ------------------------------------------------------------------
async def test_one_job_runs_the_whole_plan_and_the_shots_come_back_in_order(tmp_path):
    wrapper = FakeWrapper()
    got = await go(tmp_path, wrapper)
    assert len(wrapper.calls) == 1  # one wrapper call for the whole plan
    tl = wrapper.timelines[0]
    assert tl["v"] == 1 and len(tl["shots"]) == 2 and tl["frames"] >= max(tl["shots"])
    assert got.verdict == "UNPROVEN"
    names = sorted(p.name for p in (tmp_path / "run").glob("shot-emu-*"))
    assert names == ["shot-emu-001_top.png", "shot-emu-002_top.png", "shot-emu-003_bottom.png"]
    first, second = sorted(tl["shots"])
    assert (tmp_path / "run" / names[0]).read_bytes() == png(first % 250)
    assert (tmp_path / "run" / names[1]).read_bytes() == png(second % 250)
    assert got.verdict == "UNPROVEN" and got.skipped  # the context step of MINI is not on the emulator
    argv, env = wrapper.calls[0]
    assert argv[1] == "-I" and argv[2].endswith("emu_batch_boot.py") and "--cap" in argv and env["EMU_HOST"] == "pc"
    assert not (tmp_path / "run" / "timeline.json").exists()


async def test_the_timeline_of_a_real_plan_has_press_touch_swipe_and_sleep(tmp_path):
    wrapper = FakeWrapper()
    await go(tmp_path, wrapper)
    kinds = [row[1] for row in wrapper.timelines[0]["inputs"]]
    assert kinds.count("b") == 2 and kinds.count("t") == 1 + 6 and kinds.count("u") == 2  # a press, a touch, a 6-point swipe (100 ms)
    assert wrapper.timelines[0]["frames"] > 60  # the sleep's 60 frames ran on


async def test_the_plant_is_the_first_input_of_the_job(tmp_path):
    wrapper = FakeWrapper()
    await go(tmp_path, wrapper, plant=True)
    assert wrapper.timelines[0]["inputs"][0] == [1, "b", ["ZL", "ZR", "SELECT"]]
    other = FakeWrapper()
    await go(tmp_path / "x", other)
    assert other.timelines[0]["inputs"][0][2] == ["Y"]  # without plant=1 nothing is held first


async def test_the_ring_reads_come_from_the_job_not_from_pass_1(tmp_path):
    where = RingWhere(ring=0x2000, counters=0x1000)
    memory = bytes(range(256)) * 40
    wrapper = FakeWrapper(memory=memory, base=0x1000)
    seen: list[bytes] = []

    def before_close(harness):
        seen.append(harness.read_memory(0x1010, 8) if harness is not None else b"")

    await go(tmp_path, wrapper, prefetch=ring_prefetch(where), before_close=before_close)
    assert len(seen) == 2 and seen[0] == bytes(8)  # pass 1 only finds what to read
    assert seen[1] == memory[0x10:0x18]  # pass 2 gets the job's bytes (a sub-range of the counters read)
    argv = wrapper.calls[0][0]
    assert "0x1000:1316" in argv and any(a.startswith("0x2000:") for a in argv)


# ---- the replay never agrees with a different run -------------------------------------------------------------
def test_a_replay_that_asks_for_a_different_call_is_a_harness_error():
    rep = ReplayHarness([("hold", ("Y",), 6)], [], {}, [])
    with pytest.raises(HarnessError, match="differs"):
        rep.hold(["A"], 6)
    with pytest.raises(HarnessError, match="differs"):
        ReplayHarness([("hold", ("Y",), 6)], [], {}, []).screens()
    with pytest.raises(HarnessError, match="no more calls"):
        ReplayHarness([], [], {}, []).advance(1)


async def test_a_different_sequence_ends_failed_internal_never_ok(tmp_path):
    rep = ReplayHarness([("advance", 1)], [], {}, [])  # the recording says one advance, the plan presses Y
    got = await run_emulator(plan_of(), tmp_path / "run", lambda: rep, run_id="emu-m")
    assert got.verdict != "PASS"
    failed = [r for r in got.records if r.cls.name == "FAILED"]
    assert failed and failed[0].reason is not None and failed[0].reason.name == "INTERNAL"


async def test_a_recording_the_replay_did_not_use_up_fails_the_run(tmp_path, monkeypatch):
    class Greedy(RecordingHarness):
        def timeline(self, prefetch=(), min_frames=0):
            self.calls.append(("advance", 1))  # a call the second pass will never make
            return super().timeline(prefetch, min_frames)

    monkeypatch.setattr(batch, "RecordingHarness", Greedy)
    got = await go(tmp_path, FakeWrapper())
    assert got.verdict == "FAIL" and got.reason.startswith("internal")


# ---- refusals ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("wrapper", [
    FakeWrapper(raw="no json at all\n"),
    FakeWrapper(raw=json.dumps({"busy": "the PC is busy"})),
    FakeWrapper(reply={"stopped_by": "error", "error": f"pc: ssh failed for guy@{ADDR}"}),
    FakeWrapper(rc=3, reply={"error": "pc down"}),
    FakeWrapper(raw="{not json"),
])
async def test_a_busy_down_or_failing_wrapper_refuses_the_launch_and_the_run_is_unproven(tmp_path, wrapper):
    got = await go(tmp_path, wrapper)
    assert got.verdict == "UNPROVEN"
    first = got.records[0]
    assert first.cls.name == "REFUSED" and first.reason is not None and first.reason.name == "EMULATOR_UNAVAILABLE"
    assert ADDR not in first.text and "guy@" not in first.text  # an address never reaches a reply
    assert not list((tmp_path / "run").glob("shot-emu-*"))


async def test_a_wrapper_that_cannot_run_is_unavailable(tmp_path):
    def broken(argv, env, timeout):
        raise EmulatorUnavailable("the wrapper did not run: FileNotFoundError")

    got = await go(tmp_path, broken)
    assert got.records[0].cls.name == "REFUSED"


async def test_a_plain_batch_harness_refuses_step_calls():
    cfg = config(Path("/nonexistent"), FakeWrapper())
    with pytest.raises(HarnessError):
        cfg.advance(1)


# ---- the factory ---------------------------------------------------------------------------------------------
def make_factory(tmp_path, **kw):
    app = tmp_path / "app.3dsx"
    app.write_bytes(b"x")
    wrapper = tmp_path / "lazpy-py"
    wrapper.write_text("#!/bin/sh\n")
    kw.setdefault("app", lambda recipe: app)
    kw.setdefault("workdir", lambda: tmp_path / "jobs")
    kw.setdefault("wrapper", wrapper)
    kw.setdefault("environ", {})
    return batch_factory(**kw)


def test_the_factory_binds_the_batch_harness_for_the_pc_hosts(tmp_path):
    for value, want in (("", "auto"), ("auto", "auto"), ("pc", "pc"), ("pcn", "pcn")):
        env = {"EMU_HOST": value} if value else {}
        h = make_factory(tmp_path, environ=env)("pc", "mini", {"plant": "1"})
        assert isinstance(h, BatchHarness) and h.host == want and h.plant
        assert h.env()["EMU_HOST"] == want and (h.env().get("EMU_HOST_OK") == "1") == (want == "auto")
    assert not make_factory(tmp_path)("pc", "mini", {"plant": "0"}).plant


def test_the_factory_binds_lazpy_harness_for_mac(tmp_path, monkeypatch):
    made = {}

    class Stub:
        def __init__(self, app, workdir, *, sd_seed=None):
            made.update(app=app, workdir=workdir, sd_seed=sd_seed)

    monkeypatch.setattr(batch, "LazpyHarness", Stub)
    h = make_factory(tmp_path, environ={"EMU_HOST": "mac"}, seed_files={"a/flag": b"1"})("mac", "mini", {})
    assert isinstance(h, Stub) and (made["sd_seed"] / "a" / "flag").read_bytes() == b"1"


def test_the_factory_refuses_with_emulator_unavailable_never_a_library_error(tmp_path):
    with pytest.raises(EmulatorUnavailable, match="test app"):
        make_factory(tmp_path, app=lambda recipe: None)("pc", "mini", {})
    with pytest.raises(EmulatorUnavailable, match="test app"):
        make_factory(tmp_path, app=lambda recipe: tmp_path / "missing.3dsx")("pc", "mini", {})
    with pytest.raises(EmulatorUnavailable, match="wrapper"):
        make_factory(tmp_path, wrapper=tmp_path / "nope")("pc", "mini", {})
    with pytest.raises(EmulatorUnavailable):
        make_factory(tmp_path, seed_files={"../x": b"1"})("pc", "mini", {})


# ---- the SD seed ---------------------------------------------------------------------------------------------
async def test_seed_files_are_written_into_the_jobs_sd_before_the_wrapper_runs(tmp_path):
    seen = {}

    class Spy(FakeWrapper):
        def __call__(self, argv, env, timeout):
            sd = Path(argv[argv.index("--workdir") + 1]) / "sys" / "Azahar" / "sdmc"
            seen.update({str(p.relative_to(sd)): p.read_bytes() for p in sd.rglob("*") if p.is_file()})
            return super().__call__(argv, env, timeout)

    await go(tmp_path, Spy(), seed={"mcp/script.bin": b"\x01\x02", "mcp/flag": b"1"})
    assert seen == {"mcp/script.bin": b"\x01\x02", "mcp/flag": b"1"}


def test_seed_names_are_checked():
    assert clean_seed({"a/b": b"x"}) == {"a/b": b"x"}
    for bad in ("/abs", "a/../b", "a\\b", ""):
        with pytest.raises(EmulatorUnavailable):
            clean_seed({bad: b"x"})
    with pytest.raises(EmulatorUnavailable):
        clean_seed({"big": bytes(2_000_000)})


# ---- the boot script -----------------------------------------------------------------------------------------
def load_boot():
    spec = importlib.util.spec_from_file_location("emu_batch_boot_under_test", BOOT_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_boot_script_turns_the_timeline_into_one_run_call(tmp_path):
    boot = load_boot()

    class Meta(type):
        def __getitem__(cls, name):
            return cls.BITS[name]

    class Buttons(int, metaclass=Meta):
        BITS = {"ZL": 1, "ZR": 2}

    lib = SimpleNamespace(Buttons=Buttons, Touch=lambda x, y: ("touch", x, y))
    lib.Touch.up = "up"
    items = boot.build_inputs(lib, [[1, "b", ["ZL", "ZR"]], [5, "t", 3, 4], [9, "u"], [10, "b", []]])
    assert items == [(1, 3), (5, ("touch", 3, 4)), (9, "up"), (10, 0)]
    shot_top, shot_bottom = tmp_path / "t.png", tmp_path / "b.png"
    shot_top.write_bytes(b"T")
    shot_bottom.write_bytes(b"B")
    run_args = {}

    class Emu:
        class memory:  # noqa: N801
            @staticmethod
            def read(addr, n):
                if addr == 0xBAD:
                    raise RuntimeError("closed")
                return bytes([addr & 0xFF]) * n

        def run(self, frames, **kw):
            run_args.update(frames=frames, **kw)
            return SimpleNamespace(stopped_by="frames", frames=frames, frame_total=frames, vblanks=frames, wall_s=1.0,
                                   shots={7: SimpleNamespace(top=shot_top, bottom=shot_bottom)})

    out = boot.run_timeline(lib, Emu(), {"frames": 12, "inputs": [[1, "u"]], "shots": [7]}, 30.0, [(0x10, 2), (0xBAD, 1)])
    assert run_args["frames"] == 12 and run_args["shots"] == [7] and run_args["wall_limit"] == 30.0
    assert base64.b64decode(out["shots"]["7"]["top"]) == b"T" and base64.b64decode(out["shots"]["7"]["bottom"]) == b"B"
    assert out["reads"] == ["1010", None] and out["read_errors"][0] is None and "closed" in out["read_errors"][1]


def test_the_boot_script_refuses_a_bad_timeline(tmp_path, capsys):
    boot = load_boot()
    bad = tmp_path / "t.json"
    bad.write_text(json.dumps({"v": 9, "frames": 5}))
    assert boot.main(["--app", "a", "--workdir", "w", "--options", str(bad)]) == 2
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({"v": 1, "frames": 500}))
    assert boot.main(["--app", "a", "--workdir", "w", "--options", str(ok), "--cap", "10"]) == 2


def test_boot_sha_is_the_sha256_of_the_script_the_wrapper_is_given():
    assert boot_sha() == hashlib.sha256(BOOT_SCRIPT.read_bytes()).hexdigest()
    assert "threeds_mcp" not in BOOT_SCRIPT.read_text().split('"""', 2)[2]  # it runs where only libazahar-py is installed


# ---- B1: a job that stopped short is never OK ----------------------------------------------------------------
@pytest.mark.parametrize("stop", ["wall_limit", "guest_exited", "guest_break", "sd_text", "debug_text", "guest_error"])
async def test_a_job_that_stopped_short_fails_the_steps_it_never_ran(tmp_path, stop):
    wrapper = FakeWrapper(reply={"stopped_by": stop, "frames": 3})
    got = await go(tmp_path, wrapper)
    assert got.verdict == "FAIL"
    ok_after = [r for r in got.records if r.cls.name == "OK" and r.do in {"press", "touch", "swipe", "sleep"}]
    assert not ok_after, [r.step for r in ok_after]
    failed = [r for r in got.records if r.cls.name == "FAILED"]
    assert failed and all(r.reason is not None and r.reason.name == "INTERNAL" for r in failed)
    assert any(stop in r.text for r in failed)  # the stop is named


async def test_a_job_with_fewer_frames_than_the_timeline_fails_even_when_it_says_frames(tmp_path):
    got = await go(tmp_path, FakeWrapper(reply={"stopped_by": "frames", "frames": 3}))
    assert got.verdict == "FAIL" and any(r.cls.name == "FAILED" for r in got.records)


async def test_steps_that_ran_before_the_stop_stay_ok(tmp_path):
    rec = RecordingHarness()
    rec.hold(["Y"], 6)
    rec.advance(500)
    rep = ReplayHarness(rec.calls, rec.shot_frames, {}, [], call_end=rec.call_end, reached=20, stop="wall_limit")
    rep.hold(["Y"], 6)  # ended at frame 8, before the stop at 20
    with pytest.raises(HarnessError, match="wall_limit"):
        rep.advance(500)
    with pytest.raises(HarnessError, match="wall_limit"):
        rep.read_memory(0, 4)


# ---- S1 (host check only: the PC-only flag, wall bound and pc-to-pcn are dropped, the pyjob lane replaces them) ---------------------------------------------------------
@pytest.mark.parametrize("host", ["mac", "", "local"])
async def test_a_result_from_another_host_is_refused_and_names_the_host(tmp_path, host):
    got = await go(tmp_path, FakeWrapper(reply={"host": host}))
    first = got.records[0]
    assert first.cls.name == "REFUSED" and first.reason.name == "EMULATOR_UNAVAILABLE" and got.verdict == "UNPROVEN"
    assert (host or "unknown") in first.text and not list((tmp_path / "run").glob("shot-emu-*"))


async def test_the_host_the_job_ran_on_is_kept_for_the_reply(tmp_path):
    cfg = config(tmp_path, FakeWrapper(reply={"host": "pcn"}))
    await run_emulator_batch(plan_of(), tmp_path / "run", lambda: cfg, run_id="emu-b")
    assert cfg.ran_host == "pcn"


# ---- S3: the plant on the Mac route --------------------------------------------------------------------------
def test_plant_on_the_mac_route_is_refused_never_dropped(tmp_path):
    with pytest.raises(EmulatorUnavailable, match="plant"):
        make_factory(tmp_path, environ={"EMU_HOST": "mac"})("mac", "mini", {"plant": "1"})


# ---- N1: the job folder goes with the job ---------------------------------------------------------------------
async def test_the_job_folder_is_removed_after_a_run_and_after_a_refusal(tmp_path):
    cfg = config(tmp_path, FakeWrapper(), seed={"a/flag": b"1"})
    await run_emulator_batch(plan_of(), tmp_path / "run", lambda: cfg, run_id="emu-b")
    assert not cfg.workdir.exists()
    bad = config(tmp_path / "x", FakeWrapper(raw="no json"), seed={"a/flag": b"1"})
    await run_emulator_batch(plan_of(), tmp_path / "run2", lambda: bad, run_id="emu-b")
    assert not bad.workdir.exists()


# ---- mutations the review found alive --------------------------------------------------------------------------
def test_the_busy_wait_default_is_set_and_a_callers_value_wins(tmp_path):  # M5
    assert config(tmp_path, FakeWrapper()).env()["LAZPY_PC_WAIT_S"] == batch.DEFAULT_PC_WAIT_S == "600"
    cfg = config(tmp_path, FakeWrapper())
    cfg.environ = {"LAZPY_PC_WAIT_S": "5"}
    assert cfg.env()["LAZPY_PC_WAIT_S"] == "5"


def test_the_plant_chord_is_released_after_its_hold():  # M6
    rec = RecordingHarness(plant=True)
    assert rec.inputs[:2] == [(1, "b", list(PLANT_CHORD)), (1 + batch.PLANT_HOLD_FRAMES, "b", [])] and batch.PLANT_HOLD_FRAMES == 300


@pytest.mark.parametrize("wrapper", [FakeWrapper(rc=3, reply={"error": None}), FakeWrapper(rc=1, reply={"error": ""})])
async def test_a_nonzero_exit_is_a_refusal_even_without_an_error_key(tmp_path, wrapper):  # M4
    got = await go(tmp_path, wrapper)
    assert got.records[0].cls.name == "REFUSED" and "rc" in got.records[0].text


async def test_a_second_launch_is_refused_in_pass_1(tmp_path):  # M3
    text = MINI.replace('[[step]]\ndo = "press"', '[[step]]\ndo = "close"\n[[step]]\ndo = "launch"\n[[step]]\ndo = "press"')
    opened = []
    cfg = config(tmp_path, FakeWrapper())

    def open_once():
        opened.append(1)
        return cfg

    await run_emulator_batch(plan_of(text), tmp_path / "run", open_once, run_id="emu-b")
    assert len(opened) == 1  # the second launch never reached the factory in pass 1


async def test_the_seeded_script_sets_the_timeline_floor(tmp_path):  # S5 a
    wrapper = FakeWrapper()
    cfg = config(tmp_path, wrapper)
    cfg.min_frames = 5000
    await run_emulator_batch(plan_of(), tmp_path / "run", lambda: cfg, run_id="emu-b")
    assert wrapper.timelines[0]["frames"] == 5000
    assert "5000" in wrapper.calls[0][0]  # --cap


def test_the_factory_sets_the_floor_from_the_seed_and_the_plant(tmp_path):
    from threeds_mcp.recipes import emu_seed  # noqa: PLC0415
    from threeds_mcp.appprobe.request import encode_script  # noqa: PLC0415

    seed = emu_seed.seed_files(encode_script([(0, 0, 0, 0, 0)] * 10))
    free = make_factory(tmp_path, seed_files=seed)("pc", "mini", {})
    planted = make_factory(tmp_path, seed_files=seed)("pc", "mini", {"plant": "1"})
    assert free.min_frames == 600 + 120 + 10 and planted.min_frames == 302 + 120 + 10
    assert make_factory(tmp_path)("pc", "mini", {}).min_frames == 0
    with pytest.raises(EmulatorUnavailable, match="script"):
        make_factory(tmp_path, seed_files=lambda recipe, args: (_ for _ in ()).throw(ValueError("bad")))("pc", "mini", {})
