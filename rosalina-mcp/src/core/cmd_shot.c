/* SPDX-License-Identifier: GPL-3.0-or-later
 * SHOT: the register read, the bounds check, the whole-set tear check, the arena choice, and the three ways to send
 * the bytes. See cmd_shot.h and PLAN 2.4, 5.1, 5.2.
 *
 * A shot that must send its headers before it has read a later screen (split and strip) cannot put that screen's torn
 * state in the header. Where the registers are seen to have changed after the headers went out, END flag bit 1
 * (SHOT_END_LATE_TORN) says so. That bit is this build's addition to PROTOCOL.md; see the hand-back notes.
 */
#include "cmd_shot.h"

#include <string.h>

#include "cmd.h"
#include "pixfmt.h"
#include "sha256.h"
#include "shot_timing.h"

#define RC_BROKEN (-1) /* the connection is unusable: close it */

typedef struct {
    ShotGeom g[3];
    uint8_t torn[3];
    unsigned n;
    uint64_t total;   /* sum of bytes */
    uint64_t largest; /* biggest single screen */
    uint64_t pair_largest; /* both eyes and another screen: the larger of the eyes together and that screen; else 0 */
    unsigned ngrp;    /* split only: the groups, in capture order (g[] is reordered to match) */
    uint8_t gsz[3];   /* screens per group */
} ShotJob;

typedef struct {
    Session *s;
    Sha256Ctx sha;
    int hashing;
    int sent_ok;
    int late_torn;
    uint64_t sent;
} Sender;

/* ---- pure parts ------------------------------------------------------------------------------------------------ */

static int in_range(uint64_t pa, uint64_t len, uint64_t base, uint64_t size)
{
    return pa >= base && len <= size && (pa - base) <= (size - len);
}

int shot_range_ok(uint64_t pa, uint64_t len)
{
    if (len == 0u) {
        return 0;
    }
    return in_range(pa, len, SHOT_VRAM_PA, SHOT_VRAM_SIZE) || in_range(pa, len, SHOT_FCRAM_PA, SHOT_FCRAM_SIZE);
}

int shot_geom(unsigned screen, const PlatFbRegs *r, ShotGeom *g)
{
    ShotGeom t;
    unsigned fmt;
    unsigned bpp;
    uint32_t lines;
    int is3d = 0;
    if (r == NULL || g == NULL || screen > 2u) {
        return MCP_E_BAD_FB;
    }
    fmt = (unsigned)(r->fmt & 7u);
    bpp = pixfmt_bpp(fmt);
    if (bpp == 0u || r->stride < SHOT_PIXELS * bpp || r->stride > SHOT_MAX_STRIDE) {
        return MCP_E_BAD_FB;
    }
    if (screen == 1u) {
        lines = 320u;
    } else {
        int normal2d = ((r->fmt >> 6) & 1u) != 0u; /* L: draw.c:248-261 */
        is3d = ((r->fmt >> 5) & 1u) != 0;
        lines = (!is3d && !normal2d) ? 800u : 400u;
    }
    memset(&t, 0, sizeof t);
    t.hdr.screen = (uint8_t)screen;
    t.hdr.format = (uint8_t)fmt;
    t.hdr.pixels = (uint16_t)SHOT_PIXELS;
    t.hdr.lines = (uint16_t)lines;
    t.hdr.stride = (uint16_t)r->stride;
    t.hdr.bytes = r->stride * lines;
    t.hdr.flags = is3d ? SHOT_F_3D : 0u;
    if (t.hdr.bytes > SHOT_MAX_SCREEN_BYTES) {
        return MCP_E_BAD_FB;
    }
    t.addr = ((r->sel & 1u) != 0u) ? r->addr2 : r->addr1; /* each screen uses its own select (PLAN 5.1) */
    if (!shot_range_ok(t.addr, t.hdr.bytes)) {
        return MCP_E_BAD_FB;
    }
    t.regs = *r;
    *g = t;
    return 0;
}

static int fits(uint64_t free_bytes, uint64_t floor_bytes, uint64_t bytes)
{
    return bytes > 0u && free_bytes >= bytes && (free_bytes - bytes) >= floor_bytes;
}

