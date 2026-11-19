/* SPDX-License-Identifier: GPL-3.0-or-later
 * cmd_stream.c (M8b): the degrade ladder as a pure function (every rung up and down, both ends, the hold rules, quiet), each
 * STREAM_* command and refusal, a real frame, a "same" frame, a stale frame, a stalled peer, a stop in the middle of an
 * encode, and a fake run of 100 frames with every header checked. Time is the fake's manual clock.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "testmac.h"
#include "../src/core/cmd_stream.h"
#include "../src/core/pixfmt.h"

static int g_failed;
static unsigned long g_checks;

static void expect(int cond, const char *what)
{
    g_checks++;
    if (!cond) {
        printf("FAIL %s\n", what);
        g_failed++;
    }
}

/* ---- the ladder, pure ------------------------------------------------------------------------------------------- */

static StreamReq req_of(unsigned screens, unsigned quality, unsigned scale, unsigned fps)
{
    StreamReq r;
    r.screens = (uint8_t)screens;
    r.quality = (uint8_t)quality;
    r.scale = (uint8_t)scale;
    r.fps = (uint8_t)fps;
    return r;
}

static void test_rungs(void)
{
    const StreamTune *t = &STREAM_TUNE_DEFAULT;
    StreamReq r = req_of(3, MJ_Q_HIGH, 1, 16);
    StreamEff e;
    unsigned k;
    unsigned seen[STREAM_RUNGS];
    /* a request where every rung changes something: walk down one at a time, then up */
    for (k = 0; k < STREAM_RUNGS; k++) {
        seen[k] = k;
    }
    for (k = 0; k + 1u < STREAM_RUNGS; k++) {
        expect(stream_rung_down(&r, seen[k], t) == k + 1u, "down: one rung at a time");
    }
    expect(stream_rung_down(&r, RUNG_TOP, t) == RUNG_TOP, "down at the last rung holds");
    for (k = STREAM_RUNGS - 1u; k > 0u; k--) {
        expect(stream_rung_up(&r, k, t) == k - 1u, "up: one rung at a time");
    }
    expect(stream_rung_up(&r, RUNG_FULL, t) == RUNG_FULL, "up at the first rung holds");

    e = stream_effective(&r, RUNG_FULL, t);
    expect(e.screens == 3 && e.quality == MJ_Q_HIGH && !e.half && e.fps == 16 && !e.drop, "rung 0 = the request");
    e = stream_effective(&r, RUNG_DROP, t);
    expect(e.drop && e.fps == 16 && e.quality == MJ_Q_HIGH, "rung drop: only the drop flag");
    e = stream_effective(&r, RUNG_FPS, t);
    expect(e.drop && e.fps == 8 && e.quality == MJ_Q_HIGH, "rung fps: halved");
    e = stream_effective(&r, RUNG_QUAL, t);
    expect(e.fps == 8 && e.quality == MJ_Q_MED && !e.half, "rung quality: one level down");
    e = stream_effective(&r, RUNG_LOW, t);
    expect(e.quality == MJ_Q_LOW && !e.half && e.screens == 3, "rung low: quality low");
    e = stream_effective(&r, RUNG_HALF, t);
    expect(e.quality == MJ_Q_LOW && e.half && e.screens == 3, "rung half: half size");
    e = stream_effective(&r, RUNG_TOP, t);
    expect(e.half && e.screens == 1 && e.quality == MJ_Q_LOW && e.fps == 8, "rung top: top screen only");
    e = stream_effective(&r, 99, t);
    expect(e.screens == 1, "a rung past the end is clamped");
    {
        StreamReq r3 = req_of(7, MJ_Q_LOW, 1, 20);
        e = stream_effective(&r3, RUNG_TOP, t);
        expect(e.screens == 5, "top rung keeps the right eye with the top screen");
    }

    /* skipped rungs: nothing to change */
    {
        StreamReq lo = req_of(1, MJ_Q_LOW, 2, 2); /* top only, low, half, at the fps floor */
        expect(stream_rung_noop(&lo, RUNG_FPS, t) && stream_rung_noop(&lo, RUNG_QUAL, t) &&
                   stream_rung_noop(&lo, RUNG_LOW, t) && stream_rung_noop(&lo, RUNG_HALF, t) &&
                   stream_rung_noop(&lo, RUNG_TOP, t),
               "a request already at the bottom: every rung after drop is a no-op");
        expect(!stream_rung_noop(&lo, RUNG_DROP, t) && !stream_rung_noop(&lo, RUNG_FULL, t), "full and drop never skipped");
        expect(stream_rung_down(&lo, RUNG_DROP, t) == RUNG_DROP, "down from drop with nothing below holds");
        expect(stream_rung_up(&lo, RUNG_DROP, t) == RUNG_FULL, "up from drop reaches full");
    }
    {
        StreamReq q1 = req_of(3, MJ_Q_MED, 1, 20);
        expect(stream_rung_down(&q1, RUNG_QUAL, t) == RUNG_HALF, "quality med: the low rung is skipped (QUAL already reached low)");
        expect(stream_rung_up(&q1, RUNG_HALF, t) == RUNG_QUAL, "and skipped on the way up");
        q1 = req_of(2, MJ_Q_HIGH, 1, 20);
        expect(stream_rung_down(&q1, RUNG_HALF, t) == RUNG_HALF, "bottom screen only: top rung is a no-op, so half is the end");
    }
}

