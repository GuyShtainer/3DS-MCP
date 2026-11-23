/* SPDX-License-Identifier: GPL-3.0-or-later
 * WO-1 "wireless off on request" (WIRELESS-OFF.md 26.10, cases C1 to C9 of the host column, C13, C15 to C18, C22, C23, C25 to C27):
 * RADIO_OFF's accept checks, exec and post, the deferred `done`, STATUS bytes 130 to 135, over the in-memory loopbacks and the
 * fake radio of plat_posix.c. Time is a counter the test advances (px.manual_time). Keys and op ids are throwaway values.
 * Every test that makes the off call ends with the fake byte on and the note gone (checked by clean_end).
 * Built three ways (host/Makefile): this file as is, with MCP_RADIO_UNDER_LOCK 1 (test_radio_lock), and with MCP_RADIO 0
 * (test_radio_off: the console form of every set).
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/cmd_stream.h"
#include "../src/core/netctl.h"
#include "plat_mem.h"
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

#define NS 3
static Session g_s[NS];
static MacSide g_m[NS];
static CmdCtx g_c;
static Journal g_j;
static uint8_t g_out[8192];
static RFrame g_f[16];

static void world(int arm)
{
    int i;
    px_fake_reset();
    px.manual_time = 1;
    px.have_key = 1;
    tm_key(px.key);
    px.arm_enabled = arm;
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    memset(&g_j, 0, sizeof g_j);
    (void)journal_load(&g_j, 1u);
    cmd_init(&g_c, 1u, 0u, 1024u * 1024u, px.now_ms);
    g_c.journal = &g_j;
    g_c.auto_worker = 0;
#if MCP_RADIO
    cmd_radio_init(&g_c);
#endif
    for (i = 0; i < NS; i++) {
        memset(&g_s[i], 0, sizeof g_s[i]);
        mac_init(&g_m[i]);
    }
}

static int open_role(int i, unsigned role)
{
    int step = 0;
    mac_init(&g_m[i]);
    if (session_open(&g_s[i], PX_LOOP_BASE + i, &g_c) != 0) {
        return -1;
    }
    return loop_open(&g_s[i], &g_m[i], role, &step);
}

static void drop(int i)
{
    session_wipe(&g_s[i]);
    px_loop_reset(PX_LOOP_BASE + i);
}

static void ctl(void) /* session 0, control, fresh */
{
    drop(0);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control session opens");
}

static void work(void)
{
    unsigned n;
    for (n = 0; n < 200u && cmd_worker_step(&g_c) != 0; n++) {
    }
}

static int collect(int i, int *closed)
{
    size_t got;
    *closed = 0;
    got = pump_drain(&g_s[i], closed, g_out, sizeof g_out);
    return (got == 0u) ? 0 : mac_parse(&g_m[i], g_out, got, g_f, 16u);
}

static unsigned err_of(const RFrame *f)
{
    return (f->h.type == PT_ERR && f->h.len == 6u) ? rd_u16(f->p) : 0u;
}

__attribute__((unused)) static uint32_t detail_of(const RFrame *f)
{
    return (f->h.type == PT_ERR && f->h.len == 6u) ? rd_u32(f->p + 2) : 0xDEADBEEFu;
}

static int xchg(int i, uint8_t type, const uint8_t *p, size_t n, int *closed)
{
    int rc = collect(i, closed);
    (void)rc;
    expect(mac_feed(&g_m[i], g_s[i].conn, type, 0, p, n) == 0, "feed");
    rc = collect(i, closed);
    if (rc == 0 && !*closed) {
        work();
        rc = collect(i, closed);
    }
    return rc;
}

static void mkid(uint8_t id[16], uint8_t seed)
{
    unsigned k;
    wr_u32(id, g_j.boot);
    wr_u32(id + 4, journal_current_line(&g_j));
    for (k = 0; k < 8u; k++) {
        id[8u + k] = (uint8_t)(seed * 16u + k * 3u + 1u);
    }
}

