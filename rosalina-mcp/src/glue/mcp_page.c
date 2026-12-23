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

/* The MCP page (PLAN section 8.1, 8.3): what Guy sees on the bottom screen, as the pure lines of src/core/page.c printed
 * twice a second, and the keys. The page only reads status and sets request bits (McpMain_Request); every file write and every
 * start or stop happens on mcp_work. Every button that closes the menu waits until every key is released first (G0
 * 2026-11-18), so the press never reaches the app beneath. In debug builds START opens the probe list of PLAN section 14:
 * choosing a probe starts it on a background thread and closes the menu, because the numbers are taken with the menu shut. */

#include "small.h"
#include <3ds.h>
#include <string.h>
#include "draw.h"
#include "menu.h"
#include "fmt.h"
#include "minisoc.h"
#include "input_redirection.h"
#include "gdb/server.h"
#include "mcp_glue.h"
#include "session.h"
#include "plat.h"
#include "page.h"
#include "cmd_fs.h"

extern GDBServer gdbServer; /* menus/debugger.c */

/* The build name here must equal BUILD_NAME in rosalina-mcp/pins.env; build.sh checks it. The two texts are writable: the root
 * menu points at them (patch P2), and Mcp_Init puts the inert words in the title (PLAN 3.4). */
char McpPage_MenuTitle[96] = "Rosalina-MCP mcp-0 (modified Luma3DS v13.4)";
char McpPage_ItemName[32] = "MCP...";

void McpPage_SetInert(const char *word)
{
    size_t n;
    if (word == NULL || word[0] == '\0')
        return;
    n = strlen(word);
    if (n >= sizeof McpPage_MenuTitle)
        n = sizeof McpPage_MenuTitle - 1u;
    memcpy(McpPage_MenuTitle, word, n);
    McpPage_MenuTitle[n] = '\0';
}

void McpPage_SetSkipped(bool skipped)
{
    strcpy(McpPage_ItemName, skipped ? "MCP... (skipped this boot)" : "MCP...");
}

#ifdef MCP_TOOL_PROBE
/* mcp_probe.c (builds with the probe tool T1 only). Declared here because M0b-1 adds no header. */
u32 McpProbe_Count(void);
const char *McpProbe_Name(u32 index);
const char *McpProbe_Row(u32 index);
void McpProbe_Start(u32 index);
#endif

#define PAGE_MAX_WAITS 100000u /* each wait is up to 0.5 s; a hard cap on the loop (C golden rule 2) */
#define REDRAW_MS 500          /* PLAN 8.1: the page redraws twice a second */
#define RELEASE_POLLS 300u     /* the key-release wait: 300 x 10 ms, then close anyway */
#define CODE_DELAY_MS 1000u    /* the pairing code appears this long after the page opens (PLAN 8.3) */
#define ALL_KEYS 0xFFFu        /* the 12 pad keys; ZL, ZR and the C-stick (New 3DS) are not read: the page binds none of them */
#define ROW_Y(n) (10u + (n) * SPACING_Y)

/* PLAN 8.1: a button that closes the menu must not reach the app beneath. Wait until every key is up, then close. Every
 * menuRequestClose of this page goes through here. */
static void page_close(void)
{
    for (u32 i = 0; i < RELEASE_POLLS && (HID_PAD & ALL_KEYS) != 0u; i++)
        svcSleepThread(10000000ll);
    menuRequestClose();
}

static PageLink link_of(McpLinkState s)
{
    switch (s)
    {
        case MCP_LINK_STARTING: return PG_STARTING;
        case MCP_LINK_SETTLING: return PG_SETTLING;
        case MCP_LINK_WAIT_WIFI: return PG_WAIT_WIFI;
        case MCP_LINK_LISTEN_FAILED: return PG_LISTEN_FAILED;
        case MCP_LINK_READY: return PG_READY;
        case MCP_LINK_LOW_MEMORY: return PG_LOW_MEMORY;
        case MCP_LINK_START_FAILED: return PG_START_FAILED;
        case MCP_LINK_INI_DAMAGED: return PG_INI_DAMAGED;
        case MCP_LINK_INERT: return PG_INERT;
        case MCP_LINK_SKIPPED: return PG_SKIPPED;
        case MCP_LINK_PAUSED: return PG_PAUSED;
        case MCP_LINK_RELEASED: return PG_RELEASED;
#ifdef MCP_RADIO
        case MCP_LINK_RADIO_OFF:
        {
            PlatRadioState rs;
            memset(&rs, 0, sizeof rs);
            (void)plat_radio_state(&rs);
            return rs.phase == RADIO_PH_ON_RETRY ? PG_RADIO_RETRY : PG_RADIO_OFF; /* the on call keeps failing: the hand text */
        }
#endif
        default: return PG_OFF;
    }
}

