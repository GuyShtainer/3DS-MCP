/* SPDX-License-Identifier: GPL-3.0-or-later
 * The JPEG SHOT (M8b-2, PLAN 5.5): the reply's image headers for one, two and three screens, quality 0 to 3, scale half, torn from a
 * register change, BUSY (a stream runs, a JPEG SHOT pending), LOW_MEMORY with no byte sent, TOO_BIG with the session still up, the
 * 2 s deadline (an encoder that never comes, and one that is running), a PING while pending, the session gone, and the arenas back
 * on every path. Mask 7: whole, pair and strip give the same JPEG bytes per screen, and the two eyes differ.
 * One thread plays mcp_net and mcp_enc, as the fake console does; the manual clock gives the deadline.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "testmac.h"
#include "../src/core/cmd_stream.h"
#include "../src/core/sha256.h"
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

static Session g_s;
static CmdCtx g_c;
static MacSide g_m;
static StreamCtx g_st;
static uint8_t g_arena[STREAM_OUT_BYTES];
static int g_arena_used;
static int g_arena_refuse;
static uint8_t g_wire[1u << 20];
static RFrame g_f[96];

static uint8_t *arena_take(size_t n)
{
    if (n != STREAM_OUT_BYTES || g_arena_used || g_arena_refuse) {
        return NULL;
    }
    g_arena_used = 1;
    return g_arena;
}

static void arena_give(uint8_t *p)
{
    if (p == g_arena) {
        g_arena_used = 0;
    }
}

static void world(void)
{
    unsigned k;
    g_arena_used = 0;
    g_arena_refuse = 0;
    expect(loop_world(&g_s, &g_c, &g_m, 1) == 0, "open session");
    for (k = 0; k < 3u; k++) {
        (void)px_fake_paint(k);
    }
    stream_init(&g_st, arena_take, arena_give, NULL);
    g_c.stream = &g_st;
    g_c.caps_extra = (1u << 9) | (1u << 10);
}

static void world_3d(void)
{
    world();
    px.regs[0].fmt = 2u | 0x20u;
    px.regs[2].fmt = px.regs[0].fmt;
    (void)px_fake_paint(0);
    (void)px_fake_paint(2);
}

typedef struct {
    int nframes;
    int err;
    uint32_t detail;
    int closed;
    unsigned nscreens;
    ShotHdr hdr[3];
    uint8_t data[1u << 17];
    size_t data_len;
    int ends;
    uint64_t end_total;
    int have_hash;
    uint8_t hash[32];
} Res;

static Res g_r;

static int arenas_back(void)
{
    return g_arena_used == 0 && px.arena_live == 0 && g_c.sjpeg.state == SJ_IDLE && g_c.sjpeg.out == NULL &&
           g_c.sjpeg.snap == NULL && g_c.link.send_active == 0u && shot_jpeg_quiesced(&g_c);
}

/* What the console has sent so far, parsed into g_r. */
static void take_reply(Res *r)
{
    size_t w = 0;
    int i;
    while (px_loop_pending(g_s.conn) > 0u && w < sizeof g_wire) {
        w += px_loop_take(g_s.conn, g_wire + w, sizeof g_wire - w);
    }
    r->nframes = (w == 0u) ? 0 : mac_parse(&g_m, g_wire, w, g_f, 96);
    if (r->nframes < 1) {
        return;
    }
    if (g_f[0].h.type == PT_ERR) {
        r->err = (int)rd_u16(g_f[0].p);
        r->detail = (g_f[0].h.len >= 6u) ? rd_u32(g_f[0].p + 2) : 0u;
        return;
    }
    expect(g_f[0].h.type == PT_OK, "the first frame is OK or ERR");
    r->nscreens = g_f[0].h.len / SHOT_HDR_LEN;
    for (i = 0; (unsigned)i < r->nscreens && i < 3; i++) {
        (void)shot_hdr_decode(g_f[0].p + (size_t)i * SHOT_HDR_LEN, &r->hdr[i]);
    }
    for (i = 1; i < r->nframes; i++) {
        if (g_f[i].h.type == PT_DATA) {
            if (r->data_len + g_f[i].h.len <= sizeof r->data) {
                memcpy(r->data + r->data_len, g_f[i].p, g_f[i].h.len);
            }
            r->data_len += g_f[i].h.len;
        } else if (g_f[i].h.type == PT_END) {
            r->ends++;
            r->end_total = rd_u64(g_f[i].p);
            if ((g_f[i].h.flags & SHOT_END_HASH) != 0u && g_f[i].h.len == 40u) {
                r->have_hash = 1;
                memcpy(r->hash, g_f[i].p + 8, 32u);
            }
        }
    }
}

