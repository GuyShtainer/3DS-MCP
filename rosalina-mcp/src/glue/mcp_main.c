/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* Start-up and stop of the link (PLAN 4.1, 3.3, 3.4, 4.4, 4.5). Mcp_Init (patch P3) runs in Rosalina's main() before the service
 * loop: it runs the self-check (svcGetSystemInfo only, no file), and unless the fork is inert it makes the lock, one event and
 * the thread mcp_work, and returns. McpMain_Boot then runs on mcp_work (it reads the SD): steps 1 to 4 of PLAN 4.1 (wait for the
 * services and HOME, the 5 s delay with the pad read the whole time, mcp.ini, the escape order, the boot marker). The page's A
 * (McpMain_RequestStart) starts the link at any time the state allows. Mcp_OnPreTerm (patch P5) tells mcp_net to stop and waits
 * for it a bounded time. Mcp_OnSleepQuery / Mcp_OnSleepDenied (patch P4) answer PTM's sleep query; Mcp_SaveSettingsGate (patch
 * P8) refuses Luma's "Save settings" in inert mode. */

#include <3ds.h>
#include <string.h>
#include "menu.h"
#include "MyThread.h"
#include "minisoc.h"
#include "utils.h"
#include "process_patches.h"
#include "input_redirection.h"
#include "gdb/server.h"
#include "mcp_glue.h"
#include "session.h"
#include "plat.h"
#include "ini.h"

extern GDBServer gdbServer; /* menus/debugger.c: running while the debugger is on */

#define WORK_STACK 0x4000u
#define PRETERM_WAIT_NS 2000000000ll
#define POLL_NS 250000000ll        /* the wait for the services and HOME (as Luma's menu thread does) */
#define PAD_POLL_NS 50000000ll     /* the pad is read every 50 ms for the whole 5 s delay (E3) */
#define PAD_KEYS 0xFFFu           /* HID_PAD (menu.h) reads the register: no hidInit needed; the 12 pad keys */
#define WAIT_POLLS_MAX 1200u      /* 5 min of 250 ms: HOME never came up, so no autostart (rule 2: a bound) */
#define INI_PATH "/luma/mcp/mcp.ini"
#define MARKER_PATH "/3ds-mcp/link/starting"
#define BASE_VERSION (((u32)MCP_LUMA_MAJOR << 24) | ((u32)MCP_LUMA_MINOR << 16)) /* SYSTEM_VERSION(13, 4, 0) */
#define BASE_COMMIT (((u32)MCP_LUMA_COMMIT0 << 24) | ((u32)MCP_LUMA_COMMIT1 << 16) | ((u32)MCP_LUMA_COMMIT2 << 8) | MCP_LUMA_COMMIT3)

static u8 CTR_ALIGN(8) g_work_stack[WORK_STACK];
static MyThread g_work_thread;
static Handle g_work_event;
static bool g_work_made;
static volatile u32 g_stop;
static volatile u32 g_start_req;
static volatile u32 g_state;
static volatile u32 g_code;
static volatile u32 g_clients;
static volatile u32 g_inert;       /* AutoSelf: 0 = fine; set once in Mcp_Init, never cleared */
static volatile u32 g_denied;      /* PTMNOTIFID_SLEEP_DENIED notifications seen */
static McpIni g_ini;
static AutoCfg g_cfg;
static u8 g_ini_buf[INI_MAX_FILE + 1u];
static bool g_marker_on;           /* mcp_work only */
static u32 g_marker_created_ms;
static u32 g_marker_up_ms;         /* 0 = the link is not up yet */
#ifdef MCP_DEBUG
static volatile u32 g_hold_req;
#endif

void McpMain_SetState(McpLinkState s, u32 code)
{
    g_code = code;
    g_state = (u32)s;
}

McpLinkState McpMain_State(u32 *code)
{
    if (code != NULL)
        *code = g_code;
    return (McpLinkState)g_state;
}

u32 McpMain_ClientCount(void)
{
    return g_clients;
}

void McpMain_SetClientCount(u32 n)
{
    g_clients = n;
}

bool McpMain_StopRequested(void)
{
    return g_stop != 0u || preTerminationRequested;
}

Handle McpMain_WorkEvent(void)
{
    return g_work_event;
}

#ifdef MCP_DEBUG
void McpMain_RequestHoldToggle(void)
{
    g_hold_req = 1u;
    if (g_work_event != 0)
        (void)svcSignalEvent(g_work_event);
}

