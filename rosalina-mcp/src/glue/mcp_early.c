/* SPDX-License-Identifier: GPL-3.0-or-later
 * AU3b: the frozen early file (AUTO-UPDATE-PLAN 4.2, 4.3, 4.6, 4.7). Mcp_Init (patch P3) runs here first; the trial check
 * runs on the work thread (or, if that thread or the event is refused, on the deadline thread) before the link starts, and a
 * frozen deadline thread keeps the reboot ask going for the whole boot. Frozen: it never changes after release 1, so it
 * calls no unfrozen code except the hand-offs in frozen.list, writes no log and shows nothing. Whole inside MCP_AUTO_UPDATE.
 * The words the threads share are read and written sequentially consistent. */
#ifdef MCP_AUTO_UPDATE
#ifdef MCP_OLD3DS_OK
#error "the auto-update set never holds MCP_OLD3DS_OK"
#endif
#include <3ds.h>
#include <string.h>
#include <MyThread.h>
#include <menu.h>
#include <utils.h>
#include <input_redirection.h>
#include <gdb/server.h>
#include <pmdbgext.h>
#include "trial.h"
#include "sha256.h"
#include "bootgate.h"
#include "mcp_frozen.h"

extern GDBServer gdbServer; /* menus/debugger.c: running while the debugger is on */

#define WORK_STACK 0x4000u
#define DL_STACK 0x2000u
#define WORK_PRIO 0x30
#define DL_PRIO 0x20
#define DL_PRIO_FALLBACK 0x2F
#define EARLY_CORE 1
#define POLL_NS 250000000ll
#define PAD_POLL_NS 50000000ll
#define REBOOT_WAIT_NS 100000000ll
#define PASS_NS 250000000ll
#define PAD_KEYS 0xFFFu
#define WAIT_MS 300000u
#define DEBUGGER_REFUSE_MS 600000u
#define OWED_ASKS 10u
#define OWED_STEP_MS 30000u
static const u32 BASE_VERSION = ((u32)MCP_FROZEN_LUMA_MAJOR << 24) | ((u32)MCP_FROZEN_LUMA_MINOR << 16);
static const u32 BASE_COMMIT = ((u32)MCP_FROZEN_LUMA_COMMIT0 << 24) | ((u32)MCP_FROZEN_LUMA_COMMIT1 << 16) | ((u32)MCP_FROZEN_LUMA_COMMIT2 << 8) | MCP_FROZEN_LUMA_COMMIT3;

enum { CK_STOPPED = 0, CK_REBOOTED, CK_DONE };

Handle g_mcp_work_event;
bool g_mcp_work_made;
volatile u32 g_mcp_state, g_mcp_code, g_mcp_inert, g_mcp_check_done, g_mcp_ask_now, g_mcp_runner;
LightLock g_mcp_plat_lock, g_mcp_mem_lock;
McpFrozenBoot g_mcp_boot;

static u8 CTR_ALIGN(8) s_work_stack[WORK_STACK];
static u8 CTR_ALIGN(8) s_dl_stack[DL_STACK];
static MyThread s_work_thread;
static MyThread s_dl_thread;
static uint8_t s_rec_buf[TRIAL_REC_MAX + 1u];

static u32 ld(const volatile u32 *p) { return __atomic_load_n(p, __ATOMIC_SEQ_CST); }
static void st(volatile u32 *p, u32 v) { __atomic_store_n(p, v, __ATOMIC_SEQ_CST); }
static int stopped(void) { return ld(&g_mcp_stop) != 0u || preTerminationRequested; }

/* PLAN 3.4 with the frozen base numbers. Any failure to read the answers counts as a mismatch. */
static u32 run_selfcheck(void)
{
    s64 ver = 0, commit = 0, family = 0;
    if (R_FAILED(svcGetSystemInfo(&ver, 0x10000, 0)) || R_FAILED(svcGetSystemInfo(&commit, 0x10000, 1)) ||
        R_FAILED(svcGetSystemInfo(&family, 0x10000, 0x201)))
        return (u32)AUTO_SELF_VERSION;
    return (u32)auto_selfcheck((u32)ver, (u32)commit, family, BASE_VERSION, BASE_COMMIT);
}

static bool services_ready(void)
{
    return isServiceUsable("ac:u") && isServiceUsable("hid:USER") && isServiceUsable("gsp::Gpu") &&
           isServiceUsable("gsp::Lcd") && isServiceUsable("cdc:CHK");
}

