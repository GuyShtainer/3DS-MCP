/* SPDX-License-Identifier: GPL-3.0-or-later
 * The live screen in the core: see cmd_stream.h for the wire layout, the thread rules and the ladder.
 * Locking: StreamCtx fields marked "under plat_lock" are read and written only inside plat_lock/plat_unlock, and the lock is
 * never held across a plat_* call except plat_now_ms (plat.h, B1).
 */
#include "cmd_stream.h"

#include <string.h>

#include "cmd.h"
#include "crc32.h"
#include "pixfmt.h"

/* The one place the starting values live (PLAN 12.1: replaced by the H3 numbers). */
const StreamTune STREAM_TUNE_DEFAULT = {
    15u,   /* fps_default */
    2u,    /* fps_floor */
    3u,    /* down_after */
    100u,  /* over_pct */
    60u,   /* calm_pct */
    2u,    /* queue_hi */
    1000u, /* down_hold_ms */
    8000u, /* up_hold_ms */
    500u,  /* same_ms (PLAN 5.4) */
    2000u, /* stale_ms (PLAN 5.6) */
    100u   /* send_wait_ms */
};

/* ---- the ladder (pure) ------------------------------------------------------------------------------------------- */

StreamEff stream_effective(const StreamReq *req, unsigned rung, const StreamTune *t)
{
    StreamEff e;
    memset(&e, 0, sizeof e);
    if (req == NULL || t == NULL) {
        return e;
    }
    if (rung >= STREAM_RUNGS) {
        rung = STREAM_RUNGS - 1u;
    }
    e.screens = req->screens;
    e.quality = req->quality;
    e.half = (req->scale == 2u) ? 1u : 0u;
    e.fps = (req->fps == 0u) ? 1u : req->fps;
    e.drop = (rung >= RUNG_DROP) ? 1u : 0u;
    if (rung >= RUNG_FPS && e.fps > t->fps_floor) {
        uint8_t half = (uint8_t)(e.fps / 2u);
        e.fps = (half < t->fps_floor) ? t->fps_floor : half;
    }
    if (rung >= RUNG_QUAL && e.quality > 0u) {
        e.quality--;
    }
    if (rung >= RUNG_LOW) {
        e.quality = 0u;
    }
    if (rung >= RUNG_HALF) {
        e.half = 1u;
    }
    if (rung >= RUNG_TOP && (e.screens & 1u) != 0u) {
        e.screens = (uint8_t)(e.screens & ~2u);
    }
    return e;
}

int stream_rung_noop(const StreamReq *req, unsigned rung, const StreamTune *t)
{
    if (req == NULL || t == NULL) {
        return 1;
    }
    switch (rung) {
    case RUNG_FPS:
        return stream_effective(req, RUNG_FPS, t).fps == stream_effective(req, RUNG_DROP, t).fps;
    case RUNG_QUAL:
        return req->quality == 0u;
    case RUNG_LOW:
        return req->quality <= 1u; /* the rung below already reached low */
    case RUNG_HALF:
        return req->scale == 2u;
    case RUNG_TOP:
        return (req->screens & 2u) == 0u || (req->screens & 1u) == 0u; /* no bottom, or no top to keep */
    default:
        return 0;
    }
}

unsigned stream_rung_down(const StreamReq *req, unsigned rung, const StreamTune *t)
{
    unsigned r = rung + 1u;
    while (r < STREAM_RUNGS && stream_rung_noop(req, r, t)) {
        r++;
    }
    return (r < STREAM_RUNGS) ? r : rung;
}

unsigned stream_rung_up(const StreamReq *req, unsigned rung, const StreamTune *t)
{
    unsigned r;
    if (rung == 0u) {
        return 0u;
    }
    r = rung - 1u;
    while (r > 0u && stream_rung_noop(req, r, t)) {
        r--;
    }
    return r;
}

LadderState ladder_start(uint32_t now_ms)
{
    LadderState s;
    memset(&s, 0, sizeof s);
    s.changed_ms = now_ms;
    s.calm_since_ms = now_ms;
    return s;
}

