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
CFLAGS += -Wall -Wextra -Werror -Wpedantic
ifeq ($(SAN),1)
CFLAGS += -fsanitize=address,undefined -fno-omit-frame-pointer
endif

TESTS := test_smoke test_sha256
BUILD := build

.PHONY: test clean
test: $(addprefix $(BUILD)/,$(TESTS))
	@for t in $(TESTS); do echo "== $$t"; $(BUILD)/$$t || exit 1; done
	@echo "host tests green"

$(BUILD)/%: %.c | $(BUILD)
	$(CC) $(CFLAGS) -o $@ $<

# tests that link core files: name the sources after the test
$(BUILD)/test_sha256: test_sha256.c ../src/core/sha256.c ../src/core/sha256.h | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_sha256.c ../src/core/sha256.c

$(BUILD):
	mkdir -p $@

clean:
	rm -rf $(BUILD)