static LadderState step(const StreamReq *r, LadderState s, uint32_t now, uint32_t enc, uint32_t send, uint32_t q, int quiet,
                        LadderAct *a)
{
    LadderIn in;
    in.now_ms = now;
    in.enc_ms = enc;
    in.send_ms = send;
    in.queue = q;
    in.quiet = quiet;
    return ladder_step(&STREAM_TUNE_DEFAULT, r, s, &in, a);
}

static void test_ladder(void)
{
    const StreamTune *t = &STREAM_TUNE_DEFAULT;
    StreamReq r = req_of(3, MJ_Q_HIGH, 1, 15); /* budget 66 ms */
    LadderState s = ladder_start(0);
    LadderAct a;
    uint32_t now = 0;
    unsigned i;
    /* overload counts, but the hold since the start (down_hold_ms) must pass before the first step */
    for (i = 0; i < t->down_after + 2u; i++) {
        now += 100;
        s = step(&r, s, now, 200, 0, 0, 0, &a);
        expect(a == LADDER_HOLD && s.rung == 0, "down-hold: no step before down_hold_ms");
    }
    now = t->down_hold_ms;
    s = step(&r, s, now, 200, 0, 0, 0, &a);
    expect(a == LADDER_DOWN && s.rung == RUNG_DROP && s.over == 0, "down after down_after overloads and the hold");
    /* not enough overloads in a row: one good frame resets the count */
    s.changed_ms = 0;
    now = 5000;
    s = step(&r, s, now, 200, 0, 0, 0, &a);
    s = step(&r, s, now, 200, 0, 0, 0, &a);
    s = step(&r, s, now, 10, 0, 0, 0, &a); /* calm frame */
    s = step(&r, s, now, 200, 0, 0, 0, &a);
    expect(a == LADDER_HOLD && s.rung == RUNG_DROP, "a calm frame breaks the run of overloaded ones");
    {
        LadderState m = ladder_start(0);
        m = step(&r, m, 10, 40, 0, 0, 0, &a); /* 60 % of 66 ms: neither over nor calm... 40 > 39 */
        expect(a == LADDER_HOLD && m.over == 0 && !m.calm_on, "between the two thresholds: nothing counted");
    }
    /* queue depth alone is overload */
    {
        LadderState m = ladder_start(0);
        for (i = 0; i < 3u; i++) {
            m = step(&r, m, 2000u + i, 5, 5, t->queue_hi, 0, &a);
        }
        expect(a == LADDER_DOWN && m.rung == RUNG_DROP, "dropped frames alone step the ladder down");
    }
    /* a slow send counts like a slow encode */
    {
        LadderState m = ladder_start(0);
        for (i = 0; i < 3u; i++) {
            m = step(&r, m, 2000u + i, 5, 300, 0, 0, &a);
        }
        expect(a == LADDER_DOWN, "a slow send steps the ladder down");
    }
    /* all the way down, then hold at the bottom */
    {
        LadderState m = ladder_start(0);
        uint32_t tt = 0;
        unsigned downs = 0;
        for (i = 0; i < 100u; i++) {
            tt += t->down_hold_ms;
            m = step(&r, m, tt, 500, 0, 0, 0, &a);
            if (a == LADDER_DOWN) {
                downs++;
            }
        }
        expect(downs == STREAM_RUNGS - 1u && m.rung == RUNG_TOP, "overload walks every rung down, then holds at the bottom");
        /* all the way up: calm for up_hold_ms each */
        for (i = 0; i < 200u; i++) {
            tt += 1000;
            m = step(&r, m, tt, 5, 5, 0, 0, &a);
        }
        expect(m.rung == RUNG_FULL, "calm walks back to the first rung and holds");
        tt += 100000;
        m = step(&r, m, tt, 5, 5, 0, 0, &a);
        expect(a == LADDER_HOLD && m.rung == RUNG_FULL, "up at the top holds");
    }
    /* up needs a calm stretch AND time since the last change */
    {
        LadderState m = ladder_start(0);
        m.rung = RUNG_QUAL;
        m.changed_ms = 0;
        m = step(&r, m, 1000, 5, 5, 0, 0, &a);
        m = step(&r, m, 1000u + t->up_hold_ms - 1u, 5, 5, 0, 0, &a);
        expect(a == LADDER_HOLD && m.rung == RUNG_QUAL, "up: not yet");
        m = step(&r, m, 1000u + t->up_hold_ms, 5, 5, 0, 0, &a);
        expect(a == LADDER_UP && m.rung == RUNG_FPS, "up: after the calm hold");
        m = step(&r, m, 1000u + t->up_hold_ms + 100u, 5, 5, 0, 0, &a);
        expect(a == LADDER_HOLD, "up: the hold starts over after a change");
        /* a bad frame in the calm stretch restarts it */
        m = ladder_start(0);
        m.rung = RUNG_QUAL;
        m = step(&r, m, 20000, 5, 5, 0, 0, &a);
        m = step(&r, m, 25000, 200, 5, 0, 0, &a);
        m = step(&r, m, 27000, 5, 5, 0, 0, &a);
        m = step(&r, m, 30000, 5, 5, 0, 0, &a);
        expect(a == LADDER_HOLD && m.rung == RUNG_QUAL, "an overloaded frame restarts the calm stretch");
    }
    /* quiet: stop, state untouched */
    {
        LadderState m = ladder_start(0);
        LadderState m2 = step(&r, m, 99999, 500, 500, 9, 1, &a);
        expect(a == LADDER_STOP && memcmp(&m, &m2, sizeof m) == 0, "quiet: STOP and the state is left alone");
    }
}