LadderState ladder_step(const StreamTune *t, const StreamReq *req, LadderState cur, const LadderIn *in, LadderAct *act)
{
    StreamEff e;
    uint64_t budget;
    uint64_t worst;
    int over;
    int calm;
    LadderAct a = LADDER_HOLD;
    if (t == NULL || req == NULL || in == NULL) {
        if (act != NULL) {
            *act = LADDER_HOLD;
        }
        return cur;
    }
    if (in->quiet) {
        if (act != NULL) {
            *act = LADDER_STOP;
        }
        return cur;
    }
    e = stream_effective(req, cur.rung, t);
    budget = 1000u / ((e.fps == 0u) ? 1u : e.fps);
    worst = (in->enc_ms > in->send_ms) ? in->enc_ms : in->send_ms;
    over = (worst * 100u > budget * t->over_pct) || in->queue >= t->queue_hi;
    calm = !over && in->queue == 0u && worst * 100u <= budget * t->calm_pct;
    if (over) {
        cur.calm_on = 0u;
        if (cur.over < 255u) {
            cur.over++;
        }
        if (cur.over >= t->down_after && (uint32_t)(in->now_ms - cur.changed_ms) >= t->down_hold_ms) {
            unsigned nr = stream_rung_down(req, cur.rung, t);
            if (nr != cur.rung) {
                cur.rung = (uint8_t)nr;
                cur.changed_ms = in->now_ms;
                cur.over = 0u;
                a = LADDER_DOWN;
            }
        }
    } else if (calm) {
        cur.over = 0u;
        if (!cur.calm_on) {
            cur.calm_on = 1u;
            cur.calm_since_ms = in->now_ms;
        }
        if (cur.rung > 0u && (uint32_t)(in->now_ms - cur.calm_since_ms) >= t->up_hold_ms &&
            (uint32_t)(in->now_ms - cur.changed_ms) >= t->up_hold_ms) {
            cur.rung = (uint8_t)stream_rung_up(req, cur.rung, t);
            cur.changed_ms = in->now_ms;
            cur.calm_since_ms = in->now_ms;
            a = LADDER_UP;
        }
    } else {
        cur.over = 0u;
        cur.calm_on = 0u;
    }
    if (act != NULL) {
        *act = a;
    }
    return cur;
}

/* The two calls through the arena hooks, kept out of line so the stack check (tools/stack_sum.py) can name them: they are
 * the only indirect calls the network thread's path makes. */
#if defined(__GNUC__)
#define STREAM_NOINLINE __attribute__((noinline))
#else
#define STREAM_NOINLINE
#endif
STREAM_NOINLINE uint8_t *stream_hook_take(StreamCtx *st)
{
    return st->take(STREAM_OUT_BYTES);
}

STREAM_NOINLINE void stream_hook_give(StreamCtx *st, uint8_t *p)
{
    st->give(p);
}

/* ---- setup and the commands --------------------------------------------------------------------------------------- */

void stream_init(StreamCtx *st, uint8_t *(*take)(size_t), void (*give)(uint8_t *), const StreamTune *tune)
{
    if (st == NULL) {
        return;
    }
    memset(st, 0, sizeof *st);
    st->enabled = (take != NULL && give != NULL);
    st->take = take;
    st->give = give;
    st->tune = (tune != NULL) ? *tune : STREAM_TUNE_DEFAULT;
}

static int reply_err(Session *s, unsigned code, uint32_t detail)
{
    return (session_err(s, code, detail) != 0) ? 1 : 0;
}

void stream_stop(struct CmdCtx *c)
{
    StreamCtx *st;
    uint8_t *p = NULL;
    if (c == NULL || c->stream == NULL) {
        return;
    }
    st = c->stream;
    plat_lock();
    if (st->running || st->out != NULL) {
        st->running = 0u;
        st->sess = NULL;
        if (st->state == STREAM_ENCODING) {
            st->abort = 1u; /* mcp_enc gives the buffer back when it notices */
        } else {
            p = st->out;
            st->out = NULL;
            st->state = STREAM_IDLE;
        }
    }
    plat_unlock();
    if (p != NULL) {
        stream_hook_give(st, p);
    }
}

void stream_session_gone(struct CmdCtx *c, const Session *s)
{
    int mine;
    if (c == NULL || c->stream == NULL || s == NULL) {
        return;
    }
    plat_lock();
    mine = (c->stream->sess == s);
    plat_unlock();
    if (mine) {
        stream_stop(c);
    }
}

int stream_running(const struct CmdCtx *c)
{
    int r;
    if (c == NULL || c->stream == NULL) {
        return 0;
    }
    plat_lock();
    r = c->stream->running;
    plat_unlock();
    return r;
}

