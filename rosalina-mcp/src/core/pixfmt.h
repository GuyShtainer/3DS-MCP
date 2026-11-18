/* SPDX-License-Identifier: GPL-3.0-or-later
 * The five framebuffer pixel formats of PROTOCOL.md section 9 (codes 0 to 4 are the GPU register's low three bits).
 * pixfmt_to_bgr8 follows Luma3DS v13.4 sysmodules/rosalina/source/draw.c:288-350 (Draw_ConvertPixelToBGR8) case by
 * case. pixfmt_from_rgba is the inverse the fake console uses to paint synthetic framebuffers. Pure C: <stdint.h> only.
 */
#ifndef MCP_PIXFMT_H
#define MCP_PIXFMT_H

#include <stdint.h>

#define PIX_RGBA8 0u
#define PIX_BGR8 1u
#define PIX_RGB565 2u
#define PIX_RGB5A1 3u
#define PIX_RGBA4 4u
#define PIX_FORMATS 5u

/* Bytes per pixel (4, 3, 2, 2, 2), or 0 for a code that is not a format. */
unsigned pixfmt_bpp(unsigned fmt);

/* One stored pixel (pixfmt_bpp(fmt) bytes at src) to three bytes dst[0] = blue, dst[1] = green, dst[2] = red.
 * Returns 0, or -1 for a NULL pointer or an unknown format (dst untouched). */
int pixfmt_to_bgr8(unsigned fmt, const uint8_t *src, uint8_t dst[3]);

/* Store one pixel in the format's byte order (the inverse of pixfmt_to_bgr8 for the bits the format keeps; alpha is
 * kept where the format has it, for the others it is dropped). Returns 0 or -1 as above. */
int pixfmt_from_rgba(unsigned fmt, uint8_t r, uint8_t g, uint8_t b, uint8_t a, uint8_t *dst);

#endif
