# SPDX-License-Identifier: GPL-3.0-or-later
# Host tests of the pure-C core (rosalina-mcp/src/core). Runs on the build PC through tools/pc/build-pc, never on the Mac.
#   make -C rosalina-mcp/host test
# CC: clang when the host has it, else cc. SAN=1 adds ASan and UBSan (the slices from M1a on need them; the PC's
# toolchain may not have them, see NOTES). Warnings are errors from the first file on (C golden rule 10).
CC ?= cc
ifeq ($(shell command -v $(CC) >/dev/null 2>&1 && echo yes),)
$(error host C compiler '$(CC)' not found: the host tests must not be skipped)
endif
CFLAGS ?= -std=c11 -O1 -g
# the four self-test switches travel together here (SZ-1, PLAN 3.5): the host build holds every self-test the console sets can hold
ST_SWITCHES := -DMCP_SELFTEST -DMCP_SELFTEST_TIMING -DMCP_SELFTEST_RADIO -DMCP_SELFTEST_BOOT
CFLAGS += -Wall -Wextra -Werror -Wpedantic $(ST_SWITCHES) -DMCP_HOST_TEST
ifeq ($(SAN),1)
CFLAGS += -fsanitize=address,undefined -fno-omit-frame-pointer
endif

TESTS := test_smoke test_sha256
TESTS += test_hmac test_b32 test_numtext test_crc32 test_proto test_ini test_lists
# SAN=1 builds into its own folder: a leftover ASan binary run without the ASan DLL on PATH dies silently (2026-11-23)
BUILD := build$(if $(filter 1,$(SAN)),-san,)

# M1a-2: policy, journal, replace sequences
TESTS += test_policy test_journal test_fsseq

# AU1a: the update trial pair (record, boot decision, apply with undo, rollback, timer) over the in-memory card
TESTS += test_trial test_trial_walk

# M1s-1: shot core and fake console (host/plat_posix.c is the host side of plat.h's screens, time, random, sockets)
TESTS += test_pixfmt test_session test_shot test_fakeconsole

# M1b-1: pairing, roles, link commands, the sleep machine
TESTS += test_link test_ops test_radio test_radio_lock test_radio_off

# M6a: the file commands and the folder grants
TESTS += test_fs test_fs_console test_update

# M8a: the JPEG writer over the vendored JPEGENC, once with the host's own bit-writer and once with the 32-bit one the ARM11 takes
TESTS += test_jpeg test_jpeg32
TESTS += test_stream test_shot_jpeg

# S1-1: the send levers, the timing record, the burst and the send test
TESTS += test_shot_speed test_shot_speed_rel

# M2-1: the start-up decisions, the ini's values for the link, the boot.log line, the random fallback's mixing
TESTS += test_autostart test_autostart_old test_autostart_off

# M2-2: the network reasons and release timer, the MCP page's lines and keys
TESTS += test_page

# S2-1: the lossless screenshot format (MCP_LOSSLESS); the fake console has it too (--lossless)
TESTS += test_lossless
# S2-1 fix: the same shot test built without MCP_LOSSLESS (format 2 refused, no bit 13), as the h1c and h1b-sense console sets are
TESTS += test_shot_nolz

# SN-1: the sensor probe's pure parts (result lines, the holder-check decision, the numbers of a picture and a sound)
TESTS += test_sense_probe

# M7-1: titles on the console (the fake AM is host/plat_am.c, linked with the command layer)
TESTS += test_title test_title_off

# TN-1: touch navigation of the Rosalina list menus (ROSALINA-TOUCH-PLAN rev 1): two-tap default, and the one-tap switch
TESTS += test_touchnav test_touchnav_one

# M5-1: arming (the peer filter, the fake's model, STATUS bytes 110 and 111) and the build without it
TESTS += test_arm test_arm_off

