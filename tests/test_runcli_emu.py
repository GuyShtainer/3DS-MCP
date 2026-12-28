"""T12, T17, T11b (B4 plan section 6): emulator mode of ``3ds-mcp run``, on fakes only (no emulator, no console, no guard)."""

from __future__ import annotations

import logging
import socket
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_emu_vs_hw import FakeHarness, plan_of
from threeds_mcp.config import state_dir
from threeds_mcp.recipes.backend_emu import EmulatorUnavailable
from threeds_mcp.recipes.emu_bind import EmuBuild
from threeds_mcp.recipes.loader import LoadEntry
from threeds_mcp.runcli.codes import Verdict
from threeds_mcp.runcli.emu import make_folder, run_emulator_cli
from threeds_mcp.runcli.exitcode import exit_code
from threeds_mcp.runcli.report import write_junit, write_markdown
from threeds_mcp.runcli.scrub import Scrub
from threeds_mcp.runcli.select import Selected
from threeds_mcp.screens.video import heavy_lock
from threeds_mcp.server.results import Reason, refused

HOST = "host-secret.example"
SLUG = "secretslug"
ADDR = "10.9.8.7"  # planted fake value the scrubber must remove; public-check: allow
PATH = "/Volumes/vault/private/stuff.bin"
BUILD = EmuBuild(Path("/nonexistent/app.3dsx"), None, "0123456789abcdef0123")


def pick(name: str, source: str = "repo") -> Selected:
    entry = LoadEntry("app", name, source, "", "ok")
    return Selected(entry, SimpleNamespace(), f"app/{name}" if source == "repo" else "local/ab12cd34")


class Harness(FakeHarness):
    """A fake that can raise at its first screenshot."""

    def __init__(self, *, boom: Exception | None = None) -> None:
        super().__init__()
        self.boom = boom

    def screens(self):
        if self.boom is not None:
            raise self.boom
        return super().screens()


def run(tmp_path: Path, items: list[Selected], factory: Callable[..., Any], **kw: Any):
    kw.setdefault("resolve", lambda recipe, inputs: plan_of())
    kw.setdefault("busy", lambda: None)
    kw.setdefault("lock_dir", tmp_path / "state")
    return run_emulator_cli(items, kw.pop("inputs", {}), tmp_path / "runs", kw.pop("build", BUILD), kw.pop("environ", {}),
                            factory=factory, **kw)  # fmt: skip


def outcome_code(outcomes, *, allow: bool = False) -> int:
    return exit_code(outcomes, allow_unproven=allow, fail_on_diff=False, refused_before_run=False, runner_error=False, interrupted=False)


def test_a_run_with_a_skipped_step_is_unproven_and_keeps_its_skipped_ids(tmp_path):
    [first] = run(tmp_path, [pick("one")], lambda host, recipe, args: Harness())
    assert first.verdict is Verdict.UNPROVEN and first.skipped and first.key == "app/one"
    assert first.run_private.startswith("emu-") and first.run_public == first.run_private
    assert first.build == "0123456789ab" and first.seconds >= 0
    assert (tmp_path / "runs" / first.run_private / "results.json").is_file()
    assert (outcome_code([first]), outcome_code([first], allow=True)) == (5, 0)


def test_t12_emulator_mode_opens_no_socket_and_takes_no_machine_lock(tmp_path, monkeypatch):
    def forbid(*_a: object, **_k: object) -> None:
        raise AssertionError("emulator mode touched a socket")

    for name in ("connect", "connect_ex", "sendto", "sendmsg"):
        monkeypatch.setattr(socket.socket, name, forbid)
    outcomes = run(tmp_path, [pick("one"), pick("two")], lambda host, recipe, args: Harness())
    assert [o.verdict for o in outcomes] == [Verdict.UNPROVEN, Verdict.UNPROVEN]
    state = tmp_path / "state"
    assert not (state / "console.lock").exists()
    assert {p.name for p in state.rglob("*") if p.is_file()} <= {"heavy.lock"}


def test_each_recipe_gets_its_own_folder_even_in_the_same_millisecond(tmp_path):
    outcomes = run(tmp_path, [pick("one"), pick("two"), pick("three")], lambda h, r, a: Harness(), clock=lambda: 1234.5)
    assert [o.run_private for o in outcomes] == ["emu-1234500", "emu-1234500-2", "emu-1234500-3"]
    assert make_folder(tmp_path / "runs", lambda: 1234.5).name == "emu-1234500-4"


