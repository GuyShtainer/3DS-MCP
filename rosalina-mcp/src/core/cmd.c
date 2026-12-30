/* SPDX-License-Identifier: GPL-3.0-or-later
 * Command dispatch, the pending list, the worker's step and the network side's delivery of replies. See cmd.h.
 */
#include "small.h"
#include "cmd.h"
#include "cmd_stream.h"

#include <string.h>

#include "cmd_app.h"
#include "cmd_fs.h"
#include "cmd_title.h"
#include "plat.h"

/* M7-1: only a build with titles has a command that writes its own journal lines; the other builds keep their code as it was */
#if defined(MCP_TITLES) || defined(MCP_LAUNCH)
#define NOT_DEFER(p) (!(p)->defer)
#else
#define NOT_DEFER(p) 1
#endif

void cmd_init(CmdCtx *c, uint32_t boot_count, uint32_t journal_line, uint32_t sys_floor, uint32_t link_start_ms)
{
    if (c == NULL) {
        return;
    }
    memset(c, 0, sizeof *c);
    c->boot_count = boot_count;
    c->journal_line = journal_line;
    c->sys_floor = sys_floor;
    c->held_cap = 0u;
    c->held_total = NULL;
    c->link_start_ms = link_start_ms;
    c->mem_hold_ms = CMD_MEM_HOLD_MS;
    c->perm_bits = 0xFFu; /* not read until the glue has read mcp.ini (STATUS byte 108) */
    c->delete_setting = 0xFFu;
    c->launch_setting = 0xFFu;
    c->auto_worker = 1;
    c->caps_extra = CMD_CAP_PAIROPS | CMD_CAP_REBOOT | CMD_CAP_CLOCK | CMD_CAP_POWER_OFF; /* PROTOCOL 7: bits 2, 11, 19 and 21, code that is always here */
    c->sd_free = ~(uint64_t)0; /* not read until the worker's first poll */
#ifdef MCP_LAUNCH
    c->running_title = ~(uint64_t)0; /* not read until the worker's first cmd_title_poll */
#endif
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
    case CMD_T_CLOCK_SET:
        return "CLOCK_SET";
#ifdef MCP_RADIO
    case CMD_T_RADIO_OFF:
        return "RADIO_OFF";
#endif
    case CMD_T_SELF_REMOVE:
        return "SELF_REMOVE";
    case CMD_T_SELFTEST:
        return "SELFTEST";
    default:
        if (cmd_title_is_type(type)) {
            return cmd_title_name(type);
        }
        if (cmd_app_is_type(type)) {
            return cmd_app_name(type);
        }
        return cmd_fs_name(type);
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
#ifdef MCP_RADIO
    case CMD_T_RADIO_OFF:
        return cmd_radio_off(s, h, payload);
#endif
    case CMD_T_REBOOT:
        return cmd_reboot(s, h, payload);
    case CMD_T_CLOCK_SET:
        return cmd_clock_set(s, h, payload);
    case CMD_T_SELF_REMOVE:
        return cmd_self_remove(s, h, payload);
    case CMD_T_SELFTEST:
        return cmd_selftest(s, h, payload);
    default:
        if (cmd_fs_is_type(h->type)) {
            return cmd_fs_dispatch(s, h, payload); /* M6a: the file commands and the grants (cmd_fs.c) */
        }
        if (cmd_title_is_type((uint8_t)h->type)) {
            return cmd_title_dispatch(s, h, payload); /* M7-1: titles (cmd_title.c) */
        }
        if (cmd_app_is_type((uint8_t)h->type)) {
            return cmd_app_dispatch(s, h, payload); /* LF-1: APP_LAUNCH, APP_CLOSE (cmd_app.c) */
        }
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
        if (c->pend[i].state != PEND_FREE && !c->pend[i].nolog && memcmp(c->pend[i].op_id + 8, id8, 8u) == 0) {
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
    /* F4: a JPEG SHOT replies later, from shot_jpeg_pump: until its OK or ERR is out it is outstanding on its connection. */
    if (c->sjpeg.state != SJ_IDLE && c->sjpeg.sess != NULL && c->sjpeg.sess_serial == serial && !c->sjpeg.replied) {
        return 1;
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

#ifdef MCP_RADIO
/* R1: a RADIO_OFF is accepted and not ended: its entry is not free, or its `done` line is still owed. Core state only, caller holds plat_lock. */
static int radio_off_live(const CmdCtx *c)
{
    unsigned i;
    if (c->radio.pending_done != 0u) {
        return 1;
    }
    for (i = 0; i < CMD_PEND_MAX; i++) {
        if (c->pend[i].state != PEND_FREE && c->pend[i].type == CMD_T_RADIO_OFF) {
            return 1;
        }
    }
    return 0;
}
#endif

/* One body for both forms. has_op = 1: payload starts with the op id (checked against the journal and the pending list);
 * 0: no op id, the entry is nolog. */
static int accept_common(Session *s, const ProtoHeader *h, const uint8_t *payload, int has_op, uint8_t kind, uint8_t arg8,
                         uint32_t arg32, int *queued)
{
    CmdCtx *c;
    CmdPend *p = NULL;
    unsigned i;
    unsigned err = 0u;
    uint32_t err_detail = 0u;
    int no_journal_refused;
    if (queued != NULL) {
        *queued = 0;
    }
    if (s == NULL || h == NULL || s->cmd == NULL || (has_op && (payload == NULL || h->len < 16u))) {
        return 1;
    }
    c = s->cmd;
    plat_lock();
#ifdef MCP_HOST_TEST
#define MCP_NO_JOURNAL_OK (c->allow_no_journal)
#else
#define MCP_NO_JOURNAL_OK 0 /* on the console a missing journal always refuses (S7) */
#endif
    no_journal_refused = (has_op && c->journal == NULL && !MCP_NO_JOURNAL_OK);
#undef MCP_NO_JOURNAL_OK
    if (no_journal_refused) {
        err = MCP_E_JOURNAL; /* S7: no journal, no S command */
    } else if (has_op && c->journal != NULL && !journal_op_id_ok(c->journal, payload)) {
        err = MCP_E_BAD_OP_ID; /* ahead of the console's boot count or line */
    } else if (has_op && find_id(c, payload + 8) != NULL) {
        err = MCP_E_BAD_OP_ID; /* the same id again while it is still here */
    } else if (outstanding_locked(c, s->serial)) {
        err = MCP_E_BUSY;
#ifdef MCP_RADIO
    } else if (radio_off_live(c) && kind >= JOB_WRITE && kind <= JOB_RECOVERY) {
        err = MCP_E_BUSY; /* R1: no bulk job queues behind a wireless off (it would get its OK, then be cut by the park) */
        err_detail = RADIO_BUSY_OFF;
#endif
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
            p->nolog = has_op ? 0u : 1u;
#ifdef MCP_TITLES
            p->defer = cmd_title_defer_type((uint8_t)h->type) ? 1u : 0u;
#endif
#ifdef MCP_LAUNCH
            if (cmd_app_is_type((uint8_t)h->type)) {
                p->defer = 1u; /* LF-1: cmd_app.c writes begin, arm, launch, terminate and done itself */
            }
#endif
            if (has_op) {
                memcpy(p->op_id, payload, 16u);
            }
            p->state = PEND_QUEUED;
        }
    }
    plat_unlock();
    if (err != 0u) {
        return (session_err(s, err, err_detail) != 0) ? 1 : 0;
    }
    if (queued != NULL) {
        *queued = 1;
    }
    s->last_progress_ms = plat_now_ms();
    return 0;
}

int cmd_s_accept_q(Session *s, const ProtoHeader *h, const uint8_t *payload, uint8_t kind, uint8_t arg8, uint32_t arg32,
                   int *queued)
{
    return accept_common(s, h, payload, 1, kind, arg8, arg32, queued);
}

int cmd_s_accept(Session *s, const ProtoHeader *h, const uint8_t *payload, uint8_t kind, uint8_t arg8, uint32_t arg32)
{
    return accept_common(s, h, payload, 1, kind, arg8, arg32, NULL);
}

int cmd_w_accept(Session *s, const ProtoHeader *h, uint8_t kind, uint8_t arg8, uint32_t arg32, int *queued)
{
    return accept_common(s, h, NULL, 0, kind, arg8, arg32, queued);
}

void cmd_session_gone(Session *s)
{
    unsigned i;
    if (s == NULL || s->cmd == NULL || s->serial == 0u) {
        return;
    }
    stream_session_gone(s->cmd, s);
    shot_jpeg_session_gone(s->cmd, s);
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
    cmd_app_session_gone(s->cmd, s->serial); /* LF-1: a staged app request of this connection is freed */
    cmd_title_session_gone(s->cmd, s->serial); /* M7-1: an install of this connection is dropped, the result buffer freed */
    cmd_fs_session_gone(s->cmd, s->serial); /* M6a: a transfer of this connection is dropped, a staged request freed */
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
        uint8_t reply[CMD_REPLY_MAX]; /* on mcp_net's stack: CMD_REPLY_MAX (40) is bounded by the departure-1 limit, stack-checked */
        uint8_t reply_len = 0u;
        uint16_t code = 0u;
        uint32_t detail = 0u;
        uint8_t post = 0u;
        uint8_t reply_close = 0u;
        uint16_t big = 0u;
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
            big = p->big_len;
        }
        plat_unlock();
        if (p == NULL) {
            break;
        }
#ifdef MCP_TITLES
        if (big > 0u && p->type == CMD_T_TITLE_LIST) { /* M7-1: the page sits in CmdTitle.res */
            rc = session_ok(s, cmd_title_res(c), big);
            cmd_title_res_free(c);
        } else
#endif
        if (big > 0u) { /* M6a: FS_LIST / FS_STAT: the reply sits in CmdFs.res, which stays ours until it is sent */
            rc = session_ok(s, cmd_fs_res(c), big);
            cmd_fs_res_free(c);
        } else {
            rc = (code == 0u) ? session_ok(s, reply, reply_len) : session_err(s, code, detail);
#ifdef MCP_TITLES
            if (p->type == CMD_T_TITLE_LIST) {
                cmd_title_res_free(c); /* M7-1: a refused TITLE_LIST still holds the page buffer */
            }
#endif
        }
        if (rc != 0 || reply_close) {
            close_it = 1;
        }
        s->last_rx_ms = plat_now_ms(); /* the idle clock restarts when the answer is out */
        if (rc == 0 && post && code == 0u && cmd_fs_is_type(p->type)) {
            cmd_fs_delivered(c, p); /* B1: a transfer opens on this thread, the moment its OK is out */
        }
        if (rc == 0 && post && code == 0u && cmd_title_is_type(p->type)) {
            cmd_title_delivered(c, p); /* M7-1: same rule for the install's two phases */
        }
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
    memset(l, 0, sizeof *l);
    memcpy(l->op_id, p->op_id, 16u);
    (void)strncpy(l->command, cmd_name(p->type), JOURNAL_COMMAND_MAX);
    l->target[0] = '-';
    l->step = step;
    cmd_fs_line(c, p, l); /* M6a: the path (and for a write's begin, size and hash) of a file command */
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
static void release_c(CmdCtx *c, CmdPend *p)
{
    cmd_fs_req_free(c, p); /* M6a: the staged request of a file command, if this entry had one */
    cmd_title_req_free(c, p);
    cmd_app_req_free(c, p);
    plat_lock();
    memset(p, 0, sizeof *p);
    plat_unlock();
}

static void to_reply(CmdCtx *c, CmdPend *p)
{
#ifdef MCP_TITLES
    int orphan_list;
    uint32_t order;
#else
    (void)c;
#endif
    plat_lock();
#ifdef MCP_TITLES
    orphan_list = (p->owner == 0u && p->type == CMD_T_TITLE_LIST);
    order = p->order;
#endif
    if (p->owner == 0u) {
        memset(p, 0, sizeof *p); /* the connection ended while it ran: nobody to answer */
    } else {
        p->state = PEND_REPLY;
    }
    plat_unlock();
#ifdef MCP_TITLES
    if (orphan_list) {
        cmd_title_res_free_order(c, order); /* only while the buffer is still this entry's (N7) */
    }
#endif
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
            if (!p->nolog && NOT_DEFER(p)) {
                (void)cmd_journal_step(c, p, JSTEP_CANCEL); /* nobody to tell: the post step never runs */
            }
            cmd_fs_undelivered(c, p);
            cmd_title_undelivered(c, p);
            cmd_app_undelivered(c, p);
#ifdef MCP_RADIO
            cmd_radio_undelivered(c, p);
#endif
            release_c(c, p);
        }
        return;
    }
    if (!p->nolog && NOT_DEFER(p)) {
        cmd_journal_done(c, p, p->code);
    }
    cmd_fs_req_free(c, p);
    cmd_title_req_free(c, p);
    cmd_app_req_free(c, p);
    to_reply(c, p);
    mark_card(c);
}

