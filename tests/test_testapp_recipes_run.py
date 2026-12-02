"""K7-4 Part C: each shipped test-app recipe run end to end on a fake console, in process.

The real ``RecipeLoader`` loads the shipped file, the real ``plan`` plans it against the real wired specs and the shipped
``app.toml``, and the real ``Runner`` executes it. Only the console is fake: ``FakeConsole`` answers each planned tool call the way
the test app would (an advancing ``g_frame``, the ``g_build_id`` text, the pulled CSV files, a catch that is live between its
launch and its end). Verdicts and reasons are read from the runner's own outputs (``verdict()``, ``summary.json``, ``results.json``)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.manifests import RECIPES
from tests.recipe_rf_support import shipped_manifest
from tests.recipe_runner_kw import bound
from tests.test_recipe_real_specs import real, shown  # noqa: F401  (``real`` is a fixture)
from tests.test_recipe_runner import FakeExec, FakeParent
from tests.test_testapp_recipes import GROUP, _flags, _loaded
from threeds_mcp.recipes.loader import RecipeLoader
from threeds_mcp.recipes.plan import plan, tool_parameters
from threeds_mcp.recipes.runner import Runner, TaintWatch
from threeds_mcp.recipes.schema import RecipeError
from threeds_mcp.run.results import read_results
from threeds_mcp.run.tags import Tag
from threeds_mcp.server.gate import StepOutcome
from threeds_mcp.server.results import Reason, ResultClass, ok, refused
from tests.recipe_rf_support import sdk_validator
from threeds_mcp.server.groups import Group

pytestmark = pytest.mark.anyio

EDGES = "sdmc:/3ds-mcp/testapp/edges.csv"
HEAD = "frame,input,edge\n"
BUILD = "20261102-abc"
CIA = "/work/build/testapp.cia"
PROCESS = "0MCPTEST"
TEXT_SYMBOLS = {"main", "mcp_break_target"}  # the functions the fake ELF knows; every app.toml symbol is data (a variable)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Parent(FakeParent):
    """The runner's parent session; an ask_human step also reports its class to it (``absorb_class``)."""

    def __init__(self) -> None:
        super().__init__()
        self.absorbed: list[tuple[Any, Any]] = []

    def absorb_class(self, cls: Any, reason: Any, *, acts: Any = None) -> None:
        self.absorbed.append((cls, reason))


