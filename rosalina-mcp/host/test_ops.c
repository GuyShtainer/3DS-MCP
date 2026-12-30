/* SPDX-License-Identifier: GPL-3.0-or-later
 * M1b-2 "Ops, progress and faults": the op id check, the pending list, OP_QUERY (one test per row of PROTOCOL 4.1's
 * table), PROGRESS and its 5 s rule, REBOOT, SELF_REMOVE, over the in-memory loopbacks and the in-memory card. Time is a
 * counter (px.manual_time) the test advances. Keys and op ids here are throwaway values made by the test.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/cmd_fs.h"
#include "../src/core/fsseq.h"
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

#define NS 4
static Session g_s[NS];
static MacSide g_m[NS];
static CmdCtx g_c;
static Journal g_j;
static Journal g_j2;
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
    plat_mem_put(SELF_REMOVE_CXI, "module", 6u);
    memset(&g_j, 0, sizeof g_j);
    (void)journal_load(&g_j, 1u);
    cmd_init(&g_c, 1u, 0u, 1024u * 1024u, px.now_ms);
    g_c.journal = &g_j;
    g_c.auto_worker = 0;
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

static void drop(int i) /* the connection ends: the glue wipes the session */
{
    session_wipe(&g_s[i]);
    px_loop_close(PX_LOOP_BASE + i);
}

static void work(void)
{
    unsigned n;
    for (n = 0; n < 200u && cmd_worker_step(&g_c) != 0; n++) {
    }
}

/* Pump session i, take what it sent, parse into g_f. Returns the frame count (-1 on a bad frame); *closed set when the pump
 * asked to close. */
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

/* One command: send, let the network thread accept it, run the worker, deliver. */
static int xchg(int i, uint8_t type, const uint8_t *p, size_t n, int *closed)
{
    int rc = collect(i, closed); /* nothing yet; keeps the helper symmetrical */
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

static size_t with_id(uint8_t *pl, const uint8_t id[16], const uint8_t *args, size_t n)
{
    memcpy(pl, id, 16u);
    memcpy(pl + 16, args, n);
    return 16u + n;
}

/* OP_QUERY on control session i. Returns the state byte, or 0xFF; *code gets the error code of state 3. */
static unsigned query(int i, const uint8_t id[16], unsigned *code)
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

static int send_only(int i, uint8_t type, const uint8_t *p, size_t n)
{
    expect(mac_feed(&g_m[i], g_s[i].conn, type, 0, p, n) == 0, "feed");
    return session_pump(&g_s[i]);
}

static void arm_cmd(int i, const uint8_t id[16], uint8_t bits, int *n_out, int *closed)
{
    uint8_t pl[17];
    *n_out = xchg(i, CMD_T_ARM, pl, with_id(pl, id, &bits, 1u), closed);
}

/* ---- OP_QUERY: one test per row ---------------------------------------------------------------------------------- */

static void test_row_done_ok(void)
{
    uint8_t id[16];
    int n;
    int closed;
    unsigned code = 99;
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    mkid(id, 1);
    arm_cmd(0, id, 3u, &n, &closed);
    expect(n == 1 && g_f[0].h.type == PT_OK && px.arm_calls == 1u, "ARM goes through the worker and is answered OK");
    expect(query(0, id, &code) == JOP_DONE_OK, "row done ok: state 2");
    expect(journal_current_line(&g_j) == 2u, "begin and done are on the journal");
}

static void test_row_done_error(void)
{
    uint8_t id[16];
    int closed;
    int n;
    unsigned code = 0;
    world(0);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0 && open_role(1, MCP_ROLE_BULK) == 0, "control and bulk");
    (void)plat_fs_delete(SELF_REMOVE_CXI); /* no module file: SELF_REMOVE is NOT_FOUND */
    mkid(id, 2);
    n = xchg(1, CMD_T_SELF_REMOVE, id, 16u, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_NOT_FOUND, "SELF_REMOVE without a module: NOT_FOUND");
    expect(query(0, id, &code) == JOP_DONE_ERR && code == MCP_E_NOT_FOUND, "row done error: state 3 with the code");
}

static void test_row_cancelled(void)
{
    uint8_t id[16];
    uint8_t fl = 0;
    uint8_t pl[17];
    unsigned code;
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    mkid(id, 3);
    expect(send_only(0, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u)) == 0, "REBOOT accepted");
    (void)cmd_worker_step(&g_c); /* begin written, OK ready, not yet sent */
    drop(0); /* the connection ends before the OK went out */
    work();
    expect(open_role(2, MCP_ROLE_CONTROL) == 0, "a new control connection");
    expect(query(2, id, &code) == JOP_CANCELLED, "row cancelled: state 4 (the reset was not made)");
    expect(px.reboot_calls == 0u && px.stop_calls == 0u, "no reboot, no stop path");
}

static void test_row_started_and_pending(void)
{
    uint8_t id[16];
    uint8_t id2[16];
    uint8_t pl[32];
    uint8_t a[5];
    int closed;
    unsigned code;
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0 && open_role(1, MCP_ROLE_BULK) == 0, "control and bulk");
    mkid(id, 4);
    wr_u32(a + 1, 0u);
    a[0] = SELFTEST_FAKE_STALL;
    wr_u32(a + 1, 20u);
    expect(send_only(1, CMD_T_SELFTEST, pl, with_id(pl, id, a, 5u)) == 0, "stall job accepted");
    work();
    expect(query(0, id, &code) == JOP_STARTED, "row started: state 1 while the stalled call runs");
    mkid(id2, 5);
    a[0] = 1;
    expect(send_only(0, CMD_T_ARM, pl, with_id(pl, id2, a, 1u)) == 0, "ARM accepted behind the stalled job");
    work();
    expect(query(0, id2, &code) == 6u, "row pending: state 6, accepted and waiting for the worker");
    (void)closed;
}

static void test_row_not_seen_and_unknown(void)
{
    uint8_t id[16];
    unsigned code;
    world(0);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    mkid(id, 6);
    expect(query(0, id, &code) == JOP_NOT_SEEN, "row not seen: state 0");
    g_j.ring_oldest_line = 50u;
    wr_u32(id + 4, 10u);
    expect(query(0, id, &code) == JOP_UNKNOWN, "row unknown: an id older than the ring");
    g_j.ring_oldest_line = 0u;
    wr_u32(id, 9u); /* ahead of this boot */
    expect(query(0, id, &code) == JOP_UNKNOWN, "row unknown: a boot count the journal does not know");
    mkid(id, 7);
    g_j.unreadable = 1;
    expect(query(0, id, &code) == JOP_UNKNOWN, "row unknown: a journal that could not be read");
    g_j.unreadable = 0;
    g_j.parse_failed = 1;
    g_j.boot_first_line = 5u;
    wr_u32(id + 4, 2u);
    expect(query(0, id, &code) == JOP_UNKNOWN, "row unknown: a skipped line, and the id is older than this boot");
}

static void test_op_id_check(void)
{
    uint8_t id[16];
    int n;
    int closed;
    uint8_t pl[17];
    uint8_t one = 1;
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    mkid(id, 8);
    wr_u32(id + 4, journal_current_line(&g_j) + 1u);
    n = xchg(0, CMD_T_ARM, pl, with_id(pl, id, &one, 1u), &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BAD_OP_ID && !closed && px.arm_calls == 0u, "a line number ahead: BAD_OP_ID");
    mkid(id, 8);
    wr_u32(id, 4u);
    n = xchg(0, CMD_T_ARM, pl, with_id(pl, id, &one, 1u), &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BAD_OP_ID && px.arm_calls == 0u, "a boot count ahead: BAD_OP_ID");
    expect(journal_current_line(&g_j) == 0u, "nothing was journaled");
    mkid(id, 8);
    arm_cmd(0, id, 1u, &n, &closed);
    expect(n == 1 && g_f[0].h.type == PT_OK, "the same id, now fine");
    arm_cmd(0, id, 1u, &n, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BAD_OP_ID && px.arm_calls == 1u, "the id again after it ran: refused, never run twice");
}

