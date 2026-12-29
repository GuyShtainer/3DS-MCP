/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* mcp_work (PLAN 2.3, 4.1): the one thread that touches the SD for the link. It waits for the page's start, settles what
 * a power cut left (epoch, journal, file sequences), starts the command layer and mcp_net, then runs the command worker
 * (cmd_worker_step) until Luma ends. It never blocks mcp_net: the two meet only in the core, under plat_lock. */

#include "small.h"
#include <3ds.h>
#include <string.h>
#include "MyThread.h"
#include "mcp_glue.h"
#include "plat.h"
#include "cmd.h"
#include "cmd_title.h"
#ifdef MCP_LAUNCH
#include "cmd_app.h"
#endif
#include "journal.h"
#include "fsseq.h"
#include "cmd_fs.h"
#include "lists.h"
#include "rngfb.h"
#include "autostart.h"
#ifdef MCP_AUTO_UPDATE
#include "mcp_frozen.h"
#endif

#define IDLE_WAIT_NS 250000000ll
#define BUSY_WAIT_NS 20000000ll
#define EPOCH_PATH "/3ds-mcp/link/epoch"
#define EPOCH_TMP "/3ds-mcp/link/epoch.tmp"
#define EPOCH_READ_MAX (LISTS_EPOCH_FILE_MAX + 1u)

static CmdCtx g_cmd;
#ifdef MCP_TITLES
static CmdTitle g_title; /* M7-1: the install and delete state (cmd_title.c) */
#endif
static Journal g_journal;
static CmdFs g_fs; /* static: about 30 KB, and this thread's stack is small */
static bool g_started;
static bool g_stopping;    /* M2-2 S1: mcp_net ended with a job still running: the worker steps it on, with no session */
static uint32_t g_stop_ms; /* plat_now_ms() when g_stopping began */
#define STOP_GRACE_MS 5000u /* a job that has not ended this long after the link did is cancelled */

CmdCtx *McpWork_Cmd(void)
{
    return &g_cmd;
}

/* Reads the epoch. Missing or damaged = no record (boot 1, a fresh pool). */
static bool epoch_read(EpochRec *rec)
{
    uint8_t buf[EPOCH_READ_MAX];
    size_t got = 0;
    PlatFile f;
    bool have = false;
    memset(rec, 0, sizeof *rec);
    if (plat_fs_open(EPOCH_PATH, PLAT_O_READ, &f) == PLAT_OK)
    {
        int rc = plat_fs_read(f, 0, buf, sizeof buf, &got);
        (void)plat_fs_close(f);
        have = rc == PLAT_OK && epoch_parse(buf, got, rec) == 0;
    }
    if (!have)
        memset(rec, 0, sizeof *rec);
    return have;
}

/* Writes the next boot's number and a refreshed pool (PLAN 9.1: the pool is new every boot, from the old pool and fresh
 * bytes, so two boots never start from the same state even when PS is down). Returns the new boot count in *boot. */
static int epoch_write(EpochRec *rec, bool have, uint32_t *boot)
{
    char out[LISTS_EPOCH_FILE_MAX + 4u];
    uint8_t extra[20];
    uint8_t next[RNG_POOL_LEN];
    size_t wrote = 0;
    PlatFile f;
    int rc;
    uint32_t t = plat_now_ms();
    if (!have && plat_random(rec->pool, sizeof rec->pool) != PLAT_OK)
        return PLAT_E_IO;
    if (plat_random(extra, 16u) != PLAT_OK)
        memset(extra, 0, 16u); /* the old pool and the clock still change the next pool */
    memcpy(extra + 16, &t, 4u);
    if (rng_next_pool(rec->pool, extra, sizeof extra, next) != 0)
        return PLAT_E_IO;
    memcpy(rec->pool, next, sizeof next);
    memset(next, 0, sizeof next);
    rec->boot_count++; /* the parser keeps it under 0xFFFFFFFF */
    if (epoch_format(rec, out, sizeof out, &wrote) != 0)
        return PLAT_E_IO;
    (void)plat_fs_delete(EPOCH_TMP);
    rc = plat_fs_open(EPOCH_TMP, PLAT_O_RDWR | PLAT_O_CREATE, &f);
    if (rc != PLAT_OK)
        return rc;
    rc = plat_fs_write(f, 0, out, wrote);
    if (rc == PLAT_OK)
        rc = plat_fs_flush(f);
    {
        int rc2 = plat_fs_close(f);
        if (rc == PLAT_OK)
            rc = rc2;
    }
    if (rc == PLAT_OK)
    {
        (void)plat_fs_delete(EPOCH_PATH);
        rc = plat_fs_rename(EPOCH_TMP, EPOCH_PATH);
    }
    if (rc == PLAT_OK)
        *boot = rec->boot_count;
    return rc;
}

