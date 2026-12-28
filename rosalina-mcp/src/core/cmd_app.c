/* SPDX-License-Identifier: GPL-3.0-or-later
 * LF-1: APP_LAUNCH and APP_CLOSE. See cmd_app.h. */
#include "small.h"
#include "cmd_app.h"

#ifdef MCP_LAUNCH

#include <string.h>

#include "cmd_title.h"
#include "plat.h"

#define SD_APP_HIGH 0x00040000u

static void hex16(uint64_t v, char out[17])
{
    static const char d[] = "0123456789abcdef";
    int i;
    for (i = 0; i < 16; i++) {
        out[i] = d[(unsigned)(v >> (60 - 4 * i)) & 15u];
    }
    out[16] = '\0';
}

static int refuse(Session *s, unsigned code, uint32_t detail)
{
    return (session_err(s, code, detail) != 0) ? 1 : 0;
}

int cmd_app_is_type(uint8_t type)
{
    return type == CMD_T_APP_LAUNCH || type == CMD_T_APP_CLOSE;
}

const char *cmd_app_name(uint8_t type)
{
    switch (type) {
    case CMD_T_APP_LAUNCH:
        return "APP_LAUNCH";
    case CMD_T_APP_CLOSE:
        return "APP_CLOSE";
    default:
        return "?";
    }
}

void cmd_app_init(CmdCtx *c)
{
    if (c == NULL) {
        return;
    }
    if (plat_app_available() != 0) {
        c->caps_extra |= CMD_CAP_APP;
    } else {
        c->caps_extra &= ~CMD_CAP_APP;
    }
#ifdef MCP_TITLES
    if ((c->caps_extra & CMD_CAP_APP) != 0u) {
        c->caps_extra |= CMD_CAP_APP_FRONT;
        return;
    }
#endif
    c->caps_extra &= ~CMD_CAP_APP_FRONT; /* no title code: nothing can say whether the title is installed */
}

/* ---- journal lines ----------------------------------------------------------------------------------------------- */

static int wline(CmdCtx *c, uint8_t type, const uint8_t op_id[16], JournalStep step, uint64_t tid, unsigned result)
{
    JournalLine l;
    if (c->journal == NULL) {
        return JOURNAL_OK;
    }
    memset(&l, 0, sizeof l);
    memcpy(l.op_id, op_id, 16u);
    (void)strncpy(l.command, cmd_app_name(type), JOURNAL_COMMAND_MAX);
    hex16(tid, l.target);
    l.step = step;
    l.result = (uint8_t)result;
    l.secs = plat_clock_secs2000();
    return journal_write(c->journal, &l);
}

/* The closing line. One that cannot be written is owed to the journal (journal_owe_done), as for every S command. */
static void wdone(CmdCtx *c, uint8_t type, const uint8_t op_id[16], uint64_t tid, unsigned result)
{
    JournalLine l;
    if (c->journal == NULL) {
        return;
    }
    memset(&l, 0, sizeof l);
    memcpy(l.op_id, op_id, 16u);
    (void)strncpy(l.command, cmd_app_name(type), JOURNAL_COMMAND_MAX);
    hex16(tid, l.target);
    l.step = JSTEP_DONE;
    l.result = (uint8_t)result;
    l.secs = plat_clock_secs2000();
    if (journal_write(c->journal, &l) != JOURNAL_OK) {
        journal_owe_done(c->journal, &l);
    }
}

/* ---- the network side -------------------------------------------------------------------------------------------- */

static int claim_req(CmdCtx *c)
{
    int ok = 0;
    plat_lock();
    if (c->app.req_state == 0u) {
        c->app.req_state = 1u;
        ok = 1;
    }
    plat_unlock();
    return ok ? 0 : -1;
}

static void drop_req(CmdCtx *c)
{
    plat_lock();
    c->app.req_state = 0u;
    plat_unlock();
}

