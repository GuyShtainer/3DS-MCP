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

#include "small.h"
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
#include "page.h"
#include "fsseq.h"
#include "cmd_fs.h"
#include "netctl.h"
#include "lists.h"
#include "mcp_swap.h"
#ifdef MCP_AUTO_UPDATE
#include "mcp_frozen.h"
/* AU3a: the frozen header copies the Luma base numbers so frozen code never includes session.h (which changes); the path is
 * compared by the host test */
_Static_assert(MCP_FROZEN_LUMA_MAJOR == MCP_LUMA_MAJOR, "frozen Luma major");
_Static_assert(MCP_FROZEN_LUMA_MINOR == MCP_LUMA_MINOR, "frozen Luma minor");
_Static_assert(MCP_FROZEN_LUMA_COMMIT0 == MCP_LUMA_COMMIT0, "frozen Luma commit 0");
_Static_assert(MCP_FROZEN_LUMA_COMMIT1 == MCP_LUMA_COMMIT1, "frozen Luma commit 1");
_Static_assert(MCP_FROZEN_LUMA_COMMIT2 == MCP_LUMA_COMMIT2, "frozen Luma commit 2");
_Static_assert(MCP_FROZEN_LUMA_COMMIT3 == MCP_LUMA_COMMIT3, "frozen Luma commit 3");
/* AU3b2: the four link-state numbers the frozen early file writes */
_Static_assert(MCP_FROZEN_LINK_OFF == MCP_LINK_OFF, "frozen link state OFF");
_Static_assert(MCP_FROZEN_LINK_STARTING == MCP_LINK_STARTING, "frozen link state STARTING");
_Static_assert(MCP_FROZEN_LINK_READY == MCP_LINK_READY, "frozen link state READY");
_Static_assert(MCP_FROZEN_LINK_INERT == MCP_LINK_INERT, "frozen link state INERT");
#endif

extern GDBServer gdbServer; /* menus/debugger.c: running while the debugger is on */

#define WORK_STACK 0x4000u
#define PRETERM_WAIT_NS 2000000000ll
#define POLL_NS 250000000ll        /* the wait for the services and HOME (as Luma's menu thread does) */
#define PAD_POLL_NS 50000000ll     /* the pad is read every 50 ms for the whole 5 s delay (E3) */
#define PAD_KEYS 0xFFFu           /* HID_PAD (menu.h) reads the register: no hidInit needed; the 12 pad keys */
#define WAIT_POLLS_MAX 1200u      /* 5 min of 250 ms: HOME never came up, so no autostart (rule 2: a bound) */
#define INI_PATH "/luma/mcp/mcp.ini"
#define GRANTS_PATH "/luma/mcp/grants.txt"
#define SLEEP_WAIT_MS 300u         /* PLAN 4.5 step 2: the handler waits at most this long for mcp_net */
#define ALLOWED_FALLBACK_MS 60000u /* PLAN 4.5 step 5: a wake notification that never came: the link starts again after this long */
#define BASE_VERSION (((u32)MCP_LUMA_MAJOR << 24) | ((u32)MCP_LUMA_MINOR << 16)) /* SYSTEM_VERSION(13, 4, 0) */
#define BASE_COMMIT (((u32)MCP_LUMA_COMMIT0 << 24) | ((u32)MCP_LUMA_COMMIT1 << 16) | ((u32)MCP_LUMA_COMMIT2 << 8) | MCP_LUMA_COMMIT3)

