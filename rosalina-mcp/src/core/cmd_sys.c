/* SPDX-License-Identifier: GPL-3.0-or-later
 * PING and STATUS (PROTOCOL.md sections 4 and 8). STATUS is answered from memory and never waits for the SD.
 * M1b-2: OP_QUERY (from the op ring and the pending list, in memory), REBOOT, SELF_REMOVE and the SELFTEST fake jobs.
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
    wr_u32(out + 26, (c->journal != NULL) ? c->journal->boot : c->boot_count);
    wr_u32(out + 30, (c->journal != NULL) ? journal_current_line(c->journal) : c->journal_line);
    wr_u32(out + 34, sat32(fr[PLAT_REGION_SYSTEM]));
    wr_u32(out + 38, sat32(fr[PLAT_REGION_BASE]));
    wr_u32(out + 42, sat32(fr[PLAT_REGION_APPLICATION]));
    wr_u32(out + 46, c->sys_floor);
    if (c->job.active) { /* the job the worker is in: kind, bytes done, bytes total, seconds in the current call */
        out[50] = c->job.kind;
        wr_u64(out + 51, c->job.done);
        wr_u64(out + 59, c->job.total);
        wr_u16(out + 67, (uint16_t)((plat_now_ms() - c->job.call_start_ms) / 1000u));
    }
    out[69] = plat_random_source();
    wr_u16(out + 70, c->last_error);
    return (session_ok(s, out, sizeof out) != 0) ? 1 : 0;
}

/* ---- OP_QUERY ----------------------------------------------------------------------------------------------------- */

#define OPQ_PENDING 6u