static size_t off_payload(uint8_t pl[20], const uint8_t id[16], uint32_t secs)
{
    memcpy(pl, id, 16u);
    wr_u32(pl + 16, secs);
    return 20u;
}

__attribute__((unused)) static unsigned query(int i, const uint8_t id[16], unsigned *code)
{
    int closed;
    int n = xchg(i, CMD_T_OP_QUERY, id, 16u, &closed);
    if (n != 1 || g_f[0].h.type != PT_OK || g_f[0].h.len < 1u) {
        return 0xFFu;
    }
    if (code != NULL) {
        *code = (g_f[0].h.len == 3u) ? rd_u16(g_f[0].p + 1) : 0u;
    }
    return g_f[0].p[0];
}

__attribute__((unused)) static unsigned query_fresh(const uint8_t id[16], unsigned *code)
{
    ctl();
    return query(0, id, code);
}

/* The status table, on a fresh control session. */
static uint8_t g_st[CMD_STATUS_LEN];
static int status(void)
{
    int closed;
    int n;
    ctl();
    n = xchg(0, PT_STATUS, NULL, 0, &closed);
    if (n != 1 || g_f[0].h.type != PT_OK || g_f[0].h.len != CMD_STATUS_LEN) {
        return 0;
    }
    memcpy(g_st, g_f[0].p, CMD_STATUS_LEN);
    return 1;
}

#if MCP_RADIO
/* ---- helpers of the off ---- */

/* RADIO_OFF through accept and exec; the OK is delivered and the post is waiting. Returns the frame count. */
static int send_off(uint8_t seed, uint32_t secs, uint8_t id[16], int *closed)
{
    uint8_t pl[20];
    ctl();
    mkid(id, seed);
    return xchg(0, CMD_T_RADIO_OFF, pl, off_payload(pl, id, secs), closed);
}

static void pass(unsigned ms)
{
    px.now_ms += ms;
    (void)cmd_worker_step(&g_c);
}

/* The off call: the post step, exactly one worker step (its tick runs first, so no pass is counted yet). */
static void run_post(void)
{
    (void)cmd_worker_step(&g_c);
}

static void drain_off(void)
{
    unsigned k;
    px.menu_open = 0;
    for (k = 0; k < 400u && px.radio.phase != RADIO_PH_IDLE; k++) {
        pass(1000u);
    }
    work();
}

static void clean_end(const char *what)
{
    char m[96];
    snprintf(m, sizeof m, "%s: the radio is on, the note gone, the network resumed", what);
    expect(px.radio.byte == 1u && px.radio.note_present == 0 && px.radio.phase == RADIO_PH_IDLE && px.radio.ncr_set == 0u, m);
}

static int accept_ok(int n, int closed)
{
    return n == 1 && g_f[0].h.type == PT_OK && g_f[0].h.len == 8u && closed;
}

static void test_c1_bounds(void)
{
    uint8_t id[16];
    uint8_t pl[20];
    int closed;
    int n;
    world(1);
    g_c.caps_extra &= ~CMD_CAP_RADIO;
    n = send_off(1, 5u, id, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_UNSUPPORTED, "C1: capability bit clear and a bad value: UNSUPPORTED first");
    n = send_off(2, 100u, id, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_UNSUPPORTED && !closed, "C1: capability bit clear: UNSUPPORTED");
    g_c.caps_extra |= CMD_CAP_RADIO;
    n = send_off(3, 0u, id, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BAD_FRAME && closed, "C1: 0 seconds: BAD_FRAME and close");
    n = send_off(4, 9u, id, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_TOO_BIG && detail_of(&g_f[0]) == 9u && !closed, "C1: 9: TOO_BIG, detail 9, the connection stays");
    n = send_off(5, 1209601u, id, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_TOO_BIG && detail_of(&g_f[0]) == 1209601u && !closed, "C1: 1,209,601: TOO_BIG with the value");
    expect(px.radio.note_writes == 0u && px.radio.off_calls == 0u, "C1: the refusals wrote nothing and called nothing");
    n = send_off(6, 10u, id, &closed);
    expect(accept_ok(n, closed) && rd_u32(g_f[0].p) == 10u, "C1: 10 accepted, the reply carries the seconds taken");
    run_post();
    drain_off();
    clean_end("C1 10 s");
    n = send_off(7, 1209600u, id, &closed);
    expect(accept_ok(n, closed) && rd_u32(g_f[0].p) == 1209600u, "C1: 1,209,600 accepted");
    run_post();
    expect(px.radio.deadline_ms == (uint64_t)px.radio.call_ms + 1209600000u, "C1: the deadline is a u64 of the whole 14 days");
    px.now_ms += 1209600u * 1000u - 2000u; /* one pass short of the deadline, in the 32-bit fake clock */
    drain_off();
    clean_end("C1 14 days");
    (void)pl;
}

