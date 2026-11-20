/* SPDX-License-Identifier: GPL-3.0-or-later
 * S1-1: the send levers, the would-block rule, the timing record, the resumable sender (SELFTEST 8 and 9), the burst, the
 * total-held cap and the sleep hold, over the in-memory loopback and the fake console (PLAN 12.1 S1-1).
 * Built twice: with MCP_SELFTEST (the debug build, everything below) and without it (test_shot_speed_rel: only the
 * release checks at the end run).
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "testmac.h"
#include "../src/core/cmd_shot.h"
#include "../src/core/pixfmt.h"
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

static Session g_s;  /* control */
static Session g_sb; /* bulk */
static CmdCtx g_c;
static MacSide g_m;
static MacSide g_mb;
static uint8_t g_wire[1u << 20];
static RFrame g_f[160];
static uint8_t g_data[(9u << 20)];

typedef struct {
    int err;
    int closed;
    int oks;
    size_t ok_len;
    uint8_t ok[64];
    size_t data_len;
    size_t max_data;
    int ends;
    uint64_t end_total;
    uint16_t end_flags;
    size_t end_len;
    int have_hash;
    uint8_t hash[32];
    int frames;
    ShotHdr hdr;
} Col;

static void world_levers(unsigned lever_mask, int with_bulk)
{
    int step = 0;
    px_fake_reset();
    px.manual_time = 1;
    px.have_key = 1;
    tm_key(px.key);
    shot_levers_set((uint8_t)lever_mask);
    cmd_init(&g_c, 3u, 17u, 1024u * 1024u, px.now_ms);
    g_c.allow_no_journal = 1;
    g_c.held_total = px_held_total;
    g_c.burst_take = px_burst_take;
    g_c.burst_give = px_burst_give;
    memset(&g_s, 0, sizeof g_s);
    memset(&g_sb, 0, sizeof g_sb);
    expect(session_open(&g_s, PX_LOOP_BASE, &g_c) == 0, "open control");
    mac_init(&g_m);
    expect(loop_open(&g_s, &g_m, MCP_ROLE_CONTROL, &step) == 0, "auth control");
    if (with_bulk) {
        expect(session_open(&g_sb, PX_LOOP_BASE + 1, &g_c) == 0, "open bulk");
        mac_init(&g_mb);
        expect(loop_open(&g_sb, &g_mb, MCP_ROLE_BULK, &step) == 0, "auth bulk");
    }
    (void)px_fake_paint(0);
    (void)px_fake_paint(1);
    (void)px_fake_paint(2);
    px.free_bytes[PLAT_REGION_SYSTEM] = 12u * 1024u * 1024u;
    st_begin(0); /* a fresh record: mode 255, no shot yet */
    st_end(0);
}

/* Like mac_parse, but a partial tail (a peer that stopped reading, a socket that filled) is dropped, not an error. */
static int parse_prefix(MacSide *m, const uint8_t *buf, size_t n, RFrame *out, size_t max)
{
    size_t pos = 0;
    int cnt = 0;
    while (pos < n && (size_t)cnt < max) {
        size_t used = 0;
        int rc = proto_decode(buf + pos, n - pos, PROTO_DIR_CONSOLE, m->keyed ? m->key : NULL, &m->rx, &out[cnt].h,
                              &out[cnt].p, &used);
        if (rc == PROTO_NEED_MORE) {
            break;
        }
        if (rc != PROTO_OK) {
            return -1;
        }
        pos += used;
        cnt++;
    }
    return ((size_t)cnt >= max && pos < n) ? -1 : cnt;
}

static void col_take(Session *s, MacSide *m, Col *c)
{
    size_t w = 0;
    int i;
    int n;
    while (px_loop_pending(s->conn) > 0u && w < sizeof g_wire) {
        w += px_loop_take(s->conn, g_wire + w, sizeof g_wire - w);
    }
    n = parse_prefix(m, g_wire, w, g_f, 160);
    if (n < 0) {
        expect(0, "console output parses");
        return;
    }
    for (i = 0; i < n; i++) {
        const RFrame *f = &g_f[i];
        c->frames++;
        if (f->h.type == PT_ERR) {
            c->err = (int)rd_u16(f->p);
        } else if (f->h.type == PT_OK) {
            c->oks++;
            c->ok_len = f->h.len;
            memcpy(c->ok, f->p, f->h.len > sizeof c->ok ? sizeof c->ok : f->h.len);
        } else if (f->h.type == PT_DATA) {
            if (c->data_len + f->h.len <= sizeof g_data) {
                memcpy(g_data + c->data_len, f->p, f->h.len);
            }
            c->data_len += f->h.len;
            if (f->h.len > c->max_data) {
                c->max_data = f->h.len;
            }
        } else if (f->h.type == PT_END) {
            c->ends++;
            c->end_total = rd_u64(f->p);
            c->end_flags = f->h.flags;
            c->end_len = f->h.len;
            if ((f->h.flags & SHOT_END_HASH) != 0u && f->h.len == 40u) {
                c->have_hash = 1;
                memcpy(c->hash, f->p + 8, 32u);
            }
        }
    }
}

/* Pump one session until END, ERR, a close, or `rounds` passes. */
static void col_run(Session *s, MacSide *m, Col *c, int rounds)
{
    int r;
    for (r = 0; r < rounds; r++) {
        if (session_pump(s) != 0) {
            c->closed = 1;
        }
        col_take(s, m, c);
        if (c->closed || c->err != 0 || c->ends > 0) {
            break;
        }
    }
}

static int hash_ok(const Col *c)
{
    uint8_t d[32];
    Sha256Ctx sc;
    sha256_init(&sc);
    (void)sha256_update(&sc, g_data, c->data_len);
    (void)sha256_final(&sc, d);
    return c->have_hash && memcmp(d, c->hash, 32u) == 0;
}

static Col do_shot(unsigned scr, uint16_t flags)
{
    Col c;
    uint8_t req[4];
    memset(&c, 0, sizeof c);
    req[0] = (uint8_t)scr; req[1] = 0; req[2] = 0; req[3] = 1;
    expect(mac_feed(&g_m, g_s.conn, CMD_T_SHOT, flags, req, 4) == 0, "feed SHOT");
    col_run(&g_s, &g_m, &c, 8);
    return c;
}

static void put_u32(uint8_t *p, uint32_t v)
{
    wr_u32(p, v);
}

static Col selftest(Session *s, MacSide *m, unsigned sel, uint32_t arg, int rounds)
{
    Col c;
    uint8_t pl[5];
    memset(&c, 0, sizeof c);
    pl[0] = (uint8_t)sel;
    put_u32(pl + 1, arg);
    expect(mac_feed(m, s->conn, CMD_T_SELFTEST, 0, pl, 5) == 0, "feed SELFTEST");
    col_run(s, m, &c, rounds);
    return c;
}

/* ---- the would-block rule ---------------------------------------------------------------------------------------- */

static void judge_case(int32_t code, int w, unsigned run_in, int want_ret, unsigned want_run, const char *what)
{
    uint8_t run = (uint8_t)run_in;
    int r = session_send_judge(code, w, &run);
    expect(r == want_ret && run == want_run, what);
}

