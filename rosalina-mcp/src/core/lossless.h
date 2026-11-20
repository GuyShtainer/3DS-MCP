/* SPDX-License-Identifier: GPL-3.0-or-later
 * The lossless screenshot codec of SHOT format 2 (PLAN 5.2, slice S2-1; PROTOCOL.md 9). A QOI-style coder (the public QOI
 * format description: a 64-entry index of recent pixels, runs, small differences, a raw pixel) written from that
 * description and from tools/lossless_pregate.py, which is its Python model; the two are byte-equal. No line of qoi.h is
 * used. 24-bit pixels (BGR8) use QOI's RGB opcodes on the bytes; 16-bit pixels (RGB565) use the same opcodes on the 5, 6, 5
 * bit channels. Pure C (<stdint.h> only). Everything here is behind MCP_LOSSLESS; without it the file is empty.
 *
 * One block per strip of LZ_STRIP_LINES stored lines, each independent (the coder starts from a zero state):
 *   u8 tag; tag 0 = raw: the strip's pixels follow (lines x 240 x bytes-per-pixel, the stride's pad dropped);
 *           tag 1 = coded: u16 little-endian length n, then n coded bytes.
 * A strip is coded only when the 3 bytes of tag and length plus the coded bytes are no larger than the raw pixels (the
 * pre-gate's rule: coded when body + 2 < raw, i.e. 3 + body <= raw), so the worst case is raw plus one byte a strip.
 *
 * Opcodes (both depths): 00iiiiii index; 01drdgdb small difference (2 bits each, bias 2); 10gggggg then rrrrbbbb luma
 * (green difference bias 32, red-green and blue-green differences bias 8); 110rrrrr run of 1..62 equal pixels (the field is
 * the run minus one); 11111110 raw pixel (24-bit: r, g, b; 16-bit: the two stored bytes). The index hash is
 * (r * 3 + g * 5 + b * 7) mod 64 on the channel values. 24-bit differences wrap at 8 bits as QOI's do; 16-bit ones do not.
 */
#ifndef MCP_LOSSLESS_H
#define MCP_LOSSLESS_H

#include <stdint.h>

#ifdef MCP_LOSSLESS

#define LZ_STRIP_LINES 16u /* stored lines in one block */
#define LZ_PIXELS 240u     /* pixels in one stored line */
#define LZ_FMT_BASE 32u    /* the image header's format code is LZ_FMT_BASE + the pixel format code */

typedef struct {
    uint32_t index[64]; /* r << 16 | g << 8 | b of the pixel last seen at each hash */
    uint32_t prev;
    uint32_t pos;       /* bytes written to out */
    uint32_t cap;       /* bytes out may hold */
    uint8_t *out;
    uint8_t run;
    uint8_t bpp;        /* 3 or 2 */
    uint8_t over;       /* the output would pass cap: the strip goes raw */
} LzEnc;

/* 1 when the pixel format (a PIX_ code) has a coder (BGR8, RGB565); other formats are sent as raw blocks. */
int lz_fmt_ok(unsigned fmt);

/* Start a strip: bpp 3 or 2, out has room for cap bytes (the coded body may be at most the raw size less 3). */
void lz_begin(LzEnc *e, unsigned bpp, uint8_t *out, uint32_t cap);

/* One stored line of LZ_PIXELS pixels. After the output would pass cap, e->over is set and later calls do nothing. */
void lz_line(LzEnc *e, const uint8_t *px);

/* The coded length, or -1 when the strip does not fit cap. */
int32_t lz_end(LzEnc *e);

#endif
#endif
