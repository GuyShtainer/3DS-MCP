/* NH-A3: the pure parts of "qr=1": a camera frame to grey, and a QR code's bytes to text that is safe to show and log. */
#ifndef MCP_KITGRAY_H
#define MCP_KITGRAY_H

#include <stddef.h>
#include <stdint.h>

/* RGB565 (red in the high bits, as the camera and ffmpeg's rgb565le give it) to 8-bit luma, one pixel in, one byte out. */
void mcp_gray_from_rgb565(const uint16_t *src, uint8_t *dst, size_t pixels);

#define MCP_QR_TEXT_MAX 64u   /* bytes of the text, the NUL included */

/* A QR code's payload is data from outside: copies at most cap - 1 bytes, puts '?' for anything that is not printable
 * ASCII (0x20..0x7E) and always ends with a NUL. Returns the length. cap must be at least 1. */
size_t mcp_qr_text(const uint8_t *payload, int len, char *out, size_t cap);

#endif