/* All page state is static: the menu thread's stack is small, and only this thread touches it. */
static McpIni g_ini;
static char g_line[PAGE_COLS + 1u];
static char g_code[PAIR_CODE_LEN];
static bool g_have_code;
static u32 g_open_ms;
static bool g_folders;
static int g_shown_ready; /* S2: what draw_page last drew: an update offered, and its first 4 SHA bytes; the keys act on this */
static u8 g_shown_sha[4];

static void put(u32 row, u32 color, size_t n)
{
    (void)n;
    Draw_DrawString(10, ROW_Y(row), color, g_line);
}

static void page_clear(void)
{
    Draw_Lock();
    Draw_ClearFramebuffer();
    Draw_FlushFramebuffer();
    Draw_Unlock();
}

/* The pairing code: made once the link is ready and the page has been open a second, never while paired; replaced by the core
 * when it expires; cleared when the page closes (PLAN 8.3). */
static void code_tick(PageLink link, bool paired)
{
    CmdCtx *c = McpWork_Cmd();
    if (paired || link != PG_READY)
    {
        if (g_have_code)
            link_code_clear(c);
        g_have_code = false;
        return;
    }
    if (!g_have_code && (u32)(plat_now_ms() - g_open_ms) >= CODE_DELAY_MS)
        (void)link_code_new(c);
    else if (g_have_code)
        (void)link_code_check(c);
    g_have_code = link_code_text(c, g_code) != 0;
}

static void draw_folders(void)
{
    const GrantList *g = McpMain_Grants();
    u32 n = page_folder_count(g);
    Draw_Lock();
    Draw_DrawString(10, ROW_Y(0), COLOR_TITLE, "Folders the AI may write (R or B: back)");
    for (u32 i = 0; i < n && i < 18u; i++)
    {
        (void)page_folder_line(g, i, g_line, sizeof g_line);
        Draw_DrawString(10, ROW_Y(2u + i), COLOR_WHITE, g_line);
    }
    Draw_FlushFramebuffer();
    Draw_Unlock();
}

static void draw_inert(void)
{
    Draw_Lock();
    Draw_DrawString(10, ROW_Y(0), COLOR_TITLE, McpPage_MenuTitle);
    Draw_DrawString(10, ROW_Y(3), COLOR_WHITE, McpMain_InertWord());
#ifdef MCP_RADIO
    {
        PlatStat st; /* WIRELESS-OFF.md 26.2.4: one stat when the page opens (the SD is up by then), never in Mcp_Init */
        if (plat_fs_stat(RADIO_NOTE_PATH, &st) == PLAT_OK)
        {
            Draw_DrawString(10, ROW_Y(5), COLOR_WHITE, "If MCP turned Wi-Fi off before this restart,");
            Draw_DrawString(10, ROW_Y(6), COLOR_WHITE, "turn it on in HOME Menu settings");
        }
    }
#endif
    Draw_DrawString(10, ROW_Y(8), COLOR_WHITE, "B: back");
    Draw_FlushFramebuffer();
    Draw_Unlock();
}

#ifdef MCP_DEBUG
/* The tools this debug set holds (PLAN 3.5), made at compile time from the switches (never from the tags): T1 T2 T3 T4 T5a
 * T5b T5c, then B for the boot selectors, S for the sensing probes, L for the lossless encoder. */
static const char k_debug_tools[] = "debug tools:"
#ifdef MCP_TOOL_PROBE
    " T1"
#endif
#ifdef MCP_PROBE_NETCMDS
    " T2"
#endif
#ifdef MCP_PROBE_NETLEVERS
    " T3"
#endif
#ifdef MCP_TOOL_HOLD
    " T4"
#endif
#ifdef MCP_SELFTEST
    " T5a"
