/* SPDX-License-Identifier: GPL-3.0-or-later
 * LF-1 (LAUNCH-FIX-PLAN 4.1, 4.2, 4.3, 7): APP_LAUNCH (0x44) and APP_CLOSE (0x45) over the fake launcher (plat_posix.c, PxApp):
 * the capability bit, every frame refusal, every policy refusal (each one leaves the journal and the launcher untouched and does
 * not use up the op id), the journal lines in order, the OP_QUERY states, the disarm on every failure path after an arm, the
 * title mismatch (NO_CATCH 3), the deadline release, a staged request whose session ends. Title ids are made up.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/cmd_app.h"
#include "../src/core/cmd_title.h"
#include "plat_am.h"
#include "plat_mem.h"
#include "testmac.h"

#ifndef MCP_LAUNCH
#error "test_app is built with MCP_LAUNCH"
#endif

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
#define CTL 1
#define BLK 0
#define TID(n) (0x0004000000F00000ull + (uint64_t)(n))
#define SYSID 0x0004001000F00001ull /* not an SD application: high word 0004 0010 */
#define NOW_TID APP_TEST_ID

static Session g_s[NS];
static MacSide g_m[NS];
static CmdCtx g_c;
static CmdTitle g_t;
static Journal g_j;
static uint8_t g_out[8192];
static RFrame g_f[16];
static int g_closed;
static uint64_t g_protect[2];
static unsigned g_nprotect;

static void work(void)
{
    unsigned n;
    for (n = 0; n < 4000u && cmd_worker_step(&g_c) != 0; n++) {
    }
}

static int collect(int i)
{
    size_t got;
    g_closed = 0;
    got = pump_drain(&g_s[i], &g_closed, g_out, sizeof g_out);
    return (got == 0u) ? 0 : mac_parse(&g_m[i], g_out, got, g_f, 16u);
}

static int go(int i, uint8_t type, const uint8_t *p, size_t n)
{
    int rc = collect(i);
    (void)rc;
    expect(mac_feed(&g_m[i], g_s[i].conn, type, 0, p, n) == 0, "feed");
    rc = collect(i);
    if (rc == 0 && !g_closed) {
        work();
        rc = collect(i);
        work();
    }
    return rc;
}

static int open_role(int i, unsigned role)
{
    int step = 0;
    mac_init(&g_m[i]);
    px_loop_reset(PX_LOOP_BASE + i);
    if (session_open(&g_s[i], PX_LOOP_BASE + i, &g_c) != 0) {
        return -1;
    }
    return loop_open(&g_s[i], &g_m[i], role, &step);
}

static void drop(int i)
{
    session_wipe(&g_s[i]);
    px_loop_close(PX_LOOP_BASE + i);
}

static void reopen_ctl(void)
{
    drop(CTL);
    expect(open_role(CTL, MCP_ROLE_CONTROL) == 0, "reopen control");
}

/* A fresh world: setting = the launch setting (allow_launch: 0 off, 1 own, 2 any, 0xFF not read). */
static void world(uint8_t setting)
{
    int i;
    px_fake_reset();
    px.manual_time = 1;
    px.have_key = 1;
    tm_key(px.key);
    px.arm_enabled = 0;
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    plat_mem_mkdirs("/luma/mcp");
    am_reset();
    memset(&g_t, 0, sizeof g_t);
    memset(&g_j, 0, sizeof g_j);
    (void)journal_load(&g_j, 1u);
    cmd_init(&g_c, 1u, journal_current_line(&g_j), 1024u * 1024u, px.now_ms);
    g_c.journal = &g_j;
    g_c.auto_worker = 0;
    g_c.perm_bits = 3u;
    g_c.launch_setting = setting;
    cmd_title_init(&g_c, &g_t);
    cmd_title_set_protect(&g_c, g_protect, g_nprotect);
    g_t.owned.count = 1u;
    g_t.owned.e[0].id = TID(7);
    cmd_app_init(&g_c);
    for (i = 0; i < NS; i++) {
        memset(&g_s[i], 0, sizeof g_s[i]);
        mac_init(&g_m[i]);
    }
    expect(open_role(BLK, MCP_ROLE_BULK) == 0, "open bulk");
    expect(open_role(CTL, MCP_ROLE_CONTROL) == 0, "open control");
}

/* ---- frames and answers ------------------------------------------------------------------------------------------- */

typedef struct {
    uint64_t tid;
    uint8_t media, mode, flags;
    uint32_t nsf;
    uint16_t wait;
} L;

static L dl(uint64_t tid, uint8_t flags)
{
    L l;
    memset(&l, 0, sizeof l);
    l.tid = tid;
    l.media = 1u;
    l.flags = flags;
    l.wait = 5000u;
    return l;
}

static uint8_t g_op[16];
static uint8_t g_pl[40];

static void mkid(uint8_t id[16])
{
    static uint32_t seq;
    seq++;
    wr_u32(id, g_j.boot);
    wr_u32(id + 4, journal_current_line(&g_j));
    wr_u32(id + 8, seq * 2654435761u + 1u);
    wr_u32(id + 12, seq ^ 0xA5A5A5A5u);
}

static size_t mk_launch(uint8_t pl[40], const uint8_t op[16], const L *l)
{
    memset(pl, 0, 40u);
    memcpy(pl, op, 16u);
    wr_u64(pl + 16, l->tid);
    pl[24] = l->media;
    pl[25] = l->mode;
    pl[26] = l->flags;
    wr_u32(pl + 28, l->nsf);
    wr_u16(pl + 32, l->wait);
    return 36u;
}

static size_t mk_close(uint8_t pl[40], const uint8_t op[16], uint64_t tid)
{
    memset(pl, 0, 40u);
    memcpy(pl, op, 16u);
    wr_u64(pl + 16, tid);
    return 24u;
}

static unsigned rc_of(int n)
{
    if (n != 1) {
        return 0xFFFFu;
    }
    if (g_f[0].h.type == PT_OK) {
        return 0u;
    }
    return (g_f[0].h.type == PT_ERR && g_f[0].h.len == 6u) ? rd_u16(g_f[0].p) : 0xFFFEu;
}

static uint32_t det_of(void)
{
    return (g_f[0].h.type == PT_ERR && g_f[0].h.len == 6u) ? rd_u32(g_f[0].p + 2) : 0xFFFFFFFFu;
}

/* A new op id, then the call. */
static int launch(const L *l)
{
    mkid(g_op);
    return go(CTL, CMD_T_APP_LAUNCH, g_pl, mk_launch(g_pl, g_op, l));
}

static int launch_same(const L *l)
{
    return go(CTL, CMD_T_APP_LAUNCH, g_pl, mk_launch(g_pl, g_op, l));
}