static int parse_req(const uint8_t *p, StreamReq *r, const StreamTune *t)
{
    if ((p[0] & 3u) == 0u || p[0] > 7u || p[1] > MJ_Q_BEST || (p[2] != 1u && p[2] != 2u)) {
        return -1;
    }
    r->screens = p[0];
    r->quality = p[1];
    r->scale = p[2];
    r->fps = (p[3] == 0u) ? t->fps_default : ((p[3] > STREAM_FPS_MAX) ? (uint8_t)STREAM_FPS_MAX : p[3]);
    return 0;
}

static int do_start(Session *s, StreamCtx *st, const StreamReq *req)
{
    CmdCtx *c = s->cmd;
    uint64_t freeb = 0;
    uint8_t *buf;
    int busy;
    int quiet;
    uint32_t now;
    plat_lock();
    busy = st->running || st->state != STREAM_IDLE || st->abort || st->out != NULL;
    quiet = c->link.quiet_on;
    plat_unlock();
    if (busy) {
        return reply_err(s, MCP_E_BUSY, STREAM_BUSY_RUNNING);
    }
    if (quiet) {
        return reply_err(s, MCP_E_BUSY, STREAM_BUSY_QUIET);
    }
    if (plat_region_free(PLAT_REGION_SYSTEM, &freeb) != PLAT_OK || freeb < STREAM_OUT_BYTES ||
        freeb - STREAM_OUT_BYTES < c->sys_floor) {
        return reply_err(s, MCP_E_LOW_MEMORY, 0u);
    }
    buf = stream_hook_take(st);
    if (buf == NULL) {
        return reply_err(s, MCP_E_LOW_MEMORY, 0u);
    }
    now = plat_now_ms();
    plat_lock();
    st->out = buf;
    st->req = *req;
    st->lad = ladder_start(now);
    st->sess = s;
    st->state = STREAM_IDLE;
    st->abort = 0u;
    st->payload_len = 0u;
    st->last_start_ms = now - 1000u;
    st->last_emit_ms = now;
    st->refusing = 0u;
    st->drops = 0u;
    st->have_real = 0;
    st->last_valid = 0;
    st->running = 1u;
    plat_unlock();
    return (session_ok(s, NULL, 0u) != 0) ? 1 : 0;
}

int cmd_stream(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    StreamCtx *st;
    StreamReq req;
    if (s == NULL || h == NULL || s->cmd == NULL || (payload == NULL && h->len > 0u)) {
        return 1;
    }
    st = s->cmd->stream;
    if (st == NULL || !st->enabled || s->role != MCP_ROLE_STREAM) {
        return reply_err(s, MCP_E_UNSUPPORTED, h->type);
    }
    if (h->type == CMD_T_STREAM_STOP) {
        if (h->len != 0u) {
            (void)session_err(s, MCP_E_BAD_FRAME, h->type);
            return 1;
        }
        stream_stop(s->cmd);
        return (session_ok(s, NULL, 0u) != 0) ? 1 : 0;
    }
    if (h->len != STREAM_REQ_LEN || parse_req(payload, &req, &st->tune) != 0) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    if (h->type == CMD_T_STREAM_START) {
        return do_start(s, st, &req);
    }
    plat_lock();
    if (!st->running || st->sess != s) {
        plat_unlock();
        return reply_err(s, MCP_E_BUSY, STREAM_BUSY_IDLE);
    }
    st->req = req;
    st->lad = ladder_start(plat_now_ms());
    plat_unlock();
    return (session_ok(s, NULL, 0u) != 0) ? 1 : 0;
}

/* ---- capture and encode (mcp_enc) ----------------------------------------------------------------------------------- */

static int regs_same(const PlatFbRegs *a, const PlatFbRegs *b)
{
    return a->sel == b->sel && a->addr1 == b->addr1 && a->addr2 == b->addr2 && a->fmt == b->fmt && a->stride == b->stride;
}

/* The geometry of the screens asked for, from the registers (the same rules as SHOT: the right eye only with 3D on and an
 * address of its own). 0 or an MCP_E_ code. */