static int exec(CmdCtx *c, CmdPend *p)
{
    switch (p->type) {
    case CMD_T_ARM:
    case CMD_T_DISARM:
    case CMD_T_NET_RELEASE:
        return cmd_exec_link(c, p);
#ifdef MCP_RADIO
    case CMD_T_RADIO_OFF:
        return cmd_exec_radio(c, p);
#endif
    default:
        if (cmd_fs_is_type(p->type)) {
            return cmd_exec_fs(c, p);
        }
        if (cmd_title_is_type(p->type)) {
            return cmd_exec_title(c, p);
        }
        if (cmd_app_is_type(p->type)) {
            return cmd_exec_app(c, p);
        }
        return cmd_exec_sys(c, p);
    }
}

/* The entry is TAKEN: the begin write may block on the SD while mcp_net runs (a drop, a new command). Afterwards, under
 * the lock: an entry whose session ended gets `cancel` (written after the unlock) and does not run. */
static void start(CmdCtx *c, CmdPend *p)
{
    int rc = JOURNAL_OK;
    int orphan;
    if (c->journal != NULL && !p->nolog && NOT_DEFER(p)) {
        JournalLine l;
        fill_line(c, p, JSTEP_BEGIN, 0u, &l);
        rc = journal_write(c->journal, &l);
    }
    if (rc != JOURNAL_OK) {
        cmd_fs_req_free(c, p); /* M6a: while the entry still carries its order (the early error path may clear it) */
        cmd_title_req_free(c, p);
        cmd_app_req_free(c, p);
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
        if (!p->nolog && NOT_DEFER(p)) {
            (void)cmd_journal_step(c, p, JSTEP_CANCEL); /* the begin line has a closing line; the entry stays TAKEN till then */
        }
        release_c(c, p);
        return;
    }
    if (exec(c, p) == 0) {
        finish(c, p);
    }
}