static int close_app(uint64_t tid)
{
    mkid(g_op);
    return go(CTL, CMD_T_APP_CLOSE, g_pl, mk_close(g_pl, g_op, tid));
}

static unsigned query(const uint8_t id[16], unsigned *code)
{
    int n;
    (void)collect(CTL);
    expect(mac_feed(&g_m[CTL], g_s[CTL].conn, CMD_T_OP_QUERY, 0, id, 16u) == 0, "feed query");
    n = collect(CTL);
    if (n != 1 || g_f[0].h.type != PT_OK || g_f[0].h.len < 1u) {
        return 0xFFu;
    }
    if (code != NULL) {
        *code = (g_f[0].h.len == 3u) ? rd_u16(g_f[0].p + 1) : 0u;
    }
    return g_f[0].p[0];
}

/* ---- journal and launcher snapshots ------------------------------------------------------------------------------- */

static JournalReader g_jr;

/* The steps of this command, in file order, into steps[]; *last = the result of the last line. Returns the count. */
static int jseq(const char *cmd, int *steps, int max, unsigned *last)
{
    JournalLine l;
    int n = 0, rc;
    if (journal_reader_open(&g_jr) != 0) {
        return 0;
    }
    while ((rc = journal_reader_next(&g_jr, &l)) != 0) {
        if (rc < 0) {
            break;
        }
        if (rc == 1 && strcmp(l.command, cmd) == 0 && n < max) {
            steps[n++] = (int)l.step;
            if (last != NULL) {
                *last = l.result;
            }
        }
    }
    journal_reader_close(&g_jr);
    return n;
}

static int jis(const char *cmd, const int *want, int nw, unsigned want_last, const char *what)
{
    int got[8];
    unsigned last = 0xFFFFu;
    int n = jseq(cmd, got, 8, &last);
    int ok = (n == nw && memcmp(got, want, (size_t)nw * sizeof(int)) == 0 && (nw == 0 || last == want_last));
    expect(ok, what);
    return ok;
}

typedef struct {
    uint32_t jline;
    unsigned arm, launch, wait, rel, dis, close;
} Snap;

static Snap snap(void)
{
    Snap s;
    s.jline = journal_current_line(&g_j);
    s.arm = px.app.arm_calls;
    s.launch = px.app.launch_calls;
    s.wait = px.app.wait_calls;
    s.rel = px.app.release_calls;
    s.dis = px.app.disarm_calls;
    s.close = px.app.close_calls;
    return s;
}

/* Nothing was written and the launcher was not touched (a refusal before `begin`). */
static void untouched(const Snap *a, const char *what)
{
    Snap b = snap();
    char m[160];
    snprintf(m, sizeof m, "%s: journal and launcher untouched", what);
    expect(a->jline == b.jline && a->arm == b.arm && a->launch == b.launch && a->wait == b.wait && a->rel == b.rel &&
               a->dis == b.dis && a->close == b.close,
           m);
}

static void ok15(unsigned caught, uint32_t pid, uint32_t pmf, uint32_t ns, unsigned waited, const char *what)
{
    int ok = (g_f[0].h.type == PT_OK && g_f[0].h.len == APP_LAUNCH_REPLY && g_f[0].p[0] == caught && rd_u32(g_f[0].p + 1) == pid &&
              rd_u32(g_f[0].p + 5) == pmf && rd_u32(g_f[0].p + 9) == ns && rd_u16(g_f[0].p + 13) == waited);
    expect(ok, what);
}

static const int S_OK_CATCH[] = {JSTEP_BEGIN, JSTEP_ARM, JSTEP_LAUNCH, JSTEP_DONE};
static const int S_OK_PLAIN[] = {JSTEP_BEGIN, JSTEP_LAUNCH, JSTEP_DONE};
static const int S_OK_WAIT[] = {JSTEP_BEGIN, JSTEP_ARM, JSTEP_DONE};
#ifdef MCP_APP_CLOSE
static const int S_CLOSE[] = {JSTEP_BEGIN, JSTEP_TERMINATE, JSTEP_DONE};
#endif
/* A failure after `begin`: the error, the closing line with the code, OP_QUERY state 3 with the code. */
static void failed(int n, unsigned code, uint32_t detail, const int *steps, int ns, const char *cmd, const char *what)
{
    char m[160];
    unsigned q = 0;
    snprintf(m, sizeof m, "%s: ERR %u", what, code);
    expect(rc_of(n) == code, m);
    snprintf(m, sizeof m, "%s: detail %#x", what, (unsigned)detail);
    expect(det_of() == detail, m);
    snprintf(m, sizeof m, "%s: journal lines and the done line carry the code", what);
    (void)jis(cmd, steps, ns, code, m);
    snprintf(m, sizeof m, "%s: OP_QUERY state 3 with the code", what);
    expect(query(g_op, &q) == JOP_DONE_ERR && q == code, m);
}

/* ---- the tests ---------------------------------------------------------------------------------------------------- */

static void t_caps(void)
{
    L l = dl(NOW_TID, 1u);
    world(2u);
    expect(CMD_CAP_APP == (1u << 15), "bit 15");
    expect((g_c.caps_extra & CMD_CAP_APP) != 0u, "cmd_app_init sets bit 15 when the launcher is there");
    world(2u);
    px.app.unavailable = 1;
    g_c.caps_extra = 0u;
    cmd_app_init(&g_c);
    expect((g_c.caps_extra & CMD_CAP_APP) == 0u, "bit 15 stays clear when the launcher is not there");
    expect(rc_of(launch(&l)) == MCP_E_UNSUPPORTED, "no launcher: APP_LAUNCH is UNSUPPORTED");
    expect(rc_of(close_app(NOW_TID)) == MCP_E_UNSUPPORTED, "no launcher: APP_CLOSE is UNSUPPORTED");
    world(2u);
    expect(CMD_T_APP_LAUNCH == 0x44u && CMD_T_APP_CLOSE == 0x45u, "the ids");
    mkid(g_op);
    expect(rc_of(go(BLK, CMD_T_APP_LAUNCH, g_pl, mk_launch(g_pl, g_op, &l))) == MCP_E_UNSUPPORTED, "bulk role: APP_LAUNCH UNSUPPORTED");
    expect(rc_of(go(BLK, CMD_T_APP_CLOSE, g_pl, mk_close(g_pl, g_op, NOW_TID))) == MCP_E_UNSUPPORTED, "bulk role: APP_CLOSE UNSUPPORTED");
    expect(px.app.wait_calls == 0u && px.app.close_calls == 0u, "bulk role: the launcher is untouched");
}

