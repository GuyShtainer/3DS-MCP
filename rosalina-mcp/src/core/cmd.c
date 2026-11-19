/* SPDX-License-Identifier: GPL-3.0-or-later
 * Command dispatch, the pending list, the worker's step and the network side's delivery of replies. See cmd.h.
 */
#include "cmd.h"
#include "cmd_stream.h"

#include <string.h>

#include "plat.h"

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
    c->auto_worker = 1;
    c->sd_free = ~(uint64_t)0; /* not read until the worker's first poll */
}

const char *cmd_name(uint8_t type)
{
    switch (type) {
    case CMD_T_ARM:
        return "ARM";
    case CMD_T_DISARM:
        return "DISARM";
    case CMD_T_NET_RELEASE:
        return "NET_RELEASE";
    case CMD_T_REBOOT:
        return "REBOOT";
    case CMD_T_SELF_REMOVE:
        return "SELF_REMOVE";
    case CMD_T_SELFTEST:
        return "SELFTEST";
    default:
        return "UNKNOWN";
    }
}

int cmd_dispatch(Session *s, const ProtoHeader *h, const uint8_t *payload)
{
    if (s == NULL || h == NULL || (payload == NULL && h->len > 0u) || s->state != SESS_AUTHED) {
        return 1;
    }
    if (h->type != PT_PING && h->type != PT_STATUS && h->type != CMD_T_OP_QUERY && cmd_outstanding(s)) {
        return (session_err(s, MCP_E_BUSY, h->type) != 0) ? 1 : 0; /* one command at a time per connection */
    }
    switch (h->type) {
    case PT_PING:
        return cmd_ping(s, h, payload);
    case PT_STATUS:
        return cmd_status(s, h, payload);
    case CMD_T_OP_QUERY:
        return cmd_op_query(s, h, payload);
    case CMD_T_SHOT:
        return cmd_shot(s, h, payload);
    case CMD_T_STREAM_START:
    case CMD_T_STREAM_SET:
    case CMD_T_STREAM_STOP:
        return cmd_stream(s, h, payload);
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
    case CMD_T_REBOOT:
        return cmd_reboot(s, h, payload);
    case CMD_T_SELF_REMOVE:
        return cmd_self_remove(s, h, payload);
    case CMD_T_SELFTEST:
        return cmd_selftest(s, h, payload);
    default:
        return (session_err(s, MCP_E_UNSUPPORTED, h->type) != 0) ? 1 : 0;
    }
}

/* ---- the pending list (network side) ---------------------------------------------------------------------------- */
/* Every function here takes plat_lock for its reads and writes of the pending list and releases it before any socket call
 * (B1, plat.h: the lock is never held across another plat_* call except plat_now_ms). */

static CmdPend *find_id(CmdCtx *c, const uint8_t *id8)
{
    unsigned i;
    for (i = 0; i < CMD_PEND_MAX; i++) {
        if (c->pend[i].state != PEND_FREE && memcmp(c->pend[i].op_id + 8, id8, 8u) == 0) {
            return &c->pend[i]; /* TAKEN counts: the id is in use until the worker is done with it */
        }
    }
    return NULL;
}

static int outstanding_locked(const CmdCtx *c, uint32_t serial)
{
    unsigned i;
    for (i = 0; i < CMD_PEND_MAX; i++) {
        const CmdPend *p = &c->pend[i];
        if (p->owner == serial && (p->state == PEND_QUEUED || p->state == PEND_TAKEN || p->state == PEND_RUNNING ||
                                   p->state == PEND_REPLY)) {
            return 1;
        }
    }
    return 0;
}

int cmd_outstanding(const Session *s)
{
    int r;
    if (s == NULL || s->cmd == NULL || s->serial == 0u) {
        return 0;
    }
    plat_lock();
    r = outstanding_locked(s->cmd, s->serial);
    plat_unlock();
    return r;
}

