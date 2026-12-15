"""EMU-STATES Part B2: recipes start from saved states. Fakes only: a fake ``lazpy-py --pyjob`` wrapper, a fake libazahar; no emulator, no PC.

Basis: ``docs/rosalina-mcp/EMU-STATES-PLAN.md`` sections 2, 4 and 5. Every test here fails on the code before B2 (the new keyword
arguments, ``StateRefused``, the lead-in, ``emu_start`` and the result fields do not exist there).
"""

from __future__ import annotations

import enum
import json
import sys
from collections import namedtuple
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.recipe_rf_support import MINI
from tests.test_emu_batch import FakeWrapper, plan_of
from tests.test_emu_states import GOOD, SHA, make_folder
from tests.test_emu_vs_hw import hardware_folder
from tests.test_emu_vs_hw import plan_of as tool_plan
from tests.test_recipe_schema import parse
from threeds_mcp.recipes import backend_emu_batch as batch
from threeds_mcp.recipes import emu_bind, emu_seed, emu_states
from threeds_mcp.recipes.backend_emu import EmulatorUnavailable, LazpyHarness
from threeds_mcp.recipes.backend_emu_batch import (
    PLANT_HOLD_FRAMES,
    BatchHarness,
    RecordingHarness,
    StateRefused,
    batch_factory,
    parse_job,
    run_emulator_batch,
)
from threeds_mcp.recipes.emu_tool import Seams, build_emu_tools
from threeds_mcp.run.results import ResultsContext, read_results, write_results
from threeds_mcp.server.results import Reason, ResultClass, ok

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parents[1]
START = "testapp/booted"
WALK_ROWS = GOOD.replace('inputs = []', 'inputs = [[10, "b", ["A"]], [12, "b", []]]', 1)  # booted: a press at frame 10
LEAD_INPUTS = [[10, "b", ["A"]], [12, "b", []]]


@dataclass
class Build:
    sha: str = SHA


class StateWrapper(FakeWrapper):
    """The fake wrapper with the spec rules relaxed for a state job (``st/`` and ``seed/`` inputs). ``refuse`` makes a job that has
    ``--state`` answer like ``emu_batch_boot.py`` does for a refused state (exit 4, ``state_refused``)."""

    def __init__(self, *, refuse: str | None = None, error_rc3: str | None = None, **kw) -> None:
        super().__init__(**kw)
        self.refuse, self.error_rc3 = refuse, error_rc3

    def check_spec(self, argv, spec) -> None:
        names = set(spec["cas"]) - {"emu_batch_boot.py", "app.3dsx", "timeline.json"}
        assert all(n.startswith(("wd/sys/Azahar/sdmc/", "st/", "seed/")) for n in names), names
        assert spec["owner"] == "3dsmcp" and all(a.startswith("{I}") or not a.startswith("/") for a in spec["argv"])

    def __call__(self, argv, env, timeout):
        spec = json.loads(Path(argv[2]).read_text())
        if "--state" in spec["argv"] and self.refuse is not None:
            self.reply = {"state_refused": self.refuse, "stopped_by": "state_refused"}
            self.res = {"rc": 4}
        elif "--state" in spec["argv"] and self.error_rc3 is not None:
            self.reply = {"error": self.error_rc3, "stopped_by": "error"}
            self.res = {"rc": 3}
        else:
            self.reply, self.res = {}, None
        return super().__call__(argv, env, timeout)


def states_root(tmp_path: Path, *, seeded: bool = False) -> Path:
    root = tmp_path / "states"
    root.mkdir(parents=True, exist_ok=True)
    make_folder(root, "booted-seeded" if seeded else "booted", SHA, seed_flag=seeded, at_save=460, rows_text=WALK_ROWS)
    return root


def make_factory(tmp_path: Path, wrapper, *, root: Path | None, start: str | None = START, rows_text: str = WALK_ROWS, seed=None, **kw):
    app = tmp_path / "app.3dsx"
    app.write_bytes(b"x")
    script = tmp_path / "lazpy-py"
    script.write_text("#!/bin/sh\n")
    return batch_factory(app=lambda recipe: app, workdir=lambda: tmp_path / "jobs", wrapper=script, environ={}, run_wrapper=wrapper,
                         seed_files=seed or {}, start=lambda recipe, args: start, pinned=lambda: Build(), states=lambda: root,
                         rows=emu_states.parse_states(rows_text), **kw)


