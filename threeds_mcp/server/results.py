"""Result classes and the fixed reason codes (PLAN 3.1).

Every reply starts with one of four classes:

* ``OK``      the tool did what it was asked.
* ``REFUSED`` nothing was sent; ``reason`` is one fixed code.
* ``FAILED``  something was sent and the console ended neutral; the state is known.
* ``UNKNOWN`` something was sent and the state is not known; the latch is set.

``isError`` is true on all but ``OK``. When the latch is set, every non-OK reply names it first.
Add a reason by adding a member to ``Reason``; never send free text where a code belongs.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ResultClass(str, Enum):
    """The class a reply starts with."""

    OK = "OK"
    REFUSED = "REFUSED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


class Reason(str, Enum):
    """The fixed enum of reason codes (REFUSED / FAILED / UNKNOWN)."""

    # gate step 1-4
    NOT_REGISTERED = "not_registered"
    INERT = "inert"
    FLAG_OFF = "flag_off"
    FENCE_NO_RECORD = "fence_no_record"
    FENCE_UNAVAILABLE = "fence_unavailable"
    LOCK_HELD = "lock_held"
    STATE_DIR_UNUSABLE = "state_dir_unusable"
    BUSY = "busy"
    # gate step 5-7
    LATCH_SET = "latch_set"
    GUARD_UNREACHABLE = "guard_unreachable"
    GUARD_TOO_OLD = "guard_too_old"
    GUARD_NOT_BOUND = "guard_not_bound"
    LEASE_NONE = "lease_none"
    LEASE_SHORT = "lease_short"
    LUMA_VERSION = "luma_version"
    DEBUGGER_OFF = "debugger_off"
    GDB_UNAVAILABLE = "gdb_unavailable"
    # during a tool
    BAD_ARGUMENT = "bad_argument"
    CONTEXT_UNKNOWN = "context_unknown"
    PLAY_FAILED = "play_failed"
    GUARD_LOST = "guard_lost"
    DEADLINE = "deadline"
    CANCELLED = "cancelled"
    INTERNAL = "internal"
    BUILD_MISMATCH = "build_mismatch"
    HALT_BUDGET = "halt_budget"
    TARGET_CRASHED = "target_crashed"
    MENU_UNPROVEN = "menu_unproven"  # Phase 2: the Rosalina menu may be open (deferred state) and this input is not allowed
    MENU_COMBO = "menu_combo"  # an input would hold (or cannot rule out) the Rosalina menu combo
    PATH_POLICY = "path_policy"  # a file path outside what the policy allows
    STREAM_RUNNING = "stream_running"  # a stream is already running (or the other kind runs): the two never run together
    NTR_RUNNING = "ntr_running"
    NO_STREAM = "no_stream"  # no stream is running to read
    START_IN_PROGRESS = "start_in_progress"  # a stream start is connecting: a stop sent nothing
    SCREEN_ABSENT = "screen_absent"  # the running stream was not asked for that screen
    HEALTH_DUE = "health_due"  # the console link was lost: n3ds_ir_health or n3ds_screenshot must pass first
    # Phase 2 (PLAN 5.0): each lane's codes, merged here by the main loop
    TEMPLATE_MISMATCH = "template_mismatch"
    CLOCK_STALE = "clock_stale"
    FBI_VERSION = "fbi_version"
    NO_PROMPT = "no_prompt"
    NO_LAUNCH = "no_launch"
    WRONG_PROCESS = "wrong_process"
    CIA_INVALID = "cia_invalid"
    CIA_ENCRYPTED = "cia_encrypted"
    NO_PROOF = "no_proof"
    NOT_FBI = "not_fbi"
    NO_LISTENER = "no_listener"
    NO_ACK = "no_ack"
    NO_GET = "no_get"
    ANSWERED_NO = "answered_no"
    PARTIAL_TRANSFER = "partial_transfer"
    SAVE_IN_TITLE = "save_in_title"
    TITLE_MISMATCH = "title_mismatch"
    SAVE_MISSING = "save_missing"
    SAVE_TOO_LARGE = "save_too_large"
    SAVE_COPY_SHORT = "save_copy_short"
    APP_RUNNING = "app_running"
    NOT_KILL_SAFE = "not_kill_safe"
    NOT_SUSPENDED = "not_suspended"
    NOT_QUIET = "not_quiet"
    FILES_CHANGED = "files_changed"
    NEEDS_CONFIRM = "needs_confirm"
    # Phase 3 (PLAN 5): the debug probe's codes, merged here by the main loop. REFUSED: PROBE_ABSENT, PROBE_ABI, PROBE_NONCE,
    # PROBE_CLOCK, APP_NOT_RUNNING, PROBE_HUSHED, PROBE_FRAME_TOO_SLOW, PROBE_NAME_TAKEN. FAILED: PROBE_NO_ANSWER,
    # PROBE_BAD_ANSWER, PROBE_NO_FRAME, PROBE_NO_EYE, PROBE_TOO_BIG, PROBE_TORN. UNKNOWN + latch: PROBE_HELLO_UNANSWERED,
    # PROBE_HUSH_UNREADABLE, PROBE_MARKER_UNSURE.
    PROBE_ABSENT = "probe_absent"
    PROBE_ABI = "probe_abi"
    PROBE_NONCE = "probe_nonce"
    PROBE_CLOCK = "probe_clock"
    APP_NOT_RUNNING = "app_not_running"
    PROBE_HUSHED = "probe_hushed"
    PROBE_FRAME_TOO_SLOW = "probe_frame_too_slow"
    PROBE_NAME_TAKEN = "probe_name_taken"
    PROBE_NO_ANSWER = "probe_no_answer"
    PROBE_BAD_ANSWER = "probe_bad_answer"
    PROBE_NO_FRAME = "probe_no_frame"
    PROBE_NO_EYE = "probe_no_eye"
    PROBE_TOO_BIG = "probe_too_big"
    PROBE_TORN = "probe_torn"
    PROBE_HELLO_UNANSWERED = "probe_hello_unanswered"
    PROBE_HUSH_UNREADABLE = "probe_hush_unreadable"
    PROBE_MARKER_UNSURE = "probe_marker_unsure"
    # Amendment 1 (I3): a change was seen but the region did not settle (n3ds_wait_for_change settle=true)
    NOT_SETTLED = "not_settled"
    # Rosalina-MCP link (PLAN 9.2, 9.3): REFUSED: LINK_UNREACHABLE, LINK_NOT_PAIRED, LINK_INERT, LINK_BAD_KEY.
    # FAILED: LINK_LOST (a reply to a read-only command was lost), LINK_ERROR (the console answered ERR; its code is in
    # the data), LINK_PROTOCOL (the peer broke the rules and the connection was closed).
    LINK_UNREACHABLE = "link_unreachable"
    LINK_NOT_PAIRED = "link_not_paired"
    LINK_INERT = "link_inert"
    LINK_BAD_KEY = "link_bad_key"
    LINK_UNSUPPORTED = "link_unsupported"
    LINK_LOST = "link_lost"
    LINK_ERROR = "link_error"
    LINK_PROTOCOL = "link_protocol"
    NO_GO = "no_go"  # REFUSED: n3ds_preflight read the console and one of its checks did not pass
    NEEDS_SEED = "needs_seed"  # REFUSED: the CIA's content needs a seed (flag 0x18F bit 0x20); the console cannot install it
    TITLE_EXISTS = "title_exists"  # REFUSED: the title is installed and replace is never
    NOT_OWNED = "not_owned"  # REFUSED: the title is installed, the link did not install it, and replace is own
    NOT_GRANTED = "not_granted"  # REFUSED: a file tool's folder is outside the allowed roots (PLAN 6.3a); nothing was sent
    GRANT_NEVER = "grant_never"  # REFUSED: the folder can never be granted (PLAN 6.3a)
    LINK_UNSETTLED = "link_unsettled"  # UNKNOWN: a state-changing command's outcome could not be proven (latches)
    # stubs
    NOT_BUILT = "not_built"
    # kit K1 (catch runs; append-only, KIT-PLAN R11 and §2.0)
    CATCH_LIVE = "catch_live"  # REFUSED: a catch run is live; end it first (a read of another process, a second launch, a bulk job)
    CATCH_STOPPED = "catch_stopped"  # REFUSED: the caught app is stopped on a fault; collect it, then end it
    CATCH_LOST_STOPPED = "catch_lost_stopped"  # UNKNOWN (latches): the debugger connection was lost while the app was stopped
    CATCH_LOST = "catch_lost"  # FAILED when a reconnect proved the app runs, else UNKNOWN (latches)
    CATCH_UNREADY = "catch_unready"  # REFUSED: the server has no task group yet (or is shutting down)
    CATCH_FENCE = "catch_fence"  # REFUSED: a read outside what a catch run may read (R2)
    CATCH_PACKET = "catch_packet"  # REFUSED: a packet the catch connection never sends (R2.5); nothing was sent
    CATCH_ATTACH_OLD = "catch_attach_old"  # REFUSED: the process ran before our own start action (R1.9)
    CATCH_WIRELESS_OFF = "catch_wireless_off"  # REFUSED: crash catch is off while wireless is off (R1.8)
    NOT_CAUGHT = "not_caught"  # REFUSED: no catch run is live
    # KIT-PLAN section 2.0 (append-only, R11): each lane adds its own members below, each with its fix line in fixlines.py.
    # K4a: the .3dsx sender and the C10 scan.
    C10_UNTRACKED = "c10_untracked"  # REFUSED: no clean build record of a manifest project vouches for the binary (R10.1)
    C10_SCAN_HIT = "c10_scan_hit"  # REFUSED: the scan found names, SVCs or NAND ids and the human did not say yes (R10.2)
    NETLOADER_ABSENT = "netloader_absent"  # FAILED: nothing answered on the netloader port; nothing was sent
    PROBE_WRITE_RACE = "probe_write_race"  # FAILED (K5): another writer took the request's name between the stat and the rename
    # kit reasons, append-only (KIT-PLAN section 2.0, R11); each lane keeps its own lines together
    CRASH_UNDECODABLE = "crash_undecodable"  # FAILED (K2): the crash file is not one the decoder knows
    ELF_MISMATCH = "elf_mismatch"  # REFUSED (K2): no ELF with the manifest's build id
    ELF_TOO_BIG = "elf_too_big"  # REFUSED (K2): the ELF is over the 64 MiB symbolizer cap
    # K8: the run diff.
    RUN_INCOMPARABLE = "run_incomparable"  # REFUSED: a run has no results.json, or one of another schema
    # K3: the hang check.
    HANG_NOT_CAUGHT = "hang_not_caught"  # REFUSED: the hang check needs a live catch run
    # K14: audio out. STREAM_BUSY is MULTI-CONSOLE's value (reused here, whichever lands first); AUDIO_BUSY is shared with it.
    AUDIO_INPUT_ABSENT = "audio_input_absent"  # REFUSED: ffmpeg lists no audio input for the capture
    ROOM_MIC_NOT_ALLOWED = "room_mic_not_allowed"  # REFUSED: the room microphone needs Guy's yes for this run
    AUDIO_BUSY = "audio_busy"  # REFUSED: another capture holds the Mac's audio input (audio.lock)
    STREAM_BUSY = "stream_busy"  # REFUSED: both of the Mac's stream slots are held
    # mcp-336: sound over the link.
    SOUND_TAP_ABSENT = "sound_tap_absent"  # REFUSED: the running app has no sound tap (answer status 1, or ABI minor under 4)
    SOUND_RATE_TOO_HIGH = "sound_rate_too_high"  # REFUSED: stereo and full are refused while the debugger is on; use mono
    SOUND_NONE_RECEIVED = "sound_none_received"  # UNKNOWN (latches): no chunk arrived over the link
    SOUND_STARTED_SILENT = "sound_started_silent"  # FAILED: the capture started, the link then died before any chunk, and the stop was delivered
    SOUND_PARTIAL = "sound_partial"  # FAILED: some chunks arrived, some never did; the clip names the link gaps
    # K15: camera and microphone stimuli.
    DISPLAY_ABSENT = "display_absent"  # REFUSED: no second display is set up for the camera picture
    # K6: breakpoints, watchpoints and globals.
    BREAK_OUTSIDE_TEXT = "break_outside_text"  # REFUSED: a breakpoint only goes inside the caught app's own code
    NOT_A_GLOBAL = "not_a_global"  # REFUSED: the name is not a .data or .bss variable of the caught app's ELF
    WATCH_LIMIT = "watch_limit"  # REFUSED: one watchpoint per console (Luma's detach leaves a second one armed)
    # K4a / kit-r14b (R10.2a): the secure-value refusal.
    C10_SECURE_VALUE = "c10_secure_value"  # REFUSED: the build can reach the save-data secure value; no yes window opens
    # K18 (R15, R3.2): effects in a title we did not build; K19 reuses the memory ones.
    MEM_MAP_PARTIAL = "mem_map_partial"  # REFUSED: Luma cut its process map short past this address
    MEM_NOT_WRITABLE = "mem_not_writable"  # REFUSED: writes and watchpoints go only in rw- Private or Continuous mappings
    MEM_NO_SAVE_COPY = "mem_no_save_copy"  # REFUSED: a write effect needs the save and extdata copies of this run first (R15, B3)
    EFFECTS_CLASH = "effects_clash"  # REFUSED: another effect is live on this title (R15's clash list)
    # K22: the global wait.
    WAIT_TIMEOUT = "wait_timeout"  # FAILED: the global never met the condition before timeout_s; last_value is the last read
    # K7-2b: the recipe runner (K7-3 declares them on its tools).
    RECIPE_INVALID = "recipe_invalid"  # REFUSED: the recipe file is not a valid recipe
    RECIPE_MISMATCH = "recipe_mismatch"  # REFUSED: the recipe does not match the accepted manifest, the build, or a pinned file
    RECIPE_HIDDEN = "recipe_hidden"  # REFUSED: a tool the recipe needs is not registered on this server
    RECIPE_TAINTED = "recipe_tainted"  # REFUSED or FAILED: another call drove the console while the run was open
    EXPECT_FAILED = "expect_failed"  # FAILED: a recipe check was false
    LOG_HELD = "log_held"  # REFUSED: a held log is not read while the app may be running
    HUMAN_NO = "human_no"  # REFUSED or FAILED: Guy said no, or did not answer, to an ask_human step
    CATCH_LEFT = "catch_left"  # a catch, a breakpoint or the launch arming was still on at the end of a run
    LINK_DROPPED = "link_dropped"  # FAILED: the link came back with a new boot count after a drops_link step
    RECIPE_CONSOLE = "recipe_console"  # REFUSED: a step names another console than the run's pin (MULTI-CONSOLE shares the value)
    # K12: reset to a known state (kit_absent is K10's word too; whichever lane lands first adds it, the other keeps one).
    KIT_ABSENT = "kit_absent"  # REFUSED: the kit app is not installed with a reviewed hash (a reset profile's save part before K10)
    # K10 (the Mac client, K10-3a): the kit app's answers. Rows in KIT-PLAN section 2.0 (B2, S8, IP-e 3).
    KIT_HASH_UNREVIEWED = "kit_hash_unreviewed"  # REFUSED: a CIA over the kit app's title whose SHA-256 is not in kitapp/REVIEWED-HASHES.txt (R5.1)
    KIT_REFUSED = "kit_refused"  # REFUSED, or FAILED: the kit app refused or failed; its own reason word is in the text
    KIT_NO_RESULT = "kit_no_result"  # UNKNOWN (latches): the kit app left no result of ours; it may have changed something
    JOURNAL_UNSURE = "journal_unsure"  # UNKNOWN (latches): the kit could not prove a file under /luma/titles is ours; it touched nothing
    ARCHIVE_UNSURE = "archive_unsure"  # UNKNOWN (latches): a save restore or wipe was cut off; the save may be half restored
    RESTORE_PARTIAL = "restore_partial"  # UNKNOWN (latches): an extdata restore stopped after it began deleting
    RESTORE_REFUSED = "restore_refused"  # FAILED: the console refused a save restore; the fresh copy holds the save as it was
    GAME_PATCHING_OFF = "game_patching_off"  # REFUSED: Luma's game patching is off (K11 shares the word; whichever lane lands first adds it)
    # K11 (plugins and mods; title_faulted and mem_readback_differs are K19's words too: append-only, whichever lane lands first adds them, R11).
    PLUGIN_LOADER_OFF = "plugin_loader_off"  # REFUSED: Luma's plugin loader is off; a 3GX plugin cannot be armed
    TITLE_FAULTED = "title_faulted"  # REFUSED: the title is stopped on a fault and cannot run on (a write needs it running)
    MEM_READBACK_DIFFERS = "mem_readback_differs"  # FAILED: the bytes read back differ from the ones written
    RESET_PART_FAILED = "reset_part_failed"  # FAILED: a part of n3ds_reset_to failed; the others are listed with their results
    # K21: stereo depth.
    STEREO_SELFCHECK = "stereo_selfcheck"  # FAILED: the planted shift did not read back
    STEREO_PAIR_MISSING = "stereo_pair_missing"  # REFUSED: one eye's file of the pair is absent
    # K9c: the frame hash ring and the touch log.
    RING_HASH_MISMATCH = "ring_hash_mismatch"  # FAILED: a read's CRC-32 does not match its entries
    # K24: the record as a video. MAC_BUSY is shared with K13 and MULTI-CONSOLE (whichever lands first; the other reuses it).
    MAC_BUSY = "mac_busy"  # REFUSED: another heavy job holds the Mac (heavy.lock); the holder is named
    BATTERY_LOW = "battery_low"  # REFUSED: a folder copy wants the charger or enough battery; nothing was sent
    DISK_LOW = "disk_low"  # REFUSED: the Mac has too little free space for the video
    VIDEO_TOO_BIG = "video_too_big"  # FAILED: the encode grew past its size bound and was stopped
    RECORD_OPEN = "record_open"  # REFUSED: that record is still being written (no manifest.json yet)
    # mcp-354, unattended use (the keeper): all REFUSED only.
    PARKED = "parked"  # REFUSED: the console is parked until a hand step is done
    POLICY_REFUSED = "policy_refused"  # REFUSED: the keeper's policy does not allow this now (the text holds its code)
    NEEDS_HUMAN = "needs_human"  # REFUSED: the action needs a person and nobody is at the Mac
    NEEDS_ADOPT = "needs_adopt"  # REFUSED: a person has to adopt this item once before it is used unattended
    FIRST_SETUP_MISSING = "first_setup_missing"  # REFUSED: a first set-up step was never done by a person
    ONE_WAY_SCREEN = "one_way_screen"  # REFUSED: the next input would reach a screen with no safe way back
    LOOK_FIRST = "look_first"  # REFUSED: the screen must be looked at before more input
    APP_NOT_LISTED = "app_not_listed"  # under a keeper: an app the policy does not list is running; only HOME is sent
    NEVER_KEYS = "never_keys"
    NOT_PROVEN_YET = "not_proven_yet"  # REFUSED: the action is not yet proven safe without a person
    SWITCHED_OFF = "switched_off"  # REFUSED: the policy switches this kind of action off
    ASKED = "asked"  # REFUSED: a switch is on Ask me; Guy has a card, or said no
    CHAT_LIMIT = "chat_limit"  # REFUSED: the number of chats Guy allows already use the consoles
    CHAT_ENDED = "chat_ended"  # REFUSED: Guy ended this chat in the guard app
    TIME_OVER = "time_over"  # REFUSED: the time Guy set is over, closed, or too short for this call
    SWITCHES_UNSET = "switches_unset"  # REFUSED: the guard app's switches file is missing or cannot be read
    QUIET_HOURS = "quiet_hours"  # REFUSED: not done during the policy's quiet hours
    # MULTI-CONSOLE 2.3 (K7-3): a recipe tool with no live run to take its console from.
    CONSOLE_REQUIRED = "console_required"  # REFUSED: no recipe run is open (n3ds_recipe_next, n3ds_recipe_end); nothing sent
    # K13: the emulator against the console.
    EMULATOR_UNAVAILABLE = "emulator_unavailable"  # REFUSED: the headless emulator harness is not installed or not reachable
    # MULTI-CONSOLE 2.1 (MC-1a, append-only, R11): the console set. The rest of 2.3's members come with MC-1b1.
    KEY_SHARED = "key_shared"  # FAILED: two console ids hold the same link key; neither gets a slot until one is re-keyed
    CONSOLE_HOST_DUPLICATE = "console_host_duplicate"  # FAILED: two enabled ids resolve to the same console; neither gets a slot
    # MULTI-CONSOLE 2.3 (MC-1b1, append-only, R11): naming a console. GROUP_*, MEMBER_AWAY, WINDOW_SHORT, GUARD_HOST_MISMATCH and
    # BULK_BUSY are declared now and raised by MC-1b2, MC-2 and MC-3.
    CONSOLE_UNKNOWN = "console_unknown"  # REFUSED: the console id is not configured; nothing sent
    CONSOLE_DISABLED = "console_disabled"  # REFUSED: the console is configured but not enabled; nothing sent (stop and neutral excepted)
    RELEASED = "released"  # REFUSED: the console has a release not yet due (L5); stop and neutral excepted
    POWERED_OFF = "powered_off"  # REFUSED: the console was sent a power off and does not answer; stop and neutral excepted
    GROUP_OPEN = "group_open"  # REFUSED: the console is a member of an open group
    GROUP_LATE = "group_late"  # REFUSED: a group release came after its prepare's deadline
    MEMBER_AWAY = "member_away"  # REFUSED: a group member is away
    WINDOW_SHORT = "window_short"  # REFUSED: the group window is too short for the call
    LINK_NOT_PROVEN = "link_not_proven"  # REFUSED: with two or more consoles configured, no authenticated STATUS from this slot's link: no input sent
    GUARD_NO_CONSOLE = "guard_no_console"  # REFUSED: the guard does not list this console id; nothing sent
    GUARD_HOST_MISMATCH = "guard_host_mismatch"  # REFUSED: the guard's host digest for this console differs from the server's
    BULK_BUSY = "bulk_busy"  # REFUSED: another bulk job holds bulk.lock
    CLOSE_FROM_HOME = "close_from_home"  # REFUSED: a close sent from here leaves HOME's card stale; the human closes the app from HOME (LF-CLOSE)
    MODULE_UPDATE_OFF = "module_update_off"  # REFUSED: the agent may not start a module update (AU4d)
    # FTP-F2a (FTP-PLAN 4.4): the FTP road of the file tools.
    FTP_UNREACHABLE = "ftp_unreachable"  # REFUSED: nothing on port 5000 greeted like ftpd; nothing was changed
    FTP_LOGIN = "ftp_login"  # REFUSED: ftpd did not accept the login (or the login settings are unusable); nothing was changed
    FTP_LOST = "ftp_lost"  # FAILED: the FTP connection was lost or the time ran out; the effect of a read is none
    FTP_ERROR = "ftp_error"  # FAILED: ftpd answered with an error (its number is in the data)
    FTP_UNSETTLED = "ftp_unsettled"  # UNKNOWN (latches): a change over FTP could not be proven either way
    FTP_NOT_PROVEN = "ftp_not_proven"  # REFUSED: the link or the console set cannot prove FTP is talking to this console; no change sent
    SWITCH_FORBIDDEN = "switch_forbidden"  # REFUSED: the person's setting keeps agents from the unattended switch
    # n3ds_net_fixture (B5 N3b1): the eight of netfix.api.REASONS
    NET_NO_RUN = "net_no_run"  # REFUSED: no run is open, so the request log has no folder
    NET_NO_ROUTE = "net_no_route"  # REFUSED: no private IPv4 route to the console
    NET_PORT_BUSY = "net_port_busy"  # REFUSED / FAILED: a fixed port of the script is taken
    NET_NOT_RUNNING = "net_not_running"  # REFUSED: no fixture of this run
    NET_CHECK_FAILED = "net_check_failed"  # FAILED: the requests counted are not what the check asked
    NET_LOG_UNREADABLE = "net_log_unreadable"  # UNKNOWN (latches): the request log is missing or torn after the stop
    NET_STOP_UNCONFIRMED = "net_stop_unconfirmed"  # UNKNOWN (latches): the fixture's stop was not confirmed
    NET_NOT_OWN_BUILD = "net_not_own_build"  # REFUSED: the app is not one of your own builds


#: LF-CLOSE (LAUNCH-FIX-PLAN 4.4): the one text of every refusal of a close, and the question a caller asks the person (FIX1 step 1).
CLOSE_FROM_HOME_TEXT = (
    "close it from HOME: press HOME, then tap Close and confirm "
    "(a close sent from here leaves HOME's card stale and the app freezes when reopened)"
)
#: CLOSE-SWITCH part B: what a direct ``n3ds_kill`` says after a close that was proven by a fresh process list (the card HOME shows is not proven).
CLOSED_CARD_TEXT = (
    "the app's process is gone (fresh process list); HOME's card may be stale: close the card from HOME before opening the app again"
)
#: CLOSE-SWITCH part B: the module answered the close with its POLICY refusal, so this module build has the close switched off.
MODULE_CLOSE_OFF_TEXT = "this module build has the close switched off: " + CLOSE_FROM_HOME_TEXT
#: LF-CLOSE FIX1 (D): what a reply says when a tool wanted the test app closed and nobody closed it.
APP_MAY_STILL_RUN_TEXT = "the test app may still run on each console: press HOME, tap Close, confirm"


@dataclass(frozen=True)
class ToolResult:
    """What a tool returns: a class, a reason code (non-OK), a short text and optional data.

    ``latch`` is the latch reason when the latch is set; ``render`` then puts it first.
    """

    cls: ResultClass
    reason: Reason | None = None
    text: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    latch: str | None = None
    #: What ``render`` shows of ``data``, when the reply is to be shorter than what the server keeps. ``data`` stays whole.
    shown: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = field(default=None, kw_only=True, compare=False)

    @property
    def is_error(self) -> bool:
        """True on every class but OK."""
        return self.cls is not ResultClass.OK

    def render(self) -> str:
        """Return the reply text: the latch (if set), then the class and reason, then data."""
        head = f"{self.cls.value}" + (f" {self.reason.value}" if self.reason else "")
        if self.text:
            head += f": {self.text}"
        if self.latch is not None:
            head = f"LATCH SET ({self.latch}). {head}"
        data = self.data if self.shown is None else self.shown(self.data)
        if data:
            return head + "\n" + json.dumps(data, indent=2, default=str)
        return head


def _fixed(reason: Reason, text: str, kind: ResultClass) -> str:
    """``text`` with ``reason``'s fix line appended when the line is for ``kind`` (imported late: ``fixlines`` imports ``Reason``)."""
    from threeds_mcp.server.fixlines import with_fix_line

    return with_fix_line(reason, text, kind)