static void test_judge_table(void)
{
    uint8_t run = 0;
    judge_case(100, 1, 0, 100, 0, "bytes sent: returned, run cleared");
    judge_case(0, 1, 1, 0, 0, "zero bytes, writable: 0, run cleared");
    judge_case(500, 0, 1, 500, 0, "bytes sent, full after: bytes");
    judge_case(NET_E_AGAIN, 0, 0, 0, 0, "would-block, socket full: 0");
    judge_case(NET_E_AGAIN, 0, 1, 0, 0, "would-block, full, run was 1: 0 and cleared");
    judge_case(NET_E_AGAIN, 1, 0, 0, 1, "first would-block while writable: 0, run 1");
    judge_case(NET_E_AGAIN, 1, 1, PLAT_E_IO, 0, "second would-block while writable: IO");
    judge_case(-1, 1, 0, PLAT_E_IO, 0, "another negative code with POLLOUT set: IO");
    judge_case(-32, 0, 0, PLAT_E_IO, 0, "an error code with the socket full: IO");
    judge_case(-104, 1, 1, PLAT_E_IO, 0, "an error code, writable: IO");
    judge_case(NET_E_AGAIN, -1, 0, PLAT_E_IO, 0, "would-block with the error bit: IO");
    judge_case(100, -1, 0, PLAT_E_IO, 0, "bytes but the poll set an error bit: IO");
    judge_case(0, -1, 1, PLAT_E_IO, 0, "error bit alone: IO");
    expect(session_send_judge(0, 1, NULL) == PLAT_E_INVAL, "no run counter: INVAL");
    (void)run;
}

#ifdef MCP_SELFTEST

/* ---- the levers ------------------------------------------------------------------------------------------------- */

static void test_levers_independent(void)
{
    static const unsigned masks[5] = { 0u, LEVER_S1, LEVER_S2, LEVER_S3, LEVER_S4 };
    static uint8_t base[200000];
    unsigned i;
    size_t base_len = 0;
    for (i = 0; i < 5u; i++) {
        unsigned m = masks[i];
        Col c;
        world_levers(m, 0);
        c = do_shot(1, 0);
        expect(c.ends == 1 && c.data_len == 192000u, "a shot under one lever");
        if (i == 0u) {
            memcpy(base, g_data, 192000u);
            base_len = c.data_len;
        } else {
            expect(c.data_len == base_len && memcmp(base, g_data, base_len) == 0, "the bytes do not depend on the lever");
        }
        expect(shot_levers() == m, "mask held");
        expect((c.max_data == 65536u) == ((m & LEVER_S1) != 0u) && (c.max_data == 16384u) == ((m & LEVER_S1) == 0u),
               "s1 alone sets the 64 KB frame");
        expect((px.pre_polls == 0u) == ((m & LEVER_S2) != 0u), "s2 alone drops the poll before the send");
        expect((px.setopt_calls[0] != 0u) == ((m & LEVER_S3) != 0u), "s3 alone sets TCP_NODELAY");
        expect((px.setopt_calls[1] != 0u) == ((m & LEVER_S4) != 0u), "s4 alone sets SO_SNDBUF");
        if ((m & LEVER_S3) != 0u) {
            expect(px.setopt_last[0] == 1, "NODELAY value 1");
        }
        if ((m & LEVER_S4) != 0u) {
            expect(px.setopt_last[1] == 65536, "SNDBUF value 64 KB");
        }
    }
    shot_levers_set(0xF3u);
    expect(shot_levers() == 3u, "bits above the mask ignored");
    shot_levers_set(0u);
}

static void test_64k_equal(void)
{
    static uint8_t a[700000];
    unsigned fmt;
    unsigned mode;
    for (fmt = 0; fmt < 5u; fmt++) {
        static const unsigned bpps[5] = { 4, 3, 2, 2, 2 };
        for (mode = 0; mode < 3u; mode++) {
            Col c0;
            Col c1;
            size_t n0;
            int lv;
            for (lv = 0; lv < 2; lv++) {
                Col c;
                world_levers(lv != 0 ? LEVER_S1 : 0u, 0);
                px.regs[0].fmt = fmt | 0x40u;
                px.regs[0].stride = 240u * bpps[fmt];
                px.regs[1].fmt = fmt;
                px.regs[1].stride = 240u * bpps[fmt];
                (void)px_fake_paint(0);
                (void)px_fake_paint(1);
                if (mode == 1u) {
                    px.free_bytes[PLAT_REGION_SYSTEM] = 1024u * 1024u + 400u * 240u * bpps[fmt];
                } else if (mode == 2u) {
                    px.menu_open = 1;
                }
                c = do_shot(3, 0);
                expect(c.ends == 1 && c.err == 0, "shot ends");
                if (lv == 0) {
                    memcpy(a, g_data, c.data_len);
                    c0 = c;
                } else {
                    c1 = c;
                }
                if (lv == 1) {
                    n0 = c0.data_len;
                    expect(c1.data_len == n0 && memcmp(a, g_data, n0) == 0, "64 KB frames: same bytes as 16 KB frames");
                    expect(c1.end_total == c0.end_total, "same END total");
                    expect(mode == 2u ? (c0.max_data > 0u && c0.max_data <= 16384u) : c0.max_data == 16384u, "lever off: 16 KB frames");
                    if (mode == 2u) {
                        expect(c1.max_data <= 16384u, "strip mode keeps frames of its buffer");
                    } else {
                        expect(c1.max_data == 65536u, "whole and split: 64 KB frames");
                    }
                }
            }
        }
    }
}

/* ---- the would-block switch and the two error cases -------------------------------------------------------------- */

static void test_wouldblock_switch(void)
{
    unsigned s2;
    int minus1;
    for (s2 = 0; s2 < 2u; s2++) {
        for (minus1 = 0; minus1 < 2; minus1++) {
            Col c;
            uint32_t t0;
            world_levers(s2 != 0u ? LEVER_S2 : 0u, 0);
            px.net_room_on = 1;
            px.net_room = 50000u; /* the peer takes 50 KB, then reads nothing */
            px.wb_as_minus1 = minus1;
            t0 = px.now_ms;
            c = do_shot(1, 0);
            expect(c.closed == 1 && c.ends == 0 && c.err == 0, "a peer that stops reading ends the shot");
            expect((uint32_t)(px.now_ms - t0) >= 59000u && (uint32_t)(px.now_ms - t0) <= 62000u,
                   "a full socket is the 60 s stall, not an early error");
            expect(s2 != 0u ? (px.post_polls > 0u && px.pre_polls == 0u) : (px.pre_polls > 0u && px.post_polls == 0u),
                   "s2 moves the poll to after the would-block");
        }
    }
    /* the room comes back: it finishes */
    world_levers(LEVER_S2, 0);
    px.net_room_on = 1;
    px.net_room = 1u << 30;
    px.wb_as_minus1 = 1;
    {
        Col c = do_shot(1, 0);
        expect(c.ends == 1 && c.data_len == 192000u, "room: done");
    }
}

static void error_case(unsigned lever, int32_t code, int poll_err, int force_w, const char *what)
{
    Col c;
    world_levers(lever, 0);
    px.send_fail_code = code;
    px.poll_err = poll_err;
    px.force_writable = force_w;
    c = do_shot(1, 0);
    expect(c.closed == 1 && c.ends == 0, what);
    expect(px.fault_calls >= 1u && px.fault_calls <= 2u, "within two send passes of the fault");
    expect(px.now_ms < 1000u + 2000u, "never after the 60 s stall");
}

static void test_error_cases(void)
{
    /* the error code with POLLOUT set and no error bit (s2 on: the poll runs after the code) */
    error_case(LEVER_S2, -104, 0, 1, "error code, POLLOUT set, no error bit: FAILED io");
    error_case(0u, -104, 0, 0, "error code, poll before: FAILED io");
    /* a would-block code while POLLOUT says writable, twice in a row */
    error_case(LEVER_S2, NET_E_AGAIN, 0, 1, "would-block code while writable (s2 on): FAILED io");
    error_case(0u, NET_E_AGAIN, 0, 1, "would-block code while writable (s2 off): FAILED io");
    /* the error bit */
    error_case(LEVER_S2, NET_E_AGAIN, 1, 0, "would-block then the error bit: FAILED io");
    error_case(0u, 0, 1, 0, "error bit before the send: FAILED io");
}

/* ---- the SELFTEST forms ----------------------------------------------------------------------------------------- */

static Col raw_selftest(Session *s, MacSide *m, const uint8_t *pl, size_t n)
{
    Col c;
    memset(&c, 0, sizeof c);
    expect(mac_feed(m, s->conn, CMD_T_SELFTEST, 0, pl, n) == 0, "feed raw SELFTEST");
    col_run(s, m, &c, 4);
    return c;
}

