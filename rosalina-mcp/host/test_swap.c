/* SPDX-License-Identifier: GPL-3.0-or-later
 * UPD-SWAP: the guard of the module file swap (src/glue/mcp_swap.h, the code mcp_main.c includes). A power-off inside a swap
 * waits for it, only a bounded time; a swap never begins once the stop flag is set. The sleeps are counted, not slept. What the
 * host cannot show: that the wait is the last line of Mcp_OnPreTerm, that Begin and OnPreTerm see each other across two threads,
 * and that the console's menu power-off gives the module the time (hardware, never seen). */
#include <stdio.h>

#include "../src/glue/mcp_swap.h"

static int g_failed;
static int g_checks;
static void expect(int cond, const char *what)
{
    g_checks++;
    if (!cond) {
        printf("FAIL %s\n", what);
        g_failed++;
    }
}

static unsigned g_naps;
static unsigned g_clear_at; /* the nap number that ends the swap (0 = never) */
void McpSwap_Nap(void)
{
    g_naps++;
    if (g_clear_at != 0u && g_naps == g_clear_at) {
        McpSwap_End();
    }
}

static void power_off_inside_a_swap_waits(void)
{
    volatile uint32_t stop = 0u;
    g_naps = 0u;
    g_clear_at = 3u;
    expect(McpSwap_Begin(&stop), "a swap may begin while the stop flag is clear");
    stop = 1u;
    expect(McpSwap_WaitOut() == 3u, "the wait ends at the nap that clears the flag: 3 naps returned");
    expect(g_naps == 3u, "3 naps slept, no more");
    expect(g_swap == 0u, "the flag is clear after the wait");
}

static void no_wait_when_no_swap(void)
{
    g_naps = 0u;
    g_clear_at = 0u;
    expect(McpSwap_WaitOut() == 0u && g_naps == 0u, "no swap on: no nap");
}

static void a_stuck_swap_cannot_hold_the_power_off(void)
{
    g_naps = 0u;
    g_clear_at = 0u;
    g_swap = 1u; /* never cleared */
    expect(McpSwap_WaitOut() == MCP_SWAP_WAITS && g_naps == 100u, "a flag that never clears: the wait returns after exactly 100 naps");
    g_swap = 0u;
}

static void no_swap_begins_after_stop(void)
{
    volatile uint32_t stop = 1u;
    g_swap = 0u;
    expect(!McpSwap_Begin(&stop), "stop set: Begin says no");
    expect(g_swap == 0u, "stop set: the flag is back to 0, so the power-off does not wait");
    stop = 0u;
    expect(McpSwap_Begin(&stop) && g_swap == 1u, "stop clear again: Begin says yes and the flag is 1");
    McpSwap_End();
    expect(g_swap == 0u, "End clears the flag");
}

int main(void)
{
    power_off_inside_a_swap_waits();
    no_wait_when_no_swap();
    a_stuck_swap_cannot_hold_the_power_off();
    no_swap_begins_after_stop();
    if (g_failed != 0) {
        printf("%d of %d checks failed\n", g_failed, g_checks);
        return 1;
    }
    printf("test_swap: %d checks\n", g_checks);
    return 0;
}
