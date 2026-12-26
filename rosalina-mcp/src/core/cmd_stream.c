/* SPDX-License-Identifier: GPL-3.0-or-later
 * The live screen in the core: see cmd_stream.h for the wire layout, the thread rules and the ladder.
 * Locking: StreamCtx fields marked "under plat_lock" are read and written only inside plat_lock/plat_unlock, and the lock is
 * never held across a plat_* call except plat_now_ms (plat.h, B1).
 */
#include "cmd_stream.h"

#include <string.h>

#include "cmd.h"
#include "crc32.h"
#include "shot_timing.h"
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
    2000u, /* send_stall_ms (H3) */
    2000u, /* err_stop_ms (H3) */
    3000u  /* noframe_ms (F1) */
};

/* F1: a time compare between threads. mcp_net (core 1) and mcp_enc (core 3) read the clock on different cores, so one
 * thread's stamp can be a few ms ahead of the other's "now": the unsigned difference then wrapped to about 4e9 and every
 * frame looked stale (S-FIT row C, zero frames). The age is signed and a negative age is 0. */
static uint32_t age_ms(uint32_t now, uint32_t then)
{
    int32_t d = (int32_t)(now - then);
    return (d < 0) ? 0u : (uint32_t)d;
}

/* M3: the no-frame count starts at the later of the last accepted frame and the base moved forward by each pump gap (mcp_net's clock only). */
#define NOFRAME_GAP_MS 500u
static uint32_t noframe_base(const StreamCtx *st)
{
    return ((int32_t)(st->noframe_from_ms - st->last_emit_ms) >= 0) ? st->noframe_from_ms : st->last_emit_ms;
}

/* Same, and the skew seen is kept (under the lock) for the host tests and the stopped record's reader. */
static uint32_t age_ms_note(StreamCtx *st, uint32_t now, uint32_t then)
{
    int32_t d = (int32_t)(now - then);
    if (d < 0 && (uint32_t)(-(int64_t)d) > st->skew_ms) {
        st->skew_ms = (uint32_t)(-(int64_t)d);
    }
    return age_ms(now, then);
}

static uint32_t sat8(uint32_t n)
{
    return (n > 255u) ? 255u : n;
}

/* ---- the ladder (pure) ------------------------------------------------------------------------------------------- */

/* 1 when the Mac pinned rung n (never taken). */
static int pinned(const StreamReq *req, unsigned rung)
{
    return rung >= 1u && rung < STREAM_RUNGS && (req->pin & (1u << rung)) != 0u;
}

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
    e.drop = 1u; /* set at every rung (the reported state) */
    if (rung >= RUNG_FPS && !pinned(req, RUNG_FPS) && e.fps > t->fps_floor) {
        uint8_t half = (uint8_t)(e.fps / 2u);
        e.fps = (half < t->fps_floor) ? t->fps_floor : half;
    }
    if (rung >= RUNG_QUAL && !pinned(req, RUNG_QUAL) && e.quality > 0u) {
        e.quality--;
    }
    if (rung >= RUNG_LOW && !pinned(req, RUNG_LOW)) {
        e.quality = 0u;
    }
    if (rung >= RUNG_HALF && !pinned(req, RUNG_HALF)) {
        e.half = 1u;
    }
    if (rung >= RUNG_TOP && !pinned(req, RUNG_TOP) && (e.screens & 1u) != 0u) {
        e.screens = (uint8_t)(e.screens & ~2u);
    }
    return e;
}

