/* SPDX-License-Identifier: GPL-3.0-or-later
 * AU3b: the frozen early file (src/glue/mcp_early.c) compiled on the host against a model of libctru and Luma (glue_stub/).
 * The test includes the file under test, with its statics. The trial functions and the card calls the file makes are renamed
 * (t_*) so that one switch decides whether they are a recording stub or the real trial.c over the in-memory card (plat_trial.c):
 * the stub for G10-G17 and G19, G29, G30; the real code for G18 and G31. Time moves only when a stub sleeps or waits; a stop is
 * set at a chosen sleep, wait or time. All paths and hashes are made up. What it cannot show: real thread priorities and a real
 * reset from this thread (hardware rows H0 and H3). */
#include <setjmp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "3ds.h"
#include "gdb/server.h"
#include "pmdbgext.h"
#include "../src/core/trial.h"
#include "../src/core/sha256.h"
#include "../src/core/bootgate.h"
#include "plat_trial.h"
#include "plat_mem.h"

/* the renamed calls (declared here: trial.h is already included, so the file under test will not declare them) */
void t_init(Trial *t);
TrialAction t_early_check(Trial *t, const uint8_t self_sha[32], int self_hash_ok, int ly_seen, int sys_ok, uint64_t now_ms);
TrialAction t_deadline_step(Trial *t, uint64_t now_ms);
uint64_t t_deadline_ms(const Trial *t);
int t_Hash(const char *path, uint8_t out[32]);
int t_Read(const char *path, uint8_t *buf, size_t cap, size_t *len);
void t_Lock(void);
void t_Unlock(void);
#define trial_init t_init
#define trial_early_check t_early_check
#define trial_deadline_step t_deadline_step
#define trial_deadline_ms t_deadline_ms
#define TrialFs_Hash t_Hash
#define TrialFs_Read t_Read
#define TrialFs_Lock t_Lock
#define TrialFs_Unlock t_Unlock

bool preTerminationRequested;
GDBServer gdbServer;
Trial g_mcp_trial;
volatile u32 g_mcp_stop, g_mcp_gap;
#include "../src/glue/mcp_early.c" /* the file under test, with its statics */

#undef trial_init
#undef trial_early_check
#undef trial_deadline_step
#undef trial_deadline_ms
#undef TrialFs_Hash
#undef TrialFs_Read
#undef TrialFs_Lock
#undef TrialFs_Unlock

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

#define MS_NOTFOUND MAKERESULT(RL_TEMPORARY, RS_NOTFOUND, RM_PM, 0x100)
#define PM_OTHER ((Result)0xD8A05804)
#define KEY_LY (AUTO_KEY_L | AUTO_KEY_Y)

/* ---- the model ---- */
static int g_real;                     /* 1: real trial.c over plat_trial's card */
static char g_log[300];
static u64 g_now;                      /* ms */
static unsigned g_sleeps, g_waits, g_sleeps100, g_runaway_at;
static unsigned g_stop_at_sleep, g_stop_at_wait, g_stop_at_100, g_pre_at_sleep;
static u64 g_stop_at_ms;
static u32 g_up_at, g_polls;           /* services are up from this poll on (0 = never) */
static u64 g_pad_from, g_pad_to;       /* the keys L and Y are held in this time window */
static u32 g_pad_keys;
static int g_event_fail;
static unsigned g_early_wakes;         /* the first this many waits end early: 1 ms, signalled (n1) */
static unsigned g_thr_fail_mask, g_thr_calls;
static struct {
    void (*fn)(void);
    int prio, aff;
    u32 stack;
} g_thr[4];
static int g_notices, g_starts, g_start_done;
static int g_lightlocks, g_inits, g_events;
static s64 g_sysinfo[3];
static int g_sysinfo_fail;
static Result g_pm;
static unsigned g_pm_calls, g_resets;
static u64 g_reset_at[16], g_loop_t0;
static int g_lock_depth, g_bad_lock, g_checks_called, g_hash_calls, g_read_calls;
static int g_hash_fail, g_read_ret;
static int g_early_ly, g_early_ok, g_early_sys;
static uint8_t g_early_sha[32];
static TrialAction g_early_act;
static unsigned g_step_calls;
static TrialAction g_step_first;       /* the stub deadline step answers this on the first call, NONE after */
static uint64_t g_stub_deadline;
static jmp_buf g_jb;
static int g_runaway;

