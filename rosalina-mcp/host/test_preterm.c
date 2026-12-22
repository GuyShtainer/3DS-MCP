/* SPDX-License-Identifier: GPL-3.0-or-later
 * AU3b2 (G20, G20b): Mcp_OnPreTerm and gap_wait, the code of src/glue/mcp_preterm.inc that mcp_main.c includes, compiled here on
 * its own against stand-ins for the words and calls it uses. Every call writes one token to a log, with the stop flag as it stands
 * at that moment, so the ORDER is what is checked. Sleeps are counted, not slept; the rename pair is closed at a chosen sleep.
 * Built twice: with MCP_AUTO_UPDATE (the guard and the gap wait) and without (today's order, no guard: only one case runs).
 * What the host cannot show: a real power-off inside the pair (a window of milliseconds) and the time the system gives. */
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef uint32_t u32;
typedef uint32_t Handle;
typedef int64_t s64;
typedef int32_t Result;

/* the words, as mcp_main.c names them */
volatile u32 g_mcp_stop, g_mcp_gap, g_mcp_check_done, g_mcp_inert;
Handle g_mcp_work_event;
#define g_inert g_mcp_inert
#define g_stop g_mcp_stop
#define g_work_event g_mcp_work_event
#define PRETERM_WAIT_NS 2000000000ll

static char g_log[400];
static unsigned g_sleeps, g_swap_naps, g_clear_gap_at, g_clear_swap_at, g_check_done_on_signal;
static s64 g_last_ns;
static void lg(const char *what, int with_stop)
{
    char t[40];
    if (with_stop) snprintf(t, sizeof t, "%s%u;", what, (unsigned)g_mcp_stop);
    else snprintf(t, sizeof t, "%s;", what);
    strncat(g_log, t, sizeof g_log - strlen(g_log) - 1u);
}

void McpArm_DisarmAll(int final) { (void)final; lg("disarm", 1); }
void McpNet_Wake(void) { lg("netwake", 0); }
static s64 g_join_ns_total;
static unsigned g_joins_after_waits;
static void count_join(s64 ns)
{
    g_join_ns_total += ns; /* a join that uses its whole time */
    if (g_swap_naps + g_sleeps != 0u) g_joins_after_waits++;
}
int McpNet_Join(s64 ns) { count_join(ns); lg("netjoin", 1); return 0; }
int McpStream_Join(s64 ns) { count_join(ns); lg("streamjoin", 1); return 0; }
Result svcSignalEvent(Handle h)
{
    (void)h;
    lg("wake", 1);
    if (g_check_done_on_signal) g_mcp_check_done = 1u; /* the work thread finishes its check just now */
    return 0;
}
void svcSleepThread(s64 ns)
{
    g_sleeps++;
    g_last_ns = ns;
    lg("gap", 0);
    if (g_clear_gap_at != 0u && g_sleeps == g_clear_gap_at) g_mcp_gap = 0u;
}

#include "../src/glue/mcp_swap.h"
void McpSwap_Nap(void)
{
    g_swap_naps++;
    lg("swapnap", 0);
    if (g_clear_swap_at != 0u && g_swap_naps == g_clear_swap_at) McpSwap_End();
}

#include "../src/glue/mcp_preterm.inc" /* the code under test */

static int g_failed;
static unsigned g_checks;
static void expect(int cond, const char *what)
{
    g_checks++;
    if (!cond) {
        printf("FAIL %s\n", what);
        g_failed++;
    }
}
static void reset(u32 check_done, u32 gap, Handle ev)
{
    g_log[0] = '\0';
    g_sleeps = g_swap_naps = g_clear_gap_at = g_clear_swap_at = g_check_done_on_signal = 0u;
    g_last_ns = 0;
    g_join_ns_total = 0;
    g_joins_after_waits = 0u;
    g_mcp_stop = 0u;
    g_mcp_inert = 0u;
    g_mcp_check_done = check_done;
    g_mcp_gap = gap;
    g_mcp_work_event = ev;
    g_swap = 0u;
}
static void expect_log(const char *want, const char *what)
{
    if (strcmp(g_log, want) != 0) printf("  log was: %s\n  wanted:  %s\n", g_log, want);
    expect(strcmp(g_log, want) == 0, what);
}

