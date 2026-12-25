# Host tests for the pure-C core:  make -C testapp/core test   (test_edges, test_kitcmd, test_peer, test_netcfg, test_kitlevel, test_kitqr,
# then test_qrchain, which needs ffmpeg and says SKIPPED without it)
CC ?= cc
CFLAGS ?= -std=c99 -O1 -g -Wall -Wextra -Werror -pedantic
OUT := build/test_edges
KITOUT := build/test_kitcmd
OUT_PEER := build/test_peer
OUT_NETCFG := build/test_netcfg
OUT_LEVEL := build/test_kitlevel
OUT_QR := build/test_kitqr
OUT_CHAIN := build/test_qrchain
FFMPEG ?= ffmpeg
QR_PNG := ../../tests/fixtures/qr-hello.png
QUIRC := ../third_party/quirc
QUIRC_SRC := $(QUIRC)/quirc.c $(QUIRC)/identify.c $(QUIRC)/decode.c $(QUIRC)/version_db.c
QUIRC_OBJ := build/quirc.o build/identify.o build/decode.o build/version_db.o

.PHONY: test clean
test: $(OUT) $(KITOUT) $(OUT_PEER) $(OUT_NETCFG) $(OUT_LEVEL) $(OUT_QR) $(OUT_CHAIN)
	./$(OUT)
	./$(KITOUT)
	./$(OUT_PEER)
	./$(OUT_NETCFG)
	./$(OUT_LEVEL)
	./$(OUT_QR)
	@if command -v $(FFMPEG) >/dev/null 2>&1; then \
	  $(FFMPEG) -v error -y -i $(QR_PNG) -f rawvideo -pix_fmt rgb565le build/qr-hello.rgb565 && ./$(OUT_CHAIN) build/qr-hello.rgb565; \
	else echo "qrchain: SKIPPED, not passed (no ffmpeg on this machine)"; fi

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

# quirc is vendored unchanged: built without this file's warning flags
$(QUIRC_OBJ): build/%.o: $(QUIRC)/%.c $(QUIRC)/quirc.h $(QUIRC)/quirc_internal.h
	@mkdir -p build
	$(CC) -std=c99 -O1 -g -w -c $< -o $@

$(OUT_CHAIN): test_qrchain.c kitgray.c kitgray.h $(QUIRC_OBJ)
	@mkdir -p build
	$(CC) $(CFLAGS) -I$(QUIRC) test_qrchain.c kitgray.c $(QUIRC_OBJ) -lm -o $(OUT_CHAIN)

clean:
	rm -rf build