class FakeConsole(FakeExec):
    """Answers each planned call by tool name and arguments, the way the test app on a console would. Keeps its own small state:
    whether the app runs, whether a catch is live, and the ``g_frame`` counter that advances on every peek."""

    def __init__(self, folder: Path, *, build: str = BUILD, frame_start: int = 100, edges: tuple[bytes, ...] = (HEAD.encode(),),
                 frames: bytes = b"frame,ms\n1,16\n", frame_step: int = 7) -> None:
        super().__init__()
        self.folder, self.build, self.frame, self.frame_step = folder, build, frame_start, frame_step
        self.edge_bodies, self.frames_body = list(edges), frames
        self.running = False
        self.catch = "none"
        self.saved = 0
        self.peeked: list[str] = []
        self.breaks: set[str] = set()  # the breaks set and not yet cleared (the real tool refuses to clear one never set)

    async def catch_state(self) -> str:
        return self.catch

    def _save(self, body: bytes) -> str:
        self.saved += 1
        path = self.folder / f"saved{self.saved}.bin"
        path.write_bytes(body)
        return str(path)

    def _answer(self, tool: str, args: dict[str, Any]) -> Any:  # noqa: PLR0911 - one branch per tool the recipes call
        if tool == "n3ds_processes":
            return ok("processes", processes=[{"name": PROCESS}] if self.running else [])
        if tool == "n3ds_launch":
            self.running = True
            self.catch = "running" if args.get("catch") else "none"
            return ok("launched", pid=21)
        if tool == "n3ds_kill":
            self.running, self.catch = False, "none"
            self.breaks.clear()
            return ok("killed", killed=True)
        if tool == "n3ds_break":  # the real tool's refusals (breaks.py parse_at / in_text): only a function of the ELF, in the app's own code
            at = str(args["at"])
            if not args.get("on", True):  # the real tool refuses to clear a break that is not set
                if at not in self.breaks:
                    return refused(Reason.BAD_ARGUMENT, f"no break is set at {at}")
                self.breaks.discard(at)
                return ok("breakpoint cleared")
            if at in TEXT_SYMBOLS:
                self.breaks.add(at)
                return ok("breakpoint set", address=0x100000)
            if at.lower().startswith("0x") and 0x100000 <= int(at, 16) < 0x110000:
                return ok("breakpoint set", address=int(at, 16))
            if at.lower().startswith("0x"):
                return refused(Reason.BREAK_OUTSIDE_TEXT, f"{at} is not inside the caught app's own code")
            return refused(Reason.BAD_ARGUMENT, f"{at!r} is not a function of the caught app's ELF; give a function name, name+offset or a 0x address")
        if tool == "n3ds_catch_end":
            self.catch = "none"
            self.breaks.clear()
            return ok("catch ended")
        if tool == "n3ds_peek":
            name = args["names"][0]
            self.peeked.append(name)
            if name == "g_frame":
                self.frame += self.frame_step
                return ok("peek", values={name: {"value": self.frame, "type": "u32"}})
            return ok("peek", values={name: {"value": self.build, "type": "char[64]"}})
        if tool == "n3ds_exists":
            return ok("there", exists=True)
        if tool == "n3ds_get":
            if args["path"] == EDGES:
                body = self.edge_bodies.pop(0) if len(self.edge_bodies) > 1 else self.edge_bodies[0]
            elif args["path"].endswith("frames.csv"):
                body = self.frames_body
            else:
                body = b""
            return ok("read", saved_to=self._save(body))
        if tool == "n3ds_var":
            self.peeked.append(args["name"])
            return ok(f"{args['name']} = {self.frame}", size=4, how="read by interrupt", value=self.frame)
        if tool == "n3ds_catch_log":
            return ok("no stops", lines=3)
        if tool == "n3ds_errf_check":
            return ok("no error screen")
        if tool == "n3ds_probe_status":
            return ok("probe status", build_id=self.build, state="running")
        if tool == "n3ds_probe_counters":
            return ok("probe counters", frames=900, frame_us_last=16600)
        if tool == "n3ds_probe_log":
            return ok("probe log", lines=[])
        return ok("fine")

    async def __call__(self, parent: Any, call: Any, tag: Any) -> StepOutcome:
        self.calls.append((call.tool, dict(call.args), tag))
        fixed = self.results.get(call.tool)
        return StepOutcome(fixed if fixed is not None else self._answer(call.tool, dict(call.args)), f"c{len(self.calls)}", False, False)

    def paths(self, tool: str) -> list[str]:
        return [a.get("path", "") for t, a, _ in self.calls if t == tool]


def _planned(name: str, specs: Any, tmp_path: Path, inputs: dict[str, str], root: Path | None = None):
    if root is None:
        found = _loaded(name, tmp_path, specs)
    else:
        found = RecipeLoader(root, tmp_path / "state", log_read_running=_flags(specs)("log_read_running")).find("testapp", name)
    flags = _flags(specs)
    given = {k: v for k, v in inputs.items() if k in found.recipe.inputs}
    manifest = shipped_manifest() if root is None else shipped_manifest(root)
    return plan(found.recipe, manifest, specs, shown(specs, GROUP.get(name, Group.ALL)), sdk_validator(), flags, given,
                parameters=tool_parameters), found


def _runner(name: str, specs: Any, tmp_path: Path, ex: FakeConsole, *, build_input: str | None = None, ask: Any = None,
            root: Path | None = None, **kw: Any) -> Runner:
    got, found = _planned(name, specs, tmp_path, {"cia": CIA, "build_id": build_input or BUILD}, root)
    extra = {"ask": ask} if ask is not None else {}
    return Runner(got, run_id="r1", executor=ex, taint=TaintWatch(generation=lambda: 0, faults=lambda: 0), folder=tmp_path, process_name=PROCESS,
                  meta={"recipe": name, "revision": 1, "recipe_sha256": found.recipe.sha256}, build_input=build_input,
                  **bound(got, **{"catch_state": ex.catch_state, **kw}), **extra)


