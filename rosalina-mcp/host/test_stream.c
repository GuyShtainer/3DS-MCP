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
#include "../src/core/shot_timing.h"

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
    r.pin = 0;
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
    expect(e.screens == 3 && e.quality == MJ_Q_HIGH && !e.half && e.fps == 16 && e.drop, "rung 0 = the request, newest wins always");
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
static int command_f(uint8_t type, uint16_t flags, const uint8_t *p, size_t n, RFrame *reply, int *closed)
{
    int c = 0;
    size_t got;
    int cnt;
    (void)mac_feed(&g_m, g_s.conn, type, flags, p, n);
    got = pump_drain(&g_s, &c, g_buf, sizeof g_buf);
    if (closed != NULL) {
        *closed = c;
    }
    cnt = mac_parse(&g_m, g_buf, got, reply, 1);
    return cnt;
}

static int command(uint8_t type, const uint8_t *p, size_t n, RFrame *reply, int *closed)
{
    return command_f(type, 0u, p, n, reply, closed);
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
    expect(stream_want_frame(&g_c, px.now_ms) == 0 && stream_running(&g_c), "QUIET: mcp_enc takes no capture and stops nothing (B1)");
    g_c.link.quiet_on = 0;
    expect(command(CMD_T_STREAM_STOP, NULL, 0, &r, &closed) == 1 && !g_arena_used, "stopped again");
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
    dropped = g_st.n_dropped; /* F3: the first frame is kept (younger than stale_ms), not dropped each pass */
    expect(dropped == 0u && g_st.n_real == 0u && g_st.state == STREAM_SENDING, "the frame is kept, none counted as sent");
    tick(300);
    (void)stream_step(&g_c);
    expect(g_st.n_dropped == 1u && g_st.n_drop_refused == 1u && g_st.n_real == 0u, "past stale_ms: dropped, counted as refused");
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
    /* F1: a peer that takes no byte of any frame for noframe_ms is stopped with a record (which cannot go out on a
     * socket that takes nothing, so the link closes); the 60 s MCP_SEND_STALL_MS rule now only backs a stalled stream
     * whose frames are accepted in part (test_resumable) */
    px.net_room_on = 1;
    px.net_room = 0;
    rc = 0;
    for (k = 0; k < 700 && rc == 0; k++) {
        poke(100u + (unsigned)k);
        tick(100);
        rc = stream_step(&g_c);
    }
    expect(rc == 1, "no byte accepted for noframe_ms: stopped, the link closes");
    expect(k >= 25 && k <= 45 && !stream_running(&g_c), "and not before noframe_ms (about 3 s)");
    px.net_room_on = 0;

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
    for (k = 0; got < 100 && k < 2000; k++) {
        int cnt;
        int i;
        if (k % 60 < 40) { /* now and then the picture holds still (20 steps = 680 ms, over same_ms) */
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
    expect(same > 0, "the 'same' records were counted");
    expect(command(CMD_T_STREAM_STOP, NULL, 0, &r, &closed) == 1 && r.h.type == PT_OK, "STOP");
}

/* ---- the M8b fix round: stopped records, resumable sends, menu, pins, idle, modes ------------------------------------ */

static void fill_noise(void)
{
    uint32_t x = 0x9E3779B9u;
    size_t i;
    for (i = 0; i < SHOT_VRAM_SIZE; i++) {
        x ^= x << 13;
        x ^= x >> 17;
        x ^= x << 5;
        px.vram[i] = (uint8_t)x;
    }
}

/* The stopped record among frames f[0..cnt): its index, or -1. */
static int find_note(const RFrame *f, int cnt, unsigned *code, uint32_t *detail)
{
    int i;
    for (i = 0; i < cnt; i++) {
        if (f[i].h.type == PT_FRAME && (f[i].h.flags & STREAM_F_STOPPED) != 0u && f[i].h.len == STREAM_STOPPED_LEN) {
            *code = (unsigned)(f[i].p[0] | (f[i].p[1] << 8));
            *detail = rd_u32(f[i].p + 2);
            return i;
        }
    }
    return -1;
}

/* Steps the stream every 100 ms for up to max_steps; returns at the first stopped record (index in *at) or when the
 * stream has stopped. */
static int run_until_note(unsigned max_steps, unsigned *code, uint32_t *detail, unsigned *rung, unsigned *real)
{
    unsigned k;
    *real = 0;
    for (k = 0; k < max_steps; k++) {
        int cnt;
        int i;
        tick(100);
        (void)stream_step(&g_c);
        cnt = collect(g_f, 64);
        if (cnt < 0) {
            return -2;
        }
        for (i = 0; i < cnt; i++) {
            if (g_f[i].h.type == PT_FRAME && (g_f[i].h.flags & (STREAM_F_SAME | STREAM_F_STOPPED)) == 0u) {
                (*real)++;
            }
        }
        if (find_note(g_f, cnt, code, detail) >= 0) {
            i = find_note(g_f, cnt, code, detail);
            *rung = (unsigned)(g_f[i].h.flags >> STREAM_RUNG_SHIFT);
            return (int)k;
        }
    }
    return -1;
}

static void test_too_big(void)
{
    const uint8_t start[4] = { 3, MJ_Q_BEST, 1, 15 };
    RFrame r;
    int closed = 0;
    unsigned code = 0;
    uint32_t detail = 99;
    unsigned rung = 0;
    unsigned real = 0;
    int at;
    /* noise on both screens at best: with the real 64 KB arena the ladder walks down until the frame fits */
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    fill_noise();
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
    {
        unsigned k;
        unsigned total = 0;
        for (k = 0; k < 200u; k++) {
            int cnt;
            int i;
            tick(100);
            (void)stream_step(&g_c);
            cnt = collect(g_f, 64);
            for (i = 0; i < cnt; i++) {
                total += (g_f[i].h.type == PT_FRAME && (g_f[i].h.flags & (STREAM_F_SAME | STREAM_F_STOPPED)) == 0u) ? 1u : 0u;
            }
        }
        expect(g_st.n_errors > 0u && g_st.lad.rung > 0u, "noise at best: TOO_BIG steps the ladder down at once");
        expect(total > 0u && g_st.n_real > 0u, "and frames flow at a rung where they fit");
    }
    (void)command(CMD_T_STREAM_STOP, NULL, 0, &r, &closed);
    /* a payload that never fits: down to the last rung, then a stopped record TOO_BIG */
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    fill_noise();
    g_st.payload_cap = 2000u;
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
    at = run_until_note(100, &code, &detail, &rung, &real);
    expect(at >= 0 && code == MCP_E_TOO_BIG && detail == 0u, "nothing fits: a stopped record TOO_BIG 0");
    expect(rung == RUNG_TOP && real == 0u, "the record names the last rung; no frame was ever sent");
    expect(!stream_running(&g_c) && !g_arena_used && stream_quiesced(&g_c), "stream stopped, arena back");
    expect(at >= 6, "the ladder took a rung per frame time, not all at once");
    (void)collect(g_f, 4);
    expect(stream_step(&g_c) == 0 && collect(g_f, 4) == 0, "and the record comes once");
}

static void test_persistent_error(void)
{
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    RFrame r;
    int closed = 0;
    unsigned code = 0;
    uint32_t detail = 99;
    unsigned rung = 0;
    unsigned real = 0;
    int at;
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
    px.regs[0].addr1 = 0x100u;
    px.regs[0].addr2 = 0x100u; /* a bad top address: BAD_FB on every frame */
    at = run_until_note(100, &code, &detail, &rung, &real);
    expect(at >= 0 && code == MCP_E_BAD_FB && detail == 0u, "a persistent BAD_FB: a stopped record BAD_FB");
    expect(at >= 19 && at <= 24, "after about err_stop_ms (2 s of 100 ms steps), not before");
    expect(!stream_running(&g_c) && !g_arena_used, "stopped, arena back");
    expect(g_st.n_errors >= 10u, "the errors were counted");
}

static void test_quiet_and_poll(void)
{
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    RFrame r;
    int closed = 0;
    unsigned code = 0;
    uint32_t detail = 99;
    unsigned rung = 0;
    unsigned real = 0;
    int at;
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
    tick(100);
    (void)stream_step(&g_c);
    (void)collect(g_f, 8);
    g_c.link.quiet_on = 1;
    at = run_until_note(5, &code, &detail, &rung, &real);
    expect(at == 0 && code == MCP_E_BUSY && detail == STREAM_BUSY_QUIET, "QUIET mid-stream: a stopped record BUSY 2");
    expect(!stream_running(&g_c) && !g_arena_used, "and the stream is stopped");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_BUSY &&
               err_detail(&r) == STREAM_BUSY_QUIET,
           "START under QUIET: BUSY 2");
    g_c.link.quiet_on = 0;

    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
    stream_mem_poll(&g_c, g_c.sys_floor);
    expect(stream_running(&g_c), "the poll at the floor: still running");
    stream_mem_poll(&g_c, g_c.sys_floor - 1u);
    expect(!stream_running(&g_c) && !g_arena_used, "the poll under the floor: stopped, arena back");
    at = run_until_note(3, &code, &detail, &rung, &real);
    expect(at == 0 && code == MCP_E_LOW_MEMORY && detail == 0u, "a stopped record LOW_MEMORY 0");
    stream_mem_poll(&g_c, 0u);
    expect(stream_step(&g_c) == 0 && collect(g_f, 4) == 0, "a poll with nothing running says nothing");
}

static void test_menu(void)
{
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    RFrame r;
    int closed = 0;
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    px.menu_open = 1;
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_BUSY &&
               err_detail(&r) == STREAM_BUSY_MENU && !closed,
           "menu open: BUSY 4");
    expect(g_arena_takes == 0 && !g_arena_used && !stream_running(&g_c), "and no arena was taken");
    px.menu_open = 0;
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "menu closed: OK");
}

