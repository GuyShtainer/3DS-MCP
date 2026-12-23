/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* The arenas (PLAN 2.4): one address each, all in SYSTEM, taken with their own svcControlMemoryEx call (never
 * Draw_AllocateFramebufferCache), only while the menu is shut and only if free SYSTEM stays at or above the floor.
 * The floor is 8 MB (a build constant); mcp.ini may only raise it. Locking: an arena is taken and given by one thread at
 * a time per arena (mcp_net for the shot, mcp_work for the job and for the debug hold); the table is
 * guarded by a LightLock anyway. */

#include "small.h"
#include <3ds.h>
#include "csvc.h"
#include "menu.h"
#include "minisoc.h"
#include "mcp_glue.h"
#ifdef MCP_AUTO_UPDATE
#include "mcp_frozen.h"
#endif

typedef struct {
    u32 addr;
    u32 max;    /* the largest size this arena may take */
    u32 size;   /* 0 = not held; whole pages */
    bool dbg;   /* taken by the debug hold: counts in the cap, not in the applet room */
} Arena;

typedef enum { TAKE_NORMAL = 0, TAKE_DEBUG_HOLD, TAKE_BURST } TakeKind;

static Arena g_arena[MCP_ARENA_COUNT] = {
    {0x0E000000u, 0x80000u, 0u, false},   /* job: 512 KB, two 256 KB halves (PLAN 2.4) */
    {0x0E100000u, 0x10000u, 0u, false},   /* stream output: 64 KB */
    {0x0E180000u, 0x60000u, 0u, false},   /* stream snapshot: 384 KB */
    {0x0E200000u, 0x107000u, 0u, false},  /* shot: at most 1,075,200 bytes (PLAN 5.1) */
    {0x0E800000u, 0x800000u, 0u, false},  /* burst: at most 8 MB (UNVERIFIED that it is free in Rosalina's map, H1c) */
};
static volatile u32 g_floor = MCP_FLOOR_DEFAULT;
static volatile u32 g_cap; /* the total-held cap, 0 = none */
static int g_burst_which = -1; /* the arena a burst holds (its own, or the shot arena as the fallback), else -1 */
#ifdef MCP_AUTO_UPDATE
#define g_lock g_mcp_mem_lock /* AU3b2: the lock is made in the frozen mcp_early.c */
#else
static LightLock g_lock;
#endif
#ifdef MCP_TOOL_HOLD
static bool g_held;
#endif

#ifndef MCP_AUTO_UPDATE
void McpMem_Init(void)
{
    LightLock_Init(&g_lock); /* Mcp_Init, before any thread of ours exists */
}
#endif

static void lock(void)
{
    LightLock_Lock(&g_lock);
}

void McpMem_SetFloor(u32 bytes)
{
    g_floor = bytes < MCP_FLOOR_DEFAULT ? MCP_FLOOR_DEFAULT : bytes; /* may only raise it */
}

u32 McpMem_Floor(void)
{
    return g_floor;
}

/* PLAN 2.4 "checked again before every miniSocInit": the 384 KB block counts unless the soc is already up. */
bool McpMem_SocFloorOk(void)
{
    u32 need = g_floor + (miniSocEnabled ? 0u : MCP_SOC_BLOCK);
    return osGetMemRegionFree(MEMREGION_SYSTEM) >= need;
}

void McpMem_SetHeldCap(u32 bytes)
{
    g_cap = bytes;
}

/* The ledger, under g_lock. */
static u32 total_locked(bool long_only)
{
    u32 t = 0;
    for (unsigned i = 0; i < MCP_ARENA_COUNT; i++)
    {
        bool is_long = i == MCP_ARENA_JOB || i == MCP_ARENA_STREAM_OUT || i == MCP_ARENA_STREAM_SNAP;
        if (!long_only || (is_long && !g_arena[i].dbg))
            t += g_arena[i].size;
    }
    return t;
}

u32 McpMem_HeldTotal(void)
{
    u32 t;
    lock();
    t = total_locked(false);
    LightLock_Unlock(&g_lock);
    return t;
}

