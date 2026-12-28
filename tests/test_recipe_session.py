"""K7-3 Part A: the recipe runner's real wiring (``recipes/session.py``). Each test is about one binding and fails when that binding is
left out of ``start_recipe``. Fakes stand in for the store, the guard and the gate; the plan is the real planner over the test specs."""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import pytest

from tests.recipe_rf_support import MINI, TESTAPP_TITLE_ID, flags_of, make_manifest, make_specs, sdk_validator
from tests.test_recipe_runner import FakeExec, FakeParent
from threeds_mcp.recipes import session
from threeds_mcp.recipes.loader import LoadedRecipe
from threeds_mcp.recipes.plan import plan as make_plan
from threeds_mcp.recipes.plan import tool_parameters
from threeds_mcp.recipes.runner import RunnerRefused, TaintWatch
from threeds_mcp.recipes.schema import RecipeError, parse_recipe
from threeds_mcp.run.tags import Tag
from threeds_mcp.server.facade import ConfirmResult, RunInfo
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio

NAME = "mini"
FLAGS = flags_of("gdb_attach", "probe_files", "vrun_titles", "gdb_kill")


class FakeStore:
    def __init__(self, folder: Path, log: list[str]) -> None:
        self.folder, self.log = folder, log
        self.started: list[tuple[str, str]] = []
        self.ended: list[tuple[str, str, str | None, str]] = []

    def start(self, label: str, *, owner: str = "") -> RunInfo:
        self.log.append("store.start")
        self.started.append((label, owner))
        self.folder.mkdir(parents=True, exist_ok=True)
        return RunInfo(str(self.folder), label, "now", owner=owner)

    def end(self, verdict: str, note: str = "", *, latched: str | None = None, owner: str = "") -> RunInfo:
        self.ended.append((verdict, note, latched, owner))
        return RunInfo(str(self.folder), "x", "now", verdict, owner)

    def current(self) -> RunInfo | None:
        return None if self.ended or not self.started else RunInfo(str(self.folder), self.started[-1][0], "now", owner=self.started[-1][1])

    def pass_refusal(self, latched: str | None) -> str | None:
        return f"refused: {latched}" if latched else None

    def integrity(self) -> dict[str, Any]:
        return {"ok": True, "verified": 7, "marker": "fake-store"}


class FakeGuard:
    def __init__(self, yes: bool = True) -> None:
        self.asked: list[tuple[str, str, float | None]] = []
        self.yes = yes

    async def confirm(self, question: str, tool: str, timeout_s: float | None = None) -> ConfirmResult:
        self.asked.append((question, tool, timeout_s))
        return ConfirmResult(self.yes, "" if self.yes else "no")


class FakeEffects:
    def __init__(self, log: list[str]) -> None:
        self.log, self.live, self.tag_list = log, ["break_any in testapp"], ["note_a"]
        self.cleared: list[str] = []

    def clear_run(self, console_id: str) -> None:
        self.log.append("effects.clear_run")
        self.cleared.append(console_id)

    def left_on(self, console_id: str) -> list[str]:
        return list(self.live)

    def tags(self, console_id: str) -> list[str]:
        return list(self.tag_list)


class FakeManifests:
    def __init__(self) -> None:
        self.value = make_manifest()
        self.digest_value = "d-1"

    def get(self, name: str):
        return self.value if self.value is not None and name == self.value.name else None

    def digest(self, name: str) -> str | None:
        return self.digest_value

    def widening_digest(self, name: str) -> str | None:
        return "w-1"


