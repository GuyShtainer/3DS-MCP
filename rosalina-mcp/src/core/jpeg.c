/* SPDX-License-Identifier: GPL-3.0-or-later
 * Strip-fed JPEG writer over bitbank2/JPEGENC (Apache-2.0). See jpeg.h.
 *
 * The vendored encoder is one header and one .inl of plain C (its own JPEGENC.cpp only wraps it in an Arduino class
 * and includes the .inl; this file does the same, in C). We use its file mode: the output goes through a write callback
 * in chunks, so no output buffer has to hold the whole JPEG. Its entry points are JPEGEncodeBegin, JPEGAddMCU,
 * JPEGEncodeEnd and, for the host test only, JPEGAddFrame; JPEGOpenRAM and JPEGOpenFile are declared in its header
 * but defined nowhere, so the state is set up here the way its C++ open() does.
 *
 * Two facts about the vendored code that this file guards:
 *  - In file mode the 2,048-byte ucFileBuf is the last field of JPEGE_IMAGE and the encoder tests for "nearly full" only
 *    after a whole block row entry (an MCU), keeping 512 bytes of headroom. A noisy 4:2:0 MCU can emit more than that,
 *    so the state here puts SLACK bytes right behind ucFileBuf and a guard word behind those; the guard is checked after
 *    every JPEGAddMCU and in mj_end, and the sink pointer and its context sit ahead of the vendor state, out of reach.
 *    Bound (M8a review nit 13): every MCU starts below the 1,536-byte high water (2,048 - 512) and a 4:2:0 MCU emits at
 *    most about 2.5 KB even with 0xFF stuffed on every byte, so the buffer peaks near 4.05 KB, under 2,048 + 3,072 =
 *    5,120. Measured on noise at best quality: 1,729 (test_jpeg asserts peak <= 5,120).
 *  - On a 32-bit target (INTPTR_MAX == INT32_MAX) the encoder takes the 32-bit bit-writer; the host is 64-bit and takes
 *    the 64-bit one. -DMCP_JPEG_FORCE32 makes the host take the target's path (the test builds both and compares).
 */
#include "jpeg.h"

#include <stdint.h>
#include <string.h>

#include "crc32.h"
#include "pixfmt.h"

#ifdef MCP_JPEG_FORCE32
#undef INTPTR_MAX
#define INTPTR_MAX INT32_MAX
#endif

/* The vendored code is not ours to make warning-free under -Wall -Wextra -Werror -Wpedantic. */
#if defined(__clang__)
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wall"
#pragma clang diagnostic ignored "-Wextra"
#pragma clang diagnostic ignored "-Wpedantic"
#pragma clang diagnostic ignored "-Wunused-function"
#pragma clang diagnostic ignored "-Wmissing-prototypes"
#pragma clang diagnostic ignored "-Wconversion"
#elif defined(__GNUC__)
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wall"
#pragma GCC diagnostic ignored "-Wextra"
#pragma GCC diagnostic ignored "-Wpedantic"
#endif
#define __LINUX__ /* the vendored header's way to include <stdlib.h> <string.h> <stdint.h> <stdio.h> instead of Arduino.h */
#define JPEGE_MCP_SZ3 /* the vendored file's marked changes (see src/vendor/jpegenc/VENDOR.txt) */
#include "../vendor/jpegenc/JPEGENC.h"
#include "../vendor/jpegenc/jpegenc.inl"
#if defined(__clang__)
#pragma clang diagnostic pop
#elif defined(__GNUC__)
#pragma GCC diagnostic pop
#endif

/* The encoder's two tables, built once at start-up (SZ-3) instead of stored. Not static: the vendored code names them. */
uint32_t ulMagnitudeFix[2048];
uint8_t hufftable[4096] __attribute__((aligned(4))); /* the vendor reads it as int * */
static uint8_t g_mj_tables_ok;