static void test_c2_job(void)
{
    uint8_t id[16];
    uint8_t pl[20];
    int closed;
    int n;
    unsigned code = 0;
    world(1);
    g_c.link.bulk_running = 1;
    n = send_off(1, 30u, id, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && detail_of(&g_f[0]) == 0x1D01u && !closed, "C2: a bulk job running: BUSY 0x1D01");
    expect(g_c.link.bulk_running == 1 && px.radio.note_writes == 0u, "C2: the job untouched, no note");
    g_c.link.bulk_running = 0;
    g_c.job.active = 1;
    n = send_off(2, 30u, id, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && detail_of(&g_f[0]) == 0x1D01u, "C2: job.active: BUSY 0x1D01");
    g_c.job.active = 0;
    /* C2b: accepted, then a transfer that was queued ahead has begun by the time the worker gets to it */
    ctl();
    mkid(id, 3);
    expect(mac_feed(&g_m[0], g_s[0].conn, CMD_T_RADIO_OFF, 0, pl, off_payload(pl, id, 30u)) == 0, "C2b: feed");
    (void)session_pump(&g_s[0]);
    g_c.link.bulk_running = 1; /* what a PUT ahead of it does when it starts */
    work();
    n = collect(0, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && detail_of(&g_f[0]) == 0x1D01u, "C2b: exec refuses BUSY 0x1D01");
    expect(query_fresh(id, &code) == JOP_DONE_ERR && code == MCP_E_BUSY, "C2b: a `done` line with the error");
    expect(px.radio.note_writes == 0u && px.radio.note_present == 0, "C2b: no note left");
    g_c.link.bulk_running = 0;
}

static int glue_calls;
static int glue_stub(unsigned sel, uint32_t arg)
{
    (void)arg;
    glue_calls++;
    return (sel == 4u) ? 0 : PLAT_E_NOSYS;
}

static void test_c3_in_force(void)
{
    uint8_t id[16];
    uint8_t pl[5];
    int closed;
    int n;
    world(1);
    g_c.selftest_glue = glue_stub;
    n = send_off(1, 60u, id, &closed);
    expect(accept_ok(n, closed), "C3: the first off is accepted");
    run_post();
    n = send_off(2, 60u, id, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && detail_of(&g_f[0]) == 0x1D02u, "C3: an off in force: BUSY 0x1D02");
    ctl();
    pl[0] = 4u;
    wr_u32(pl + 1, 5u);
    n = xchg(0, CMD_T_SELFTEST, pl, sizeof pl, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && detail_of(&g_f[0]) == 0x1D02u && glue_calls == 0, "C3: SELFTEST 4 during a RADIO_OFF: BUSY, the glue not asked");
    drain_off();
    clean_end("C3");
    px.radio.selftest4 = 1;
    n = send_off(3, 60u, id, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && detail_of(&g_f[0]) == 0x1D02u, "C3: a SELFTEST 4 running: RADIO_OFF is BUSY 0x1D02");
    px.radio.selftest4 = 0;
    ctl();
    n = xchg(0, CMD_T_SELFTEST, pl, sizeof pl, &closed);
    expect(n == 1 && g_f[0].h.type == PT_OK && glue_calls == 1, "C3: SELFTEST 4 with no off in force reaches the glue");
}

