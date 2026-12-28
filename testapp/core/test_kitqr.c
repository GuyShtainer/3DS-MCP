/* Host test of the pure parts of "qr=1": make -C testapp/core test */
#include <stdio.h>
#include <string.h>

#include "kitgray.h"

static int fails;

#define CHECK(cond) do { if (!(cond)) { printf("FAIL %s:%d %s\n", __FILE__, __LINE__, #cond); fails++; } } while (0)

static void test_gray(void) {
	/* black, white, pure red, pure green, pure blue in RGB565 */
	static const uint16_t in[5] = {0x0000u, 0xFFFFu, 0xF800u, 0x07E0u, 0x001Fu};
	uint8_t out[5];

	mcp_gray_from_rgb565(in, out, 5u);
	CHECK(out[0] == 0u && out[1] == 255u);
	CHECK(out[2] == 76u && out[3] == 149u && out[4] == 28u);   /* 77, 150 and 29 of 256 */
}

static void test_text(void) {
	static const uint8_t bad[] = {'a', '\n', 'b', 0x1b, 0x7f, 0x80, 0xff, 0x00, ' ', '~', '%'};
	uint8_t longer[200];
	char out[MCP_QR_TEXT_MAX];

	CHECK(mcp_qr_text((const uint8_t *)"MCP-QR-1", 8, out, sizeof(out)) == 8u && strcmp(out, "MCP-QR-1") == 0);
	CHECK(mcp_qr_text(bad, (int)sizeof(bad), out, sizeof(out)) == sizeof(bad) && strcmp(out, "a?b????? ~%") == 0);
	memset(longer, 'x', sizeof(longer));
	CHECK(mcp_qr_text(longer, (int)sizeof(longer), out, sizeof(out)) == MCP_QR_TEXT_MAX - 1u);
	CHECK(strlen(out) == MCP_QR_TEXT_MAX - 1u);
	CHECK(mcp_qr_text(longer, -1, out, sizeof(out)) == 0u && out[0] == '\0');
	CHECK(mcp_qr_text(NULL, 5, out, sizeof(out)) == 0u && out[0] == '\0');
	CHECK(mcp_qr_text(longer, 5, out, 1u) == 0u && out[0] == '\0');
}

int main(void) {
	test_gray();
	test_text();
	if (fails == 0) {
		printf("kitqr: all checks passed\n");
	}
	return fails != 0;
}
