"""T10b, T23, T11e (B4 plan section 6): the ``3ds-mcp run`` command line, on fakes only (no emulator, no console, no guard).

``run_main`` is driven through ``RunDeps`` (the loader, the runs folder, the emulator runner) and the real
``run_emulator_cli`` with fake harnesses where a run is needed."""

from __future__ import annotations

import argparse
import functools
import inspect
import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from xml.etree import ElementTree as ET

import pytest

from tests.test_emu_vs_hw import FakeHarness, plan_of
from tests.test_runcli_reportmode import ADDR, LOCAL_APP, ROWS, SECRET_DIR, FakeLoader, _run, _sha
from threeds_mcp import cli
from threeds_mcp.recipes.emu_bind import BUILD_ENV, HARNESS_ONLY_ARGS
from threeds_mcp.runcli import batch as batch_module
from threeds_mcp.runcli.codes import Outcome, Verdict
from threeds_mcp.runcli.emu import run_emulator_cli
from threeds_mcp.runcli.main import HwRun, RunDeps, add_run, run_main
from threeds_mcp.screens.video import heavy_lock
from threeds_mcp.server.results import Reason, refused

HOST = "host-secret.example"
PATH = "/Volumes/vault/private/stuff.bin"
NOW = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)


class Loader(FakeLoader):
    """FakeLoader whose recipes carry steps, so the known-strings list has a step id of the local recipe."""

    def find(self, app: str, name: str):
        loaded = super().find(app, name)
        steps = (SimpleNamespace(id="secretstepid"),) if loaded.source != "repo" else ()
        return replace(loaded, recipe=SimpleNamespace(app=app, name=name, all_steps=steps))


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="3ds-mcp")
    add_run(parser.add_subparsers(dest="command", required=True))
    return parser.parse_args(["run", *argv])


class Setup:
    """One test's world: a runs folder, a build file, and the deps ``run_main`` is given."""

    def __init__(self, tmp_path: Path, **kw: Any) -> None:
        self.tmp = tmp_path
        self.root = tmp_path / "runs"
        app = tmp_path / "app.3dsx"
        app.write_bytes(b"app")
        build = tmp_path / "build.json"
        build.write_text(json.dumps({"app": str(app)}))
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        hardware = kw.pop("hardware", None)
        kw.setdefault("factory", lambda host, recipe, args: Harness())
        kw.setdefault("resolve", lambda recipe, inputs: plan_of())
        self.deps = RunDeps(
            environ={BUILD_ENV: str(build)}, loader=lambda: Loader(ROWS), runs_root=self.root, host=lambda: HOST,
            emulator=self._emulator(kw.pop("emulator", None), kw), resolve=kw["resolve"], now=lambda: NOW, hardware=hardware,
        )  # fmt: skip

    def _emulator(self, custom: Callable[..., Any] | None, kw: dict[str, Any]) -> Callable[..., Any]:
        real = functools.partial(run_emulator_cli, resolve=kw["resolve"], factory=kw["factory"], lock_dir=self.tmp / "state",
                                 busy=lambda: None)  # fmt: skip

        def call(selected, *args: Any, **kwargs: Any):
            self.calls.append((" ".join(s.label for s in selected), tuple(sorted(kwargs))))
            return (custom or real)(selected, *args, **kwargs)

        return call

    def go(self, argv: list[str]) -> int:
        return run_main(parse(argv), self.deps)


class Harness(FakeHarness):
    pass


@pytest.fixture
def world(tmp_path: Path) -> Setup:
    return Setup(tmp_path)


def outputs(capsys: pytest.CaptureFixture[str]) -> str:
    seen = capsys.readouterr()
    return seen.out + seen.err


# ---- T10b: the modes, with no TTY and CLAUDECODE set --------------------------------------------------------------