static bool home_up(void)
{
    Handle h = 0;
    if (R_FAILED(OpenProcessByName("menu", &h)))
        return false;
    (void)svcCloseHandle(h);
    return true;
}

/* 1 = a restart must not be taken now: the debugger is on (for the first 10 minutes), an app runs, or that is unknown.
 * Every restart goes through it: the ask below and TrialFs_Reboot (the rollback's own restart, m9). Nothing is changed here. */
int McpFrozen_ResetBlocked(void)
{
    static u64 s_dbg_first;
    static int s_dbg_seen;
    FS_ProgramInfo info;
    u32 pid = 0, flags = 0;
    if (gdbServer.super.running)
    {
        u64 now = McpFrozen_NowMs();
        if (!s_dbg_seen)
        {
            s_dbg_seen = 1;
            s_dbg_first = now;
        }
        if (now - s_dbg_first < (u64)DEBUGGER_REFUSE_MS)
            return 1;
    }
    memset(&info, 0, sizeof info);
    return PMDBG_GetCurrentAppInfo(&info, &pid, &flags) != MAKERESULT(RL_TEMPORARY, RS_NOTFOUND, RM_PM, 0x100); /* success: an app runs; any other failure: unknown */
}

/* The one place a timer or page reset is asked for. Every refusal returns without a reset; nothing is renamed, written or deleted here. */
static void ask(void)
{
    if (McpFrozen_ResetBlocked())
        return;
    (void)APT_HardwareResetAsync();
}

/* Until stopped, one pass every 250 ms, at most one ask() per pass. */
static void reboot_loop(void)
{
    u64 t0 = McpFrozen_NowMs();
    u32 slot = 0u;
    int owed = g_mcp_trial.reboot_owed && g_mcp_trial.boots < TRIAL_CEILING;
    while (!stopped())
    {
        u64 now = McpFrozen_NowMs();
        int want = 0;
        if (__atomic_exchange_n(&g_mcp_ask_now, 0u, __ATOMIC_SEQ_CST) != 0u)
            want = 1;
        if (trial_deadline_step(&g_mcp_trial, now) == TRIAL_ACT_REBOOT_ASK)
            want = 1;
        if (owed && slot < OWED_ASKS && now - t0 >= (u64)(slot + 1u) * OWED_STEP_MS)
        {
            slot++; /* the time is used up whether asked, refused or skipped */
            if (ld(&g_mcp_state) != MCP_FROZEN_LINK_READY)
                want = 1;
        }
        if (want)
            ask();
        svcSleepThread(PASS_NS);
    }
}

/* The wait of the old mcp_work: 0 = up, 1 = time-out, 2 = stopped. With no event the poll is a sleep: waiting on handle 0 would return at once. */
static int wait_for_system(void)
{
    u64 end = McpFrozen_NowMs() + (u64)WAIT_MS; /* by the clock: an early wake of the event must not shorten the wait (n1) */
    while (McpFrozen_NowMs() < end)
    {
        if (stopped())
            return 2;
        if (services_ready() && home_up())
            return 0;
        if (g_mcp_work_event != 0)
            (void)svcWaitSynchronization(g_mcp_work_event, POLL_NS);
        else
            svcSleepThread(POLL_NS);
    }
    return 1;
}

/* The wait, the 5 s delay (or one sample after a time-out), the record, the hash and the check. Both threads use it. */
static int run_check(void)
{
    uint8_t sha[32];
    size_t len = 0;
    int w = wait_for_system();
    int hash, ly;
    u32 samples;
    TrialAction act;
    if (w == 2)
        return CK_STOPPED;
    st(&g_mcp_boot.sys_ok, w == 0 ? 1u : 0u);
    if (w == 0)
    {
        AutoDelay d;
        autodelay_init(&d, (u32)McpFrozen_NowMs());
        for (;;)
        {
            if (stopped())
                return CK_STOPPED;
            if (autodelay_step(&d, (u32)McpFrozen_NowMs(), HID_PAD & PAD_KEYS) != 0)
                break;
            svcSleepThread(PAD_POLL_NS);
        }
        ly = d.ly_seen;
        samples = (u32)d.samples;
    }
    else
    {
        u32 keys = HID_PAD & PAD_KEYS;
        ly = (keys & (AUTO_KEY_L | AUTO_KEY_Y)) == (AUTO_KEY_L | AUTO_KEY_Y);
        samples = 1u;
    }
    st(&g_mcp_boot.ly, ly != 0 ? 1u : 0u);
    st(&g_mcp_boot.samples, samples);
    TrialFs_Lock();
    st(&g_mcp_boot.rec_seen, TrialFs_Read(TRIAL_PATH_REC, s_rec_buf, sizeof s_rec_buf, &len) != TRIAL_FS_NOENT ? 1u : 0u);
    TrialFs_Unlock();
    TrialFs_Lock();
    hash = TrialFs_Hash(TRIAL_PATH_CXI, sha);
    TrialFs_Unlock();
    if (hash != 0)
        memset(sha, 0, sizeof sha);
    act = trial_early_check(&g_mcp_trial, sha, hash == 0, ly != 0, (int)ld(&g_mcp_boot.sys_ok), McpFrozen_NowMs());
    st(&g_mcp_boot.act, (u32)act);
    if (act == TRIAL_ACT_REBOOTED)
    {
        while (!stopped())
            svcSleepThread(REBOOT_WAIT_NS);
        return CK_REBOOTED;
    }
    return CK_DONE;
}

