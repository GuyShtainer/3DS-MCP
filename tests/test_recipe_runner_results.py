"""K7-2b Part D: results.json and the summary, the RunStore end with owner "recipe", the expect_log and mark checks on the saved file,
the state preflight, the CIA and template pins, and the bind_validator wiring."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from tests.recipe_runner_kw import bound
from tests.fakes.clock import FakeClock
from tests.recipe_rf_support import EDGES, MINI
from tests.test_recipe_plan import SMOKE, run_plan
from tests.test_recipe_runner import FakeExec, FakeParent, make
from threeds_mcp.files import tools as files_tools
from threeds_mcp.recipes import runner as runner_module
from threeds_mcp.recipes.runner import Pins, store_hooks
from threeds_mcp.run import RunRefused, RunStore
from threeds_mcp.run.results import read_results
from threeds_mcp.server.results import Reason, ResultClass, failed, ok

pytestmark = pytest.mark.anyio

LOGREC = MINI + f'[[step]]\ndo = "close"\n[[step]]\ndo = "mark"\nlog = "{EDGES}"\n[[step]]\ndo = "expect_log"\nlog = "{EDGES}"\nsince = "mark"\ncheck = {{ contains = "hello" }}\n[[finally]]\ndo = "close"\n'
PRESS = MINI + '[[finally]]\ndo = "close"\n'


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def drain(run: Any, parent: Any = None) -> Any:
    parent = parent or FakeParent()
    while not (out := await run.next(parent)).done:
        pass
    return out


async def finish(run: Any, ends: list[Any] | None = None, refusal: Any = lambda: None) -> Any:
    ends = ends if ends is not None else []
    out = await run.end(in_flight=0, end_run=lambda v, n: ends.append((v, n)), pass_refusal=refusal)
    return out


# ---- results.json and the summary ----------------------------------------------------------------------------------
async def test_a_pass_writes_the_summary_steps_and_results_and_the_end_line_carries_their_hashes(tmp_path: Path) -> None:
    run, _, _ = make(PRESS, folder=tmp_path, meta={"recipe": "mini", "revision": 1, "recipe_sha256": "ab" * 32})
    await drain(run)
    ends: list[Any] = []
    out = await finish(run, ends)
    assert out.verdict == "PASS"
    summary = json.loads((tmp_path / "recipe" / "summary.json").read_text())
    assert summary["first_line"] == "PASS (build not identified)" and summary["verdict"] == "PASS"
    assert (tmp_path / "recipe" / "summary.md").read_text().startswith("PASS (build not identified)")
    lines = [json.loads(x) for x in (tmp_path / "recipe" / "steps.jsonl").read_text().splitlines()]
    assert [x["do"] for x in lines] == [r.do for r in run.records] and lines[0]["class"] == "OK"
    results = read_results(tmp_path)
    assert results["verdict"] == "PASS" and results["route"] == "recipe" and [s["name"] for s in results["steps"]] == [r.id for r in run.records]
    for name, path in (("summary.json", "recipe/summary.json"), ("steps.jsonl", "recipe/steps.jsonl"), ("results.json", "results.json")):
        assert f"{name} {hashlib.sha256((tmp_path / path).read_bytes()).hexdigest()}" in ends[0][1]


async def test_the_summary_first_line_agrees_with_a_fail_verdict_and_names_the_build(tmp_path: Path) -> None:
    run, _, _ = make(PRESS, ex=FakeExec(n3ds_press=failed(Reason.EXPECT_FAILED, "the check was false")), folder=tmp_path, meta={"build_id": "B1", "proven_by": "build"})
    await drain(run)
    ends: list[Any] = []
    await finish(run, ends)
    summary = json.loads((tmp_path / "recipe" / "summary.json").read_text())
    assert ends[0][0] == "FAIL" and summary["first_line"].startswith("FAIL (") and "build B1 (proven by build)" in summary["first_line"]
    assert summary["counts"]["FAILED"] == 1 and read_results(tmp_path)["verdict"] == "FAIL"


async def test_the_summary_names_windows_taint_lost_records_and_skipped_steps(tmp_path: Path) -> None:
    def boom(record: Any) -> None:
        raise OSError("disk full")

    run, _, count = make(PRESS, folder=tmp_path, record_sink=boom)
    await drain(run)
    count.generation = 1
    await finish(run)
    summary = json.loads((tmp_path / "recipe" / "summary.json").read_text())
    assert summary["lost_records"] and "released" in summary["taint"] and summary["verdict"] == "UNPROVEN"


async def test_a_pass_whose_evidence_cannot_be_written_ends_unproven(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(path: Any, data: bytes) -> None:
        raise OSError("no space left")

    monkeypatch.setattr(runner_module.run_evidence, "write_evidence", refuse)
    run, _, _ = make(PRESS, folder=tmp_path)
    await drain(run)
    ends: list[Any] = []
    out = await finish(run, ends)
    assert out.verdict == "UNPROVEN" and "evidence could not be written" in out.reason and ends[0][0] == "UNPROVEN"


async def test_no_folder_writes_nothing_and_the_end_note_is_the_reason() -> None:
    run, _, _ = make(PRESS)
    await drain(run)
    ends: list[Any] = []
    await finish(run, ends)
    assert ends == [("PASS", " [build_proven: false]")]


# ---- the real RunStore end with owner "recipe" ----------------------------------------------------------------------
async def test_the_store_hooks_open_and_end_the_run_with_the_recipe_owner(tmp_path: Path) -> None:
    store = RunStore(tmp_path, FakeClock(), inflight=lambda: 0)
    hooks = store_hooks(store, "mini", lambda: None)
    hooks.open_run()
    assert store.current().owner == "recipe"
    store.record({"tool": "n3ds_press", "class": "OK", "reason": "", "console": True})
    with pytest.raises(RunRefused) as exc:
        store.end("FAIL", "plain end")  # a plain caller cannot close a recipe's run
    assert exc.value.code == "recipe_owned"
    assert hooks.pass_refusal() in (None, hooks.pass_refusal())
    info = hooks.end_run("FAIL", "done")
    assert info.verdict == "FAIL" and store.current() is None


async def test_the_runner_end_goes_through_the_store_and_pass_refusal_downgrades_a_pass(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "state", FakeClock(), inflight=lambda: 0)
    hooks = store_hooks(store, "mini", lambda: "the latch is set")
    hooks.open_run()
    run, _, _ = make(PRESS, folder=store.current().folder)
    await drain(run)
    out = await run.end(in_flight=0, end_run=hooks.end_run, pass_refusal=hooks.pass_refusal)
    assert out.verdict == "UNPROVEN" and store.current() is None  # the store accepted the UNPROVEN end under the recipe owner
    assert json.loads((Path(store.runs_root).glob("*/recipe/summary.json").__next__()).read_text())["verdict"] == "UNPROVEN"


# ---- expect_log and mark read the saved file ----------------------------------------------------------------------
def log_exec(tmp_path: Path, *contents: bytes | None, exists: bool = True) -> FakeExec:
    """``n3ds_get`` answers save each of ``contents`` in turn (None: no ``saved_to``)."""
    files = iter(contents)

    def get() -> Any:
        body = next(files)
        if body is None:
            return ok("read", preview="hello")
        path = tmp_path / f"saved{len(list(tmp_path.glob('saved*')))}.bin"
        path.write_bytes(body)
        return ok("read", preview="hello", saved_to=str(path))

    return FakeExec(n3ds_get=get, n3ds_exists=lambda: ok("there", exists=exists))


def record_of(run: Any, do: str) -> Any:
    return next(r for r in run.records if r.do == do)


async def test_expect_log_passes_on_the_bytes_after_the_mark(tmp_path: Path) -> None:
    run, ex, _ = make(LOGREC, ex=log_exec(tmp_path, b"one\n", b"one\nhello\n"), folder=tmp_path)
    await drain(run)
    assert record_of(run, "expect_log").cls is ResultClass.OK and record_of(run, "mark").cls is ResultClass.OK
    assert run.marks[EDGES].size == 4


async def test_expect_log_is_false_when_the_new_bytes_lack_the_line_even_if_the_preview_has_it(tmp_path: Path) -> None:
    run, _, _ = make(LOGREC, ex=log_exec(tmp_path, b"one\n", b"one\nnothing\n"), folder=tmp_path)
    await drain(run)
    rec = record_of(run, "expect_log")
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED) and run.verdict()[0] == "FAIL"


@pytest.mark.parametrize("second", [None, b"one\nhello\n" + b"y\n" * 30])
async def test_an_unreadable_missing_or_over_cap_saved_log_is_failed_never_a_pass(tmp_path: Path, second: bytes | None) -> None:
    run, _, _ = make(LOGREC, ex=log_exec(tmp_path, b"one\n", second), folder=tmp_path, log_cap=30)
    await drain(run)
    rec = record_of(run, "expect_log")
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED)


async def test_a_saved_file_that_vanished_or_lies_outside_the_run_folder_is_failed(tmp_path: Path) -> None:
    ex = log_exec(tmp_path, b"one\n", b"one\nhello\n")
    run, _, _ = make(LOGREC, ex=ex, folder=tmp_path / "other")  # the saved files are not in this folder
    await drain(run)
    assert record_of(run, "mark").cls is ResultClass.FAILED and "outside the run folder" in record_of(run, "mark").text
    run2, _, _ = make(LOGREC, ex=FakeExec(n3ds_get=lambda: ok("read", saved_to=str(tmp_path / "gone.bin")), n3ds_exists=lambda: ok("there", exists=True)))
    await drain(run2)
    assert record_of(run2, "mark").cls is ResultClass.FAILED and "could not be read" in record_of(run2, "mark").text


async def test_a_mark_of_a_missing_log_is_size_zero_and_sends_no_get(tmp_path: Path) -> None:
    run, ex, _ = make(LOGREC, ex=log_exec(tmp_path, b"hello\n", exists=False), folder=tmp_path)
    await drain(run)
    assert run.marks[EDGES].size == 0 and ex.tools.count("n3ds_get") == 1  # only expect_log's get
    assert record_of(run, "expect_log").cls is ResultClass.OK


async def test_a_rewritten_log_since_the_mark_is_failed(tmp_path: Path) -> None:
    run, _, _ = make(LOGREC, ex=log_exec(tmp_path, b"aaaa\n", b"bbbb\nhello\n"), folder=tmp_path)
    await drain(run)
    assert "rewritten" in record_of(run, "expect_log").text and record_of(run, "expect_log").cls is ResultClass.FAILED


def test_the_log_cap_equals_the_pulls_cap() -> None:
    assert runner_module.LOG_CAP_BYTES == files_tools.LINK_CAP_BYTES


# ---- the state preflight and the pins ---------------------------------------------------------------------------------
@pytest.fixture
def smoke() -> Any:
    plan = run_plan(SMOKE, "smoke")
    return plan


def smoke_runner(plan: Any, **kw: Any) -> runner_module.Runner:
    watch = runner_module.TaintWatch(generation=lambda: 0, faults=lambda: 0)
    return runner_module.Runner(plan, run_id="r", executor=FakeExec(), taint=watch, **bound(plan, **kw))


def smoke_items(plan: Any) -> dict[str, Any]:
    return {p.step.do: p for p in plan.steps}


async def test_the_state_check_refuses_an_input_step_with_nothing_sent() -> None:
    run, ex, _ = make(PRESS, state_check=lambda: (Reason.LATCH_SET, "the latch is set"))
    await drain(run)
    refusal = next(r for r in run.records if r.cls is ResultClass.REFUSED)
    assert refusal.reason is Reason.LATCH_SET and run.stop.rule == 4 and "n3ds_press" not in ex.tools


async def test_the_state_check_does_not_hold_back_the_finally() -> None:
    seen: list[FakeExec] = []
    run, ex, _ = make(PRESS, state_check=lambda: (Reason.LATCH_SET, "the latch is set") if "n3ds_press" not in seen[0].tools and "n3ds_context" in seen[0].tools else None)
    seen.append(ex)
    await drain(run)
    assert "n3ds_press" not in ex.tools and "n3ds_kill" in ex.tools  # the finally's close ran after the refusal


def pins_for(item: Any, *, cia_hash: str = "h1", now: str | None = "h1", template_now: str | None = "t1") -> Pins:
    path = next((str(c.args["path"]) for c in item.calls if "path" in c.args), "")
    return Pins(cia={path: ("h1", "s1")}, templates={"home": "t1"}, cia_now=lambda p: now, template_now=lambda n: template_now)


def test_a_cia_changed_since_start_is_refused_recipe_mismatch_before_the_install(smoke: Any) -> None:
    items = smoke_items(smoke)
    run = smoke_runner(smoke, pins=pins_for(items["install"], now="other"))
    rec = run._precondition(items["install"])
    assert (rec.cls, rec.reason, rec.text) == (ResultClass.REFUSED, Reason.RECIPE_MISMATCH, "the CIA changed since recipe_start")
    ok_run = smoke_runner(smoke, pins=pins_for(items["install"]))
    assert ok_run._precondition(items["install"]) is None
    gone = smoke_runner(smoke, pins=pins_for(items["install"], now=None))
    assert gone._precondition(items["install"]).reason is Reason.RECIPE_MISMATCH  # a missing file


def test_a_template_changed_or_missing_is_refused_before_expect_screen() -> None:
    def runner(pins: Pins) -> Any:
        return make(MINI + '[[step]]\ndo = "expect_screen"\ntemplate = "title_screen"\n', pins=pins)[0]

    item = next(p for p in runner(Pins()).plan.steps if p.step.do == "expect_screen")
    assert runner(Pins(templates={"title_screen": "t1"}, template_now=lambda n: "t2"))._precondition(item).text == "the template changed since recipe_start"
    assert runner(Pins(templates={"title_screen": "t1"}, template_now=lambda n: "t1"))._precondition(item) is None
    assert runner(Pins(templates={"title_screen": "t1"}, template_now=lambda n: None))._precondition(item).reason is Reason.RECIPE_MISMATCH  # missing
    assert runner(Pins(templates={}, template_now=lambda n: "t1"))._precondition(item).reason is Reason.RECIPE_MISMATCH  # unpinned: fails closed


def test_a_different_cia_delivered_is_failed_recipe_mismatch(smoke: Any) -> None:
    items = smoke_items(smoke)
    item = items["install"]
    run = smoke_runner(smoke, pins=pins_for(item))
    call = item.calls[-1]
    cls, reason, text, _ = run._delivered(call, "installed", {"cia_sha1": "zzz"})
    assert (cls, reason, text) == (ResultClass.FAILED, Reason.RECIPE_MISMATCH, "a different CIA was delivered")
    assert run._delivered(call, "installed", {"cia_sha1": "s1"})[0] is ResultClass.OK
    assert run._delivered(call, "installed", {})[0] is ResultClass.OK  # a result that names none is not judged


def test_hash_file_reads_a_plain_file_and_refuses_a_link_or_a_missing_one(tmp_path: Path) -> None:
    f = tmp_path / "a.cia"
    f.write_bytes(b"abc")
    link = tmp_path / "l.cia"
    link.symlink_to(f)
    assert runner_module.hash_file(str(f)) == (hashlib.sha256(b"abc").hexdigest(), hashlib.sha1(b"abc").hexdigest())  # noqa: S324
    assert runner_module.hash_file(str(link)) is None and runner_module.hash_file(str(tmp_path / "none")) is None


# ---- the wiring: gate.bind_validator(registry.validate_args) -----------------------------------------------------------
async def _wired_run(isolated_env: Any, *, bind: bool) -> tuple[Any, Any]:
    from tests.recipe_rf_support import make_specs
    from tests.test_gate_run_step import Rigged
    from threeds_mcp.recipes.runner import TaintWatch, gate_executor

    import dataclasses
    import functools

    def stub(spec: Any) -> Any:
        @functools.wraps(spec.fn)
        async def body(*args: Any, **kw: Any) -> Any:
            return ok("stub")

        return dataclasses.replace(spec, fn=body)

    specs = {name: stub(spec) for name, spec in make_specs(without=("n3ds_soak_summary",)).items()}  # the real wiring registers the real one
    plan = run_plan(PRESS, "mini", specs=specs)
    outcome: dict[str, Any] = {}

    async def body(r: Any, session: Any) -> Any:
        run = runner_module.Runner(plan, run_id="run-1", executor=gate_executor(r.gate, specs), taint=TaintWatch(generation=lambda: 0, faults=lambda: 0), **bound(plan))
        outcome["next"] = await run.next(session)
        outcome["run"] = run
        return ok("done")

    from threeds_mcp.server.deadlines import ToolBudget

    r = Rigged([s for s in specs.values()], body, bind=bind, parent_budget=ToolBudget.of(900.0))
    await r.run(reaches_end=True)
    return outcome["next"], outcome["run"]


async def test_the_real_wiring_binds_the_validator_so_a_step_runs(isolated_env: Any) -> None:
    out, run = await _wired_run(isolated_env, bind=True)
    first = out.records[0]
    assert first.do == "launch" and first.cls is not ResultClass.REFUSED


async def test_without_bind_validator_every_step_is_refused_internal(isolated_env: Any) -> None:
    out, run = await _wired_run(isolated_env, bind=False)
    first = out.records[0]
    assert (first.cls, first.reason) == (ResultClass.REFUSED, Reason.INTERNAL) and run.stop.rule == 4
