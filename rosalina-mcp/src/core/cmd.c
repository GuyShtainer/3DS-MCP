/* SPDX-License-Identifier: GPL-3.0-or-later
 * Command dispatch, see cmd.h.
 */
#include "cmd.h"

#include <string.h>

void cmd_init(CmdCtx *c, uint32_t boot_count, uint32_t journal_line, uint32_t sys_floor, uint32_t link_start_ms)
{
    if (c == NULL) {
        return;
    }
    memset(c, 0, sizeof *c);
    c->boot_count = boot_count;
    c->journal_line = journal_line;
    c->sys_floor = sys_floor;
    c->link_start_ms = link_start_ms;
}

int cmd_dispatch(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    if (s == NULL || h == NULL || (payload == NULL && h->len > 0u) || s->state != SESS_AUTHED) {
        return 1;
    }
    switch (h->type) {
    case PT_PING:
        return cmd_ping(s, h, payload);
    case PT_STATUS:
        return cmd_status(s, h, payload);
    case CMD_T_SHOT:
        return cmd_shot(s, h, payload);
    case CMD_T_ARM:
        return cmd_arm(s, h, payload, 0);
    case CMD_T_DISARM:
        return cmd_arm(s, h, payload, 1);
    case CMD_T_QUIET:
        return cmd_quiet(s, h, payload);
    case CMD_T_KEEP_AWAKE:
        return cmd_keep_awake(s, h, payload);
    case CMD_T_NET_RELEASE:
        return cmd_net_release(s, h, payload);
    default:
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
}