#ifdef MCP_AUTO_UPDATE
static void g20_before_the_check_only_stop_and_wake(void)
{
    reset(0u, 0u, 7u);
    Mcp_OnPreTerm();
    expect(g_mcp_stop == 1u, "G20: stop set before the check");
    expect_log("wake1;", "G20: the work thread is woken and nothing else: no disarm, no join");
    expect(g_sleeps == 0u && g_swap_naps == 0u, "G20: gap 0 and no swap: not one sleep");
    reset(0u, 0u, 0u);
    Mcp_OnPreTerm();
    expect(g_mcp_stop == 1u && g_log[0] == '\0', "G20: no event: stop set, no signal, nothing else");
    reset(0u, 0u, 7u);
    g_mcp_inert = 3u;
    Mcp_OnPreTerm();
    expect(g_mcp_stop == 0u && g_log[0] == '\0', "G20: an inert module does nothing, as before");
}

static void g20_the_check_ends_inside_the_guard(void)
{
    reset(0u, 0u, 7u);
    g_check_done_on_signal = 1u;
    Mcp_OnPreTerm();
    expect_log("wake1;disarm1;wake1;netwake;netjoin1;streamjoin1;", "G20: check done at the second look: the whole order follows, stop already set");
}

static void g20b_a_pair_open_before_the_check(void)
{
    reset(0u, 1u, 7u);
    g_clear_gap_at = 3u;
    Mcp_OnPreTerm();
    expect(g_sleeps == 3u && g_mcp_gap == 0u, "G20b: gap cleared at the third sleep: returns after 3");
    expect(g_last_ns == 10000000ll, "G20b: each sleep is 10 ms");
    expect_log("wake1;gap;gap;gap;", "G20b: before the check: stop, wake, 3 sleeps, no disarm, no join");
    reset(0u, 1u, 7u);
    Mcp_OnPreTerm();
    expect(g_sleeps == 100u, "G20b: a pair that never closes: exactly 100 sleeps (1 s), then it returns");
}

static void g20b_a_pair_open_after_the_check(void)
{
    reset(1u, 1u, 7u);
    g_clear_gap_at = 3u;
    Mcp_OnPreTerm();
    expect_log("disarm0;wake1;netwake;gap;gap;gap;netjoin1;streamjoin1;", "G20b: after the check: disarm, stop, wake, then 3 sleeps, then the joins (review m1)");
    reset(1u, 1u, 7u);
    g_swap = 1u;
    g_clear_swap_at = 2u;
    g_clear_gap_at = 1u;
    Mcp_OnPreTerm();
    expect_log("disarm0;wake1;netwake;swapnap;swapnap;gap;netjoin1;streamjoin1;", "G20b: the swap wait, then gap_wait, both before the joins");
    /* review m1: joins that take their full 2 s each; the file waits all ran before them, in 1 s together */
    reset(1u, 1u, 7u);
    g_swap = 1u;
    g_join_ns_total = 0;
    Mcp_OnPreTerm();
    expect(g_swap_naps + g_sleeps == 100u, "m1: swap and gap both stuck: one budget, 100 naps in all");
    expect(g_swap_naps == 100u && g_sleeps == 0u, "m1: the swap wait takes the whole budget, the gap wait gets none");
    expect(g_join_ns_total == 2 * PRETERM_WAIT_NS && g_joins_after_waits == 2, "m1: both full 2 s joins came after the waits");
    g_swap = 0u;
    reset(1u, 1u, 7u);
    g_swap = 1u;
    g_clear_swap_at = 40u;
    Mcp_OnPreTerm();
    expect(g_swap_naps == 40u && g_sleeps == 60u, "m1: swap done at 40: the gap wait gets the other 60");
    reset(1u, 0u, 7u);
    Mcp_OnPreTerm();
    expect_log("disarm0;wake1;netwake;netjoin1;streamjoin1;", "G20b: gap 0: no sleep");
}
#else
static void off_is_todays_order(void)
{
    reset(0u, 1u, 7u); /* the words exist here only as the test's stand-ins: the code under test never reads them */
    Mcp_OnPreTerm();
    expect_log("disarm0;wake1;netwake;netjoin1;streamjoin1;", "off: today's order, no guard, no gap wait, whatever the words say");
}
#endif

int main(void)
{
    (void)g_last_ns; /* read only in the switch build */
    (void)g_join_ns_total;
    (void)g_joins_after_waits;
#ifdef MCP_AUTO_UPDATE
    g20_before_the_check_only_stop_and_wake();
    g20_the_check_ends_inside_the_guard();
    g20b_a_pair_open_before_the_check();
    g20b_a_pair_open_after_the_check();
#else
    off_is_todays_order();
#endif
    if (g_failed != 0) {
        printf("%d of %u checks failed\n", g_failed, g_checks);
        return 1;
    }
    printf("test_preterm: %u checks passed\n", g_checks);
    return 0;
}