/* Feed a JPEG SHOT and let the core take it: the request only (the job is posted, nothing encoded). */
static void post(unsigned scr, unsigned q, unsigned scale, uint16_t flags, Res *r)
{
    uint8_t req[4];
    int closed = 0;
    size_t w;
    memset(r, 0, sizeof *r);
    req[0] = (uint8_t)scr; req[1] = 1; req[2] = (uint8_t)q; req[3] = (uint8_t)scale;
    expect(mac_feed(&g_m, g_s.conn, CMD_T_SHOT, flags, req, 4) == 0, "feed SHOT");
    w = pump_drain(&g_s, &closed, g_wire, sizeof g_wire);
    r->closed = closed;
    if (w != 0u) { /* an immediate refusal */
        r->nframes = mac_parse(&g_m, g_wire, w, g_f, 96);
        if (r->nframes >= 1 && g_f[0].h.type == PT_ERR) {
            r->err = (int)rd_u16(g_f[0].p);
            r->detail = rd_u32(g_f[0].p + 2);
        }
    }
}

/* mcp_enc then mcp_net, until the job is gone. */
static void finish(Res *r)
{
    int i;
    for (i = 0; i < 8 && g_c.sjpeg.state != SJ_IDLE; i++) {
        if (shot_jpeg_want(&g_c)) {
            (void)shot_jpeg_encode(&g_c);
        }
        if (shot_jpeg_pump(&g_c, &g_s) != 0) {
            r->closed = 1;
        }
        shot_jpeg_pump(&g_c, NULL);
    }
    take_reply(r);
}

static void jshot(unsigned scr, unsigned q, unsigned scale, uint16_t flags, Res *r)
{
    post(scr, q, scale, flags, r);
    if (r->err == 0) {
        finish(r);
    }
}

static int jpeg_ok(const uint8_t *p, uint32_t n)
{
    return n > 4u && p[0] == 0xFF && p[1] == 0xD8 && p[n - 2] == 0xFF && p[n - 1] == 0xD9;
}

static int ping_ok(void)
{
    int closed = 0;
    size_t w;
    RFrame f[2];
    (void)mac_feed(&g_m, g_s.conn, PT_PING, 0, NULL, 0);
    w = pump_drain(&g_s, &closed, g_wire, sizeof g_wire);
    {
        int nf = mac_parse(&g_m, g_wire, w, f, 2);
        return !closed && nf == 1 && f[0].h.type == PT_OK;
    }
}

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

static const uint8_t *screen_jpeg(const Res *r, unsigned screen, uint32_t *len)
{
    unsigned i;
    size_t off = 0;
    for (i = 0; i < r->nscreens; i++) {
        if (r->hdr[i].screen == screen) {
            *len = r->hdr[i].bytes;
            return r->data + off;
        }
        off += r->hdr[i].bytes;
    }
    *len = 0;
    return NULL;
}

