/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* LF-2 (LAUNCH-FIX-PLAN 4.3, 4.4): the console side of APP_LAUNCH (APP_CLOSE is only refused, in cmd_app.c, since LF-CLOSE: without MCP_APP_CLOSE no call here closes an app), the plat_app_* calls of plat.h. Only the worker
 * (mcp_work) calls them, and none of them holds plat_lock: the wait runs for seconds and the NS call is a service round trip
 * (the lock is not recursive, and mcp_net takes it for every frame). The debugger's next-application context is touched only
 * under GDB_LockAllContexts, as the menu does (menus/debugger.c, DebuggerMenu_DebugNextApplicationByForce). */

#ifdef MCP_LAUNCH

#include "small.h"
#include <3ds.h>
#include <string.h>
#include "MyThread.h"
#include "gdb/server.h"
#include "task_runner.h"
#include "pmdbgext.h"
#include "mcp_glue.h"
#include "plat.h"

#define APP_PORT (GDB_PORT_BASE + 3)
#define NS_PORT_FULL 0xD0401834u /* srv: the service's port has no free session (src/core/sense_probe.h) */
#define WAIT_STEP_NS 10000000ll  /* 10 ms */
#ifdef MCP_APP_CLOSE
#define CLOSE_POLL_MS 5000u
#endif
#define DISARM_WAIT_NS 2000000000ll /* plan section 12: 2 s, then BUSY */

extern GDBServer gdbServer;               /* menus/debugger.c */
extern GDBContext *nextApplicationGdbCtx; /* menus/debugger.c; not in a header */

static GDBContext *g_ctx; /* the context this module armed; valid while g_live */
static bool g_live;       /* armed or caught by this module and not yet taken by a client, released or disarmed */
static volatile uint32_t g_disarm_seq;      /* the number of the last disarm call (worker thread only) */
static volatile uint32_t g_disarm_done_seq; /* the number of the last disarm task that ended (polled: no timed-wait callee) */
static volatile bool g_late;        /* a disarm found nothing queued: look once more (LF-2B F5) */
static volatile uint32_t g_late_at; /* plat_now_ms() when to look */
#define NOTHING_QUEUED 0xD8A05804u  /* PM: no process is queued for the debugger */
#define LATE_MS 1000u

/* the allocated context on BASE+3, or NULL. The caller holds GDB_LockAllContexts. */
static GDBContext *find_port(void)
{
    for (u32 i = 0; i < MAX_DEBUG; i++)
    {
        GDBContext *c = &gdbServer.ctxs[i];
        if ((c->flags & GDB_FLAG_ALLOCATED_MASK) && c->localPort == APP_PORT)
            return c;
    }
    return NULL;
}

/* Takes the debug handle of a caught, not taken context (a context no client is on) and frees the slot; 0 when a client is on it
 * or nothing is held. The caller holds the lock and releases the handle with release_debug after it has unlocked. */
static Handle take_caught(GDBContext *c)
{
    Handle h = 0;
    if (c != NULL && !(c->flags & GDB_FLAG_USED))
    {
        h = c->debug;
        c->debug = 0;
        c->flags = 0;
        c->localPort = 0;
    }
    return h;
}

/* LF-7a (plan 1.3, review M7): lets the stopped process run on before the handle is closed, as upstream GDB_DetachFromProcess does
 * (gdb.c): the pending debug events are fetched and continued, else a process caught at its start stays stopped after the close.
 * Called outside every GDB lock: the calls wait on the kernel. Each loop is bounded by the 10 rounds and the kernel's event queue. */
#define RELEASE_ROUNDS 10u
#define RELEASE_SETTLE_NS 20000000ll /* 20 ms: a new event may follow a continue */
static void release_debug(Handle h)
{
    DebugEventInfo ev;
    u32 round;
    if (h == 0)
        return;
    for (round = 0; round < RELEASE_ROUNDS; round++)
    {
        while (svcGetProcessDebugEvent(&ev, h) == 0)
        {
        }
        while (svcContinueDebugEvent(h, (DebugFlags)0) == 0)
        {
        }
        if (svcWaitSynchronization(h, RELEASE_SETTLE_NS) != 0)
            break;
    }
    svcCloseHandle(h);
}

