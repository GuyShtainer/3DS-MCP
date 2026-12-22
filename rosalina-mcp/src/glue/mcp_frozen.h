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

u64 McpFrozen_NowMs(void);
void McpTrial_LockInit(void);
#endif /* MCP_AUTO_UPDATE */
#endif