static int build_geoms(unsigned scr, ShotGeom g[3], unsigned *n)
{
    ShotGeom left;
    unsigned id;
    memset(&left, 0, sizeof left);
    *n = 0u;
    if ((scr & 5u) != 0u) {
        PlatFbRegs r;
        if (plat_scr_regs(0, &r) != PLAT_OK) {
            return MCP_E_IO;
        }
        if (shot_geom(0, &r, &left) != 0) {
            return MCP_E_BAD_FB;
        }
    }
    for (id = 0; id < 3u; id++) {
        ShotGeom one;
        PlatFbRegs r;
        int rc;
        if ((id == 0u && (scr & 1u) == 0u) || (id == 1u && (scr & 2u) == 0u) || (id == 2u && (scr & 4u) == 0u)) {
            continue;
        }
        if (id == 0u) {
            one = left;
        } else {
            if (plat_scr_regs(id, &r) != PLAT_OK) {
                return MCP_E_IO;
            }
            rc = shot_geom(id, &r, &one);
            if (rc != 0) {
                return rc;
            }
        }
        if (id == 2u && ((left.hdr.flags & SHOT_F_3D) == 0u || one.addr == left.addr)) {
            continue;
        }
        g[(*n)++] = one;
    }
    return (*n == 0u) ? MCP_E_BAD_FB : 0;
}

static int rd_strip(const ShotGeom *g, uint32_t off, uint32_t n, uint8_t *dst)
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

static unsigned lines_per_strip(const ShotGeom *g)
{
    unsigned lps = SHOT_STRIP_BYTES / g->hdr.stride;
    return (lps == 0u) ? 1u : lps;
}

static int is_aborted(StreamCtx *st)
{
    int a;
    plat_lock();
    a = st->abort || !st->running;
    plat_unlock();
    return a;
}

/* internal results of do_encode; MCP_E_ codes (1..29) are the errors */
#define ENC_REAL 0
#define ENC_SAME 100
#define ENC_NOTHING 101 /* no frame to send: aborted, or unchanged inside same_ms */

/* The CRC of one screen, read strip by strip. 0 or an MCP_E_ code. */
static int crc_screen(StreamCtx *st, const ShotGeom *g, uint32_t *crc)
{
    unsigned lps = lines_per_strip(g);
    uint32_t sb = lps * g->hdr.stride;
    uint32_t off;
    uint32_t c = CRC32_START;
    for (off = 0; off < g->hdr.bytes; off += sb) {
        uint32_t n = (g->hdr.bytes - off < sb) ? (g->hdr.bytes - off) : sb;
        int rc = rd_strip(g, off, n, st->strip);
        if (rc != 0) {
            return rc;
        }
        c = crc32_update(c, st->strip, n);
    }
    *crc = c;
    return 0;
}

/* One screen into the frame buffer after `used` payload bytes. Returns 0, or an MCP_E_ code, or -ENC_NOTHING when aborted. */
static int encode_screen(StreamCtx *st, const ShotGeom *g, const StreamEff *e, uint8_t *dst, uint32_t avail,
                         uint32_t *len, uint8_t *torn)
{
    McpJpegBuf b;
    McpJpegCfg cfg;
    McpJpeg *j = NULL;
    unsigned lps = lines_per_strip(g);
    unsigned line0;
    PlatFbRegs after;
    int rc;
    b.p = dst;
    b.cap = avail;
    b.len = 0u;
    memset(&cfg, 0, sizeof cfg);
    cfg.width = (uint16_t)g->hdr.pixels;
    cfg.height = g->hdr.lines;
    cfg.fmt = g->hdr.format;
    cfg.quality = e->quality;
    cfg.sub420 = (e->quality == MJ_Q_BEST) ? 0u : 1u; /* best keeps full chroma */
    cfg.half = e->half;
    cfg.sink = mj_sink_buf;
    cfg.sink_ctx = &b;
    cfg.work = st->work;
    cfg.work_cap = sizeof st->work;
    rc = mj_begin(&j, &st->store, &cfg);
    if (rc != 0) {
        return (rc == MJ_E_SINK) ? MCP_E_TOO_BIG : MCP_E_IO;
    }
    for (line0 = 0; line0 < g->hdr.lines; line0 += lps) {
        unsigned nl = (g->hdr.lines - line0 < lps) ? (g->hdr.lines - line0) : lps;
        if (is_aborted(st)) {
            return ENC_NOTHING;
        }
        rc = rd_strip(g, line0 * g->hdr.stride, nl * g->hdr.stride, st->strip);
        if (rc != 0) {
            return rc;
        }
        rc = mj_feed(j, st->strip, g->hdr.stride, nl);
        if (rc != 0) {
            return (rc == MJ_E_SINK) ? MCP_E_TOO_BIG : MCP_E_IO;
        }
    }
    rc = mj_end(j, len);
    if (rc != 0) {
        return (rc == MJ_E_SINK) ? MCP_E_TOO_BIG : MCP_E_IO;
    }
    *torn = (plat_scr_regs(g->hdr.screen, &after) != PLAT_OK || !regs_same(&g->regs, &after)) ? 1u : 0u;
    return 0;
}