async def _drive(run: Runner) -> Any:
    parent = Parent()
    while not (out := await run.next(parent)).done:
        pass
    ends: list[Any] = []
    await run.end(in_flight=0, end_run=lambda verdict, note: ends.append((verdict, note)), pass_refusal=lambda: None)
    return ends[0][0]


def _summary(folder: Path) -> dict[str, Any]:
    return json.loads((folder / "recipe" / "summary.json").read_text())


def _record(run: Runner, step_id: str) -> Any:
    return next(r for r in run.records if r.id == step_id)


def _by_do(run: Runner, do: str, *, final: bool = False) -> list[Any]:
    return [r for r in run.records if r.do == do and r.final == final]


def _edges(*rows: tuple[str, str]) -> tuple[bytes, ...]:
    """The pre-run edges file (header only), then the file after the run with each (input, edge) row."""
    return (HEAD.encode(), (HEAD + "".join(f"{i},{b},{e}\n" for i, (b, e) in enumerate(rows))).encode())


# ---- look ----------------------------------------------------------------------------------------------------------------
async def test_look_passes_and_names_its_build_from_the_build_step(tmp_path, real):
    ex = FakeConsole(tmp_path, edges=_edges(("X", "down"), ("X", "up")))
    run = _runner("look", real, tmp_path, ex)
    assert await _drive(run) == "PASS"
    assert run.verdict() == ("PASS", "")
    assert [o["source"] for o in run.build_seen] == ["build"] and run.build_seen[0]["id"] == BUILD and run.build_proven
    summary = _summary(tmp_path)
    assert f"build {BUILD}" in summary["first_line"] and summary["build"]["proven"] is True
    assert read_results(tmp_path)["verdict"] == "PASS"
    assert ex.calls[ex.tools.index("n3ds_press")][1]["buttons"] == ["X"]  # the evidence key
    assert ex.peeked.count("g_frame") == 2  # the advance check peeks twice
    assert _by_do(run, "close", final=True)[0].skipped  # the main close already ended the app


async def test_look_fails_when_the_evidence_key_is_never_seen_down(tmp_path, real):
    ex = FakeConsole(tmp_path, edges=_edges(("A", "down")))
    run = _runner("look", real, tmp_path, ex)
    assert await _drive(run) == "FAIL"
    rec = _record(run, "s10")
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED)


async def test_look_fails_when_g_frame_does_not_advance(tmp_path, real):
    ex = FakeConsole(tmp_path, frame_step=0, edges=_edges(("X", "down")))
    run = _runner("look", real, tmp_path, ex)
    assert await _drive(run) == "FAIL"
    rec = _record(run, "s6")
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED) and "did not advance" in rec.text


# ---- smoke ---------------------------------------------------------------------------------------------------------------
async def test_smoke_passes_when_the_peeked_build_equals_the_run_input(tmp_path, real):
    ex = FakeConsole(tmp_path, edges=_edges(("X", "down"), ("X", "up")))
    run = _runner("smoke", real, tmp_path, ex, build_input=BUILD)
    assert await _drive(run) == "PASS"
    assert run.build_proven and run.build_seen[-1]["id"] == BUILD
    assert "n3ds_title_install" in ex.tools and ex.tools.index("n3ds_title_install") < ex.tools.index("n3ds_launch")
    assert ex.calls[ex.tools.index("n3ds_title_install")][1]["path"] == CIA
    assert ex.calls[ex.tools.index("n3ds_press")][1]["buttons"] == ["X"]  # the evidence key


async def test_smoke_is_failed_build_mismatch_when_the_peeked_build_is_not_the_input(tmp_path, real):
    ex = FakeConsole(tmp_path, build="20261101-old", edges=_edges(("X", "down")))
    run = _runner("smoke", real, tmp_path, ex, build_input=BUILD)
    assert await _drive(run) == "FAIL"
    rec = _record(run, "s9")
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.BUILD_MISMATCH)
    assert not run.build_proven and "20261101-old" in rec.text and BUILD in rec.text


