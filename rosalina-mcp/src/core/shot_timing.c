/* SPDX-License-Identifier: GPL-3.0-or-later
 * S1-1: the lever mask and the timing record. See shot_timing.h. One link, one set of statics; only mcp_net touches them.
 */
#include "shot_timing.h"

#include <string.h>

#include "plat.h"
#include "session.h"

static uint8_t g_levers = (uint8_t)(MCP_SHOT_LEVERS & LEVER_MASK);

uint8_t shot_levers(void)
{
    return g_levers;
}

void shot_levers_set(uint8_t mask)
{
    g_levers = (uint8_t)(mask & LEVER_MASK);
}

#ifdef MCP_SELFTEST_TIMING

const char mcp_tag_selftest_timing[] = "T5b"; /* read by st_serialize: in the ELF exactly when T5b is linked */

typedef struct {
    uint32_t seq;
    uint32_t bytes;
    uint32_t t[5]; /* capture, convert, encode, hash, send */
} StEnt;

static struct {
    int recording;
    uint64_t start;
    uint64_t last;
    uint8_t mode;
    uint8_t screens;
    uint32_t total;
    uint32_t ph[ST_PHASES];
    uint32_t calls;
    uint32_t max_call;
    uint32_t idle;
    uint32_t slept;
    uint32_t longest;
    uint32_t sent;
    int32_t opt[2];
    uint32_t held;
    uint32_t gap;
    uint64_t added; /* spans added with st_add: part of the total, not of the clock */
} g_rec = { 0, 0, 0, 255u, 0, 0, { 0 }, 0, 0, 0, 0, 0, 0, { 0, 0 }, 0, 0, 0 };

static StEnt g_ring[ST_RING];
static uint32_t g_ring_n;    /* entries pushed since the clear (the ring keeps the last ST_RING) */

static uint32_t sat32(uint64_t v)
{
    return (v > 0xFFFFFFFFull) ? 0xFFFFFFFFu : (uint32_t)v;
}

void st_begin(unsigned screens)
{
    int32_t o0 = g_rec.opt[0];
    int32_t o1 = g_rec.opt[1];
    memset(&g_rec, 0, sizeof g_rec);
    g_rec.opt[0] = o0; /* the set codes belong to the sockets, not to one shot */
    g_rec.opt[1] = o1;
    g_rec.mode = 255u;
    g_rec.screens = (uint8_t)screens;
    g_rec.start = plat_ticks();
    g_rec.last = g_rec.start;
    g_rec.recording = 1;
}

void st_mode(uint8_t mode)
{
    g_rec.mode = mode;
}

void st_mark(StPhase p)
{
    uint64_t now;
    if (!g_rec.recording || (unsigned)p >= ST_PHASES) {
        return;
    }
    now = plat_ticks();
    g_rec.ph[p] = sat32((uint64_t)g_rec.ph[p] + (now - g_rec.last));
    g_rec.last = now;
}

void st_add(StPhase p, uint64_t ticks)
{
    if (!g_rec.recording || (unsigned)p >= ST_PHASES) {
        return;
    }
    g_rec.ph[p] = sat32((uint64_t)g_rec.ph[p] + ticks);
    g_rec.added += ticks;
}

void st_end(uint64_t bytes_sent)
{
    if (!g_rec.recording) {
        return;
    }
    g_rec.total = sat32((g_rec.last - g_rec.start) + g_rec.added);
    g_rec.sent = sat32(bytes_sent);
    g_rec.recording = 0;
}

int st_recording(void)
{
    return g_rec.recording;
}

void st_send_call(uint32_t ticks, size_t n)
{
    if (!g_rec.recording) {
        return;
    }
    g_rec.calls++;
    if (n > g_rec.max_call) {
        g_rec.max_call = (uint32_t)n;
    }
    if (ticks > g_rec.longest) {
        g_rec.longest = ticks;
    }
}

void st_gap(uint32_t ticks)
{
    g_rec.gap = ticks;
}

