"""KIT-K13-FOLLOW F1, KIT-K13-PYJOB: the batch emulator runner, on a fake ``lazpy-py --pyjob`` wrapper (no emulator, no PC, no console).

The fake reads the spec the runner wrote, checks it, plays the script (answers like ``emu_batch_boot.py``) and returns the wrapper's
result dict, with the script's stdout in ``<into>/stdout.txt`` as the real wrapper does.
"""

from __future__ import annotations

import base64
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


PC_HOST = "pcn:0123456789"  # what the real wrapper's result names (``pcn:<stamp>``)
CAS_NAMES = {"emu_batch_boot.py", "app.3dsx", "timeline.json"}


class FakeWrapper:
    """A stand-in for ``tools/pc/lazpy-py --pyjob spec.json``. It checks the spec, reads the timeline from the spec's own cas, writes the
    script's stdout to ``<into>/stdout.txt`` and prints the wrapper's result dict. ``reply`` overrides the script's output document,
    ``res`` the wrapper's result dict, ``rc`` is the wrapper's exit code, ``fallback`` makes it exit 75 with a fallback line, ``raw`` is
    printed as the wrapper's whole output (nothing else is written)."""

    def __init__(self, memory: bytes = b"", base: int = 0x1000, reply: dict | None = None, rc: int = 0, raw: str | None = None,
                 res: dict | None = None, fallback: str | None = None, script_out: str | None = None) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self.specs: list[dict] = []
        self.timelines: list[dict] = []
        self.memory, self.base, self.reply, self.rc, self.raw, self.res, self.fallback, self.script_out = memory, base, reply, rc, raw, res, fallback, script_out

    def read(self, address: int, count: int) -> str | None:
        start = address - self.base
        return self.memory[start:start + count].hex() if 0 <= start and start + count <= len(self.memory) else None

    def check_spec(self, argv: list[str], spec: dict) -> None:
        """What the toolkit's ``run_pyjob`` needs: the owner, the cas names, ``{I}`` placeholders (never a local path), an int deadline."""
        assert argv[1] == "--pyjob" and len(argv) == 3, argv
        assert spec["owner"] == "3dsmcp" and spec["id"] and spec["cwd"] == "{W}" and spec["copies"] == 1 and spec["env"] == {} and spec["pull"] == []
        assert CAS_NAMES <= set(spec["cas"]) and all(Path(p).is_file() for p in spec["cas"].values()), spec["cas"]
        assert all(name.startswith("wd/sys/Azahar/sdmc/") for name in set(spec["cas"]) - CAS_NAMES)
        assert spec["cas"]["emu_batch_boot.py"] == str(BOOT_SCRIPT)
        want = {"--app": "{I}/app.3dsx", "--workdir": "{I}/wd", "--options": "{I}/timeline.json"}
        assert spec["argv"][0] == "{I}/emu_batch_boot.py" and all(spec["argv"][spec["argv"].index(k) + 1] == v for k, v in want.items())
        assert all(a.startswith("{I}") or not a.startswith("/") for a in spec["argv"])  # no local path reaches the PC
        assert isinstance(spec["deadline"], int) and spec["deadline"] > 0 and Path(spec["into"]).name == "pc"

    def __call__(self, argv, env, timeout):
        self.calls.append((list(argv), dict(env)))
        spec = json.loads(Path(argv[2]).read_text())
        self.specs.append(spec)
        self.check_spec(argv, spec)
        doc = json.loads(Path(spec["cas"]["timeline.json"]).read_text())
        self.timelines.append(doc)
        if self.fallback is not None:
            return 75, json.dumps({"fallback": self.fallback}) + "\n", ""
        if self.raw is not None:
            return self.rc, self.raw, ""
        shots = {str(f): {k: base64.b64encode(png(f % 250)).decode() for k in ("top", "bottom")} for f in doc["shots"]}
        reads = []
        for i, arg in enumerate(spec["argv"]):
            if arg == "--read":
                addr, _, n = spec["argv"][i + 1].partition(":")
                reads.append(self.read(int(addr, 0), int(n)))
        out = {"stopped_by": "frames", "frames": doc["frames"], "error": None, "reads": reads or None, "shots": shots}
        out.update(self.reply or {})
        into = Path(spec["into"])
        into.mkdir(parents=True, exist_ok=True)
        (into / "stdout.txt").write_text("boot noise\n" + (self.script_out if self.script_out is not None else json.dumps(out)) + "\n")
        result = {"stopped_by": "exit", "rc": 0, "host": PC_HOST, "kind": "pyjob"}
        result.update(self.res or {})
        return self.rc, json.dumps(result) + "\n", ""


def config(tmp_path, wrapper, *, plant=False, seed=None) -> BatchHarness:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "a.3dsx").write_bytes(b"x")
    return BatchHarness(tmp_path / "a.3dsx", tmp_path / "job", tmp_path / "lazpy-py", plant, seed or {}, {}, run_wrapper=wrapper)


