/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* M5-1, PLAN 4.3: ARM and DISARM. The link starts the two services the menu starts (InputRedirection, the GDB server) for
 * one peer, and stops only what it started. Its calls follow the menu's own, in order (upstream menus/miscellaneous.c and
 * menus/debugger.c); the one addition is the peer filter, set after server_init's memset and before the threads start.
 * Ownership is never kept in a flag of ours: a service is "by the link" while its filter word is non-zero (patches P6, P7
 * clear it when the service ends; a start by hand never sets it), and "on" is the service's own word.
 *
 * Thread rules: plat_arm and plat_disarm run on mcp_work and may wait (10 s, 5 s). plat_arm_state never waits (mcp_net calls
 * it). McpArm_DisarmAll runs on mcp_work (the page's toggle-off) or on Rosalina's main thread (PreTerm), before the sockets
 * close. The build without MCP_ARM keeps only the stubs below, so P6 and P7 still compile and always see filter 0.
 * A failed or timed-out stop never writes the filter (M5-1A-FIX B1, S1): only the service's own thread clears it when it
 * ends (P6), and server_init's memset clears the debugger's at its next start. */
#include <3ds.h>
#include <arpa/inet.h>
#include <string.h>
#include "menu.h"
#include "MyThread.h"
#include "minisoc.h"
#include "input_redirection.h"
#include "gdb/server.h"
#include "menus/miscellaneous.h"
#include "menus/debugger.h"
#include "mcp_glue.h"
#include "plat.h"

/* P6's patch lock is initialized here in every build, first thing in Mcp_Init (before the inert check): Disable takes it */
void McpArm_Init(void)
{
    InputRedirection_McpLockInit();
}

#ifdef MCP_ARM
extern GDBServer gdbServer; /* menus/debugger.c */
MyThread *debuggerCreateSocketThread(void); /* upstream menus/debugger.c: not in a header */
MyThread *debuggerCreateDebugThread(void);
#include "arm_filter.h"

#define IR_START_WAIT_NS (10LL * 1000 * 1000 * 1000)  /* the menu's wait for the input thread */
#define DBG_START_WAIT_NS (5LL * 1000 * 1000 * 1000)  /* the menu's wait for the GDB server */
#define STOP_WAIT_NS (2LL * 1000 * 1000 * 1000)       /* the menu's join timeout for the debugger */
#define IR_STOP_WAIT_NS (5LL * 1000 * 1000 * 1000)    /* the menu's join timeout for input */
#define FINAL_WAIT_NS (200LL * 1000 * 1000)            /* PreTerm: upstream's own PreTerm waits 100 ms; the threads end on their own */
#define TICK_MS 2000u                                  /* McpArm_Tick looks at the address this often */
#define STOP_SPIN_MAX 30                               /* the page's toggle-off waits up to 3 s for an op in flight */

static u32 g_ir_filter;           /* host order; 0 = started by hand or off. Set before the thread starts; the thread clears it (P6). __atomic only */
static u32 g_ir_ip;               /* network order: the address the input socket was bound to (mcp_work only) */
static u32 g_next_tick_ms;        /* mcp_work only */
static ArmTick g_tick;            /* mcp_work only */
static u32 g_busy;                /* one ARM or DISARM at a time; the stop path sets it for good */
static u32 g_final;               /* PreTerm has begun: plat_arm refuses (set whether or not g_busy could be taken) */
static Handle g_ir_event;         /* the start event of our own successful input start (N-3): closed with the thread's handle when a reap proves no Disable joined; mcp_work only */
static Handle g_ir_thread;        /* our own copy of the input thread's handle (S1): upstream's Join closes its handle on a timeout; mcp_work only */
static MyThread *g_ir_mt;         /* upstream's MyThread of the input thread, kept to close its handle once it has ended (N-A); mcp_work only */
static Handle g_dbg_copy[2];      /* our copies of the two debugger threads' handles (S-A): socket, debug; mcp_work only */
static MyThread *g_dbg_mt[2];     /* upstream's MyThreads of the two debugger threads, kept as above (N3); mcp_work only */

static u32 ir_filter(void)
{
    return __atomic_load_n(&g_ir_filter, __ATOMIC_SEQ_CST);
}

static u32 dbg_filter(void)
{
    return __atomic_load_n(&gdbServer.super.accept_filter, __ATOMIC_SEQ_CST);
}

static bool final_now(void)
{
    return __atomic_load_n(&g_final, __ATOMIC_SEQ_CST) != 0u;
}

static bool claim(void)
{
    u32 zero = 0u;
    return __atomic_compare_exchange_n(&g_busy, &zero, 1u, false, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);
}

static void release(void)
{
    __atomic_store_n(&g_busy, 0u, __ATOMIC_SEQ_CST);
}

static void fail(PlatArmResult *out, unsigned i, int code)
{
    out->state[i] = 3u;
    out->code[i] = (int32_t)code;
}

/* Closes upstream's own handle of a thread that has ended and nobody joined (a self-ended thread: no Disable ran). Only an
 * ended thread is touched, so it is safe even if a start by hand has reused the MyThread meanwhile (it then lives: skipped).
 * The field is read once (N-1): wait on that value, zero the field by compare-exchange from it, and only the winner closes it (whoever zeroes the field owns the close). True when a handle
 * was closed: then no Disable joined this thread (Join zeroes the field, also on a timeout). */
static bool thread_reap(MyThread *t)
{
    Handle h;
    if (t == NULL)
        return false;
    h = t->handle;
    if (h == 0 || svcWaitSynchronization(h, 0) != 0)
        return false;
    if (!__atomic_compare_exchange_n(&t->handle, &h, 0, false, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST))
        return false; /* the field changed (a Disable's Join or a new start took it): not ours to close */
    svcCloseHandle(h); /* whoever zeroes the field owns the close */
    return true;
}

/* N-3: the reap of the input thread. When it closed a handle and the start event still holds the value our own successful
 * start made, the event is ours and open (a hand start or a failed start changes the value): it is closed too. */
static void ir_reap(void)
{
    if (thread_reap(g_ir_mt) && g_ir_event != 0 && inputRedirectionThreadStartedEvent == g_ir_event)
        svcCloseHandle(g_ir_event);
    g_ir_event = 0;
    g_ir_mt = NULL;
}

/* ---- input ---- */
/* S1: a new start never begins while the previous input thread lives (it shares one static stack and one MyThread). Our copy
 * of the thread handle is signaled once the thread has ended: then it is closed (N3). 0 = go on, else PLAT_E_BUSY. */
static Result ir_old_thread_gone(void)
{
    if (final_now()) /* N-2: PreTerm's own Disable may be joining this MyThread: no reap after it began */
        return (Result)PLAT_E_BUSY;
    if (g_ir_thread == 0)
    {
        ir_reap(); /* no copy was made (or already closed): an ended thread's own handle still goes (N-A) */
        return 0;
    }
    if (svcWaitSynchronization(g_ir_thread, 0) != 0)
        return (Result)PLAT_E_BUSY;
    svcCloseHandle(g_ir_thread);
    g_ir_thread = 0;
    ir_reap(); /* N-A: upstream's own handle of a thread that ended by itself */
    return 0;
}

static void ir_undo(void)
{
    InputRedirection_McpLock();
    (void)InputRedirection_DoOrUndoPatches();
    inputRedirectionEnabled = false;
    InputRedirection_McpUnlock();
}

/* The thread is created and waited for; the copy of its handle is kept for S1. res: the start result, or a timeout. */
static Result ir_run_thread(bool *timed_out)
{
    Result res;
    MyThread *t;
    g_ir_ip = McpNet_Ip();
    t = inputRedirectionCreateThread();
    g_ir_mt = t;
    if (t == NULL || R_FAILED(svcDuplicateHandle(&g_ir_thread, t->handle)))
        g_ir_thread = 0; /* no copy: the S1 guard cannot see this thread (the old behavior) */
    res = svcWaitSynchronization(inputRedirectionThreadStartedEvent, IR_START_WAIT_NS);
    if (res == 0)
        res = (Result)inputRedirectionStartResult;
    else
        *timed_out = true;
    return res;
}

/* The menu's start (miscellaneous.c), plus the filter. The patch toggle is taken under P6's lock and never across a wait.
 * The filter is set before the thread exists. On a failure the thread reported itself (it has ended) or that never made
 * one, it is cleared; on a TIMEOUT it stays: the thread may still come up, then it is filtered and reads 2 (S1). */
static Result ir_start(u32 filter)
{
    Result res;
    bool timed_out = false;
    res = ir_old_thread_gone();
    if (res != 0)
        return res; /* S1: the old thread still runs; nothing stored, toggled or created */
    __atomic_store_n(&g_ir_filter, filter, __ATOMIC_SEQ_CST);
    InputRedirection_McpLock();
    if (final_now() || menuIsOpen()) /* again, right before the toggle: the menu may have opened (S2), PreTerm may have begun (N1) */
        res = (Result)PLAT_E_BUSY;
    else
        res = InputRedirection_DoOrUndoPatches();
    InputRedirection_McpUnlock();
    if (R_SUCCEEDED(res))
    {
        res = svcCreateEvent(&inputRedirectionThreadStartedEvent, RESET_STICKY);
        if (R_SUCCEEDED(res))
        {
            res = ir_run_thread(&timed_out);
            if (res != 0)
                svcCloseHandle(inputRedirectionThreadStartedEvent);
            else
                g_ir_event = inputRedirectionThreadStartedEvent; /* N-3: ours, open; see ir_reap */
            inputRedirectionStartResult = 0;
        }
        if (res != 0)
            ir_undo(); /* N4: also when the event could not be made */
    }
    if (res != 0 && !timed_out)
        __atomic_store_n(&g_ir_filter, 0u, __ATOMIC_SEQ_CST);
    else if (res == 0)
        miscellaneousMenu.items[2].title = "Stop InputRedirection"; /* as the menu shows it (question 8) */
    return res;
}

/* B1: the filter is not written here. A failed Disable leaves the service on and still by the link (byte 110 stays 2). */
static Result ir_stop(s64 wait_ns, bool user)
{
    Result res;
    if (user && menuIsOpen())
        return (Result)PLAT_E_BUSY;
    res = InputRedirection_Disable(wait_ns);
    if (R_SUCCEEDED(res))
        miscellaneousMenu.items[2].title = "Start InputRedirection";
    return res;
}

static void arm_input(uint32_t peer, PlatArmResult *out)
{
    Result res;
    if (menuIsOpen())
    {
        fail(out, 0u, PLAT_E_BUSY);
        return;
    }
    if (inputRedirectionEnabled)
    {
        out->state[0] = 2u;
        (void)arm_repoint(&g_ir_filter, peer); /* by the link: follow the new control address (question 2); a compare-exchange (N3) */
        return;
    }
    res = ir_start(peer);
    if (res != 0)
        fail(out, 0u, (int)res);
    else
        out->state[0] = 1u;
}

/* ---- debugger ---- */
/* S-A: a new start never begins while one of the two previous debugger threads lives (the socket thread runs the finalizer
 * after the count reaches 0, and the new threads would take its static stack). Both copies signaled: closed, and upstream's
 * own handles of the ended threads with them (N3). 0 = go on, else PLAT_E_BUSY. */
static Result dbg_old_threads_gone(void)
{
    unsigned i;
    if (final_now()) /* N-2: PreTerm's own debuggerDisable may be joining these MyThreads: no reap after it began */
        return (Result)PLAT_E_BUSY;
    for (i = 0u; i < 2u; i++)
        if (g_dbg_copy[i] != 0 && svcWaitSynchronization(g_dbg_copy[i], 0) != 0)
            return (Result)PLAT_E_BUSY;
    for (i = 0u; i < 2u; i++)
    {
        if (g_dbg_copy[i] != 0)
            svcCloseHandle(g_dbg_copy[i]);
        g_dbg_copy[i] = 0;
        (void)thread_reap(g_dbg_mt[i]); /* the result is not needed: the debugger has no event to close */
        g_dbg_mt[i] = NULL;
    }
    return 0;
}

/* The two create calls return the MyThreads (debugger.c's statics): keep them and duplicate both handles */
static void dbg_keep_threads(void)
{
    unsigned i;
    g_dbg_mt[0] = debuggerCreateSocketThread();
    g_dbg_mt[1] = debuggerCreateDebugThread();
    for (i = 0u; i < 2u; i++)
        if (g_dbg_mt[i] == NULL || R_FAILED(svcDuplicateHandle(&g_dbg_copy[i], g_dbg_mt[i]->handle)))
            g_dbg_copy[i] = 0; /* no copy: the guard cannot see this thread (the referenceCount test stays) */
}

static void arm_debugger(uint32_t peer, PlatArmResult *out)
{
    Result res;
    Handle handles[3];
    s32 idx;
    if (menuIsOpen())
    {
        fail(out, 1u, PLAT_E_BUSY);
        return;
    }
    if (gdbServer.super.running)
    {
        out->state[1] = 2u;
        (void)arm_repoint(&gdbServer.super.accept_filter, peer);
        return;
    }
    res = dbg_old_threads_gone();
    if (res != 0) /* S-A: an old thread still runs (it may be in the finalizer): nothing initialized or created */
    {
        fail(out, 1u, (int)res);
        return;
    }
    if (gdbServer.referenceCount != 0) /* S1: not running but a thread still holds the server (a stop that timed out) */
    {
        fail(out, 1u, PLAT_E_BUSY);
        return;
    }
    if (final_now() || menuIsOpen()) /* again, right before the start (S2, N1) */
    {
        fail(out, 1u, PLAT_E_BUSY);
        return;
    }
    res = GDB_InitializeServer(&gdbServer);
    if (R_SUCCEEDED(res))
    {
        gdbServer.super.accept_filter = peer; /* after server_init's memset, before the threads run */
        handles[0] = gdbServer.super.started_event;
        handles[1] = gdbServer.super.shall_terminate_event;
        handles[2] = preTerminationEvent;
        dbg_keep_threads();
        res = svcWaitSynchronizationN(&idx, handles, 3, false, DBG_START_WAIT_NS);
        if (res == 0)
            res = (idx == 0) ? gdbServer.super.init_result : (Result)PLAT_E_IO; /* N1: a wake by terminate or PreTerm is not a start */
    }
    if (res != 0) /* the filter stays (S1): a late start is filtered; server_init's memset clears it at the next start (B1) */
        fail(out, 1u, (int)res);
    else
        out->state[1] = 1u;
}

int plat_has_arm(void)
{
    return 1;
}

int plat_arm(unsigned bits, uint32_t peer_addr, PlatArmResult *out)
{
    if (out == NULL || (bits & ~(PLAT_ARM_INPUT | PLAT_ARM_DEBUGGER)) != 0u)
        return PLAT_E_INVAL;
    memset(out, 0, sizeof *out);
    if (final_now() || !claim()) /* S4: after PreTerm began, nothing starts */
    {
        if (bits & PLAT_ARM_INPUT)
            fail(out, 0u, PLAT_E_BUSY);
        if (bits & PLAT_ARM_DEBUGGER)
            fail(out, 1u, PLAT_E_BUSY);
        return PLAT_OK;
    }
    if (bits & PLAT_ARM_INPUT)
        arm_input(peer_addr, out);
    if (bits & PLAT_ARM_DEBUGGER)
        arm_debugger(peer_addr, out);
    release();
    return PLAT_OK;
}

/* user: the Mac's DISARM or the Tick (refused while the menu is open); false for the console's own stops */
static void disarm_input(PlatArmResult *out, s64 wait_ns, bool user)
{
    Result res;
    if (!inputRedirectionEnabled || ir_filter() == 0u)
    {
        out->state[0] = 2u; /* off, or on by hand: not ours (PROTOCOL 0x13: off answers 2 too, N7) */
        return;
    }
    res = ir_stop(wait_ns, user);
    if (res != 0)
        fail(out, 0u, (int)res);
    else
        out->state[0] = 1u;
}

static void disarm_debugger(PlatArmResult *out, s64 wait_ns)
{
    Result res;
#ifdef MCP_LAUNCH
    if (wait_ns != FINAL_WAIT_NS) /* 4.3 step 8: unconditional, but not in PreTerm (its debuggerDisable disarms, and the task runner may be gone) */
        plat_app_disarm();
#endif
    if (!gdbServer.super.running || dbg_filter() == 0u)
    {
        out->state[1] = 2u;
        return;
    }
    res = debuggerDisable(wait_ns); /* B1: accept_filter is not written; a failed stop leaves byte 111 at 2 */
    if (res != 0)
        fail(out, 1u, (int)res);
    else
        out->state[1] = 1u;
}

int plat_disarm(unsigned bits, PlatArmResult *out)
{
    bool got;
    if (out == NULL || (bits & ~(PLAT_ARM_INPUT | PLAT_ARM_DEBUGGER)) != 0u)
        return PLAT_E_INVAL;
    memset(out, 0, sizeof *out);
    got = claim();
    if (!got || menuIsOpen()) /* S2: no DISARM beside the menu's own Stop */
    {
        if (bits & PLAT_ARM_INPUT)
            fail(out, 0u, PLAT_E_BUSY);
        if (bits & PLAT_ARM_DEBUGGER)
            fail(out, 1u, PLAT_E_BUSY);
        if (got)
            release();
        return PLAT_OK;
    }
    if (bits & PLAT_ARM_INPUT)
        disarm_input(out, IR_STOP_WAIT_NS, true);
    if (bits & PLAT_ARM_DEBUGGER)
        disarm_debugger(out, STOP_WAIT_NS);
    release();
    return PLAT_OK;
}

int plat_arm_state(uint8_t st[2])
{
    if (st == NULL)
        return PLAT_E_INVAL;
    st[0] = (uint8_t)arm_state_word(inputRedirectionEnabled ? 1 : 0, ir_filter());
    st[1] = (uint8_t)arm_state_word(gdbServer.super.running ? 1 : 0, dbg_filter());
    return PLAT_OK;
}

/* PLAN 4.4: stop what the link started, before the sockets close and miniSocExit. Services on by hand stay as they are.
 * final (PreTerm, Rosalina's main thread): g_final is set first, so no ARM starts anything; one try for the busy word (an
 * op in flight is not waited for), stop waits of about 200 ms (S4). Not final (the page's toggle-off, mcp_work): it waits
 * up to 3 s for a claim held by another thread (only PreTerm can hold one: every other claimer runs on mcp_work, N7), and the
 * stops keep the menu's own waits. */
void McpArm_DisarmAll(bool final)
{
    PlatArmResult r;
    bool got = claim();
    int spins = 0;
    if (final)
        __atomic_store_n(&g_final, 1u, __ATOMIC_SEQ_CST);
    while (!got && !final && ++spins <= STOP_SPIN_MAX)
    {
        svcSleepThread(100LL * 1000 * 1000);
        got = claim();
    }
    memset(&r, 0, sizeof r);
    disarm_input(&r, final ? FINAL_WAIT_NS : IR_STOP_WAIT_NS, false);
    disarm_debugger(&r, final ? FINAL_WAIT_NS : STOP_WAIT_NS);
    if (!final && got)
        release();
}

/* PLAN 2.5 (provisional, row H2): the input socket is bound to the console's address. When the address changes (the same
 * new one on two Ticks in a row, S3), link-armed input is restarted for the same peer. Runs on mcp_work, every pass; looks at
 * most every TICK_MS. It can hold mcp_work up to about 15 s (the stop, then the start): job steps and stop_check wait (N10). */
void McpArm_Tick(void)
{
    u32 now = plat_now_ms();
    u32 filter;
    PlatArmResult r;
    Result stopped;
    if ((s32)(now - g_next_tick_ms) < 0)
        return;
    g_next_tick_ms = now + TICK_MS;
    filter = ir_filter();
    if (!inputRedirectionEnabled || filter == 0u || final_now() || menuIsOpen())
    {
        arm_tick_reset(&g_tick);
        return;
    }
    if (g_ir_ip == 0u) /* N9: the start could not read the address; the first good read is the bound one, no restart */
    {
        g_ir_ip = McpNet_Ip();
        arm_tick_reset(&g_tick);
        return;
    }
    if (!arm_tick(&g_tick, g_ir_ip, McpNet_Ip()))
        return;
    if (!claim())
        return;
    memset(&r, 0, sizeof r);
    stopped = ir_stop(IR_STOP_WAIT_NS, true);
    if (stopped == 0)
        arm_input(filter, &r);
    else
        g_ir_ip = McpNet_Ip(); /* N-B: a failed stop gives up on this address (one log line, not one per 4 s); the Mac's DISARM and ARM rebinds */
    /* N8: one line per restart: the stop's error, else the start's error, else 0 (H2-15's console-side proof) */
    McpBoot_Log("arm_tick_restart", stopped != 0 ? (u32)stopped : (r.state[0] == 3u ? (u32)r.code[0] : 0u), true);
    release();
}

/* ---- the hunks' calls (P6, P7): addresses arrive in network order ---- */
int McpArm_IrPacket(u32 from_net, u8 *buf, int len)
{
    return arm_ir_packet(ir_filter(), ntohl(from_net), buf, len < 0 ? 0u : (size_t)len);
}

/* The input thread ends (P6, under the patch lock): the filter clears. 1 = the patches come off now (the thread ended on an
 * error and the service was still on); the stub answers 0, which is stock Luma (N4). */
int McpArm_IrEnded(bool failed, bool was_on)
{
    __atomic_store_n(&g_ir_filter, 0u, __ATOMIC_SEQ_CST);
    return (failed && was_on) ? 1 : 0;
}

int McpArm_AcceptPeer(u32 filter, u32 peer_net)
{
    return arm_accept(filter, ntohl(peer_net));
}

#else /* no MCP_ARM: the hunks compile, the filter is always 0 (stock behavior), ARM answers UNSUPPORTED */

int plat_has_arm(void)
{
    return 0;
}

int plat_arm(unsigned bits, uint32_t peer_addr, PlatArmResult *out)
{
    (void)bits;
    (void)peer_addr;
    (void)out;
    return PLAT_E_NOSYS;
}

int plat_disarm(unsigned bits, PlatArmResult *out)
{
    (void)bits;
    (void)out;
    return PLAT_E_NOSYS;
}

int plat_arm_state(uint8_t st[2])
{
    (void)st;
    return PLAT_E_NOSYS;
}

void McpArm_DisarmAll(bool final)
{
    (void)final;
}

void McpArm_Tick(void)
{
}

int McpArm_IrPacket(u32 from_net, u8 *buf, int len)
{
    (void)from_net;
    (void)buf;
    (void)len;
    return 1;
}

int McpArm_IrEnded(bool failed, bool was_on)
{
    (void)failed;
    (void)was_on;
    return 0; /* stock: no undo on an error exit */
}

int McpArm_AcceptPeer(u32 filter, u32 peer_net)
{
    (void)filter;
    (void)peer_net;
    return 1;
}
#endif