static void lg(const char *s)
{
    if (strlen(g_log) + strlen(s) < sizeof g_log) strcat(g_log, s);
}

u32 test_pad(void)
{
    return (g_now >= g_pad_from && g_now < g_pad_to) ? g_pad_keys : 0u;
}
static void tick_stop(void)
{
    if (g_stop_at_ms != 0u && g_now >= g_stop_at_ms) g_mcp_stop = 1;
    if (++g_runaway_at > 400000u) {
        g_runaway = 1;
        longjmp(g_jb, 1);
    }
}
void svcSleepThread(s64 ns)
{
    g_sleeps++;
    g_now += (u64)(ns / 1000000);
    if (ns == 100000000LL) {
        g_sleeps100++;
        if (g_stop_at_100 != 0u && g_sleeps100 == g_stop_at_100) g_mcp_stop = 1;
    }
    if (g_stop_at_sleep != 0u && g_sleeps == g_stop_at_sleep) g_mcp_stop = 1;
    if (g_pre_at_sleep != 0u && g_sleeps == g_pre_at_sleep) preTerminationRequested = true;
    tick_stop();
}
Result svcWaitSynchronization(Handle h, s64 ns)
{
    expect(h != 0, "never wait on handle 0");
    g_waits++;
    if (g_early_wakes != 0u) {
        g_early_wakes--;
        g_now += 1u;
        tick_stop();
        return 0;
    }
    g_now += (u64)(ns / 1000000);
    if (g_stop_at_wait != 0u && g_waits == g_stop_at_wait) g_mcp_stop = 1;
    tick_stop();
    return (Result)0x09401BFE; /* time-out */
}
Result svcCloseHandle(Handle h)
{
    (void)h;
    return 0;
}
Result svcCreateEvent(Handle *event, ResetType t)
{
    (void)t;
    g_events++;
    lg("E");
    if (g_event_fail) return -1;
    *event = 0x77;
    return 0;
}
Result svcGetSystemInfo(s64 *out, u32 type, s32 param)
{
    expect(type == 0x10000u, "system info type");
    if (g_sysinfo_fail) return -1;
    *out = g_sysinfo[param == 0 ? 0 : (param == 1 ? 1 : 2)];
    return 0;
}
bool isServiceUsable(const char *name)
{
    if (strcmp(name, "ac:u") == 0) g_polls++;
    return g_up_at != 0u && g_polls >= g_up_at;
}
Result OpenProcessByName(const char *name, Handle *h)
{
    (void)name;
    *h = 1;
    lg("u");
    return 0;
}
void InputRedirection_McpLockInit(void)
{
    lg("I");
}
void LightLock_Init(LightLock *l)
{
    *l = 0;
    g_lightlocks++;
    lg("L");
}
void LightLock_Lock(LightLock *l) { (void)l; }
void LightLock_Unlock(LightLock *l) { (void)l; }
void McpTrial_LockInit(void)
{
    lg("t");
}
u64 McpFrozen_NowMs(void) { return g_now; }
void Mcp_InertNotice(void)
{
    g_notices++;
    lg("N");
}
void Mcp_StartWork(void)
{
    g_starts++;
    g_start_done = (int)g_mcp_check_done;
    lg("S"); /* the real hand-off starts the link; here it does nothing, so the link never gets READY */
}
Result MyThread_Create(MyThread *t, void (*ep)(void), void *stack, u32 size, int prio, int aff)
{
    unsigned n = g_thr_calls++;
    (void)t;
    (void)stack;
    if (n < 4u) {
        g_thr[n].fn = ep;
        g_thr[n].prio = prio;
        g_thr[n].aff = aff;
        g_thr[n].stack = size;
    }
    lg(ep == McpWork_ThreadMain ? "W" : "D");
    return (g_thr_fail_mask >> n) & 1u ? -1 : 0;
}
Result PMDBG_GetCurrentAppInfo(FS_ProgramInfo *info, u32 *pid, u32 *flags)
{
    g_pm_calls++;
    *pid = 0;
    *flags = 0;
    info->programId = 0x0004000000F00042ull; /* made up */
    return g_pm;
}
Result APT_HardwareResetAsync(void)
{
    if (g_resets < 16u) g_reset_at[g_resets] = g_now;
    g_resets++;
    return 0;
}
FS_Path fsMakePath(FS_PathType t, const void *p)
{
    FS_Path x;
    x.type = t;
    x.size = 0;
    x.data = p;
    return x;
}