int cmd_app_dispatch(Session *s, const ProtoHeader *h, const uint8_t *pl)
{
    CmdCtx *c = s->cmd;
    CmdApp *a;
    int queued = 0;
    int rc;
    uint32_t wait_ms = 0u;
    if ((c->caps_extra & CMD_CAP_APP) == 0u || s->role != MCP_ROLE_CONTROL) {
        return refuse(s, MCP_E_UNSUPPORTED, h->type);
    }
    a = &c->app;
    if (h->type == CMD_T_APP_LAUNCH) {
        if (h->len != APP_LAUNCH_LEN || pl[27] != 0u || pl[34] != 0u || pl[35] != 0u || pl[25] > APP_MODE_FRONT || pl[26] > 1u ||
            (pl[25] == APP_MODE_FRONT && (pl[26] != 0u || rd_u32(pl + 28) != 0u))) {
            (void)session_err(s, MCP_E_BAD_FRAME, h->type);
            return 1;
        }
        if (pl[25] == APP_MODE_FRONT && (c->caps_extra & CMD_CAP_APP_FRONT) == 0u) {
            return refuse(s, MCP_E_UNSUPPORTED, h->type);
        }
        if (pl[24] != 1u) {
            return refuse(s, MCP_E_POLICY, pl[24]); /* only the SD card */
        }
        wait_ms = rd_u16(pl + 32);
        if (wait_ms < APP_WAIT_MIN_MS || wait_ms > APP_WAIT_MAX_MS) {
            return refuse(s, MCP_E_TOO_BIG, wait_ms);
        }
    } else if (h->len != APP_CLOSE_LEN) {
        (void)session_err(s, MCP_E_BAD_FRAME, h->type);
        return 1;
    }
    if (claim_req(c) != 0) {
        return refuse(s, MCP_E_BUSY, APP_BUSY_ARMED); /* an earlier app command is still staged */
    }
    a->tid = rd_u64(pl + 16);
    if (h->type == CMD_T_APP_LAUNCH) {
        a->media = pl[24];
        a->mode = pl[25];
        a->flags = pl[26];
        a->ns_flags = rd_u32(pl + 28);
        a->wait_ms = (uint16_t)wait_ms;
    } else {
        a->media = 1u;
        a->mode = 0u;
        a->flags = 0u;
        a->ns_flags = 0u;
        a->wait_ms = 0u;
    }
    plat_lock();
    a->order = c->pend_order + 1u;
    a->owner = s->serial;
    plat_unlock();
    rc = cmd_s_accept_q(s, h, pl, JOB_OTHER, 0u, 0u, &queued);
    if (!queued) {
        drop_req(c);
    }
    return rc;
}

void cmd_app_req_free(CmdCtx *c, const CmdPend *p)
{
    if (c == NULL || p == NULL || !cmd_app_is_type(p->type)) {
        return;
    }
    plat_lock();
    if (c->app.req_state != 0u && c->app.order == p->order) {
        c->app.req_state = 0u;
    }
    plat_unlock();
}

/* A staged request whose entry was removed before the worker took it (the connection ended): free it. */
void cmd_app_session_gone(CmdCtx *c, uint32_t serial)
{
    unsigned i;
    int has_pend = 0;
    if (c == NULL || serial == 0u) {
        return;
    }
    plat_lock();
    if (c->app.req_state != 0u && c->app.owner == serial) {
        for (i = 0u; i < CMD_PEND_MAX; i++) {
            if (c->pend[i].state != PEND_FREE && c->pend[i].order == c->app.order) {
                has_pend = 1;
            }
        }
        if (!has_pend) {
            c->app.req_state = 0u;
        }
    }
    plat_unlock();
}

/* ---- the worker side: refusals (PROTOCOL 4.2), before `begin` ---------------------------------------------------- */

/* A bulk job runs, is queued or is on its way out, ahead of this entry (the test RADIO_OFF uses, cmd_link.c). */
static int bulk_busy(const CmdCtx *c, const CmdPend *self)
{
    unsigned i;
    int busy;
    plat_lock();
    busy = (c->link.bulk_running != 0 || c->job.active != 0);
    for (i = 0u; i < CMD_PEND_MAX; i++) {
        const CmdPend *q = &c->pend[i];
        if (q->state != PEND_FREE && q->kind >= JOB_WRITE && q->kind <= JOB_RECOVERY && (int32_t)(q->order - self->order) < 0) {
            busy = 1;
        }
    }
    plat_unlock();
    return busy;
}

