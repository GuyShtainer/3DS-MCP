/* SPDX-License-Identifier: GPL-3.0-or-later
 * The trial pair. See trial.h. FROZEN CODE: no libc beyond <string.h>, no __FILE__, no assert, no recursion, no malloc. */
#include "trial.h"

#include <string.h>

#define HEX64 64u

/* ---- small helpers ---- */

static int eq32(const uint8_t *a, const uint8_t *b)
{
    return memcmp(a, b, 32u) == 0;
}

static size_t put_str(uint8_t *out, size_t cap, size_t at, const char *s)
{
    size_t n = strlen(s);
    if (at > cap || n > cap - at) {
        return (size_t)-1;
    }
    memcpy(out + at, s, n);
    return at + n;
}

static size_t put_u32(uint8_t *out, size_t cap, size_t at, uint32_t v)
{
    char d[11];
    unsigned n = 0;
    unsigned i;
    char tmp[11];
    if (v == 0u) {
        tmp[n++] = '0';
    }
    while (v != 0u && n < 10u) {
        tmp[n++] = (char)('0' + (v % 10u));
        v /= 10u;
    }
    for (i = 0; i < n; i++) {
        d[i] = tmp[n - 1u - i];
    }
    d[n] = '\0';
    return put_str(out, cap, at, d);
}

static size_t put_hex(uint8_t *out, size_t cap, size_t at, const uint8_t sha[32])
{
    static const char hx[] = "0123456789abcdef";
    unsigned i;
    if (at > cap || cap - at < HEX64) {
        return (size_t)-1;
    }
    for (i = 0; i < 32u; i++) {
        out[at + 2u * i] = (uint8_t)hx[sha[i] >> 4];
        out[at + 2u * i + 1u] = (uint8_t)hx[sha[i] & 15u];
    }
    return at + HEX64;
}

/* line "<key> = " at *pos; 0 and *pos moved past it, else -1 */
static int take_key(const uint8_t *d, size_t len, size_t *pos, const char *key)
{
    size_t n = strlen(key);
    if (*pos > len || len - *pos < n + 3u) {
        return -1;
    }
    if (memcmp(d + *pos, key, n) != 0 || memcmp(d + *pos + n, " = ", 3u) != 0) {
        return -1;
    }
    *pos += n + 3u;
    return 0;
}

static int take_eol(const uint8_t *d, size_t len, size_t *pos)
{
    if (*pos >= len || d[*pos] != (uint8_t)'\n') {
        return -1;
    }
    (*pos)++;
    return 0;
}

static int take_u32(const uint8_t *d, size_t len, size_t *pos, const char *key, uint32_t *out)
{
    uint64_t v = 0;
    unsigned n = 0;
    if (take_key(d, len, pos, key) != 0) {
        return -1;
    }
    while (*pos < len && d[*pos] >= (uint8_t)'0' && d[*pos] <= (uint8_t)'9' && n < 10u) {
        v = v * 10u + (uint64_t)(d[*pos] - (uint8_t)'0');
        (*pos)++;
        n++;
    }
    if (n == 0u || v > 0xFFFFFFFFu || (n > 1u && d[*pos - n] == (uint8_t)'0')) {
        return -1;
    }
    *out = (uint32_t)v;
    return take_eol(d, len, pos);
}

static int hexval(uint8_t c)
{
    if (c >= (uint8_t)'0' && c <= (uint8_t)'9') {
        return (int)(c - (uint8_t)'0');
    }
    if (c >= (uint8_t)'a' && c <= (uint8_t)'f') {
        return (int)(c - (uint8_t)'a') + 10;
    }
    return -1;
}

static int take_hex(const uint8_t *d, size_t len, size_t *pos, const char *key, uint8_t out[32])
{
    unsigned i;
    if (take_key(d, len, pos, key) != 0 || len - *pos < HEX64) {
        return -1;
    }
    for (i = 0; i < 32u; i++) {
        int hi = hexval(d[*pos + 2u * i]);
        int lo = hexval(d[*pos + 2u * i + 1u]);
        if (hi < 0 || lo < 0) {
            return -1;
        }
        out[i] = (uint8_t)((hi << 4) | lo);
    }
    *pos += HEX64;
    return take_eol(d, len, pos);
}

/* ---- the record ---- */