/* ---- commands and frames over the loopback ------------------------------------------------------------------------- */

static Session g_s;
static CmdCtx g_c;
static MacSide g_m;
static StreamCtx g_st;
static uint8_t g_arena[STREAM_OUT_BYTES];
static int g_arena_used;
static int g_arena_takes;
static uint8_t g_buf[1u << 21];
static RFrame g_f[512];

static uint8_t *arena_take(size_t n)
{
    if (n != STREAM_OUT_BYTES || g_arena_used) {
        return NULL;
    }
    g_arena_used = 1;
    g_arena_takes++;
    return g_arena;
}

static void arena_give(uint8_t *p)
{
    if (p == g_arena) {
        g_arena_used = 0;
    }
}

static int world(unsigned role)
{
    g_arena_used = 0;
    g_arena_takes = 0;
    if (loop_world(&g_s, &g_c, &g_m, role) != 0) {
        return -1;
    }
    {
        unsigned s;
        for (s = 0; s < 3u; s++) {
            (void)px_fake_paint(s);
        }
    }
    stream_init(&g_st, arena_take, arena_give, NULL);
    g_c.stream = &g_st;
    return 0;
}

/* Everything the console has sent so far, parsed. Returns the frame count, -1 on a bad frame. */
static int collect(RFrame *f, size_t max)
{
    size_t n = 0;
    while (px_loop_pending(g_s.conn) > 0u && n < sizeof g_buf) {
        n += px_loop_take(g_s.conn, g_buf + n, sizeof g_buf - n);
    }
    return mac_parse(&g_m, g_buf, n, f, max);
}

/* One command from the Mac and the one reply. */
static int command(uint8_t type, const uint8_t *p, size_t n, RFrame *reply, int *closed)
{
    int c = 0;
    size_t got;
    int cnt;
    (void)mac_feed(&g_m, g_s.conn, type, 0, p, n);
    got = pump_drain(&g_s, &c, g_buf, sizeof g_buf);
    if (closed != NULL) {
        *closed = c;
    }
    cnt = mac_parse(&g_m, g_buf, got, reply, 1);
    return cnt;
}

static unsigned err_code(const RFrame *f)
{
    return (f->h.type == PT_ERR && f->h.len == 6u) ? (unsigned)(f->p[0] | (f->p[1] << 8)) : 0u;
}

static unsigned err_detail(const RFrame *f)
{
    return (unsigned)rd_u32(f->p + 2);
}

