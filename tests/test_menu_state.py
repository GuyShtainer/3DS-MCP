"""Lane B1: the deferred menu state of the context tracker (PLAN 3.1) and the gate's origin plumbing."""

import pytest

from tests.fakes.context import FakeContext
from tests.server_helpers import PRESS, build
from threeds_mcp.screens.context import (
    A_ROLE,
    FBI_CONTEXTS,
    FBI_DONE,
    FBI_INSTALL_PROMPT,
    FBI_LAUNCH_PROMPT,
    FBI_MAIN_0,
    FBI_MAIN_6,
    FBI_MAIN_11,
    FBI_RECEIVE_URLS,
    FBI_REMOTE_INSTALL_0,
    FBI_TITLE_ACTION,
    FBI_TITLES,
    FTPD,
    HOME,
    HOME_CLOSE_PROMPT,
    NO_APP,
    SETTABLE,
    TEST_APP,
    UNKNOWN,
    ContextTracker,
    app_context,
    is_context_name,
)
from threeds_mcp.script import Step
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.facade import ContextState
from threeds_mcp.server.results import Reason, Refused, Unknown, ok
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio

COMBO = ("L", "Y")
INERT = frozenset({"L", "Y"})


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        self.t += 1.0
        return self.t


def tracker(*, menu="deferred", inert=INERT, frame_ok=False) -> ContextTracker:
    return ContextTracker(Clock(), lambda: True, menu_initial=menu, inert_keys=lambda: inert, new_process_frame_ok=lambda: frame_ok)


def refused(t, buttons, origin):
    with pytest.raises(Refused) as caught:
        t.admit(buttons, origin)
    assert caught.value.reason is Reason.MENU_UNPROVEN


def clear_a_probe(t, *, context=FBI_MAIN_11, bmp=False):
    """expect(context), a matched mark, a lone A with origin a_probe, and its A-probe result."""
    t.expect(context)
    t.note_template(context, "tpl", True)
    t.admit(["A"], "a_probe")
    t.note_input(["A"], "a_probe")
    t.note_aprobe(bmp)


# ---- start state and the closed menu -----------------------------------------------------------------------------
def test_a_new_tracker_starts_deferred():
    t = ContextTracker(Clock())
    assert t.menu().state == "deferred" and t.menu().reason == "start"


def test_menu_initial_closed_is_for_fixtures():
    assert tracker(menu="closed").menu().state == "closed"


@pytest.mark.parametrize("buttons", [["UP"], ["HOME"], ["START"], ["A", "B"], ["TOUCH"], ["L", "R"]])
@pytest.mark.parametrize("origin", ["tool", "macro", "a_probe"])
def test_a_closed_menu_admits_everything(buttons, origin):
    tracker(menu="closed").admit(buttons, origin)


# ---- row (e): no input at all ------------------------------------------------------------------------------------
@pytest.mark.parametrize("origin", ["tool", "macro", "a_probe"])
def test_row_e_neutral_steps_are_always_admitted(origin):
    tracker().admit([], origin)


# ---- refused while deferred -------------------------------------------------------------------------------------
@pytest.mark.parametrize("buttons", [["UP"], ["DOWN"], ["LEFT"], ["RIGHT"], ["B"], ["START"], ["SELECT"], ["X"], ["TOUCH"],
                                     ["HOME"], ["L"], ["R"], ["Y"], ["A"], ["A", "B"], ["A", "UP"]])
def test_tool_origin_input_is_refused_before_any_packet(buttons):
    t = tracker()
    t.expect(FBI_MAIN_11)
    t.note_template(FBI_MAIN_11, "tpl", True)
    refused(t, buttons, "tool")


@pytest.mark.parametrize("buttons", [["UP"], ["B", "A"], ["X"], ["L"], ["A", "B", "L"], ["TOUCH"]])
def test_a_probe_origin_is_a_lone_a_only(buttons):
    t = tracker()
    t.expect(FBI_MAIN_11)
    t.note_template(FBI_MAIN_11, "tpl", True)
    refused(t, buttons, "a_probe")