#endif
#ifdef MCP_SELFTEST_TIMING
    " T5b"
#endif
#ifdef MCP_SELFTEST_RADIO
    " T5c"
#endif
#ifdef MCP_SELFTEST_BOOT
    " B"
#endif
#ifdef MCP_PROBE_SENSE
    " S"
#endif
#ifdef MCP_LOSSLESS
    " L"
#endif
    ;
#endif

static void draw_page(PageLink link, bool paired)
{
    PageLinkIn li;
    u32 code = 0;
    u32 ip = McpNet_Ip();
    u32 st_code = 0;
    (void)McpMain_State(&st_code);
    CmdCtx *c = McpWork_Cmd();
    uint64_t freeb = 0;
    int a_mode;
    PageKeyIn ka;
    size_t n;
    u32 upd_build = 0;
    (void)code;
    memset(&li, 0, sizeof li);
    li.link = link;
    li.code = st_code;
    li.minutes = McpNet_ReleaseLeftMin();
    li.clients = McpMain_ClientCount();
    li.paired = paired ? 1 : 0;
    McpMain_GetIni(&g_ini);
    (void)plat_region_free(PLAT_REGION_SYSTEM, &freeb);
    memset(&ka, 0, sizeof ka);
    ka.link = link;
#ifdef MCP_RADIO
    if (link == PG_RADIO_OFF || link == PG_RADIO_RETRY)
    {
        PlatRadioState rs;
        memset(&rs, 0, sizeof rs);
        (void)plat_radio_state(&rs);
        li.radio_s = rs.left_s;
        li.radio_settle = rs.settle;
        li.radio_boot = rs.boot_line;
        ka.radio_settle = rs.settle;
    }
#endif
    ka.enabled = g_ini.enabled;
    ka.link_running = McpMain_LinkRunning() ? 1 : 0;
    ka.update_ready = cmd_update_info(c, &upd_build, g_shown_sha); /* M6d: only a file that passed the read-back is offered */
    a_mode = page_a_mode(&ka);
    g_shown_ready = (a_mode == PAGE_A_UPDATE); /* a radio state wins over an offer: the page then draws the radio legend */
    Draw_Lock();
    Draw_DrawString(10, ROW_Y(0), COLOR_TITLE, McpPage_MenuTitle);
    n = page_line_mode(g_ini.enabled, g_line, sizeof g_line);
    put(2, COLOR_WHITE, n);
    n = page_line_link(&li, g_line, sizeof g_line);
    put(3, COLOR_WHITE, n);
    n = page_line_wifi(link, ip, g_line, sizeof g_line);
    put(4, COLOR_WHITE, n);
    n = page_line_ports(g_ini.port, g_line, sizeof g_line);
    put(5, COLOR_WHITE, n);
    n = page_line_onoff("Input:      ", inputRedirectionEnabled, g_line, sizeof g_line);
    put(6, COLOR_WHITE, n);
    n = page_line_onoff("Debugger:   ", gdbServer.super.running, g_line, sizeof g_line);
    put(7, COLOR_WHITE, n);
    n = page_line_allowed(&g_ini, g_line, sizeof g_line);
    put(8, COLOR_WHITE, n);
    n = page_line_ai_writes(McpMain_Grants(), g_line, sizeof g_line);
    put(9, COLOR_WHITE, n);
    n = page_line_memory(freeb, McpMem_Floor(), c->low_memory != 0u, g_line, sizeof g_line);
    put(10, COLOR_WHITE, n);
    if (link == PG_LOW_MEMORY) /* PLAN 4.4: the link ended by itself; what it armed stays on for the Mac, and the user is told */
    {
        uint8_t st[2] = { 0u, 0u };
        (void)plat_arm_state(st);
        n = page_line_lost(st[0], st[1], 0, g_line, sizeof g_line);
        put(12, COLOR_WHITE, n);
        n = page_line_lost(st[0], st[1], 1, g_line, sizeof g_line);
        put(16, COLOR_WHITE, n);
    }
#ifdef MCP_RADIO
    if (link == PG_RADIO_OFF || link == PG_RADIO_RETRY) /* the radio text takes rows 11 to 16, the pairing block waits (WIRELESS-OFF.md 26.6) */
    {
        for (u32 row = 0; row < (u32)PAGE_RADIO_ROWS; row++)
        {
            n = page_line_radio(&li, (int)row, g_line, sizeof g_line);
            put(11u + row, COLOR_WHITE, n);
        }
    }
    else
#endif
    if (McpNet_BadSockets() != 0u)
        Draw_DrawFormattedString(10, ROW_Y(11), COLOR_WHITE, "not non-blocking, closed: %-6lu             ", McpNet_BadSockets());
#ifdef MCP_DEBUG
    Draw_DrawString(10, ROW_Y(20), COLOR_WHITE, k_debug_tools);
#endif
#ifdef MCP_RADIO
    if (link != PG_RADIO_OFF && link != PG_RADIO_RETRY)
#endif
    for (u32 row = 0; row < 3u; row++)
    {
        n = page_line_pair(paired ? 1 : 0, (int)row, ip, g_code, g_have_code ? 1 : 0, g_line, sizeof g_line);
        put(13u + row, COLOR_WHITE, n);
    }
    for (u32 row = 0; row < 3u; row++)
    {
        n = (a_mode == PAGE_A_UPDATE) ? page_line_update(upd_build, g_shown_sha, (int)row, g_line, sizeof g_line) /* A and X answer it, B leaves */
                            : page_line_keys(a_mode, (int)row, g_line, sizeof g_line);
        put(17u + row, COLOR_TITLE, n);
    }
    Draw_FlushFramebuffer();
    Draw_Unlock();
}