static void test_commands(void)
{
    RFrame r;
    int closed = 0;
    const uint8_t start[4] = { 3, MJ_Q_MED, 1, 10 };
    uint8_t bad[4];
    expect(world(MCP_ROLE_STREAM) == 0, "stream session opens");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK && r.h.len == 0 && !closed, "START: OK");
    expect(stream_running(&g_c) && g_arena_used && g_arena_takes == 1, "START: running with the arena taken");
    expect(g_st.req.screens == 3 && g_st.req.quality == MJ_Q_MED && g_st.req.scale == 1 && g_st.req.fps == 10, "START: settings kept");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_BUSY &&
               err_detail(&r) == STREAM_BUSY_RUNNING && !closed,
           "START twice: BUSY (running)");
    {
        const uint8_t set[4] = { 1, MJ_Q_HIGH, 2, 0 };
        expect(command(CMD_T_STREAM_SET, set, 4, &r, &closed) == 1 && r.h.type == PT_OK, "SET: OK");
        expect(g_st.req.screens == 1 && g_st.req.quality == MJ_Q_HIGH && g_st.req.scale == 2 &&
                   g_st.req.fps == STREAM_TUNE_DEFAULT.fps_default,
               "SET: new settings, fps 0 = the default");
        expect(g_st.lad.rung == 0, "SET: the ladder starts over");
    }
    {
        const uint8_t set[4] = { 3, 0, 1, 200 };
        expect(command(CMD_T_STREAM_SET, set, 4, &r, &closed) == 1 && r.h.type == PT_OK && g_st.req.fps == STREAM_FPS_MAX,
               "SET: fps above 60 is 60");
    }
    expect(command(CMD_T_STREAM_STOP, NULL, 0, &r, &closed) == 1 && r.h.type == PT_OK && !stream_running(&g_c) && !g_arena_used,
           "STOP: OK, arena given back");
    expect(command(CMD_T_STREAM_STOP, NULL, 0, &r, &closed) == 1 && r.h.type == PT_OK, "STOP twice: OK");
    expect(command(CMD_T_STREAM_SET, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_BUSY &&
               err_detail(&r) == STREAM_BUSY_IDLE,
           "SET with no stream: BUSY (idle)");

    /* bad payloads close the connection */
    memcpy(bad, start, 4);
    bad[0] = 0;
    expect(command(CMD_T_STREAM_START, bad, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_BAD_FRAME && closed, "no screen: BAD_FRAME, closed");
    expect(world(MCP_ROLE_STREAM) == 0, "reopen");
    memcpy(bad, start, 4);
    bad[1] = 4;
    expect(command(CMD_T_STREAM_START, bad, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_BAD_FRAME && closed, "quality 4: BAD_FRAME");
    expect(world(MCP_ROLE_STREAM) == 0, "reopen");
    memcpy(bad, start, 4);
    bad[2] = 3;
    expect(command(CMD_T_STREAM_START, bad, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_BAD_FRAME && closed, "scale 3: BAD_FRAME");
    expect(world(MCP_ROLE_STREAM) == 0, "reopen");
    expect(command(CMD_T_STREAM_START, start, 3, &r, &closed) == 1 && err_code(&r) == MCP_E_BAD_FRAME && closed, "3 bytes: BAD_FRAME");
    expect(world(MCP_ROLE_STREAM) == 0, "reopen");
    expect(command(CMD_T_STREAM_STOP, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_BAD_FRAME && closed, "STOP with a payload: BAD_FRAME");
    expect(!stream_running(&g_c), "a refused START leaves nothing running");

    /* refusals */
    expect(world(MCP_ROLE_STREAM) == 0, "reopen");
    g_c.link.quiet_on = 1;
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_BUSY &&
               err_detail(&r) == STREAM_BUSY_QUIET && !stream_running(&g_c),
           "START under QUIET: BUSY (quiet)");
    g_c.link.quiet_on = 0;
    px.free_bytes[PLAT_REGION_SYSTEM] = 1024u * 1024u + STREAM_OUT_BYTES - 1u;
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_LOW_MEMORY && !g_arena_used,
           "START one byte under the floor: LOW_MEMORY");
    px.free_bytes[PLAT_REGION_SYSTEM] = 1024u * 1024u + STREAM_OUT_BYTES;
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START exactly at the floor: OK");
    expect(world(MCP_ROLE_STREAM) == 0, "reopen");
    g_arena_used = 1; /* the glue's arena is refused */
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_LOW_MEMORY, "arena refused: LOW_MEMORY");
    g_arena_used = 0;
    g_c.stream = NULL;
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_UNSUPPORTED, "no stream core: UNSUPPORTED");
    expect(world(MCP_ROLE_CONTROL) == 0, "control session");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_UNSUPPORTED && !stream_running(&g_c),
           "START on the control role: UNSUPPORTED");
    g_c.caps_extra = 1u << 10;
    expect(world(MCP_ROLE_BULK) == 0, "bulk session");
    expect(command(CMD_T_STREAM_STOP, NULL, 0, &r, &closed) == 1 && err_code(&r) == MCP_E_UNSUPPORTED, "STOP on the bulk role: UNSUPPORTED");
}

