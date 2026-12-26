/* SPDX-License-Identifier: GPL-3.0-or-later
 * The title commands (M7-1). See cmd_title.h for the wire forms and the threads. PLAN 7.1 to 7.3, 9.3; PROTOCOL.md 4, 5, 6.3, 10.
 *
 * Shape of an install (INSTALL_BEGIN, then DATA, then INSTALL_END):
 *   step 2 (worker, exec_begin): every refusal. Nothing is journaled or changed on a refusal. On OK the AM session, the job
 *          arena and link.bulk_running are taken (bulk_running first, in one locked step, then the arena) and phase 1 is sent.
 *   header (mcp_net, cmd_title_data): the first hdr_len bytes of the file go into CmdTitle.hdr.
 *   step 4 (worker, cmd_title_pump): cia_check (BAD_CIA changes nothing), the `begin` line, the `delete-old` line and the old
 *          copy's deletion for a replace, AM start, the header written, phase 2 sent.
 *   data   (mcp_net fills the two-half job arena, the worker writes whole halves to AM).
 *   end    (INSTALL_END, worker): last blocks, the hash, the `commit` line, AM finish, owned.txt, `done`.
 * Every way out of an open install goes through cancel_install (AM cancel, the ticket rule, the `cancel` line). The stop rule
 * (PLAN 4.4, N1) is the same path: cmd_title_abandon, never the blanket 5 s cancel of cmd.c.
 */
#include "small.h"
#include "cmd_title.h"

#include <string.h>

#include "cia.h"
#include "cmd.h"
#include "fsseq.h"
#include "numtext.h"
#include "plat.h"


#ifdef MCP_TITLES
#define SD_APP_HIGH TITLE_SD_APP_HIGH

/* ---- small helpers ----------------------------------------------------------------------------------------------- */

static CmdTitle *T(const CmdCtx *c)
{
    return (c != NULL) ? c->title : NULL;
}

static void hex16(uint64_t v, char out[17])
{
    nt_hex_fixed(out, v, 16u);
    out[16] = '\0';
}

static int refuse(Session *s, unsigned code, uint32_t detail)
{
    return (session_err(s, code, detail) != 0) ? 1 : 0;
}

static int bad_frame(Session *s, const ProtoHeader *h)
{
    (void)session_err(s, MCP_E_BAD_FRAME, h->type);
    return 1;
}

int cmd_title_is_type(uint8_t type)
{
    return type >= CMD_T_TITLE_LIST && type <= CMD_T_TITLE_DELETE;
}

int cmd_title_defer_type(uint8_t type)
{
    return type == CMD_T_INSTALL_BEGIN || type == CMD_T_TITLE_DELETE;
}

const char *cmd_title_name(uint8_t type)
{
    switch (type) {
    case CMD_T_TITLE_LIST:
        return "TITLE_LIST";
    case CMD_T_INSTALL_BEGIN:
        return "INSTALL_BEGIN";
    case CMD_T_INSTALL_END:
        return "INSTALL_END";
    case CMD_T_TITLE_DELETE:
        return "TITLE_DELETE";
    default:
        return "?";
    }
}

void cmd_title_init(CmdCtx *c, CmdTitle *t)
{
    if (c == NULL || t == NULL) {
        return;
    }
    int refused = t->am_refused; /* t is a static outside g_cmd: the glue's wipe of g_cmd cannot reach it, a reboot zeroes it */
    memset(t, 0, sizeof *t);
    t->am_refused = refused; /* PLAN 7.2: AM-refused lasts until a reboot, not a link restart (S1) */
    c->title = t;
    c->caps_extra |= TITLE_CAPS; /* the frames exist in this build: bits 6 to 8 of HELLO_R */
}

void cmd_title_set_protect(CmdCtx *c, const uint64_t *ids, unsigned n)
{
    CmdTitle *t = T(c);
    unsigned i;
    if (t == NULL) {
        return;
    }
    t->protect_count = 0u;
    for (i = 0; i < n && i < TITLE_PROTECT_MAX && ids != NULL; i++) {
        t->protect[t->protect_count++] = ids[i];
    }
}

/* One journal line of a title command. 0 or a JOURNAL_E_* code. No journal attached: nothing to write. */
static int wline(CmdCtx *c, uint8_t type, const uint8_t op_id[16], JournalStep step, uint64_t tid, unsigned result)
{
    JournalLine l;
    if (c->journal == NULL) {
        return JOURNAL_OK;
    }
    memset(&l, 0, sizeof l);
    memcpy(l.op_id, op_id, 16u);
    (void)strncpy(l.command, cmd_title_name(type), JOURNAL_COMMAND_MAX);
    hex16(tid, l.target);
    l.step = step;
    l.result = (uint8_t)result;
    l.secs = plat_clock_secs2000();
    return journal_write(c->journal, &l);
}

static void wdone(CmdCtx *c, uint8_t type, const uint8_t op_id[16], uint64_t tid, unsigned result)
{
    JournalLine l;
    if (c->journal == NULL) {
        return;
    }
    memset(&l, 0, sizeof l);
    memcpy(l.op_id, op_id, 16u);
    (void)strncpy(l.command, cmd_title_name(type), JOURNAL_COMMAND_MAX);
    hex16(tid, l.target);
    l.step = JSTEP_DONE;
    l.result = (uint8_t)result;
    l.secs = plat_clock_secs2000();
    if (journal_write(c->journal, &l) != JOURNAL_OK) {
        journal_owe_done(c->journal, &l);
    }
}

static void mark_card(CmdCtx *c)
{
    plat_lock();
    c->sd_dirty = 1;
    plat_unlock();
}

/* ---- the owned list ---------------------------------------------------------------------------------------------- */

static int owned_find(const CmdTitle *t, uint64_t tid)
{
    unsigned i;
    for (i = 0; i < t->owned.count && i < LISTS_MAX_OWNED; i++) {
        if (t->owned.e[i].id == tid) {
            return (int)i;
        }
    }
    return -1;
}

/* Owned only while the version and size AM reports are the ones the list holds (PLAN 7.3). */
static int owned_match(const CmdTitle *t, uint64_t tid, uint16_t ver, uint64_t size)
{
    int i = owned_find(t, tid);
    return i >= 0 && t->owned.e[i].version == ver && t->owned.e[i].size == size;
}

static void owned_remove(CmdTitle *t, uint64_t tid)
{
    int i = owned_find(t, tid);
    if (i >= 0) {
        t->owned.e[i] = t->owned.e[t->owned.count - 1u];
        t->owned.count--;
    }
}

static int owned_save(CmdTitle *t)
{
    size_t len = 0;
    if (owned_format(&t->owned, t->fbuf, sizeof t->fbuf, &len) != 0) {
        return -1;
    }
    return (fsseq_list_replace(TITLE_OWNED_FILE, (const uint8_t *)t->fbuf, len, "end = 1") == FSSEQ_OK) ? 0 : -1;
}