static int is_protected_id(const CmdCtx *c, uint64_t tid)
{
#ifdef MCP_TITLES
    return cmd_title_is_protected(c, tid);
#else
    (void)c;
    return tid == 0x000400000F800100ull; /* the built-in floor (FBI, as TITLE_BUILTIN_PROTECT_FBI) holds in every build */
#endif
}

static int owned_by_us(const CmdCtx *c, uint64_t tid)
{
    if (tid == APP_TEST_ID) {
        return 1;
    }
#ifdef MCP_TITLES
    return cmd_title_owned_id(c, tid);
#else
    (void)c;
    return 0;
#endif
}

/* 0, or the code (and detail) of the first refusal, in the order of PROTOCOL 4.2. */
static unsigned refusal(CmdCtx *c, const CmdPend *p, uint64_t tid, int launch, int catch_it, uint32_t *detail)
{
    uint64_t run = 0u;
    int rc;
    *detail = 0u;
    if ((uint32_t)(tid >> 32) != SD_APP_HIGH) {
        return MCP_E_SYSTEM_TITLE;
    }
    if (is_protected_id(c, tid)) {
        return MCP_E_PROTECTED;
    }
    if (c->launch_setting == 0u || c->launch_setting > 2u) {
        return MCP_E_PERM_OFF; /* off, or not read: the setting is closed */
    }
    if (c->launch_setting == 1u && !owned_by_us(c, tid)) {
        return MCP_E_NOT_OWNED;
    }
    if (bulk_busy(c, p)) {
        *detail = APP_BUSY_JOB;
        return MCP_E_BUSY;
    }
    rc = plat_running_title(&run);
    if (rc != PLAT_OK) {
        *detail = 2u; /* never guess what runs */
        return MCP_E_RUNNING_TITLE;
    }
    if (launch) {
        if (run != 0u) {
            *detail = 1u;
            return MCP_E_RUNNING_TITLE; /* any application, not only this one */
        }
        if (catch_it && plat_app_debugger_on() == 0) {
            *detail = 4u;
            return MCP_E_NO_CATCH;
        }
    } else if (run != tid) {
        *detail = APP_NOT_FOUND;
        return MCP_E_NOT_FOUND;
    }
    return 0u;
}

/* The ERR of a call that failed after `begin`: the closing line carries the code. */
static int fail(CmdCtx *c, CmdPend *p, uint64_t tid, unsigned code, uint32_t detail)
{
    (void)cmd_title_poll(c, 1); /* LF-2B F1: a settle never reads an old title */
    wdone(c, p->type, p->op_id, tid, code);
    cmd_pend_err(p, code, detail);
    return 0;
}

/* A failure after an arm: drop the arm, then fail. A disarm that did not end in time (PLAT_E_BUSY) replaces the code with BUSY
 * 0x4405: the arm may still stand, so the first error is not the whole truth (LF-6b, review minor 7). */
static int fail_disarm(CmdCtx *c, CmdPend *p, uint64_t tid, unsigned code, uint32_t detail)
{
    if (plat_app_disarm() != PLAT_OK) {
        code = MCP_E_BUSY;
        detail = APP_BUSY_DISARM;
    }
    return fail(c, p, tid, code, detail);
}

static uint32_t ns_detail(int rc, int32_t ns)
{
    return (uint32_t)((ns != 0) ? ns : rc);
}

