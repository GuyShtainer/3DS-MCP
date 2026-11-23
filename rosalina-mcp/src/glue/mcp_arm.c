/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* M5-1, PLAN 4.3: ARM and DISARM. The link starts the two services the menu starts (InputRedirection, the GDB server) for
 * one peer, and stops only what it started. Its calls follow the menu's own, in order (upstream menus/miscellaneous.c and
 * menus/debugger.c); the one addition is the peer filter, set after server_init's memset and before the threads start.
 * Ownership is never kept in a flag of ours: a service is "by the link" while its filter word is non-zero (patches P6, P7
 * clear it when the service ends; a start by hand never sets it), and "on" is the service's own word.
 *
 * Thread rules: plat_arm and plat_disarm run on mcp_work and may wait (10 s, 5 s). plat_arm_state never waits (mcp_net calls
 * it). McpArm_DisarmAll runs on mcp_work (the page's toggle-off) or on Rosalina's main thread (PreTerm), before the sockets
 * close. The build without MCP_ARM keeps only the stubs below, so P6 and P7 still compile and always see filter 0. */
#include <3ds.h>
#include <arpa/inet.h>
#include <string.h>
#include "menu.h"
#include "MyThread.h"
#include "minisoc.h"
#include "input_redirection.h"
#include "gdb/server.h"
#include "menus/miscellaneous.h"
#include "menus/debugger.h"
#include "mcp_glue.h"
#include "plat.h"

#ifdef MCP_ARM
extern GDBServer gdbServer; /* menus/debugger.c */
MyThread *debuggerCreateSocketThread(void); /* upstream menus/debugger.c: not in a header */
MyThread *debuggerCreateDebugThread(void);
#include "arm_filter.h"

#define IR_START_WAIT_NS (10LL * 1000 * 1000 * 1000)  /* the menu's wait for the input thread */
#define DBG_START_WAIT_NS (5LL * 1000 * 1000 * 1000)  /* the menu's wait for the GDB server */
#define STOP_WAIT_NS (2LL * 1000 * 1000 * 1000)       /* the menu's join timeout for the debugger */
#define IR_STOP_WAIT_NS (5LL * 1000 * 1000 * 1000)    /* the menu's join timeout for input */
#define TICK_MS 2000u                                  /* McpArm_Tick looks at the address this often */

static volatile u32 g_ir_filter;  /* host order; 0 = started by hand or off. Set before the thread starts; the thread clears it (P6) */
static u32 g_ir_ip;               /* network order: the address the input socket was bound to (mcp_work only) */
static u32 g_next_tick_ms;        /* mcp_work only */
static u32 g_busy;                /* one ARM or DISARM at a time; the stop path sets it for good */

static bool claim(void)
{
    u32 zero = 0u;
    return __atomic_compare_exchange_n(&g_busy, &zero, 1u, false, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);
}

static void release(void)
{
    __atomic_store_n(&g_busy, 0u, __ATOMIC_SEQ_CST);
}

static void fail(PlatArmResult *out, unsigned i, int code)
{
    out->state[i] = 3u;
    out->code[i] = (int32_t)code;
}

/* ---- input ---- */
static Result ir_start(u32 filter)
{
    Result res;
    __atomic_store_n(&g_ir_filter, filter, __ATOMIC_SEQ_CST);
    res = InputRedirection_DoOrUndoPatches();
    if (R_SUCCEEDED(res))
    {
        res = svcCreateEvent(&inputRedirectionThreadStartedEvent, RESET_STICKY);
        if (R_SUCCEEDED(res))
        {
            g_ir_ip = McpNet_Ip();
            inputRedirectionCreateThread();
            res = svcWaitSynchronization(inputRedirectionThreadStartedEvent, IR_START_WAIT_NS);
            if (res == 0)
                res = (Result)inputRedirectionStartResult;
            if (res != 0)
            {
                svcCloseHandle(inputRedirectionThreadStartedEvent);
                (void)InputRedirection_DoOrUndoPatches();
                inputRedirectionEnabled = false;
            }
            inputRedirectionStartResult = 0;
        }
    }
    if (res != 0)
        __atomic_store_n(&g_ir_filter, 0u, __ATOMIC_SEQ_CST);
    else
        miscellaneousMenu.items[2].title = "Stop InputRedirection"; /* as the menu shows it (question 8) */
    return res;
}

static Result ir_stop(void)
{
    Result res = InputRedirection_Disable(IR_STOP_WAIT_NS);
    __atomic_store_n(&g_ir_filter, 0u, __ATOMIC_SEQ_CST);
    if (R_SUCCEEDED(res))
        miscellaneousMenu.items[2].title = "Start InputRedirection";
    return res;
}

static void arm_input(uint32_t peer, PlatArmResult *out)
{
    Result res;
    if (menuIsOpen())
    {
        fail(out, 0u, PLAT_E_BUSY);
        return;
    }
    if (inputRedirectionEnabled)
    {
        out->state[0] = 2u;
        if (g_ir_filter != 0u)
            __atomic_store_n(&g_ir_filter, peer, __ATOMIC_SEQ_CST); /* by the link: follow the new control address (question 2) */
        return;
    }
    res = ir_start(peer);
    if (res != 0)
        fail(out, 0u, (int)res);
    else
        out->state[0] = 1u;
}

/* ---- debugger ---- */
static void arm_debugger(uint32_t peer, PlatArmResult *out)
{
    Result res;
    Handle handles[3];
    s32 idx;
    if (menuIsOpen())
    {
        fail(out, 1u, PLAT_E_BUSY);
        return;
    }
    if (gdbServer.super.running)
    {
        out->state[1] = 2u;
        if (gdbServer.super.accept_filter != 0u)
            gdbServer.super.accept_filter = peer;
        return;
    }
    res = GDB_InitializeServer(&gdbServer);
    if (R_SUCCEEDED(res))
    {
        gdbServer.super.accept_filter = peer; /* after server_init's memset, before the threads run */
        handles[0] = gdbServer.super.started_event;
        handles[1] = gdbServer.super.shall_terminate_event;
        handles[2] = preTerminationEvent;
        debuggerCreateSocketThread();
        debuggerCreateDebugThread();
        res = svcWaitSynchronizationN(&idx, handles, 3, false, DBG_START_WAIT_NS);
        if (res == 0)
            res = gdbServer.super.init_result;
    }
    if (res != 0)
    {
        gdbServer.super.accept_filter = 0u;
        fail(out, 1u, (int)res);
    }
    else
        out->state[1] = 1u;
}

int plat_has_arm(void)
{
    return 1;
}

int plat_arm(unsigned bits, uint32_t peer_addr, PlatArmResult *out)
{
    if (out == NULL || (bits & ~(PLAT_ARM_INPUT | PLAT_ARM_DEBUGGER)) != 0u)
        return PLAT_E_INVAL;
    memset(out, 0, sizeof *out);
    if (!claim())
    {
        if (bits & PLAT_ARM_INPUT)
            fail(out, 0u, PLAT_E_BUSY);
        if (bits & PLAT_ARM_DEBUGGER)
            fail(out, 1u, PLAT_E_BUSY);
        return PLAT_OK;
    }
    if (bits & PLAT_ARM_INPUT)
        arm_input(peer_addr, out);
    if (bits & PLAT_ARM_DEBUGGER)
        arm_debugger(peer_addr, out);
    release();
    return PLAT_OK;
}

static void disarm_input(PlatArmResult *out)
{
    Result res;
    if (!inputRedirectionEnabled || g_ir_filter == 0u)
    {
        out->state[0] = 2u; /* off, or on by hand: not ours */
        return;
    }
    res = ir_stop();
    if (res != 0)
        fail(out, 0u, (int)res);
    else
        out->state[0] = 1u;
}

static void disarm_debugger(PlatArmResult *out)
{
    Result res;
    if (!gdbServer.super.running || gdbServer.super.accept_filter == 0u)
    {
        out->state[1] = 2u;
        return;
    }
    res = debuggerDisable(STOP_WAIT_NS);
    gdbServer.super.accept_filter = 0u;
    if (res != 0)
        fail(out, 1u, (int)res);
    else
        out->state[1] = 1u;
}

int plat_disarm(unsigned bits, PlatArmResult *out)
{
    if (out == NULL || (bits & ~(PLAT_ARM_INPUT | PLAT_ARM_DEBUGGER)) != 0u)
        return PLAT_E_INVAL;
    memset(out, 0, sizeof *out);
    if (!claim())
    {
        if (bits & PLAT_ARM_INPUT)
            fail(out, 0u, PLAT_E_BUSY);
        if (bits & PLAT_ARM_DEBUGGER)
            fail(out, 1u, PLAT_E_BUSY);
        return PLAT_OK;
    }
    if (bits & PLAT_ARM_INPUT)
        disarm_input(out);
    if (bits & PLAT_ARM_DEBUGGER)
        disarm_debugger(out);
    release();
    return PLAT_OK;
}

int plat_arm_state(uint8_t st[2])
{
    if (st == NULL)
        return PLAT_E_INVAL;
    st[0] = inputRedirectionEnabled ? (g_ir_filter != 0u ? 2u : 1u) : 0u;
    st[1] = gdbServer.super.running ? (gdbServer.super.accept_filter != 0u ? 2u : 1u) : 0u;
    return PLAT_OK;
}

/* PLAN 4.4: stop what the link started, before the sockets close and miniSocExit. Services on by hand stay as they are. The
 * busy word is taken for good, so no ARM starts a service after this (an ARM in flight is waited for at most one wait). */
void McpArm_DisarmAll(bool final)
{
    PlatArmResult r;
    u32 zero = 0u;
    int spins = 0;
    while (!__atomic_compare_exchange_n(&g_busy, &zero, 1u, false, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST))
    {
        zero = 0u;
        if (++spins > 30) /* 3 s (PreTerm is bounded); then go on without the word */
            break;
        svcSleepThread(100LL * 1000 * 1000);
    }
    memset(&r, 0, sizeof r);
    disarm_input(&r);
    disarm_debugger(&r);
    if (!final)
        release();
}

/* PLAN 2.5 (provisional, row H2): the input socket is bound to the console's address. When that changes, link-armed input is
 * restarted for the same peer. Runs on mcp_work, every pass; looks at most every TICK_MS. */
void McpArm_Tick(void)
{
    u32 now = plat_now_ms();
    u32 ip, filter;
    PlatArmResult r;
    if ((s32)(now - g_next_tick_ms) < 0)
        return;
    g_next_tick_ms = now + TICK_MS;
    filter = g_ir_filter;
    if (!inputRedirectionEnabled || filter == 0u || menuIsOpen())
        return;
    ip = McpNet_Ip();
    if (ip == 0u || ip == g_ir_ip)
        return; /* no address now: wait for one */
    if (!claim())
        return;
    memset(&r, 0, sizeof r);
    if (ir_stop() == 0)
        arm_input(filter, &r);
    release();
}

/* ---- the hunks' calls (P6, P7): addresses arrive in network order ---- */
int McpArm_IrPacket(u32 from_net, u8 *buf, int len)
{
    return arm_ir_packet(g_ir_filter, ntohl(from_net), buf, len < 0 ? 0u : (size_t)len);
}

void McpArm_IrEnded(void)
{
    __atomic_store_n(&g_ir_filter, 0u, __ATOMIC_SEQ_CST);
}

int McpArm_AcceptPeer(u32 filter, u32 peer_net)
{
    return arm_accept(filter, ntohl(peer_net));
}

#else /* no MCP_ARM: the hunks compile, the filter is always 0 (stock behavior), ARM answers UNSUPPORTED */

int plat_has_arm(void)
{
    return 0;
}

int plat_arm(unsigned bits, uint32_t peer_addr, PlatArmResult *out)
{
    (void)bits;
    (void)peer_addr;
    (void)out;
    return PLAT_E_NOSYS;
}

int plat_disarm(unsigned bits, PlatArmResult *out)
{
    (void)bits;
    (void)out;
    return PLAT_E_NOSYS;
}

int plat_arm_state(uint8_t st[2])
{
    (void)st;
    return PLAT_E_NOSYS;
}

void McpArm_DisarmAll(bool final)
{
    (void)final;
}

void McpArm_Tick(void)
{
}

int McpArm_IrPacket(u32 from_net, u8 *buf, int len)
{
    (void)from_net;
    (void)buf;
    (void)len;
    return 1;
}

void McpArm_IrEnded(void)
{
}

int McpArm_AcceptPeer(u32 filter, u32 peer_net)
{
    (void)filter;
    (void)peer_net;
    return 1;
}
#endif