def retry_of(factory, text: str = ""):
    return lambda why: factory("pc", "mini", {"emu_start": "walk"})  # the tool's own retry: a fresh harness, asked to walk


# ---- the lead-in -----------------------------------------------------------------------------------------------
def test_the_recording_harness_starts_after_the_lead_and_the_plant_follows_it():
    rec = RecordingHarness(plant=True, lead_frames=460, lead_inputs=((10, "b", ("A",)), (12, "b", ())))
    assert rec.inputs[:2] == [(10, "b", ["A"]), (12, "b", [])]  # the state's own inputs at their frames
    assert rec.inputs[2] == (461, "b", ["ZL", "ZR", "SELECT"])  # the plant's hold starts after the lead
    assert rec.frame == 460 + PLANT_HOLD_FRAMES + 2 and rec.initial == rec.frame


def test_a_recording_without_a_lead_is_todays():
    rec = RecordingHarness()
    rec.hold(["Y"], 6)
    assert rec.inputs == [(1, "b", ["Y"]), (7, "b", [])] and rec.frame == 8


def test_lazpy_harness_runs_the_lead_before_anything(tmp_path, monkeypatch):
    runs: list[tuple[int, list]] = []

    class Pad(enum.IntFlag):
        A = 1
        B = 2

    class Emu:
        def __init__(self, *a, **kw): pass
        def run(self, frames, **kw): runs.append((frames, list(kw.get("inputs", []))))
        def close(self): pass

    lib = SimpleNamespace(LibAzaharError=Exception, Emulator=Emu, Buttons=Pad, Touch=namedtuple("Touch", "x y"))
    lib.Touch.up = None
    monkeypatch.setitem(sys.modules, "libazahar", lib)
    h = LazpyHarness(tmp_path / "a.3dsx", tmp_path, lead_frames=460, lead_inputs=((10, "b", ("A",)), (12, "b", ())))
    assert runs == [(460, [(10, Pad.A), (12, Pad(0))])]
    assert h.position() == 460


def test_the_floor_adds_the_lead_to_the_script_run(tmp_path):
    seed = emu_seed.seed_files(__import__("threeds_mcp.appprobe.request", fromlist=["x"]).encode_script([(0, 0, 0, 0, 0)] * 10))
    root = states_root(tmp_path, seeded=True)
    h = make_factory(tmp_path, StateWrapper(), root=root, start="testapp/booted-seeded", seed=seed)("pc", "mini", {"emu_start": "walk"})
    assert h.lead_frames == 460 and h.min_frames == 460 + 600 + 120 + 10  # B1: the floor is lead + the script's own run
    assert emu_seed.SEED_FLAG_PATH in h.seed


def test_a_walk_puts_the_seed_flag_in_when_the_state_has_it(tmp_path):
    # the recipe has no script step, the state is seeded: rule 3 walks, and the walk lays the flag the state's recipe has
    h = make_factory(tmp_path, StateWrapper(), root=states_root(tmp_path, seeded=True), start="testapp/booted-seeded")("pc", "mini", {})
    assert h.state is None and emu_seed.SEED_FLAG_PATH in h.seed and "seed_flag" in h.start_info["why"]
    plain = make_factory(tmp_path, StateWrapper(), root=states_root(tmp_path))("pc", "mini", {"emu_start": "walk"})
    assert emu_seed.SEED_FLAG_PATH not in plain.seed  # a state without the flag lays none


def test_the_lead_ignores_a_state_made_from_an_older_row(tmp_path):  # EMU-STATES review S-1
    root = states_root(tmp_path)  # made at frame 460 from WALK_ROWS' booted row
    row = emu_states.parse_states(WALK_ROWS)[0]
    assert batch.lead_of(row, root, SHA)[0] == 460
    newer = emu_states.parse_states(WALK_ROWS.replace("frames = 450", "frames = 455", 1))[0]
    assert batch.lead_of(newer, root, SHA)[0] == 455  # the old row's frame_at_save (460) does not fit the edited row


def test_with_no_row_json_the_lead_is_the_rows_frames(tmp_path):
    h = make_factory(tmp_path, StateWrapper(), root=None)("pc", "mini", {})
    assert h.state is None and h.lead_frames == 450 and h.start_info == {"from": "walk", "why": h.start_info["why"], "lead_frames": 450}
    assert "no states folder" in h.start_info["why"] and list(h.lead_inputs[0][:2]) == [10, "b"]