static int exec_launch(CmdCtx *c, CmdPend *p, const CmdApp *r)
{
    PlatAppSeen seen;
    int32_t ns = 0;
    uint8_t out[APP_LAUNCH_REPLY];
    unsigned err;
    uint32_t detail = 0u;
    int rc;
    int catch_it = (r->flags & 1u) != 0u;
    uint64_t tid = r->tid;
    err = refusal(c, p, tid, 1, catch_it, &detail);
    if (err != 0u) {
        cmd_pend_err(p, err, detail);
        return 0;
    }
    rc = wline(c, p->type, p->op_id, JSTEP_BEGIN, tid, 0u);
    if (rc != JOURNAL_OK) {
        cmd_pend_err(p, (rc == JOURNAL_E_DUP) ? MCP_E_BAD_OP_ID : MCP_E_JOURNAL, (uint32_t)(-rc));
        return 0;
    }
    if (catch_it) {
        if (wline(c, p->type, p->op_id, JSTEP_ARM, tid, 0u) != JOURNAL_OK) {
            return fail(c, p, tid, MCP_E_JOURNAL, 0u);
        }
        rc = plat_app_arm();
        if (rc == PLAT_E_APP_ARMED) {
            return fail(c, p, tid, MCP_E_BUSY, APP_BUSY_ARMED);
        }
        if (rc == PLAT_E_APP_NOCTX) {
            return fail(c, p, tid, MCP_E_BUSY, APP_BUSY_NOCTX);
        }
        if (rc == PLAT_E_APP_NODBG) {
            return fail(c, p, tid, MCP_E_NO_CATCH, 4u);
        }
        if (rc != PLAT_OK) {
            return fail(c, p, tid, MCP_E_IO, (uint32_t)(-rc));
        }
    }
    if (r->mode == 0u) {
        if (wline(c, p->type, p->op_id, JSTEP_LAUNCH, tid, 0u) != JOURNAL_OK) {
            if (catch_it) {
                return fail_disarm(c, p, tid, MCP_E_JOURNAL, 0u);
            }
            return fail(c, p, tid, MCP_E_JOURNAL, 0u);
        }
        rc = plat_app_launch_ns(tid, r->media, r->ns_flags, &ns);
        if (rc != PLAT_OK) {
            /* every failure path drops the arm: a stale context would catch the next launch by anyone */
            if (rc == PLAT_E_BUSY) {
                return catch_it ? fail_disarm(c, p, tid, MCP_E_BUSY, APP_BUSY_PORT) : fail(c, p, tid, MCP_E_BUSY, APP_BUSY_PORT);
            }
            return catch_it ? fail_disarm(c, p, tid, MCP_E_NS, ns_detail(rc, ns)) : fail(c, p, tid, MCP_E_NS, ns_detail(rc, ns));
        }
    }
    memset(&seen, 0, sizeof seen);
    rc = plat_app_wait(tid, catch_it, r->wait_ms, &seen);
    if (rc != PLAT_OK) {
        return catch_it ? fail_disarm(c, p, tid, MCP_E_IO, (uint32_t)(-rc)) : fail(c, p, tid, MCP_E_IO, (uint32_t)(-rc));
    }
    if (seen.outcome == PLAT_APP_SEEN && catch_it && seen.title_id != tid) {
        plat_app_release(); /* another title was launched: let it run, uncaught */
        return fail_disarm(c, p, tid, MCP_E_NO_CATCH, 3u);
    }
    if (seen.outcome != PLAT_APP_SEEN) {
        unsigned nc = (seen.outcome == PLAT_APP_UNCAUGHT) ? 2u : 1u;
        return catch_it ? fail_disarm(c, p, tid, MCP_E_NO_CATCH, nc) : fail(c, p, tid, MCP_E_NO_CATCH, nc);
    }
    out[0] = (uint8_t)(catch_it ? 1u : 0u);
    wr_u32(out + 1, seen.pid);
    wr_u32(out + 5, seen.pm_flags);
    wr_u32(out + 9, (uint32_t)ns);
    out[13] = (uint8_t)seen.waited_ms;
    out[14] = (uint8_t)(seen.waited_ms >> 8);
    if (catch_it) {
        c->app.caught_ms = plat_now_ms();
        c->app.caught_live = 1u; /* the worker alone writes these two */
    }
    (void)cmd_title_poll(c, 1); /* LF-2B F1: before the reply, so STATUS after it shows the new title */
    wdone(c, p->type, p->op_id, tid, 0u);
    cmd_pend_ok(p, out, APP_LAUNCH_REPLY);
    return 0;
}

/* ---- mode 2, front: HOME's own note, then one restart (APP-FRONT-PLAN 3, Route 1) -------------------------------- */

/* The note HOME reads when it starts: u32 3, u32 0x98, the title, u32 media (1 = SD), u32 0xFFFFFFFF; zeros to 0x40. */
static void build_note(uint8_t note[PLAT_APP_NOTE_LEN], uint64_t tid)
{
    memset(note, 0, PLAT_APP_NOTE_LEN);
    wr_u32(note, 3u);
    wr_u32(note + 4, 0x98u);
    wr_u64(note + 8, tid);
    wr_u32(note + 16, 1u);
    wr_u32(note + 20, 0xFFFFFFFFu);
}

