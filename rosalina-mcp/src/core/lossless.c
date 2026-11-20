/* SPDX-License-Identifier: GPL-3.0-or-later
 * The lossless screenshot coder, see lossless.h. Written from the public QOI format description and from
 * tools/lossless_pregate.py (qoi_encode), which this must equal byte for byte.
 */
#include "lossless.h"

#ifdef MCP_LOSSLESS

#include "pixfmt.h"

int lz_fmt_ok(unsigned fmt)
{
    return fmt == PIX_BGR8 || fmt == PIX_RGB565;
}

void lz_begin(LzEnc *e, unsigned bpp, uint8_t *out, uint32_t cap)
{
    unsigned i;
    for (i = 0; i < 64u; i++) {
        e->index[i] = 0u;
    }
    e->prev = 0u;
    e->pos = 0u;
    e->cap = cap;
    e->out = out;
    e->run = 0u;
    e->bpp = (uint8_t)bpp;
    e->over = 0u;
}

/* n bytes of room, or NULL (and e->over) when they would pass cap. */
static uint8_t *room(LzEnc *e, unsigned n)
{
    uint8_t *p;
    if (e->over || e->cap - e->pos < n) {
        e->over = 1u;
        return 0;
    }
    p = e->out + e->pos;
    e->pos += n;
    return p;
}

static void flush_run(LzEnc *e)
{
    uint8_t *p = room(e, 1u);
    if (p != 0) {
        *p = (uint8_t)(0xC0u | (e->run - 1u));
    }
    e->run = 0u;
}

void lz_line(LzEnc *e, const uint8_t *src)
{
    unsigned n;
    for (n = 0; n < LZ_PIXELS && !e->over; n++) {
        const uint8_t *q = src;
        unsigned r, g, b, h;
        int dr, dg, db;
        uint32_t px;
        uint8_t *o;
        if (e->bpp == 3u) {
            b = src[0];
            g = src[1];
            r = src[2];
            src += 3;
        } else {
            unsigned v = (unsigned)src[0] | ((unsigned)src[1] << 8);
            r = (v >> 11) & 31u;
            g = (v >> 5) & 63u;
            b = v & 31u;
            src += 2;
        }
        px = ((uint32_t)r << 16) | ((uint32_t)g << 8) | b;
        if (px == e->prev) {
            if (++e->run == 62u) {
                flush_run(e);
            }
            continue;
        }
        if (e->run != 0u) {
            flush_run(e);
        }
        h = (r * 3u + g * 5u + b * 7u) & 63u;
        dr = (int)r - (int)((e->prev >> 16) & 255u);
        dg = (int)g - (int)((e->prev >> 8) & 255u);
        db = (int)b - (int)(e->prev & 255u);
        e->prev = px;
        if (e->index[h] == px) {
            o = room(e, 1u);
            if (o != 0) {
                *o = (uint8_t)h;
            }
            continue;
        }
        e->index[h] = px;
        if (e->bpp == 3u) { /* QOI wraps byte differences */
            dr = ((dr + 128) & 255) - 128;
            dg = ((dg + 128) & 255) - 128;
            db = ((db + 128) & 255) - 128;
        }
        if (dr >= -2 && dr <= 1 && dg >= -2 && dg <= 1 && db >= -2 && db <= 1) {
            o = room(e, 1u);
            if (o != 0) {
                *o = (uint8_t)(0x40 | ((dr + 2) << 4) | ((dg + 2) << 2) | (db + 2));
            }
        } else if (dg >= -32 && dg <= 31 && dr - dg >= -8 && dr - dg <= 7 && db - dg >= -8 && db - dg <= 7) {
            o = room(e, 2u);
            if (o != 0) {
                o[0] = (uint8_t)(0x80 | (dg + 32));
                o[1] = (uint8_t)(((dr - dg + 8) << 4) | (db - dg + 8));
            }
        } else if (e->bpp == 3u) {
            o = room(e, 4u);
            if (o != 0) {
                o[0] = 0xFEu;
                o[1] = (uint8_t)r;
                o[2] = (uint8_t)g;
                o[3] = (uint8_t)b;
            }
        } else {
            o = room(e, 3u);
            if (o != 0) {
                o[0] = 0xFEu;
                o[1] = q[0];
                o[2] = q[1];
            }
        }
    }
}

int32_t lz_end(LzEnc *e)
{
    if (e->run != 0u) {
        flush_run(e);
    }
    return e->over ? -1 : (int32_t)e->pos;
}

#endif