# ---- pick wired into the factory ---------------------------------------------------------------------------------
async def test_a_state_job_has_the_state_the_seed_and_the_folders(tmp_path):
    wrapper = StateWrapper()
    cfg = make_factory(tmp_path, wrapper, root=states_root(tmp_path), seed={"x/y": b"1"})("pc", "mini", {})
    assert isinstance(cfg, BatchHarness) and cfg.state is not None and cfg.lead_frames == 0
    assert cfg.state.folder is not None and cfg.workdir not in cfg.state.folder.parents  # the copy is outside the job folder
    await run_emulator_batch(plan_of(), tmp_path / "run", lambda: cfg, run_id="emu-b")
    spec = wrapper.specs[0]
    argv = spec["argv"]
    assert argv[argv.index("--state") + 1] == "{I}/st/state" and argv[argv.index("--sd-seed") + 1] == "{I}/seed"
    assert {"st/state", "st/state.meta", "st/state.sd/a.txt", "seed/x/y"} <= set(spec["cas"])
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--mkdir"] == ["3ds-mcp", "3ds-mcp/testapp"]
    assert not any(n.startswith("wd/sys/Azahar/sdmc") for n in spec["cas"])  # F4: nothing under the SD folder a state boot would clear
    assert not cfg.workdir.exists() and not cfg.state.folder.exists()  # the job's folder and the state copy go with the job


async def test_without_emu_start_the_spec_and_timeline_are_todays(tmp_path):
    plain, named = StateWrapper(), StateWrapper()
    a = batch_factory(app=lambda r: tmp_path / "a.3dsx", workdir=lambda: tmp_path / "ja", wrapper=tmp_path / "w", environ={}, run_wrapper=plain,
                      seed_files={"x/y": b"1"})
    (tmp_path / "a.3dsx").write_bytes(b"x")
    (tmp_path / "w").write_text("#")
    cfg_a = a("pc", "mini", {})
    cfg_b = make_factory(tmp_path, named, root=states_root(tmp_path), start=None, seed={"x/y": b"1"})("pc", "mini", {})
    assert cfg_b.state is None and cfg_b.start_info is None and cfg_b.lead_frames == 0 and cfg_b.lead_inputs == ()
    for cfg in (cfg_a, cfg_b):
        await run_emulator_batch(plan_of(), tmp_path / "run", lambda cfg=cfg: cfg, run_id="emu-b")
    sa, sb = plain.specs[0], named.specs[0]
    assert sa["argv"] == sb["argv"] and sorted(sa["cas"]) == sorted(sb["cas"]) and "--state" not in sa["argv"]
    assert plain.timelines[0] == named.timelines[0]


async def test_emu_start_walk_records_the_lead_in_first(tmp_path):
    wrapper = StateWrapper()
    cfg = make_factory(tmp_path, wrapper, root=states_root(tmp_path))("pc", "mini", {"emu_start": "walk"})
    assert cfg.state is None and cfg.lead_frames == 460 and cfg.start_info == {"from": "walk", "why": "walk asked for", "lead_frames": 460}
    await run_emulator_batch(plan_of(), tmp_path / "run", lambda: cfg, run_id="emu-b")
    doc = wrapper.timelines[0]
    assert doc["inputs"][:2] == LEAD_INPUTS and doc["frames"] > 460 and "--state" not in wrapper.specs[0]["argv"]
    assert min(doc["shots"]) > 460  # every shot of the plan comes after the state's own moment


def test_the_mac_walks_with_the_lead_and_the_flag(tmp_path, monkeypatch):
    seen = {}

    class Stub:
        def __init__(self, app, workdir, **kw):
            seen.update(kw)
            self.start_info = kw.get("start_info")

    monkeypatch.setattr(batch, "LazpyHarness", Stub)
    h = make_factory(tmp_path, StateWrapper(), root=states_root(tmp_path, seeded=True), start="testapp/booted-seeded")("mac", "mini", {})
    assert isinstance(h, Stub) and seen["lead_frames"] == 460 and (seen["sd_seed"] / emu_seed.SEED_FLAG_PATH).is_file()
    assert "do not load on the Mac" in seen["start_info"]["why"]