/* A note that stays stored would open the title at some later restart, so every path that does not restart zeroes it. */
static int clear_note(void)
{
    static const uint8_t zero[PLAT_APP_NOTE_LEN];
    return plat_app_note_store(zero);
}

/* The title is on the SD card: 0, or the ERR code. A build without the title code never gets here (no capability bit). */
static unsigned installed_refusal(CmdCtx *c, uint64_t tid, uint32_t *detail)
{
#ifdef MCP_TITLES
    return cmd_title_installed(c, tid, detail);
#else
    (void)c;
    (void)tid;
    *detail = 0u;
    return MCP_E_UNSUPPORTED;
#endif
}

/* Stores the note, reads it back and compares all of it. The post step restarts, after the OK has gone out. */
static int exec_front(CmdCtx *c, CmdPend *p, const CmdApp *r)
{
    uint8_t note[PLAT_APP_NOTE_LEN];
    uint8_t back[PLAT_APP_NOTE_LEN];
    static const uint8_t out[APP_LAUNCH_REPLY]; /* nothing was launched yet: all zero */
    unsigned err;
    uint32_t detail = 0u;
    uint64_t tid = r->tid;
    int rc;
    err = refusal(c, p, tid, 1, 0, &detail);
    if (err == 0u) {
        err = installed_refusal(c, tid, &detail);
    }
    if (err != 0u) {
        cmd_pend_err(p, err, detail);
        return 0;
    }
    rc = wline(c, p->type, p->op_id, JSTEP_BEGIN, tid, 0u);
    if (rc != JOURNAL_OK) {
        cmd_pend_err(p, (rc == JOURNAL_E_DUP) ? MCP_E_BAD_OP_ID : MCP_E_JOURNAL, (uint32_t)(-rc));
        return 0;
    }
    if (wline(c, p->type, p->op_id, JSTEP_LAUNCH, tid, 0u) != JOURNAL_OK) {
        return fail(c, p, tid, MCP_E_JOURNAL, 0u);
    }
    build_note(note, tid);
    rc = plat_app_note_store(note);
    if (rc == PLAT_OK) {
        memset(back, 0xAA, sizeof back); /* a read that writes nothing cannot look like a match */
        rc = plat_app_note_load(back);
        if (rc == PLAT_OK && memcmp(back, note, sizeof note) != 0) {
            rc = PLAT_E_IO;
        }
    }
    if (rc != PLAT_OK) {
        return fail(c, p, tid, MCP_E_IO, (clear_note() == PLAT_OK) ? APP_IO_NOTE : APP_IO_NOTE_LEFT);
    }
    p->post = 1u;
    p->reply_close = 1u;
    cmd_pend_ok(p, out, APP_LAUNCH_REPLY);
    return 0;
}

static uint64_t staged_tid(CmdCtx *c)
{
    uint64_t tid;
    plat_lock();
    tid = c->app.tid; /* still this entry's: the request is freed with it, after the post step */
    plat_unlock();
    return tid;
}

/* The post step of mode 2: the OK has gone out. As REBOOT (cmd_sys.c), with the restart that keeps HOME's note. The running
 * title is read once more: an application opened since the first check (or a read that fails) is never cut by the restart. */
void cmd_post_app(CmdCtx *c, CmdPend *p)
{
    PlatArmResult r;
    uint64_t tid = staged_tid(c);
    uint64_t run = 0u;
    if (plat_running_title(&run) != PLAT_OK || run != 0u) {
        (void)clear_note();
        wdone(c, p->type, p->op_id, tid, MCP_E_RUNNING_TITLE);
        return;
    }
    memset(&r, 0, sizeof r);
    (void)plat_disarm(PLAT_ARM_INPUT | PLAT_ARM_DEBUGGER, &r);
    if (plat_stop_link() != PLAT_OK) {
        (void)clear_note();
        wdone(c, p->type, p->op_id, tid, MCP_E_IO);
        return;
    }
    wdone(c, p->type, p->op_id, tid, 0u);
    if (plat_app_restart() != PLAT_OK) {
        (void)clear_note(); /* the console is still up */
    }
}

