/* SPDX-License-Identifier: GPL-3.0-or-later
 * session.c, cmd.c, cmd_sys.c over the in-memory loopback of plat_posix.c: the hand-written byte vectors of
 * tests/link/vectors (HELLO .. SHOT request, answered byte for byte), decode and re-encode of each, every refusal of
 * PROTOCOL.md sections 2, 3 and 5 that this build has, the 5 s and 60 s limits (manual clock), fragmented and batched
 * input, roles, PING and STATUS.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "testmac.h"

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
static uint8_t g_out[2048];

/* Reset the world; paired = 1 gives the console the key K. No session traffic yet. */
static void fresh(int paired)
{
    px_fake_reset();
    px.manual_time = 1;
    px.have_key = paired;
    tm_key(px.key);
    cmd_init(&g_c, 3u, 17u, 1024u * 1024u, px.now_ms);
    g_c.allow_no_journal = 1; /* S7: these tests run S commands without a journal */
    g_c.mem_hold_ms = 0u;     /* the hold before the first memory read has its own test */
    session_init(&g_s, PX_LOOP_BASE, &g_c);
    mac_init(&g_m);
}

static int exchange(uint8_t type, uint16_t flags, const uint8_t *p, size_t n, RFrame *f, int max, int *closed)
{
    size_t got;
    *closed = 0;
    expect(mac_feed(&g_m, g_s.conn, type, flags, p, n) == 0, "feed");
    got = pump_drain(&g_s, closed, g_out, sizeof g_out);
    if (got == 0u) {
        return 0;
    }
    return mac_parse(&g_m, g_out, got, f, (size_t)max);
}

static unsigned err_code(const RFrame *f)
{
    return (f->h.type == PT_ERR && f->h.len == 6u) ? rd_u16(f->p) : 0u;
}

static void open_ok(unsigned role)
{
    int step = 0;
    fresh(1);
    expect(loop_open(&g_s, &g_m, role, &step) == 0, "handshake");
}

static void test_vectors(void)
{
    static uint8_t v[1024];
    static uint8_t want[1024];
    uint8_t sess[32];
    size_t n;
    size_t w;
    int closed = 0;
    HmacCtx c;
    uint8_t k[32];
    fresh(1);
    g_c.caps_extra = 0u; /* hello_r.hex is the bare M1s hello (capability bits 0 and 1); cmd_init now adds bits 2 and 11 */
    px_random_queue(TM_NC, 16u);
    n = load_vec("hello.hex", v, sizeof v);
    expect(n == 17u, "hello.hex is 17 bytes");
    px_loop_feed(g_s.conn, v, n);
    w = pump_drain(&g_s, &closed, g_out, sizeof g_out);
    n = load_vec("hello_r.hex", want, sizeof want);
    expect(n == 47u && w == n && memcmp(g_out, want, n) == 0, "HELLO answered with hello_r.hex byte for byte");
    n = load_vec("auth.hex", v, sizeof v);
    expect(n == 65u, "auth.hex is 65 bytes");
    px_loop_feed(g_s.conn, v, n);
    w = pump_drain(&g_s, &closed, g_out, sizeof g_out);
    n = load_vec("auth_r.hex", want, sizeof want);
    expect(n == 48u && w == n && memcmp(g_out, want, n) == 0 && !closed, "AUTH answered with auth_r.hex byte for byte");
    n = load_vec("ping.hex", v, sizeof v);
    expect(n == 24u, "ping.hex is 24 bytes");
    px_loop_feed(g_s.conn, v, n);
    w = pump_drain(&g_s, &closed, g_out, sizeof g_out);
    n = load_vec("ok_ping.hex", want, sizeof want);
    expect(n == 24u && w == n && memcmp(g_out, want, n) == 0 && !closed, "PING answered with ok_ping.hex byte for byte");
    /* STATUS and SHOT requests of the vector files are accepted (their answers are checked in the other tests) */
    n = load_vec("status_req.hex", v, sizeof v);
    px_loop_feed(g_s.conn, v, n);
    w = pump_drain(&g_s, &closed, g_out, sizeof g_out);
    expect(w == 16u + CMD_STATUS_LEN + 8u && g_out[3] == PT_OK && !closed, "status_req.hex answered with an OK of 72 bytes");
    n = load_vec("shot_req.hex", v, sizeof v);
    px_loop_feed(g_s.conn, v, n);
    w = pump_drain(&g_s, &closed, g_out, 1u);
    expect(!closed && px_loop_pending(g_s.conn) > 0u, "shot_req.hex accepted, data follows");
    (void)w;
    /* the session key the vectors imply */
    tm_key(k);
    (void)hmac_init(&c, k, 32u);
    (void)hmac_update(&c, (const uint8_t *)"M3-sess-v1", 10u);
    (void)hmac_update(&c, TM_NC, 16u);
    (void)hmac_update(&c, TM_NM, 16u);
    (void)hmac_final(&c, sess);
    expect(memcmp(sess, g_s.key, 32u) == 0, "the console derived the session key the vectors use");
}