static void t_frames(void)
{
    Snap a;
    L l = dl(NOW_TID, 1u);
    size_t n;
    world(2u);
    a = snap();
    mkid(g_op);
    expect(rc_of(go(CTL, CMD_T_APP_LAUNCH, g_pl, 35u)) == MCP_E_BAD_FRAME && g_closed, "APP_LAUNCH too short: BAD_FRAME, session closed");
    untouched(&a, "short launch");
    reopen_ctl();
    n = mk_launch(g_pl, g_op, &l);
    expect(rc_of(go(CTL, CMD_T_APP_LAUNCH, g_pl, n + 1u)) == MCP_E_BAD_FRAME, "APP_LAUNCH too long: BAD_FRAME");
    reopen_ctl();
    n = mk_launch(g_pl, g_op, &l);
    g_pl[27] = 1u;
    expect(rc_of(go(CTL, CMD_T_APP_LAUNCH, g_pl, n)) == MCP_E_BAD_FRAME, "pad at 27: BAD_FRAME");
    reopen_ctl();
    n = mk_launch(g_pl, g_op, &l);
    g_pl[35] = 1u;
    expect(rc_of(go(CTL, CMD_T_APP_LAUNCH, g_pl, n)) == MCP_E_BAD_FRAME, "pad at 34..35: BAD_FRAME");
    reopen_ctl();
    l.mode = 2u;
    n = mk_launch(g_pl, g_op, &l);
    expect(rc_of(go(CTL, CMD_T_APP_LAUNCH, g_pl, n)) == MCP_E_BAD_FRAME, "mode 2: BAD_FRAME");
    reopen_ctl();
    l = dl(NOW_TID, 2u);
    n = mk_launch(g_pl, g_op, &l);
    expect(rc_of(go(CTL, CMD_T_APP_LAUNCH, g_pl, n)) == MCP_E_BAD_FRAME, "flags 2: BAD_FRAME");
    reopen_ctl();
    expect(rc_of(go(CTL, CMD_T_APP_CLOSE, g_pl, 23u)) == MCP_E_BAD_FRAME, "APP_CLOSE too short: BAD_FRAME");
    reopen_ctl();
    expect(rc_of(go(CTL, CMD_T_APP_CLOSE, g_pl, 25u)) == MCP_E_BAD_FRAME, "APP_CLOSE too long: BAD_FRAME");
    reopen_ctl();
    untouched(&a, "bad frames");
    l = dl(NOW_TID, 1u);
    l.media = 0u;
    expect(rc_of(launch(&l)) == MCP_E_POLICY && det_of() == 0u, "media 0 (NAND): POLICY");
    l.media = 2u;
    expect(rc_of(launch(&l)) == MCP_E_POLICY && det_of() == 2u, "media 2 (game card): POLICY");
    l = dl(NOW_TID, 1u);
    l.wait = 999u;
    expect(rc_of(launch(&l)) == MCP_E_TOO_BIG && det_of() == 999u, "wait 999: TOO_BIG");
    l.wait = 30001u;
    expect(rc_of(launch(&l)) == MCP_E_TOO_BIG && det_of() == 30001u, "wait 30001: TOO_BIG");
    l.wait = 0u;
    expect(rc_of(launch(&l)) == MCP_E_TOO_BIG, "wait 0: TOO_BIG");
    untouched(&a, "policy and size refusals");
    expect(!g_closed, "POLICY and TOO_BIG leave the session open");
    l.wait = 1000u;
    expect(rc_of(launch(&l)) == 0u, "wait 1000 is the lowest allowed");
    expect(px.app.wait_ms == 1000u, "the wait reached the launcher as 1000");
    world(2u);
    l.wait = 30000u;
    expect(rc_of(launch(&l)) == 0u && px.app.wait_ms == 30000u, "wait 30000 is the highest allowed");
}

static void t_policy(void)
{
    Snap a;
    L l = dl(NOW_TID, 1u);
    uint64_t ids[2];
    int n;
    /* order: system, protected, permission, owned, bulk job, running title, debugger */
    world(2u);
    a = snap();
    l.tid = SYSID;
    expect(rc_of(launch(&l)) == MCP_E_SYSTEM_TITLE, "launch of a system title: SYSTEM_TITLE");
    expect(rc_of(close_app(SYSID)) == MCP_E_SYSTEM_TITLE, "close of a system title: SYSTEM_TITLE");
    l.tid = TITLE_BUILTIN_PROTECT_FBI;
    expect(rc_of(launch(&l)) == MCP_E_PROTECTED, "launch of the built-in protected title: PROTECTED");
    expect(rc_of(close_app(TITLE_BUILTIN_PROTECT_FBI)) == MCP_E_PROTECTED, "close of it: PROTECTED");
    untouched(&a, "system and built-in protected");
    world(0u);
    l.tid = TITLE_BUILTIN_PROTECT_FBI;
    expect(rc_of(launch(&l)) == MCP_E_PROTECTED, "protected is checked before the setting");
    l.tid = NOW_TID;
    a = snap();
    expect(rc_of(launch(&l)) == MCP_E_PERM_OFF, "allow_launch off: PERM_OFF");
    expect(rc_of(close_app(NOW_TID)) == MCP_E_PERM_OFF, "allow_launch off: close is PERM_OFF");
    untouched(&a, "allow_launch off");
    world(0xFFu);
    a = snap();
    expect(rc_of(launch(&l)) == MCP_E_PERM_OFF, "setting not read (0xFF): PERM_OFF, the closed default");
    world(3u);
    expect(rc_of(launch(&l)) == MCP_E_PERM_OFF, "a setting out of range: PERM_OFF");
    ids[0] = TID(5);
    g_protect[0] = ids[0];
    g_nprotect = 1u;
    world(2u);
    l.tid = TID(5);
    a = snap();
    expect(rc_of(launch(&l)) == MCP_E_PROTECTED, "a title in the protect list: PROTECTED");
    expect(rc_of(close_app(TID(5))) == MCP_E_PROTECTED, "close of it: PROTECTED");
    untouched(&a, "protect list");
    g_nprotect = 0u;
    world(1u);
    a = snap();
    l.tid = TID(9);
    expect(rc_of(launch(&l)) == MCP_E_NOT_OWNED, "allow_launch own, a title we did not install: NOT_OWNED");
    expect(rc_of(close_app(TID(9))) == MCP_E_NOT_OWNED, "close of it: NOT_OWNED");
    untouched(&a, "not owned");
    l.tid = TID(7);
    expect(rc_of(launch(&l)) == 0u, "allow_launch own, an owned title: launches");
    world(1u);
    l.tid = NOW_TID;
    expect(rc_of(launch(&l)) == 0u, "allow_launch own, the test application: launches");
    world(2u);
    l.tid = TID(9);
    expect(rc_of(launch(&l)) == 0u, "allow_launch any, a title we did not install: launches");
    /* a bulk job */
    world(2u);
    g_c.link.bulk_running = 1;
    a = snap();
    l.tid = NOW_TID;
    expect(rc_of(launch(&l)) == MCP_E_BUSY && det_of() == APP_BUSY_JOB, "a bulk job runs: BUSY 0x4404");
    expect(rc_of(close_app(NOW_TID)) == MCP_E_BUSY && det_of() == APP_BUSY_JOB, "close with a bulk job: BUSY 0x4404");
    untouched(&a, "bulk job");
    g_c.link.bulk_running = 0;
    /* the running title */
    px.running_title = TID(3);
    expect(rc_of(launch(&l)) == MCP_E_RUNNING_TITLE && det_of() == 1u, "another application runs: RUNNING_TITLE 1");
    px.running_title = NOW_TID;
    expect(rc_of(launch(&l)) == MCP_E_RUNNING_TITLE && det_of() == 1u, "the same application runs: RUNNING_TITLE 1");
    px.running_title = TID(3);
    expect(rc_of(close_app(NOW_TID)) == MCP_E_NOT_FOUND && det_of() == APP_NOT_FOUND, "close of a title that is not the running one: NOT_FOUND 0x4501");
    px.running_title = 0u;
    expect(rc_of(close_app(NOW_TID)) == MCP_E_NOT_FOUND && det_of() == APP_NOT_FOUND, "close with nothing running: NOT_FOUND 0x4501");
    px.running_title_fail = 1;
    expect(rc_of(launch(&l)) == MCP_E_RUNNING_TITLE && det_of() == 2u, "the running title cannot be read: RUNNING_TITLE 2");
    expect(rc_of(close_app(NOW_TID)) == MCP_E_RUNNING_TITLE && det_of() == 2u, "close, unreadable: RUNNING_TITLE 2");
    untouched(&a, "running title");
    px.running_title_fail = 0;
    /* the debugger */
    px.app.dbg_off = 1;
    expect(rc_of(launch(&l)) == MCP_E_NO_CATCH && det_of() == 4u, "catch with the debugger off: NO_CATCH 4");
    untouched(&a, "debugger off");
    l.flags = 0u;
    expect(rc_of(launch(&l)) == 0u, "no catch with the debugger off: launches");
    /* a refusal does not use up the op id and writes nothing */
    world(0u);
    l = dl(NOW_TID, 1u);
    a = snap();
    expect(rc_of(launch(&l)) == MCP_E_PERM_OFF, "refusal first");
    untouched(&a, "the first try");
    g_c.launch_setting = 2u;
    n = launch_same(&l);
    expect(rc_of(n) == 0u, "the same op id, the setting fixed: runs (a refusal wrote no line)");
    {
        unsigned q = 9;
        expect(query(g_op, &q) == JOP_DONE_OK, "the op is done ok");
    }
}