ShotRung shot_choose_rung(uint64_t free_bytes, uint64_t floor_bytes, int menu_open, uint64_t total, uint64_t pair_largest,
                          uint64_t largest, ShotRung best)
{
    if (menu_open) {
        return SHOT_RUNG_STRIP; /* no new arena while the menu is open (PLAN 2.4) */
    }
    if (best <= SHOT_RUNG_WHOLE && fits(free_bytes, floor_bytes, total)) {
        return SHOT_RUNG_WHOLE;
    }
    if (best <= SHOT_RUNG_PAIR && pair_largest != 0u && fits(free_bytes, floor_bytes, pair_largest)) {
        return SHOT_RUNG_PAIR;
    }
    if (best <= SHOT_RUNG_SINGLE && fits(free_bytes, floor_bytes, largest)) {
        return SHOT_RUNG_SINGLE;
    }
    return SHOT_RUNG_STRIP;
}

ShotMode shot_choose(uint64_t free_bytes, uint64_t floor_bytes, int menu_open, uint64_t total, uint64_t largest,
                     ShotMode best)
{
    ShotRung r = shot_choose_rung(free_bytes, floor_bytes, menu_open, total, 0u, largest,
                                  best == SHOT_WHOLE ? SHOT_RUNG_WHOLE : (best == SHOT_SPLIT ? SHOT_RUNG_SINGLE : SHOT_RUNG_STRIP));
    return (r == SHOT_RUNG_WHOLE) ? SHOT_WHOLE : (r == SHOT_RUNG_STRIP ? SHOT_STRIP : SHOT_SPLIT);
}

unsigned shot_split_layout(ShotGeom *g, unsigned n, int pair, uint8_t gsz[3])
{
    ShotGeom t[3];
    unsigned i;
    unsigned k = 0;
    unsigned id;
    if (g == NULL || gsz == NULL || n == 0u || n > 3u) {
        return 0;
    }
    memset(t, 0, sizeof t);
    if (n == 3u) {
        static const uint8_t ord[3] = { 0u, 2u, 1u }; /* left, right, bottom: the eyes next to each other */
        for (id = 0; id < 3u; id++) {
            for (i = 0; i < 3u; i++) {
                if (g[i].hdr.screen == ord[id] && k < 3u) {
                    t[k++] = g[i];
                    break; /* one screen per id: a repeat leaves k short and the job is refused */
                }
            }
        }
        if (k != 3u) {
            return 0; /* not left, right and bottom: the caller built a bad job */
        }
        memcpy(g, t, sizeof t);
    } else if (n == 2u && g[1].hdr.bytes < g[0].hdr.bytes) {
        ShotGeom sw = g[0]; /* the smaller screen first: the least gap before the second capture */
        g[0] = g[1];
        g[1] = sw;
    }
    if (pair && n == 3u) {
        gsz[0] = 2u;
        gsz[1] = 1u;
        gsz[2] = 0u;
        return 2u;
    }
    for (i = 0; i < 3u; i++) {
        gsz[i] = (i < n) ? 1u : 0u;
    }
    return n;
}

int shot_hdr_encode(uint8_t out[SHOT_HDR_LEN], const ShotHdr *h)
{
    if (out == NULL || h == NULL) {
        return -1;
    }
    out[0] = h->screen;
    out[1] = h->format;
    wr_u16(out + 2, h->pixels);
    wr_u16(out + 4, h->lines);
    wr_u16(out + 6, h->stride);
    out[8] = h->flags;
    wr_u32(out + 9, h->bytes);
    wr_u64(out + 13, h->tick);
    return 0;
}

int shot_hdr_decode(const uint8_t in[SHOT_HDR_LEN], ShotHdr *h)
{
    if (in == NULL || h == NULL) {
        return -1;
    }
    h->screen = in[0];
    h->format = in[1];
    h->pixels = rd_u16(in + 2);
    h->lines = rd_u16(in + 4);
    h->stride = rd_u16(in + 6);
    h->flags = in[8];
    h->bytes = rd_u32(in + 9);
    h->tick = rd_u64(in + 13);
    return 0;
}

