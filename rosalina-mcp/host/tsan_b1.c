/* SPDX-License-Identifier: GPL-3.0-or-later
 * B1 under ThreadSanitizer: the console's two threads as two pthreads. The main thread is mcp_net (sessions, pumps, the
 * Mac's side of the loopbacks); a second thread is mcp_work (cmd_worker_step). Part 1 is the review's scenario made
 * deterministic: the worker is held inside the begin write by the plat_mem hook while mcp_net drops the session and
 * accepts a new command. Part 2 is a stress loop of commands and drops. M1c-1 (review n4): the worker thread also runs
 * the SD-free poll (cmd_sd_free_poll, which writes sd_free under the lock), and mcp_net sends STATUS while it does, so
 * cmd_status reads those fields from the other thread. PC only (make -C rosalina-mcp/host tsan, needs
 * -fsanitize=thread): the lock of plat.h is a real mutex here (MCP_HOST_THREADS).
 */
#include <pthread.h>
#include <sched.h>
#include <stdatomic.h>
#include <stdio.h>
#include <string.h>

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

static Session g_s;
static MacSide g_m;
static CmdCtx g_c;
static Journal g_j;
static uint8_t g_out[8192];
static atomic_int g_in_begin;
static atomic_int g_net_done;
static atomic_int g_stop;
static atomic_uint g_polls;
static unsigned g_status_ok;

static void *worker_main(void *arg)
{
    (void)arg;
    while (!atomic_load(&g_stop)) {
        int did = cmd_worker_step(&g_c);
        if (cmd_sd_free_poll(&g_c) != 0) { /* every command marks the card dirty, so the poll runs often */
            atomic_fetch_add(&g_polls, 1u);
            did = 1;
        }
        if (did == 0) {
            sched_yield();
        }
    }
    return NULL;
}

/* In the worker, inside the begin write, no lock held: wait until mcp_net has dropped and re-accepted. */
static void hold_hook(void *arg)
{
    unsigned spins;
    (void)arg;
    atomic_store(&g_in_begin, 1);
    for (spins = 0; spins < 2000000u && !atomic_load(&g_net_done); spins++) {
        sched_yield();
    }
}

static void mkid(uint8_t id[16], unsigned n)
{
    memset(id, 0, 16u);
    wr_u32(id, g_j.boot);
    wr_u32(id + 4, 0u);
    wr_u32(id + 8, n);
    wr_u32(id + 12, 0x5A5A0000u + n);
}

static int open_session(int slot)
{
    int step = 0;
    px_loop_reset(PX_LOOP_BASE + slot);
    mac_init(&g_m);
    memset(&g_s, 0, sizeof g_s);
    px.peer_addr[PX_CONNS + slot] = 0x0A00002Au;
    if (session_open(&g_s, PX_LOOP_BASE + slot, &g_c) != 0) {
        return -1;
    }
    return loop_open(&g_s, &g_m, MCP_ROLE_CONTROL, &step);
}

static int send_arm(const uint8_t id[16])
{
    uint8_t pl[17];
    pl[16] = 1;
    memcpy(pl, id, 16u);
    if (mac_feed(&g_m, g_s.conn, CMD_T_ARM, 0, pl, sizeof pl) != 0) {
        return -1;
    }
    return session_pump(&g_s);
}

static void drop_session(void)
{
    session_wipe(&g_s);
    px_loop_close(g_s.conn);
}

/* Parse what the console sent (this also keeps the Mac side's sequence in step: a frame left unparsed would fail the next
 * one) and count the real STATUS replies: type OK, 94 bytes, byte 74 either the reading (4096) or all ones. The drain
 * may also hold an ARM reply or PROGRESS; those are parsed and not counted. */
static void absorb(const uint8_t *buf, size_t n)
{
    RFrame f[16];
    int i;
    int cnt;
    if (n == 0u) {
        return;
    }
    cnt = mac_parse(&g_m, buf, n, f, 16);
    expect(cnt >= 0, "the drained bytes are whole, well-formed frames in sequence");
    for (i = 0; i < cnt; i++) {
        if (f[i].h.type == PT_OK && f[i].h.len == CMD_STATUS_LEN) {
            uint64_t sd = rd_u64(f[i].p + 74);
            if (sd == 4096u || sd == ~(uint64_t)0) {
                g_status_ok++;
            }
        }
    }
}

/* STATUS from mcp_net while the worker thread may be in its poll or a job: the reply must be the 94 bytes, byte 74
 * either the reading or all ones (never torn: the u64 is copied under the lock). */
