/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*/

/* UPD-SWAP: the module file swap ("Use update", the start-up recovery) renames rosalina.cxi away and a new file in. A power-off
 * between the two renames leaves the card with no module, so Mcp_OnPreTerm waits (bounded) for a swap that has begun.
 * Include once, in mcp_main.c (the flag is file-static); the host test includes it the same way. The includer defines
 * McpSwap_Nap (one 10 ms sleep). Every access to the flags is sequentially consistent: Begin stores g_swap and then loads stop,
 * OnPreTerm stores stop and, last, loads g_swap, so at least one of the two sees the other. */
#ifndef MCP_SWAP_H
#define MCP_SWAP_H

#include <stdbool.h>
#include <stdint.h>

#define MCP_SWAP_WAITS 100u /* 100 x 10 ms = 1 s: under the 1.5 s Luma gives the module after asking it to end */

static volatile uint32_t g_swap;

void McpSwap_Nap(void);

/* true: a swap may begin (g_swap is 1 until McpSwap_End). false: the stop flag is set, g_swap is back to 0, do not rename. */
static inline bool McpSwap_Begin(const volatile uint32_t *stop)
{
    __atomic_store_n(&g_swap, 1u, __ATOMIC_SEQ_CST);
    if (__atomic_load_n(stop, __ATOMIC_SEQ_CST) != 0u)
    {
        __atomic_store_n(&g_swap, 0u, __ATOMIC_SEQ_CST);
        return false;
    }
    return true;
}

static inline void McpSwap_End(void)
{
    __atomic_store_n(&g_swap, 0u, __ATOMIC_SEQ_CST);
}

/* Last line of the pre-termination handler: waits while a swap is on, at most MCP_SWAP_WAITS naps. Returns the naps taken. */
static inline uint32_t McpSwap_WaitOut(void)
{
    uint32_t n = 0u;
    while (n < MCP_SWAP_WAITS && __atomic_load_n(&g_swap, __ATOMIC_SEQ_CST) != 0u)
    {
        McpSwap_Nap();
        n++;
    }
    return n;
}

#endif
