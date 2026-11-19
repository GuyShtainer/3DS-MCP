/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* Start-up and stop of the link (PLAN 4.1, 4.4). Mcp_Init (patch P3) runs in Rosalina's main() before the service loop:
 * it makes the lock, one event and the thread mcp_work, and returns. It reads no file. In this build the link starts
 * only when the page asks (McpMain_RequestStart): no autostart, no mcp.ini write. Mcp_OnPreTerm (patch P5) runs in the
 * pre-termination handler: it tells mcp_net to stop and waits for it a bounded time. */

#include <3ds.h>
#include "menu.h"
#include "MyThread.h"
#include "mcp_glue.h"

#define WORK_STACK 0x4000u
#define PRETERM_WAIT_NS 2000000000ll

static u8 CTR_ALIGN(8) g_work_stack[WORK_STACK];
static MyThread g_work_thread;
static Handle g_work_event;
static bool g_work_made;
static volatile u32 g_stop;
static volatile u32 g_start_req;
static volatile u32 g_state;
static volatile u32 g_code;
static volatile u32 g_clients;
#ifdef MCP_DEBUG
static volatile u32 g_hold_req;
#endif

void McpMain_SetState(McpLinkState s, u32 code)
{
    g_code = code;
    g_state = (u32)s;
}

McpLinkState McpMain_State(u32 *code)
{
    if (code != NULL)
        *code = g_code;
    return (McpLinkState)g_state;
}

u32 McpMain_ClientCount(void)
{
    return g_clients;
}

void McpMain_SetClientCount(u32 n)
{
    g_clients = n;
}

bool McpMain_StopRequested(void)
{
    return g_stop != 0u || preTerminationRequested;
}

Handle McpMain_WorkEvent(void)
{
    return g_work_event;
}

#ifdef MCP_DEBUG
void McpMain_RequestHoldToggle(void)
{
    g_hold_req = 1u;
    if (g_work_event != 0)
        (void)svcSignalEvent(g_work_event);
}

bool McpMain_TakeHoldRequest(void)
{
    if (g_hold_req == 0u)
        return false;
    g_hold_req = 0u;
    return true;
}
#endif

bool McpMain_StartRequested(void)
{
    return g_start_req != 0u;
}

void McpMain_EndStart(void)
{
    g_start_req = 0u;
}

/* The page's A. One start per request; the worker clears the request when the start ends (ok or failed), so a failed
 * start can be asked for again. Nothing here blocks. */
void McpMain_RequestStart(void)
{
    McpLinkState s = McpMain_State(NULL);
    if (!g_work_made || g_start_req != 0u)
        return;
    if (s != MCP_LINK_OFF && s != MCP_LINK_LOW_MEMORY && s != MCP_LINK_START_FAILED && s != MCP_LINK_INI_DAMAGED)
        return;
    g_start_req = 1u;
    McpMain_SetState(MCP_LINK_STARTING, 0);
    (void)svcSignalEvent(g_work_event); /* the wait has a timeout, so a refused signal only delays the start */
}

void Mcp_Init(void)
{
    McpPlat_Init();
    if (R_FAILED(svcCreateEvent(&g_work_event, RESET_ONESHOT)))
    {
        g_work_event = 0;
        return; /* the link stays off; Rosalina's own menus are untouched */
    }
    g_work_made = R_SUCCEEDED(MyThread_Create(&g_work_thread, McpWork_ThreadMain, g_work_stack, WORK_STACK,
                                              MCP_PRIO_WORK, MCP_CORE_SYS));
    McpStream_StartThread();
}

/* PLAN 4.4: stop the stream, end the bulk job, close sockets, miniSocExit, free any arena. mcp_net does all of that
 * when it sees the stop flag; this waits for it up to two seconds and goes on either way (Luma is ending). */
void Mcp_OnPreTerm(void)
{
    g_stop = 1u;
    if (g_work_event != 0)
        (void)svcSignalEvent(g_work_event);
    McpNet_Wake();
    (void)McpNet_Join(PRETERM_WAIT_NS);
}