typedef struct {
    StreamReq req;
    unsigned rung;
    uint8_t *out;
    int last_valid;
    uint32_t last_key;
    uint32_t last_crc[3];
    uint32_t last_emit_ms;
} EncSnap;

static int do_encode(StreamCtx *st, const EncSnap *sn, uint32_t t0)
{
    StreamEff e = stream_effective(&sn->req, sn->rung, &st->tune);
    ShotGeom g[3];
    unsigned n;
    unsigned i;
    uint32_t crc[3] = { 0u, 0u, 0u };
    uint32_t key = 0u;
    int changed;
    int rc = build_geoms(e.screens, g, &n);
    uint32_t used;
    if (rc != 0) {
        return rc;
    }
    changed = !sn->last_valid;
    for (i = 0; i < n; i++) {
        PlatFbRegs after;
        key |= 1u << g[i].hdr.screen;
        rc = crc_screen(st, &g[i], &crc[i]);
        if (rc != 0) {
            return rc;
        }
        if (plat_scr_regs(g[i].hdr.screen, &after) != PLAT_OK || !regs_same(&g[i].regs, &after)) {
            changed = 1; /* the registers moved during the pass: do not trust the CRC */
        }
        if (crc[i] != sn->last_crc[i]) {
            changed = 1;
        }
        if (is_aborted(st)) {
            return ENC_NOTHING;
        }
    }
    key |= (uint32_t)e.quality << 4;
    key |= (uint32_t)e.half << 6;
    if (key != sn->last_key) {
        changed = 1;
    }
    if (!changed) {
        if ((uint32_t)(t0 - sn->last_emit_ms) >= st->tune.same_ms) {
            st->same_tick = plat_ticks();
            return ENC_SAME;
        }
        return ENC_NOTHING;
    }
    used = n * SHOT_HDR_LEN;
    for (i = 0; i < n; i++) {
        uint32_t len = 0;
        uint8_t torn = 0;
        ShotHdr hd;
        uint64_t tick = plat_ticks();
        rc = encode_screen(st, &g[i], &e, sn->out + PROTO_HEADER_LEN + used, STREAM_PAYLOAD_MAX - used, &len, &torn);
        if (rc != 0) {
            return rc;
        }
        memset(&hd, 0, sizeof hd);
        hd.screen = g[i].hdr.screen;
        hd.format = (uint8_t)STREAM_JPEG_FMT;
        hd.pixels = e.half ? (uint16_t)((g[i].hdr.pixels + 1u) / 2u) : g[i].hdr.pixels;
        hd.lines = e.half ? (uint16_t)((g[i].hdr.lines + 1u) / 2u) : g[i].hdr.lines;
        hd.stride = 0u;
        hd.flags = (uint8_t)(STREAM_HF_STRIP | (e.half ? STREAM_HF_HALF : 0u) | (torn ? STREAM_HF_TORN : 0u) |
                             (g[i].hdr.flags & SHOT_F_3D));
        hd.bytes = len;
        hd.tick = tick;
        (void)shot_hdr_encode(sn->out + PROTO_HEADER_LEN + i * SHOT_HDR_LEN, &hd);
        used += len;
    }
    st->payload_len = used;
    for (i = 0; i < 3u; i++) {
        st->cand_crc[i] = crc[i];
    }
    st->cand_key = key;
    return ENC_REAL;
}