#ifdef MCP_TOOL_PROBE
#ifdef MCP_TOOL_HOLD
#define EXTRA_ROWS 2u /* after the probes: start the link, hold memory */
#else
#define EXTRA_ROWS 1u /* after the probes: start the link */
#endif

static void probes_draw(u32 selected)
{
    Draw_Lock();
    Draw_DrawString(10, 10, COLOR_TITLE, "Probes (A = start and close the menu)");
    u32 count = McpProbe_Count();
    for (u32 i = 0; i < count; i++)
    {
        Draw_DrawCharacter(10, 24 + i * SPACING_Y, COLOR_TITLE, i == selected ? '>' : ' ');
        Draw_DrawFormattedString(24, 24 + i * SPACING_Y, COLOR_WHITE, "%-14s %s", McpProbe_Name(i), McpProbe_Row(i));
    }
    Draw_DrawCharacter(10, 24 + count * SPACING_Y, COLOR_TITLE, selected == count ? '>' : ' ');
    Draw_DrawString(24, 24 + count * SPACING_Y, COLOR_WHITE, "link           start the link, close the menu");
#ifdef MCP_TOOL_HOLD
    Draw_DrawCharacter(10, 24 + (count + 1u) * SPACING_Y, COLOR_TITLE, selected == count + 1u ? '>' : ' ');
    Draw_DrawString(24, 24 + (count + 1u) * SPACING_Y, COLOR_WHITE, "hold           hold or free 960 KB of arenas");
#endif
    Draw_DrawString(10, 24 + (count + EXTRA_ROWS) * SPACING_Y + 8, COLOR_WHITE, "Run mem first after a boot. B = back");
    Draw_FlushFramebuffer();
    Draw_Unlock();
}

/* true = the menu was closed (a probe or the hold was started). */
static bool probes_page(void)
{
    u32 selected = 0;
    page_clear();
    for (u32 waits = 0; waits < PAGE_MAX_WAITS && !menuShouldExit; waits++)
    {
        u32 count = McpProbe_Count() + EXTRA_ROWS;
        u32 probes = count - EXTRA_ROWS;
        u32 pressed;
        probes_draw(selected);
        pressed = waitInputWithTimeout(1000);
        if ((pressed & KEY_DOWN) && count > 0)
            selected = (selected + 1) % count;
        else if ((pressed & KEY_UP) && count > 0)
            selected = (selected + count - 1) % count;
        else if ((pressed & KEY_A) && selected < probes)
            McpProbe_Start(selected);
        else if ((pressed & KEY_A) && selected == probes)
            McpMain_RequestStart();
#ifdef MCP_TOOL_HOLD
        else if ((pressed & KEY_A) && selected == probes + 1u)
            McpMain_RequestHoldToggle(); /* mcp_work takes or frees the arenas once the menu is shut (P11) */
#endif
        else if (pressed & KEY_B)
            return false;
        if (pressed & KEY_A)
        {
            page_close();
            return true;
        }
    }
    return false;
}
#endif

