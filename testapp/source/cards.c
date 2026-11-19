#include "cards.h"

static uint8_t *px(uint8_t *buf, uint32_t x, uint32_t y) {
	return buf + ((size_t)x * CARD_H + (CARD_H - 1u - y)) * CARD_BPP;
}

static void put(uint8_t *buf, uint32_t w, uint32_t x, uint32_t y, uint32_t rgb) {
	uint8_t *p;
	if (x >= w || y >= CARD_H) {
		return;
	}
	p = px(buf, x, y);
	p[0] = (uint8_t)rgb;           // B
	p[1] = (uint8_t)(rgb >> 8);    // G
	p[2] = (uint8_t)(rgb >> 16);   // R
}

static void rect(uint8_t *buf, uint32_t w, uint32_t x0, uint32_t y0, uint32_t rw, uint32_t rh, uint32_t rgb) {
	uint32_t x, y;
	for (x = x0; x < x0 + rw && x < w; x++) {
		for (y = y0; y < y0 + rh && y < CARD_H; y++) {
			put(buf, w, x, y, rgb);
		}
	}
}

// 3x5 digits, one 3-bit row per entry (bit 2 = left).
static const uint8_t kGlyph[10][5] = {
	{7, 5, 5, 5, 7}, {2, 6, 2, 2, 7}, {7, 1, 7, 4, 7}, {7, 1, 7, 1, 7}, {5, 5, 7, 1, 1},
	{7, 4, 7, 1, 7}, {7, 4, 7, 5, 7}, {7, 1, 1, 1, 1}, {7, 5, 7, 5, 7}, {7, 5, 7, 1, 7},
};
static const uint32_t kPow10[10] = {1000000000u, 100000000u, 10000000u, 1000000u, 100000u, 10000u, 1000u, 100u, 10u, 1u};
#define HUD_SCALE 3u

static void number(uint8_t *buf, uint32_t w, uint32_t y0, uint32_t v) {
	uint32_t d, row, col;
	for (d = 0; d < 10u; d++) {
		uint32_t digit = (v / kPow10[d]) % 10u;
		for (row = 0; row < 5u; row++) {
			for (col = 0; col < 3u; col++) {
				if ((kGlyph[digit][row] >> (2u - col)) & 1u) {
					rect(buf, w, 4u + d * 12u + col * HUD_SCALE, y0 + row * HUD_SCALE, HUD_SCALE, HUD_SCALE,
						0xFFFFFFu);
				}
			}
		}
	}
}

void card_hud(uint8_t *buf, uint32_t w, uint32_t frame, uint32_t bad, int show_bad) {
	rect(buf, w, 0, 0, CARD_HUD_W, CARD_HUD_H, 0x000000u);
	number(buf, w, 2u, frame);
	if (show_bad) {
		number(buf, w, 20u, bad);
	}
}

static uint32_t pat(uint32_t p, uint32_t seed) {
	return ((p + seed * 7919u) * 2654435761u) >> 8;   // 24 bits
}

static int in_hud(uint32_t x, uint32_t yr) {
	return x < CARD_HUD_W && yr >= CARD_H - CARD_HUD_H;   // yr = the row in the column (0 = bottom of the screen)
}

void card_pattern_fill(uint8_t *buf, uint32_t w, uint32_t seed, int skip_hud) {
	uint32_t x, yr, p = 0;
	uint8_t *q = buf;
	for (x = 0; x < w; x++) {
		for (yr = 0; yr < CARD_H; yr++, p++, q += CARD_BPP) {
			uint32_t v;
			if (skip_hud && in_hud(x, yr)) {
				continue;
			}
			v = pat(p, seed);
			q[0] = (uint8_t)v;
			q[1] = (uint8_t)(v >> 8);
			q[2] = (uint8_t)(v >> 16);
		}
	}
}

