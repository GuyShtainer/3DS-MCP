/* SPDX-License-Identifier: GPL-3.0-or-later
 * AU2a C30: a build without MCP_AUTO_UPDATE (every console set until AU3) answers UPDATE_APPLY (0x52) and UPDATE_COMMIT (0x53) with the
 * unknown-command error (UNSUPPORTED) on both roles, even with the file layer attached, keeps capability bit 16 clear, and sends STATUS of
 * 136 bytes (120 when built without the radio too: test_update_off_nr). No trial code is linked (trial.c and plat_trial.c are not in the list).
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/cmd_fs.h"
#include "plat_mem.h"
#include "testmac.h"

#ifdef MCP_AUTO_UPDATE
#error "test_update_off is built without MCP_AUTO_UPDATE"
#endif

#define NS 4
static Session g_s[NS];
static MacSide g_m[NS];
static CmdCtx g_c;
static CmdFs g_fs;
static uint8_t g_arena[4096];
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
    uint8_t pl[16];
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
    cmd_fs_init(&g_c, &g_fs, g_arena, sizeof g_arena, 1); /* the file layer is there: the types are unknown anyway */
    mac_init(&g_m[0]);
    px_loop_reset(PX_LOOP_BASE);
    expect(session_open(&g_s[0], PX_LOOP_BASE, &g_c) == 0 && loop_open(&g_s[0], &g_m[0], MCP_ROLE_BULK, &step) == 0, "open bulk");
    mac_init(&g_m[1]);
    px_loop_reset(PX_LOOP_BASE + 1);
    expect(session_open(&g_s[1], PX_LOOP_BASE + 1, &g_c) == 0 && loop_open(&g_s[1], &g_m[1], MCP_ROLE_CONTROL, &step) == 0, "open control");
    line0 = journal_current_line(&g_j);
    memset(pl, 0, sizeof pl);
    expect(err_of(go(0, 0x52u, pl, 12u)) == MCP_E_UNSUPPORTED, "UPDATE_APPLY (bulk), right length: UNSUPPORTED");
    expect(err_of(go(0, 0x53u, pl, 4u)) == MCP_E_UNSUPPORTED, "UPDATE_COMMIT (bulk), right length: UNSUPPORTED");
    expect(err_of(go(1, 0x52u, pl, 12u)) == MCP_E_UNSUPPORTED, "UPDATE_APPLY (control): UNSUPPORTED");
    expect(err_of(go(1, 0x53u, pl, 4u)) == MCP_E_UNSUPPORTED, "UPDATE_COMMIT (control): UNSUPPORTED");
    expect(err_of(go(0, 0x52u, pl, 3u)) == MCP_E_UNSUPPORTED, "a short UPDATE_APPLY is no BAD_FRAME here: the type is unknown");
    expect(!g_closed, "the session stays open");
    expect((g_c.caps_extra & (1u << 16)) == 0u, "capability bit 16 is clear");
    expect(journal_current_line(&g_j) == line0, "no journal line was written");
    expect(cmd_fs_is_type(0x52u) == 0 && cmd_fs_is_type(0x53u) == 0, "the file layer knows neither type");
    expect(go(1, PT_STATUS, NULL, 0u) == 1 && g_f[0].h.type == PT_OK, "STATUS answers");
#ifdef MCP_RADIO
    expect(CMD_STATUS_LEN == 136u && g_f[0].h.len == 136u, "STATUS is 136 bytes (the radio's block, no trial bytes)");
#else
    expect(CMD_STATUS_LEN == 120u && g_f[0].h.len == 120u, "no radio: STATUS is 120 bytes");
#endif
    printf("test_update_off: %lu checks, %d failed\n", g_checks, g_failed);
    return g_failed != 0;
}
