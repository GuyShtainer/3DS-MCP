/* SPDX-License-Identifier: GPL-3.0-or-later
 * ARM, DISARM, QUIET, KEEP_AWAKE and NET_RELEASE (PROTOCOL.md section 4; PLAN 4.2, 4.3, 4.7). Each is one plat.h call plus,
 * where the sleep rule or STATUS needs it, a timer in LinkState. See cmd.h for the payload and reply bytes.
 */
#include <string.h>

#include "cmd.h"
#include "plat.h"

#define OP_ID_LEN 16u

static int reply_err(Session *s, unsigned code, uint32_t detail)
{
    return (session_err(s, code, detail) != 0) ? 1 : 0;
}

/* The checks every command here shares: a control session, a payload of exactly want bytes. Returns 0 to go on, else the
 * value cmd_* must return (0 keep after a role refusal, 1 close). */
static int gate(Session *s, const ProtoHeader *h, size_t want, int *done)
{
    *done = 1;
    if (s->role != MCP_ROLE_CONTROL) {
        return reply_err(s, MCP_E_UNSUPPORTED, h->type);
    }
    if (h->len != want) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    *done = 0;
    return 0;
}

int cmd_arm(Session *s, const ProtoHeader *h, const uint8_t *payload, int disarm)
{
    PlatArmResult r;
    uint8_t out[CMD_ARM_REPLY_LEN];
    unsigned bits;
    unsigned i;
    int done;
    int rc;
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    if (s->role == MCP_ROLE_CONTROL && !plat_has_arm()) {
        return reply_err(s, MCP_E_UNSUPPORTED, h->type); /* before M5: capability bit 3 is clear */
    }
    rc = gate(s, h, OP_ID_LEN + 1u, &done);
    if (done != 0) {
        return rc;
    }
    bits = payload[OP_ID_LEN]; /* the op id (first 16 bytes) is M1b-2's */
    if (bits == 0u || (bits & ~(PLAT_ARM_INPUT | PLAT_ARM_DEBUGGER)) != 0u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    memset(&r, 0, sizeof r);
    if (!disarm && !s->cmd->link.control_addr_ok) { /* the filter needs the control connection's address */
        return reply_err(s, MCP_E_IO, (uint32_t)PLAT_E_IO);
    }
    rc = disarm ? plat_disarm(bits, &r) : plat_arm(bits, s->cmd->link.control_addr, &r);
    if (rc == PLAT_E_NOSYS) {
        return reply_err(s, MCP_E_UNSUPPORTED, h->type);
    }
    if (rc != PLAT_OK) {
        return reply_err(s, MCP_E_IO, (uint32_t)rc);
    }
    for (i = 0; i < 2u; i++) {
        out[5u * i] = r.state[i];
        wr_u32(out + 5u * i + 1u, (uint32_t)r.code[i]);
    }
    return (session_ok(s, out, sizeof out) != 0) ? 1 : 0;
}

int cmd_quiet(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    LinkState *l;
    uint32_t ms;
    int done;
    int rc;
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    rc = gate(s, h, 4u, &done);
    if (done != 0) {
        return rc;
    }
    l = &s->cmd->link;
    ms = rd_u32(payload);
    rc = plat_quiet(ms);
    if (rc != PLAT_OK) {
        return reply_err(s, MCP_E_IO, (uint32_t)rc);
    }
    l->quiet_on = (ms != 0u);
    l->quiet_until_ms = plat_now_ms() + ms;
    return (session_ok(s, NULL, 0) != 0) ? 1 : 0;
}

int cmd_keep_awake(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    LinkState *l;
    uint32_t min;
    int done;
    int rc;
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    rc = gate(s, h, 2u, &done);
    if (done != 0) {
        return rc;
    }
    l = &s->cmd->link;
    min = rd_u16(payload);
    if (min > KEEP_AWAKE_MAX_MIN) {
        return reply_err(s, MCP_E_TOO_BIG, min);
    }
    rc = plat_keep_awake(min);
    if (rc != PLAT_OK) {
        return reply_err(s, MCP_E_IO, (uint32_t)rc);
    }
    l->keep_on = (min != 0u);
    l->keep_until_ms = plat_now_ms() + min * 60000u; /* a renewal moves it: it expires 30 minutes after the last call */
    return (session_ok(s, NULL, 0) != 0) ? 1 : 0;
}

int cmd_net_release(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    PlatArmResult r;
    LinkState *l;
    uint32_t min;
    int done;
    int rc;
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    rc = gate(s, h, OP_ID_LEN + 2u, &done);
    if (done != 0) {
        return rc;
    }
    l = &s->cmd->link;
    min = rd_u16(payload + OP_ID_LEN);
    if (min == 0u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    if (min > NET_RELEASE_MAX_MIN) {
        return reply_err(s, MCP_E_TOO_BIG, min);
    }
    if (session_ok(s, NULL, 0) != 0) {
        return 1; /* the Mac never heard OK: the link stays as it is */
    }
    memset(&r, 0, sizeof r);
    (void)plat_disarm(PLAT_ARM_INPUT | PLAT_ARM_DEBUGGER, &r); /* only what the link armed; NOSYS before M5 is fine */
    if (plat_net_release(min) == PLAT_OK) {
        l->release_on = 1;
        l->release_until_ms = plat_now_ms() + min * 60000u;
    }
    return 1; /* this connection ends; the glue closes the others */
}