/* ---- reading --------------------------------------------------------------------------------------------------- */

static int regs_equal(const PlatFbRegs *a, const PlatFbRegs *b)
{
    return a->sel == b->sel && a->addr1 == b->addr1 && a->addr2 == b->addr2 && a->fmt == b->fmt &&
           a->stride == b->stride;
}

static uint32_t strip_bytes(const ShotGeom *g)
{
    uint32_t lps = SHOT_STRIP_BYTES / g->hdr.stride; /* stride <= 16384, so at least 1 line fits */
    return (lps == 0u ? 1u : lps) * g->hdr.stride;
}

/* One strip: the range is checked again, flushed, then copied. Nothing is read when the range is bad. */
static int read_strip(const ShotGeom *g, uint32_t off, uint32_t n, uint8_t *dst)
{
    uint64_t pa = (uint64_t)g->addr + off;
    if (n == 0u || n > SHOT_STRIP_BYTES || off > g->hdr.bytes || n > g->hdr.bytes - off || !shot_range_ok(pa, n)) {
        return MCP_E_BAD_FB;
    }
    if (plat_scr_flush((uint32_t)pa, n) != PLAT_OK || plat_scr_copy((uint32_t)pa, dst, n) != PLAT_OK) {
        return MCP_E_IO;
    }
    return 0;
}

/* The whole screen into dst (g->hdr.bytes long). */
static int copy_screen(const ShotGeom *g, uint8_t *dst)
{
    uint32_t sb = strip_bytes(g);
    uint32_t off;
    for (off = 0; off < g->hdr.bytes; off += sb) {
        uint32_t n = (g->hdr.bytes - off < sb) ? (g->hdr.bytes - off) : sb;
        int rc = read_strip(g, off, n, dst + off);
        if (rc != 0) {
            return rc;
        }
    }
    return 0;
}

/* Half size (S1-1 burst): 2 x 2 average, line pairs at a time through scratch (2 x stride bytes, at most one strip). The
 * output has SHOT_PIXELS / 2 pixels of the same format per line. *conv gets the ticks spent averaging. */
static void halve_pair(unsigned fmt, unsigned bpp, const uint8_t *l0, const uint8_t *l1, uint8_t *out)
{
    unsigned k;
    for (k = 0; k < SHOT_PIXELS / 2u; k++) {
        const uint8_t *q[4];
        unsigned sum[3] = { 0u, 0u, 0u };
        unsigned i;
        q[0] = l0 + 2u * k * bpp;
        q[1] = q[0] + bpp;
        q[2] = l1 + 2u * k * bpp;
        q[3] = q[2] + bpp;
        for (i = 0; i < 4u; i++) {
            uint8_t bgr[3] = { 0, 0, 0 };
            (void)pixfmt_to_bgr8(fmt, q[i], bgr); /* fmt was checked by shot_geom; a failure leaves black */
            sum[0] += bgr[0];
            sum[1] += bgr[1];
            sum[2] += bgr[2];
        }
        (void)pixfmt_from_rgba(fmt, (uint8_t)((sum[2] + 2u) / 4u), (uint8_t)((sum[1] + 2u) / 4u),
                               (uint8_t)((sum[0] + 2u) / 4u), 0xFFu, out + k * bpp); /* ditto */
    }
}

static int copy_screen_half(const ShotGeom *g, uint8_t *dst, uint8_t *scratch, uint64_t *conv)
{
    unsigned bpp = pixfmt_bpp(g->hdr.format);
    uint32_t stride = g->hdr.stride;
    uint32_t out_stride = (SHOT_PIXELS / 2u) * bpp;
    uint32_t line;
    if (bpp == 0u || scratch == NULL || 2u * stride > SHOT_STRIP_BYTES || (g->hdr.lines & 1u) != 0u) {
        return MCP_E_BAD_FB;
    }
    for (line = 0; line < g->hdr.lines; line += 2u) {
        int rc = read_strip(g, line * stride, 2u * stride, scratch);
        uint64_t t0;
        if (rc != 0) {
            return rc;
        }
        t0 = plat_ticks();
        halve_pair(g->hdr.format, bpp, scratch, scratch + stride, dst + (size_t)(line / 2u) * out_stride);
        if (conv != NULL) {
            *conv += plat_ticks() - t0;
        }
    }
    return 0;
}