static void roundtrip_one(const char *name, uint8_t sender_dir, int keyed, const uint8_t *key)
{
    static uint8_t v[1024];
    static uint8_t again[1024];
    ProtoHeader h;
    const uint8_t *p = NULL;
    size_t used = 0;
    size_t w = 0;
    ProtoSeq rx;
    ProtoSeq tx;
    size_t n = load_vec(name, v, sizeof v);
    expect(n >= 16u, name);
    if (n < 16u) {
        return;
    }
    proto_seq_init(&rx);
    rx.next = (uint64_t)v[4];
    expect(proto_decode(v, n, sender_dir, keyed ? key : NULL, &rx, &h, &p, &used) == PROTO_OK && used == n, name);
    proto_seq_init(&tx);
    tx.next = (uint64_t)v[4];
    expect(proto_encode(again, sizeof again, &w, sender_dir, keyed ? key : NULL, &tx, &h, p) == PROTO_OK && w == n &&
               memcmp(again, v, n) == 0,
           "re-encode equals the vector");
}

static void test_vector_roundtrip(void)
{
    uint8_t k[32];
    uint8_t sess[32];
    HmacCtx c;
    tm_key(k);
    (void)hmac_init(&c, k, 32u);
    (void)hmac_update(&c, (const uint8_t *)"M3-sess-v1", 10u);
    (void)hmac_update(&c, TM_NC, 16u);
    (void)hmac_update(&c, TM_NM, 16u);
    (void)hmac_final(&c, sess);
    roundtrip_one("hello.hex", PROTO_DIR_MAC, 0, NULL);
    roundtrip_one("hello_r.hex", PROTO_DIR_CONSOLE, 0, NULL);
    roundtrip_one("auth.hex", PROTO_DIR_MAC, 0, NULL);
    roundtrip_one("auth_r.hex", PROTO_DIR_CONSOLE, 0, NULL);
    roundtrip_one("ping.hex", PROTO_DIR_MAC, 1, sess);
    roundtrip_one("ok_ping.hex", PROTO_DIR_CONSOLE, 1, sess);
    roundtrip_one("status_req.hex", PROTO_DIR_MAC, 1, sess);
    roundtrip_one("shot_req.hex", PROTO_DIR_MAC, 1, sess);
}