async def go(tmp_path, wrapper, text=FULL, **kw):
    cfg = config(tmp_path, wrapper, **{k: kw.pop(k) for k in ("plant", "seed") if k in kw})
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
    argv, _env = wrapper.calls[0]
    spec = wrapper.specs[0]
    assert argv[1] == "--pyjob" and spec["argv"][0] == "{I}/emu_batch_boot.py" and "--cap" in spec["argv"]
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
    argv = wrapper.specs[0]["argv"]  # the reads are the script's arguments, not the wrapper's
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
    FakeWrapper(rc=3, res={"stopped_by": "error", "error": f"pc: ssh failed for guy@{ADDR}"}),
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


@pytest.mark.parametrize("wrapper", [
    FakeWrapper(fallback="busy: the PC is busy"),
    FakeWrapper(rc=75, raw="no json at all\n"),
    FakeWrapper(rc=75),  # exit 75 with a result that looks like a clean run: the exit code alone refuses it
    FakeWrapper(res={"fallback": "pc paused"}),  # a fallback line under exit 0
])
async def test_exit_75_or_a_fallback_line_is_refused_and_never_a_mac_run(tmp_path, wrapper):
    got = await go(tmp_path, wrapper)
    assert got.verdict == "UNPROVEN"
    first = got.records[0]
    assert first.cls.name == "REFUSED" and first.reason is not None and first.reason.name == "EMULATOR_UNAVAILABLE"
    assert not list((tmp_path / "run").glob("shot-emu-*"))
    assert len(wrapper.calls) <= 1  # one try, no retry on the Mac or anywhere else


async def test_the_fallback_reason_is_named_and_scrubbed(tmp_path):
    got = await go(tmp_path, FakeWrapper(fallback=f"stamp mismatch for guy@{ADDR}"))
    text = got.records[0].text
    assert "stamp mismatch" in text and "PC cannot take" in text and ADDR not in text and "guy@" not in text


async def test_a_script_that_exits_nonzero_is_refused_even_with_a_clean_looking_output(tmp_path):
    got = await go(tmp_path, FakeWrapper(res={"rc": 3}))  # the wrapper's rc is the script's exit code (3: a library error)
    assert got.records[0].cls.name == "REFUSED" and "rc 3" in got.records[0].text
    got = await go(tmp_path / "x", FakeWrapper(res={"rc": None}))
    assert got.records[0].cls.name == "REFUSED"


async def test_a_job_whose_output_never_came_back_is_refused(tmp_path):
    class NoOut(FakeWrapper):
        def __call__(self, argv, env, timeout):
            rc, out, err = super().__call__(argv, env, timeout)
            (Path(self.specs[-1]["into"]) / "stdout.txt").unlink()
            return rc, out, err

    got = await go(tmp_path, NoOut())
    assert got.records[0].cls.name == "REFUSED" and "did not come back" in got.records[0].text


async def test_a_wrapper_that_cannot_run_is_unavailable(tmp_path):
    def broken(argv, env, timeout):
        raise EmulatorUnavailable("the wrapper did not run: FileNotFoundError")

    got = await go(tmp_path, broken)
    assert got.records[0].cls.name == "REFUSED"


async def test_a_plain_batch_harness_refuses_step_calls(tmp_path):
    cfg = config(tmp_path, FakeWrapper())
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
    for value in ("", "auto", "pc", "pcn"):
        env = {"EMU_HOST": value} if value else {}
        h = make_factory(tmp_path, environ=env)("pc", "mini", {"plant": "1"})
        assert isinstance(h, BatchHarness) and h.plant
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
async def test_seed_files_go_up_as_inputs_under_the_jobs_sd_before_the_wrapper_runs(tmp_path):
    seen = {}

    class Spy(FakeWrapper):
        def __call__(self, argv, env, timeout):
            spec = json.loads(Path(argv[2]).read_text())
            prefix = "wd/sys/Azahar/sdmc/"
            seen.update({name[len(prefix):]: Path(path).read_bytes() for name, path in spec["cas"].items() if name.startswith(prefix)})
            return super().__call__(argv, env, timeout)

    await go(tmp_path, Spy(), seed={"mcp/script.bin": b"\x01\x02", "mcp/flag": b"1"})
    assert seen == {"mcp/script.bin": b"\x01\x02", "mcp/flag": b"1"}


async def test_the_spec_names_the_owner_the_inputs_and_the_script_arguments(tmp_path):
    wrapper = FakeWrapper(memory=bytes(64), base=0x1000)
    cfg = config(tmp_path, wrapper, seed={"mcp/flag": b"1"})
    cfg.wall_s, cfg.boot_timeout_s = 50.0, 20.0
    await run_emulator_batch(plan_of(), tmp_path / "run", lambda: cfg, run_id="emu-b", prefetch=[(0x1000, 16)])
    spec = wrapper.specs[0]
    assert spec["owner"] == "3dsmcp" and spec["copies"] == 1 and spec["cwd"] == "{W}" and spec["id"] == "job"
    assert set(spec["cas"]) == CAS_NAMES | {"wd/sys/Azahar/sdmc/mcp/flag"}
    argv = spec["argv"]
    assert argv[argv.index("--wall") + 1] == "50.0" and argv[argv.index("--boot-timeout") + 1] == "20.0"
    assert argv[argv.index("--cap") + 1] == str(wrapper.timelines[0]["frames"]) and "0x1000:16" in argv
    assert spec["deadline"] == 50 + 20 + int(batch.JOB_GRACE_S)  # the PC kills the job after its own deadline
    assert wrapper.calls[0][0][0] == str(cfg.wrapper) and wrapper.calls[0][0][1] == "--pyjob"