static void test_c4_capability(void)
{
    uint8_t id[16];
    int closed;
    int n;
    world(1);
    expect((g_c.caps_extra & CMD_CAP_RADIO) != 0u, "C4: the bit is set when the service is usable");
    px.radio.not_usable = 1;
    cmd_radio_init(&g_c);
    expect((g_c.caps_extra & CMD_CAP_RADIO) == 0u, "C4: cleared when the fake says the service is not usable");
    n = send_off(1, 30u, id, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_UNSUPPORTED, "C4: UNSUPPORTED");
    expect(status() && g_st[130] == 0xFFu && g_st[131] == 0xFFu && rd_u32(g_st + 132) == 0xFFFFFFFFu, "C4: bytes 130 to 135 read not-read");
    px.radio.not_usable = 0;
    cmd_radio_init(&g_c);
    expect((g_c.caps_extra & CMD_CAP_RADIO) != 0u, "C4: set again when usable");
}

static void test_c5_note_fail(void)
{
    uint8_t id[16];
    int closed;
    int n;
    unsigned code = 0;
    static StreamCtx sc;
    world(1);
    memset(&sc, 0, sizeof sc);
    sc.running = 1;
    g_c.stream = &sc;
    px.arm_cur[0] = 2u;
    px.radio.svc_on[0] = 1;
    px.radio.note_fail = PLAT_E_IO;
    n = send_off(1, 30u, id, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_IO && detail_of(&g_f[0]) == (uint32_t)PLAT_E_IO && !closed, "C5: the note write fails: ERR IO with the PLAT_E code, the link stays");
    expect(px.arm_cur[0] == 2u && sc.running == 1u && px.radio.off_calls == 0u && px.radio.ncr_set == 0u, "C5: nothing disarmed, the stream on, no off call");
    expect(query_fresh(id, &code) == JOP_DONE_ERR && code == MCP_E_IO, "C5: a `done` line with IO");
    expect(status() && g_st[130] == 9u, "C5: byte 130 = 9");
    px.radio.note_fail = 0;
    n = send_off(2, 10u, id, &closed);
    expect(accept_ok(n, closed), "C5: a later try works");
    run_post();
    drain_off();
    clean_end("C5");
    expect(status() && g_st[130] == 1u, "C5: the next off ended by the timer: byte 130 = 1, no longer 9");
    g_c.stream = NULL;
}

static void test_c6_stops_and_refusals(void)
{
    uint8_t id[16];
    int closed;
    int n;
    static StreamCtx sc;
    world(1);
    memset(&sc, 0, sizeof sc);
    sc.running = 1;
    g_c.stream = &sc;
    px.arm_cur[0] = 2u;
    px.arm_cur[1] = 2u;
    px.radio.svc_on[0] = 1;
    px.radio.svc_on[1] = 1;
    n = send_off(1, 30u, id, &closed);
    expect(accept_ok(n, closed) && g_f[0].p[4] == 7u && g_f[0].p[5] == 0u && g_f[0].p[6] == 0u && g_f[0].p[7] == 0u,
           "C6: stop bits 0, 1 and 2 for the stream, input and the debugger armed by the link");
    run_post();
    expect(px.arm_cur[0] == 0u && px.arm_cur[1] == 0u, "C6: the post disarmed what the link armed");
    drain_off();
    clean_end("C6 stops");
    g_c.stream = NULL;
    world(1);
    px.radio.svc_on[0] = 1;
    px.arm_cur[0] = 1u; /* by hand */
    n = send_off(2, 30u, id, &closed);
#if MCP_RADIO_UNDER_LOCK
    expect(accept_ok(n, closed) && g_f[0].p[4] == 0u, "C6: input on by hand with MCP_RADIO_UNDER_LOCK 1: accepted, checks 5 skipped");
    run_post();
    expect(px.arm_cur[0] == 1u, "C6: a hand-started service is left as it was");
    drain_off();
    clean_end("C6 under lock");
#else
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && detail_of(&g_f[0]) == 0x1D03u && !closed, "C6: input on by hand: BUSY 0x1D03");
    expect(px.arm_cur[0] == 1u && px.radio.note_writes == 0u && px.radio.off_calls == 0u, "C6: nothing changed");
    px.radio.svc_on[0] = 0;
    px.arm_cur[0] = 0u;
    px.radio.svc_on[1] = 1;
    px.arm_cur[1] = 1u;
    n = send_off(3, 30u, id, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && detail_of(&g_f[0]) == 0x1D03u, "C6: the debugger on by hand: BUSY 0x1D03");
    px.arm_cur[1] = 2u; /* by the link: not by hand */
    n = send_off(4, 10u, id, &closed);
    expect(accept_ok(n, closed) && g_f[0].p[4] == 4u, "C6: armed by the link does not count as by hand");
    run_post();
    drain_off();
    clean_end("C6 link-armed");