static void test_journal_refusal(void)
{
    uint8_t id[16];
    int n;
    int closed;
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    mkid(id, 9);
    plat_mem_fail_once(plat_mem_calls());
    arm_cmd(0, id, 1u, &n, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_JOURNAL && px.arm_calls == 0u, "begin cannot be written: ERR JOURNAL, nothing done");
}

/* ---- the worker is stalled, the connection drops ------------------------------------------------------------------ */

static void test_drop_while_stalled(void)
{
    uint8_t id[16];
    uint8_t id2[16];
    uint8_t a[5];
    uint8_t pl[32];
    unsigned code;
    unsigned st;
    uint32_t line0;
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0 && open_role(1, MCP_ROLE_BULK) == 0, "control and bulk");
    mkid(id, 10);
    a[0] = SELFTEST_FAKE_STALL;
    wr_u32(a + 1, 20u);
    expect(send_only(1, CMD_T_SELFTEST, pl, with_id(pl, id, a, 5u)) == 0, "the other job: an SD call that stalls 20 s");
    work();
    line0 = journal_current_line(&g_j);
    mkid(id2, 11);
    a[0] = 3;
    expect(send_only(0, CMD_T_ARM, pl, with_id(pl, id2, a, 1u)) == 0, "a command is accepted");
    work();
    st = query(0, id2, &code);
    expect(st == 6u, "while the connection lives: pending");
    drop(0);
    work();
    expect(open_role(2, MCP_ROLE_CONTROL) == 0, "the Mac reconnects");
    st = query(2, id2, &code);
    expect(st == JOP_NOT_SEEN || st == 6u, "after the drop: not seen (or pending), never started");
    expect(st != JOP_STARTED, "never started");
    px.now_ms += 20000u;
    work();
    expect(px.arm_calls == 0u, "the command did not run after the stall ended");
    st = query(2, id2, &code);
    expect(st == JOP_NOT_SEEN, "still not seen once the worker is free");
    expect(journal_current_line(&g_j) == line0 + 1u, "only the stalled job wrote its done line; nothing for the dropped command");
}

/* M2-2 S1: the link ends (a stop, a release, low memory) while a job runs. The worker keeps the job going with no session
 * (cmd_work_busy says so, which is what the glue keeps the job arena for); a job that ends by itself writes its `done`; one that
 * does not is cancelled by cmd_work_cancel: the job cleared, its journal sequence closed with `cancel`, no handle open. */
static void test_stop_under_job(void)
{
    uint8_t id[16];
    uint8_t a[5];
    uint8_t pl[32];
    uint32_t line0;
    uint8_t res = 0;
    world(1);
    expect(open_role(1, MCP_ROLE_BULK) == 0, "bulk");
    expect(!cmd_work_busy(&g_c), "idle: not busy");
    mkid(id, 12);
    a[0] = SELFTEST_FAKE_HASH;
    wr_u32(a + 1, 20u);
    expect(send_only(1, CMD_T_SELFTEST, pl, with_id(pl, id, a, 5u)) == 0, "fake job accepted");
    work();
    line0 = journal_current_line(&g_j);
    expect(cmd_work_busy(&g_c) && g_c.job.active && g_c.link.bulk_running, "the job runs");
    drop(1); /* the link ends: every session is wiped */
    work();
    expect(cmd_work_busy(&g_c) && g_c.job.active, "S1: after the link ended the job is still there, still busy (the arena stays)");
    expect(journal_query(&g_j, id, &res) == JOP_STARTED, "its journal sequence is open");
    cmd_work_cancel(&g_c);
    expect(!cmd_work_busy(&g_c) && !g_c.job.active && !g_c.link.bulk_running, "cancelled: no job, not busy, no bulk flag");
    expect(journal_current_line(&g_j) == line0 + 1u && journal_query(&g_j, id, &res) == JOP_CANCELLED, "the sequence is closed with cancel");
    expect(plat_mem_open_handles() == 0, "no handle open");
    work();
    expect(journal_current_line(&g_j) == line0 + 1u, "nothing more is written");
    /* the same, but the job ends by itself after the stop: done, not cancel */
    world(1);
    expect(open_role(1, MCP_ROLE_BULK) == 0, "bulk again");
    mkid(id, 13);
    wr_u32(a + 1, 3u);
    expect(send_only(1, CMD_T_SELFTEST, pl, with_id(pl, id, a, 5u)) == 0, "a 3 s job accepted");
    work();
    drop(1);
    px.now_ms += 3500u;
    work();
    expect(!cmd_work_busy(&g_c) && journal_query(&g_j, id, &res) == JOP_DONE_OK, "a job that ends by itself: done, not busy");
    cmd_work_cancel(&g_c);
    expect(journal_query(&g_j, id, &res) == JOP_DONE_OK, "a cancel with no job changes nothing");
}

/* S7: no journal and no allow_no_journal flag: every S command answers JOURNAL, nothing runs */
static void test_no_journal_refused(void)
{
    uint8_t id[16];
    int n;
    int closed;
    world(1);
    g_c.journal = NULL;
    g_c.allow_no_journal = 0;
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    memset(id, 7, sizeof id);
    wr_u32(id, g_j.boot);
    wr_u32(id + 4, 0u);
    arm_cmd(0, id, 1u, &n, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_JOURNAL && px.arm_calls == 0u, "S7: no journal, no flag: ARM gives JOURNAL, plat_arm not called");
    g_c.allow_no_journal = 1;
    arm_cmd(0, id, 1u, &n, &closed);
    expect(n == 1 && g_f[0].h.type == PT_OK && px.arm_calls == 1u, "with the flag set the old behavior");
}

/* ---- N6: hand-written vectors of the M1b frames (tests/link/vectors, written from PROTOCOL.md) ------------------------ */

/* Feed the request vector, let mcp_net accept it, run the worker, collect everything the console sends; it must equal the
 * answer vector byte for byte. */
static void vec_pair(const char *req, const char *want, const char *what)
{
    static uint8_t rv[256];
    static uint8_t wv[256];
    static uint8_t got[512];
    size_t rn = load_vec(req, rv, sizeof rv);
    size_t wn = load_vec(want, wv, sizeof wv);
    size_t g1;
    size_t g2;
    int closed = 0;
    expect(rn >= 24u && wn >= 24u, what);
    px_loop_feed(g_s[0].conn, rv, rn);
    g1 = pump_drain(&g_s[0], &closed, got, sizeof got);
    work();
    g2 = pump_drain(&g_s[0], &closed, got + g1, sizeof got - g1);
    expect(!closed && g1 + g2 == wn && memcmp(got, wv, wn) == 0, what);
}

static void test_vectors_m1b(void)
{
    static uint8_t pv[128];
    ProtoHeader h;
    const uint8_t *p = NULL;
    size_t used = 0;
    ProtoSeq rx;
    size_t n;
    world(1);
    px.peer_addr[PX_CONNS + 0] = 0x0A00002Au;
    px.arm_result.state[0] = 1;
    px.arm_result.state[1] = 3;
    px.arm_result.code[1] = -7;
    px.running_title = 0x0004000000123400ull;
    px_random_queue(TM_NC, 16u);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control through the vector nonces");
    vec_pair("arm_req.hex", "arm_ok.hex", "ARM with an op id: the 10-byte reply, byte for byte");
    expect(px.arm_calls == 1u && px.arm_bits == 3u, "the vector's ARM reached plat_arm");
    vec_pair("op_query_req.hex", "op_query_done_ok.hex", "OP_QUERY of the ARM op: 1-byte reply, done ok");
    vec_pair("reboot_req.hex", "err_running_title.hex", "REBOOT with an application running: ERR RUNNING_TITLE, detail 0");
    vec_pair("op_query_err_req.hex", "op_query_done_err.hex", "OP_QUERY of the refused REBOOT: 3-byte reply, done with error 12");
    vec_pair("op_query_none_req.hex", "op_query_not_seen.hex", "OP_QUERY of an unknown op id: not seen");
    /* PROGRESS: a console frame; the codec decodes the vector, the layout is PROTOCOL 4 */
    n = load_vec("progress.hex", pv, sizeof pv);
    expect(n == 16u + CMD_PROGRESS_LEN + 8u, "progress.hex is a header, 19 bytes and a tag");
    proto_seq_init(&rx);
    rx.next = 9u;
    expect(proto_decode(pv, n, PROTO_DIR_CONSOLE, g_s[0].key, &rx, &h, &p, &used) == PROTO_OK && used == n, "progress.hex decodes under the session key");
    expect(h.type == PT_PROGRESS && h.len == CMD_PROGRESS_LEN && p[0] == JOB_HASH && rd_u64(p + 1) == 1048576u &&
               rd_u64(p + 9) == 4194304u && rd_u16(p + 17) == 2u, "PROGRESS: kind, done, total, seconds");
}