static void t_launch_ok(void)
{
    L l = dl(NOW_TID, 1u);
    unsigned code = 0;
    uint8_t op[16];
    int n;
    world(2u);
    l.nsf = 0x1234u;
    mkid(g_op);
    memcpy(op, g_op, 16u);
    expect(mac_feed(&g_m[CTL], g_s[CTL].conn, CMD_T_APP_LAUNCH, 0, g_pl, mk_launch(g_pl, g_op, &l)) == 0, "feed the launch");
    expect(collect(CTL) == 0, "no reply before the worker");
    expect(query(op, &code) == 6u, "OP_QUERY: state 6 (pending) while queued");
    work();
    n = collect(CTL);
    expect(rc_of(n) == 0u, "the launch answers OK");
    ok15(1u, 0x42u, 0xA5u, 0u, 300u, "the reply: caught, pid, PM flags, NS result 0, waited 300 ms");
    expect(query(op, &code) == JOP_DONE_OK, "OP_QUERY: state 2 (done ok)");
    expect(px.app.arm_calls == 1u && px.app.launch_calls == 1u && px.app.wait_calls == 1u, "armed, launched, waited once each");
    expect(px.app.launch_tid == NOW_TID && px.app.launch_media == 1u && px.app.launch_flags == 0x1234u, "the launcher got the title, the media and the NS flags");
    expect(px.app.wait_catch == 1u && px.app.wait_ms == 5000u, "the wait asked to catch, for 5000 ms");
    expect(px.app.disarm_calls == 0u && px.app.release_calls == 0u, "no disarm and no release on success");
    expect(px.app.caught == 1 && px.app.armed == 0, "the context holds the caught process");
    (void)jis("APP_LAUNCH", S_OK_CATCH, 4, 0u, "journal: begin, arm, launch, done 0");
    expect(g_c.app.caught_live == 1u, "the deadline is running");
    expect(g_c.app.req_state == 0u, "the staged request is free again");
    /* the same op id again: BAD_OP_ID, the launcher untouched */
    px.running_title = 0u;
    px.app.caught = 0;
    {
        Snap a = snap();
        expect(rc_of(launch_same(&l)) == MCP_E_BAD_OP_ID, "the same op id again: BAD_OP_ID");
        untouched(&a, "the retried op id");
    }
    /* no catch */
    world(2u);
    l = dl(NOW_TID, 0u);
    expect(rc_of(launch(&l)) == 0u, "launch without catch");
    ok15(0u, 0x42u, 0xA5u, 0u, 300u, "the reply: not caught");
    expect(px.app.arm_calls == 0u && px.app.launch_calls == 1u && px.app.wait_catch == 0u, "no arm, a launch, a wait without catch");
    (void)jis("APP_LAUNCH", S_OK_PLAIN, 3, 0u, "journal: begin, launch, done 0");
    expect(g_c.app.caught_live == 0u, "no deadline without a catch");
    /* mode 1: wait for someone else's launch */
    world(2u);
    l = dl(NOW_TID, 1u);
    l.mode = 1u;
    expect(rc_of(launch(&l)) == 0u, "mode 1 with catch");
    expect(px.app.arm_calls == 1u && px.app.launch_calls == 0u && px.app.wait_calls == 1u, "mode 1: armed, no NS launch, waited");
    (void)jis("APP_LAUNCH", S_OK_WAIT, 3, 0u, "journal: begin, arm, done 0 (no launch step)");
    ok15(1u, 0x42u, 0xA5u, 0u, 300u, "mode 1 reply");
    world(2u);
    l = dl(NOW_TID, 0u);
    l.mode = 1u;
    expect(rc_of(launch(&l)) == 0u && px.app.arm_calls == 0u && px.app.launch_calls == 0u, "mode 1 without catch: a wait only");
}

