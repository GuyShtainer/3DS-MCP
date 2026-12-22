"""Phase 2 wiring slice 1: the reasons, the two lane tools, the facade fields, the calibration flags, the policy and the fence."""

from __future__ import annotations

import dataclasses
import re
import typing

import pytest

from tests.test_fence_hook import GOOD, run_hook
from tests.test_wiring_app import CLEARED, wire, write_calibration
from threeds_mcp.calibration import FLAG_NAMES, default_flags, load_calibration
from threeds_mcp.config import state_dir
from threeds_mcp.fence import hook
from threeds_mcp.manifests import parse_manifest, to_facade
from threeds_mcp.manifests.schema import ManifestModel
from threeds_mcp.screens import tools as screen_tools
from threeds_mcp.screens.context import FBI_CONTEXTS
from threeds_mcp.server import deadlines
from threeds_mcp.server.calaccept import record_acceptance
from threeds_mcp.server.facade import ContextFacade, Manifest
from threeds_mcp.server.results import Reason
from threeds_mcp.server.spec import Kind
from threeds_mcp.server.unbuilt import UnbuiltContext

pytestmark = pytest.mark.anyio

PHASE2_REASONS = (
    "CIA_INVALID CIA_ENCRYPTED TITLE_MISMATCH SAVE_IN_TITLE SAVE_MISSING SAVE_TOO_LARGE SAVE_COPY_SHORT APP_RUNNING "
    "FILES_CHANGED NO_ACK NO_GET NOT_FBI NO_LISTENER ANSWERED_NO PARTIAL_TRANSFER NO_PROOF TEMPLATE_MISMATCH "
    "CLOCK_STALE FBI_VERSION NO_PROMPT NO_LAUNCH WRONG_PROCESS NOT_KILL_SAFE NOT_SUSPENDED NOT_QUIET NEEDS_CONFIRM"
).split()


def accept(body: str) -> None:
    write_calibration(body)
    record_acceptance(load_calibration(), state_dir())


# ---------------------------------------------------------------- the reasons
def test_every_reason_of_plan_5_0_is_a_member_with_a_lower_case_value():
    for name in PHASE2_REASONS:
        assert Reason[name].value == name.lower()
    assert len({r.value for r in Reason}) == len(Reason)  # no two members share a value


def test_no_module_looks_a_reason_up_by_name_any_more():
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1] / "threeds_mcp"
    offenders = [str(p) for p in root.rglob("*.py")
                 if re.search(r"getattr\(\s*Reason\b|Reason\.__members__", p.read_text(encoding="utf-8"))]  # fmt: skip
    assert offenders == []


# ---------------------------------------------------------------- the facade
PHASE2_FIELDS = ("kill_safe", "transient", "install_proof", "boot_ms", "quiet_ms", "save_size", "optional_saves",
                 "backup", "save_copy_kib")  # fmt: skip


def test_the_facade_manifest_carries_every_phase_2_field_with_the_schemas_defaults():
    fields = {f.name for f in dataclasses.fields(Manifest)}
    assert set(PHASE2_FIELDS) <= fields
    bare = Manifest("m", "0004000000000001", "MYAPP")
    assert (bare.kill_safe, bare.transient, bare.install_proof, bare.boot_ms, bare.quiet_ms) == (False, (), "fbi_notify", 6000, 0)
    assert (bare.save_size, bare.optional_saves, bare.backup, bare.save_copy_kib) == (0, (), (), 0)


def test_the_facade_manifest_carries_the_probe_fields_with_the_schemas_defaults():
    bare = Manifest("m", "0004000000000001", "MYAPP")
    assert (bare.probe, bare.probe_boot, bare.symbols) == (False, "", ())