/* the renamed calls: recording stubs, or the real ones */
void t_Lock(void)
{
    g_lock_depth++;
    lg("<");
    if (g_real) TrialFs_Lock();
}
void t_Unlock(void)
{
    g_lock_depth--;
    lg(">");
    if (g_real) TrialFs_Unlock();
}
int t_Read(const char *path, uint8_t *buf, size_t cap, size_t *len)
{
    g_read_calls++;
    lg("r");
    if (g_lock_depth != 1) g_bad_lock++;
    if (g_real) return TrialFs_Read(path, buf, cap, len);
    (void)path;
    (void)buf;
    (void)cap;
    (void)len;
    return g_read_ret;
}
int t_Hash(const char *path, uint8_t out[32])
{
    g_hash_calls++;
    lg("h");
    if (g_lock_depth != 1) g_bad_lock++;
    if (g_real) return TrialFs_Hash(path, out);
    memset(out, 0xAA, 32u); /* a failed hash leaves garbage; a good one a value */
    return g_hash_fail ? TRIAL_FS_ERR : TRIAL_FS_OK;
}
void t_init(Trial *t)
{
    g_inits++;
    lg("i");
    if (g_real) trial_init(t);
}
TrialAction t_early_check(Trial *t, const uint8_t sha[32], int ok, int ly, int sys, uint64_t now)
{
    g_checks_called++;
    lg("c");
    if (g_lock_depth != 0) g_bad_lock++;
    memcpy(g_early_sha, sha, 32u);
    g_early_ok = ok;
    g_early_ly = ly;
    g_early_sys = sys;
    if (g_real) return trial_early_check(t, sha, ok, ly, sys, now);
    return g_early_act;
}
TrialAction t_deadline_step(Trial *t, uint64_t now)
{
    TrialAction a = TRIAL_ACT_NONE;
    g_step_calls++;
    if (g_real) return trial_deadline_step(t, now);
    if (g_step_calls == 1u) a = g_step_first;
    return a;
}
uint64_t t_deadline_ms(const Trial *t)
{
    if (g_real) return trial_deadline_ms(t);
    return g_stub_deadline;
}

/* ---- setup ---- */
static void world(void)
{
    g_real = 0;
    g_log[0] = 0;
    g_now = 1000u;
    g_sleeps = g_waits = g_sleeps100 = g_runaway_at = 0;
    g_stop_at_sleep = g_stop_at_wait = g_stop_at_100 = g_pre_at_sleep = 0;
    g_stop_at_ms = 0;
    g_up_at = 3;
    g_polls = 0;
    g_pad_from = g_pad_to = 0;
    g_pad_keys = KEY_LY;
    g_event_fail = 0;
    g_early_wakes = 0;
    g_thr_fail_mask = 0;
    g_thr_calls = 0;
    memset(g_thr, 0, sizeof g_thr);
    g_notices = g_starts = g_start_done = 0;
    g_lightlocks = g_inits = g_events = 0;
    g_sysinfo[0] = (s64)BASE_VERSION;
    g_sysinfo[1] = (s64)BASE_COMMIT;
    g_sysinfo[2] = 1;
    g_sysinfo_fail = 0;
    g_pm = MS_NOTFOUND;
    g_pm_calls = g_resets = 0;
    memset(g_reset_at, 0, sizeof g_reset_at);
    g_lock_depth = g_bad_lock = g_checks_called = g_hash_calls = g_read_calls = 0;
    g_hash_fail = 0;
    g_read_ret = TRIAL_FS_NOENT;
    g_early_ly = g_early_ok = g_early_sys = -1;
    memset(g_early_sha, 0x55, 32u);
    g_early_act = TRIAL_ACT_NONE;
    g_step_calls = 0;
    g_step_first = TRIAL_ACT_NONE;
    g_stub_deadline = 0;
    g_runaway = 0;
    preTerminationRequested = false;
    gdbServer.super.running = false;
    memset(&g_mcp_trial, 0, sizeof g_mcp_trial);
    memset(&g_mcp_boot, 0, sizeof g_mcp_boot);
    g_mcp_work_event = 0;
    g_mcp_work_made = false;
    g_mcp_stop = g_mcp_gap = 7u; /* Mcp_Init stores zero first */
    g_mcp_check_done = g_mcp_ask_now = g_mcp_runner = 7u;
    g_mcp_state = g_mcp_code = g_mcp_inert = 0;
    plat_mem_reset();
    plat_trial_reset();
}