static Result ns_open(Handle *h)
{
    srvSetBlockingPolicy(true); /* a full port is an error, not a wait; Rosalina's default is true, so it stays true */
    return srvGetServiceHandle(h, "ns:s");
}

/* The result of an NS call or its open failure, as plat.h says: PLAT_E_BUSY for a full port, else the raw code (always below
 * -0x10000000). *ns is the raw code too. */
static int ns_rc(Result r, int32_t *ns)
{
    *ns = (int32_t)r;
    return (u32)r == NS_PORT_FULL ? PLAT_E_BUSY : (int)r;
}

int plat_app_available(void)
{
    Handle h = 0;
    if (R_FAILED(ns_open(&h)))
        return 0;
    svcCloseHandle(h);
    return 1;
}

int plat_app_debugger_on(void)
{
    return gdbServer.referenceCount != 0;
}

int plat_app_arm(void)
{
    GDBContext *c;
    int rc = PLAT_OK;
    if (gdbServer.referenceCount == 0)
        return PLAT_E_APP_NODBG;
    GDB_LockAllContexts(&gdbServer);
    if (nextApplicationGdbCtx != NULL)
        rc = PLAT_E_APP_ARMED;
    else if (find_port() != NULL) /* GDB_SelectAvailableContext poisons its last candidate when the port is taken (server.c) */
        rc = PLAT_E_APP_NOCTX;
    else
    {
        c = GDB_SelectAvailableContext(&gdbServer, GDB_PORT_BASE + 3, GDB_PORT_BASE + 4);
        if (c == NULL)
            rc = PLAT_E_APP_NOCTX;
        else
        {
            c->debug = 0;
            c->pid = 0xFFFFFFFF;
            nextApplicationGdbCtx = c;
            if (R_FAILED(PMDBG_DebugNextApplicationByForce(true)))
            {
                c->flags = 0;
                c->localPort = 0;
                nextApplicationGdbCtx = NULL;
                rc = PLAT_E_IO;
            }
            else
            {
                g_ctx = c;
                g_live = true;
            }
        }
    }
    GDB_UnlockAllContexts(&gdbServer);
    return rc;
}

int plat_app_launch_ns(uint64_t tid, uint8_t media, uint32_t flags, int32_t *ns)
{
    Handle h = 0;
    u32 *cb;
    Result r = ns_open(&h);
    *ns = 0;
    if (R_FAILED(r))
        return ns_rc(r, ns);
    cb = getThreadCommandBuffer();
    cb[0] = IPC_MakeHeader(0x15, 5, 0); /* NSS LaunchApplication 0x00150140 (3dbrew) */
    cb[1] = (u32)tid;
    cb[2] = (u32)(tid >> 32);
    cb[3] = media;
    cb[4] = 0;
    cb[5] = flags;
    r = svcSendSyncRequest(h);
    if (R_SUCCEEDED(r))
        r = (Result)cb[1];
    svcCloseHandle(h); /* ns:s allows two sessions: none is kept */
    if (R_SUCCEEDED(r))
        return PLAT_OK;
    return ns_rc(r, ns);
}