/* n5 (PLAN 12.1 M2-1), MCP_DEBUG only: the time of each cmd_sd_free_poll that read the card goes to boot.log: the first call
 * after each link start ("sd_free first"), and the slowest of each minute ("sd_free slowest-60s"). A release build calls
 * cmd_sd_free_poll plainly and builds none of this. */
#ifdef MCP_DEBUG
#define SDPOLL_WINDOW_MS 60000u

static bool g_sdpoll_first; /* the next card-reading poll is the first after a link start */
static bool g_sdpoll_seen;  /* the current minute has a call in it */
static uint32_t g_sdpoll_win_ms;
static uint32_t g_sdpoll_worst_ms;

/* One poll of the SD-free reading, timed. A poll that did not read the card (cmd_sd_free_poll returns 0) is not timed. */
static void sd_free_poll_timed(void)
{
    uint32_t t0 = plat_now_ms();
    uint32_t dt, now;
    if (cmd_sd_free_poll(&g_cmd) == 0)
        return;
    now = plat_now_ms();
    dt = now - t0;
    if (g_sdpoll_first)
    {
        g_sdpoll_first = false;
        McpBoot_Log("sd_free_first_ms", dt, false);
        g_sdpoll_win_ms = now;
        g_sdpoll_seen = false;
        g_sdpoll_worst_ms = 0;
        return;
    }
    if (!g_sdpoll_seen)
    {
        g_sdpoll_seen = true;
        g_sdpoll_win_ms = now;
        g_sdpoll_worst_ms = 0;
    }
    if (dt > g_sdpoll_worst_ms)
        g_sdpoll_worst_ms = dt;
    if (now - g_sdpoll_win_ms >= SDPOLL_WINDOW_MS)
    {
        McpBoot_Log("sd_free_slowest_60s_ms", g_sdpoll_worst_ms, false);
        g_sdpoll_seen = false;
    }
}
#define SD_FREE_POLL() sd_free_poll_timed()
#else
#define SD_FREE_POLL() ((void)cmd_sd_free_poll(&g_cmd))
#endif
#ifdef MCP_LAUNCH
#define TITLE_POLL() ((void)cmd_title_poll(&g_cmd, 0)) /* LF-2B F1: STATUS byte 94, beside the SD free reading */
#else
#define TITLE_POLL() ((void)0)
#endif

static void start_fail(int code)
{
    McpMain_SetState(MCP_LINK_START_FAILED, (u32)code);
}

/* m2: asked by fsseq_module_swap directly before its first rename: 1 = the console is going off (Begin says no again) */
int fsseq_stop_now(void)
{
    return McpMain_SwapBegin() ? 0 : 1;
}

#ifdef MCP_AUTO_UPDATE
/* ---- AU3c: the trial as the page and STATUS see it. All of it runs on this thread: a look or an action may hold the trial lock over a
 * whole-file hash, so neither the page nor the net thread may wait for it. Around each long hold the busy flag is on (STATUS then
 * answers state 7 and dispatch BUSY); it is a plain on/off flag that apply uses too, so it is never nested. ---- */
#define SEEN_TRIAL 0x7Fu /* state, stuck code, a record exists; bit 7 = this boot's marker is there */
static PageTrial g_snap;      /* guarded by plat_lock; zero until the first look */
static u32 g_seen = ~0u;      /* what the last look saw; ~0 = look again, hash included */

void McpWork_TrialSnap(PageTrial *o)
{
    plat_lock();
    *o = g_snap;
    plat_unlock();
}

static bool file_there(const char *path)
{
    PlatStat st;
    return plat_fs_stat(path, &st) == PLAT_OK;
}

