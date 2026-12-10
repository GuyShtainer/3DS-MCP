"""KIT-PLAN R11: every kit reason has a fix line, a row in §2.0's table and a declaring tool.

Kit reasons are computed, never listed: every ``Reason`` less ``PRE_KIT_REASONS`` (today's, copied once in S0 and never
edited after) less ``MC_REASONS`` (MULTI-CONSOLE §2.3's new members, copied once in S0; ``mac_busy`` and ``audio_busy``
are left out because both plans share them, so they count as kit reasons). Each test fails the moment a lane adds a
reason without its row, its line or its declaration (``test_the_checks_fail_on_a_reason_without_its_parts`` shows it on
a fixture, since S0 itself adds no reason).
"""

from __future__ import annotations

from tests.kitplan import plan_kinds, plan_reasons
from threeds_mcp.server import fixlines
from threeds_mcp.server.fixlines import FIX_LINES, MAX_LINE_CHARS
from threeds_mcp.server.results import Reason, ResultClass, failed, refused, unknown

PRE_KIT_REASONS = frozenset({
    "not_registered", "inert", "flag_off", "fence_no_record", "fence_unavailable", "lock_held",
    "state_dir_unusable", "busy", "latch_set", "guard_unreachable", "guard_too_old", "guard_not_bound",
    "lease_none", "lease_short", "luma_version", "debugger_off", "gdb_unavailable", "bad_argument",
    "context_unknown", "play_failed", "guard_lost", "deadline", "cancelled", "internal", "build_mismatch",
    "halt_budget", "target_crashed", "menu_unproven", "menu_combo", "path_policy", "stream_running", "ntr_running",
    "no_stream", "start_in_progress", "screen_absent", "health_due", "template_mismatch", "clock_stale",
    "fbi_version", "no_prompt", "no_launch", "wrong_process", "cia_invalid", "cia_encrypted", "no_proof",
    "not_fbi", "no_listener", "no_ack", "no_get", "answered_no", "partial_transfer", "save_in_title",
    "title_mismatch", "save_missing", "save_too_large", "save_copy_short", "app_running", "not_kill_safe",
    "not_suspended", "not_quiet", "files_changed", "needs_confirm", "probe_absent", "probe_abi", "probe_nonce",
    "probe_clock", "app_not_running", "probe_hushed", "probe_frame_too_slow", "probe_name_taken",
    "probe_no_answer", "probe_bad_answer", "probe_no_frame", "probe_no_eye", "probe_too_big", "probe_torn",
    "probe_hello_unanswered", "probe_hush_unreadable", "probe_marker_unsure", "not_settled", "link_unreachable",
    "link_not_paired", "link_inert", "link_bad_key", "link_unsupported", "link_lost", "link_error",
    "link_protocol", "no_go", "needs_seed", "title_exists", "not_owned", "not_granted", "grant_never",
    "link_unsettled", "not_built"
})  # fmt: skip

MC_REASONS = frozenset({
    "console_required", "console_unknown", "console_disabled", "console_host_duplicate", "key_shared", "released",
    "group_open", "group_late", "member_away", "window_short", "link_not_proven", "guard_no_console",
    "guard_host_mismatch", "bulk_busy", "stream_busy", "recipe_console",
})  # fmt: skip


def kit_reasons() -> set[str]:
    return {r.value for r in Reason} - PRE_KIT_REASONS - MC_REASONS


def declared_reasons() -> set[str]:
    """The reasons declared by the kit tools' specs (S0: none are built; each lane's tools join the list here)."""
    from tests.test_tool_groups import selection_for, wired

    declared: set[str] = set()
    for spec in wired(selection_for("all"))._specs.values():  # noqa: SLF001
        declared |= {r.value for r in spec.reasons}
    return declared


def test_pre_kit_set_is_todays_enum_and_frozen():
    assert PRE_KIT_REASONS <= {r.value for r in Reason}
    assert len(PRE_KIT_REASONS) == 96
    assert not PRE_KIT_REASONS & MC_REASONS


def problems(kit: set[str], plan: set[str], lines: dict[Reason, str], declared: set[str]) -> list[str]:
    """What is wrong with the kit reasons ``kit``: each part a lane must add, found missing."""
    out = [f"{r}: no row in KIT-PLAN section 2.0's table" for r in sorted(kit - plan)]
    have = {r.value for r in lines}
    out += [f"{r}: no fix line" for r in sorted(kit - have)]
    out += [f"{r}: no tool declares it" for r in sorted(kit - declared)]
    return out


