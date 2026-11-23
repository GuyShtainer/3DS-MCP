# Host tests for the pure-C core:  make -C testapp/core test   (test_edges, then test_peer)
CC ?= cc
CFLAGS ?= -std=c99 -O1 -g -Wall -Wextra -Werror -pedantic
OUT := build/test_edges
OUT_PEER := build/test_peer

.PHONY: test clean
test: $(OUT) $(OUT_PEER)
	./$(OUT)
	./$(OUT_PEER)

$(OUT): test_edges.c edges.c edges.h ../source/buttons.h
	@mkdir -p build
	$(CC) $(CFLAGS) test_edges.c edges.c -o $(OUT)

$(OUT_PEER): test_peer.c peer.c peer.h
	@mkdir -p build
	$(CC) $(CFLAGS) test_peer.c peer.c -o $(OUT_PEER)

clean:
	rm -rf build
