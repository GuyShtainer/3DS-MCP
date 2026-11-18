/* SPDX-License-Identifier: GPL-3.0-or-later
 * pixfmt.c against a reference written from Luma3DS v13.4 sysmodules/rosalina/source/draw.c:288-350
 * (Draw_ConvertPixelToBGR8): every case below cites its lines. 16-bit formats: all 65,536 values; 32-bit and 24-bit
 * formats: edge values and 200,000 random ones. Plus the stored-pixel layout of draw.c:380 (addr + x*stride + y*bpp).
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/pixfmt.h"

static int g_failed;
static unsigned long g_checks;

static void expect(int cond, const char *what)
{
    g_checks++;
    if (!cond) {
        printf("FAIL %s\n", what);
        g_failed++;
    }
}

/* The reference: the C of draw.c:288-350 with the types of that file (u8/u16/u32), on a little-endian host byte order
 * made explicit. */
static void ref_convert(uint8_t *dst, const uint8_t *src, unsigned srcFormat)
{
    uint8_t red, green, blue;
    switch (srcFormat) {
    case 0: { /* GSP_RGBA8_OES, draw.c:293-299 */
        uint32_t px = (uint32_t)src[0] | ((uint32_t)src[1] << 8) | ((uint32_t)src[2] << 16) | ((uint32_t)src[3] << 24);
        dst[0] = (px >> 8) & 0xFF;  /* draw.c:296 */
        dst[1] = (px >> 16) & 0xFF; /* draw.c:297 */
        dst[2] = (px >> 24) & 0xFF; /* draw.c:298 */
        break;
    }
    case 1: /* GSP_BGR8_OES, draw.c:301-306 */
        dst[2] = src[2]; /* draw.c:303 */
        dst[1] = src[1]; /* draw.c:304 */
        dst[0] = src[0]; /* draw.c:305 */
        break;
    case 2: { /* GSP_RGB565_OES, draw.c:308-320 */
        uint16_t px = (uint16_t)(src[0] | (src[1] << 8));
        blue = px & 0x1F;          /* draw.c:312 */
        green = (px >> 5) & 0x3F;  /* draw.c:313 */
        red = (px >> 11) & 0x1F;   /* draw.c:314 */
        dst[0] = (blue << 3) | (blue >> 2);   /* draw.c:316 */
        dst[1] = (green << 2) | (green >> 4); /* draw.c:317 */
        dst[2] = (red << 3) | (red >> 2);     /* draw.c:318 */
        break;
    }
    case 3: { /* GSP_RGB5_A1_OES, draw.c:322-333 */
        uint16_t px = (uint16_t)(src[0] | (src[1] << 8));
        blue = (px >> 1) & 0x1F;   /* draw.c:326 */
        green = (px >> 6) & 0x1F;  /* draw.c:327 */
        red = (px >> 11) & 0x1F;   /* draw.c:328 */
        dst[0] = (blue << 3) | (blue >> 2);   /* draw.c:329 */
        dst[1] = (green << 3) | (green >> 2); /* draw.c:330 */
        dst[2] = (red << 3) | (red >> 2);     /* draw.c:331 */
        break;
    }
    case 4: { /* GSP_RGBA4_OES, draw.c:335-346: `u16 px = *(u32 *)src;` keeps the low 16 bits */
        uint16_t px = (uint16_t)(src[0] | (src[1] << 8));
        blue = (px >> 4) & 0xF;    /* draw.c:339 */
        green = (px >> 8) & 0xF;   /* draw.c:340 */
        red = (px >> 12) & 0xF;    /* draw.c:341 */
        dst[0] = (blue << 4) | (blue >> 0);   /* draw.c:342 */
        dst[1] = (green << 4) | (green >> 0); /* draw.c:343 */
        dst[2] = (red << 4) | (red >> 0);     /* draw.c:344 */
        break;
    }
    default: /* draw.c:348 */
        break;
    }
}

static uint64_t g_rng = 0x2545F4914F6CDD1Dull;

static uint32_t rnd(void)
{
    g_rng ^= g_rng << 13;
    g_rng ^= g_rng >> 7;
    g_rng ^= g_rng << 17;
    return (uint32_t)(g_rng >> 16);
}

