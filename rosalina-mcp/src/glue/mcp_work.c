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

#include <3ds.h>
#include <string.h>
#include "MyThread.h"
#include "mcp_glue.h"
#include "plat.h"
#include "cmd.h"
#include "journal.h"
#include "fsseq.h"
#include "lists.h"

#define LINK_PORT 4960u
#define IDLE_WAIT_NS 250000000ll
#define BUSY_WAIT_NS 20000000ll
#define EPOCH_PATH "/3ds-mcp/link/epoch"
#define EPOCH_TMP "/3ds-mcp/link/epoch.tmp"
#define EPOCH_READ_MAX (LISTS_EPOCH_FILE_MAX + 1u)

static CmdCtx g_cmd;
static Journal g_journal;
static bool g_started;

CmdCtx *McpWork_Cmd(void)
{
    return &g_cmd;
}

/* Reads the epoch, writes the next boot's number. Missing or damaged = a fresh pool and boot 1 (the journal then keeps its
 * own line numbers). Returns the new boot count in *boot, or a PLAT_E_* when the write failed. */
static int epoch_next(uint32_t *boot)
{
    EpochRec rec;
    uint8_t buf[EPOCH_READ_MAX];
    char out[LISTS_EPOCH_FILE_MAX + 4u];
    size_t got = 0, wrote = 0;
    PlatFile f;
    int rc;
    bool have = false;
    if (plat_fs_open(EPOCH_PATH, PLAT_O_READ, &f) == PLAT_OK)
    {
        rc = plat_fs_read(f, 0, buf, sizeof buf, &got);
        (void)plat_fs_close(f);
        have = rc == PLAT_OK && epoch_parse(buf, got, &rec) == 0;
    }
    if (!have)
    {
        memset(&rec, 0, sizeof rec);
        if (plat_random(rec.pool, sizeof rec.pool) != PLAT_OK)
            return PLAT_E_IO;
    }
    rec.boot_count++; /* the parser keeps it under 0xFFFFFFFF */
    if (epoch_format(&rec, out, sizeof out, &wrote) != 0)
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
        *boot = rec.boot_count;
    memset(&rec, 0, sizeof rec);
    return rc;
}

#ifdef MCP_DEBUG
/* n5 (debug builds only): the time of each cmd_sd_free_poll that read the card goes to boot.log (M2-1's log file): the first
 * call after each link start, and the slowest of each minute. plat.h has no log call, so the glue appends the line itself. */
#define BOOT_LOG_PATH "/3ds-mcp/link/boot.log"
#define BOOT_LOG_MAX 16384u /* a debug sitting is hours at most; past this the lines stop, the file does not grow */
#define SDPOLL_WINDOW_MS 60000u

static bool g_sdpoll_first; /* the next card-reading poll is the first after a link start */
static bool g_sdpoll_seen;  /* the current minute has a call in it */
static uint32_t g_sdpoll_win_ms;
static uint32_t g_sdpoll_worst_ms;

static size_t put_u32(char *out, uint32_t v)
{
    char tmp[10];
    size_t n = 0, i = 0;
    do
    {
        tmp[n++] = (char)('0' + v % 10u);
        v /= 10u;
    } while (v != 0u);
    while (n != 0u)
        out[i++] = tmp[--n];
    return i;
}

static void boot_log(const char *tag, uint32_t ms)
{
    char line[48];
    size_t n = 0;
    PlatStat st;
    PlatFile f;
    const char *p = "sd_free ";
    while (*p != '\0')
        line[n++] = *p++;
    while (*tag != '\0')
        line[n++] = *tag++;
    line[n++] = ' ';
    n += put_u32(line + n, ms);
    line[n++] = 'm';
    line[n++] = 's';
    line[n++] = '\n';
    if (plat_fs_stat(BOOT_LOG_PATH, &st) != PLAT_OK)
        st.size = 0;
    if (st.size >= BOOT_LOG_MAX)
        return;
    if (plat_fs_open(BOOT_LOG_PATH, PLAT_O_RDWR | PLAT_O_CREATE, &f) != PLAT_OK)
        return;
    (void)plat_fs_write(f, st.size, line, n);
    (void)plat_fs_close(f);
}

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
        boot_log("first", dt);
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
        boot_log("slowest-60s", g_sdpoll_worst_ms);
        g_sdpoll_seen = false;
    }
}
#define SD_FREE_POLL() sd_free_poll_timed()
#else
#define SD_FREE_POLL() ((void)cmd_sd_free_poll(&g_cmd))
#endif