/* Copy, then read the register set again; a changed set means copy again, up to SHOT_TRIES copies in all (PLAN 5.1).
 * *torn = 1 when the last copy still crossed a change. A change of size or format is torn at once: the declared size
 * cannot be met by a later copy. */
static int snapshot(ShotGeom *g, uint8_t *dst, uint8_t *torn, int half, uint8_t *scratch, uint64_t *conv)
{
    unsigned attempt;
    *torn = 0;
    for (attempt = 0; attempt < SHOT_TRIES; attempt++) {
        PlatFbRegs after;
        ShotGeom ng;
        int rc;
        g->hdr.tick = plat_ticks();
        rc = half ? copy_screen_half(g, dst, scratch, conv) : copy_screen(g, dst);
        if (rc != 0) {
            return rc;
        }
        if (plat_scr_regs(g->hdr.screen, &after) != PLAT_OK) {
            return MCP_E_IO;
        }
        if (regs_equal(&g->regs, &after)) {
            return 0;
        }
        if (shot_geom(g->hdr.screen, &after, &ng) != 0 || ng.hdr.bytes != g->hdr.bytes ||
            ng.hdr.stride != g->hdr.stride || ng.hdr.format != g->hdr.format || ng.hdr.lines != g->hdr.lines) {
            *torn = 1;
            return 0;
        }
        g->addr = ng.addr; /* follow the new buffer and read again */
        g->regs = after;
    }
    *torn = 1;
    return 0;
}

/* ---- sending --------------------------------------------------------------------------------------------------- */

static int send_data(Sender *x, const uint8_t *p, size_t n)
{
    size_t off = 0;
    int s1 = (shot_levers() & LEVER_S1) != 0u; /* lever s1: 64 KB frames, sent from the buffer with no copy into tx_buf */
    size_t chunk = s1 ? (size_t)PROTO_MAX_LEN_BULK : (size_t)SESSION_DATA_CHUNK;
    while (off < n) {
        size_t c = (n - off < chunk) ? (n - off) : chunk;
        if (x->hashing) {
            (void)sha256_update(&x->sha, p + off, c);
        }
        st_mark(ST_HASH);
        if ((s1 ? session_send_data_direct(x->s, p + off, c) : session_send(x->s, PT_DATA, 0, p + off, c)) != 0) {
            return RC_BROKEN;
        }
        st_mark(ST_SEND);
        off += c;
        x->sent += c;
    }
    return 0;
}

static int send_ok_headers(Sender *x, const ShotJob *j, uint8_t extra)
{
    uint8_t buf[3u * SHOT_HDR_LEN];
    unsigned i;
    for (i = 0; i < j->n; i++) {
        ShotHdr h = j->g[i].hdr;
        h.flags = (uint8_t)(h.flags | extra | (j->torn[i] ? SHOT_F_TORN : 0u));
        (void)shot_hdr_encode(buf + i * SHOT_HDR_LEN, &h);
    }
    if (session_ok(x->s, buf, j->n * SHOT_HDR_LEN) != 0) {
        return RC_BROKEN;
    }
    st_mark(ST_SEND);
    x->sent_ok = 1;
    return 0;
}

static int send_end(Sender *x)
{
    uint8_t p[8u + SHA256_DIGEST_LEN];
    size_t len = 8u;
    uint16_t flags = x->late_torn ? SHOT_END_LATE_TORN : 0u;
    wr_u64(p, x->sent);
    if (x->hashing) {
        (void)sha256_final(&x->sha, p + 8);
        len += SHA256_DIGEST_LEN;
        flags |= SHOT_END_HASH;
    }
    st_mark(ST_HASH);
    if (session_send(x->s, PT_END, flags, p, len) != 0) {
        return RC_BROKEN;
    }
    st_mark(ST_SEND);
    return 0;
}

