"""KIT-PLAN R11: every kit reason has a fix line, a row in §2.0's table and a declaring tool.

Kit reasons are computed, never listed: every ``Reason`` less ``PRE_KIT_REASONS`` (today's, copied once in S0 and never
edited after) less ``MC_REASONS`` (MULTI-CONSOLE §2.3's new members, copied once in S0; ``mac_busy`` and ``audio_busy``
are left out because both plans share them, so they count as kit reasons). Each test fails the moment a lane adds a
reason without its row, its line or its declaration (``test_the_checks_fail_on_a_reason_without_its_parts`` shows it on
a fixture, since S0 itself adds no reason).
"""

from __future__ import annotations

import re

import pytest

from tests.kitplan import plan_kinds, plan_reasons
from threeds_mcp.server import fixlines
from threeds_mcp.server.fixlines import FIX_LINES, MAX_LINE_CHARS, MC_FIX_LINES, UNKNOWN_LINES, UNKNOWN_LOOK_LINE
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


FTP_REASONS = frozenset({  # FTP-F2a (FTP-PLAN 4.4): the FTP road's reasons; F2b and later declare them on their tools
    "ftp_unreachable", "ftp_login", "ftp_lost", "ftp_error", "ftp_unsettled", "ftp_not_proven",
})  # fmt: skip

AU_REASONS = frozenset({"module_update_off"})  # AU4d: the module update's reasons (a person runs it; the tool only refuses)

UNATTENDED_REASONS = frozenset({  # mcp-354: the keeper's reasons; the gate raises the first two, wave U2 the rest
    "parked", "policy_refused", "needs_human", "needs_adopt", "first_setup_missing", "one_way_screen", "look_first",
    "not_proven_yet", "switched_off", "quiet_hours", "switch_forbidden", "app_not_listed",
    "never_keys", "asked", "chat_limit", "chat_ended", "time_over", "switches_unset",  # the last five: item 357
})  # fmt: skip

NET_REASONS = frozenset({  # B5 N3b1: the net fixture tool's reasons (netfix.api.REASONS), declared on its own spec
    "net_no_run", "net_no_route", "net_port_busy", "net_not_running", "net_check_failed", "net_log_unreadable",
    "net_stop_unconfirmed", "net_not_own_build",
})  # fmt: skip

TREE_REASONS = frozenset({"battery_low"})  # the folder copy's own refusal for the battery rule
POWER_REASONS = frozenset({"powered_off"})  # POWER-OFF-PLAN 6: the gate's refusal of a console switched off on purpose


def kit_reasons() -> set[str]:
    return {r.value for r in Reason} - PRE_KIT_REASONS - MC_REASONS - FTP_REASONS - AU_REASONS - UNATTENDED_REASONS - NET_REASONS - TREE_REASONS - POWER_REASONS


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


@pytest.mark.notes
def test_kit_reasons_match_plan():
    assert kit_reasons() <= plan_reasons(), sorted(kit_reasons() - plan_reasons())  # a subset, not equality (rev2)


def test_every_reason_has_fix_line():
    """K16 (R11): the test widened from the kit reasons to every ``Reason``; a new member without its line fails here."""
    missing = {r.value for r in Reason} - {r.value for r in FIX_LINES} - {r.value for r in MC_FIX_LINES}  # merge: mc3's lines are in MC_FIX_LINES
    assert not missing, sorted(missing)
    assert kit_reasons() <= {r.value for r in FIX_LINES}
    for reason, (line, kinds) in FIX_LINES.items():
        assert "\n" not in line and len(line) <= MAX_LINE_CHARS and line.endswith("."), (reason, line)
        assert kinds and kinds <= {ResultClass.REFUSED, ResultClass.FAILED, ResultClass.UNKNOWN}, reason


@pytest.mark.notes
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
    assert unknown(Reason.LINK_UNSETTLED, "x").text.endswith("the human clears the latch.")
    text = refused(Reason.NO_STREAM, "x").text
    assert refused(Reason.NO_STREAM, text).text == text  # not twice


def test_an_unknown_reason_shows_its_fix_line():
    text = unknown(Reason.CATCH_LOST_STOPPED, "the debugger connection was lost").text
    assert text.endswith("hold power (never Rosalina Reboot); then the human clears the latch.")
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


@pytest.mark.notes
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
    from threeds_mcp.server.fixlines import FIX_LINES, MAX_LINE_CHARS, MC_FIX_LINES, UNKNOWN_LINES, UNKNOWN_LOOK_LINE, STIMULUS_BUSY_LINE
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


# ---------------------------------------------------------------------------------------------------- K16-FIXA (review K16-ASBUILT)
ALL = (ResultClass.REFUSED, ResultClass.FAILED, ResultClass.UNKNOWN)


def shown(reason: Reason, kind: ResultClass) -> str:
    """The text a result of ``kind`` carries for ``reason`` (the builders pick the line by kind)."""
    build = {ResultClass.REFUSED: refused, ResultClass.FAILED: failed, ResultClass.UNKNOWN: unknown}[kind]
    return build(reason, "x").text


def all_shown_lines() -> list[tuple[Reason, ResultClass, str]]:
    return [(r, k, shown(r, k)) for r in Reason for k in ALL]


