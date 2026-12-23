/* SPDX-License-Identifier: GPL-3.0-or-later
 * The trial pair. See trial.h. FROZEN CODE: no libc beyond <string.h>, no __FILE__, no assert, no recursion, no malloc. */
#include "trial.h"

#ifdef MCP_AUTO_UPDATE

#include <string.h>

#define REC_LEN 84u

/* ---- small helpers ---- */

static int eq32(const uint8_t *a, const uint8_t *b)
{
    return memcmp(a, b, 32u) == 0;
}

static void le32_put(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)(v & 0xFFu);
    p[1] = (uint8_t)((v >> 8) & 0xFFu);
    p[2] = (uint8_t)((v >> 16) & 0xFFu);
    p[3] = (uint8_t)((v >> 24) & 0xFFu);
}

static uint32_t le32_get(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint32_t fnv1a(const uint8_t *d, size_t n)
{
    uint32_t h = 2166136261u;
    size_t i;
    for (i = 0; i < n; i++) {
        h ^= d[i];
        h *= 16777619u;
    }
    return h;
}

/* ---- the record: 84 bytes, "UPT1", state, verdict, boots, 0, builds, shas, FNV-1a of bytes 0..79 ---- */

static int rec_state_ok(uint8_t s)
{
    return (s >= TRIAL_APPLIED && s <= TRIAL_STUCK) || s == TRIAL_APPLYING;
}

size_t trial_rec_format(const TrialRecord *r, uint8_t *out, size_t cap)
{
    if (r == NULL || out == NULL || cap < REC_LEN || !rec_state_ok(r->state) || r->verdict > TRIAL_VERDICT_PAGE) {
        return 0;
    }
    memcpy(out, "UPT1", 4u);
    out[4] = r->state;
    out[5] = r->verdict;
    out[6] = r->boots;
    out[7] = 0;
    le32_put(out + 8, r->new_build);
    le32_put(out + 12, r->bak_build);
    memcpy(out + 16, r->new_sha, 32u);
    memcpy(out + 48, r->bak_sha, 32u);
    le32_put(out + 80, fnv1a(out, 80u));
    return REC_LEN;
}

int trial_rec_parse(const uint8_t *data, size_t len, TrialRecord *r)
{
    TrialRecord x;
    if (data == NULL || r == NULL || len != REC_LEN || memcmp(data, "UPT1", 4u) != 0 || le32_get(data + 80) != fnv1a(data, 80u) ||
        data[7] != 0u || !rec_state_ok(data[4]) || data[5] > TRIAL_VERDICT_PAGE) {
        return -1;
    }
    memset(&x, 0, sizeof x);
    x.state = data[4];
    x.verdict = data[5];
    x.boots = data[6];
    x.new_build = le32_get(data + 8);
    x.bak_build = le32_get(data + 12);
    memcpy(x.new_sha, data + 16, 32u);
    memcpy(x.bak_sha, data + 48, 32u);
    *r = x;
    return 0;
}

/* ---- the boot decision ---- */

static uint8_t result_of_verdict(uint8_t verdict)
{
    if (verdict == TRIAL_VERDICT_TIMER) {
        return TRIAL_RES_RB_TIMER;
    }
    if (verdict == TRIAL_VERDICT_PAGE) {
        return TRIAL_RES_RB_PAGE;
    }
    return TRIAL_RES_RB_BOOTS;
}

static TrialDecision dec(TrialDecideKind k, uint8_t result, uint8_t stuck, uint8_t nb)
{
    TrialDecision d;
    d.kind = k;
    d.result = result;
    d.stuck = stuck;
    d.new_boots = nb;
    return d;
}

static TrialDecision decide_old_runs(const TrialFacts *f)
{
    uint8_t res = TRIAL_RES_RB_BOOTS;
    if (f->rec_state == TRIAL_APPLYING || (f->rec_state == TRIAL_STUCK && f->boots == 0u)) {
        res = TRIAL_RES_APPLY_NOT_DONE;
    } else if (f->rec_state == TRIAL_ROLLED_BACK || f->verdict != TRIAL_VERDICT_NONE) {
        res = result_of_verdict(f->verdict);
    }
    return dec(TRIAL_D_OLD_RUNS, res, TRIAL_STUCK_NONE, 0);
}

TrialDecision trial_decide(const TrialFacts *f)
{
    uint8_t nb;
    if (f == NULL) {
        return dec(TRIAL_D_STUCK, 0, TRIAL_STUCK_RECORD_DAMAGED, 0);
    }
    if (f->ly && f->record_present) {
        return dec(TRIAL_D_ESCAPED, 0, 0, 0);
    }
    if (!f->record_present) {
        return dec(TRIAL_D_NONE, 0, 0, 0);
    }
    if (f->record_damaged) {
        return dec(TRIAL_D_STUCK, 0, TRIAL_STUCK_RECORD_DAMAGED, 0);
    }
    if (!f->self_hash_ok) {
        return dec(TRIAL_D_STUCK, 0, TRIAL_STUCK_FS_STEP, 0);
    }
    if (f->self_is_bak) {
        return decide_old_runs(f);
    }
    if (!f->self_is_new) {
        return dec(TRIAL_D_STALE, TRIAL_RES_STALE, 0, 0);
    }
    if (!f->bak_good && f->rec_state != TRIAL_ROLLED_BACK) {
        return dec(TRIAL_D_STUCK, 0, TRIAL_STUCK_NO_GOOD_COPY, 0);
    }
    nb = f->boots >= TRIAL_BOOTS_MAX ? (uint8_t)TRIAL_BOOTS_MAX : (uint8_t)(f->boots + 1u);
    if (nb >= 2u || f->verdict != TRIAL_VERDICT_NONE) {
        return dec(TRIAL_D_ROLLBACK, 0, 0, nb);
    }
    return dec(TRIAL_D_PENDING, 0, 0, nb);
}

/* ---- card helpers (the lock is held by the public entry) ---- */

static void lock(void)
{
    TrialFs_Lock();
}

static void unlock(void)
{
    TrialFs_Unlock();
}

static int fs_del_ok(const char *path)
{
    int rc = TrialFs_Del(path);
    return (rc == TRIAL_FS_OK || rc == TRIAL_FS_NOENT) ? 0 : -1;
}

static int fs_ren(const char *from, const char *to)
{
    return TrialFs_Rename(from, to) == TRIAL_FS_OK ? 0 : -1;
}

/* 0 = hashed, 1 = not there, -1 = failed */
static int fs_hash(const char *path, uint8_t out[32])
{
    int rc = TrialFs_Hash(path, out);
    if (rc == TRIAL_FS_OK) {
        return 0;
    }
    return rc == TRIAL_FS_NOENT ? 1 : -1;
}

/* 1 when path hashes to want, 0 when it does not (or is not there), -1 failed */
static int fs_is(const char *path, const uint8_t want[32])
{
    uint8_t h[32];
    int rc = fs_hash(path, h);
    if (rc != 0) {
        return rc < 0 ? -1 : 0;
    }
    return eq32(h, want) ? 1 : 0;
}

/* 1 when path holds a whole record, 0 when not, -1 on a card error other than "not there" (the record goes into t->rec only on 1) */
static int rec_peek(Trial *t, const char *path, int *rc_out)
{
    size_t len = 0;
    int rc = TrialFs_Read(path, t->buf, sizeof t->buf, &len);
    *rc_out = rc;
    if (rc != TRIAL_FS_OK) {
        return rc == TRIAL_FS_NOENT ? 0 : -1;
    }
    return trial_rec_parse(t->buf, len, &t->rec) == 0 ? 1 : 0;
}

/* The record: temp file, then delete the old, then rename (a rename never replaces). When the last rename of an earlier write
 * failed, the only whole copy is the temp (rec_tmp): it is renamed into place first, and never deleted before that works. */
static int rec_write(Trial *t, const TrialRecord *r)
{
    size_t n;
    if (t->rec_tmp) {
        if (fs_ren(TRIAL_PATH_REC_TMP, TRIAL_PATH_REC) == 0) {
            t->rec_tmp = 0;
        } else {
            TrialRecord keep = t->rec;
            int rc = 0;
            int ok = rec_peek(t, TRIAL_PATH_REC, &rc);
            t->rec = keep;
            if (ok != 1) {
                return -1; /* nothing deleted: the temp stays the record */
            }
            t->rec_tmp = 0;
        }
    }
    n = trial_rec_format(r, t->buf, sizeof t->buf);
    if (n == 0u || fs_del_ok(TRIAL_PATH_REC_TMP) != 0) {
        return -1;
    }
    if (TrialFs_Write(TRIAL_PATH_REC_TMP, t->buf, n) != TRIAL_FS_OK) {
        return -1;
    }
    {
        TrialRecord keep = t->rec;
        int rc = 0;
        int ok = rec_peek(t, TRIAL_PATH_REC_TMP, &rc);
        t->rec = keep;
        if (ok != 1) {
            return -1;
        }
    }
    if (fs_del_ok(TRIAL_PATH_REC) != 0) {
        t->rec_tmp = 1;
        return -1;
    }
    if (fs_ren(TRIAL_PATH_REC_TMP, TRIAL_PATH_REC) != 0) {
        t->rec = *r; /* the temp holds the new record and the old one is gone */
        t->have_rec = 1;
        t->trial_open = 1;
        t->rec_tmp = 1;
        return -1;
    }
    t->rec = *r;
    t->have_rec = 1;
    t->trial_open = 1;
    return 0;
}

/* The temp goes first: a cut in between leaves the record, never a temp alone. */
static int rec_drop(Trial *t)
{
    if (fs_del_ok(TRIAL_PATH_REC_TMP) != 0 || fs_del_ok(TRIAL_PATH_REC) != 0) {
        return -1;
    }
    t->rec_tmp = 0;
    t->have_rec = 0;
    t->trial_open = 0;
    return 0;
}

/* one digit, the TrialResult number (trial.h), no newline: STATUS byte 137 holds the same value */
static void result_file(Trial *t, uint8_t result)
{
    if (result > TRIAL_RES_KEPT_BY_PAGE || fs_del_ok(TRIAL_PATH_RESULT) != 0) {
        return;
    }
    t->buf[0] = (uint8_t)('0' + result);
    (void)TrialFs_Write(TRIAL_PATH_RESULT, t->buf, 1u); /* best effort */
}

typedef enum { REC_ABSENT, REC_OK, REC_DAMAGED } RecLoad;

/* recover like fsseq_list_recover: a whole temp is adopted when the record is missing, else dropped; a card error is "damaged", never "absent" */
static RecLoad rec_load(Trial *t)
{
    int rc = 0;
    int ok = rec_peek(t, TRIAL_PATH_REC, &rc);
    t->rec_tmp = 0;
    if (rc == TRIAL_FS_OK) {
        int rc2 = 0;
        if (ok != 1) {
            return REC_DAMAGED; /* the temp is left alone */
        }
        {
            TrialRecord keep = t->rec;
            (void)rec_peek(t, TRIAL_PATH_REC_TMP, &rc2);
            t->rec = keep;
        }
        if (rc2 != TRIAL_FS_NOENT) {
            (void)fs_del_ok(TRIAL_PATH_REC_TMP); /* best effort: a left temp is dropped again next boot */
        }
        return REC_OK;
    }
    if (rc != TRIAL_FS_NOENT) {
        return REC_DAMAGED;
    }
    ok = rec_peek(t, TRIAL_PATH_REC_TMP, &rc);
    if (rc == TRIAL_FS_NOENT) {
        return REC_ABSENT;
    }
    if (rc != TRIAL_FS_OK) {
        return REC_DAMAGED;
    }
    if (ok != 1) {
        (void)fs_del_ok(TRIAL_PATH_REC_TMP);
        return REC_ABSENT;
    }
    if (fs_ren(TRIAL_PATH_REC_TMP, TRIAL_PATH_REC) != 0) {
        t->rec_tmp = 1; /* used from RAM; the next write adopts the temp first */
    }
    return REC_OK;
}

/* STUCK: no reboot, no timer; a write of state STUCK is tried (RAM holds it when that fails) */
static void go_stuck(Trial *t, uint8_t reason)
{
    t->state = TRIAL_STUCK;
    t->stuck = reason;
    t->armed = 0;
    if (t->have_rec && reason != TRIAL_STUCK_RECORD_DAMAGED && reason != TRIAL_STUCK_COUNT_WRITE && t->rec.state != TRIAL_STUCK) {
        TrialRecord r = t->rec;
        r.state = TRIAL_STUCK;
        (void)rec_write(t, &r);
    }
}

/* ---- rollback R1-R7 ---- */

typedef struct {
    uint8_t cxi[32];
    int cxi_there;
} Rb;

static int rb_r2(Trial *t, Rb *rb, int *skip_r3)
{
    uint8_t h[32];
    int rc = fs_hash(TRIAL_PATH_NEW, h);
    if (rc == 1) {
        return 0;
    }
    if (rc < 0) {
        return TRIAL_STUCK_FS_STEP;
    }
    if (eq32(h, t->rec.bak_sha)) {
        *skip_r3 = 1;
        return 0;
    }
    if (rb->cxi_there && eq32(h, rb->cxi)) {
        return TRIAL_STUCK_DUPLICATE;
    }
    return fs_del_ok(TRIAL_PATH_NEW) == 0 ? 0 : TRIAL_STUCK_FS_STEP;
}

static int rb_r3(Trial *t)
{
    int ok = fs_is(TRIAL_PATH_BAK, t->rec.bak_sha);
    if (ok < 0) {
        return TRIAL_STUCK_FS_STEP;
    }
    if (ok == 0) {
        return TRIAL_STUCK_NO_GOOD_COPY;
    }
    if (fs_ren(TRIAL_PATH_BAK, TRIAL_PATH_NEW) != 0) {
        return TRIAL_STUCK_FS_STEP;
    }
    return fs_is(TRIAL_PATH_NEW, t->rec.bak_sha) == 1 ? 0 : TRIAL_STUCK_READBACK;
}

static int rb_r4(Trial *t, Rb *rb)
{
    uint8_t h[32];
    int rc = fs_hash(TRIAL_PATH_BAD, h);
    if (rc < 0) {
        return TRIAL_STUCK_FS_STEP;
    }
    if (rc == 0) {
        if (eq32(h, t->rec.bak_sha) || (rb->cxi_there && eq32(h, rb->cxi))) {
            return TRIAL_STUCK_DUPLICATE;
        }
        if (fs_del_ok(TRIAL_PATH_BAD) != 0) {
            return TRIAL_STUCK_FS_STEP;
        }
    }
    if (!rb->cxi_there) {
        return 0;
    }
    if (fs_ren(TRIAL_PATH_CXI, TRIAL_PATH_BAD) != 0) {
        return TRIAL_STUCK_FS_STEP;
    }
    return 0;
}

static int rb_r5(void)
{
    return fs_ren(TRIAL_PATH_NEW, TRIAL_PATH_CXI) == 0 ? 0 : TRIAL_STUCK_FS_STEP;
}

/* The card must never lack rosalina.cxi while a good copy is on it: when it is gone, put the old build back, else the new one,
 * from any of the three other names (a name counts only when its hash reads as the wanted sha). A rename that reports an
 * error but worked is seen by the hash. Does nothing when rosalina.cxi is there or its read failed. */
static void put_any_back(Trial *t)
{
    static const char *const src[3] = {TRIAL_PATH_BAK, TRIAL_PATH_NEW, TRIAL_PATH_BAD};
    const uint8_t *want[2];
    uint8_t h[32];
    unsigned w;
    unsigned p;
    want[0] = t->rec.bak_sha;
    want[1] = t->rec.new_sha;
    if (fs_hash(TRIAL_PATH_CXI, h) == 0) {
        return;
    }
    for (w = 0; w < 2u; w++) {
        for (p = 0; p < 3u; p++) {
            int rc;
            if (fs_is(src[p], want[w]) != 1) {
                continue;
            }
            (void)fs_ren(src[p], TRIAL_PATH_CXI);
            rc = fs_hash(TRIAL_PATH_CXI, h);
            if (rc == 0) { /* it is there (as the wanted file, or as something else we do not touch) or unreadable */
                return;
            }
        }
    }
}

static TrialAction rb_finish(Trial *t, int sys_ok)
{
    TrialRecord r;
    uint8_t res = result_of_verdict(t->rec.verdict);
    if (fs_is(TRIAL_PATH_CXI, t->rec.bak_sha) != 1) {
        uint8_t h[32];
        int there = fs_hash(TRIAL_PATH_CXI, h) == 0;
        if (!there) {
            put_any_back(t);
        }
        if (there || fs_is(TRIAL_PATH_CXI, t->rec.bak_sha) != 1) {
            go_stuck(t, TRIAL_STUCK_READBACK);
            return TRIAL_ACT_NONE;
        }
    }
    TrialFs_MarkerDrop();
    r = t->rec;
    r.state = TRIAL_ROLLED_BACK;
    (void)rec_write(t, &r); /* the old module's next boot deletes the record from the shas alone */
    t->state = TRIAL_ROLLED_BACK;
    t->armed = 0;
    t->result = res;
    result_file(t, res);
    if (t->boots < TRIAL_CEILING && sys_ok && TrialFs_Reboot()) {
        return TRIAL_ACT_REBOOTED;
    }
    t->reboot_owed = 1;
    return TRIAL_ACT_NONE;
}

/* a rollback step failed: put a good copy back if rosalina.cxi is gone; the old build there finishes the rollback, else STUCK */
static TrialAction rb_stuck(Trial *t, uint8_t reason, int sys_ok)
{
    put_any_back(t);
    if (fs_is(TRIAL_PATH_CXI, t->rec.bak_sha) == 1) {
        return rb_finish(t, sys_ok);
    }
    go_stuck(t, reason);
    return TRIAL_ACT_NONE;
}

static TrialAction rollback(Trial *t, int sys_ok)
{
    Rb rb;
    int skip_r3 = 0;
    int rc;
    int h;
    memset(&rb, 0, sizeof rb);
    h = fs_hash(TRIAL_PATH_CXI, rb.cxi);
    if (h < 0) {
        return rb_stuck(t, TRIAL_STUCK_FS_STEP, sys_ok);
    }
    rb.cxi_there = (h == 0);
    if (!(rb.cxi_there && eq32(rb.cxi, t->rec.bak_sha))) { /* R1 */
        rc = rb_r2(t, &rb, &skip_r3);
        if (rc == 0 && !skip_r3) {
            rc = rb_r3(t);
        }
        if (rc == 0) {
            rc = rb_r4(t, &rb);
        }
        if (rc == 0) {
            rc = rb_r5();
        }
        if (rc != 0) {
            return rb_stuck(t, (uint8_t)rc, sys_ok);
        }
    }
    return rb_finish(t, sys_ok);
}

/* ---- the early check ---- */

void trial_init(Trial *t)
{
    memset(t, 0, sizeof *t);
    t->state = TRIAL_NONE;
}

static void drop_and_finish(Trial *t, uint8_t result)
{
    if (rec_drop(t) != 0) {
        go_stuck(t, TRIAL_STUCK_FS_STEP);
        return;
    }
    t->state = TRIAL_NONE;
    t->result = result;
    result_file(t, result);
}

static TrialAction count_and_go(Trial *t, const TrialDecision *d, int sys_ok, uint64_t now_ms)
{
    TrialRecord r = t->rec;
    r.boots = d->new_boots;
    r.state = d->kind == TRIAL_D_ROLLBACK ? TRIAL_ROLLBACK_OWED : TRIAL_PENDING;
    if (rec_write(t, &r) != 0) {
        if (d->kind != TRIAL_D_ROLLBACK) {
            t->boots = t->rec.boots; /* the card's count, not the one asked for */
            go_stuck(t, TRIAL_STUCK_COUNT_WRITE); /* this boot never reboots */
            return TRIAL_ACT_NONE;
        }
        /* a rollback needs no new file: the renames bring the old build back, uncounted. It asks for no reset itself, but
         * boots stays below the ceiling, so the reboot loop asks: from 30 s on, ten times, while the link is not READY */
        TrialAction a;
        t->boots = TRIAL_CEILING;
        a = rollback(t, 0);
        t->boots = t->rec.boots; /* uncounted: the card still says its own count */
        return a;
    }
    t->boots = d->new_boots;
    if (d->kind == TRIAL_D_ROLLBACK) {
        return rollback(t, sys_ok);
    }
    TrialFs_MarkerDrop(); /* the trial's own count now protects this boot */
    t->state = TRIAL_PENDING;
    t->armed = 1;
    t->t_check_ms = now_ms;
    return TRIAL_ACT_PENDING;
}

static TrialAction act_on(Trial *t, const TrialDecision *d, int sys_ok, uint64_t now_ms)
{
    switch (d->kind) {
    case TRIAL_D_ESCAPED:
        t->state = TRIAL_ESCAPED;
        return TRIAL_ACT_NONE;
    case TRIAL_D_NONE:
        t->state = TRIAL_NONE;
        return TRIAL_ACT_NONE;
    case TRIAL_D_STUCK:
        go_stuck(t, d->stuck);
        return TRIAL_ACT_NONE;
    case TRIAL_D_OLD_RUNS:
    case TRIAL_D_STALE:
        drop_and_finish(t, d->result);
        return TRIAL_ACT_NONE;
    default:
        return count_and_go(t, d, sys_ok, now_ms);
    }
}

TrialAction trial_early_check(Trial *t, const uint8_t self_sha[32], int self_hash_ok, int ly_seen, int sys_ok, uint64_t now_ms)
{
    TrialFacts f;
    TrialDecision d;
    RecLoad rl;
    TrialAction a;
    if (self_sha == NULL) {
        return TRIAL_ACT_NONE;
    }
    lock();
    memcpy(t->self_sha, self_sha, 32u);
    t->self_ok = self_hash_ok != 0 && !eq32(self_sha, (const uint8_t[32]){0});
    t->ly = ly_seen != 0;
    memset(&f, 0, sizeof f);
    f.ly = t->ly;
    f.self_hash_ok = t->self_ok;
    if (t->ly) { /* read only: nothing is recovered, written or deleted */
        int rc = 0;
        int rc2 = 0;
        int ok = rec_peek(t, TRIAL_PATH_REC, &rc);
        rl = rc == TRIAL_FS_NOENT ? REC_ABSENT : (ok == 1 ? REC_OK : REC_DAMAGED);
        t->have_rec = (rl == REC_OK);
        if (t->have_rec) {
            t->boots = t->rec.boots;
        }
        t->trial_open = rl != REC_ABSENT;
        if (!t->trial_open) {
            TrialRecord keep = t->rec;
            (void)rec_peek(t, TRIAL_PATH_REC_TMP, &rc2);
            t->rec = keep;
            t->trial_open = rc2 != TRIAL_FS_NOENT;
        }
        f.record_present = t->trial_open;
        d = trial_decide(&f);
        a = act_on(t, &d, sys_ok, now_ms);
        unlock();
        return a;
    }
    rl = rec_load(t);
    f.record_present = (rl != REC_ABSENT);
    f.record_damaged = (rl == REC_DAMAGED);
    t->have_rec = (rl == REC_OK);
    t->trial_open = f.record_present;
    if (rl == REC_OK && t->self_ok) {
        f.self_is_new = eq32(self_sha, t->rec.new_sha);
        f.self_is_bak = eq32(self_sha, t->rec.bak_sha);
        f.rec_state = t->rec.state;
        f.verdict = t->rec.verdict;
        f.boots = t->rec.boots;
        if (f.self_is_new && !f.self_is_bak) {
            f.bak_good = fs_is(TRIAL_PATH_BAK, t->rec.bak_sha) != 0 || fs_is(TRIAL_PATH_NEW, t->rec.bak_sha) != 0;
        }
    }
    d = trial_decide(&f);
    if (d.kind == TRIAL_D_STUCK && rl == REC_OK) {
        t->boots = t->rec.boots;
    }
    d = trial_decide(&f);
    a = act_on(t, &d, sys_ok, now_ms);
    unlock();
    return a;
}

/* ---- apply A1-A7 with its own undo ---- */

static TrialReply apply_fail(Trial *t, int step)
{
    t->fail_step = step;
    return TRIAL_R_IO;
}

/* the undo before the swap: nothing was renamed, the record goes */
static TrialReply undo_unswapped(Trial *t, int step)
{
    if (rec_drop(t) != 0) {
        go_stuck(t, TRIAL_STUCK_FS_STEP);
    }
    return apply_fail(t, step);
}

/* The undo after A3 (A4-A7): rosalina.cxi must end as the old build, or as a good build with the record kept and STUCK.
 * If rosalina.cxi holds something else and .bak reads as the old build, rosalina.cxi goes to the staged name first; only when it
 * is then gone does .bak go back to it. Any rename may report an error and have worked: the hash decides. */
static TrialReply apply_undo(Trial *t, int step)
{
    uint8_t h[32];
    int rc = fs_hash(TRIAL_PATH_CXI, h);
    if (!(rc == 0 && eq32(h, t->rec.bak_sha)) && fs_is(TRIAL_PATH_BAK, t->rec.bak_sha) == 1) {
        (void)fs_ren(TRIAL_PATH_CXI, TRIAL_PATH_NEW);
        if (fs_hash(TRIAL_PATH_CXI, h) != 0) {
            (void)fs_ren(TRIAL_PATH_BAK, TRIAL_PATH_CXI);
        }
    }
    put_any_back(t);
    rc = fs_hash(TRIAL_PATH_CXI, h);
    if (rc == 0 && eq32(h, t->rec.bak_sha)) {
        return undo_unswapped(t, step);
    }
    go_stuck(t, (rc == 0 && eq32(h, t->rec.new_sha)) ? TRIAL_STUCK_NO_GOOD_COPY : TRIAL_STUCK_FS_STEP);
    return apply_fail(t, step);
}

/* A3: delete .bak and .bad only if their sha differs from rosalina.cxi's. 0 ok, 1 duplicate, -1 failed */
static int a3_clear(const char *path, const uint8_t cxi[32])
{
    int rc = fs_is(path, cxi);
    if (rc < 0) {
        return -1;
    }
    if (rc == 1) {
        return 1;
    }
    return fs_del_ok(path) == 0 ? 0 : -1;
}

static TrialReply a3(Trial *t)
{
    int r1 = a3_clear(TRIAL_PATH_BAK, t->rec.bak_sha);
    int r2 = r1 == 0 ? a3_clear(TRIAL_PATH_BAD, t->rec.bak_sha) : r1;
    if (r2 == 1) {
        (void)rec_drop(t);
        t->state = TRIAL_STUCK;
        t->stuck = TRIAL_STUCK_DUPLICATE;
        return TRIAL_R_DUPLICATE;
    }
    return r2 == 0 ? TRIAL_R_OK : undo_unswapped(t, 3);
}

static TrialReply apply_swap(Trial *t)
{
    TrialRecord r;
    if (fs_ren(TRIAL_PATH_CXI, TRIAL_PATH_BAK) != 0) {
        return apply_undo(t, 4);
    }
    if (fs_ren(TRIAL_PATH_NEW, TRIAL_PATH_CXI) != 0) {
        return apply_undo(t, 5);
    }
    if (fs_is(TRIAL_PATH_CXI, t->rec.new_sha) != 1 || fs_is(TRIAL_PATH_BAK, t->rec.bak_sha) != 1) {
        return apply_undo(t, 6);
    }
    r = t->rec;
    r.state = TRIAL_APPLIED;
    if (rec_write(t, &r) != 0) {
        return apply_undo(t, 7);
    }
    return TRIAL_R_OK;
}

static TrialReply apply_locked(Trial *t, const uint8_t upd_sha[32], uint32_t new_build, uint32_t bak_build)
{
    TrialRecord r;
    uint8_t cur[32];
    uint8_t stg[32];
    TrialReply rep;
    if (fs_hash(TRIAL_PATH_CXI, cur) != 0 || !eq32(cur, t->self_sha) || fs_hash(TRIAL_PATH_NEW, stg) != 0 ||
        !eq32(stg, upd_sha) || eq32(stg, t->self_sha)) {
        return apply_fail(t, 1);
    }
    memset(&r, 0, sizeof r);
    r.state = TRIAL_APPLYING;
    memcpy(r.new_sha, stg, 32u);
    memcpy(r.bak_sha, cur, 32u);
    r.new_build = new_build;
    r.bak_build = bak_build;
    if (rec_write(t, &r) != 0) {
        t->rec = r;
        return undo_unswapped(t, 2);
    }
    rep = a3(t);
    if (rep != TRIAL_R_OK) {
        return rep;
    }
    rep = apply_swap(t);
    if (rep == TRIAL_R_OK) { /* a new trial: nothing of an earlier one in this boot (STATUS m6) */
        t->state = TRIAL_APPLIED;
        t->stuck = TRIAL_STUCK_NONE;
        t->result = TRIAL_RES_NONE;
        t->boots = 0;
    }
    return rep;
}

TrialReply trial_apply(Trial *t, const uint8_t upd_sha[32], uint32_t new_build, uint32_t bak_build)
{
    TrialReply rep;
    if (upd_sha == NULL) {
        return TRIAL_R_IO;
    }
    lock();
    t->fail_step = 0;
    if (!t->self_ok) {
        rep = TRIAL_R_KEY_MISMATCH;
    } else {
        rep = (t->have_rec || t->trial_open) ? apply_fail(t, 2) : apply_locked(t, upd_sha, new_build, bak_build);
    }
    unlock();
    return rep;
}

/* ---- commit, timer, page ---- */

TrialReply trial_commit(Trial *t, const uint8_t sha4[4])
{
    TrialReply rep = TRIAL_R_OK;
    if (sha4 == NULL) {
        return TRIAL_R_NO_TRIAL;
    }
    lock();
    if (t->state == TRIAL_ROLLBACK_OWED) {
        rep = TRIAL_R_TRIAL_ENDED;
    } else if (!t->have_rec || t->state != TRIAL_PENDING) {
        rep = TRIAL_R_NO_TRIAL;
    } else if (!t->self_ok || memcmp(sha4, t->self_sha, 4u) != 0 || memcmp(sha4, t->rec.new_sha, 4u) != 0) {
        rep = TRIAL_R_SHA_MISMATCH;
    } else if (rec_drop(t) != 0) {
        rep = TRIAL_R_IO; /* the trial stays PENDING */
    } else {
        t->state = TRIAL_NONE;
        t->armed = 0;
        t->result = TRIAL_RES_COMMITTED;
        result_file(t, TRIAL_RES_COMMITTED);
    }
    unlock();
    return rep;
}

void trial_set_ready(Trial *t, uint64_t now_ms)
{
    lock();
    if (t->state == TRIAL_PENDING && t->armed && !t->ready) {
        t->ready = 1;
        t->t_ready_ms = now_ms;
    }
    unlock();
}

static uint64_t deadline_inner(const Trial *t)
{
    if (!t->armed) {
        return 0;
    }
    return t->ready ? t->t_ready_ms + TRIAL_DEADLINE_READY_MS : t->t_check_ms + TRIAL_DEADLINE_NOREADY_MS;
}

uint64_t trial_deadline_ms(const Trial *t)
{
    uint64_t d;
    lock();
    d = deadline_inner(t);
    unlock();
    return d;
}

static TrialAction deadline_locked(Trial *t, uint64_t now_ms)
{
    TrialRecord r;
    if (t->state == TRIAL_PENDING && t->armed && now_ms >= deadline_inner(t)) {
        r = t->rec;
        r.state = TRIAL_ROLLBACK_OWED;
        r.verdict = TRIAL_VERDICT_TIMER;
        (void)rec_write(t, &r); /* a failure is ignored: the second boot rolls back anyway */
        t->rec.verdict = TRIAL_VERDICT_TIMER;
        t->state = TRIAL_ROLLBACK_OWED;
        t->armed = 0;
        t->next_ask_ms = now_ms + TRIAL_REBOOT_RETRY_MS;
        return TRIAL_ACT_REBOOT_ASK;
    }
    if (t->state == TRIAL_ROLLBACK_OWED && now_ms >= t->next_ask_ms) {
        t->next_ask_ms = now_ms + TRIAL_REBOOT_RETRY_MS;
        return TRIAL_ACT_REBOOT_ASK;
    }
    return TRIAL_ACT_NONE;
}

TrialAction trial_deadline_step(Trial *t, uint64_t now_ms)
{
    TrialAction a;
    lock();
    a = deadline_locked(t, now_ms);
    unlock();
    return a;
}

/* A keeps this module: refused in APPLIED (nothing ran yet) and unless rosalina.cxi on the card is the running module */
TrialReply trial_page_keep(Trial *t)
{
    TrialReply rep = TRIAL_R_OK;
    lock();
    if (!t->trial_open || t->state == TRIAL_APPLIED) {
        rep = TRIAL_R_NO_TRIAL;
    } else if (!t->self_ok || fs_is(TRIAL_PATH_CXI, t->self_sha) != 1) {
        rep = TRIAL_R_SHA_MISMATCH;
    } else if (rec_drop(t) != 0) {
        rep = TRIAL_R_IO;
    } else {
        t->state = TRIAL_NONE;
        t->stuck = TRIAL_STUCK_NONE;
        t->armed = 0;
        t->result = TRIAL_RES_KEPT_BY_PAGE;
        result_file(t, TRIAL_RES_KEPT_BY_PAGE);
    }
    unlock();
    return rep;
}

TrialAction trial_page_go_back(Trial *t, uint64_t now_ms)
{
    TrialRecord r;
    TrialAction a = TRIAL_ACT_NONE;
    lock();
    if (t->have_rec && (t->state == TRIAL_PENDING || t->state == TRIAL_STUCK || t->state == TRIAL_ROLLBACK_OWED || t->state == TRIAL_ESCAPED)) {
        uint8_t h[32];
        put_any_back(t);
        r = t->rec;
        r.state = TRIAL_ROLLBACK_OWED;
        r.verdict = TRIAL_VERDICT_PAGE;
        if (fs_hash(TRIAL_PATH_CXI, h) != 1) {
            if (rec_write(t, &r) == 0) {
                t->state = TRIAL_ROLLBACK_OWED;
                t->stuck = TRIAL_STUCK_NONE;
                t->armed = 0;
                t->next_ask_ms = now_ms + TRIAL_REBOOT_RETRY_MS;
                a = TRIAL_ACT_REBOOT_ASK;
            } else {
                /* the card refuses a new file: the renames need none; put the old build back, uncounted, no reset */
                uint8_t keep = t->boots;
                t->rec.verdict = TRIAL_VERDICT_PAGE;
                t->boots = TRIAL_CEILING;
                (void)rollback(t, 0);
                t->boots = keep;
                if (t->state == TRIAL_ROLLED_BACK) {
                    t->stuck = TRIAL_STUCK_NONE;
                }
            }
        }
    }
    unlock();
    return a;
}

/* ---- STATUS bytes 136-153 ---- */

void trial_status_fill(const Trial *t, uint64_t now_ms, int auto_update, int marker_present, int bad_present, uint8_t out[TRIAL_STATUS_LEN])
{
    uint32_t secs = TRIAL_SECS_NONE;
    uint64_t dl;
    if (out == NULL) {
        return;
    }
    lock();
    memset(out, 0, TRIAL_STATUS_LEN);
    dl = deadline_inner(t);
    if (t->state == TRIAL_PENDING && dl != 0u) {
        secs = now_ms >= dl ? 0u : (uint32_t)((dl - now_ms + 999u) / 1000u);
        if (secs > 0xFFFEu) {
            secs = 0xFFFEu;
        }
    }
    out[0] = t->state;
    out[1] = t->result;
    out[2] = t->boots;
    out[3] = t->stuck;
    out[4] = (uint8_t)(secs & 0xFFu);
    out[5] = (uint8_t)(secs >> 8);
    if (t->have_rec) {
        out[6] = (uint8_t)(t->rec.bak_build & 0xFFu);
        out[7] = (uint8_t)((t->rec.bak_build >> 8) & 0xFFu);
        memcpy(out + 8, t->rec.bak_sha, 4u);
    }
    if (t->self_ok) {
        memcpy(out + 12, t->self_sha, 4u);
    }
    out[16] = (uint8_t)((auto_update ? 1u : 0u) | (t->ly ? 2u : 0u) | (marker_present ? 4u : 0u) | (bad_present ? 8u : 0u) |
                        (t->reboot_owed ? 16u : 0u));
    out[17] = 0xFFu;
    unlock();
}

int trial_is_open(Trial *t)
{
    int o;
    lock();
    o = t->trial_open;
    unlock();
    return o;
}

#endif /* MCP_AUTO_UPDATE */