static bool good_copy(const char *path, const uint8_t want4[4])
{
    uint8_t h[32];
    int rc;
    TrialFs_Lock();
    rc = TrialFs_Hash(path, h);
    TrialFs_Unlock();
    return rc == 0 && memcmp(h, want4, 4u) == 0;
}

/* Hashes only when the trial itself moved to a state where go back is possible, never once a second; without an open trial it takes no
 * lock and does nothing. note stays until the trial moves again. */
static void trial_look(u8 note)
{
    static bool good;
    static u8 kept_note;
    static u32 last;
    uint8_t st[TRIAL_STATUS_LEN];
    PageTrial s;
    u32 now = (u32)g_mcp_trial.state | ((u32)g_mcp_trial.stuck << 3) | (g_mcp_trial.trial_open != 0 ? 0x40u : 0u) | (McpMain_MarkerOn() ? 0x80u : 0u);
    u32 moved = now ^ g_seen;
    if (moved == 0u && (!g_snap.open || (u32)(plat_now_ms() - last) < 1000u))
        return;
    trial_status_fill(&g_mcp_trial, McpFrozen_NowMs(), 0, 0, 0, st);
    page_trial_view(st, g_mcp_trial.rec.verdict, trial_is_open(&g_mcp_trial), &s);
    if (moved != 0u)
        cmd_fs_set_trial_flags(&g_cmd, file_there(MARKER_PATH), file_there(TRIAL_PATH_BAD));
    if ((moved & SEEN_TRIAL) != 0u)
    {
        kept_note = note;
        good = false;
        if (s.back_ok)
        {
            cmd_fs_set_trial_busy(&g_cmd, 1);
            good = good_copy(TRIAL_PATH_BAK, st + 8) || good_copy(TRIAL_PATH_NEW, st + 8); /* the rollback takes either */
            cmd_fs_set_trial_busy(&g_cmd, 0);
        }
    }
    s.back_ok = s.back_ok && good;
    if (s.note == 0u && s.open && s.state != TRIAL_STUCK) /* a stuck trial's reason is never hidden */
        s.note = kept_note;
    plat_lock();
    g_snap = s;
    plat_unlock();
    g_seen = now;
    last = plat_now_ms();
}

/* The page's A (keep) or X (go back) in trial mode, from McpMain_ServeRequests. */
void McpWork_TrialRequest(bool keep)
{
    u32 rc;
    bool ok;
    cmd_fs_set_trial_busy(&g_cmd, 1);
    if (keep)
    {
        rc = (u32)trial_page_keep(&g_mcp_trial);
        ok = rc == (u32)TRIAL_R_OK;
    }
    else
    {
        rc = (u32)trial_page_go_back(&g_mcp_trial, McpFrozen_NowMs());
        ok = rc == (u32)TRIAL_ACT_REBOOT_ASK;
    }
    cmd_fs_set_trial_busy(&g_cmd, 0);
    McpBoot_Log(keep ? "trial_keep" : "trial_back", rc, false);
    g_seen = ~0u;
    trial_look(ok ? 0u : PAGE_NOTE_CARD); /* page_trial_view's "the old module is back" goes before this note */
    if (ok && !keep)
        __atomic_store_n(&g_mcp_ask_now, 1u, __ATOMIC_SEQ_CST); /* last: the frozen thread restarts the console, nothing else does */
}
#endif