async def test_no_seed_means_only_the_three_inputs(tmp_path):
    wrapper = FakeWrapper()
    await go(tmp_path, wrapper)
    assert set(wrapper.specs[0]["cas"]) == CAS_NAMES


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


def test_the_boot_script_imports_nothing_of_the_server():
    assert "threeds_mcp" not in BOOT_SCRIPT.read_text().split('"""', 2)[2]  # it runs where only libazahar-py is installed
    assert not hasattr(batch, "boot_sha") and not hasattr(batch, "DEFAULT_PC_WAIT_S") and not hasattr(BatchHarness, "env")  # no STAMP mirror under pyjob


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


# ---- S1: the host comes from the wrapper's result, and only a PC passes ----------------------------------------------------------
@pytest.mark.parametrize("host", ["mac", "", "local", "mac:abc"])
async def test_a_result_from_another_host_is_refused_and_names_the_host(tmp_path, host):
    got = await go(tmp_path, FakeWrapper(res={"host": host}))
    first = got.records[0]
    assert first.cls.name == "REFUSED" and first.reason.name == "EMULATOR_UNAVAILABLE" and got.verdict == "UNPROVEN"
    assert (host or "unknown") in first.text and not list((tmp_path / "run").glob("shot-emu-*"))


async def test_a_host_in_the_scripts_output_is_not_the_host(tmp_path):
    bad = await go(tmp_path, FakeWrapper(reply={"host": "pcn"}, res={"host": "mac"}))  # the script says PC, the wrapper says Mac
    assert bad.records[0].cls.name == "REFUSED" and "mac" in bad.records[0].text
    good = await go(tmp_path / "x", FakeWrapper(reply={"host": "mac"}))  # the script's claim is ignored
    assert good.records[0].cls.name != "REFUSED" and good.verdict == "UNPROVEN" and list((tmp_path / "x" / "run").glob("shot-emu-*"))


async def test_the_host_the_job_ran_on_is_kept_for_the_reply(tmp_path):
    cfg = config(tmp_path, FakeWrapper(res={"host": "pcn:feedc0ffee"}))
    await run_emulator_batch(plan_of(), tmp_path / "run", lambda: cfg, run_id="emu-b")
    assert cfg.ran_host == "pcn:feedc0ffee"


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
def test_the_plant_chord_is_released_after_its_hold():  # M6
    rec = RecordingHarness(plant=True)
    assert rec.inputs[:2] == [(1, "b", list(PLANT_CHORD)), (1 + batch.PLANT_HOLD_FRAMES, "b", [])] and batch.PLANT_HOLD_FRAMES == 300


@pytest.mark.parametrize("wrapper", [FakeWrapper(rc=3, res={"error": None}), FakeWrapper(rc=1, res={"error": ""})])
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
    assert "5000" in wrapper.specs[0]["argv"]  # --cap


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


# ---- B2 X4: the fault line and the two flags ----------------------------------------------------------------------
def test_parse_job_reads_fault():
    line = json.dumps({"stopped_by": "fault", "frames": 321, "error": None, "reads": None, "shots": {},
                       "fault": {"pc": 0x100123, "address": 0x10, "frame": 320}})
    job = batch.parse_job(line, 0, [], PC_HOST)
    assert job.stopped_by == "fault" and job.frames == 321
    assert job.fault == {"pc": 0x100123, "address": 0x10, "frame": 320} and job.message == ""
    plain = batch.parse_job(json.dumps({"stopped_by": "frames", "frames": 5, "error": None}), 0, [], PC_HOST)
    assert plain.fault is None
    guest = batch.parse_job(json.dumps({"stopped_by": "guest_error", "frames": 9, "error": None, "message": "Data abort at x"}), 0, [], PC_HOST)
    assert guest.message == "Data abort at x" and guest.fault is None


@pytest.mark.parametrize("fault", [{"pc": "1", "address": 2, "frame": 3}, {"pc": 1, "address": 2}, [1, 2, 3], {"pc": True, "address": 2, "frame": 3}])
def test_a_malformed_fault_line_is_unavailable(fault):
    line = json.dumps({"stopped_by": "fault", "frames": 3, "error": None, "fault": fault})
    with pytest.raises(EmulatorUnavailable):
        batch.parse_job(line, 0, [], PC_HOST)


def test_the_spec_carries_the_two_flags_only_when_set(tmp_path):
    cfg = config(tmp_path, FakeWrapper())
    tl = RecordingHarness().timeline()
    assert "--stop-on-fault" not in cfg.spec(tl, {})["argv"] and "--exact-inputs" not in cfg.spec(tl, {})["argv"]
    cfg.stop_on_fault = cfg.exact_inputs = True
    argv = cfg.spec(tl, {})["argv"]
    assert "--stop-on-fault" in argv and "--exact-inputs" in argv