static void check_pixel(unsigned fmt, const uint8_t *src)
{
    uint8_t want[3] = { 0, 0, 0 };
    uint8_t got[3] = { 9, 9, 9 };
    ref_convert(want, src, fmt);
    expect(pixfmt_to_bgr8(fmt, src, got) == 0, "to_bgr8 returns 0");
    expect(memcmp(want, got, 3) == 0, "to_bgr8 equals the draw.c reference");
}

static void test_all_16bit(void)
{
    unsigned fmt;
    unsigned v;
    for (fmt = PIX_RGB565; fmt <= PIX_RGBA4; fmt++) {
        for (v = 0; v < 65536u; v++) {
            uint8_t px[2];
            px[0] = (uint8_t)v;
            px[1] = (uint8_t)(v >> 8);
            check_pixel(fmt, px);
        }
    }
}

static void test_wide_formats(void)
{
    static const uint8_t edges[][4] = { { 0, 0, 0, 0 }, { 0xFF, 0xFF, 0xFF, 0xFF }, { 0x80, 0, 0, 0 }, { 0, 0x80, 0, 0 },
                                        { 0, 0, 0x80, 0 }, { 0, 0, 0, 0x80 }, { 0x01, 0x02, 0x03, 0x04 } };
    unsigned i;
    unsigned k;
    for (k = 0; k < sizeof edges / sizeof edges[0]; k++) {
        check_pixel(PIX_RGBA8, edges[k]);
        check_pixel(PIX_BGR8, edges[k]);
    }
    for (i = 0; i < 200000u; i++) {
        uint8_t px[4];
        uint32_t r = rnd();
        px[0] = (uint8_t)r;
        px[1] = (uint8_t)(r >> 8);
        px[2] = (uint8_t)(r >> 16);
        px[3] = (uint8_t)(r >> 24);
        check_pixel(PIX_RGBA8, px);
        check_pixel(PIX_BGR8, px);
    }
}

static void test_known_values(void)
{
    uint8_t out[3];
    const uint8_t rgba8[4] = { 0xAA, 0x11, 0x22, 0x33 }; /* word 0x332211AA: R 0x33, G 0x22, B 0x11, A 0xAA */
    const uint8_t bgr8[3] = { 0x11, 0x22, 0x33 };         /* stored B G R */
    const uint8_t white565[2] = { 0xFF, 0xFF };
    const uint8_t red565[2] = { 0x00, 0xF8 };
    expect(pixfmt_to_bgr8(PIX_RGBA8, rgba8, out) == 0 && out[0] == 0x11 && out[1] == 0x22 && out[2] == 0x33,
           "RGBA8: output B G R from bytes 1 2 3 of the word (draw.c:296-298)");
    expect(pixfmt_to_bgr8(PIX_BGR8, bgr8, out) == 0 && out[0] == 0x11 && out[1] == 0x22 && out[2] == 0x33,
           "BGR8: copied as is (draw.c:303-305)");
    expect(pixfmt_to_bgr8(PIX_RGB565, white565, out) == 0 && out[0] == 0xFF && out[1] == 0xFF && out[2] == 0xFF,
           "RGB565 white is white (draw.c:316-318)");
    expect(pixfmt_to_bgr8(PIX_RGB565, red565, out) == 0 && out[0] == 0 && out[1] == 0 && out[2] == 0xFF,
           "RGB565 pure red");
}

static void test_refusals(void)
{
    uint8_t src[4] = { 1, 2, 3, 4 };
    uint8_t out[3] = { 7, 7, 7 };
    expect(pixfmt_to_bgr8(5, src, out) == -1 && out[0] == 7 && out[1] == 7 && out[2] == 7,
           "format 5 refused, output untouched (draw.c:348)");
    expect(pixfmt_to_bgr8(7, src, out) == -1, "format 7 refused");
    expect(pixfmt_to_bgr8(PIX_BGR8, NULL, out) == -1 && pixfmt_to_bgr8(PIX_BGR8, src, NULL) == -1, "NULL refused");
    expect(pixfmt_from_rgba(5, 0, 0, 0, 0, src) == -1 && pixfmt_from_rgba(PIX_BGR8, 0, 0, 0, 0, NULL) == -1,
           "from_rgba refusals");
    expect(pixfmt_bpp(0) == 4 && pixfmt_bpp(1) == 3 && pixfmt_bpp(2) == 2 && pixfmt_bpp(3) == 2 && pixfmt_bpp(4) == 2 &&
               pixfmt_bpp(5) == 0 && pixfmt_bpp(255) == 0,
           "bytes per pixel 4 3 2 2 2 (draw.c:364), 0 for non-formats");
}