static void owned_load(CmdTitle *t)
{
    PlatStat st;
    PlatFile f;
    size_t got = 0;
    int bad = 0;
    int src;
    memset(&t->owned, 0, sizeof t->owned);
    t->owned_ok = 1;
    src = plat_fs_stat(TITLE_OWNED_FILE, &st);
    if (src == PLAT_E_NOENT) {
        return;
    }
    if (src != PLAT_OK || st.is_dir || st.size > sizeof t->fbuf) {
        bad = 1;
    } else if (plat_fs_open(TITLE_OWNED_FILE, PLAT_O_READ, &f) != PLAT_OK) {
        bad = 1;
    } else {
        if (plat_fs_read(f, 0, t->fbuf, (size_t)st.size, &got) != PLAT_OK || got != (size_t)st.size) {
            bad = 1;
        }
        (void)plat_fs_close(f);
    }
    if (bad || owned_parse((const uint8_t *)t->fbuf, got, &t->owned) != 0) {
        memset(&t->owned, 0, sizeof t->owned); /* fail closed: nothing is owned */
        t->owned_ok = 0;
    }
}

/* ---- AM helpers -------------------------------------------------------------------------------------------------- */

/* The ERR detail of a failed call: AM's own result code as it is (PROTOCOL 5, error 16), a small PLAT_E / JOURNAL_E code positive. */
static uint32_t am_detail(int rc)
{
    return (rc < -0x1000) ? (uint32_t)rc : (uint32_t)(-rc); /* PLAT_E_* / JOURNAL_E_* are small; every other Result is AM's own (N-D) */
}

static void am_note(CmdTitle *t, int rc)
{
    if (rc < 0 && plat_am_is_invalid_state((int32_t)rc)) {
        t->am_refused = 1;
    }
}

/* Is a ticket for tid there? 1 yes, 0 no, negative = the list could not be read. */
static int ticket_has(CmdTitle *t, uint64_t tid)
{
    uint32_t skip = 0u;
    unsigned guard;
    for (guard = 0u; guard < 256u; guard++) {
        uint32_t got = 0u, i;
        int rc = plat_am_ticket_list(skip, t->tk, TITLE_TICKET_PAGE, &got);
        if (rc != PLAT_OK) {
            return rc;
        }
        if (got == 0u) {
            return 0;
        }
        for (i = 0u; i < got && i < TITLE_TICKET_PAGE; i++) {
            if (t->tk[i] == tid) {
                return 1;
            }
        }
        skip += got;
    }
    return PLAT_E_IO;
}

/* The ticket rule (PLAN 7.2 rev3): after the install of tid ended without the title, a ticket for it may be the link's when
 * ticket_before was 0, or the op deleted the old copy (and with it the old ticket). Only when the title is not installed now.
 * 0 = nothing left to do or done; negative = AM's code (the next boot retries). */
static int ticket_rule(CmdTitle *t, uint64_t tid, int ticket_before, int delete_old)
{
    uint16_t ver = 0u;
    uint64_t size = 0u;
    int rc, has;
    if (ticket_before && !delete_old) {
        return 0;
    }
    rc = plat_am_title_info(tid, &ver, &size);
    if (rc < 0) {
        return rc;
    }
    if (rc == 0) {
        return 0; /* the title is installed now: its ticket is not ours to remove */
    }
    has = ticket_has(t, tid);
    if (has <= 0) {
        return has;
    }
    rc = plat_am_delete_ticket(tid);
    if (rc != PLAT_OK) {
        am_note(t, rc);
        return rc;
    }
    return 0;
}

/* ---- the transfer state ------------------------------------------------------------------------------------------ */

static void x_release(CmdCtx *c)
{
    CmdTitle *t = c->title;
    TitleXfer *x = &t->x;
    uint8_t *arena = x->arena;
    if (x->am_open) {
        plat_am_close();
    }
    if (arena != NULL) {
        plat_job_arena_give(arena);
    }
    plat_lock();
    memset(x, 0, sizeof *x); /* TX_IDLE */
    c->link.bulk_running = 0;
    plat_unlock();
}

/* After a failed finish AM may keep the title pending: delete it (this one title only). 0 = nothing pending or removed. */
static int pending_clean(CmdTitle *t, uint64_t tid)
{
    uint32_t got = 0u, k;
    int rc = plat_am_pending_list(t->pend_ids, 16u, &got);
    if (rc != PLAT_OK) {
        return rc;
    }
    for (k = 0u; k < got && k < 16u; k++) {
        if (t->pend_ids[k] == tid) {
            rc = plat_am_delete_pending(tid);
            if (rc != PLAT_OK) {
                am_note(t, rc);
            }
            return rc;
        }
    }
    return (got >= 16u) ? PLAT_E_NOSPC : 0; /* a full read without a match: ours may be beyond it, so unknown, not clean (N-E) */
}

/* Cancel an open install. Returns 0, or MCP_E_AM when AM refused the cancel or a ticket could not be deleted (the `cancel` line
 * then carries it, and the next boot retries). *am_code gets the AM code. Does not release the arena (x_release does).
 * am_failed: the install ended on an AM failure (step 4, or a finish that failed). The `cancel` line then carries MCP_E_AM even
 * when the clean-up worked, and a title AM kept pending after a failed finish is deleted here (B1). */
static unsigned cancel_install(CmdCtx *c, int *am_code, int am_failed)
{
    CmdTitle *t = c->title;
    TitleXfer *x = &t->x;
    unsigned res = 0u;
    int rc;
    *am_code = 0;
    if (!x->started && am_failed && x->am_open) {
        rc = pending_clean(t, x->tid); /* a failed finish, or a start that failed: AM may hold the title */
        if (rc != 0) {
            res = MCP_E_AM;
            *am_code = rc;
        }
    }
    if (x->started) {
        rc = plat_am_cancel();
        x->started = 0;
        if (rc != PLAT_OK) {
            res = MCP_E_AM;
            *am_code = rc;
            t->am_refused = 1; /* a refused cancel: AM is not in a state to install */
        }
    }
    if (res == 0u && x->am_open) {
        rc = ticket_rule(t, x->tid, x->ticket_before, x->delete_old);
        if (rc != 0) {
            res = MCP_E_AM;
            *am_code = rc;
        }
    }
    if (am_failed && res == 0u) {
        res = MCP_E_AM;
    }
    if (x->begun) {
        (void)wline(c, CMD_T_INSTALL_BEGIN, x->op_id, JSTEP_CANCEL, x->tid, res);
        x->begun = 0;
    }
    mark_card(c);
    return res;
}

/* Queue a reply for the connection that owns the transfer: a REPLY entry the network side sends. 0, or -1 (no free entry, or the
 * connection is gone). */
static int push_reply(CmdCtx *c, uint8_t arg8, unsigned code, uint32_t detail, const uint8_t *reply, size_t len, int post)
{
    TitleXfer *x = &c->title->x;
    unsigned i;
    int ok = -1;
    plat_lock();
    if (!x->drop) {
        for (i = 0; i < CMD_PEND_MAX && ok != 0; i++) {
            CmdPend *p = &c->pend[i];
            if (p->state != PEND_FREE) {
                continue;
            }
            memset(p, 0, sizeof *p);
            p->type = (uint8_t)CMD_T_INSTALL_BEGIN;
            p->kind = JOB_INSTALL;
            p->nolog = 1u;
            p->arg8 = arg8;
            p->owner = x->owner;
            p->order = ++c->pend_order;
            p->post = (uint8_t)post;
            p->code = (uint16_t)code;
            p->detail = detail;
            if (reply != NULL && len > 0u && len <= CMD_REPLY_MAX) {
                memcpy(p->reply, reply, len);
                p->reply_len = (uint8_t)len;
            }
            p->state = PEND_REPLY;
            ok = 0;
        }
    }
    plat_unlock();
    return ok;
}