static void test_headers(void)
{
    Res *r = &g_r;
    uint32_t size[4];
    unsigned q;
    world();
    for (q = 0; q < 4u; q++) {
        jshot(1, q, 1, 0, r);
        expect(r->nscreens == 1u && r->hdr[0].screen == 0 && r->hdr[0].format == 16u && r->hdr[0].stride == 0u &&
                   r->hdr[0].pixels == 240u && r->hdr[0].lines == 400u && r->hdr[0].flags == 0u,
               "one screen: a JPEG header of the stored size, stride 0, no flags (whole)");
        expect(r->hdr[0].bytes > 100u && r->hdr[0].bytes <= STREAM_PAYLOAD_MAX && r->data_len == r->hdr[0].bytes &&
                   jpeg_ok(r->data, r->hdr[0].bytes),
               "the DATA bytes are one JPEG of the length the header says");
        expect(r->ends == 1 && r->end_total == r->data_len && r->hdr[0].tick != 0u, "END agrees, tick set");
        expect(arenas_back(), "both arenas given back");
        size[q] = r->hdr[0].bytes;
    }
    expect(size[0] < size[3], "quality 0 is smaller than quality 3");
    jshot(3, 2, 1, 0, r);
    expect(r->nscreens == 2u && r->hdr[0].screen == 0 && r->hdr[1].screen == 1 && r->hdr[1].lines == 320u &&
               r->data_len == (size_t)r->hdr[0].bytes + r->hdr[1].bytes && r->ends == 1 &&
               jpeg_ok(r->data, r->hdr[0].bytes) && jpeg_ok(r->data + r->hdr[0].bytes, r->hdr[1].bytes),
           "two screens: top then bottom, both lengths real, back to back");
    expect(arenas_back() && px.arena_takes > 0u, "arenas back after two screens");
    jshot(1, 1, 2, 0, r);
    expect(r->nscreens == 1u && r->hdr[0].pixels == 120u && r->hdr[0].lines == 200u && (r->hdr[0].flags & SHOT_F_HALF) != 0u &&
               jpeg_ok(r->data, r->hdr[0].bytes),
           "scale half: half the pixels and lines, the half flag");
    jshot(1, 3, 2, 0, r);
    expect(r->hdr[0].pixels == 120u && r->hdr[0].bytes < size[3], "half size at best is smaller than full size");
    {
        Sha256Ctx sc;
        uint8_t d[32];
        jshot(1, 0, 1, SHOT_END_HASH, r);
        sha256_init(&sc);
        (void)sha256_update(&sc, r->data, r->data_len);
        (void)sha256_final(&sc, d);
        expect(r->have_hash && memcmp(d, r->hash, 32u) == 0, "hashed END carries SHA-256 of the DATA bytes");
    }
}

static void test_refusals(void)
{
    Res *r = &g_r;
    world();
    post(1, 4, 1, 0, r);
    expect(r->closed && r->err == MCP_E_BAD_FRAME, "quality 4 is BAD_FRAME and closes");
    world();
    post(1, 0, 3, 0, r);
    expect(r->closed && r->err == MCP_E_BAD_FRAME, "scale 3 is BAD_FRAME and closes");
    world();
    g_c.stream = NULL;
    post(1, 0, 1, 0, r);
    expect(!r->closed && r->err == MCP_E_UNSUPPORTED, "no stream core: JPEG is UNSUPPORTED");
    /* BUSY: a stream runs */
    world();
    g_st.running = 1;
    post(1, 0, 1, 0, r);
    expect(!r->closed && r->err == MCP_E_BUSY && r->detail == SHOT_BUSY_STREAM && g_arena_used == 0 && px.arena_takes == 0u,
           "a stream runs: BUSY 1, nothing taken");
    g_st.running = 0;
    /* BUSY: a JPEG SHOT is pending; PING answers meanwhile; a stream START is BUSY too */
    world();
    post(3, 1, 1, 0, r);
    expect(r->err == 0 && g_c.sjpeg.state == SJ_POSTED && g_c.link.send_active == 1u && g_arena_used == 1,
           "posted: nothing sent yet, HOLD_SEND counted, the output arena held");
    expect(ping_ok(), "a PING is answered while the encode is pending");
    post(1, 0, 1, 0, r);
    expect(!r->closed && r->err == MCP_E_BUSY && r->detail == CMD_T_SHOT,
           "a second JPEG SHOT on the same connection: BUSY from the one-command rule (F4; detail = the command type)");
    g_c.sjpeg.sess_serial = 0u; /* as if another connection owned the job: the SHOT's own test answers BUSY 2 */
    post(1, 0, 1, 0, r);
    expect(!r->closed && r->err == MCP_E_BUSY && r->detail == SHOT_BUSY_JPEG, "a JPEG SHOT while another connection's is pending: BUSY 2");
    g_c.sjpeg.sess_serial = g_s.serial;
    /* STREAM_START is refused BUSY by do_start's own test of sjpeg.state (it runs on the stream role, which this control
     * session is not; the stream-side refusal is covered by test_stream's busy cases) */
    memset(r, 0, sizeof *r);
    finish(r);
    expect(r->err == 0 && r->nscreens == 2u && r->ends == 1 && arenas_back(), "the pending job finishes and answers");
    /* LOW_MEMORY: the output arena refused, no byte sent, the snapshot arena never taken */
    world();
    g_arena_refuse = 1;
    post(1, 0, 1, 0, r);
    expect(!r->closed && r->err == MCP_E_LOW_MEMORY && r->detail == SHOT_LOWMEM_ARENA && r->nframes == 1 && px.arena_takes == 0u &&
               arenas_back(),
           "output arena refused: LOW_MEMORY, one ERR frame, no snapshot arena taken");
    expect(ping_ok(), "the session is still up");
    world();
    px.free_bytes[PLAT_REGION_SYSTEM] = 1024u * 1024u + STREAM_OUT_BYTES - 1u;
    post(1, 0, 1, 0, r);
    expect(r->err == MCP_E_LOW_MEMORY && r->detail == SHOT_LOWMEM_FLOOR && arenas_back(), "free memory under the floor: LOW_MEMORY 0");
    world();
    px.menu_open = 1;
    post(1, 0, 1, 0, r);
    expect(r->err == MCP_E_LOW_MEMORY && arenas_back(), "menu open: no new arena, LOW_MEMORY");
    /* a snapshot arena refused: the job still works, from the live strips */
    world();
    px.arena_fail = 3;
    jshot(3, 0, 1, 0, r);
    expect(r->err == 0 && r->nscreens == 2u && (r->hdr[0].flags & SHOT_F_STRIP) != 0u && jpeg_ok(r->data, r->hdr[0].bytes) &&
               arenas_back(),
           "no snapshot arena: strip mode, flagged strip, arenas back");
}