#ifdef MCP_SELFTEST
_Static_assert((int)MJ_ST_GRAY == (int)JPEGE_PIXEL_GRAYSCALE, "pixel type");
_Static_assert((int)MJ_ST_RGB565 == (int)JPEGE_PIXEL_RGB565, "pixel type");
_Static_assert((int)MJ_ST_RGB888 == (int)JPEGE_PIXEL_RGB888, "pixel type");
_Static_assert((int)MJ_ST_ARGB8888 == (int)JPEGE_PIXEL_ARGB8888, "pixel type");
_Static_assert((int)MJ_ST_YUV422 == (int)JPEGE_PIXEL_YUV422, "pixel type");
#endif

#define MJ_CRC_MAGFIX 0xb0e12855u
#define MJ_CRC_HUFF 0x2c72a906u

/* Runs from __libc_init_array (console) or before main (host): after .bss is zero, before any thread. Unsigned
 * arithmetic only, so host clang and console gcc build the same bytes; the CRCs below prove it. */
static void mj_tables_init(void) __attribute__((constructor));
static void mj_tables_init(void)
{
    uint32_t i;
    for (i = 0u; i < 2048u; i++) {
        int d = (int)i - 1024;
        uint32_t a = d < 0 ? 0u - (uint32_t)d : (uint32_t)d;
        uint32_t m = 0u;
        uint32_t nd;
        while ((a >> m) != 0u) {
            m++;
        }
        nd = d >= 0 ? (uint32_t)d : ((uint32_t)d - 1u) & ((1u << m) - 1u);
        ulMagnitudeFix[i] = (nd << 16) | m;
    }
    JPEGMakeHuffTablesE(hufftable);
    g_mj_tables_ok = (uint8_t)(crc32_update(CRC32_START, (const uint8_t *)ulMagnitudeFix, sizeof ulMagnitudeFix) == MJ_CRC_MAGFIX &&
                               crc32_update(CRC32_START, hufftable, sizeof hufftable) == MJ_CRC_HUFF);
}

#define SLACK 3072u
#define GUARD 0x4A504547u /* "JPEG" */

typedef struct {
    JPEGE_IMAGE img;
    uint8_t slack[SLACK]; /* must follow img.ucFileBuf directly */
    uint32_t guard;
} Vendor;

struct McpJpeg {
    McpJpegSink sink; /* ahead of v on purpose: an overrun of v cannot reach them */
    void *sink_ctx;
    Vendor v;
    JPEGENCODE enc;
    uint8_t *work;
    uint8_t *tmp_a; /* half: first input line of a pair, as BGR (width * 3) */
    uint8_t *tmp_b; /* half: scratch for the second */
    uint32_t sink_err;
    int32_t err; /* the MJ_E_* code that stopped the encode (state 2) */
    uint32_t out_len;
    uint32_t max_chunk;
    uint32_t in_done;
    uint32_t in_height;
    uint32_t width;
    uint32_t ow;      /* output width in pixels */
    uint32_t oh;
    uint32_t pw;      /* ow padded to whole blocks */
    uint32_t row_fill; /* output rows of the current block row already in work */
    uint32_t mcu;     /* 8 or 16 */
    uint32_t bpp;
    uint8_t fmt;
    uint8_t half;
    uint8_t state; /* 1 running, 2 failed, 3 finished */
};

_Static_assert(sizeof(struct McpJpeg) <= MJ_STATE_BYTES, "McpJpegStore too small for struct McpJpeg");
_Static_assert(offsetof(JPEGE_IMAGE, ucFileBuf) + JPEGE_FILE_BUF_SIZE == sizeof(JPEGE_IMAGE),
               "slack must follow ucFileBuf directly");
_Static_assert(offsetof(Vendor, slack) == sizeof(JPEGE_IMAGE), "slack must follow img directly");

static int32_t write_cb(JPEGE_FILE *f, uint8_t *buf, int32_t len)
{
    McpJpeg *j = (McpJpeg *)f->fHandle;
    if (len <= 0 || j->sink_err != 0u) {
        return 0;
    }
    if (j->sink(j->sink_ctx, buf, (uint32_t)len) != 0) {
        j->sink_err = 1u;
        return 0;
    }
    j->out_len += (uint32_t)len;
    if ((uint32_t)len > j->max_chunk) {
        j->max_chunk = (uint32_t)len;
    }
    return len;
}

