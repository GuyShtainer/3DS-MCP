// Raw-framebuffer cards for the test app's picture modes (still, self-check, wide, 3D). Pure C: no libctru, so a
// host harness can compile it. A buffer is the 3DS layout: BGR8, column-major, one column per screen x, y running
// up the column (screen row 0 is the LAST pixel of a column), `h` (240) pixels per column.
#ifndef MCP_CARDS_H
#define MCP_CARDS_H

#include <stddef.h>
#include <stdint.h>

#define CARD_H 240u
#define CARD_TOP_W 400u
#define CARD_WIDE_W 800u
#define CARD_BOT_W 320u
#define CARD_BPP 3u
#define CARD_HUD_W 128u   // top-left rectangle (x < W, y < H) owned by the counters; the self-check skips it
#define CARD_HUD_H 38u
#define CARD_WIDE_STEP 100u   // wide card: a marker every 100 columns

// Counters in the HUD: row 1 the frame number (10 digits), row 2 (only when show_bad) the bad-frame count.
void card_hud(uint8_t *buf, uint32_t w, uint32_t frame, uint32_t bad, int show_bad);

// Self-check: a pattern that depends on the pixel and `seed` (the frame number) only.
void card_pattern_fill(uint8_t *buf, uint32_t w, uint32_t seed, int skip_hud);
// Number of pixels of `buf` that differ from card_pattern_fill(buf, w, seed, skip_hud) (the HUD skipped if asked).
uint32_t card_pattern_bad(const uint8_t *buf, uint32_t w, uint32_t seed, int skip_hud);

// Still card: top and bottom, fixed content (the HUD is drawn by the caller, once).
void card_still_top(uint8_t *buf, uint32_t w);
void card_still_bottom(uint8_t *buf, uint32_t w);

// Wide card (w = 800): marker k (k = 0..w/100 - 1) is a 4-column stripe at x = 100k and k + 1 squares of 8x8
// beside it, so a column's index can be read from the picture.
void card_wide(uint8_t *buf, uint32_t w);

// 3D card (w = 400): the two eyes differ everywhere. Left: dark red, a red bar at x 20..27 and a white
// 64x64 square at (48, 88). Right: dark blue, a blue bar at x 372..379, a white 64x64 square at (288, 88)
// and a 24x24 square at (288, 170).
void card_eye(uint8_t *buf, uint32_t w, int right);

// Plain bottom screen with a 16-pixel grid (wide and 3D modes).
void card_grid(uint8_t *buf, uint32_t w);

#endif