static void test_too_big(void)
{
    Res *r = &g_r;
    world();
    fill_noise();
    jshot(3, 3, 1, 0, r);
    expect(!r->closed && r->err == MCP_E_TOO_BIG && r->nframes == 1 && arenas_back(),
           "two noise screens at best overflow 65,512 B: TOO_BIG, one ERR frame, nothing sent before it");
    expect(ping_ok(), "the session is still open after TOO_BIG");
    jshot(1, 0, 2, 0, r);
    expect(r->err == 0 && r->nscreens == 1u && r->hdr[0].bytes > 100u && r->hdr[0].bytes <= STREAM_PAYLOAD_MAX &&
               jpeg_ok(r->data, r->hdr[0].bytes) && arenas_back(),
           "a smaller ask (one screen, quality 0, half) on the same session is OK within the cap");
    world();
    g_st.payload_cap = 2000u; /* a pattern picture that does not fit 2,000 bytes */
    jshot(3, 3, 1, 0, r);
    expect(r->err == MCP_E_TOO_BIG && arenas_back(), "the cap is the stream's payload_cap");
}

static void test_deadline(void)
{
    Res *r = &g_r;
    world();
    post(1, 0, 1, 0, r); /* posted; mcp_enc never comes */
    expect(r->err == 0 && g_c.sjpeg.state == SJ_POSTED, "posted");
    px.now_ms += SHOT_JPEG_DEADLINE_MS - 1u;
    expect(shot_jpeg_pump(&g_c, &g_s) == 0, "pump inside the deadline: nothing");
    take_reply(r);
    expect(r->nframes == 0, "no byte sent yet");
    px.now_ms += 1u;
    expect(shot_jpeg_pump(&g_c, &g_s) == 0, "pump at the deadline");
    take_reply(r);
    expect(r->nframes == 1 && r->err == MCP_E_IO && !r->closed, "the deadline answers ERR IO, nothing else sent");
    expect(arenas_back(), "both arenas back at once (the encoder never held the job)");
    expect(ping_ok(), "the session is still up");
    (void)shot_jpeg_encode(&g_c); /* the late encoder finds nothing */
    jshot(1, 0, 1, 0, r);
    expect(r->err == 0 && r->ends == 1, "a SHOT after the deadline works");
}