static unsigned enc_quality(unsigned q)
{
    return 3u - q; /* 0 low .. 3 best  ->  JPEGE_Q_LOW (3) .. JPEGE_Q_BEST (0) */
}

static uint32_t out_dim(uint32_t n, unsigned half)
{
    return half ? (n + 1u) / 2u : n;
}

uint32_t mj_work_bytes(unsigned width, unsigned sub420, unsigned half)
{
    uint32_t mcu = sub420 ? 16u : 8u;
    uint32_t pw;
    if (width == 0u || width > MJ_MAX_W) {
        return 0u;
    }
    pw = (out_dim(width, half) + mcu - 1u) / mcu * mcu;
    return mcu * pw * 3u + (half ? 2u * width * 3u : 0u);
}

static int fail(McpJpeg *j, int rc)
{
    j->state = 2u;
    j->err = rc;
    return rc;
}

/* Starts the vendored encoder on j (v zeroed by the caller). */
static int start(McpJpeg *j, unsigned ow, unsigned oh, unsigned quality, unsigned sub420)
{
    Vendor *v = &j->v;
    /* the encoder reads its Huffman tables as 16-bit values from a byte array */
    if (((uintptr_t)hufftable & 1u) != 0u || !g_mj_tables_ok) {
        return MJ_E_ENC;
    }
    memset(v, 0, sizeof *v);
    v->guard = GUARD;
    v->img.pfnWrite = write_cb;
    v->img.JPEGFile.fHandle = j;
    v->img.pHighWater = &v->img.ucFileBuf[JPEGE_FILE_BUF_SIZE - 512];
    if (JPEGEncodeBegin(&v->img, &j->enc, (int)ow, (int)oh, JPEGE_PIXEL_RGB888,
                        sub420 ? JPEGE_SUBSAMPLE_420 : JPEGE_SUBSAMPLE_444, (uint8_t)enc_quality(quality)) != JPEGE_SUCCESS) {
        return MJ_E_ENC;
    }
    return 0;
}

int mj_begin(McpJpeg **out, McpJpegStore *mem, const McpJpegCfg *cfg)
{
    McpJpeg *j;
    uint32_t need;
    uint32_t pix;
    int rc;
    if (out == NULL || mem == NULL || cfg == NULL) {
        return MJ_E_PARAM;
    }
    *out = NULL;
    if (cfg->sink == NULL || cfg->work == NULL || cfg->width == 0u || cfg->width > MJ_MAX_W || cfg->height == 0u ||
        cfg->fmt >= PIX_FORMATS || cfg->quality > MJ_Q_BEST || cfg->sub420 > 1u || cfg->half > 1u) {
        return MJ_E_PARAM;
    }
    need = mj_work_bytes(cfg->width, cfg->sub420, cfg->half);
    if (cfg->work_cap < need) {
        return MJ_E_PARAM;
    }
    j = (McpJpeg *)mem;
    memset(mem, 0, sizeof *mem);
    j->sink = cfg->sink;
    j->sink_ctx = cfg->sink_ctx;
    j->work = cfg->work;
    j->width = cfg->width;
    j->in_height = cfg->height;
    j->half = cfg->half;
    j->fmt = cfg->fmt;
    j->bpp = pixfmt_bpp(cfg->fmt);
    j->mcu = cfg->sub420 ? 16u : 8u;
    j->ow = out_dim(cfg->width, cfg->half);
    j->oh = out_dim(cfg->height, cfg->half);
    j->pw = (j->ow + j->mcu - 1u) / j->mcu * j->mcu;
    pix = j->mcu * j->pw * 3u;
    if (cfg->half) { /* only then are the two scratch lines inside the work buffer */
        j->tmp_a = cfg->work + pix;
        j->tmp_b = cfg->work + pix + (uint32_t)cfg->width * 3u;
    } else {
        j->tmp_a = NULL;
        j->tmp_b = NULL;
    }
    rc = start(j, j->ow, j->oh, cfg->quality, cfg->sub420);
    if (rc != 0) {
        return rc;
    }
    j->state = 1u;
    *out = j;
    return 0;
}