/* ---- M1c-1: the 94-byte STATUS (PROTOCOL.md 8.1) ---------------------------------------------------------------------- */

#define SD_NR (~(uint64_t)0)

/* Every value of bytes 72..93 inside its "Values" column or exactly "not read" (R-S4). */
static int status_in_values(const uint8_t *p)
{
    uint32_t q = rd_u32(p + 82), k = rd_u32(p + 86), r = rd_u32(p + 90);
    return p[72] == 0xFFu && p[73] == 0xFFu && q <= CMD_STATUS_QUIET_MAX_MS && k <= CMD_STATUS_KEEP_MAX_MS &&
           r <= CMD_STATUS_RELEASE_MAX_MS;
}

static int status94(const uint8_t **p)
{
    int closed;
    int n = xchg(0, PT_STATUS, NULL, 0, &closed);
    if (n != 1 || g_f[0].h.type != PT_OK || g_f[0].h.len != CMD_STATUS_LEN) {
        return 0;
    }
    *p = g_f[0].p;
    return 1;
}

static void test_status94(void)
{
    static uint8_t vec[128];
    const uint8_t *p = NULL;
    uint8_t id[16];
    uint8_t pl[17];
    uint8_t one = 1;
    uint8_t q[4];
    size_t vn;
    uint32_t base;
    int closed;
    world(1);
    plat_mem_set_space(12345u, 99999u);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "M1c-1: control");
#ifdef MCP_AUTO_UPDATE
    expect(CMD_STATUS_LEN == 154u, "C11: CMD_STATUS_LEN is 154 with the update trial (AU2a)");
#elif defined(MCP_RADIO)
    expect(CMD_STATUS_LEN == 136u, "CMD_STATUS_LEN is 136 with the radio bytes (WO-1)");
#else
    expect(CMD_STATUS_LEN == 120u, "CMD_STATUS_LEN is 120 (PROTOCOL 8.1, v3.6)");