bool McpMain_TakeHoldRequest(void)
{
    if (g_hold_req == 0u)
        return false;
    g_hold_req = 0u;
    return true;
}
#endif

bool McpMain_StartRequested(void)
{
    return g_start_req != 0u;
}

void McpMain_EndStart(void)
{
    g_start_req = 0u;
}

/* The states a start may be asked from. INI_DAMAGED is not one: the link stays off until the page's reset (M2-2) rewrites the
 * file (PLAN 8.2). INERT is not one: no MCP service runs (PLAN 3.4). */
bool McpMain_Startable(void)
{
    McpLinkState s = McpMain_State(NULL);
    return g_inert == 0u && (s == MCP_LINK_OFF || s == MCP_LINK_LOW_MEMORY || s == MCP_LINK_START_FAILED ||
                             s == MCP_LINK_SKIPPED || s == MCP_LINK_PAUSED);
}

/* The page's A. One start per request; the worker clears the request when the start ends (ok or failed), so a failed start
 * can be asked for again. Nothing here blocks. */
void McpMain_RequestStart(void)
{
    if (!g_work_made || g_start_req != 0u || !McpMain_Startable())
        return;
    g_start_req = 1u;
    McpMain_SetState(MCP_LINK_STARTING, 0);
    (void)svcSignalEvent(g_work_event); /* the wait has a timeout, so a refused signal only delays the start */
}

bool Mcp_IsInert(void)
{
    return g_inert != 0u;
}

const char *McpMain_InertWord(void)
{
    if (g_inert == (u32)AUTO_SELF_OLD3DS)
        return "Rosalina-MCP needs a New 3DS. Remove /luma/sysmodules/rosalina.cxi";
    if (g_inert != 0u)
        return "Rosalina-MCP does not match this Luma. Remove /luma/sysmodules/rosalina.cxi";
    return "";
}

/* Patch P8: Luma's "Save settings" rewrites config.ini in the format of the Luma this fork was built from; on any other Luma
 * that would write a wrong-format file (PLAN 3.4). */
Result Mcp_SaveSettingsGate(void)
{
    return g_inert == 0u ? 0 : MAKERESULT(RL_PERMANENT, RS_NOTSUPPORTED, RM_APPLICATION, RD_NOT_AUTHORIZED);
}

/* Patch P4, PLAN 4.5. Stock Rosalina denies every sleep query while miniSocEnabled (input, the debugger or any socket user).
 * This build keeps that rule exactly: the teardown handshake (steps 2 to 5: wake mcp_net, close the link's sockets, reply
 * "allow" only once miniSocEnabled is false) needs mcp_net's side, which arrives with M2-2. Until then a running link denies
 * sleep as in stock, and an inert, off or paused fork is stock. The core's hold-reason function and the state machine
 * (link_hold_mask, sleep_step) are the M2-2 handler's input; this handler runs on Rosalina's main thread and touches no file. */
void Mcp_OnSleepQuery(void)
{
    PTMSYSM_ReplyToSleepQuery(miniSocEnabled);
}

/* Patch P4: PTMNOTIFID_SLEEP_DENIED. Counted only (row H1b-4 records whether the notification came); step 4a's restart is M2-2. */
void Mcp_OnSleepDenied(void)
{
    g_denied++;
}

u32 McpMain_SleepDeniedCount(void)
{
    return g_denied;
}

/* PLAN 3.4. Any failure to read the answers counts as a mismatch: an unverified Luma is not trusted. */
static u32 run_selfcheck(void)
{
    s64 ver = 0, commit = 0, family = 0;
    if (R_FAILED(svcGetSystemInfo(&ver, 0x10000, 0)) || R_FAILED(svcGetSystemInfo(&commit, 0x10000, 1)) ||
        R_FAILED(svcGetSystemInfo(&family, 0x10000, 0x201)))
        return (u32)AUTO_SELF_VERSION;
    return (u32)auto_selfcheck((u32)ver, (u32)commit, family, BASE_VERSION, BASE_COMMIT);
}