def test_kit_reasons_match_plan():
    assert kit_reasons() <= plan_reasons(), sorted(kit_reasons() - plan_reasons())  # a subset, not equality (rev2)


def test_every_reason_has_fix_line():
    """K16 (R11): the test widened from the kit reasons to every ``Reason``; a new member without its line fails here."""
    missing = {r.value for r in Reason} - {r.value for r in FIX_LINES}
    assert not missing, sorted(missing)
    assert kit_reasons() <= {r.value for r in FIX_LINES}
    for reason, (line, kinds) in FIX_LINES.items():
        assert "\n" not in line and len(line) <= MAX_LINE_CHARS and line.endswith("."), (reason, line)
        assert kinds and kinds <= {ResultClass.REFUSED, ResultClass.FAILED, ResultClass.UNKNOWN}, reason


def test_every_line_is_for_the_kinds_the_plan_table_names():
    """S5: a line is appended only for the kinds §2.0's Kind column gives the reason (UNKNOWN rows included).

    The table lists kit reasons only; a reason that predates the kit has its kinds from the code that raises it (K16)."""
    kinds = plan_kinds()
    for reason, (_line, carried) in FIX_LINES.items():
        if reason.value in kinds:
            assert {k.value for k in carried} == kinds[reason.value], reason


def test_a_pre_kit_reason_shows_its_line_on_each_kind_it_is_for():
    """K16: the line ends the text of a result of a kind it is for, once, and is left off a kind it is not for."""
    assert refused(Reason.NO_STREAM, "x").text.endswith("start one with n3ds_stream_start.")
    assert failed(Reason.NO_STREAM, "x").text == "x"  # nothing raises it as FAILED
    assert unknown(Reason.LINK_UNSETTLED, "x").text.endswith("then clear the latch.")
    text = refused(Reason.NO_STREAM, "x").text
    assert refused(Reason.NO_STREAM, text).text == text  # not twice


def test_an_unknown_reason_shows_its_fix_line():
    text = unknown(Reason.CATCH_LOST_STOPPED, "the debugger connection was lost").text
    assert text.endswith("hold power (never Rosalina Reboot); then clear the latch.")
    assert unknown(Reason.CATCH_LOST_STOPPED, text).text == text  # not twice
    assert refused(Reason.CATCH_LOST_STOPPED, "x").text == "x"  # not a REFUSED line
    assert failed(Reason.CATCH_LIVE, "x").text == "x"  # not a FAILED line
    assert failed(Reason.CATCH_LOST, "x").text.endswith("start a new catch run.")
    assert unknown(Reason.CATCH_LOST, "x").text.endswith("start a new catch run.")


#: Ledger reasons no tool returns yet (K19 declares ``mem_readback_differs`` with its tools; K11 took ``mem_no_save_copy``); the enum member and the ledger's own test keep them real.
LEDGER_REASONS_NO_TOOL_YET = frozenset({"mem_readback_differs", "sound_partial"})  # sound_partial is SW-2c's: the recipe runner returns it, not n3ds_audio_capture


def test_kit_reasons_declared():
    allowed = declared_reasons() | LEDGER_REASONS_NO_TOOL_YET
    assert kit_reasons() <= allowed, sorted(kit_reasons() - allowed)


def test_no_tool_declares_a_reason_it_cannot_return():
    """S5: no tool declares a ledger reason it cannot return yet (``n3ds_break`` needs no save copy; ``n3ds_mod_run`` does, K11)."""
    assert not declared_reasons() & LEDGER_REASONS_NO_TOOL_YET, sorted(declared_reasons() & LEDGER_REASONS_NO_TOOL_YET)


def test_the_save_copy_fix_line_keeps_before_launching_it_within_the_cap():
    line = FIX_LINES[Reason.MEM_NO_SAVE_COPY][0]
    assert "before launching it" in line and len(line) <= 160


def test_the_checks_fail_on_a_reason_added_without_its_parts():
    """S0 adds no reason itself, so a fixture shows what the checks find the day a lane adds a member and nothing else."""
    found = problems({"mac_busy"}, set(), {}, set())
    assert len(found) == 3 and "mac_busy: no row" in found[0] and "no fix line" in found[1] and "no tool" in found[2]
    assert problems({"mac_busy"}, {"mac_busy"}, {Reason.BUSY: ("x.", frozenset())}, {"mac_busy"}) == ["mac_busy: no fix line"]
    assert problems(set(), set(), {}, set()) == []


