/* SPDX-License-Identifier: GPL-3.0-or-later
 * LF-2B: the console glue of APP_LAUNCH (src/glue/mcp_app.c) compiled on the host against a model of the
 * debugger's context table and of PM (glue_stub/). Covers F2 (a disarm frees a still-armed context), F3 (only our own context is
 * released; the tick sees "gone"), F4 (a failed fetch zeroes only a slot still ours) and F5 (one late RunQueuedProcess after a
 * disarm that raced a launch). The model follows Luma 13.4 (menus/debugger.c, gdb/server.c); what it cannot show (the real PM,
 * the real timing) stays a hardware row. All ids are made up. */
#include <stdio.h>
#include <string.h>

#include "3ds.h"
#include "gdb/server.h"
#include "task_runner.h"
#include "pmdbgext.h"
#include "../src/core/plat.h"

#include "../src/glue/mcp_app.c" /* the file under test, with its statics */

GDBServer gdbServer;
GDBContext *nextApplicationGdbCtx;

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

#define TID 0x0004000000F00042ull
#define NOTHING 0xD8A05804u

/* ---- the model ---- */
static int g_lock;
static uint32_t g_now;
static uint64_t g_run;       /* the running title (PM) */
static int g_force;          /* PM's debug-next flag */
static int g_queued;         /* PM holds a process for RunQueuedProcess */
static unsigned g_rq_calls;
static Handle g_next_h;
static Handle g_closed[32];
static unsigned g_nclosed;
static u32 g_cb[64];
static int g_pm_term_calls;
/* LF-7a: the debug handles. Each one holds 2 pending events when it is made and gets a third after its first continue (as a
 * stopped process queues more after it is let go); "runs" is true only when all 3 were continued before the close. */
#define NDBG 64u
typedef struct {
    unsigned pending, fetched, continued, cont_at_close;
    int closed;
} DbgModel;
static DbgModel g_dbg[NDBG];
static unsigned g_lock_viol;  /* an svc*Debug* call made while a GDB context lock was held */
static unsigned g_dbg_calls;  /* every svc*Debug* / WaitSynchronization call */
static unsigned g_ns3_calls;
static int g_pm_term_total;   /* the counters above summed over every world() reset, so the closing check covers every world, not only the last */
static unsigned g_ns3_total;
#ifdef MCP_APP_CLOSE /* the model of the APT close order (the close of before LF-CLOSE B1; built as test_app_glue_close) */
static int g_apt_refuse;      /* the APT order answers with this result when nonzero */
static unsigned g_apt_calls;
static uint32_t g_apt_hdr;
static char g_apt_name[8];
static Handle g_last_srv;
static uint32_t g_close_delay, g_close_at; /* the model app closes g_close_delay ms after the order; 0 delay: never closes */
static int g_apt_s_absent; /* APT:S cannot be opened: the code falls back to APT:A */
#define H_APT_S 0x71u
#define H_APT_A 0x72u
#endif
#define H_NS 0x77u