# ---- perf ----------------------------------------------------------------------------------------------------------------
async def test_perf_passes_with_the_quiet_window_tagged_and_closed(tmp_path, real):
    ex = FakeConsole(tmp_path, edges=_edges(*[("A", "down")] * 60))
    run = _runner("perf", real, tmp_path, ex)
    assert await _drive(run) == "PASS"
    assert Tag.CATCH_OFF_TIMING in run.tags
    quiet = [(i, a["seconds"]) for i, (t, a, _) in enumerate(ex.calls) if t == "n3ds_quiet"]
    assert len(quiet) == 2 and quiet[0][1] > 0 and quiet[1][1] == 0
    sequences = [i for i, t in enumerate(ex.tools) if t == "n3ds_sequence"]
    assert len(sequences) == 6 and quiet[0][0] < sequences[0] and sequences[-1] < quiet[1][0]
    assert [w["label"] for w in run.windows] == [run.windows[0]["label"]] and run.windows[0]["closed"] is True
    assert ex.paths("n3ds_get").count("sdmc:/3ds-mcp/testapp/frames.csv") >= 2  # the step's pull, then the finally's pull of all logs
    assert run.build_proven and run.build_seen[0]["source"] == "build"


async def test_perf_fails_when_fewer_than_sixty_a_presses_were_logged(tmp_path, real):
    ex = FakeConsole(tmp_path, edges=_edges(*[("A", "down")] * 59))
    run = _runner("perf", real, tmp_path, ex)
    assert await _drive(run) == "FAIL"
    rec = _by_do(run, "expect_log")[0]
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED) and "59" in rec.text


# ---- fail ----------------------------------------------------------------------------------------------------------------
async def test_fail_ends_in_expect_failed_and_the_finally_close_runs_before_its_pull(tmp_path, real):
    ex = FakeConsole(tmp_path, edges=_edges(("X", "down")))
    run = _runner("fail", real, tmp_path, ex)
    assert await _drive(run) == "FAIL"
    verdict, reason = run.verdict()
    assert verdict == "FAIL" and "s6" in reason
    rec = _record(run, "s6")
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED) and "expected == 0" in rec.text
    assert _summary(tmp_path)["verdict"] == "FAIL" and read_results(tmp_path)["verdict"] == "FAIL"
    # the stop came first: nothing after the check ran in the main list, only the finally
    assert not any(r.do in ("press", "build", "expect_log") and not r.final for r in run.records)
    kills = [i for i, (t, _, tag) in enumerate(ex.calls) if t == "n3ds_kill" and tag.final]
    pulls = [i for i, (t, a, tag) in enumerate(ex.calls) if t == "n3ds_get" and tag.final]
    assert kills and pulls and kills[0] < pulls[0]
    assert "sdmc:/3ds-mcp/testapp/boot.txt" in ex.paths("n3ds_get")


# ---- probe ---------------------------------------------------------------------------------------------------------------
async def test_probe_passes_on_a_status_that_reports_the_input_build_id(tmp_path, real):
    probe_id = BUILD + "+probe"
    ex = FakeConsole(tmp_path, build=probe_id)
    run = _runner("probe", real, tmp_path, ex, build_input=probe_id)
    assert await _drive(run) == "PASS"
    assert run.build_proven and run.build_seen[0] == {"step": "s2", "source": "probe", "id": probe_id}
    assert ex.tools.count("n3ds_probe_status") == 1 and "n3ds_probe_counters" in ex.tools and "n3ds_probe_log" in ex.tools


async def test_probe_fails_when_the_status_reports_another_build(tmp_path, real):
    ex = FakeConsole(tmp_path, build="20261102-abc")  # the release build, not the +probe one
    run = _runner("probe", real, tmp_path, ex, build_input="20261102-abc+probe")
    assert await _drive(run) == "FAIL"
    assert _record(run, "s2").reason is Reason.BUILD_MISMATCH


