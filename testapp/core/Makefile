# Host test for the pure-C core:  make -C testapp/core test
CC ?= cc
CFLAGS ?= -std=c99 -O1 -g -Wall -Wextra -Werror -pedantic
OUT := build/test_edges

.PHONY: test clean
test: $(OUT)
	./$(OUT)

$(OUT): test_edges.c edges.c edges.h ../source/buttons.h
	@mkdir -p build
	$(CC) $(CFLAGS) test_edges.c edges.c -o $(OUT)

clean:
	rm -rf build
