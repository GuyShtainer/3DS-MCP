/* SPDX-License-Identifier: GPL-3.0-or-later
 * M7-1 ruling 2026-11-20: a build without MCP_TITLES (the h1c, h1b and h1b-sense console sets) answers the four title frames
 * with the unknown-command error (UNSUPPORTED), reports capability bits 6 to 8 clear, and holds no title code (cmd_title.c,
 * cia.c and plat_am.c are not linked). Built the way test_shot_nolz is built for lossless.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/cmd_title.h"
#include "plat_mem.h"
#include "testmac.h"

#ifdef MCP_TITLES
#error "test_title_off is built without MCP_TITLES"
#endif

#define NS 4
static Session g_s[NS];
static MacSide g_m[NS];
static CmdCtx g_c;
static Journal g_j;
static uint8_t g_out[4096];
static RFrame g_f[8];
static int g_closed;
static unsigned long g_checks;
static int g_failed;

static void expect(int cond, const char *what)
{
    g_checks++;
    if (!cond) {
        printf("FAIL %s\n", what);
        g_failed++;
    }
}

static int collect(int i)
{
    size_t got = pump_drain(&g_s[i], &g_closed, g_out, sizeof g_out);
    return (got == 0u) ? 0 : mac_parse(&g_m[i], g_out, got, g_f, 8u);
}

static int go(int i, uint8_t type, const uint8_t *p, size_t n)
{
    (void)collect(i);
    expect(mac_feed(&g_m[i], g_s[i].conn, type, 0, p, n) == 0, "feed");
    return collect(i);
}

static unsigned err_of(int n)
{
    if (n != 1 || g_f[0].h.type != PT_ERR || g_f[0].h.len != 6u) {
        return 0xFFFFu;
    }
    return rd_u16(g_f[0].p);
}

int main(void)
{
    uint8_t pl[65];
    int step = 0;
    px_fake_reset();
    px.manual_time = 1;
    px.have_key = 1;
    tm_key(px.key);
    px.arm_enabled = 0;
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    (void)journal_load(&g_j, 1u);
    cmd_init(&g_c, 1u, journal_current_line(&g_j), 1024u * 1024u, px.now_ms);
    g_c.journal = &g_j;
    g_c.auto_worker = 0;
    mac_init(&g_m[0]);
    px_loop_reset(PX_LOOP_BASE);
    expect(session_open(&g_s[0], PX_LOOP_BASE, &g_c) == 0 && loop_open(&g_s[0], &g_m[0], MCP_ROLE_BULK, &step) == 0, "open bulk");
    mac_init(&g_m[1]);
    px_loop_reset(PX_LOOP_BASE + 1);
    expect(session_open(&g_s[1], PX_LOOP_BASE + 1, &g_c) == 0 && loop_open(&g_s[1], &g_m[1], MCP_ROLE_CONTROL, &step) == 0, "open control");
    memset(pl, 0, sizeof pl);
    expect(err_of(go(1, CMD_T_TITLE_LIST, pl, 4u)) == MCP_E_UNSUPPORTED, "TITLE_LIST: UNSUPPORTED");
    expect(err_of(go(0, CMD_T_INSTALL_BEGIN, pl, 65u)) == MCP_E_UNSUPPORTED, "INSTALL_BEGIN: UNSUPPORTED");
    expect(err_of(go(0, CMD_T_INSTALL_END, NULL, 0u)) == MCP_E_UNSUPPORTED, "INSTALL_END: UNSUPPORTED");
    expect(err_of(go(0, CMD_T_TITLE_DELETE, pl, 25u)) == MCP_E_UNSUPPORTED, "TITLE_DELETE: UNSUPPORTED");
    expect(!g_closed, "the session stays open");
    expect((g_c.caps_extra & TITLE_CAPS) == 0u, "capability bits 6 to 8 are clear");
    expect(!plat_mem_exists("/luma/mcp/owned.txt"), "no owned list");
    printf("test_title_off: %lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}