/* A session that ends stops the stream. */
static void test_session_gone(void)
{
    RFrame r;
    int closed = 0;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && stream_running(&g_c), "running");
    cmd_session_gone(&g_s);
    expect(!stream_running(&g_c) && !g_arena_used, "the connection ended: stopped, arena back");
}

static void tick(uint32_t ms)
{
    px.now_ms += ms;
}

/* Change one stored line of the top screen so the next CRC differs. */
static void poke(unsigned k)
{
    const PlatFbRegs *r = &px.regs[0];
    uint32_t addr = ((r->sel & 1u) != 0u) ? r->addr2 : r->addr1;
    memset(px.vram + (addr - SHOT_VRAM_PA) + (size_t)(k % 400u) * r->stride, (int)(0x21u + k * 5u), r->stride);
}

static int jpeg_ok(const uint8_t *p, uint32_t n)
{
    return n > 4u && p[0] == 0xFF && p[1] == 0xD8 && p[n - 2] == 0xFF && p[n - 1] == 0xD9;
}

/* A real frame's payload against its header: returns the screens it carries, 0 when anything is off. */
static unsigned check_real(const RFrame *f, unsigned want_screens, unsigned half)
{
    unsigned n = 0;
    unsigned i;
    uint32_t off;
    ShotHdr hd[3];
    unsigned screens = 0;
    for (i = 0; i < 3u; i++) {
        if ((i == 0u && (want_screens & 1u) == 0u) || (i == 1u && (want_screens & 2u) == 0u) || i == 2u) {
            continue;
        }
        n++;
    }
    if (f->h.type != PT_FRAME || (f->h.flags & STREAM_F_SAME) != 0u || f->h.len < n * SHOT_HDR_LEN) {
        return 0;
    }
    off = n * SHOT_HDR_LEN;
    for (i = 0; i < n; i++) {
        if (shot_hdr_decode(f->p + i * SHOT_HDR_LEN, &hd[i]) != 0) {
            return 0;
        }
        if (hd[i].format != STREAM_JPEG_FMT || hd[i].stride != 0u || (hd[i].flags & STREAM_HF_STRIP) == 0u ||
            ((hd[i].flags & STREAM_HF_HALF) != 0u) != (half != 0u) || hd[i].bytes == 0u || off + hd[i].bytes > f->h.len ||
            !jpeg_ok(f->p + off, hd[i].bytes)) {
            return 0;
        }
        {
            unsigned w = 240u;
            unsigned lines = (hd[i].screen == 0u) ? 400u : 320u;
            if (half) {
                w = (w + 1u) / 2u;
                lines = (lines + 1u) / 2u;
            }
            if (hd[i].pixels != w || hd[i].lines != lines) {
                return 0;
            }
        }
        off += hd[i].bytes;
        screens |= 1u << hd[i].screen;
    }
    return (off == f->h.len) ? screens : 0u;
}