static unsigned long g_hook_n;
static int g_hook_deadline;
static void hook_deadline_midway(unsigned long idx)
{
    (void)idx;
    g_hook_n++;
    if (g_hook_n == 3u && g_hook_deadline) {
        px.now_ms += SHOT_JPEG_DEADLINE_MS + 5u;
        (void)shot_jpeg_pump(&g_c, &g_s); /* mcp_net notices the deadline while mcp_enc is inside its encode */
    }
}

static void test_deadline_running(void)
{
    Res *r = &g_r;
    world();
    px.arena_fail = 3; /* strip: the encoder reads the live screen, so the hook runs inside the encode */
    g_hook_n = 0;
    g_hook_deadline = 1;
    px.hook = hook_deadline_midway;
    post(1, 0, 1, 0, r);
    expect(r->err == 0, "posted");
    (void)shot_jpeg_encode(&g_c);
    px.hook = NULL;
    take_reply(r);
    expect(r->nframes == 1 && r->err == MCP_E_IO, "the deadline while encoding: ERR IO, nothing else sent");
    expect(g_c.sjpeg.state == SJ_DONE && g_c.sjpeg.abort && g_arena_used == 1, "the arenas are held until the encoder lets go");
    expect(g_c.sjpeg.sess != NULL || g_c.sjpeg.state != SJ_IDLE, "still BUSY for a new SHOT");
    shot_jpeg_pump(&g_c, NULL);
    expect(arenas_back(), "after the encoder let go: both arenas back");
    g_hook_deadline = 0;
    jshot(1, 0, 1, 0, r);
    expect(r->err == 0 && r->ends == 1, "a SHOT afterwards works");
}

static int g_hook_gone;
static unsigned g_gone_state;
static int g_gone_abort;
static void hook_gone_midway(unsigned long idx)
{
    (void)idx;
    g_hook_n++;
    if (g_hook_n == 3u && g_hook_gone) {
        g_gone_state = g_c.sjpeg.state;
        cmd_session_gone(&g_s); /* the connection ends while mcp_enc is inside its encode */
        g_gone_abort = g_c.sjpeg.abort;
    }
}

static void test_gone(void)
{
    Res *r = &g_r;
    world();
    post(3, 0, 1, 0, r);
    expect(g_c.sjpeg.state == SJ_POSTED, "posted");
    cmd_session_gone(&g_s);
    expect(arenas_back(), "session gone while pending: arenas back, HOLD_SEND cleared");
    /* F6 (S2): gone while the encoder really runs (strip mode: the hook fires inside the encode). The state is RUNNING because
     * shot_jpeg_encode put it there; when it returns, the arenas are back with no pump and no sweep. */
    world();
    px.arena_fail = 3;
    g_hook_n = 0;
    g_hook_gone = 1;
    px.hook = hook_gone_midway;
    post(1, 0, 1, 0, r);
    expect(r->err == 0 && g_c.sjpeg.state == SJ_POSTED, "posted");
    (void)shot_jpeg_encode(&g_c);
    px.hook = NULL;
    g_hook_gone = 0;
    expect(g_gone_state == SJ_RUNNING && g_gone_abort, "the session went while the state was RUNNING: abort raised");
    expect(arenas_back(), "the encoder gave both arenas back itself: no pump, no sweep, send_active 0");
    take_reply(r);
    expect(r->nframes == 0, "nothing was sent to the gone session");
    /* S1: a job left DONE with abort (the deadline fired while it ran) is not quiet until one sweep */
    world();
    px.arena_fail = 3;
    g_hook_n = 0;
    g_hook_deadline = 1;
    px.hook = hook_deadline_midway;
    post(1, 0, 1, 0, r);
    (void)shot_jpeg_encode(&g_c);
    px.hook = NULL;
    g_hook_deadline = 0;
    expect(!shot_jpeg_quiesced(&g_c), "DONE with abort: not quiet before the sweep");
    shot_jpeg_pump(&g_c, NULL);
    expect(shot_jpeg_quiesced(&g_c) && arenas_back(), "one sweep: quiet, arenas back (what McpStream_Detach loops on)");
}

/* F2: the console-side record of a JPEG SHOT (selftest builds): mode follows the rung, the encode phase is real, the phases
 * add up to the total. */
