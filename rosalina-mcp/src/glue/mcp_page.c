/*
*   This file is part of Rosalina-MCP, a modified version of Luma3DS v13.4.
*   Copyright (C) 2026 Guy Shtainer
*
*   SPDX-License-Identifier: GPL-3.0-or-later
*
*   This program is free software: you can redistribute it and/or modify
*   it under the terms of the GNU General Public License as published by
*   the Free Software Foundation, either version 3 of the License, or
*   (at your option) any later version.
*
*   Additional Terms 7.b and 7.c of GPLv3 apply to the Luma3DS files this file is built with: this is a
*   modified version, marked as different from the original in the menu title below.
*/

/* The MCP page (PLAN section 8.1, stub for M0b): the menu title, one line of text and, in debug builds, the probe list.
 * Choosing a probe only starts it on a background thread and closes the menu (PLAN section 14, H0): the numbers are
 * taken with the menu shut. */

#include <3ds.h>
#include "draw.h"
#include "menu.h"
#include "fmt.h"
#include "mcp_glue.h"

/* The build name here must equal BUILD_NAME in rosalina-mcp/pins.env; build.sh checks it. */
const char McpPage_MenuTitle[] = "Rosalina-MCP mcp-0 (modified Luma3DS v13.4)";

#ifdef MCP_DEBUG
/* mcp_probe.c (debug builds only). Declared here because M0b-1 adds no header. */
u32 McpProbe_Count(void);
const char *McpProbe_Name(u32 index);
const char *McpProbe_Row(u32 index);
void McpProbe_Start(u32 index);
#endif

#define PAGE_MAX_WAITS 100000u /* each wait is up to 1 s; a hard cap on the loop (C golden rule 2) */
#define RELEASE_POLLS 300u     /* the key-release wait: 300 x 10 ms, then close anyway */
#define ALL_KEYS 0xFFFu /* the 12 pad keys; ZL, ZR and the C-stick (New 3DS) are not read: the page binds none of them */

/* PLAN 8.1: a button that closes the menu must not reach the app beneath. Wait until every key is up, then close. Every
 * menuRequestClose of this page goes through here. */
static void page_close(void)
{
    for (u32 i = 0; i < RELEASE_POLLS && (HID_PAD & ALL_KEYS) != 0u; i++)
        svcSleepThread(10000000ll);
    menuRequestClose();
}

static const char *link_word(u32 *code)
{
    switch (McpMain_State(code))
    {
        case MCP_LINK_OFF: return "off (A = start)";
        case MCP_LINK_STARTING: return "starting";
        case MCP_LINK_SETTLING: return "finishing an interrupted write";
        case MCP_LINK_WAIT_WIFI: return "waiting for Wi-Fi";
        case MCP_LINK_LISTEN_FAILED: return "listen failed 0x";
        case MCP_LINK_READY: return "ready";
        case MCP_LINK_LOW_MEMORY: return "not enough memory, link off";
        case MCP_LINK_START_FAILED: return "paused after a failed start 0x";
        case MCP_LINK_INI_DAMAGED: return "settings file damaged, link off";
        case MCP_LINK_INERT: return "inert: not this Luma";
        case MCP_LINK_SKIPPED: return "skipped (L+Y at boot), A = start";
        case MCP_LINK_PAUSED: return "paused: last start did not finish, A = start";
    }
    return "?";
}

#ifndef MCP_DEBUG
static bool link_startable(void)
{
    return McpMain_Startable();
}
#endif

#ifdef MCP_DEBUG
#define EXTRA_ROWS 2u /* after the probes: start the link, hold memory */
#else
#define EXTRA_ROWS 0u
#endif