/* A reboot may still be due: the in-place cases of the work thread and of the deadline thread. */
static int reboot_may_be_due(void)
{
    return trial_deadline_ms(&g_mcp_trial) != 0u || g_mcp_trial.state == TRIAL_ROLLBACK_OWED ||
           (g_mcp_trial.reboot_owed && g_mcp_trial.boots < TRIAL_CEILING && ld(&g_mcp_boot.sys_ok) == 0u);
}

void McpWork_ThreadMain(void)
{
    if (run_check() != CK_DONE)
        return;
    if (g_mcp_work_event == 0 || (ld(&g_mcp_boot.thread_ok) == 0u && reboot_may_be_due()))
    {
        st(&g_mcp_state, MCP_FROZEN_LINK_OFF); /* the link stays down for this boot */
        reboot_loop();
        return;
    }
    st(&g_mcp_check_done, 1u);
    if (stopped())
        return;
    Mcp_StartWork(); /* the last call */
}

static void McpFrozen_DeadlineMain(void)
{
    u32 r;
    for (;;)
    {
        if (stopped())
            return;
        r = ld(&g_mcp_runner);
        if (r != 0u)
            break;
        svcSleepThread(PASS_NS);
    }
    if (r == 2u)
    {
        if (run_check() == CK_DONE)
            reboot_loop();
        return;
    }
    for (;;)
    {
        if (stopped())
            return;
        if (ld(&g_mcp_check_done) != 0u)
            break;
        svcSleepThread(PASS_NS);
    }
    reboot_loop();
}

void Mcp_Init(void)
{
    u32 inert;
    st(&g_mcp_gap, 0u);
    st(&g_mcp_stop, 0u);
    st(&g_mcp_check_done, 0u);
    st(&g_mcp_ask_now, 0u);
    st(&g_mcp_runner, 0u);
    InputRedirection_McpLockInit();
    inert = run_selfcheck();
    if (inert != 0u)
    {
        st(&g_mcp_inert, inert);
        st(&g_mcp_state, MCP_FROZEN_LINK_INERT);
        st(&g_mcp_code, inert);
        Mcp_InertNotice();
        return; /* no thread, no event */
    }
    st(&g_mcp_state, MCP_FROZEN_LINK_STARTING);
    LightLock_Init(&g_mcp_plat_lock);
    LightLock_Init(&g_mcp_mem_lock);
    McpTrial_LockInit();
    trial_init(&g_mcp_trial);
    if (R_FAILED(svcCreateEvent(&g_mcp_work_event, RESET_ONESHOT)))
    {
        g_mcp_work_event = 0;
        st(&g_mcp_state, MCP_FROZEN_LINK_OFF); /* and go on: the check must still run */
    }
    {
        Result r = MyThread_Create(&s_dl_thread, McpFrozen_DeadlineMain, s_dl_stack, DL_STACK, DL_PRIO, EARLY_CORE);
        if (R_FAILED(r))
            r = MyThread_Create(&s_dl_thread, McpFrozen_DeadlineMain, s_dl_stack, DL_STACK, DL_PRIO_FALLBACK, EARLY_CORE);
        st(&g_mcp_boot.thread_ok, R_SUCCEEDED(r) ? 1u : 0u);
    }
    g_mcp_work_made = R_SUCCEEDED(MyThread_Create(&s_work_thread, McpWork_ThreadMain, s_work_stack, WORK_STACK, WORK_PRIO, EARLY_CORE));
    if (!g_mcp_work_made)
        st(&g_mcp_state, MCP_FROZEN_LINK_OFF);
    st(&g_mcp_runner, g_mcp_work_made ? 1u : 2u);
}
#endif /* MCP_AUTO_UPDATE */