/* M2-2: the console glue's selectors (4 wireless_off, 5 a fake teardown delay) reach CmdCtx.selftest_glue; a selector it does not
 * serve is UNSUPPORTED, an argument out of range is TOO_BIG, and with no hook every one of 1 to 5 is UNSUPPORTED. */
static unsigned g_glue_sel;
static uint32_t g_glue_arg;
static unsigned g_glue_calls;
static int glue_hook(unsigned sel, uint32_t arg)
{
    g_glue_calls++;
    g_glue_sel = sel;
    g_glue_arg = arg;
    if (sel == 4u) {
        return (arg >= 1u && arg <= 60u) ? 0 : PLAT_E_INVAL;
    }
    if (sel == 5u) {
        return (arg >= 1u && arg <= 5000u) ? 0 : PLAT_E_INVAL; /* the glue's fake teardown delay in ms */
    }
    return PLAT_E_NOSYS;
}

static void test_selftest_glue(void)
{
    Col c;
    g_c.selftest_glue = glue_hook;
    c = selftest(&g_s, &g_m, 4u, 20u, 4);
    expect(c.oks == 1 && c.ok_len == 0u && !c.closed && g_glue_calls == 1u && g_glue_sel == 4u && g_glue_arg == 20u,
           "SELFTEST 4 wireless_off 20: OK with no payload, the hook saw (4, 20)");
    c = selftest(&g_s, &g_m, 4u, 0u, 4);
    expect(c.err == MCP_E_TOO_BIG && !c.closed, "SELFTEST 4 of 0 s: TOO_BIG");
    c = selftest(&g_s, &g_m, 4u, 61u, 4);
    expect(c.err == MCP_E_TOO_BIG && !c.closed, "SELFTEST 4 of 61 s: TOO_BIG");
    c = selftest(&g_s, &g_m, 1u, 0u, 4);
    expect(c.err == MCP_E_UNSUPPORTED && !c.closed, "SELFTEST 1: the hook says NOSYS, UNSUPPORTED");
    c = selftest(&g_s, &g_m, 6u, 0u, 4);
    expect(c.oks == 1 && g_glue_calls == 4u, "SELFTEST 6 never reaches the hook");
    g_c.selftest_glue = NULL;
    c = selftest(&g_s, &g_m, 4u, 20u, 4);
    expect(c.err == MCP_E_UNSUPPORTED && g_glue_calls == 4u, "no hook: selector 4 is UNSUPPORTED");
    /* M2-2 step 7: selector 5 reaches the hook with its argument */
    g_c.selftest_glue = glue_hook;
    c = selftest(&g_s, &g_m, 5u, 1500u, 4);
    expect(c.oks == 1 && c.ok_len == 0u && !c.closed && g_glue_calls == 5u && g_glue_sel == 5u && g_glue_arg == 1500u,
           "SELFTEST 5 of 1500 ms: OK with no payload, the hook saw (5, 1500)");
    c = selftest(&g_s, &g_m, 5u, 0u, 4);
    expect(c.err == MCP_E_TOO_BIG && g_glue_sel == 5u && g_glue_arg == 0u, "SELFTEST 5 of 0 ms: the hook refuses, TOO_BIG");
    c = selftest(&g_s, &g_m, 5u, 5001u, 4);
    expect(c.err == MCP_E_TOO_BIG && g_glue_sel == 5u && g_glue_arg == 5001u, "SELFTEST 5 of 5001 ms: the hook refuses, TOO_BIG");
    g_c.selftest_glue = NULL;
    c = selftest(&g_s, &g_m, 5u, 1500u, 4);
    expect(c.err == MCP_E_UNSUPPORTED && g_glue_calls == 7u, "no hook: selector 5 is UNSUPPORTED");
}

static void test_selftest_forms(void)
{
    Col c;
    uint8_t pl[22];
    world_levers(0u, 1);
    /* 7: the lever mask */
    c = selftest(&g_s, &g_m, SELFTEST_LEVERS, 15u, 4);
    expect(c.oks == 1 && c.ok_len == 1u && c.ok[0] == 15u && shot_levers() == 15u && !c.closed, "SELFTEST 7 sets the mask");
    expect(px.setopt_calls[0] == 2u && px.setopt_calls[1] == 2u, "and applies it to both open connections");
    c = selftest(&g_s, &g_m, SELFTEST_LEVERS, 16u, 4);
    expect(c.err == MCP_E_TOO_BIG && !c.closed && shot_levers() == 15u, "mask above 15: TOO_BIG, unchanged");
    c = selftest(&g_s, &g_m, SELFTEST_LEVERS, 0u, 4);
    expect(c.oks == 1 && shot_levers() == 0u, "back to 0");
    /* 6: the record */
    c = selftest(&g_s, &g_m, SELFTEST_TIMING, 0u, 4);
    expect(c.oks == 1 && c.ok_len == 4u && c.ends == 1 && c.data_len == rd_u32(c.ok) && c.data_len >= 76u, "SELFTEST 6: OK length, DATA, END");
    expect(g_data[0] == 2u && g_data[1] == 255u && rd_u32(g_data + 68) == 0u, "record version 2, no shot yet, split_gap 0");
    expect(c.end_len == 40u && (c.end_flags & 1u) != 0u && c.end_total == c.data_len, "SELFTEST 6 END: 40 bytes, flag bit 0, count = DATA length");
    expect(hash_ok(&c), "SELFTEST 6 END hash matches the DATA");
    /* selectors: a job selector in the short form, a short selector in the long form, other lengths */
    pl[0] = 0x10u;
    put_u32(pl + 1, 1u);
    c = raw_selftest(&g_s, &g_m, pl, 5u);
    expect(c.err == MCP_E_BAD_FRAME && c.closed, "0x10 in the 5-byte form: BAD_FRAME");
    world_levers(0u, 1);
    memset(pl, 0, sizeof pl);
    pl[16] = (uint8_t)SELFTEST_TIMING;
    c = raw_selftest(&g_s, &g_m, pl, 21u);
    expect(c.err == MCP_E_BAD_FRAME && c.closed, "6 in the 21-byte form: BAD_FRAME");
    world_levers(0u, 1);
    pl[16] = (uint8_t)SELFTEST_BURST;
    c = raw_selftest(&g_s, &g_m, pl, 21u);
    expect(c.err == MCP_E_BAD_FRAME && c.closed, "9 in the 21-byte form: BAD_FRAME");
    world_levers(0u, 1);
    c = raw_selftest(&g_s, &g_m, pl, 4u);
    expect(c.err == MCP_E_BAD_FRAME && c.closed, "4 bytes: BAD_FRAME");
    world_levers(0u, 1);
    c = raw_selftest(&g_s, &g_m, pl, 22u);
    expect(c.err == MCP_E_BAD_FRAME && c.closed, "22 bytes: BAD_FRAME");
    world_levers(0u, 1);
    c = selftest(&g_s, &g_m, 1u, 0u, 4);
    expect(c.err == MCP_E_UNSUPPORTED && !c.closed, "selector 1 (the glue's) in the short form: UNSUPPORTED");
    /* the 21-byte form still takes 0x10 */
    memset(pl, 0, sizeof pl);
    pl[0] = 1; /* op id: any non-zero 16 bytes */
    pl[16] = (uint8_t)SELFTEST_FAKE_HASH;
    put_u32(pl + 17, 2u);
    {
        Col d;
        memset(&d, 0, sizeof d);
        expect(mac_feed(&g_m, g_s.conn, CMD_T_SELFTEST, 0, pl, 21u) == 0, "feed 0x10");
        col_run(&g_s, &g_m, &d, 4);
        expect(d.err == 0 && !d.closed && g_c.link.bulk_running == 1, "0x10 in the 21-byte form is accepted");
    }
    /* 8 and 9 are for the bulk role */
    world_levers(0u, 1);
    c = selftest(&g_s, &g_m, SELFTEST_SENDTEST, 1000u, 4);
    expect(c.err == MCP_E_UNSUPPORTED && !c.closed, "SELFTEST 8 on control: UNSUPPORTED");
    c = selftest(&g_s, &g_m, SELFTEST_BURST, 0x101u, 4);
    expect(c.err == MCP_E_UNSUPPORTED && !c.closed, "SELFTEST 9 on control: UNSUPPORTED");
    c = selftest(&g_sb, &g_mb, SELFTEST_SENDTEST, 0u, 4);
    expect(c.err == MCP_E_TOO_BIG, "SELFTEST 8 of 0 bytes: TOO_BIG");
    memset(&c, 0, sizeof c);
    c = selftest(&g_sb, &g_mb, SELFTEST_SENDTEST, 0x800001u, 4);
    expect(c.err == MCP_E_TOO_BIG, "SELFTEST 8 over 8 MB: TOO_BIG");
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 0x80000101u, 4);
    expect(c.err == MCP_E_BAD_FRAME, "SELFTEST 9 with a stray bit: BAD_FRAME");
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 0x103u, 4);
    expect(c.err == MCP_E_BAD_FRAME, "SELFTEST 9 screen 3: BAD_FRAME");
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 0x001u, 4);
    expect(c.err == MCP_E_BAD_FRAME, "SELFTEST 9 with no frames: BAD_FRAME");
}