# The 35 reasons of §2.0's table, written out here (not read from the plan), so a renamed or dropped row fails while a
# row a later lane adds breaks nothing.
PLAN_REASONS = frozenset({
    "audio_busy",
    "audio_input_absent",
    "break_outside_text",
    "c10_scan_hit",
    "c10_untracked",
    "catch_attach_old",
    "catch_fence",
    "catch_live",
    "catch_lost",
    "catch_lost_stopped",
    "catch_packet",
    "catch_stopped",
    "catch_unready",
    "catch_wireless_off",
    "crash_undecodable",
    "display_absent",
    "elf_mismatch",
    "elf_too_big",
    "emulator_unavailable",
    "game_patching_off",
    "hang_not_caught",
    "human_no",
    "kit_absent",
    "kit_hash_unreviewed",
    "kit_no_result",
    "kit_refused",
    "mac_busy",
    "netloader_absent",
    "not_a_global",
    "not_caught",
    "plugin_loader_off",
    "probe_write_race",
    "reset_part_failed",
    "room_mic_not_allowed",
    "run_incomparable",
})


def test_the_plan_table_lists_every_planned_reason():
    reasons = plan_reasons()
    assert {"catch_live", "kit_no_result", "mac_busy", "audio_busy", "human_no"} <= reasons
    assert PLAN_REASONS <= reasons, sorted(PLAN_REASONS - reasons)
    assert not reasons & (PRE_KIT_REASONS | MC_REASONS), "the plan's table lists a reason that is not a kit one"


def test_refused_and_failed_append_the_fix_line(monkeypatch):
    lines = dict(FIX_LINES)
    lines[Reason.NOT_BUILT] = ("Build it first.", frozenset({ResultClass.REFUSED, ResultClass.FAILED}))
    del lines[Reason.BUSY]  # every reason has a line since K16; the fixture drops one to show a reason without
    monkeypatch.setattr(fixlines, "FIX_LINES", lines)
    assert refused(Reason.NOT_BUILT, "no tool").text == "no tool Build it first."
    assert refused(Reason.NOT_BUILT).text == "Build it first."
    assert failed(Reason.NOT_BUILT, "bad").text == "bad Build it first."
    assert refused(Reason.NOT_BUILT, "x Build it first.").text == "x Build it first."  # not appended twice
    assert refused(Reason.BUSY, "x").text == "x"  # a reason with no line is unchanged
    assert unknown(Reason.NOT_BUILT, "u").text == "u"  # a kind the line is not for gets none
    assert refused(Reason.NOT_BUILT, "t").cls is ResultClass.REFUSED




def test_the_display_absent_fix_line_names_the_calibration_file_the_guard_and_a_restart():
    from threeds_mcp.server.fixlines import FIX_LINES
    from threeds_mcp.server.results import Reason

    text = FIX_LINES[Reason.DISPLAY_ABSENT][0]
    assert "set stimuli_display in the calibration file, accept it at the guard, then restart" in text


def test_a_busy_picture_or_sound_gets_its_own_fix_line_not_the_audio_capture_one(tmp_path):
    import pytest

    from threeds_mcp.screens.audio import capture_locks, stimulus_lock
    from threeds_mcp.server.fixlines import FIX_LINES, MAX_LINE_CHARS, STIMULUS_BUSY_LINE
    from threeds_mcp.server.results import Refused

    audio_line = FIX_LINES[Reason.AUDIO_BUSY][0]
    with stimulus_lock(tmp_path, "n3ds_show_picture"), pytest.raises(Refused) as stim:
        with stimulus_lock(tmp_path, "n3ds_play_sound"):
            pass
    shown = refused(stim.value.reason, stim.value.text)
    assert shown.text.endswith(STIMULUS_BUSY_LINE) and audio_line not in shown.text and "n3ds_show_picture" in shown.text
    assert len(STIMULUS_BUSY_LINE) <= MAX_LINE_CHARS
    with capture_locks(tmp_path), pytest.raises(Refused) as cap:
        with capture_locks(tmp_path):
            pass
    assert refused(cap.value.reason, cap.value.text).text.endswith(audio_line)  # the capture's own line is unchanged