int cmd_s_accept(Session *s, const ProtoHeader *h, const uint8_t *payload, uint8_t kind, uint8_t arg8, uint32_t arg32)
{
    CmdCtx *c;
    CmdPend *p = NULL;
    unsigned i;
    unsigned err = 0u;
    if (s == NULL || h == NULL || payload == NULL || s->cmd == NULL || h->len < 16u) {
        return 1;
    }
    c = s->cmd;
    plat_lock();
    if (c->journal == NULL && !c->allow_no_journal) {
        err = MCP_E_JOURNAL; /* S7: no journal, no S command */
    } else if (c->journal != NULL && !journal_op_id_ok(c->journal, payload)) {
        err = MCP_E_BAD_OP_ID; /* ahead of the console's boot count or line */
    } else if (find_id(c, payload + 8) != NULL) {
        err = MCP_E_BAD_OP_ID; /* the same id again while it is still here */
    } else if (outstanding_locked(c, s->serial)) {
        err = MCP_E_BUSY;
    } else {
        for (i = 0; i < CMD_PEND_MAX && p == NULL; i++) {
            if (c->pend[i].state == PEND_FREE) {
                p = &c->pend[i];
            }
        }
        if (p == NULL) {
            err = MCP_E_BUSY;
        } else {
            memset(p, 0, sizeof *p);
            p->type = (uint8_t)h->type;
            p->kind = kind;
            p->arg8 = arg8;
            p->arg32 = arg32;
            p->owner = s->serial;
            p->order = ++c->pend_order;
            memcpy(p->op_id, payload, 16u);
            p->state = PEND_QUEUED;
        }
    }
    plat_unlock();
    if (err != 0u) {
        return (session_err(s, err, 0) != 0) ? 1 : 0;
    }
    s->last_progress_ms = plat_now_ms();
    return 0;
}

void cmd_session_gone(Session *s)
{
    unsigned i;
    if (s == NULL || s->cmd == NULL || s->serial == 0u) {
        return;
    }
    stream_session_gone(s->cmd, s);
    plat_lock();
    for (i = 0; i < CMD_PEND_MAX; i++) {
        CmdPend *p = &s->cmd->pend[i];
        if (p->state == PEND_FREE || p->owner != s->serial) {
            continue;
        }
        if (p->state == PEND_QUEUED || (p->state == PEND_REPLY && !p->post)) {
            memset(p, 0, sizeof *p); /* never ran, or already finished with nobody to tell */
        } else {
            if (p->state == PEND_REPLY) {
                p->state = PEND_POST; /* the OK can no longer be sent: the post step will cancel */
            }
            p->owner = 0u; /* TAKEN: the worker sees 0 after its begin write and cancels. RUNNING: it finishes. */
        }
    }
    plat_unlock();
    s->serial = 0u;
}

int cmd_deliver(Session *s)
{
    unsigned n;
    int close_it = 0;
    if (s == NULL || s->cmd == NULL || s->serial == 0u) {
        return 0;
    }
    for (n = 0; n < CMD_PEND_MAX; n++) {
        CmdCtx *c = s->cmd;
        CmdPend *p = NULL;
        uint8_t reply[CMD_REPLY_MAX];
        uint8_t reply_len = 0u;
        uint16_t code = 0u;
        uint32_t detail = 0u;
        uint8_t post = 0u;
        uint8_t reply_close = 0u;
        unsigned i;
        int rc;
        plat_lock();
        for (i = 0; i < CMD_PEND_MAX && p == NULL; i++) {
            if (c->pend[i].state == PEND_REPLY && c->pend[i].owner == s->serial) {
                p = &c->pend[i];
            }
        }
        if (p != NULL) { /* copy out (at most 16 bytes); the entry stays REPLY, so the worker leaves it alone */
            reply_len = p->reply_len;
            memcpy(reply, p->reply, sizeof reply);
            code = p->code;
            detail = p->detail;
            post = p->post;
            reply_close = p->reply_close;
        }
        plat_unlock();
        if (p == NULL) {
            break;
        }
        rc = (code == 0u) ? session_ok(s, reply, reply_len) : session_err(s, code, detail);
        if (rc != 0 || reply_close) {
            close_it = 1;
        }
        s->last_rx_ms = plat_now_ms(); /* the idle clock restarts when the answer is out */
        plat_lock();
        p->delivered = (rc == 0) ? 1u : 0u;
        if (post) {
            p->state = PEND_POST;
        } else {
            memset(p, 0, sizeof *p);
        }
        plat_unlock();
    }
    return close_it;
}