/* ---- the send test ---------------------------------------------------------------------------------------------- */

static int pattern_ok(size_t n)
{
    size_t i;
    for (i = 0; i < n; i++) {
        if (g_data[i] != (uint8_t)((i % 16384u) * 7u + 3u)) {
            return 0;
        }
    }
    return 1;
}

static void test_sendtest(void)
{
    Col c;
    world_levers(0u, 1);
    c = selftest(&g_sb, &g_mb, SELFTEST_SENDTEST, 300000u, 1);
    expect(c.oks == 1 && c.ok_len == 8u && rd_u64(c.ok) == 300000u, "OK carries the count");
    col_run(&g_sb, &g_mb, &c, 40);
    expect(c.ends == 1 && c.data_len == 300000u && c.end_total == 300000u && !c.closed, "all bytes, END total");
    expect(c.max_data <= 65536u && c.max_data > 16384u, "DATA frames of up to 64 KB");
    expect(pattern_ok(300000u), "the fixed pattern");
    expect(hash_ok(&c) && (c.end_flags & SHOT_END_HASH) != 0u, "END's hash covers exactly the bytes sent");
    expect(g_c.link.send_active == 0u && g_c.bsend.phase == BS_NONE, "send hold released at END");
    c = selftest(&g_sb, &g_mb, SELFTEST_SENDTEST, 1u, 40);
    expect(c.data_len == 1u && c.ends == 1 && hash_ok(&c), "one byte");
    /* BUSY while one is under way */
    {
        Col a = selftest(&g_sb, &g_mb, SELFTEST_SENDTEST, 200000u, 1);
        Col b = selftest(&g_sb, &g_mb, SELFTEST_SENDTEST, 100u, 1);
        expect(a.oks == 1 && b.err == MCP_E_BUSY && !b.closed, "a second send while one runs: BUSY");
    }
}

/* ---- PING and STATUS during a long send ------------------------------------------------------------------------- */

/* Each round: a PING or STATUS on control, then the bulk session's pass (the worst order: a whole frame's send time goes by
 * first), then control. The reply must come within limit_ms of fake time. */
static void latency_run(Col *bulk, uint32_t limit_ms, const char *what)
{
    uint32_t worst = 0;
    unsigned answered = 0;
    unsigned rounds = 0;
    unsigned r;
    for (r = 0; r < 700u && !bulk->ends && !bulk->err && !bulk->closed; r++) {
        Col cc;
        uint32_t t0 = px.now_ms;
        uint32_t dt;
        memset(&cc, 0, sizeof cc);
        expect(mac_feed(&g_m, g_s.conn, (r & 1u) ? PT_STATUS : PT_PING, 0, NULL, 0) == 0, "feed PING or STATUS");
        if (session_pump(&g_sb) != 0) {
            bulk->closed = 1;
        }
        col_take(&g_sb, &g_mb, bulk);
        if (session_pump(&g_s) != 0) {
            cc.closed = 1;
        }
        col_take(&g_s, &g_m, &cc);
        dt = px.now_ms - t0;
        if (cc.frames >= 1 && !cc.closed) {
            answered++;
        }
        if (dt > worst) {
            worst = dt;
        }
        rounds++;
    }
    printf("  %s: %u rounds, worst reply wait %u ms\n", what, rounds, (unsigned)worst);
    expect(rounds > 0u && answered == rounds, what);
    expect(worst <= limit_ms, "PING and STATUS answered inside the limit");
}

static void test_latency(void)
{
    static const uint32_t rates[2] = { 170000u, 49u * 1024u };
    static const uint32_t limits[2] = { 1000u, 1500u };
    unsigned k;
    for (k = 0; k < 2u; k++) {
        Col b;
        uint8_t pl[5];
        world_levers(LEVER_S1, 1);
        px.send_rate_bps = rates[k];
        /* the 8 MB send test */
        memset(&b, 0, sizeof b);
        pl[0] = (uint8_t)SELFTEST_SENDTEST;
        put_u32(pl + 1, 0x800000u);
        expect(mac_feed(&g_mb, g_sb.conn, CMD_T_SELFTEST, 0, pl, 5) == 0, "feed 8 MB send");
        latency_run(&b, limits[k], "PING/STATUS during the 8 MB send");
        expect(b.ends == 1 && b.data_len == 0x800000u && b.end_total == 0x800000u && b.max_data <= 65536u, "8 MB sent");
        expect(hash_ok(&b), "8 MB: END hash covers the bytes sent");
        /* a burst: 40 full top-screen frames */
        world_levers(LEVER_S1, 1);
        px.send_rate_bps = rates[k];
        memset(&b, 0, sizeof b);
        pl[0] = (uint8_t)SELFTEST_BURST;
        put_u32(pl + 1, (40u << 8));
        expect(mac_feed(&g_mb, g_sb.conn, CMD_T_SELFTEST, 0, pl, 5) == 0, "feed burst of 40");
        latency_run(&b, limits[k], "PING/STATUS during a burst");
        expect(b.ends == 1 && b.data_len == 40u * 192000u && b.max_data <= 65536u, "burst sent");
        expect(hash_ok(&b), "burst: END hash covers the bytes sent");
    }
}

/* ---- the burst --------------------------------------------------------------------------------------------------- */

static void check_idle(const char *what)
{
    expect(px.burst_held == 0 && px.arena_live == 0 && g_c.link.send_active == 0u && g_c.bsend.phase == BS_NONE &&
               (link_hold_mask(&g_c.link, px.now_ms, 0) & HOLD_SEND) == 0u,
           what);
}

