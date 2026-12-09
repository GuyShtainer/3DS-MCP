"""One fix line per kit reason (KIT-PLAN R11).

``FIX_LINES`` maps a ``Reason`` to ``(line, kinds)``: one line saying what to do, and the result kinds that carry it (the
Kind column of KIT-PLAN section 2.0's table). ``results.refused()``, ``failed()`` and ``unknown()`` append the line when
their own kind is in ``kinds`` and the text does not already end with it. The UNKNOWN rows need it most (review S5 of
``reviews/KIT-S0-ASBUILT.md``: "press A to save the crash file, then clear the latch"), but a kind not in ``kinds`` never
gets the line, since "nothing was sent" would be false on an UNKNOWN. A lane that adds a kit reason adds its member to
``Reason`` and its line here, in the same commit, and a row to the reason table of section 2.0 (append-only).
K16 later fills the lines for every reason that predates the kit.
"""

from __future__ import annotations

from collections.abc import Mapping

from threeds_mcp.server.results import Reason, ResultClass

MAX_LINE_CHARS = 160
STIMULUS_BUSY_PREFIX = "another picture or sound holds"  # the text of an AUDIO_BUSY refusal from n3ds_show_picture / n3ds_play_sound
STIMULUS_BUSY_LINE = "Another picture or sound is on the Mac's screen or speakers (the holder is named); ask again when it ends."

R, F, U = ResultClass.REFUSED, ResultClass.FAILED, ResultClass.UNKNOWN

