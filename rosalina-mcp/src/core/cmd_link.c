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
    unsigned bits;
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
    bits = payload[OP_ID_LEN];
    if (bits == 0u || (bits & ~(PLAT_ARM_INPUT | PLAT_ARM_DEBUGGER)) != 0u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    if (!disarm && !s->cmd->link.control_addr_ok) { /* the filter needs the control connection's address */
        return reply_err(s, MCP_E_BUSY, 1u); /* N2: a refusal, nothing changed; detail 1 = no control address */
    }
    return cmd_s_accept(s, h, payload, JOB_OTHER, (uint8_t)bits, s->cmd->link.control_addr);
}

/* The worker's half of ARM and DISARM, NET_RELEASE; the post step of NET_RELEASE. */
static int exec_arm(CmdPend *p)
{
    PlatArmResult r;
    uint8_t out[CMD_ARM_REPLY_LEN];
    unsigned i;
    int rc;
    memset(&r, 0, sizeof r);
    rc = (p->type == CMD_T_DISARM) ? plat_disarm(p->arg8, &r) : plat_arm(p->arg8, p->arg32, &r);
    if (rc == PLAT_E_NOSYS) {
        cmd_pend_err(p, MCP_E_UNSUPPORTED, p->type);
    } else if (rc != PLAT_OK) {
        cmd_pend_err(p, MCP_E_IO, (uint32_t)rc);
    } else {
        for (i = 0; i < 2u; i++) {
            out[5u * i] = r.state[i];
            wr_u32(out + 5u * i + 1u, (uint32_t)r.code[i]);
        }
        cmd_pend_ok(p, out, sizeof out);
    }
    return 0;
}

int cmd_exec_link(CmdCtx *c, CmdPend *p)
{
    (void)c;
    if (p->type == CMD_T_NET_RELEASE) {
        p->post = 1u; /* OK first; then disarm, release, `done` */
        p->reply_close = 1u;
        cmd_pend_ok(p, NULL, 0u);
        return 0;
    }
    return exec_arm(p);
}

int cmd_post_link(CmdCtx *c, CmdPend *p)
{
    PlatArmResult r;
    int rc;
    memset(&r, 0, sizeof r);
    (void)plat_disarm(PLAT_ARM_INPUT | PLAT_ARM_DEBUGGER, &r); /* only what the link armed; NOSYS before M5 is fine */
    rc = plat_net_release(p->arg32);
    if (rc == PLAT_OK) {
        uint32_t until = plat_now_ms() + p->arg32 * 60000u;
        plat_lock(); /* B1: mcp_net reads the release time */
        c->link.release_on = 1;
        c->link.release_until_ms = until;
        plat_unlock();
    }
    cmd_journal_done(c, p, (rc == PLAT_OK) ? 0u : (unsigned)MCP_E_IO);
    return rc;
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
    if (ms > QUIET_MAX_MS) { /* N1: the signed due() would read a deadline over 2^31 ms as passed */
        return reply_err(s, MCP_E_TOO_BIG, ms);
    }
    rc = plat_quiet(ms);
    if (rc != PLAT_OK) {
        return reply_err(s, MCP_E_IO, (uint32_t)rc);
    }
    plat_lock(); /* mcp_enc reads both (stream_want_frame) */
    l->quiet_on = (ms != 0u);
    l->quiet_until_ms = plat_now_ms() + ms;
    plat_unlock();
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
    min = rd_u16(payload + OP_ID_LEN);
    if (min == 0u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    if (min > NET_RELEASE_MAX_MIN) {
        return reply_err(s, MCP_E_TOO_BIG, min);
    }
    return cmd_s_accept(s, h, payload, JOB_OTHER, 0u, min);
}