class Rig:
    def __init__(self, tmp_path: Path, text: str = MINI, inputs: dict[str, str] | None = None) -> None:
        self.log: list[str] = []
        self.store = FakeStore(tmp_path / "run1", self.log)
        self.guard = FakeGuard()
        self.effects = FakeEffects(self.log)
        self.manifests = FakeManifests()
        self.latch: str | None = None
        self.gen = 0
        self.faults = 0
        self.session_state: str | None = None  # None: no catch session; else "running" / "stopped"
        self.arming = types.SimpleNamespace(left_on=False)
        self.overrides = ["pause"]
        self.in_flight = 0
        specs = make_specs()
        self.specs = specs
        calibration = types.SimpleNamespace(flag=FLAGS, digest="cal-1")
        self.console = types.SimpleNamespace(guard=self.guard, manifests=self.manifests, run=self.store, calibration=calibration)
        gate = types.SimpleNamespace(
            console_id="c1", latch_reason=lambda: self.latch, lock=types.SimpleNamespace(generation=0), observer_faults=0,
            add_observer=lambda fn: (lambda: None), run_step=None)
        gate.in_flight = 0
        self.gate = gate
        registry = types.SimpleNamespace(active=lambda: list(specs.values()), validate_args=sdk_validator(), parameters=tool_parameters,
                                         selection=types.SimpleNamespace(group="all"))
        rig = self

        class Client:
            catch_session = property(lambda _self: rig._session())  # noqa: SLF001

        client = self.client = Client()
        self.services = session.RecipeServices(self.console, gate, registry, self.effects, self.arming, client, lambda: list(self.overrides),
                                               lambda: tmp_path / "templates")
        recipe = parse_recipe(NAME, text.encode(), log_read_running=False)
        self.inputs = inputs or {}
        self.plan = make_plan(recipe, self.manifests.value, specs, set(specs), sdk_validator(), FLAGS, self.inputs,
                              digest="d-1", widening_digest="w-1", parameters=tool_parameters)  # fmt: skip
        self.loaded = LoadedRecipe("testapp", NAME, "repo", "/x/mini.toml", recipe, text.encode(), recipe.sha256)
        self.watch = TaintWatch(generation=lambda: self.gen, faults=lambda: self.faults)

    def _session(self):
        if self.session_state is None:
            return None
        return types.SimpleNamespace(ended=None, state=self.session_state, name="testapp")

    def start(self, **kw: Any):
        return session.start_recipe(self.services, self.plan, self.loaded, self.inputs, run_id="r1", watch=self.watch, **kw)


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


# ---- start evidence --------------------------------------------------------------------------------------------------
def test_start_writes_the_header_the_toml_copy_and_the_sha_file(rig):
    runner = rig.start()
    folder = Path(rig.store.folder) / "recipe"
    header = json.loads((folder / "header.json").read_text())
    assert header["recipe"] == "testapp/mini" and header["manifest"] == "testapp" and header["digest"] == "d-1"
    assert header["widening_digest"] == "w-1" and header["calibration_digest"] == "cal-1" and header["console_id"] == "c1"
    assert header["flags"]["gdb_attach"] is True and header["flags"]["camera"] is False
    assert (folder / "mini.toml").read_bytes() == rig.loaded.data
    assert (folder / "recipe.sha256").read_text().startswith(rig.loaded.sha256)
    assert runner.folder == Path(rig.store.folder)


