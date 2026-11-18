/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* The screen calls of plat.h (PLAN 5.1). The core has already checked every range against VRAM and FCRAM
 * (shot_range_ok) before it calls plat_scr_flush or plat_scr_copy; both check again, because a wild kernel read could
 * stop the console. Each screen reads its own select register (the stock helper tests the bottom one for both, and is
 * not copied). The flush is svcFlushDataCacheRange on the kernel's linear address: it writes back and drops, never an
 * invalidate-only call (R2 N-1). */

#include <3ds.h>
#include "csvc.h"
#include "draw.h"
#include "utils.h"
#include "plat.h"
#include "cmd_shot.h"

#define KERNPA2VA_(a) ((a) + (GET_VERSION_MINOR(osGetKernelVersion()) < 44 ? 0xD0000000u : 0xC0000000u))
#define COPY_MAX 16384u

_Static_assert(SHOT_VRAM_PA == OS_VRAM_PADDR, "the core's VRAM base must equal libctru's");
_Static_assert(SHOT_VRAM_SIZE == OS_VRAM_SIZE, "the core's VRAM size must equal libctru's");
_Static_assert(SHOT_FCRAM_PA == OS_FCRAM_PADDR, "the core's FCRAM base must equal libctru's");
_Static_assert(SHOT_FCRAM_SIZE == OS_FCRAM_SIZE, "the core's FCRAM size must equal libctru's");

int plat_scr_regs(unsigned screen, PlatFbRegs *out)
{
    if (out == NULL || screen > 2u)
        return PLAT_E_INVAL;
    if (screen == 1u)
    {
        out->sel = GPU_FB_BOTTOM_SEL;
        out->addr1 = GPU_FB_BOTTOM_ADDR_1;
        out->addr2 = GPU_FB_BOTTOM_ADDR_2;
        out->fmt = GPU_FB_BOTTOM_FMT;
        out->stride = GPU_FB_BOTTOM_STRIDE;
        return PLAT_OK;
    }
    out->sel = GPU_FB_TOP_SEL;
    out->fmt = GPU_FB_TOP_FMT;
    out->stride = GPU_FB_TOP_STRIDE;
    out->addr1 = (screen == 0u) ? GPU_FB_TOP_LEFT_ADDR_1 : GPU_FB_TOP_RIGHT_ADDR_1;
    out->addr2 = (screen == 0u) ? GPU_FB_TOP_LEFT_ADDR_2 : GPU_FB_TOP_RIGHT_ADDR_2;
    return PLAT_OK;
}

int plat_scr_flush(uint32_t paddr, size_t len)
{
    if (len == 0u || !shot_range_ok(paddr, len))
        return PLAT_E_INVAL;
    svcFlushDataCacheRange((void *)KERNPA2VA_(paddr), (u32)len);
    return PLAT_OK;
}

typedef struct {
    u8 *dst;
    const u8 *src;
    u32 len;
} CopyArgs;

/* Runs in kernel mode through the backdoor, as stock draw.c does for its conversion. Word copy while both ends are
 * aligned, bytes otherwise; len is at most COPY_MAX, so the call is short. */
static void scr_copy_kernel(const CopyArgs *a)
{
    u32 i = 0;
    if ((((u32)a->dst | (u32)a->src | a->len) & 3u) == 0u)
    {
        const vu32 *s = (const vu32 *)a->src;
        u32 *d = (u32 *)a->dst;
        for (; i < a->len / 4u; i++)
            d[i] = s[i];
        return;
    }
    for (; i < a->len; i++)
        a->dst[i] = ((const vu8 *)a->src)[i];
}

int plat_scr_copy(uint32_t paddr, void *dst, size_t len)
{
    CopyArgs a;
    if (dst == NULL || len == 0u || len > COPY_MAX || !shot_range_ok(paddr, len))
        return PLAT_E_INVAL;
    a.dst = (u8 *)dst;
    a.src = (const u8 *)KERNPA2VA_(paddr);
    a.len = (u32)len;
    return R_FAILED(svcCustomBackdoor(scr_copy_kernel, &a)) ? PLAT_E_IO : PLAT_OK;
}