static void test_hello_auth_refusals(void)
{
    RFrame f[4];
    int closed;
    uint8_t hello = 3;
    uint8_t auth[49];
    int n;
    /* HELLO_R says paired = 0 with no key; AUTH then answers NOT_PAIRED and the connection stays; PAIR_BEGIN UNSUPPORTED */
    fresh(0);
    n = exchange(PT_HELLO, 0, &hello, 1, f, 4, &closed);
    expect(n == 1 && f[0].h.type == PT_HELLO_R && (rd_u16(f[0].p + 9) & MCP_SF_PAIRED) == 0u, "no key: paired flag clear");
    memset(auth, 0, sizeof auth);
    auth[0] = 1;
    n = exchange(PT_AUTH, 0, auth, sizeof auth, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_NOT_PAIRED && !closed, "AUTH with no key: NOT_PAIRED, connection stays");
    n = exchange(PT_PAIR_BEGIN, 0, TM_NM, 16, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_UNSUPPORTED && !closed, "PAIR_BEGIN: UNSUPPORTED (capability bit 2 is M2)");
    /* wrong HMAC */
    fresh(1);
    n = exchange(PT_HELLO, 0, &hello, 1, f, 4, &closed);
    expect(n == 1 && (rd_u16(f[0].p + 9) & MCP_SF_PAIRED) != 0u, "key present: paired flag set");
    memset(auth, 7, sizeof auth);
    auth[0] = 1;
    n = exchange(PT_AUTH, 0, auth, sizeof auth, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_BAD_AUTH && closed, "wrong HMAC: BAD_AUTH and close");
    /* a role out of range, a short AUTH */
    fresh(1);
    (void)exchange(PT_HELLO, 0, &hello, 1, f, 4, &closed);
    auth[0] = 4;
    n = exchange(PT_AUTH, 0, auth, sizeof auth, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_BAD_FRAME && closed, "role 4: BAD_FRAME and close");
    fresh(1);
    (void)exchange(PT_HELLO, 0, &hello, 1, f, 4, &closed);
    n = exchange(PT_AUTH, 0, auth, 48, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_BAD_FRAME && closed, "AUTH of 48 bytes: BAD_FRAME and close");
    /* AUTH before HELLO; PING before auth; HELLO twice; HELLO of 0 bytes; version 2 */
    fresh(1);
    auth[0] = 1;
    n = exchange(PT_AUTH, 0, auth, sizeof auth, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_BAD_FRAME && closed, "AUTH before HELLO: BAD_FRAME and close");
    fresh(1);
    (void)exchange(PT_HELLO, 0, &hello, 1, f, 4, &closed);
    n = exchange(PT_PING, 0, NULL, 0, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_BAD_FRAME && closed, "PING before auth: BAD_FRAME and close");
    fresh(1);
    (void)exchange(PT_HELLO, 0, &hello, 1, f, 4, &closed);
    n = exchange(PT_HELLO, 0, &hello, 1, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_BAD_FRAME && closed, "second HELLO: BAD_FRAME and close");
    fresh(1);
    n = exchange(PT_HELLO, 0, NULL, 0, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_BAD_FRAME && closed, "HELLO of 0 bytes: BAD_FRAME and close");
    fresh(1);
    hello = 2;
    n = exchange(PT_HELLO, 0, &hello, 1, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_UNSUPPORTED && closed, "HELLO version 2: UNSUPPORTED and close");
}

