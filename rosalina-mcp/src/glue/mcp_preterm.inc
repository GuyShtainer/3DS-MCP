/* SPDX-License-Identifier: GPL-3.0-or-later
 * Included at the end of mcp_main.c (never compiled alone; the host test includes it after its own stand-ins, AU3b2).
 * It holds Mcp_OnPreTerm (patch P5) and, with MCP_AUTO_UPDATE, gap_wait. It needs from mcp_main.c: g_inert, g_stop,
 * g_work_event (with the switch these are the frozen words g_mcp_inert, g_mcp_stop, g_mcp_work_event), PRETERM_WAIT_NS,
 * McpArm_DisarmAll, McpNet_Wake, McpNet_Join, McpStream_Join, McpSwap_WaitOut, svcSignalEvent, svcSleepThread; with the
 * switch also g_mcp_check_done and g_mcp_gap.
 *
 * ORDER (with MCP_AUTO_UPDATE), and why:
 *  before the trial check (g_mcp_check_done 0): no net thread, no stream thread, nothing armed, no swap exists, so
 *    1. set the stop flag (the work thread, after it sets check_done, looks at stop; this side, after it sets stop, looks at
 *       check_done: sequentially consistent, so at least one sees the other),
 *    2. wake the work thread's event if there is one,
 *    3. look at check_done again: still 0 -> gap_wait, return (no disarm, no join); 1 -> take the order below.
 *  after the check: disarm (the sockets must not close under it), stop flag (sequentially consistent store), wake the work
 *    thread and the net thread, THEN the two waits that guard the module file, sharing one budget of 1 s: the swap of "Use
 *    update" (UPD-SWAP) and the rollback's rename pair (gap_wait takes what the swap wait left), and only then the joins
 *    (up to 2 s each). The waits stand before the joins because a cut rename costs the card its module file, while a join
 *    that runs long only costs time, and Luma's process manager gives this module 1.5 s plus what is left of the caller's
 *    time and then ends it by force: a wait behind a long join would never be reached (review m1). The work thread runs on
 *    during the waits, so an open pair normally closes there. Without the switch the order is today's (swap wait last). */
#ifdef MCP_AUTO_UPDATE
/* Waits while a rollback's rename pair is open (g_mcp_gap 1: rosalina.cxi moved aside, its copy not yet back), until 100 naps
 * of 10 ms are used in all: `used` is what the swap wait already took. No lock, no log. */
static void gap_wait(u32 used)
{
    u32 i;
    for (i = used; i < 100u && __atomic_load_n(&g_mcp_gap, __ATOMIC_SEQ_CST) != 0u; i++)
        svcSleepThread(10000000ll);
}
#endif

/* PLAN 4.4: stop the stream, end the bulk job, close sockets, miniSocExit, free any arena. mcp_net does all of that
 * when it sees the stop flag; this waits for it up to two seconds and goes on either way (Luma is ending). */
void Mcp_OnPreTerm(void)
{
    if (g_inert != 0u)
        return; /* nothing was started */
#ifdef MCP_AUTO_UPDATE
    if (!__atomic_load_n(&g_mcp_check_done, __ATOMIC_SEQ_CST))
    {
        __atomic_store_n(&g_mcp_stop, 1u, __ATOMIC_SEQ_CST);
        if (g_mcp_work_event != 0)
            (void)svcSignalEvent(g_mcp_work_event);
        if (!__atomic_load_n(&g_mcp_check_done, __ATOMIC_SEQ_CST))
        {
            gap_wait(0u);
            return;
        }
    }
#endif
    McpArm_DisarmAll(true); /* PLAN 4.4: before the sockets close and miniSocExit; Rosalina's main thread may wait here */
#ifdef MCP_AUTO_UPDATE
    __atomic_store_n(&g_mcp_stop, 1u, __ATOMIC_SEQ_CST); /* review m3: the proof of mcp_swap.h and mcp_trial.c needs a sequentially consistent store */
    if (g_work_event != 0)
        (void)svcSignalEvent(g_work_event);
    McpNet_Wake();
    gap_wait(McpSwap_WaitOut()); /* review m1: both file waits, one 1 s budget, before the joins; see the order above */
    (void)McpNet_Join(PRETERM_WAIT_NS);
    (void)McpStream_Join(PRETERM_WAIT_NS); /* N9: mcp_enc sees the stop within 5 ms */
#else
    g_stop = 1u;
    if (g_work_event != 0)
        (void)svcSignalEvent(g_work_event);
    McpNet_Wake();
    (void)McpNet_Join(PRETERM_WAIT_NS);
    (void)McpStream_Join(PRETERM_WAIT_NS); /* N9: mcp_enc sees the stop within 5 ms */
    (void)McpSwap_WaitOut();               /* UPD-SWAP: last, so a module file swap in flight ends before Luma goes on */
#endif
}