static int rec_state_ok(uint8_t s)
{
    return (s >= TRIAL_APPLIED && s <= TRIAL_STUCK) || s == TRIAL_APPLYING;
}

size_t trial_rec_format(const TrialRecord *r, uint8_t *out, size_t cap)
{
    size_t at = 0;
    if (r == NULL || out == NULL || !rec_state_ok(r->state) || r->verdict > TRIAL_VERDICT_PAGE) {
        return 0;
    }
    at = put_str(out, cap, at, "state = ");
    at = put_u32(out, cap, at, r->state);
    at = put_str(out, cap, at, "\nverdict = ");
    at = put_u32(out, cap, at, r->verdict);
    at = put_str(out, cap, at, "\nnew_sha = ");
    at = put_hex(out, cap, at, r->new_sha);
    at = put_str(out, cap, at, "\nnew_build = ");
    at = put_u32(out, cap, at, r->new_build);
    at = put_str(out, cap, at, "\nbak_sha = ");
    at = put_hex(out, cap, at, r->bak_sha);
    at = put_str(out, cap, at, "\nbak_build = ");
    at = put_u32(out, cap, at, r->bak_build);
    at = put_str(out, cap, at, "\nboots = ");
    at = put_u32(out, cap, at, r->boots);
    at = put_str(out, cap, at, "\nend = 1\n");
    return at == (size_t)-1 ? 0u : at;
}