#ifdef MCP_AUTO_UPDATE
/* AU3b2: the words the frozen early file and mcp_trial.c own; the bodies below stay as they are */
#define g_work_event g_mcp_work_event
#define g_work_made g_mcp_work_made
#define g_stop g_mcp_stop
#define g_state g_mcp_state
#define g_code g_mcp_code
#define g_inert g_mcp_inert
#else
static u8 CTR_ALIGN(8) g_work_stack[WORK_STACK];
static MyThread g_work_thread;
static Handle g_work_event;
static bool g_work_made;
static volatile u32 g_stop;
static volatile u32 g_state;
static volatile u32 g_code;
static volatile u32 g_inert;       /* AutoSelf: 0 = fine; set once in Mcp_Init, never cleared */
#endif
static volatile u32 g_start_req;
static volatile u32 g_clients;
static volatile u32 g_denied;      /* PTMNOTIFID_SLEEP_DENIED notifications seen */
static McpIni g_ini;               /* mcp_work writes it (under plat_lock); the page reads a copy */
static GrantList g_grants;         /* the folders read from grants.txt at start-up (read-only here; the file layer owns changes, M6a) */
static volatile u32 g_req;         /* MCP_REQ_* bits, set by the page (atomic), taken by mcp_work */
static SleepState g_sleep;         /* PLAN 4.5; guarded by plat_lock */
static volatile u32 g_allowed_ms;  /* when the handler last answered "allow" (0 = never) */
static AutoCfg g_cfg;
static u8 g_ini_buf[INI_MAX_FILE + 1u];
static bool g_marker_on;           /* mcp_work only */
static u32 g_marker_created_ms;
static u32 g_marker_up_ms;         /* 0 = the link is not up yet */
#ifdef MCP_TOOL_HOLD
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

#ifdef MCP_TOOL_HOLD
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

/* Patch P4, PLAN 4.5. Stock Rosalina denies every sleep query while miniSocEnabled. This build keeps that rule for input and
 * the debugger and for the link's own hold reasons (link_hold_mask), and otherwise tears the link's sockets down within 300 ms
 * so a closed lid can sleep: step 1 here, step 2 and 3 on mcp_net (McpNet_Suspend), step 4 here. The machine itself is
 * sleep_step in session.c; this file feeds it the events and acts on its answers. An inert, off or paused fork has no soc in
 * use, so the machine answers "allow" exactly as stock does. */
static u32 hold_now(void)
{
    u32 m;
    plat_lock();
    m = link_hold_mask(&McpWork_Cmd()->link, plat_now_ms(), (inputRedirectionEnabled || gdbServer.super.running) ? 1 : 0);
    plat_unlock();
    return m;
}

static SleepOut sleep_run(SleepEvent ev, u32 hold)
{
    SleepIn in;
    SleepOut out;
    in.ev = ev;
    in.now_ms = plat_now_ms();
    in.hold_mask = hold;
    in.soc_enabled = miniSocEnabled ? 1 : 0;
    plat_lock();
    if (sleep_step(&g_sleep, &in, &out) != 0)
    {
        out.reply = SR_NONE;
        out.actions = 0;
    }
    plat_unlock();
    return out;
}

static void sleep_act(const SleepOut *out)
{
    if ((out->actions & SLA_START_LINK) != 0u)
        McpNet_Resume(NCR_SLEEP); /* steps 4a and 5: the link starts again (floor check, miniSocInit, listen) */
}

void Mcp_OnSleepQuery(void)
{
    SleepOut out;
#ifdef MCP_AUTO_UPDATE
    if (g_inert != 0u || !g_work_made || !g_mcp_check_done) /* AU3b2: before the trial check nothing of the link runs: the stock reply */
#else
    if (g_inert != 0u || !g_work_made)
#endif
    {
        PTMSYSM_ReplyToSleepQuery(miniSocEnabled);
        return;
    }
    out = sleep_run(SE_QUERY, hold_now());
    if ((out.actions & SLA_SIGNAL_NET) != 0u)
    {
        out = sleep_run(SE_NET_WOKE, hold_now()); /* step 3's check: a job that began since step 1 keeps the link up */
        if ((out.actions & SLA_TEARDOWN) != 0u)
        {
            McpNet_Suspend(NCR_SLEEP, 0u);
            (void)McpNet_WaitParked(SLEEP_WAIT_MS);
        }
        else if ((out.actions & SLA_STAY_UP) != 0u)
        {
            McpNet_Resume(NCR_SLEEP);
        }
        out = sleep_run(SE_STEP4, hold_now()); /* S2: step 3's recheck, now that the teardown is done */
    }
    if (out.reply == SR_ALLOW)
        g_allowed_ms = plat_now_ms() | 1u;
    sleep_act(&out);
    PTMSYSM_ReplyToSleepQuery(out.reply != SR_ALLOW); /* anything but a clear "allow" denies */
}