static void run_post(CmdCtx *c, CmdPend *p)
{
    if (!p->delivered) { /* the Mac never heard OK: the link stays as it is */
        cmd_fs_undelivered(c, p);
        cmd_title_undelivered(c, p);
        cmd_app_undelivered(c, p);
#ifdef MCP_RADIO
        cmd_radio_undelivered(c, p);
#endif
        if (c->journal != NULL && !p->nolog && NOT_DEFER(p)) {
            JournalLine l;
            fill_line(c, p, JSTEP_CANCEL, 0u, &l);
            (void)journal_write(c->journal, &l);
        }
    } else if (cmd_fs_is_type(p->type)) {
        cmd_post_fs(c, p);
    } else if (cmd_title_is_type(p->type)) {
        (void)cmd_post_title(c, p);
    } else if (cmd_app_is_type(p->type)) {
        cmd_post_app(c, p);
    } else if (p->type == CMD_T_NET_RELEASE) {
        (void)cmd_post_link(c, p);
#ifdef MCP_RADIO
    } else if (p->type == CMD_T_RADIO_OFF) {
        (void)cmd_post_radio(c, p);
#endif
    } else {
        (void)cmd_post_sys(c, p);
    }
    release_c(c, p);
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
#ifdef MCP_RADIO
    cmd_radio_tick(c);
#endif
    cmd_app_tick(c); /* LF-1: the deadline of a caught context nobody took */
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
        return cmd_fs_is_type(p->type) ? 1 : 0; /* M6a: a hash job runs back to back */
    }
    p = pick(c, PEND_QUEUED, PEND_TAKEN);
    if (p == NULL) {
        return cmd_fs_pump(c) | cmd_title_pump(c); /* M6a / M7-1: a running file or install transfer: one block */
    }
    start(c, p);
    return 1;
}