static void t_fail_paths(void)
{
    L l = dl(NOW_TID, 1u);
    static const int B_A_L_D[] = {JSTEP_BEGIN, JSTEP_ARM, JSTEP_LAUNCH, JSTEP_DONE};
    static const int B_A_D[] = {JSTEP_BEGIN, JSTEP_ARM, JSTEP_DONE};
    static const int B_L_D[] = {JSTEP_BEGIN, JSTEP_LAUNCH, JSTEP_DONE};
    /* NS refuses the launch */
    world(2u);
    px.app.ns_err = (int32_t)0xD8E007F7;
    failed(launch(&l), MCP_E_NS, 0xD8E007F7u, B_A_L_D, 4, "APP_LAUNCH", "NS error");
    expect(px.app.arm_calls == 1u && px.app.disarm_calls == 1u && px.app.armed == 0, "NS error: the arm was dropped");
    expect(px.app.wait_calls == 0u, "NS error: no wait");
    expect(g_c.app.caught_live == 0u, "NS error: no deadline");
    /* the same without catch: nothing to disarm */
    world(2u);
    px.app.ns_err = (int32_t)0xD8E007F7;
    l = dl(NOW_TID, 0u);
    failed(launch(&l), MCP_E_NS, 0xD8E007F7u, B_L_D, 3, "APP_LAUNCH", "NS error, no catch");
    expect(px.app.arm_calls == 0u && px.app.disarm_calls == 0u, "NS error, no catch: no arm, no disarm");
    /* ns:s port full */
    world(2u);
    l = dl(NOW_TID, 1u);
    px.app.ns_busy = 1;
    failed(launch(&l), MCP_E_BUSY, APP_BUSY_PORT, B_A_L_D, 4, "APP_LAUNCH", "ns:s port full");
    expect(px.app.disarm_calls == 1u && px.app.armed == 0, "port full: the arm was dropped");
    /* LF-6b: the disarm did not end in 2 s: the arm may stand, so the answer is BUSY 0x4405, not the first error */
    world(2u);
    px.app.disarm_timeout = 1;
    px.app.ns_err = (int32_t)0xD8E007F7;
    failed(launch(&l), MCP_E_BUSY, APP_BUSY_DISARM, B_A_L_D, 4, "APP_LAUNCH", "NS error, disarm timed out");
    expect(px.app.disarm_calls == 1u && px.app.armed == 1, "disarm timeout: the arm stands and is reported, not hidden");
    world(2u);
    px.app.disarm_timeout = 1;
    px.app.no_launch = 1;
    failed(launch(&l), MCP_E_BUSY, APP_BUSY_DISARM, B_A_L_D, 4, "APP_LAUNCH", "no launch, disarm timed out");
    /* the application never appeared */
    world(2u);
    px.app.no_launch = 1;
    failed(launch(&l), MCP_E_NO_CATCH, 1u, B_A_L_D, 4, "APP_LAUNCH", "no launch seen");
    expect(px.app.disarm_calls == 1u && px.app.armed == 0 && px.app.wait_calls == 1u, "no launch: waited, then the arm was dropped");
    /* it runs but was not caught */
    world(2u);
    px.app.uncaught = 1;
    failed(launch(&l), MCP_E_NO_CATCH, 2u, B_A_L_D, 4, "APP_LAUNCH", "running, not caught");
    expect(px.app.disarm_calls == 1u && px.app.armed == 0, "not caught: the arm was dropped");
    /* another title launched: released uncaught */
    world(2u);
    px.app.other_title = TID(4);
    failed(launch(&l), MCP_E_NO_CATCH, 3u, B_A_L_D, 4, "APP_LAUNCH", "another title attached (mismatch)");
    expect(px.app.release_calls == 1u && px.app.disarm_calls == 1u, "mismatch: released and disarmed");
    expect(px.app.caught == 0 && px.app.armed == 0, "mismatch: no context left holding the other title");
    expect(g_c.app.caught_live == 0u, "mismatch: no deadline");
    world(2u);
    px.app.other_title = TID(4);
    l.mode = 1u;
    failed(launch(&l), MCP_E_NO_CATCH, 3u, B_A_D, 3, "APP_LAUNCH", "mode 1, another title attached");
    expect(px.app.release_calls == 1u && px.app.disarm_calls == 1u && px.app.launch_calls == 0u, "mode 1 mismatch: released, disarmed");
    /* mode 1 and no catch: nothing arrived */
    world(2u);
    l = dl(NOW_TID, 0u);
    l.mode = 1u;
    px.app.no_launch = 1;
    {
        static const int B_D[] = {JSTEP_BEGIN, JSTEP_DONE};
        failed(launch(&l), MCP_E_NO_CATCH, 1u, B_D, 2, "APP_LAUNCH", "mode 1, no catch, nothing came");
    }
    expect(px.app.disarm_calls == 0u, "no catch: no disarm");
    /* arm refusals: nothing of ours was armed, so nothing is dropped, and a menu's arm survives */
    world(2u);
    l = dl(NOW_TID, 1u);
    px.app.armed = 1; /* the menu's own arm */
    failed(launch(&l), MCP_E_BUSY, APP_BUSY_ARMED, B_A_D, 3, "APP_LAUNCH", "arm: already armed");
    expect(px.app.disarm_calls == 0u && px.app.armed == 1 && px.app.launch_calls == 0u, "already armed: not disarmed, the other arm survives, no launch");
    world(2u);
    px.app.arm_err = PLAT_E_APP_NOCTX;
    failed(launch(&l), MCP_E_BUSY, APP_BUSY_NOCTX, B_A_D, 3, "APP_LAUNCH", "arm: no free context");
    expect(px.app.disarm_calls == 0u && px.app.launch_calls == 0u, "no context: no disarm, no launch");
    world(2u);
    px.app.arm_err = PLAT_E_APP_NODBG;
    failed(launch(&l), MCP_E_NO_CATCH, 4u, B_A_D, 3, "APP_LAUNCH", "arm: the debugger is off");
    expect(px.app.disarm_calls == 0u && px.app.launch_calls == 0u, "debugger off at the arm: no disarm, no launch");
    world(2u);
    px.app.arm_err = -5;
    failed(launch(&l), MCP_E_IO, 5u, B_A_D, 3, "APP_LAUNCH", "arm: another error");
    expect(px.app.disarm_calls == 0u && px.app.launch_calls == 0u, "arm error: no disarm, no launch");
}