# ---- row (a): the macro's open script ----------------------------------------------------------------------------
@pytest.mark.parametrize("context", [FBI_MAIN_11, FBI_REMOTE_INSTALL_0, FBI_RECEIVE_URLS, FBI_INSTALL_PROMPT, FBI_MAIN_6,
                                     FBI_TITLES, FBI_LAUNCH_PROMPT, HOME_CLOSE_PROMPT, TEST_APP])
def test_row_a_open_script_in_an_intended_or_inert_context(context):
    t = tracker()
    if context != TEST_APP:
        t.expect(context)
    else:
        t.set(TEST_APP, "g_frame")
    t.admit([*COMBO, "A"], "macro")


@pytest.mark.parametrize("context", [FBI_MAIN_0, FBI_DONE, FTPD, NO_APP, HOME, UNKNOWN, "app:thing"])
def test_row_a_refused_where_a_is_none(context):
    t = tracker()
    if context != UNKNOWN:
        t.expect(context)
    refused(t, [*COMBO, "A"], "macro")


@pytest.mark.parametrize("inert", [None, frozenset(), frozenset({"L"})])
def test_row_a_needs_every_combo_key_in_menu_inert_keys(inert):
    t = tracker(inert=inert)
    t.expect(FBI_MAIN_11)
    refused(t, [*COMBO, "A"], "macro")


def test_row_a_refused_in_the_test_app_when_the_flag_is_off():
    t = tracker(inert=None)
    t.set(TEST_APP, "g_frame")
    refused(t, [*COMBO, "A"], "macro")


def test_row_a_with_a_larger_inert_set_and_an_extra_key():
    t = tracker(inert=frozenset({"L", "R", "Y"}))
    t.expect(FBI_MAIN_11)
    t.admit(["R", "Y", "A"], "macro")
    refused(t, ["X", "Y", "A"], "macro")


def test_row_a_refuses_a_macro_play_without_an_a():
    t = tracker()
    t.expect(FBI_MAIN_11)
    refused(t, list(COMBO), "macro")


# ---- row (b): a lone A after a matched template ------------------------------------------------------------------
def test_row_b_allows_a_lone_a_after_a_matched_mark_with_no_input_since():
    t = tracker()
    t.expect(FBI_MAIN_11)
    t.note_template(FBI_MAIN_11, "main_11", True)
    t.admit(["A"], "a_probe")


def test_row_b_refused_without_a_mark():
    t = tracker()
    t.expect(FBI_MAIN_11)
    refused(t, ["A"], "a_probe")


def test_row_b_refused_when_the_mark_did_not_match():
    t = tracker()
    t.expect(FBI_MAIN_11)
    t.note_template(FBI_MAIN_11, "main_11", False)
    refused(t, ["A"], "a_probe")


def test_row_b_refused_for_a_mark_of_another_context():
    t = tracker()
    t.expect(FBI_MAIN_11)
    t.note_template(FBI_REMOTE_INSTALL_0, "ri", True)
    refused(t, ["A"], "a_probe")


def test_row_b_refused_when_an_input_came_after_the_mark():
    t = tracker()
    t.expect(FBI_MAIN_11)
    t.note_template(FBI_MAIN_11, "main_11", True)
    t.note_input(["A"], "macro")
    refused(t, ["A"], "a_probe")


def test_row_b_neutral_steps_do_not_count_as_input():
    t = tracker()
    t.expect(FBI_MAIN_11)
    t.note_template(FBI_MAIN_11, "main_11", True)
    t.note_input([], "tool")
    t.admit(["A"], "a_probe")


def test_row_b_refused_where_a_is_none_even_with_a_mark():
    t = tracker()
    t.expect(FBI_MAIN_0)
    t.note_template(FBI_MAIN_0, "x", True)
    refused(t, ["A"], "a_probe")


def test_row_b_inert_context_is_allowed():
    t = tracker()
    t.expect(FBI_RECEIVE_URLS)
    t.note_template(FBI_RECEIVE_URLS, "recv", True)
    t.admit(["A"], "a_probe")