#endif
    expect(status94(&p) && p[119] == 0xFFu, "byte 119 (encoder core) is not read while no hook reports a core");
    g_c.enc_core = 3;
    expect(status94(&p) && p[119] == 3u, "byte 119 is 3 when mcp_enc runs on core 3");
    g_c.enc_core = 1;
    expect(status94(&p) && p[119] == 1u, "byte 119 is 1 on the fallback core");
    g_c.enc_core = -1;
    expect(status94(&p) && p[119] == 0xFFu, "byte 119 is 0xFF when the encoder is not running");
    g_c.enc_core = 0;
    expect(status94(&p) && p[72] == 0xFFu && p[73] == 0xFFu && rd_u64(p + 74) == SD_NR && rd_u32(p + 82) == 0u &&
               rd_u32(p + 86) == 0u && rd_u32(p + 90) == 0u && status_in_values(p),
           "before the first poll: 72, 73 and 74 are not read, the timers 0");
    expect(cmd_sd_free_poll(&g_c) == 1, "the first poll (link start) reads the card");
    expect(status94(&p) && rd_u64(p + 74) == 12345u && status_in_values(p), "SD free at 74 after the poll");
    plat_mem_set_space(777u, 99999u);
    expect(cmd_sd_free_poll(&g_c) == 0 && status94(&p) && rd_u64(p + 74) == 12345u, "no new reading inside 5 s");
    px.now_ms += CMD_SD_POLL_MS - 1u;
    expect(cmd_sd_free_poll(&g_c) == 0, "4.999 s: still no reading");
    px.now_ms += 1u;
    expect(cmd_sd_free_poll(&g_c) == 1 && status94(&p) && rd_u64(p + 74) == 777u, "every 5 s with no job");
    /* a failed read stores all ones, never the older value */
    plat_mem_set_space(888u, 99999u);
    px.now_ms += CMD_SD_POLL_MS;
    plat_mem_fail_once(plat_mem_calls());
    expect(cmd_sd_free_poll(&g_c) == 1 && status94(&p) && rd_u64(p + 74) == SD_NR, "a failed SD read: all ones");
    px.now_ms += CMD_SD_POLL_MS;
    expect(cmd_sd_free_poll(&g_c) == 1 && status94(&p) && rd_u64(p + 74) == 888u, "the next good read replaces it");
    /* after each command that changed the card */
    plat_mem_set_space(999u, 99999u);
    mkid(id, 40);
    expect(send_only(0, CMD_T_ARM, pl, with_id(pl, id, &one, 1u)) == 0, "ARM accepted");
    work();
    expect(collect(0, &closed) == 1, "ARM answered");
    expect(cmd_sd_free_poll(&g_c) == 1 && status94(&p) && rd_u64(p + 74) == 999u, "read again at once after a command");
    expect(cmd_sd_free_poll(&g_c) == 0, "and only once");
    /* the three timers at 82, 86 and 90 */
    wr_u32(q, 1000u);
    expect(xchg(0, CMD_T_QUIET, q, 4u, &closed) == 1 && g_f[0].h.type == PT_OK, "QUIET 1000 ms");
    expect(status94(&p) && rd_u32(p + 82) == 1000u && rd_u32(p + 86) == 0u && rd_u32(p + 90) == 0u, "quiet left at 82");
    px.now_ms += 400u;
    expect(status94(&p) && rd_u32(p + 82) == 600u, "it counts down");
    px.now_ms += 700u;
    expect(status94(&p) && rd_u32(p + 82) == 0u && status_in_values(p), "past the deadline: 0, not a wrapped number");
    wr_u32(q, CMD_STATUS_QUIET_MAX_MS);
    expect(xchg(0, CMD_T_QUIET, q, 4u, &closed) == 1 && g_f[0].h.type == PT_OK, "QUIET at its maximum");
    expect(status94(&p) && rd_u32(p + 82) == CMD_STATUS_QUIET_MAX_MS, "a timer at its maximum is sent whole");
    q[0] = 2u;
    q[1] = 0u;
    expect(xchg(0, CMD_T_KEEP_AWAKE, q, 2u, &closed) == 1 && g_f[0].h.type == PT_OK, "KEEP_AWAKE 2 min");
    expect(status94(&p) && rd_u32(p + 86) == 120000u, "keep-awake left at 86");
    q[0] = 30u;
    expect(xchg(0, CMD_T_KEEP_AWAKE, q, 2u, &closed) == 1 && status94(&p) && rd_u32(p + 86) == CMD_STATUS_KEEP_MAX_MS,
           "keep-awake at its maximum, 1,800,000");
    /* the release timer is set by NET_RELEASE after the link goes; here the field is set the way the worker sets it */
    base = px.now_ms;
    plat_lock();
    g_c.link.release_on = 1;
    g_c.link.release_until_ms = base + 90000u;
    plat_unlock();
    expect(status94(&p) && rd_u32(p + 90) == 90000u, "release left at 90");
    /* a time left above the ceiling can only be a stale deadline (24.8 days past): it reads 0, never the ceiling */
    plat_lock();
    g_c.link.quiet_until_ms = base + 0x7FFFFFFFu;
    g_c.link.keep_until_ms = base + 0x7FFFFFFFu;
    g_c.link.release_until_ms = base + 0x7FFFFFFFu;
    plat_unlock();
    expect(status94(&p) && rd_u32(p + 82) == 0u && rd_u32(p + 86) == 0u && rd_u32(p + 90) == 0u && status_in_values(p),
           "over-range (stale, wrapped) timers read 0, not the ceiling");
    plat_lock();
    g_c.link.quiet_until_ms = base - 5u;
    g_c.link.keep_until_ms = base - 0x70000000u;
    g_c.link.release_on = 0;
    plat_unlock();
    expect(status94(&p) && rd_u32(p + 82) == 0u && rd_u32(p + 86) == 0u && rd_u32(p + 90) == 0u && status_in_values(p),
           "expired or off timers read 0");
    /* d3: cap + 1 ms reads 0 and holds nothing; exactly the cap reads whole and holds (the setters never make cap + 1) */
    base = px.now_ms;
    plat_lock();
    g_c.link.quiet_on = 1;
    g_c.link.quiet_until_ms = base + CMD_STATUS_QUIET_MAX_MS + 1u;
    g_c.link.keep_on = 1;
    g_c.link.keep_until_ms = base + CMD_STATUS_KEEP_MAX_MS + 1u;
    g_c.link.release_on = 1;
    g_c.link.release_until_ms = base + CMD_STATUS_RELEASE_MAX_MS + 1u;
    plat_unlock();
    expect(status94(&p) && rd_u32(p + 82) == 0u && rd_u32(p + 86) == 0u && rd_u32(p + 90) == 0u,
           "d3: cap + 1 ms reads 0 on all three timers");
    expect((link_hold_mask(&g_c.link, px.now_ms, 0) & HOLD_KEEP_AWAKE) == 0u, "d3: a keep-awake cap + 1 ms ahead holds nothing");
    expect(!g_c.link.quiet_on && !g_c.link.keep_on && !g_c.link.release_on, "d3: the pump cleared the out-of-range flags");
    base = px.now_ms;
    plat_lock();
    g_c.link.quiet_on = 1;
    g_c.link.quiet_until_ms = base + CMD_STATUS_QUIET_MAX_MS;
    g_c.link.keep_on = 1;
    g_c.link.keep_until_ms = base + CMD_STATUS_KEEP_MAX_MS;
    g_c.link.release_on = 1;
    g_c.link.release_until_ms = base + CMD_STATUS_RELEASE_MAX_MS;
    plat_unlock();
    expect(status94(&p) && rd_u32(p + 82) == CMD_STATUS_QUIET_MAX_MS && rd_u32(p + 86) == CMD_STATUS_KEEP_MAX_MS &&
               rd_u32(p + 90) == CMD_STATUS_RELEASE_MAX_MS,
           "d3: exactly the cap reads whole");
    expect((link_hold_mask(&g_c.link, px.now_ms, 0) & HOLD_KEEP_AWAKE) != 0u, "d3: exactly the cap holds");
    expect(g_c.link.quiet_on && g_c.link.keep_on && g_c.link.release_on, "d3: the pump leaves a live timer on");
    px.now_ms += CMD_STATUS_KEEP_MAX_MS; /* the keep-awake is due now; the quiet and the release have 30 min left */
    expect(status94(&p) && rd_u32(p + 86) == 0u && rd_u32(p + 82) == CMD_STATUS_QUIET_MAX_MS - CMD_STATUS_KEEP_MAX_MS,
           "d3: a due keep-awake reads 0, the others count on");
    expect(!g_c.link.keep_on && g_c.link.quiet_on && g_c.link.release_on, "d3: only the due timer's flag was cleared");
    plat_lock();
    g_c.link.quiet_on = 0;
    g_c.link.release_on = 0;
    plat_unlock();
    /* the hand-written vector: bytes 74..93 equal what the core sends for the same state */
    plat_mem_set_space(4ull << 30, 8ull << 30);
    px.now_ms += CMD_SD_POLL_MS;
    expect(cmd_sd_free_poll(&g_c) == 1, "poll for the vector state");
    base = px.now_ms;
    plat_lock();
    g_c.link.quiet_on = 1;
    g_c.link.quiet_until_ms = base + 1000u;
    g_c.link.keep_on = 1;
    g_c.link.keep_until_ms = base + 2000u;
    g_c.link.release_on = 1;
    g_c.link.release_until_ms = base + 3000u;
    plat_unlock();
    vn = load_vec("status_ok_94.hex", vec, sizeof vec);
    expect(vn == 94u && vec[72] == 0x4Au && vec[73] == 1u, "status_ok_94.hex holds 94 bytes, the glue's battery in 72 and 73");
    /* bytes 0..71 too: put the fake in the vector's state. Three inputs the host cannot set are checked on their own
     * and then taken from the vector: the build number (a compile-time define, 1 on the host), the wall clock at 12..15
     * and the battery pair at 72, 73 (the M2 glue's, "not read" here). */
    plat_lock();
    g_c.journal = NULL;
    g_c.boot_count = 7u;
    g_c.journal_line = 40u;
    g_c.sys_floor = 500u;
    g_c.link_start_ms = px.now_ms - 100000u;
    g_c.state_flags = 0u;
    g_c.last_error = 0u;
    plat_unlock();
    px.free_bytes[PLAT_REGION_SYSTEM] = 1000u;
    px.free_bytes[PLAT_REGION_BASE] = 2000u;
    px.free_bytes[PLAT_REGION_APPLICATION] = 3000u;
    g_c.mem_have = 0u; /* STATUS reads nothing while a job runs: store the three values before the job */
    (void)status94(&p);
    plat_lock();
    g_c.job.active = 1;
    g_c.job.kind = 3u;
    g_c.job.done = 4096u;
    g_c.job.total = 8192u;
    g_c.job.call_start_ms = px.now_ms - 5000u;
    plat_unlock();
    px.rnd_source = 1u;
    px.ticks = 0x0807060504030201ull;
    if (status94(&p)) {
        uint8_t got[94];
        memcpy(got, p, sizeof got);
        expect(rd_u16(got) == (uint16_t)MCP_BUILD_NUMBER && got[72] == 0xFFu && got[73] == 0xFFu,
               "build number and the unread battery pair are the host's");
        memcpy(got, vec, 2u);
        memcpy(got + 12, vec + 12, 4u);
        memcpy(got + 72, vec + 72, 2u);
        expect(vn == 94u && memcmp(got, vec, 94u) == 0, "all 94 bytes equal status_ok_94.hex (build, clock, battery taken from it)");
    } else {
        expect(0, "STATUS for the whole-vector check");
    }
}

/* No job runs while the worker is in one: the last reading stays (PROTOCOL.md 8.1 "Where the readings come from"). */
/* MODULE-NEXT C2 (T1): bytes 72 and 73 carry the worker's last battery read, by ptm:u's level. */
static int battery_is(uint8_t percent, uint8_t charging)
{
    const uint8_t *p = NULL;
    return status94(&p) && p[72] == percent && p[73] == charging;
}

/* The worker stores a reading after STATUS has started: it is newer than the time STATUS took first (review F2). */
static void battery_store_late(void)
{
    px.region_hook = NULL;
    px.now_ms += 5u;
    cmd_battery_store(&g_c, 1, 4u, 0u);
}

static void test_battery(void)
{
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "C2: control");
    expect(battery_is(0xFFu, 0xFFu), "C2: bytes 72 and 73 are not read before the first read");
    px.menu_open = 1;
    expect(cmd_battery_due(&g_c) == 0, "C2: no read while the menu is open");
    px.menu_open = 0;
    expect(cmd_battery_due(&g_c) == 1, "C2: the first read is due at once");
    cmd_battery_store(&g_c, 1, 0u, 0u);
    expect(battery_is(0u, 0u), "C2: level 0 is 0 percent");
    cmd_battery_store(&g_c, 1, 4u, 1u);
    expect(battery_is(31u, 1u), "C2: level 4 is at least 31 percent, charging");
    cmd_battery_store(&g_c, 1, 5u, 2u);
    expect(battery_is(61u, 1u), "C2: level 5 is at least 61 percent; the charging byte is 0 or 1");
    cmd_battery_store(&g_c, 1, 6u, 0u);
    expect(battery_is(0xFFu, 0u), "C2: a level outside 0 to 5 is not read, the charging byte still is");
    cmd_battery_store(&g_c, 0, 5u, 1u);
    expect(battery_is(0xFFu, 0xFFu), "C2: a failed read gives 0xFF in both");
    cmd_battery_store(&g_c, 1, 5u, 0u);
    px.now_ms += CMD_BATTERY_EVERY_MS - 1u;
    expect(cmd_battery_due(&g_c) == 0, "C2: not due again within a minute");
    px.now_ms += 1u;
    expect(cmd_battery_due(&g_c) == 1, "C2: due after a minute");
    px.menu_open = 1;
    expect(cmd_battery_due(&g_c) == 0, "C2: due, but the menu is open");
    px.now_ms += CMD_BATTERY_OLD_MS - CMD_BATTERY_EVERY_MS;
    expect(battery_is(61u, 0u), "C2: a reading 3 minutes old is still sent");
    px.now_ms += 1u;
    expect(battery_is(0xFFu, 0xFFu), "C2: a reading older than 3 minutes is not sent");
    px.menu_open = 0;
    g_c.mem_have = 0u; /* STATUS reads the free memory again, between its first look at the time and the lock */
    px.region_hook = battery_store_late;
    expect(battery_is(31u, 0u) && px.region_hook == NULL, "F2: a reading newer than STATUS's first time is still sent");
}