#endif
    px.radio.svc_on[1] = 0;
    px.radio.forced = 1;
    n = send_off(5, 30u, id, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && detail_of(&g_f[0]) == 0x1D05u, "C6: a forced wireless connection: BUSY 0x1D05");
    px.radio.forced = 0;
}

static void test_c7_c15_journal_and_landing(void)
{
    uint8_t id[16];
    int closed;
    int n;
    unsigned code = 0;
    world(1);
    px.radio.land_mode = PX_LAND_PASSES;
    px.radio.land_passes = 3u;
    n = send_off(1, 40u, id, &closed);
    expect(accept_ok(n, closed), "C7: accepted");
    run_post();
    expect(query_fresh(id, &code) == JOP_STARTED, "C7/C22: begin only: OP_QUERY answers 1 started between the post and the deferred done");
    pass(1000u);
    pass(1000u);
    expect(px.radio.phase == RADIO_PH_OFF_PENDING && px.radio.end == 0u, "C15: two passes: still waiting, no hand-on read from the early on readings");
    expect(query_fresh(id, &code) == JOP_STARTED, "C15: still started");
    pass(1000u);
    expect(px.radio.phase == RADIO_PH_OFF && px.radio.count == 1u, "C15: the byte lands on the third pass: OFF");
    expect(query_fresh(id, &code) == JOP_DONE_OK, "C7/C15/C22: done ok at the first off reading");
    drain_off();
    clean_end("C7 landing");
    expect(g_c.radio.pending_done == 0u, "C7: the deferred done flag is cleared");
}

static void test_c7_post_failures(void)
{
    uint8_t id[16];
    int closed;
    int n;
    unsigned code = 0;
    PlatRadioState st;
    world(1);
    px.radio.park_timeout = 1;
    n = send_off(1, 30u, id, &closed);
    expect(accept_ok(n, closed), "C7: accepted");
    run_post();
    pass(0u);
    expect(query_fresh(id, &code) == JOP_DONE_ERR && code == MCP_E_IO, "C7/C27: a park timeout: done IO");
    expect(plat_radio_state(&st) == PLAT_OK && st.done_detail == RADIO_IO_PARK && st.end == RADIO_END_PARK, "C27: detail 0x1D06");
    expect(status() && g_st[130] == 8u && g_st[131] == 0u, "C27: byte 130 = 8, no off confirmed");
    clean_end("C7 park");
    expect(px.radio.byte == 1u && px.radio.off_calls == 0u && px.radio.resume_calls == 1u && px.radio.note_deletes == 1u, "C7: the radio untouched, the link resumed, the note deleted");
    world(1);
    px.arm_cur[0] = 2u;
    px.radio.svc_on[0] = 1;
    px.radio.fail_disarm = 1;
    n = send_off(2, 30u, id, &closed);
    run_post();
    pass(0u);
    expect(accept_ok(n, closed) && query_fresh(id, &code) == JOP_DONE_ERR && code == MCP_E_IO, "C7: a link-armed service that did not stop: done IO");
    expect(status() && g_st[130] == 7u && px.radio.ncr_set == 0u && px.radio.resume_calls == 0u, "C7: byte 130 = 7, the link was never parked");
    clean_end("C7 held service");
}