/* The install failed before or after its `begin` line: say so to the Mac (when it is still there), cancel, release. */
static void fail_install(CmdCtx *c, unsigned code, uint32_t detail)
{
    TitleXfer *x = &c->title->x;
    int am_code = 0;
    unsigned cr = cancel_install(c, &am_code, code == MCP_E_AM);
    if (cr != 0u && code == 0u) {
        code = cr;
    }
    (void)push_reply(c, 0u, code, (detail != 0u) ? detail : am_detail(am_code), NULL, 0u, 0);
    (void)x;
    x_release(c);
}

/* ---- the network side: dispatch ---------------------------------------------------------------------------------- */

static int role_ok(uint8_t type, unsigned role)
{
    return (type == CMD_T_TITLE_LIST) ? (role == MCP_ROLE_CONTROL) : (role == MCP_ROLE_BULK);
}

static int claim_req(CmdTitle *t)
{
    int ok = 0;
    plat_lock();
    if (t->req_state == 0) {
        t->req_state = 1;
        ok = 1;
    }
    plat_unlock();
    if (ok) {
        memset(&t->req, 0, sizeof t->req);
    }
    return ok ? 0 : -1;
}

static void drop_req(CmdTitle *t)
{
    plat_lock();
    t->req_state = 0;
    plat_unlock();
}

int cmd_title_busy(const CmdCtx *c)
{
    int b = 0;
    if (c != NULL && c->title != NULL) {
        plat_lock();
        b = (c->title->x.state != TX_IDLE);
        plat_unlock();
    }
    return b;
}

static int fs_busy(const CmdCtx *c)
{
    int b = 0;
    if (c->fs != NULL) {
        plat_lock();
        b = (c->fs->x.state != 0);
        plat_unlock();
    }
    return b;
}

int cmd_title_dispatch(Session *s, const ProtoHeader *h, const uint8_t *pl)
{
    CmdCtx *c = s->cmd;
    CmdTitle *t = T(c);
    int queued = 0;
    int rc;
    uint32_t order;
    if (t == NULL) {
        return refuse(s, MCP_E_UNSUPPORTED, h->type);
    }
    if (!role_ok((uint8_t)h->type, s->role)) {
        return refuse(s, MCP_E_UNSUPPORTED, h->type);
    }
    switch (h->type) {
    case CMD_T_TITLE_LIST: {
        int busy;
        if (h->len != 4u) {
            return bad_frame(s, h);
        }
        plat_lock();
        busy = (t->res_busy || t->x.state != TX_IDLE);
        if (!busy) {
            t->res_busy = 1;
            t->res_owner = s->serial;
        }
        plat_unlock();
        if (busy || fs_busy(c)) {
            if (!busy) {
                cmd_title_res_free(c);
            }
            return refuse(s, MCP_E_BUSY, 0u);
        }
        rc = cmd_w_accept(s, h, JOB_OTHER, 0u, rd_u32(pl), &queued);
        if (!queued) {
            cmd_title_res_free(c);
        } else {
            plat_lock();
            t->res_order = c->pend_order; /* this entry owns the buffer (N7); the accept just numbered it */
            plat_unlock();
        }
        return rc;
    }
    case CMD_T_INSTALL_BEGIN:
        if (h->len != 65u || pl[64] > 1u) {
            return bad_frame(s, h);
        }
        if (claim_req(t) != 0) {
            return refuse(s, MCP_E_BUSY, 0u);
        }
        if (t->x.state != TX_IDLE || fs_busy(c)) {
            drop_req(t);
            return refuse(s, MCP_E_BUSY, 0u);
        }
        t->req.size = rd_u64(pl + 16);
        memcpy(t->req.sha, pl + 24, 32u);
        t->req.tid = rd_u64(pl + 56);
        t->req.replace = pl[64];
        plat_lock();
        order = c->pend_order + 1u;
        t->req.order = order;
        t->req.owner = s->serial;
        t->x.state = TX_STAGED;
        t->x.owner = s->serial;
        t->x.order = order;
        plat_unlock();
        rc = cmd_s_accept_q(s, h, pl, JOB_INSTALL, 0u, 0u, &queued);
        if (!queued) {
            plat_lock();
            t->req_state = 0;
            if (t->x.state == TX_STAGED && t->x.order == order) {
                t->x.state = TX_IDLE;
            }
            plat_unlock();
        }
        return rc;
    case CMD_T_INSTALL_END: {
        int ok;
        if (h->len != 0u) {
            return bad_frame(s, h);
        }
        plat_lock();
        ok = (t->x.state == TX_DATA && t->x.owner == s->serial && !t->x.end_req && t->x.fail == 0u && !t->x.drop);
        if (ok && t->x.recv != t->x.size) {
            ok = -1;
        }
        if (ok == 1) {
            t->x.end_req = 1; /* no more DATA is taken */
        }
        plat_unlock();
        if (ok == 0) {
            return refuse(s, MCP_E_NOT_FOUND, 0u); /* no install is open on this connection */
        }
        if (ok < 0) {
            return refuse(s, MCP_E_BAD_FRAME, h->type); /* fewer bytes than declared */
        }
        rc = cmd_w_accept(s, h, JOB_INSTALL, 0u, 0u, &queued);
        if (!queued) {
            plat_lock();
            t->x.end_req = 0;
            plat_unlock();
        }
        return rc;
    }
    case CMD_T_TITLE_DELETE:
        if (h->len != 25u || pl[24] > 1u) {
            return bad_frame(s, h);
        }
        if (claim_req(t) != 0) {
            return refuse(s, MCP_E_BUSY, 0u);
        }
        if (t->x.state != TX_IDLE || fs_busy(c)) {
            drop_req(t);
            return refuse(s, MCP_E_BUSY, 0u);
        }
        t->req.tid = rd_u64(pl + 16);
        t->req.also_ticket = pl[24];
        plat_lock();
        t->req.order = c->pend_order + 1u;
        t->req.owner = s->serial;
        plat_unlock();
        rc = cmd_s_accept_q(s, h, pl, JOB_TITLE_DELETE, 0u, 0u, &queued);
        if (!queued) {
            drop_req(t);
        }
        return rc;
    default:
        return refuse(s, MCP_E_UNSUPPORTED, h->type);
    }
}

const uint8_t *cmd_title_res(CmdCtx *c)
{
    return (c != NULL && c->title != NULL) ? c->title->res : NULL;
}

void cmd_title_res_free(CmdCtx *c)
{
    if (c != NULL && c->title != NULL) {
        plat_lock();
        c->title->res_busy = 0;
        c->title->res_len = 0u;
        plat_unlock();
    }
}

void cmd_title_res_free_order(CmdCtx *c, uint32_t order)
{
    if (c != NULL && c->title != NULL) {
        plat_lock();
        if (c->title->res_busy && c->title->res_order == order) {
            c->title->res_busy = 0;
            c->title->res_len = 0u;
        }
        plat_unlock();
    }
}