static void test_status94_job_keeps_reading(void)
{
    const uint8_t *p = NULL;
    uint8_t id[16];
    uint8_t pl[32];
    uint8_t a[5];
    world(1);
    plat_mem_set_space(5000u, 99999u);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "job: control");
    expect(cmd_sd_free_poll(&g_c) == 1, "job: first poll");
    mkid(id, 41);
    a[0] = SELFTEST_FAKE_STALL;
    wr_u32(a + 1, 20u);
    expect(send_only(0, CMD_T_SELFTEST, pl, with_id(pl, id, a, 5u)) == 0, "job: stall accepted");
    work();
    plat_mem_set_space(6000u, 99999u);
    px.now_ms += 3u * CMD_SD_POLL_MS;
    expect(cmd_sd_free_poll(&g_c) == 0 && status94(&p) && rd_u64(p + 74) == 5000u, "during a job the reading keeps its value");
    px.now_ms += 20000u;
    work();
    expect(cmd_sd_free_poll(&g_c) == 1 && status94(&p) && rd_u64(p + 74) == 6000u, "after the job it is read again");
}

static void test_queued_never_runs(void)
{
    uint8_t id[16];
    uint8_t pl[17];
    uint8_t one = 1;
    unsigned i;
    unsigned used = 0;
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    mkid(id, 12);
    expect(send_only(0, CMD_T_ARM, pl, with_id(pl, id, &one, 1u)) == 0, "accepted");
    drop(0);
    work();
    for (i = 0; i < CMD_PEND_MAX; i++) {
        used += (g_c.pend[i].state != PEND_FREE) ? 1u : 0u;
    }
    expect(px.arm_calls == 0u && journal_current_line(&g_j) == 0u && used == 0u, "a queued command whose connection ended never runs");
}

static void test_one_at_a_time(void)
{
    uint8_t id[16];
    uint8_t id2[16];
    uint8_t pl[32];
    uint8_t a[5];
    uint8_t one = 1;
    int closed;
    int n;
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0 && open_role(1, MCP_ROLE_BULK) == 0, "control and bulk");
    mkid(id, 13);
    a[0] = SELFTEST_FAKE_STALL;
    wr_u32(a + 1, 20u);
    expect(send_only(1, CMD_T_SELFTEST, pl, with_id(pl, id, a, 5u)) == 0, "stall");
    work();
    mkid(id2, 14);
    expect(send_only(0, CMD_T_ARM, pl, with_id(pl, id2, &one, 1u)) == 0, "ARM queued");
    n = xchg(0, PT_PING, NULL, 0, &closed);
    expect(n == 1 && g_f[0].h.type == PT_OK, "PING is answered at once while a command waits");
    n = xchg(0, PT_STATUS, NULL, 0, &closed);
    expect(n == 1 && g_f[0].h.type == PT_OK && g_f[0].h.len == CMD_STATUS_LEN && g_f[0].p[50] == JOB_OTHER, "STATUS shows the job in progress");
    mkid(id, 15);
    n = xchg(0, CMD_T_ARM, pl, with_id(pl, id, &one, 1u), &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && !closed, "a second command on the connection: BUSY");
    px.now_ms += 20000u;
    work();
    n = collect(0, &closed);
    expect(n == 1 && g_f[0].h.type == PT_OK && px.arm_calls == 1u, "the queued command runs when the worker is free, its OK follows");
}

/* ---- PROGRESS ---------------------------------------------------------------------------------------------------- */

static void test_progress_five_minute_hash(void)
{
    uint8_t id[16];
    uint8_t a[5];
    uint8_t pl[32];
    int closed;
    int n;
    int i;
    int k;
    unsigned progress = 0;
    uint32_t last_at = 0;
    int gaps_ok = 1;
    int got_ok = 0;
    int pump_closed = 0;
    int kind_ok = 1;
    world(0);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    mkid(id, 1);
    a[0] = SELFTEST_FAKE_HASH;
    wr_u32(a + 1, 300u);
    expect(send_only(0, CMD_T_SELFTEST, pl, with_id(pl, id, a, 5u)) == 0, "the 5-minute fake hash is accepted");
    for (i = 0; i < 320 && !got_ok; i++) {
        px.now_ms += 1000u;
        work();
        n = collect(0, &closed);
        pump_closed |= closed;
        for (k = 0; k < n; k++) {
            if (g_f[k].h.type == PT_PROGRESS) {
                progress++;
                if (g_f[k].h.len != CMD_PROGRESS_LEN || g_f[k].p[0] != JOB_HASH || rd_u64(g_f[k].p + 9) != 300u ||
                    rd_u16(g_f[k].p + 17) > 1u) {
                    kind_ok = 0;
                }
                if (last_at != 0u && px.now_ms - last_at != 5000u) {
                    gaps_ok = 0;
                }
                last_at = px.now_ms;
            } else if (g_f[k].h.type == PT_OK) {
                got_ok = 1;
            }
        }
    }
    expect(got_ok && !pump_closed, "the OK arrives and the idle close never fired in 5 minutes");
    expect(progress >= 59u && progress <= 60u, "a PROGRESS about every 5 s: 59 or 60 frames in 300 s");
    expect(gaps_ok, "exactly 5 s between two PROGRESS frames");
    expect(kind_ok, "PROGRESS says: hash, total 300, a new SD call each second");
    expect(query(0, id, NULL) == JOP_DONE_OK, "done ok");
    /* the idle rule is back once the answer is out: 61 s of nothing closes the connection */
    px.now_ms += 61000u;
    (void)collect(0, &closed);
    expect(closed, "after the reply the 60 s idle close applies again");
}

static void test_progress_stalled_call_and_queued(void)
{
    uint8_t id[16];
    uint8_t id2[16];
    uint8_t a[5];
    uint8_t pl[32];
    uint8_t one = 1;
    int closed;
    int n;
    int i;
    int k;
    unsigned secs_last = 0;
    unsigned queued_progress = 0;
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0 && open_role(1, MCP_ROLE_BULK) == 0, "control and bulk");
    mkid(id, 2);
    a[0] = SELFTEST_FAKE_STALL;
    wr_u32(a + 1, 130u);
    expect(send_only(1, CMD_T_SELFTEST, pl, with_id(pl, id, a, 5u)) == 0, "one SD call that stalls 130 s");
    mkid(id2, 3);
    expect(send_only(0, CMD_T_ARM, pl, with_id(pl, id2, &one, 1u)) == 0, "ARM waits behind it");
    for (i = 0; i < 126; i++) {
        px.now_ms += 1000u;
        work();
        n = collect(1, &closed);
        for (k = 0; k < n; k++) {
            if (g_f[k].h.type == PT_PROGRESS) {
                secs_last = rd_u16(g_f[k].p + 17);
            }
        }
        n = collect(0, &closed);
        for (k = 0; k < n; k++) {
            if (g_f[k].h.type == PT_PROGRESS && g_f[k].p[0] == JOB_OTHER && rd_u64(g_f[k].p + 1) == 0u) {
                queued_progress++;
            }
        }
        expect(!closed, "no close while commands wait");
    }
    expect(secs_last >= 120u, "PROGRESS carries the seconds of the stalled call (the Mac closes over 120)");
    expect(queued_progress >= 24u, "a command that has not started also gets a PROGRESS every 5 s");
}