int cmd_progress(Session *s)
{
    uint8_t out[CMD_PROGRESS_LEN];
    CmdCtx *c;
    const CmdPend *mine = NULL;
    uint32_t now;
    unsigned i;
    if (s == NULL || s->cmd == NULL || s->state != SESS_AUTHED) {
        return 0;
    }
    now = plat_now_ms();
    if ((uint32_t)(now - s->last_progress_ms) < CMD_PROGRESS_MS) {
        return 0;
    }
    c = s->cmd;
    memset(out, 0, sizeof out);
    plat_lock();
    if (!outstanding_locked(c, s->serial)) {
        plat_unlock();
        return 0;
    }
    for (i = 0; i < CMD_PEND_MAX && mine == NULL; i++) {
        if (c->pend[i].owner == s->serial && c->pend[i].state != PEND_FREE) {
            mine = &c->pend[i];
        }
    }
    if (mine != NULL) {
        out[0] = mine->kind;
        if (c->job.active && &c->pend[c->job.slot] == mine) {
            wr_u64(out + 1, c->job.done);
            wr_u64(out + 9, c->job.total);
            wr_u16(out + 17, (uint16_t)((now - c->job.call_start_ms) / 1000u));
        }
    }
    plat_unlock();
    s->last_progress_ms = now;
    return (session_send(s, PT_PROGRESS, 0, out, sizeof out) != 0) ? 1 : 0;
}

/* ---- the worker -------------------------------------------------------------------------------------------------- */

static void fill_line(const CmdCtx *c, const CmdPend *p, JournalStep step, unsigned result, JournalLine *l)
{
    (void)c;
    memset(l, 0, sizeof *l);
    memcpy(l->op_id, p->op_id, 16u);
    (void)strncpy(l->command, cmd_name(p->type), JOURNAL_COMMAND_MAX);
    l->target[0] = '-';
    l->step = step;
    l->result = (uint8_t)result;
    l->secs = plat_clock_secs2000();
}

int cmd_journal_step(CmdCtx *c, const CmdPend *p, JournalStep step)
{
    JournalLine l;
    if (c == NULL || p == NULL) {
        return JOURNAL_E_INVAL;
    }
    if (c->journal == NULL) {
        return JOURNAL_OK;
    }
    fill_line(c, p, step, 0u, &l);
    return journal_write(c->journal, &l);
}

void cmd_journal_done(CmdCtx *c, const CmdPend *p, unsigned code)
{
    JournalLine l;
    if (c == NULL || p == NULL || c->journal == NULL) {
        return;
    }
    fill_line(c, p, JSTEP_DONE, code, &l);
    if (journal_write(c->journal, &l) != JOURNAL_OK) {
        journal_owe_done(c->journal, &l);
    }
}

void cmd_pend_ok(CmdPend *p, const uint8_t *reply, size_t len)
{
    if (p == NULL) {
        return;
    }
    p->code = 0u;
    p->reply_len = 0u;
    if (reply != NULL && len > 0u && len <= CMD_REPLY_MAX) {
        memcpy(p->reply, reply, len);
        p->reply_len = (uint8_t)len;
    }
}

void cmd_pend_err(CmdPend *p, unsigned code, uint32_t detail)
{
    if (p != NULL) {
        p->code = (uint16_t)code;
        p->detail = detail;
        p->reply_len = 0u;
    }
}

/* Worker side. A state change of an entry, and every read of its `owner` that decides one, happens under plat_lock. */
static void release(CmdPend *p)
{
    plat_lock();
    memset(p, 0, sizeof *p);
    plat_unlock();
}

static void to_reply(CmdPend *p)
{
    plat_lock();
    if (p->owner == 0u) {
        memset(p, 0, sizeof *p); /* the connection ended while it ran: nobody to answer */
    } else {
        p->state = PEND_REPLY;
    }
    plat_unlock();
}

/* A command finished: it wrote journal lines, so the card changed and SD free is read again (M1c-1). */
static void mark_card(CmdCtx *c)
{
    plat_lock();
    c->sd_dirty = 1;
    plat_unlock();
}

static void finish(CmdCtx *c, CmdPend *p)
{
    if (p->code == 0u && p->post) { /* OK first, then the post step writes `done` */
        int orphan;
        plat_lock();
        orphan = (p->owner == 0u);
        if (!orphan) {
            p->state = PEND_REPLY;
        }
        plat_unlock();
        if (orphan) {
            (void)cmd_journal_step(c, p, JSTEP_CANCEL); /* nobody to tell: the post step never runs */
            release(p);
        }
        return;
    }
    cmd_journal_done(c, p, p->code);
    to_reply(p);
    mark_card(c);
}