/* The staged request of an entry that is finished with: free it; a transfer that never got past staging is idle again. */
void cmd_title_req_free(CmdCtx *c, const CmdPend *p)
{
    CmdTitle *t = T(c);
    if (t == NULL || p == NULL || !cmd_title_is_type(p->type) || p->type == CMD_T_TITLE_LIST ||
        p->type == CMD_T_INSTALL_END) {
        return;
    }
    plat_lock();
    if (t->req_state != 0 && t->req.order == p->order) {
        t->req_state = 0;
    }
    if (p->type == CMD_T_INSTALL_BEGIN && t->x.state == TX_STAGED && t->x.order == p->order) {
        t->x.state = TX_IDLE;
        t->x.drop = 0;
    }
    plat_unlock();
}

/* ---- delivery and post ------------------------------------------------------------------------------------------- */

/* mcp_net, right after the OK of phase 1 or phase 2 went out. */
void cmd_title_delivered(CmdCtx *c, const CmdPend *p)
{
    CmdTitle *t = T(c);
    if (t == NULL || p == NULL || p->type != CMD_T_INSTALL_BEGIN) {
        return;
    }
    plat_lock();
    if (p->arg8 == 0u && t->x.state == TX_OPENING && t->x.order == p->order) {
        t->x.state = TX_HDR;
    } else if (p->arg8 == 2u && t->x.state == TX_OPENING2) {
        t->x.state = TX_DATA;
    }
    plat_unlock();
}

int cmd_post_title(CmdCtx *c, CmdPend *p)
{
    CmdTitle *t = T(c);
    if (t == NULL || p == NULL || p->type != CMD_T_INSTALL_BEGIN) {
        return 0;
    }
    plat_lock();
    if (p->arg8 == 0u && t->x.state == TX_OPENING && t->x.order == p->order) {
        if (p->owner == 0u) {
            t->x.drop = 1;
        }
        t->x.state = TX_HDR;
    } else if (p->arg8 == 2u && t->x.state == TX_OPENING2) {
        if (p->owner == 0u) {
            t->x.drop = 1;
        }
        t->x.state = TX_DATA;
    }
    plat_unlock();
    return 0;
}

/* The OK never reached the Mac. Phase 1: nothing was begun, the transfer is undone. Phase 2: the install is cancelled. */
void cmd_title_undelivered(CmdCtx *c, CmdPend *p)
{
    CmdTitle *t = T(c);
    int mine;
    if (t == NULL || p == NULL || p->type != CMD_T_INSTALL_BEGIN) {
        return;
    }
    plat_lock();
    mine = (p->arg8 == 0u) ? (t->x.state == TX_OPENING && t->x.order == p->order) : (t->x.state == TX_OPENING2);
    if (mine) {
        t->x.drop = 1;
        t->x.state = (p->arg8 == 0u) ? TX_HDR : TX_DATA;
    }
    plat_unlock();
}

void cmd_title_session_gone(CmdCtx *c, uint32_t serial)
{
    CmdTitle *t = T(c);
    if (t == NULL || serial == 0u) {
        return;
    }
    plat_lock();
    if (t->res_busy && t->res_owner == serial) {
        t->res_busy = 0;
    }
    if (t->req_state != 0 && t->req.owner == serial) {
        unsigned i;
        int has_pend = 0;
        for (i = 0u; i < CMD_PEND_MAX; i++) {
            if (c->pend[i].state != PEND_FREE && c->pend[i].order == t->req.order) {
                has_pend = 1;
            }
        }
        if (!has_pend) { /* the entry was removed before the worker took it (S-A, as cmd_fs.c) */
            t->req_state = 0;
            if (t->x.state == TX_STAGED && t->x.order == t->req.order) {
                t->x.state = TX_IDLE;
                t->x.drop = 0;
            }
        }
    }
    if (t->x.state != TX_IDLE && t->x.owner == serial) {
        if (t->x.state == TX_STAGED) {
            t->x.drop = 1; /* exec_begin may be running: it sees this at its commit and undoes itself; cmd_title_req_free ends it */
        } else {
            t->x.drop = 1;
            t->x.acked = 1; /* mcp_net no longer touches the arena for this connection */
        }
    }
    plat_unlock();
}

/* ---- DATA (mcp_net) ---------------------------------------------------------------------------------------------- */

int cmd_title_owns_write(const CmdCtx *c, uint32_t serial)
{
    int r = 0;
    if (c != NULL && c->title != NULL && serial != 0u) {
        const TitleXfer *x = &c->title->x;
        plat_lock();
        r = (x->owner == serial && (x->state == TX_HDR || x->state == TX_HDR_FULL || x->state == TX_OPENING2 ||
                                    x->state == TX_DATA || x->state == TX_DEAD));
        plat_unlock();
    }
    return r;
}

long cmd_title_data(CmdCtx *c, uint32_t serial, const uint8_t *p, size_t n)
{
    CmdTitle *t = T(c);
    TitleXfer *x;
    int state;
    size_t room, m;
    uint8_t *dst;
    if (t == NULL || (p == NULL && n > 0u) || serial == 0u) {
        return CMD_FS_E_NONE;
    }
    x = &t->x;
    plat_lock();
    state = x->state;
    if (x->owner != serial) {
        plat_unlock();
        return CMD_FS_E_NONE;
    }
    if (state == TX_DEAD || x->fail != 0u) {
        plat_unlock();
        return CMD_FS_E_FAILED;
    }
    if (state == TX_HDR) {
        room = x->hdr_len - x->hdr_got;
        m = (n < room) ? n : room;
        dst = t->hdr + x->hdr_got;
        plat_unlock();
        memcpy(dst, p, m);
        plat_lock();
        x->hdr_got += (uint32_t)m;
        x->recv += m;
        if (x->hdr_got == x->hdr_len) {
            x->state = TX_HDR_FULL;
        }
        plat_unlock();
        return (long)m;
    }
    if (state == TX_HDR_FULL || state == TX_OPENING2) {
        plat_unlock();
        return 0; /* the worker has to take the header first */
    }
    if (state != TX_DATA || x->end_req) {
        plat_unlock();
        return CMD_FS_E_NONE;
    }
    if (n > x->size - x->recv) {
        plat_unlock();
        return CMD_FS_E_OVER;
    }
    room = fsb_prod_room(&x->blk);
    if (room == 0u) {
        plat_unlock();
        return 0;
    }
    m = (n < room) ? n : room;
    dst = fsb_prod_ptr(&x->blk);
    plat_unlock();
    memcpy(dst, p, m);
    plat_lock();
    fsb_prod_add(&x->blk, m);
    x->recv += m;
    if (x->recv == x->size) {
        fsb_prod_end(&x->blk);
    }
    plat_unlock();
    return (long)m;
}

void cmd_title_net_fail(CmdCtx *c, uint32_t serial, unsigned *code, uint32_t *detail)
{
    CmdTitle *t = T(c);
    if (t == NULL || serial == 0u) {
        return;
    }
    plat_lock();
    if (t->x.owner == serial && t->x.state != TX_IDLE) {
        if (code != NULL) {
            *code = (t->x.fail != 0u) ? t->x.fail : MCP_E_IO;
        }
        if (detail != NULL) {
            *detail = t->x.fail_detail;
        }
        t->x.acked = 1;
    }
    plat_unlock();
}