/* The ledger's rules (PLAN 2.4), under g_lock: a burst only with nothing held; nothing else while a burst is held; the
 * total-held cap (a setting, 0 = none) on every other take; the applet room on a long hold (the debug hold excepted). */
static bool take_allowed(unsigned which, u32 bytes, TakeKind kind)
{
    bool is_long = which == MCP_ARENA_JOB || which == MCP_ARENA_STREAM_OUT || which == MCP_ARENA_STREAM_SNAP;
    if (kind == TAKE_BURST)
        return g_burst_which < 0 && total_locked(false) == 0u;
    if (g_burst_which >= 0)
        return false;
    if (g_cap != 0u && total_locked(false) + bytes > g_cap)
        return false;
    return !(kind == TAKE_NORMAL && is_long && total_locked(true) + bytes > MCP_APPLET_ROOM);
}

static void *take(unsigned which, u32 bytes, TakeKind kind)
{
    void *res = NULL;
    u32 out = 0;
    u32 free_sys;
    if (which >= MCP_ARENA_COUNT || bytes == 0u || bytes > g_arena[which].max)
        return NULL;
    bytes = (bytes + 0xFFFu) & ~0xFFFu; /* svcControlMemory wants whole pages; every max is page-aligned */
    if (menuIsOpen())
        return NULL; /* the menu holds its cache: no new arena while it is open (P11) */
    lock();
    free_sys = osGetMemRegionFree(MEMREGION_SYSTEM);
    if (g_arena[which].size == 0u && free_sys >= bytes && free_sys - bytes >= g_floor && take_allowed(which, bytes, kind))
    {
        Result r = svcControlMemoryEx(&out, g_arena[which].addr, 0, bytes, MEMOP_ALLOC | MEMOP_REGION_SYSTEM,
                                      MEMPERM_READ | MEMPERM_WRITE, true);
        if (R_SUCCEEDED(r) && out == g_arena[which].addr)
        {
            g_arena[which].size = bytes;
            g_arena[which].dbg = kind == TAKE_DEBUG_HOLD;
            g_burst_which = (kind == TAKE_BURST) ? (int)which : g_burst_which;
            res = (void *)out;
        }
        else if (R_SUCCEEDED(r))
        {
            /* mapped somewhere else: not ours to keep */
            (void)svcControlMemoryEx(&out, out, 0, bytes, MEMOP_FREE, MEMPERM_DONTCARE, false);
        }
    }
    LightLock_Unlock(&g_lock);
    return res;
}

void *McpMem_Take(unsigned which, u32 bytes)
{
    return take(which, bytes, TAKE_NORMAL);
}

uint8_t *McpMem_BurstTake(size_t bytes)
{
    void *p;
    if (bytes == 0u || bytes > g_arena[MCP_ARENA_BURST].max)
        return NULL;
    p = take(MCP_ARENA_BURST, (u32)bytes, TAKE_BURST);
    if (p == NULL && bytes <= MCP_BURST_FALLBACK)
        p = take(MCP_ARENA_SHOT, (u32)bytes, TAKE_BURST); /* the burst address would not map: the shot arena's */
    return (uint8_t *)p;
}

void McpMem_BurstGive(uint8_t *p)
{
    if (p == NULL || g_burst_which < 0)
        return;
    if (p == (uint8_t *)g_arena[g_burst_which].addr)
        McpMem_Give((unsigned)g_burst_which);
}

void McpMem_Give(unsigned which)
{
    u32 out = 0;
    if (which >= MCP_ARENA_COUNT)
        return;
    lock();
    if (g_arena[which].size != 0u)
    {
        Result r = svcControlMemoryEx(&out, g_arena[which].addr, 0, g_arena[which].size, MEMOP_FREE, MEMPERM_DONTCARE,
                                      false);
        if (R_SUCCEEDED(r))
        {
            g_arena[which].size = 0u; /* a refused free keeps the size, so the address is never taken twice */
            g_arena[which].dbg = false;
            if ((int)which == g_burst_which)
                g_burst_which = -1;
#ifdef MCP_TOOL_HOLD
            if (which == MCP_ARENA_JOB)
                g_held = false; /* N3: a kept job arena given by the worker was the hold's; the next toggle must take */
#endif
        }
    }
    LightLock_Unlock(&g_lock);
}