static void start_fail(int code)
{
    McpMain_SetState(MCP_LINK_START_FAILED, (u32)code);
}

/* PLAN 4.1 steps 5 to 7 for this slice (no mcp.ini, no autostart, no boot marker: the link starts from the page). */
static void start_link(void)
{
    FsSeqReport rep;
    uint32_t boot = 0;
    int rc;
    g_started = false; /* the worker must not run on a half-made command layer */
    if (!McpMem_SocFloorOk())
    {
        McpMain_SetState(MCP_LINK_LOW_MEMORY, 0);
        return;
    }
    McpMain_SetState(MCP_LINK_SETTLING, 0);
    (void)plat_fs_mkdir("/luma");
    (void)plat_fs_mkdir("/luma/mcp");
    (void)plat_fs_mkdir("/3ds-mcp");
    (void)plat_fs_mkdir("/3ds-mcp/link");
    (void)McpPlat_LoadKey(); /* NOENT = not paired, IO = damaged: the core answers by what plat_key_read says */
    rc = epoch_next(&boot);
    if (rc != PLAT_OK)
    {
        start_fail(rc);
        return;
    }
    memset(&g_journal, 0, sizeof g_journal);
    (void)journal_load(&g_journal, boot);
    memset(&rep, 0, sizeof rep);
    (void)fsseq_recover(&g_journal, plat_clock_secs2000(), &rep); /* what it leaves undone it reports for the next start */
    memset(&g_cmd, 0, sizeof g_cmd);
    cmd_init(&g_cmd, boot, journal_current_line(&g_journal), McpMem_Floor(), plat_now_ms());
    g_cmd.journal = &g_journal;
    McpStream_Attach(&g_cmd);
    g_cmd.auto_worker = 0; /* this thread is the worker */
    g_cmd.held_cap = MCP_HELD_CAP; /* PLAN 2.4: 0 = no cap beyond the floor; the ledger in mcp_mem.c applies it */
    McpMem_SetHeldCap(g_cmd.held_cap);
    g_cmd.held_total = McpMem_HeldTotal; /* the timing record's held_at_take */
#ifdef MCP_DEBUG
    g_cmd.burst_take = McpMem_BurstTake; /* SELFTEST 9 (a release build leaves them NULL: UNSUPPORTED until the burst tool) */
    g_cmd.burst_give = McpMem_BurstGive;
#endif
    McpMain_SetState(MCP_LINK_WAIT_WIFI, 0); /* mcp_net takes the word from here */
    {
        Result r = McpNet_Start(LINK_PORT);
        if (R_FAILED(r))
        {
            start_fail((int)r);
            return;
        }
    }
#ifdef MCP_DEBUG
    g_sdpoll_first = true;
    g_sdpoll_seen = false;
#endif
    g_started = true;
}

void McpWork_ThreadMain(void)
{
    for (;;)
    {
        (void)svcWaitSynchronization(McpMain_WorkEvent(), g_started ? BUSY_WAIT_NS : IDLE_WAIT_NS);
        if (McpMain_StopRequested())
            break;
#ifdef MCP_DEBUG
        if (!plat_menu_is_open() && McpMain_TakeHoldRequest())
            (void)McpMem_DebugHoldToggle();
#endif
        if (McpMain_StartRequested())
        {
            start_link(); /* from OFF, LOW_MEMORY or START_FAILED: mcp_net is not running then (McpNet_Start checks) */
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
        SD_FREE_POLL(); /* STATUS byte 74: link start, every 5 s with no job, after each command */
    }
}