/* ---- the worker: INSTALL_BEGIN step 2 ---------------------------------------------------------------------------- */

static TitleReq *req_of(CmdTitle *t, const CmdPend *p)
{
    return (t->req_state != 0 && t->req.order == p->order) ? &t->req : NULL;
}

static int is_protected(const CmdTitle *t, uint64_t tid)
{
    unsigned i;
    if (tid == TITLE_BUILTIN_PROTECT_FBI) {
        return 1; /* the built-in floor: no mcp.ini line, empty or not, and no deny-all removes it (S-B) */
    }
    for (i = 0u; i < t->protect_count; i++) {
        if (t->protect[i] == tid) {
            return 1;
        }
    }
    return 0;
}

int cmd_title_is_protected(const CmdCtx *c, uint64_t tid)
{
    const CmdTitle *t = T(c);
    return (t != NULL) ? is_protected(t, tid) : (tid == TITLE_BUILTIN_PROTECT_FBI);
}

int cmd_title_owned_id(const CmdCtx *c, uint64_t tid)
{
    const CmdTitle *t = T(c);
    int r;
    if (t == NULL) {
        return 0;
    }
    plat_lock();
    r = (owned_find(t, tid) >= 0);
    plat_unlock();
    return r;
}

/* The shared refusals of INSTALL_BEGIN and TITLE_DELETE that need no AM. 0 = none. */
static unsigned common_refusal(const CmdTitle *t, uint64_t tid)
{
    uint64_t run = 0u;
    if ((uint32_t)(tid >> 32) != SD_APP_HIGH) {
        return MCP_E_SYSTEM_TITLE;
    }
    if (is_protected(t, tid)) {
        return MCP_E_PROTECTED;
    }
    if (plat_running_title(&run) != PLAT_OK || run == tid) {
        return MCP_E_RUNNING_TITLE; /* a title that cannot be read is treated as running: the core never guesses */
    }
    return 0u;
}

static int exec_begin(CmdCtx *c, CmdPend *p)
{
    CmdTitle *t = c->title;
    TitleReq *r = req_of(t, p);
    TitleXfer *x = &t->x;
    uint16_t ver = 0u;
    uint64_t sz = 0u, fr = 0u, tot = 0u;
    uint8_t reply[5];
    unsigned err;
    int rc, avail = 0, installed, owned_was = 0, has, open_here = 0, busy;
    uint8_t *arena;
    size_t cap = 0u;
    if (r == NULL) {
        cmd_pend_err(p, MCP_E_IO, 0u);
        return 0;
    }
    if ((c->perm_bits & 0x80u) != 0u || (c->perm_bits & 0x02u) == 0u) {
        cmd_pend_err(p, MCP_E_PERM_OFF, 0u); /* 0xFF (not read) is off too */
        return 0;
    }
    if (r->size < CIA_ARCHIVE_HEADER || r->size > 0xFFFFFFFFull) {
        cmd_pend_err(p, (r->size > 0xFFFFFFFFull) ? MCP_E_TOO_BIG : MCP_E_BAD_CIA, 0u);
        return 0;
    }
    err = common_refusal(t, r->tid);
    if (err != 0u) {
        cmd_pend_err(p, err, 0u);
        return 0;
    }
    if (t->am_refused) {
        cmd_pend_err(p, MCP_E_AM_BUSY, 0u);
        return 0;
    }
    rc = plat_am_open();
    if (rc != PLAT_OK) {
        am_note(t, rc);
        cmd_pend_err(p, MCP_E_AM_BUSY, (uint32_t)rc);
        return 0;
    }
    open_here = 1;
    rc = plat_am_db_available(&avail);
    if (rc < 0 && plat_am_is_invalid_state((int32_t)rc)) {
        am_note(t, rc); /* PLAN 7.2 step 2: InvalidState sets the AM-refused flag */
        err = MCP_E_AM_BUSY;
        goto refuse_rc;
    }
    if (rc != PLAT_OK || !avail) {
        err = MCP_E_NO_TITLE_DB;
        goto refuse;
    }
    rc = plat_am_title_info(r->tid, &ver, &sz);
    if (rc < 0) {
        am_note(t, rc);
        err = MCP_E_AM_BUSY;
        goto refuse_rc;
    }
    installed = (rc == 0);
    if (installed) {
        owned_was = owned_match(t, r->tid, ver, sz);
        if (!r->replace) {
            err = MCP_E_EXISTS;
            goto refuse;
        }
        if (c->delete_setting == 0u || c->delete_setting > 2u) {
            err = MCP_E_PERM_OFF; /* a replace deletes the old copy: it needs the delete setting too */
            goto refuse;
        }
        if (c->delete_setting == 1u && !owned_was) {
            err = MCP_E_NOT_OWNED;
            goto refuse;
        }
    }
    if (plat_fs_free_space(&fr, &tot) != PLAT_OK || fr < r->size * 2u + TITLE_SPACE_MARGIN) {
        err = MCP_E_NO_SPACE;
        goto refuse;
    }
    has = ticket_has(t, r->tid);
    if (has < 0) {
        am_note(t, has);
        err = MCP_E_AM_BUSY;
        rc = has;
        goto refuse_rc;
    }
    plat_lock();
    busy = (c->link.bulk_running != 0);
    if (!busy) {
        c->link.bulk_running = 1; /* first, in one locked step; then the arena (PLAN 4.4) */
    }
    plat_unlock();
    if (busy) {
        err = MCP_E_BUSY;
        goto refuse;
    }
    arena = plat_job_arena_take(&cap);
    if (arena == NULL || fsb_init(&x->blk, arena, cap) != 0) {
        if (arena != NULL) {
            plat_job_arena_give(arena);
        }
        plat_lock();
        c->link.bulk_running = 0;
        plat_unlock();
        err = MCP_E_LOW_MEMORY;
        goto refuse;
    }
    plat_lock();
    if (x->drop) { /* the connection ended while this ran (cmd_title_session_gone): undo everything, answer nobody (S5) */
        x->drop = 0;
        c->link.bulk_running = 0;
        plat_unlock();
        plat_job_arena_give(arena);
        err = MCP_E_IO;
        goto refuse;
    }
    x->arena = arena;
    x->arena_cap = cap;
    x->owner = r->owner;
    x->order = r->order;
    memcpy(x->op_id, p->op_id, 16u);
    x->tid = r->tid;
    x->size = r->size;
    memcpy(x->sha, r->sha, 32u);
    x->installed = installed;
    x->owned_was = owned_was;
    x->ticket_before = has;
    x->delete_old = 0;
    x->begun = 0;
    x->am_open = 1;
    x->started = 0;
    x->hdr_len = (r->size < TITLE_HDR_MAX) ? (uint32_t)r->size : TITLE_HDR_MAX;
    x->hdr_got = 0u;
    x->recv = 0u;
    x->done = 0u;
    x->acked = 0;
    x->end_req = 0;
    x->fail = 0u;
    x->fail_detail = 0u;
    sha256_init(&x->hash);
    x->state = TX_OPENING;
    plat_unlock();
    reply[0] = 1u;
    wr_u32(reply + 1, x->hdr_len);
    cmd_pend_ok(p, reply, sizeof reply);
    p->post = 1u;
    return 0;
refuse_rc:
    if (open_here) {
        plat_am_close();
    }
    cmd_pend_err(p, err, (uint32_t)rc);
    return 0;
refuse:
    if (open_here) {
        plat_am_close();
    }
    cmd_pend_err(p, err, 0u);
    return 0;
}