static int run_whole(Sender *x, ShotJob *j, uint8_t *arena)
{
    uint32_t off = 0;
    unsigned i;
    int rc;
    for (i = 0; i < j->n; i++) {
        rc = snapshot(&j->g[i], arena + off, &j->torn[i], 0, NULL, NULL);
        if (rc != 0) {
            return rc;
        }
        st_mark(ST_COPY);
        off += j->g[i].hdr.bytes;
    }
    rc = send_ok_headers(x, j, 0);
    return (rc != 0) ? rc : send_data(x, arena, off);
}

/* S1-2: the groups in capture order. Each group is copied (its screens back to back) as soon as the group before has handed
 * its last byte to the socket; the headers of every group go out with the first. */
static int run_split(Sender *x, ShotJob *j, uint8_t *arena)
{
    unsigned gi;
    unsigned k = 0;
    uint64_t t_first = 0;
    for (gi = 0; gi < j->ngrp; gi++) {
        uint32_t off = 0;
        unsigned m;
        int rc = 0;
        if (gi == 0u) { /* the header tick is the capture tick: stamp it here, just before the copy */
            unsigned q;
            t_first = plat_ticks();
            for (q = 0; q < j->gsz[0]; q++) {
                j->g[q].hdr.tick = t_first;
            }
        } else {
            st_gap((uint32_t)(plat_ticks() - t_first)); /* the last group's capture so far; the final value stays */
        }
        for (m = 0; m < j->gsz[gi] && rc == 0; m++, k++) {
            rc = snapshot(&j->g[k], arena + off, &j->torn[k], 0, NULL, NULL);
            off += j->g[k].hdr.bytes;
            if (rc == 0 && gi > 0u && j->torn[k]) {
                x->late_torn = 1;
            }
        }
        if (rc != 0) {
            return rc;
        }
        st_mark(ST_COPY);
        if (gi == 0u) {
            unsigned q;
            for (q = j->gsz[0]; q < j->n; q++) {
                j->g[q].hdr.tick = 0u; /* captured after the headers went out: the wire says so with tick 0 */
            }
            rc = send_ok_headers(x, j, (j->n >= 2u) ? SHOT_F_SPLIT : 0u);
        }
        if (rc == 0) {
            rc = send_data(x, arena, off);
        }
        if (rc != 0) {
            return rc;
        }
    }
    return 0;
}

static int run_strip(Sender *x, ShotJob *j, uint8_t *buf)
{
    unsigned i;
    int rc = send_ok_headers(x, j, SHOT_F_STRIP);
    for (i = 0; rc == 0 && i < j->n; i++) {
        const ShotGeom *g = &j->g[i];
        uint32_t sb = strip_bytes(g);
        uint32_t off;
        PlatFbRegs after;
        for (off = 0; rc == 0 && off < g->hdr.bytes; off += sb) {
            uint32_t n = (g->hdr.bytes - off < sb) ? (g->hdr.bytes - off) : sb;
            rc = read_strip(g, off, n, buf);
            st_mark(ST_COPY);
            if (rc == 0) {
                rc = send_data(x, buf, n);
            }
        }
        if (rc == 0 && plat_scr_regs(g->hdr.screen, &after) == PLAT_OK && !regs_equal(&g->regs, &after)) {
            x->late_torn = 1;
        }
    }
    return rc;
}

/* ---- the command ----------------------------------------------------------------------------------------------- */