def test_the_parser_takes_every_flag_of_the_plan() -> None:
    args = parse(["testapp/look", "--emulator", "--junit", "r.xml", "--md", "r.md", "--input", "a=1", "--input", "b=2",
                  "--baseline", "last", "--fail-on-diff", "--allow-unproven", "--stop-on-fail", "--list"])  # fmt: skip
    assert (args.targets, args.emulator, args.hardware, args.report) == (["testapp/look"], True, False, False)
    assert (args.junit, args.md, args.input, args.baseline) == (Path("r.xml"), Path("r.md"), ["a=1", "b=2"], "last")
    assert (args.fail_on_diff, args.allow_unproven, args.stop_on_fail, args.list_only) == (True, True, True, True)
    hw = parse(["testapp/look", "--hardware", "--take-over", "--bind-wait", "90"])
    assert (hw.hardware, hw.take_over, hw.bind_wait, hw.input, hw.baseline) == (True, True, 90, None, None)


@pytest.mark.parametrize("argv", [
    ["testapp/look"], ["testapp/look", "--emulator", "--hardware"], ["testapp/look", "--emulator", "--report"],
    ["--emulator"], ["testapp/look", "--emulator", "--input", "nokey"], ["testapp/look", "--emulator", "--input", "=v"],
    ["testapp/look", "--list", "--report"], ["testapp/look", "--emulator", "--input", "audio=1"],
    ["testapp/look", "--emulator", "--input", "plant=1"], ["testapp/look", "--emulator", "--input", "emu_start=a/b"],
])  # fmt: skip
def test_a_usage_error_is_exit_2_and_runs_nothing(world: Setup, argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert world.go(argv) == 2
    assert world.calls == [] and not world.root.exists()
    assert "3ds-mcp run:" in capsys.readouterr().err


def test_every_harness_only_key_is_refused_as_an_input(world: Setup) -> None:
    assert HARNESS_ONLY_ARGS == {"audio", "plant", "emu_start"}  # the parametrised refusals above cover this set
    assert all(world.go(["testapp/look", "--emulator", "--input", f"{k}=1"]) == 2 for k in HARNESS_ONLY_ARGS)


def test_the_parser_list_emulator_and_report_paths_load_neither_hwstart_nor_hardware_nor_the_server_app(tmp_path: Path) -> None:
    """A fresh interpreter (this process may have loaded those modules for another test): the hook-safe paths stay light."""
    code = (
        "import sys;"
        "from threeds_mcp.cli import main;"
        "codes = [main(['run', 'nothing/*', '--emulator']), main(['run', 'nothing/*', '--list']), main(['run', 'nothing', '--report'])];"
        "bad = [m for m in ('threeds_mcp.runcli.hwstart', 'threeds_mcp.runcli.hardware', 'threeds_mcp.server.app') if m in sys.modules];"
        "print('LOADED ' + ','.join(bad) if bad else 'CLEAN', file=sys.stderr)"
    )
    env = {**os.environ, "THREEDS_MCP_STATE_DIR": str(tmp_path / "st"), "THREEDS_MCP_CONFIG_DIR": str(tmp_path / "cfg")}
    done = subprocess.run([sys.executable, "-I", "-c", code], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env,
                          timeout=120, check=False, cwd=Path(__file__).resolve().parents[1])  # noqa: S603
    assert "CLEAN" in done.stderr, done.stderr[-400:]


# ---- the hardware branch (CL2) -------------------------------------------------------------------------------------

@pytest.fixture
def hw():
    """The two hardware modules, loaded only while a test here needs them (the import test above runs in a fresh interpreter)."""
    from threeds_mcp.runcli import hardware, hwstart

    yield SimpleNamespace(hwstart=hwstart, hardware=hardware)
    for name in ("hwstart", "hardware"):
        sys.modules.pop(f"threeds_mcp.runcli.{name}", None)
        vars(sys.modules["threeds_mcp.runcli"]).pop(name, None)


FAKE_ID = next(line.split()[1] for line in (Path(__file__).resolve().parents[1] / "tools" / "r14_fake_ids.txt").read_text().splitlines()
               if line.startswith("fake "))
CONSOLE = "zq7kx2m"
MANIFEST = "secretmanifestname"


def fake_start(hw: Any, world: Setup, *, refuse: tuple[int, str, str] | None = None, runs: Path | None = None) -> list[dict[str, Any]]:
    """Patch ``start_hardware`` (it needs a guard, a TTY and a console); every call's keyword arguments are recorded."""
    seen: list[dict[str, Any]] = []

    async def start(selected, inputs, **kw):
        seen.append({"selected": [s.label for s in selected], "inputs": dict(inputs), **kw})
        if refuse:
            raise hw.hwstart.HwRefusal(*refuse)
        return SimpleNamespace(runs_root=runs or world.root, manifest_names=(MANIFEST,), console_id=CONSOLE)

    hw.hwstart.start_hardware = start
    return seen


def fake_run(hw: Any, outcomes: Callable[..., Any]) -> None:
    """Patch ``run_hardware`` with ``outcomes(started, selected, outcomes_list, say)`` (sync or async)."""
    async def run_hardware(started, selected, inputs, *, stop_on_fail, loader, say, outcomes):  # noqa: ARG001
        done = outcomes_fn(started, selected, outcomes, say)
        return await done if inspect.isawaitable(done) else done

    outcomes_fn = outcomes
    hw.hardware.run_hardware = run_hardware


def passing(label: str = "testapp/look", **kw: Any) -> Outcome:
    return Outcome(label, label, "repo", Verdict.PASS, run_public="run-1", run_private="run-1", **kw)


def test_t10c_hardware_reaches_the_seam_with_the_selection_inputs_console_take_over_and_bind_wait(world: Setup) -> None:
    seen: dict[str, Any] = {}

    def seam(selected, inputs, **kw):
        seen.update(labels=[s.label for s in selected], inputs=dict(inputs), **kw)
        return HwRun([passing()])

    world.deps = replace(world.deps, hardware=seam)
    argv = ["testapp/look", "--hardware", "--console", "o3", "--take-over", "--bind-wait", "90", "--input", "k=v", "--stop-on-fail"]
    assert world.go(argv) == 0
    assert seen == {"labels": ["testapp/look"], "inputs": {"k": "v"}, "console": "o3", "take_over": True, "bind_wait_s": 90,
                    "stop_on_fail": True}  # fmt: skip
    assert world.calls == []  # the emulator seam was never touched
    index = json.loads(next((world.root / "_batches").glob("*-hardware/batch.json")).read_text())
    assert (index["mode"], index["exit_code"]) == ("hardware", 0)
    assert world.go(["testapp/look", "--hardware", "--bind-wait", "5000"]) == 0 and seen["bind_wait_s"] == 900


def test_t10c_inside_claude_code_the_real_start_refuses_with_exit_2_and_builds_nothing(
    world: Setup, hw: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import threeds_mcp.server.slots as slots

    def never(*_a: object, **_k: object) -> None:
        raise AssertionError("a slot was built")

    monkeypatch.setattr(slots, "build_slots", never)
    monkeypatch.setenv("CLAUDECODE", "1")
    assert world.go(["testapp/look", "--hardware"]) == 2
    assert "never from inside Claude Code" in capsys.readouterr().err
    assert world.calls == []
    index = json.loads(next((world.root / "_batches").glob("*-hardware/batch.json")).read_text())
    assert index["exit_code"] == 2 and [r["verdict"] for r in index["recipes"]] == ["NOT_RUN"]


@pytest.mark.parametrize(("refusal", "code"), [((3, "latch", "a latch is set; clear it"), 3), ((4, "lock", "the console is held by pid 7"), 4),
                                               ((2, "plan", "a recipe cannot be planned"), 2), ((4, "bind", "nobody pressed g"), 4)])
def test_a_refusal_sets_every_recipe_not_run_and_the_refusals_own_exit_code(
    world: Setup, hw: Any, refusal: tuple[int, str, str], code: int, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_start(hw, world, refuse=refusal)
    junit = world.tmp / "r.xml"
    assert world.go(["testapp/look", "testapp/fail", "--hardware", "--junit", str(junit)]) == code
    assert refusal[2] in capsys.readouterr().err
    index = json.loads(next((world.root / "_batches").glob("*-hardware/batch.json")).read_text())
    assert [r["verdict"] for r in index["recipes"]] == ["NOT_RUN", "NOT_RUN"] and index["exit_code"] == code
    assert ET.parse(junit).getroot().get("errors") == "2"  # NOT_RUN is an error in the JUnit


def test_the_batch_index_of_a_hardware_run_is_under_the_slots_own_runs_folder(world: Setup, hw: Any) -> None:
    slot_runs = world.tmp / "slot" / "runs"
    fake_start(hw, world, runs=slot_runs)
    fake_run(hw, lambda started, selected, outcomes_list, say: outcomes_list.append(passing()) or list(outcomes_list))
    world.deps = replace(world.deps, runs_root=None)
    assert world.go(["testapp/look", "--hardware", "--console", CONSOLE]) == 0
    assert list((slot_runs / "_batches").glob("*-hardware/batch.json")) and not world.root.exists()


def test_hardware_with_the_top_level_host_and_a_console_with_another_mode_are_exit_2(world: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    args = parse(["testapp/look", "--hardware"])
    args.host = "somewhere.example"
    assert run_main(args, world.deps) == 2
    assert "not --host" in capsys.readouterr().err
    assert world.go(["testapp/look", "--emulator", "--console", "o3"]) == 2
    assert world.go(["testapp/*", "--list", "--console", "o3"]) == 2
    assert world.go(["20261215-x", "--report", "--console", "o3"]) == 2
    assert world.go(["testapp/look", "--hardware", "--console", "N-1"]) == 2
    assert world.calls == [] and not world.root.exists()


def test_a_signal_during_the_hardware_batch_is_exit_4_and_an_unknown_seen_first_is_still_3(world: Setup, hw: Any) -> None:
    before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    fake_start(hw, world)

    async def body(started, selected, outcomes_list, say):  # noqa: ANN001
        import anyio

        outcomes_list.append(passing())
        os.kill(os.getpid(), signal.SIGINT)
        await anyio.sleep(5)

    fake_run(hw, body)
    assert world.go(["testapp/look", "--hardware"]) == 4
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before

    async def unknown_then_signal(started, selected, outcomes_list, say):  # noqa: ANN001
        import anyio

        outcomes_list.append(Outcome("testapp/look", "testapp/look", "repo", Verdict.UNKNOWN, cause="unknown"))
        os.kill(os.getpid(), signal.SIGTERM)
        await anyio.sleep(5)

    fake_run(hw, unknown_then_signal)
    assert world.go(["testapp/look", "--hardware"]) == 3


def test_t11e_hw_planted_secrets_never_reach_stdout_stderr_the_junit_or_the_markdown(
    tmp_path: Path, hw: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = f"{HOST} {CONSOLE} {MANIFEST} {FAKE_ID} {PATH} {ADDR}"
    world = Setup(tmp_path)
    junit, md = tmp_path / "r.xml", tmp_path / "r.md"
    argv = ["testapp/look", "--hardware", "--console", CONSOLE, "--junit", str(junit), "--md", str(md)]

    def planted_outcome(started, selected, outcomes_list, say):  # noqa: ANN001
        say(f"progress {secret}")
        outcomes_list.append(Outcome("testapp/look", "testapp/look", "repo", Verdict.FAIL, reason=secret, cause=secret, detail=secret,
                                     run_public="run-1", run_private=secret))
        return list(outcomes_list)

    def check() -> None:
        seen = outputs(capsys) + (junit.read_text() if junit.exists() else "") + (md.read_text() if md.exists() else "")
        for private in (HOST, CONSOLE, MANIFEST, FAKE_ID, PATH, ADDR):
            assert private not in seen, private
        assert seen

    fake_start(hw, world, refuse=(4, "lock", f"held: {HOST} {CONSOLE} {FAKE_ID} {PATH} {ADDR}"))  # the refusal text, scrubbed with the host and console id
    assert world.go(argv) == 4
    check()
    fake_start(hw, world)
    fake_run(hw, planted_outcome)
    assert world.go(argv) == 1
    check()

    async def boom(started, selected, outcomes_list, say):  # noqa: ANN001
        raise RuntimeError(f"fell over at {secret}")

    fake_run(hw, boom)
    assert world.go(argv) == 6
    seen = outputs(capsys)
    assert "RuntimeError" in seen and "fell over" in seen
    for private in (HOST, CONSOLE, MANIFEST, FAKE_ID, PATH, ADDR):
        assert private not in seen, private


def test_t10b_emulator_and_report_run_with_claudecode_set_and_no_tty(
    world: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False, raising=False)
    assert world.go(["testapp/look", "--emulator"]) == 5  # the fake's skipped step: UNPROVEN
    _run(world.root, "20261215-look", sha=_sha("testapp", "look"), steps=(("s1", "OK"),))
    assert world.go(["20261215-look", "--report"]) == 0
    out = capsys.readouterr().out
    assert "testapp/look" in out and "UNPROVEN" in out and "PASS" in out


def test_an_emulator_batch_writes_reports_the_index_and_a_summary(world: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    junit, md = world.tmp / "out.xml", world.tmp / "out.md"
    argv = ["testapp/look", "testapp/fail", "--emulator", "--junit", str(junit), "--md", str(md)]
    assert world.go(argv) == 5
    suite = ET.parse(junit).getroot()
    assert suite.get("name") == "3ds-mcp run (emulator)" and suite.get("tests") == "2" and suite.get("skipped") == "2"
    assert "exit code: 5" in md.read_text() and "testapp/fail" in md.read_text()
    index = json.loads(next((world.root / "_batches").glob("*/batch.json")).read_text())
    assert (index["mode"], index["exit_code"], [r["key"] for r in index["recipes"]]) == ("emulator", 5, ["testapp/look", "testapp/fail"])
    assert index["recipes"][0]["sha256"] == _sha("testapp", "look") and index["recipes"][0]["run"].startswith("emu-")
    out = capsys.readouterr().out
    assert "20261215T100000Z-emulator" in out and "UNPROVEN 2" in out and out.rstrip().endswith("exit 5")
    assert world.go(["testapp/look", "--emulator", "--allow-unproven"]) == 0


def test_a_second_batch_in_the_same_second_gets_its_own_id(world: Setup) -> None:
    assert world.go(["testapp/look", "--emulator"]) == 5 and world.go(["testapp/look", "--emulator"]) == 5
    ids = sorted(p.name for p in (world.root / "_batches").iterdir())
    assert ids == ["20261215T100000Z-emulator", "20261215T100001Z-emulator"]


def test_stop_on_fail_and_the_inputs_reach_the_emulator_runner(world: Setup) -> None:
    seen: dict[str, Any] = {}

    def spy(selected, inputs, root, build, environ, *, stop_on_fail):
        seen.update(inputs=dict(inputs), stop=stop_on_fail, root=root, build=build)
        return []

    custom = Setup(world.tmp, emulator=spy)
    assert custom.go(["testapp/look", "--emulator", "--input", "k=v=w", "--stop-on-fail"]) == 0
    assert seen["inputs"] == {"k": "v=w"} and seen["stop"] is True and seen["root"] == custom.root and seen["build"] is not None


def test_a_batch_whose_recipes_all_fail_to_plan_is_exit_2_and_boots_nothing(world: Setup) -> None:
    booted: list[str] = []
    refusing = Setup(world.tmp, resolve=lambda r, i: refused(Reason.RECIPE_MISMATCH, "no accepted manifest"),
                     factory=lambda h, r, a: booted.append(r) or Harness())  # fmt: skip
    assert refusing.go(["testapp/look", "testapp/fail", "--emulator"]) == 2
    assert booted == []


def test_a_missing_build_is_exit_4_not_2(world: Setup) -> None:
    world.deps = replace(world.deps, environ={})
    assert world.go(["testapp/look", "--emulator"]) == 4


def test_a_recipe_that_does_not_exist_is_exit_2_with_no_loader_path(world: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    assert world.go(["testapp/missing", "--emulator"]) == 2
    assert world.go(["nothing/*", "--emulator"]) == 2
    text = outputs(capsys)
    assert "no recipe matches testapp/missing" in text and SECRET_DIR not in text and world.calls == []


# ---- --list ---------------------------------------------------------------------------------------------------------

def test_list_prints_labels_and_needs_without_a_mode_a_run_or_an_index(world: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    world.deps = replace(world.deps, resolve=lambda r, i: replace(plan_of(), lease_required_s=100.0) if r.endswith("look")
                         else refused(Reason.RECIPE_MISMATCH, f"nope {PATH}"))  # fmt: skip
    assert world.go(["testapp/*", "--list"]) == 0
    text = outputs(capsys)
    assert "planned against: full catalog (estimate)" in text
    assert "testapp/look" in text and "testapp/fail" in text and "lease" in text and "recipe_mismatch" in text
    assert PATH not in text and SECRET_DIR not in text
    assert world.calls == [] and not world.root.exists()


def test_a_list_plans_with_a_manifest_nobody_accepted_only_for_the_emulator(world: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    from threeds_mcp.config import state_dir  # noqa: PLC0415
    from threeds_mcp.manifests.registry import default_recipes_dir  # noqa: PLC0415
    from threeds_mcp.recipes.loader import RecipeLoader  # noqa: PLC0415

    world.deps = replace(world.deps, resolve=None, loader=lambda: RecipeLoader(default_recipes_dir(), state_dir()))
    world.go(["testapp/look", "--list"])
    assert "recipe_mismatch" in outputs(capsys)
    world.go(["testapp/look", "--list", "--emulator"])
    text = outputs(capsys)
    assert "testapp/look" in text and "recipe_mismatch" not in text


def test_the_screen_and_the_index_say_which_run_used_a_manifest_nobody_accepted(world: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    inner = world.deps.emulator
    world.deps = replace(world.deps, emulator=lambda *a, **k: [replace(o, unaccepted=True) for o in inner(*a, **k)])
    world.go(["testapp/look", "--emulator"])
    assert "manifest not accepted" in outputs(capsys)
    docs = [json.loads(p.read_text()) for p in (world.root / "_batches").glob("*/batch.json")]
    assert [r["unaccepted"] for d in docs for r in d["recipes"]] == [True]


# ---- baseline and --fail-on-diff --------------------------------------------------------------------------------------

def test_a_baseline_is_checked_before_anything_runs(world: Setup) -> None:
    assert world.go(["testapp/look", "--emulator", "--baseline", "20200101T000000Z-emulator"]) == 2
    assert world.calls == []
    assert world.go(["20261215-x", "--report"]) == 2  # unknown run, so exit 2 too
    _run(world.root, "20261215-look", sha=_sha("testapp", "look"), steps=(("s1", "OK"),))
    assert world.go(["20261215-look", "--report"]) == 0  # a report batch (it pairs with hardware)
    [report_id] = [p.name for p in (world.root / "_batches").iterdir()]
    assert report_id.endswith("-report")
    assert world.go(["testapp/look", "--emulator", "--baseline", report_id]) == 2  # emulator against console: refused
    assert world.calls == []


def test_a_baseline_pairs_by_recipe_and_prints_counts_and_fail_on_diff_gives_1(
    world: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert world.go(["testapp/look", "--emulator", "--baseline", "last"]) == 5
    assert "baseline: no baseline" in capsys.readouterr().out
    monkeypatch.setattr(batch_module, "compare", lambda root, base, this: {
        "pairs": [{"key": "testapp/look", "count": 3}], "unpaired": [], "differences": 3})  # fmt: skip
    assert world.go(["testapp/look", "--emulator", "--baseline", "last"]) == 5  # a diff never changes a verdict
    assert "3 difference" in capsys.readouterr().out
    assert world.go(["testapp/look", "--emulator", "--baseline", "last", "--fail-on-diff", "--allow-unproven"]) == 1
    last = sorted((world.root / "_batches").glob("*/batch.json"))[-1]
    assert json.loads(last.read_text())["baseline"].endswith("-emulator")


def test_the_real_compare_runs_over_two_emulator_batches(world: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    assert world.go(["testapp/look", "--emulator"]) == 5
    capsys.readouterr()
    assert world.go(["testapp/look", "--emulator", "--baseline", "last"]) == 5
    assert "baseline: 20261215T100000Z-emulator: 1 pair" in capsys.readouterr().out


# ---- report mode --------------------------------------------------------------------------------------------------

def test_report_mode_labels_by_recipe_never_by_folder_and_exits_with_the_verdicts(
    world: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(world.root, "20261215-look", sha=_sha("testapp", "look"), steps=(("s1", "OK"),))
    _run(world.root, "20261215-fail", verdict="FAIL", sha=_sha("testapp", "fail"), why="no match",
         steps=(("s1", "OK"), ("s2", "FAILED")))  # fmt: skip
    _run(world.root, f"20261215-{LOCAL_APP}", sha=_sha(LOCAL_APP, "secretname"), steps=(("s1", "OK"),))
    junit = world.tmp / "r.xml"
    assert world.go(["20261215-look", "20261215-fail", f"20261215-{LOCAL_APP}", "--report", "--junit", str(junit)]) == 1
    text = junit.read_text() + capsys.readouterr().out
    assert "testapp/fail" in text and "local/" in text and LOCAL_APP not in text and "secretname" not in text
    index = json.loads(next((world.root / "_batches").glob("*-report/batch.json")).read_text())
    assert index["mode"] == "report" and index["recipes"][1]["verdict"] == "FAIL"
    assert world.go(["_batches", "--report"]) == 2


# ---- T11e: nothing private on stdout or stderr -------------------------------------------------------------------

def planted() -> list[Outcome]:
    secret = f"{HOST} {ADDR} {PATH} {LOCAL_APP} secretname secretstepid 0123456789abcdef"
    return [
        Outcome("testapp/look", "testapp/look", "repo", Verdict.FAIL, reason=secret, step=2, cause=secret, run_public="emu-1",
                run_private="emu-1", build="0123456789abcdef0123"),
        Outcome(f"{LOCAL_APP}/secretname", "local/ab12cd34", "state", Verdict.FAIL, reason=secret, step=1, cause=secret,
                run_public="local-run-1", run_private=f"emu-{LOCAL_APP}", build="0123456789abcdef0123"),
    ]  # fmt: skip


def assert_clean(text: str) -> None:
    for secret in (HOST, ADDR, PATH, LOCAL_APP, "secretname", "secretstepid", "0123456789abcdef0123", SECRET_DIR):
        assert secret not in text, secret


def test_t11e_planted_secrets_never_reach_stdout_stderr_or_the_reports_in_any_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world = Setup(tmp_path, emulator=lambda selected, *a, **k: planted())
    junit, md = tmp_path / "r.xml", tmp_path / "r.md"
    assert world.go(["testapp/look", f"{LOCAL_APP}/secretname", "--emulator", "--junit", str(junit), "--md", str(md)]) == 1
    seen = outputs(capsys) + junit.read_text() + md.read_text()
    assert_clean(seen)
    assert "testapp/look" in seen and "local/ab12cd34" in seen and "FAIL" in seen
    _run(world.root, f"20261215-{LOCAL_APP}", sha=_sha(LOCAL_APP, "secretname"), steps=(("s1", "FAILED"),), verdict="FAIL")
    assert world.go([f"20261215-{LOCAL_APP}", "--report"]) == 1
    world.go(["testapp/*", "--list"])
    world.go([f"{LOCAL_APP}/zzz", "--emulator"])
    assert_clean(outputs(capsys))


def test_t11e_the_exit_6_traceback_is_scrubbed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def boom(selected, *a, **k):
        raise RuntimeError(f"fell over at {HOST} {ADDR} {PATH} {LOCAL_APP} secretstepid")

    world = Setup(tmp_path, emulator=boom)
    assert world.go(["testapp/look", "--emulator"]) == 6
    seen = outputs(capsys)
    assert_clean(seen)
    assert "RuntimeError" in seen and "fell over" in seen and "Traceback" in seen


# ---- T23: exceptions and signals -------------------------------------------------------------------------------------

def test_t23_an_exception_inside_a_mode_runs_the_cleanup_and_exits_6(tmp_path: Path) -> None:
    def factory(host: str, recipe: str, args: object) -> Harness:
        raise RuntimeError("a bug in the factory")

    world = Setup(tmp_path, factory=factory)
    assert world.go(["testapp/look", "--emulator"]) == 6
    with heavy_lock(tmp_path / "state", "after", also_busy=lambda: None):  # the batch's heavy lock was released
        pass


def test_t23_an_exception_after_an_unknown_is_still_exit_3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unknown = Outcome("testapp/look", "testapp/look", "repo", Verdict.UNKNOWN, run_private="emu-1", run_public="emu-1")
    world = Setup(tmp_path, emulator=lambda selected, *a, **k: [unknown])

    def broken(*_a: object, **_k: object) -> None:
        raise ValueError("the writer broke")

    monkeypatch.setattr("threeds_mcp.runcli.report.write_junit", broken)
    assert world.go(["testapp/look", "--emulator", "--junit", str(tmp_path / "r.xml")]) == 3


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_t23_a_signal_ends_the_batch_with_exit_4_after_cleanup_and_restores_the_handlers(tmp_path: Path, number: int) -> None:
    before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    cleaned: list[int] = []

    def interrupted(selected, inputs, root, build, environ, *, stop_on_fail):
        with heavy_lock(tmp_path / "state", "run", also_busy=lambda: None):
            try:
                os.kill(os.getpid(), number)
            finally:
                os.kill(os.getpid(), number)  # a second signal during the cleanup is ignored
                cleaned.append(1)  # so the rest of the cleanup still runs
        raise AssertionError("the handler did not stop the run")

    world = Setup(tmp_path, emulator=interrupted)
    assert world.go(["testapp/look", "--emulator"]) == 4
    assert cleaned == [1]
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before
    with heavy_lock(tmp_path / "state", "after", also_busy=lambda: None):
        pass


def test_m11_a_sigint_inside_a_real_anyio_run_on_the_emulator_path_is_exit_4_and_the_handlers_come_back(tmp_path: Path) -> None:
    import anyio

    before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))

    def emulator(selected, *a, **k):
        async def inside() -> None:
            os.kill(os.getpid(), signal.SIGINT)
            await anyio.sleep(5)

        anyio.run(inside)
        raise AssertionError("the signal did not end the run")

    assert Setup(tmp_path, emulator=emulator).go(["testapp/look", "--emulator"]) == 4
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before


def test_t23_a_signal_after_an_unknown_is_still_exit_3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unknown = Outcome("testapp/look", "testapp/look", "repo", Verdict.UNKNOWN, run_private="emu-1", run_public="emu-1")
    world = Setup(tmp_path, emulator=lambda selected, *a, **k: [unknown])
    monkeypatch.setattr("threeds_mcp.runcli.report.write_markdown", lambda *a, **k: os.kill(os.getpid(), signal.SIGTERM))
    assert world.go(["testapp/look", "--emulator", "--md", str(tmp_path / "r.md")]) == 3


def test_a_report_that_cannot_be_written_is_exit_4_and_the_index_is_still_kept(world: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    bad = world.tmp / "no-such-folder" / "r.xml"
    assert world.go(["testapp/look", "--emulator", "--allow-unproven", "--junit", str(bad)]) == 4
    text = outputs(capsys)
    assert "cannot write the report" in text and str(bad) not in text
    assert list((world.root / "_batches").glob("*/batch.json"))


# ---- cli.py: the two hunks -----------------------------------------------------------------------------------------

def test_the_command_is_routed_before_the_host_is_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_host(_override: object) -> str:
        raise AssertionError("resolve_host ran before the run branch")

    monkeypatch.setattr(cli, "resolve_host", no_host)
    seen: list[argparse.Namespace] = []
    monkeypatch.setattr("threeds_mcp.runcli.main.run_main", lambda args: seen.append(args) or 7)
    assert cli.main(["run", "testapp/look", "--emulator", "--stop-on-fail"]) == 7
    assert seen[0].targets == ["testapp/look"] and seen[0].stop_on_fail is True and seen[0].command == "run"


def test_run_is_listed_in_the_top_level_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "run" in capsys.readouterr().out.split("positional arguments")[1]