/* ---- the worker: the transfer pump ------------------------------------------------------------------------------- */

/* Write len bytes to AM (hashing what AM reports written). 0 or the AM code. */
static int am_write_all(CmdTitle *t, const uint8_t *buf, size_t len)
{
    TitleXfer *x = &t->x;
    while (len > 0u) {
        size_t w = 0u;
        int rc = plat_am_write(buf, len, &w);
        if (rc != PLAT_OK) {
            am_note(t, rc);
            return rc;
        }
        if (w == 0u || w > len) {
            return PLAT_E_IO;
        }
        (void)sha256_update(&x->hash, buf, w);
        x->done += w;
        buf += w;
        len -= w;
    }
    return 0;
}

/* Step 4. */
static void step_header(CmdCtx *c)
{
    CmdTitle *t = c->title;
    TitleXfer *x = &t->x;
    CiaInfo info;
    int rc;
    uint8_t reply = 2u;
    if (cia_check(t->hdr, x->hdr_len, x->size, x->tid, &info) != 0) {
        (void)push_reply(c, 0u, MCP_E_BAD_CIA, 0u, NULL, 0u, 0);
        x_release(c); /* nothing was begun, nothing changed, nothing journaled */
        return;
    }
    rc = wline(c, CMD_T_INSTALL_BEGIN, x->op_id, JSTEP_BEGIN, x->tid, (unsigned)(x->ticket_before ? 1 : 0));
    if (rc != JOURNAL_OK) {
        (void)push_reply(c, 0u, (rc == JOURNAL_E_DUP) ? MCP_E_BAD_OP_ID : MCP_E_JOURNAL, am_detail(rc), NULL, 0u, 0);
        x_release(c);
        return;
    }
    x->begun = 1;
    if (x->installed) {
        rc = wline(c, CMD_T_INSTALL_BEGIN, x->op_id, JSTEP_DELETE_OLD, x->tid, 0u);
        if (rc != JOURNAL_OK) {
            fail_install(c, MCP_E_JOURNAL, am_detail(rc));
            return;
        }
        x->delete_old = 1;
        rc = plat_am_delete_title(x->tid);
        if (rc != PLAT_OK) {
            am_note(t, rc);
            fail_install(c, MCP_E_AM, am_detail(rc));
            return;
        }
        if (x->ticket_before) {
            rc = plat_am_delete_ticket(x->tid);
            if (rc != PLAT_OK) {
                am_note(t, rc);
                fail_install(c, MCP_E_AM, am_detail(rc));
                return;
            }
        }
    }
    rc = plat_am_start();
    if (rc != PLAT_OK) {
        am_note(t, rc);
        fail_install(c, MCP_E_AM, am_detail(rc));
        return;
    }
    x->started = 1;
    rc = am_write_all(t, t->hdr, x->hdr_len);
    if (rc != 0) {
        fail_install(c, MCP_E_AM, am_detail(rc));
        return;
    }
    plat_lock();
    if (x->recv == x->size) {
        fsb_prod_end(&x->blk);
    }
    x->state = TX_OPENING2;
    plat_unlock();
    if (push_reply(c, 2u, 0u, 0u, &reply, 1u, 1) != 0) {
        plat_lock();
        x->drop = 1; /* no entry or no connection: the next pass cancels */
        x->state = TX_DATA;
        plat_unlock();
    }
}

/* Drop: the connection ended, or an OK never arrived. */
static void drop_install(CmdCtx *c)
{
    TitleXfer *x = &c->title->x;
    int am_code = 0;
    if (x->begun || x->started) {
        (void)cancel_install(c, &am_code, 0);
    }
    x_release(c);
}

/* Write one READY half of the arena to AM. 1 = wrote something, 0 = nothing ready, negative = AM code. */
static int write_block(CmdCtx *c)
{
    CmdTitle *t = c->title;
    TitleXfer *x = &t->x;
    const uint8_t *ptr = NULL;
    size_t n;
    int rc;
    plat_lock();
    n = fsb_cons_peek(&x->blk, &ptr);
    plat_unlock();
    if (n == 0u) {
        return 0;
    }
    rc = am_write_all(t, ptr, n);
    if (rc != 0) {
        return rc;
    }
    plat_lock();
    fsb_cons_advance(&x->blk, n);
    plat_unlock();
    return 1;
}

int cmd_title_pump(CmdCtx *c)
{
    CmdTitle *t = T(c);
    TitleXfer *x;
    int state, drop, acked, endreq;
    if (t == NULL) {
        return 0;
    }
    x = &t->x;
    plat_lock();
    state = x->state;
    drop = x->drop;
    acked = x->acked;
    endreq = x->end_req;
    plat_unlock();
    if (state == TX_IDLE || state == TX_STAGED || state == TX_OPENING || state == TX_OPENING2) {
        if ((state == TX_OPENING2 || state == TX_OPENING) && drop) {
            drop_install(c);
            return 1;
        }
        return 0;
    }
    if (state == TX_DEAD) {
        if (drop || acked) {
            x_release(c); /* mcp_net has seen the failure: the arena is ours again */
            return 1;
        }
        return 0;
    }
    if (drop) {
        drop_install(c);
        return 1;
    }
    if (state == TX_HDR_FULL) {
        step_header(c);
        return 1;
    }
    if (state == TX_DATA && !endreq) {
        int rc = write_block(c);
        if (rc < 0) {
            int am_code = 0;
            unsigned cr = cancel_install(c, &am_code, 0);
            (void)cr;
            plat_lock();
            x->fail = MCP_E_AM;
            x->fail_detail = am_detail(rc);
            x->state = TX_DEAD;
            plat_unlock();
            return 1;
        }
        return rc;
    }
    return 0;
}

/* ---- INSTALL_END ------------------------------------------------------------------------------------------------- */