def test_a_non_repo_recipe_run_is_named_local_run_n_in_public(tmp_path):
    outcomes = run(tmp_path, [pick("a", "state"), pick("b"), pick("c", "state")], lambda h, r, a: Harness())
    assert [o.run_public for o in outcomes][0] == "local-run-1" and outcomes[2].run_public == "local-run-2"
    assert outcomes[1].run_public == outcomes[1].run_private
    assert outcomes[0].run_private.startswith("emu-")


def test_t17_a_factory_that_is_unavailable_gives_not_run_exit_4_for_every_recipe(tmp_path):
    def gone(host: str, recipe: str, args: object) -> Harness:
        raise EmulatorUnavailable(f"no harness on {HOST} at {ADDR}")

    outcomes = run(tmp_path, [pick("one"), pick("two")], gone)
    assert [(o.verdict, o.cause) for o in outcomes] == [(Verdict.NOT_RUN, "emulator"), (Verdict.NOT_RUN, "emulator")]
    assert outcomes[0].reason == "emulator_unavailable"
    assert (outcome_code(outcomes), outcome_code(outcomes, allow=True)) == (4, 4)
    assert not (tmp_path / "runs").exists() or not list((tmp_path / "runs").glob("emu-*"))


def test_t17_the_real_run_emulator_maps_an_unavailable_step_to_not_run_whatever_its_verdict(tmp_path):
    calls: list[str] = []

    def factory(host: str, recipe: str, args: object) -> Harness:
        calls.append(recipe)
        return Harness(boom=EmulatorUnavailable(f"lost {HOST}"))

    outcomes = run(tmp_path, [pick("one"), pick("two")], factory)
    first, second = outcomes
    assert (first.verdict, first.cause, first.reason) == (Verdict.NOT_RUN, "emulator", "emulator_unavailable")
    assert first.step >= 0 and first.run_private.startswith("emu-")
    assert (second.verdict, second.cause) == (Verdict.NOT_RUN, "emulator") and second.run_private == ""
    assert calls == ["app/one"]  # the second recipe never reached its factory
    assert (outcome_code(outcomes), outcome_code(outcomes, allow=True)) == (4, 4)


def test_t17_skipped_steps_alone_give_5_or_0_with_the_flag(tmp_path):
    outcomes = run(tmp_path, [pick("one")], lambda h, r, a: Harness())
    assert (outcome_code(outcomes), outcome_code(outcomes, allow=True)) == (5, 0)


def test_a_failed_step_is_fail_and_stop_on_fail_leaves_the_rest_not_run(tmp_path):
    def failing(host: str, recipe: str, args: object) -> Harness:
        return Harness(boom=RuntimeError("the harness broke"))

    both = run(tmp_path, [pick("one"), pick("two")], failing)
    assert [o.verdict for o in both] == [Verdict.FAIL, Verdict.FAIL] and both[0].step >= 0
    stopped = run(tmp_path, [pick("one"), pick("two")], failing, stop_on_fail=True)
    assert [o.verdict for o in stopped] == [Verdict.FAIL, Verdict.NOT_RUN] and stopped[1].cause == "stopped"
    assert outcome_code(stopped) == 1


def test_a_busy_mac_gives_not_run_busy_and_the_factory_is_never_asked(tmp_path):
    asked: list[str] = []
    outcomes = run(tmp_path, [pick("one")], lambda h, r, a: asked.append(r), busy=lambda: "pytest is running")
    assert [(o.verdict, o.cause, o.reason) for o in outcomes] == [(Verdict.NOT_RUN, "busy", "mac_busy")] and asked == []
    assert outcome_code(outcomes) == 4


def test_the_heavy_lock_is_taken_for_the_batch_and_released_after(tmp_path):
    state = tmp_path / "state"
    inside: list[object] = []

    def factory(host: str, recipe: str, args: object) -> Harness:
        with pytest.raises(Exception, match="heavy job") as info, heavy_lock(state, "other"):
            pass
        inside.append(info.value)
        return Harness()

    run(tmp_path, [pick("one")], factory)
    assert inside
    with heavy_lock(state, "after"):
        pass


def test_no_build_or_a_bad_host_runs_nothing(tmp_path):
    def never(host: str, recipe: str, args: object) -> Harness:
        raise AssertionError("asked for a harness")

    assert [(o.cause) for o in run(tmp_path, [pick("one")], never, build=None)] == ["build"]
    bad = run(tmp_path, [pick("one")], never, environ={"EMU_HOST": "elsewhere"})
    assert [(o.verdict, o.cause) for o in bad] == [(Verdict.NOT_RUN, "host")]