static Handle mkdbg(void)
{
    Handle h = ++g_next_h;
    if (h < NDBG) {
        memset(&g_dbg[h], 0, sizeof g_dbg[h]);
        g_dbg[h].pending = 2u;
    }
    return h;
}
static DbgModel *dbg_of(Handle h) { return h < NDBG ? &g_dbg[h] : NULL; }
static int runs(Handle h) { return h < NDBG && g_dbg[h].closed && g_dbg[h].cont_at_close == 3u; }
static void dbg_call(void)
{
    g_dbg_calls++;
    if (g_lock != 0) {
        g_lock_viol++;
    }
}
Result svcGetProcessDebugEvent(DebugEventInfo *info, Handle h)
{
    DbgModel *d = dbg_of(h);
    dbg_call();
    (void)info;
    if (d == NULL || d->closed || d->pending == 0u) {
        return -1;
    }
    d->pending--;
    d->fetched++;
    return 0;
}
Result svcContinueDebugEvent(Handle h, DebugFlags f)
{
    DbgModel *d = dbg_of(h);
    dbg_call();
    (void)f;
    if (d == NULL || d->closed || d->fetched <= d->continued) {
        return -1;
    }
    d->continued++;
    if (d->continued == 1u) {
        d->pending++; /* the third event */
    }
    return 0;
}
Result svcWaitSynchronization(Handle h, s64 ns)
{
    DbgModel *d = dbg_of(h);
    dbg_call();
    g_now += (uint32_t)(ns / 1000000ll);
    return (d != NULL && !d->closed && d->pending > 0u) ? 0 : (Result)0x09401BFE; /* signaled, or timed out */
}
u32 *getThreadCommandBuffer(void) { return g_cb; }
/* mode 2: what the last request held, and the receive buffers it was sent with */
static u32 g_statics[32], g_sent[7], g_sent_static[2];
u32 *getThreadStaticBuffers(void) { return g_statics; }
bool isN3DS;
static unsigned g_await_calls;
static bool g_await_asked;
int McpPlat_AwaitReset(bool asked)
{
    g_await_calls++;
    g_await_asked = asked;
    return PLAT_E_IO;
}
Result svcSendSyncRequest(Handle h)
{
#ifdef MCP_APP_CLOSE
    g_last_srv = h;
#else
    (void)h;
#endif
    memcpy(g_sent, g_cb, sizeof g_sent);
    g_sent_static[0] = g_statics[0];
    g_sent_static[1] = g_statics[1];
    g_cb[1] = 0;
    if (g_cb[0] == IPC_MakeHeader(0x3, 0, 0)) {
        g_ns3_calls++; /* NS TerminateApplication: no longer sent (LF-7a) */
#ifdef MCP_APP_CLOSE
    } else if (h == H_APT_S || h == H_APT_A) {
        g_apt_calls++;
        g_apt_hdr = g_cb[0];
        if (g_apt_refuse != 0) {
            g_cb[1] = (u32)g_apt_refuse;
        } else if (g_close_delay != 0u) {
            g_close_at = g_now + g_close_delay; /* the app ends by itself some time after the order */
        }
#endif
    }
    return 0;
}
Result svcCloseHandle(Handle h)
{
    DbgModel *d = dbg_of(h);
    if (d != NULL && !d->closed) {
        d->closed = 1;
        d->cont_at_close = d->continued;
    }
    if (g_nclosed < 32u) {
        g_closed[g_nclosed++] = h;
    }
    return 0;
}
/* LF-6b: with g_defer set the TaskRunner queues its tasks instead of running them (a busy Rosalina task); g_sleep_run runs the
 * oldest queued one at the next sleep, as a late task would run in the middle of a later wait. */
