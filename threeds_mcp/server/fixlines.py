"""One fix line per kit reason (KIT-PLAN R11).

``FIX_LINES`` maps a ``Reason`` to ``(line, kinds)``: one line saying what to do, and the result kinds that carry it (the
Kind column of KIT-PLAN section 2.0's table). ``results.refused()``, ``failed()`` and ``unknown()`` append the line when
their own kind is in ``kinds`` and the text does not already end with it. The UNKNOWN rows need it most (review S5 of
``reviews/KIT-S0-ASBUILT.md``: "press A to save the crash file, then clear the latch"), but a kind not in ``kinds`` never
gets the line, since "nothing was sent" would be false on an UNKNOWN. A lane that adds a kit reason adds its member to
``Reason`` and its line here, in the same commit, and a row to the reason table of section 2.0 (append-only).
K16 filled the lines for every reason that predates the kit, so every ``Reason`` has one; a kind a line is not for never gets it.
``UNKNOWN_LINES`` overrides the line on an UNKNOWN result for the reasons whose R/F line says "ask again" (K16-FIXA M1).
"""

from __future__ import annotations

from collections.abc import Mapping

from threeds_mcp.server.results import Reason, ResultClass

MAX_LINE_CHARS = 160
STIMULUS_BUSY_PREFIX = "another picture or sound holds"  # the text of an AUDIO_BUSY refusal from n3ds_show_picture / n3ds_play_sound
STIMULUS_BUSY_LINE = "Another picture or sound is on the Mac's screen or speakers (the holder is named); ask again when it ends."

R, F, U = ResultClass.REFUSED, ResultClass.FAILED, ResultClass.UNKNOWN
R_ONLY, F_ONLY, U_ONLY = frozenset({R}), frozenset({F}), frozenset({U})
RF, RU, FU, RFU = frozenset({R, F}), frozenset({R, U}), frozenset({F, U}), frozenset({R, F, U})