/* PLAN 4.1 steps 5 to 7. Returns true when the link is started. */
static bool start_link(bool from_page)
{
    FsSeqReport rep;
    EpochRec erec;
    uint32_t boot = 0;
    const AutoCfg *cfg;
    int rc, jit = 0, rsrc;
    bool have;
    if (McpNet_Running())
    {
        McpBoot_Log("start_refused_running", 0, false); /* B1: never a second start over a live link; g_started and g_cmd stay as they are */
        return false;
    }
    g_started = false; /* the worker must not run on a half-made command layer */
    g_stopping = false;
    if (from_page)
    {
        McpMain_PrepareStart();
        if (McpMain_State(NULL) == MCP_LINK_INI_DAMAGED)
            return false;
    }
    cfg = McpMain_Cfg();
    McpMem_SetFloor(cfg->floor_bytes);
    if (!McpMem_SocFloorOk())
    {
        McpBoot_Log("low_memory", 0, false);
        McpMain_SetState(MCP_LINK_LOW_MEMORY, 0);
        return false;
    }
    McpMain_SetState(MCP_LINK_SETTLING, 0);
    McpBoot_MakeFolders();
    (void)McpPlat_LoadKey(); /* NOENT = not paired, IO = damaged: the core answers by what plat_key_read says */
    McpBoot_Log("key_loaded", 0, false);
    have = epoch_read(&erec);
#ifdef MCP_SELFTEST_BOOT
    {
        PlatStat fst; /* SELFTEST 3: the file present = skip ps:ps at this start (H1b-3's two reboots) */
        bool forced = plat_fs_stat(MCP_RNG_FB_PATH, &fst) == PLAT_OK;
        McpPlat_ForceFallback(forced ? 1 : 0);
        if (forced)
            McpBoot_Log("rng_fallback_forced", 1, false);
    }
#endif
    rsrc = McpPlat_RandomPrime(erec.pool, &jit);
    McpBoot_Log("random_source", (u32)(rsrc < 0 ? 2 : rsrc), false);
    if (rsrc == 1)
        McpBoot_Log("jitter_plausible", (u32)jit, false);
    rc = epoch_write(&erec, have, &boot);
    memset(&erec, 0, sizeof erec);
    McpBoot_Log("epoch", (u32)rc, true);
    if (rc != PLAT_OK)
    {
        start_fail(rc);
        return false;
    }
    McpBoot_SetBoot(boot);
    McpBoot_Log("boot_count", boot, false);
#ifdef MCP_RADIO
    u32 radio_first = McpPlat_RadioBoot(boot); /* a radio note of an earlier boot, or an off still in force: the network starts held (WO-2) */
    CmdRadio radio_keep = g_cmd.radio;          /* R2b: a `done` line the last link still owes survives this start's wipe of g_cmd */
#endif
    memset(&g_journal, 0, sizeof g_journal);
    (void)journal_load(&g_journal, boot);
    memset(&rep, 0, sizeof rep);
#ifdef MCP_AUTO_UPDATE
    fsseq_set_trial(&g_mcp_trial); /* AU3c: before the recovery and cmd_update_stale, the two calls that would move or delete module files under an open trial */
#endif
    if (McpMain_SwapBegin()) /* UPD-SWAP: false = the console is going off; the journal stays and the next start recovers */
    {
        (void)fsseq_recover(&g_journal, plat_clock_secs2000(), &rep); /* what it leaves undone it reports for the next start */
        McpMain_SwapEnd();
        cmd_update_stale(); /* M6d: a .new left over is never offered: deleted (only while the module is there; m5: never when recovery was refused) */
    }
    McpBoot_Log("recover", 0, false);
    if (!McpStream_WaitIdle()) /* S1: mcp_enc may still be in a pass of the last link: wiping under it would crash it */
    {
        McpBoot_Log("enc_busy", 0, false);
        start_fail(-1);
        return false;
    }
    memset(&g_cmd, 0, sizeof g_cmd);
    cmd_init(&g_cmd, boot, journal_current_line(&g_journal), McpMem_Floor(), plat_now_ms());
#ifdef MCP_RADIO
    g_cmd.radio = radio_keep;
    cmd_radio_init(&g_cmd);
#endif
    g_cmd.journal = &g_journal;
    cmd_fs_attach(&g_cmd, &g_fs, cfg->perm_bits); /* B0: every link start; job arena taken per job, allow_write = mcp.ini perm bit 0 */
#ifdef MCP_AUTO_UPDATE
    cmd_fs_set_trial(&g_cmd, &g_mcp_trial, McpMain_AutoOn()); /* AU3c: at every link start, because g_cmd was wiped above; never trial_init here */
    g_seen = ~0u;
    trial_look(0u); /* the wiped flags again, and the hash while no net thread runs that could wait for it */
#endif
#ifdef MCP_TITLES
    cmd_title_init(&g_cmd, &g_title);
    {
        static McpIni ini; /* static: the protect list is 16 ids, and this thread's stack is small */
        McpMain_GetIni(&ini);
        cmd_title_set_protect(&g_cmd, ini.protect, ini.protect_count);
    }
#endif
#ifdef MCP_LAUNCH
    cmd_app_init(&g_cmd); /* capability bit 15 from plat_app_available: ns:s opens now (LAUNCH-FIX-PLAN 4.1) */
#endif
#ifdef MCP_ARM
    g_cmd.caps_extra |= CMD_CAP_ARM; /* ARM and DISARM (M5-1): mcp_arm.c is in this build */
#endif
#ifdef MCP_LOSSLESS
    g_cmd.caps_extra |= CMD_CAP_LOSSLESS; /* SHOT format 2 (S2-1): the encoder is in this build */
#endif
    if (McpStream_Attach(&g_cmd) != 0)
    {
        start_fail(-1);
        return false;
    }
    g_cmd.auto_worker = 0; /* this thread is the worker */
    g_cmd.held_cap = cfg->held_cap_bytes; /* PLAN 2.4: 0 = no cap beyond the floor; the ledger in mcp_mem.c applies it */
    g_cmd.perm_bits = cfg->perm_bits;
    g_cmd.delete_setting = cfg->delete_setting;
#ifdef MCP_LAUNCH
    g_cmd.launch_setting = cfg->launch_setting;
#endif
    McpMem_SetHeldCap(g_cmd.held_cap);
    g_cmd.held_total = McpMem_HeldTotal; /* the timing record's held_at_take */
#ifdef MCP_SELFTEST_TIMING
    g_cmd.burst_take = McpMem_BurstTake; /* SELFTEST 9 (a release build leaves them NULL: UNSUPPORTED until the burst tool) */
    g_cmd.burst_give = McpMem_BurstGive;
#endif
#if defined(MCP_SELFTEST_RADIO) || defined(MCP_SELFTEST_BOOT)
    g_cmd.selftest_glue = McpPlat_RunSelftestGlue; /* SELFTEST 4 wireless_off N (PLAN 4.6); other builds answer UNSUPPORTED */
#endif
#ifdef MCP_TITLES
    (void)cmd_title_boot(&g_cmd); /* PLAN 7.2: remove what a cut install left, before any command is taken */
    if (g_title.boot_lost != 0u)
        McpBoot_Log("title_lost", g_title.boot_lost, false); /* ops past the 8 boot slots stay uncleaned (N-C) */
#endif
    McpMain_SetState(MCP_LINK_WAIT_WIFI, 0); /* mcp_net takes the word from here */
    {
#ifdef MCP_RADIO
        Result r = McpNet_Start(cfg->port, radio_first);
#else
        Result r = McpNet_Start(cfg->port, 0u);
#endif
        McpBoot_Log("net_start", (u32)r, true);
        if (R_FAILED(r))
        {
            start_fail((int)r);
            return false;
        }
    }
#ifdef MCP_DEBUG
    g_sdpoll_first = true;
    g_sdpoll_seen = false;
#endif
    g_started = true;
    return true;
}