static void test_burst_content(void)
{
    Col c;
    ShotHdr h;
    unsigned f;
    world_levers(0u, 1);
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 3u << 8, 60);
    expect(c.oks == 1 && c.ok_len == SHOT_HDR_LEN + 2u, "burst OK: one header and the frame count");
    (void)shot_hdr_decode(c.ok, &h);
    expect(h.screen == 0 && h.bytes == 192000u && h.lines == 400u && h.pixels == 240u && (h.flags & SHOT_F_HALF) == 0u &&
               rd_u16(c.ok + SHOT_HDR_LEN) == 3u,
           "header of one frame, 3 frames");
    expect(c.ends == 1 && c.data_len == 3u * 192000u && c.end_total == 3u * 192000u && !c.closed, "burst: all frames, END total");
    for (f = 0; f < 3u; f++) {
        expect(memcmp(g_data + f * 192000u, px.vram + (px.regs[0].addr1 - SHOT_VRAM_PA), 192000u) == 0, "frame equals the screen");
    }
    expect(hash_ok(&c), "burst END hash");
    check_idle("burst: arena, hold and phase released");
    /* the record and the ring */
    c = selftest(&g_s, &g_m, SELFTEST_TIMING, 0u, 4);
    expect(c.oks == 1 && c.ends == 1 && c.data_len >= 76u, "SELFTEST 6 after a burst");
    {
        uint16_t n = rd_u16(g_data + 72);
        unsigned i;
        expect(n == 3u, "three ring entries");
        for (i = 0; i < n && i < 3u; i++) {
            const uint8_t *e = g_data + 76u + i * 28u;
            expect((rd_u32(e) & 0x7FFFFFFFu) == i && rd_u32(e + 4) == 192000u && rd_u32(e + 8) > 0u && rd_u32(e + 24) > 0u,
                   "ring entry: seq, bytes, capture and send ticks");
        }
    }
    /* half size */
    world_levers(0u, 1);
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, (2u << 8) | 4u, 60);
    (void)shot_hdr_decode(c.ok, &h);
    expect(c.oks == 1 && h.pixels == 120u && h.lines == 200u && h.stride == 240u && h.bytes == 48000u && (h.flags & SHOT_F_HALF) != 0u &&
               rd_u16(c.ok + SHOT_HDR_LEN) == 2u,
           "half size header");
    expect(c.ends == 1 && c.data_len == 96000u && hash_ok(&c), "half size: bytes and hash");
    {
        unsigned fmt = px.regs[0].fmt & 7u;
        const uint8_t *src = px.vram + (px.regs[0].addr1 - SHOT_VRAM_PA);
        unsigned ln = 3u;
        unsigned k = 5u;
        unsigned sum[3] = { 0, 0, 0 };
        unsigned q;
        uint8_t want[4];
        for (q = 0; q < 4u; q++) {
            uint8_t bgr[3];
            const uint8_t *pxp = src + (2u * ln + (q >> 1)) * px.regs[0].stride + (2u * k + (q & 1u)) * 2u;
            (void)pixfmt_to_bgr8(fmt, pxp, bgr);
            sum[0] += bgr[0]; sum[1] += bgr[1]; sum[2] += bgr[2];
        }
        (void)pixfmt_from_rgba(fmt, (uint8_t)((sum[2] + 2u) / 4u), (uint8_t)((sum[1] + 2u) / 4u), (uint8_t)((sum[0] + 2u) / 4u), 0xFFu, want);
        expect(memcmp(g_data + (ln * 120u + k) * 2u, want, 2u) == 0, "half size: one pixel is the 2 x 2 average");
    }
    check_idle("half burst released");
}

static void test_burst_refusals(void)
{
    Col c;
    world_levers(0u, 1);
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 2u << 8 | 2u, 4);
    expect(c.err == MCP_E_BAD_FB, "right eye with 3D off: BAD_FB");
    px.regs[0].fmt = 2u | 0x20u; /* 3D on, 400 lines */
    (void)px_fake_paint(0);
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 2u << 8 | 2u, 60);
    expect(c.err == 0 && c.ends == 1 && c.data_len == 2u * 192000u, "right eye with 3D on and its own address");
    px.regs[2].addr1 = px.regs[0].addr1;
    px.regs[2].addr2 = px.regs[0].addr1;
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 1u << 8 | 2u, 4);
    expect(c.err == MCP_E_BAD_FB, "right eye at the left eye's address: BAD_FB");
    world_levers(0u, 1);
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 44u << 8, 4);
    expect(c.err == MCP_E_TOO_BIG && g_c.bsend.phase == BS_NONE, "over 8 MB: TOO_BIG");
    px.free_bytes[PLAT_REGION_SYSTEM] = 1024u * 1024u + 2u * 192000u - 1u;
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 2u << 8, 4);
    expect(c.err == MCP_E_LOW_MEMORY && g_c.low_memory == 1u && px.burst_held == 0, "one byte under the floor: LOW_MEMORY");
    px.free_bytes[PLAT_REGION_SYSTEM] = 12u << 20;
    px.menu_open = 1;
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 1u << 8, 4);
    expect(c.err == MCP_E_LOW_MEMORY, "menu open: no burst");
    px.menu_open = 0;
    g_c.low_memory = 0u;
    expect(px_hold(4096u) == 0, "hold one page");
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 1u << 8, 4);
    expect(c.err == MCP_E_BUSY && px.burst_held == 0 && g_c.low_memory == 0u, "a burst is refused with BUSY while any arena is held, the low-memory flag stays 0");
    px_unhold();
    g_c.burst_take = NULL;
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 1u << 8, 4);
    expect(c.err == MCP_E_UNSUPPORTED, "no burst hooks: UNSUPPORTED");
    g_c.burst_take = px_burst_take;
    /* a burst in progress: BUSY, and a SHOT meanwhile goes strip (no other arena while it is held) */
    {
        Col a = selftest(&g_sb, &g_mb, SELFTEST_BURST, 3u << 8, 1); /* one pass: first capture */
        Col b = selftest(&g_sb, &g_mb, SELFTEST_BURST, 1u << 8, 1);
        Col sh;
        expect(a.oks == 0 && a.err == 0 && b.err == MCP_E_BUSY, "a second burst while one is held: BUSY");
        sh = do_shot(3, 0);
        expect(sh.ends == 1 && sh.err == 0, "a shot during the burst works");
        {
            ShotHdr h;
            (void)shot_hdr_decode(g_f[0].p, &h);
        }
        expect((px.arena_refused > 0u) && px.arena_live == 1, "and takes no arena of its own");
        col_run(&g_sb, &g_mb, &a, 60);
        expect(a.ends == 1 && a.data_len == 3u * 192000u, "the burst still finishes");
    }
}

static void stop_cases(void)
{
    Col c;
    unsigned i;
    /* the peer stalls after the OK */
    world_levers(0u, 1);
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 3u << 8, 4);
    expect(c.oks == 1 && c.ends == 0 && px.burst_held == 1, "burst under way after capture");
    px.net_room_on = 1;
    px.net_room = 0u;
    for (i = 0; i < 90u && !c.closed; i++) {
        px.now_ms += 1000u;
        if (session_pump(&g_sb) != 0) {
            c.closed = 1;
        }
    }
    expect(c.closed == 1, "a peer that reads nothing ends the burst after the stall rule");
    session_wipe(&g_sb);
    check_idle("peer stall: arena freed, hold released");
    /* the floor drops mid-burst, in the capture phase and in the send phase */
    world_levers(0u, 1);
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 6u << 8, 1);
    expect(c.oks == 0 && g_c.bsend.phase == BS_CAPTURE, "capturing");
    px.free_bytes[PLAT_REGION_SYSTEM] = 1024u * 1024u - 1u;
    col_run(&g_sb, &g_mb, &c, 4);
    expect(c.err == MCP_E_LOW_MEMORY && !c.closed && g_c.low_memory == 1u, "floor drop while capturing: LOW_MEMORY");
    check_idle("floor drop (capture): arena freed");
    world_levers(0u, 1);
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 3u << 8, 4);
    expect(c.oks == 1 && c.ends == 0, "sending");
    px.free_bytes[PLAT_REGION_SYSTEM] = 1024u * 1024u - 1u;
    col_run(&g_sb, &g_mb, &c, 4);
    expect(c.err == MCP_E_LOW_MEMORY && !c.closed, "floor drop while sending: LOW_MEMORY after the frames already sent");
    check_idle("floor drop (send): arena freed");
    /* the connection ends */
    world_levers(0u, 1);
    c = selftest(&g_sb, &g_mb, SELFTEST_BURST, 3u << 8, 4);
    expect(c.oks == 1 && px.burst_held == 1 && g_c.link.send_active == 1u, "held");
    session_wipe(&g_sb);
    check_idle("connection end: arena freed, hold released");
    /* the send test ends with its connection too */
    world_levers(0u, 1);
    c = selftest(&g_sb, &g_mb, SELFTEST_SENDTEST, 1000000u, 1);
    expect(g_c.link.send_active == 1u, "send test holds");
    session_wipe(&g_sb);
    check_idle("send test: released with the connection");
}