static void (*g_dq_task[4])(void *);
static void *g_dq_arg[4];
static unsigned g_dq_n, g_dq_head;
static int g_defer, g_sleep_run;
static void dq_run_one(void)
{
    if (g_dq_head < g_dq_n) {
        void (*t)(void *) = g_dq_task[g_dq_head];
        void *a = g_dq_arg[g_dq_head++];
        t(a);
    }
}
void svcSleepThread(s64 ns)
{
    g_now += (uint32_t)(ns / 1000000ll);
    if (g_sleep_run) {
        g_sleep_run--;
        dq_run_one();
    }
}
void srvSetBlockingPolicy(bool b) { (void)b; }
Result srvGetServiceHandle(Handle *h, const char *n)
{
#ifdef MCP_APP_CLOSE
    if (strcmp(n, "APT:S") == 0) {
        if (g_apt_s_absent) {
            return (Result)0xD8E06406;
        }
        *h = H_APT_S;
    } else if (strcmp(n, "APT:A") == 0) {
        *h = H_APT_A;
    } else {
        *h = H_NS;
    }
    strncpy(g_apt_name, n, sizeof g_apt_name - 1u);
#else
    (void)n;
    *h = H_NS;
#endif
    return 0;
}
Result PMAPP_TerminateTitle(u64 t, s64 to) { (void)t; (void)to; g_pm_term_calls++; return 0; }
Result PMDBG_GetCurrentAppInfo(FS_ProgramInfo *p, u32 *pid, u32 *fl) { p->programId = g_run; *pid = 0x42; *fl = 0; return 0; }
Result PMDBG_DebugNextApplicationByForce(bool d) { g_force = d; return 0; }
Result PMDBG_RunQueuedProcess(Handle *h)
{
    g_rq_calls++;
    if (g_queued) {
        g_queued = 0;
        *h = mkdbg();
        return 0;
    }
    *h = 0;
    return (Result)NOTHING;
}
void TaskRunner_RunTask(void (*task)(void *), void *arg, size_t n)
{
    (void)n;
    if (g_defer && g_dq_n < 4u) {
        g_dq_task[g_dq_n] = task;
        g_dq_arg[g_dq_n++] = arg;
        return;
    }
    task(arg);
}
void GDB_LockAllContexts(GDBServer *s) { (void)s; g_lock++; }
void GDB_UnlockAllContexts(GDBServer *s) { (void)s; g_lock--; }
GDBContext *GDB_SelectAvailableContext(GDBServer *s, u16 minp, u16 maxp)
{
    GDBContext *c = NULL;
    u16 port;
    u32 i;
    for (i = 0; i < MAX_DEBUG && (s->ctxs[i].flags & GDB_FLAG_ALLOCATED_MASK); i++) {
    }
    if (i == MAX_DEBUG) {
        return NULL;
    }
    c = &s->ctxs[i];
    for (port = minp; port < maxp; port++) {
        int used = 0;
        for (i = 0; i < MAX_DEBUG; i++) {
            used |= ((s->ctxs[i].flags & GDB_FLAG_ALLOCATED_MASK) && s->ctxs[i].localPort == port);
        }
        if (!used) {
            break;
        }
    }
    if (port >= maxp) {
        c->flags = ~(u32)GDB_FLAG_SELECTED; /* Luma poisons it (server.c); plat_app_arm's pre-check avoids this */
        return NULL;
    }
    c->flags |= GDB_FLAG_SELECTED;
    c->localPort = port;
    return c;
}
uint32_t plat_now_ms(void) { return g_now; }
int plat_running_title(uint64_t *t)
{
#ifdef MCP_APP_CLOSE
    if (g_close_at != 0u && g_now >= g_close_at) {
        g_run = 0;
        g_close_at = 0u;
    }
#endif
    *t = g_run;
    return PLAT_OK;
}

/* Luma's debuggerFetchAndSetNextApplicationDebugHandleTask: ok = RunQueuedProcess gave a handle */
static void fetch(int ok)
{
    Handle d = ok ? mkdbg() : 0;
    GDB_LockAllContexts(&gdbServer);
    nextApplicationGdbCtx->debug = d;
    if (d == 0) {
        nextApplicationGdbCtx->flags = 0;
    } else {
        nextApplicationGdbCtx->flags |= GDB_FLAG_ATTACHED_AT_START;
    }
    nextApplicationGdbCtx = NULL;
    GDB_UnlockAllContexts(&gdbServer);
}

#ifdef MCP_APP_CLOSE
static int closed_has(Handle h)
{
    unsigned i;
    for (i = 0; i < g_nclosed; i++) {
        if (g_closed[i] == h) {
            return 1;
        }
    }
    return 0;
}
#endif

static void world(void)
{
    memset(&gdbServer, 0, sizeof gdbServer);
    gdbServer.referenceCount = 1;
    nextApplicationGdbCtx = NULL;
    g_ctx = NULL;
    g_live = false;
    g_late = false;
    g_lock = 0;
    g_now = 1000u;
    g_run = 0;
    g_force = 0;
    g_queued = 0;
    g_rq_calls = 0;
    g_nclosed = 0;
    g_pm_term_total += g_pm_term_calls;
    g_ns3_total += g_ns3_calls;
    g_pm_term_calls = 0;
    g_next_h = 0;
    g_lock_viol = 0;
    g_dbg_calls = 0;
    g_ns3_calls = 0;
#ifdef MCP_APP_CLOSE
    g_apt_refuse = 0;
    g_apt_calls = 0;
    g_apt_hdr = 0;
    g_apt_name[0] = 0;
    g_apt_s_absent = 0;
    g_close_delay = 120u; /* the model app closes 120 ms after the order */
    g_close_at = 0;
#endif
}

/* arm, the launch lands, the fetch task gets the handle, the wait sees it: a caught, untaken application */
static void catch_app(void)
{
    PlatAppSeen seen;
    expect(plat_app_arm() == PLAT_OK, "arm");
    g_run = TID;
    g_queued = 1;
    GDB_LockAllContexts(&gdbServer);
    GDB_UnlockAllContexts(&gdbServer);
    g_queued = 0;
    fetch(1);
    expect(plat_app_wait(TID, 1, 5000u, &seen) == PLAT_OK && seen.outcome == PLAT_APP_SEEN && seen.caught == 1u, "caught");
}

