/* SPDX-License-Identifier: GPL-3.0-or-later
 * The JPEG writer of SHOT and the live screen (PLAN 5.5): bitbank2/JPEGENC (Apache-2.0, src/vendor/jpegenc, four marked changes, SZ-3)
 * behind a strip-fed interface. Our code is only the reader and the start-up tables: console-format lines in (pixfmt.c to BGR), optional
 * half size, edge padding to whole blocks, and the output sink. Pure C: this header needs <stddef.h> and <stdint.h>
 * only (jpeg.c pulls the vendored header, which adds <stdlib.h> and <stdio.h>, into that one file).
 *
 * The image is the stored image of PROTOCOL.md section 9: `width` pixels per stored line (240) and `height` stored
 * lines (400, 320 or 800), so the JPEG is in the native column-major orientation and the Mac rotates it. Lines arrive in
 * order, in chunks of any size (a 16 KB copy is 22 lines of 720 bytes, not a multiple of the 8 or 16 lines a block row
 * needs); the writer keeps one block row (8 lines of 4:4:4, 16 of 4:2:0) in the caller's work buffer.
 *
 * The output goes to a sink in chunks of up to about 2 KB, in order. A sink that returns nonzero (buffer full, socket
 * gone) stops the encode: every later call returns MJ_E_SINK and the sink is not called again.
 *
 * Memory: McpJpegStore (8 KB, caller-owned) and a work buffer of mj_work_bytes() bytes. No heap. The only static
 * state is the two encoder tables, built once at start-up before any thread and only read after, so two encoders
 * can still run at once on two stores.
 */
#ifndef MCP_JPEG_H
#define MCP_JPEG_H

#include <stddef.h>
#include <stdint.h>

#define MJ_MAX_W 256u /* widest input line in pixels (the console's stored line is 240) */
#define MJ_STATE_BYTES 8192u

#define MJ_E_PARAM (-1) /* bad argument, or a call that does not fit the state */
#define MJ_E_SINK (-2)  /* the sink refused a chunk */
#define MJ_E_ENC (-3)   /* the encoder failed, or its self-check (guard, table alignment, start-up table check) found damage */

/* Quality codes of SHOT and stream_quality (PROTOCOL.md): 0 low, 1 med, 2 high, 3 best. JPEGENC has these four. */
#define MJ_Q_LOW 0u
#define MJ_Q_MED 1u
#define MJ_Q_HIGH 2u
#define MJ_Q_BEST 3u

/* The chroma mapping every JPEG of the link uses (stream and SHOT): 4:4:4 at best, 4:2:0 at the other three. */
static inline unsigned mj_sub420_for(unsigned quality)
{
    return (quality == MJ_Q_BEST) ? 0u : 1u;
}

typedef union {
    uint64_t align;
    uint8_t bytes[MJ_STATE_BYTES];
} McpJpegStore;

typedef struct McpJpeg McpJpeg;

/* Receives len bytes of the JPEG (len > 0). Returns 0, or nonzero to stop the encode. */
typedef int (*McpJpegSink)(void *ctx, const uint8_t *data, uint32_t len);

typedef struct {
    uint16_t width;    /* input pixels per line, 1 to MJ_MAX_W */
    uint16_t height;   /* input lines, 1 to 65535 (the JPEG header stores 16 bits; with half, the output is half this) */
    uint8_t fmt;       /* the console format code, PIX_RGBA8 to PIX_RGBA4 (pixfmt.h) */
    uint8_t quality;   /* MJ_Q_LOW to MJ_Q_BEST */
    uint8_t sub420;    /* 1: 4:2:0 (16-line block rows, smaller), 0: 4:4:4 (8-line block rows) */
    uint8_t half;      /* 1: half size, each output pixel is the mean of 2 x 2 input pixels (odd edges repeat) */
    McpJpegSink sink;
    void *sink_ctx;
    uint8_t *work;     /* work buffer, any alignment */
    uint32_t work_cap; /* bytes at work; at least mj_work_bytes(width, sub420, half) */
} McpJpegCfg;

/* Work buffer size for these settings: one block row of BGR pixels padded to whole blocks (3 bytes per pixel), plus two
 * input-line rows when half. 0 for a bad width. For the console's 240-pixel line: 11,520 bytes 4:2:0 or 5,760 4:4:4, and
 * 7,584 / 4,320 with half. */
uint32_t mj_work_bytes(unsigned width, unsigned sub420, unsigned half);

/* Starts an encode and sends the JPEG header through the sink. *out is the handle (inside mem) on success. Returns 0 or
 * a negative MJ_E_*. */
int mj_begin(McpJpeg **out, McpJpegStore *mem, const McpJpegCfg *cfg);

/* The next `lines` input lines: line i starts at src + i * stride and holds width * pixfmt_bpp(fmt) bytes. Any number of
 * lines per call (at least 1); the total over all calls must not pass cfg.height. Returns 0 or a negative MJ_E_*. */
int mj_feed(McpJpeg *j, const uint8_t *src, uint32_t stride, unsigned lines);

/* Finishes the file (EOI). Needs every line fed. *total_len gets the JPEG's length in bytes (may be NULL). Returns 0 or a
 * negative MJ_E_*. The handle is dead afterwards. */
int mj_end(McpJpeg *j, uint32_t *total_len);

/* A sink that fills a buffer: pass the struct as the context. Refuses (returns 1) a chunk that does not fit, writing
 * nothing of it, so a buffer of exactly the JPEG's length succeeds and one byte less fails. */
typedef struct {
    uint8_t *p;
    uint32_t cap;
    uint32_t len;
} McpJpegBuf;

int mj_sink_buf(void *ctx, const uint8_t *data, uint32_t len);

#ifdef MCP_SELFTEST
/* Host tests only. */
enum { MJ_ST_GRAY = 0, MJ_ST_RGB565 = 1, MJ_ST_RGB888 = 2, MJ_ST_ARGB8888 = 3, MJ_ST_YUV422 = 4 };
/* CRC-32 of the little-endian bytes of ulMagnitudeFix (which 0) or hufftable (which 1). */
uint32_t mj_selftest_table_crc(unsigned which);
/* JPEGEncodeBegin on a 64 x 64 image of the given vendor pixel type, in the caller's store; 1 if it succeeded. */
int mj_selftest_begin_type(McpJpegStore *mem, unsigned type);
/* Sets or clears the start-up table check flag that start() reads. */
void mj_selftest_tables_ok(int on);
uint32_t mj_selftest_max_chunk(const McpJpeg *j);
/* The vendor's own whole-image path (JPEGAddFrame) on a block-padded BGR image: bgr holds pw x ph pixels, pitch pw * 3,
 * pw and ph multiples of the block size, output dimensions ow x oh (ow <= pw, oh <= ph). */
int mj_selftest_whole(McpJpegStore *mem, const uint8_t *bgr, unsigned ow, unsigned oh, unsigned pw, unsigned quality,
                      unsigned sub420, McpJpegSink sink, void *ctx, uint32_t *total_len);
#endif

#endif