#ifdef MCP_APP_CLOSE
/* MCP_APP_CLOSE (a debug build, never a release): the close of before LF-CLOSE B1, served again. Built as test_app_close. */
static void t_close(void)
{
    unsigned code = 0;
    L l = dl(NOW_TID, 1u);
    static const int B_T_D[] = {JSTEP_BEGIN, JSTEP_TERMINATE, JSTEP_DONE};
    world(2u);
    px.running_title = NOW_TID;
    px.app.close_ns_err = 0;
    expect(rc_of(close_app(NOW_TID)) == MCP_E_NS && px.running_title == NOW_TID, "app in front (no HOME): the APT order is refused, the app runs on");
    world(2u);
    px.running_title = NOW_TID;
    px.app.home_route = 1;
    expect(rc_of(close_app(NOW_TID)) == 0u, "close of the running application");
    expect(g_f[0].h.len == APP_CLOSE_REPLY && rd_u32(g_f[0].p) == 0u && rd_u32(g_f[0].p + 4) == 0u && rd_u16(g_f[0].p + 8) == 120u,
           "the reply: NS 0, PM 0, gone after 120 ms");
    (void)jis("APP_CLOSE", S_CLOSE, 3, 0u, "journal: begin, terminate, done 0");
    expect(px.app.close_calls == 1u && px.running_title == 0u, "closed, nothing runs now");
    expect(query(g_op, &code) == JOP_DONE_OK, "OP_QUERY: done ok");
    /* APT refused the order */
    world(2u);
    px.running_title = NOW_TID;
    px.app.home_route = 1;
    px.app.close_ns_err = (int32_t)0xC8A0CFF0;
    failed(close_app(NOW_TID), MCP_E_NS, 0xC8A0CFF0u, B_T_D, 3, "APP_CLOSE", "APT refused the order: NS with its code");
    expect(px.running_title == NOW_TID, "APT refused: the app still runs (no kill)");
    /* stuck */
    world(2u);
    px.running_title = NOW_TID;
    px.app.home_route = 1;
    px.app.close_stuck = 1;
    failed(close_app(NOW_TID), MCP_E_IO, APP_IO_ORDERED, B_T_D, 3, "APP_CLOSE", "ordered, not gone in time");
    /* port full */
    world(2u);
    px.running_title = NOW_TID;
    px.app.home_route = 1;
    px.app.ns_busy = 1;
    failed(close_app(NOW_TID), MCP_E_BUSY, APP_BUSY_PORT, B_T_D, 3, "APP_CLOSE", "ns:s port full");
    /* a launch with catch, then a close: the deadline is over */
    world(2u);
    expect(rc_of(launch(&l)) == 0u && g_c.app.caught_live == 1u, "launch with catch");
    px.app.home_route = 1;
    expect(rc_of(close_app(NOW_TID)) == 0u, "close after the launch");
    expect(g_c.app.caught_live == 0u && px.app.caught == 0, "the close ends the deadline and the context");
    px.now_ms += 60000u;
    (void)cmd_worker_step(&g_c);
    expect(px.app.release_calls == 0u, "no release after a close");
}
#else
/* LF-CLOSE: APP_CLOSE is always refused (POLICY 0x4504, before `begin`): the app runs on, nothing is written, the launcher is not
 * touched, a caught context is left to its deadline. The refusals of PROTOCOL 4.2 still come first (t_policy). */
static void t_close(void)
{
    unsigned code = 0;
    Snap a;
    L l = dl(NOW_TID, 1u);
    world(2u);
    px.running_title = NOW_TID;
    a = snap();
    expect(rc_of(close_app(NOW_TID)) == MCP_E_POLICY && det_of() == APP_REFUSE_HOME, "close of the running application: POLICY 0x4504");
    expect(APP_REFUSE_HOME == 0x4504u && px.running_title == NOW_TID, "the app still runs");
    untouched(&a, "refused close");
    expect(query(g_op, &code) == JOP_NOT_SEEN, "OP_QUERY: the refused close was never seen (no journal line)");
    /* the same refusal with the port full, or the title not running: the earlier refusals keep their codes */
    world(2u);
    px.running_title = NOW_TID;
    px.app.ns_busy = 1;
    expect(rc_of(close_app(NOW_TID)) == MCP_E_POLICY && det_of() == APP_REFUSE_HOME, "port full: still POLICY 0x4504, no platform call");
    world(2u);
    expect(rc_of(close_app(NOW_TID)) == MCP_E_NOT_FOUND && det_of() == APP_NOT_FOUND, "not running: NOT_FOUND still comes first");
    /* a launch with catch, then a close: refused, the context stays and the deadline still releases it */
    world(2u);
    expect(rc_of(launch(&l)) == 0u && g_c.app.caught_live == 1u, "launch with catch");
    a = snap();
    expect(rc_of(close_app(NOW_TID)) == MCP_E_POLICY && det_of() == APP_REFUSE_HOME, "close after the launch: refused");
    untouched(&a, "refused close of a caught launch");
    expect(g_c.app.caught_live == 1u && px.app.caught != 0, "the caught context is untouched");
    px.now_ms += 15000u;
    (void)cmd_worker_step(&g_c);
    expect(px.app.release_calls == 1u && g_c.app.caught_live == 0u, "the deadline still releases it");
}

#endif /* MCP_APP_CLOSE */

static void t_deadline(void)
{
    L l = dl(NOW_TID, 1u);
    world(2u);
    expect(rc_of(launch(&l)) == 0u && g_c.app.caught_live == 1u, "a caught launch");
    px.now_ms += 14000u;
    (void)cmd_worker_step(&g_c);
    expect(px.app.release_calls == 0u && g_c.app.caught_live == 1u, "14 s after the catch: held");
    px.now_ms += 1000u;
    (void)cmd_worker_step(&g_c);
    expect(px.app.release_calls == 1u && g_c.app.caught_live == 0u && px.app.caught == 0, "15 s after the catch: released");
    px.now_ms += 30000u;
    (void)cmd_worker_step(&g_c);
    expect(px.app.release_calls == 1u, "released once");
    /* a client took it */
    world(2u);
    expect(rc_of(launch(&l)) == 0u && g_c.app.caught_live == 1u, "a caught launch (2)");
    px.app.taken = 1;
    px.now_ms += 20000u;
    (void)cmd_worker_step(&g_c);
    expect(px.app.release_calls == 0u && g_c.app.caught_live == 0u, "taken by a client: never released by the deadline");
    /* a launch without catch has no deadline */
    world(2u);
    l = dl(NOW_TID, 0u);
    expect(rc_of(launch(&l)) == 0u, "launch, no catch");
    px.now_ms += 60000u;
    (void)cmd_worker_step(&g_c);
    expect(px.app.release_calls == 0u, "no catch: no release");
}