/* B4: 70 s through session_pump with no byte from the Mac stays open while the stream runs, and closes without it. */
static void test_idle(void)
{
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    RFrame r;
    int closed = 0;
    int k;
    int shut = 0;
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
    for (k = 0; k < 700 && !shut; k++) {
        tick(100);
        shut = session_pump(&g_s) != 0 || stream_step(&g_c) != 0;
        expect(collect(g_f, 64) >= 0, "frames parse");
    }
    expect(!shut && stream_running(&g_c), "70 s with no Mac byte: the stream connection stays open");
    expect(g_st.n_real >= 1u && g_st.n_same >= 100u, "and 'same' records flowed");
    expect(command(CMD_T_STREAM_STOP, NULL, 0, &r, &closed) == 1 && r.h.type == PT_OK, "STOP");
    shut = 0;
    for (k = 0; k < 700 && !shut; k++) {
        tick(100);
        shut = session_pump(&g_s) != 0;
    }
    expect(shut, "with no stream running the 60 s idle rule closes it");
}

/* B5: a frame that the socket takes 100 bytes at a time. */
static void test_resumable(void)
{
    const uint8_t start[4] = { 1, MJ_Q_LOW, 2, 10 };
    RFrame r;
    int closed = 0;
    int k;
    int rc = 0;
    int cnt;
    uint64_t seq0;
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
    px.net_room_on = 1;
    px.net_room_conn = g_s.conn;
    px.net_room = 100u;
    tick(100);
    expect(stream_want_frame(&g_c, px.now_ms) == 1 && stream_encode(&g_c) == 0 && g_st.state == STREAM_READY, "a frame is ready");
    seq0 = g_s.tx.next;
    expect(stream_pump(&g_c, &g_s) == 0 && g_st.state == STREAM_SENDING && px_loop_pending(g_s.conn) == 100u &&
               g_s.tx.next == seq0 + 1u,
           "first offer: 100 bytes taken, the seq is consumed, the frame stays SENDING");
    expect(!stream_quiesced(&g_c), "not quiesced while a frame is half sent");
    for (k = 0; k < 5000 && g_st.state == STREAM_SENDING && rc == 0; k++) {
        tick(500); /* slow progress: over send_stall_ms in all, never that long between two bytes */
        px.net_room = 100u;
        rc = stream_pump(&g_c, &g_s);
    }
    expect(rc == 0 && g_st.state == STREAM_IDLE && k > 4 && 500u * (unsigned)k > g_st.tune.send_stall_ms,
           "finished over many passes and more than send_stall_ms in all, the link kept");
    cnt = collect(g_f, 8);
    expect(cnt == 1 && check_real(&g_f[0], 1, 1) == 1u && g_f[0].h.seq + 1u == g_s.tx.next, "arrived whole with its seq");
    expect(g_st.n_real == 1u && g_st.send_ms == 500u * (unsigned)k, "counted once; send_ms spans first byte to last");
    px.net_room_on = 0;
    (void)command(CMD_T_STREAM_STOP, NULL, 0, &r, &closed);

    /* a SET and a PING in the middle of a frame get their reply after it, and both parse */
    {
        const uint8_t set[4] = { 1, MJ_Q_LOW, 2, 10 };
        unsigned pass;
        for (pass = 0; pass < 2u; pass++) {
            size_t got;
            int c2 = 0;
            expect(world(MCP_ROLE_STREAM) == 0, "open");
            expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
            px.net_room_on = 1;
            px.net_room_conn = g_s.conn;
            px.net_room = 100u;
            tick(100);
            expect(stream_want_frame(&g_c, px.now_ms) == 1 && stream_encode(&g_c) == 0, "ready");
            expect(stream_pump(&g_c, &g_s) == 0 && g_st.state == STREAM_SENDING, "half sent");
            px.net_room_on = 0; /* the peer reads again */
            if (pass == 0u) {
                (void)mac_feed(&g_m, g_s.conn, CMD_T_STREAM_SET, 0, set, 4u);
            } else {
                (void)mac_feed(&g_m, g_s.conn, PT_PING, 0, NULL, 0u);
            }
            got = pump_drain(&g_s, &c2, g_buf, sizeof g_buf);
            cnt = mac_parse(&g_m, g_buf, got, g_f, 4);
            expect(!c2 && cnt == 2 && g_f[0].h.type == PT_FRAME && check_real(&g_f[0], 1, 1) == 1u && g_f[1].h.type != PT_FRAME &&
                       g_f[1].h.type != PT_ERR,
                   pass == 0u ? "STREAM_SET mid-frame: the frame whole, then its OK" : "PING mid-frame: the frame whole, then its reply");
            expect(g_st.state == STREAM_IDLE, "and the frame is over");
        }
    }

    /* no progress for send_stall_ms closes the link */
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
    px.net_room_on = 1;
    px.net_room_conn = g_s.conn;
    px.net_room = 100u;
    tick(100);
    expect(stream_want_frame(&g_c, px.now_ms) == 1 && stream_encode(&g_c) == 0 && stream_pump(&g_c, &g_s) == 0, "half sent");
    px.net_room = 0u;
    tick(1000);
    expect(stream_pump(&g_c, &g_s) == 0, "1 s without a byte: the link stays");
    tick(1000);
    expect(stream_pump(&g_c, &g_s) == 0, "2 s without a byte: still not over");
    tick(1);
    expect(stream_pump(&g_c, &g_s) == 1, "over send_stall_ms without a byte: close");
    cmd_session_gone(&g_s);
    expect(!stream_running(&g_c) && !g_arena_used && stream_quiesced(&g_c), "the connection ended: arena back");
    px.net_room_on = 0;

    /* R-N2: a reply queued behind a stalled half frame waits send_stall_ms (2 s), not 60 s, then the link closes */
    {
        const uint8_t ping_start[4] = { 1, MJ_Q_LOW, 2, 10 };
        uint32_t t_before;
        int c3 = 0;
        expect(world(MCP_ROLE_STREAM) == 0, "open");
        expect(command(CMD_T_STREAM_START, ping_start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
        px.net_room_on = 1;
        px.net_room_conn = g_s.conn;
        px.net_room = 100u;
        tick(100);
        expect(stream_want_frame(&g_c, px.now_ms) == 1 && stream_encode(&g_c) == 0 && stream_pump(&g_c, &g_s) == 0 &&
                   g_st.state == STREAM_SENDING,
               "half sent");
        px.net_room = 0u;
        t_before = px.now_ms;
        (void)mac_feed(&g_m, g_s.conn, PT_PING, 0, NULL, 0u);
        (void)pump_drain(&g_s, &c3, g_buf, sizeof g_buf);
        expect(c3 && (uint32_t)(px.now_ms - t_before) >= g_st.tune.send_stall_ms &&
                   (uint32_t)(px.now_ms - t_before) <= g_st.tune.send_stall_ms + 50u,
               "a reply queued behind a stalled frame: the link closes after send_stall_ms, not 60 s");
        cmd_session_gone(&g_s);
        expect(!stream_running(&g_c) && !g_arena_used && stream_quiesced(&g_c), "arena back");
        px.net_room_on = 0;
    }
}

/* R-S1: the Mac's own STREAM_STOP leaves no stopped record behind its OK, even when mcp_enc's self-stop is still unsent. */
static void test_stop_no_note(void)
{
    const uint8_t start[4] = { 3, MJ_Q_BEST, 1, 15 };
    RFrame r;
    int closed = 0;
    unsigned k;
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    fill_noise();
    g_st.payload_cap = 2000u;
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
    for (k = 0; k < 100u && stream_running(&g_c); k++) { /* mcp_enc only: no stream_pump runs, so the record stays owed */
        tick(100);
        if (stream_want_frame(&g_c, px.now_ms)) {
            (void)stream_encode(&g_c);
        }
    }
    expect(!stream_running(&g_c), "TOO_BIG at the last rung stopped the stream, its record not yet sent");
    expect(command(CMD_T_STREAM_STOP, NULL, 0, &r, &closed) == 1 && r.h.type == PT_OK && !closed, "STOP: OK");
    tick(100);
    (void)stream_step(&g_c);
    expect(collect(g_f, 8) == 0, "and nothing follows the OK: no stopped record");
    expect(!g_arena_used && stream_quiesced(&g_c), "arena back");
}

/* B1 on one thread: a stop while a frame is half sent keeps the arena until the frame is over. */
static void test_stop_while_sending(void)
{
    const uint8_t start[4] = { 1, MJ_Q_LOW, 2, 10 };
    RFrame r;
    int closed = 0;
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
    expect(stream_owns(&g_c, &g_s), "the stream runs on this connection");
    px.net_room_on = 1;
    px.net_room_conn = g_s.conn;
    px.net_room = 100u;
    tick(100);
    expect(stream_want_frame(&g_c, px.now_ms) == 1 && stream_encode(&g_c) == 0 && stream_pump(&g_c, &g_s) == 0 &&
               g_st.state == STREAM_SENDING,
           "half sent");
    stream_stop(&g_c);
    expect(!stream_running(&g_c) && g_arena_used && !stream_quiesced(&g_c) && !stream_owns(&g_c, &g_s),
           "stop while SENDING: the buffer is not given back");
    px.net_room_on = 0;
    expect(stream_step(&g_c) == 0, "the next pass finishes the frame");
    expect(!g_arena_used && stream_quiesced(&g_c), "then gives the buffer back");
    expect(collect(g_f, 4) == 1 && check_real(&g_f[0], 1, 1) == 1u, "the frame went out whole");
    expect(g_st.n_real == 0u, "and is not counted as a success");

    /* the connection ending mid-frame gives it back at once */
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START again");
    px.net_room_on = 1;
    px.net_room_conn = g_s.conn;
    px.net_room = 100u;
    tick(100);
    expect(stream_want_frame(&g_c, px.now_ms) == 1 && stream_encode(&g_c) == 0 && stream_pump(&g_c, &g_s) == 0 &&
               g_st.state == STREAM_SENDING,
           "half sent again");
    cmd_session_gone(&g_s);
    expect(!g_arena_used && stream_quiesced(&g_c), "session gone mid-frame: back at once");
    px.net_room_on = 0;
}

/* S1: a waiting READY frame is replaced at rung 0. S2: pins. */
/* A slow network thread and a slow encoder on one clock, as two threads run them: mcp_enc takes a frame as soon as one is
 * due and is busy for enc ms (it loops straight back without a sleep, as McpEnc_ThreadMain does after work); mcp_net looks
 * only every `look` ms. Every case must deliver frames with no stop. */
typedef struct {
    unsigned frames;
    uint32_t max_gap_ms;
    int stopped;
} SlowOut;

static SlowOut run_slow(const uint8_t *start, uint32_t enc, uint32_t look, uint32_t span)
{
    SlowOut o;
    RFrame r;
    int closed = 0;
    int busy = 0;
    uint32_t done_at = 0u;
    uint32_t t;
    uint32_t last = 0u;
    unsigned k = 0u;
    memset(&o, 0, sizeof o);
    if (world(MCP_ROLE_STREAM) != 0 || command(CMD_T_STREAM_START, start, 4, &r, &closed) != 1) {
        o.stopped = 1;
        return o;
    }
    g_st.inject_enc_ms = 0u;
    for (t = 1u; t <= span; t++) {
        tick(1);
        if (busy && t >= done_at) {
            /* the real encode takes enc ms of this clock: the manual clock has already run, so the measured time is injected */
            g_st.inject_enc_ms = enc;
            (void)stream_encode(&g_c);
            busy = 0;
        }
        if (!busy && stream_want_frame(&g_c, px.now_ms) == 1) {
            busy = 1;
            done_at = t + enc;
            poke(k++);
        }
        if (t % look == 0u) {
            int cnt;
            int i;
            if (stream_pump(&g_c, &g_s) != 0) {
                o.stopped = 1;
            }
            cnt = collect(g_f, 8);
            if (cnt < 0) {
                o.stopped = 1;
            }
            for (i = 0; i < cnt; i++) {
                if ((g_f[i].h.flags & STREAM_F_STOPPED) != 0u) {
                    o.stopped = 1;
                } else {
                    o.frames++;
                    if (t - last > o.max_gap_ms) {
                        o.max_gap_ms = t - last;
                    }
                    last = t;
                }
            }
        }
    }
    if (span - last > o.max_gap_ms) {
        o.max_gap_ms = span - last;
    }
    if (!stream_running(&g_c)) {
        o.stopped = 1;
    }
    stream_stop(&g_c);
    if (busy) {
        (void)stream_encode(&g_c); /* the encoder gives the arena back */
    }
    return o;
}

static void test_slow_network(void)
{
    static const uint32_t looks[3] = { 5u, 200u, 500u };
    static const uint32_t encs[4] = { 40u, 80u, 250u, 450u };
    static const uint8_t fps[3] = { 15u, 12u, 4u };
    unsigned a;
    unsigned b;
    unsigned f;
    for (f = 0; f < 3u; f++) {
        for (a = 0; a < 3u; a++) {
            for (b = 0; b < 4u; b++) {
                const uint8_t start[4] = { 3, MJ_Q_HIGH, 1, fps[f] };
                SlowOut o = run_slow(start, encs[b], looks[a], 10000u);
                /* one frame at least every encode + look + the longest period (2 fps, the ladder's floor) */
                uint32_t worst = encs[b] + looks[a] + 500u;
                int ok = !o.stopped && o.frames >= 10000u / worst - 1u && o.max_gap_ms <= worst;
                if (!ok) {
                    printf("slow: fps %u look %u enc %u: frames %u, max gap %u, stopped %d\n", (unsigned)fps[f],
                           (unsigned)looks[a], (unsigned)encs[b], o.frames, (unsigned)o.max_gap_ms, o.stopped);
                }
                expect(ok, "slow network and encoder: frames keep arriving, no stop");
            }
        }
    }
}

/* A waiting frame is replaced only when it is too old to be sent (stale_ms), and each such replacement is a ladder step's
 * input, so a network side that stays away this long steps the rate down; the stream does not stop. */
static void test_held_frame(void)
{
    RFrame r;
    int closed = 0;
    int cnt;
    unsigned k;
    const uint32_t hold = STREAM_TUNE_DEFAULT.stale_ms;
    const uint8_t start[4] = { 3, MJ_Q_HIGH, 1, 15 };
    expect(world(MCP_ROLE_STREAM) == 0, "held: open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "held: START");
    tick(100);
    expect(stream_want_frame(&g_c, px.now_ms) == 1 && stream_encode(&g_c) == 0 && g_st.state == STREAM_READY, "held: a frame waits");
    poke(1);
    tick(hold);
    expect(stream_want_frame(&g_c, px.now_ms) == 0 && g_st.n_drop_replaced == 0u && g_st.state == STREAM_READY,
           "held: still waiting at stale_ms");
    /* the ladder needs queue_hi drops, then down_after calls in a row: the 4th replacement steps it */
    for (k = 0; k < 4u; k++) {
        tick((k == 0u) ? 1u : hold + 1u);
        expect(stream_want_frame(&g_c, px.now_ms) == 1 && g_st.n_drop_replaced == k + 1u, "held: replaced past stale_ms");
        poke(2u + k);
        expect(stream_encode(&g_c) == 0 && g_st.state == STREAM_READY, "held: the new one waits");
    }
    expect(g_st.lad.rung > 0u && stream_running(&g_c), "held: the replaced frames step the ladder, no stop");
    expect(stream_pump(&g_c, &g_s) == 0, "held: pump");
    cnt = collect(g_f, 4);
    expect(cnt == 1 && g_f[0].h.type == PT_FRAME && (g_f[0].h.flags & (STREAM_F_SAME | STREAM_F_STOPPED)) == 0u,
           "held: the newest frame goes out");
}

/* INSTALL-CRASH-359: reading free memory walks the kernel's lists without a lock. The check mcp_net calls every second reads
 * at most every CMD_MEM_RENEW_MS and never during a job; the stream still stops on low memory, that much later. */
static void test_mem_stored(void)
{
    const uint8_t start[4] = { 3, MJ_Q_HIGH, 1, 15 };
    RFrame r;
    int closed = 0;
    unsigned long reads;
    unsigned k;
    expect(world(MCP_ROLE_STREAM) == 0, "mem: open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "mem: START");
    cmd_mem_tick(&g_c, px.now_ms);
    reads = px.region_reads[PLAT_REGION_SYSTEM];
    px.free_bytes[PLAT_REGION_SYSTEM] = g_c.sys_floor - 1u;
    for (k = 1u; k < CMD_MEM_RENEW_MS / 1000u; k++) {
        tick(1000);
        cmd_mem_tick(&g_c, px.now_ms);
    }
    expect(px.region_reads[PLAT_REGION_SYSTEM] == reads, "mem: no read inside the renew time");
    expect(stream_running(&g_c), "mem: the stored value still says enough");
    g_c.job.active = 1u;
    tick(2u * CMD_MEM_RENEW_MS);
    cmd_mem_tick(&g_c, px.now_ms);
    expect(px.region_reads[PLAT_REGION_SYSTEM] == reads && stream_running(&g_c), "mem: no read while a job runs");
    g_c.job.active = 0u;
    cmd_mem_tick(&g_c, px.now_ms);
    expect(px.region_reads[PLAT_REGION_SYSTEM] == reads + 1u, "mem: one read once the job is over");
    expect(!stream_running(&g_c) && !g_arena_used && g_c.low_memory == 1u, "mem: low memory stops the stream");
}

static void test_newest_and_pins(void)
{
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    RFrame r;
    int closed = 0;
    const StreamTune *t = &STREAM_TUNE_DEFAULT;
    StreamReq q = req_of(3, MJ_Q_HIGH, 1, 16);
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "START");
    tick(100);
    expect(stream_want_frame(&g_c, px.now_ms) == 1 && stream_encode(&g_c) == 0 && g_st.state == STREAM_READY, "a frame waits");
    poke(5);
    tick(100);
    expect(stream_want_frame(&g_c, px.now_ms) == 0 && g_st.n_dropped == 0u, "a due capture does not replace the waiting frame");
    tick(STREAM_TUNE_DEFAULT.stale_ms);
    expect(stream_want_frame(&g_c, px.now_ms) == 1 && g_st.n_dropped == 1u && g_st.lad.rung == 0u,
           "too old to be sent: the newer capture replaces it");
    expect(stream_encode(&g_c) == 0 && g_st.state == STREAM_READY, "and the new one is ready");

    q.pin = (1u << RUNG_FPS) | (1u << RUNG_QUAL);
    expect(stream_rung_down(&q, RUNG_DROP, t) == RUNG_LOW, "pinned fps and quality rungs are skipped on the way down");
    expect(stream_rung_up(&q, RUNG_LOW, t) == RUNG_DROP, "and on the way up");
    {
        StreamEff e = stream_effective(&q, RUNG_LOW, t);
        expect(e.fps == 16 && e.quality == MJ_Q_LOW, "a pinned rung changes nothing in the settings");
    }
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command_f(CMD_T_STREAM_START, 0x0001u, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_BAD_FRAME && closed,
           "flag bit 0: BAD_FRAME, closed");
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command_f(CMD_T_STREAM_START, 0x0080u, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_BAD_FRAME && closed,
           "flag bit 7: BAD_FRAME, closed");
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command_f(CMD_T_STREAM_START, 0x0014u, start, 4, &r, &closed) == 1 && r.h.type == PT_OK && g_st.req.pin == 0x14u,
           "START with pins 2 and 4: OK, kept");
    {
        const uint8_t set[4] = { 1, MJ_Q_MED, 1, 10 };
        expect(command_f(CMD_T_STREAM_SET, 0x0008u, set, 4, &r, &closed) == 1 && r.h.type == PT_OK && g_st.req.pin == 0x08u,
               "SET replaces the pins");
    }
}

/* The right eye with 3D on, and the 800-line wide mode, through the stream. */
static void test_modes(void)
{
    const uint8_t start3d[4] = { 5, MJ_Q_MED, 1, 10 };
    const uint8_t startw[4] = { 1, MJ_Q_LOW, 2, 10 };
    RFrame r;
    int closed = 0;
    int cnt;
    ShotHdr h0;
    ShotHdr h1;
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    px.regs[0].fmt = (px.regs[0].fmt & ~0x40u) | 0x20u;
    px.regs[2].fmt = px.regs[0].fmt;
    (void)px_fake_paint(0);
    (void)px_fake_paint(2);
    expect(command(CMD_T_STREAM_START, start3d, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START left and right eye");
    tick(100);
    (void)stream_step(&g_c);
    cnt = collect(g_f, 8);
    expect(cnt == 1 && g_f[0].h.type == PT_FRAME && g_f[0].h.len > 2u * SHOT_HDR_LEN, "one frame");
    if (cnt == 1 && g_f[0].h.len > 2u * SHOT_HDR_LEN) {
        uint32_t off = 2u * SHOT_HDR_LEN;
        expect(shot_hdr_decode(g_f[0].p, &h0) == 0 && shot_hdr_decode(g_f[0].p + SHOT_HDR_LEN, &h1) == 0 && h0.screen == 0 &&
                   h1.screen == 2 && (h0.flags & SHOT_F_3D) != 0u && h0.format == STREAM_JPEG_FMT && h1.format == STREAM_JPEG_FMT,
               "3D: left then right eye, JPEG headers");
        expect(off + h0.bytes + h1.bytes == g_f[0].h.len && jpeg_ok(g_f[0].p + off, h0.bytes) &&
                   jpeg_ok(g_f[0].p + off + h0.bytes, h1.bytes),
               "both JPEGs whole");
    }
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    px.regs[0].fmt &= ~0x60u; /* 800 lines */
    (void)px_fake_paint(0);
    expect(command(CMD_T_STREAM_START, startw, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START wide");
    tick(100);
    (void)stream_step(&g_c);
    cnt = collect(g_f, 8);
    expect(cnt == 1 && g_f[0].h.type == PT_FRAME && g_f[0].h.len > SHOT_HDR_LEN, "one wide frame");
    if (cnt == 1 && g_f[0].h.len > SHOT_HDR_LEN) {
        expect(shot_hdr_decode(g_f[0].p, &h0) == 0 && h0.format == STREAM_JPEG_FMT && h0.pixels == 120u && h0.lines == 400u &&
                   h0.bytes + SHOT_HDR_LEN == g_f[0].h.len && jpeg_ok(g_f[0].p + SHOT_HDR_LEN, h0.bytes),
               "wide mode at half size: 120 x 400 JPEG");
    }
}

/* F3 (S3): the timing ring is in ticks, in the right slots, with one entry per consumed seq. Two frames go out, a third is
 * refused by the socket in between: the refused one makes no entry, and the next one does not repeat a seq. The tick source is
 * the host's manual one (every plat_ticks call advances it by one), so the times are small whole numbers and the ms clock,
 * which stands still here, cannot have produced them. */
static uint32_t ent_u32(const uint8_t *ser, unsigned i, unsigned off)
{
    return rd_u32(ser + ST_REC_LEN + 4u + (size_t)i * ST_ENT_LEN + off);
}

static void test_ring_ticks(void)
{
    static uint8_t ser[ST_SER_MAX];
    RFrame r;
    int closed = 0;
    int k;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "START");
    st_ring_clear();
    px.ticks = 5000000u; /* a fake tick source far from any ms count */
    poke(1u);
    tick(100);
    expect(stream_step(&g_c) == 0 && st_ring_count() == 1u, "the first frame: one ring entry");
    (void)collect(g_f, 8);
    px.net_room_on = 1; /* the socket takes nothing: a refused frame */
    px.net_room = 0;
    px.net_room_conn = g_s.conn;
    for (k = 0; k < 25; k++) { /* F3: a refused frame is kept up to stale_ms, then dropped */
        poke(10u + (unsigned)k);
        tick(100);
        (void)stream_step(&g_c);
    }
    expect(g_st.n_dropped >= 1u && st_ring_count() == 1u, "refused frames make no ring entry");
    px.net_room_on = 0;
    for (k = 0; k < 20 && st_ring_count() < 2u; k++) {
        poke(40u + (unsigned)k);
        tick(100);
        (void)stream_step(&g_c);
    }
    expect(st_ring_count() == 2u, "the next sent frame makes the second entry");
    expect(st_serialize(ser, sizeof ser) != 0u, "serialize");
    expect(ent_u32(ser, 1, 0) == ent_u32(ser, 0, 0) + 1u, "two entries, two seqs in a row (no repeat)");
    expect(ent_u32(ser, 0, 8) > 0u && ent_u32(ser, 0, 8) < 1000u, "capture is in ticks (a small count here, not ms)");
    expect(ent_u32(ser, 0, 16) > 0u && ent_u32(ser, 0, 16) < 1000u, "encode is in t[2], in ticks");
    expect(ent_u32(ser, 0, 12) == 0u, "convert stays 0 on the stream");
    expect(ent_u32(ser, 0, 24) > 0u && ent_u32(ser, 0, 24) < 1000u, "send is in t[4], in ticks");
    expect(ent_u32(ser, 0, 4) > 100u && ent_u32(ser, 0, 4) <= STREAM_PAYLOAD_MAX, "bytes are the payload length");
}

/* F9 (N11): a STREAM_START while a JPEG SHOT is pending answers BUSY 1 (cmd_stream.c's do_start). */
static void test_start_busy_jpeg(void)
{
    RFrame r;
    int closed = 0;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    expect(world(MCP_ROLE_STREAM) == 0, "open");
    g_c.sjpeg.state = SJ_POSTED; /* what do_start reads; the SHOT path itself is test_shot_jpeg's */
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_BUSY &&
               err_detail(&r) == STREAM_BUSY_RUNNING && !stream_running(&g_c) && !g_arena_used,
           "START while a JPEG SHOT is pending: BUSY 1, nothing taken");
    g_c.sjpeg.state = SJ_IDLE;
    g_c.sjpeg.abort = 1u;
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && err_code(&r) == MCP_E_BUSY && !g_arena_used,
           "START while a JPEG job is aborted but not yet let go: BUSY");
    g_c.sjpeg.abort = 0u;
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK && stream_running(&g_c),
           "START once the JPEG side is idle: OK");
}

/* ---- F1: cross-core clock skew and the no-frame stopped record ------------------------------------------------------- */

/* mcp_enc's clock is `skew` ms off mcp_net's (S-FIT row C: every frame dropped as stale, zero frames on the wire). The
 * encoder-side calls run with px.skew_ms set, the pump without. +50: the stamp is ahead of net's now (the old unsigned
 * difference wrapped); -3000: the stamp is 3 s behind (the old compare called it stale). */
static void enc_side(uint32_t skew, int (*fn)(void))
{
    px.skew_ms = skew;
    (void)fn();
    px.skew_ms = 0u;
}

static int fn_want_and_encode(void)
{
    return (stream_want_frame(&g_c, plat_now_ms()) == 1 && stream_encode(&g_c) == 0) ? 1 : 0;
}

static void test_skew(void)
{
    static const uint32_t skews[2] = { 50u, 0u - 3000u };
    unsigned k;
    for (k = 0; k < 2u; k++) {
        RFrame r;
        int closed = 0;
        int cnt;
        const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
        expect(world(MCP_ROLE_STREAM) == 0, "skew: open");
        expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "skew: START");
        tick(100);
        enc_side(skews[k], fn_want_and_encode);
        expect(g_st.state == STREAM_READY, "skew: a frame is ready");
        tick(5);
        expect(stream_pump(&g_c, &g_s) == 0, "skew: pump");
        cnt = collect(g_f, 4);
        expect(cnt == 1 && check_real(&g_f[0], 1, 0) == 1u, "skew: the frame goes out, not dropped as stale");
        expect(g_st.n_drop_stale == 0u && g_st.n_real == 1u, "skew: no stale drop counted");
    }
    /* mcp_enc 300 ms behind: an unchanged picture inside same_ms is NOT a SAME (the old compare wrapped to "due") */
    {
        RFrame r;
        int closed = 0;
        int cnt;
        const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
        expect(world(MCP_ROLE_STREAM) == 0, "skew same: open");
        expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "skew same: START");
        tick(100);
        enc_side(0u - 300u, fn_want_and_encode);
        tick(5);
        expect(stream_pump(&g_c, &g_s) == 0 && collect(g_f, 4) == 1, "skew same: the real frame");
        tick(100);
        enc_side(0u - 300u, fn_want_and_encode);
        expect(g_st.state == STREAM_IDLE && g_st.n_skipped >= 1u, "skew same: nothing to send inside same_ms");
        tick(5);
        expect(stream_pump(&g_c, &g_s) == 0, "skew same: pump");
        cnt = collect(g_f, 4);
        expect(cnt == 0, "skew same: no SAME record sent early");
    }
}

