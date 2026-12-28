#include "kitgray.h"

#include <assert.h>

void mcp_gray_from_rgb565(const uint16_t *src, uint8_t *dst, size_t pixels) {
	size_t i;

	assert(src != NULL && dst != NULL);
	for (i = 0; i < pixels; i++) {
		uint32_t p = src[i];
		uint32_t r = (p >> 11) & 0x1Fu, g = (p >> 5) & 0x3Fu, b = p & 0x1Fu;

		r = (r << 3) | (r >> 2);   /* to 8 bits, so that white is 255 */
		g = (g << 2) | (g >> 4);
		b = (b << 3) | (b >> 2);
		dst[i] = (uint8_t)((77u * r + 150u * g + 29u * b) >> 8);   /* BT.601 weights in 256ths */
	}
}

size_t mcp_qr_text(const uint8_t *payload, int len, char *out, size_t cap) {
	size_t i, n;

	assert(out != NULL && cap > 0u);
	n = (payload == NULL || len < 0) ? 0u : (size_t)len;
	n = n < cap - 1u ? n : cap - 1u;
	for (i = 0; i < n; i++) {
		out[i] = (payload[i] >= 0x20u && payload[i] <= 0x7Eu) ? (char)payload[i] : '?';
	}
	out[n] = '\0';
	return n;
}