static void test_c8_status_whole_off(void)
{
    uint8_t id[16];
    int closed;
    int n;
    unsigned k;
    uint32_t want;
    uint32_t got;
    world(1);
    px.radio.land_passes = 2u;
    expect(status() && g_st[130] == 0u && g_st[131] == 0u && rd_u32(g_st + 132) == 0xFFFFFFFFu, "C8: before: none, 0, no length");
    for (k = 120u; k < 130u; k++) {
        expect(g_st[k] == 0xFFu, "C8: bytes 120 to 129 are the filler");
    }
    n = send_off(1, 20u, id, &closed);
    expect(accept_ok(n, closed), "C8: accepted");
    run_post();
    drain_off();
    clean_end("C8");
    expect(status(), "C8: STATUS is 136 bytes");
    expect(g_st[130] == 1u && g_st[131] == 1u, "C8: end reason 1 (the timer), count 1");
    want = 20u * 1000u - px.radio.confirm_ms;
    got = rd_u32(g_st + 132);
    expect(got + 1000u >= want && got <= want + 30000u, "C8: off_ms runs from the first off reading to the end (the on, the assoc): at least seconds * 1000 - the confirm delay");
}

#if !MCP_RADIO_UNDER_LOCK /* with the lock held across the call, check 3c is skipped (WIRELESS-OFF.md 26.2.1) */
static void test_c13_net_held(void)
{
    uint8_t id[16];
    int closed;
    int n;
    unsigned code = 0;
    PlatRadioState st;
    world(1);
    px.radio.net_held = 1;
    n = send_off(1, 30u, id, &closed);
    run_post();
    pass(0u);
    expect(accept_ok(n, closed) && query_fresh(id, &code) == JOP_DONE_ERR && code == MCP_E_IO, "C13: minisoc still held: done IO");
    expect(plat_radio_state(&st) == PLAT_OK && st.done_detail == RADIO_IO_HELD, "C13: detail 0x1D04");
    expect(status() && g_st[130] == 7u, "C13/C27: byte 130 = 7");
    expect(px.radio.off_calls == 0u && px.radio.byte == 1u && px.radio.resume_calls == 1u, "C13: the radio untouched, the link resumed");
    clean_end("C13");
}
#endif

static void test_c16_menu(void)
{
    uint8_t id[16];
    int closed;
    int n;
    unsigned k;
    unsigned code = 0;
    world(1);
    px.radio.land_mode = PX_LAND_AT_MENU_CLOSE;
    px.menu_open = 1;
    n = send_off(1, 40u, id, &closed);
    run_post();
    for (k = 0; k < 30u; k++) {
        pass(1000u);
    }
    expect(accept_ok(n, closed) && px.radio.phase == RADIO_PH_OFF_PENDING && px.radio.done == RADIO_DONE_PENDING, "C16: 30 s with the menu open: no failure");
    px.menu_open = 0;
    pass(1000u);
    expect(px.radio.phase == RADIO_PH_OFF && query_fresh(id, &code) == JOP_DONE_OK, "C16: the byte lands at the menu's close: done ok");
    drain_off();
    clean_end("C16 land");
    px.menu_open = 1;
    n = send_off(2, 10u, id, &closed);
    run_post();
    for (k = 0; k < 12u; k++) {
        pass(1000u);
    }
    expect(accept_ok(n, closed) && px.radio.phase != RADIO_PH_OFF && px.radio.done == RADIO_DONE_FAILED && px.radio.done_detail == RADIO_IO_NOT_SEEN,
           "C16: the deadline passes first with the menu open: ON_CONFIRM, done IO 0x1D07");
    expect(query_fresh(id, &code) == JOP_DONE_ERR && code == MCP_E_IO, "C16: journal done IO");
    drain_off();
    clean_end("C16 deadline");
    expect(status() && g_st[130] == 4u && g_st[131] == 1u, "C16/C27: reason 4, the count stays at the one confirmed off before");
}