static void test_frame_refusals(void)
{
    RFrame f[4];
    int closed;
    int n;
    uint8_t bad[32];
    uint8_t raw[PROTO_MAX_FRAME];
    size_t w;
    /* a bad tag */
    open_ok(1);
    w = mac_encode(&g_m, raw, sizeof raw, PT_PING, 0, NULL, 0);
    raw[w - 1] ^= 1;
    px_loop_feed(g_s.conn, raw, w);
    w = pump_drain(&g_s, &closed, g_out, sizeof g_out);
    n = mac_parse(&g_m, g_out, w, f, 4);
    expect(n == 1 && err_code(&f[0]) == MCP_E_BAD_FRAME && closed, "bad tag: BAD_FRAME and close");
    /* a replayed frame (the same seq twice) */
    open_ok(1);
    w = mac_encode(&g_m, raw, sizeof raw, PT_PING, 0, NULL, 0);
    px_loop_feed(g_s.conn, raw, w);
    px_loop_feed(g_s.conn, raw, w);
    w = pump_drain(&g_s, &closed, g_out, sizeof g_out);
    n = mac_parse(&g_m, g_out, w, f, 4);
    expect(n == 2 && f[0].h.type == PT_OK && err_code(&f[1]) == MCP_E_BAD_FRAME && closed, "replay: OK, then BAD_FRAME and close");
    /* the console's own frame played back to it fails the tag (direction byte) */
    open_ok(1);
    {
        static uint8_t ok_ping[64];
        size_t on = load_vec("ok_ping.hex", ok_ping, sizeof ok_ping);
        /* make a console-direction frame with the right seq (2 is wrong here: use a fresh frame of seq 2) */
        ProtoSeq t;
        ProtoHeader h;
        size_t ww = 0;
        proto_seq_init(&t);
        t.next = g_m.tx.next;
        h.type = PT_PING; h.seq = 0; h.len = 0; h.flags = 0;
        expect(on == 24u && proto_encode(raw, sizeof raw, &ww, PROTO_DIR_CONSOLE, g_m.key, &t, &h, NULL) == PROTO_OK, "console-dir frame");
        px_loop_feed(g_s.conn, raw, ww);
        w = pump_drain(&g_s, &closed, g_out, sizeof g_out);
        n = mac_parse(&g_m, g_out, w, f, 4);
        expect(n == 1 && err_code(&f[0]) == MCP_E_BAD_FRAME && closed, "a frame with the console's direction byte: BAD_FRAME and close");
    }
    /* a PING sent without its tag stays unanswered (the console waits for the 8 tag bytes) */
    open_ok(1);
    {
        ProtoSeq t;
        ProtoHeader h;
        size_t ww = 0;
        proto_seq_init(&t);
        t.next = g_m.tx.next;
        h.type = PT_PING; h.seq = 0; h.len = 0; h.flags = 0;
        (void)proto_encode(raw, sizeof raw, &ww, PROTO_DIR_MAC, NULL, &t, &h, NULL);
        closed = 0;
        px_loop_feed(g_s.conn, raw, ww);
        w = pump_drain(&g_s, &closed, g_out, sizeof g_out);
        expect(w == 0u && !closed, "an untagged PING after auth gets no answer");
    }
    /* wrong magic, version, a length over the cap, a DATA from the Mac, a DATA header over the buffer */
    open_ok(1);
    memset(bad, 0, sizeof bad);
    bad[0] = 'X'; bad[1] = '3'; bad[2] = 3; bad[3] = PT_PING;
    px_loop_feed(g_s.conn, bad, 16);
    w = pump_drain(&g_s, &closed, g_out, sizeof g_out);
    expect(closed && w > 0u, "wrong magic closes");
    open_ok(1);
    expect(mac_feed(&g_m, g_s.conn, PT_DATA, 0, TM_NM, 16) == 0, "DATA frame");
    w = pump_drain(&g_s, &closed, g_out, sizeof g_out);
    n = mac_parse(&g_m, g_out, w, f, 4);
    expect(n == 1 && err_code(&f[0]) == MCP_E_BAD_FRAME && closed, "a DATA frame from the Mac: BAD_FRAME and close (no upload yet)");
    open_ok(1);
    memset(bad, 0, sizeof bad);
    bad[0] = 'M'; bad[1] = '3'; bad[2] = 3; bad[3] = PT_PING; bad[4] = (uint8_t)g_m.tx.next; bad[9] = 0x10; /* len 4096 + ... */
    bad[8] = 0x01; /* len = 0x1001 = 4097 for a PING */
    px_loop_feed(g_s.conn, bad, 16);
    w = pump_drain(&g_s, &closed, g_out, sizeof g_out);
    expect(closed && w > 0u, "PING with len 4097 closes");
    open_ok(1);
    memset(bad, 0, sizeof bad);
    bad[0] = 'M'; bad[1] = '3'; bad[2] = 3; bad[3] = PT_DATA; bad[4] = (uint8_t)g_m.tx.next; bad[10] = 1; /* len 65536 */
    px_loop_feed(g_s.conn, bad, 16);
    w = pump_drain(&g_s, &closed, g_out, sizeof g_out);
    expect(closed && w > 0u, "a DATA header of 65,536 bytes closes at once (it can never fit)");
}