static void test_record(void)
{
    Res *r = &g_r;
    unsigned long sum;
    long diff;
    unsigned p;
    world();
    jshot(3, 1, 1, 0, r);
    expect(r->err == 0 && r->nscreens == 2u, "two screens");
    sum = 0;
    for (p = 0; p < ST_PHASES; p++) {
        sum += st_phase((StPhase)p);
    }
    diff = (long)sum - (long)st_total();
    expect(st_phase(ST_ENCODE) > 0u && st_phase(ST_COPY) > 0u && st_phase(ST_ARENA) > 0u && st_phase(ST_SEND) > 0u,
           "the record has arena, copy, encode and send phases");
    expect(st_total() > 0u && diff >= -1 && diff <= 1, "the phases add up to the total");
    expect(!st_recording(), "the record is closed after the END");
    world();
    jshot(3, 1, 1, 0, r);
    {
        uint8_t ser[ST_SER_MAX];
        expect(st_serialize(ser, sizeof ser) != 0u && ser[1] == SHOT_WHOLE && ser[3] == 2u, "whole rung: mode WHOLE, two screens");
    }
    world();
    px.arena_fail = 3;
    jshot(3, 1, 1, 0, r);
    {
        uint8_t ser[ST_SER_MAX];
        expect(st_serialize(ser, sizeof ser) != 0u && ser[1] == SHOT_STRIP && st_phase(ST_ENCODE) > 0u,
               "strip rung: mode STRIP, encode phase real");
    }
    world_3d();
    px.arena_fail = 1;
    jshot(7, 1, 1, 0, r);
    {
        uint8_t ser[ST_SER_MAX];
        expect(r->err == 0 && st_serialize(ser, sizeof ser) != 0u && ser[1] == SHOT_SPLIT && ser[3] == 3u && st_phase(ST_COPY) > 0u,
               "pair rung: mode SPLIT, three screens");
    }
}

/* F4 (S4): while a JPEG SHOT is pending, a raw SHOT is refused BUSY (the one-command rule), a PING is answered at once, and the
 * JPEG's reply comes first. */
static void test_outstanding(void)
{
    Res *r = &g_r;
    uint8_t req[4] = { 1, 0, 0, 0 }; /* a raw SHOT of the top screen */
    int closed = 0;
    size_t w;
    RFrame f[2];
    world();
    post(3, 1, 1, 0, r);
    expect(r->err == 0 && g_c.sjpeg.state == SJ_POSTED && cmd_outstanding(&g_s), "a pending JPEG SHOT is outstanding");
    expect(ping_ok(), "a PING is answered at once");
    expect(mac_feed(&g_m, g_s.conn, CMD_T_SHOT, 0, req, 4) == 0, "feed a raw SHOT");
    w = pump_drain(&g_s, &closed, g_wire, sizeof g_wire);
    expect(mac_parse(&g_m, g_wire, w, f, 2) == 1 && f[0].h.type == PT_ERR && rd_u16(f[0].p) == MCP_E_BUSY && !closed,
           "a raw SHOT meanwhile: ERR BUSY, the connection stays");
    memset(r, 0, sizeof *r);
    finish(r);
    expect(r->err == 0 && r->nscreens == 2u && r->ends == 1 && r->hdr[0].format == 16u && !cmd_outstanding(&g_s) && arenas_back(),
           "the JPEG's own reply came first and in full; nothing is outstanding after");
    jshot(1, 0, 1, 0, r);
    expect(r->err == 0 && r->ends == 1, "the next command works");
}