def test_a_bogus_emu_start_is_refused_bad_argument(tmp_path):
    with pytest.raises(EmulatorUnavailable, match="emu_start") as err:
        make_factory(tmp_path, StateWrapper(), root=states_root(tmp_path))("pc", "mini", {"emu_start": "bogus"})
    assert err.value.reason is Reason.BAD_ARGUMENT


def test_emu_start_is_an_emulator_only_argument():
    assert "emu_start" in emu_bind.HARNESS_ONLY_ARGS


# ---- exit 4 and the walk after it ----------------------------------------------------------------------------------
def test_parse_job_keys_the_refusal_on_exit_4_and_never_on_text():
    out = json.dumps({"stopped_by": "state_refused", "state_refused": "state is for another app"})
    with pytest.raises(StateRefused, match="another app") as err:
        parse_job(out, 4, (), "pcn:1")
    assert isinstance(err.value, EmulatorUnavailable)
    for rc, text in ((3, out), (4, json.dumps({"error": "HostError: x"})), (4, "{}")):
        with pytest.raises(EmulatorUnavailable) as other:
            parse_job(text, rc, (), "pcn:1")
        assert not isinstance(other.value, StateRefused), (rc, text)


async def test_exit_4_gives_exactly_one_walk_with_the_lead_and_state_failed(tmp_path):
    wrapper = StateWrapper(refuse="state is for another app")
    factory = make_factory(tmp_path, wrapper, root=states_root(tmp_path))
    cfg = factory("pc", "mini", {})
    run = await run_emulator_batch(plan_of(), tmp_path / "run", lambda: cfg, run_id="emu-b", time_left=lambda: 1e6, retry=retry_of(factory))
    assert len(wrapper.calls) == 2
    first, second = wrapper.specs
    assert "--state" in first["argv"] and "--state" not in second["argv"] and not any(n.startswith("st/") for n in second["cas"])
    assert wrapper.timelines[1]["inputs"][:2] == LEAD_INPUTS  # the walk starts with the state's own recipe
    assert run.start["from"] == "walk" and run.start["lead_frames"] == 460 and "another app" in run.start["state_failed"]
    assert run.records[0].cls.name == "OK" and run.verdict in ("PASS", "UNPROVEN")
    assert run.start["why"] == f"state refused: {run.start['state_failed']}"  # EMU-STATES review N-3
    doc = read_results(tmp_path / "run")
    assert doc["emulator_start"]["state_failed"] == run.start["state_failed"]


async def test_exit_4_with_too_little_time_is_refused_and_no_second_job(tmp_path):
    wrapper = StateWrapper(refuse="core version")
    factory = make_factory(tmp_path, wrapper, root=states_root(tmp_path))
    cfg = factory("pc", "mini", {})
    need = cfg.deadline_s + batch.STAGE_SLACK_S
    run = await run_emulator_batch(plan_of(), tmp_path / "run", lambda: cfg, run_id="emu-b", time_left=lambda: need - 1, retry=retry_of(factory))
    assert len(wrapper.calls) == 1  # S2: no job that could run past the tool's deadline
    first = run.records[0]
    assert first.cls.name == "REFUSED" and first.reason is not None and first.reason.name == "EMULATOR_UNAVAILABLE"
    assert "core version" in first.text and "no time left for a walk" in first.text and run.verdict == "UNPROVEN"
    assert run.start["from"] == "state" and "no time left for a walk" in run.start["state_failed"]  # S11: the reply still says the start
    # the same state failure with exactly enough time walks
    wrapper2 = StateWrapper(refuse="core version")
    factory2 = make_factory(tmp_path / "b", wrapper2, root=states_root(tmp_path / "b"))
    cfg2 = factory2("pc", "mini", {})
    await run_emulator_batch(plan_of(), tmp_path / "run2", lambda: cfg2, run_id="emu-b", time_left=lambda: need, retry=retry_of(factory2))
    assert len(wrapper2.calls) == 2


@pytest.mark.parametrize("text", ["HostError: boom", "StateError: state core version refused", "HostError: state is for another app"])
async def test_exit_3_gives_no_second_job_whatever_its_text_says(tmp_path, text):  # S1
    wrapper = StateWrapper(error_rc3=text)
    factory = make_factory(tmp_path, wrapper, root=states_root(tmp_path))
    cfg = factory("pc", "mini", {})
    run = await run_emulator_batch(plan_of(), tmp_path / "run", lambda: cfg, run_id="emu-b", time_left=lambda: 1e6, retry=retry_of(factory))
    assert len(wrapper.calls) == 1 and run.records[0].cls.name == "REFUSED"
    assert run.start["from"] == "state" and text.split(": ", 1)[-1][:10] in run.start["state_failed"]  # S11 on the exit-3 path too


