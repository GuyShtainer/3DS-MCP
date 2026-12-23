/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title.
*/


/* boot.log (PLAN 8.2, 4.1): the steps of the last start, for diagnosis from the SD. One line per step: "b=<boot> t=<ms> <step> <value>".
 * When mcp_work begins its boot sequence, the file is renamed to boot.prev.log if a boot marker is there (a failed start), then
 * deleted, and it is appended to after that; a page-started link adds its own
 * lines to the same file. It stops growing at BOOT_LOG_MAX. No console detail goes in it: step names and numbers only.
 * SD rule (PLAN 2.3): every function here is called from mcp_work only. A log that cannot be written is dropped; the start
 * never waits on it. Also makes the two folders the link needs when they are missing. */

#include "small.h"
#include <3ds.h>
#include "mcp_glue.h"
#include "plat.h"
#include "autostart.h"

#define BOOT_LOG_PATH "/3ds-mcp/link/boot.log"
#define BOOT_LOG_PREV "/3ds-mcp/link/boot.prev.log"
#define BOOT_LOG_MAX 16384u /* a debug sitting is hours at most; past this the lines stop, the file does not grow */

/* "/luma/mcp" for mcp.ini and the key, "/3ds-mcp/link" for the journal, epoch, boot.log and the marker. A folder that is
 * there answers PLAT_E_EXIST, which is fine. */
void McpBoot_MakeFolders(void)
{
    (void)plat_fs_mkdir("/luma");
    (void)plat_fs_mkdir("/luma/mcp");
    (void)plat_fs_mkdir("/3ds-mcp");
    (void)plat_fs_mkdir("/3ds-mcp/link");
}

static u32 g_boot; /* the boot count of every line: the last count written until start_link writes this start's */

void McpBoot_SetBoot(u32 boot)
{
    g_boot = boot;
}

/* A failed start's marker is still there: keep its log as boot.prev.log before the fresh log starts. Returns the rename result. */
int McpBoot_KeepPrev(void)
{
    (void)plat_fs_delete(BOOT_LOG_PREV);
    return plat_fs_rename(BOOT_LOG_PATH, BOOT_LOG_PREV);
}

void McpBoot_Reset(void)
{
    (void)plat_fs_delete(BOOT_LOG_PATH); /* a missing file is the normal case */
}

void McpBoot_Log(const char *name, u32 value, bool hex)
{
    char line[96];
    size_t n = bootlog_step(line, sizeof line, g_boot, plat_now_ms(), name, value, hex ? 1 : 0);
    PlatStat st;
    PlatFile f;
    if (n == 0u)
        return;
    if (plat_fs_stat(BOOT_LOG_PATH, &st) != PLAT_OK)
        st.size = 0;
    if (st.size >= BOOT_LOG_MAX)
        return;
    if (plat_fs_open(BOOT_LOG_PATH, PLAT_O_RDWR | PLAT_O_CREATE, &f) != PLAT_OK)
        return;
    (void)plat_fs_write(f, st.size, line, n);
    (void)plat_fs_close(f);
}