static void page_draw(u32 selected)
{
    u32 code = 0;
    const char *word = link_word(&code);
    Draw_Lock();
    Draw_DrawString(10, 10, COLOR_TITLE, McpPage_MenuTitle);
    Draw_DrawFormattedString(10, 30, COLOR_WHITE, "Link:    %s%-6lX   clients %lu          ", word,
                             (code != 0u || McpMain_State(NULL) == MCP_LINK_LISTEN_FAILED ||
                              McpMain_State(NULL) == MCP_LINK_START_FAILED) ? code : 0u,
                             McpMain_ClientCount());
    Draw_DrawFormattedString(10, 42, COLOR_WHITE, "%-36s", /* PLAN 2.4: lasts while free SYSTEM is under the floor */
                             McpWork_Cmd()->low_memory != 0u ? "Low memory (an applet may be open)" : "");
    if (McpNet_BadSockets() != 0u)
        Draw_DrawFormattedString(230, 42, COLOR_WHITE, "not non-blocking, closed: %lu", McpNet_BadSockets());
#ifdef MCP_DEBUG
    Draw_DrawString(10, 52, COLOR_TITLE, "Probes (A = start and close the menu)");
    u32 count = McpProbe_Count();
    for (u32 i = 0; i < count; i++)
    {
        Draw_DrawCharacter(10, 66 + i * SPACING_Y, COLOR_TITLE, i == selected ? '>' : ' ');
        Draw_DrawFormattedString(24, 66 + i * SPACING_Y, COLOR_WHITE, "%-14s %s", McpProbe_Name(i), McpProbe_Row(i));
    }
    Draw_DrawCharacter(10, 66 + count * SPACING_Y, COLOR_TITLE, selected == count ? '>' : ' ');
    Draw_DrawString(24, 66 + count * SPACING_Y, COLOR_WHITE, "link           start the link, close the menu");
    Draw_DrawCharacter(10, 66 + (count + 1u) * SPACING_Y, COLOR_TITLE, selected == count + 1u ? '>' : ' ');
    Draw_DrawString(24, 66 + (count + 1u) * SPACING_Y, COLOR_WHITE, "hold           hold or free 960 KB of arenas");
    Draw_DrawString(10, 66 + (count + 2u) * SPACING_Y + 8, COLOR_WHITE, "Run mem first after a boot. B = back");
#else
    (void)selected;
    Draw_DrawString(10, 52, link_startable() ? COLOR_TITLE : COLOR_WHITE,
                    link_startable() ? "A = start the link, close the menu" : "The link is running or starting");
    Draw_DrawString(10, 66, COLOR_WHITE, "B = back");
#endif
    Draw_FlushFramebuffer();
    Draw_Unlock();
}

static void page_clear(void)
{
    Draw_Lock();
    Draw_ClearFramebuffer();
    Draw_FlushFramebuffer();
    Draw_Unlock();
}

void McpPage_Show(void)
{
    u32 selected = 0;
    page_clear();
    for (u32 waits = 0; waits < PAGE_MAX_WAITS && !menuShouldExit; waits++)
    {
        page_draw(selected);
        u32 pressed = waitInputWithTimeout(1000);
        if (pressed != 0u)
            McpPlat_RandomFeed(pressed);
#ifdef MCP_DEBUG
        u32 count = McpProbe_Count() + EXTRA_ROWS;
        u32 probes = count - EXTRA_ROWS;
        if ((pressed & KEY_DOWN) && count > 0)
            selected = (selected + 1) % count;
        else if ((pressed & KEY_UP) && count > 0)
            selected = (selected + count - 1) % count;
        else if ((pressed & KEY_A) && selected < probes)
        {
            McpProbe_Start(selected);
            page_close();
            return;
        }
        else if ((pressed & KEY_A) && selected == probes)
        {
            McpMain_RequestStart();
            page_close();
            return;
        }
        else if ((pressed & KEY_A) && selected == probes + 1u)
        {
            McpMain_RequestHoldToggle(); /* mcp_work takes or frees the arenas once the menu is shut (P11) */
            page_close();
            return;
        }
#else
        if ((pressed & KEY_A) && link_startable())
        {
            McpMain_RequestStart();
            page_close();
            return;
        }
#endif
        if (pressed & KEY_B)
            return;
    }
}