def test_a_recipe_that_cannot_be_planned_stops_the_whole_batch_before_any_run(tmp_path):
    def resolve(recipe: str, inputs: object):
        return refused(Reason.RECIPE_MISMATCH, "no accepted manifest") if recipe.endswith("two") else plan_of()

    def never(host: str, recipe: str, args: object) -> Harness:
        raise AssertionError("asked for a harness")

    outcomes = run(tmp_path, [pick("one"), pick("two")], never, resolve=resolve)
    assert [(o.verdict, o.cause, o.reason) for o in outcomes] == [(Verdict.NOT_RUN, "plan", ""), (Verdict.NOT_RUN, "plan", "recipe_mismatch")]
    assert not (tmp_path / "runs").exists()


def test_the_real_planner_takes_a_manifest_nobody_accepted_and_the_outcome_says_so(tmp_path):
    look = Selected(LoadEntry("testapp", "look", "repo", "", "ok"), SimpleNamespace(), "testapp/look")
    outcomes = run_emulator_cli([look], {}, tmp_path / "runs", BUILD, {}, factory=lambda h, r, a: Harness(), busy=lambda: None,
                                lock_dir=tmp_path / "state")  # fmt: skip
    assert outcomes[0].verdict is not Verdict.NOT_RUN and outcomes[0].unaccepted, outcomes
    assert not (state_dir() / "manifests-accepted.json").exists()


def test_inputs_reach_the_planner_and_the_factory(tmp_path):
    seen: list[tuple[str, dict[str, str]]] = []

    def resolve(recipe: str, inputs: dict[str, str]):
        seen.append(("plan", dict(inputs)))
        return plan_of()

    def factory(host: str, recipe: str, args: dict[str, str]) -> Harness:
        seen.append(("factory", dict(args)))
        return Harness()

    run(tmp_path, [pick("one")], factory, resolve=resolve, inputs={"k": "v"})
    assert seen == [("plan", {"k": "v"}), ("factory", {"k": "v"})]


def test_a_batch_gives_each_recipe_its_own_inputs_and_still_refuses_an_unknown_one(tmp_path):
    from threeds_mcp.manifests.registry import default_recipes_dir
    from threeds_mcp.recipes.loader import RecipeLoader
    from threeds_mcp.runcli.select import select

    both = select(RecipeLoader(default_recipes_dir(), tmp_path / "none"), ["testapp/look", "testapp/smoke"])
    seen: dict[str, dict[str, str]] = {}

    def go(inputs: dict[str, str]):
        return run_emulator_cli(both, inputs, tmp_path / "runs", BUILD, {}, busy=lambda: None, lock_dir=tmp_path / "state",
                                factory=lambda h, r, a: seen.update({r: dict(a)}) or Harness())  # fmt: skip

    given = {"cia": "a.cia", "build_id": "0123456789ab+kit"}
    assert Verdict.NOT_RUN not in {o.verdict for o in go(given)}
    assert seen == {"testapp/look": {}, "testapp/smoke": given}
    assert {(o.verdict, o.cause, o.reason) for o in go(given | {"typo": "1"})} == {(Verdict.NOT_RUN, "plan", "bad_argument")}


def test_t11b_planted_secrets_never_reach_stdout_stderr_logs_or_reports(tmp_path, capsys, caplog):
    caplog.set_level(logging.DEBUG)

    def gone(host: str, recipe: str, args: object) -> Harness:
        raise EmulatorUnavailable(f"no harness on {HOST} at {ADDR} in {PATH} for {SLUG}")

    def broke(host: str, recipe: str, args: object) -> Harness:
        return Harness(boom=RuntimeError(f"{SLUG} died at {ADDR} reading {PATH} on {HOST}"))

    outcomes = run(tmp_path / "a", [pick("one", "state")], gone) + run(tmp_path / "b", [pick("two"), pick("three", "state")], broke)
    for planted in (HOST, ADDR, PATH, "vault", SLUG):  # the module itself never carries a raw harness error, before any scrub
        assert planted not in repr(outcomes), planted
    scrub = Scrub(host=HOST, console_id="console-secret-1", known=[SLUG])
    junit, md = tmp_path / "r.xml", tmp_path / "r.md"
    write_junit(junit, outcomes, scrub, mode="emulator")
    write_markdown(md, outcomes, scrub, mode="emulator", batch_id="20261215T000000Z-emulator", exit_code=1)
    seen = capsys.readouterr()
    everything = seen.out + seen.err + caplog.text + junit.read_text(encoding="utf-8") + md.read_text(encoding="utf-8")
    for planted in (HOST, ADDR, PATH, "vault", SLUG):
        assert planted not in everything, planted
    assert all(o.verdict in (Verdict.NOT_RUN, Verdict.FAIL) for o in outcomes)