static void test_c17_never_lands(void)
{
    uint8_t id[16];
    int closed;
    int n;
    unsigned k;
    unsigned code = 0;
    world(1);
    px.radio.land_mode = PX_LAND_NEVER;
    n = send_off(1, 60u, id, &closed);
    run_post();
    for (k = 0; k < 4u; k++) {
        pass(1000u);
    }
    expect(accept_ok(n, closed) && px.radio.phase == RADIO_PH_OFF_PENDING && px.radio.on_calls == 0u, "C17: 4 s with the menu closed: still waiting");
    pass(1500u);
    expect(px.radio.on_calls == 1u && px.radio.done == RADIO_DONE_FAILED && px.radio.pend_end == RADIO_END_NOT_CONFIRMED, "C17: after 5 s: the on call, done IO, reason 4");
    expect(query_fresh(id, &code) == JOP_DONE_ERR && code == MCP_E_IO, "C17: journal done IO");
    for (k = 0; k < 5u && px.radio.phase != RADIO_PH_SETTLE; k++) {
        pass(1000u);
    }
    expect(px.radio.phase == RADIO_PH_SETTLE && px.radio.seen_off == 0u, "C17: SETTLE with seen_off 0");
    px.radio.byte = 0u; /* our own off lands late */
    pass(1000u);
    expect(px.radio.on_calls == 2u && px.radio.late_off_calls == 1u, "C17: a fall in the settle: one more on call");
    drain_off();
    clean_end("C17");
    expect(status() && g_st[130] == 4u && rd_u32(g_st + 132) == 0u, "C17: reason stays 4, off_ms 0 (never seen)");
}

static void test_c18_not_delivered(void)
{
    uint8_t id[16];
    uint8_t pl[20];
    int closed;
    unsigned code = 0;
    unsigned k;
    world(1);
    ctl();
    mkid(id, 1);
    expect(mac_feed(&g_m[0], g_s[0].conn, CMD_T_RADIO_OFF, 0, pl, off_payload(pl, id, 30u)) == 0, "C18: feed");
    (void)session_pump(&g_s[0]);
    for (k = 0; k < 4u; k++) {
        (void)cmd_worker_step(&g_c); /* begin, exec (the note is written), the OK waits in the entry */
    }
    expect(px.radio.note_writes == 1u && px.radio.note_present == 1, "C18: the note is on the card before the OK");
    drop(0); /* the connection ends before the OK went out */
    work();
    (void)collect(0, &closed);
    expect(px.radio.note_present == 0 && px.radio.note_deletes >= 1u, "C18: the note deleted by the hook");
    expect(px.radio.off_calls == 0u && g_c.radio.pending_done == 0u, "C18: no post");
    expect(query_fresh(id, &code) == JOP_CANCELLED, "C18: journal cancel");
    clean_end("C18");
}

static void test_c25_nosys(void)
{
    uint8_t id[16];
    int closed;
    int n;
    world(0); /* no arming: plat_arm_state answers NOSYS */
    px.radio.svc_on[0] = 1;
    n = send_off(1, 30u, id, &closed);
#if MCP_RADIO_UNDER_LOCK
    expect(accept_ok(n, closed), "C25: with MCP_RADIO_UNDER_LOCK 1 the check is skipped");
    run_post();
    drain_off();
#else
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && detail_of(&g_f[0]) == 0x1D03u, "C25: NOSYS counts as by hand: BUSY 0x1D03");
#endif
    px.radio.svc_on[0] = 0;
    n = send_off(2, 10u, id, &closed);
    expect(accept_ok(n, closed), "C25: nothing on: accepted");
    run_post();
    drain_off();
    clean_end("C25");
}

