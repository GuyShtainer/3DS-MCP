/* SPDX-License-Identifier: GPL-3.0-or-later
 * ARM, DISARM, QUIET, KEEP_AWAKE and NET_RELEASE (PROTOCOL.md section 4; PLAN 4.2, 4.3, 4.7). Each is one plat.h call plus,
 * where the sleep rule or STATUS needs it, a timer in LinkState. See cmd.h for the payload and reply bytes.
 */
#include "small.h"
#include <string.h>

#include "cmd.h"
#include "cmd_stream.h"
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

#ifdef MCP_RADIO
/* ---- WO-1: RADIO_OFF (WIRELESS-OFF.md 26.2.1; PROTOCOL.md 4). The state machine behind plat_radio_* is the plat's. ---- */

/* The capability: set when the service is usable, cleared otherwise (link start, and the fake's tests). */
void cmd_radio_init(CmdCtx *c)
{
    PlatRadioState st;
    if (c == NULL) {
        return;
    }
    memset(&st, 0, sizeof st);
    if (plat_radio_state(&st) == PLAT_OK && st.usable != 0u) {
        c->caps_extra |= CMD_CAP_RADIO;
    } else {
        c->caps_extra &= ~CMD_CAP_RADIO;
    }
}

/* A bulk job is running, queued or on its way out: bulk_running (a transfer or install holds it), job.active, or any entry of a
 * job kind (JOB_WRITE to JOB_RECOVERY) in any state but free: QUEUED, RUNNING, REPLY, POST or TAKEN. A job queued ahead of the
 * off runs first and could still be in its reply or post when the off is taken (B1, C2b); the radio's own entry is JOB_OTHER and
 * does not count. The same function runs on accept (self NULL: every job entry is ahead) and again in exec (self = the radio's
 * own entry: only entries that arrived before it are ahead; a job queued behind it is dropped by the park, like any NET_RELEASE). */
static int radio_job_busy(const CmdCtx *c, const CmdPend *self)
{
    unsigned i;
    int busy;
    plat_lock();
    busy = (c->link.bulk_running != 0 || c->job.active != 0);
    for (i = 0; i < CMD_PEND_MAX; i++) {
        const CmdPend *p = &c->pend[i];
        if (p->state != PEND_FREE && p->kind >= JOB_WRITE && p->kind <= JOB_RECOVERY && (self == NULL || (int32_t)(p->order - self->order) < 0)) {
            busy = 1;
        }
    }
    plat_unlock();
    return busy;
}

/* Accept checks 3 to 6, in order. 0 = go on, else the BUSY detail. Used on accept (network side, self NULL) and again in exec (worker, self = its entry). */
uint32_t cmd_radio_refusal(CmdCtx *c, const CmdPend *self)
{
    PlatRadioState st;
    if (c == NULL) {
        return RADIO_BUSY_JOB;
    }
    if (radio_job_busy(c, self)) {
        return RADIO_BUSY_JOB;
    }
    memset(&st, 0, sizeof st);
    if (plat_radio_state(&st) == PLAT_OK && st.phase != RADIO_PH_IDLE) {
        return RADIO_BUSY_OFF; /* an off in force, a debug SELFTEST 4 included */
    }
#ifndef MCP_RADIO_UNDER_LOCK
    if (plat_radio_hand_on() != 0) {
        return RADIO_BUSY_HAND;
    }
#endif
    if (plat_radio_forced() != 0) {
        return RADIO_BUSY_FORCED;
    }
    return 0u;
}