/* One key press. true = leave the page. */
static bool act(PageAct a, PageLink link)
{
    switch (a)
    {
        case PA_ENABLE: McpMain_Request(MCP_REQ_ENABLE); page_close(); return true;
        case PA_DISABLE: McpMain_Request(MCP_REQ_DISABLE); page_close(); return true;
        case PA_START: McpMain_RequestStart(); page_close(); return true;
        case PA_RESET: McpMain_Request(MCP_REQ_RESET); break;
        case PA_PRESET: McpMain_Request(MCP_REQ_PRESET); break;
        case PA_FORGET: McpMain_Request(MCP_REQ_FORGET); break;
        case PA_NEWCODE:
            if (link == PG_READY)
                g_have_code = link_code_new(McpWork_Cmd()) == 0;
            break;
        case PA_FOLDERS:
            g_folders = !g_folders;
            page_clear();
            break;
        case PA_BACK: return true;
#ifdef MCP_RADIO
        case PA_RADIO_ON: plat_radio_page_on(); break; /* the tick makes the on call; the page stays open and shows the settle line */
#endif
        case PA_UPDATE_USE: McpMain_RequestUpdate(MCP_REQ_UPDATE_USE, g_shown_sha); page_close(); return true; /* M6d: the keys are up before the menu closes (PLAN 8.1) */
        case PA_UPDATE_DISCARD: McpMain_RequestUpdate(MCP_REQ_UPDATE_DISCARD, g_shown_sha); page_close(); return true;
        default: break; /* PA_NONE */
    }
    return false;
}

void McpPage_Show(void)
{
    g_open_ms = plat_now_ms();
    g_have_code = false;
    g_folders = false;
    g_shown_ready = 0;
    page_clear();
    for (u32 waits = 0; waits < PAGE_MAX_WAITS && !menuShouldExit; waits++)
    {
        PageKeyIn ki;
        PageLink link = link_of(McpMain_State(NULL));
        bool paired;
        u32 pressed;
#ifdef MCP_AUTO_UPDATE
        memset(&ki, 0, sizeof ki); /* AU1b B2: the new inputs default to "not a real press" until the AU3 glue sets them */
#endif
        if (link == PG_INERT) /* N1: checked before anything that takes plat_lock (McpPlat_Paired, McpMain_GetIni): an inert boot has no lock set up */
        {
            draw_inert();
            if (waitInputWithTimeout(REDRAW_MS) & KEY_B)
                break;
            continue;
        }
        paired = McpPlat_Paired();
        code_tick(link, paired);
        if (g_folders)
        {
            g_shown_ready = 0; /* the folder view offers nothing */
            draw_folders();
        }
        else
            draw_page(link, paired);
        pressed = waitInputWithTimeout(REDRAW_MS);
        if (pressed == 0u)
            continue;
        McpPlat_RandomFeed(pressed);
#ifdef MCP_TOOL_PROBE
        if ((pressed & KEY_START) && probes_page())
            break;
        if (pressed & KEY_START)
        {
            page_clear();
            continue;
        }
#endif
        ki.link = link;
        McpMain_GetIni(&g_ini);
        ki.enabled = g_ini.enabled;
        ki.link_running = McpMain_LinkRunning() ? 1 : 0;
        ki.update_ready = g_shown_ready; /* S2: what was drawn, not a second read */
        ki.folder_view = g_folders ? 1 : 0;
#ifdef MCP_RADIO
        if (link == PG_RADIO_OFF || link == PG_RADIO_RETRY)
        {
            PlatRadioState rs;
            memset(&rs, 0, sizeof rs);
            (void)plat_radio_state(&rs);
            ki.radio_settle = rs.settle;
        }
        else
            ki.radio_settle = 0u;
#endif
        if (act(page_key(&ki, pressed), link))
            break;
    }
    if (g_have_code)
        link_code_clear(McpWork_Cmd()); /* the code is shown only while the page is open (PLAN 8.3) */
    g_have_code = false;
    memset(g_code, 0, sizeof g_code);
}
