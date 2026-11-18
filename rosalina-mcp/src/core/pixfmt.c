/* SPDX-License-Identifier: GPL-3.0-or-later
 * Pixel formats, see pixfmt.h. L: = Luma3DS v13.4 sysmodules/rosalina/source/draw.c.
 */
#include "pixfmt.h"

#include <stddef.h>

static uint32_t get_le32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint16_t get_le16(const uint8_t *p)
{
    return (uint16_t)((uint16_t)p[0] | (uint16_t)((uint16_t)p[1] << 8));
}

unsigned pixfmt_bpp(unsigned fmt)
{
    static const uint8_t sizes[PIX_FORMATS] = { 4u, 3u, 2u, 2u, 2u }; /* L: draw.c:364 formatSizes */
    return (fmt < PIX_FORMATS) ? sizes[fmt] : 0u;
}

int pixfmt_to_bgr8(unsigned fmt, const uint8_t *src, uint8_t dst[3])
{
    if (src == NULL || dst == NULL) {
        return -1;
    }
    switch (fmt) {
    case PIX_RGBA8: { /* L: draw.c:293-299 */
        uint32_t px = get_le32(src);
        dst[0] = (uint8_t)((px >> 8) & 0xFFu);
        dst[1] = (uint8_t)((px >> 16) & 0xFFu);
        dst[2] = (uint8_t)((px >> 24) & 0xFFu);
        return 0;
    }
    case PIX_BGR8: /* L: draw.c:301-306 */
        dst[2] = src[2];
        dst[1] = src[1];
        dst[0] = src[0];
        return 0;
    case PIX_RGB565: { /* L: draw.c:308-320 */
        uint16_t px = get_le16(src);
        uint8_t blue = (uint8_t)(px & 0x1Fu);
        uint8_t green = (uint8_t)((px >> 5) & 0x3Fu);
        uint8_t red = (uint8_t)((px >> 11) & 0x1Fu);
        dst[0] = (uint8_t)((blue << 3) | (blue >> 2));
        dst[1] = (uint8_t)((green << 2) | (green >> 4));
        dst[2] = (uint8_t)((red << 3) | (red >> 2));
        return 0;
    }
    case PIX_RGB5A1: { /* L: draw.c:322-333 */
        uint16_t px = get_le16(src);
        uint8_t blue = (uint8_t)((px >> 1) & 0x1Fu);
        uint8_t green = (uint8_t)((px >> 6) & 0x1Fu);
        uint8_t red = (uint8_t)((px >> 11) & 0x1Fu);
        dst[0] = (uint8_t)((blue << 3) | (blue >> 2));
        dst[1] = (uint8_t)((green << 3) | (green >> 2));
        dst[2] = (uint8_t)((red << 3) | (red >> 2));
        return 0;
    }
    case PIX_RGBA4: { /* L: draw.c:335-346 (the source reads the low 16 bits of a 32-bit load) */
        uint16_t px = get_le16(src);
        uint8_t blue = (uint8_t)((px >> 4) & 0xFu);
        uint8_t green = (uint8_t)((px >> 8) & 0xFu);
        uint8_t red = (uint8_t)((px >> 12) & 0xFu);
        dst[0] = (uint8_t)((blue << 4) | (blue >> 0));
        dst[1] = (uint8_t)((green << 4) | (green >> 0));
        dst[2] = (uint8_t)((red << 4) | (red >> 0));
        return 0;
    }
    default: /* L: draw.c:348 */
        return -1;
    }
}

static void put_le16(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
}

int pixfmt_from_rgba(unsigned fmt, uint8_t r, uint8_t g, uint8_t b, uint8_t a, uint8_t *dst)
{
    if (dst == NULL) {
        return -1;
    }
    switch (fmt) {
    case PIX_RGBA8: /* byte 0 = A, 1 = B, 2 = G, 3 = R (the little-endian word R<<24 | G<<16 | B<<8 | A) */
        dst[0] = a;
        dst[1] = b;
        dst[2] = g;
        dst[3] = r;
        return 0;
    case PIX_BGR8:
        dst[0] = b;
        dst[1] = g;
        dst[2] = r;
        return 0;
    case PIX_RGB565:
        put_le16(dst, ((uint32_t)(r >> 3) << 11) | ((uint32_t)(g >> 2) << 5) | (uint32_t)(b >> 3));
        return 0;
    case PIX_RGB5A1:
        put_le16(dst, ((uint32_t)(r >> 3) << 11) | ((uint32_t)(g >> 3) << 6) | ((uint32_t)(b >> 3) << 1) |
                          (uint32_t)(a >> 7));
        return 0;
    case PIX_RGBA4:
        put_le16(dst, ((uint32_t)(r >> 4) << 12) | ((uint32_t)(g >> 4) << 8) | ((uint32_t)(b >> 4) << 4) |
                          (uint32_t)(a >> 4));
        return 0;
    default:
        return -1;
    }
}