static void test_c26_between_accept_and_exec(void)
{
    uint8_t id[16];
    uint8_t pl[20];
    int closed;
    int n;
    unsigned code = 0;
    world(1);
    ctl();
    mkid(id, 1);
    expect(mac_feed(&g_m[0], g_s[0].conn, CMD_T_RADIO_OFF, 0, pl, off_payload(pl, id, 30u)) == 0, "C26: feed");
    (void)session_pump(&g_s[0]);
    px.radio.forced = 1; /* set between accept and exec */
    work();
    n = collect(0, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && detail_of(&g_f[0]) == 0x1D05u, "C26: exec refuses BUSY 0x1D05");
    expect(query_fresh(id, &code) == JOP_DONE_ERR && code == MCP_E_BUSY, "C26: a done line with the error");
    expect(status() && g_st[130] == 0u && px.radio.note_writes == 0u, "C26: byte 130 unchanged, no note");
    px.radio.forced = 0;
    ctl();
    mkid(id, 2);
    expect(mac_feed(&g_m[0], g_s[0].conn, CMD_T_RADIO_OFF, 0, pl, off_payload(pl, id, 30u)) == 0, "C26: feed 2");
    (void)session_pump(&g_s[0]);
    px.radio.selftest4 = 1; /* an off in force by then */
    work();
    n = collect(0, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && detail_of(&g_f[0]) == 0x1D02u, "C26: an off in force by then: 0x1D02");
    expect(query_fresh(id, &code) == JOP_DONE_ERR && status() && g_st[130] == 0u, "C26: a done line, byte 130 unchanged");
    px.radio.selftest4 = 0;
}

static void test_c23_netctl(void)
{
    NetCtl n;
    netctl_init(&n);
    expect(netctl_suspend(&n, NCR_RADIO, 1000u, 0u) == NCR_RADIO && netctl_active(&n, 1000u) == NCR_RADIO, "C23: the bit parks the fake link (it is in KNOWN)");
    expect(netctl_resume(&n, NCR_RADIO) == 0u, "C23: resume clears it");
    expect(netctl_suspend(&n, 16u, 1000u, 0u) == 0u && netctl_active(&n, 1000u) == 0u, "C23: an unknown bit (16) still does nothing");
}

static void test_c27_note_failure_byte(void)
{
    uint8_t id[16];
    int closed;
    world(1);
    px.radio.note_fail = PLAT_E_NOSPC;
    (void)send_off(1, 30u, id, &closed);
    expect(status() && g_st[130] == 9u && g_st[131] == 0u, "C27: byte 130 = 9 for a note write failure");
}
#else
static void test_off_build(void)
{
    uint8_t id[16];
    uint8_t pl[20];
    int closed;
    int n;
    world(1);
    expect(CMD_STATUS_LEN == 120u, "MCP_RADIO 0: STATUS is 120 bytes");
    expect((g_c.caps_extra & (1u << 14)) == 0u, "MCP_RADIO 0: capability bit 14 clear");
    ctl();
    mkid(id, 1);
    n = xchg(0, 0x1Du, pl, off_payload(pl, id, 30u), &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_UNSUPPORTED, "MCP_RADIO 0: type 0x1D answers UNSUPPORTED");
    expect(status() && g_f[0].h.len == 120u, "MCP_RADIO 0: STATUS reply has 120 bytes");
}
#endif

int main(void)
{
#if MCP_RADIO
    test_c1_bounds();
    test_c2_job();
    test_c3_in_force();
    test_c4_capability();
    test_c5_note_fail();
    test_c6_stops_and_refusals();
    test_c7_c15_journal_and_landing();
    test_c7_post_failures();
    test_c8_status_whole_off();
#if !MCP_RADIO_UNDER_LOCK
    test_c13_net_held();
#endif
    test_c16_menu();
    test_c17_never_lands();
    test_c18_not_delivered();
    test_c23_netctl();
    test_c25_nosys();
    test_c26_between_accept_and_exec();
    test_c27_note_failure_byte();
#else
    test_off_build();
#endif
    printf("%lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}