/* ---- REBOOT ------------------------------------------------------------------------------------------------------ */

static unsigned long g_line_at_reset;
static int g_done_before_reset;

/* OP_QUERY state of id on control session i, without disturbing the caller's frame buffer use. */
static unsigned query_on(int i, const uint8_t id[16])
{
    return query(i, id, NULL);
}

static void reset_hook(void)
{
    g_line_at_reset = journal_current_line(&g_j);
}

/* Its own frame: inlined into main it took the sanitizer build past the 1 MB stack of the build PC (2026-12-28). */
__attribute__((noinline)) static void test_reboot_late_app(void)
{
    uint8_t id[16];
    uint8_t pl[32];
    uint8_t fl;
    int closed;
    int n;
    /* OPEN-APP L3: an application opened, or a title that cannot be read, after the OK: nothing is stopped or restarted */
    for (int k = 0; k < 3; k++) { /* an application opened before a restart, before a power off; an unreadable title */
        const int unread = k == 2;
        world(1);
        expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
        mkid(id, 9);
        fl = k == 1 ? REBOOT_OFF : 0; /* an opened application stops a power off too */
        expect(send_only(0, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u)) == 0, "late app: accepted");
        work();
        px.running_title = unread ? 0u : 0x0004000000123400ull;
        px.running_title_fail = unread;
        n = collect(0, &closed);
        work();
        expect(n == 1 && g_f[0].h.type == PT_OK, "late app: the OK had already been made");
        expect(px.reboot_calls == 0u && px.stop_calls == 0u && px.disarm_calls == 0u, "late app: no disarm, no stop, no reset");
        drop(0);
        px.running_title_fail = 0;
        expect(open_role(2, MCP_ROLE_CONTROL) == 0, "ctl2");
        {
            unsigned code = 0u;
            expect(query(2, id, &code) == JOP_DONE_ERR && code == MCP_E_RUNNING_TITLE, "late app: the journal says done, RUNNING_TITLE");
        }
    }
}

/* ---- CLOCK_SET ---------------------------------------------------------------------------------------------------- */

static CmdFs g_fs;
static uint8_t g_arena[64u * 1024u];

#define CLOCK_ASKED 900000000000ull /* ms since 2000: 2028 */

static int clock_cmd(int i, uint8_t seed, uint64_t ms, size_t n_args, int *closed)
{
    uint8_t id[16];
    uint8_t pl[32];
    uint8_t arg[8];
    wr_u64(arg, ms);
    mkid(id, seed);
    return xchg(i, CMD_T_CLOCK_SET, pl, with_id(pl, id, arg, n_args), closed);
}

static void clock_world(int allow)
{
    world(1);
    cmd_fs_init(&g_c, &g_fs, g_arena, sizeof g_arena, allow);
    px.clock_off_ms = 5000000;
    px.clock_rtc_off_ms = 123u;
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
}

__attribute__((noinline)) static void test_clock_set(void) /* inlined into main it grows main's frame past the PC's 1 MB stack under ASan */
{
    uint8_t id[16];
    uint8_t pl[32];
    uint8_t arg[8];
    uint64_t before;
    uint64_t waited;
    int closed;
    int n;
    /* the good path, with the worker 700 ms late: the asked time moves on by the wait */
    clock_world(1);
    before = (uint64_t)px.now_ms + 5000000u;
    wr_u64(arg, CLOCK_ASKED);
    mkid(id, 1);
    expect(send_only(0, CMD_T_CLOCK_SET, pl, with_id(pl, id, arg, 8u)) == 0, "CLOCK_SET accepted");
    expect(collect(0, &closed) == 0, "nothing before the worker");
    px.now_ms += 700u;
    waited = 700u;
    work();
    n = collect(0, &closed);
    expect(n == 1 && g_f[0].h.type == PT_OK && g_f[0].h.len == 24u, "OK with three times");
    expect(n == 1 && rd_u64(g_f[0].p) == before + waited, "old: the time before the set");
    expect(n == 1 && rd_u64(g_f[0].p + 8) == CLOCK_ASKED + waited + 200u, "new: read back 200 ms after asked + wait");
    expect(n == 1 && rd_u64(g_f[0].p + 16) == (uint64_t)px.now_ms + 123u, "raw clock");
    expect(px.clock_set_calls == 1u, "one set call");
    expect(query_on(0, id) == JOP_DONE_OK, "journalled done ok");
    /* an application runs: nothing is changed */
    clock_world(1);
    px.running_title = 0x0004000000123400ull;
    n = clock_cmd(0, 2, CLOCK_ASKED, 8u, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_RUNNING_TITLE && px.clock_set_calls == 0u, "an application runs: RUNNING_TITLE");
    px.running_title = 0u;
    px.running_title_fail = 1;
    n = clock_cmd(0, 3, CLOCK_ASKED, 8u, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_IO && px.clock_set_calls == 0u, "the title cannot be read: refused");
    px.running_title_fail = 0;
    px.clock_set_fail = 1;
    n = clock_cmd(0, 4, CLOCK_ASKED, 8u, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_IO && rd_u32(g_f[0].p + 2) == 2u, "the set call fails: IO, detail 2");
    /* writes off */
    clock_world(0);
    n = clock_cmd(0, 1, CLOCK_ASKED, 8u, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_PERM_OFF && px.clock_set_calls == 0u, "writes off: PERM_OFF");
    /* at accept: a bulk job, a second CLOCK_SET, a time 100 years out, a short payload, the bulk role */
    clock_world(1);
    g_c.link.bulk_running = 1;
    n = clock_cmd(0, 1, CLOCK_ASKED, 8u, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && px.clock_set_calls == 0u, "a bulk job: BUSY");
    g_c.link.bulk_running = 0;
    n = clock_cmd(0, 2, 3155760000000ull, 8u, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_TOO_BIG && px.clock_set_calls == 0u, "100 years out: TOO_BIG");
    n = clock_cmd(0, 3, CLOCK_ASKED, 7u, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BAD_FRAME && closed && px.clock_set_calls == 0u, "a short payload: BAD_FRAME");
    clock_world(1);
    g_c.pend[CMD_PEND_MAX - 1u].state = PEND_RUNNING;
    g_c.pend[CMD_PEND_MAX - 1u].type = CMD_T_CLOCK_SET;
    n = clock_cmd(0, 1, CLOCK_ASKED, 8u, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY, "a second CLOCK_SET while one is on the way: BUSY");
    world(1);
    cmd_fs_init(&g_c, &g_fs, g_arena, sizeof g_arena, 1);
    expect(open_role(1, MCP_ROLE_BULK) == 0, "bulk");
    n = clock_cmd(1, 1, CLOCK_ASKED, 8u, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_UNSUPPORTED && px.clock_set_calls == 0u, "CLOCK_SET on the bulk role: UNSUPPORTED");
}

/* apart from test_clock_set: one frame with both is past the PC's stack under ASan */
__attribute__((noinline)) static void test_clock_set_races(void)
{
    uint8_t id[16];
    uint8_t pl[32];
    uint8_t arg[8];
    uint64_t asked_of_base;
    int closed;
    int n;
    /* a half done set: IO detail 2, and the clock has moved (the Mac reads STATUS after it) */
    clock_world(1);
    px.clock_set_half = 1;
    asked_of_base = (uint64_t)px.now_ms + 5000000u;
    n = clock_cmd(0, 5, CLOCK_ASKED, 8u, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_IO && rd_u32(g_f[0].p + 2) == 2u, "a half done set: IO, detail 2");
    expect((uint64_t)px.clock_off_ms + (uint64_t)px.now_ms != asked_of_base, "a half done set has moved the clock");
    px.clock_set_half = 0;
    /* something starts while the command waits: a bulk job, then an application between the read and the write */
    clock_world(1);
    wr_u64(arg, CLOCK_ASKED);
    mkid(id, 1);
    expect(send_only(0, CMD_T_CLOCK_SET, pl, with_id(pl, id, arg, 8u)) == 0, "CLOCK_SET accepted");
    g_c.link.bulk_running = 1;
    work();
    n = collect(0, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && px.clock_set_calls == 0u, "a bulk job started while it waited: BUSY");
    g_c.link.bulk_running = 0;
    clock_world(1);
    px.title_starts_at_clock_get = 0x0004000000123400ull;
    n = clock_cmd(0, 1, CLOCK_ASKED, 8u, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_RUNNING_TITLE && px.clock_set_calls == 0u, "an application started just before the set");
    px.title_starts_at_clock_get = 0u;
}