static void test_real_and_same(void)
{
    RFrame r;
    int closed = 0;
    int k;
    const uint8_t start[4] = { 3, MJ_Q_MED, 1, 10 };
    unsigned total_real = 0;
    unsigned total_same = 0;
    uint32_t last_real_seq = 0;
    int cnt;
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
    /* the first frame: a real one, both screens */
    tick(100);
    expect(stream_step(&g_c) == 0, "step: first frame");
    cnt = collect(g_f, 8);
    expect(cnt == 1, "one frame sent");
    if (cnt == 1) {
        expect(check_real(&g_f[0], 3, 0) == 3u, "real frame: two image headers, JPEGs whole");
        expect((g_f[0].h.flags >> STREAM_RUNG_SHIFT) == 0, "real frame: rung 0 in the flags");
        last_real_seq = g_f[0].h.seq;
        total_real++;
    }
    /* unchanged picture: nothing until same_ms, then a "same" record every same_ms */
    for (k = 0; k < 4; k++) {
        tick(100);
        (void)stream_step(&g_c);
    }
    expect(collect(g_f, 8) == 0, "400 ms of an unchanged picture: no frame");
    tick(100);
    (void)stream_step(&g_c);
    cnt = collect(g_f, 8);
    expect(cnt == 1 && g_f[0].h.type == PT_FRAME && (g_f[0].h.flags & STREAM_F_SAME) != 0u && g_f[0].h.len == STREAM_SAME_LEN,
           "500 ms: a 'same' frame, 12 bytes");
    if (cnt == 1 && g_f[0].h.len == STREAM_SAME_LEN) {
        expect(rd_u32(g_f[0].p) == last_real_seq, "'same' names the last real frame's seq");
        expect(rd_u64(g_f[0].p + 4) > 0u, "'same' carries a tick");
        expect((g_f[0].h.flags >> STREAM_RUNG_SHIFT) == 0, "'same' carries the rung");
        total_same++;
    }
    for (k = 0; k < 4; k++) {
        tick(100);
        (void)stream_step(&g_c);
    }
    expect(collect(g_f, 8) == 0, "no second 'same' inside 500 ms");
    tick(100);
    (void)stream_step(&g_c);
    cnt = collect(g_f, 8);
    expect(cnt == 1 && (g_f[0].h.flags & STREAM_F_SAME) != 0u && rd_u32(g_f[0].p) == last_real_seq, "a second 'same', same target");
    total_same++;
    /* the picture changes: a real frame again, and 'same' now points at it */
    poke(7);
    tick(100);
    (void)stream_step(&g_c);
    cnt = collect(g_f, 8);
    expect(cnt == 1 && check_real(&g_f[0], 3, 0) == 3u, "changed picture: a real frame");
    if (cnt == 1) {
        last_real_seq = g_f[0].h.seq;
        total_real++;
    }
    for (k = 0; k < 5; k++) {
        tick(100);
        (void)stream_step(&g_c);
    }
    cnt = collect(g_f, 8);
    expect(cnt == 1 && (g_f[0].h.flags & STREAM_F_SAME) != 0u && rd_u32(g_f[0].p) == last_real_seq, "'same' now names the new real frame");
    expect(g_st.n_real == total_real && g_st.n_same == total_same + 1u, "counters: real and same");
    /* a changed setting is a new picture even when the pixels are the same */
    {
        const uint8_t set[4] = { 3, MJ_Q_HIGH, 1, 10 };
        expect(command(CMD_T_STREAM_SET, set, 4, &r, &closed) == 1 && r.h.type == PT_OK, "SET");
        tick(100);
        (void)stream_step(&g_c);
        cnt = collect(g_f, 8);
        expect(cnt == 1 && check_real(&g_f[0], 3, 0) == 3u, "new quality: a real frame at once");
    }
    {
        const uint8_t set[4] = { 3, MJ_Q_HIGH, 2, 10 };
        expect(command(CMD_T_STREAM_SET, set, 4, &r, &closed) == 1, "SET half");
        tick(100);
        (void)stream_step(&g_c);
        cnt = collect(g_f, 8);
        expect(cnt == 1 && check_real(&g_f[0], 3, 1) == 3u, "half size: half-size headers");
    }
    {
        const uint8_t set[4] = { 1, MJ_Q_LOW, 1, 10 };
        expect(command(CMD_T_STREAM_SET, set, 4, &r, &closed) == 1, "SET top only");
        tick(100);
        (void)stream_step(&g_c);
        cnt = collect(g_f, 8);
        expect(cnt == 1 && check_real(&g_f[0], 1, 0) == 1u, "top only: one image");
    }
    expect(command(CMD_T_STREAM_STOP, NULL, 0, &r, &closed) == 1 && r.h.type == PT_OK, "STOP");
    tick(1000);
    (void)stream_step(&g_c);
    expect(collect(g_f, 8) == 0, "after STOP: nothing more");
}

static void test_stale(void)
{
    RFrame r;
    int closed = 0;
    int cnt;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    unsigned dropped;
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "START");
    tick(100);
    expect(stream_want_frame(&g_c, px.now_ms) == 1 && stream_encode(&g_c) == 0 && g_st.state == STREAM_READY, "a frame is ready");
    tick(STREAM_TUNE_DEFAULT.stale_ms + 1u);
    dropped = g_st.n_dropped;
    expect(stream_pump(&g_c, &g_s) == 0, "pump: the stale frame is dropped, the link stays");
    expect(g_st.n_dropped == dropped + 1u && g_st.state == STREAM_IDLE && collect(g_f, 4) == 0, "nothing older than stale_ms is sent");
    /* exactly stale_ms old is still sent */
    poke(3);
    tick(100);
    expect(stream_want_frame(&g_c, px.now_ms) == 1 && stream_encode(&g_c) == 0, "next frame ready");
    tick(STREAM_TUNE_DEFAULT.stale_ms);
    expect(stream_pump(&g_c, &g_s) == 0, "pump");
    cnt = collect(g_f, 4);
    expect(cnt == 1 && check_real(&g_f[0], 1, 0) == 1u, "a frame exactly stale_ms old goes out");
}