/* runs fn; a runaway loop (a stop that never came) is a failure, not a hang */
static void guarded(void (*fn)(void), const char *what)
{
    if (setjmp(g_jb) == 0) fn();
    expect(!g_runaway, what);
}

static void do_init(void) { Mcp_Init(); }
static void do_work(void) { McpWork_ThreadMain(); }
static void do_deadline(void) { McpFrozen_DeadlineMain(); }
static void do_ask(void) { ask(); }
static void do_loop(void) { reboot_loop(); }

/* ---- G10 order on a good boot ---- */
static void test_g10(void)
{
    world();
    g_pad_from = 2500; /* L and Y together, in the middle of the 5 s delay */
    g_pad_to = 3000;
    guarded(do_init, "g10 init");
    expect(strcmp(g_log, "ILLtiEDW") == 0, "G10 init order: input lock, two locks, trial lock, trial_init, event, two threads");
    expect(g_mcp_stop == 0u && g_mcp_gap == 0u && g_mcp_check_done == 0u && g_mcp_ask_now == 0u, "G10 the shared words start at 0");
    expect(g_mcp_state == MCP_FROZEN_LINK_STARTING && g_mcp_work_event != 0 && g_mcp_work_made, "G10 STARTING, an event, a work thread");
    expect(g_thr[0].fn != McpWork_ThreadMain && g_thr[0].prio == 0x20 && g_thr[0].aff == 1 && g_thr[0].stack == 0x2000u,
           "G10 the deadline thread: stack 0x2000, core 1, priority 0x20");
    expect(g_thr[1].fn == McpWork_ThreadMain && g_thr[1].prio == 0x30 && g_thr[1].aff == 1 && g_thr[1].stack == 0x4000u,
           "G10 the work thread: stack 0x4000, core 1, priority 0x30");
    expect(g_mcp_runner == 1u && g_mcp_boot.thread_ok == 1u, "G10 runner 1, thread_ok 1");
    g_log[0] = 0;
    guarded(do_work, "g10 work");
    expect(strcmp(g_log, "u<r><h>cS") == 0, "G10 order: services up, read, hash, check (no lock), done, hand-off last");
    expect(g_polls == 3u && g_waits == 2u, "G10 up at the third poll: two waits on the event");
    expect(g_now - 1000u >= 2u * 250u + 5000u, "G10 the 5 s delay ran");
    expect(g_early_sys == 1 && g_early_ly == 1 && g_early_ok == 1, "G10 sys_ok 1, L+Y seen in the delay, hash ok");
    expect(g_mcp_boot.sys_ok == 1u && g_mcp_boot.ly == 1u && g_mcp_boot.samples >= 100u && g_mcp_boot.rec_seen == 0u, "G10 boot words");
    expect(g_start_done == 1 && g_starts == 1 && g_bad_lock == 0, "G10 done is set before the hand-off; locks held exactly around read and hash");
    expect(g_mcp_boot.act == (u32)TRIAL_ACT_NONE, "G10 the action is kept");
}