static GDBContext *on_port(void)
{
    u32 i;
    for (i = 0; i < MAX_DEBUG; i++) {
        if ((gdbServer.ctxs[i].flags & GDB_FLAG_ALLOCATED_MASK) && gdbServer.ctxs[i].localPort == APP_PORT) {
            return &gdbServer.ctxs[i];
        }
    }
    return NULL;
}

#ifdef MCP_APP_CLOSE
static void t_f2(void)
{
    int32_t ns, pm;
    uint16_t gone;
    GDBContext *c;
    world();
    catch_app();
    c = on_port();
    expect(c != NULL && c->debug != 0, "F2: a caught context on BASE+3");
    expect(plat_app_close(TID, &ns, &pm, &gone) == PLAT_OK, "F2: close ok");
    expect(on_port() == NULL, "F2: BASE+3 is free after the close of a caught, untaken app");
    expect(closed_has(1) || g_nclosed > 0u, "F2: the debug handle was closed (the app runs on)");
    expect(!g_live, "F2: g_live is clear");
    expect(plat_app_arm() == PLAT_OK, "F2: the next catch is not BUSY (NOCTX)");
    expect(g_lock == 0 && g_pm_term_calls == 0 && g_ns3_calls == 0u, "F2: lock balanced, no kill (no NS 0x3, no PM fallback)");
    /* a client took it: the close leaves its context alone */
    world();
    catch_app();
    c = on_port();
    c->flags |= GDB_FLAG_USED;
    g_nclosed = 0;
    {
        Handle dbg = c->debug;
        expect(plat_app_taken() == 1 && !g_live, "F2: taken by a client");
        g_run = TID;
        expect(plat_app_close(TID, &ns, &pm, &gone) == PLAT_OK, "F2: close ok (2)");
        expect(on_port() == c && c->debug == dbg && !closed_has(dbg), "F2: a client's context is not touched by the close");
    }
    /* still armed (not fetched): the close leaves the arm to disarm */
    world();
    expect(plat_app_arm() == PLAT_OK, "F2: arm");
    g_run = TID;
    expect(plat_app_close(TID, &ns, &pm, &gone) == PLAT_OK, "F2: close ok (3)");
    expect(g_live && nextApplicationGdbCtx != NULL && on_port() != NULL, "F2: a still-armed context stays for the disarm");
    plat_app_disarm();
    expect(!g_live && nextApplicationGdbCtx == NULL && on_port() == NULL && g_force == 0, "F2: then the disarm frees it");
}
#else
static void t_f2(void)
{
    /* still armed (not fetched): the disarm frees it */
    world();
    expect(plat_app_arm() == PLAT_OK, "F2: arm");
    g_run = TID;
    expect(g_live && nextApplicationGdbCtx != NULL && on_port() != NULL, "F2: a still-armed context stays for the disarm");
    plat_app_disarm();
    expect(!g_live && nextApplicationGdbCtx == NULL && on_port() == NULL && g_force == 0, "F2: then the disarm frees it");
}
#endif

static void t_f3(void)
{
    GDBContext *c, *m;
    world();
    catch_app();
    plat_app_disarm(); /* a Mac DISARM: ours is dropped, the core's caught_live stays 1 */
    expect(!g_live && on_port() == NULL, "F3: our context is gone after the disarm");
    /* the menu arms BASE+3 itself and its launch is caught */
    m = GDB_SelectAvailableContext(&gdbServer, GDB_PORT_BASE + 3, GDB_PORT_BASE + 4);
    expect(m != NULL, "F3: the menu gets BASE+3");
    m->debug = 0x500;
    m->flags |= GDB_FLAG_ATTACHED_AT_START;
    g_nclosed = 0;
    expect(plat_app_taken() == 1, "F3: the tick sees 'gone' when g_live is clear (it clears caught_live)");
    plat_app_release(); /* what the 15 s deadline would do */
    c = on_port();
    expect(c == m && c->debug == 0x500 && c->flags != 0u && g_nclosed == 0u, "F3: the menu's context is not released");
    expect(g_lock == 0, "F3: lock balanced");
    /* g_live still set, but BASE+3 now holds another context (the menu's): release leaves it */
    world();
    catch_app();
    c = on_port();
    c->localPort = 0; /* ours left the port, still allocated */
    m = GDB_SelectAvailableContext(&gdbServer, GDB_PORT_BASE + 3, GDB_PORT_BASE + 4);
    expect(m != NULL && m != c, "F3: the menu gets another slot on BASE+3");
    m->debug = 0x501;
    m->flags |= GDB_FLAG_ATTACHED_AT_START;
    g_nclosed = 0;
    plat_app_release();
    expect(on_port() == m && m->debug == 0x501 && g_nclosed == 0u, "F3: release leaves a context that is not ours");
    /* ours is still released */
    world();
    catch_app();
    c = on_port();
    plat_app_release();
    expect(on_port() == NULL && c->debug == 0 && g_nclosed == 1u && !g_live, "F3: our own caught context is released and its handle closed");
}