/* ---- the total-held cap ------------------------------------------------------------------------------------------ */

static uint32_t g_held_seen;

static unsigned shot_flags_with(size_t cap, size_t hold, size_t hold2, uint64_t free_sys)
{
    Col c;
    ShotHdr h;
    world_levers(0u, 0);
    px.regs[0].fmt = 2u | 0x20u; /* 3D: top, bottom and the right eye, 537,600 bytes in all, largest 192,000 */
    (void)px_fake_paint(0);
    g_c.held_cap = (uint32_t)cap;
    px.cap_bytes = cap;
    if (free_sys != 0u) {
        px.free_bytes[PLAT_REGION_SYSTEM] = free_sys;
    }
    if (hold != 0u) {
        expect(px_hold(hold) == 0, "hold");
    }
    if (hold2 != 0u) {
        expect(px_hold(hold2) == 0, "hold2");
    }
    c = do_shot(7, 0);
    expect(c.ends == 1 && c.err == 0 && c.data_len == 537600u, "the shot completes");
    (void)shot_hdr_decode(g_f[0].p, &h);
    px_unhold();
    c = selftest(&g_s, &g_m, SELFTEST_TIMING, 0u, 4);
    g_held_seen = (c.oks == 1 && c.data_len >= 76u) ? rd_u32(g_data + 64) : 0xFFFFFFFFu;
    return h.flags;
}

static void test_cap(void)
{
    const size_t cap = 983040u; /* 960 KB, the selectable setting */
    const uint64_t fl = 1024u * 1024u;
    unsigned f;
    /* default: held_cap 0, no cap beyond the floor */
    f = shot_flags_with(0u, 0u, 0u, 0u);
    expect((f & (SHOT_F_SPLIT | SHOT_F_STRIP)) == 0u && g_held_seen == 540672u, "default, nothing held: whole, held_at_take = the arena");
    f = shot_flags_with(0u, 512u * 1024u, 0u, 0u);
    expect((f & (SHOT_F_SPLIT | SHOT_F_STRIP)) == 0u && g_held_seen == 512u * 1024u + 540672u, "default, a 512 KB job: whole, held_at_take");
    f = shot_flags_with(0u, 512u * 1024u, 64u * 1024u, 0u);
    expect((f & (SHOT_F_SPLIT | SHOT_F_STRIP)) == 0u && g_held_seen == 576u * 1024u + 540672u, "default, job + stream: whole");
    f = shot_flags_with(0u, cap, 0u, 0u);
    expect((f & (SHOT_F_SPLIT | SHOT_F_STRIP)) == 0u, "default, the 960 KB debug hold: whole");
    f = shot_flags_with(0u, 0u, 0u, fl + 192000u);
    expect((f & SHOT_F_SPLIT) != 0u && (f & SHOT_F_STRIP) == 0u, "default, free = floor + largest: split");
    f = shot_flags_with(0u, 0u, 0u, fl + 192000u - 1u);
    expect((f & SHOT_F_STRIP) != 0u && g_held_seen == 0u, "default, free = floor + largest - 1: strip, nothing held");
    /* the 960 KB setting */
    f = shot_flags_with(cap, 0u, 0u, 0u);
    expect((f & (SHOT_F_SPLIT | SHOT_F_STRIP)) == 0u, "cap 960 KB, nothing held: whole (540,672 B)");
    f = shot_flags_with(cap, 512u * 1024u, 0u, 0u);
    expect((f & SHOT_F_SPLIT) != 0u && (f & SHOT_F_STRIP) == 0u, "cap, a 512 KB job: split");
    f = shot_flags_with(cap, 512u * 1024u, 64u * 1024u, 0u);
    expect((f & SHOT_F_SPLIT) != 0u && (f & SHOT_F_STRIP) == 0u, "cap, a job and a 64 KB stream: split");
    f = shot_flags_with(cap, cap, 0u, 0u);
    expect((f & SHOT_F_STRIP) != 0u, "cap, the 960 KB hold: strip");
}

/* ---- the split groups (S1-2, PLAN 2.4 rev4) ------------------------------------------------------------------------ */

#define SPLIT_RATE 192000u /* bytes a second in fake time: 192,000 bytes take exactly 1000 ms */
#define PIC_MAX 540000u

typedef struct {
    ShotHdr h[3];
    unsigned nh;
    size_t arena_last;
    unsigned long takes;
    uint32_t gap;       /* the longest wait between two kernel copies, ms: the gap between two captures */
    size_t data_len;
    int ok;
    unsigned live; /* headers with a non-zero tick */
    uint32_t rec_gap; /* split_gap of the timing record */
} SplitRun;

static uint32_t g_copy_ms[4096];
static unsigned long g_copy_n;
static uint8_t g_pic[2][PIC_MAX];

static void copy_clock(unsigned long idx)
{
    (void)idx;
    if (g_copy_n < 4096u) {
        g_copy_ms[g_copy_n++] = px.now_ms;
    }
}

static uint32_t copy_gap(void)
{
    uint32_t worst = 0;
    unsigned long i;
    for (i = 1; i < g_copy_n; i++) {
        if (g_copy_ms[i] - g_copy_ms[i - 1u] > worst) {
            worst = g_copy_ms[i] - g_copy_ms[i - 1u];
        }
    }
    return worst;
}

/* One SHOT of `mask` with `above` bytes free over the floor (0 = plenty); keep gets the data. */
static SplitRun split_run(unsigned mask, int three_d, uint64_t above, int arena_refusals, uint8_t *keep)
{
    SplitRun r;
    Col c;
    unsigned i;
    memset(&r, 0, sizeof r);
    world_levers(0u, 0);
    if (three_d) {
        px.regs[0].fmt = 2u | 0x20u;
        (void)px_fake_paint(0);
    }
    if (above != 0u) {
        px.free_bytes[PLAT_REGION_SYSTEM] = 1024u * 1024u + above;
    }
    px.send_rate_bps = SPLIT_RATE;
    px.arena_fail = arena_refusals;
    px.hook = copy_clock;
    g_copy_n = 0;
    c = do_shot(mask, SHOT_END_HASH);
    px.hook = NULL;
    r.ok = (c.ends == 1 && c.err == 0 && hash_ok(&c) && c.ok_len % SHOT_HDR_LEN == 0u) ? 1 : 0;
    r.nh = (unsigned)(c.ok_len / SHOT_HDR_LEN);
    for (i = 0; i < r.nh && i < 3u; i++) {
        (void)shot_hdr_decode(c.ok + i * SHOT_HDR_LEN, &r.h[i]);
    }
    for (i = 0; i < r.nh && i < 3u; i++) {
        r.live += (r.h[i].tick != 0u) ? 1u : 0u;
    }
    r.arena_last = px.arena_last;
    r.takes = px.arena_takes;
    r.gap = copy_gap();
    r.data_len = c.data_len;
    if (keep != NULL && c.data_len <= PIC_MAX) {
        memcpy(keep, g_data, c.data_len);
    }
    {
        Col t = selftest(&g_s, &g_m, SELFTEST_TIMING, 0u, 4);
        r.rec_gap = (t.oks == 1 && t.data_len >= 76u) ? rd_u32(g_data + 68) : 0xFFFFFFFFu;
    }
    return r;
}

/* The picture of screen `id` inside a run's data, or NULL. */
static const uint8_t *pic_of(const SplitRun *r, const uint8_t *data, unsigned id, uint32_t *bytes)
{
    uint32_t off = 0;
    unsigned i;
    for (i = 0; i < r->nh && i < 3u; i++) {
        if (r->h[i].screen == id) {
            *bytes = r->h[i].bytes;
            return data + off;
        }
        off += r->h[i].bytes;
    }
    return NULL;
}