static void send_status(void)
{
    static uint8_t buf[8192];
    int closed = 0;
    size_t n;
    if (mac_feed(&g_m, g_s.conn, PT_STATUS, 0, NULL, 0) != 0 || session_pump(&g_s) != 0) {
        return;
    }
    n = pump_drain(&g_s, &closed, buf, sizeof buf);
    absorb(buf, n);
}

/* Pump the session until its reply is there (or 2 s of yields). */
static int wait_reply(void)
{
    unsigned spins;
    int closed = 0;
    for (spins = 0; spins < 2000000u; spins++) {
        absorb(g_out, pump_drain(&g_s, &closed, g_out, sizeof g_out));
        if (spins % 64u == 0u) {
            send_status();
        }
        if (closed) {
            return -1;
        }
        if (cmd_outstanding(&g_s) == 0) {
            return 0;
        }
        sched_yield();
    }
    return -1;
}

static unsigned pend_used(void)
{
    unsigned i;
    unsigned n = 0;
    for (i = 0; i < CMD_PEND_MAX; i++) {
        n += (g_c.pend[i].state != PEND_FREE) ? 1u : 0u;
    }
    return n;
}

int main(void)
{
    pthread_t th;
    uint8_t id1[16];
    uint8_t id2[16];
    unsigned it;
    unsigned done_ok = 0;
    unsigned seen_started = 0;
    unsigned ids = 0;
    px_fake_reset();
    px.manual_time = 1;
    px.have_key = 1;
    tm_key(px.key);
    px.arm_enabled = 1;
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    plat_mem_set_space(4096u, 99999u);
    memset(&g_j, 0, sizeof g_j);
    (void)journal_load(&g_j, 1u);
    cmd_init(&g_c, 1u, 0u, 1024u * 1024u, px.now_ms);
    g_c.journal = &g_j;
    g_c.auto_worker = 0;

    /* part 1: the drop during the begin write */
    expect(open_session(0) == 0, "control");
    mkid(id1, ++ids);
    mkid(id2, ++ids);
    expect(send_arm(id1) == 0, "first command accepted");
    plat_mem_on_write(1, hold_hook, NULL);
    expect(pthread_create(&th, NULL, worker_main, NULL) == 0, "worker thread");
    {
        unsigned spins;
        for (spins = 0; spins < 2000000u && !atomic_load(&g_in_begin); spins++) {
            sched_yield();
        }
    }
    expect(atomic_load(&g_in_begin) != 0, "the worker is inside the begin write");
    drop_session();
    expect(open_session(1) == 0, "the Mac reconnects while the worker is in the write");
    expect(send_arm(id2) == 0, "the second command is accepted meanwhile");
    atomic_store(&g_net_done, 1);
    expect(wait_reply() == 0, "the second command finishes");
    expect(journal_query(&g_j, id1, NULL) == JOP_CANCELLED, "first: begin and cancel");
    expect(journal_query(&g_j, id2, NULL) == JOP_DONE_OK, "second: its own begin, done");
    plat_mem_on_write(0, NULL, NULL);

    /* part 2: stress. Every third command is dropped as soon as it is sent. */
    for (it = 0; it < 150u; it++) {
        uint8_t id[16];
        drop_session();
        expect(open_session((int)(it % 3u)) == 0, "stress: connect");
        mkid(id, ++ids);
        if (send_arm(id) != 0) {
            expect(0, "stress: send");
            break;
        }
        if (it % 3u == 2u) {
            continue; /* dropped at the top of the next round, whatever the worker is doing */
        }
        expect(wait_reply() == 0, "stress: reply");
    }
    drop_session();
    atomic_store(&g_stop, 1);
    (void)pthread_join(th, NULL);
    while (cmd_worker_step(&g_c) != 0) {
    }
    expect(pend_used() == 0u, "no entry left TAKEN, RUNNING or queued");
    for (it = 1; it <= ids; it++) {
        uint8_t id[16];
        unsigned st;
        mkid(id, it);
        st = journal_query(&g_j, id, NULL);
        done_ok += (st == JOP_DONE_OK) ? 1u : 0u;
        seen_started += (st == JOP_STARTED) ? 1u : 0u;
    }
    expect(atomic_load(&g_polls) > 1u, "the worker thread ran the SD-free poll more than once");
    expect(g_status_ok > 0u, "STATUS was answered while the worker polled");
    expect(seen_started == 0u, "no command left started");
    expect(done_ok == px.arm_calls, "nothing ran twice: done lines equal plat_arm calls");
    if (g_failed != 0) {
        printf("tsan_b1: %d FAILED of %lu checks\n", g_failed, g_checks);
        return 1;
    }
    printf("tsan_b1: %lu checks ok\n", g_checks);
    return 0;
}
