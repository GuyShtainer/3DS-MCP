/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/

/* What the console glue files share (PLAN section 2.2): one header, no state of its own. The pure-C core never
 * includes it; it reaches the console only through plat.h. Thread map (PLAN 2.3): mcp_work (prio 0x30, core 1) owns
 * the SD, the journal and the worker; mcp_net (prio 0x21, core 1) owns every socket; the page runs on Luma's menu
 * thread and only reads the status words below and asks for a start. */
#ifndef MCP_GLUE_H
#define MCP_GLUE_H

#include <3ds.h>
#include "cmd.h"

#define MCP_CORE_SYS 1
#define MCP_PRIO_NET 0x21
#define MCP_PRIO_WORK 0x30
#define MCP_PRIO_ENC 0x3F

/* Link status words (PLAN 8.1). The page prints them; the code is the last error where the word has one. */
typedef enum {
    MCP_LINK_OFF = 0,
    MCP_LINK_STARTING,
    MCP_LINK_SETTLING,       /* finishing an interrupted write (PLAN 4.1 step 5) */
    MCP_LINK_WAIT_WIFI,      /* mcp_net: Wi-Fi is not connected */
    MCP_LINK_LISTEN_FAILED,  /* mcp_net: Wi-Fi is up and the listen failed; code = the last error */
    MCP_LINK_READY,
    MCP_LINK_LOW_MEMORY,     /* below the floor plus the socket block: link off */
    MCP_LINK_START_FAILED,   /* a start step failed; code = the call's result */
    MCP_LINK_INI_DAMAGED     /* mcp.ini is there and does not parse: the link stays off (PLAN 8.2) */
} McpLinkState;

/* ---- mcp_main.c ---- */
void Mcp_Init(void);       /* patch P3: creates mcp_work and returns; reads no file */
void Mcp_OnPreTerm(void);  /* patch P5: stops the link, bounded wait */
void McpMain_RequestStart(void); /* the page's A: start the link for this boot; ignored while it runs */
void McpMain_SetState(McpLinkState s, u32 code);
McpLinkState McpMain_State(u32 *code);
u32 McpMain_ClientCount(void);
void McpMain_SetClientCount(u32 n);
bool McpMain_StopRequested(void);
bool McpMain_StartRequested(void); /* the worker: a start was asked for */
void McpMain_EndStart(void);       /* the worker: the start ended (ok or failed); a new request is allowed */
Handle McpMain_WorkEvent(void);
#ifdef MCP_DEBUG
void McpMain_RequestHoldToggle(void); /* the debug page: hold or free the arenas after the menu closes */
bool McpMain_TakeHoldRequest(void);
#endif

/* ---- mcp_work.c ---- */
void McpWork_ThreadMain(void);
CmdCtx *McpWork_Cmd(void);

/* ---- mcp_net.c ---- */
void McpEnc_ThreadMain(void);
void McpStream_StartThread(void);      /* mcp_enc: core 3 first, core 1 when that is refused */
void McpStream_Attach(struct CmdCtx *c); /* start_link: after cmd_init */
void McpStream_Detach(struct CmdCtx *c); /* mcp_net teardown: stop, wait until nothing is in the stream or a JPEG shot */
int McpStream_Core(void);              /* the core mcp_enc runs on (-1 = not started); the STATUS table has no byte for it */
void McpNet_ThreadMain(void);
Result McpNet_Start(u32 port);
void McpNet_Wake(void);
Result McpNet_Join(s64 timeout_ns);
u32 McpNet_BadSockets(void); /* sockets closed because O_NONBLOCK did not set (named on the page) */

/* ---- mcp_mem.c ---- */
#define MCP_FLOOR_DEFAULT 0x800000u /* PLAN 2.4: 8 MB, a build constant; mcp.ini may only raise it */
#define MCP_SOC_BLOCK 0x60000u      /* the socket block miniSocInit takes */
/* PLAN 2.4 (G1 rev4): the total-held cap is a value the core reads (CmdCtx.held_cap; 0 = none, the default); the applet room
 * is the most the long holds (job, stream output, stream snapshot) may add up to, a measured margin under what H1a-8 left
 * with the browser open (1,372,160 B less 60 KB). Only a shot goes above it, and only for its own send. */
#ifndef MCP_HELD_CAP
#define MCP_HELD_CAP 0u
#endif
#define MCP_APPLET_ROOM 0x140000u /* 1,310,720 B */
#define MCP_BURST_FALLBACK 1075200u /* a burst arena that cannot be mapped at its own address uses the shot arena up to this */
enum { MCP_ARENA_JOB = 0, MCP_ARENA_STREAM_OUT, MCP_ARENA_STREAM_SNAP, MCP_ARENA_SHOT, MCP_ARENA_BURST, MCP_ARENA_COUNT };
void McpMem_Init(void);
void McpMem_SetFloor(u32 bytes);
u32 McpMem_Floor(void);
bool McpMem_SocFloorOk(void); /* free SYSTEM >= floor + socket block (or the block is already held) */
void *McpMem_Take(unsigned which, u32 bytes); /* NULL when refused */
void McpMem_Give(unsigned which);
void McpMem_GiveAll(void);
void McpMem_SetHeldCap(u32 bytes); /* 0 = no cap beyond the floor; counts every arena, the debug hold and the shot included */
u32 McpMem_HeldTotal(void);        /* bytes held in all arenas, whole 4096-byte pages: CmdCtx.held_total */
/* CmdCtx.burst_take / burst_give: the burst arena at its own address (VA 0x0E800000), or the shot arena up to
 * MCP_BURST_FALLBACK bytes when that cannot be mapped. Taken only when nothing else is held, outside the cap and the room;
 * while it is held no other arena is taken. NULL when refused. */
uint8_t *McpMem_BurstTake(size_t bytes);
void McpMem_BurstGive(uint8_t *p);
#ifdef MCP_DEBUG
bool McpMem_DebugHoldToggle(void); /* debug switch: hold the job, stream and snapshot arenas (960 KB); true = held now */
#endif

/* ---- mcp_plat.c ---- */
void McpPlat_Init(void);
int McpPlat_LoadKey(void);

#endif