static int g_hook_stop;
static unsigned long g_hook_at;

static void hook_stop(unsigned long idx)
{
    if (g_hook_stop && idx >= g_hook_at) {
        g_hook_stop = 0;
        stream_stop(&g_c);
    }
}

static void test_stop_in_frame(void)
{
    RFrame r;
    int closed = 0;
    const uint8_t start[4] = { 3, MJ_Q_MED, 1, 10 };
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "START");
    /* stopped between want_frame and encode */
    tick(100);
    expect(stream_want_frame(&g_c, px.now_ms) == 1 && g_st.state == STREAM_ENCODING, "encoding");
    stream_stop(&g_c);
    expect(!stream_running(&g_c) && g_arena_used && g_st.abort, "stop while encoding: the buffer stays with the encoder");
    expect(stream_encode(&g_c) == 0 && !g_arena_used && g_st.state == STREAM_IDLE && !g_st.abort, "the encoder gives it back");
    expect(stream_pump(&g_c, &g_s) == 0 && collect(g_f, 4) == 0, "nothing sent");
    /* stopped in the middle of the encode (the hook fires on a strip copy of the JPEG pass) */
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START again");
    tick(100);
    g_hook_stop = 1;
    g_hook_at = px.copy_calls + 30u;
    px.hook = hook_stop;
    expect(stream_want_frame(&g_c, px.now_ms) == 1, "due");
    expect(stream_encode(&g_c) == 0, "encode returns");
    px.hook = NULL;
    expect(!g_hook_stop, "the stop fired during the encode");
    expect(!stream_running(&g_c) && !g_arena_used && g_st.state == STREAM_IDLE && !g_st.abort, "stopped mid-encode: buffer returned, idle");
    expect(stream_pump(&g_c, &g_s) == 0 && collect(g_f, 4) == 0, "nothing sent after a stop");
    /* stopped with a finished frame waiting */
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "START a third time");
    tick(100);
    expect(stream_want_frame(&g_c, px.now_ms) == 1 && stream_encode(&g_c) == 0 && g_st.state == STREAM_READY, "ready");
    stream_stop(&g_c);
    expect(!g_arena_used && g_st.state == STREAM_IDLE, "stop with a frame waiting: buffer returned at once");
    expect(stream_pump(&g_c, &g_s) == 0 && collect(g_f, 4) == 0, "and it is not sent");
    /* QUIET stops it */
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "START a fourth time");
    g_c.link.quiet_on = 1;
    tick(100);
    expect(stream_want_frame(&g_c, px.now_ms) == 0 && !stream_running(&g_c) && !g_arena_used, "QUIET: stopped, no capture");
    g_c.link.quiet_on = 0;
}

static void test_stalled_peer(void)
{
    RFrame r;
    int closed = 0;
    int k;
    int rc = 0;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    unsigned dropped;
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "START");
    /* the peer stops reading: frames are dropped, the stream goes on, the ladder sees the drops */
    px.net_room_on = 1;
    px.net_room = 0;
    for (k = 0; k < 20; k++) {
        poke((unsigned)k);
        tick(100);
        rc |= stream_step(&g_c);
    }
    expect(rc == 0 && stream_running(&g_c), "a peer that takes nothing: the link stays, the stream stays");
    dropped = g_st.n_dropped;
    expect(dropped >= 10u && g_st.n_real == 0u, "frames dropped, none counted as sent");
    expect(g_st.lad.rung >= RUNG_DROP, "the drops step the ladder down");
    /* it reads again: frames flow */
    px.net_room_on = 0;
    {
        int cnt = 0;
        for (k = 0; k < 20 && cnt == 0; k++) { /* the ladder has halved the rate: a frame may take a few steps */
            poke(50u + (unsigned)k);
            tick(100);
            expect(stream_step(&g_c) == 0, "step");
            cnt = collect(g_f, 8);
        }
        expect(cnt >= 1 && g_f[cnt - 1].h.type == PT_FRAME, "after the peer reads again: a frame");
    }
    /* never reading for MCP_SEND_STALL_MS: the link closes */
    px.net_room_on = 1;
    px.net_room = 0;
    rc = 0;
    for (k = 0; k < 700 && rc == 0; k++) {
        poke(100u + (unsigned)k);
        tick(100);
        rc = stream_step(&g_c);
    }
    expect(rc == 1, "no byte accepted for MCP_SEND_STALL_MS: close");
    expect(k >= 600, "and not before");
    px.net_room_on = 0;

    /* a frame taken only in part: the link closes once send_wait_ms is up (a half frame cannot be dropped) */
    expect(world(MCP_ROLE_STREAM) == 0, "reopen");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "START");
    px.net_room_on = 1;
    px.net_room = 100u;
    tick(100);
    expect(stream_step(&g_c) == 1, "a half-sent frame: close");
    expect(px_loop_pending(g_s.conn) == 100u, "exactly the bytes the peer took");
    px.net_room_on = 0;
}