FIX_LINES: Mapping[Reason, tuple[str, frozenset[ResultClass]]] = {
    # K1 (catch runs)
    Reason.CATCH_LIVE: ("End the catch with n3ds_catch_end, then ask again.", frozenset({R})),
    Reason.CATCH_STOPPED: (
        "Stopped. svcBreak: n3ds_continue/n3ds_catch_end; our break: n3ds_step_over_break. Fault: stock route kill_if_stopped; link route HOME's Close, else hold power.",
        frozenset({R, F}),
    ),
    Reason.CATCH_LOST_STOPPED: (
        "App was stopped under the debugger: at Luma's crash screen press A; if frozen, hold power (never Rosalina Reboot); then the human clears the latch.",
        frozenset({U}),
    ),
    Reason.CATCH_LOST: (
        "The debugger connection dropped; look at the console (n3ds_screenshot); if the server is latched the human clears it; then start a new catch run.",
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
    Reason.C10_SCAN_HIT: ("A person says yes at the guard window to send it, or names the finds in the policy.", frozenset({R})),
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
    Reason.ROOM_MIC_NOT_ALLOWED: ("The room microphone needs the human's yes for this run.", frozenset({R})),
    Reason.AUDIO_BUSY: ("Another audio capture holds the Mac's audio input; ask again when it ends.", frozenset({R})),
    # mcp-336: sound over the link
    Reason.SOUND_TAP_ABSENT: ("The running app has no sound tap; build it with the sound tap on, or use the cable input.", frozenset({R})),
    Reason.SOUND_RATE_TOO_HIGH: ("Stereo and full are refused while the debugger is on; use mono.", frozenset({R})),
    Reason.SOUND_NONE_RECEIVED: ("No sound chunk arrived over the link; the human looks at the console and the link, and clears the latch at the guard, before any new capture.", frozenset({U})),
    Reason.SOUND_STARTED_SILENT: ("The capture started but no sound chunk came and it was stopped; check the link and the app, then ask again.", frozenset({F})),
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
    Reason.KIT_ABSENT: ("the kit app is not installed with a reviewed hash; install it (docs/user/kit/hand-setup.md).", frozenset({R})),
    Reason.KIT_HASH_UNREVIEWED: ("Install the kit app build the security review passed; a new build waits for its review.", frozenset({R})),
    Reason.KIT_REFUSED: ("The kit app refused (its reason is above); n3ds_kit_status shows what it allows.", frozenset({R})),
    Reason.KIT_NO_RESULT: ("The kit app left no result; read its journal (n3ds_kit_status) before anything else, then the human clears the latch.", frozenset({U})),
    Reason.JOURNAL_UNSURE: ("A file under /luma/titles may be ours or yours; look at it (n3ds_kit_status names it); the human decides about it and clears the latch.", frozenset({U})),
    Reason.ARCHIVE_UNSURE: ("Save may be half restored. The human clears the latch first; then, if the reply names a fresh copy, n3ds_kit_save(op=\"in\"/\"ext_in\", copy=<n>); else check it.", frozenset({U})),
    Reason.RESTORE_PARTIAL: ("The extdata is a mix of old and new files; the human clears the latch first, then put back the fresh copy named above with n3ds_kit_save(op=\"ext_in\", copy=<n>).", frozenset({U})),
    Reason.RESTORE_REFUSED: ("The console refused the restore; keep the current save, or put the fresh copy named above back with n3ds_kit_save(op=\"in\", copy=<n>).", frozenset({F})),
    Reason.GAME_PATCHING_OFF: ("Turn game patching on in Luma's settings (once, by hand), then ask again.", frozenset({R})),
    Reason.PLUGIN_LOADER_OFF: ("Turn the plugin loader on in the Rosalina menu (once, by hand), then ask again.", frozenset({R})),
    Reason.TITLE_FAULTED: ("The title is stopped on a fault and cannot run on; read it (n3ds_catch_log), then end the catch.", frozenset({R})),
    Reason.MEM_READBACK_DIFFERS: ("The bytes read back differ from the ones written (the title may rewrite them); try n3ds_mem_freeze.", frozenset({F})),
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
    Reason.BATTERY_LOW: ("The console's battery is low or cannot be read; connect the charger, then ask again.", frozenset({R})),
    Reason.DISK_LOW: ("The Mac has too little free space for the video; free some, then ask again.", frozenset({R})),
    Reason.VIDEO_TOO_BIG: ("The encode grew past its size bound and was stopped; try fps=0.", frozenset({F})),
    Reason.RECORD_OPEN: ("That record is still being written; wait for n3ds_record to finish, then ask again.", frozenset({R})),
    # K13
    Reason.EMULATOR_UNAVAILABLE: ("The emulator harness is not installed here; install libazahar-py (or run the emulator half on the PC worker), then ask again.", frozenset({R})),
    # K16: the reasons that predate the kit (the tools' own codes). A line that says nothing about what was sent is for every kind the code raises it as.
    # Gate, steps 1 to 7.
    # mcp-354, unattended use: what the agent does, then what a person does.
    Reason.PARKED: ("Report it and go on with other work; a person must do the hand step in the text.", R_ONLY),
    Reason.POLICY_REFUSED: ("Report it and go on with other work; if the text above names the policy, a person runs `3ds-mcp policy doctor` and fixes what it names.", R_ONLY),
    Reason.NEEDS_HUMAN: ("Report it and go on with other work; a person does this at the Mac or the console.", R_ONLY),
    Reason.NEEDS_ADOPT: ("Report it and go on with other work; a person adopts the item named, once.", R_ONLY),
    Reason.FIRST_SETUP_MISSING: ("Report it and go on with other work; a person does the first set-up step named.", R_ONLY),
    Reason.ONE_WAY_SCREEN: ("Send no input there; report it and go on with other work; a person takes the console on from that screen.", R_ONLY),
    Reason.LOOK_FIRST: ('Look at the lower screen (n3ds_screen which="bottom" scale=1), then ask again; if still refused, report it and a person looks.', R_ONLY),
    Reason.APP_NOT_LISTED: ("Only n3ds_home is sent while that app runs or is suspended; go on with other work; a person closes it or lists it in the policy.", R_ONLY),
    Reason.NEVER_KEYS: ("Leave that combination out; if the step needs it, report it and a person presses it.", R_ONLY),
    Reason.NOT_PROVEN_YET: ("Report it and go on with other work; a person runs it attended until it is proven.", R_ONLY),
    Reason.SWITCHED_OFF: ("Report it and go on with other work; a person switches it on in the guard app or the rules if they want it.", R_ONLY),
    Reason.ASKED: ("Go on with other work; make the very same call again once a person said yes, never a changed one to get around the question.", R_ONLY),
    Reason.CHAT_LIMIT: ("Go on with work that needs no console and try later.", R_ONLY),
    Reason.CHAT_ENDED: ("Report it and go on without the consoles; a new chat may use them.", R_ONLY),
    Reason.TIME_OVER: ("Go on with work that needs no console; free tools still run, to stop or to let go.", R_ONLY),
    Reason.SWITCHES_UNSET: ("Report it; a person sets the switches in the guard app.", R_ONLY),
    Reason.SWITCH_FORBIDDEN: ("Report it and go on with other work; a person allows agents in the menu bar icon.", R_ONLY),
    Reason.NET_NO_RUN: ("Open a run with n3ds_run_start, then start the fixture again.", R_ONLY),
    Reason.NET_NO_ROUTE: ("Check the console is on your own network and this Mac has a route to it, then start again.", R_ONLY),
    Reason.NET_PORT_BUSY: ("Free the script's fixed port or set it to 0 in the script, then start the fixture again.", RF),
    Reason.NET_NOT_RUNNING: ("Start the fixture in the open run with action='start', then ask again.", R_ONLY),
    Reason.NET_CHECK_FAILED: ("Read the counts in the data and the request log, then fix the app or the check.", F_ONLY),
    Reason.NET_LOG_UNREADABLE: ("Read the run's net folder; the human who checks it clears the latch.", U_ONLY),
    Reason.NET_STOP_UNCONFIRMED: ("Restart this server to close the fixture; the human who checks it clears the latch.", U_ONLY),
    Reason.NET_NOT_OWN_BUILD: ("Use the manifest of a build of your own that has a net key.", R_ONLY),
    Reason.QUIET_HOURS: ("Go on with other work and ask again after the quiet hours; a person may change them in the policy file.", R_ONLY),
    Reason.NOT_REGISTERED: ("That tool is not registered on this server; check its name and the tool group the server started with, then ask again.", R_ONLY),
    Reason.INERT: ("The server is inert; fix the console setting its start-up report names, restart it, then ask again.", R_ONLY),  # no raise site today
    Reason.FLAG_OFF: ("Flag off: a calibration flag comes from its sitting, a console permission by hand; n3ds_kill checks an app closed from HOME, else close the app at the console.", R_ONLY),
    Reason.CLOSE_FROM_HOME: ("A close from here leaves HOME's card stale and the app freezes on reopen; close it from HOME: press HOME, tap Close, confirm.", R_ONLY),
    Reason.FENCE_NO_RECORD: ("The call has no fence record; the AI asks again as a new call, not a replay.", R_ONLY),
    Reason.FENCE_UNAVAILABLE: ("The fence could not be checked, so the call was stopped; ask again, and read the server log if it repeats.", R_ONLY),
    Reason.LOCK_HELD: ("Another server session holds the machine lock (its pid is named); wait, or go on with other work, then ask again.", R_ONLY),
    Reason.STATE_DIR_UNUSABLE: ("The server's state folder cannot be written; free space or fix its permissions, then ask again.", RF),
    Reason.BUSY: ("Another job of this server is still running; wait for it to end or cancel it, then ask again.", RF),
    Reason.LATCH_SET: ("An earlier UNKNOWN latched the server; a person opens the guard, looks at the console and the human clears the latch there first.", R_ONLY),
    Reason.GUARD_UNREACHABLE: ("The guard did not answer; a person starts it or the keeper, then ask again. A read of the card with route=\"ftp\" needs no guard.",
                               R_ONLY),
    Reason.GUARD_TOO_OLD: ("The guard app is older than this server needs; update the guard app, then ask again.", R_ONLY),
    Reason.GUARD_NOT_BOUND: ("A person clicks \"Allow 2 hours\" in the guard app, or presses b in the guard window (the client's code is named); then ask again.", R_ONLY),
    Reason.LEASE_NONE: ("A person gives time: \"Allow 2 hours\" in the guard app, or g in the guard window; then ask again.", R_ONLY),
    Reason.LEASE_SHORT: ("The guard's lease is shorter than this call needs; a person gives more time at the guard, then ask again.", R_ONLY),
    Reason.LUMA_VERSION: ("This Luma3DS version is not accepted (the accepted ones are named); update or roll back Luma by hand, then ask again.", RF),
    Reason.DEBUGGER_OFF: ("The debugger is off or did not answer; check it in Rosalina's menu on the console, then ask again.", RF),
    Reason.GDB_UNAVAILABLE: ("The debugger connection is not usable; check that the debugger is on and the console answers, then ask again.", RF),
    Reason.BAD_ARGUMENT: ("An argument is wrong or not allowed; read the text above, fix that argument, then ask again.", RF),
    Reason.CONTEXT_UNKNOWN: ("The server does not know which screen the console is on; look at it (n3ds_screenshot), set it with n3ds_context, then ask again.", RF),
    Reason.PLAY_FAILED: ("The input did not play out; look at the console (n3ds_screenshot) to see where it stands, then try again.", F_ONLY),
    Reason.GUARD_LOST: ("The guard went away during a play and neutral was sent directly; restart the guard, look at the console; the human clears the latch.", U_ONLY),
    Reason.DEADLINE: ("The step ran out of time; look at the console, then ask again (with a longer timeout if the tool has one).", RF),
    Reason.CANCELLED: ("The call was cancelled; look at the console to see what was done, then ask again.", RF),
    Reason.INTERNAL: ("The server hit an unexpected fault; read the text and the server log, look at the console, then ask again.", RF),
    Reason.BUILD_MISMATCH: ("The running app is not the build the accepted manifest names; build it again, accept its manifest, then ask again.", RF),
    Reason.HALT_BUDGET: ("That read needs the app halted longer than the halt budget allows; ask for fewer bytes in one call.", R_ONLY),
    Reason.TARGET_CRASHED: ("The app stopped on a signal while attached; look at the console (n3ds_screenshot), collect the crash; the human clears the latch.", U_ONLY),
    Reason.MENU_UNPROVEN: ("The Rosalina menu may be open; look at the console and close it by hand; the human clears a latch; then call n3ds_context and ask again.", RU),
    Reason.MENU_COMBO: ("That input holds, or may hold, the Rosalina menu combo; change the buttons so the combo is not held, then ask again.", R_ONLY),
    Reason.PATH_POLICY: ("That path is outside what the file policy allows; use a path inside the allowed folder or a granted root.", R_ONLY),
    Reason.STREAM_RUNNING: ("A stream is already running; end it with n3ds_stream_stop, then ask again.", R_ONLY),
    Reason.NTR_RUNNING: ("The other kind of stream is running, and the two never run together; end it first, then ask again.", R_ONLY),
    Reason.NO_STREAM: ("No stream is running; start one with n3ds_stream_start.", R_ONLY),
    Reason.START_IN_PROGRESS: ("A stream start is still connecting, so the stop sent nothing; wait a moment, then ask again.", R_ONLY),
    Reason.SCREEN_ABSENT: ("That screen is not in the stream or the record; ask for a screen it holds, or start the stream with that screen.", R_ONLY),
    Reason.HEALTH_DUE: ("The console link was lost; run n3ds_screenshot first, then ask again. In the test app n3ds_ir_health works too (debugger on, or a person at the window).", R_ONLY),
    # Install and send.
    Reason.TEMPLATE_MISMATCH: ("The screen does not match the saved template; look at the console, then take a new template or ask again.", R_ONLY),  # no raise site today
    Reason.CLOCK_STALE: ("The console clock is stale; let it settle or set it, then ask again.", R_ONLY),  # no raise site today
    Reason.FBI_VERSION: ("The FBI on the console is not a version this server knows; install the supported one, then ask again.", R_ONLY),  # no raise site today
    Reason.NO_PROMPT: ("The console showed no prompt where one was needed; look at it (n3ds_screenshot), then ask again.", R_ONLY),  # no raise site today
    Reason.NO_LAUNCH: ("The app did not launch; look at the console, then launch it again.", R_ONLY),  # no raise site today
    Reason.WRONG_PROCESS: ("A different process is running than the one asked for; close it, then ask again.", R_ONLY),  # no raise site today
    Reason.CIA_INVALID: ("The CIA file is not valid; build it again, then send it.", R_ONLY),  # no raise site today
    Reason.CIA_ENCRYPTED: ("Build the CIA with content 0 unencrypted (its NCCH marked NoCrypto), then send it again; 3DS-MCP never decrypts.", R_ONLY),
    Reason.NO_PROOF: ("Nothing proved the install; look at the console and its title list, then ask again.", R_ONLY),  # no raise site today
    Reason.NOT_FBI: ("The program on screen is not FBI; open FBI on the console, then ask again.", R_ONLY),  # no raise site today
    Reason.NO_LISTENER: ("Nothing listens on the console for the send; open the receiving app (FBI or the network loader), then ask again.", R_ONLY),  # no raise site today
    Reason.NO_ACK: ("The console never acknowledged the send; check Wi-Fi and the receiving app, then send again.", R_ONLY),  # no raise site today
    Reason.NO_GET: ("The console never fetched the file; check Wi-Fi and that the receiver is waiting, then send again.", R_ONLY),  # no raise site today
    Reason.ANSWERED_NO: ("The human did not say yes at the guard window; ask again only when the human wants it, and wait for the yes.", R_ONLY),
    Reason.PARTIAL_TRANSFER: ("The transfer stopped part way and the partial file is not usable; send it again.", F_ONLY),
    Reason.SAVE_IN_TITLE: ("The link installs only titles with no save archive; keep saves on the SD card and build the app with save_size 0.", R_ONLY),
    Reason.TITLE_MISMATCH: ("The CIA's title ID is not the app's; build the right app, then send it again.", R_ONLY),
    Reason.SAVE_MISSING: ("A required save file is missing (named above); start the app once so it writes it, then ask again.", R_ONLY),
    Reason.SAVE_TOO_LARGE: ("The save copy is over the size or time allowed; lower save_copy_kib in the manifest, then ask again.", RF),
    Reason.SAVE_COPY_SHORT: ("The save copy is shorter than the save; copy it again.", F_ONLY),  # no raise site today
    Reason.APP_RUNNING: ("An app is open, or may be: close it first, then ask again.", R_ONLY),
    Reason.NOT_KILL_SAFE: ("The app is not safe to close right now; wait until it is idle, then ask again.", R_ONLY),  # no raise site today
    Reason.NOT_SUSPENDED: ("The app is not suspended; suspend it, then ask again.", R_ONLY),  # no raise site today
    Reason.NOT_QUIET: ("The console is not quiet; wait until nothing runs on it, then ask again.", R_ONLY),  # no raise site today
    Reason.FILES_CHANGED: ("The files on the card changed under the tool (the text names them); look at them, then ask again.", R_ONLY),
    Reason.NEEDS_CONFIRM: ("This needs a human at the guard window; start the guard app, and the human must say yes.", R_ONLY),
    # The debug probe.
    Reason.PROBE_ABSENT: ("The app has no debug probe answering; build it with the probe, start it, wait for its boot block, then ask again.", R_ONLY),
    Reason.PROBE_ABI: ("The app's probe is too old for that command; build the app again with the current probe, then ask again.", RF),
    Reason.PROBE_NONCE: ("The boot block's nonce differs from the one the server holds; restart the app so it writes a fresh boot block, then ask again.", R_ONLY),
    Reason.PROBE_CLOCK: ("The probe's clock fault is named above; restart the app so its clock starts clean, then ask again.", RF),
    Reason.APP_NOT_RUNNING: ("The app is not running; launch it, then ask again.", R_ONLY),
    Reason.PROBE_HUSHED: ("A hush window is open for this app (the time left is named); ask again when it ends.", R_ONLY),
    Reason.PROBE_FRAME_TOO_SLOW: ("That frame needs more time than probe_frame_max_s allows; build the app with a smaller MCPPROBE_FRAME_BYTES.", R_ONLY),
    Reason.PROBE_NAME_TAKEN: ("That name is taken in the run folder with other bytes; use a new name, or just ask again if the text says the session was renewed.", RF),
    Reason.PROBE_NO_ANSWER: ("The app gave no answer; check that it runs and has finished the recording, then ask again.", F_ONLY),
    Reason.PROBE_BAD_ANSWER: ("The app answered something the server cannot read; look at the console, then ask again; if it repeats, rebuild the app.", F_ONLY),
    Reason.PROBE_NO_FRAME: ("The app was built with frames compiled out; build it with MCPPROBE_FRAME_BYTES above zero.", F_ONLY),
    Reason.PROBE_NO_EYE: ("The app holds no frame of that eye; ask for another eye or screen.", F_ONLY),
    Reason.PROBE_TOO_BIG: ("The frame does not fit the app's frame section; rebuild the app with a larger MCPPROBE_FRAME_BYTES.", F_ONLY),
    Reason.PROBE_TORN: ("The frame changed while it was read; ask again.", F_ONLY),  # no raise site today
    Reason.PROBE_HELLO_UNANSWERED: ("The hello got no answer and has no expiry, so the app may still act on it; look at the console; the human clears the latch.", U_ONLY),
    Reason.PROBE_HUSH_UNREADABLE: ("A hush may be set and cannot be read; probe tools stay refused until the time named above; look at the console; the human clears the latch.", U_ONLY),
    Reason.PROBE_MARKER_UNSURE: ("The probe marker's state is unsure; look at the console and the app's files; the human clears the latch.", U_ONLY),
    Reason.NOT_SETTLED: ("The region changed but never held still; ask again with a longer timeout_s.", F_ONLY),
    # The Rosalina-MCP link.
    Reason.LINK_UNREACHABLE: ("The console is not reachable; wake it, check Wi-Fi and that Rosalina-MCP is on, then ask again.", R_ONLY),
    Reason.LINK_NOT_PAIRED: ("Pair this server with the console (the pairing step, by hand), then ask again.", RF),
    Reason.LINK_INERT: ("The Rosalina-MCP build does not match this Luma or console, so it went inert; install the matching build (3ds-mcp rosalina check), then ask again.", R_ONLY),
    Reason.LINK_BAD_KEY: ("The stored key is not the one on the console; pair the two again, by hand, then ask again.", R_ONLY),
    Reason.LINK_UNSUPPORTED: ("The console does not offer that over the link (a stock console or an older link); use the stock route or update Rosalina-MCP.", R_ONLY),
    Reason.LINK_LOST: ("The link dropped before the answer came; look at the console, then ask again.", F_ONLY),
    Reason.LINK_ERROR: ("The console answered with an error (its code is in the data); read it, then change the request or ask again.", RF),
    Reason.LINK_PROTOCOL: ("The peer broke the link rules and the connection was closed; ask again, and update Rosalina-MCP on the console if it repeats.", F_ONLY),
    Reason.NO_GO: ("The preflight found checks that did not pass (listed above); fix each one, then run n3ds_preflight again.", R_ONLY),
    Reason.NEEDS_SEED: ("The CIA's content needs a seed, so the console cannot install it from a file; use a title that needs none.", R_ONLY),
    Reason.TITLE_EXISTS: ("The title is installed and replace is never; use replace=\"own\" for a copy this link installed, or replace=\"any\" (the human answers at the guard).", R_ONLY),
    Reason.NOT_OWNED: ("A title not installed by this link: an install needs replace=\"any\" (the human answers there); a launch needs allow_launch = any in mcp.ini. Never delete one.", R_ONLY),
    Reason.NOT_GRANTED: ("That folder is outside the granted roots; the human grants the folder first, then ask again.", R_ONLY),
    Reason.GRANT_NEVER: ("That folder can never be granted (system and Luma paths, the card root); choose another folder.", R_ONLY),
    Reason.LINK_UNSETTLED: ("The link could not prove what happened; look at the console; the human clears the latch.", U_ONLY),
    Reason.MODULE_UPDATE_OFF: ("A person at the Mac can run `3ds-mcp rosalina update --apply`; do not try another way.", R_ONLY),
    Reason.NOT_BUILT: ("That route needs the kit link, which is not wired on this server; use another route.", R_ONLY),
    Reason.STREAM_BUSY: ("Both of the Mac's stream slots are in use; stop a stream, then ask again.", R_ONLY),
    Reason.RECIPE_CONSOLE: ("A step names another console than the run's pin; fix the console in the recipe, then start the run again.", R_ONLY),
    Reason.CONSOLE_REQUIRED: ("No recipe run is open; start one with n3ds_recipe_start.", R_ONLY),
    Reason.FTP_UNREACHABLE: ("Nothing on port 5000 greeted like ftpd; open ftpd on the console, or use another route, then ask again.", R_ONLY),
    Reason.FTP_LOGIN: ("ftpd did not accept the login; check the FTP login in the settings, or turn the password off in ftpd, then ask again.", R_ONLY),
    Reason.FTP_LOST: ("The FTP connection dropped or ran out of time; look at the console, then ask again.", F_ONLY),
    Reason.FTP_ERROR: ("Read the text: it says what is on the card now; change the request or ask again. An ftpd number, when there is one, is in the data.", F_ONLY),
    Reason.FTP_UNSETTLED: ("FTP could not prove what happened; look at the console; the human clears the latch.", U_ONLY),
    Reason.FTP_NOT_PROVEN: ("FTP cannot prove it reached this console; use the link (pair it), or the stock route, or read only.", R_ONLY),
}


# What an UNKNOWN result of a reason whose REFUSED/FAILED line says "ask again" must say instead (K16-FIXA M1, m4): the send
# may have landed, so nothing is repeated before the human has looked; only the guard's clear_latch clears the latch.
UNKNOWN_LOOK_LINE = "Outcome unknown, server latched: the human looks at the console and clears the latch at the guard; find out what landed before repeating the call."
UNKNOWN_LINES: Mapping[Reason, str] = {
    Reason.DEADLINE: UNKNOWN_LOOK_LINE,
    Reason.CANCELLED: UNKNOWN_LOOK_LINE,
    Reason.INTERNAL: UNKNOWN_LOOK_LINE,
    Reason.PLAY_FAILED: UNKNOWN_LOOK_LINE,
    Reason.CONTEXT_UNKNOWN: "The screen is unknown and the server is latched: the human looks at the console and clears the latch at the guard; then call n3ds_context.",
}

#: MULTI-CONSOLE's own fix lines (not KIT-PLAN's table, so kept apart from ``FIX_LINES``: ``test_fixlines`` checks that
#: mapping against the kit plan's kinds). MC-1b1 adds the rest of section 2.3's reasons here.
MC_FIX_LINES: Mapping[Reason, tuple[str, frozenset[ResultClass]]] = {
    Reason.KEY_SHARED: ("Two consoles hold one link key; re-key one: rosalina install --sd MOUNT --console <id> --new-key.", frozenset({F})),
    Reason.CONSOLE_HOST_DUPLICATE: ("Two consoles use one address; give each its own in its console.toml (a DHCP reservation helps).", frozenset({F})),
    Reason.CONSOLE_UNKNOWN: ("That console id is not configured; read the ids from n3ds_status and ask again.", frozenset({R})),
    Reason.CONSOLE_DISABLED: ("That console is configured but switched off in its console.toml; enable it, restart the server, then ask again.", frozenset({R})),
    Reason.RELEASED: ("That console was released and is not back yet; wait until the time n3ds_status gives, then ask again.", frozenset({R})),
    Reason.POWERED_OFF: ("That console was switched off; a person switches it on by hand. Go on with other work until then.", frozenset({R})),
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
    if kind is ResultClass.UNKNOWN and reason in UNKNOWN_LINES:
        line = UNKNOWN_LINES[reason]
        return text if text.endswith(line) else (f"{text} {line}" if text else line)
    if entry is None or kind not in entry[1]:
        return text
    line = STIMULUS_BUSY_LINE if reason is Reason.AUDIO_BUSY and text.startswith(STIMULUS_BUSY_PREFIX) else entry[0]
    if text.endswith(line):
        return text
    return f"{text} {line}" if text else line