# ---- row (b'): route F's second A ---------------------------------------------------------------------------------
def route_f_to_title_action(t, *, matched=True, bmp=False, probe=True):
    t.expect(FBI_TITLES)
    t.note_template(FBI_TITLES, "titles", matched)
    t.admit(["A"], "a_probe")
    t.note_input(["A"], "a_probe")
    if probe:
        t.note_aprobe(bmp)
    t.expect(FBI_TITLE_ACTION)


def test_row_b_prime_allows_the_second_a_in_title_action():
    t = tracker()
    route_f_to_title_action(t)
    t.admit(["A"], "a_probe")


def test_row_b_prime_refused_after_an_intervening_input():
    t = tracker()
    route_f_to_title_action(t)
    t.note_input(["A", *COMBO], "macro")
    refused(t, ["A"], "a_probe")


def test_row_b_prime_refused_when_the_first_a_saw_a_bmp():
    t = tracker()
    route_f_to_title_action(t, bmp=True)
    refused(t, ["A"], "a_probe")


def test_row_b_prime_refused_when_the_titles_template_did_not_match():
    t = tracker()
    t.expect(FBI_TITLES)
    t.note_template(FBI_TITLES, "titles", False)
    t.note_input(["A"], "a_probe")
    t.note_aprobe(False)
    t.expect(FBI_TITLE_ACTION)
    refused(t, ["A"], "a_probe")


def test_row_b_prime_refused_without_the_a_probe_result():
    t = tracker()
    route_f_to_title_action(t, probe=False)
    refused(t, ["A"], "a_probe")


def test_row_b_prime_refused_when_the_first_a_came_from_another_context():
    t = tracker()
    t.expect(FBI_MAIN_6)
    t.note_template(FBI_MAIN_6, "main6", True)
    t.note_input(["A"], "a_probe")
    t.note_aprobe(False)
    t.expect(FBI_TITLE_ACTION)
    refused(t, ["A"], "a_probe")


def test_row_b_prime_is_used_once():
    t = tracker()
    route_f_to_title_action(t)
    t.note_input(["A"], "a_probe")  # the second A went out
    t.note_aprobe(False)
    t.expect(FBI_TITLE_ACTION)
    refused(t, ["A"], "a_probe")


# ---- rows (c) and (d): the Bs -------------------------------------------------------------------------------------
def test_row_c_recovery_b_in_the_test_app_only():
    t = tracker()
    t.set(TEST_APP, "g_frame")
    t.admit(["B"], "macro")
    t.expect(FBI_MAIN_11)
    refused(t, ["B"], "macro")


def test_row_d_the_b_tail_is_one_play():
    t = tracker()
    t.expect(FBI_MAIN_11)
    refused(t, ["B"], "macro")
    t.arm_tail()
    t.admit(["B"], "macro")
    t.note_input(["B"], "macro")
    refused(t, ["B"], "macro")  # disarmed after one play


def test_row_d_tail_is_cleared_by_a_latch_or_a_defer():
    for clear in (lambda t: t.defer("shot"), lambda t: t.invalidate()):
        t = tracker()
        t.expect(FBI_MAIN_11)
        t.arm_tail()
        clear(t)
        t.expect(FBI_MAIN_11)
        refused(t, ["B"], "macro")


def test_row_d_the_tail_is_for_macro_origin_only():
    t = tracker()
    t.expect(FBI_MAIN_11)
    t.arm_tail()
    refused(t, ["B"], "tool")
    refused(t, ["B"], "a_probe")


# ---- settle_menu --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("effect", ["get", "launch", "close"])
def test_a_clear_a_probe_settles_get_launch_and_close(effect):
    t = tracker()
    clear_a_probe(t)
    assert t.settle_menu(effect) is True
    assert t.menu().state == "closed" and t.menu().reason == effect


@pytest.mark.parametrize("effect", ["get", "launch", "close"])
def test_without_an_a_probe_nothing_settles(effect):
    t = tracker()
    t.expect(FBI_MAIN_11)
    assert t.settle_menu(effect) is False and t.menu().state == "deferred"


@pytest.mark.parametrize("effect", ["get", "launch", "close"])
def test_an_a_probe_that_saw_a_bmp_never_settles(effect):
    t = tracker()
    clear_a_probe(t, bmp=True)
    assert t.settle_menu(effect) is False


