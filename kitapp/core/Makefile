# SPDX-License-Identifier: GPL-3.0-or-later
# Host tests of the kit app's pure-C core (KIT-PLAN section 2.K10, K10-1a). Runs on the build PC, never on the Mac:
#   make -C kitapp/core test [SAN=1]     (also builds the shared library)
#   make -C kitapp/core lib              (libkitcore: the one K10-3b loads through ctypes)
# The CRC is the fork's own rosalina-mcp/src/core/crc32.c, compiled from its path and never copied (review N7).
CC ?= cc
ifeq ($(shell command -v $(CC) >/dev/null 2>&1 && echo yes),)
$(error host C compiler '$(CC)' not found: the host tests must not be skipped)
endif
CFLAGS ?= -std=c11 -O1 -g
CFLAGS += -Wall -Wextra -Werror -Wpedantic
ifeq ($(SAN),1)
CFLAGS += -fsanitize=address,undefined -fno-omit-frame-pointer
endif
BUILD := build$(if $(filter 1,$(SAN)),-san,)

FORK := ../../rosalina-mcp/src/core
# the shared library: .dll on Windows (mingw), .dylib on macOS, .so elsewhere; -fPIC is not wanted by the PE target
UNAME := $(shell uname -s 2>/dev/null)
ifneq ($(findstring MINGW,$(UNAME))$(findstring MSYS,$(UNAME))$(findstring CYGWIN,$(UNAME))$(findstring Windows,$(OS)),)
SOEXT := dll
PIC :=
else ifeq ($(UNAME),Darwin)
SOEXT := dylib
PIC := -fPIC
else
SOEXT := so
PIC := -fPIC
endif
LIB := $(BUILD)/libkitcore.$(SOEXT)

# every pure-C core file of the kit app; later slices (1b to 1d) add their files here
CORE_SRC := kitreq.c $(FORK)/crc32.c
CORE_HDR := kitreq.h $(FORK)/crc32.h

# K10-1b (rules): the fork's lists.c (owned_parse) and numtext.c are compiled from their path, never copied (N7)
CORE_SRC += kitrules.c $(FORK)/lists.c $(FORK)/numtext.c
CORE_HDR += kitrules.h $(FORK)/lists.h $(FORK)/numtext.h

TESTS := test_kitreq test_kitjournal test_kitsave
TESTS += test_kitrules test_kitwire

.PHONY: test lib clean
test: $(addprefix $(BUILD)/,$(TESTS)) $(LIB)
	@for t in $(TESTS); do echo "== $$t"; $(BUILD)/$$t || { echo "FAIL $$t: exit $$?"; exit 1; }; done
	@test -f $(LIB) && echo "library built: $(LIB)"
	@echo "kitcore host tests green"

lib: $(LIB)

$(BUILD)/test_kitreq: test_kitreq.c $(CORE_SRC) $(CORE_HDR) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_kitreq.c $(CORE_SRC)

# K10-1c: the journal and file undo (SHA-256 is the fork's own file, included from its path)
CORE_SRC += kitjournal.c $(FORK)/sha256.c
CORE_HDR += kitjournal.h $(FORK)/sha256.h
$(BUILD)/test_kitjournal: test_kitjournal.c $(CORE_SRC) $(CORE_HDR) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_kitjournal.c $(CORE_SRC)

# K10-1d: save copies and archive ops
CORE_SRC += kitsave.c
CORE_HDR += kitsave.h
$(BUILD)/test_kitsave: test_kitsave.c $(CORE_SRC) $(CORE_HDR) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_kitsave.c $(CORE_SRC)

$(BUILD)/test_kitrules: test_kitrules.c $(CORE_SRC) $(CORE_HDR) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_kitrules.c $(CORE_SRC)

# K10-INT: the real path hook of the journal (1b's rules wired into 1c's kitjournal_path_ok)
CORE_SRC += kitwire.c
CORE_HDR += kitwire.h
$(BUILD)/test_kitwire: test_kitwire.c test_kitjournal.c $(CORE_SRC) $(CORE_HDR) | $(BUILD)
	$(CC) $(CFLAGS) -o $@ test_kitwire.c $(CORE_SRC)

$(LIB): $(CORE_SRC) $(CORE_HDR) | $(BUILD)
	$(CC) $(CFLAGS) $(PIC) -DKITCORE_BUILD_SHARED -shared -o $@ $(CORE_SRC)

$(BUILD):
	mkdir -p $@

clean:
	rm -rf build build-san