/* STATUS bytes 72 and 73, by ptm:u (other programs may hold it too). The core says when; never while the menu is open. */
static void battery_poll(void)
{
    u8 level = 0u, charging = 0u;
    bool ok = false;
    if (!cmd_battery_due(&g_cmd))
        return;
    if (R_SUCCEEDED(ptmuInit()))
    {
        ok = R_SUCCEEDED(PTMU_GetBatteryLevel(&level)) && R_SUCCEEDED(PTMU_GetBatteryChargeState(&charging));
        ptmuExit();
    }
    cmd_battery_store(&g_cmd, ok, level, charging);
}

/* S1: one round of the end of a link that left a job running. The job ends by itself (a file job sees no owner and stops) or, after
 * STOP_GRACE_MS, is cancelled: every handle closed, its journal sequence `cancel`. Then the arena is given and the worker rests. */
static void stop_check(void)
{
    bool late = (uint32_t)(plat_now_ms() - g_stop_ms) >= STOP_GRACE_MS;
    if (cmd_work_busy(&g_cmd) && !late)
        return;
    if (late && cmd_work_busy(&g_cmd))
        cmd_work_cancel(&g_cmd);
    McpBoot_Log("job_finished_after_stop", late ? 1u : 0u, false);
    McpNet_JobArenaGiven();
    McpMem_Give(MCP_ARENA_JOB);
    g_stopping = false;
    g_started = false;
}