int trial_rec_parse(const uint8_t *data, size_t len, TrialRecord *r)
{
    size_t pos = 0;
    uint32_t st = 0;
    uint32_t vd = 0;
    uint32_t bt = 0;
    uint32_t end = 0;
    TrialRecord x;
    if (data == NULL || r == NULL) {
        return -1;
    }
    memset(&x, 0, sizeof x);
    if (take_u32(data, len, &pos, "state", &st) != 0 || take_u32(data, len, &pos, "verdict", &vd) != 0 ||
        take_hex(data, len, &pos, "new_sha", x.new_sha) != 0 || take_u32(data, len, &pos, "new_build", &x.new_build) != 0 ||
        take_hex(data, len, &pos, "bak_sha", x.bak_sha) != 0 || take_u32(data, len, &pos, "bak_build", &x.bak_build) != 0 ||
        take_u32(data, len, &pos, "boots", &bt) != 0 || take_u32(data, len, &pos, "end", &end) != 0) {
        return -1;
    }
    if (pos != len || end != 1u || st > 255u || !rec_state_ok((uint8_t)st) || vd > TRIAL_VERDICT_PAGE || bt > TRIAL_BOOTS_MAX) {
        return -1;
    }
    x.state = (uint8_t)st;
    x.verdict = (uint8_t)vd;
    x.boots = (uint8_t)bt;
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
    if (f->rec_state == TRIAL_APPLYING) {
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
    if (f->ly) {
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

static void lock(Trial *t)
{
    t->ops->lock(t->ops->ctx);
}

static void unlock(Trial *t)
{
    t->ops->unlock(t->ops->ctx);
}

static int fs_del_ok(Trial *t, const char *path)
{
    int rc = t->ops->del(t->ops->ctx, path);
    return (rc == TRIAL_FS_OK || rc == TRIAL_FS_NOENT) ? 0 : -1;
}

static int fs_ren(Trial *t, const char *from, const char *to)
{
    return t->ops->rename(t->ops->ctx, from, to) == TRIAL_FS_OK ? 0 : -1;
}

/* 0 = hashed, 1 = not there, -1 = failed */
static int fs_hash(Trial *t, const char *path, uint8_t out[32])
{
    int rc = t->ops->hash(t->ops->ctx, path, out);
    if (rc == TRIAL_FS_OK) {
        return 0;
    }
    return rc == TRIAL_FS_NOENT ? 1 : -1;
}

/* 1 when path hashes to want, 0 when it does not (or is not there), -1 failed */
static int fs_is(Trial *t, const char *path, const uint8_t want[32])
{
    uint8_t h[32];
    int rc = fs_hash(t, path, h);
    if (rc != 0) {
        return rc < 0 ? -1 : 0;
    }
    return eq32(h, want) ? 1 : 0;
}

/* The record: temp file, then delete the old, then rename (a rename never replaces). */
static int rec_write(Trial *t, const TrialRecord *r)
{
    size_t n = trial_rec_format(r, t->buf, sizeof t->buf);
    if (n == 0u || fs_del_ok(t, TRIAL_PATH_REC_TMP) != 0) {
        return -1;
    }
    if (t->ops->write(t->ops->ctx, TRIAL_PATH_REC_TMP, t->buf, n) != TRIAL_FS_OK) {
        return -1;
    }
    if (fs_del_ok(t, TRIAL_PATH_REC) != 0 || fs_ren(t, TRIAL_PATH_REC_TMP, TRIAL_PATH_REC) != 0) {
        return -1;
    }
    t->rec = *r;
    t->have_rec = 1;
    t->trial_open = 1;
    return 0;
}

static int rec_drop(Trial *t)
{
    int a = fs_del_ok(t, TRIAL_PATH_REC);
    int b = fs_del_ok(t, TRIAL_PATH_REC_TMP);
    if (a == 0 && b == 0) {
        t->have_rec = 0;
        t->trial_open = 0;
        return 0;
    }
    return -1;
}

static void result_file(Trial *t, uint8_t result)
{
    static const char *const names[8] = {"none", "committed", "rolled back (timer)", "rolled back (boots)",
                                         "rolled back (page)", "apply not done", "stale record dropped", "kept by page"};
    size_t n;
    if (result > TRIAL_RES_KEPT_BY_PAGE) {
        return;
    }
    n = put_str(t->buf, sizeof t->buf, 0, "result = ");
    n = put_str(t->buf, sizeof t->buf, n, names[result]);
    n = put_str(t->buf, sizeof t->buf, n, "\n");
    if (n == (size_t)-1 || fs_del_ok(t, TRIAL_PATH_RESULT) != 0) {
        return;
    }
    (void)t->ops->write(t->ops->ctx, TRIAL_PATH_RESULT, t->buf, n); /* best effort: STATUS byte 137 holds it too */
}

typedef enum { REC_ABSENT, REC_OK, REC_DAMAGED } RecLoad;

static RecLoad rec_read(Trial *t, const char *path)
{
    size_t len = 0;
    if (t->ops->read(t->ops->ctx, path, t->buf, sizeof t->buf, &len) != TRIAL_FS_OK) {
        return REC_DAMAGED;
    }
    return trial_rec_parse(t->buf, len, &t->rec) == 0 ? REC_OK : REC_DAMAGED;
}

/* recover like fsseq_list_recover: a whole temp is adopted when the record is missing, else dropped */
static RecLoad rec_load(Trial *t)
{
    int have = t->ops->exists(t->ops->ctx, TRIAL_PATH_REC);
    int tmp = t->ops->exists(t->ops->ctx, TRIAL_PATH_REC_TMP);
    if (have) {
        if (tmp) {
            (void)fs_del_ok(t, TRIAL_PATH_REC_TMP); /* best effort: a left temp is dropped again next boot */
        }
        return rec_read(t, TRIAL_PATH_REC);
    }
    if (!tmp) {
        return REC_ABSENT;
    }
    if (rec_read(t, TRIAL_PATH_REC_TMP) == REC_OK && fs_ren(t, TRIAL_PATH_REC_TMP, TRIAL_PATH_REC) == 0) {
        return REC_OK;
    }
    (void)fs_del_ok(t, TRIAL_PATH_REC_TMP);
    return REC_ABSENT;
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
    int moved_cxi; /* R4 renamed rosalina.cxi to .bad */
} Rb;

static int rb_r2(Trial *t, Rb *rb, int *skip_r3)
{
    uint8_t h[32];
    int rc = fs_hash(t, TRIAL_PATH_NEW, h);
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
    return fs_del_ok(t, TRIAL_PATH_NEW) == 0 ? 0 : TRIAL_STUCK_FS_STEP;
}

static int rb_r3(Trial *t)
{
    int ok = fs_is(t, TRIAL_PATH_BAK, t->rec.bak_sha);
    if (ok < 0) {
        return TRIAL_STUCK_FS_STEP;
    }
    if (ok == 0) {
        return TRIAL_STUCK_NO_GOOD_COPY;
    }
    if (fs_ren(t, TRIAL_PATH_BAK, TRIAL_PATH_NEW) != 0) {
        return TRIAL_STUCK_FS_STEP;
    }
    return fs_is(t, TRIAL_PATH_NEW, t->rec.bak_sha) == 1 ? 0 : TRIAL_STUCK_READBACK;
}

static int rb_r4(Trial *t, Rb *rb)
{
    uint8_t h[32];
    int rc = fs_hash(t, TRIAL_PATH_BAD, h);
    if (rc < 0) {
        return TRIAL_STUCK_FS_STEP;
    }
    if (rc == 0) {
        if (eq32(h, t->rec.bak_sha) || (rb->cxi_there && eq32(h, rb->cxi))) {
            return TRIAL_STUCK_DUPLICATE;
        }
        if (fs_del_ok(t, TRIAL_PATH_BAD) != 0) {
            return TRIAL_STUCK_FS_STEP;
        }
    }
    if (!rb->cxi_there) {
        return 0;
    }
    if (fs_ren(t, TRIAL_PATH_CXI, TRIAL_PATH_BAD) != 0) {
        return TRIAL_STUCK_FS_STEP;
    }
    rb->moved_cxi = 1;
    return 0;
}

static int rb_r5(Trial *t, const Rb *rb)
{
    if (fs_ren(t, TRIAL_PATH_NEW, TRIAL_PATH_CXI) == 0) {
        return 0;
    }
    if (rb->moved_cxi) {
        (void)fs_ren(t, TRIAL_PATH_BAD, TRIAL_PATH_CXI); /* the card must never boot without MCP; STUCK follows either way */
    }
    return TRIAL_STUCK_FS_STEP;
}

static TrialAction rb_finish(Trial *t, int sys_ok)
{
    TrialRecord r;
    uint8_t res = result_of_verdict(t->rec.verdict);
    if (fs_is(t, TRIAL_PATH_CXI, t->rec.bak_sha) != 1) {
        go_stuck(t, TRIAL_STUCK_READBACK);
        return TRIAL_ACT_NONE;
    }
    t->ops->marker_drop(t->ops->ctx);
    r = t->rec;
    r.state = TRIAL_ROLLED_BACK;
    (void)rec_write(t, &r); /* the old module's next boot deletes the record from the shas alone */
    t->state = TRIAL_ROLLED_BACK;
    t->armed = 0;
    t->result = res;
    result_file(t, res);
    if (t->boots < TRIAL_CEILING && sys_ok && t->ops->reboot(t->ops->ctx)) {
        return TRIAL_ACT_REBOOTED;
    }
    t->reboot_owed = 1;
    return TRIAL_ACT_NONE;
}

static TrialAction rollback(Trial *t, int sys_ok)
{
    Rb rb;
    int skip_r3 = 0;
    int rc;
    int h;
    memset(&rb, 0, sizeof rb);
    h = fs_hash(t, TRIAL_PATH_CXI, rb.cxi);
    if (h < 0) {
        go_stuck(t, TRIAL_STUCK_FS_STEP);
        return TRIAL_ACT_NONE;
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
            rc = rb_r5(t, &rb);
        }
        if (rc != 0) {
            go_stuck(t, (uint8_t)rc);
            return TRIAL_ACT_NONE;
        }
    }
    return rb_finish(t, sys_ok);
}

/* ---- the early check ---- */

void trial_init(Trial *t, const TrialOps *ops)
{
    if (t == NULL) {
        return;
    }
    memset(t, 0, sizeof *t);
    t->ops = ops;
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
    if (rec_write(t, &r) != 0) {
        go_stuck(t, TRIAL_STUCK_COUNT_WRITE); /* this boot never reboots */
        return TRIAL_ACT_NONE;
    }
    t->boots = d->new_boots;
    if (d->kind == TRIAL_D_ROLLBACK) {
        return rollback(t, sys_ok);
    }
    t->ops->marker_drop(t->ops->ctx); /* the trial's own count now protects this boot */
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
    if (t == NULL || t->ops == NULL || self_sha == NULL) {
        return TRIAL_ACT_NONE;
    }
    lock(t);
    memcpy(t->self_sha, self_sha, 32u);
    t->self_ok = self_hash_ok != 0;
    t->ly = ly_seen != 0;
    memset(&f, 0, sizeof f);
    f.ly = t->ly;
    if (t->ly) { /* read only: nothing is recovered, written or deleted */
        rl = t->ops->exists(t->ops->ctx, TRIAL_PATH_REC) ? rec_read(t, TRIAL_PATH_REC) : REC_ABSENT;
        t->have_rec = (rl == REC_OK);
        t->trial_open = t->have_rec || rl == REC_DAMAGED || t->ops->exists(t->ops->ctx, TRIAL_PATH_REC_TMP);
        d = trial_decide(&f);
        a = act_on(t, &d, sys_ok, now_ms);
        unlock(t);
        return a;
    }
    rl = rec_load(t);
    f.record_present = (rl != REC_ABSENT);
    f.record_damaged = (rl == REC_DAMAGED);
    t->have_rec = (rl == REC_OK);
    t->trial_open = f.record_present;
    t->self_ok = self_hash_ok != 0 && !eq32(self_sha, (const uint8_t[32]){0});
    f.self_hash_ok = t->self_ok;
    if (rl == REC_OK && t->self_ok) {
        f.self_is_new = eq32(self_sha, t->rec.new_sha);
        f.self_is_bak = eq32(self_sha, t->rec.bak_sha);
        f.rec_state = t->rec.state;
        f.verdict = t->rec.verdict;
        f.boots = t->rec.boots;
        if (f.self_is_new && !f.self_is_bak) {
            f.bak_good = fs_is(t, TRIAL_PATH_BAK, t->rec.bak_sha) == 1 || fs_is(t, TRIAL_PATH_NEW, t->rec.bak_sha) == 1;
        }
    }
    d = trial_decide(&f);
    a = act_on(t, &d, sys_ok, now_ms);
    unlock(t);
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

/* the undo when rosalina.cxi holds the new build: put it back at the staged name, then .bak back to rosalina.cxi, read back */
static TrialReply undo_swapped(Trial *t, int step)
{
    if (fs_ren(t, TRIAL_PATH_CXI, TRIAL_PATH_NEW) != 0 || fs_ren(t, TRIAL_PATH_BAK, TRIAL_PATH_CXI) != 0 ||
        fs_is(t, TRIAL_PATH_CXI, t->rec.bak_sha) != 1) {
        go_stuck(t, TRIAL_STUCK_FS_STEP);
        return apply_fail(t, step);
    }
    return undo_unswapped(t, step);
}

/* A5 failed: rosalina.cxi is gone, .bak goes back to it, read back */
static TrialReply undo_a5(Trial *t)
{
    if (fs_ren(t, TRIAL_PATH_BAK, TRIAL_PATH_CXI) != 0 || fs_is(t, TRIAL_PATH_CXI, t->rec.bak_sha) != 1) {
        go_stuck(t, TRIAL_STUCK_FS_STEP);
        return apply_fail(t, 5);
    }
    return undo_unswapped(t, 5);
}

/* A3: delete .bak and .bad only if their sha differs from rosalina.cxi's. 0 ok, 1 duplicate, -1 failed */
static int a3_clear(Trial *t, const char *path, const uint8_t cxi[32])
{
    int rc = fs_is(t, path, cxi);
    if (rc < 0) {
        return -1;
    }
    if (rc == 1) {
        return 1;
    }
    return fs_del_ok(t, path) == 0 ? 0 : -1;
}

static TrialReply a3(Trial *t)
{
    int r1 = a3_clear(t, TRIAL_PATH_BAK, t->rec.bak_sha);
    int r2 = r1 == 0 ? a3_clear(t, TRIAL_PATH_BAD, t->rec.bak_sha) : r1;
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
    if (fs_ren(t, TRIAL_PATH_CXI, TRIAL_PATH_BAK) != 0) {
        return undo_unswapped(t, 4); /* A4: nothing to rename back */
    }
    if (fs_ren(t, TRIAL_PATH_NEW, TRIAL_PATH_CXI) != 0) {
        return undo_a5(t);
    }
    if (fs_is(t, TRIAL_PATH_CXI, t->rec.new_sha) != 1 || fs_is(t, TRIAL_PATH_BAK, t->rec.bak_sha) != 1) {
        return undo_swapped(t, 6);
    }
    r = t->rec;
    r.state = TRIAL_APPLIED;
    if (rec_write(t, &r) != 0) {
        return undo_swapped(t, 7);
    }
    return TRIAL_R_OK;
}

static TrialReply apply_locked(Trial *t, const uint8_t upd_sha[32], uint32_t new_build, uint32_t bak_build)
{
    TrialRecord r;
    uint8_t cur[32];
    uint8_t stg[32];
    TrialReply rep;
    if (fs_hash(t, TRIAL_PATH_CXI, cur) != 0 || !eq32(cur, t->self_sha) || fs_hash(t, TRIAL_PATH_NEW, stg) != 0 ||
        !eq32(stg, upd_sha)) {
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
    if (rep == TRIAL_R_OK) {
        t->state = TRIAL_APPLIED;
    }
    return rep;
}

TrialReply trial_apply(Trial *t, const uint8_t upd_sha[32], uint32_t new_build, uint32_t bak_build)
{
    TrialReply rep;
    if (t == NULL || t->ops == NULL || upd_sha == NULL) {
        return TRIAL_R_IO;
    }
    if (!t->self_ok) {
        return TRIAL_R_KEY_MISMATCH;
    }
    lock(t);
    t->fail_step = 0;
    rep = (t->have_rec || t->trial_open) ? apply_fail(t, 2) : apply_locked(t, upd_sha, new_build, bak_build);
    unlock(t);
    return rep;
}

/* ---- commit, timer, page ---- */

TrialReply trial_commit(Trial *t, const uint8_t sha4[4])
{
    TrialReply rep = TRIAL_R_OK;
    if (t == NULL || t->ops == NULL || sha4 == NULL) {
        return TRIAL_R_NO_TRIAL;
    }
    lock(t);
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
    unlock(t);
    return rep;
}

void trial_set_ready(Trial *t, uint64_t now_ms)
{
    if (t == NULL || t->ops == NULL) {
        return;
    }
    lock(t);
    if (t->state == TRIAL_PENDING && t->armed && !t->ready) {
        t->ready = 1;
        t->t_ready_ms = now_ms;
    }
    unlock(t);
}

uint64_t trial_deadline_ms(const Trial *t)
{
    if (t == NULL || !t->armed) {
        return 0;
    }
    return t->ready ? t->t_ready_ms + TRIAL_DEADLINE_READY_MS : t->t_check_ms + TRIAL_DEADLINE_NOREADY_MS;
}

static TrialAction deadline_locked(Trial *t, uint64_t now_ms)
{
    TrialRecord r;
    if (t->state == TRIAL_PENDING && t->armed && now_ms >= trial_deadline_ms(t)) {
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
    if (t == NULL || t->ops == NULL) {
        return TRIAL_ACT_NONE;
    }
    lock(t);
    a = deadline_locked(t, now_ms);
    unlock(t);
    return a;
}

TrialReply trial_page_keep(Trial *t)
{
    TrialReply rep = TRIAL_R_OK;
    if (t == NULL || t->ops == NULL) {
        return TRIAL_R_NO_TRIAL;
    }
    lock(t);
    if (!t->trial_open) {
        rep = TRIAL_R_NO_TRIAL;
    } else if (rec_drop(t) != 0) {
        rep = TRIAL_R_IO;
    } else {
        t->state = TRIAL_NONE;
        t->stuck = TRIAL_STUCK_NONE;
        t->armed = 0;
        t->result = TRIAL_RES_KEPT_BY_PAGE;
        result_file(t, TRIAL_RES_KEPT_BY_PAGE);
    }
    unlock(t);
    return rep;
}

TrialAction trial_page_go_back(Trial *t)
{
    TrialRecord r;
    TrialAction a = TRIAL_ACT_NONE;
    if (t == NULL || t->ops == NULL) {
        return TRIAL_ACT_NONE;
    }
    lock(t);
    if (t->have_rec && (t->state == TRIAL_PENDING || t->state == TRIAL_STUCK || t->state == TRIAL_ROLLBACK_OWED)) {
        r = t->rec;
        r.state = TRIAL_ROLLBACK_OWED;
        r.verdict = TRIAL_VERDICT_PAGE;
        if (rec_write(t, &r) == 0) {
            t->state = TRIAL_ROLLBACK_OWED;
            t->armed = 0;
            a = TRIAL_ACT_REBOOT_ASK;
        }
    }
    unlock(t);
    return a;
}

/* ---- STATUS bytes 136-153 ---- */

void trial_status_fill(const Trial *t, uint64_t now_ms, int auto_update, int marker_present, int bad_present, uint8_t out[TRIAL_STATUS_LEN])
{
    uint32_t secs = TRIAL_SECS_NONE;
    uint64_t dl;
    if (t == NULL || out == NULL) {
        return;
    }
    memset(out, 0, TRIAL_STATUS_LEN);
    dl = trial_deadline_ms(t);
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
}