int stream_rung_noop(const StreamReq *req, unsigned rung, const StreamTune *t)
{
    if (req == NULL || t == NULL) {
        return 1;
    }
    if (pinned(req, rung)) {
        return 1;
    }
    switch (rung) {
    case RUNG_FPS:
        return stream_effective(req, RUNG_FPS, t).fps == stream_effective(req, RUNG_DROP, t).fps;
    case RUNG_QUAL:
        return req->quality == 0u;
    case RUNG_LOW:
        /* from med or lower the rung below (when taken) already reached low */
        return req->quality == 0u || (req->quality == 1u && !pinned(req, RUNG_QUAL));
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

LadderState ladder_force_down(const StreamTune *t, const StreamReq *req, LadderState cur, uint32_t now_ms, int *at_bottom)
{
    unsigned nr;
    int bottom = 1;
    if (t != NULL && req != NULL) {
        nr = stream_rung_down(req, cur.rung, t);
        if (nr != cur.rung) {
            cur.rung = (uint8_t)nr;
            cur.changed_ms = now_ms;
            cur.over = 0u;
            cur.calm_on = 0u;
            bottom = 0;
        }
    }
    if (at_bottom != NULL) {
        *at_bottom = bottom;
    }
    return cur;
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
 * the only indirect calls of the stream path besides the JPEG sink (the hooks run on mcp_net and on mcp_enc). */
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
    st->payload_cap = STREAM_PAYLOAD_MAX;
}

static int reply_err(Session *s, unsigned code, uint32_t detail)
{
    return (session_err(s, code, detail) != 0) ? 1 : 0;
}

/* Stop under the lock. keep_tx: a frame half on a live wire is finished first (the connection goes on); otherwise a
 * frame in flight is abandoned. Returns the buffer to give back after the unlock, or NULL when a thread that is using it
 * will give it back (abort set). */
static uint8_t *stop_locked(StreamCtx *st, int keep_tx)
{
    uint8_t *p = NULL;
    if (!st->running && st->out == NULL) {
        return NULL;
    }
    st->running = 0u;
    st->sess = NULL;
    /* a SENDING frame with no byte on the wire and nobody sending it (a refused first byte kept for a retry) is freed like IDLE */
    if (st->state == STREAM_ENCODING || st->tx_busy || (st->state == STREAM_SENDING && keep_tx && st->tx_off != 0u)) {
        st->abort = 1u;
    } else {
        p = st->out;
        st->out = NULL;
        st->state = STREAM_IDLE;
        st->tx_sess = NULL;
        st->abort = 0u;
    }
    return p;
}

void stream_stop(struct CmdCtx *c)
{
    StreamCtx *st;
    uint8_t *p;
    if (c == NULL || c->stream == NULL) {
        return;
    }
    st = c->stream;
    plat_lock();
    p = stop_locked(st, 1);
    plat_unlock();
    if (p != NULL) {
        stream_hook_give(st, p);
    }
}

void stream_stop_why(struct CmdCtx *c, unsigned code, uint32_t detail)
{
    StreamCtx *st;
    uint8_t *p;
    if (c == NULL || c->stream == NULL) {
        return;
    }
    st = c->stream;
    plat_lock();
    if (st->running && st->sess != NULL) {
        st->note_sess = st->sess;
        st->note_code = (uint16_t)code;
        st->note_detail = detail;
        st->note_rung = st->lad.rung;
    }
    p = stop_locked(st, 1);
    plat_unlock();
    if (p != NULL) {
        stream_hook_give(st, p);
    }
}

void stream_mem_poll(struct CmdCtx *c, uint64_t free_bytes)
{
    int low;
    if (c == NULL || c->stream == NULL) {
        return;
    }
    plat_lock();
    low = c->stream->running && free_bytes < c->sys_floor;
    plat_unlock();
    if (low) {
        stream_stop_why(c, MCP_E_LOW_MEMORY, STREAM_LOWMEM_FLOOR);
    }
}

int stream_owns(const struct CmdCtx *c, const Session *s)
{
    int r;
    if (c == NULL || c->stream == NULL || s == NULL) {
        return 0;
    }
    plat_lock();
    r = c->stream->running && c->stream->sess == s;
    plat_unlock();
    return r;
}

int stream_quiesced(const struct CmdCtx *c)
{
    int r;
    const StreamCtx *st;
    if (c == NULL || c->stream == NULL) {
        return 1;
    }
    st = c->stream;
    plat_lock();
    r = st->state == STREAM_IDLE && st->out == NULL && !st->abort && !st->tx_busy;
    plat_unlock();
    return r;
}

void stream_session_gone(struct CmdCtx *c, const Session *s)
{
    StreamCtx *st;
    uint8_t *p = NULL;
    if (c == NULL || c->stream == NULL || s == NULL) {
        return;
    }
    st = c->stream;
    plat_lock();
    if (st->note_sess == s) {
        st->note_sess = NULL;
    }
    if (st->sess == s || st->tx_sess == s) {
        p = stop_locked(st, 0); /* the wire is gone: a half frame is abandoned */
    }
    plat_unlock();
    if (p != NULL) {
        stream_hook_give(st, p);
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

static int parse_req(const uint8_t *p, uint16_t flags, StreamReq *r, const StreamTune *t)
{
    if ((p[0] & 3u) == 0u || p[0] > 7u || p[1] > MJ_Q_BEST || (p[2] != 1u && p[2] != 2u) || (flags & ~STREAM_PIN_MASK) != 0u) {
        return -1;
    }
    r->pin = (uint8_t)(flags & STREAM_PIN_MASK);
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
    busy = st->running || st->state != STREAM_IDLE || st->abort || st->out != NULL || c->sjpeg.state != SJ_IDLE ||
           c->sjpeg.abort; /* the JPEG SHOT shares the encoder's buffers */
    quiet = c->link.quiet_on;
    plat_unlock();
    if (busy) {
        return reply_err(s, MCP_E_BUSY, STREAM_BUSY_RUNNING);
    }
    if (quiet) {
        return reply_err(s, MCP_E_BUSY, STREAM_BUSY_QUIET);
    }
    if (plat_menu_is_open()) { /* PLAN 2.4: no new arena while the menu is open */
        return reply_err(s, MCP_E_BUSY, STREAM_BUSY_MENU);
    }
    if (plat_region_free(PLAT_REGION_SYSTEM, &freeb) != PLAT_OK || freeb < STREAM_OUT_BYTES ||
        freeb - STREAM_OUT_BYTES < c->sys_floor) {
        return reply_err(s, MCP_E_LOW_MEMORY, STREAM_LOWMEM_FLOOR);
    }
    buf = stream_hook_take(st);
    if (buf == NULL) {
        return reply_err(s, MCP_E_LOW_MEMORY, STREAM_LOWMEM_ARENA);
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
    st->last_start_ms = now;
    st->started = 0u;
    st->pump_ms = now;
    st->last_emit_ms = now;
    st->noframe_from_ms = now;
    st->errors_at_start = st->n_errors;
    st->refusing = 0u;
    st->err_active = 0u;
    st->note_sess = NULL;
    st->drops = 0u;
    st->have_real = 0;
    st->last_valid = 0;
    st->n_drop_stale = 0u;
    st->n_drop_refused = 0u;
    st->n_drop_replaced = 0u;
    st->n_drop_unusable = 0u;
    st->skew_ms = 0u;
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
        plat_lock();
        if (st->note_sess == s) {
            st->note_sess = NULL; /* the Mac asked for this stop: no stopped record follows its OK */
        }
        plat_unlock();
        return (session_ok(s, NULL, 0u) != 0) ? 1 : 0;
    }
    if (h->len != STREAM_REQ_LEN || parse_req(payload, h->flags, &req, &st->tune) != 0) {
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

/* One screen into the frame buffer after `used` payload bytes. Returns 0, or an MCP_E_ code, or ENC_NOTHING when aborted. */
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
    cfg.sub420 = mj_sub420_for(e->quality); /* best keeps full chroma */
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
    uint32_t emit_age_ms; /* since the last accepted frame, on mcp_net's clock (F1) */
} EncSnap;

static int do_encode(StreamCtx *st, const EncSnap *sn)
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
    uint64_t tk0;
    uint64_t tk1;
    if (rc != 0) {
        return rc;
    }
    tk0 = plat_ticks();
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
    tk1 = plat_ticks();
    st->cand_cap_tk = (uint32_t)(tk1 - tk0);
    st->cand_enc_tk = 0u;
    key |= (uint32_t)e.quality << 4;
    key |= (uint32_t)e.half << 6;
    if (key != sn->last_key) {
        changed = 1;
    }
    if (!changed) {
        if (sn->emit_age_ms >= st->tune.same_ms) {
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
        rc = encode_screen(st, &g[i], &e, sn->out + PROTO_HEADER_LEN + used, st->payload_cap - used, &len, &torn);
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
    st->cand_enc_tk = (uint32_t)(plat_ticks() - tk1);
    for (i = 0; i < 3u; i++) {
        st->cand_crc[i] = crc[i];
    }
    st->cand_key = key;
    return ENC_REAL;
}

/* One ladder step after a frame outcome. Caller holds the lock. A STOP (quiet) is acted on by the next stream_pump. */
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

int stream_want_frame(struct CmdCtx *c, uint32_t now_ms)
{
    StreamCtx *st;
    StreamEff e;
    int go = 0;
    if (c == NULL || c->stream == NULL) {
        return 0;
    }
    st = c->stream;
    plat_lock();
    /* QUIET: no capture; mcp_net (stream_pump) does the stop, so this thread never gives a buffer back */
    if (st->running && !c->link.quiet_on) {
        e = stream_effective(&st->req, st->lad.rung, &st->tune);
        if (!st->started || age_ms_note(st, now_ms, st->last_start_ms) >= 1000u / ((e.fps == 0u) ? 1u : e.fps)) {
            if (st->state == STREAM_IDLE) {
                go = 1;
            } else if (st->state == STREAM_READY && age_ms(now_ms, st->ready_ms) > st->tune.stale_ms) {
                /* A finished frame waits for mcp_net, whatever the frame period or the encode time: replacing it at the next
                 * period starved every stream whose encode takes a period or more. Only a frame too old to be sent (stale_ms)
                 * is replaced, and that is a dropped frame the ladder is told about. */
                st->n_dropped++;
                st->n_drop_replaced++;
                st->drops++;
                ladder_note(st, c, now_ms);
                go = 1;
            }
        }
        if (go) {
            st->state = STREAM_ENCODING;
            st->last_start_ms = now_ms;
            st->started = 1u;
        }
    }
    plat_unlock();
    return go;
}

/* The outcome of an encode that failed, under the lock (B2). Returns the code to stop with, or 0. */
static unsigned encode_failed(StreamCtx *st, struct CmdCtx *c, int rc, uint32_t now)
{
    unsigned stop = 0u;
    st->state = STREAM_IDLE;
    st->n_dropped++;
    st->n_errors++;
    st->drops++;
    if (rc == MCP_E_TOO_BIG) {
        int bottom = 0;
        st->err_active = 0u;
        st->lad = ladder_force_down(&st->tune, &st->req, st->lad, now, &bottom);
        if (bottom) {
            stop = (unsigned)rc; /* no frame fits even at the last rung */
        } else {
            st->drops = 0u;
        }
    } else {
        if (!st->err_active) {
            st->err_active = 1u;
            st->err_since_ms = now;
        } else if ((uint32_t)(now - st->err_since_ms) >= st->tune.err_stop_ms) {
            stop = (unsigned)rc;
        }
        ladder_note(st, c, now);
    }
    return stop;
}

int stream_encode(struct CmdCtx *c)
{
    StreamCtx *st;
    EncSnap sn;
    uint32_t t0;
    uint32_t dt;
    uint8_t *giveback = NULL;
    unsigned stop = 0u;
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
    /* mcp_enc's own clock against mcp_net's stamp; when that reads negative (mcp_enc behind) fall back to mcp_net's two
     * stamps, which can only lag by one pump pass */
    sn.emit_age_ms = ((int32_t)(t0 - st->last_emit_ms) >= 0) ? (uint32_t)(t0 - st->last_emit_ms) : age_ms(st->pump_ms, st->last_emit_ms);
    plat_unlock();

    rc = do_encode(st, &sn);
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
        st->err_active = 0u;
    } else if (rc == ENC_NOTHING) {
        st->state = STREAM_IDLE;
        st->n_skipped++;
        st->err_active = 0u;
    } else {
        stop = encode_failed(st, c, rc, plat_now_ms());
        if (stop != 0u) { /* decided and done in this one lock section: a STOP then START cannot be hit by a stale stop */
            if (st->running && st->sess != NULL) {
                st->note_sess = st->sess;
                st->note_code = (uint16_t)stop;
                st->note_detail = 0u;
                st->note_rung = st->lad.rung;
            }
            giveback = stop_locked(st, 1); /* state is IDLE: the buffer goes back below, mcp_net sends the record */
        }
    }
    plat_unlock();
    if (giveback != NULL) {
        stream_hook_give(st, giveback);
        if (stop == 0u) {
            return 0;
        }
    }
    return (rc == ENC_REAL || rc == ENC_SAME || rc == ENC_NOTHING) ? 0 : -rc;
}

/* ---- sending (mcp_net) ---------------------------------------------------------------------------------------------- */

typedef enum {
    ADV_MORE = 0,    /* part of the frame is on the wire, more to come */
    ADV_DONE,        /* the whole frame is out */
    ADV_REFUSED,     /* the socket took no byte of a new frame: drop it, the stream goes on */
    ADV_CLOSE,       /* socket error, or no byte taken for the stall time: close the link */
    ADV_DROP,        /* stale or unusable before any byte: drop */
    ADV_DROP_CLOSE   /* dropped, and the link must close */
} Adv;

/* One non-blocking send of the rest of the frame. mcp_net only, lock not held, tx_busy set. Consumes the seq at the first
 * byte taken (those bytes are on the wire). stall_ms: no byte taken for longer than this is ADV_CLOSE. */
static Adv tx_advance(StreamCtx *st, Session *s, uint32_t stall_ms)
{
    size_t n = 0;
    size_t left = (size_t)(st->tx_total - st->tx_off);
    int first = (st->tx_off == 0u);
    uint32_t now;
    int rc = plat_net_send(s->conn, st->out + st->tx_off, left, &n);
    if (rc != PLAT_OK || n > left) {
        return ADV_CLOSE;
    }
    now = plat_now_ms();
    if (n > 0u) {
        st->tx_off += (uint32_t)n;
        st->tx_progress_ms = now;
        if (first) {
            s->tx.next++;
            /* the seq is consumed: one ring entry per seq, never for a refused frame (the entry is pushed here, not before) */
            st_ring_push(st->tx_seq, st->tx_total - PROTO_HEADER_LEN - PROTO_TAG_LEN, st->cand_cap_tk, 0u, st->cand_enc_tk, 0);
        }
    }
    if (st->tx_off == st->tx_total) {
        return ADV_DONE;
    }
    if (st->tx_off == 0u) {
        return ADV_REFUSED;
    }
    if (n == 0u && age_ms(now, st->tx_progress_ms) > stall_ms) {
        return ADV_CLOSE;
    }
    return ADV_MORE;
}

/* The bookkeeping of one send outcome, under the lock; gives the arena back when a stop came meanwhile. 1 = close. */
static int tx_conclude_x(struct CmdCtx *c, Adv res, int retry);
static int tx_conclude(struct CmdCtx *c, Adv res)
{
    return tx_conclude_x(c, res, 0);
}

/* F3: mcp_net's own pump passes keep a frame whose first byte the socket refused (state stays SENDING, nothing on the wire,
 * no seq consumed) and try again on the next pass, until it is older than stale_ms. Not for stream_tx_finish: there another
 * record is about to take the frame's seq, so a refused frame is dropped as before. */
static int tx_conclude_retry(struct CmdCtx *c, Adv res)
{
    return tx_conclude_x(c, res, 1);
}

static int tx_conclude_x(struct CmdCtx *c, Adv res, int retry)
{
    StreamCtx *st = c->stream;
    uint8_t *give = NULL;
    int closing = (res == ADV_CLOSE || res == ADV_DROP_CLOSE);
    uint32_t now;
    uint32_t send_tk = (uint32_t)(plat_ticks() - st->tx_t0_tk); /* ticks, taken before the lock (plat_ticks is not for under it) */
    plat_lock();
    now = plat_now_ms();
    st->tx_busy = 0u;
    if (res == ADV_MORE) {
        plat_unlock();
        return 0;
    }
    if (retry && res == ADV_REFUSED && st->running && !st->abort && age_ms(now, st->tx_t0) <= st->tune.stale_ms) {
        plat_unlock(); /* kept: still SENDING, tx_off 0 */
        return 0;
    }
    st->tx_sess = NULL;
    st->state = STREAM_IDLE;
    st->tx_off = 0u;
    if (st->abort || !st->running) {
        give = st->out; /* stopped meanwhile: no success bookkeeping */
        st->out = NULL;
        st->abort = 0u;
    } else if (res == ADV_CLOSE) {
        st->n_dropped++;
    } else if (res == ADV_DROP || res == ADV_DROP_CLOSE) {
        st->n_dropped++;
        st->drops++;
        ladder_note(st, c, now);
    } else if (res == ADV_REFUSED) {
        st->n_dropped++;
        st->n_drop_refused++;
        st->drops++;
        if (!st->refusing) {
            st->refusing = 1u;
            st->refused_since_ms = now;
        } else if (age_ms(now, st->refused_since_ms) >= MCP_SEND_STALL_MS) {
            closing = 1; /* the peer stopped reading (PROTOCOL.md section 1) */
        }
        ladder_note(st, c, now);
    } else {
        st->refusing = 0u;
        st->last_emit_ms = now;
        st->send_ms = age_ms(now, st->tx_t0);
        st_ring_add(st->tx_seq, 0u, send_tk);
        if (st->tx_kind == STREAM_KIND_REAL) {
            unsigned i;
            for (i = 0; i < 3u; i++) {
                st->last_crc[i] = st->cand_crc[i];
            }
            st->last_key = st->cand_key;
            st->last_valid = 1;
            st->have_real = 1;
            st->last_real_seq = st->tx_seq;
            st->n_real++;
            st->drops = 0u;
            ladder_note(st, c, now);
        } else {
            st->n_same++;
        }
    }
    plat_unlock();
    if (give != NULL) {
        stream_hook_give(st, give);
    }
    return closing;
}

int stream_tx_finish(struct CmdCtx *c, Session *s)
{
    StreamCtx *st;
    Adv res;
    if (c == NULL || c->stream == NULL || s == NULL) {
        return 0;
    }
    st = c->stream;
    plat_lock();
    if (st->state != STREAM_SENDING || st->tx_sess != s || st->tx_busy) {
        plat_unlock();
        return 0;
    }
    st->tx_busy = 1u;
    plat_unlock();
    for (;;) { /* ends: each pass takes a byte (the frame is finite) or runs toward tune.send_stall_ms */
        res = tx_advance(st, s, st->tune.send_stall_ms);
        if (res != ADV_MORE) {
            break;
        }
        plat_sleep_ms(2u);
    }
    return tx_conclude(c, res);
}

/* The stopped record owed to s, once no frame is half sent. 1 = the send failed (close). */
static int send_note(struct CmdCtx *c, Session *s)
{
    StreamCtx *st = c->stream;
    uint8_t p[STREAM_STOPPED_LEN];
    uint16_t flags;
    plat_lock();
    if (st->note_sess != s || st->state == STREAM_SENDING) {
        plat_unlock();
        return 0;
    }
    wr_u16(p, st->note_code);
    wr_u32(p + 2, st->note_detail);
    flags = (uint16_t)(STREAM_F_STOPPED | ((uint16_t)st->note_rung << STREAM_RUNG_SHIFT));
    st->note_sess = NULL;
    plat_unlock();
    return (session_send(s, PT_FRAME, flags, p, sizeof p) != 0) ? 1 : 0;
}

int stream_pump(struct CmdCtx *c, Session *s)
{
    StreamCtx *st;
    uint32_t now;
    uint32_t len;
    uint32_t seq;
    uint16_t flags;
    uint8_t kind;
    uint8_t *out;
    uint32_t t0;
    uint64_t tk0;
    int stale;
    uint32_t prev_pump;
    ProtoHeader h;
    if (c == NULL || c->stream == NULL || s == NULL) {
        return 0;
    }
    st = c->stream;
    plat_lock();
    now = plat_now_ms(); /* after the lock: a frame finished while we waited must not look newer than now */
    prev_pump = st->pump_ms;
    st->pump_ms = now;
    if (age_ms(now, prev_pump) > NOFRAME_GAP_MS) {
        /* M3/F2: mcp_net itself was away; that time is not the stream's silence. The base moves forward by the gap, it does
         * not restart, so gaps that keep coming cannot hold a dead stream open for ever. */
        st->noframe_from_ms = noframe_base(st) + age_ms(now, prev_pump);
    }
    /* F1: nothing accepted by the socket for noframe_ms and no byte of a frame on the wire: say so (a healthy stream sends a
     * real or a same record at least every same_ms, so this is never a quiet but working stream). A refused frame that is
     * kept for a retry (F3) does not hold it off. */
    if (st->running && st->sess == s && st->note_sess != s && st->state != STREAM_READY && (st->state != STREAM_SENDING || st->tx_off == 0u) &&
        age_ms(now, noframe_base(st)) >= st->tune.noframe_ms) {
        uint32_t why = STREAM_WHY_SILENT;
        uint32_t big = 0u;
        uint32_t detail;
        int held_unsent = (st->state == STREAM_SENDING && st->tx_off == 0u); /* the frame is held, the socket took no byte of it */
        if (st->n_drop_stale > big) {
            big = st->n_drop_stale;
            why = STREAM_WHY_STALE;
        }
        if (st->n_drop_refused > big) {
            big = st->n_drop_refused;
            why = STREAM_WHY_REFUSED;
        }
        if (st->n_drop_replaced > big) {
            big = st->n_drop_replaced;
            why = STREAM_WHY_REPLACED;
        }
        if ((uint32_t)(st->n_errors - st->errors_at_start) > big) {
            why = STREAM_WHY_ERRORS; /* L2: encode errors, not drops, are what the stream saw most */
        }
        if (held_unsent) {
            why = STREAM_WHY_REFUSED; /* F1: counted as a refused drop only after stale_ms; at the stop it is already refused */
        }
        detail = (why << 24) | (sat8(st->n_drop_stale) << 16) | (sat8(st->n_drop_refused) << 8) | sat8(st->n_drop_replaced);
        plat_unlock();
        stream_stop_why(c, MCP_E_IO, detail);
        if (!plat_net_writable(s->conn)) {
            return 1; /* M2/F1: a socket that takes no byte cannot take the note either, whatever the largest count says: close the link, never spin in send_all for 60 s */
        }
        return send_note(c, s);
    }
    if (st->state == STREAM_SENDING && st->tx_sess == s && !st->tx_busy) {
        st->tx_busy = 1u; /* a half-sent frame: one more try */
        plat_unlock();
        return tx_conclude_retry(c, tx_advance(st, s, st->tune.send_stall_ms));
    }
    if (st->note_sess == s) {
        plat_unlock();
        return send_note(c, s);
    }
    if (!st->running || st->sess != s) {
        plat_unlock();
        return 0;
    }
    if (c->link.quiet_on) {
        plat_unlock();
        stream_stop_why(c, MCP_E_BUSY, STREAM_BUSY_QUIET);
        return send_note(c, s);
    }
    if (st->state != STREAM_READY) {
        plat_unlock();
        return 0;
    }
    st->state = STREAM_SENDING;
    st->tx_busy = 1u;
    st->tx_sess = s;
    st->tx_off = 0u;
    kind = st->kind;
    len = st->payload_len;
    out = st->out;
    flags = (uint16_t)((uint16_t)st->frame_rung << STREAM_RUNG_SHIFT);
    plat_unlock();

    t0 = plat_now_ms(); /* before the tag: the HMAC over up to 64 KB counts in send_ms (S8) */
    tk0 = plat_ticks();
    plat_lock();
    /* stale only when both ages say so: mcp_enc's stamp (age_ms clamps a skewed one) and mcp_net's own bound, the time
     * since the previous pump pass, which a frame made after it cannot exceed (no cross-core compare) */
    stale = age_ms_note(st, now, st->ready_ms) > st->tune.stale_ms && age_ms(now, prev_pump) > st->tune.stale_ms;
    if (stale) {
        st->n_drop_stale++;
    } else if (kind == STREAM_KIND_SAME && !st->have_real) {
        st->n_drop_unusable++;
    }
    plat_unlock();
    if (stale || (kind == STREAM_KIND_SAME && !st->have_real)) {
        return tx_conclude(c, ADV_DROP); /* PLAN 5.6: nothing older than 2 s goes out as if it were current */
    }
    if (s->tx.next > 0xFFFFFFFFu) {
        return tx_conclude(c, ADV_DROP_CLOSE);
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
        return tx_conclude(c, ADV_DROP_CLOSE);
    }
    st->tx_total = PROTO_HEADER_LEN + len + PROTO_TAG_LEN;
    st->tx_seq = seq;
    st->tx_kind = kind;
    st->tx_t0 = t0;
    st->tx_t0_tk = tk0;
    return tx_conclude_retry(c, tx_advance(st, s, st->tune.send_stall_ms));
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
    if (s == NULL) {
        s = (c->stream->tx_sess != NULL) ? c->stream->tx_sess : c->stream->note_sess;
    }
    plat_unlock();
    return (s != NULL) ? stream_pump(c, s) : 0;
}