/* Patch P4: PTMNOTIFID_SLEEP_DENIED: step 4a. Counted too (row H1b-4 records whether the notification came). */
void Mcp_OnSleepDenied(void)
{
    SleepOut out;
    g_denied++;
#ifdef MCP_AUTO_UPDATE
    if (g_inert != 0u || !g_work_made || !g_mcp_check_done) /* AU3b2 */
#else
    if (g_inert != 0u || !g_work_made)
#endif
        return;
    out = sleep_run(SE_DENIED, 0u);
    sleep_act(&out);
}

/* Patch P4 (the third call of that patch): PTMNOTIFID_FULLY_AWAKE: step 5. */
void Mcp_OnWake(void)
{
    SleepOut out;
#ifdef MCP_AUTO_UPDATE
    if (g_inert != 0u || !g_work_made || !g_mcp_check_done) /* AU3b2 */
#else
    if (g_inert != 0u || !g_work_made)
#endif
        return;
    g_allowed_ms = 0u;
    out = sleep_run(SE_WAKE, 0u);
    sleep_act(&out);
}

/* mcp_work, every pass: the 10 s timer of step 4a. And the wake fallback: an "allow" followed by 60 s of this thread running
 * means the system did not sleep, or the wake notification was missed; either way the link starts again. */
void McpMain_SleepTick(void)
{
    SleepOut out;
    u32 t = g_allowed_ms;
    if (g_inert != 0u)
        return;
    out = sleep_run(SE_TICK, 0u);
    sleep_act(&out);
    if (t != 0u && (u32)(plat_now_ms() - t) >= ALLOWED_FALLBACK_MS)
    {
        g_allowed_ms = 0u;
        out = sleep_run(SE_WAKE, 0u);
        sleep_act(&out);
    }
}

u32 McpMain_SleepDeniedCount(void)
{
    return g_denied;
}

#ifndef MCP_AUTO_UPDATE /* AU3b2: with it, mcp_early.c holds these (frozen) and McpMain_Boot below is the unfrozen rest */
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
    McpArm_Init(); /* before the inert test: the menu's Stop takes P6's patch lock whether or not MCP runs */
    g_inert = run_selfcheck();
    if (g_inert != 0u)
    {
        McpMain_SetState(MCP_LINK_INERT, g_inert); /* no thread, no event, no lock: no MCP service runs */
        McpPage_SetInert(McpMain_InertWord());
        return;
    }
#ifdef MCP_OLD3DS_OK
    McpPage_SetInert("Rosalina-MCP mcp-0 (Old 3DS test build)"); /* MULTI-CONSOLE 5.1 item 4: the old set tells itself apart */
#endif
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
#endif /* MCP_AUTO_UPDATE */

/* Reads /luma/mcp/mcp.ini by the rules of PLAN 8.2 into g_ini and g_cfg. Missing = the shipped defaults; present and unreadable
 * or not strict = damaged (everything off). Returns the outcome. */