def test_to_facade_passes_every_phase_2_field_of_the_model():
    model_fields = {f.name for f in dataclasses.fields(ManifestModel)}
    assert set(PHASE2_FIELDS) <= model_fields
    facade_fields = {f.name for f in dataclasses.fields(Manifest)}
    model = parse_manifest(
        "myapp",
        'title = "T"\ntitle_id = "000400000F3DE7AA"\nprocess_name = "TESTAPP"\nsave_size = 131072\nkill_safe = true\n'
        'saves = ["sdmc:/3ds-mcp/t/a.sav"]\noptional_saves = ["sdmc:/3ds-mcp/t/b.sav"]\nbackup = ["sdmc:/3ds-mcp/t/c.ini"]\n'
        'transient = ["sdmc:/3ds-mcp/t/tmp"]\nsave_copy_kib = 256\ninstall_proof = "build_id"\nboot_ms = 4000\nquiet_ms = 500\n',
    )  # fmt: skip
    made = to_facade(model)
    # Phase 3: the facade ``Manifest`` carries probe / probe_boot / symbols, so nothing the model gives is dropped.
    assert set(made) <= facade_fields
    facade = Manifest(**made)
    assert (facade.kill_safe, facade.save_size, facade.save_copy_kib, facade.install_proof) == (True, 131072, 256, "build_id")
    assert (facade.boot_ms, facade.quiet_ms) == (4000, 500)
    assert facade.optional_saves == ("sdmc:/3ds-mcp/t/b.sav",) and facade.backup == ("sdmc:/3ds-mcp/t/c.ini",)
    assert facade.transient == ("sdmc:/3ds-mcp/t/tmp",)


def test_the_unbuilt_context_has_every_method_of_the_context_facade():
    protocol = {n for n, v in vars(ContextFacade).items() if callable(v) and not n.startswith("_")}
    assert protocol <= {n for n in dir(UnbuiltContext) if not n.startswith("_")}, sorted(
        protocol - set(dir(UnbuiltContext)))  # fmt: skip


def test_the_unbuilt_context_fails_closed_on_the_menu():
    from threeds_mcp.server.results import Refused

    unbuilt = UnbuiltContext()
    with pytest.raises(Refused) as caught:
        unbuilt.require_closed()
    assert caught.value.reason is Reason.MENU_UNPROVEN
    assert unbuilt.settle_menu("guard") is False
    with pytest.raises(Refused) as admitted:
        unbuilt.admit(["A"], "tool")
    assert admitted.value.reason is Reason.MENU_UNPROVEN


# ---------------------------------------------------------------- calibration flags
def test_the_new_flags_exist_and_are_off_by_default():
    for name in ("menu_inert_keys", "vrun_under_menu_pauses", "shot_contexts"):
        assert name in FLAG_NAMES and default_flags()[name].on is False
    state = default_flags()["menu_inert_keys"]
    assert state.keys == () and state.contexts == ()


def test_menu_inert_keys_and_shot_contexts_carry_their_lists(isolated_env):
    write_calibration(
        f'[flags.menu_inert_keys]\non = true\n{CLEARED}\nkeys = ["UP", "DOWN", "UP"]\n'
        f'[flags.shot_contexts]\non = true\n{CLEARED}\ncontexts = ["fbi_main_0", "app:myapp"]\n'
        f"[flags.vrun_under_menu_pauses]\non = true\n{CLEARED}\n"
    )
    cal = load_calibration()
    assert not cal.inert, cal.reason
    assert cal.flag_list("menu_inert_keys") == ("UP", "DOWN") and cal.flag_list("shot_contexts") == ("fbi_main_0", "app:myapp")
    assert cal.flag("vrun_under_menu_pauses")
    described = cal.describe()["flags"]
    assert described["menu_inert_keys"]["keys"] == ["UP", "DOWN"] and described["shot_contexts"]["contexts"] == ["fbi_main_0", "app:myapp"]


@pytest.mark.parametrize("body", [
    'keys = []',  # an inert-keys flag with nothing in it
    'keys = ["NOT_A_BUTTON"]',
    'keys = "UP"',
    'keys = [1]',
    'contexts = ["x"]',  # contexts belong to shot_contexts
])
def test_a_bad_menu_inert_keys_list_makes_the_file_inert(isolated_env, body):
    write_calibration(f"[flags.menu_inert_keys]\non = true\n{CLEARED}\n{body}\n")
    cal = load_calibration()
    assert cal.inert and "menu_inert_keys" in cal.reason


@pytest.mark.parametrize("body", ['contexts = ["Bad Name"]', 'contexts = [3]', 'contexts = "fbi_main_0"', 'keys = ["UP"]'])
def test_a_bad_shot_contexts_list_makes_the_file_inert(isolated_env, body):
    write_calibration(f"[flags.shot_contexts]\non = true\n{CLEARED}\n{body}\n")
    assert load_calibration().inert


def test_shot_contexts_may_stay_empty_and_off_flags_carry_nothing(isolated_env):
    write_calibration(f"[flags.shot_contexts]\non = true\n{CLEARED}\n[flags.menu_inert_keys]\non = false\nkeys = [\"UP\"]\n")
    cal = load_calibration()
    assert not cal.inert and cal.flag_list("shot_contexts") == () and cal.flag_list("menu_inert_keys") == ()