int stream_want_frame(struct CmdCtx *c, uint32_t now_ms)
{
    StreamCtx *st;
    StreamEff e;
    int go = 0;
    int quiet;
    if (c == NULL || c->stream == NULL) {
        return 0;
    }
    st = c->stream;
    plat_lock();
    quiet = st->running && c->link.quiet_on;
    if (st->running && !quiet) {
        e = stream_effective(&st->req, st->lad.rung, &st->tune);
        if ((uint32_t)(now_ms - st->last_start_ms) >= 1000u / ((e.fps == 0u) ? 1u : e.fps)) {
            if (st->state == STREAM_IDLE) {
                go = 1;
            } else if (st->state == STREAM_READY && e.drop) {
                st->n_dropped++; /* newest wins: the waiting frame is replaced */
                st->drops++;
                go = 1;
            }
        }
        if (go) {
            st->state = STREAM_ENCODING;
            st->last_start_ms = now_ms;
        }
    }
    plat_unlock();
    if (quiet) {
        stream_stop(c);
    }
    return go;
}

int stream_encode(struct CmdCtx *c)
{
    StreamCtx *st;
    EncSnap sn;
    uint32_t t0;
    uint32_t dt;
    uint8_t *giveback = NULL;
    int rc;
    if (c == NULL || c->stream == NULL) {
        return MCP_E_UNSUPPORTED;
    }
    st = c->stream;
    t0 = plat_now_ms();
    plat_lock();
    if (st->state != STREAM_ENCODING || !st->running || st->abort) {
        if (st->state == STREAM_ENCODING && st->abort) {
            giveback = st->out;
            st->out = NULL;
            st->abort = 0u;
            st->state = STREAM_IDLE;
        }
        plat_unlock();
        if (giveback != NULL) {
            stream_hook_give(st, giveback);
        }
        return 0;
    }
    sn.req = st->req;
    sn.rung = st->lad.rung;
    sn.out = st->out;
    sn.last_valid = st->last_valid;
    sn.last_key = st->last_key;
    memcpy(sn.last_crc, st->last_crc, sizeof sn.last_crc);
    sn.last_emit_ms = st->last_emit_ms;
    plat_unlock();

    rc = do_encode(st, &sn, t0);
    dt = (uint32_t)(plat_now_ms() - t0) + st->inject_enc_ms;

    plat_lock();
    if (st->abort || !st->running) {
        giveback = st->out;
        st->out = NULL;
        st->abort = 0u;
        st->state = STREAM_IDLE;
    } else if (rc == ENC_REAL || rc == ENC_SAME) {
        st->state = STREAM_READY;
        st->kind = (rc == ENC_SAME) ? STREAM_KIND_SAME : STREAM_KIND_REAL;
        st->frame_rung = (uint8_t)sn.rung;
        st->ready_ms = plat_now_ms();
        st->enc_ms = dt;
    } else if (rc == ENC_NOTHING) {
        st->state = STREAM_IDLE;
        st->n_skipped++;
    } else {
        st->state = STREAM_IDLE;
        st->n_dropped++;
        st->n_errors++;
        st->drops++;
    }
    plat_unlock();
    if (giveback != NULL) {
        stream_hook_give(st, giveback);
        return 0;
    }
    return (rc == ENC_REAL || rc == ENC_SAME || rc == ENC_NOTHING) ? 0 : -rc;
}

/* ---- sending (mcp_net) ---------------------------------------------------------------------------------------------- */

/* One ladder step after a frame outcome. Caller holds the lock. A STOP (quiet) is acted on by the next want_frame / pump. */
static void ladder_note(StreamCtx *st, struct CmdCtx *c, uint32_t now)
{
    LadderIn in;
    LadderAct act;
    in.now_ms = now;
    in.enc_ms = st->enc_ms;
    in.send_ms = st->send_ms;
    in.queue = st->drops;
    in.quiet = c->link.quiet_on;
    st->lad = ladder_step(&st->tune, &st->req, st->lad, &in, &act);
    if (act == LADDER_DOWN || act == LADDER_UP) {
        st->drops = 0u; /* the queue count is per step; a good send also clears it (below) */
    }
}

static void drop_ready(StreamCtx *st, struct CmdCtx *c, uint32_t now)
{
    plat_lock();
    st->state = STREAM_IDLE;
    st->n_dropped++;
    st->drops++;
    ladder_note(st, c, now);
    plat_unlock();
}

