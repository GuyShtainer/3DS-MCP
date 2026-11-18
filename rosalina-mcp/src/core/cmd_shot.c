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

#define RC_BROKEN (-1) /* the connection is unusable: close it */

typedef struct {
    ShotGeom g[3];
    uint8_t torn[3];
    unsigned n;
    uint64_t total;   /* sum of bytes */
    uint64_t largest; /* biggest single screen */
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

ShotMode shot_choose(uint64_t free_bytes, uint64_t floor_bytes, int menu_open, uint64_t total, uint64_t largest,
                     ShotMode best)
{
    if (menu_open) {
        return SHOT_STRIP; /* no new arena while the menu is open (PLAN 2.4) */
    }
    if (best <= SHOT_WHOLE && fits(free_bytes, floor_bytes, total)) {
        return SHOT_WHOLE;
    }
    if (best <= SHOT_SPLIT && fits(free_bytes, floor_bytes, largest)) {
        return SHOT_SPLIT;
    }
    return SHOT_STRIP;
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

/* Copy, then read the register set again; a changed set means copy again, up to SHOT_TRIES copies in all (PLAN 5.1).
 * *torn = 1 when the last copy still crossed a change. A change of size or format is torn at once: the declared size
 * cannot be met by a later copy. */
static int snapshot(ShotGeom *g, uint8_t *dst, uint8_t *torn)
{
    unsigned attempt;
    *torn = 0;
    for (attempt = 0; attempt < SHOT_TRIES; attempt++) {
        PlatFbRegs after;
        ShotGeom ng;
        int rc;
        g->hdr.tick = plat_ticks();
        rc = copy_screen(g, dst);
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
    while (off < n) {
        size_t c = (n - off < SESSION_DATA_CHUNK) ? (n - off) : SESSION_DATA_CHUNK;
        if (x->hashing) {
            (void)sha256_update(&x->sha, p + off, c);
        }
        if (session_send(x->s, PT_DATA, 0, p + off, c) != 0) {
            return RC_BROKEN;
        }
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
    return (session_send(x->s, PT_END, flags, p, len) != 0) ? RC_BROKEN : 0;
}

static int run_whole(Sender *x, ShotJob *j, uint8_t *arena)
{
    uint32_t off = 0;
    unsigned i;
    int rc;
    for (i = 0; i < j->n; i++) {
        rc = snapshot(&j->g[i], arena + off, &j->torn[i]);
        if (rc != 0) {
            return rc;
        }
        off += j->g[i].hdr.bytes;
    }
    rc = send_ok_headers(x, j, 0);
    return (rc != 0) ? rc : send_data(x, arena, off);
}

static int run_split(Sender *x, ShotJob *j, uint8_t *arena)
{
    unsigned i;
    for (i = 0; i < j->n; i++) {
        int rc = snapshot(&j->g[i], arena, &j->torn[i]);
        if (rc != 0) {
            return rc;
        }
        if (i == 0u) {
            rc = send_ok_headers(x, j, (j->n >= 2u) ? SHOT_F_SPLIT : 0u);
        } else if (j->torn[i]) {
            x->late_torn = 1;
        }
        if (rc == 0) {
            rc = send_data(x, arena, j->g[i].hdr.bytes);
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
    return (j->n == 0u) ? MCP_E_BAD_FB : 0;
}

static int run_shot(Sender *x, ShotJob *j, CmdCtx *c)
{
    ShotMode mode;
    uint64_t freeb = 0;
    uint8_t *arena = NULL;
    int rc;
    unsigned tries;
    if (plat_region_free(PLAT_REGION_SYSTEM, &freeb) != PLAT_OK) {
        freeb = 0;
    }
    mode = shot_choose(freeb, c->sys_floor, plat_menu_is_open(), j->total, j->largest, SHOT_WHOLE);
    for (tries = 0; tries < 3u && mode != SHOT_STRIP; tries++) {
        arena = (uint8_t *)plat_arena_take((mode == SHOT_WHOLE) ? (size_t)j->total : (size_t)j->largest);
        if (arena != NULL) {
            break;
        }
        mode = shot_choose(freeb, c->sys_floor, 0, j->total, j->largest, (ShotMode)(mode + 1)); /* refused: smaller */
    }
    if (arena == NULL) {
        mode = SHOT_STRIP;
    }
    if (mode == SHOT_WHOLE) {
        rc = run_whole(x, j, arena);
    } else if (mode == SHOT_SPLIT) {
        rc = run_split(x, j, arena);
    } else {
        rc = run_strip(x, j, c->strip);
    }
    if (arena != NULL) {
        plat_arena_give(arena);
    }
    return (rc != 0) ? rc : send_end(x);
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
    rc = run_shot(&x, &job, s->cmd);
    if (rc == 0) {
        return 0;
    }
    if (rc > 0 && !x.sent_ok) {
        return (session_err(s, (unsigned)rc, 0) != 0) ? 1 : 0; /* nothing was sent yet: a clean refusal */
    }
    return 1; /* the reply was already under way: only closing tells the Mac */
}