/* M2-2 S1. 1 while a job runs or a command is TAKEN, RUNNING or waiting for its post step: the glue keeps the job arena and
 * keeps stepping the worker until this is 0. */
int cmd_work_busy(CmdCtx *c)
{
    unsigned i;
    int busy;
    if (c == NULL) {
        return 0;
    }
    plat_lock();
    busy = (c->job.active != 0 || c->link.bulk_running != 0);
    for (i = 0; i < CMD_PEND_MAX; i++) {
        uint8_t st = c->pend[i].state;
        if (st == PEND_TAKEN || st == PEND_RUNNING || st == PEND_POST) {
            busy = 1;
        }
    }
    plat_unlock();
    return busy;
}

/* M2-2 S1. The link has ended and the job did not: end it now. Every handle of the file layer is closed, the job's journal
 * sequence gets `cancel` (a command with an op id), and the job and its entry are cleared. Worker thread only. */
void cmd_work_cancel(CmdCtx *c)
{
    if (c == NULL) {
        return;
    }
    cmd_fs_abandon(c);
    cmd_title_abandon(c); /* M7-1: an install gets its own drop path (AM cancel, ticket rule, `cancel` line), never the blanket cancel */
    if (c->job.active) {
        CmdPend *p = &c->pend[c->job.slot % CMD_PEND_MAX];
        if (p->state != PEND_FREE && !p->nolog) {
            (void)cmd_journal_step(c, p, JSTEP_CANCEL);
        }
        plat_lock();
        c->job.active = 0;
        c->link.bulk_running = 0;
        plat_unlock();
        release_c(c, p);
    }
    mark_card(c);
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

#ifdef MCP_LAUNCH
/* LF-2B F1: STATUS byte 94, beside cmd_sd_free_poll. The PM is asked outside the lock (plat.h never holds it across a plat_* call);
 * a failed read stores all ones, never a guess. */
int cmd_title_poll(CmdCtx *c, int force)
{
    uint64_t t = 0;
    uint32_t now;
    int due;
    if (c == NULL) {
        return 0;
    }
    now = plat_now_ms();
    plat_lock();
    due = force || (!c->job.active && (!c->title_polled || (uint32_t)(now - c->title_read_ms) >= CMD_SD_POLL_MS));
    plat_unlock();
    if (!due) {
        return 0;
    }
    if (plat_running_title(&t) != PLAT_OK) {
        t = ~(uint64_t)0;
    }
    plat_lock();
    c->running_title = t;
    c->title_read_ms = now;
    c->title_polled = 1;
    plat_unlock();
    return 1;
}
#endif