/* payload: op_id(16). Reply: u8 state, and for state 3 (done with error) the u16 code. Control role. Never touches the SD. */
int cmd_op_query(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    const CmdCtx *c;
    uint8_t out[3];
    uint8_t result = 0;
    unsigned st;
    unsigned i;
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    if (s->role != MCP_ROLE_CONTROL) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    if (h->len != 16u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    c = s->cmd;
    st = JOP_UNKNOWN;
    for (i = 0; i < CMD_PEND_MAX; i++) {
        if (c->pend[i].state == PEND_QUEUED && memcmp(c->pend[i].op_id + 8, payload + 8, 8u) == 0) {
            st = OPQ_PENDING; /* accepted, its `begin` line is not on the card yet */
        }
    }
    if (st != OPQ_PENDING && c->journal != NULL) {
        st = journal_query(c->journal, payload, &result);
    }
    out[0] = (uint8_t)st;
    if (st == JOP_DONE_ERR) {
        wr_u16(out + 1, result);
        return (session_ok(s, out, 3u) != 0) ? 1 : 0;
    }
    return (session_ok(s, out, 1u) != 0) ? 1 : 0;
}

/* ---- REBOOT (PLAN 4.8) ---------------------------------------------------------------------------------------------- */

/* The refusals that change nothing: BUSY during a bulk job (always), RUNNING_TITLE while an application runs unless force.
 * Run when the command is accepted and again when the worker takes it. 0, or the ERR code (detail in *detail). */
static unsigned reboot_refusal(const CmdCtx *c, unsigned flags, uint32_t *detail)
{
    uint64_t tid = 0;
    int rc;
    *detail = 0u;
    if (c->link.bulk_running) {
        return MCP_E_BUSY;
    }
    rc = plat_running_title(&tid);
    if (rc != PLAT_OK) {
        *detail = (uint32_t)rc;
        return MCP_E_IO; /* never guess what runs */
    }
    if (tid != 0u && (flags & REBOOT_FORCE) == 0u) {
        *detail = (uint32_t)tid;
        return MCP_E_RUNNING_TITLE;
    }
    return 0u;
}

/* payload: op_id(16), u8 flags (bit 0 force). */
int cmd_reboot(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    uint32_t detail;
    unsigned code;
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    if (s->role != MCP_ROLE_CONTROL) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    if (h->len != 17u || (payload[16] & ~REBOOT_FORCE) != 0u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    code = reboot_refusal(s->cmd, payload[16], &detail);
    if (code != 0u) {
        return (session_err(s, code, detail) != 0) ? 1 : 0;
    }
    return cmd_s_accept(s, h, payload, JOB_OTHER, payload[16], 0u);
}

/* ---- SELF_REMOVE (PLAN 6.4) ---------------------------------------------------------------------------------------- */

/* payload: op_id(16). Bulk role. */
int cmd_self_remove(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    if (s->role != MCP_ROLE_BULK) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    if (h->len != 16u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    return cmd_s_accept(s, h, payload, JOB_OTHER, 0u, 0u);
}

/* Delete an old rosalina.cxi.off, rename the module to it. The module file is either whole under its own name or whole
 * under the .off name at every point; a failure before the rename leaves it where it was. Returns 0 (finished). */
static void run_self_remove(CmdCtx *c, CmdPend *p)
{
    PlatStat st;
    int rc;
    rc = plat_fs_stat(SELF_REMOVE_CXI, &st);
    if (rc != PLAT_OK) {
        cmd_pend_err(p, (rc == PLAT_E_NOENT) ? MCP_E_NOT_FOUND : MCP_E_IO, (uint32_t)rc);
        return;
    }
    rc = plat_fs_stat(SELF_REMOVE_OFF, &st);
    if (rc == PLAT_OK) {
        if (cmd_journal_step(c, p, JSTEP_DELETE_OLD) != JOURNAL_OK) {
            cmd_pend_err(p, MCP_E_JOURNAL, 0u);
            return;
        }
        rc = plat_fs_delete(SELF_REMOVE_OFF);
    }
    if (rc != PLAT_OK && rc != PLAT_E_NOENT) {
        cmd_pend_err(p, MCP_E_IO, (uint32_t)rc);
        return;
    }
    if (cmd_journal_step(c, p, JSTEP_SWAP) != JOURNAL_OK) {
        cmd_pend_err(p, MCP_E_JOURNAL, 0u);
        return;
    }
    rc = plat_fs_rename(SELF_REMOVE_CXI, SELF_REMOVE_OFF);
    if (rc != PLAT_OK) {
        cmd_pend_err(p, MCP_E_IO, (uint32_t)rc);
        return;
    }
    cmd_pend_ok(p, NULL, 0u);
}

/* ---- SELFTEST: the fake long jobs --------------------------------------------------------------------------------- */

/* payload: op_id(16), u8 selector, u32 argument (seconds). Without MCP_SELFTEST (a release build) it is UNSUPPORTED. */
int cmd_selftest(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
#ifdef MCP_SELFTEST
    uint32_t secs;
    uint8_t sel;
    if (s == NULL || h == NULL || s->cmd == NULL || payload == NULL) {
        return 1;
    }
    if (s->role != MCP_ROLE_CONTROL && s->role != MCP_ROLE_BULK) {
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
    if (h->len != 21u) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    sel = payload[16];
    secs = (s->cmd->test_job_secs != 0u) ? s->cmd->test_job_secs : rd_u32(payload + 17);
    if (sel != SELFTEST_FAKE_HASH && sel != SELFTEST_FAKE_STALL) {
        return (session_err(s, MCP_E_UNSUPPORTED, sel) != 0) ? 1 : 0;
    }
    if (secs == 0u || secs > SELFTEST_MAX_S) {
        return (session_err(s, MCP_E_TOO_BIG, secs) != 0) ? 1 : 0;
    }
    return cmd_s_accept(s, h, payload, (sel == SELFTEST_FAKE_HASH) ? JOB_HASH : JOB_OTHER, sel, secs);
#else
    (void)payload;
    return (s != NULL && h != NULL && session_err(s, MCP_E_UNSUPPORTED, h->type) == 0) ? 0 : 1;
#endif
}

static void start_fake_job(CmdCtx *c, CmdPend *p)
{
    uint32_t now = plat_now_ms();
    memset(&c->job, 0, sizeof c->job);
    c->job.active = 1;
    c->job.kind = p->kind;
    c->job.slot = (uint8_t)(p - c->pend);
    c->job.start_ms = now;
    c->job.call_start_ms = now;
    c->job.end_ms = now + p->arg32 * 1000u;
    c->job.total = p->arg32;
    c->link.bulk_running = 1; /* the fake stands for a bulk job: a sleep hold reason, REBOOT says BUSY */
}

void cmd_job_tick(CmdCtx *c, CmdPend *p, int *finished)
{
    uint32_t now = plat_now_ms();
    uint32_t el = now - c->job.start_ms;
    *finished = 0;
    if ((int32_t)(now - c->job.end_ms) >= 0) {
        c->job.active = 0;
        c->link.bulk_running = 0;
        cmd_pend_ok(p, NULL, 0u);
        *finished = 1;
        return;
    }
    c->job.done = el / 1000u;
    c->job.call_start_ms = (p->arg8 == SELFTEST_FAKE_HASH) ? (now - el % 1000u) : c->job.start_ms;
}

/* ---- the worker's entry points ---------------------------------------------------------------------------------- */

int cmd_exec_sys(CmdCtx *c, CmdPend *p)
{
    uint32_t detail;
    unsigned code;
    switch (p->type) {
    case CMD_T_REBOOT:
        code = reboot_refusal(c, p->arg8, &detail); /* a job may have begun since the command was accepted */
        if (code != 0u) {
            cmd_pend_err(p, code, detail);
        } else {
            p->post = 1u; /* journal begin -> reply OK -> stop path -> journal done -> reset */
            p->reply_close = 1u;
            cmd_pend_ok(p, NULL, 0u);
        }
        return 0;
    case CMD_T_SELF_REMOVE:
        run_self_remove(c, p);
        return 0;
    case CMD_T_SELFTEST:
        start_fake_job(c, p);
        return 1;
    default:
        cmd_pend_err(p, MCP_E_UNSUPPORTED, p->type);
        return 0;
    }
}

/* REBOOT after OK: disarm what the link armed, the stop path, `done`, the reset call (which returns only on failure). */
int cmd_post_sys(CmdCtx *c, CmdPend *p)
{
    PlatArmResult r;
    int rc;
    memset(&r, 0, sizeof r);
    (void)plat_disarm(PLAT_ARM_INPUT | PLAT_ARM_DEBUGGER, &r);
    rc = plat_stop_link();
    if (rc != PLAT_OK) {
        cmd_journal_done(c, p, MCP_E_IO);
        return rc;
    }
    cmd_journal_done(c, p, 0u);
    return plat_reboot();
}
