# SPDX-License-Identifier: GPL-3.0-or-later
# Host tests for the portable core (plan v3, lane D, [cloud] gates).
#   make          build with  cc -std=c11 -Wall -Wextra -Werror  and run everything, then check the boot block
#                 the probe writes against the server's own parser (python3, if the repo imports)
#   make asan     the same under -fsanitize=address,undefined
#   make fuzz     the fuzz at 10x the iterations (FUZZ_ITERS=10000000)
#   make clean
# The [Mac] gates (devkitARM -Werror, disassembly) are in mac_gates.sh.
CC ?= cc
CORE := ../core
WARN := -std=c11 -Wall -Wextra -Werror -Wno-unused-parameter
CFLAGS ?= -O2 -g
INC := -I$(CORE) -I../include
TESTS := test_main.c rig.c test_golden.c test_core.c test_hush.c test_ring.c test_frame.c test_freeze.c test_fuzz.c test_v2.c test_override.c test_fring.c test_snd.c test_sense.c test_feed.c
SRC := $(TESTS) $(wildcard $(CORE)/mcpprobe_*.c)
DEPS := $(wildcard *.h) $(wildcard $(CORE)/*.h) $(wildcard ../include/*.h)
BUILD := build

all: negative $(BUILD)/test_plain
	$(BUILD)/test_plain
	@if command -v python3 >/dev/null 2>&1; then python3 check_boot_block.py || exit 1; else echo "    (python3 not found: boot block parser check skipped)"; fi

asan: $(BUILD)/test_asan
	$(BUILD)/test_asan

fuzz: $(SRC) $(DEPS) | $(BUILD)
	$(CC) $(WARN) -O2 -DFUZZ_ITERS=10000000 $(INC) -o $(BUILD)/test_fuzz_big $(SRC) -lm
	$(BUILD)/test_fuzz_big

$(BUILD)/test_plain: $(SRC) $(DEPS) | $(BUILD)
	$(CC) $(WARN) $(CFLAGS) $(INC) -o $@ $(SRC) -lm

$(BUILD)/test_asan: $(SRC) $(DEPS) | $(BUILD)
	$(CC) $(WARN) -O1 -g -fsanitize=address,undefined -fno-sanitize-recover=undefined -fno-omit-frame-pointer $(INC) -o $@ $(SRC) -lm

# T2: a sound ring that is not a multiple of 160 frames must not compile; the default must
negative: | $(BUILD)
	@echo '#include "mcpprobe_cfg.h"' > $(BUILD)/neg.c
	@$(CC) $(WARN) $(INC) -c -o $(BUILD)/neg.o $(BUILD)/neg.c
	@if $(CC) $(WARN) $(INC) -DMCPPROBE_SND_RING_FRAMES=16321 -c -o $(BUILD)/neg.o $(BUILD)/neg.c 2>/dev/null; then echo "T2 FAIL: ring 16321 compiled"; exit 1; else echo "T2 ok: ring 16321 does not compile"; fi

$(BUILD):
	mkdir -p $(BUILD)

clean:
	rm -rf $(BUILD)

.PHONY: all asan fuzz clean negative