/* Every screen of `a` is byte for byte the same picture as in `b`. */
static int same_pictures(const SplitRun *a, const uint8_t *da, const SplitRun *b, const uint8_t *db)
{
    unsigned i;
    if (a->nh != b->nh || a->data_len != b->data_len) {
        return 0;
    }
    for (i = 0; i < a->nh && i < 3u; i++) {
        uint32_t na = 0;
        uint32_t nb = 0;
        const uint8_t *pa = pic_of(a, da, a->h[i].screen, &na);
        const uint8_t *pb = pic_of(b, db, a->h[i].screen, &nb);
        if (pa == NULL || pb == NULL || na != nb || memcmp(pa, pb, na) != 0) {
            return 0;
        }
    }
    return 1;
}

static int order_is(const SplitRun *r, unsigned a, unsigned b, unsigned c3)
{
    return r->nh >= 2u && r->h[0].screen == a && r->h[1].screen == b && (r->nh < 3u || r->h[2].screen == c3);
}

static int all_flag(const SplitRun *r, uint8_t flag)
{
    unsigned i;
    for (i = 0; i < r->nh && i < 3u; i++) {
        if ((r->h[i].flags & flag) == 0u) {
            return 0;
        }
    }
    return r->nh > 0u;
}

static void test_split_groups(void)
{
    SplitRun whole7, r;
    SplitRun whole3;
    SplitRun whole5;
    SplitRun whole6;
    /* the baselines: plenty of room, whole, ascending headers */
    whole7 = split_run(7, 1, 0u, 0, g_pic[0]);
    expect(whole7.ok && whole7.nh == 3u && order_is(&whole7, 0, 1, 2) && !all_flag(&whole7, SHOT_F_SPLIT) && whole7.gap == 0u &&
               whole7.data_len == 537600u, "mask 7, 3D, plenty free: whole, headers ascending, the captures in one instant");
    expect(whole7.h[0].flags & SHOT_F_3D, "mask 7: the top is flagged 3D");
    expect(whole7.live == 3u && whole7.rec_gap == 0u, "whole: every header keeps its tick, split_gap 0");
    /* mask 7: free fits the eyes together but not all three: one group of two, then the bottom */
    r = split_run(7, 1, 384000u, 0, g_pic[1]);
    expect(r.ok && all_flag(&r, SHOT_F_SPLIT) && !all_flag(&r, SHOT_F_STRIP), "mask 7, room for the eyes together: split");
    expect(order_is(&r, 0, 2, 1), "mask 7, pair: headers in capture order left, right, bottom, no screen twice");
    expect(r.takes == 1u && r.arena_last == 384000u, "mask 7, pair: one arena holding both eyes");
    expect(r.live == 2u && r.h[0].tick != 0u && r.h[1].tick != 0u && r.h[2].tick == 0u, "mask 7, pair: the eyes carry a tick, the bottom (captured later) tick 0");
    expect(r.rec_gap > 0u && r.rec_gap != 0xFFFFFFFFu, "mask 7, pair: the record's split_gap is the (fake-tick) gap between the groups");
    expect(r.gap >= 2000u && r.gap < 2050u, "mask 7, pair: the gap before the bottom is the send of the eyes (2000 ms at 192,000 B/s)");
    expect(g_copy_ms[0] == g_copy_ms[23], "mask 7, pair: the two eyes (24 copies) are one instant");
    expect(same_pictures(&r, g_pic[1], &whole7, g_pic[0]), "mask 7, pair: pictures byte-equal to whole");
    /* the pair does not fit, one screen does: left, right, bottom, one at a time */
    r = split_run(7, 1, 383999u, 0, g_pic[1]);
    expect(r.ok && all_flag(&r, SHOT_F_SPLIT) && order_is(&r, 0, 2, 1), "mask 7, one byte short for the pair: split, left, right, bottom");
    expect(r.takes == 1u && r.arena_last == 192000u, "mask 7, singles: one arena of the largest screen");
    expect(r.live == 1u && r.h[0].tick != 0u && r.h[1].tick == 0u && r.h[2].tick == 0u, "mask 7, singles: only the first screen carries a tick");
    expect(r.rec_gap > 0u && r.rec_gap != 0xFFFFFFFFu, "mask 7, singles: split_gap spans the first to the last capture");
    expect(r.gap >= 1000u && r.gap < 1050u, "mask 7, singles: the gap is one screen's send");
    expect(same_pictures(&r, g_pic[1], &whole7, g_pic[0]), "mask 7, singles: pictures byte-equal to whole");
    r = split_run(7, 1, 192000u, 0, g_pic[1]);
    expect(r.ok && all_flag(&r, SHOT_F_SPLIT) && r.arena_last == 192000u, "mask 7, room for one screen only: still split");
    /* not even one screen: strip, ascending, same pictures */
    r = split_run(7, 1, 191999u, 0, g_pic[1]);
    expect(r.ok && all_flag(&r, SHOT_F_STRIP) && order_is(&r, 0, 1, 2) && r.takes == 0u, "mask 7, no screen fits: strip, headers ascending");
    expect(same_pictures(&r, g_pic[1], &whole7, g_pic[0]), "mask 7, strip: pictures byte-equal to whole");
    /* the pair arena refused: one screen at a time next */
    r = split_run(7, 1, 384000u, 1, g_pic[1]);
    expect(r.ok && all_flag(&r, SHOT_F_SPLIT) && r.takes == 2u && r.arena_last == 192000u && order_is(&r, 0, 2, 1),
           "mask 7, the pair arena refused: the singles are tried next");
    r = split_run(7, 1, 537600u, 2, g_pic[1]);
    expect(r.ok && all_flag(&r, SHOT_F_SPLIT) && r.takes == 3u && order_is(&r, 0, 2, 1), "mask 7, whole refused, pair refused: singles");
    r = split_run(7, 1, 537600u, 3, g_pic[1]);
    expect(r.ok && all_flag(&r, SHOT_F_STRIP) && r.takes == 3u && order_is(&r, 0, 1, 2), "mask 7, all three refused: strip");
    /* mask 3 (two screens, 2D): the smaller screen first */
    whole3 = split_run(3, 0, 0u, 0, g_pic[0]);
    expect(whole3.ok && order_is(&whole3, 0, 1, 0) && whole3.nh == 2u && whole3.data_len == 345600u, "mask 3: whole, top then bottom");
    r = split_run(3, 0, 345599u, 0, g_pic[1]);
    expect(r.ok && all_flag(&r, SHOT_F_SPLIT) && r.nh == 2u && r.h[0].screen == 1u && r.h[1].screen == 0u,
           "mask 3, one byte short: split, the bottom (the smaller) first");
    expect(r.takes == 1u && r.arena_last == 192000u && r.gap >= 800u && r.gap < 850u,
           "mask 3, split: the arena of the larger screen, and the gap is the bottom's send (800 ms)");
    expect(same_pictures(&r, g_pic[1], &whole3, g_pic[0]), "mask 3, split: pictures byte-equal to whole");
    expect(r.live == 1u && r.h[0].tick != 0u && r.h[1].tick == 0u && r.rec_gap > 0u && r.rec_gap != 0xFFFFFFFFu,
           "mask 3, split: the first header has a tick, the second 0, split_gap set");
    expect(whole3.live == 2u, "mask 3, whole: both ticks kept");
    r = split_run(3, 0, 191999u, 0, g_pic[1]);
    expect(r.ok && all_flag(&r, SHOT_F_STRIP) && r.h[0].screen == 0u && r.h[1].screen == 1u, "mask 3, nothing fits: strip, ascending");
    /* mask 5 (top and right eye) and mask 6 (bottom and right eye) */
    whole5 = split_run(5, 1, 0u, 0, g_pic[0]);
    expect(whole5.ok && whole5.nh == 2u && order_is(&whole5, 0, 2, 0), "mask 5: whole, left then right");
    r = split_run(5, 1, 383999u, 0, g_pic[1]);
    expect(r.ok && all_flag(&r, SHOT_F_SPLIT) && r.nh == 2u && r.h[0].screen == 0u && r.h[1].screen == 2u && r.arena_last == 192000u,
           "mask 5, short: split, left then right (a tie keeps the order)");
    expect(same_pictures(&r, g_pic[1], &whole5, g_pic[0]), "mask 5, split: pictures byte-equal to whole");
    whole6 = split_run(6, 1, 0u, 0, g_pic[0]);
    expect(whole6.ok && whole6.nh == 2u && order_is(&whole6, 1, 2, 0), "mask 6: whole, bottom then right");
    r = split_run(6, 1, 345599u, 0, g_pic[1]);
    expect(r.ok && all_flag(&r, SHOT_F_SPLIT) && r.nh == 2u && r.h[0].screen == 1u && r.h[1].screen == 2u,
           "mask 6, short: split, the bottom (the smaller) first, then the right eye");
    expect(same_pictures(&r, g_pic[1], &whole6, g_pic[0]), "mask 6, split: pictures byte-equal to whole");
    /* the right eye never asked for: mask 3 on a 3D top sends the left eye only, as before */
    r = split_run(3, 1, 345599u, 0, g_pic[1]);
    expect(r.ok && r.nh == 2u && r.data_len == 345600u && r.h[0].screen == 1u, "a 3D top without the right eye asked: two screens, the bottom first in split");
    /* the order does not depend on the levers: s1 (64 KB frames) */
    world_levers(LEVER_S1, 0);
    px.regs[0].fmt = 2u | 0x20u;
    (void)px_fake_paint(0);
    px.free_bytes[PLAT_REGION_SYSTEM] = 1024u * 1024u + 384000u;
    {
        Col c = do_shot(7, SHOT_END_HASH);
        expect(c.ends == 1 && hash_ok(&c) && c.data_len == 537600u && c.max_data == 65536u && c.ok[0] == 0u && c.ok[SHOT_HDR_LEN] == 2u &&
                   c.ok[2u * SHOT_HDR_LEN] == 1u, "lever s1: the pair groups keep their order");
    }
}