/* n pump passes 250 ms apart (mcp_net is there, mcp_enc makes nothing). */
static void pump_steps(unsigned n)
{
    unsigned k;
    for (k = 0; k < n; k++) {
        tick(250);
        (void)stream_pump(&g_c, &g_s);
    }
}

static void test_noframe_note(void)
{
    RFrame r;
    int closed = 0;
    unsigned code = 0;
    uint32_t detail = 0;
    int cnt;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    /* mcp_enc makes nothing at all: after noframe_ms the Mac is told, reason SILENT */
    expect(world(MCP_ROLE_STREAM) == 0, "noframe: open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "noframe: START");
    pump_steps(11u); /* 2750 ms of pump passes 250 ms apart (a gap over 500 ms would restart the count: M3) */
    expect(stream_running(&g_c) && collect(g_f, 4) == 0, "noframe: before the time, silent");
    pump_steps(3u);
    cnt = collect(g_f, 4);
    expect(find_note(g_f, cnt, &code, &detail) >= 0 && code == MCP_E_IO && (detail >> 24) == STREAM_WHY_SILENT && (detail & 0xFFFFFFu) == 0u,
           "noframe: stopped record IO, reason SILENT, no drops");
    expect(!stream_running(&g_c) && !g_arena_used, "noframe: the stream is stopped, arena back");
    /* every frame stale: the reason is STALE and the stale count is in the detail */
    expect(world(MCP_ROLE_STREAM) == 0, "noframe stale: open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "noframe stale: START");
    tick(100);
    expect(stream_want_frame(&g_c, px.now_ms) == 1 && stream_encode(&g_c) == 0, "noframe stale: a frame is ready");
    tick(STREAM_TUNE_DEFAULT.stale_ms + 500u);
    expect(stream_pump(&g_c, &g_s) == 0 && g_st.n_drop_stale == 1u && stream_running(&g_c), "noframe stale: dropped as stale, still running");
    pump_steps(10u); /* the 2.5 s gap restarted the no-frame count (M3): 2500 ms more is still inside noframe_ms */
    expect(stream_running(&g_c), "noframe stale: the count restarted after the pump gap");
    pump_steps(4u);
    cnt = collect(g_f, 4);
    expect(find_note(g_f, cnt, &code, &detail) >= 0 && code == MCP_E_IO && (detail >> 24) == STREAM_WHY_STALE && ((detail >> 16) & 0xFFu) == 1u,
           "noframe stale: stopped record IO, reason STALE, one stale drop");
}

/* F3: a socket that refuses the first byte of a frame for a moment does not cost the frame: it is kept and sent when the
 * socket takes it, as long as it is younger than stale_ms; older, it is dropped and counted as refused. */
static void test_refused_retry(void)
{
    RFrame r;
    int closed = 0;
    int cnt;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    expect(world(MCP_ROLE_STREAM) == 0, "retry: open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "retry: START");
    px.net_room_on = 1;
    px.net_room = 0;
    tick(100);
    expect(stream_step(&g_c) == 0 && g_st.state == STREAM_SENDING && g_st.n_dropped == 0u, "retry: refused first byte, the frame is kept");
    tick(400);
    expect(stream_pump(&g_c, &g_s) == 0 && g_st.state == STREAM_SENDING && g_st.n_dropped == 0u, "retry: still kept inside stale_ms");
    px.net_room_on = 0;
    tick(5);
    expect(stream_pump(&g_c, &g_s) == 0, "retry: pump once the socket takes bytes");
    cnt = collect(g_f, 4);
    expect(cnt == 1 && check_real(&g_f[0], 1, 0) == 1u && g_st.n_real == 1u && g_st.n_drop_refused == 0u, "retry: the kept frame went out intact");
    /* refused for longer than stale_ms: dropped and counted */
    poke(9);
    px.net_room_on = 1;
    px.net_room = 0;
    tick(100);
    (void)stream_step(&g_c);
    expect(g_st.state == STREAM_SENDING, "retry: second frame kept");
    tick(STREAM_TUNE_DEFAULT.stale_ms + 100u);
    (void)stream_pump(&g_c, &g_s);
    expect(g_st.state == STREAM_IDLE && g_st.n_drop_refused == 1u && g_st.n_dropped == 1u, "retry: older than stale_ms, dropped as refused");
    px.net_room_on = 0;
}

/* M2: the no-frame stop of a socket that takes no byte closes the link at once; it does not queue the note through
 * send_all (a 60 s spin of mcp_net, which freezes every session). Host time is manual, so the spin shows as elapsed time. */
static void test_refused_stop_closes_at_once(void)
{
    RFrame r;
    int closed = 0;
    int k;
    int rc = 0;
    uint32_t t0;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    expect(world(MCP_ROLE_STREAM) == 0, "m2: open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "m2: START");
    px.net_room_on = 1;
    px.net_room_conn = g_s.conn;
    px.net_room = 0;
    t0 = px.now_ms;
    for (k = 0; k < 200 && rc == 0; k++) {
        poke(200u + (unsigned)k);
        tick(100);
        rc = stream_step(&g_c);
    }
    expect(rc == 1 && !stream_running(&g_c), "m2: refusing socket, no-frame stop: the link closes");
    expect((g_st.note_detail >> 24) == STREAM_WHY_REFUSED, "m2: the reason is REFUSED");
    expect((uint32_t)(px.now_ms - t0) <= STREAM_TUNE_DEFAULT.noframe_ms + 500u, "m2: at once, no 60 s send_all spin");
    px.net_room_on = 0;
}

/* M3: mcp_net away for 3 s (a slow raw shot on the control session) must not stop a stream that was healthy. */
static void test_pump_gap_restarts_count(void)
{
    RFrame r;
    int closed = 0;
    unsigned k;
    int rc = 0;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    expect(world(MCP_ROLE_STREAM) == 0, "m3: open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "m3: START");
    for (k = 0; k < 5u; k++) {
        poke(300u + k);
        tick(100);
        rc |= stream_step(&g_c);
    }
    expect(rc == 0 && g_st.n_real >= 1u, "m3: frames flow first");
    tick(3000);
    expect(stream_pump(&g_c, &g_s) == 0 && stream_running(&g_c), "m3: the first pass after a 3 s gap does not stop the stream");
    for (k = 0; k < 10u; k++) {
        poke(400u + k);
        tick(100);
        rc |= stream_step(&g_c);
    }
    expect(rc == 0 && stream_running(&g_c), "m3: and it keeps running");
}

/* F1 (a): older REPLACED drops, then a socket that refuses everything and no held frame: the stop still closes the link
 * at once and sends no note, whatever the largest count is. */
static void test_refused_stop_with_older_replaced(void)
{
    RFrame r;
    int closed = 0;
    int k;
    int rc = 0;
    uint32_t t1;
    unsigned code = 0;
    uint32_t detail = 0;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    expect(world(MCP_ROLE_STREAM) == 0, "f1a: open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "f1a: START");
    for (k = 0; k < 5; k++) { /* the encoder runs and mcp_net does not: each new frame replaces the waiting one */
        poke(500u + (unsigned)k);
        tick(STREAM_TUNE_DEFAULT.stale_ms + 1u); /* only a frame too old to be sent is replaced */
        expect(stream_want_frame(&g_c, px.now_ms) == 1 && stream_encode(&g_c) == 0, "f1a: a frame is ready");
    }
    expect(g_st.n_drop_replaced == 4u, "f1a: four replaced drops");
    px.net_room_on = 1;
    px.net_room_conn = g_s.conn;
    px.net_room = 0;
    tick(100);
    expect(stream_pump(&g_c, &g_s) == 0 && g_st.state == STREAM_SENDING && g_st.tx_off == 0u, "f1a: the socket refuses the first byte, frame kept");
    tick(STREAM_TUNE_DEFAULT.stale_ms + 100u);
    expect(stream_pump(&g_c, &g_s) == 0 && g_st.state == STREAM_IDLE && g_st.n_drop_refused == 1u, "f1a: dropped as refused, nothing held");
    t1 = px.now_ms;
    for (k = 0; k < 40 && rc == 0 && stream_running(&g_c); k++) {
        tick(250);
        rc = stream_pump(&g_c, &g_s);
    }
    expect(rc == 1 && !stream_running(&g_c), "f1a: refusing socket, REPLACED the largest count: the link closes");
    expect((g_st.note_detail >> 24) == STREAM_WHY_REPLACED, "f1a: the reason is REPLACED");
    expect((uint32_t)(px.now_ms - t1) <= STREAM_TUNE_DEFAULT.noframe_ms + 750u, "f1a: at once, no send_all spin");
    px.net_room_on = 0;
    expect(find_note(g_f, collect(g_f, 8), &code, &detail) < 0, "f1a: no note was sent");
}

/* F1 (b) and (c): the first frame is ready late, so the refused count is still 0 at the stop: the link closes, the reason is
 * REFUSED (not SILENT); the next START is accepted and sends a frame. */
static void test_refused_late_first_frame(void)
{
    RFrame r;
    int closed = 0;
    int k;
    int rc = 0;
    int cnt;
    unsigned code = 0;
    uint32_t detail = 0;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    expect(world(MCP_ROLE_STREAM) == 0, "f1b: open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "f1b: START");
    pump_steps(6u); /* 1500 ms with no frame */
    px.net_room_on = 1;
    px.net_room_conn = g_s.conn;
    px.net_room = 0;
    poke(600u);
    tick(100);
    expect(stream_step(&g_c) == 0 && g_st.state == STREAM_SENDING && g_st.tx_off == 0u && g_st.n_drop_refused == 0u,
           "f1b: a late first frame is held, refused less than 2 s ago");
    for (k = 0; k < 20 && rc == 0 && stream_running(&g_c); k++) {
        tick(250);
        rc = stream_pump(&g_c, &g_s);
    }
    expect(rc == 1 && !stream_running(&g_c), "f1b: the stop closes the link");
    expect((g_st.note_detail >> 24) == STREAM_WHY_REFUSED, "f1b: the reason is REFUSED, not SILENT");
    expect(find_note(g_f, collect(g_f, 8), &code, &detail) < 0, "f1b: no note was sent");
    expect(!g_arena_used && g_st.state == STREAM_IDLE, "f1c: the held frame is freed, the state is IDLE");
    px.net_room_on = 0;
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1 && r.h.type == PT_OK, "f1c: a new START is accepted");
    poke(700u);
    tick(100);
    (void)stream_step(&g_c);
    cnt = collect(g_f, 8);
    expect(cnt >= 1 && g_st.n_real >= 1u, "f1c: and it sends a frame");
}

/* F2: a pump gap moves the no-frame base forward by its length; two gaps in a row on a dead stream still stop it once 3 s of
 * pumped time have passed without a frame. */
static void test_two_gaps_do_not_restart(void)
{
    RFrame r;
    int closed = 0;
    int k;
    int stopped_at = -1;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    expect(world(MCP_ROLE_STREAM) == 0, "f2: open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "f2: START");
    pump_steps(8u); /* 2000 ms of silence */
    tick(1500);
    expect(stream_pump(&g_c, &g_s) == 0 && stream_running(&g_c), "f2: gap one: running, 2000 ms of silence still counted");
    pump_steps(1u);
    tick(1000);
    expect(stream_pump(&g_c, &g_s) == 0 && stream_running(&g_c), "f2: gap two: running");
    for (k = 1; k <= 8 && stopped_at < 0; k++) {
        tick(250);
        (void)stream_pump(&g_c, &g_s);
        if (!stream_running(&g_c)) {
            stopped_at = k;
        }
    }
    expect(stopped_at > 0 && stopped_at <= 4, "f2: the dead stream stops within 1 s of pumped time after the second gap");
}

/* L1: a frame kept after a refused first byte (SENDING, nothing on the wire) is freed by a stop, not kept to be sent later. */
static void test_stop_frees_unsent_frame(void)
{
    RFrame r;
    int closed = 0;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    expect(world(MCP_ROLE_STREAM) == 0, "l1: open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "l1: START");
    px.net_room_on = 1;
    px.net_room_conn = g_s.conn;
    px.net_room = 0;
    tick(100);
    expect(stream_step(&g_c) == 0 && g_st.state == STREAM_SENDING && g_st.tx_off == 0u, "l1: first byte refused, the frame is kept");
    stream_stop(&g_c);
    expect(!g_arena_used && stream_quiesced(&g_c), "l1: the stop frees the frame that never left");
    px.net_room_on = 0;
    tick(5);
    (void)stream_step(&g_c);
    expect(collect(g_f, 4) == 0, "l1: nothing of it is sent afterwards");
}

/* L2: errors that outnumber every drop count give reason ERRORS, not SILENT. */
static void test_noframe_reason_errors(void)
{
    RFrame r;
    int closed = 0;
    int cnt;
    unsigned code = 0;
    uint32_t detail = 0;
    const uint8_t start[4] = { 1, MJ_Q_MED, 1, 10 };
    expect(world(MCP_ROLE_STREAM) == 0, "l2: open");
    expect(command(CMD_T_STREAM_START, start, 4, &r, &closed) == 1, "l2: START");
    g_st.n_errors += 5u;
    pump_steps(14u);
    cnt = collect(g_f, 4);
    expect(find_note(g_f, cnt, &code, &detail) >= 0 && code == MCP_E_IO && (detail >> 24) == STREAM_WHY_ERRORS, "l2: stopped record IO, reason ERRORS");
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
    test_too_big();
    test_persistent_error();
    test_quiet_and_poll();
    test_menu();
    test_idle();
    test_resumable();
    test_stop_no_note();
    test_stop_while_sending();
    test_slow_network();
    test_held_frame();
    test_mem_stored();
    test_newest_and_pins();
    test_modes();
    test_ring_ticks();
    test_start_busy_jpeg();
    test_skew();
    test_noframe_note();
    test_refused_retry();
    test_refused_stop_closes_at_once();
    test_pump_gap_restarts_count();
    test_refused_stop_with_older_replaced();
    test_refused_late_first_frame();
    test_two_gaps_do_not_restart();
    test_stop_frees_unsent_frame();
    test_noframe_reason_errors();
    printf("test_stream: %lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}