static void t_f4(void)
{
    PlatAppSeen seen;
    GDBContext *a, *b;
    world();
    expect(plat_app_arm() == PLAT_OK, "F4: arm");
    a = g_ctx;
    g_run = TID;
    fetch(0); /* RunQueuedProcess failed: flags 0, localPort left on BASE+3 */
    expect(plat_app_wait(TID, 1, 5000u, &seen) == PLAT_OK && seen.outcome == PLAT_APP_UNCAUGHT, "F4: uncaught");
    expect(a->localPort == 0u && !g_live, "F4: a slot still free and on BASE+3 is zeroed");
    /* a BASE..BASE+2 client took the slot after the fetch task set flags = 0 */
    world();
    expect(plat_app_arm() == PLAT_OK, "F4: arm (2)");
    a = g_ctx;
    g_run = TID;
    fetch(0);
    b = GDB_SelectAvailableContext(&gdbServer, GDB_PORT_BASE, GDB_PORT_BASE + 3);
    expect(b == a && a->localPort == GDB_PORT_BASE, "F4: the client got the same slot on BASE");
    expect(plat_app_wait(TID, 1, 5000u, &seen) == PLAT_OK && seen.outcome == PLAT_APP_UNCAUGHT, "F4: uncaught (2)");
    expect(a->localPort == GDB_PORT_BASE && (a->flags & GDB_FLAG_ALLOCATED_MASK) != 0u, "F4: the client's slot is not zeroed");
}

static void t_f5(void)
{
    world();
    expect(plat_app_arm() == PLAT_OK, "F5: arm");
    plat_app_disarm(); /* nothing queued yet: the launch is still in flight */
    expect(g_rq_calls == 1u && g_late, "F5: the disarm found nothing queued and schedules a late look");
    g_queued = 1; /* PM read the force flag before DebugNext(false) and queues now */
    g_now += 500u;
    plat_app_late();
    expect(g_rq_calls == 1u && g_queued == 1, "F5: not before 1 s");
    g_now += 500u;
    plat_app_late();
    expect(g_rq_calls == 2u && g_queued == 0, "F5: about 1 s later the queued process is run");
    expect(g_nclosed == 1u, "F5: its handle is closed");
    plat_app_late();
    expect(g_rq_calls == 2u && !g_late, "F5: once");
    /* the disarm found a process: no late look */
    world();
    expect(plat_app_arm() == PLAT_OK, "F5: arm (2)");
    g_queued = 1;
    plat_app_disarm();
    g_now += 5000u;
    plat_app_late();
    expect(g_rq_calls == 1u && !g_late, "F5: a disarm that found its process schedules nothing");
    /* the menu armed again meanwhile: the late look would steal its process */
    world();
    expect(plat_app_arm() == PLAT_OK, "F5: arm (3)");
    plat_app_disarm();
    g_queued = 1;
    nextApplicationGdbCtx = &gdbServer.ctxs[1];
    g_now += 1000u;
    plat_app_late();
    expect(g_rq_calls == 1u && g_queued == 1 && !g_late, "F5: skipped while a context is armed");
}

/* LF-6b (review minor 7): a disarm whose task does not end within 2 s answers PLAT_E_BUSY, and a late task never satisfies the
 * next disarm (a per-call sequence number, not one shared flag). */