/* ---- G11 stop never acts ---- */
static void test_g11(void)
{
    world();
    guarded(do_init, "g11 init");
    g_log[0] = 0;
    g_up_at = 0; /* never up */
    g_stop_at_wait = 2;
    guarded(do_work, "g11 wait");
    expect(g_hash_calls == 0 && g_checks_called == 0 && g_starts == 0 && g_read_calls == 0 && g_mcp_check_done == 0u && g_waits == 2u,
           "G11 a stop in the wait: no read, no hash, no check, no hand-off");
    world();
    guarded(do_init, "g11b init");
    g_sleeps = 0;
    g_stop_at_sleep = 10;
    guarded(do_work, "g11b delay");
    expect(g_hash_calls == 0 && g_checks_called == 0 && g_starts == 0 && g_mcp_check_done == 0u && g_now - 1000u < 5000u,
           "G11 a stop in the delay: nothing acts");
    world();
    guarded(do_init, "g11c init");
    g_sleeps = 0;
    g_pre_at_sleep = 10; /* the power-off flag of Luma instead of ours */
    guarded(do_work, "g11c delay");
    expect(g_checks_called == 0 && g_starts == 0, "G11 the pre-termination flag stops it too");
}

/* ---- G12 a time-out still checks ---- */
static void test_g12(void)
{
    world();
    g_up_at = 0;
    g_pad_from = 0;
    g_pad_to = ~0ull; /* L and Y held for ever: the one sample sees them */
    guarded(do_init, "g12 init");
    guarded(do_work, "g12 work");
    expect(g_polls == 1200u && g_now - 1000u >= 300000u, "G12 1200 polls of 250 ms");
    expect(g_checks_called == 1 && g_early_sys == 0 && g_early_ly == 1 && g_mcp_boot.samples == 1u, "G12 one check with sys_ok 0 and the one pad sample");
    expect(g_starts == 1 && g_start_done == 1, "G12 the hand-off follows");
}

/* ---- G12b n1: the wait is by the clock, an early wake of the event does not shorten it ---- */
static void test_g12b(void)
{
    world();
    g_up_at = 0;
    g_early_wakes = 100u;
    g_pad_from = 0;
    g_pad_to = ~0ull;
    guarded(do_init, "g12b init");
    guarded(do_work, "g12b work");
    expect(g_now - 1000u >= 300000u && g_polls > 1200u, "G12b 100 early wakes: the wait still lasts 300 s by the clock (more polls)");
    expect(g_checks_called == 1 && g_early_sys == 0, "G12b then the one check with sys_ok 0");
}

/* ---- G13 a taken reboot ---- */
static void test_g13(void)
{
    world();
    guarded(do_init, "g13 init");
    g_early_act = TRIAL_ACT_REBOOTED;
    g_stop_at_100 = 5;
    guarded(do_work, "g13 work");
    expect(g_sleeps100 == 5u && g_checks_called == 1, "G13 sleeps 100 ms at a time until the stop at the fifth");
    expect(g_starts == 0 && g_mcp_check_done == 0u, "G13 no hand-off, done stays 0");
}

/* ---- G14 unreadable module ---- */
static void test_g14(void)
{
    static const uint8_t zero[32];
    world();
    g_hash_fail = 1;
    g_read_ret = TRIAL_FS_ERR; /* a record that cannot be read whole counts as seen */
    guarded(do_init, "g14 init");
    guarded(do_work, "g14 work");
    expect(g_mcp_boot.rec_seen == 1u, "G14 a read error is not 'no record'");
    expect(g_checks_called == 1 && g_early_ok == 0 && memcmp(g_early_sha, zero, 32u) == 0, "G14 self_hash_ok 0 and a zeroed hash, the call still made");
    expect(g_starts == 1, "G14 and the boot goes on");
}