void Mcp_Init(void)
{
    g_inert = run_selfcheck();
    if (g_inert != 0u)
    {
        McpMain_SetState(MCP_LINK_INERT, g_inert); /* no thread, no event, no lock: no MCP service runs */
        return;
    }
    McpMain_SetState(MCP_LINK_STARTING, 0); /* until McpMain_Boot has decided */
    McpPlat_Init();
    if (R_FAILED(svcCreateEvent(&g_work_event, RESET_ONESHOT)))
    {
        g_work_event = 0;
        McpMain_SetState(MCP_LINK_OFF, 0);
        return; /* the link stays off; Rosalina's own menus are untouched */
    }
    g_work_made = R_SUCCEEDED(MyThread_Create(&g_work_thread, McpWork_ThreadMain, g_work_stack, WORK_STACK,
                                              MCP_PRIO_WORK, MCP_CORE_SYS));
    if (!g_work_made)
        McpMain_SetState(MCP_LINK_OFF, 0);
    McpStream_StartThread();
}

/* ---- PLAN 4.1 steps 1 to 4, on mcp_work ---------------------------------------------------------------------------------- */

static bool services_ready(void)
{
    return isServiceUsable("ac:u") && isServiceUsable("hid:USER") && isServiceUsable("gsp::Gpu") &&
           isServiceUsable("gsp::Lcd") && isServiceUsable("cdc:CHK");
}

/* The HOME menu process ("menu") is in the process list. */
static bool home_up(void)
{
    Handle h = 0;
    if (R_FAILED(OpenProcessByName("menu", &h)))
        return false;
    (void)svcCloseHandle(h);
    return true;
}

/* Step 1. false = stopped, or the wait ran out (then no autostart). */
static bool wait_for_system(void)
{
    for (u32 i = 0; i < WAIT_POLLS_MAX; i++)
    {
        if (McpMain_StopRequested())
            return false;
        if (services_ready() && home_up())
            return true;
        (void)svcWaitSynchronization(g_work_event, POLL_NS); /* a timeout is the normal wake */
    }
    return false;
}

/* Step 2: 5 s, the pad read every 50 ms the whole time, and once more at the end (PLAN 3.3 E3). */
static bool start_delay(int *ly_seen)
{
    AutoDelay d;
    autodelay_init(&d, plat_now_ms());
    for (;;)
    {
        if (McpMain_StopRequested())
            return false;
        if (autodelay_step(&d, plat_now_ms(), HID_PAD & PAD_KEYS) != 0)
            break;
        svcSleepThread(PAD_POLL_NS);
    }
    *ly_seen = d.ly_seen;
    McpBoot_Log("pad_samples", (u32)d.samples, false);
    return true;
}

/* Reads /luma/mcp/mcp.ini by the rules of PLAN 8.2 into g_ini and g_cfg. Missing = the shipped defaults; present and unreadable
 * or not strict = damaged (everything off). Returns the outcome. */
static IniOutcome load_ini(void)
{
    PlatFile f;
    size_t got = 0;
    int rc = plat_fs_open(INI_PATH, PLAT_O_READ, &f);
    IniOutcome o;
    if (rc == PLAT_E_NOENT)
    {
        o = ini_load(NULL, 0, 0, &g_ini);
    }
    else if (rc != PLAT_OK)
    {
        o = ini_load(NULL, 0, 1, &g_ini); /* there but unreadable: damaged */
    }
    else
    {
        int rr = plat_fs_read(f, 0, g_ini_buf, sizeof g_ini_buf, &got);
        (void)plat_fs_close(f);
        o = (rr == PLAT_OK) ? ini_load(g_ini_buf, got, 1, &g_ini) : ini_load(NULL, 0, 1, &g_ini);
    }
    auto_cfg(&g_ini, MCP_FLOOR_DEFAULT, &g_cfg);
    return o;
}

const AutoCfg *McpMain_Cfg(void)
{
    return &g_cfg;
}

static bool marker_exists(void)
{
    PlatStat st;
    return plat_fs_stat(MARKER_PATH, &st) == PLAT_OK;
}

/* Deletes the marker; a file already gone counts. */
static bool marker_delete(void)
{
    int rc = plat_fs_delete(MARKER_PATH);
    return rc == PLAT_OK || rc == PLAT_E_NOENT;
}

static McpLinkState state_for(AutoWhy why)
{
    switch (why)
    {
        case AUTO_WHY_INI_DAMAGED: return MCP_LINK_INI_DAMAGED;
        case AUTO_WHY_LY: return MCP_LINK_SKIPPED;
        case AUTO_WHY_MARKER: return MCP_LINK_PAUSED;
        default: return MCP_LINK_OFF;
    }
}