@pytest.mark.parametrize("effect", ["get", "launch", "close"])
def test_an_input_after_the_a_probe_blocks_the_settle(effect):
    t = tracker()
    clear_a_probe(t)
    t.note_input(["B"], "macro")
    assert t.settle_menu(effect) is False


@pytest.mark.parametrize("origin", ["tool", "macro"])
def test_the_last_input_must_come_from_an_a_probe(origin):
    t = tracker(menu="closed")
    t.expect(FBI_MAIN_11)
    t.note_input(["A"], origin)
    t.note_aprobe(False)
    t.defer("shot")
    assert t.settle_menu("get") is False


def test_a_probe_result_older_than_the_last_input_blocks_the_settle():
    t = tracker()
    clear_a_probe(t)
    t.note_input(["A"], "a_probe")  # a second A without its own result
    assert t.settle_menu("get") is False


def test_frame_settles_and_guard_always_settles():
    a, b = tracker(), tracker()
    assert a.settle_menu("frame") is True and a.menu().state == "closed"
    assert b.settle_menu("guard") is True and b.menu().state == "closed"


def test_frame_of_a_process_launched_while_deferred_does_not_settle():
    t = tracker()
    t.note_process_change("app:x", True, launched_here=True)
    assert t.settle_menu("frame", launched_here=True) is False
    assert t.menu().state == "deferred"


def test_frame_of_a_launched_process_settles_when_the_flag_is_on():
    t = tracker(frame_ok=True)
    t.note_process_change("app:x", True, launched_here=True)
    assert t.settle_menu("frame", launched_here=True) is True


def test_frame_of_a_process_launched_while_closed_settles():
    t = tracker(menu="closed")
    t.note_process_change("app:x", True, launched_here=True)
    t.defer("shot")  # deferred later: the launch itself was made with a closed menu
    assert t.settle_menu("frame", launched_here=True) is True


def test_frame_of_a_process_not_launched_here_settles():
    t = tracker()
    t.note_process_change("app:x", True, launched_here=False)
    assert t.settle_menu("frame") is True


def test_frame_with_launched_here_but_no_record_counts_as_deferred_now():
    t = tracker()
    assert t.settle_menu("frame", launched_here=True) is False


def test_an_unknown_effect_is_a_programming_error():
    with pytest.raises(ValueError):
        tracker().settle_menu("ack")  # type: ignore[arg-type]


def test_settling_a_closed_menu_is_a_noop_true():
    t = tracker(menu="closed")
    assert t.settle_menu("get") is True and t.menu().reason == "initial"


# ---- what never settles --------------------------------------------------------------------------------------------
def test_ack_proc_lease_and_template_never_settle():
    t = tracker()
    t.expect(FBI_DONE)  # E-ack: the end-of-install signal
    t.note_process_change("app:x", True, launched_here=True)  # E-proc after vRun
    t.note_template(FBI_MAIN_11, "tpl", True)  # a template match
    assert t.menu().state == "deferred"


def test_a_lease_grant_is_not_a_tracker_event():
    t = tracker()
    t.admit([], "tool")  # waiting, a lease renewal, the push: no input, no settle
    assert t.menu().state == "deferred"


# ---- defer, require_closed, survival ------------------------------------------------------------------------------
def test_defer_records_the_reason_and_closed_to_deferred():
    t = tracker(menu="closed")
    t.defer("shot")
    assert t.menu().state == "deferred" and t.menu().reason == "shot"


def test_require_closed():
    t = tracker()
    with pytest.raises(Refused) as caught:
        t.require_closed()
    assert caught.value.reason is Reason.MENU_UNPROVEN
    t.settle_menu("guard")
    t.require_closed()


def test_the_menu_state_survives_set_invalidate_expect_and_process_changes():
    t = tracker()
    t.set(TEST_APP, "g_frame")
    t.invalidate()
    t.expect(FBI_MAIN_11)
    t.note_process_change("app:x", True)
    assert t.menu().state == "deferred" and t.menu().reason == "start"
    t.settle_menu("guard")
    t.set(TEST_APP, "g_frame")
    t.invalidate()
    t.note_process_change(NO_APP, False)
    assert t.menu().state == "closed"