/* One input line of the console's format to BGR. */
static void line_to_bgr(const McpJpeg *j, const uint8_t *src, uint8_t *dst)
{
    uint32_t x;
    for (x = 0; x < j->width; x++) {
        (void)pixfmt_to_bgr8(j->fmt, src + x * j->bpp, dst + x * 3u);
    }
}

/* Pad the row r (just written, pw wide, ow valid) to pw by repeating its last pixel. */
static void pad_row(const McpJpeg *j, uint8_t *row)
{
    uint32_t x;
    for (x = j->ow; x < j->pw; x++) {
        memcpy(row + x * 3u, row + (j->ow - 1u) * 3u, 3u);
    }
}

/* The block row in work is full (or it is the last one): repeat the last row down, then encode its MCUs. */
static int flush_block_row(McpJpeg *j)
{
    uint32_t r, x;
    uint32_t stride = j->pw * 3u;
    for (r = j->row_fill; r < j->mcu; r++) {
        memcpy(j->work + r * stride, j->work + (j->row_fill - 1u) * stride, stride);
    }
    for (x = 0; x < j->pw; x += j->mcu) {
        if (JPEGAddMCU(&j->v.img, &j->enc, j->work + x * 3u, (int)stride) != JPEGE_SUCCESS) {
            return j->sink_err ? MJ_E_SINK : MJ_E_ENC;
        }
        if (j->v.guard != GUARD) { /* an overrun is caught before the next MCU can use damaged state */
            return MJ_E_ENC;
        }
    }
    j->row_fill = 0u;
    return j->sink_err ? MJ_E_SINK : 0;
}

int mj_feed(McpJpeg *j, const uint8_t *src, uint32_t stride, unsigned lines)
{
    unsigned i;
    if (j == NULL || src == NULL || lines == 0u) {
        return MJ_E_PARAM;
    }
    if (j->state != 1u) {
        return (j->state == 2u && j->err != 0) ? j->err : MJ_E_PARAM;
    }
    if (stride < j->width * j->bpp || lines > j->in_height - j->in_done) {
        return MJ_E_PARAM;
    }
    for (i = 0; i < lines; i++) {
        const uint8_t *ln = src + (size_t)i * stride;
        uint32_t idx = j->in_done;
        int last = (idx + 1u == j->in_height);
        int have_row = 0;
        uint8_t *row = j->work + j->row_fill * j->pw * 3u;
        if (!j->half) {
            line_to_bgr(j, ln, row);
            have_row = 1;
        } else if ((idx & 1u) == 0u) {
            line_to_bgr(j, ln, j->tmp_a);
            if (last) { /* odd height: the pair is the line with itself */
                memcpy(j->tmp_b, j->tmp_a, j->width * 3u);
                have_row = 1;
            }
        } else {
            line_to_bgr(j, ln, j->tmp_b);
            have_row = 1;
        }
        if (have_row && j->half) { /* mean of 2 x 2; an odd last column repeats */
            uint32_t ox;
            for (ox = 0; ox < j->ow; ox++) {
                uint32_t x0 = 2u * ox;
                uint32_t x1 = (x0 + 1u < j->width) ? x0 + 1u : x0;
                unsigned c;
                for (c = 0; c < 3u; c++) {
                    uint32_t sum = (uint32_t)j->tmp_a[x0 * 3u + c] + j->tmp_a[x1 * 3u + c] + j->tmp_b[x0 * 3u + c] +
                                   j->tmp_b[x1 * 3u + c];
                    row[ox * 3u + c] = (uint8_t)((sum + 2u) >> 2);
                }
            }
        }
        if (have_row) {
            pad_row(j, row);
            j->row_fill++;
        }
        j->in_done++;
        if (have_row && (j->row_fill == j->mcu || last)) {
            int rc = flush_block_row(j);
            if (rc != 0) {
                return fail(j, rc);
            }
        }
    }
    return 0;
}