FIX_LINES: Mapping[Reason, tuple[str, frozenset[ResultClass]]] = {
    # K1 (catch runs)
    Reason.CATCH_LIVE: ("End the catch with n3ds_catch_end, then ask again.", frozenset({R})),
    Reason.CATCH_STOPPED: (
        "The caught app is stopped. svcBreak: n3ds_continue or n3ds_catch_end; our breakpoint: n3ds_step_over_break; fault: kill_if_stopped (gdb_kill) or hold power.",
        frozenset({R, F}),
    ),
    Reason.CATCH_LOST_STOPPED: (
        "App was stopped under the debugger: at Luma's crash screen press A; if frozen, hold power (never Rosalina Reboot); then clear the latch.",
        frozenset({U}),
    ),
    Reason.CATCH_LOST: (
        "The debugger connection dropped; if UNKNOWN, look at the console (n3ds_shot), clear the latch, then start a new catch run.",
        frozenset({F, U}),
    ),
    Reason.CATCH_UNREADY: ("The server is still starting; ask again in a moment.", frozenset({R})),
    Reason.CATCH_FENCE: (
        "That read is outside what a catch run may read (KIT-PLAN R2); read a stopped thread's stack or a named global.",
        frozenset({R}),
    ),
    Reason.CATCH_PACKET: ("The catch connection never sends memory or register writes; nothing was sent.", frozenset({R})),
    Reason.CATCH_ATTACH_OLD: (
        "That process was running before our own start action; start it again with n3ds_catch_attach.",
        frozenset({R}),
    ),
    Reason.CATCH_WIRELESS_OFF: (
        "Crash catch is off while wireless is off; launch without catch, or wait for the radio.",
        frozenset({R}),
    ),
    Reason.NOT_CAUGHT: ("No catch run is live; start one with n3ds_launch(catch=true).", frozenset({R})),
    # K4a
    Reason.C10_UNTRACKED: ("Build it from a clean, committed tree of a manifest project (build-record.json), then send.", frozenset({R})),
    Reason.C10_SCAN_HIT: ("Guy must say yes at the guard window to send it.", frozenset({R})),
    Reason.NETLOADER_ABSENT: ("Open the Homebrew Menu's network loader (press Y) and use route=\"3dslink\".", frozenset({F})),
    Reason.PROBE_WRITE_RACE: ("another request took this id; send the request again.", frozenset({F})),
    # K2
    Reason.CRASH_UNDECODABLE: (
        "the crash file is not one this decoder knows; it is kept raw in the run folder when a run is open.",
        frozenset({F}),
    ),
    Reason.ELF_MISMATCH: ("no ELF with this build id; build the app again and accept its manifest.", frozenset({R})),
    Reason.ELF_TOO_BIG: ("that ELF is over the 64 MiB symbolizer cap; strip it or symbolize it on the PC worker.", frozenset({R})),
    # K8
    Reason.RUN_INCOMPARABLE: ("Run both again with this server (it writes results.json when a run ends), then diff.", frozenset({R})),
    # K3
    Reason.HANG_NOT_CAUGHT: ("The hang check needs a live catch run; start one with n3ds_launch(catch=true) or n3ds_catch_attach.", frozenset({R})),
    # K14
    Reason.AUDIO_INPUT_ABSENT: ("Plug the console's headphone socket into a Mac audio input, set THREEDS_MCP_AUDIO_DEVICE to that input's name, then ask again.", frozenset({R})),
    Reason.ROOM_MIC_NOT_ALLOWED: ("The room microphone needs Guy's yes for this run.", frozenset({R})),
    Reason.AUDIO_BUSY: ("Another audio capture holds the Mac's audio input; ask again when it ends.", frozenset({R})),
    # mcp-336: sound over the link
    Reason.SOUND_TAP_ABSENT: ("The running app has no sound tap; build it with the sound tap on, or use the cable input.", frozenset({R})),
    Reason.SOUND_RATE_TOO_HIGH: ("Stereo and full are refused while the debugger is on; use mono.", frozenset({R})),
    Reason.SOUND_NONE_RECEIVED: ("No sound chunk arrived over the link; check the link, then ask again.", frozenset({U})),
    Reason.SOUND_PARTIAL: ("Some sound chunks never arrived; the clip names the link gaps.", frozenset({F})),
    # K15
    Reason.DISPLAY_ABSENT: ("No second display for the camera picture; set stimuli_display in the calibration file, accept it at the guard, then restart.", frozenset({R})),
    # K6
    Reason.BREAK_OUTSIDE_TEXT: ("breakpoints go only in the caught app's own code; name a function of it.", frozenset({R})),
    Reason.NOT_A_GLOBAL: ("name a .data or .bss variable of the caught app's own ELF.", frozenset({R})),
    Reason.WATCH_LIMIT: (
        "one watchpoint per console (Luma's detach leaves a second one armed); clear the one that is set, then ask again.",
        frozenset({R}),
    ),
    # kit-r14b
    Reason.C10_SECURE_VALUE: ("Remove the call and build again.", frozenset({R})),
    # K18 (R15, R3.2)
    Reason.MEM_MAP_PARTIAL: ("Luma's process map was cut short past this address; use an address inside a listed mapping (n3ds_memmap).", frozenset({R})),
    Reason.MEM_NOT_WRITABLE: (
        "writes and watchpoints go only in rw- Private or Continuous mappings (n3ds_memmap shows each state); never code, IO, shared or unknown memory.",
        frozenset({R}),
    ),
    Reason.MEM_NO_SAVE_COPY: (
        'copy the save and extdata first, before launching it: n3ds_kit_save op="out", then op="ext_out" (each answers if there is none); then ask again.',
        frozenset({R}),
    ),
    Reason.EFFECTS_CLASH: ("another effect is live on this title; end it first (n3ds_run_end or its clear tool).", frozenset({R})),
    # K22
    Reason.WAIT_TIMEOUT: ("the value never came; read last_value, then raise timeout_s or check the symbol.", frozenset({F})),
    # K7-2b
    Reason.RECIPE_INVALID: ("the recipe is not valid; n3ds_recipe_check names the first fault.", frozenset({R})),
    Reason.RECIPE_MISMATCH: ("the recipe does not match the accepted manifest or the build; n3ds_recipe_check says what differs.", frozenset({R})),
    Reason.RECIPE_HIDDEN: ("a tool this recipe needs is not on this server; n3ds_recipe_check names it.", frozenset({R})),
    Reason.RECIPE_TAINTED: ("another call drove the console during the run; end it with n3ds_recipe_end and start a new run.", frozenset({R, F})),
    Reason.EXPECT_FAILED: ("a check of the recipe was false; the step's record in the run folder has the value it saw.", frozenset({F})),
    Reason.LOG_HELD: ("the app may be running, so that log is not read; close the app first, then read it.", frozenset({R})),
    Reason.HUMAN_NO: ("the person said no or did not answer; the step is UNPROVEN.", frozenset({R, F})),
    Reason.CATCH_LEFT: ("a catch and its breakpoints are still on; n3ds_catch_end clears them.", frozenset({R, F})),
    Reason.LINK_DROPPED: ("the console restarted and the app is gone; start the run again.", frozenset({F})),
    # K12
    Reason.KIT_ABSENT: ("the kit app is not installed with a reviewed hash; install it (K16 hand setup page).", frozenset({R})),
    Reason.RESET_PART_FAILED: ("the reset part named failed; the others are listed with their results.", frozenset({F})),
    # K21
    Reason.STEREO_SELFCHECK: (
        "the planted shift did not read back; the images may be too flat or too small for the tile size: try a larger tile, or another pair.",
        frozenset({F}),
    ),
    Reason.STEREO_PAIR_MISSING: ("one eye's file of the pair is absent; take the shot pair again with right_eye=true.", frozenset({R})),
    # K9c
    Reason.RING_HASH_MISMATCH: ("a read's CRC-32 does not match its entries; read the ring again (n3ds_probe_ring).", frozenset({F})),
    # K24
    Reason.MAC_BUSY: ("Another heavy job holds the Mac (the holder is named); ask again when it ends.", frozenset({R})),
    Reason.DISK_LOW: ("The Mac has too little free space for the video; free some, then ask again.", frozenset({R})),
    Reason.VIDEO_TOO_BIG: ("The encode grew past its size bound and was stopped; try fps=0.", frozenset({F})),
    Reason.RECORD_OPEN: ("That record is still being written; wait for n3ds_record to finish, then ask again.", frozenset({R})),
    # K13
    Reason.EMULATOR_UNAVAILABLE: ("The emulator harness is not installed here; install libazahar-py (or run the emulator half on the PC worker), then ask again.", frozenset({R})),
}