void st_held(uint32_t bytes)
{
    g_rec.held = bytes;
}

void st_idle(uint32_t slept_ms)
{
    if (g_rec.recording) {
        g_rec.idle++;
        g_rec.slept += slept_ms;
    }
}

void st_opt(unsigned which, int32_t code)
{
    if (which < 2u) {
        g_rec.opt[which] = code;
    }
}

void st_ring_clear(void)
{
    memset(g_ring, 0, sizeof g_ring);
    g_ring_n = 0;
}

void st_ring_push(uint32_t seq, uint32_t bytes, uint32_t capture, uint32_t convert, uint32_t encode, int torn)
{
    StEnt *e = &g_ring[g_ring_n % ST_RING];
    memset(e, 0, sizeof *e);
    e->seq = (seq & ~ST_TORN) | (torn ? ST_TORN : 0u);
    e->bytes = bytes;
    e->t[0] = capture;
    e->t[1] = convert;
    e->t[2] = encode;
    g_ring_n++;
}

void st_ring_add(uint32_t seq, uint32_t hash, uint32_t send)
{
    uint32_t i;
    uint32_t n = (g_ring_n < ST_RING) ? g_ring_n : ST_RING;
    for (i = 0; i < n; i++) {
        StEnt *e = &g_ring[i];
        if ((e->seq & ~ST_TORN) == seq) {
            e->t[3] = sat32((uint64_t)e->t[3] + hash);
            e->t[4] = sat32((uint64_t)e->t[4] + send);
            return;
        }
    }
}

uint32_t st_total(void)
{
    return g_rec.total;
}

uint32_t st_phase(StPhase p)
{
    return ((unsigned)p < ST_PHASES) ? g_rec.ph[p] : 0u;
}

uint32_t st_ring_count(void)
{
    return (g_ring_n < ST_RING) ? g_ring_n : ST_RING;
}

size_t st_serialize(uint8_t *out, size_t cap)
{
    (void)*(const volatile char *)mcp_tag_selftest_timing;
    uint32_t n = st_ring_count();
    uint32_t first = (g_ring_n < ST_RING) ? 0u : (g_ring_n % ST_RING);
    uint32_t i;
    unsigned k;
    size_t need = ST_REC_LEN + 4u + (size_t)n * ST_ENT_LEN;
    if (out == NULL || cap < need) {
        return 0;
    }
    memset(out, 0, need);
    out[0] = 2u;
    out[1] = g_rec.mode;
    out[2] = g_levers;
    out[3] = g_rec.screens;
    wr_u32(out + 4, g_rec.total);
    for (k = 0; k < ST_PHASES; k++) {
        wr_u32(out + 8 + 4u * k, g_rec.ph[k]);
    }
    wr_u32(out + 32, g_rec.calls);
    wr_u32(out + 36, g_rec.max_call);
    wr_u32(out + 40, g_rec.idle);
    wr_u32(out + 44, g_rec.slept);
    wr_u32(out + 48, g_rec.longest);
    wr_u32(out + 52, g_rec.sent);
    wr_u32(out + 56, (uint32_t)g_rec.opt[0]);
    wr_u32(out + 60, (uint32_t)g_rec.opt[1]);
    wr_u32(out + 64, g_rec.held);
    wr_u32(out + 68, g_rec.gap);
    wr_u16(out + ST_REC_LEN, (uint16_t)n);
    for (i = 0; i < n; i++) {
        const StEnt *e = &g_ring[(first + i) % ST_RING];
        uint8_t *q = out + ST_REC_LEN + 4u + (size_t)i * ST_ENT_LEN;
        wr_u32(q, e->seq);
        wr_u32(q + 4, e->bytes);
        for (k = 0; k < 5u; k++) {
            wr_u32(q + 8 + 4u * k, e->t[k]);
        }
    }
    return need;
}

#endif /* MCP_SELFTEST_TIMING */