int plat_app_wait(uint64_t tid, int catch_it, uint32_t wait_ms, PlatAppSeen *out)
{
    uint32_t t0 = plat_now_ms();
    uint32_t el;
    uint64_t run = 0;
    memset(out, 0, sizeof *out);
    for (;;)
    {
        bool seen = false;
        el = (uint32_t)(plat_now_ms() - t0);
        if (catch_it)
        {
            /* the fetch task ran (the pointer is NULL again) and got the handle: the process stopped in our context */
            bool fetched, got = false;
            GDB_LockAllContexts(&gdbServer);
            fetched = nextApplicationGdbCtx == NULL;
            got = g_ctx != NULL && g_ctx->debug != 0;
            /* RunQueuedProcess failed: the task left localPort on BASE+3, so no connect may find it. Only while the slot is still
             * free and still ours on BASE+3: a BASE..BASE+2 client may have taken it since (LF-2B F4) */
            if (fetched && !got && g_ctx != NULL && !(g_ctx->flags & GDB_FLAG_ALLOCATED_MASK) && g_ctx->localPort == APP_PORT)
                g_ctx->localPort = 0;
            GDB_UnlockAllContexts(&gdbServer);
            if (fetched && !got)
            {
                g_live = false;
                out->outcome = PLAT_APP_UNCAUGHT;
                out->waited_ms = (uint16_t)el;
                return PLAT_OK;
            }
            seen = got;
        }
        else
            seen = plat_running_title(&run) == PLAT_OK && run == tid;
        if (seen)
        {
            FS_ProgramInfo pi;
            u32 pid = 0, fl = 0;
            memset(&pi, 0, sizeof pi);
            if (R_SUCCEEDED(PMDBG_GetCurrentAppInfo(&pi, &pid, &fl)))
            {
                out->title_id = pi.programId; /* the core compares it with tid: another title is released uncaught (M3) */
                out->pid = pid;
                out->pm_flags = fl;
            }
            out->outcome = PLAT_APP_SEEN;
            out->caught = catch_it ? 1u : 0u;
            out->waited_ms = (uint16_t)el;
            return PLAT_OK;
        }
        if (el >= wait_ms)
            break;
        svcSleepThread(WAIT_STEP_NS);
    }
    out->waited_ms = (uint16_t)el;
    out->outcome = (catch_it && plat_running_title(&run) == PLAT_OK && run == tid) ? PLAT_APP_UNCAUGHT : PLAT_APP_NOLAUNCH;
    return PLAT_OK;
}

void plat_app_release(void)
{
    Handle h = 0;
    GDB_LockAllContexts(&gdbServer);
    if (g_live)
    {
        GDBContext *f = find_port();
        if (f != NULL && f == g_ctx) /* only ours (LF-2B F3): a context the menu armed on BASE+3 is not ours to free */
            h = take_caught(f);
    }
    GDB_UnlockAllContexts(&gdbServer);
    release_debug(h);
    g_live = false;
}

/* A TaskRunner task, so it runs one at a time with the 0x1000 fetch task (task_runner.c): the fetch task checks the pointer
 * without the lock and dereferences it after, so no other thread may clear it meanwhile (M5). Stops the force-debug, runs the
 * process PM queued (and drops its handle) when the context is still armed, and frees the context. */
static void disarm_task(void *arg)
{
    GDBContext *c;
    Handle h = 0;
    uint32_t seq = (uint32_t)(uintptr_t)arg;
    GDB_LockAllContexts(&gdbServer);
    c = (nextApplicationGdbCtx == g_ctx) ? nextApplicationGdbCtx : NULL; /* still armed, and ours */
    GDB_UnlockAllContexts(&gdbServer);
    PMDBG_DebugNextApplicationByForce(false);
    if (c != NULL)
    {
        Result q = PMDBG_RunQueuedProcess(&h);
        release_debug(h);
        h = 0;
        if ((u32)q == NOTHING_QUEUED) /* PM may have read the force flag just before DebugNext(false) and queue after this call (F5) */
        {
            g_late_at = plat_now_ms() + LATE_MS;
            g_late = true;
        }
    }
    GDB_LockAllContexts(&gdbServer);
    if (c != NULL)
    {
        c->flags = 0;
        c->localPort = 0;
        nextApplicationGdbCtx = NULL;
    }
    else
    {
        GDBContext *f = find_port();
        if (f == g_ctx) /* caught and not taken: the process runs on, uncaught */
            h = take_caught(f);
    }
    GDB_UnlockAllContexts(&gdbServer);
    release_debug(h);
    g_live = false;
    g_disarm_done_seq = seq; /* a late task of an earlier, timed-out call ends with its own, older number */
}

int plat_app_disarm(void)
{
    uint32_t seq;
    s64 left;
    if (!g_live)
        return PLAT_OK;
    seq = ++g_disarm_seq;
    TaskRunner_RunTask(disarm_task, (void *)(uintptr_t)seq, 0);
    for (left = DISARM_WAIT_NS; (int32_t)(g_disarm_done_seq - seq) < 0 && left > 0; left -= WAIT_STEP_NS)
        svcSleepThread(WAIT_STEP_NS);
    return ((int32_t)(g_disarm_done_seq - seq) >= 0) ? PLAT_OK : PLAT_E_BUSY; /* BUSY: the task has not ended, the arm may still stand */
}