#ifdef MCP_AUTO_UPDATE
/* AU3c: every pass. READY starts the trial's 3 minutes, once per boot. trial_deadline_step is never called here: an ask this thread
 * took would never reach the frozen thread that restarts the console. */
static void trial_tick(void)
{
    static bool ready;
    if (!ready && McpMain_State(NULL) == MCP_LINK_READY)
    {
        ready = true;
        trial_set_ready(&g_mcp_trial, McpFrozen_NowMs());
    }
    trial_look(0u);
}

/* AU3b2: the frozen McpWork_ThreadMain (mcp_early.c) ends with this call, after the trial check; the loop below is the same. */
void Mcp_StartWork(void)
{
    McpStream_StartThread(); /* moved here from Mcp_Init: no unfrozen thread runs before the check (AU3-READ 3e) */
#else
void McpWork_ThreadMain(void)
{
#endif
    if (McpMain_Boot())
    {
        bool ok = start_link(false);
        McpMain_StartEnded(ok);
        McpMain_EndStart();
    }
    for (;;)
    {
        (void)svcWaitSynchronization(McpMain_WorkEvent(), g_started ? BUSY_WAIT_NS : IDLE_WAIT_NS);
        if (McpMain_StopRequested())
            break; /* an open install is NOT cancelled here (PLAN 4.4 would): the process ends, and the boot clean-up (cmd_title_boot,
                    * from the `begin` line without an end line) removes the pending title and the ticket rule's ticket (N2) */
        McpMain_MarkerTick();
        McpMain_SleepTick();
        McpPlat_WorkTick();
        McpMain_ServeRequests();
#ifdef MCP_AUTO_UPDATE
        trial_tick();
#endif
        McpArm_Tick();
        if (g_started && !g_stopping && !McpNet_Running()) /* the page turned the link off (or mcp_net ended on low memory) */
        {
            if (McpMain_State(NULL) == MCP_LINK_LOW_MEMORY) /* PLAN 4.4 (Guy 2026-11-23): no disarm; the page says what stays on */
            {
                uint8_t st[2] = { 0u, 0u };
                (void)plat_arm_state(st);
                McpBoot_Log("link_lost_low_memory", (u32)st[0] | ((u32)st[1] << 4), false); /* bytes 110 and 111 as they stand */
            }
#ifdef MCP_LAUNCH
            plat_app_disarm(); /* 4.3 step 8: no armed or caught context outlives the link */
#endif
            if (cmd_work_busy(&g_cmd))
            {
                g_stopping = true; /* S1: a job is still running: its replies go nowhere (cmd_session_gone), it is stepped to its end */
                g_stop_ms = plat_now_ms();
            }
            else
                g_started = false; /* no worker steps without a net */
        }
        if (g_stopping)
            stop_check();
        else if (McpNet_JobArenaKept() && !cmd_work_busy(&g_cmd)) /* a park left the arena to the job: it has ended */
        {
            McpNet_JobArenaGiven();
            McpMem_Give(MCP_ARENA_JOB);
        }
#ifdef MCP_TOOL_HOLD
        if (!plat_menu_is_open() && g_cmd.link.send_active == 0u && McpMain_TakeHoldRequest()) /* N10: not while a shot sends */
            (void)McpMem_DebugHoldToggle();
#endif
        if (!g_stopping && McpMain_StartRequested()) /* a start waits for the last job of the old link to end */
        {
            bool ok = start_link(true); /* from a state McpMain_Startable allows; start_link itself refuses at once while mcp_net runs (B1) */
            McpMain_StartEnded(ok);
            McpMain_EndStart();
            continue;
        }
        if (!g_started)
            continue;
        for (unsigned n = 0; n < 16u && !McpMain_StopRequested(); n++)
        {
            if (cmd_worker_step(&g_cmd) == 0)
                break;
        }
        battery_poll(); /* STATUS bytes 72 and 73: link start, then once a minute */
        SD_FREE_POLL(); /* STATUS byte 74: link start, every 5 s with no job, after each command */
        TITLE_POLL();   /* STATUS byte 94 (launch builds): the same beat; APP_LAUNCH reads it again at its end (APP_CLOSE, without MCP_APP_CLOSE, is refused and reads nothing) */
    }
}
