# Host tests for the pure-C core:  make -C testapp/core test   (test_edges, test_kitcmd, test_peer, test_netcfg, test_kitlevel, test_kitqr)
CC ?= cc
CFLAGS ?= -std=c99 -O1 -g -Wall -Wextra -Werror -pedantic
OUT := build/test_edges
KITOUT := build/test_kitcmd
OUT_PEER := build/test_peer
OUT_NETCFG := build/test_netcfg
OUT_LEVEL := build/test_kitlevel
OUT_QR := build/test_kitqr

.PHONY: test clean
test: $(OUT) $(KITOUT) $(OUT_PEER) $(OUT_NETCFG) $(OUT_LEVEL) $(OUT_QR)
	./$(OUT)
	./$(KITOUT)
	./$(OUT_PEER)
	./$(OUT_NETCFG)
	./$(OUT_LEVEL)
	./$(OUT_QR)

$(OUT): test_edges.c edges.c edges.h ../source/buttons.h
	@mkdir -p build
	$(CC) $(CFLAGS) test_edges.c edges.c -o $(OUT)

$(KITOUT): test_kitcmd.c kitcmd.c kitcmd.h edges.h
	@mkdir -p build
	$(CC) $(CFLAGS) test_kitcmd.c kitcmd.c -o $(KITOUT)

$(OUT_PEER): test_peer.c peer.c peer.h
	@mkdir -p build
	$(CC) $(CFLAGS) test_peer.c peer.c -o $(OUT_PEER)

$(OUT_NETCFG): test_netcfg.c netcfg.c netcfg.h
	@mkdir -p build
	$(CC) $(CFLAGS) test_netcfg.c netcfg.c -o $(OUT_NETCFG)

$(OUT_LEVEL): test_kitlevel.c kitlevel.c kitlevel.h
	@mkdir -p build
	$(CC) $(CFLAGS) test_kitlevel.c kitlevel.c -lm -o $(OUT_LEVEL)

$(OUT_QR): test_kitqr.c kitgray.c kitgray.h
	@mkdir -p build
	$(CC) $(CFLAGS) test_kitqr.c kitgray.c -o $(OUT_QR)

clean:
	rm -rf build