def test_no_line_tells_anyone_to_delete_or_remove_by_hand():
    """B1: deleting an SD title takes its save with it; the way through is replace=own/any or the mcp.ini setting."""
    for reason, kind, text in all_shown_lines():
        low = text.lower()
        assert not re.search(r"\bdelete\b", low.replace("never delete", "")), (reason, kind, text)
        assert not re.search(r"\bremove\b.*\bby hand\b", low), (reason, kind, text)


def test_no_unknown_line_tells_the_ai_to_clear_a_latch():
    """M1: only the guard's clear_latch clears it, and it is a human's act."""
    for reason, kind, text in all_shown_lines():
        if kind is ResultClass.UNKNOWN:
            assert not re.search(r"\bclear the latch\b", text.lower()), (reason, text)


def test_title_exists_and_not_owned_point_to_replace_or_the_mcp_ini_setting():
    exists = shown(Reason.TITLE_EXISTS, ResultClass.REFUSED)
    assert 'replace="own"' in exists and 'replace="any"' in exists and "guard" in exists
    owned = shown(Reason.NOT_OWNED, ResultClass.REFUSED)
    assert 'replace="any"' in owned and "allow_launch = any" in owned and "mcp.ini" in owned and "Never delete" in owned


def test_unknown_gets_its_own_line_for_the_ask_again_reasons():
    """M1/m4: on UNKNOWN the send may have landed, so no 'ask again'; R and F keep their lines."""
    for reason in (Reason.DEADLINE, Reason.CANCELLED, Reason.INTERNAL, Reason.PLAY_FAILED, Reason.CONTEXT_UNKNOWN):
        text = shown(reason, ResultClass.UNKNOWN)
        assert "latched" in text and "human" in text and "Guy" not in text and "clears the latch at the guard" in text, reason
        assert "ask again" not in text and "try again" not in text, reason
    assert shown(Reason.CONTEXT_UNKNOWN, ResultClass.UNKNOWN).endswith("then call n3ds_context.")
    assert "find out what landed before repeating" in shown(Reason.INTERNAL, ResultClass.UNKNOWN)
    for reason in (Reason.DEADLINE, Reason.CANCELLED, Reason.INTERNAL):
        for kind in (ResultClass.REFUSED, ResultClass.FAILED):
            assert shown(reason, kind).endswith("then ask again.") or "ask again" in shown(reason, kind)
            assert "latch" not in shown(reason, kind)
    assert shown(Reason.PLAY_FAILED, ResultClass.FAILED).endswith("then try again.")
    assert unknown(Reason.DEADLINE, shown(Reason.DEADLINE, ResultClass.UNKNOWN)).text == shown(Reason.DEADLINE, ResultClass.UNKNOWN)  # not twice


def test_flag_off_names_each_of_its_three_fixes():
    text = shown(Reason.FLAG_OFF, ResultClass.REFUSED)
    assert "calibration flag" in text and "sitting" in text and "console permission" in text and "n3ds_kill" in text
    assert "turn it on at the console" not in text


def test_link_inert_says_the_build_does_not_match_not_that_it_is_switched_off():
    text = shown(Reason.LINK_INERT, ResultClass.REFUSED)
    assert "does not match" in text and "3ds-mcp rosalina check" in text and "switched off" not in text


def test_catch_lost_names_the_real_screenshot_tool():
    for kind in (ResultClass.FAILED, ResultClass.UNKNOWN):
        text = shown(Reason.CATCH_LOST, kind)
        assert "n3ds_screenshot" in text and "n3ds_shot)" not in text


def test_debugger_off_failed_is_neutral_about_the_debugger_being_on():
    text = shown(Reason.DEBUGGER_OFF, ResultClass.FAILED)
    assert "off or did not answer" in text and "Enable" not in text


def test_flag_off_does_not_send_the_ai_back_to_the_tool_that_refused():
    """K16-FIXC N3, reworded by LF-CLOSE: n3ds_kill only checks an app closed from HOME; the line ends at the console."""
    text = shown(Reason.FLAG_OFF, ResultClass.REFUSED)
    assert "n3ds_kill checks an app closed from HOME, else close the app at the console" in text
    assert "close an app with n3ds_kill" not in text


def test_sound_none_received_unknown_never_says_ask_again():
    text = shown(Reason.SOUND_NONE_RECEIVED, ResultClass.UNKNOWN)
    assert "ask again" not in text and "latch" in text and "at the guard" in text


@pytest.mark.parametrize("reason", [Reason.ARCHIVE_UNSURE, Reason.RESTORE_PARTIAL])
def test_the_latch_clear_comes_before_the_repair(reason):
    text = shown(reason, ResultClass.UNKNOWN)
    assert text.index("clears the latch") < text.index("n3ds_kit_save")


def test_no_public_fix_line_names_guy():
    """K16-FIXC N7: public text says the human at the guard window, not a person's name."""
    lines = [entry[0] for entry in FIX_LINES.values()] + list(UNKNOWN_LINES.values()) + [UNKNOWN_LOOK_LINE]
    assert [line for line in lines if "Guy" in line] == []


def test_the_catch_stopped_line_is_true_on_the_link_route_too():
    """LF-CLOSE-FIX2 I: kill_if_stopped is refused on the link route, so the line must say what to do there (close from HOME, else hold power)."""
    line = FIX_LINES[Reason.CATCH_STOPPED][0]
    assert "link route" in line and "HOME" in line and "hold power" in line and "stock route" in line
    assert len(line) <= MAX_LINE_CHARS
