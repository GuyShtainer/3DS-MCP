/* SPDX-License-Identifier: GPL-3.0-or-later
 * M5-1: a build without MCP_ARM (the h1c, h1b and h1b-sense console sets) answers ARM and DISARM with UNSUPPORTED,
 * reports capability bit 3 clear, reads 0xFF in STATUS bytes 110 and 111, and holds no filter code. Built like
 * test_title_off.
 *
 * What this proves and what it does not (review N5): the CORE answers UNSUPPORTED when the platform says plat_has_arm() == 0
 * (px.arm_enabled = 0, set at run time); -UMCP_ARM only leaves arm_filter.c out of the link. The bit-3 test below is true
 * for any run, because only the glue (mcp_work.c) and the fake set that bit. So the console's off-build stubs in mcp_arm.c
 * and bit 3 as the console sets it have no host check: they are read in review and by the console build (the sets compile).
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/cmd.h"
#include "plat_mem.h"
#include "testmac.h"

#ifdef MCP_ARM
#error "test_arm_off is built without MCP_ARM"
#endif

static Session g_s;
static MacSide g_m;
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

static int collect(void)
{
    size_t got = pump_drain(&g_s, &g_closed, g_out, sizeof g_out);
    return (got == 0u) ? 0 : mac_parse(&g_m, g_out, got, g_f, 8u);
}

static int go(uint8_t type, const uint8_t *p, size_t n)
{
    (void)collect();
    expect(mac_feed(&g_m, g_s.conn, type, 0, p, n) == 0, "feed");
    return collect();
}

int main(void)
{
    uint8_t pl[17];
    int step = 0;
    int n;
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
    mac_init(&g_m);
    px_loop_reset(PX_LOOP_BASE);
    expect(session_open(&g_s, PX_LOOP_BASE, &g_c) == 0 && loop_open(&g_s, &g_m, MCP_ROLE_CONTROL, &step) == 0, "open control");
    memset(pl, 0xC3, 16u);
    pl[16] = 3u;
    n = go(CMD_T_ARM, pl, 17u);
    expect(n == 1 && g_f[0].h.type == PT_ERR && rd_u16(g_f[0].p) == MCP_E_UNSUPPORTED, "ARM: UNSUPPORTED");
    n = go(CMD_T_DISARM, pl, 17u);
    expect(n == 1 && g_f[0].h.type == PT_ERR && rd_u16(g_f[0].p) == MCP_E_UNSUPPORTED, "DISARM: UNSUPPORTED");
    expect(!g_closed && px.arm_calls == 0u, "the session stays open, nothing was armed");
    expect((g_c.caps_extra & CMD_CAP_ARM) == 0u, "capability bit 3 is clear");
    n = go(PT_STATUS, NULL, 0u);
    expect(n == 1 && g_f[0].h.type == PT_OK && g_f[0].h.len > 111u && g_f[0].p[110] == 0xFFu && g_f[0].p[111] == 0xFFu, "STATUS: bytes 110 and 111 read 0xFF");
    printf("test_arm_off: %lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}