/* Steps 3 and 4: read mcp.ini, apply the escape order, write the marker. */
static bool decide_and_mark(int ly_seen)
{
    AutoIn in;
    AutoWhy why;
    IniOutcome o = load_ini();
    int rc;
    PlatFile f;
    memset(&in, 0, sizeof in);
    in.inert = 0;
    in.ini = o;
    in.enabled = g_ini.enabled;
    in.ly_seen = ly_seen;
    in.marker_present = marker_exists();
    why = auto_decide(&in);
    McpBoot_Log("ini", (u32)o, false);
    McpBoot_Log("ly_seen", (u32)ly_seen, false);
    McpBoot_Log("marker_present", (u32)in.marker_present, false);
    McpBoot_Log("decision", (u32)why, false);
    if (why != AUTO_WHY_RUN)
    {
        McpMain_SetState(state_for(why), 0);
        return false;
    }
    rc = plat_fs_open(MARKER_PATH, PLAT_O_RDWR | PLAT_O_CREATE, &f);
    if (rc == PLAT_OK)
        rc = plat_fs_close(f);
    g_marker_created_ms = plat_now_ms(); /* after the create call returned: a slow SD cannot shorten the 10 s */
    McpBoot_Log("marker_create", (u32)rc, true);
    if (rc != PLAT_OK)
    {
        McpMain_SetState(MCP_LINK_START_FAILED, (u32)rc); /* no marker, no unprotected autostart */
        return false;
    }
    g_marker_on = true;
    g_marker_up_ms = 0;
    return true;
}

bool McpMain_Boot(void)
{
    int ly_seen = 0;
    McpBoot_MakeFolders();
    McpBoot_Reset();
    McpBoot_Log("work_start", 0, false);
    McpMain_SetState(MCP_LINK_STARTING, 0);
    if (!wait_for_system())
    {
        McpBoot_Log("wait_failed", 0, false);
        McpMain_SetState(MCP_LINK_OFF, 0);
        return false;
    }
    McpBoot_Log("system_up", 0, false);
    if (!start_delay(&ly_seen))
    {
        McpMain_SetState(MCP_LINK_OFF, 0);
        return false;
    }
    return decide_and_mark(ly_seen);
}

/* Before a start the page asked for: read mcp.ini again, and drop a marker left by a failed start (A = try again). When the
 * ini is damaged now, the state says so and the caller does not start. */
void McpMain_PrepareStart(void)
{
    if (load_ini() == INI_DAMAGED)
    {
        McpBoot_Log("page_start_ini_damaged", 0, false);
        McpMain_SetState(MCP_LINK_INI_DAMAGED, 0);
        return;
    }
    if (marker_exists() || g_marker_on)
    {
        McpBoot_Log("marker_cleared_by_A", marker_delete() ? 1u : 0u, false);
        g_marker_on = false;
    }
}

/* The start ended. ok: the marker's 10 s run from now (or from the create call, whichever is later). Failed: a start that
 * returns is not a hang; the marker goes at once. */
void McpMain_StartEnded(bool ok)
{
    u32 now = plat_now_ms();
    if (!g_marker_on)
        return;
    if (ok)
    {
        g_marker_up_ms = (now != 0u) ? now : 1u;
        McpBoot_Log("link_up", 0, false);
        return;
    }
    McpBoot_Log("marker_deleted_on_fail", marker_delete() ? 1u : 0u, false);
    g_marker_on = false;
}

void McpMain_MarkerTick(void)
{
    if (!g_marker_on || !auto_marker_due(g_marker_created_ms, g_marker_up_ms, plat_now_ms()))
        return;
    if (marker_delete())
    {
        g_marker_on = false;
        McpBoot_Log("marker_deleted", 0, false);
    }
}

/* PLAN 4.4: stop the stream, end the bulk job, close sockets, miniSocExit, free any arena. mcp_net does all of that
 * when it sees the stop flag; this waits for it up to two seconds and goes on either way (Luma is ending). */
void Mcp_OnPreTerm(void)
{
    if (g_inert != 0u)
        return; /* nothing was started */
    g_stop = 1u;
    if (g_work_event != 0)
        (void)svcSignalEvent(g_work_event);
    McpNet_Wake();
    (void)McpNet_Join(PRETERM_WAIT_NS);
    (void)McpStream_Join(PRETERM_WAIT_NS); /* N9: mcp_enc sees the stop within 5 ms */
}