static void test_eyes(void)
{
    static Res whole, pair, strip;
    uint32_t la, lb, lc, ld;
    const uint8_t *a;
    const uint8_t *b;
    unsigned id;
    world_3d();
    jshot(7, 2, 1, 0, &whole);
    expect(whole.err == 0 && whole.nscreens == 3u && whole.hdr[0].screen == 0 && whole.hdr[1].screen == 1 &&
               whole.hdr[2].screen == 2 && (whole.hdr[0].flags & SHOT_F_3D) != 0u && (whole.hdr[0].flags & SHOT_F_SPLIT) == 0u,
           "mask 7 in 3D, whole: left, bottom, right in one output");
    expect(arenas_back(), "arenas back");
    a = screen_jpeg(&whole, 0, &la);
    b = screen_jpeg(&whole, 2, &lb);
    expect(a != NULL && b != NULL && jpeg_ok(a, la) && jpeg_ok(b, lb) && (la != lb || memcmp(a, b, la) != 0),
           "the left and right eye pictures differ");
    world_3d();
    px.arena_fail = 1; /* whole refused: the eyes together as one group, then the bottom */
    jshot(7, 2, 1, 0, &pair);
    expect(pair.err == 0 && pair.nscreens == 3u && pair.hdr[0].screen == 0 && pair.hdr[1].screen == 2 && pair.hdr[2].screen == 1 &&
               (pair.hdr[0].flags & SHOT_F_SPLIT) != 0u,
           "pair: groups in capture order left, right, bottom, flagged split");
    expect(arenas_back(), "pair: arenas back");
    world_3d();
    px.arena_fail = 3;
    jshot(7, 2, 1, 0, &strip);
    expect(strip.err == 0 && strip.nscreens == 3u && (strip.hdr[0].flags & SHOT_F_STRIP) != 0u, "strip: all three, flagged strip");
    expect(arenas_back(), "strip: arenas back");
    for (id = 0; id < 3u; id++) {
        a = screen_jpeg(&whole, id, &la);
        b = screen_jpeg(&pair, id, &lb);
        la = (a == NULL) ? 0u : la;
        {
            const uint8_t *c = screen_jpeg(&strip, id, &lc);
            ld = lb;
            expect(a != NULL && b != NULL && c != NULL && la == ld && la == lc && memcmp(a, b, la) == 0 && memcmp(a, c, la) == 0,
                   "whole, pair and strip give the same JPEG bytes for each screen");
        }
    }
    /* the right eye alone with the top (mask 5), and 2D leaves it out */
    world_3d();
    jshot(5, 1, 1, 0, &whole);
    expect(whole.nscreens == 2u && whole.hdr[0].screen == 0 && whole.hdr[1].screen == 2, "mask 5: left and right eye");
    world();
    jshot(7, 1, 1, 0, &whole);
    expect(whole.nscreens == 2u && whole.hdr[1].screen == 1, "2D: mask 7 sends no right eye");
    /* mask 7 overflowing the output is TOO_BIG, the session stays up */
    world_3d();
    fill_noise();
    jshot(7, 3, 1, 0, &whole);
    expect(whole.err == MCP_E_TOO_BIG && arenas_back() && ping_ok(), "mask 7 overflow: TOO_BIG, session up, arenas back");
}

static void hook_once(unsigned long idx)
{
    (void)idx;
    g_hook_n++;
    if (g_hook_n == 12u) {
        px.regs[0].sel ^= 1u;
    }
}

static void hook_always(unsigned long idx)
{
    (void)idx;
    g_hook_n++;
    if (g_hook_n % 12u == 0u) {
        px.regs[0].sel ^= 1u;
    }
}

static void test_torn(void)
{
    Res *r = &g_r;
    world();
    g_hook_n = 0;
    px.hook = hook_once;
    jshot(1, 0, 1, 0, r);
    px.hook = NULL;
    expect(r->err == 0 && (r->hdr[0].flags & SHOT_F_TORN) == 0u, "one register change during the snapshot: copied again, clean");
    world();
    g_hook_n = 0;
    px.hook = hook_always;
    jshot(1, 0, 1, 0, r);
    px.hook = NULL;
    expect(r->err == 0 && (r->hdr[0].flags & SHOT_F_TORN) != 0u && jpeg_ok(r->data, r->hdr[0].bytes),
           "a change on every copy: torn flagged, still delivered");
    world();
    px.arena_fail = 3;
    g_hook_n = 0;
    px.hook = hook_once;
    jshot(1, 0, 1, 0, r);
    px.hook = NULL;
    expect(r->err == 0 && (r->hdr[0].flags & (SHOT_F_TORN | SHOT_F_STRIP)) == (SHOT_F_TORN | SHOT_F_STRIP),
           "strip: the change is seen after the encode and flagged torn");
}

int main(void)
{
    test_headers();
    test_refusals();
    test_too_big();
    test_deadline();
    test_deadline_running();
    test_gone();
    test_record();
    test_outstanding();
    test_eyes();
    test_torn();
    printf("test_shot_jpeg: %lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}