static void test_commands(void)
{
    RFrame f[4];
    int closed;
    int n;
    uint8_t b = 0;
    /* unknown type: UNSUPPORTED and the session lives; PING still works; ERR detail = the type */
    open_ok(1);
    n = exchange(0x55, 0, NULL, 0, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_UNSUPPORTED && rd_u32(f[0].p + 2) == 0x55u && !closed, "unknown type 0x55: UNSUPPORTED");
    n = exchange(PT_PING, 0, NULL, 0, f, 4, &closed);
    expect(n == 1 && f[0].h.type == PT_OK && f[0].h.len == 0u && !closed, "PING after an UNSUPPORTED");
    n = exchange(PT_PING, 0, &b, 1, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_BAD_FRAME && closed, "PING with a payload: BAD_FRAME and close");
    open_ok(1); /* M5-1 (question 7): ARM without the platform is UNSUPPORTED, checked in test_arm_off (built without MCP_ARM) */
    n = exchange(0x30, 0, NULL, 0, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_UNSUPPORTED, "FS_LIST (M6a): UNSUPPORTED");
    /* BYE closes without an answer */
    open_ok(1);
    n = exchange(PT_BYE, 0, NULL, 0, f, 4, &closed);
    expect(n == 0 && closed, "BYE closes, no reply");
    /* roles: bulk may PING but not STATUS or SHOT */
    open_ok(2);
    n = exchange(PT_PING, 0, NULL, 0, f, 4, &closed);
    expect(n == 1 && f[0].h.type == PT_OK, "bulk role: PING ok");
    n = exchange(PT_STATUS, 0, NULL, 0, f, 4, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_UNSUPPORTED && !closed, "bulk role: STATUS UNSUPPORTED");
    {
        uint8_t req[4] = { 3, 0, 0, 1 };
        n = exchange(CMD_T_SHOT, 0, req, 4, f, 4, &closed);
        expect(n == 1 && err_code(&f[0]) == MCP_E_UNSUPPORTED && !closed && px.copy_calls == 0u, "bulk role: SHOT UNSUPPORTED, nothing read");
    }
}

/* one STATUS; 1 when its free-memory words are these */
static int status_mem_is(uint32_t sys, uint32_t base, uint32_t app)
{
    RFrame f[2];
    int closed;
    int n = exchange(PT_STATUS, 0, NULL, 0, f, 2, &closed);
    return n == 1 && f[0].h.len == CMD_STATUS_LEN && rd_u32(f[0].p + 34) == sys && rd_u32(f[0].p + 38) == base &&
           rd_u32(f[0].p + 42) == app;
}

/* INSTALL-CRASH-359: STATUS serves a stored value, renewed at most every CMD_MEM_RENEW_MS and never while a job runs. */
static void test_status_stored(void)
{
    unsigned long base_reads = px.region_reads[PLAT_REGION_BASE];
    px.free_bytes[PLAT_REGION_SYSTEM] = 111u;
    px.free_bytes[PLAT_REGION_BASE] = 222u;
    px.free_bytes[PLAT_REGION_APPLICATION] = 333u;
    px.now_ms += CMD_MEM_RENEW_MS - 1u;
    expect(status_mem_is(0xFFFFFFFFu, 777u, 888u), "STATUS inside the renew time: the stored values");
    expect(px.region_reads[PLAT_REGION_BASE] == base_reads, "and nothing read");
    px.now_ms += 1u;
    g_c.job.active = 1u;
    expect(status_mem_is(0xFFFFFFFFu, 777u, 888u) && px.region_reads[PLAT_REGION_BASE] == base_reads,
           "STATUS while a job runs: the stored values, nothing read");
    g_c.job.active = 0u;
    expect(status_mem_is(111u, 222u, 333u) && px.region_reads[PLAT_REGION_BASE] == base_reads + 1u,
           "STATUS past the renew time: read once");
}

/* OPEN-APP L5 and STREAMFIX F5: no free-memory read for CMD_MEM_HOLD_MS after the start, and a value not read yet goes out
 * as 0xFFFFFFFF, never as 0. */
static void test_status_hold(void)
{
    const uint32_t NONE = 0xFFFFFFFFu;
    unsigned long reads;
    open_ok(1);
    cmd_init(&g_c, 3u, 17u, 1024u * 1024u, px.now_ms); /* the command layer as at the start: the hold on */
    px.free_bytes[PLAT_REGION_SYSTEM] = 111u;
    px.free_bytes[PLAT_REGION_BASE] = 222u;
    px.free_bytes[PLAT_REGION_APPLICATION] = 333u;
    reads = px.region_reads[PLAT_REGION_SYSTEM] + px.region_reads[PLAT_REGION_BASE] + px.region_reads[PLAT_REGION_APPLICATION];
    px.now_ms += CMD_MEM_HOLD_MS - 1u;
    cmd_mem_tick(&g_c, px.now_ms);
    expect(status_mem_is(NONE, NONE, NONE), "inside the hold: all three unknown");
    expect(px.region_reads[PLAT_REGION_SYSTEM] + px.region_reads[PLAT_REGION_BASE] + px.region_reads[PLAT_REGION_APPLICATION] == reads,
           "inside the hold: nothing read, by the tick or by STATUS");
    px.now_ms += 1u;
    g_c.job.active = 1u;
    expect(status_mem_is(NONE, NONE, NONE), "a job runs and nothing was read yet: unknown");
    g_c.job.active = 0u;
    expect(status_mem_is(111u, 222u, 333u), "past the hold: read");
}