def test_the_wiring_passes_the_flags_to_the_screens_live(isolated_env):
    accept(
        f'[flags.menu_inert_keys]\non = true\n{CLEARED}\nkeys = ["UP"]\n'
        f'[flags.shot_contexts]\non = true\n{CLEARED}\ncontexts = ["fbi_main_0"]\n'
        f"[flags.vrun_under_menu_pauses]\non = true\n{CLEARED}\n"
    )
    wiring, _, _ = wire()
    screens = wiring.console.screens
    assert screens.shot_context_names() == ("test_app", "home", "fbi_main_0")
    tracker = wiring.console.context
    assert tracker._inert_keys() == frozenset({"UP"}) and tracker._frame_ok() is True


def test_with_every_new_flag_off_the_screens_get_nothing(isolated_env):
    write_calibration("")
    wiring, _, _ = wire()
    screens, tracker = wiring.console.screens, wiring.console.context
    assert screens.shot_context_names() == ("test_app", "home")
    assert tracker._inert_keys() is None and tracker._frame_ok() is False


# ---------------------------------------------------------------- n3ds_context
def test_the_context_tool_takes_the_fbi_contexts_of_the_plan():
    allowed = set(typing.get_args(screen_tools.ContextName))
    assert {"test_app", "home", *FBI_CONTEXTS} == allowed


# ---------------------------------------------------------------- the tools
def test_the_two_tools_are_registered_with_the_right_kinds_and_no_flag(isolated_env):
    write_calibration("")
    _, registry, _ = wire()
    specs = {s.name: s for s in registry.active()}
    inspect_spec, copy_spec = specs["n3ds_cia_inspect"], specs["n3ds_save_copy"]
    assert inspect_spec.kind is Kind.LOCAL and inspect_spec.required_flags == () and not inspect_spec.inert_ok
    assert inspect_spec.budget.deadline_s == 5.0
    assert copy_spec.kind is Kind.CONSOLE and copy_spec.required_flags == () and copy_spec.needs_gdb
    assert callable(copy_spec.budget)


def test_without_an_accepted_calibration_neither_tool_is_registered(isolated_env):
    _, registry, _ = wire()  # no calibration file: inert
    assert not {"n3ds_cia_inspect", "n3ds_save_copy"} & set(registry.names())


def test_every_n3ds_tool_is_gated_except_the_known_local_ones(isolated_env):
    write_calibration("")
    _, registry, _ = wire()
    local = {s.name for s in registry.active() if s.kind is Kind.LOCAL}
    assert local == {"n3ds_status", "n3ds_now", "n3ds_stopwatch", "n3ds_release", "n3ds_cia_inspect", "n3ds_job_status", "n3ds_job_cancel", "n3ds_run_diff", "n3ds_stereo_depth", "n3ds_record_video", "n3ds_soak_summary", "n3ds_recipe_check", "n3ds_sitting_consent", "n3ds_show_picture", "n3ds_play_sound", "n3ds_explore_emu", "n3ds_sheet"} | (local & {"n3ds_run_status"})
    assert "n3ds_save_copy" not in local


def test_the_fence_refuses_every_console_tool_in_a_sub_agent_and_allows_cia_inspect(isolated_env):
    write_calibration("")
    _, registry, _ = wire()
    sub = {"agent_id": "a1", "agent_type": "general-purpose"}
    for spec in registry.active():
        payload = {**GOOD, "tool_name": f"mcp__3ds__{spec.name}", **sub}
        code, err = run_hook(payload)
        if spec.name == "n3ds_cia_inspect":
            assert (code, err) == (0, ""), spec.name
        else:
            assert code == 2 and "sub-agent" in err, spec.name
        main_code, _ = run_hook({**GOOD, "tool_name": f"mcp__3ds__{spec.name}"})
        assert main_code == 0, spec.name
    assert any(s.name == "n3ds_save_copy" for s in registry.active())
    assert hook.SUB_AGENT_OK == frozenset({"n3ds_cia_inspect"})


@pytest.mark.parametrize("name", ["n3ds_cia_inspect", "mcp__n3ds_cia_inspect", "mcp____n3ds_cia_inspect",
                                  "mcp__3ds__x__n3ds_cia_inspect", "mcp__3ds__n3ds_cia_inspect2", "n3ds_save_copy"])