void McpMem_GiveAllBut(unsigned a, unsigned b, unsigned c)
{
    for (unsigned i = 0; i < MCP_ARENA_COUNT; i++)
        if (i != a && i != b && i != c)
            McpMem_Give(i);
}

void McpMem_GiveAll(void)
{
    for (unsigned i = 0; i < MCP_ARENA_COUNT; i++)
        McpMem_Give(i);
#ifdef MCP_TOOL_HOLD
    g_held = false; /* nothing is held after this: the next toggle must take, not give */
#endif
}

#ifdef MCP_TOOL_HOLD
const char mcp_tag_tool_hold[] = "T4"; /* read by McpMem_DebugHoldToggle: in the ELF exactly when T4 is linked */

/* The debug hold switch (PLAN 2.4 "Proof on hardware"): job 512 KB + stream output 64 KB + snapshot 384 KB = 960 KB.
 * If the 512 KB mapping fails, the job arena is tried at 256 KB (the §2.4 fallback), so the hold is 704 KB. */
bool McpMem_DebugHoldToggle(void)
{
    (void)*(const volatile char *)mcp_tag_tool_hold;
    /* N10: STREAM_OUT is given by index, not by owner: refuse the toggle while a JPEG shot or a stream holds an arena */
    if (g_held && g_arena[MCP_ARENA_STREAM_OUT].size != 0u && !g_arena[MCP_ARENA_STREAM_OUT].dbg)
        return g_held; /* a stream or a JPEG shot owns the output arena: giving it by index would free their buffer */
    if (g_held)
    {
        McpMem_Give(MCP_ARENA_JOB);
        McpMem_Give(MCP_ARENA_STREAM_OUT);
        McpMem_Give(MCP_ARENA_STREAM_SNAP);
        g_held = false;
        return false;
    }
    bool any = take(MCP_ARENA_JOB, 0x80000u, TAKE_DEBUG_HOLD) != NULL;
    if (!any)
        any = take(MCP_ARENA_JOB, 0x40000u, TAKE_DEBUG_HOLD) != NULL;
    any = (take(MCP_ARENA_STREAM_OUT, 0x10000u, TAKE_DEBUG_HOLD) != NULL) || any;
    any = (take(MCP_ARENA_STREAM_SNAP, 0x60000u, TAKE_DEBUG_HOLD) != NULL) || any;
    g_held = any; /* set only when a take succeeded, so a failed hold can be tried again */
    return any;
}
#endif

/* ---- plat.h: regions and the shot arena ---- */
#include "plat.h"

int plat_region_free(unsigned region, uint64_t *bytes)
{
    MemRegion r;
    if (bytes == NULL)
        return PLAT_E_INVAL;
    switch (region)
    {
        case PLAT_REGION_SYSTEM: r = MEMREGION_SYSTEM; break;
        case PLAT_REGION_BASE: r = MEMREGION_BASE; break;
        case PLAT_REGION_APPLICATION: r = MEMREGION_APPLICATION; break;
        default: return PLAT_E_INVAL;
    }
    *bytes = osGetMemRegionFree(r);
    return PLAT_OK;
}

int plat_menu_is_open(void)
{
    return menuIsOpen() ? 1 : 0;
}

void *plat_arena_take(size_t bytes)
{
    if (bytes == 0u || bytes > g_arena[MCP_ARENA_SHOT].max)
        return NULL;
    return McpMem_Take(MCP_ARENA_SHOT, (u32)bytes);
}

void plat_arena_give(void *p)
{
    if (p == (void *)g_arena[MCP_ARENA_SHOT].addr)
        McpMem_Give(MCP_ARENA_SHOT);
}

/* The job arena (PLAN 2.4) for the title commands and the file layer: 512 KB, or the 256 KB fallback. One holder at a time. */
static u8 *g_job_arena;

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
    g_job_arena = p;
    *cap = n;
    return p;
}

void plat_job_arena_give(uint8_t *p)
{
    if (p != NULL && p == g_job_arena)
    {
        g_job_arena = NULL;
        McpMem_Give(MCP_ARENA_JOB);
    }
}