/* OPEN-APP L6, the two STREAMFIX fixes. F4: no region is read while a command is queued, taken, running or in its post step,
 * or while a bulk reply runs. F2: what the page shows is the stored value, got without a read. */
static void test_mem_quiet_and_shown(void)
{
    static const uint8_t busy[4] = { PEND_QUEUED, PEND_TAKEN, PEND_RUNNING, PEND_POST };
    unsigned long reads;
    unsigned i;
    open_ok(1);
    px.free_bytes[PLAT_REGION_SYSTEM] = 111u;
    reads = px.region_reads[PLAT_REGION_SYSTEM];
    expect(cmd_mem_shown(&g_c, PLAT_REGION_SYSTEM) == ~(uint64_t)0 && px.region_reads[PLAT_REGION_SYSTEM] == reads,
           "shown: unknown before the first read, and no read of its own");
    cmd_mem_tick(&g_c, px.now_ms);
    reads = px.region_reads[PLAT_REGION_SYSTEM];
    px.free_bytes[PLAT_REGION_SYSTEM] = 999u;
    for (i = 0; i < 4u; i++) {
        g_c.pend[CMD_PEND_MAX - 1u].state = busy[i];
        px.now_ms += 2u * CMD_MEM_RENEW_MS;
        cmd_mem_tick(&g_c, px.now_ms);
        expect(px.region_reads[PLAT_REGION_SYSTEM] == reads, "quiet: no read while a command is pending");
    }
    g_c.pend[CMD_PEND_MAX - 1u].state = PEND_FREE;
    g_c.link.bulk_running = 1;
    cmd_mem_tick(&g_c, px.now_ms);
    expect(px.region_reads[PLAT_REGION_SYSTEM] == reads, "quiet: no read while a bulk reply runs");
    expect(cmd_mem_shown(&g_c, PLAT_REGION_SYSTEM) == 111u && px.region_reads[PLAT_REGION_SYSTEM] == reads,
           "shown: the stored value, however old, without a read");
    g_c.link.bulk_running = 0;
    cmd_mem_tick(&g_c, px.now_ms);
    expect(px.region_reads[PLAT_REGION_SYSTEM] == reads + 1u && cmd_mem_shown(&g_c, PLAT_REGION_SYSTEM) == 999u,
           "quiet: read once nothing is pending");
}