static int exec(CmdCtx *c, CmdPend *p)
{
    switch (p->type) {
    case CMD_T_ARM:
    case CMD_T_DISARM:
    case CMD_T_NET_RELEASE:
        return cmd_exec_link(c, p);
    default:
        return cmd_exec_sys(c, p);
    }
}

/* The entry is TAKEN: the begin write may block on the SD while mcp_net runs (a drop, a new command). Afterwards, under
 * the lock: an entry whose session ended gets `cancel` (written after the unlock) and does not run. */
static void start(CmdCtx *c, CmdPend *p)
{
    int rc = JOURNAL_OK;
    int orphan;
    if (c->journal != NULL) {
        JournalLine l;
        fill_line(c, p, JSTEP_BEGIN, 0u, &l);
        rc = journal_write(c->journal, &l);
    }
    plat_lock();
    orphan = (p->owner == 0u);
    if (rc != JOURNAL_OK) { /* nothing changed: answer without a closing line */
        cmd_pend_err(p, (rc == JOURNAL_E_DUP) ? MCP_E_BAD_OP_ID : MCP_E_JOURNAL, (uint32_t)(-rc));
        if (orphan) {
            memset(p, 0, sizeof *p);
        } else {
            p->state = PEND_REPLY;
        }
        plat_unlock();
        return;
    }
    if (!orphan) {
        p->state = PEND_RUNNING;
    }
    plat_unlock();
    if (orphan) {
        (void)cmd_journal_step(c, p, JSTEP_CANCEL); /* the begin line has a closing line; the entry stays TAKEN till then */
        release(p);
        return;
    }
    if (exec(c, p) == 0) {
        finish(c, p);
    }
}

static void run_post(CmdCtx *c, CmdPend *p)
{
    if (!p->delivered) { /* the Mac never heard OK: the link stays as it is */
        if (c->journal != NULL) {
            JournalLine l;
            fill_line(c, p, JSTEP_CANCEL, 0u, &l);
            (void)journal_write(c->journal, &l);
        }
    } else if (p->type == CMD_T_NET_RELEASE) {
        (void)cmd_post_link(c, p);
    } else {
        (void)cmd_post_sys(c, p);
    }
    release(p);
    mark_card(c);
}

/* The oldest entry in state `from`; with to != from it is moved to `to` in the same locked step (QUEUED -> TAKEN). */
static CmdPend *pick(CmdCtx *c, uint8_t from, uint8_t to)
{
    CmdPend *best = NULL;
    unsigned i;
    plat_lock();
    for (i = 0; i < CMD_PEND_MAX; i++) {
        CmdPend *p = &c->pend[i];
        if (p->state == from && (best == NULL || (int32_t)(p->order - best->order) < 0)) {
            best = p;
        }
    }
    if (best != NULL) {
        best->state = to;
    }
    plat_unlock();
    return best;
}

int cmd_worker_step(CmdCtx *c)
{
    CmdPend *p;
    int fin = 0;
    if (c == NULL) {
        return 0;
    }
    p = pick(c, PEND_POST, PEND_POST);
    if (p != NULL) {
        run_post(c, p);
        return 1;
    }
    if (c->job.active) { /* only the worker writes the job, so it may read it without the lock */
        p = &c->pend[c->job.slot % CMD_PEND_MAX];
        cmd_job_tick(c, p, &fin);
        if (fin) {
            finish(c, p);
            return 1;
        }
        return 0;
    }
    p = pick(c, PEND_QUEUED, PEND_TAKEN);
    if (p == NULL) {
        return 0;
    }
    start(c, p);
    return 1;
}

int cmd_sd_free_poll(CmdCtx *c)
{
    uint64_t fr = 0, tot = 0;
    uint32_t now;
    int due;
    if (c == NULL) {
        return 0;
    }
    now = plat_now_ms();
    plat_lock();
    due = !c->job.active && (!c->sd_polled || c->sd_dirty || (uint32_t)(now - c->sd_read_ms) >= CMD_SD_POLL_MS);
    plat_unlock();
    if (!due) {
        return 0;
    }
    if (plat_fs_free_space(&fr, &tot) != PLAT_OK) { /* outside the lock: plat.h never holds it across a plat_* call */
        fr = ~(uint64_t)0;
    }
    plat_lock();
    c->sd_free = fr;
    c->sd_read_ms = now;
    c->sd_polled = 1;
    c->sd_dirty = 0;
    plat_unlock();
    return 1;
}