static void t_disarm_timeout(void)
{
    uint32_t t0;
    world();
    expect(plat_app_arm() == PLAT_OK, "D: arm");
    expect(plat_app_disarm() == PLAT_OK && !g_live, "D: a disarm that ends in time answers PLAT_OK");
    expect(plat_app_disarm() == PLAT_OK, "D: nothing armed: PLAT_OK");
    /* the task is queued behind a busy Rosalina task: the wait ends at 2 s with BUSY */
    world();
    expect(plat_app_arm() == PLAT_OK, "D: arm (2)");
    g_defer = 1;
    g_dq_n = g_dq_head = 0;
    t0 = g_now;
    expect(plat_app_disarm() == PLAT_E_BUSY, "D: a timed-out disarm answers PLAT_E_BUSY");
    expect(g_now - t0 >= 2000u && g_now - t0 < 2100u, "D: the wait is 2 s");
    expect(g_live && g_dq_n == 1u, "D: the arm stands until the late task runs");
    /* the late task of that call must not satisfy the next disarm */
    g_defer = 1;
    g_sleep_run = 1; /* the first sleep of the second wait runs the OLD queued task */
    t0 = g_now;
    expect(plat_app_disarm() == PLAT_E_BUSY, "D: the late task of the first disarm does not satisfy the second");
    expect(!g_live && g_dq_n == 2u, "D: the old task did its work; the second task is still queued");
    g_defer = 0;
    dq_run_one(); /* the second, now harmless */
    world();
    expect(plat_app_arm() == PLAT_OK, "D: arm (3)");
    expect(plat_app_disarm() == PLAT_OK, "D: the next disarm is clean again");
}

/* LF-7a (plan 1.3, review M7): a handle given up is first fetched and continued to the end, then closed, outside every lock */
static void t_release_runs(void)
{
    GDBContext *c;
    Handle h;
    /* the 15 s deadline release */
    world();
    catch_app();
    c = on_port();
    h = c->debug;
    plat_app_release();
    expect(runs(h), "R: the deadline release continues every event before the close");
    expect(g_lock == 0 && g_lock_viol == 0u, "R: no svc*Debug* call under the context lock (release)");
    /* a disarm with a process queued (still armed) */
    world();
    expect(plat_app_arm() == PLAT_OK, "R: arm");
    g_queued = 1;
    plat_app_disarm();
    h = g_next_h;
    expect(h != 0u && runs(h), "R: a disarm runs the queued process to the end before its handle is closed");
    expect(g_lock_viol == 0u && g_lock == 0, "R: no svc*Debug* call under the lock (disarm, queued)");
    /* a disarm of a caught, untaken context */
    world();
    catch_app();
    h = on_port()->debug;
    plat_app_disarm();
    expect(runs(h) && on_port() == NULL, "R: a disarm of a caught context continues it to the end");
    expect(g_lock_viol == 0u && g_lock == 0, "R: no svc*Debug* call under the lock (disarm, caught)");
    /* the late look */
    world();
    expect(plat_app_arm() == PLAT_OK, "R: arm (late)");
    plat_app_disarm();
    g_queued = 1;
    g_now += 1000u;
    plat_app_late();
    h = g_next_h;
    expect(h != 0u && runs(h), "R: the late run continues the process to the end");
#ifdef MCP_APP_CLOSE
    /* the close of a caught context */
    world();
    catch_app();
    h = on_port()->debug;
    g_run = TID;
    {
        int32_t ns, pm;
        uint16_t gone;
        expect(plat_app_close(TID, &ns, &pm, &gone) == PLAT_OK && runs(h), "R: the close continues a caught context to the end");
    }
    expect(g_lock_viol == 0u && g_lock == 0, "R: no svc*Debug* call under the lock (close)");
#endif
    /* a client's context: no svc*Debug* call at all */
    world();
    catch_app();
    c = on_port();
    c->flags |= GDB_FLAG_USED;
    plat_app_release();
    expect(g_dbg_calls == 0u && c->debug != 0, "R: a context a client is on is not touched");
}