/* LF-2B F5: about 1 s after a disarm whose RunQueuedProcess found nothing, one more look, so a hand launch that PM queued after it is
 * run (upstream leaves such a process stopped for ever). Worker only. Skipped when a context is armed again (the menu's). */
void plat_app_late(void)
{
    Handle h = 0;
    bool armed;
    if (!g_late || (s32)(plat_now_ms() - g_late_at) < 0)
        return;
    g_late = false;
    GDB_LockAllContexts(&gdbServer);
    armed = nextApplicationGdbCtx != NULL;
    GDB_UnlockAllContexts(&gdbServer);
    if (armed)
        return;
    PMDBG_RunQueuedProcess(&h);
    release_debug(h);
}

int plat_app_taken(void)
{
    GDBContext *c;
    int taken;
    if (!g_live)
        return 1; /* gone: taken, disarmed or released (LF-2B F3): the tick drops its deadline */
    GDB_LockAllContexts(&gdbServer);
    c = find_port();
    taken = c != NULL && (c->flags & GDB_FLAG_USED) != 0;
    GDB_UnlockAllContexts(&gdbServer);
    if (taken)
        g_live = false; /* a client owns it now: a later disarm must not touch it */
    return taken;
}

/* ---- mode 2, front: HOME's note and the restart that keeps it (APP-FRONT-PLAN 3, Route 1) ------------------------------- */

extern bool isN3DS; /* main.c */

/* One APT command on a session of its own: APT:S, else APT:A, else APT:U. No APT lock is taken and no APT session exists in
 * Rosalina (as APT_HardwareResetAsync, mcp_plat.c). The result of the send, else the service's. */
static Result apt_send(const u32 *cmd, unsigned words)
{
    Handle h = 0;
    Result r;
    srvSetBlockingPolicy(true);
    r = srvGetServiceHandle(&h, "APT:S");
    if (R_FAILED(r))
        r = srvGetServiceHandle(&h, "APT:A");
    if (R_FAILED(r))
        r = srvGetServiceHandle(&h, "APT:U");
    if (R_SUCCEEDED(r))
    {
        u32 *cb = getThreadCommandBuffer();
        memcpy(cb, cmd, words * sizeof *cmd);
        r = svcSendSyncRequest(h);
        if (R_SUCCEEDED(r))
            r = (Result)cb[1];
        svcCloseHandle(h);
    }
    return r;
}

static u8 g_note_buf[PLAT_APP_NOTE_LEN]; /* what the kernel reads from or writes to; worker thread only */

int plat_app_note_store(const uint8_t note[PLAT_APP_NOTE_LEN])
{
    u32 cmd[4];
    memcpy(g_note_buf, note, PLAT_APP_NOTE_LEN);
    cmd[0] = IPC_MakeHeader(0x37, 1, 2); /* APT StoreSysMenuArg 0x00370042 */
    cmd[1] = PLAT_APP_NOTE_LEN;
    cmd[2] = IPC_Desc_StaticBuffer(PLAT_APP_NOTE_LEN, 0);
    cmd[3] = (u32)(uintptr_t)g_note_buf;
    return R_SUCCEEDED(apt_send(cmd, 4u)) ? PLAT_OK : PLAT_E_IO;
}

int plat_app_note_load(uint8_t note[PLAT_APP_NOTE_LEN])
{
    u32 cmd[2];
    u32 *statics = getThreadStaticBuffers();
    u32 saved0 = statics[0], saved1 = statics[1];
    Result r;
    memset(g_note_buf, 0xAA, PLAT_APP_NOTE_LEN); /* "nothing was written" cannot look like the note */
    statics[0] = IPC_Desc_StaticBuffer(PLAT_APP_NOTE_LEN, 0);
    statics[1] = (u32)(uintptr_t)g_note_buf;
    cmd[0] = IPC_MakeHeader(0x36, 1, 0); /* APT LoadSysMenuArg 0x00360040 */
    cmd[1] = PLAT_APP_NOTE_LEN;
    r = apt_send(cmd, 2u);
    statics[0] = saved0;
    statics[1] = saved1;
    memcpy(note, g_note_buf, PLAT_APP_NOTE_LEN);
    return R_SUCCEEDED(r) ? PLAT_OK : PLAT_E_IO;
}