/* ---- G15 inert ---- */
static void test_g15(void)
{
    int v;
    for (v = 0; v < 3; v++) {
        world();
        if (v == 0) g_sysinfo[0] += 0x10000; /* another Luma version */
        if (v == 1) g_sysinfo[2] = 0;        /* an Old 3DS */
        if (v == 2) g_sysinfo_fail = 1;      /* the answer cannot be read */
        guarded(do_init, "g15 init");
        expect(strcmp(g_log, "IN") == 0, "G15 only the input lock and the title hand-off");
        expect(g_notices == 1 && g_events == 0 && g_thr_calls == 0u && g_inits == 0 && g_lightlocks == 0, "G15 one notice, no event, no thread, no trial");
        expect(g_mcp_state == MCP_FROZEN_LINK_INERT && g_mcp_inert == (v == 1 ? (u32)AUTO_SELF_OLD3DS : (u32)AUTO_SELF_VERSION) && g_mcp_code == g_mcp_inert,
               "G15 state INERT, the word and the code");
        expect(g_mcp_stop == 0u && g_mcp_runner == 0u && g_mcp_check_done == 0u, "G15 the shared words were stored first");
    }
}

/* ---- G16 refusals ---- */
static void test_g16(void)
{
    world();
    g_pm = 0; /* an app runs */
    guarded(do_ask, "g16 app");
    expect(g_resets == 0u, "G16 an app runs: no reset");
    g_pm = PM_OTHER; /* PM fails another way */
    guarded(do_ask, "g16 pm");
    expect(g_resets == 0u && g_pm_calls == 2u, "G16 PM fails another way: no reset");
    g_pm = MS_NOTFOUND;
    gdbServer.super.running = true;
    g_now = 5000;
    guarded(do_ask, "g16 dbg0");
    expect(g_resets == 0u, "G16 the debugger is on: refused at the first ask");
    g_now = 5000u + 599999u;
    guarded(do_ask, "g16 dbg1");
    expect(g_resets == 0u, "G16 refused just before 10 minutes");
    g_now = 5000u + 600000u;
    guarded(do_ask, "g16 dbg2");
    expect(g_resets == 1u, "G16 at 10 minutes the debugger is ignored");
    gdbServer.super.running = false;
    guarded(do_ask, "g16 none");
    expect(g_resets == 2u, "G16 nothing in the way: a reset");
}

/* ---- G17 no deadline thread ---- */
static void test_g17(void)
{
    world();
    g_thr_fail_mask = 3u; /* both creations of the deadline thread refused */
    g_stub_deadline = 99999u; /* a timer is armed */
    g_step_first = TRIAL_ACT_REBOOT_ASK;
    guarded(do_init, "g17 init");
    expect(g_thr[0].prio == 0x20 && g_thr[1].prio == 0x2F && g_thr[2].fn == McpWork_ThreadMain && g_mcp_boot.thread_ok == 0u,
           "G17 priority 0x20, once more at 0x2F, then the work thread");
    g_stop_at_ms = 1000u + 5000u + 2u * 250u + 3000u; /* a few passes after the check */
    guarded(do_work, "g17b work");
    expect(g_checks_called == 1 && g_starts == 0 && g_mcp_check_done == 0u && g_mcp_state == MCP_FROZEN_LINK_OFF, "G17 the work thread runs the loop in place: state OFF, no hand-off");
    expect(g_resets == 1u, "G17 one reset");
    world();
    g_thr_fail_mask = 3u;
    guarded(do_init, "g17c init");
    guarded(do_work, "g17c work");
    expect(g_starts == 1 && g_mcp_check_done == 1u && g_resets == 0u, "G17 nothing armed: the normal hand-off, no loop");
}

/* ---- G19 go back ---- */
static void test_g19(void)
{
    world();
    guarded(do_init, "g19 init");
    g_mcp_ask_now = 1;
    g_stop_at_sleep = 1;
    g_sleeps = 0;
    guarded(do_loop, "g19 loop");
    expect(g_resets == 1u && g_mcp_ask_now == 0u && g_step_calls == 1u, "G19 ask-now with nothing due: one reset in the first pass, the word taken");
}

/* ---- G29 event refused ---- */
static void test_g29(void)
{
    world();
    g_event_fail = 1;
    g_stub_deadline = 99999u;
    g_step_first = TRIAL_ACT_REBOOT_ASK;
    guarded(do_init, "g29 init");
    expect(g_mcp_work_event == 0 && g_mcp_state == MCP_FROZEN_LINK_OFF && g_thr_calls == 2u && g_mcp_runner == 1u, "G29 no event: state OFF, both threads still made");
    g_stop_at_ms = 1000u + 5000u + 2u * 250u + 3000u;
    guarded(do_work, "g29 work");
    expect(g_waits == 0u && g_sleeps >= 2u, "G29 the poll sleeps (a wait on handle 0 would return at once)");
    expect(g_checks_called == 1 && g_starts == 0 && g_mcp_check_done == 0u && g_resets == 1u, "G29 the check once, no hand-off, one reset");
}