static void test_reboot(void)
{
    uint8_t id[16];
    uint8_t pl[32];
    uint8_t fl;
    int closed;
    int n;
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    px.running_title = 0x0004000000123400ull;
    mkid(id, 1);
    fl = 0;
    n = xchg(0, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u), &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_RUNNING_TITLE && !closed && px.reboot_calls == 0u, "an application runs, no force: RUNNING_TITLE");
    expect(rd_u32(g_f[0].p + 2) == 0u, "S8: the RUNNING_TITLE detail is 0, no title id leaves the console");
    expect(journal_current_line(&g_j) == 2u, "S2: the worker checks the title after begin: begin and done(error)");
    expect(query_on(0, id) == JOP_DONE_ERR, "the refusal is a done line with the error");
    fl = REBOOT_OFF;
    mkid(id, 5);
    n = xchg(0, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u), &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_RUNNING_TITLE && !closed && px.reboot_calls == 0u, "an application runs, power off: RUNNING_TITLE");
    /* a bulk job: BUSY at accept (memory only), even with force */
    g_c.link.bulk_running = 1;
    fl = REBOOT_FORCE;
    mkid(id, 6);
    n = xchg(0, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u), &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && rd_u32(g_f[0].p + 2) == 0u && px.reboot_calls == 0u, "a bulk job: BUSY always, detail 0");
    g_c.link.bulk_running = 0;
    /* title unreadable */
    px.running_title_fail = 1;
    mkid(id, 7);
    n = xchg(0, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u), &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_IO && px.reboot_calls == 0u, "the running title cannot be read: refused, never guessed");
    px.running_title_fail = 0;
    mkid(id, 8);
    fl = 3; /* power off never carries force */
    n = xchg(0, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u), &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BAD_FRAME && closed, "flags 3: BAD_FRAME");
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    fl = 4;
    n = xchg(0, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u), &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BAD_FRAME && closed, "flags 4: BAD_FRAME");
    /* a bulk connection cannot reboot */
    world(1);
    expect(open_role(1, MCP_ROLE_BULK) == 0, "bulk");
    mkid(id, 1);
    fl = 0;
    n = xchg(1, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u), &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_UNSUPPORTED && px.reboot_calls == 0u, "REBOOT on the bulk role: UNSUPPORTED");
    /* with force, at HOME or running: OK, then disarm, the stop path, done, the reset */
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    px.running_title = 0x0004000000123400ull;
    px.reboot_hook = reset_hook;
    mkid(id, 2);
    fl = REBOOT_FORCE;
    n = xchg(0, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u), &closed);
    expect(n == 1 && g_f[0].h.type == PT_OK && closed, "force: OK, then the connection closes");
    work();
    expect(px.disarm_calls == 1u && px.stop_calls == 1u && px.reboot_calls == 1u && px.reboot_off == 0, "disarm, stop path, reset: once each");
    expect(px.order_disarm < px.order_stop && px.order_stop < px.order_reboot, "in that order");
    g_done_before_reset = (g_line_at_reset == 2u);
    expect(g_done_before_reset, "the journal's done line is on the card before the reset call");
    /* at HOME no force is needed */
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    mkid(id, 3);
    fl = 0;
    n = xchg(0, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u), &closed);
    work();
    expect(n == 1 && g_f[0].h.type == PT_OK && px.reboot_calls == 1u && px.reboot_off == 0, "at HOME: OK without force, a restart");
    /* power off at HOME: the same road, the other call */
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    px.reboot_hook = reset_hook;
    g_line_at_reset = 0u;
    mkid(id, 11);
    fl = REBOOT_OFF;
    n = xchg(0, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u), &closed);
    expect(n == 1 && g_f[0].h.type == PT_OK && closed, "power off: OK, then the connection closes");
    work();
    expect(px.disarm_calls == 1u && px.stop_calls == 1u && px.reboot_calls == 1u && px.reboot_off == 1, "disarm, stop path, power off: once each");
    expect(px.order_disarm < px.order_stop && px.order_stop < px.order_reboot && g_line_at_reset == 2u, "power off: in that order, done on the card first");
    /* a bulk job that began between accept and the worker: BUSY, state unchanged */
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    mkid(id, 4);
    fl = 0;
    expect(send_only(0, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u)) == 0, "accepted");
    g_c.link.bulk_running = 1;
    work();
    n = collect(0, &closed);
    expect(n == 1 && err_of(&g_f[0]) == MCP_E_BUSY && px.reboot_calls == 0u && px.stop_calls == 0u, "a job began since: BUSY at the worker, nothing stopped");
    /* the stop path fails: the reset is not made, done carries IO */
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    px.stop_fail = 1;
    mkid(id, 5);
    n = xchg(0, CMD_T_REBOOT, pl, with_id(pl, id, &fl, 1u), &closed);
    work();
    expect(px.stop_calls == 1u && px.reboot_calls == 0u, "the stop path failed: no reset");
    drop(0);
    expect(open_role(2, MCP_ROLE_CONTROL) == 0, "ctl2");
    expect(query(2, id, NULL) == JOP_DONE_ERR, "journal: done with an error");
    px.reboot_hook = NULL;
}

/* ---- B1: the connection drops while the worker is inside the begin write ------------------------------------------ */

static uint8_t g_b1_id2[16];
static int g_b1_fired;

/* Runs inside the Nth FS write of the worker, no lock held: mcp_net runs. The session ends (cmd_session_gone sees the
 * entry TAKEN), a new control connection opens and a second command is accepted. */
static void b1_hook(void *arg)
{
    uint8_t pl[17];
    uint8_t bits = 1;
    (void)arg;
    g_b1_fired++;
    expect(!plat_mem_lock_held(), "B1: the hook runs with the lock free");
    drop(0);
    expect(open_role(2, MCP_ROLE_CONTROL) == 0, "B1: the Mac reconnects mid-begin");
    expect(send_only(2, CMD_T_ARM, pl, with_id(pl, g_b1_id2, &bits, 1u)) == 0, "B1: a new command is accepted mid-begin");
}

static void test_drop_during_begin(void)
{
    uint8_t id1[16];
    uint8_t pl[17];
    uint8_t bits = 1;
    unsigned used = 0;
    unsigned i;
    world(1);
    g_b1_fired = 0;
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    mkid(id1, 1);
    mkid(g_b1_id2, 2);
    expect(send_only(0, CMD_T_ARM, pl, with_id(pl, id1, &bits, 1u)) == 0, "first command accepted");
    plat_mem_on_write(1, b1_hook, NULL);
    work();
    expect(g_b1_fired == 1, "B1: the hook ran once, inside the begin write");
    work();
    expect(px.arm_calls == 1u, "B1: only the second command ran");
    expect(query(2, id1, NULL) == JOP_CANCELLED, "B1: the first has begin and cancel: cancelled");
    expect(query(2, g_b1_id2, NULL) == JOP_DONE_OK, "B1: the second ran with its own begin: done");
    for (i = 0; i < CMD_PEND_MAX; i++) {
        used += (g_c.pend[i].state != PEND_FREE) ? 1u : 0u;
    }
    expect(used == 0u, "B1: every entry freed, none left TAKEN");
    expect(journal_current_line(&g_j) == 4u, "B1: begin+cancel, begin+done");
    plat_mem_on_write(0, NULL, NULL);
}