static void test_status(void)
{
    RFrame f[2];
    int closed;
    int n;
    const uint8_t *p;
    open_ok(1);
    px.free_bytes[PLAT_REGION_SYSTEM] = 0x123456789ull; /* above 32 bits: saturates */
    px.free_bytes[PLAT_REGION_BASE] = 777u;
    px.free_bytes[PLAT_REGION_APPLICATION] = 888u;
    px.rnd_source = 1;
    g_c.state_flags = 0x0004u;
    px.now_ms += 5000u;
    n = exchange(PT_STATUS, 0, NULL, 0, f, 2, &closed);
    expect(n == 1 && f[0].h.type == PT_OK && f[0].h.len == CMD_STATUS_LEN && !closed, "STATUS: OK of 72 bytes");
    if (n != 1 || f[0].h.len != CMD_STATUS_LEN) {
        return;
    }
    p = f[0].p;
    expect(rd_u16(p + 0) == MCP_BUILD_NUMBER && p[2] == 13 && p[3] == 4, "build and Luma base");
    expect(p[4] == 0xB3 && p[5] == 0x28 && p[6] == 0x21 && p[7] == 0x31, "Luma commit b3282131");
    expect(rd_u32(p + 8) >= 5u && rd_u32(p + 8) <= 6u, "uptime in seconds from the clock");
    expect(rd_u64(p + 16) != 0u, "tick counter");
    expect(rd_u16(p + 24) == (0x0004u | MCP_SF_PAIRED), "state flags");
    expect(rd_u32(p + 26) == 3u && rd_u32(p + 30) == 17u, "boot count and journal line");
    expect(rd_u32(p + 34) == 0xFFFFFFFFu && rd_u32(p + 38) == 777u && rd_u32(p + 42) == 888u, "free memory, SYSTEM saturated");
    expect(rd_u32(p + 46) == 1024u * 1024u, "floor");
    expect(p[50] == 0 && rd_u64(p + 51) == 0u && rd_u64(p + 59) == 0u && rd_u16(p + 67) == 0u, "no job");
    expect(p[69] == 1, "random source");
    expect(rd_u16(p + 70) == 0u, "no error yet");
    test_status_stored();
    (void)exchange(0x55, 0, NULL, 0, f, 2, &closed);
    n = exchange(PT_STATUS, 0, NULL, 0, f, 2, &closed);
    expect(n == 1 && rd_u16(f[0].p + 70) == MCP_E_UNSUPPORTED, "last error code after an UNSUPPORTED");
    n = exchange(PT_STATUS, 0, &p[0], 1, f, 2, &closed);
    expect(n == 1 && err_code(&f[0]) == MCP_E_BAD_FRAME && closed, "STATUS with a payload: BAD_FRAME and close");
}

static void test_timing_and_io(void)
{
    RFrame f[4];
    int closed;
    int n;
    uint8_t hello = 3;
    size_t w;
    unsigned i;
    /* 5 s to finish auth */
    fresh(1);
    (void)exchange(PT_HELLO, 0, &hello, 1, f, 4, &closed);
    px.now_ms += 4000u;
    expect(session_pump(&g_s) == 0, "4 s into auth: still open");
    px.now_ms += 1001u;
    expect(session_pump(&g_s) == 1, "past 5 s without auth: closed");
    /* 60 s idle after auth, restarted by traffic */
    open_ok(1);
    px.now_ms += 59000u;
    expect(session_pump(&g_s) == 0, "59 s idle: open");
    n = exchange(PT_PING, 0, NULL, 0, f, 4, &closed);
    expect(n == 1 && !closed, "traffic at 59 s");
    px.now_ms += 59000u;
    expect(session_pump(&g_s) == 0, "59 s after traffic: open");
    px.now_ms += 1001u;
    expect(session_pump(&g_s) == 1, "past 60 s idle: closed");
    /* the peer closes */
    open_ok(1);
    px_loop_close(g_s.conn);
    expect(session_pump(&g_s) == 1, "peer closed");
    /* wipe */
    open_ok(1);
    session_wipe(&g_s);
    {
        uint8_t zero[32] = { 0 };
        expect(memcmp(g_s.key, zero, 32u) == 0 && g_s.have_key == 0, "session_wipe clears the key");
    }
    /* fragmented: a PING one byte at a time */
    open_ok(1);
    {
        uint8_t raw[64];
        size_t on = mac_encode(&g_m, raw, sizeof raw, PT_PING, 0, NULL, 0);
        for (i = 0; i + 1u < on; i++) {
            px_loop_feed(g_s.conn, raw + i, 1);
            expect(pump_drain(&g_s, &closed, g_out, sizeof g_out) == 0u, "no answer before the last byte");
        }
        px_loop_feed(g_s.conn, raw + on - 1u, 1);
        w = pump_drain(&g_s, &closed, g_out, sizeof g_out);
        n = mac_parse(&g_m, g_out, w, f, 4);
        expect(n == 1 && f[0].h.type == PT_OK && !closed, "answered at the last byte");
    }
    /* batched: 150 PINGs fed at once are all answered, in order (64 frames per pump call) */
    open_ok(1);
    {
        static RFrame many[160];
        static uint8_t big[160u * 24u];
        for (i = 0; i < 150u; i++) {
            expect(mac_feed(&g_m, g_s.conn, PT_PING, 0, NULL, 0) == 0, "feed ping");
        }
        w = 0;
        for (i = 0; i < 10u; i++) {
            (void)session_pump(&g_s);
        }
        while (px_loop_pending(g_s.conn) > 0u && w < sizeof big) {
            w += px_loop_take(g_s.conn, big + w, sizeof big - w);
        }
        n = mac_parse(&g_m, big, w, many, 160);
        expect(n == 150, "150 PINGs, 150 OKs");
    }
}

