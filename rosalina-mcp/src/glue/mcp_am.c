/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* plat.h for the console, the title part (M7-1, PLAN 7.1): the AM calls under cmd_title.c. Our own lines: the call
 * sequence is the one H1a-11 measured (amInit, AM_StartCiaInstall, FSFILE_Write, finish or cancel); no line is copied
 * from FBI or NSA. Threading: every call here comes from mcp_work, never mcp_net (the core guarantees it), so the
 * statics need no lock. No heap; every handle is closed on every path; every result code is returned to the core. */

#include <3ds.h>
#include <string.h>
#include "mcp_glue.h"
#include "plat.h"


#ifdef MCP_TITLES
#define AM_SCAN_MAX 512u /* titles windowed by plat_am_title_list: AM_GetTitleList has no skip */
#define AM_INFO_BATCH 16u

static bool g_open;   /* amInit succeeded and amExit is owed */
static Handle g_cia;  /* the install handle; 0 = none */
static u64 g_wrote;   /* bytes written to g_cia */
static u64 g_ids[AM_SCAN_MAX];
static AM_TitleInfo g_info[AM_INFO_BATCH];
static u8 *g_arena;

static int fail(Result r)
{
    return (int)r; /* a libctru Result is below -0x10000000 when it failed; the core tells it from a PLAT_E_* by that */
}

int plat_am_open(void)
{
    Result r;
    if (g_open)
        return PLAT_E_BUSY;
    r = amInit(); /* UNVERIFIED on the console: whether this can wait on a busy am:net (H2) */
    if (R_FAILED(r))
        return fail(r);
    g_open = true;
    return PLAT_OK;
}

void plat_am_close(void)
{
    if (g_cia != 0)
    {
        (void)AM_CancelCIAInstall(g_cia); /* a handle left over is cancelled, never leaked (the core cancels first) */
        g_cia = 0;
    }
    if (g_open)
        amExit();
    g_open = false;
}

int plat_am_is_invalid_state(int32_t code)
{
    return code < 0 && ((((uint32_t)code) >> 21) & 0x3Fu) == 5u;
}

int plat_am_db_available(int *avail)
{
    bool a = false;
    Result r;
    if (!g_open)
        return PLAT_E_INVAL;
    r = AM_QueryAvailableExternalTitleDatabase(&a);
    if (R_FAILED(r))
        return fail(r);
    *avail = a ? 1 : 0;
    return PLAT_OK;
}

int plat_am_title_list(uint32_t start, uint32_t max, PlatTitle *out, uint32_t *got, int *more)
{
    u32 n = 0, i, k = 0, total;
    Result r;
    bool b_ok;
    *got = 0;
    *more = 0;
    if (!g_open)
        return PLAT_E_INVAL;
    r = AM_GetTitleCount(MEDIATYPE_SD, &total);
    if (R_FAILED(r))
        return fail(r);
    if (total > AM_SCAN_MAX)
        total = AM_SCAN_MAX; /* a card with more is listed up to here only */
    r = AM_GetTitleList(&n, MEDIATYPE_SD, total, g_ids);
    if (R_FAILED(r))
        return fail(r);
    for (i = start; i < n && k < max;)
    {
        u32 b = n - i;
        u32 j;
        b_ok = true;
        if (b > AM_INFO_BATCH)
            b = AM_INFO_BATCH;
        if (b > max - k)
            b = max - k;
        r = AM_GetTitleInfo(MEDIATYPE_SD, b, &g_ids[i], g_info);
        if (R_FAILED(r))
            b_ok = false; /* one title in the batch has no readable info: read them one at a time, leave that one out (N5) */
        for (j = 0; j < b; j++)
        {
            PlatTitle *t;
            bool j_ok = b_ok || R_SUCCEEDED(AM_GetTitleInfo(MEDIATYPE_SD, 1, &g_ids[i + j], &g_info[j]));
            t = &out[k++];
            memset(t, 0, sizeof *t);
            t->id = g_ids[i + j]; /* the id is kept even when its info cannot be read: the page never leaves out an installed title (S-C) */
            if (j_ok)
            {
                t->size = g_info[j].size;
                t->version = g_info[j].version;
            }
            if (!j_ok || R_FAILED(AM_GetTitleProductCode(MEDIATYPE_SD, t->id, t->product)))
                memset(t->product, 0, sizeof t->product);
        }
        i += b;
    }
    *got = k;
    *more = i < n ? 1 : 0;
    return PLAT_OK;
}