async def test_a_walk_without_a_state_never_retries(tmp_path):
    wrapper = StateWrapper(refuse="x")
    factory = make_factory(tmp_path, wrapper, root=None)
    cfg = factory("pc", "mini", {})
    run = await run_emulator_batch(plan_of(), tmp_path / "run", lambda: cfg, run_id="emu-b", time_left=lambda: 1e6, retry=retry_of(factory))
    assert len(wrapper.calls) == 1 and run.records[0].cls.name == "OK" and run.start["from"] == "walk"  # no --state, so no refusal to meet


async def test_the_fakes_model_frame_total_apart_from_frames(tmp_path):
    wrapper = StateWrapper(reply={"frame_total": 9999})
    cfg = make_factory(tmp_path, wrapper, root=states_root(tmp_path))("pc", "mini", {})
    run = await run_emulator_batch(plan_of(), tmp_path / "run", lambda: cfg, run_id="emu-b")
    assert run.records[0].cls.name == "OK" and run.records[-1].cls.name == "OK"  # `whole` reads ``frames``, never ``frame_total``


# ---- the result carries the start ----------------------------------------------------------------------------------
def tool_for(tmp_path: Path, wrapper, root, start: str | None = START):
    runs = tmp_path / "runs"
    runs.mkdir(exist_ok=True)
    factory = make_factory(tmp_path, wrapper, root=root, start=start)

    async def hardware(session, recipe, inputs):
        return ok("ran on the console", run=hardware_folder(runs, "hw-1", 10))

    spec, = build_emu_tools(runs_root=lambda: runs, seams=Seams(lambda recipe, inputs: tool_plan(), hardware), harness_factory=factory,
                            directory=lambda: tmp_path / "state", also_busy=None, environ={"EMU_HOST": "auto"})
    return spec.fn, runs


async def test_the_reply_results_and_launch_text_name_a_state_start(tmp_path):
    fn, runs = tool_for(tmp_path, StateWrapper(), states_root(tmp_path))
    res = await fn(None, "mini")
    assert res.cls is ResultClass.OK, res.text
    assert "emulator started from state testapp/booted (made 2026-12-09 10:00), its boot not run" in res.text
    start = res.data["emulator_start"]
    assert start["from"] == "state" and start["name"] == "testapp/booted" and start["app_sha12"] == SHA[:12]
    assert start["frame_at_save"] == 460 and start["made"] == "2026-12-09 10:00" and len(start["state_sha12"]) == 12
    doc = read_results(runs / res.data["emulator_run"])
    assert doc["emulator_start"] == start and doc["route"] == "emulator"
    assert "emulator_start" not in read_results(runs / "hw-1")  # the console run's file never carries it


async def test_the_launch_step_says_the_boot_was_not_run(tmp_path):
    cfg = make_factory(tmp_path, StateWrapper(), root=states_root(tmp_path))("pc", "mini", {})
    run = await run_emulator_batch(plan_of(), tmp_path / "run", lambda: cfg, run_id="emu-b")
    assert run.records[0].do == "launch" and "loaded state testapp/booted on the emulator (its boot was not run)" in run.records[0].text


async def test_the_reply_names_a_walk_and_why(tmp_path):
    fn, runs = tool_for(tmp_path, StateWrapper(), states_root(tmp_path))
    res = await fn(None, "mini", emu_only={"emu_start": "walk"})
    assert res.cls is ResultClass.OK, res.text
    assert "emulator walked from boot (walk asked for)" in res.text
    assert res.data["emulator_start"] == {"from": "walk", "why": "walk asked for", "lead_frames": 460}


async def test_the_tool_walks_once_after_exit_4_and_says_so(tmp_path):
    wrapper = StateWrapper(refuse="core version")
    fn, _runs = tool_for(tmp_path, wrapper, states_root(tmp_path))
    res = await fn(None, "mini")
    assert res.cls is ResultClass.OK and len(wrapper.calls) == 2, res.text
    assert res.data["emulator_start"]["from"] == "walk" and "core version" in res.data["emulator_start"]["state_failed"]
    assert "emulator walked from boot" in res.text and "core version" in res.text