static int exec_end(CmdCtx *c, CmdPend *p)
{
    CmdTitle *t = c->title;
    TitleXfer *x = &t->x;
    uint8_t dig[32];
    uint16_t ver = 0u;
    uint64_t sz = 0u;
    int rc, am_code = 0, dead;
    unsigned cr;
    plat_lock();
    dead = !(x->state == TX_DATA && x->end_req && x->owner == p->owner && p->owner != 0u);
    plat_unlock();
    if (dead) {
        cmd_pend_err(p, MCP_E_NOT_FOUND, 0u);
        return 0;
    }
    for (;;) { /* the last blocks: the producer has ended (recv == size), so every half turns READY */
        rc = write_block(c);
        if (rc < 0) {
            cr = cancel_install(c, &am_code, 0);
            x_release(c);
            cmd_pend_err(p, MCP_E_AM, am_detail(rc));
            (void)cr;
            return 0;
        }
        if (rc == 0) {
            break;
        }
    }
    (void)sha256_final(&x->hash, dig);
    if (x->done != x->size || memcmp(dig, x->sha, 32u) != 0) {
        cr = cancel_install(c, &am_code, 0);
        x_release(c);
        if (cr != 0u) {
            cmd_pend_err(p, MCP_E_AM, am_detail(am_code));
        } else {
            cmd_pend_err(p, MCP_E_HASH_MISMATCH, 0u);
        }
        return 0;
    }
    rc = wline(c, CMD_T_INSTALL_BEGIN, x->op_id, JSTEP_COMMIT, x->tid, 0u);
    if (rc != JOURNAL_OK) {
        (void)cancel_install(c, &am_code, 0);
        x_release(c);
        cmd_pend_err(p, MCP_E_JOURNAL, am_detail(rc));
        return 0;
    }
    rc = plat_am_finish();
    x->started = 0; /* finish ends the install handle either way */
    if (rc != PLAT_OK) {
        am_note(t, rc);
        (void)cancel_install(c, &am_code, 1);
        x_release(c);
        cmd_pend_err(p, MCP_E_AM, am_detail(rc));
        return 0;
    }
    /* the title is in: record who owns it */
    if (plat_am_title_info(x->tid, &ver, &sz) == 0) {
        int i = owned_find(t, x->tid);
        if (x->installed && !x->owned_was) {
            owned_remove(t, x->tid); /* a replace of a title the link does not own stays not owned */
        } else if (i >= 0) {
            t->owned.e[i].version = ver;
            t->owned.e[i].size = sz;
        } else if (t->owned.count < LISTS_MAX_OWNED) {
            t->owned.e[t->owned.count].id = x->tid;
            t->owned.e[t->owned.count].version = ver;
            t->owned.e[t->owned.count].size = sz;
            t->owned.count++;
        }
        (void)owned_save(t); /* a failed save leaves the title unowned after a reboot: the safe side */
    }
    wdone(c, CMD_T_INSTALL_BEGIN, x->op_id, x->tid, 0u);
    x_release(c);
    mark_card(c);
    cmd_pend_ok(p, NULL, 0u);
    return 0;
}

#ifdef MCP_LAUNCH
/* For APP_LAUNCH mode 2 (cmd_app.c): 0 when the SD title is installed, else the ERR code. Worker thread. */
unsigned cmd_title_installed(CmdCtx *c, uint64_t tid, uint32_t *detail)
{
    CmdTitle *t = (c != NULL) ? c->title : NULL;
    uint16_t ver = 0u;
    uint64_t sz = 0u;
    int rc;
    *detail = 0u;
    if (t == NULL || t->am_refused) {
        return MCP_E_AM_BUSY;
    }
    rc = plat_am_open();
    if (rc == PLAT_OK) {
        rc = plat_am_title_info(tid, &ver, &sz);
        plat_am_close();
    }
    if (rc < 0) {
        am_note(t, rc);
        *detail = (uint32_t)rc;
        return MCP_E_AM_BUSY;
    }
    return (rc == 0) ? 0u : (unsigned)MCP_E_NOT_FOUND;
}
#endif

/* ---- TITLE_DELETE ------------------------------------------------------------------------------------------------ */

static int exec_delete(CmdCtx *c, CmdPend *p)
{
    CmdTitle *t = c->title;
    TitleReq *r = req_of(t, p);
    uint16_t ver = 0u;
    uint64_t sz = 0u;
    unsigned err;
    int rc, owned_now, has;
    uint64_t tid;
    if (r == NULL) {
        cmd_pend_err(p, MCP_E_IO, 0u);
        return 0;
    }
    tid = r->tid;
    if (c->delete_setting == 0u || c->delete_setting > 2u) {
        cmd_pend_err(p, MCP_E_PERM_OFF, 0u);
        return 0;
    }
    err = common_refusal(t, tid);
    if (err != 0u) {
        cmd_pend_err(p, err, 0u);
        return 0;
    }
    if (t->am_refused) {
        cmd_pend_err(p, MCP_E_AM_BUSY, 0u);
        return 0;
    }
    rc = plat_am_open();
    if (rc != PLAT_OK) {
        am_note(t, rc);
        cmd_pend_err(p, MCP_E_AM_BUSY, (uint32_t)rc);
        return 0;
    }
    rc = plat_am_title_info(tid, &ver, &sz);
    if (rc < 0) {
        am_note(t, rc);
        plat_am_close();
        cmd_pend_err(p, MCP_E_AM_BUSY, (uint32_t)rc);
        return 0;
    }
    if (rc > 0) {
        plat_am_close();
        cmd_pend_err(p, MCP_E_NOT_FOUND, 0u);
        return 0;
    }
    owned_now = owned_match(t, tid, ver, sz);
    if (c->delete_setting == 1u && !owned_now) {
        plat_am_close();
        cmd_pend_err(p, MCP_E_NOT_OWNED, 0u);
        return 0;
    }
    rc = wline(c, CMD_T_TITLE_DELETE, p->op_id, JSTEP_BEGIN, tid, 0u);
    if (rc != JOURNAL_OK) {
        plat_am_close();
        cmd_pend_err(p, (rc == JOURNAL_E_DUP) ? MCP_E_BAD_OP_ID : MCP_E_JOURNAL, am_detail(rc));
        return 0;
    }
    rc = plat_am_delete_title(tid);
    if (rc == PLAT_OK && owned_find(t, tid) >= 0) {
        owned_remove(t, tid); /* the title is gone: it is not owned any more, whatever the ticket delete answers (N4) */
        (void)owned_save(t);
    }
    if (rc == PLAT_OK && (r->also_ticket || owned_now)) {
        has = ticket_has(t, tid);
        rc = (has > 0) ? plat_am_delete_ticket(tid) : (has < 0 ? has : PLAT_OK);
    }
    if (rc != PLAT_OK) {
        am_note(t, rc);
        plat_am_close();
        wdone(c, CMD_T_TITLE_DELETE, p->op_id, tid, MCP_E_AM);
        mark_card(c);
        cmd_pend_err(p, MCP_E_AM, am_detail(rc));
        return 0;
    }
    plat_am_close();
    if (owned_find(t, tid) >= 0) {
        owned_remove(t, tid);
        (void)owned_save(t);
    }
    wdone(c, CMD_T_TITLE_DELETE, p->op_id, tid, 0u);
    mark_card(c);
    cmd_pend_ok(p, NULL, 0u);
    return 0;
}

/* ---- TITLE_LIST -------------------------------------------------------------------------------------------------- */