def test_a_failed_header_write_ends_the_run_unproven_and_refuses(rig, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("disk")

    monkeypatch.setattr(session.run_evidence, "write_evidence", boom)
    with pytest.raises(RunnerRefused) as info:
        rig.start()
    assert info.value.reason is Reason.INTERNAL and rig.store.ended[0][0] == "UNPROVEN" and rig.store.ended[0][3] == "recipe"


# ---- the store -------------------------------------------------------------------------------------------------------
def test_the_run_opens_with_the_recipe_owner_and_the_ledger_is_cleared_once_the_open_succeeded(rig):
    rig.start()
    assert rig.store.started == [("recipe-testapp-mini", "recipe")]
    assert rig.log == ["store.start", "effects.clear_run"] and rig.effects.cleared == ["c1"]


async def test_end_passes_the_stores_pass_refusal_so_a_latched_pass_ends_unproven(tmp_path):
    rig = Rig(tmp_path)
    rig.effects.live, rig.overrides = [], []  # nothing left on: the verdict would be PASS but for the latch
    runner = rig.start()
    runner._exec = FakeExec()  # noqa: SLF001 - the real executor needs the gate; this test is about the end
    parent = FakeParent()
    while not (await runner.next(parent)).done:
        pass
    rig.latch = "latched-x"
    out = await session.end_recipe(rig.services, runner)
    assert out.verdict == "UNPROVEN" and "refused: latched-x" in out.reason
    assert rig.store.ended[-1][0] == "UNPROVEN" and rig.store.ended[-1][2] == "latched-x" and rig.store.ended[-1][3] == "recipe"


async def test_end_reads_the_gates_in_flight_count_live(tmp_path):
    rig = Rig(tmp_path)
    runner = rig.start()
    rig.gate.in_flight = 1  # a call entered after the start: the callable is read at the end
    with pytest.raises(RunnerRefused) as info:
        await session.end_recipe(rig.services, runner)
    assert info.value.reason is Reason.BUSY


# ---- the hooks -------------------------------------------------------------------------------------------------------
def test_meta_integrity_and_results_context_are_bound(rig):
    runner = rig.start()
    assert runner.meta["recipe"] == "testapp/mini" and runner.meta["revision"] == 1 and runner.meta["recipe_sha256"] == rig.loaded.sha256
    assert runner.summary("UNPROVEN", "x")["integrity"]["marker"] == "fake-store"
    assert runner._results_ctx().route == "recipe" and runner._results_ctx().elapsed_s is not None  # noqa: SLF001


def test_the_state_check_refuses_while_the_latch_is_set(rig):
    runner = rig.start()
    assert runner._state_check() is None  # noqa: SLF001
    rig.latch = "unknown_call"
    reason, text = runner._state_check()  # noqa: SLF001
    assert reason is Reason.LATCH_SET and "unknown_call" in text


async def test_ask_goes_to_the_guard_with_the_step_timeout_and_the_next_tool(rig):
    runner = rig.start()
    assert await runner._ask("Is it on?", 45.0) == (True, "")  # noqa: SLF001
    assert rig.guard.asked == [("Is it on?", "n3ds_recipe_next", 45.0)]
    rig.guard.yes = False
    assert await runner._ask("again?", 20.0) == (False, "no")  # noqa: SLF001


def test_the_process_name_comes_from_the_manifest(rig):
    assert rig.start().process_name == "0MCPTEST"


def test_digest_now_reads_the_accepted_manifests_digest(rig):
    runner = rig.start()
    assert runner._digest_now() == "d-1"  # noqa: SLF001
    rig.manifests.digest_value = "d-2"
    assert runner._digest_now() == "d-2"  # noqa: SLF001


def test_ledger_tags_overrides_and_left_on_read_the_live_state(rig):
    runner = rig.start()
    assert runner._ledger_tags() == ["note_a"] and runner.overrides_left() == ["pause"]  # noqa: SLF001
    assert runner._left_cb() == ["break_any in testapp"]  # noqa: SLF001
    rig.arming.left_on = True
    assert runner._left_cb() == ["break_any in testapp", session.CATCH_LEFT_DISARM]  # noqa: SLF001


def test_emulator_false_adds_no_emulator_tag_and_true_adds_it(tmp_path):
    first = Rig(tmp_path / "a")
    assert Tag.EMULATOR not in first.start().tags
    second = Rig(tmp_path / "b")
    second.services.emulator = True
    assert Tag.EMULATOR in second.start().tags


async def test_catch_state_reads_the_session_then_the_runners_own_tracker(rig):
    runner = rig.start()
    assert await runner._catch_state() == "none"  # noqa: SLF001
    runner._catch_sent = True  # noqa: SLF001
    assert await runner._catch_state() == "running"  # noqa: SLF001
    runner._catch_sent = False  # noqa: SLF001
    rig.session_state = "stopped"
    assert await runner._catch_state() == "stopped"  # noqa: SLF001
    rig.session_state = "running"
    assert await runner._catch_state() == "running"  # noqa: SLF001


def test_start_recipe_binds_the_touch_to_the_clients_live_catch_session(rig):
    """K23 review S6: a refactor that drops ``touch_catch`` (or points it elsewhere) loses rev2 B1's fix: the catch ends idle mid-soak."""
    touched: list[str] = []
    runner = rig.start()  # no catch yet (a live one refuses the start)
    rig.session_state = "running"
    rig._session = lambda: types.SimpleNamespace(ended=None, state="running", name="testapp", touch=lambda: touched.append("t") or True)  # type: ignore[method-assign]
    assert runner._touch_catch is not None and runner._touch_catch() is True  # noqa: SLF001
    assert touched == ["t"]
    rig.session_state = None
    rig._session = lambda: None  # type: ignore[method-assign]
    assert runner._touch_catch() is False  # noqa: SLF001  # no session: nothing to touch, nothing started


@pytest.mark.parametrize(("state", "reason"), [("running", Reason.CATCH_LIVE), ("stopped", Reason.CATCH_STOPPED)])
def test_a_live_catch_refuses_the_start_and_opens_nothing(rig, state, reason):
    rig.session_state = state
    with pytest.raises(RunnerRefused) as info:
        rig.start()
    assert info.value.reason is reason and rig.store.started == [] and rig.log == []


def test_an_in_flight_call_refuses_the_start_with_busy(rig):
    rig.gate.in_flight = 1
    with pytest.raises(RunnerRefused) as info:
        rig.start()
    assert info.value.reason is Reason.BUSY and rig.store.started == []


def test_build_input_is_the_value_of_the_input_the_recipe_names(tmp_path):
    text = MINI.replace('expect = "none"', 'expect = "input"\ninput = "build_id"') + '[inputs.build_id]\nkind = "build_id"\n'
    rig = Rig(tmp_path, text, {"build_id": "20261102-abc"})
    assert rig.start().build_input == "20261102-abc"
    assert Rig(tmp_path / "n").start().build_input is None


# ---- pins ------------------------------------------------------------------------------------------------------------
def pinned_rig(tmp_path: Path, make_files: bool = True) -> Rig:
    cia = tmp_path / "app.cia"
    templates = tmp_path / "templates"
    if make_files:
        cia.write_bytes(b"cia bytes")
        templates.mkdir()
        (templates / "title_screen.png").write_bytes(b"png")
        (templates / "title_screen.json").write_text("{}")
    text = MINI.replace("[[step]]\ndo = \"launch\"", '[inputs.cia]\nkind = "cia"\n\n[[step]]\ndo = "launch"', 1)
    text += '[[step]]\ndo = "install"\npath = { input = "cia" }\n[[step]]\ndo = "expect_screen"\ntemplate = "title_screen"\n'
    return Rig(tmp_path, text, {"cia": str(cia)})


def test_the_cia_and_the_template_are_pinned_at_start_and_rehashed_on_demand(tmp_path):
    rig = pinned_rig(tmp_path)
    runner = rig.start()
    cia = str(tmp_path / "app.cia")
    assert set(runner.pins.cia) == {cia} and set(runner.pins.templates) == {"title_screen"}
    assert runner.pins.cia_now(cia) == runner.pins.cia[cia][0]
    (tmp_path / "app.cia").write_bytes(b"other")
    assert runner.pins.cia_now(cia) != runner.pins.cia[cia][0]
    (tmp_path / "templates" / "title_screen.json").write_text('{"a": 1}')
    assert runner.pins.template_now("title_screen") != runner.pins.templates["title_screen"]
    header = json.loads((Path(rig.store.folder) / "recipe" / "header.json").read_text())
    assert header["pins"]["cia"][cia]["sha1"] == runner.pins.cia[cia][1]


def test_a_cia_or_template_that_cannot_be_read_refuses_the_start_and_opens_nothing(tmp_path):
    rig = pinned_rig(tmp_path, make_files=False)
    with pytest.raises(RunnerRefused) as info:
        rig.start()
    assert info.value.reason is Reason.RECIPE_MISMATCH and rig.store.started == []


# ---- finally_check ---------------------------------------------------------------------------------------------------
def test_finally_check_plans_again_against_the_manifest_as_it_is_now(tmp_path):
    rig = Rig(tmp_path, MINI + '[[finally]]\ndo = "close"\n')
    runner = rig.start()
    item = next(p for p in rig.plan.final_steps)
    assert runner._finally_check(item) is None  # noqa: SLF001
    rig.manifests.value = make_manifest(title_id="000400000F3DE799")
    why = runner._finally_check(item)  # noqa: SLF001
    assert why is not None and "title_id" in why
    rig.manifests.value = None
    assert "no longer accepted" in runner._finally_check(item)  # noqa: SLF001
    rig.manifests.value = make_manifest()


# ---- the reason mapping ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("code", "reason"), [
    ("invalid", Reason.RECIPE_INVALID), ("mismatch", Reason.RECIPE_MISMATCH), ("hidden", Reason.RECIPE_HIDDEN),
    ("bad_argument", Reason.BAD_ARGUMENT), ("flag_off", Reason.FLAG_OFF), ("ambiguous", Reason.RECIPE_INVALID),
    ("unreadable", Reason.RECIPE_INVALID)])  # fmt: skip
def test_every_recipe_error_code_has_its_reason(code, reason):
    assert session.reason_for(RecipeError(code, "x")) is reason


def test_start_recipe_pins_the_reset_profile_from_the_services_profiles_folder(tmp_path):
    from tests.test_recipe_a3_r import NEEDS, RESET  # noqa: PLC0415

    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "p1.toml").write_text('app = "testapp"\n', encoding="utf-8")
    rig = Rig(tmp_path, NEEDS + RESET)
    rig.services.profiles = lambda: profiles
    runner = rig.start()
    assert runner.pins is not None and list(runner.pins.step_paths.values()) == [(str(profiles / "p1.toml"),)]
    other = Rig(tmp_path / "o", NEEDS + RESET)
    other.services.profiles = lambda: tmp_path  # the wrong folder: nothing to pin, the start is refused with its own words
    with pytest.raises(RunnerRefused, match="cannot be read to pin it"):
        other.start()
