/* Host test of the whole "qr=1" chain on a picture: make -C testapp/core test
 * The argument is tests/fixtures/qr-hello.png as raw 400x240 RGB565 (the Makefile has ffmpeg write it): the same grey
 * step, quirc and text step as source/kitqr.c runs on a camera frame. */
#include <stdio.h>
#include <string.h>

#include "kitgray.h"
#include "quirc.h"

#define W 400
#define H 240

static uint16_t frame[W * H];
static struct quirc_code code;
static struct quirc_data data;

/* the number of codes that decode; the last one's text in `text` */
static int read_frame(struct quirc *q, char *text, size_t cap) {
	uint8_t *image = quirc_begin(q, NULL, NULL);
	int i, found = 0;

	mcp_gray_from_rgb565(frame, image, (size_t)W * H);
	quirc_end(q);
	for (i = 0; i < quirc_count(q); i++) {
		quirc_extract(q, i, &code);
		if (quirc_decode(&code, &data) == QUIRC_SUCCESS) {
			(void)mcp_qr_text(data.payload, data.payload_len, text, cap);
			found++;
		}
	}
	return found;
}

int main(int argc, char **argv) {
	char text[MCP_QR_TEXT_MAX] = "";
	struct quirc *q;
	FILE *fp;
	int ok;

	if (argc != 2 || (fp = fopen(argv[1], "rb")) == NULL) {
		printf("FAIL qrchain: no raw frame\n");
		return 1;
	}
	ok = fread(frame, 2u, (size_t)W * H, fp) == (size_t)W * H && fgetc(fp) == EOF;
	fclose(fp);
	q = quirc_new();
	if (!ok || q == NULL || quirc_resize(q, W, H) != 0) {
		printf("FAIL qrchain: the frame is not %dx%d, or no memory\n", W, H);
		return 1;
	}
	ok = read_frame(q, text, sizeof(text)) == 1 && strcmp(text, "MCP-QR-1") == 0;
	if (!ok) {
		printf("FAIL qrchain: read \"%s\"\n", text);
	}
	memset(frame, 0xFF, sizeof(frame));   /* a white frame holds no code */
	if (read_frame(q, text, sizeof(text)) != 0) {
		printf("FAIL qrchain: a code in a white frame\n");
		ok = 0;
	}
	quirc_destroy(q);
	if (ok) {
		printf("qrchain: all checks passed\n");
	}
	return !ok;
}