def test_a_process_change_makes_the_context_unknown_or_no_app():
    t = tracker()
    t.set(TEST_APP, "g_frame")
    t.note_process_change("app:x", True)
    assert t.current().name == UNKNOWN
    t.note_process_change(NO_APP, False)
    assert t.current().name == NO_APP


# ---- contexts: names, set, expect, prove, keeps ---------------------------------------------------------------------
def test_there_are_eleven_fbi_contexts_and_every_name_has_a_role():
    assert len(FBI_CONTEXTS) == 11 and all(name.startswith("fbi_") for name in FBI_CONTEXTS)
    assert set(FBI_CONTEXTS) <= set(A_ROLE) and HOME_CLOSE_PROMPT in A_ROLE


def test_a_roles_follow_the_plan_table():
    assert A_ROLE[FBI_MAIN_11] == "intended" and A_ROLE[FBI_RECEIVE_URLS] == "inert"
    assert A_ROLE[FBI_MAIN_0] == "none" and A_ROLE[FBI_DONE] == "none" and A_ROLE[FTPD] == "none"


def test_app_context_maps_the_test_app_and_manifests():
    assert app_context("testapp", "0MCPTEST") == TEST_APP
    assert app_context("thing", "THINGAPP") == "app:thing"


def test_is_context_name():
    assert is_context_name("app:thing") and is_context_name(FBI_MAIN_11) and is_context_name(TEST_APP)
    assert not is_context_name("app:") and not is_context_name("nonsense") and not is_context_name(UNKNOWN)


def test_set_accepts_only_settable_names_and_apps():
    t = tracker()
    for name in SETTABLE:
        t.set(name, "x")
    t.set("app:thing", "x")
    with pytest.raises(ValueError):
        t.set(FBI_MAIN_11, "x")
    with pytest.raises(ValueError):
        t.set("nonsense", "x")


def test_expect_is_unproven_and_prove_needs_a_matched_mark():
    t = tracker()
    t.expect(FBI_MAIN_11)
    assert t.current().proven is False and t.current().how == "expected"
    with pytest.raises(ValueError):
        t.prove(FBI_MAIN_11, "tpl")
    t.note_template(FBI_MAIN_11, "tpl", False)
    with pytest.raises(ValueError):
        t.prove(FBI_MAIN_11, "tpl")
    t.note_template(FBI_MAIN_11, "tpl", True)
    t.prove(FBI_MAIN_11, "tpl")
    assert t.current().proven is True and t.current().how == "template"
    assert t.last_template().matched is True


def test_prove_rejects_a_wrong_template_or_context():
    t = tracker()
    t.expect(FBI_MAIN_11)
    t.note_template(FBI_MAIN_11, "tpl", True)
    with pytest.raises(ValueError):
        t.prove(FBI_MAIN_11, "other")
    t.expect(FBI_TITLES)
    with pytest.raises(ValueError):
        t.prove(FBI_MAIN_11, "tpl")


def test_expect_rejects_an_unknown_name():
    with pytest.raises(ValueError):
        tracker().expect("nope")


def test_phase_1_states_are_proven():
    assert ContextState().proven is True
    t = tracker()
    t.set(TEST_APP, "g_frame")
    assert t.current().proven is True


def test_macro_origin_keeps_an_fbi_context_but_a_tool_input_drops_it():
    t = tracker()
    t.expect(FBI_MAIN_11)
    t.note_input([*COMBO, "A"], "macro")
    assert t.current().name == FBI_MAIN_11 and t.current().inputs_since == 1
    t.note_input(["A"], "a_probe")
    assert t.current().name == UNKNOWN


def test_note_aprobe_without_an_input_is_an_error():
    with pytest.raises(ValueError):
        tracker().note_aprobe(False)


def test_aprobe_mark_remembers_the_context_the_a_was_sent_from():
    t = tracker()
    t.expect(FBI_MAIN_11)
    t.note_input(["A"], "a_probe")  # drops the context to unknown
    t.note_aprobe(False)
    assert t.current().name == UNKNOWN
    t.expect(FBI_REMOTE_INSTALL_0)
    assert t._aprobe.context == FBI_MAIN_11  # noqa: SLF001