def ok(text: str = "", **data: Any) -> ToolResult:
    """Build an OK result."""
    return ToolResult(ResultClass.OK, None, text, dict(data))


def refused(reason: Reason, text: str = "", latch: str | None = None) -> ToolResult:
    """Build a REFUSED result (nothing was sent); the reason's fix line, if any, ends the text (KIT-PLAN R11)."""
    return ToolResult(ResultClass.REFUSED, reason, _fixed(reason, text, ResultClass.REFUSED), {}, latch)


def failed(reason: Reason, text: str = "", latch: str | None = None, **data: Any) -> ToolResult:
    """Build a FAILED result (sent, ended neutral, state known); the reason's fix line, if any, ends the text."""
    return ToolResult(ResultClass.FAILED, reason, _fixed(reason, text, ResultClass.FAILED), dict(data), latch)


def unknown(reason: Reason, text: str = "", latch: str | None = None, **data: Any) -> ToolResult:
    """Build an UNKNOWN result (sent, state not known; the latch is set); the reason's fix line ends the text when it is for UNKNOWN."""
    return ToolResult(ResultClass.UNKNOWN, reason, _fixed(reason, text, ResultClass.UNKNOWN), dict(data), latch)


class Refused(Exception):
    """Raised inside a gated tool to end it as REFUSED (nothing was sent)."""

    def __init__(self, reason: Reason, text: str = "") -> None:
        super().__init__(f"{reason.value}: {text}")
        self.reason = reason
        self.text = text


class Failed(Exception):
    """Raised inside a gated tool to end it as FAILED (something was sent and its outcome is known; for example gate check 7's
    ``ARM`` was answered OK and the proof that follows it failed)."""

    def __init__(self, reason: Reason, text: str = "") -> None:
        super().__init__(f"{reason.value}: {text}")
        self.reason = reason
        self.text = text


class Unknown(Exception):
    """Raised inside a gated tool to end it as UNKNOWN (the gate sets the latch)."""

    def __init__(self, reason: Reason, text: str = "") -> None:
        super().__init__(f"{reason.value}: {text}")
        self.reason = reason
        self.text = text