async def test_probe_fails_when_the_counters_show_no_frames(tmp_path, real):
    ex = FakeConsole(tmp_path, build=BUILD + "+probe")
    ex.results["n3ds_probe_counters"] = ok("probe counters", frames=0)
    run = _runner("probe", real, tmp_path, ex, build_input=BUILD + "+probe")
    assert await _drive(run) == "FAIL"
    assert _record(run, "s3").reason is Reason.EXPECT_FAILED


# ---- catch ---------------------------------------------------------------------------------------------------------------
async def test_catch_passes_with_catch_on_and_skips_the_finally_the_main_list_already_did(tmp_path, real):
    ex = FakeConsole(tmp_path)
    run = _runner("catch", real, tmp_path, ex)
    assert await _drive(run) == "PASS" and run.verdict() == ("PASS", "")
    assert Tag.CATCH_ON in run.tags
    assert _summary(tmp_path)["first_line"] == "PASS (build not identified)"
    assert dict(ex.calls[ex.tools.index("n3ds_launch")][1])["catch"] is True
    finals = [r for r in run.records if r.final]
    assert [(r.do, bool(r.skipped)) for r in finals] == [("catch_end", True), ("close", True)]
    assert finals[0].skipped == "skipped: no catch is live"
    assert ex.tools.count("n3ds_catch_end") == 1 and ex.tools.count("n3ds_kill") == 1  # main list only
    assert "n3ds_catch_log" in ex.tools and "n3ds_errf_check" not in ex.tools  # the live catch chose the catch leg
    breaks = [dict(args) for tool, args, _ in ex.calls if tool == "n3ds_break"]  # K7-4 break: on, then off, at the never-called function
    assert breaks == [{"at": "mcp_break_target", "on": True}, {"at": "mcp_break_target", "on": False}], breaks


async def test_catch_fails_when_the_crash_check_finds_a_stop(tmp_path, real):
    ex = FakeConsole(tmp_path)
    ex.results["n3ds_catch_log"] = ok("1 stop: fault: data abort at 0x00100000", lines=1)
    run = _runner("catch", real, tmp_path, ex)
    assert await _drive(run) == "FAIL"
    rec = _by_do(run, "crash_check")[0]
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED) and "the app stopped" in rec.text


async def test_catch_fails_when_the_caught_g_frame_is_zero(tmp_path, real):
    ex = FakeConsole(tmp_path)
    ex.results["n3ds_var"] = ok("g_frame = 0", size=4, how="read by interrupt", value=0)
    run = _runner("catch", real, tmp_path, ex)
    assert await _drive(run) == "FAIL"
    rec = next(r for r in run.records if r.do == "var")
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED) and rec.data["check"]["ok"] is False
    # K7-4 C3 N2: the stop left the catch live, so the finally runs for real, the catch's end before the close (never skipped)
    finals = [r for r in run.records if r.final]
    assert [(r.do, bool(r.skipped)) for r in finals] == [("catch_end", False), ("close", False)]
    assert ex.tools.index("n3ds_catch_end") < ex.tools.index("n3ds_kill") and ex.tools.count("n3ds_catch_end") == 1


def _catch_with_a_break_on(tmp_path: Path, at: str, declare: bool = False) -> Path:
    """A copy of the shipped test-app folder whose catch recipe breaks at ``at`` (not at ``mcp_break_target``); ``declare`` adds
    ``at`` to the copy's ``[break_at] names`` so the plan accepts it and only the fake console can refuse it."""
    root = tmp_path / "recipes_copy"
    shutil.copytree(RECIPES / "testapp", root / "testapp")
    path = root / "testapp" / "recipes" / "catch.toml"
    text = path.read_text()
    assert text.count('at = "mcp_break_target"') == 2
    path.write_text(text.replace('at = "mcp_break_target"', f'at = "{at}"'))
    if declare:
        app = root / "testapp" / "app.toml"
        app.write_text(app.read_text().replace('names = ["mcp_break_target"]', f'names = ["mcp_break_target", "{at}"]'))
    return root