/* The OK never reached the Mac: no restart, no note, and the journal says the command was undone. */
void cmd_app_undelivered(CmdCtx *c, const CmdPend *p)
{
    if (c == NULL || p == NULL || !cmd_app_is_type(p->type) || p->post == 0u) {
        return;
    }
    (void)clear_note();
    (void)wline(c, p->type, p->op_id, JSTEP_CANCEL, staged_tid(c), 0u);
}

static int exec_close(CmdCtx *c, CmdPend *p, const CmdApp *r)
{
    unsigned err;
    uint32_t detail = 0u;
    err = refusal(c, p, r->tid, 0, 0, &detail);
    if (err != 0u) {
        cmd_pend_err(p, err, detail);
        return 0;
    }
#ifdef MCP_APP_CLOSE
    /* MCP_APP_CLOSE (a debug build only, never a release): the old close, restored from before LF-CLOSE B1. On the console
     * (row R3c) it ended the app but HOME kept its card, and the app froze when it was opened again: the switch is off by default. */
    {
        int32_t ns = 0, pm = 0;
        uint16_t gone = 0u;
        uint8_t out[APP_CLOSE_REPLY];
        int rc;
        uint64_t tid = r->tid;
        rc = wline(c, p->type, p->op_id, JSTEP_BEGIN, tid, 0u);
        if (rc != JOURNAL_OK) {
            cmd_pend_err(p, (rc == JOURNAL_E_DUP) ? MCP_E_BAD_OP_ID : MCP_E_JOURNAL, (uint32_t)(-rc));
            return 0;
        }
        if (wline(c, p->type, p->op_id, JSTEP_TERMINATE, tid, 0u) != JOURNAL_OK) {
            return fail(c, p, tid, MCP_E_JOURNAL, 0u);
        }
        rc = plat_app_close(tid, &ns, &pm, &gone);
        if (rc == PLAT_E_BUSY) {
            return fail(c, p, tid, MCP_E_BUSY, APP_BUSY_PORT);
        }
        if (rc == PLAT_E_IO) {
            return fail(c, p, tid, MCP_E_IO, APP_IO_ORDERED); /* ordered, not gone in time */
        }
        if (rc != PLAT_OK) {
            return fail(c, p, tid, MCP_E_NS, ns_detail(rc, ns));
        }
        c->app.caught_live = 0u; /* the process and its context are gone */
        wr_u32(out, (uint32_t)ns);
        wr_u32(out + 4, (uint32_t)pm);
        out[8] = (uint8_t)gone;
        out[9] = (uint8_t)(gone >> 8);
        (void)cmd_title_poll(c, 1);
        wdone(c, p->type, p->op_id, tid, 0u);
        cmd_pend_ok(p, out, APP_CLOSE_REPLY);
        return 0;
    }
#else
    /* LF-CLOSE: a close sent from here leaves HOME's card stale and the app freezes on reopen; the close is always
     * refused, before `begin`: no journal line, no platform call, and a caught context is left as it is. */
    cmd_pend_err(p, MCP_E_POLICY, APP_REFUSE_HOME);
    return 0;
#endif
}

int cmd_exec_app(CmdCtx *c, CmdPend *p)
{
    CmdApp r;
    int have;
    plat_lock();
    have = (c->app.req_state != 0u && c->app.order == p->order);
    r = c->app;
    plat_unlock();
    if (!have) {
        cmd_pend_err(p, MCP_E_IO, 0u);
        return 0;
    }
    if (p->type != CMD_T_APP_LAUNCH) {
        return exec_close(c, p, &r);
    }
    return (r.mode == APP_MODE_FRONT) ? exec_front(c, p, &r) : exec_launch(c, p, &r);
}

/* The deadline (LAUNCH-FIX-PLAN 4.3 step 7): a caught context that no client took in APP_DEADLINE_MS is released, so the
 * application is not left stopped for ever. Worker thread, one call per step. */
void cmd_app_tick(CmdCtx *c)
{
    if (c == NULL) {
        return;
    }
    plat_app_late();
    if (c->app.caught_live == 0u) {
        return;
    }
    if (plat_app_taken() != 0) {
        c->app.caught_live = 0u;
        return;
    }
    if ((uint32_t)(plat_now_ms() - c->app.caught_ms) >= APP_DEADLINE_MS) {
        plat_app_release();
        c->app.caught_live = 0u;
    }
}

#endif /* MCP_LAUNCH */