static IniOutcome load_ini(void)
{
    McpIni cur;
    PlatFile f;
    size_t got = 0;
    int rc = plat_fs_open(INI_PATH, PLAT_O_READ, &f);
    IniOutcome o;
    if (rc == PLAT_E_NOENT)
    {
        o = ini_load(NULL, 0, 0, &cur);
    }
    else if (rc != PLAT_OK)
    {
        o = ini_load(NULL, 0, 1, &cur); /* there but unreadable: damaged */
    }
    else
    {
        int rr = plat_fs_read(f, 0, g_ini_buf, sizeof g_ini_buf, &got);
        (void)plat_fs_close(f);
        o = (rr == PLAT_OK) ? ini_load(g_ini_buf, got, 1, &cur) : ini_load(NULL, 0, 1, &cur);
    }
    plat_lock();
    g_ini = cur;
    plat_unlock();
    auto_cfg(&cur, MCP_FLOOR_DEFAULT, &g_cfg);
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

static int ini_valid(const uint8_t *d, size_t n)
{
    McpIni t;
    return ini_load(d, n, 1, &t) == INI_WHOLE ? 0 : -1;
}

static int grants_valid(const uint8_t *d, size_t n)
{
    static GrantList t; /* mcp_work only; 4 KB kept off the stack */
    return grants_parse(d, n, &t) == 0 ? 0 : -1;
}

/* A write of mcp.ini or grants.txt that a power cut stopped: adopt the whole temp file, or drop it (fsseq.h). The page's
 * saves go through fsseq_list_replace, so a cut leaves one of the two. */
static void recover_lists(void)
{
    int a = fsseq_list_recover(INI_PATH, "end = 1", ini_valid, g_ini_buf, sizeof g_ini_buf);
    static uint8_t gbuf[LISTS_GRANTS_FILE_MAX + 1u];
    int b = fsseq_list_recover(GRANTS_PATH, "end = 1", grants_valid, gbuf, sizeof gbuf);
    McpBoot_Log("ini_recover", (u32)a, true);
    McpBoot_Log("grants_recover", (u32)b, true);
}

/* grants.txt into g_grants for the page's folder list (the file layer, M6a, loads its own copy through cmd_fs_grants_load).
 * Missing or damaged = an empty list. */
static void load_grants(void)
{
    static uint8_t gbuf[LISTS_GRANTS_FILE_MAX + 1u];
    static GrantList t;
    PlatFile f;
    size_t got = 0;
    memset(&t, 0, sizeof t);
    if (plat_fs_open(GRANTS_PATH, PLAT_O_READ, &f) == PLAT_OK)
    {
        int rr = plat_fs_read(f, 0, gbuf, sizeof gbuf, &got);
        (void)plat_fs_close(f);
        if (rr != PLAT_OK || grants_parse(gbuf, got, &t) != 0)
            memset(&t, 0, sizeof t);
    }
    plat_lock();
    g_grants = t;
    plat_unlock();
}

/* Steps 3 and 4: read mcp.ini, apply the escape order, write the marker. */
static bool decide_and_mark(int ly_seen)
{
    AutoIn in;
    AutoWhy why;
    IniOutcome o;
    recover_lists();
    o = load_ini();
    load_grants();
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
        McpPage_SetSkipped(why == AUTO_WHY_LY);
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

#ifdef MCP_AUTO_UPDATE
/* AU3b2: the title hand-off of the inert path (frozen.list: handoff). */
void Mcp_InertNotice(void)
{
    McpPage_SetInert(McpMain_InertWord());
}

/* AU3b2: the unfrozen start of the boot, run by Mcp_StartWork on the work thread after the trial check (AU3-READ ruling 2).
 * The frozen file did the waiting, the delay and the check; this logs what it saw, then does the escape order as before. */
bool McpMain_Boot(void)
{
    bool kept = false;
    int krc = 0;
    McpBoot_MakeFolders();
    if (marker_exists() || g_mcp_boot.rec_seen != 0u) /* the last start did not finish, or a trial record was on the card: keep its log (ruling 14) */
    {
        krc = McpBoot_KeepPrev();
        kept = true;
    }
    McpBoot_Reset();
    McpBoot_Log("work_start", 0, false);
    if (kept)
        McpBoot_Log("kept_prev_log", (u32)krc, true);
    McpBoot_Log("trial_act", g_mcp_boot.act, false);
    McpBoot_Log("trial_state", (u32)g_mcp_trial.state, false);
    McpBoot_Log("trial_thread", g_mcp_boot.thread_ok, false);
    McpBoot_Log("pad_samples", g_mcp_boot.samples, false);
    if (g_mcp_boot.sys_ok == 0u)
    {
        McpBoot_Log("wait_failed", 0, false);
        McpMain_SetState(MCP_LINK_OFF, 0);
        return false;
    }
    McpBoot_Log("system_up", 0, false);
    return decide_and_mark((int)g_mcp_boot.ly);
}
#else
bool McpMain_Boot(void)
{
    int ly_seen = 0;
    bool kept = false;
    int krc = 0;
    McpBoot_MakeFolders();
    if (marker_exists()) /* the last start did not finish: keep its log for the diagnosis */
    {
        krc = McpBoot_KeepPrev();
        kept = true;
    }
    McpBoot_Reset();
    McpBoot_Log("work_start", 0, false);
    if (kept)
        McpBoot_Log("kept_prev_log", (u32)krc, true);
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
#endif /* MCP_AUTO_UPDATE */

/* Before a start the page asked for: read mcp.ini again, and drop a marker left by a failed start (A = try again). When the
 * ini is damaged now, the state says so and the caller does not start. */
void McpMain_PrepareStart(void)
{
    McpPage_SetSkipped(false);
    recover_lists(); /* N10: a cut page save (mcp.ini.tmp) is adopted before the file is read, as at boot */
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

/* The start ended. ok: the net thread is up (the marker's 10 s count from READY, see MarkerTick). Failed: a start that
 * returns is not a hang; the marker goes at once. */
void McpMain_StartEnded(bool ok)
{
    if (!g_marker_on)
        return;
    if (ok)
    {
        McpBoot_Log("net_thread_up", 0, false);
        return;
    }
    McpBoot_Log("marker_deleted_on_fail", marker_delete() ? 1u : 0u, false);
    g_marker_on = false;
}

/* Deletes the marker for MarkerTick; the first failed delete is logged once, retries stay silent. */
static void marker_drop(u32 why)
{
    static bool failed_logged;
    int rc = plat_fs_delete(MARKER_PATH);
    if (rc == PLAT_OK || rc == PLAT_E_NOENT)
    {
        g_marker_on = false;
        if (why == 2u)
            McpBoot_Log("marker_deleted_low_memory", 0, false);
        else
            McpBoot_Log("marker_deleted", why, false); /* 0 = after READY, 1 = the cap */
    }
    else if (!failed_logged)
    {
        failed_logged = true;
        McpBoot_Log("marker_delete_failed", (u32)rc, true);
    }
}

#ifdef MCP_SELFTEST_BOOT
/* SELFTEST 1 (mcp_work, from boot_tick): this boot lets go of the marker, so it never deletes it. */
void McpMain_MarkerDisown(void)
{
    g_marker_on = false;
}
#endif

void McpMain_MarkerTick(void)
{
    McpLinkState st;
    u32 now;
    if (!g_marker_on)
        return;
    now = plat_now_ms();
    st = McpMain_State(NULL);
    if (g_marker_up_ms == 0u && st == MCP_LINK_READY)
    {
        g_marker_up_ms = (now != 0u) ? now : 1u;
        McpBoot_Log("link_ready", 0, false);
    }
    if (st == MCP_LINK_LOW_MEMORY)
    {
        marker_drop(2u);
        return;
    }
    switch (auto_marker_act(g_marker_created_ms, g_marker_up_ms, now))
    {
        case AUTO_MARK_DELETE_UP: marker_drop(0u); break;
        case AUTO_MARK_DELETE_CAP: marker_drop(1u); break;
        default: break;
    }
}

/* ---- the page's settings (PLAN 8.1, 8.2): the page sets a bit, mcp_work writes the file and acts ------------------------------ */

void McpMain_GetIni(McpIni *out)
{
    if (out == NULL)
        return;
    plat_lock();
    *out = g_ini;
    plat_unlock();
}

const GrantList *McpMain_Grants(void)
{
    return &g_grants; /* the file layer (M6a) keeps its own copy in CmdFs.gl; it must call load_grants' twin when GRANT_ADD or GRANT_REVOKE changes the file */
}

bool McpMain_LinkRunning(void)
{
    switch (McpMain_State(NULL))
    {
        case MCP_LINK_STARTING:
        case MCP_LINK_SETTLING:
        case MCP_LINK_WAIT_WIFI:
        case MCP_LINK_LISTEN_FAILED:
        case MCP_LINK_READY:
        case MCP_LINK_RELEASED:
        case MCP_LINK_RADIO_OFF:
            return true;
        default:
            return false;
    }
}

static u32 g_upd_sha4; /* S2: the 4 SHA bytes the page showed, stored before the request bit is set */

void McpMain_RequestUpdate(u32 req, const u8 sha4[4])
{
    u32 v;
    memcpy(&v, sha4, 4u);
    __atomic_store_n(&g_upd_sha4, v, __ATOMIC_SEQ_CST);
    McpMain_Request(req);
}

void McpMain_Request(u32 req)
{
    if (!g_work_made || g_inert != 0u || req == 0u)
        return;
    if (req == MCP_REQ_ENABLE && McpMain_Startable())
        McpMain_SetState(MCP_LINK_STARTING, 0); /* the page shows it at once; a second press finds the link not startable */
    (void)__atomic_fetch_or(&g_req, req, __ATOMIC_SEQ_CST);
    (void)svcSignalEvent(g_work_event);
}

#ifdef MCP_AUTO_UPDATE
bool McpMain_AutoOn(void)
{
    return g_ini.auto_update != 0u; /* only mcp_work writes g_ini, and only it calls this: no lock */
}

bool McpMain_MarkerOn(void)
{
    return g_marker_on;
}
#endif

/* Writes tmp as /luma/mcp/mcp.ini through the two-file replace; on success it becomes the running copy. 0 = saved. */
static int save_ini(const McpIni *tmp)
{
    size_t n = 0;
    int rc;
    if (ini_format(tmp, (char *)g_ini_buf, sizeof g_ini_buf, &n) != 0)
        return PLAT_E_INVAL;
    rc = fsseq_list_replace(INI_PATH, g_ini_buf, n, "end = 1");
    if (rc == 0)
    {
        plat_lock();
        g_ini = *tmp;
        plat_unlock();
        auto_cfg(tmp, MCP_FLOOR_DEFAULT, &g_cfg);
#ifdef MCP_AUTO_UPDATE
        cmd_fs_set_trial_auto(McpWork_Cmd(), tmp->auto_update); /* AU3c: STATUS shows the bit at once, whoever saved */
#endif
    }
    return rc;
}

/* The running link takes a changed allow-set at once (PLAN 8.1: SELECT "saves"); everything else in the ini needs a restart. */
static void apply_live(void)
{
    CmdCtx *c = McpWork_Cmd();
    plat_lock();
    c->perm_bits = g_cfg.perm_bits;
    c->delete_setting = g_cfg.delete_setting;
#ifdef MCP_LAUNCH
    c->launch_setting = g_cfg.launch_setting;
#endif
    plat_unlock();
    cmd_fs_set_allow_write(c, (g_cfg.perm_bits & 1u) != 0u); /* B1: the setter takes the lock itself; a preset with writes off stops a running link's writes */
}

static void req_reset(void)
{
    McpIni d;
    static const char empty[] = "end = 1\n";
    int rc;
    ini_defaults(&d);
    rc = save_ini(&d);
    McpBoot_Log("reset_ini", (u32)rc, true);
    if (rc != 0)
        return; /* the file is still damaged and the page still says so */
    rc = fsseq_list_replace(GRANTS_PATH, (const uint8_t *)empty, sizeof empty - 1u, "end = 1");
    McpBoot_Log("reset_grants", (u32)rc, true);
    plat_lock();
    memset(&g_grants, 0, sizeof g_grants);
    plat_unlock();
    McpMain_SetState(MCP_LINK_OFF, 0);
}

void McpMain_ServeRequests(void)
{
    u32 r = __atomic_exchange_n(&g_req, 0u, __ATOMIC_SEQ_CST);
    McpIni t;
    if (r == 0u)
        return;
    if ((r & MCP_REQ_RESET) != 0u)
        req_reset();
#ifdef MCP_AUTO_UPDATE
    if ((r & (MCP_REQ_TRIAL_KEEP | MCP_REQ_TRIAL_BACK)) != 0u)
        McpWork_TrialRequest((r & MCP_REQ_TRIAL_KEEP) != 0u);
    if ((r & (MCP_REQ_PRESET | MCP_REQ_AUTO)) != 0u && McpMain_State(NULL) != MCP_LINK_INI_DAMAGED)
    {
        bool narrow = (r & MCP_REQ_NARROW) != 0u; /* judged again here: an earlier press may have changed the file since the page looked */
        McpMain_GetIni(&t);
        if ((r & MCP_REQ_AUTO) != 0u)
            t.auto_update = (t.auto_update == 0u && !narrow) ? 1u : 0u;
        if ((r & MCP_REQ_PRESET) != 0u && !(narrow && page_preset_widens(&t)))
            page_preset_next(&t);
        if (save_ini(&t) == 0)
            apply_live();
    }
#else
    if ((r & MCP_REQ_PRESET) != 0u && McpMain_State(NULL) != MCP_LINK_INI_DAMAGED)
    {
        McpMain_GetIni(&t);
        page_preset_next(&t);
        if (save_ini(&t) == 0)
            apply_live();
    }
#endif
    if ((r & MCP_REQ_FORGET) != 0u)
        McpBoot_Log("key_forget", (u32)McpPlat_KeyForget(), true);
    if ((r & (MCP_REQ_UPDATE_DISCARD | MCP_REQ_UPDATE_USE)) != 0u)
    {
        u32 v = __atomic_load_n(&g_upd_sha4, __ATOMIC_SEQ_CST);
        u8 sha4[4];
        memcpy(sha4, &v, 4u);
        if ((r & MCP_REQ_UPDATE_DISCARD) != 0u)
            cmd_update_discard(McpWork_Cmd(), sha4); /* M6d: only the page's X sets it; S2: only for the file it showed */
        if ((r & MCP_REQ_UPDATE_USE) != 0u)
        {
            if (McpMain_SwapBegin()) /* UPD-SWAP: false = the console is going off; the staged file stays for the next start */
            {
                cmd_update_use(McpWork_Cmd(), sha4); /* M6d: the swap; the next boot loads the new module */
                McpMain_SwapEnd();
            }
        }
    }
    if ((r & MCP_REQ_DISABLE) != 0u)
    {
        McpMain_GetIni(&t);
        t.enabled = 0;
        McpBoot_Log("disable_save", (u32)save_ini(&t), true); /* the link stops either way */
        McpArm_DisarmAll(false); /* PLAN 4.4: what the link armed stops before its sockets close (this thread may wait) */
        McpNet_StopLink();
    }
    if ((r & MCP_REQ_ENABLE) != 0u)
    {
        McpMain_GetIni(&t);
        t.enabled = 1;
        if (save_ini(&t) != 0)
            McpMain_SetState(MCP_LINK_START_FAILED, (u32)PLAT_E_IO);
        else if (McpMain_Startable() || (McpMain_State(NULL) == MCP_LINK_STARTING && !McpNet_Running()))
            g_start_req = 1u; /* the loop starts it after this call: McpMain_PrepareStart reads the file just written */
        else
            McpBoot_Log("enable_saved_running", 0, false); /* B1: the link runs already (debug start with enabled 0): only the file changed */
    }
}

void McpSwap_Nap(void)
{
    svcSleepThread(10000000ll);
}

bool McpMain_SwapBegin(void)
{
    return McpSwap_Begin(&g_stop);
}

void McpMain_SwapEnd(void)
{
    McpSwap_End();
}

#include "mcp_preterm.inc" /* Mcp_OnPreTerm and, with the switch, gap_wait: in their own file so the host test compiles them alone (AU3b2) */