int plat_am_title_info(uint64_t tid, uint16_t *version, uint64_t *size)
{
    AM_TitleInfo ti;
    u64 id = tid;
    Result r;
    u32 n = 0, total, i;
    if (!g_open)
        return PLAT_E_INVAL;
    /* "Installed" is decided by membership in the SD title list, never by the code AM_GetTitleInfo gives for a missing title
     * (that code is not verified on the console, H2). A not-found answer therefore never reaches the core as a failure. A
     * title that is a member and whose info then fails stays a failure: an unknown answer refuses, it never installs over. */
    r = AM_GetTitleCount(MEDIATYPE_SD, &total);
    if (R_FAILED(r))
        return fail(r);
    if (total > AM_SCAN_MAX)
        return PLAT_E_NOSPC; /* a card with more titles than the scan holds: unknown, so refuse */
    r = AM_GetTitleList(&n, MEDIATYPE_SD, total, g_ids);
    if (R_FAILED(r))
        return fail(r);
    for (i = 0; i < n && g_ids[i] != tid; i++)
        ;
    if (i == n)
        return 1;
    r = AM_GetTitleInfo(MEDIATYPE_SD, 1, &id, &ti);
    if (R_FAILED(r))
        return fail(r);
    *version = ti.version;
    *size = ti.size;
    return 0;
}

int plat_am_ticket_list(uint32_t skip, uint64_t *ids, uint32_t cap, uint32_t *got)
{
    u32 n = 0;
    Result r;
    *got = 0;
    if (!g_open)
        return PLAT_E_INVAL;
    r = AM_GetTicketList(&n, cap, skip, ids);
    if (R_FAILED(r))
        return fail(r);
    *got = n;
    return PLAT_OK;
}

int plat_am_pending_list(uint64_t *ids, uint32_t cap, uint32_t *got)
{
    u32 n = 0;
    Result r;
    *got = 0;
    if (!g_open)
        return PLAT_E_INVAL;
    r = AM_GetPendingTitleList(&n, ids, cap, MEDIATYPE_SD);
    if (R_FAILED(r))
        return fail(r);
    *got = n;
    return PLAT_OK;
}

int plat_am_start(void)
{
    Result r;
    if (!g_open || g_cia != 0)
        return PLAT_E_INVAL;
    r = AM_StartCiaInstall(MEDIATYPE_SD, &g_cia);
    if (R_FAILED(r))
    {
        g_cia = 0;
        return fail(r);
    }
    g_wrote = 0;
    return PLAT_OK;
}

int plat_am_write(const void *buf, size_t len, size_t *written)
{
    u32 w = 0;
    Result r;
    *written = 0;
    if (g_cia == 0)
        return PLAT_E_INVAL;
    r = FSFILE_Write(g_cia, &w, g_wrote, buf, (u32)len, 0);
    if (R_FAILED(r))
        return fail(r);
    g_wrote += w;
    *written = w;
    return PLAT_OK;
}

int plat_am_finish(void)
{
    Handle h = g_cia;
    Result r;
    if (h == 0)
        return PLAT_E_INVAL;
    g_cia = 0; /* the handle is gone whatever the answer */
    r = AM_FinishCiaInstall(h);
    return R_FAILED(r) ? fail(r) : PLAT_OK;
}

int plat_am_cancel(void)
{
    Handle h = g_cia;
    Result r;
    if (h == 0)
        return PLAT_E_INVAL;
    g_cia = 0;
    r = AM_CancelCIAInstall(h);
    return R_FAILED(r) ? fail(r) : PLAT_OK;
}

int plat_am_delete_title(uint64_t tid)
{
    Result r;
    if (!g_open)
        return PLAT_E_INVAL;
    r = AM_DeleteUserTitle(MEDIATYPE_SD, tid);
    return R_FAILED(r) ? fail(r) : PLAT_OK;
}

int plat_am_delete_ticket(uint64_t tid)
{
    Result r;
    if (!g_open)
        return PLAT_E_INVAL;
    r = AM_DeleteTicket(tid);
    return R_FAILED(r) ? fail(r) : PLAT_OK;
}

int plat_am_delete_pending(uint64_t tid)
{
    Result r;
    if (!g_open)
        return PLAT_E_INVAL;
    r = AM_DeletePendingTitle(MEDIATYPE_SD, tid);
    return R_FAILED(r) ? fail(r) : PLAT_OK;
}

uint8_t *plat_job_arena_take(size_t *cap)
{
    u8 *p = (u8 *)McpMem_Take(MCP_ARENA_JOB, 0x80000u);
    size_t n = 0x80000u;
    if (p == NULL)
    {
        p = (u8 *)McpMem_Take(MCP_ARENA_JOB, 0x40000u); /* the 256 KB fallback of PLAN 2.4 */
        n = 0x40000u;
    }
    if (p == NULL)
        return NULL;
    g_arena = p;
    *cap = n;
    return p;
}

void plat_job_arena_give(uint8_t *p)
{
    if (p != NULL && p == g_arena)
    {
        g_arena = NULL;
        McpMem_Give(MCP_ARENA_JOB);
    }
}

#endif /* MCP_TITLES */