#: MULTI-CONSOLE's own fix lines (not KIT-PLAN's table, so kept apart from ``FIX_LINES``: ``test_fixlines`` checks that
#: mapping against the kit plan's kinds). MC-1b1 adds the rest of section 2.3's reasons here.
MC_FIX_LINES: Mapping[Reason, tuple[str, frozenset[ResultClass]]] = {
    Reason.KEY_SHARED: ("Two consoles hold one link key; re-key one: rosalina install --sd MOUNT --console <id> --new-key.", frozenset({F})),
    Reason.CONSOLE_HOST_DUPLICATE: ("Two consoles use one address; give each its own in its console.toml (a DHCP reservation helps).", frozenset({F})),
    Reason.CONSOLE_UNKNOWN: ("That console id is not configured; read the ids from n3ds_status and ask again.", frozenset({R})),
    Reason.CONSOLE_DISABLED: ("That console is configured but switched off in its console.toml; enable it, restart the server, then ask again.", frozenset({R})),
    Reason.RELEASED: ("That console was released and is not back yet; wait until the time n3ds_status gives, then ask again.", frozenset({R})),
    Reason.GROUP_OPEN: ("That console is in an open group; end the group run first.", frozenset({R})),
    Reason.GROUP_LATE: ("The group's release came after its deadline; nothing was sent. Prepare the group again.", frozenset({R})),
    Reason.MEMBER_AWAY: ("A member of the group is away; wait for it to come back, then ask again.", frozenset({R})),
    Reason.WINDOW_SHORT: ("The group's window is too short for this call; prepare the group again with a longer window.", frozenset({R})),
    Reason.LINK_NOT_PROVEN: ("That console's link did not answer with its own key; check its address (a DHCP reservation per console helps), then ask again.", frozenset({R})),
    Reason.GUARD_NO_CONSOLE: ("The guard does not list that console; restart the guard window so it reads every console, then ask again.", frozenset({R})),
    Reason.GUARD_HOST_MISMATCH: ("The guard and the server disagree about that console's address; restart both, then ask again.", frozenset({R})),
    Reason.BULK_BUSY: ("Another bulk job holds the Mac (the console is named); ask again when it ends.", frozenset({R})),
}


def with_fix_line(reason: Reason, text: str, kind: ResultClass) -> str:
    """Return ``text`` with the reason's fix line appended (unchanged when there is none, it is not for ``kind``, or the text
    already ends with it)."""
    entry = FIX_LINES.get(reason) or MC_FIX_LINES.get(reason)
    if entry is None or kind not in entry[1]:
        return text
    line = STIMULUS_BUSY_LINE if reason is Reason.AUDIO_BUSY and text.startswith(STIMULUS_BUSY_PREFIX) else entry[0]
    if text.endswith(line):
        return text
    return f"{text} {line}" if text else line