# ---- the gate: origin, admit before any packet, latch -> deferred ------------------------------------------------
def spec(name, fn, budget=None):
    return ToolSpec(name, fn, Kind.CONSOLE, "", budget or ToolBudget.of(5.0))


class RecordingContext(FakeContext):
    """The fake context, with a menu state and an admit that refuses what a test says."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse = False

    def admit(self, buttons, origin="tool"):
        super().admit(buttons, origin)
        if self.refuse:
            raise Refused(Reason.MENU_UNPROVEN, "test refusal")


async def test_play_calls_admit_then_note_input_with_the_origin(isolated_env):
    async def n3ds_t_origin(session):
        await session.play(PRESS, origin="macro")
        await session.console.guard.play(PRESS, origin="a_probe")  # the _GuardView forwards the origin
        await session.play(PRESS)
        return ok("done")

    h = build(specs=[spec("n3ds_t_origin", n3ds_t_origin)])
    context = FakeContext()
    h.rig.console.context = context
    assert (await h.text("n3ds_t_origin")).startswith("OK")
    assert context.admitted == [(("A",), "macro"), (("A",), "a_probe"), (("A",), "tool")]


async def test_a_deferred_refusal_in_a_fresh_call_is_a_plain_refused_with_no_packet(isolated_env):
    async def n3ds_t_one(session):
        await session.play(PRESS)
        return ok("done")

    h = build(specs=[spec("n3ds_t_one", n3ds_t_one)])
    context = RecordingContext()
    context.refuse = True
    h.rig.console.context = context
    text = await h.text("n3ds_t_one")
    assert text.startswith("REFUSED menu_unproven") and h.rig.guard.plays == []
    assert h.rig.guard.latch_reason is None and not h.rig.guard.pending


async def test_a_deferred_refusal_after_a_play_is_unknown_and_latches(isolated_env):
    async def n3ds_t_two(session):
        await session.play(PRESS)
        session.console.context.refuse = True
        await session.play(PRESS)
        return ok("unreachable")

    h = build(specs=[spec("n3ds_t_two", n3ds_t_two)])
    h.rig.console.context = RecordingContext()
    text = await h.text("n3ds_t_two")
    assert "UNKNOWN" in text and "menu_unproven" in text
    assert len(h.rig.guard.plays) == 1 and h.rig.guard.latch_reason is not None


async def test_a_latch_defers_the_menu_state(isolated_env):
    async def n3ds_t_unknown(session):
        await session.play(PRESS)
        raise Unknown(Reason.CONTEXT_UNKNOWN, "state lost")

    h = build(specs=[spec("n3ds_t_unknown", n3ds_t_unknown)])
    context = FakeContext()
    h.rig.console.context = context
    assert "UNKNOWN" in await h.text("n3ds_t_unknown")
    assert context.deferrals == ["latch"] and context.invalidations >= 1


async def test_with_the_real_tracker_a_latch_leaves_the_menu_deferred(isolated_env):
    async def n3ds_t_unknown(session):
        await session.play(PRESS)
        raise Unknown(Reason.CONTEXT_UNKNOWN, "state lost")

    h = build(specs=[spec("n3ds_t_unknown", n3ds_t_unknown)])
    tracker_ = ContextTracker(lambda: 0.0, lambda: True, menu_initial="closed")
    h.rig.console.context = tracker_
    tracker_.set(TEST_APP, "g_frame")
    await h.text("n3ds_t_unknown")
    assert tracker_.menu().state == "deferred" and tracker_.menu().reason == "latch"
    assert tracker_.current().name == UNKNOWN


async def test_the_real_tracker_refuses_a_dpad_play_at_server_start(isolated_env):
    async def n3ds_t_dpad(session):
        await session.play([Step(("DOWN",), 100)])
        return ok("moved")

    h = build(specs=[spec("n3ds_t_dpad", n3ds_t_dpad)])
    h.rig.console.context = ContextTracker(lambda: 0.0)  # menu_initial = "deferred"
    text = await h.text("n3ds_t_dpad")
    assert text.startswith("REFUSED menu_unproven") and h.rig.guard.plays == []
