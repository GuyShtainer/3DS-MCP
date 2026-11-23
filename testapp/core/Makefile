# Host tests for the pure-C core:  make -C testapp/core test
CC ?= cc
CFLAGS ?= -std=c99 -O1 -g -Wall -Wextra -Werror -pedantic
OUT := build/test_edges
KITOUT := build/test_kitcmd

.PHONY: test clean
test: $(OUT) $(KITOUT)
	./$(OUT)
	./$(KITOUT)

$(OUT): test_edges.c edges.c edges.h ../source/buttons.h
	@mkdir -p build
	$(CC) $(CFLAGS) test_edges.c edges.c -o $(OUT)

$(KITOUT): test_kitcmd.c kitcmd.c kitcmd.h edges.h
	@mkdir -p build
	$(CC) $(CFLAGS) test_kitcmd.c kitcmd.c -o $(KITOUT)

clean:
	rm -rf build
