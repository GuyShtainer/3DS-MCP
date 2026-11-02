# Host test for the PM0 matrix core:  make -C testapp/fsmatrix/core test
# `make regen` rewrites ../golden/*.csv from the engine (a deliberate change of the CSV format only).
CC ?= cc
CFLAGS ?= -std=c11 -O1 -g -Wall -Wextra -Werror -pedantic
OUT := $(CURDIR)/build/test_fsmatrix_core
GOLDEN := $(abspath $(CURDIR)/../golden)

.PHONY: test regen clean
test: $(OUT)
	$(OUT) $(GOLDEN)

regen: $(OUT)
	$(OUT) $(GOLDEN) --regen

$(OUT): test_fsmatrix_core.c fsmatrix_core.c fsmatrix_core.h
	@mkdir -p $(dir $(OUT))
	$(CC) $(CFLAGS) test_fsmatrix_core.c fsmatrix_core.c -o $(OUT)

clean:
	rm -rf build