def test_only_the_exact_mcp_tool_name_is_exempt_in_a_sub_agent(name):
    code, _ = run_hook({**GOOD, "tool_name": name, "agent_id": "a"})
    assert code == 2


def test_a_sub_agent_with_the_wrong_event_is_still_refused():
    code, _ = run_hook({**GOOD, "tool_name": "mcp__3ds__n3ds_cia_inspect", "agent_id": "a", "hook_event_name": "PostToolUse"})
    assert code == 2


# ---------------------------------------------------------------- the deadline rows
def test_the_save_copy_row_is_a_function_of_size_and_file_count():
    cap = 245760
    assert deadlines.save_copy_deadline_s(0, cap, 0) == deadlines.TRANSFER_DEADLINE_S  # never zero
    assert deadlines.save_copy_deadline_s(cap - 1, cap, 1) == 30.0 + 10.0
    assert deadlines.save_copy_deadline_s(cap, cap, 1) == 60.0 + 10.0  # an exact multiple needs the transfer that proves the end
    assert deadlines.save_copy_deadline_s(cap, cap, 2) == 60.0 + 20.0 == 80.0
    assert deadlines.save_copy_deadline_s(cap + 1, cap, 1) == 60.0 + 10.0
    assert deadlines.save_copy_budget(cap, cap, 1).lease_required_s == 72.0
    assert deadlines.CIA_INSPECT_BUDGET.deadline_s == 5.0 and deadlines.CIA_INSPECT_BUDGET.lease_required_s == 0.0


# ---------------------------------------------------------------- n3ds_context("fbi_main_0"), behaviour (W1)
from tests.fakes.screens import make_screen_rig  # noqa: E402


def _only_fbi_main_0():
    return {"screens_kw": {"shot_contexts": lambda: ("fbi_main_0",)}}


async def test_fbi_main_0_is_refused_while_the_shot_contexts_flag_does_not_list_it(isolated_env):
    rig = make_screen_rig(state_dir())
    text = await rig.text("n3ds_context", name="fbi_main_0")
    assert text.startswith("REFUSED flag_off") and "shot_contexts" in text
    assert rig.guard.confirms == []  # nobody was asked


async def test_fbi_main_0_with_a_yes_sets_the_context_with_the_confirm_provenance(isolated_env):
    rig = make_screen_rig(state_dir(), **_only_fbi_main_0())
    text = await rig.text("n3ds_context", name="fbi_main_0")
    assert text.startswith("OK"), text
    current = rig.screens.context.current()
    assert current.name == "fbi_main_0" and current.how == "confirm"
    assert any("FBI just started" in str(c) for c in rig.guard.confirms)


async def test_fbi_main_0_with_a_no_invalidates_and_refuses(isolated_env):
    rig = make_screen_rig(state_dir(), **_only_fbi_main_0())
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    rig.guard.confirm_answer = False
    text = await rig.text("n3ds_context", name="fbi_main_0")
    assert text.startswith("REFUSED context_unknown"), text
    assert rig.screens.context.current().name != "fbi_main_0"


@pytest.mark.parametrize("name", sorted(set(FBI_CONTEXTS) - {"fbi_main_0"}))
async def test_every_other_fbi_context_cannot_be_set_by_hand(isolated_env, name):
    rig = make_screen_rig(state_dir(), **_only_fbi_main_0())
    text = await rig.text("n3ds_context", name=name)
    assert text.startswith("REFUSED bad_argument") and "fbi_main_0" in text, text
    assert rig.guard.confirms == []


# ---------------------------------------------------------------- the fence clips only for display (W2)
def test_a_long_tool_name_cannot_hide_behind_the_clip(isolated_env):
    long_name = "mcp__3ds__n3ds_press_" + "x" * 300  # clipped to 200 chars it must not read as an allowed name
    clipped_to_allowed = "mcp__3ds__n3ds_cia_inspect" + "y" * 300
    for name in (long_name, clipped_to_allowed, "mcp__" + "s" * 200 + "__n3ds_cia_inspect"):
        code, _ = run_hook({**GOOD, "tool_name": name, "agent_id": "a"})
        assert code == 2, name[:40]
    assert hook._sub_agent_ok("mcp__3ds__n3ds_cia_inspect") is True
    assert hook._sub_agent_ok("mcp__" + "s" * 190 + "__n3ds_cia_inspect") is False  # over MAX_FIELD_CHARS in all