# LF-1: launching and closing an SD application (the fake launcher is in plat_posix.c) and the build without MCP_LAUNCH
TESTS += test_app test_app_off test_app_glue test_trial_glue test_early_glue
# MCP_APP_CLOSE (a debug build only, never a release): the same two test files with the switch on, so the core is tested both ways;
# the fake console is built with it too (a compile check of its --app-home-route and --app-close-stuck)
TESTS += test_app_close test_app_glue_close

# UPD-SWAP: the module file swap guard (src/glue/mcp_swap.h)
TESTS += test_swap
# AU3b2: Mcp_OnPreTerm and gap_wait (src/glue/mcp_preterm.inc), with the guard and without
TESTS += test_preterm test_preterm_off
# AU2a: the build without MCP_AUTO_UPDATE (every console set until AU3) answers 0x52 and 0x53 UNSUPPORTED, clears capability bit 16, keeps STATUS at 136 (120 without the radio)
TESTS += test_update_off test_update_off_nr test_update_nokey

.PHONY: test clean tsan bench
test: $(addprefix $(BUILD)/,$(TESTS)) $(BUILD)/fakeconsole $(BUILD)/fakeconsole_close $(BUILD)/fakeconsole_au
	@for t in $(TESTS); do echo "== $$t"; if [ "$$t" = test_fakeconsole ]; then $(BUILD)/$$t $(BUILD)/fakeconsole $(BUILD)/fakeconsole_au; else $(BUILD)/$$t; fi || { echo "FAIL $$t: exit $$?"; exit 1; }; done
	@echo "host tests green"

$(BUILD)/%: %.c | $(BUILD)
	$(CC) $(CFLAGS) -o $@ $<

# tests that link core files: name the sources after the test
$(BUILD)/test_sha256: test_sha256.c ../src/core/sha256.c ../src/core/sha256.h | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_sha256.c ../src/core/sha256.c

