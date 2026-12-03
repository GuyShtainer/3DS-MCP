/* SPDX-License-Identifier: GPL-3.0-or-later
 * LF-1: a build without MCP_LAUNCH (the console sets that do not carry the launcher) answers APP_LAUNCH (0x44) and APP_CLOSE (0x45)
 * with the unknown-command error (UNSUPPORTED) on both roles, keeps capability bit 15 clear even when the glue calls cmd_app_init,
 * and links no launcher code (cmd_app.c is not in this build's list). Built the way test_title_off is built for titles.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/cmd_app.h"
#include "plat_mem.h"
#include "testmac.h"

#ifdef MCP_LAUNCH
#error "test_app_off is built without MCP_LAUNCH"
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
    uint8_t pl[40];
    int step = 0;
    uint32_t line0;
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
    cmd_app_init(&g_c); /* the build without the launcher: a no-op */
    mac_init(&g_m[0]);
    px_loop_reset(PX_LOOP_BASE);
    expect(session_open(&g_s[0], PX_LOOP_BASE, &g_c) == 0 && loop_open(&g_s[0], &g_m[0], MCP_ROLE_BULK, &step) == 0, "open bulk");
    mac_init(&g_m[1]);
    px_loop_reset(PX_LOOP_BASE + 1);
    expect(session_open(&g_s[1], PX_LOOP_BASE + 1, &g_c) == 0 && loop_open(&g_s[1], &g_m[1], MCP_ROLE_CONTROL, &step) == 0, "open control");
    line0 = journal_current_line(&g_j);
    memset(pl, 0, sizeof pl);
    expect(CMD_T_APP_LAUNCH == 0x44u && CMD_T_APP_CLOSE == 0x45u, "the ids are 0x44 and 0x45");
    expect(err_of(go(1, CMD_T_APP_LAUNCH, pl, 36u)) == MCP_E_UNSUPPORTED, "APP_LAUNCH (control): UNSUPPORTED");
    expect(err_of(go(1, CMD_T_APP_CLOSE, pl, 24u)) == MCP_E_UNSUPPORTED, "APP_CLOSE (control): UNSUPPORTED");
    expect(err_of(go(0, CMD_T_APP_LAUNCH, pl, 36u)) == MCP_E_UNSUPPORTED, "APP_LAUNCH (bulk): UNSUPPORTED");
    expect(err_of(go(0, CMD_T_APP_CLOSE, pl, 24u)) == MCP_E_UNSUPPORTED, "APP_CLOSE (bulk): UNSUPPORTED");
    expect(err_of(go(1, CMD_T_APP_LAUNCH, pl, 3u)) == MCP_E_UNSUPPORTED, "a short APP_LAUNCH is no BAD_FRAME here: the type is unknown");
    expect(!g_closed, "the session stays open");
    expect((g_c.caps_extra & CMD_CAP_APP) == 0u, "capability bit 15 is clear");
    expect(CMD_CAP_APP == (1u << 15), "bit 15 is the launcher's");
    expect(journal_current_line(&g_j) == line0, "no journal line was written");
    expect(cmd_app_is_type(CMD_T_APP_LAUNCH) == 0 && cmd_app_is_type(CMD_T_APP_CLOSE) == 0, "the stub knows no app type");
    /* LF-2B F1: a build without MCP_LAUNCH never fills STATUS byte 94: it stays 0xFF whatever runs (the release build is unchanged) */
    {
        unsigned i, ff = 0;
        px.running_title = 0x0004000000F00099ull; /* a made-up id */
        expect(go(1, PT_STATUS, NULL, 0u) == 1 && g_f[0].h.type == PT_OK && g_f[0].h.len >= 102u, "STATUS answers");
        for (i = 94; i < 102u && g_f[0].h.len >= 102u; i++) {
            ff += (g_f[0].p[i] == 0xFFu);
        }
        expect(ff == 8u, "no MCP_LAUNCH: STATUS bytes 94..101 stay 0xFF");
    }
    printf("test_app_off: %lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}