/* ---- G30 work thread refused ---- */
static void test_g30(void)
{
    world();
    g_thr_fail_mask = 2u; /* the second call: the work thread */
    g_stub_deadline = 99999u;
    g_step_first = TRIAL_ACT_REBOOT_ASK;
    guarded(do_init, "g30 init");
    expect(g_mcp_runner == 2u && g_mcp_state == MCP_FROZEN_LINK_OFF && !g_mcp_work_made && g_mcp_boot.thread_ok == 1u, "G30 runner 2, state OFF");
    g_stop_at_ms = 1000u + 5000u + 2u * 250u + 3000u;
    guarded(do_deadline, "g30 deadline");
    expect(g_checks_called == 1 && g_starts == 0 && g_mcp_check_done == 0u && g_resets == 1u, "G30 the deadline thread checks and asks; no hand-off, done stays 0");
}

/* ---- the real trial.c: G18 and G31 ---- */
static const char k_new[] = "MODULE NEW build 11";
static const char k_old[] = "MODULE OLD build 10";
static uint8_t g_sha_new[32], g_sha_old[32];

static void sha_of(const char *s, uint8_t out[32])
{
    Sha256Ctx c;
    sha256_init(&c);
    (void)sha256_update(&c, (const uint8_t *)s, strlen(s));
    (void)sha256_final(&c, out);
}
static void card(uint8_t state, uint8_t boots)
{
    TrialRecord r;
    uint8_t buf[TRIAL_REC_MAX];
    size_t n;
    memset(&r, 0, sizeof r);
    r.state = state;
    memcpy(r.new_sha, g_sha_new, 32u);
    memcpy(r.bak_sha, g_sha_old, 32u);
    r.new_build = 11;
    r.bak_build = 10;
    r.boots = boots;
    n = trial_rec_format(&r, buf, sizeof buf);
    plat_mem_put(TRIAL_PATH_CXI, k_new, strlen(k_new));
    plat_mem_put(TRIAL_PATH_BAK, k_old, strlen(k_old));
    plat_mem_put(TRIAL_PATH_REC, buf, n);
}
static int rec_back(TrialRecord *r)
{
    uint8_t buf[256];
    size_t n = 0;
    return plat_mem_get(TRIAL_PATH_REC, buf, sizeof buf, &n) && trial_rec_parse(buf, n, r) == 0;
}

/* G18: a hung new module (the link start does nothing) is rolled back at 300 s; an app in the way moves the ask on by 30 s */
static void test_g18(void)
{
    TrialRecord r;
    int ok;
    world();
    g_real = 1;
    sha_of(k_new, g_sha_new);
    sha_of(k_old, g_sha_old);
    card(TRIAL_APPLIED, 0);
    guarded(do_init, "g18 init");
    guarded(do_work, "g18 work");
    expect(g_starts == 1 && g_mcp_trial.state == TRIAL_PENDING && trial_deadline_ms(&g_mcp_trial) != 0u && g_resets == 0u, "G18 the new module boots PENDING with a timer; the hand-off does nothing");
    g_stop_at_ms = g_now + 330000u;
    guarded(do_deadline, "g18 deadline");
    ok = rec_back(&r);
    expect(ok && r.state == TRIAL_ROLLBACK_OWED && r.verdict == TRIAL_VERDICT_TIMER, "G18 at the deadline the record holds ROLLBACK_OWED with the verdict timer");
    expect(g_resets == 1u, "G18 one reset");
    /* the same, refused by an app: the ask repeats 30 s later and nothing resets */
    world();
    g_real = 1;
    g_pm = 0;
    card(TRIAL_APPLIED, 0);
    guarded(do_init, "g18b init");
    guarded(do_work, "g18b work");
    g_stop_at_ms = g_now + 400000u; /* the timer runs out 300 s after the check: asks at 300, 330, 360, 390 s */
    guarded(do_deadline, "g18b deadline");
    expect(g_resets == 0u && g_pm_calls >= 3u && g_pm_calls <= 5u, "G18 an app runs: no reset, the ask comes again every 30 s (4 up to 400 s)");
}