/* A keep-awake 25 days past its deadline gives no hold (the 32-bit difference wraps positive after 24.8 days). */
static void test_hold_stale_keep_awake(void)
{
    LinkState l;
    uint32_t now = 5000u;
    uint32_t day = 86400000u;
    memset(&l, 0, sizeof l);
    l.keep_on = 1;
    l.keep_until_ms = now + 60000u;
    expect(link_hold_mask(&l, now, 0) == HOLD_KEEP_AWAKE, "stale: a live keep-awake holds");
    expect(link_hold_mask(&l, now + 60001u, 0) == 0u, "stale: just past, no hold");
    expect(link_hold_mask(&l, now + 25u * day, 0) == 0u, "keep-awake 25 days past its deadline gives no hold");
    expect(link_hold_mask(&l, now + 49u * day, 0) == 0u, "keep-awake 49 days past gives no hold");
}

/* n10: the marker string is "MCP-BUILD <n>u" for the compiled build number. */
static void test_build_marker(void)
{
    char want[64];
    (void)snprintf(want, sizeof want, "MCP-BUILD %uu", (unsigned)MCP_BUILD_NUMBER);
    expect(strcmp(mcp_build_marker, want) == 0, "n10: the marker matches the compiled build number");
    expect(strncmp(mcp_build_marker, "MCP-BUILD ", 10u) == 0 && mcp_build_marker[strlen(mcp_build_marker) - 1u] == 'u',
           "n10: the marker has the form MCP-BUILD <n>u");
}

/* d3: once a deadline is due the pump clears its flag, so it cannot read as live at the 2^32 ms wrap. */
static void test_timers_expire_wrap(void)
{
    LinkState l;
    uint32_t t0 = 123456u;
    uint32_t wrap_back = 0u - 10u * 60000u; /* 2^32 - 10 min */
    memset(&l, 0, sizeof l);
    l.quiet_on = l.keep_on = l.release_on = 1;
    l.quiet_until_ms = l.keep_until_ms = l.release_until_ms = t0;
    link_timers_expire(&l, t0 - 1u);
    expect(l.quiet_on && l.keep_on && l.release_on, "expire: 1 ms before the deadline, all stay on");
    link_timers_expire(&l, t0);
    expect(!l.quiet_on && !l.keep_on && !l.release_on, "expire: at the deadline all three are cleared");
    /* the clock has gone on to 2^32 - 10 min past the deadline: the 32-bit difference reads 10 min ahead */
    expect((uint32_t)(t0 - (t0 + wrap_back)) == 10u * 60000u, "expire: the wrap case is what the test says");
    expect(link_hold_mask(&l, t0 + wrap_back, 0) == 0u, "expire: a deadline 2^32 - 10 min in the past holds nothing");
    /* the range check stays as a second guard, and the pump clears an out-of-range flag too */
    l.keep_on = 1;
    l.keep_until_ms = t0 + 60000u + 1u + (30u * 60000u);
    expect(link_hold_mask(&l, t0 + 60000u, 0) == 0u, "expire: the range check alone refuses cap + 1 ms");
    link_timers_expire(&l, t0 + 60000u);
    expect(!l.keep_on, "expire: and the pump clears an out-of-range flag");
    link_timers_expire(NULL, t0);
    expect(1, "expire: NULL is harmless");
}

int main(void)
{
    test_build_marker();
    test_timers_expire_wrap();
    test_hold_stale_keep_awake();
    test_vectors();
    test_vector_roundtrip();
    test_hello_auth_refusals();
    test_frame_refusals();
    test_commands();
    test_status();
    test_status_hold();
    test_mem_quiet_and_shown();
    test_timing_and_io();
    if (g_failed != 0) {
        printf("test_session: %d FAILED of %lu checks\n", g_failed, g_checks);
        return 1;
    }
    printf("test_session: %lu checks ok\n", g_checks);
    return 0;
}