static void t_staged(void)
{
    L l = dl(NOW_TID, 1u);
    uint8_t op2[16];
    Snap a;
    int n;
    world(2u);
    /* two app commands before the worker runs: the second is BUSY, the first still runs */
    mkid(g_op);
    expect(mac_feed(&g_m[CTL], g_s[CTL].conn, CMD_T_APP_LAUNCH, 0, g_pl, mk_launch(g_pl, g_op, &l)) == 0, "feed one");
    expect(collect(CTL) == 0, "queued, no reply yet");
    mkid(op2);
    mk_launch(g_pl, op2, &l);
    expect(mac_feed(&g_m[CTL], g_s[CTL].conn, CMD_T_APP_LAUNCH, 0, g_pl, 36u) == 0, "feed two");
    n = collect(CTL);
    expect(rc_of(n) == MCP_E_BUSY, "a second app command while one is staged: BUSY");
    work();
    n = collect(CTL);
    expect(n == 1 && g_f[0].h.type == PT_OK, "the first one still runs and answers OK");
    expect(px.app.launch_calls == 1u, "one launch");
    /* a session that ends with a request staged frees it */
    world(2u);
    mkid(g_op);
    expect(mac_feed(&g_m[CTL], g_s[CTL].conn, CMD_T_APP_LAUNCH, 0, g_pl, mk_launch(g_pl, g_op, &l)) == 0, "feed (gone)");
    expect(collect(CTL) == 0 && g_c.app.req_state == 1u, "staged");
    a = snap();
    drop(CTL);
    work();
    expect(g_c.app.req_state == 0u, "the session ended: the staged request is free");
    expect(px.app.launch_calls == a.launch && px.app.arm_calls == a.arm, "the dropped request never ran");
    expect(open_role(CTL, MCP_ROLE_CONTROL) == 0, "a new control session");
    expect(rc_of(launch(&l)) == 0u, "the next app command runs (not BUSY)");
}

/* LF-2B F1: STATUS bytes 94..101 hold the running title id (little-endian), all ones until read or when the read fails. */
static int status_title(uint64_t *v)
{
    int n = go(CTL, PT_STATUS, NULL, 0u);
    if (n != 1 || g_f[0].h.type != PT_OK || g_f[0].h.len < 102u) {
        return -1;
    }
    *v = rd_u64(g_f[0].p + 94);
    return 0;
}

static void t_status_title(void)
{
    uint64_t v = 0;
    const uint64_t ALL = ~(uint64_t)0;
    L l = dl(TID(5), 0u);
    world(2u);
    expect(status_title(&v) == 0 && v == ALL, "STATUS 94: all ones before the first poll");
    px.running_title = TID(3);
    expect(cmd_title_poll(&g_c, 0) == 1, "the first poll reads");
    expect(status_title(&v) == 0 && v == TID(3), "STATUS 94: the running title, little-endian");
    expect(g_f[0].p[94] == (uint8_t)TID(3) && g_f[0].p[96] == 0xF0u && g_f[0].p[100] == 0x04u, "the byte order is little-endian");
    px.running_title = TID(4);
    expect(cmd_title_poll(&g_c, 0) == 0 && status_title(&v) == 0 && v == TID(3), "no second read inside 5 s");
    px.now_ms += 5000u;
    g_c.job.active = 1;
    expect(cmd_title_poll(&g_c, 0) == 0, "no read while a job runs");
    g_c.job.active = 0;
    expect(cmd_title_poll(&g_c, 0) == 1 && status_title(&v) == 0 && v == TID(4), "read again after 5 s with no job");
    px.running_title = 0u;
    expect(cmd_title_poll(&g_c, 1) == 1 && status_title(&v) == 0 && v == 0u, "forced read: no application shows 0");
    px.running_title_fail = 1;
    expect(cmd_title_poll(&g_c, 1) == 1 && status_title(&v) == 0 && v == ALL, "a failed read stores all ones, never a guess");
    px.running_title_fail = 0;
    /* APP_LAUNCH reads it again at its end: a settle never reads an old value */
    world(2u);
    (void)cmd_title_poll(&g_c, 1);
    expect(status_title(&v) == 0 && v == 0u, "before the launch: 0");
    expect(rc_of(launch(&l)) == 0u, "launch ok");
    expect(status_title(&v) == 0 && v == TID(5), "right after APP_LAUNCH: STATUS names it, no 5 s wait");
#ifdef MCP_APP_CLOSE
    px.app.home_route = 1;
    expect(rc_of(close_app(TID(5))) == 0u, "close ok");
    expect(status_title(&v) == 0 && v == 0u, "right after APP_CLOSE: 0");
#else
    expect(rc_of(close_app(TID(5))) == MCP_E_POLICY, "close refused");
    expect(status_title(&v) == 0 && v == TID(5), "after a refused APP_CLOSE: STATUS still names the app");
#endif
}

/* ---- mode 2, front: HOME's note, then one restart (APP-FRONT-PLAN 3, Route 1) -------------------------------------- */

static const uint8_t ZERO_NOTE[0x40];

/* A world with TID(7) installed and ours, and nothing running. */
static void front_world(uint8_t setting)
{
    world(setting);
    am_add_title(TID(7), 1u, 1000u);
    px.running_title = 0u;
}

static L fl(uint64_t tid)
{
    L l = dl(tid, 0u);
    l.mode = APP_MODE_FRONT;
    return l;
}

/* A refusal before `begin`: nothing written, stored, stopped or restarted. */
static void front_refused(const L *l, unsigned code, uint32_t detail, const char *what)
{
    Snap a = snap();
    int n = launch(l);
    expect(rc_of(n) == code && det_of() == detail, what);
    untouched(&a, what);
    expect(px.app.note_stores == 0u && px.stop_calls == 0u && px.app.restart_calls == 0u, what);
}

/* A failure after `begin`: the code, no restart, the note zeroed. */
static void front_note_failed(uint32_t detail, const char *what)
{
    L l = fl(TID(7));
    int n = launch(&l);
    failed(n, MCP_E_IO, detail, S_OK_PLAIN, 3, "APP_LAUNCH", what);
    expect(px.stop_calls == 0u && px.app.restart_calls == 0u, what);
}

static void t_front_refusals(void)
{
    L l;
    front_world(2u);
    px.running_title = TID(9);
    l = fl(TID(7));
    front_refused(&l, MCP_E_RUNNING_TITLE, 1u, "front: an app runs");
    px.running_title = TID(7);
    front_refused(&l, MCP_E_RUNNING_TITLE, 1u, "front: the asked-for app itself runs");
    px.running_title = 0u;
    l = fl(TID(8));
    front_refused(&l, MCP_E_NOT_FOUND, 0u, "front: not installed");
    l = fl(SYSID);
    front_refused(&l, MCP_E_SYSTEM_TITLE, 0u, "front: a system title");
    l = fl(TID(7));
    am.open_busy = 1;
    front_refused(&l, MCP_E_AM_BUSY, (uint32_t)PLAT_E_BUSY, "front: AM cannot be opened");
    front_world(0u);
    front_refused(&l, MCP_E_PERM_OFF, 0u, "front: allow_launch off");
    front_world(1u);
    am_add_title(TID(8), 1u, 1000u);
    l = fl(TID(8));
    front_refused(&l, MCP_E_NOT_OWNED, 0u, "front: own, and not ours");
}

