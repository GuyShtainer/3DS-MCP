"""A3 Lane R: the recipe steps ``reset`` and ``threedsx``, the ``irreversible`` guard, the reset/threedsx pins, the delivered checks and the
tracker's STARTS_APP and host_run rules (docs/rosalina-mcp/A3-RECIPE-STEPS-PLAN.md section 5)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fakes.elfgen import elf
from tests.fakes.netloader import FakeNetloader
from tests.recipe_rf_support import EDGES, MINI
from tests.recipe_runner_kw import bound
from tests.test_c10_scan import Log, git_ok, make_repo
from tests.test_recipe_plan import run_plan
from tests.test_recipe_runner import FakeExec, FakeParent, make
from threeds_mcp.install.hbtools import build_hb_tools
from threeds_mcp.recipes import runner as runner_module
from threeds_mcp.recipes import session as session_module
from threeds_mcp.recipes.runner import Pins
from threeds_mcp.recipes.schema import RecipeError, parse_recipe
from threeds_mcp.recipes.tracker import AppTracker
from threeds_mcp.reset_to import ResetDeps, build_reset_tool
from threeds_mcp.server.results import Reason, Refused, ResultClass, ToolResult, ok, refused

pytestmark = pytest.mark.anyio

NEEDS = MINI.replace("revision = 1", 'revision = 1\nneeds = ["irreversible"]', 1)
NEEDS_F = NEEDS.replace("[build]", '[inputs.f]\nkind = "text"\n[build]', 1)
MINI_F = MINI.replace("[build]", '[inputs.f]\nkind = "text"\n[build]', 1)
RESET = '[[step]]\ndo = "reset"\nprofile = "p1"\n'
THREEDSX = '[[step]]\ndo = "threedsx"\nfile = { input = "f" }\n'


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def parse(text: str):
    return parse_recipe("mini", text.encode())


def invalid(text: str, match: str) -> None:
    with pytest.raises(RecipeError, match=match) as info:
        parse(text)
    assert info.value.code == "invalid"


# ---------------------------------------------------------------- schema
@pytest.mark.parametrize("step", [RESET, THREEDSX])
def test_reset_and_threedsx_need_the_irreversible_declaration(step):
    invalid(MINI_F + step, 'declares needs = \\["irreversible"\\]')
    assert parse(NEEDS_F + step).steps[-1].do in ("reset", "threedsx")


def test_needs_irreversible_alone_parses():
    assert parse(NEEDS).steps


def test_an_unbuilt_plugin_without_needs_still_parses_and_an_unknown_need_is_hidden():
    assert parse(MINI + '[[step]]\ndo = "plugin"\nfile = "x"\n').steps[-1].do == "plugin"  # built comes first (M1)
    with pytest.raises(RecipeError, match="does not have") as info:
        parse(MINI.replace("revision = 1", 'revision = 1\nneeds = ["irreversible2"]', 1))
    assert info.value.code == "hidden"


def test_threedsx_route_gives_the_retired_text():
    invalid(NEEDS_F + THREEDSX + 'route = "hbldr"\n', "always uses route 3dslink")


@pytest.mark.parametrize("args", ['[' + ", ".join(['"a"'] * 17) + ']', '["' + "x" * 129 + '"]', '["café"]'])
def test_threedsx_args_over_the_tool_limits_are_invalid(args):
    invalid(NEEDS_F + THREEDSX + f"args = {args}\n", "args|arg|ASCII")


def test_threedsx_args_at_the_limits_parse():
    text = NEEDS_F + THREEDSX + "args = [" + ", ".join(['"' + "x" * 128 + '"'] * 16) + "]\nstdio = true\n"
    assert parse(text).steps[-1].params["stdio"] is True


def test_a_screen_step_after_a_reset_with_no_new_context_is_invalid():
    shot = '[[step]]\ndo = "screenshot"\n'
    invalid(NEEDS + RESET + shot, "sets no context")
    assert parse(NEEDS + RESET + '[[step]]\ndo = "launch"\n' + shot)


# ---------------------------------------------------------------- plan
def test_reset_maps_to_its_profile_and_the_recipe_app():
    got = run_plan(NEEDS + RESET, "mini")
    assert [(c.tool, dict(c.args)) for c in got.steps[-1].calls] == [("n3ds_reset_to", {"profile": "p1", "app": "testapp"})]


def test_threedsx_maps_to_route_3dslink_with_the_app_and_the_file():
    got = run_plan(NEEDS_F + THREEDSX + 'args = ["a"]\nstdio = true\n', "mini", inputs={"f": "/work/t.3dsx"})
    assert [(c.tool, dict(c.args)) for c in got.steps[-1].calls] == [
        ("n3ds_3dsx_run", {"local_file": "/work/t.3dsx", "route": "3dslink", "app": "testapp", "args": ["a"], "stdio": True})]


def test_a_non_3dsx_input_is_bad_argument_and_the_placeholder_passes():
    with pytest.raises(RecipeError, match=r"must name a \.3dsx") as info:
        run_plan(NEEDS_F + THREEDSX, "mini", inputs={"f": "/work/t.txt"})
    assert info.value.code == "bad_argument"
    assert run_plan(NEEDS_F + THREEDSX, "mini", inputs=None).steps[-1].calls[0].args["local_file"] == "placeholder"
    assert run_plan(NEEDS_F + THREEDSX, "mini", inputs={"f": "/work/T.3DSX"}).steps[-1].calls  # the suffix is case-blind


def test_the_guard_strings_are_exact():
    assert run_plan(NEEDS_F + THREEDSX, "mini", inputs=None).steps[-1].guard_question == \
        "n3ds_3dsx_run asks you to approve in the guard window if the scan finds a reach beyond an ordinary app"
    assert run_plan(NEEDS + RESET, "mini").steps[-1].guard_question == \
        "n3ds_reset_to may ask you to confirm an install (when its profile names a cia)"


@pytest.mark.parametrize("head, step", [(NEEDS, RESET), (NEEDS_F, THREEDSX)])
def test_reset_and_threedsx_are_refused_under_a_live_catch(head, step):
    invalid(head + '[[step]]\ndo = "catch"\n' + step + '[[finally]]\ndo = "catch_end"\n', "end the catch first")


def test_a_threedsx_then_close_then_a_held_read_is_invalid_at_check_time():
    mark = '[[step]]\ndo = "mark"\nlog = "{EDGES}"\n'.replace("{EDGES}", EDGES)
    parse(NEEDS_F + '[[step]]\ndo = "close"\n' + mark)  # without the threedsx the same list is fine
    invalid(NEEDS_F + THREEDSX + '[[step]]\ndo = "close"\n' + mark, "proven closed")


# ---------------------------------------------------------------- the reset tool
PROFILE = 'app = "demo"\n'


def reset_rig(tmp_path: Path, text: str = PROFILE):
    profiles = tmp_path / "profiles"
    profiles.mkdir(exist_ok=True)
    (profiles / "p.toml").write_text(text, encoding="utf-8")
    calls: list[str] = []

    async def any_call(*args: Any, **kw: Any) -> ToolResult:
        calls.append("called")
        return ok("fine")

    async def running(app: str) -> bool:
        calls.append("is_running")
        return False

    deps = ResetDeps(catch_held=lambda: None, is_running=running, reboot=any_call, install=any_call, tree_put=any_call, wait_job=any_call,
                     ls=any_call, rm=any_call, launch=any_call, time_offset=any_call, granted=lambda: [], save=None,
                     profiles_dir=lambda: profiles, state_dir=lambda: tmp_path / "state")  # fmt: skip
    return build_reset_tool(deps), calls


async def test_another_apps_profile_is_refused_bad_argument_with_zero_packets(tmp_path):
    spec, calls = reset_rig(tmp_path)
    with pytest.raises(Refused) as info:
        spec.precheck({"profile": "p", "app": "other"})  # type: ignore[misc]
    assert info.value.reason is Reason.BAD_ARGUMENT
    result = await spec.fn(None, "p", app="other")
    assert (result.cls, result.reason) == (ResultClass.REFUSED, Reason.BAD_ARGUMENT) and calls == []
    spec.precheck({"profile": "p", "app": "demo"})  # type: ignore[misc]


async def test_reset_data_carries_the_profiles_app(tmp_path):
    spec, _ = reset_rig(tmp_path)
    result = await spec.fn(None, "p", app=None)  # no app argument: the data's app can only come from the profile
    assert result.cls is ResultClass.OK and result.data["app"] == "demo"


# ---------------------------------------------------------------- the .3dsx tool
def dsx_rig(tmp_path: Path, port: int, *, repos: dict[str, str], state: Any = None):
    binary = make_repo(tmp_path, image=elf(services=()))
    manifests = SimpleNamespace(names=lambda: list(repos), get=lambda n: SimpleNamespace(repo=repos[n]) if n in repos else None)
    console = SimpleNamespace(manifests=manifests, run=SimpleNamespace(record=[].append))
    session = SimpleNamespace(console=SimpleNamespace(guard=None), marks=[], mark_effect_pending=lambda t: None, clear_effect_pending=lambda: None,
                              time_left_s=lambda: 100.0)
    probe = SimpleNamespace(state=state or _state, press_y=state or _state)
    spec = build_hb_tools(console, probe=probe, host_of=lambda: "127.0.0.1", log=Log(), config_base=lambda: tmp_path, port=port, git=git_ok)[0]
    return spec, session, binary


async def _state(session: Any) -> str:
    return "netloader"


def untouched(fake: FakeNetloader) -> bool:
    fake.thread.join(0.3)
    fake.close()
    fake.thread.join(2)
    return fake.connections == 0


async def test_a_file_outside_the_recipe_apps_repo_is_refused_with_zero_packets(tmp_path, monkeypatch):
    from threeds_mcp.install import scan  # noqa: PLC0415

    fake = FakeNetloader()
    other = tmp_path / "elsewhere"
    other.mkdir()
    touched: list[str] = []

    async def spy_state(session: Any) -> str:
        touched.append("probe")
        return "netloader"

    real_approve = scan.approve

    async def spy_approve(*args: Any, **kw: Any) -> Any:
        touched.append("guard")
        return await real_approve(*args, **kw)

    monkeypatch.setattr(scan, "approve", spy_approve)
    # "other" is listed first and "demo" (the repo that holds the file) second: the app's own repo decides, not the manifest order
    spec, session, binary = dsx_rig(tmp_path, fake.port, repos={"other": str(other), "demo": str(tmp_path)}, state=spy_state)
    wrong = await spec.fn(session, str(binary), route="3dslink", app="other")
    assert (wrong.cls, wrong.reason) == (ResultClass.REFUSED, Reason.BAD_ARGUMENT) and "recipe app's repo" in wrong.text
    unknown = await spec.fn(session, str(binary), route="3dslink", app="nobody")
    assert unknown.reason is Reason.BAD_ARGUMENT and untouched(fake) and touched == []


async def test_the_apps_own_repo_decides_when_manifests_nest(tmp_path):
    fake = FakeNetloader()
    # "outer" is listed first and also holds the file: the first-match rule would have refused the app's own good file
    spec, session, binary = dsx_rig(tmp_path, fake.port, repos={"outer": str(tmp_path.parent), "demo": str(tmp_path)})
    result = await spec.fn(session, str(binary), route="3dslink", app="demo")
    fake.thread.join(5)
    assert result.cls is ResultClass.OK, result.text


async def test_the_ok_data_carries_the_sha256_of_the_sent_bytes(tmp_path):
    import hashlib  # noqa: PLC0415

    fake = FakeNetloader()
    spec, session, binary = dsx_rig(tmp_path, fake.port, repos={"demo": str(tmp_path)})
    result = await spec.fn(session, str(binary), route="3dslink", app="demo")
    fake.thread.join(5)
    assert result.cls is ResultClass.OK and result.data["sha256"] == hashlib.sha256(fake.file).hexdigest()


# ---------------------------------------------------------------- pins
def reset_plan(tmp_path: Path):
    return run_plan(NEEDS + RESET, "mini")


def test_make_pins_pins_the_profile_and_its_cia_and_the_3dsx(tmp_path):
    cia = tmp_path / "a.cia"
    cia.write_bytes(b"cia")
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "p1.toml").write_text(f'app = "testapp"\ncia = "{cia}"\n', encoding="utf-8")
    pins = session_module.make_pins(reset_plan(tmp_path), lambda: tmp_path, lambda: profiles)
    step = next(p.step for p in reset_plan(tmp_path).steps if p.step.do == "reset")
    assert set(pins.step_paths[step.index]) == {str(profiles / "p1.toml"), str(cia)} and set(pins.step_paths[step.index]) <= set(pins.cia)
    dsx = tmp_path / "t.3dsx"
    dsx.write_bytes(b"dsx")
    plan = run_plan(NEEDS_F + THREEDSX, "mini", inputs={"f": str(dsx)})
    pins = session_module.make_pins(plan, lambda: tmp_path, lambda: profiles)
    assert str(dsx) in pins.cia and pins.step_paths[plan.steps[-1].step.index] == (str(dsx),)
    with pytest.raises(runner_module.RunnerRefused):  # an unreadable .3dsx stops the start
        session_module.make_pins(run_plan(NEEDS_F + THREEDSX, "mini", inputs={"f": str(tmp_path / "none.3dsx")}), lambda: tmp_path, lambda: profiles)


def test_an_unreadable_or_symlinked_reset_profile_stops_the_start_with_its_own_words(tmp_path):
    with pytest.raises(runner_module.RunnerRefused, match="reset profile of step .* cannot be read") as info:
        session_module.make_pins(reset_plan(tmp_path), lambda: tmp_path, lambda: tmp_path / "no-profiles")
    assert info.value.reason is Reason.RECIPE_MISMATCH
    real = tmp_path / "real"
    real.mkdir()
    (real / "p1.toml").write_text('app = "testapp"\n', encoding="utf-8")
    links = tmp_path / "links"
    links.mkdir()
    (links / "p1.toml").symlink_to(real / "p1.toml")
    with pytest.raises(runner_module.RunnerRefused, match="symlinked profile is refused"):
        session_module.make_pins(reset_plan(tmp_path), lambda: tmp_path, lambda: links)


def item_of(plan: Any, do: str) -> Any:
    return next(p for p in plan.steps if p.step.do == do)


def pinned_runner(plan: Any, item: Any, paths: tuple[str, ...], *, now: str | None = "h", ex: FakeExec | None = None, **kw: Any) -> runner_module.Runner:
    pins = Pins(cia={p: ("h", "s") for p in paths}, cia_now=lambda p: now, step_paths={item.step.index: paths})
    watch = runner_module.TaintWatch(generation=lambda: 0, faults=lambda: 0)
    return runner_module.Runner(plan, run_id="r", executor=ex or FakeExec(), taint=watch, **bound(plan, pins=pins, **kw))


def test_a_profile_edited_after_start_is_refused_recipe_mismatch():
    plan = run_plan(NEEDS + RESET, "mini")
    item = item_of(plan, "reset")
    rec = pinned_runner(plan, item, ("/p/p1.toml",), now="changed")._precondition(item)
    assert (rec.cls, rec.reason, rec.text) == (ResultClass.REFUSED, Reason.RECIPE_MISMATCH, "the reset profile changed since recipe_start")
    assert pinned_runner(plan, item, ("/p/p1.toml",))._precondition(item) is None
    assert pinned_runner(plan, item, ("/p/p1.toml",), now=None)._precondition(item).reason is Reason.RECIPE_MISMATCH  # unreadable now
    assert pinned_runner(plan, item, ())._precondition(item).reason is Reason.RECIPE_MISMATCH  # unpinned fails closed


def test_a_changed_3dsx_is_refused_recipe_mismatch():
    plan = run_plan(NEEDS_F + THREEDSX, "mini", inputs={"f": "/w/t.3dsx"})
    item = item_of(plan, "threedsx")
    rec = pinned_runner(plan, item, ("/w/t.3dsx",), now="changed")._precondition(item)
    assert (rec.cls, rec.reason, rec.text) == (ResultClass.REFUSED, Reason.RECIPE_MISMATCH, "the .3dsx changed since recipe_start")
    assert pinned_runner(plan, item, ("/w/t.3dsx",))._precondition(item) is None


# ---------------------------------------------------------------- the delivered checks
def test_an_ok_reset_naming_another_app_is_failed_recipe_mismatch():
    plan = run_plan(NEEDS + RESET, "mini")
    run = pinned_runner(plan, item_of(plan, "reset"), ())
    cls, reason, text, _ = run._delivered_reset("reset", {"app": "other"})
    assert (cls, reason, text) == (ResultClass.FAILED, Reason.RECIPE_MISMATCH, "the reset profile is for another app")
    assert run._delivered_reset("reset", {"app": "testapp"})[0] is ResultClass.OK


def test_a_3dsx_answering_another_sha_is_failed_recipe_mismatch():
    plan = run_plan(NEEDS_F + THREEDSX, "mini", inputs={"f": "/w/t.3dsx"})
    item = item_of(plan, "threedsx")
    run = pinned_runner(plan, item, ("/w/t.3dsx",))
    call = item.calls[-1]
    cls, reason, text, _ = run._delivered_3dsx(call, "sent", {"sha256": "zzz"})
    assert (cls, reason, text) == (ResultClass.FAILED, Reason.RECIPE_MISMATCH, "a different .3dsx was sent")
    assert run._delivered_3dsx(call, "sent", {"sha256": "h"})[0] is ResultClass.OK
    assert run._delivered_3dsx(call, "sent", {})[0] is ResultClass.OK  # a result that names none is not judged


async def drain(run: Any) -> None:
    while not (await run.next(FakeParent())).done:
        pass


async def test_an_ok_reset_naming_another_app_ends_failed_through_the_runner():
    plan = run_plan(NEEDS + RESET + '[[finally]]\ndo = "close"\n', "mini")
    ex = FakeExec(n3ds_reset_to=lambda: ok("x", app="other"))
    run = pinned_runner(plan, item_of(plan, "reset"), ("/p/p1.toml",), ex=ex)
    await drain(run)
    rec = next(r for r in run.records if r.do == "reset")
    assert (rec.cls, rec.reason, rec.text) == (ResultClass.FAILED, Reason.RECIPE_MISMATCH, "the reset profile is for another app")
    assert "n3ds_kill" in ex.tools  # the finally still ran


async def test_a_3dsx_answering_another_sha256_ends_failed_through_the_runner():
    plan = run_plan(NEEDS_F + THREEDSX + '[[finally]]\ndo = "close"\n', "mini", inputs={"f": "/w/t.3dsx"})
    ex = FakeExec(n3ds_3dsx_run=lambda: ok("x", sha256="zzz"))
    run = pinned_runner(plan, item_of(plan, "threedsx"), ("/w/t.3dsx",), ex=ex)
    await drain(run)
    rec = next(r for r in run.records if r.do == "threedsx")
    assert (rec.cls, rec.reason, rec.text) == (ResultClass.FAILED, Reason.RECIPE_MISMATCH, "a different .3dsx was sent")


@pytest.mark.parametrize("tool, step", [("n3ds_reset_to", RESET), ("n3ds_3dsx_run", THREEDSX)])
async def test_an_unknown_reset_or_3dsx_stops_unproven_with_no_finally(tool, step):
    """[RG] UNKNOWN latches: the run stops at rule 1 and no finally runs."""
    unknown = ToolResult(ResultClass.UNKNOWN, Reason.LINK_UNSETTLED, "x")
    plan = run_plan(NEEDS_F + step + '[[finally]]\ndo = "close"\n', "mini", inputs={"f": "/w/t.3dsx"})
    ex = FakeExec(**{tool: lambda: unknown})
    watch = runner_module.TaintWatch(generation=lambda: 0, faults=lambda: 0)
    run = runner_module.Runner(plan, run_id="r", executor=ex, taint=watch, **bound(plan))
    await drain(run)
    assert run.stop.rule == 1 and run.verdict()[0] == "UNPROVEN" and "n3ds_kill" not in ex.tools and tool in ex.tools


async def test_a_refused_reset_ends_the_main_list_at_rule_4_and_the_finally_still_runs():
    run, ex, _ = make(NEEDS + RESET + '[[finally]]\ndo = "close"\n', ex=FakeExec(n3ds_reset_to=lambda: refused(Reason.BAD_ARGUMENT, "no")))
    await drain(run)
    assert run.stop.rule == 4 and run.verdict()[0] == "UNPROVEN"


# ---------------------------------------------------------------- the tracker
def after(*steps: tuple, state: str = "unknown") -> AppTracker:
    tr = AppTracker()
    tr.state = state  # type: ignore[assignment]
    for do, cls, sent, *kw in steps:
        tr.after(do, cls, sent, **(kw[0] if kw else {}))
    return tr


def test_reset_with_sent_state_sets_launch_or_input_but_script_and_override_do_not():
    assert after(("reset", "OK", True)).launch_or_input is True
    assert after(("reset", "REFUSED", False)).launch_or_input is False
    assert after(("plugin", "OK", True)).launch_or_input and after(("mod", "FAILED", True)).launch_or_input
    for do in ("script", "override", "ask_human"):
        assert after((do, "OK", True)).launch_or_input is False
    assert after(("reset", "OK", True), state="not_running").state == "unknown"


def test_after_a_threedsx_close_and_processes_absent_leave_the_state_unknown():
    tr = after(("threedsx", "OK", True), ("close", "OK", True), ("processes", "OK", False, {"process_listed": False}),
               ("catch_end", "OK", True, {"killed": True}), ("install", "OK", True))
    assert tr.state == "unknown" and tr.launch_or_input is False and tr.host_run is True
    assert tr.close_skip_reason() != "" and tr.held_refusal("a.log", flag_on=False) != ""
    assert after(("close", "OK", True)).state == "not_running"  # without a threedsx the same steps still prove it
    assert after(("threedsx", "REFUSED", False)).host_run is False  # nothing was sent: not a host run
