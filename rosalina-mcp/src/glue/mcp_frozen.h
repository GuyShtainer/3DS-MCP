/* SPDX-License-Identifier: GPL-3.0-or-later
 * AU3a: the one dedicated frozen header (frozen.list). It holds what the frozen glue files share with each other and with
 * the changing code: the one trial handle, the two flags, and the numbers the frozen code needs that live in changing headers.
 * Whole inside MCP_AUTO_UPDATE, so a release build never sees it. Every copied number is checked against its source by a
 * _Static_assert in mcp_main.c (the path by the host test). */
#ifndef MCP_FROZEN_H
#define MCP_FROZEN_H
#ifdef MCP_AUTO_UPDATE
#include <3ds.h>
#include "trial.h"

#define MCP_FROZEN_MARKER_PATH "/3ds-mcp/link/starting"
#define MCP_FROZEN_LUMA_MAJOR 13u
#define MCP_FROZEN_LUMA_MINOR 4u
#define MCP_FROZEN_LUMA_COMMIT0 0xB3u
#define MCP_FROZEN_LUMA_COMMIT1 0x28u
#define MCP_FROZEN_LUMA_COMMIT2 0x21u
#define MCP_FROZEN_LUMA_COMMIT3 0x31u

extern Trial g_mcp_trial;       /* the one trial handle */
extern volatile u32 g_mcp_stop; /* the module is being stopped (set by the stop path, read by TrialFs_Rename / Reboot) */
extern volatile u32 g_mcp_gap;  /* 1 between the two renames of a rollback (rosalina.cxi moved aside, the copy not yet back) */

/* AU3b: the link-state numbers the frozen early file writes (mcp_glue.h's MCP_LINK_* hold the same numbers; AU3b2 asserts it) */
#define MCP_FROZEN_LINK_OFF 0u
#define MCP_FROZEN_LINK_STARTING 1u
#define MCP_FROZEN_LINK_READY 5u
#define MCP_FROZEN_LINK_INERT 9u

/* defined in mcp_early.c; the changing code reads them (and sets g_mcp_state, g_mcp_code, g_mcp_ask_now) */
extern Handle g_mcp_work_event;
extern bool g_mcp_work_made;
extern volatile u32 g_mcp_state, g_mcp_code, g_mcp_inert, g_mcp_check_done, g_mcp_ask_now, g_mcp_runner;
extern LightLock g_mcp_plat_lock, g_mcp_mem_lock;
/* what the boot check saw, for the unfrozen side's log */
typedef struct {
    u32 sys_ok, ly, samples, rec_seen, act, thread_ok;
} McpFrozenBoot;
extern McpFrozenBoot g_mcp_boot;

/* the frozen early file's own entries, and the two hand-offs it calls (frozen.list: handoff) */
void Mcp_Init(void);
void McpWork_ThreadMain(void);
void Mcp_StartWork(void);   /* the changing code's start of the link: the last call of the work thread */
void Mcp_InertNotice(void); /* the title hand-off of the inert path */

u64 McpFrozen_NowMs(void);
int McpFrozen_ResetBlocked(void); /* mcp_early.c: 1 = no restart now (debugger, an app open, or unknown); TrialFs_Reboot asks it first */
void McpTrial_LockInit(void);
#endif /* MCP_AUTO_UPDATE */
#endif