static void t_front_frames(void)
{
    L l;
    front_world(2u);
    expect((g_c.caps_extra & CMD_CAP_APP_FRONT) != 0u, "front: capability bit 18");
    l = fl(TID(7));
    l.flags = 1u;
    expect(rc_of(launch(&l)) == MCP_E_BAD_FRAME, "front: no catch");
    reopen_ctl();
    l = fl(TID(7));
    l.nsf = 1u;
    expect(rc_of(launch(&l)) == MCP_E_BAD_FRAME, "front: no NS flags");
    reopen_ctl();
    l = fl(TID(7));
    l.mode = 3u;
    expect(rc_of(launch(&l)) == MCP_E_BAD_FRAME, "front: mode 3 is unknown");
    reopen_ctl();
    g_c.caps_extra &= ~CMD_CAP_APP_FRONT;
    l = fl(TID(7));
    front_refused(&l, MCP_E_UNSUPPORTED, CMD_T_APP_LAUNCH, "front: without bit 18");
    px.app.unavailable = 1;
    cmd_app_init(&g_c);
    expect((g_c.caps_extra & CMD_CAP_APP_FRONT) == 0u, "front: no ns:s, no bit 18");
}

static void t_front_ok(void)
{
    uint8_t note[0x40];
    L l;
    int n;
    front_world(1u);
    l = fl(TID(7));
    n = launch(&l);
    ok15(0u, 0u, 0u, 0u, 0u, "front: OK, 15 zero bytes");
    expect(n == 1 && g_closed, "front: the OK ends the connection");
    memset(note, 0, sizeof note);
    wr_u32(note, 3u);
    wr_u32(note + 4, 0x98u);
    wr_u64(note + 8, TID(7));
    wr_u32(note + 16, 1u);
    wr_u32(note + 20, 0xFFFFFFFFu);
    expect(memcmp(px.app.note_sent, note, sizeof note) == 0, "front: the note's 0x40 bytes");
    expect(px.app.note_stores == 1u && px.app.note_loads == 1u, "front: stored once, read back once");
    expect(px.app.launch_calls == 0u && px.app.arm_calls == 0u, "front: no NS launch, no arm");
    expect(px.stop_calls == 1u && px.app.restart_calls == 1u && px.reboot_calls == 0u, "front: the link stops, the NS restart, not REBOOT's");
    expect(px.order_stop < px.order_reboot, "front: stopped before the restart");
    expect(px.app.front_title == TID(7), "front: the restart carried the title");
    (void)jis("APP_LAUNCH", S_OK_PLAIN, 3, 0u, "front: begin, launch, done");
    reopen_ctl();
    expect(query(g_op, NULL) == JOP_DONE_OK, "front: OP_QUERY done ok");
}

static void t_front_note_failures(void)
{
    front_world(2u);
    px.app.note_bad = 1;
    front_note_failed(APP_IO_NOTE, "front: the note reads back different");
    expect(memcmp(px.app.note, ZERO_NOTE, sizeof ZERO_NOTE) == 0 && px.app.note_stores == 2u, "front: mismatch zeroes the note");

    front_world(2u);
    px.app.note_load_err = 1;
    front_note_failed(APP_IO_NOTE, "front: the note cannot be read back");
    expect(memcmp(px.app.note, ZERO_NOTE, sizeof ZERO_NOTE) == 0, "front: unread note zeroed");

    front_world(2u);
    px.app.note_bad = 1;
    px.app.note_store_err_after = 1;
    front_note_failed(APP_IO_NOTE_LEFT, "front: mismatch and the zero store fails");
}

static void t_front_post_failures(void)
{
    L l;
    front_world(2u);
    px.stop_fail = 1;
    l = fl(TID(7));
    (void)launch(&l);
    expect(px.app.restart_calls == 0u && memcmp(px.app.note, ZERO_NOTE, sizeof ZERO_NOTE) == 0, "front: link not stopped: no restart, no note");
    (void)jis("APP_LAUNCH", S_OK_PLAIN, 3, MCP_E_IO, "front: link not stopped: done IO");

    front_world(2u);
    px.app.restart_fail = 1;
    l = fl(TID(7));
    (void)launch(&l);
    expect(px.app.restart_calls == 1u && memcmp(px.app.note, ZERO_NOTE, sizeof ZERO_NOTE) == 0, "front: restart refused: the note is zeroed");

    /* someone opens an application after the note is stored, or the title cannot be read then */
    for (int unread = 0; unread < 2; unread++) {
        front_world(2u);
        l = fl(TID(7));
        mkid(g_op);
        expect(mac_feed(&g_m[CTL], g_s[CTL].conn, CMD_T_APP_LAUNCH, 0, g_pl, mk_launch(g_pl, g_op, &l)) == 0, "feed front, late app");
        (void)session_pump(&g_s[CTL]);
        work();
        expect(px.app.note_loads == 1u && px.app.restart_calls == 0u, "front, late app: note stored, not restarted yet");
        px.running_title = unread ? 0u : TID(3);
        px.running_title_fail = unread;
        (void)session_pump(&g_s[CTL]);
        work();
        expect(px.app.restart_calls == 0u && px.stop_calls == 0u, "front, late app: no restart, the link stays");
        expect(memcmp(px.app.note, ZERO_NOTE, sizeof ZERO_NOTE) == 0, "front, late app: the note is zeroed");
        (void)jis("APP_LAUNCH", S_OK_PLAIN, 3, MCP_E_RUNNING_TITLE, "front, late app: done RUNNING_TITLE");
        px.running_title_fail = 0;
    }

    /* the connection ends before the OK goes out */
    front_world(2u);
    l = fl(TID(7));
    mkid(g_op);
    expect(mac_feed(&g_m[CTL], g_s[CTL].conn, CMD_T_APP_LAUNCH, 0, g_pl, mk_launch(g_pl, g_op, &l)) == 0, "feed front");
    (void)session_pump(&g_s[CTL]);
    work();
    drop(CTL);
    work();
    expect(px.app.restart_calls == 0u && px.stop_calls == 0u, "front: undelivered OK: no restart");
    expect(px.app.note_stores == 2u && memcmp(px.app.note, ZERO_NOTE, sizeof ZERO_NOTE) == 0, "front: undelivered OK: the note is zeroed");
    expect(open_role(CTL, MCP_ROLE_CONTROL) == 0, "reopen control");
    expect(query(g_op, NULL) == JOP_CANCELLED, "front: undelivered OK: cancelled");
}

int main(void)
{
    t_front_refusals();
    t_front_frames();
    t_front_ok();
    t_front_note_failures();
    t_front_post_failures();
    t_status_title();
    t_caps();
    t_frames();
    t_policy();
    t_launch_ok();
    t_fail_paths();
    t_close();
    t_deadline();
    t_staged();
    printf("test_app: %lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}