uint32_t card_pattern_bad(const uint8_t *buf, uint32_t w, uint32_t seed, int skip_hud) {
	uint32_t x, yr, p = 0, bad = 0;
	const uint8_t *q = buf;
	for (x = 0; x < w; x++) {
		for (yr = 0; yr < CARD_H; yr++, p++, q += CARD_BPP) {
			uint32_t v;
			if (skip_hud && in_hud(x, yr)) {
				continue;
			}
			v = pat(p, seed);
			if (q[0] != (uint8_t)v || q[1] != (uint8_t)(v >> 8) || q[2] != (uint8_t)(v >> 16)) {
				bad++;
			}
		}
	}
	return bad;
}

void card_still_top(uint8_t *buf, uint32_t w) {
	uint32_t x, y;
	for (x = 0; x < w; x++) {
		for (y = 0; y < CARD_H; y++) {
			uint32_t r = x * 255u / (w - 1u), g = y * 255u / (CARD_H - 1u);
			uint32_t b = (((x >> 5) ^ (y >> 5)) & 1u) ? 255u : 0u;
			put(buf, w, x, y, (r << 16) | (g << 8) | b);
		}
	}
	rect(buf, w, 0, 0, w, 2, 0xFFFFFFu);
	rect(buf, w, 0, CARD_H - 2u, w, 2, 0xFFFFFFu);
	rect(buf, w, 0, 0, 2, CARD_H, 0xFFFFFFu);
	rect(buf, w, w - 2u, 0, 2, CARD_H, 0xFFFFFFu);
}

void card_still_bottom(uint8_t *buf, uint32_t w) {
	uint32_t x, y;
	for (x = 0; x < w; x++) {
		for (y = 0; y < CARD_H; y++) {
			uint32_t on = (((x >> 4) + (y >> 4)) & 1u) != 0u;
			uint32_t diag = (x * 3u / 4u == y) ? 1u : 0u;
			put(buf, w, x, y, diag ? 0xFFFF00u : (on ? 0x2040C0u : 0xC08020u));
		}
	}
}

void card_wide(uint8_t *buf, uint32_t w) {
	static const uint32_t kCol[4] = {0xFF0000u, 0x00FF00u, 0x0000FFu, 0xFFFF00u};
	uint32_t x, y, k, j;
	for (x = 0; x < w; x++) {
		for (y = 0; y < CARD_H; y++) {
			put(buf, w, x, y, 0x101010u + (y >> 3));
		}
	}
	for (k = 0; k * CARD_WIDE_STEP < w; k++) {
		rect(buf, w, k * CARD_WIDE_STEP, 0, 4, CARD_H, kCol[k & 3u]);
		for (j = 0; j <= k; j++) {
			rect(buf, w, k * CARD_WIDE_STEP + 8u, 60u + j * 12u, 8, 8, 0xFFFFFFu);
		}
	}
	rect(buf, w, w - 1u, 0, 1, CARD_H, 0xFFFFFFu);   // the very last column
}

void card_eye(uint8_t *buf, uint32_t w, int right) {
	uint32_t x, y;
	for (x = 0; x < w; x++) {
		for (y = 0; y < CARD_H; y++) {
			put(buf, w, x, y, right ? 0x000050u : 0x500000u);
		}
	}
	if (right) {
		rect(buf, w, 372, 0, 8, CARD_H, 0x2020FFu);
		rect(buf, w, 288, 88, 64, 64, 0xFFFFFFu);
		rect(buf, w, 288, 170, 24, 24, 0xFFFFFFu);
	} else {
		rect(buf, w, 20, 0, 8, CARD_H, 0xFF2020u);
		rect(buf, w, 48, 88, 64, 64, 0xFFFFFFu);
	}
}

void card_grid(uint8_t *buf, uint32_t w) {
	uint32_t x, y;
	for (x = 0; x < w; x++) {
		for (y = 0; y < CARD_H; y++) {
			put(buf, w, x, y, (((x & 15u) == 0u) || ((y & 15u) == 0u)) ? 0xC0C0C0u : 0x303030u);
		}
	}
}