def test_a_catch_that_breaks_on_a_data_symbol_is_refused_at_the_plan_and_so_never_runs(tmp_path, real):
    root = _catch_with_a_break_on(tmp_path, "g_frame")
    with pytest.raises(RecipeError, match="g_frame is a data symbol") as info:
        _runner("catch", real, tmp_path, FakeConsole(tmp_path), root=root)
    assert info.value.code == "mismatch"


async def test_the_fake_console_refuses_a_break_on_a_name_that_is_not_a_function_it_knows(tmp_path, real):
    root = _catch_with_a_break_on(tmp_path, "mcp_not_in_the_elf", declare=True)  # the plan accepts the declared name
    ex = FakeConsole(tmp_path)
    run = _runner("catch", real, tmp_path, ex, root=root)
    assert await _drive(run) != "PASS"
    rec = _by_do(run, "break")[0]
    assert (rec.cls, rec.reason) == (ResultClass.REFUSED, Reason.BAD_ARGUMENT) and "not a function" in rec.text
    assert "n3ds_catch_log" not in ex.tools  # the run stopped at the break and never reached the crash check


# ---- human ---------------------------------------------------------------------------------------------------------------
async def test_human_yes_is_ok_and_the_run_passes(tmp_path, real):
    asked: list[str] = []

    async def yes(question: str, timeout: float) -> tuple[bool, str]:
        asked.append(question)
        return True, "yes"

    ex = FakeConsole(tmp_path)
    run = _runner("human", real, tmp_path, ex, ask=yes)
    assert await _drive(run) == "PASS"
    rec = _by_do(run, "ask_human")[0]
    assert rec.cls is ResultClass.OK and Tag.HUMAN_STEP in run.tags
    assert len(asked) == 1 and "HOME" in asked[0]
    assert _summary(tmp_path)["first_line"] == "PASS (build not identified)"


async def test_human_no_is_refused_human_no_the_finally_close_runs_and_the_run_is_unproven(tmp_path, real):
    async def no(question: str, timeout: float) -> tuple[bool, str]:
        return False, "answered no"

    ex = FakeConsole(tmp_path)
    run = _runner("human", real, tmp_path, ex, ask=no)
    assert await _drive(run) == "UNPROVEN"
    rec = _by_do(run, "ask_human")[0]
    assert (rec.cls, rec.reason) == (ResultClass.REFUSED, Reason.HUMAN_NO)
    assert run.verdict()[0] == "UNPROVEN" and read_results(tmp_path)["verdict"] == "UNPROVEN"
    closes = _by_do(run, "close", final=True)
    assert len(closes) == 1 and not closes[0].skipped and closes[0].cls is ResultClass.OK
    assert not _by_do(run, "processes")[1:] and not _by_do(run, "close")  # nothing after the question ran in the main list
    assert ex.tools[-1] == "n3ds_kill" and ex.calls[-1][2].final


async def test_human_with_no_guard_is_a_no(tmp_path, real):
    ex = FakeConsole(tmp_path)
    run = _runner("human", real, tmp_path, ex)  # the runner's default asker answers no
    assert await _drive(run) == "UNPROVEN"


async def test_the_fake_console_refuses_to_clear_a_break_that_was_never_set(tmp_path: Path) -> None:
    """N3: like the real n3ds_break, ``on=false`` for a break never set is refused, so a recipe that clears first fails here too."""
    ex = FakeConsole(tmp_path)
    parent, call = Parent(), type("Call", (), {"tool": "n3ds_break", "args": {"at": "mcp_break_target", "on": False}})()
    assert (await ex(parent, call, None)).result.cls is not ResultClass.OK
    call.args = {"at": "mcp_break_target", "on": True}
    assert (await ex(parent, call, None)).result.cls is ResultClass.OK
    call.args = {"at": "mcp_break_target", "on": False}
    assert (await ex(parent, call, None)).result.cls is ResultClass.OK
    assert (await ex(parent, call, None)).result.cls is not ResultClass.OK  # already cleared