static void test_ladder_live(void)
{
    RFrame r;
    int closed = 0;
    int k;
    unsigned top = 0;
    int cnt;
    int i;
    int bad = 0;
    const uint8_t start[4] = { 3, MJ_Q_HIGH, 1, 15 };
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "START");
    g_st.inject_enc_ms = 300; /* an overloaded encoder */
    for (k = 0; k < 400; k++) {
        poke((unsigned)k);
        tick(70);
        (void)stream_step(&g_c);
        cnt = collect(g_f, 64);
        for (i = 0; i < cnt; i++) {
            unsigned rung = (unsigned)(g_f[i].h.flags >> STREAM_RUNG_SHIFT);
            if (rung > top) {
                top = rung;
            }
            if (rung >= STREAM_RUNGS) {
                bad++;
            }
        }
        if (cnt < 0) {
            bad++;
        }
    }
    expect(bad == 0, "every frame parses and carries a valid rung");
    expect(top == RUNG_TOP && g_st.lad.rung == RUNG_TOP, "overload: the ladder reaches the last rung and the frames say so");
    /* the last frame at the top rung is top screen only, half size */
    poke(9);
    tick(2000);
    (void)stream_step(&g_c);
    cnt = collect(g_f, 64);
    expect(cnt >= 1 && check_real(&g_f[cnt - 1], 1, 1) == 1u, "at the last rung: top screen only, half size");
    g_st.inject_enc_ms = 0;
    for (k = 0; k < 2000; k++) {
        poke((unsigned)k + 1000u);
        tick(100);
        (void)stream_step(&g_c);
        (void)collect(g_f, 64);
    }
    expect(g_st.lad.rung == RUNG_FULL, "calm: the ladder climbs back to the first rung");
}

static void test_e2e_100(void)
{
    RFrame r;
    int closed = 0;
    int got = 0;
    int k;
    int bad = 0;
    int same = 0;
    uint64_t prev_tick = 0;
    uint32_t prev_seq = 0;
    int have_prev = 0;
    const uint8_t start[4] = { 3, MJ_Q_MED, 1, 30 };
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
    for (k = 0; got < 100 && k < 1000; k++) {
        int cnt;
        int i;
        if (k % 7 != 6) { /* now and then the picture holds still */
            poke((unsigned)k);
        }
        tick(34);
        (void)stream_step(&g_c);
        cnt = collect(g_f, 64);
        if (cnt < 0) {
            bad++;
            break;
        }
        for (i = 0; i < cnt; i++) {
            const RFrame *f = &g_f[i];
            ShotHdr h0;
            if (f->h.type != PT_FRAME || (have_prev && f->h.seq != prev_seq + 1u) || (f->h.flags >> STREAM_RUNG_SHIFT) != 0u) {
                bad++;
            }
            prev_seq = f->h.seq;
            have_prev = 1;
            if ((f->h.flags & STREAM_F_SAME) != 0u) {
                same++;
                bad += (f->h.len != STREAM_SAME_LEN);
                continue;
            }
            if (check_real(f, 3, 0) != 3u || shot_hdr_decode(f->p, &h0) != 0 || h0.tick < prev_tick) {
                bad++;
            } else {
                prev_tick = h0.tick;
            }
            got++;
        }
    }
    expect(got == 100, "100 real frames arrived");
    expect(bad == 0, "every header, tag, sequence, rung, image header and JPEG checked out");
    expect(g_st.n_real >= 100u && g_st.n_errors == 0u, "no encode errors");
    (void)same;
    expect(command(CMD_T_STREAM_STOP, NULL, 0, &r, &closed) == 1 && r.h.type == PT_OK, "STOP");
}

int main(void)
{
    test_rungs();
    test_ladder();
    test_commands();
    test_session_gone();
    test_real_and_same();
    test_stale();
    test_stop_in_frame();
    test_stalled_peer();
    test_ladder_live();
    test_e2e_100();
    printf("test_stream: %lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}