static int exec_list(CmdCtx *c, CmdPend *p)
{
    CmdTitle *t = c->title;
    uint32_t got = 0u, i;
    int more = 0, rc, avail = 0;
    uint8_t *o = t->res;
    /* reading the list is harmless, so it is answered while am_refused is set (the flag stops installs and deletes only) */
    rc = plat_am_open();
    if (rc != PLAT_OK) {
        am_note(t, rc);
        cmd_pend_err(p, MCP_E_AM_BUSY, (uint32_t)rc);
        return 0;
    }
    rc = plat_am_db_available(&avail);
    if (rc < 0 && plat_am_is_invalid_state((int32_t)rc)) {
        am_note(t, rc);
        plat_am_close();
        cmd_pend_err(p, MCP_E_AM_BUSY, (uint32_t)rc);
        return 0;
    }
    if (rc != PLAT_OK || !avail) {
        plat_am_close();
        cmd_pend_err(p, MCP_E_NO_TITLE_DB, 0u);
        return 0;
    }
    rc = plat_am_title_list(p->arg32, TITLE_PAGE_MAX, t->page, &got, &more);
    plat_am_close();
    if (rc != PLAT_OK) {
        am_note(t, rc);
        cmd_pend_err(p, MCP_E_AM, am_detail(rc));
        return 0;
    }
    if (got > TITLE_PAGE_MAX) {
        got = TITLE_PAGE_MAX;
    }
    for (i = 0u; i < got; i++) {
        const PlatTitle *e = &t->page[i];
        wr_u64(o, e->id);
        wr_u16(o + 8, e->version);
        wr_u64(o + 10, e->size);
        memcpy(o + 18, e->product, PLAT_AM_PRODUCT_LEN);
        o[34] = (uint8_t)(owned_match(t, e->id, e->version, e->size) ? 1u : 0u);
        o += TITLE_ENTRY_LEN;
    }
    *o++ = (uint8_t)(more ? 1u : 0u);
    t->res_len = (uint16_t)(o - t->res);
    p->big_len = t->res_len;
    cmd_pend_ok(p, NULL, 0u);
    return 0;
}

int cmd_exec_title(CmdCtx *c, CmdPend *p)
{
    if (c == NULL || p == NULL || c->title == NULL) {
        cmd_pend_err(p, MCP_E_UNSUPPORTED, p != NULL ? p->type : 0u);
        return 0;
    }
    switch (p->type) {
    case CMD_T_TITLE_LIST:
        return exec_list(c, p);
    case CMD_T_INSTALL_BEGIN:
        return exec_begin(c, p);
    case CMD_T_INSTALL_END:
        return exec_end(c, p);
    case CMD_T_TITLE_DELETE:
        return exec_delete(c, p);
    default:
        cmd_pend_err(p, MCP_E_UNSUPPORTED, p->type);
        return 0;
    }
}

/* ---- stop rule --------------------------------------------------------------------------------------------------- */

void cmd_title_abandon(CmdCtx *c)
{
    CmdTitle *t = T(c);
    int state;
    if (t == NULL) {
        return;
    }
    plat_lock();
    state = t->x.state;
    if (state != TX_IDLE && state != TX_STAGED) {
        t->x.drop = 1;
        t->x.acked = 1;
    }
    plat_unlock();
    if (state == TX_DEAD) {
        x_release(c);
    } else if (state != TX_IDLE && state != TX_STAGED) {
        drop_install(c);
    }
}

/* ---- start-up ---------------------------------------------------------------------------------------------------- */

static int parse_hex(const char *s, uint64_t *out)
{
    return nt_scan_hex16((const uint8_t *)s, out);
}

static TitleBootOp *boot_find(CmdTitle *t, const uint8_t id[16])
{
    unsigned i;
    for (i = 0u; i < TITLE_BOOT_OPS; i++) {
        if (t->boot[i].used && memcmp(t->boot[i].op_id, id, 16u) == 0) {
            return &t->boot[i];
        }
    }
    return NULL;
}

static void boot_scan(CmdTitle *t)
{
    unsigned next = 0u, k;
    int rc;
    memset(t->boot, 0, sizeof t->boot);
    t->boot_lost = 0u;
    if (journal_reader_open(&t->jr) != 0) {
        return;
    }
    while ((rc = journal_reader_next(&t->jr, &t->jl)) != 0) {
        TitleBootOp *b;
        if (rc < 0) {
            break;
        }
        if (rc != 1 || strcmp(t->jl.command, "INSTALL_BEGIN") != 0) {
            continue;
        }
        if (t->jl.step == JSTEP_BEGIN) {
            uint64_t tid;
            if (parse_hex(t->jl.target, &tid) != 0) {
                continue;
            }
            b = NULL; /* a free slot, else one whose op is closed; an op still open is never overwritten (N3) */
            for (k = 0u; k < TITLE_BOOT_OPS && b == NULL; k++) {
                TitleBootOp *q = &t->boot[(next + k) % TITLE_BOOT_OPS];
                if (!q->used || q->at_boot || !(q->open || q->cancel_nz)) {
                    b = q;
                    next = (next + k + 1u) % TITLE_BOOT_OPS;
                }
            }
            if (b == NULL) {
                t->boot_lost++; /* nine ops open at once: this one is not cleaned up at this boot */
                continue;
            }
            memset(b, 0, sizeof *b);
            b->used = 1;
            memcpy(b->op_id, t->jl.op_id, 16u);
            b->tid = tid;
            b->ticket_before = (t->jl.result & 1u) != 0u;
            b->open = 1;
            continue;
        }
        b = boot_find(t, t->jl.op_id);
        if (b == NULL) {
            continue;
        }
        switch (t->jl.step) {
        case JSTEP_DELETE_OLD:
            b->delete_old = 1;
            break;
        case JSTEP_CANCEL:
            b->open = 0;
            b->cancel_nz = (t->jl.result != 0u);
            break;
        case JSTEP_DONE:
            b->open = 0;
            b->cancel_nz = 0;
            break;
        case JSTEP_CANCEL_AT_BOOT:
            b->at_boot = 1;
            break;
        default:
            break;
        }
    }
    journal_reader_close(&t->jr);
}

int cmd_title_boot(CmdCtx *c)
{
    CmdTitle *t = T(c);
    unsigned i;
    int n = 0, opened = 0;
    if (t == NULL) {
        return 0;
    }
    owned_load(t);
    if (c->journal == NULL) {
        return 0;
    }
    boot_scan(t);
    for (i = 0u; i < TITLE_BOOT_OPS; i++) {
        TitleBootOp *b = &t->boot[i];
        uint32_t got = 0u, k;
        int pending = 0, rc;
        if (!b->used || b->at_boot || !(b->open || b->cancel_nz)) {
            continue;
        }
        if (!opened) {
            if (plat_am_open() != PLAT_OK) {
                return n; /* AM is busy: the next boot tries again */
            }
            opened = 1;
        }
        if (plat_am_pending_list(t->pend_ids, 16u, &got) != PLAT_OK) {
            continue;
        }
        for (k = 0u; k < got && k < 16u; k++) {
            if (t->pend_ids[k] == b->tid) {
                pending = 1;
            }
        }
        if (!pending && got >= 16u) {
            continue; /* a full read without a match: unknown, the next boot retries (N-E) */
        }
        if (pending && plat_am_delete_pending(b->tid) != PLAT_OK) {
            continue;
        }
        if (ticket_rule(t, b->tid, b->ticket_before, b->delete_old) != 0) {
            continue; /* no cancel-at-boot line: the next boot retries */
        }
        rc = wline(c, CMD_T_INSTALL_BEGIN, b->op_id, JSTEP_CANCEL_AT_BOOT, b->tid, 0u);
        if (rc == JOURNAL_OK) {
            b->at_boot = 1;
            n++;
        }
    }
    if (opened) {
        plat_am_close();
    }
    return n;
}

#endif /* MCP_TITLES */