/* Read the register sets of the screens asked for and check them. 0 or an MCP_E_ code; nothing is read from memory. */
static int build_job(ShotJob *j, unsigned scr)
{
    ShotGeom left;
    unsigned id;
    int have_left = 0;
    memset(j, 0, sizeof *j);
    memset(&left, 0, sizeof left);
    if ((scr & 5u) != 0u) { /* the top screen: also needed to judge the right eye */
        PlatFbRegs r;
        if (plat_scr_regs(0, &r) != PLAT_OK) {
            return MCP_E_IO;
        }
        if (shot_geom(0, &r, &left) != 0) {
            return MCP_E_BAD_FB;
        }
        have_left = 1;
    }
    for (id = 0; id < 3u; id++) {
        ShotGeom g;
        PlatFbRegs r;
        int rc;
        if ((id == 0u && (scr & 1u) == 0u) || (id == 1u && (scr & 2u) == 0u) || (id == 2u && (scr & 4u) == 0u)) {
            continue;
        }
        if (id == 0u && have_left) {
            g = left;
        } else {
            if (plat_scr_regs(id, &r) != PLAT_OK) {
                return MCP_E_IO;
            }
            rc = shot_geom(id, &r, &g);
            if (rc != 0) {
                return rc;
            }
        }
        /* the right eye only with 3D on and an address of its own (L: menus.c:392-398) */
        if (id == 2u && ((left.hdr.flags & SHOT_F_3D) == 0u || g.addr == left.addr)) {
            continue;
        }
        g.hdr.tick = plat_ticks();
        j->g[j->n++] = g;
        j->total += g.hdr.bytes;
        if (g.hdr.bytes > j->largest) {
            j->largest = g.hdr.bytes;
        }
    }
    if (j->n == 3u) { /* left, bottom, right: the eyes together are a group if they fit */
        uint64_t eyes = 0;
        uint64_t other = 0;
        for (id = 0; id < 3u; id++) {
            if (j->g[id].hdr.screen == 1u) {
                other = j->g[id].hdr.bytes;
            } else {
                eyes += j->g[id].hdr.bytes;
            }
        }
        j->pair_largest = (eyes > other) ? eyes : other;
    }
    return (j->n == 0u) ? MCP_E_BAD_FB : 0;
}

static uint64_t rung_bytes(const ShotJob *j, ShotRung r)
{
    return (r == SHOT_RUNG_WHOLE) ? j->total : ((r == SHOT_RUNG_PAIR) ? j->pair_largest : j->largest);
}

static int run_shot(Sender *x, ShotJob *j, CmdCtx *c)
{
    ShotRung rung;
    uint64_t freeb = 0;
    uint8_t *arena = NULL;
    int rc;
    unsigned tries;
    st_begin(j->n);
    if (plat_region_free(PLAT_REGION_SYSTEM, &freeb) != PLAT_OK) {
        freeb = 0;
    }
    rung = shot_choose_rung(freeb, c->sys_floor, plat_menu_is_open(), j->total, j->pair_largest, j->largest, SHOT_RUNG_WHOLE);
    for (tries = 0; tries < 3u && rung != SHOT_RUNG_STRIP; tries++) {
        arena = (uint8_t *)plat_arena_take((size_t)rung_bytes(j, rung));
        if (arena != NULL) {
            break;
        }
        rung = shot_choose_rung(freeb, c->sys_floor, 0, j->total, j->pair_largest, j->largest, (ShotRung)(rung + 1)); /* refused: smaller */
    }
    if (arena == NULL) {
        rung = SHOT_RUNG_STRIP;
    }
    st_mode((uint8_t)(rung == SHOT_RUNG_WHOLE ? SHOT_WHOLE : (rung == SHOT_RUNG_STRIP ? SHOT_STRIP : SHOT_SPLIT)));
    st_held((arena != NULL && c->held_total != NULL) ? c->held_total() : 0u);
    st_mark(ST_ARENA);
    if (rung == SHOT_RUNG_WHOLE) {
        rc = run_whole(x, j, arena);
    } else if (rung == SHOT_RUNG_STRIP) {
        rc = run_strip(x, j, c->strip);
    } else {
        j->ngrp = shot_split_layout(j->g, j->n, rung == SHOT_RUNG_PAIR, j->gsz);
        rc = (j->ngrp == 0u) ? MCP_E_BAD_FB : run_split(x, j, arena);
    }
    if (arena != NULL) {
        plat_arena_give(arena);
    }
    rc = (rc != 0) ? rc : send_end(x);
    st_end(x->sent);
    return rc;
}

/* The sleep hold (HOLD_SEND, PLAN 2.4): counted from before the first byte of a shot's send to every way out. */
static void send_hold(CmdCtx *c, int on)
{
    plat_lock();
    if (on) {
        if (c->link.send_active < 255u) {
            c->link.send_active++;
        }
    } else if (c->link.send_active > 0u) {
        c->link.send_active--;
    }
    plat_unlock();
}