/* ---- the record, the hold -------------------------------------------------------------------------------------- */

static uint32_t g_hold_seen;
static unsigned g_hold_calls;

static void hold_hook(int conn, size_t n)
{
    (void)conn;
    (void)n;
    g_hold_seen |= link_hold_mask(&g_c.link, px.now_ms, 0);
    g_hold_calls++;
}

static void test_record_and_hold(void)
{
    Col c;
    unsigned mode;
    for (mode = 0; mode < 3u; mode++) {
        unsigned long sum;
        unsigned p;
        long diff;
        world_levers(mode == 1u ? LEVER_S1 : 0u, 0);
        if (mode == 2u) {
            px.menu_open = 1;
        }
        c = do_shot(3, SHOT_END_HASH);
        expect(c.ends == 1 && hash_ok(&c), "shot");
        sum = 0;
        for (p = 0; p < ST_PHASES; p++) {
            sum += st_phase((StPhase)p);
        }
        diff = (long)sum - (long)st_total();
        expect(st_total() > 0u && diff >= -1 && diff <= 1, "the record's phases sum to the shot's time within a tick");
        expect(st_phase(ST_COPY) > 0u && st_phase(ST_SEND) > 0u && st_phase(ST_HASH) > 0u, "copy, hash and send are all seen");
        c = selftest(&g_s, &g_m, SELFTEST_TIMING, 0u, 4);
        expect(c.oks == 1 && g_data[1] == (mode == 2u ? 2u : 0u), "record: mode");
        expect(g_data[2] == (mode == 1u ? 1u : 0u) && g_data[3] == 2u, "record: lever mask, screens");
        {
            uint32_t s2 = 0;
            for (p = 0; p < 6u; p++) {
                s2 += rd_u32(g_data + 8u + 4u * p);
            }
            expect(rd_u32(g_data + 4) == s2, "serialised phases add up to the serialised total");
            expect(rd_u32(g_data + 32) > 0u && rd_u32(g_data + 52) == 345600u, "send calls, bytes sent");
        }
    }
    /* the sleep hold: an AUTH 61 s old, a shot's send */
    world_levers(0u, 0);
    px.now_ms += 61000u;
    expect((link_hold_mask(&g_c.link, px.now_ms, 0) & (HOLD_CONTROL_RECENT | HOLD_SEND)) == 0u, "61 s on: sleep is allowed");
    px.send_hook = hold_hook;
    g_hold_seen = 0;
    g_hold_calls = 0;
    c = do_shot(3, 0);
    px.send_hook = NULL;
    expect(c.ends == 1 && g_hold_calls > 0u, "shot sent");
    expect((g_hold_seen & HOLD_SEND) != 0u && (g_hold_seen & HOLD_CONTROL_RECENT) == 0u, "sleep denied during the send, by HOLD_SEND alone");
    expect((link_hold_mask(&g_c.link, px.now_ms, 0) & (HOLD_CONTROL_RECENT | HOLD_SEND)) == 0u && g_c.link.send_active == 0u,
           "and allowed after");
    /* a failed send releases it too */
    world_levers(0u, 0);
    px.send_fail_code = -104;
    c = do_shot(1, 0);
    expect(c.closed && g_c.link.send_active == 0u, "a shot that fails releases the hold");
}

#endif /* MCP_SELFTEST */

/* ---- a release build ---------------------------------------------------------------------------------------------- */

#ifndef MCP_SELFTEST
static void test_release(void)
{
    unsigned sel;
    Col c;
    expect(shot_levers() == MCP_SHOT_LEVERS, "a release build takes its mask from the build define");
    world_levers(MCP_SHOT_LEVERS, 1);
    for (sel = SELFTEST_TIMING; sel <= SELFTEST_BURST; sel++) {
        c = selftest(&g_s, &g_m, sel, 1u, 4);
        expect(c.err == MCP_E_UNSUPPORTED && !c.closed && c.oks == 0, "SELFTEST 6 to 9 on control: UNSUPPORTED");
        c = selftest(&g_sb, &g_mb, sel, 1u, 4);
        expect(c.err == MCP_E_UNSUPPORTED && !c.closed && c.oks == 0, "SELFTEST 6 to 9 on bulk: UNSUPPORTED");
    }
    expect(shot_levers() == MCP_SHOT_LEVERS && g_c.bsend.phase == BS_NONE && g_c.link.send_active == 0u, "nothing changed");
    {
        uint8_t pl[21];
        memset(pl, 0, sizeof pl);
        pl[16] = (uint8_t)SELFTEST_FAKE_HASH;
        memset(&c, 0, sizeof c);
        expect(mac_feed(&g_m, g_s.conn, CMD_T_SELFTEST, 0, pl, 21) == 0, "feed 0x10");
        col_run(&g_s, &g_m, &c, 4);
        expect(c.err == MCP_E_UNSUPPORTED, "the 21-byte form too");
    }
    c = do_shot(1, 0);
    expect(c.ends == 1 && c.data_len == 192000u && ((MCP_SHOT_LEVERS & LEVER_S1) != 0u) == (c.max_data == 65536u),
           "a release shot follows the fixed mask");
}
#endif

int main(void)
{
    test_judge_table();
#ifndef MCP_SELFTEST
    test_release();
#else
    test_levers_independent();
    test_64k_equal();
    test_wouldblock_switch();
    test_error_cases();
    test_selftest_forms();
    test_selftest_glue();
    test_sendtest();
    test_burst_content();
    test_burst_refusals();
    stop_cases();
    test_cap();
    test_split_groups();
    test_record_and_hold();
    test_latency();
#endif
    printf("%lu checks, %d failed\n", g_checks, g_failed);
    return g_failed == 0 ? 0 : 1;
}