int mj_end(McpJpeg *j, uint32_t *total_len)
{
    int rc = 0;
    if (j == NULL || j->state != 1u || j->in_done != j->in_height) {
        return MJ_E_PARAM;
    }
    j->state = 3u;
    if (j->v.guard != GUARD) {
        return MJ_E_ENC;
    }
    if (JPEGEncodeEnd(&j->v.img) == 0) {
        rc = MJ_E_ENC;
    }
    if (j->sink_err) {
        rc = MJ_E_SINK;
    }
    if (rc == 0 && j->v.guard != GUARD) {
        rc = MJ_E_ENC;
    }
    if (rc == 0 && total_len != NULL) {
        *total_len = j->out_len;
    }
    return rc;
}

int mj_sink_buf(void *ctx, const uint8_t *data, uint32_t len)
{
    McpJpegBuf *b = (McpJpegBuf *)ctx;
    if (b == NULL || data == NULL || len > b->cap - b->len) {
        return 1;
    }
    memcpy(b->p + b->len, data, len);
    b->len += len;
    return 0;
}

#ifdef MCP_SELFTEST
uint32_t mj_selftest_max_chunk(const McpJpeg *j)
{
    return j->max_chunk;
}

int mj_selftest_whole(McpJpegStore *mem, const uint8_t *bgr, unsigned ow, unsigned oh, unsigned pw, unsigned quality,
                      unsigned sub420, McpJpegSink sink, void *ctx, uint32_t *total_len)
{
    McpJpeg *j = (McpJpeg *)mem;
    int rc;
    memset(mem, 0, sizeof *mem);
    j->sink = sink;
    j->sink_ctx = ctx;
    rc = start(j, ow, oh, quality, sub420);
    if (rc != 0) {
        return rc;
    }
    (void)pw;
    if (JPEGAddFrame(&j->v.img, &j->enc, (uint8_t *)(uintptr_t)bgr, (int)(pw * 3u)) != JPEGE_SUCCESS) {
        return MJ_E_ENC;
    }
    if (JPEGEncodeEnd(&j->v.img) == 0) {
        return MJ_E_ENC;
    }
    if (j->sink_err) {
        return MJ_E_SINK;
    }
    if (total_len != NULL) {
        *total_len = j->out_len;
    }
    return 0;
}

uint32_t mj_selftest_table_crc(unsigned which)
{
    return which == 0u ? crc32_update(CRC32_START, (const uint8_t *)ulMagnitudeFix, sizeof ulMagnitudeFix)
                       : crc32_update(CRC32_START, hufftable, sizeof hufftable);
}

static int selftest_sink_ok(void *ctx, const uint8_t *data, uint32_t len)
{
    (void)ctx;
    (void)data;
    (void)len;
    return 0;
}

int mj_selftest_begin_type(McpJpegStore *mem, unsigned type)
{
    McpJpeg *j = (McpJpeg *)mem;
    Vendor *v = &j->v;
    memset(mem, 0, sizeof *mem);
    j->sink = selftest_sink_ok;
    v->guard = GUARD;
    v->img.pfnWrite = write_cb;
    v->img.JPEGFile.fHandle = j;
    v->img.pHighWater = &v->img.ucFileBuf[JPEGE_FILE_BUF_SIZE - 512];
    return JPEGEncodeBegin(&v->img, &j->enc, 64, 64, (uint8_t)type, JPEGE_SUBSAMPLE_444, JPEGE_Q_HIGH) == JPEGE_SUCCESS ? 1 : 0;
}

void mj_selftest_tables_ok(int on)
{
    g_mj_tables_ok = (uint8_t)(on != 0);
}
#endif