int cmd_shot(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    ShotJob job;
    Sender x;
    int rc;
    if (s == NULL || h == NULL || s->cmd == NULL || (payload == NULL && h->len > 0u)) {
        return 1;
    }
    if (s->role != MCP_ROLE_CONTROL) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    if (h->len != 4u || (payload[0] & 3u) == 0u || payload[0] > 7u || payload[1] > 1u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    if (payload[1] == 1u) { /* JPEG: capability bit 9, from M8a */
        return (session_err(s, MCP_E_UNSUPPORTED, payload[1]) != 0) ? 1 : 0;
    }
    rc = build_job(&job, payload[0]);
    if (rc != 0) {
        return (session_err(s, (unsigned)rc, 0) != 0) ? 1 : 0;
    }
    memset(&x, 0, sizeof x);
    x.s = s;
    x.hashing = (h->flags & SHOT_END_HASH) != 0u;
    if (x.hashing) {
        sha256_init(&x.sha);
    }
    send_hold(s->cmd, 1);
    rc = run_shot(&x, &job, s->cmd);
    send_hold(s->cmd, 0);
    if (rc == 0) {
        return 0;
    }
    if (rc > 0 && !x.sent_ok) {
        return (session_err(s, (unsigned)rc, 0) != 0) ? 1 : 0; /* nothing was sent yet: a clean refusal */
    }
    return 1; /* the reply was already under way: only closing tells the Mac */
}

/* ---- S1-1: the burst and the send test (SELFTEST 9 and 8, debug builds; the sender is in session.c) ---------------- */

void bsend_end(CmdCtx *c)
{
    uint8_t *arena;
    int held;
    if (c == NULL) {
        return;
    }
    arena = c->bsend.arena;
    held = c->bsend.phase != BS_NONE;
    c->bsend.arena = NULL;
    c->bsend.phase = BS_NONE;
    if (arena != NULL && c->burst_give != NULL) {
        c->burst_give(arena);
    }
    if (held) {
        send_hold(c, 0);
    }
}

static int bsend_busy_or_arg(const CmdCtx *c)
{
    return (c->bsend.phase != BS_NONE) ? MCP_E_BUSY : 0;
}

int bsend_begin_test(CmdCtx *c, const Session *s, uint32_t bytes)
{
    BulkSend *b;
    if (c == NULL || s == NULL || s->serial == 0u) {
        return MCP_E_BAD_FRAME;
    }
    if (bsend_busy_or_arg(c) != 0) {
        return MCP_E_BUSY;
    }
    if (bytes == 0u || bytes > SELFTEST_SEND_MAX) {
        return MCP_E_TOO_BIG;
    }
    b = &c->bsend;
    memset(b, 0, sizeof *b);
    b->kind = SELFTEST_SENDTEST;
    b->serial = s->serial;
    b->total = bytes;
    sha256_init(&b->sha);
    b->phase = BS_SEND;
    send_hold(c, 1);
    st_ring_clear();
    return 0;
}

static int burst_screen_ok(unsigned screen, const ShotGeom *g)
{
    PlatFbRegs r;
    ShotGeom left;
    if (screen != 2u) {
        return 1;
    }
    if (plat_scr_regs(0, &r) != PLAT_OK || shot_geom(0, &r, &left) != 0) {
        return 0;
    }
    return (left.hdr.flags & SHOT_F_3D) != 0u && g->addr != left.addr;
}

int bsend_begin_burst(CmdCtx *c, const Session *s, unsigned screen, int half, unsigned frames)
{
    PlatFbRegs r;
    ShotGeom g;
    BulkSend *b;
    uint64_t freeb = 0;
    uint64_t total;
    uint32_t fb;
    unsigned bpp;
    if (c == NULL || s == NULL || s->serial == 0u || screen > 2u || frames == 0u) {
        return MCP_E_BAD_FRAME;
    }
    if (c->burst_take == NULL || c->burst_give == NULL) {
        return MCP_E_UNSUPPORTED;
    }
    if (bsend_busy_or_arg(c) != 0) {
        return MCP_E_BUSY;
    }
    if (plat_scr_regs(screen, &r) != PLAT_OK) {
        return MCP_E_IO;
    }
    if (shot_geom(screen, &r, &g) != 0 || !burst_screen_ok(screen, &g)) {
        return MCP_E_BAD_FB;
    }
    bpp = pixfmt_bpp(g.hdr.format);
    if (half && (2u * g.hdr.stride > SHOT_STRIP_BYTES || (g.hdr.lines & 1u) != 0u)) {
        return MCP_E_BAD_FB;
    }
    fb = half ? (uint32_t)(g.hdr.lines / 2u) * ((SHOT_PIXELS / 2u) * bpp) : g.hdr.bytes;
    total = (uint64_t)fb * frames;
    if (total > BURST_MAX_BYTES) {
        return MCP_E_TOO_BIG;
    }
    if (plat_menu_is_open() ||
        plat_region_free(PLAT_REGION_SYSTEM, &freeb) != PLAT_OK || freeb < total || (freeb - total) < c->sys_floor) {
        c->low_memory = 1;
        return MCP_E_LOW_MEMORY;
    }
    if (c->held_total != NULL && c->held_total() != 0u) {
        return MCP_E_BUSY; /* another arena is held (the page's hold row, say): not a memory shortage, so the flag stays */
    }
    b = &c->bsend;
    memset(b, 0, sizeof *b);
    b->arena = c->burst_take((size_t)total); /* the glue takes it only with no other arena held (PLAN 2.4) */
    if (b->arena == NULL) {
        c->low_memory = 1;
        return MCP_E_LOW_MEMORY;
    }
    b->kind = SELFTEST_BURST;
    b->half = (uint8_t)(half != 0);
    b->serial = s->serial;
    b->g = g;
    b->frames = frames;
    b->frame_bytes = fb;
    b->total = total;
    sha256_init(&b->sha);
    b->phase = BS_CAPTURE;
    send_hold(c, 1);
    st_ring_clear();
    return 0;
}

int bsend_capture(CmdCtx *c)
{
    BulkSend *b = &c->bsend;
    PlatFbRegs r;
    ShotGeom g;
    uint8_t torn = 0;
    uint64_t conv = 0;
    uint64_t t0;
    uint64_t span;
    int rc;
    if (b->phase != BS_CAPTURE || b->arena == NULL || b->done_frames >= b->frames) {
        return -(int)MCP_E_BAD_FRAME;
    }
    if (plat_scr_regs(b->g.hdr.screen, &r) != PLAT_OK) {
        return -(int)MCP_E_IO;
    }
    rc = shot_geom(b->g.hdr.screen, &r, &g);
    if (rc != 0 || g.hdr.format != b->g.hdr.format || g.hdr.bytes != b->g.hdr.bytes || g.hdr.stride != b->g.hdr.stride ||
        g.hdr.lines != b->g.hdr.lines) {
        return -(int)MCP_E_BAD_FB; /* the picture changed shape: frames of two shapes cannot share one header */
    }
    t0 = plat_ticks();
    rc = snapshot(&g, b->arena + (size_t)b->done_frames * b->frame_bytes, &torn, b->half, c->strip, &conv);
    if (rc != 0) {
        return -rc;
    }
    span = plat_ticks() - t0;
    st_ring_push(b->done_frames, b->frame_bytes, (uint32_t)(span > conv ? span - conv : 0u), (uint32_t)conv, torn);
    b->done_frames++;
    return (b->done_frames >= b->frames) ? 1 : 0;
}

void bsend_burst_ok(const BulkSend *b, uint8_t out[SHOT_HDR_LEN + 2u])
{
    ShotHdr h = b->g.hdr;
    if (b->half) {
        h.pixels = (uint16_t)(SHOT_PIXELS / 2u);
        h.lines = (uint16_t)(h.lines / 2u);
        h.stride = (uint16_t)((SHOT_PIXELS / 2u) * pixfmt_bpp(h.format));
        h.flags = (uint8_t)(h.flags | SHOT_F_HALF);
    }
    h.bytes = b->frame_bytes;
    (void)shot_hdr_encode(out, &h);
    wr_u16(out + SHOT_HDR_LEN, (uint16_t)b->frames);
}