/* ---- NET_RELEASE and ARM through the worker ----------------------------------------------------------------------- */

static void test_net_release_dropped(void)
{
    uint8_t id[16];
    uint8_t pl[32];
    uint8_t a[2];
    unsigned code;
    world(1);
    expect(open_role(0, MCP_ROLE_CONTROL) == 0, "control");
    mkid(id, 1);
    wr_u16(a, 5u);
    expect(send_only(0, CMD_T_NET_RELEASE, pl, with_id(pl, id, a, 2u)) == 0, "accepted");
    (void)cmd_worker_step(&g_c);
    drop(0); /* the Mac never heard OK */
    work();
    expect(px.release_calls == 0u && px.disarm_calls == 0u && !g_c.link.release_on, "OK not delivered: the link stays as it is");
    expect(open_role(2, MCP_ROLE_CONTROL) == 0 && query(2, id, &code) == JOP_CANCELLED, "journal: cancel");
}

/* ---- SELF_REMOVE cut at every step -------------------------------------------------------------------------------- */

static int file_is(const char *path, const char *want)
{
    uint8_t b[16];
    size_t n = 0;
    return plat_mem_get(path, b, sizeof b, &n) && n == strlen(want) && memcmp(b, want, n) == 0;
}

static void self_remove_cut(int old_off, long cut, int *finished, int *recovered, int *recovered_cancel)
{
    uint8_t id[16];
    unsigned st;
    int closed;
    world(0);
    if (old_off) {
        plat_mem_put(SELF_REMOVE_OFF, "olddd", 5u);
    }
    expect(open_role(1, MCP_ROLE_BULK) == 0, "bulk");
    mkid(id, 1);
    expect(mac_feed(&g_m[1], g_s[1].conn, CMD_T_SELF_REMOVE, 0, id, 16u) == 0, "feed");
    plat_mem_fail_after(plat_mem_calls() + cut);
    (void)collect(1, &closed);
    work();
    plat_mem_power_back();
    {
        int in_place = file_is(SELF_REMOVE_CXI, "module");
        int moved = file_is(SELF_REMOVE_OFF, "module");
        expect(in_place != moved, "the module file is whole under exactly one of its two names");
        *finished = moved;
    }
    memset(&g_j2, 0, sizeof g_j2);
    (void)journal_load(&g_j2, 2u);
    st = journal_query(&g_j2, id, NULL);
    {
        uint8_t jb[8];
        size_t jn = 0;
        int has = plat_mem_get(JOURNAL_LOG, jb, sizeof jb, &jn);
        if (st == JOP_UNKNOWN && (!has || jn == 0u)) {
            st = JOP_NOT_SEEN;
        }
    }
    expect(st == JOP_NOT_SEEN || st == JOP_STARTED || st == JOP_DONE_OK, "the journal says: nothing, started, or done");
    if (st == JOP_DONE_OK) {
        expect(file_is(SELF_REMOVE_OFF, "module") && !plat_mem_exists(SELF_REMOVE_CXI), "done ok means the rename happened");
    }
    if (st == JOP_NOT_SEEN) {
        expect(file_is(SELF_REMOVE_CXI, "module"), "no begin line: nothing changed");
    }
    if (st == JOP_STARTED) { /* S5: the start-up recovery closes it by where the module is */
        FsSeqReport rep;
        int in_place = file_is(SELF_REMOVE_CXI, "module");
        unsigned st2;
        expect(fsseq_recover(&g_j2, 30u, &rep) == FSSEQ_OK && rep.found == 1u && rep.recovered == 1u && rep.failed == 0u,
               "recovery closes the open SELF_REMOVE");
        st2 = journal_query(&g_j2, id, NULL);
        if (in_place) {
            expect(st2 == JOP_CANCELLED && file_is(SELF_REMOVE_CXI, "module"), "cut before the rename: cancel (4), module in place");
        } else {
            expect(st2 == JOP_DONE_OK && file_is(SELF_REMOVE_OFF, "module"), "cut after the rename: done 0 (2)");
        }
        *recovered += 1;
        *recovered_cancel += in_place ? 1 : 0;
    }
}

static void test_self_remove_cuts(void)
{
    int variant;
    for (variant = 0; variant < 2; variant++) {
        long cut;
        int finished = 0;
        int seen_both = 0;
        int seen_unmoved = 0;
        int recovered = 0;
        int rec_cancel = 0;
        for (cut = 0; cut < 60 && !finished; cut++) {
            self_remove_cut(variant, cut, &finished, &recovered, &rec_cancel);
            seen_unmoved |= !finished;
        }
        expect(recovered > rec_cancel && rec_cancel > 0,
               "S5: some cuts leave an open sequence that recovery cancels, and the cut after the rename gets done 0");
        seen_both = finished && seen_unmoved;
        expect(seen_both, "a cut at every file call: some leave the module in place, the first uncut run moves it");
        expect(cut >= 6, "the sequence has at least six numbered calls");
    }
    /* S10: a cut after the old .off was deleted but before the swap line is journaled is IO, not JOURNAL (the old
     * backup is gone and the module is still in place: the Mac must see a real change happened) */
    {
        long cut;
        int saw_io = 0;
        int bad_journal = 0;
        for (cut = 0; cut < 60; cut++) {
            uint8_t id[16];
            int closed;
            world(0);
            plat_mem_put(SELF_REMOVE_OFF, "olddd", 5u);
            expect(open_role(1, MCP_ROLE_BULK) == 0, "bulk");
            mkid(id, 3);
            expect(mac_feed(&g_m[1], g_s[1].conn, CMD_T_SELF_REMOVE, 0, id, 16u) == 0, "feed");
            plat_mem_fail_after(plat_mem_calls() + cut);
            (void)collect(1, &closed);
            work();
            {
                int n = collect(1, &closed);
                int gone = !plat_mem_exists(SELF_REMOVE_OFF) && file_is(SELF_REMOVE_CXI, "module");
                if (n == 1 && err_of(&g_f[0]) == MCP_E_JOURNAL && gone) {
                    bad_journal = 1;
                }
                if (n == 1 && err_of(&g_f[0]) == MCP_E_IO && gone) {
                    saw_io = 1;
                }
            }
            plat_mem_power_back();
        }
        expect(!bad_journal, "S10: old .off deleted: never JOURNAL");
        expect(saw_io, "S10: the swap line failing after the old .off was deleted gives IO");
    }
    /* uncut run: .off replaced, journal begin, delete-old, swap, done */
    {
        uint8_t id[16];
        int closed;
        int n;
        world(0);
        plat_mem_put(SELF_REMOVE_OFF, "olddd", 5u);
        expect(open_role(1, MCP_ROLE_BULK) == 0, "bulk");
        mkid(id, 2);
        n = xchg(1, CMD_T_SELF_REMOVE, id, 16u, &closed);
        expect(n == 1 && g_f[0].h.type == PT_OK, "SELF_REMOVE OK");
        expect(file_is(SELF_REMOVE_OFF, "module") && !plat_mem_exists(SELF_REMOVE_CXI), "the old .off is gone, the module is the .off");
        expect(journal_current_line(&g_j) == 4u, "begin, delete-old, swap, done");
    }
}

int main(void)
{
    expect(strcmp(FSSEQ_SELF_REMOVE_CXI, SELF_REMOVE_CXI) == 0, "S5: fsseq's module path is cmd.h's");
    test_row_done_ok();
    test_row_done_error();
    test_row_cancelled();
    test_row_started_and_pending();
    test_row_not_seen_and_unknown();
    test_op_id_check();
    test_journal_refusal();
    test_drop_while_stalled();
    test_stop_under_job();
    test_no_journal_refused();
    test_vectors_m1b();
    test_status94();
    test_battery();
    test_status94_job_keeps_reading();
    test_queued_never_runs();
    test_one_at_a_time();
    test_progress_five_minute_hash();
    test_progress_stalled_call_and_queued();
    test_reboot();
    test_reboot_late_app();
    test_clock_set();
    test_clock_set_races();
    test_drop_during_begin();
    test_net_release_dropped();
    test_self_remove_cuts();
    printf("%lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}