/* NS RebootSystem without a launch: the restart under which HOME read the note (measured 2026-12-26 from an application). */
int plat_app_restart(void)
{
    Handle h = 0;
    Result r = ns_open(&h);
    if (R_SUCCEEDED(r))
    {
        u32 *cb = getThreadCommandBuffer();
        cb[0] = IPC_MakeHeader(0x10, 6, 0); /* NSS RebootSystem 0x00100180 */
        cb[1] = 0;                          /* no title to launch */
        cb[2] = 0;                          /* words 2..5: the program info, unused without a launch */
        cb[3] = 0;
        cb[4] = 0;
        cb[5] = 0;
        cb[6] = isN3DS ? 6u : 0u; /* memory type */
        r = svcSendSyncRequest(h);
        if (R_SUCCEEDED(r))
            r = (Result)cb[1];
        svcCloseHandle(h);
    }
    return McpPlat_AwaitReset(R_SUCCEEDED(r));
}

#ifdef MCP_APP_CLOSE
/* A debug build only (never a release): the old close, back behind its switch. On the console it ended the app and HOME kept its card (R3c). */
/* LF-7a (plan 1.4, review M1/M2): APT OrderToCloseApplication, the order HOME gives (no kill: Guy's ruling Q2). APT:S, else APT:A,
 * header 0x00210000 (Azahar apt_s.cpp: command 0x0021, no parameter; its reply is the result word). No APT lock is taken, as
 * APT_HardwareResetAsync does (mcp_plat.c). Without HOME in front the order is refused and nothing is touched. */
static Result apt_order_close(void)
{
    Handle h = 0;
    Result r = srvGetServiceHandle(&h, "APT:S");
    if (R_FAILED(r))
        r = srvGetServiceHandle(&h, "APT:A");
    if (R_SUCCEEDED(r))
    {
        u32 *cb = getThreadCommandBuffer();
        cb[0] = IPC_MakeHeader(0x21, 0, 0); /* APT OrderToCloseApplication 0x00210000 */
        r = svcSendSyncRequest(h);
        if (R_SUCCEEDED(r))
            r = (Result)cb[1];
        svcCloseHandle(h);
    }
    return r;
}

int plat_app_close(uint64_t tid, int32_t *ns, int32_t *pm, uint16_t *gone_ms)
{
    Handle h = 0;
    Result r;
    uint32_t t0;
    *ns = 0;
    *pm = 0;
    *gone_ms = 0;
    /* LF-2B F2: a caught context no client took is released first, so the app runs on and ends normally and BASE+3 is free for
     * the next catch (it stayed BUSY 0x4402 until the link dropped). A context still armed (not yet fetched) is left to disarm. */
    GDB_LockAllContexts(&gdbServer);
    if (g_live && g_ctx != NULL && nextApplicationGdbCtx != g_ctx)
    {
        GDBContext *f = find_port();
        if (f != NULL && f == g_ctx)
            h = take_caught(f); /* not when a client is on it: take_caught checks USED */
        g_live = false;
    }
    GDB_UnlockAllContexts(&gdbServer);
    release_debug(h);
    r = apt_order_close();
    *ns = (int32_t)r;
    if (R_FAILED(r))
        return ns_rc(r, ns);
    t0 = plat_now_ms();
    for (;;)
    {
        uint64_t run = 0;
        uint32_t el = (uint32_t)(plat_now_ms() - t0);
        if (plat_running_title(&run) == PLAT_OK && run != tid)
        {
            *gone_ms = (uint16_t)el;
            return PLAT_OK;
        }
        if (el >= CLOSE_POLL_MS)
            break;
        svcSleepThread(50000000ll);
    }
    *gone_ms = (uint16_t)CLOSE_POLL_MS;
    return PLAT_E_IO;
}
#endif /* MCP_APP_CLOSE */

#endif /* MCP_LAUNCH */