# M1a-1: frames and parsers. Every rebuild when any core header changes.
M1A1_H := $(wildcard ../src/core/*.h)
$(BUILD)/test_hmac: test_hmac.c ../src/core/hmac.c ../src/core/sha256.c $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_hmac.c ../src/core/hmac.c ../src/core/sha256.c
$(BUILD)/test_b32: test_b32.c ../src/core/b32.c $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_b32.c ../src/core/b32.c
$(BUILD)/test_touchnav: test_touchnav.c ../src/core/touchnav.c $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_touchnav.c ../src/core/touchnav.c
$(BUILD)/test_touchnav_one: test_touchnav.c ../src/core/touchnav.c $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -DTOUCHNAV_TWO_TAP=0 -o $@ test_touchnav.c ../src/core/touchnav.c
$(BUILD)/test_numtext: test_numtext.c ../src/core/numtext.c $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_numtext.c ../src/core/numtext.c
$(BUILD)/test_crc32: test_crc32.c ../src/core/crc32.c $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_crc32.c ../src/core/crc32.c
$(BUILD)/test_proto: test_proto.c ../src/core/proto.c ../src/core/hmac.c ../src/core/sha256.c $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_proto.c ../src/core/proto.c ../src/core/hmac.c ../src/core/sha256.c
$(BUILD)/test_ini: test_ini.c ../src/core/ini.c ../src/core/numtext.c $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_ini.c ../src/core/ini.c ../src/core/numtext.c
$(BUILD)/test_page: test_page.c ../src/core/page.c ../src/core/netctl.c ../src/core/ini.c ../src/core/numtext.c ../src/core/lists.c $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_page.c ../src/core/page.c ../src/core/netctl.c ../src/core/ini.c ../src/core/numtext.c ../src/core/lists.c

# AU3a: the delay and the self-check live in bootgate.c with MCP_AUTO_UPDATE and in autostart.c without it, so every target that
# links autostart.c links bootgate.c too (empty without the switch), and test_autostart runs in both forms
AUTOSTART_SRC := ../src/core/autostart.c ../src/core/bootgate.c ../src/core/rngfb.c ../src/core/ini.c ../src/core/numtext.c ../src/core/sha256.c
$(BUILD)/test_autostart: test_autostart.c $(AUTOSTART_SRC) $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_autostart.c $(AUTOSTART_SRC)
$(BUILD)/test_autostart_off: test_autostart.c $(AUTOSTART_SRC) $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -UMCP_AUTO_UPDATE -o $@ test_autostart.c $(AUTOSTART_SRC)
# the same test with the Old consoles switch on (MULTI-CONSOLE 5.1 item 1): family 0 goes on to the version tests
$(BUILD)/test_autostart_old: test_autostart.c $(AUTOSTART_SRC) $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -DMCP_OLD3DS_OK -o $@ test_autostart.c $(AUTOSTART_SRC)
$(BUILD)/test_sense_probe: test_sense_probe.c ../src/core/sense_probe.c ../src/core/sense_probe.h | $(BUILD)
	$(CC) $(CFLAGS) -DMCP_PROBE_SETSENSE -o $@ test_sense_probe.c ../src/core/sense_probe.c
$(BUILD)/test_lists: test_lists.c ../src/core/lists.c ../src/core/numtext.c $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_lists.c ../src/core/lists.c ../src/core/numtext.c

$(BUILD)/test_policy: test_policy.c ../src/core/policy.c ../src/core/policy.h ../src/core/plat.h policy_vectors.txt | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_policy.c ../src/core/policy.c

$(BUILD)/test_journal: test_journal.c ../src/core/journal.c ../src/core/journal.h ../src/core/plat.h plat_mem.c plat_mem.h | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_journal.c ../src/core/journal.c plat_mem.c

$(BUILD)/test_fsseq: test_fsseq.c ../src/core/trial.c ../src/core/trial.h plat_trial.c plat_trial.h ../src/core/fsseq.c ../src/core/fsseq.h ../src/core/journal.c ../src/core/journal.h ../src/core/sha256.c ../src/core/lists.c ../src/core/numtext.c ../src/core/lists.h ../src/core/plat.h plat_mem.c plat_mem.h | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_fsseq.c ../src/core/fsseq.c ../src/core/journal.c ../src/core/sha256.c ../src/core/lists.c ../src/core/numtext.c ../src/core/trial.c plat_trial.c plat_mem.c

$(BUILD)/test_trial: test_trial.c ../src/core/trial.c ../src/core/trial.h ../src/core/sha256.c ../src/core/journal.h ../src/core/plat.h plat_mem.c plat_mem.h | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_trial.c ../src/core/trial.c ../src/core/sha256.c plat_mem.c

$(BUILD)/test_trial_walk: test_trial_walk.c ../src/core/trial.c ../src/core/trial.h | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_trial_walk.c ../src/core/trial.c

# M1s-1
M1S1_CORE := ../src/core/numtext.c ../src/core/journal.c ../src/core/session.c ../src/core/cmd.c ../src/core/cmd_sys.c ../src/core/cmd_link.c ../src/core/cmd_shot.c ../src/core/shot_timing.c ../src/core/cmd_fs.c ../src/core/fsseq.c ../src/core/policy.c ../src/core/lists.c ../src/core/ini.c ../src/core/crc32.c ../src/core/b32.c ../src/core/pixfmt.c ../src/core/proto.c ../src/core/hmac.c ../src/core/sha256.c
M1S1_CORE += ../src/core/cmd_title.c ../src/core/cia.c plat_am.c
# LF-1: APP_LAUNCH and APP_CLOSE (its body is behind MCP_LAUNCH, the build without it links none of it)
M1S1_CORE += ../src/core/cmd_app.c
# M5-1: the peer filter of ARM (its body is behind MCP_ARM, the build without it links none of it)
M1S1_CORE += ../src/core/arm_filter.c
# AU2a (A2-1): the update trial (behind MCP_AUTO_UPDATE) and its host card, plat_trial.c: TrialFs_* over plat_mem. test_trial keeps its own definitions
M1S1_CORE += ../src/core/trial.c plat_trial.c
M1S1_DEPS := $(M1S1_CORE) plat_trial.h ../src/core/trial.h plat_am.h plat_posix.c plat_posix.h plat_mem.c plat_mem.h testmac.h $(M1A1_H)
ifeq ($(OS),Windows_NT)
M1S1_LIBS := -lws2_32
endif
# M8b: cmd.c dispatches STREAM_*, so every target that links the command layer links the stream core and the JPEG writer
# (the 32-bit bit-writer, as on the console; -lm for the writer's tables).
M1S1_CORE += ../src/core/cmd_stream.c ../src/core/jpeg.c
M1S1_DEPS += ../src/core/cmd_stream.c ../src/core/cmd_stream.h ../src/core/jpeg.c ../src/core/jpeg.h ../src/core/crc32.c
M1S1_LIBS += -lm
# S2-1: the lossless coder; the shot core calls it only when built with MCP_LOSSLESS, so every target that links it defines that
M1S1_CORE += ../src/core/lossless.c
M1S1_DEPS += ../src/core/lossless.c ../src/core/lossless.h
CFLAGS += -DMCP_LOSSLESS -DMCP_TITLES -DMCP_ARM -DMCP_RADIO -DMCP_LAUNCH -DMCP_AUTO_UPDATE
# AU2a: the host key of the build (a fixed test value; build.sh passes the real one on the console build)
CFLAGS += -DMCP_FROZEN_KEY_A=0x11223344u -DMCP_FROZEN_KEY_B=0x55667788u
$(addprefix $(BUILD)/,test_session test_shot test_shot_speed test_shot_speed_rel test_link test_ops test_radio test_radio_lock test_radio_off test_fakeconsole test_stream test_shot_jpeg fakeconsole fakeconsole_au): CFLAGS += -DMCP_JPEG_FORCE32
$(BUILD)/test_radio: test_radio.c $(M1S1_DEPS) ../src/core/netctl.c | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_radio.c $(M1S1_CORE) ../src/core/netctl.c plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_radio_lock: test_radio.c $(M1S1_DEPS) ../src/core/netctl.c | $(BUILD)
	$(CC) $(CFLAGS) -DMCP_RADIO_UNDER_LOCK -o $@ test_radio.c $(M1S1_CORE) ../src/core/netctl.c plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_radio_off: test_radio.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -UMCP_RADIO -o $@ test_radio.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_stream: test_stream.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_stream.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_shot_jpeg: test_shot_jpeg.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_shot_jpeg.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
# the .bin is generated (git-ignored, 895 KB); rosalina-mcp/build.sh and the lane gate run the generator on the Mac before shipping
lossless_vectors.bin:
	@echo "lossless_vectors.bin is missing: run python3 -I tools/gen_lossless_vectors.py from the repo root first" >&2; exit 1
$(BUILD)/test_lossless: test_lossless.c lossless_vectors.bin lossless_vectors.txt lossless_scenes.sha $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_lossless.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
# no -DMCP_LOSSLESS (the later -U wins) and no lossless.c: the console form of the sets without the format
M1S1_CORE_NOLZ := $(filter-out ../src/core/lossless.c,$(M1S1_CORE))
$(BUILD)/test_shot_nolz: CFLAGS += -UMCP_LOSSLESS -DMCP_JPEG_FORCE32
$(BUILD)/test_shot_nolz: test_shot.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_shot.c $(M1S1_CORE_NOLZ) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_pixfmt: test_pixfmt.c ../src/core/pixfmt.c $(M1A1_H) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_pixfmt.c ../src/core/pixfmt.c
$(BUILD)/test_session: test_session.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_session.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_shot: test_shot.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_shot.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_shot_speed: test_shot_speed.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_shot_speed.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
# the same test as the release build sees it: no self-test switches, a fixed lever mask from the build define
$(BUILD)/test_shot_speed_rel: test_shot_speed.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(filter-out $(ST_SWITCHES),$(CFLAGS)) -Wno-unused-function -DMCP_SHOT_LEVERS=5u -o $@ test_shot_speed.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_link: test_link.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_link.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_ops: test_ops.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_ops.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_fs: test_fs.c ../src/core/cmd_fs.h $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_fs.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_update: test_update.c ../src/core/cmd_fs.h $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_update.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
# R-N3: the same test_fs built without -DMCP_HOST_TEST, the console form of cmd.c and cmd_fs.c (no journal-less escape)
$(BUILD)/test_fs_console: test_fs.c ../src/core/cmd_fs.h $(M1S1_DEPS) | $(BUILD)
	$(CC) $(filter-out -DMCP_HOST_TEST,$(CFLAGS)) -o $@ test_fs.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
# M7-1 ruling: the console sets without MCP_TITLES (h1c, h1b, h1b-sense) link no title code at all
M1S1_CORE_NOTITLES := $(filter-out ../src/core/cmd_title.c ../src/core/cia.c plat_am.c,$(M1S1_CORE))
$(BUILD)/test_title_off: CFLAGS += -UMCP_TITLES
$(BUILD)/test_title_off: test_title_off.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_title_off.c $(M1S1_CORE_NOTITLES) plat_posix.c plat_mem.c $(M1S1_LIBS)
# M5-1 (question 7): the console sets without MCP_ARM (every set but release and full) answer ARM and DISARM UNSUPPORTED, clear
# capability bit 3, send 0xFF in STATUS bytes 110 and 111, and link none of the filter
M1S1_CORE_NOARM := $(filter-out ../src/core/arm_filter.c,$(M1S1_CORE))
$(BUILD)/test_arm_off: CFLAGS += -UMCP_ARM
$(BUILD)/test_arm_off: test_arm_off.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_arm_off.c $(M1S1_CORE_NOARM) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_arm: test_arm.c ../src/core/arm_filter.c ../src/core/arm_filter.h | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_arm.c ../src/core/arm_filter.c
# LF-1: the console sets without MCP_LAUNCH answer APP_LAUNCH and APP_CLOSE UNSUPPORTED (unknown types) and clear capability bit 15
M1S1_CORE_NOAPP := $(filter-out ../src/core/cmd_app.c,$(M1S1_CORE))
$(BUILD)/test_app_off: CFLAGS += -UMCP_LAUNCH
$(BUILD)/test_app_off: test_app_off.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_app_off.c $(M1S1_CORE_NOAPP) plat_posix.c plat_mem.c $(M1S1_LIBS)
# AU2a (A2-1): no trial.c, no host card, switch off on every object (the global CFLAGS carry -DMCP_AUTO_UPDATE)
M1S1_CORE_NOAU := $(filter-out ../src/core/trial.c plat_trial.c,$(M1S1_CORE))
$(BUILD)/test_update_off: CFLAGS += -UMCP_AUTO_UPDATE
$(BUILD)/test_update_off: test_update_off.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_update_off.c $(M1S1_CORE_NOAU) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_update_nokey: CFLAGS += -UMCP_FROZEN_KEY_A -UMCP_FROZEN_KEY_B -DUPD_NOKEY
$(BUILD)/test_update_nokey: test_update.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_update.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_update_off_nr: CFLAGS += -UMCP_AUTO_UPDATE -UMCP_RADIO
$(BUILD)/test_update_off_nr: test_update_off.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_update_off.c $(M1S1_CORE_NOAU) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_app: test_app.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_app.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_app_close: CFLAGS += -DMCP_APP_CLOSE
$(BUILD)/test_app_close: test_app.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_app.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_app_glue_close: CFLAGS += -DMCP_APP_CLOSE
$(BUILD)/test_app_glue_close: test_app_glue.c ../src/glue/mcp_app.c glue_stub/3ds.h glue_stub/gdb/server.h glue_stub/pmdbgext.h glue_stub/task_runner.h ../src/core/plat.h | $(BUILD)
	$(CC) $(CFLAGS) -Iglue_stub -I../src/glue -I../src/core -o $@ test_app_glue.c
$(BUILD)/fakeconsole_close: CFLAGS += -DMCP_APP_CLOSE -DMCP_JPEG_FORCE32
$(BUILD)/fakeconsole_close: fakeconsole.c screenfile.h $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ fakeconsole.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
# LF-2B: the console glue mcp_app.c compiled on the host against a model of the debugger contexts and PM (glue_stub/)
# AU3a: the frozen card side of the trial (src/glue/mcp_trial.c) over a model of libctru FS
$(BUILD)/test_trial_glue: test_trial_glue.c ../src/glue/mcp_trial.c ../src/glue/mcp_frozen.h glue_stub/3ds.h ../src/core/trial.h ../src/core/sha256.c | $(BUILD)
	$(CC) $(CFLAGS) -Iglue_stub -I../src/glue -I../src/core -o $@ test_trial_glue.c ../src/core/sha256.c
# AU3b: the frozen early file (src/glue/mcp_early.c) over a model of libctru and Luma, with the real trial.c over the in-memory card for G18 and G31
$(BUILD)/test_early_glue: test_early_glue.c ../src/glue/mcp_early.c ../src/glue/mcp_frozen.h glue_stub/3ds.h glue_stub/MyThread.h glue_stub/menu.h glue_stub/utils.h glue_stub/input_redirection.h glue_stub/gdb/server.h glue_stub/pmdbgext.h ../src/core/trial.c ../src/core/trial.h ../src/core/sha256.c ../src/core/bootgate.c ../src/core/bootgate.h plat_trial.c plat_trial.h plat_mem.c plat_mem.h | $(BUILD)
	$(CC) $(CFLAGS) -Iglue_stub -I../src/glue -I../src/core -o $@ test_early_glue.c ../src/core/trial.c ../src/core/sha256.c ../src/core/bootgate.c plat_trial.c plat_mem.c
$(BUILD)/test_app_glue: test_app_glue.c ../src/glue/mcp_app.c glue_stub/3ds.h glue_stub/gdb/server.h glue_stub/pmdbgext.h glue_stub/task_runner.h ../src/core/plat.h | $(BUILD)
	$(CC) $(CFLAGS) -Iglue_stub -I../src/glue -I../src/core -o $@ test_app_glue.c
$(BUILD)/test_swap: test_swap.c ../src/glue/mcp_swap.h | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_swap.c
$(BUILD)/test_preterm: test_preterm.c ../src/glue/mcp_preterm.inc ../src/glue/mcp_swap.h | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_preterm.c
$(BUILD)/test_preterm_off: test_preterm.c ../src/glue/mcp_preterm.inc ../src/glue/mcp_swap.h | $(BUILD)
	$(CC) $(CFLAGS) -UMCP_AUTO_UPDATE -o $@ test_preterm.c
$(BUILD)/test_title: test_title.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_title.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
$(BUILD)/test_fakeconsole: CFLAGS += -UMCP_AUTO_UPDATE
$(BUILD)/test_fakeconsole: test_fakeconsole.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_fakeconsole.c $(M1S1_CORE_NOAU) plat_posix.c plat_mem.c $(M1S1_LIBS)
# AU2a: the fake console stays without MCP_AUTO_UPDATE: it is today's release, and the Mac decoder reads STATUS of 120 or 136 bytes (frames.py), test_shot.py expects 136
$(BUILD)/fakeconsole: CFLAGS += -UMCP_AUTO_UPDATE
$(BUILD)/fakeconsole: fakeconsole.c screenfile.h $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ fakeconsole.c $(M1S1_CORE_NOAU) plat_posix.c plat_mem.c $(M1S1_LIBS)
# AU2b: the second fake console, the one that runs trials: the same source with the switch on, the build number a variable (fake_build.h),
# and no MCP_LAUNCH, as the console's auto set has none (no cmd_app.c, HELLO without capability bit 15, STATUS bytes 94 to 101 all 0xFF)
$(BUILD)/fakeconsole_au: CFLAGS += -DMCP_AUTO_UPDATE -DMCP_BUILD_NUMBER=g_fake_build -include fake_build.h -DMCP_FROZEN_KEY_A=0x11223344u -DMCP_FROZEN_KEY_B=0x55667788u -UMCP_LAUNCH
$(BUILD)/fakeconsole_au: fakeconsole.c fake_build.h screenfile.h $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ fakeconsole.c $(M1S1_CORE_NOAPP) plat_posix.c plat_mem.c $(M1S1_LIBS)

# M8a. The vendored sources are compiled inside jpeg.c (it includes jpegenc.inl), so they are dependencies too.
JPEG_SRC := ../src/core/jpeg.c ../src/core/jpeg.h ../src/core/pixfmt.c ../src/core/pixfmt.h ../src/core/crc32.c ../src/core/crc32.h $(wildcard ../src/vendor/jpegenc/*)
# Nit 12: the native 64-bit bit-writer stores unaligned uint64_t (UBSan "alignment", recovered); the target takes the
# 32-bit writer, so test_jpeg32 must die on any UB, and test_jpeg only drops the alignment check.
ifeq ($(SAN),1)
JPEG_NATIVE_SAN := -fno-sanitize=alignment
JPEG_32_SAN := -fno-sanitize-recover=undefined
endif
$(BUILD)/test_jpeg: test_jpeg.c $(JPEG_SRC) | $(BUILD)
	$(CC) $(CFLAGS) $(JPEG_NATIVE_SAN) -o $@ test_jpeg.c ../src/core/jpeg.c ../src/core/pixfmt.c ../src/core/crc32.c -lm
$(BUILD)/test_jpeg32: test_jpeg.c $(JPEG_SRC) | $(BUILD)
	$(CC) $(CFLAGS) $(JPEG_32_SAN) -DMCP_JPEG_FORCE32 -o $@ test_jpeg.c ../src/core/jpeg.c ../src/core/pixfmt.c ../src/core/crc32.c -lm

# S6: host speed baseline of the JPEG writer, optimised and unsanitised, not part of `test`:
#   make -C rosalina-mcp/host bench
bench: test_jpeg.c $(JPEG_SRC) | $(BUILD)
	$(CC) -std=c11 -O2 $(ST_SWITCHES) -o $(BUILD)/bench_jpeg test_jpeg.c ../src/core/jpeg.c ../src/core/pixfmt.c ../src/core/crc32.c -lm
	$(BUILD)/bench_jpeg --bench
	$(CC) -std=c11 -O2 $(ST_SWITCHES) -DMCP_JPEG_FORCE32 -o $(BUILD)/bench_jpeg32 test_jpeg.c ../src/core/jpeg.c ../src/core/pixfmt.c ../src/core/crc32.c -lm
	$(BUILD)/bench_jpeg32 --bench

# B1 under ThreadSanitizer (and the stream core, tsan_stream: mcp_net and mcp_enc): net and worker as two pthreads. PC only; not part of `test` (needs -fsanitize=thread, which
# the llvm-mingw toolchain on Windows may lack): make -C rosalina-mcp/host tsan CC=clang
TSAN_FLAGS := -std=c11 -O1 -g -Wall -Wextra -Werror -Wpedantic $(ST_SWITCHES) -DMCP_HOST_THREADS -fsanitize=thread -fno-omit-frame-pointer -pthread
tsan: tsan_b1.c tsan_stream.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(TSAN_FLAGS) -o $(BUILD)/tsan_b1 tsan_b1.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
	$(BUILD)/tsan_b1
	$(CC) $(TSAN_FLAGS) -DMCP_JPEG_FORCE32 -o $(BUILD)/tsan_stream tsan_stream.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)
	$(BUILD)/tsan_stream

# the same two-thread run under ASan and UBSan, for hosts without ThreadSanitizer (the Windows PC): make build/tsan_stream_asan SAN=1
$(BUILD)/tsan_stream_asan: tsan_stream.c $(M1S1_DEPS) | $(BUILD)
	$(CC) $(CFLAGS) -DMCP_HOST_THREADS -DMCP_JPEG_FORCE32 -pthread -o $@ tsan_stream.c $(M1S1_CORE) plat_posix.c plat_mem.c $(M1S1_LIBS)

$(BUILD):
	mkdir -p $@

clean:
	rm -rf build build-san