/* G31: a finished rollback whose restart was not taken is asked for ten times in the first 5 minutes, and never with the link READY */
static int g_refuse_rec; /* rollback_run: the card refuses the record file */
static void rollback_run(uint8_t boots, int ready, unsigned *resets, int *owed, unsigned *state)
{
    world();
    g_real = 1;
    g_up_at = 0; /* services never up: sys_ok 0, so the rollback does not restart by itself */
    card(TRIAL_PENDING, boots);
    plat_trial_refuse_writes(g_refuse_rec);
    guarded(do_init, "g31 init");
    guarded(do_work, "g31 work");
    if (ready) g_mcp_state = MCP_FROZEN_LINK_READY;
    g_loop_t0 = g_now;
    g_stop_at_ms = g_now + 340000u;
    guarded(do_deadline, "g31 deadline");
    *resets = g_resets;
    *owed = g_mcp_trial.reboot_owed;
    *state = g_mcp_trial.state;
}
static void test_g31(void)
{
    unsigned resets, state;
    int owed;
    rollback_run(1, 0, &resets, &owed, &state);
    expect(state == TRIAL_ROLLED_BACK && owed == 1, "G31 PENDING boots 1, no system: ROLLED_BACK with a restart owed");
    expect(resets == 10u, "G31 ten asks in all");
    expect(g_reset_at[0] - g_loop_t0 >= 30000u && g_reset_at[0] - g_loop_t0 <= 30500u, "G31 the first at 30 s");
    expect(g_reset_at[1] - g_reset_at[0] >= 29000u && g_reset_at[1] - g_reset_at[0] <= 31000u, "G31 the second 30 s after the first");
    expect(g_reset_at[9] - g_reset_at[0] >= 269000u && g_reset_at[9] - g_reset_at[0] <= 271000u, "G31 the tenth at 300 s");
    rollback_run(2, 0, &resets, &owed, &state);
    expect(state == TRIAL_ROLLED_BACK && owed == 1 && g_mcp_trial.boots >= TRIAL_CEILING && resets == 0u, "G31 boots 2: at the ceiling, no ask");
    rollback_run(1, 1, &resets, &owed, &state);
    expect(state == TRIAL_ROLLED_BACK && owed == 1 && resets == 0u, "G31 the link READY: every time is used up and skipped, no ask");
    /* F2: the card refuses the record, so the rollback is uncounted: boots stays below the ceiling and the loop does ask */
    g_refuse_rec = 1;
    rollback_run(1, 0, &resets, &owed, &state);
    expect(state == TRIAL_ROLLED_BACK && owed == 1 && g_mcp_trial.boots == 1 && resets == 10u, "G31 uncounted rollback: ROLLED_BACK, the asks run");
    expect(g_reset_at[0] - g_loop_t0 >= 30000u && g_reset_at[0] - g_loop_t0 <= 30500u, "G31 uncounted rollback: the first ask at 30 s");
    rollback_run(1, 1, &resets, &owed, &state);
    expect(state == TRIAL_ROLLED_BACK && owed == 1 && resets == 0u, "G31 uncounted rollback, the link READY: no ask");
    g_refuse_rec = 0;
}

int main(void)
{
    sha_of(k_new, g_sha_new);
    sha_of(k_old, g_sha_old);
    test_g10();
    test_g11();
    test_g12();
    test_g12b();
    test_g13();
    test_g14();
    test_g15();
    test_g16();
    test_g17();
    test_g19();
    test_g29();
    test_g30();
    test_g18();
    test_g31();
    if (g_failed) {
        printf("test_early_glue: %d FAILED of %lu\n", g_failed, g_checks);
        return 1;
    }
    printf("test_early_glue: %lu checks passed\n", g_checks);
    return 0;
}