#ifdef MCP_APP_CLOSE
/* LF-7a (plan 1.4, review M1/M2): the close is APT OrderToCloseApplication; no kill remains */
static void t_close_apt(void)
{
    int32_t ns = -1, pm = -1;
    uint16_t gone = 0;
    int rc;
    /* the app closes 300 ms after the order */
    world();
    g_run = TID;
    g_close_delay = 300u;
    rc = plat_app_close(TID, &ns, &pm, &gone);
    expect(rc == PLAT_OK && ns == 0 && pm == 0, "C: the order is accepted and the app goes: OK, NS 0, PM 0");
    expect(gone >= 300u && gone < 5000u, "C: gone_ms is the time to go, under 5 s");
    expect(g_apt_calls == 1u && g_apt_hdr == 0x00210000u && strcmp(g_apt_name, "APT:S") == 0, "C: 0x00210000 sent once, on APT:S");
    expect(g_last_srv == H_APT_S && g_ns3_calls == 0u && g_pm_term_calls == 0, "C: NS 0x3 never sent, PM TerminateTitle never called");
    /* APT:S absent: APT:A */
    world();
    g_run = TID;
    g_apt_s_absent = 1;
    rc = plat_app_close(TID, &ns, &pm, &gone);
    expect(rc == PLAT_OK && g_last_srv == H_APT_A && g_apt_hdr == 0x00210000u, "C: APT:S absent: the order goes to APT:A");
    /* APT refuses (no HOME in front) */
    world();
    g_run = TID;
    g_apt_refuse = (int)0xC8A0CFF0u;
    rc = plat_app_close(TID, &ns, &pm, &gone);
    expect(rc == (int)0xC8A0CFF0u && ns == (int32_t)0xC8A0CFF0u, "C: refused: the APT code comes back as the failure");
    expect(g_run == TID && g_ns3_calls == 0u && g_pm_term_calls == 0, "C: refused: the app is untouched, no kill");
    expect(g_now == 1000u, "C: refused: no poll");
    /* accepted, never gone */
    world();
    g_run = TID;
    g_close_delay = 0u;
    rc = plat_app_close(TID, &ns, &pm, &gone);
    expect(rc == PLAT_E_IO && gone == 5000u, "C: accepted, never gone: IO after 5 s");
    expect(g_now >= 6000u && g_now < 6200u && g_ns3_calls == 0u && g_pm_term_calls == 0, "C: the poll is 5 s and nothing is killed");
    expect(g_lock == 0, "C: lock balanced");
}

#endif

/* mode 2 (front): the words of APT StoreSysMenuArg, LoadSysMenuArg and NS RebootSystem */
static void t_front_words(void)
{
    uint8_t note[PLAT_APP_NOTE_LEN] = {3};
    expect(plat_app_note_store(note) == PLAT_OK, "note store");
    expect(g_sent[0] == 0x00370042u && g_sent[1] == 0x40u && g_sent[2] == 0x00100002u, "StoreSysMenuArg words");
    g_statics[0] = 0x1111u;
    g_statics[1] = 0x2222u;
    expect(plat_app_note_load(note) == PLAT_OK, "note load");
    expect(g_sent[0] == 0x00360040u && g_sent[1] == 0x40u && g_sent_static[0] == 0x00100002u, "LoadSysMenuArg words and receive buffer");
    expect(g_statics[0] == 0x1111u && g_statics[1] == 0x2222u, "the thread's receive buffers are put back");
    expect(note[0] == 0xAAu && note[0x3F] == 0xAAu, "a load that writes nothing reads as 0xAA");
    isN3DS = true;
    expect(plat_app_restart() == PLAT_E_IO && g_await_calls == 1u && g_await_asked, "restart asked, then awaited");
    expect(g_sent[0] == 0x00100180u && g_sent[1] == 0u && g_sent[6] == 6u, "RebootSystem words, New 3DS memory type");
    isN3DS = false;
    (void)plat_app_restart();
    expect(g_sent[6] == 0u, "RebootSystem, Old 3DS memory type");
}

int main(void)
{
    t_front_words();
    t_release_runs();
#ifdef MCP_APP_CLOSE
    t_close_apt();
#endif
    t_disarm_timeout();
    t_f2();
    t_f3();
    t_f4();
    t_f5();
    expect(g_pm_term_total + g_pm_term_calls == 0 && g_ns3_total + g_ns3_calls == 0u, "no kill is ever sent in any world: no NS 0x3, no PM TerminateTitle (LF-7a, LF-CLOSE)");
    expect(g_lock == 0, "lock balanced at the end");
    printf("test_app_glue: %lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}