int cmd_radio_off(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    uint32_t secs;
    uint32_t why;
    int done;
    int rc;
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    rc = gate(s, h, OP_ID_LEN + 4u, &done);
    if (done != 0) {
        return rc;
    }
    if ((s->cmd->caps_extra & CMD_CAP_RADIO) == 0u) {
        return reply_err(s, MCP_E_UNSUPPORTED, h->type);
    }
    secs = rd_u32(payload + OP_ID_LEN);
    if (secs == 0u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    if (secs < RADIO_SECONDS_MIN || secs > RADIO_SECONDS_MAX) {
        return reply_err(s, MCP_E_TOO_BIG, secs);
    }
    why = cmd_radio_refusal(s->cmd, NULL);
    if (why != 0u) {
        return reply_err(s, MCP_E_BUSY, why);
    }
    return cmd_s_accept(s, h, payload, JOB_OTHER, 0u, secs);
}

/* Bit 0 the stream runs, bit 1 input armed by the link, bit 2 the debugger armed by the link (STATUS bytes 118, 110, 111). */
static uint8_t radio_stops(const CmdCtx *c)
{
    uint8_t arm[2] = { 0u, 0u };
    uint8_t bits = (stream_running(c) != 0) ? 1u : 0u;
    if (plat_arm_state(arm) == PLAT_OK) {
        bits = (uint8_t)(bits | ((arm[0] == 2u) ? 2u : 0u) | ((arm[1] == 2u) ? 4u : 0u));
    }
    return bits;
}

/* The worker's half: ask again, write the note, answer OK with what will stop. */
int cmd_exec_radio(CmdCtx *c, CmdPend *p)
{
    uint8_t note[RADIO_NOTE_LEN];
    uint8_t out[8];
    uint32_t why;
    int rc;
    if (c == NULL || p == NULL) {
        return 0;
    }
    why = cmd_radio_refusal(c, p);
    if (why != 0u) {
        cmd_pend_err(p, MCP_E_BUSY, why); /* byte 130 is not touched: nothing was tried */
        return 0;
    }
    memset(note, 0, sizeof note);
    wr_u32(note, RADIO_NOTE_MAGIC);
    wr_u32(note + 4, (c->journal != NULL) ? c->journal->boot : c->boot_count);
    wr_u32(note + 8, p->arg32);
    rc = plat_radio_note_write(note);
    if (rc != PLAT_OK) {
        c->radio.note_failed = 1u; /* STATUS byte 130 = 9 */
        cmd_pend_err(p, MCP_E_IO, (uint32_t)rc);
        return 0;
    }
    c->radio.note_failed = 0u;
    memset(out, 0, sizeof out);
    wr_u32(out, p->arg32);
    out[4] = radio_stops(c);
    p->post = 1u; /* OK first; then the post step makes the off call */
    p->reply_close = 1u;
    cmd_pend_ok(p, out, sizeof out);
    return 0;
}

/* The OK did not reach the Mac: nothing was turned off, the note goes (the caller writes `cancel`). */
void cmd_radio_undelivered(CmdCtx *c, CmdPend *p)
{
    if (c == NULL || p == NULL || p->type != CMD_T_RADIO_OFF) {
        return;
    }
    (void)plat_radio_note_delete();
}

/* Step 3: disarm, park, off call (all behind plat_radio_off). The `done` line is deferred (3e): copy what it needs first. */
int cmd_post_radio(CmdCtx *c, CmdPend *p)
{
    unsigned disarm = 0u;
    int made;
    if (c == NULL || p == NULL) {
        return -1;
    }
    plat_lock();
    c->radio.pending_done = 1u;
    c->radio.type = CMD_T_RADIO_OFF;
    c->radio.secs = p->arg32;
    c->radio.t0_ms = plat_now_ms();
    memcpy(c->radio.op_id, p->op_id, sizeof c->radio.op_id);
    plat_unlock();
    made = plat_radio_off(p->arg32, &disarm);
    if (made == 0) {
        (void)plat_radio_note_delete(); /* the plat has resumed the network; its state says why (done FAILED, detail, end 7 or 8) */
    }
    return (made != 0) ? 0 : -1;
}

/* Every worker pass (only while the service runs): write the `done` line the post owes once the plat has a verdict. The plat's own
 * machine is stepped by plat_radio_tick, called by the plat's work tick on every pass, started or not (S1), never from here. */
void cmd_radio_tick(CmdCtx *c)
{
    PlatRadioState st;
    CmdPend q;
    unsigned code;
    int owed;
    if (c == NULL) {
        return;
    }
    plat_lock();
    owed = (c->radio.pending_done != 0u);
    plat_unlock();
    if (!owed) {
        return;
    }
    memset(&st, 0, sizeof st);
    if (plat_radio_state(&st) != PLAT_OK) {
        return;
    }
    if (st.done == RADIO_DONE_PENDING) {
        /* L4: no verdict yet. Inside the backstop keep waiting; past it the result is not known, unless the plat never ran the off. */
        if ((uint64_t)(uint32_t)(plat_now_ms() - c->radio.t0_ms) < (uint64_t)c->radio.secs * 1000u + RADIO_BACKSTOP_EXTRA_MS) {
            return;
        }
        code = (st.phase == RADIO_PH_IDLE) ? (unsigned)MCP_E_IO : (unsigned)RADIO_RESULT_UNKNOWN;
    } else {
        code = (st.done == RADIO_DONE_OK) ? 0u : (unsigned)MCP_E_IO;
    }
    memset(&q, 0, sizeof q);
    q.type = c->radio.type;
    memcpy(q.op_id, c->radio.op_id, sizeof q.op_id);
    cmd_journal_done(c, &q, code);
    plat_lock();
    c->radio.pending_done = 0u;
    plat_unlock();
}
#endif