async def test_the_tool_reads_the_time_left_from_its_session(tmp_path):  # EMU-STATES review N-1
    wrapper = StateWrapper(refuse="core version")
    fn, _runs = tool_for(tmp_path, wrapper, states_root(tmp_path))
    res = await fn(SimpleNamespace(time_left_s=lambda: 1.0), "mini")
    assert len(wrapper.calls) == 1, "a session with no time left must not get a walk"  # a renamed attribute would give no bound and a second job
    assert res.cls is ResultClass.OK and "no time left for a walk" in res.text and "core version" in res.text
    assert res.data["emulator_start"]["from"] == "state" and "core version" in res.data["emulator_start"]["state_failed"]
    wrapper2 = StateWrapper(refuse="core version")
    (tmp_path / "b").mkdir()
    fn2, _ = tool_for(tmp_path / "b", wrapper2, states_root(tmp_path / "b"))
    await fn2(SimpleNamespace(time_left_s=lambda: 1e6), "mini")
    assert len(wrapper2.calls) == 2


async def test_a_recipe_without_emu_start_has_no_start_in_reply_or_results(tmp_path):
    fn, runs = tool_for(tmp_path, StateWrapper(), states_root(tmp_path), start=None)
    res = await fn(None, "mini")
    assert res.cls is ResultClass.OK and "emulator_start" not in res.data and "emulator started" not in res.text and "walked" not in res.text
    assert "emulator_start" not in read_results(runs / res.data["emulator_run"])


async def test_a_bogus_emu_start_through_the_tool_is_refused_bad_argument(tmp_path):
    fn, _runs = tool_for(tmp_path, StateWrapper(), states_root(tmp_path))
    res = await fn(None, "mini", emu_only={"emu_start": "bogus"})
    assert res.cls is ResultClass.REFUSED and res.reason is Reason.BAD_ARGUMENT


def test_emulator_start_is_written_for_the_emulator_route_only(tmp_path):
    info = {"from": "walk", "why": "x", "lead_frames": 1}
    write_results(tmp_path, ResultsContext(route="emulator", emulator_start=info))
    assert json.loads((tmp_path / "results.json").read_text())["emulator_start"] == info
    other = tmp_path / "c"
    other.mkdir()
    write_results(other, ResultsContext(route="console", emulator_start=info))
    assert "emulator_start" not in json.loads((other / "results.json").read_text())


def test_the_tool_doc_says_what_a_state_start_proves_and_does_not():
    from threeds_mcp.recipes.emu_tool import build_emu_tools as build  # noqa: PLC0415

    spec, = build(runs_root=lambda: Path("."), also_busy=None)
    assert "emu_start" in spec.description and "boot" in spec.description and "not proof" in spec.description


# ---- the recipe header and the four recipe files --------------------------------------------------------------------
def test_emu_start_parses_in_the_header_and_the_console_plan_is_unchanged():
    named = MINI.replace("revision = 1", 'revision = 1\nemu_start = "testapp/booted"', 1)
    recipe = parse(named)
    assert recipe.emu_start == "testapp/booted" and parse(MINI).emu_start is None
    assert recipe.sha256 != parse(MINI).sha256  # like any header key it changes the recipe digest
    a, b = tool_plan(MINI), tool_plan(named)
    assert [(s.step.do, s.calls) for s in a.steps] == [(s.step.do, s.calls) for s in b.steps]


@pytest.mark.parametrize("bad", ['"bogus"', '"a/b/c"', '"Test/x"', "3", '""', '"testapp/"'])
def test_a_bad_emu_start_header_is_refused(bad):
    with pytest.raises(Exception, match="emu_start"):
        parse(MINI.replace("revision = 1", f"revision = 1\nemu_start = {bad}", 1))


@pytest.mark.parametrize("name", ["look", "fail", "smoke", "perf"])
def test_the_four_script_free_recipes_start_from_booted(name):
    text = (ROOT / "recipes" / "testapp" / "recipes" / f"{name}.toml").read_text()
    assert parse(text, name).emu_start == START
    rows = emu_states.load_states(emu_states.default_states_path())
    assert any((r.set, r.name) == ("testapp", "booted") and not r.seed_flag for r in rows)


@pytest.mark.parametrize("name", ["catch", "human", "probe", "soak"])
def test_the_other_recipes_name_no_start(name):
    assert "emu_start" not in (ROOT / "recipes" / "testapp" / "recipes" / f"{name}.toml").read_text()