int stream_pump(struct CmdCtx *c, Session *s)
{
    StreamCtx *st;
    uint32_t now;
    uint32_t t0;
    uint32_t len;
    uint32_t total;
    uint32_t seq;
    uint16_t flags;
    uint8_t kind;
    uint8_t *out;
    ProtoHeader h;
    size_t off = 0;
    int closing = 0;
    int refused = 0;
    int quiet;
    if (c == NULL || c->stream == NULL || s == NULL) {
        return 0;
    }
    st = c->stream;
    now = plat_now_ms();
    plat_lock();
    if (!st->running || st->sess != s) {
        plat_unlock();
        return 0;
    }
    quiet = c->link.quiet_on;
    if (quiet || st->state != STREAM_READY) {
        plat_unlock();
        if (quiet) {
            stream_stop(c);
        }
        return 0;
    }
    st->state = STREAM_SENDING;
    kind = st->kind;
    len = st->payload_len;
    out = st->out;
    flags = (uint16_t)((uint16_t)st->frame_rung << STREAM_RUNG_SHIFT);
    plat_unlock();

    if ((uint32_t)(now - st->ready_ms) > st->tune.stale_ms || (kind == STREAM_KIND_SAME && !st->have_real)) {
        drop_ready(st, c, now); /* PLAN 5.6: nothing older than 2 s goes out as if it were current */
        return 0;
    }
    if (s->tx.next > 0xFFFFFFFFu) {
        drop_ready(st, c, now);
        return 1;
    }
    seq = (uint32_t)s->tx.next;
    if (kind == STREAM_KIND_SAME) {
        wr_u32(out + PROTO_HEADER_LEN, st->last_real_seq);
        wr_u64(out + PROTO_HEADER_LEN + 4, st->same_tick);
        len = STREAM_SAME_LEN;
        flags |= STREAM_F_SAME;
    }
    h.type = PT_FRAME;
    h.seq = seq;
    h.len = len;
    h.flags = flags;
    if (proto_header_encode(out, &h) != PROTO_OK ||
        proto_tag(s->key, PROTO_DIR_CONSOLE, out, out + PROTO_HEADER_LEN, len, out + PROTO_HEADER_LEN + len) != PROTO_OK) {
        drop_ready(st, c, now);
        return 1;
    }
    total = PROTO_HEADER_LEN + len + PROTO_TAG_LEN;
    t0 = plat_now_ms();
    for (;;) {
        size_t n = 0;
        int rc = plat_net_send(s->conn, out + off, total - off, &n);
        if (rc != PLAT_OK || n > total - off) {
            closing = 1;
            break;
        }
        off += n;
        if (off == total) {
            break;
        }
        if (off == 0u) {
            refused = 1; /* the peer is not reading: drop the frame, the stream goes on */
            break;
        }
        if ((uint32_t)(plat_now_ms() - t0) > st->tune.send_wait_ms) {
            closing = 1; /* a half frame cannot be dropped */
            break;
        }
        plat_sleep_ms(1u);
    }
    now = plat_now_ms();
    plat_lock();
    st->state = STREAM_IDLE;
    if (closing) {
        st->n_dropped++;
    } else if (refused) {
        st->n_dropped++;
        st->drops++;
        if (!st->refusing) {
            st->refusing = 1u;
            st->refused_since_ms = now;
        } else if ((uint32_t)(now - st->refused_since_ms) >= MCP_SEND_STALL_MS) {
            closing = 1; /* the peer stopped reading (PROTOCOL.md section 1) */
        }
        ladder_note(st, c, now);
    } else {
        s->tx.next++;
        st->refusing = 0u;
        st->last_emit_ms = now;
        st->send_ms = (uint32_t)(now - t0);
        if (kind == STREAM_KIND_REAL) {
            unsigned i;
            for (i = 0; i < 3u; i++) {
                st->last_crc[i] = st->cand_crc[i];
            }
            st->last_key = st->cand_key;
            st->last_valid = 1;
            st->have_real = 1;
            st->last_real_seq = seq;
            st->n_real++;
            st->drops = 0u;
            ladder_note(st, c, now);
        } else {
            st->n_same++;
        }
    }
    plat_unlock();
    return closing ? 1 : 0;
}

int stream_step(struct CmdCtx *c)
{
    Session *s;
    if (c == NULL || c->stream == NULL) {
        return 0;
    }
    if (stream_want_frame(c, plat_now_ms())) {
        (void)stream_encode(c);
    }
    plat_lock();
    s = c->stream->sess;
    plat_unlock();
    return (s != NULL) ? stream_pump(c, s) : 0;
}
