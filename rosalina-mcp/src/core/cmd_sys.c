/* SPDX-License-Identifier: GPL-3.0-or-later
 * PING and STATUS (PROTOCOL.md sections 4 and 8). STATUS is answered from memory and never waits for the SD.
 */
#include <string.h>

#include "cmd.h"
#include "plat.h"

static uint32_t sat32(uint64_t v)
{
    return (v > 0xFFFFFFFFu) ? 0xFFFFFFFFu : (uint32_t)v;
}

int cmd_ping(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    (void)payload;
    if (s == NULL || h == NULL) {
        return 1;
    }
    if (h->len != 0u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    return (session_ok(s, NULL, 0) != 0) ? 1 : 0;
}

int cmd_status(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    uint8_t out[CMD_STATUS_LEN];
    const CmdCtx *c;
    uint64_t fr[3] = { 0, 0, 0 };
    unsigned i;
    (void)payload;
    if (s == NULL || h == NULL || s->cmd == NULL) {
        return 1;
    }
    if (h->len != 0u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    if (s->role != MCP_ROLE_CONTROL) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    c = s->cmd;
    for (i = 0; i < 3u; i++) {
        if (plat_region_free(i, &fr[i]) != PLAT_OK) {
            fr[i] = 0;
        }
    }
    memset(out, 0, sizeof out);
    wr_u16(out + 0, (uint16_t)MCP_BUILD_NUMBER);
    out[2] = (uint8_t)MCP_LUMA_MAJOR;
    out[3] = (uint8_t)MCP_LUMA_MINOR;
    out[4] = (uint8_t)MCP_LUMA_COMMIT0;
    out[5] = (uint8_t)MCP_LUMA_COMMIT1;
    out[6] = (uint8_t)MCP_LUMA_COMMIT2;
    out[7] = (uint8_t)MCP_LUMA_COMMIT3;
    wr_u32(out + 8, (uint32_t)(plat_now_ms() - c->link_start_ms) / 1000u);
    wr_u32(out + 12, plat_clock_secs2000());
    wr_u64(out + 16, plat_ticks());
    wr_u16(out + 24, (uint16_t)(c->state_flags | MCP_SF_PAIRED | (c->link.code_active ? MCP_SF_CODE_SHOWN : 0u)));
    /* an authenticated session means a key exists */
    wr_u32(out + 26, c->boot_count);
    wr_u32(out + 30, c->journal_line);
    wr_u32(out + 34, sat32(fr[PLAT_REGION_SYSTEM]));
    wr_u32(out + 38, sat32(fr[PLAT_REGION_BASE]));
    wr_u32(out + 42, sat32(fr[PLAT_REGION_APPLICATION]));
    wr_u32(out + 46, c->sys_floor);
    /* 50..68: no job exists yet (job 0, done 0, total 0, 0 s in a call) */
    out[69] = plat_random_source();
    wr_u16(out + 70, c->last_error);
    return (session_ok(s, out, sizeof out) != 0) ? 1 : 0;
}