/* from_rgba then to_bgr8: the bits a format keeps survive; the rest is the format's own rounding. */
static void test_roundtrip(void)
{
    unsigned fmt;
    unsigned i;
    for (fmt = 0; fmt < PIX_FORMATS; fmt++) {
        for (i = 0; i < 20000u; i++) {
            uint32_t r = rnd();
            uint8_t px[4];
            uint8_t out[3];
            uint8_t cr = (uint8_t)r;
            uint8_t cg = (uint8_t)(r >> 8);
            uint8_t cb = (uint8_t)(r >> 16);
            unsigned bits_r = (fmt == PIX_RGBA4) ? 4u : ((fmt == PIX_RGB565 || fmt == PIX_RGB5A1) ? 5u : 8u);
            unsigned bits_g = (fmt == PIX_RGBA4) ? 4u : (fmt == PIX_RGB565 ? 6u : (fmt == PIX_RGB5A1 ? 5u : 8u));
            unsigned bits_b = bits_r;
            expect(pixfmt_from_rgba(fmt, cr, cg, cb, 0xFF, px) == 0, "from_rgba ok");
            expect(pixfmt_to_bgr8(fmt, px, out) == 0, "to_bgr8 ok");
            /* the decoded top bits equal the stored top bits */
            expect((out[2] >> (8u - bits_r)) == (cr >> (8u - bits_r)), "red top bits survive");
            expect((out[1] >> (8u - bits_g)) == (cg >> (8u - bits_g)), "green top bits survive");
            expect((out[0] >> (8u - bits_b)) == (cb >> (8u - bits_b)), "blue top bits survive");
        }
    }
}

/* draw.c:380: the pixel at stored column x, row y is at x*stride + y*bpp. A padded stride only moves the columns. */
static void test_layout(void)
{
    unsigned bpp = pixfmt_bpp(PIX_RGB565);
    unsigned strides[2] = { 240u * 2u, 240u * 2u + 32u };
    unsigned s;
    for (s = 0; s < 2u; s++) {
        uint8_t mem[4u * 512u];
        unsigned x;
        unsigned y;
        memset(mem, 0xEE, sizeof mem);
        for (x = 0; x < 4u; x++) {
            for (y = 0; y < 240u; y += 59u) {
                expect(pixfmt_from_rgba(PIX_RGB565, (uint8_t)(x * 60u), (uint8_t)y, 0x40, 0, mem + x * strides[s] + y * bpp) == 0,
                       "store at x*stride + y*bpp");
            }
        }
        for (x = 0; x < 4u; x++) {
            for (y = 0; y < 240u; y += 59u) {
                uint8_t out[3];
                expect(pixfmt_to_bgr8(PIX_RGB565, mem + x * strides[s] + y * bpp, out) == 0 &&
                           (out[2] >> 3) == ((x * 60u) >> 3) && (out[1] >> 2) == (y >> 2),
                       "read back from x*stride + y*bpp");
            }
        }
        if (strides[s] > 480u) {
            expect(mem[480] == 0xEE && mem[511] == 0xEE, "the pad of a padded stride is never written");
        }
    }
}

int main(void)
{
    test_all_16bit();
    test_wide_formats();
    test_known_values();
    test_refusals();
    test_roundtrip();
    test_layout();
    if (g_failed != 0) {
        printf("test_pixfmt: %d FAILED of %lu checks\n", g_failed, g_checks);
        return 1;
    }
    printf("test_pixfmt: %lu checks ok\n", g_checks);
    return 0;
}
