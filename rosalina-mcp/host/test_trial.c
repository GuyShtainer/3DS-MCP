/* SPDX-License-Identifier: GPL-3.0-or-later
 * Host test of the trial pair (src/core/trial.c): AUTO-UPDATE-PLAN 10.1 rows C1-C8, C12-C14, C16, C18, C20, C21, C23-C25.
 * The card is plat_mem behind a TrialOps adapter that counts every changing call, so a power cut can fall after call n
 * and one named call can fail once (not a cut). The clock is a plain number.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/journal.h"
#include "../src/core/plat.h"
#include "../src/core/sha256.h"
#include "../src/core/trial.h"
#include "plat_mem.h"

#define MODDIR "/luma/sysmodules"
#define LINKDIR "/3ds-mcp/link"
#define T0 1000000u

static int g_failed;

static void expect(const char *name, int cond)
{
    if (!cond) {
        printf("FAIL %s\n", name);
        g_failed++;
    } else {
        printf("ok   %s\n", name);
    }
}

/* ---- the adapter ---- */
typedef struct {
    const char *from; /* rename: from and to; hash: from is the path; del: from is the path */
    const char *to;
    int skip;         /* matching calls to let through first */
    int armed;
    char kind;        /* 'r' rename fails, 'd' delete or write fails, 'h' hash fails, 'l' hash lies, 'q' read fails */
} Fault;

#define NFAULT 2
static Fault g_fault[NFAULT];
static long g_mut;          /* changing calls so far (write, rename, delete, marker drop) */
static long g_cut;          /* power cut after this many changing calls; < 0 none */
static int g_dead;
static int g_mod_renames;   /* renames whose source or target is under MODDIR */
static int g_mod_deletes;
static int g_reboots;
static int g_reboot_ret;
static int g_marker_drops;
static int g_lock_depth;
static int g_lock_takes;
static int g_unlocked_fs;   /* card calls made with the trial lock not held */
static int g_require_lock;

static void faults_clear(void)
{
    memset(g_fault, 0, sizeof g_fault);
}

static void fault_set(int i, char kind, const char *from, const char *to, int skip)
{
    g_fault[i].kind = kind;
    g_fault[i].from = from;
    g_fault[i].to = to;
    g_fault[i].skip = skip;
    g_fault[i].armed = 1;
}

/* 1 when the call is to fail (or lie) now */
static int fault_hit(char kind, const char *from, const char *to)
{
    int i;
    for (i = 0; i < NFAULT; i++) {
        Fault *f = &g_fault[i];
        if (!f->armed || f->kind != kind || strcmp(f->from, from) != 0 || (to != NULL && strcmp(f->to, to) != 0)) {
            continue;
        }
        if (f->skip > 0) {
            f->skip--;
            continue;
        }
        f->armed = 0;
        return 1;
    }
    return 0;
}

static void check_lock(void)
{
    if (g_require_lock && g_lock_depth == 0) {
        g_unlocked_fs++;
    }
}

static int is_mod(const char *p)
{
    return strncmp(p, MODDIR, strlen(MODDIR)) == 0;
}

/* a changing call: returns 1 when it must not run (the card is dead or the cut falls here) */
static int mut_begin(void)
{
    check_lock();
    if (g_dead) {
        return 1;
    }
    if (g_cut >= 0 && g_mut >= g_cut) {
        g_dead = 1;
        return 1;
    }
    g_mut++;
    return 0;
}

static int a_hash(void *c, const char *path, uint8_t out[32])
{
    PlatFile f;
    Sha256Ctx s;
    uint8_t buf[256];
    uint64_t off = 0;
    size_t got = 0;
    int rc;
    (void)c;
    check_lock();
    if (g_dead || fault_hit('h', path, NULL)) {
        return TRIAL_FS_ERR;
    }
    rc = plat_fs_open(path, PLAT_O_READ, &f);
    if (rc != PLAT_OK) {
        return rc == PLAT_E_NOENT ? TRIAL_FS_NOENT : TRIAL_FS_ERR;
    }
    sha256_init(&s);
    do {
        rc = plat_fs_read(f, off, buf, sizeof buf, &got);
        if (rc != PLAT_OK) {
            (void)plat_fs_close(f);
            return TRIAL_FS_ERR;
        }
        (void)sha256_update(&s, buf, got);
        off += got;
    } while (got != 0);
    (void)plat_fs_close(f);
    (void)sha256_final(&s, out);
    if (fault_hit('l', path, NULL)) {
        memset(out, 0xEE, 32u);
    }
    return TRIAL_FS_OK;
}

static int a_read(void *c, const char *path, uint8_t *buf, size_t cap, size_t *len)
{
    uint8_t tmp[1024];
    size_t n = 0;
    (void)c;
    check_lock();
    if (g_dead || fault_hit('q', path, NULL)) {
        return TRIAL_FS_ERR;
    }
    if (!plat_mem_exists(path)) {
        return TRIAL_FS_NOENT;
    }
    if (!plat_mem_get(path, tmp, sizeof tmp, &n) || n > cap) {
        return TRIAL_FS_ERR;
    }
    memcpy(buf, tmp, n);
    *len = n;
    return TRIAL_FS_OK;
}

static int a_write(void *c, const char *path, const uint8_t *data, size_t len)
{
    PlatFile f;
    (void)c;
    if (mut_begin() || fault_hit('d', path, NULL)) {
        return TRIAL_FS_ERR;
    }
    if (plat_fs_open(path, PLAT_O_RDWR | PLAT_O_CREATE, &f) != PLAT_OK) {
        return TRIAL_FS_ERR;
    }
    if (plat_fs_write(f, 0, data, len) != PLAT_OK) {
        (void)plat_fs_close(f);
        return TRIAL_FS_ERR;
    }
    return plat_fs_close(f) == PLAT_OK ? TRIAL_FS_OK : TRIAL_FS_ERR;
}

static int a_rename(void *c, const char *from, const char *to)
{
    int rc;
    (void)c;
    if (mut_begin() || fault_hit('r', from, to)) {
        return TRIAL_FS_ERR;
    }
    rc = plat_fs_rename(from, to);
    if (rc == PLAT_OK && (is_mod(from) || is_mod(to))) {
        g_mod_renames++;
    }
    return rc == PLAT_OK ? TRIAL_FS_OK : TRIAL_FS_ERR;
}

static int a_del(void *c, const char *path)
{
    int rc;
    (void)c;
    if (mut_begin() || fault_hit('d', path, NULL)) {
        return TRIAL_FS_ERR;
    }
    rc = plat_fs_delete(path);
    if (rc == PLAT_OK && is_mod(path)) {
        g_mod_deletes++;
    }
    return rc == PLAT_OK ? TRIAL_FS_OK : (rc == PLAT_E_NOENT ? TRIAL_FS_NOENT : TRIAL_FS_ERR);
}

static int a_reboot(void *c)
{
    (void)c;
    g_reboots++;
    return g_reboot_ret;
}

static void a_marker(void *c)
{
    (void)c;
    if (!mut_begin()) {
        g_marker_drops++;
    }
}

static void a_lock(void *c)
{
    (void)c;
    g_lock_depth++;
    g_lock_takes++;
}

static void a_unlock(void *c)
{
    (void)c;
    g_lock_depth--;
}

/* the link-time functions of trial.h, defined here over the counting adapter */
int TrialFs_Hash(const char *path, uint8_t out[32]) { return a_hash(NULL, path, out); }
int TrialFs_Read(const char *path, uint8_t *buf, size_t cap, size_t *len) { return a_read(NULL, path, buf, cap, len); }
int TrialFs_Write(const char *path, const uint8_t *data, size_t len) { return a_write(NULL, path, data, len); }
int TrialFs_Rename(const char *from, const char *to) { return a_rename(NULL, from, to); }
int TrialFs_Del(const char *path) { return a_del(NULL, path); }
int TrialFs_Reboot(void) { return a_reboot(NULL); }
void TrialFs_MarkerDrop(void) { a_marker(NULL); }
void TrialFs_Lock(void) { a_lock(NULL); }
void TrialFs_Unlock(void) { a_unlock(NULL); }

/* ---- fixtures ---- */
static const char k_old[] = "MODULE OLD build 10";
static const char k_new[] = "MODULE NEW build 11";
static const char k_oth[] = "MODULE OTHER build 99";
static uint8_t g_sha_old[32], g_sha_new[32], g_sha_oth[32];
static Trial g_t;

static void sha_of(const char *s, uint8_t out[32])
{
    Sha256Ctx c;
    sha256_init(&c);
    (void)sha256_update(&c, (const uint8_t *)s, strlen(s));
    (void)sha256_final(&c, out);
}

static void world_reset(void)
{
    plat_mem_reset();
    plat_mem_mkdirs(MODDIR);
    plat_mem_mkdirs(LINKDIR);
    faults_clear();
    g_mut = 0;
    g_cut = -1;
    g_dead = 0;
    g_mod_renames = 0;
    g_mod_deletes = 0;
    g_reboots = 0;
    g_reboot_ret = 1;
    g_marker_drops = 0;
    g_lock_depth = 0;
    g_lock_takes = 0;
    g_unlocked_fs = 0;
    g_require_lock = 1;
}

static void put(const char *path, const char *content)
{
    plat_mem_put(path, content, strlen(content));
}

static void put_rec(uint8_t state, uint8_t verdict, uint8_t boots)
{
    TrialRecord r;
    uint8_t buf[TRIAL_REC_MAX];
    size_t n;
    memset(&r, 0, sizeof r);
    r.state = state;
    r.verdict = verdict;
    memcpy(r.new_sha, g_sha_new, 32u);
    memcpy(r.bak_sha, g_sha_old, 32u);
    r.new_build = 11;
    r.bak_build = 10;
    r.boots = boots;
    n = trial_rec_format(&r, buf, sizeof buf);
    plat_mem_put(TRIAL_PATH_REC, buf, n);
}

/* The card after an apply: rosalina.cxi = new (running), .bak = old, a record. */
static void card_trial(uint8_t state, uint8_t verdict, uint8_t boots)
{
    world_reset();
    put(TRIAL_PATH_CXI, k_new);
    put(TRIAL_PATH_BAK, k_old);
    put_rec(state, verdict, boots);
}

static int content_is(const char *path, const char *want)
{
    uint8_t buf[512];
    size_t n = 0;
    return plat_mem_get(path, buf, sizeof buf, &n) && n == strlen(want) && memcmp(buf, want, n) == 0;
}

static int has(const char *path)
{
    return plat_mem_exists(path);
}

static int rec_read_back(TrialRecord *r)
{
    uint8_t buf[512];
    size_t n = 0;
    return plat_mem_get(TRIAL_PATH_REC, buf, sizeof buf, &n) && trial_rec_parse(buf, n, r) == 0;
}

static void power_back(void)
{
    plat_mem_power_back();
    g_dead = 0;
    g_cut = -1;
    g_mut = 0;
    g_lock_depth = 0;
    faults_clear();
}

/* One boot: self = the hash of rosalina.cxi on the card (as the glue does). */
static TrialAction boot_ex(int ly, int sys_ok)
{
    uint8_t self[32];
    int ok;
    g_require_lock = 0;
    ok = a_hash(NULL, TRIAL_PATH_CXI, self) == TRIAL_FS_OK;
    g_require_lock = 1;
    if (!ok) {
        memset(self, 0, sizeof self);
    }
    trial_init(&g_t);
    return trial_early_check(&g_t, self, ok, ly, sys_ok, T0);
}

static TrialAction boot(void)
{
    return boot_ex(0, 1);
}

/* the card holds the good module and nothing is lost */
static int rolled_back_card(void)
{
    return content_is(TRIAL_PATH_CXI, k_old) && content_is(TRIAL_PATH_BAD, k_new) && !has(TRIAL_PATH_BAK) && !has(TRIAL_PATH_NEW);
}

/* ---- C1 ---- */
static void test_c1_record(void)
{
    TrialRecord a, b;
    uint8_t buf[TRIAL_REC_MAX];
    uint8_t tmp[TRIAL_REC_MAX];
    size_t n, k;
    int cuts_ok = 1;
    int bad_ok = 1;
    memset(&a, 0, sizeof a);
    a.state = TRIAL_APPLYING;
    a.verdict = TRIAL_VERDICT_PAGE;
    memset(a.new_sha, 0xAB, 32u);
    memset(a.bak_sha, 0x07, 32u);
    a.new_build = 4000000000u;
    a.bak_build = 12;
    a.boots = 255;
    n = trial_rec_format(&a, buf, sizeof buf);
    expect("C1 format fits", n > 0 && n < TRIAL_REC_MAX);
    expect("C1 parse(format(r)) == r", trial_rec_parse(buf, n, &b) == 0 && memcmp(&a, &b, sizeof a) == 0);
    expect("C1 a small cap gives 0", trial_rec_format(&a, tmp, 40u) == 0);

    for (k = 0; k < n; k++) { /* every cut of the record's text is refused */
        if (trial_rec_parse(buf, k, &b) == 0) {
            cuts_ok = 0;
        }
    }
    expect("C1 every cut of the text is damaged", cuts_ok);
    for (k = 0; k < n; k++) { /* one flipped byte never gives a record that differs silently */
        memcpy(tmp, buf, n);
        tmp[k] ^= 0x20;
        if (trial_rec_parse(tmp, n, &b) == 0 && memcmp(&a, &b, sizeof a) != 0 && k >= n - 9u) {
            bad_ok = 0; /* only the digits and hex may change a field, never the trailer */
        }
    }
    expect("C1 trailer flips are refused", bad_ok);
    a.state = TRIAL_ESCAPED;
    expect("C1 a state that is never stored does not format", trial_rec_format(&a, buf, sizeof buf) == 0);

    /* a cut temp: the old record is kept, the temp dropped (a whole one with the record missing is adopted) */
    {
        size_t cut_ok = 0, tried = 0;
        TrialRecord r;
        memset(&r, 0, sizeof r);
        r.state = TRIAL_APPLIED;
        memcpy(r.new_sha, g_sha_new, 32u);
        memcpy(r.bak_sha, g_sha_old, 32u);
        r.boots = 1;
        n = trial_rec_format(&r, buf, sizeof buf);
        for (k = 0; k <= n; k += 7u) {
            card_trial(TRIAL_APPLIED, 0, 0);
            plat_mem_put(TRIAL_PATH_REC_TMP, buf, k);
            (void)boot();
            tried++;
            if (!has(TRIAL_PATH_REC_TMP) && g_t.state == TRIAL_PENDING && g_t.boots == 1) {
                cut_ok++;
            }
        }
        expect("C1 a cut or whole temp beside the record is dropped, the old record kept", tried == cut_ok);
        card_trial(TRIAL_APPLIED, 0, 0);
        (void)plat_fs_delete(TRIAL_PATH_REC);
        plat_mem_put(TRIAL_PATH_REC_TMP, buf, n);
        (void)boot();
        expect("C1 a whole temp with the record missing is adopted", g_t.state == TRIAL_ROLLED_BACK && g_t.boots == 2 && !has(TRIAL_PATH_REC_TMP));
        card_trial(TRIAL_APPLIED, 0, 0);
        (void)plat_fs_delete(TRIAL_PATH_REC);
        plat_mem_put(TRIAL_PATH_REC_TMP, buf, n - 3u);
        (void)boot();
        expect("C1 a cut temp with the record missing is dropped: NONE", g_t.state == TRIAL_NONE && !has(TRIAL_PATH_REC_TMP));
    }
    /* damaged: STUCK "record damaged", never stale, nothing renamed or deleted */
    card_trial(TRIAL_APPLIED, 0, 0);
    plat_mem_put(TRIAL_PATH_REC, "state = 1\nverdict = 0\nnew_sha = zz", 33u);
    (void)boot();
    expect("C1 a damaged record is STUCK reason 7", g_t.state == TRIAL_STUCK && g_t.stuck == TRIAL_STUCK_RECORD_DAMAGED);
    expect("C1 a damaged record is kept and nothing is touched", has(TRIAL_PATH_REC) && g_mod_renames == 0 && g_mod_deletes == 0 &&
                                                               content_is(TRIAL_PATH_CXI, k_new) && content_is(TRIAL_PATH_BAK, k_old) && g_reboots == 0);
}

/* ---- C2 ---- */
static void test_c2_decide(void)
{
    TrialFacts f;
    TrialDecision d;
    memset(&f, 0, sizeof f);
    f.record_present = 1;
    f.self_hash_ok = 1;
    f.self_is_new = 1;
    f.bak_good = 1;
    f.rec_state = TRIAL_APPLIED;
    f.boots = 0;
    d = trial_decide(&f);
    expect("C2 decide: boots 0 -> PENDING, count 1", d.kind == TRIAL_D_PENDING && d.new_boots == 1);
    f.boots = 1;
    d = trial_decide(&f);
    expect("C2 decide: boots 1 -> ROLLBACK, count 2 (the >= 2 line)", d.kind == TRIAL_D_ROLLBACK && d.new_boots == 2);
    f.boots = 255;
    d = trial_decide(&f);
    expect("C2 decide: boots saturate at 255", d.kind == TRIAL_D_ROLLBACK && d.new_boots == 255);
    f.boots = 0;
    f.verdict = TRIAL_VERDICT_TIMER;
    expect("C2 decide: verdict timer -> ROLLBACK", trial_decide(&f).kind == TRIAL_D_ROLLBACK);
    f.verdict = TRIAL_VERDICT_PAGE;
    expect("C2 decide: verdict page -> ROLLBACK", trial_decide(&f).kind == TRIAL_D_ROLLBACK);
    f.verdict = 0;
    f.bak_good = 0;
    d = trial_decide(&f);
    expect("C2 decide: no good .bak -> STUCK 4", d.kind == TRIAL_D_STUCK && d.stuck == TRIAL_STUCK_NO_GOOD_COPY);
    f.rec_state = TRIAL_ROLLED_BACK;
    expect("C2 decide: no .bak but ROLLED_BACK goes on", trial_decide(&f).kind != TRIAL_D_STUCK);
    f.ly = 1;
    expect("C2 decide: L+Y wins over everything", trial_decide(&f).kind == TRIAL_D_ESCAPED);
}

typedef struct {
    const char *name;
    const char *cxi;      /* content of rosalina.cxi, NULL none */
    uint8_t state, verdict, boots;
    int bak, bad_new;
    TrialState want_state;
    uint8_t want_result;
    int want_reboots;
} C2Case;

static void test_c2_branches(void)
{
    static const C2Case cases[] = {
        {"self=bak APPLYING", k_old, TRIAL_APPLYING, 0, 0, 0, 0, TRIAL_NONE, TRIAL_RES_APPLY_NOT_DONE, 0},
        {"self=bak PENDING verdict timer", k_old, TRIAL_PENDING, TRIAL_VERDICT_TIMER, 1, 0, 0, TRIAL_NONE, TRIAL_RES_RB_TIMER, 0},
        {"self=bak PENDING no verdict", k_old, TRIAL_PENDING, 0, 1, 0, 0, TRIAL_NONE, TRIAL_RES_RB_BOOTS, 0},
        {"self=bak ROLLBACK_OWED verdict page", k_old, TRIAL_ROLLBACK_OWED, TRIAL_VERDICT_PAGE, 1, 0, 0, TRIAL_NONE, TRIAL_RES_RB_PAGE, 0},
        {"self=bak ROLLED_BACK", k_old, TRIAL_ROLLED_BACK, 0, 2, 0, 0, TRIAL_NONE, TRIAL_RES_RB_BOOTS, 0},
        {"self=bak STUCK verdict timer", k_old, TRIAL_STUCK, TRIAL_VERDICT_TIMER, 1, 0, 0, TRIAL_NONE, TRIAL_RES_RB_TIMER, 0},
        {"self names neither build", k_oth, TRIAL_PENDING, 0, 1, 1, 0, TRIAL_NONE, TRIAL_RES_STALE, 0},
        {"self=new boots 0", k_new, TRIAL_APPLIED, 0, 0, 1, 0, TRIAL_PENDING, TRIAL_RES_NONE, 0},
        {"self=new APPLYING boots 0 (cut after A5)", k_new, TRIAL_APPLYING, 0, 0, 1, 0, TRIAL_PENDING, TRIAL_RES_NONE, 0},
        {"self=new boots 1", k_new, TRIAL_PENDING, 0, 1, 1, 0, TRIAL_ROLLED_BACK, TRIAL_RES_RB_BOOTS, 1},
        {"self=new verdict timer", k_new, TRIAL_ROLLBACK_OWED, TRIAL_VERDICT_TIMER, 1, 1, 0, TRIAL_ROLLED_BACK, TRIAL_RES_RB_TIMER, 1},
        {"self=new verdict page", k_new, TRIAL_ROLLBACK_OWED, TRIAL_VERDICT_PAGE, 0, 1, 0, TRIAL_ROLLED_BACK, TRIAL_RES_RB_PAGE, 1},
        {"record STUCK on a later boot retries", k_new, TRIAL_STUCK, 0, 1, 1, 0, TRIAL_ROLLED_BACK, TRIAL_RES_RB_BOOTS, 1},
        {".bak missing before the count", k_new, TRIAL_APPLIED, 0, 0, 0, 0, TRIAL_STUCK, TRIAL_RES_NONE, 0},
    };
    unsigned i;
    for (i = 0; i < sizeof cases / sizeof cases[0]; i++) {
        const C2Case *c = &cases[i];
        char nm[96];
        TrialRecord r;
        int ok;
        card_trial(c->state, c->verdict, c->boots);
        if (!c->bak) {
            (void)plat_fs_delete(TRIAL_PATH_BAK);
        }
        if (c->cxi != k_new) {
            put(TRIAL_PATH_CXI, c->cxi);
        }
        (void)boot();
        ok = g_t.state == c->want_state && g_t.result == c->want_result && g_reboots == c->want_reboots;
        if (c->want_state == TRIAL_NONE) {
            ok = ok && !has(TRIAL_PATH_REC) && g_marker_drops == 0 && g_mod_renames == 0;
        }
        if (c->want_state == TRIAL_PENDING) {
            ok = ok && rec_read_back(&r) && r.boots == 1 && g_marker_drops == 1 && trial_deadline_ms(&g_t) == T0 + 300000u &&
                 g_mod_renames == 0 && content_is(TRIAL_PATH_CXI, k_new);
        }
        if (c->want_state == TRIAL_ROLLED_BACK) {
            ok = ok && rolled_back_card() && g_marker_drops == 1;
        }
        if (c->want_state == TRIAL_STUCK) {
            ok = ok && g_t.stuck == TRIAL_STUCK_NO_GOOD_COPY && rec_read_back(&r) && r.boots == c->boots && g_marker_drops == 0 && g_mod_renames == 0 &&
                 !g_t.armed;
        }
        snprintf(nm, sizeof nm, "C2 %s", c->name);
        expect(nm, ok);
    }
    /* no record */
    world_reset();
    put(TRIAL_PATH_CXI, k_new);
    (void)boot();
    expect("C2 no record: NONE, nothing written", g_t.state == TRIAL_NONE && g_mut == 0);
    /* hash failure with a record: STUCK reason 2, no count, no rename */
    card_trial(TRIAL_APPLIED, 0, 0);
    trial_init(&g_t);
    (void)trial_early_check(&g_t, g_sha_new, 0, 0, 1, T0);
    {
        TrialRecord r;
        expect("C2 hash failure with a record: STUCK 2, no count, no timer, no rename",
               g_t.state == TRIAL_STUCK && g_t.stuck == TRIAL_STUCK_FS_STEP && rec_read_back(&r) && r.boots == 0 && !g_t.armed &&
                   g_mod_renames == 0 && g_reboots == 0);
    }
    /* L+Y */
    card_trial(TRIAL_PENDING, 0, 1);
    (void)boot_ex(1, 1);
    expect("C2 L+Y: ESCAPED, no write, no count, no rollback, no reboot", g_t.state == TRIAL_ESCAPED && g_mut == 0 && g_reboots == 0 && !g_t.armed &&
                                                                         content_is(TRIAL_PATH_CXI, k_new) && g_t.trial_open);
}

/* ---- C3 ---- */
static void test_c3_count_first(void)
{
    TrialRecord r;
    card_trial(TRIAL_APPLIED, 0, 0);
    g_cut = 4; /* old tmp absent, tmp written, old record deleted, tmp renamed: the whole count write */
    (void)boot();
    power_back();
    expect("C3 cut after the count write: boots 1, nothing else changed",
           rec_read_back(&r) && r.boots == 1 && r.state == TRIAL_APPLIED && content_is(TRIAL_PATH_CXI, k_new) && content_is(TRIAL_PATH_BAK, k_old) &&
               g_marker_drops == 0 && g_mod_renames == 0);
    card_trial(TRIAL_APPLIED, 0, 0);
    g_cut = 3; /* inside the count write: the old record or its adoption survives, boots is 0 or 1 and the module files are untouched */
    (void)boot();
    power_back();
    expect("C3 cut inside the count write loses no module file", content_is(TRIAL_PATH_CXI, k_new) && content_is(TRIAL_PATH_BAK, k_old) && g_marker_drops == 0);
}

/* ---- C4, C5, C23 ---- */
static void trial_boot_pending(void)
{
    card_trial(TRIAL_APPLIED, 0, 0);
    (void)boot();
}

static void test_c4_timer(void)
{
    TrialRecord r;
    trial_boot_pending();
    trial_set_ready(&g_t, T0 + 5000u);
    g_mod_renames = 0;
    expect("C4 READY t, t+119 s: no verdict", trial_deadline_step(&g_t, T0 + 5000u + 119000u) == TRIAL_ACT_NONE && g_t.state == TRIAL_PENDING);
    expect("C4 deadline is READY + 180 s", trial_deadline_ms(&g_t) == T0 + 5000u + 180000u);
    expect("C4 t+180 s: reboot asked, verdict timer", trial_deadline_step(&g_t, T0 + 5000u + 180000u) == TRIAL_ACT_REBOOT_ASK &&
                                                         g_t.state == TRIAL_ROLLBACK_OWED && rec_read_back(&r) && r.verdict == TRIAL_VERDICT_TIMER &&
                                                         r.state == TRIAL_ROLLBACK_OWED);
    expect("C4 the timer renames no module file and reboots nothing itself", g_mod_renames == 0 && g_mod_deletes == 0 && g_reboots == 0 &&
                                                                              content_is(TRIAL_PATH_CXI, k_new) && content_is(TRIAL_PATH_BAK, k_old));
    expect("C4 refused reboot is asked again after 30 s only", trial_deadline_step(&g_t, T0 + 5000u + 180000u + 29999u) == TRIAL_ACT_NONE &&
                                                                 trial_deadline_step(&g_t, T0 + 5000u + 180000u + 30000u) == TRIAL_ACT_REBOOT_ASK);
    trial_boot_pending();
    expect("C4 no READY: nothing at t0+299.999 s", trial_deadline_step(&g_t, T0 + 299999u) == TRIAL_ACT_NONE);
    expect("C4 no READY: asked at t0+300 s", trial_deadline_step(&g_t, T0 + 300000u) == TRIAL_ACT_REBOOT_ASK && g_mod_renames == 0);
}

static void test_c23_deadline_thread(void)
{
    /* the work thread never reaches its loop: no tick, no READY; only the deadline thread's call runs */
    trial_boot_pending();
    g_mod_renames = 0;
    expect("C23 before the deadline: nothing", trial_deadline_step(&g_t, T0 + 100000u) == TRIAL_ACT_NONE && g_t.state == TRIAL_PENDING);
    expect("C23 at the deadline: verdict timer and a reboot ask", trial_deadline_step(&g_t, T0 + 300000u) == TRIAL_ACT_REBOOT_ASK &&
                                                                    g_t.state == TRIAL_ROLLBACK_OWED && g_t.rec.verdict == TRIAL_VERDICT_TIMER);
    expect("C23 zero module renames", g_mod_renames == 0 && g_mod_deletes == 0 && content_is(TRIAL_PATH_CXI, k_new));
    /* the next boot then rolls back on the verdict */
    power_back();
    (void)boot();
    expect("C23 the next boot rolls back on the verdict", g_t.state == TRIAL_ROLLED_BACK && g_t.result == TRIAL_RES_RB_TIMER && rolled_back_card());
}

static void test_c5_commit(void)
{
    uint8_t s4[4];
    uint8_t wrong[4] = {1, 2, 3, 4};
    int takes;
    memcpy(s4, g_sha_new, 4u);
    trial_boot_pending();
    takes = g_lock_takes;
    expect("C5 commit with a wrong sha4: SHA_MISMATCH, trial stays", trial_commit(&g_t, wrong) == TRIAL_R_SHA_MISMATCH && g_t.state == TRIAL_PENDING && has(TRIAL_PATH_REC));
    expect("C5 commit takes the trial lock", g_lock_takes > takes && g_lock_depth == 0 && g_unlocked_fs == 0);
    expect("C5 commit in PENDING: record deleted, NONE, committed", trial_commit(&g_t, s4) == TRIAL_R_OK && !has(TRIAL_PATH_REC) &&
                                                                       g_t.state == TRIAL_NONE && g_t.result == TRIAL_RES_COMMITTED);
    expect("C5 commit again: NO_TRIAL", trial_commit(&g_t, s4) == TRIAL_R_NO_TRIAL);
    trial_boot_pending();
    (void)trial_deadline_step(&g_t, T0 + 300000u);
    expect("C5 commit after ROLLBACK_OWED: TRIAL_ENDED", trial_commit(&g_t, s4) == TRIAL_R_TRIAL_ENDED && has(TRIAL_PATH_REC));
    trial_boot_pending();
    fault_set(0, 'd', TRIAL_PATH_REC, NULL, 0);
    expect("C5 a failed record delete: IO, trial stays PENDING", trial_commit(&g_t, s4) == TRIAL_R_IO && g_t.state == TRIAL_PENDING);
    expect("C5 no card call outside the trial lock, locks balanced", g_unlocked_fs == 0 && g_lock_depth == 0);
}

/* ---- C6: a cut at every step of the rollback ---- */
static void test_c6_rollback_cuts(void)
{
    long n;
    int all_ok = 1, gap2_seen = 0, resumed = 0;
    for (n = 0; n < 40; n++) {
        card_trial(TRIAL_PENDING, 0, 1);
        put(TRIAL_PATH_BAD, "STALE BAD FROM EARLIER");
        g_cut = n;
        (void)boot();
        if (!g_dead) {
            break; /* ran to the end: n passes the last step */
        }
        power_back();
        if (!has(TRIAL_PATH_CXI)) { /* gap 2: the only state with no rosalina.cxi (built-in Rosalina boots) */
            gap2_seen++;
            if (!(content_is(TRIAL_PATH_NEW, k_old) && content_is(TRIAL_PATH_BAD, k_new))) {
                all_ok = 0;
            }
            continue;
        }
        resumed++;
        g_reboots = 0;
        (void)boot();
        if (!content_is(TRIAL_PATH_CXI, k_old) || has(TRIAL_PATH_NEW) || has(TRIAL_PATH_BAK) || !content_is(TRIAL_PATH_BAD, k_new)) {
            /* the cut at the very end (after R6's writes) leaves the old module running: boot decides self = bak */
            all_ok = 0;
        }
    }
    expect("C6 every cut resumes to cxi = good, .bad = bad", all_ok && resumed > 3);
    expect("C6 the only no-cxi state is gap 2 and it holds .new = good, .bad = bad", gap2_seen == 1);
    expect("C6 a cut run reached the end for some n", n < 40);
}

/* ---- C7: a cut at every step of the apply ---- */
static void card_apply(void)
{
    world_reset();
    put(TRIAL_PATH_CXI, k_old);
    put(TRIAL_PATH_NEW, k_new);
}

static TrialReply do_apply(void)
{
    uint8_t self[32];
    g_require_lock = 0;
    (void)a_hash(NULL, TRIAL_PATH_CXI, self);
    g_require_lock = 1;
    trial_init(&g_t);
    (void)trial_early_check(&g_t, self, 1, 0, 1, T0); /* no record: NONE */
    return trial_apply(&g_t, g_sha_new, 11, 10);
}

static void test_c7_apply_cuts(void)
{
    long n;
    int ok = 1, gap1 = 0, trial_boots = 0, old_boots = 0;
    for (n = 0; n < 40; n++) {
        card_apply();
        g_cut = n;
        (void)do_apply();
        if (!g_dead) {
            break;
        }
        power_back();
        if (!has(TRIAL_PATH_CXI)) { /* gap 1: after A4, before A5 */
            gap1++;
            ok = ok && content_is(TRIAL_PATH_BAK, k_old) && content_is(TRIAL_PATH_NEW, k_new);
            continue;
        }
        (void)boot();
        if (content_is(TRIAL_PATH_CXI, k_old)) { /* before A4: the old module boots, record deleted or never there */
            old_boots++;
            ok = ok && !has(TRIAL_PATH_REC) && g_t.state == TRIAL_NONE && g_mod_renames == 0;
            ok = ok && (g_t.result == TRIAL_RES_APPLY_NOT_DONE || g_t.result == TRIAL_RES_NONE);
        } else { /* A5 or later done: a normal trial boot */
            trial_boots++;
            ok = ok && content_is(TRIAL_PATH_CXI, k_new) && content_is(TRIAL_PATH_BAK, k_old) && g_t.state == TRIAL_PENDING && g_t.boots == 1;
        }
    }
    expect("C7 every cut ends in a bootable, decided state", ok && n < 40);
    expect("C7 only one cut leaves no rosalina.cxi (gap 1)", gap1 == 1);
    expect("C7 cuts before A4 and from A5 on both happen", old_boots > 2 && trial_boots >= 1);
    card_apply();
    expect("C7 an uncut apply: OK, APPLIED, record APPLIED", do_apply() == TRIAL_R_OK && g_t.state == TRIAL_APPLIED && content_is(TRIAL_PATH_CXI, k_new) &&
                                                               content_is(TRIAL_PATH_BAK, k_old) && !has(TRIAL_PATH_NEW) && g_reboots == 0);
    {
        TrialRecord r;
        expect("C7 the record is written before the first rename", rec_read_back(&r) && r.state == TRIAL_APPLIED && r.boots == 0);
    }
    card_apply();
    g_cut = 1; /* tmp written; nothing renamed */
    (void)do_apply();
    power_back();
    expect("C7 a cut in A2 leaves rosalina.cxi alone", content_is(TRIAL_PATH_CXI, k_old) && g_mod_renames == 0);
}

/* ---- C8 ---- */
static void test_c8_marker(void)
{
    uint8_t s4[4];
    memcpy(s4, g_sha_new, 4u);
    card_trial(TRIAL_PENDING, 0, 1);
    (void)boot();
    expect("C8 rollback deletes the boot marker", g_marker_drops == 1);
    trial_boot_pending();
    expect("C8 trial boot 1 drops the old module's marker", g_marker_drops == 1);
    g_marker_drops = 0;
    (void)trial_commit(&g_t, s4);
    expect("C8 commit keeps the marker", g_marker_drops == 0);
}

/* ---- C12-C14, C24, C25 ---- */
static void test_c12_failures(void)
{
    TrialRecord r;
    card_trial(TRIAL_PENDING, 0, 1);
    fault_set(0, 'r', TRIAL_PATH_BAK, TRIAL_PATH_NEW, 0);
    (void)boot();
    expect("C12 failed R3 rename: STUCK reason 2, no reboot", g_t.state == TRIAL_STUCK && g_t.stuck == TRIAL_STUCK_FS_STEP && g_reboots == 0);
    expect("C12 after it the card still has both modules", content_is(TRIAL_PATH_CXI, k_new) && content_is(TRIAL_PATH_BAK, k_old));
    card_trial(TRIAL_APPLIED, 0, 0);
    fault_set(0, 'r', TRIAL_PATH_REC_TMP, TRIAL_PATH_REC, 0);
    (void)boot();
    expect("C12 failed count write: STUCK reason 1, never a reboot, no rollback", g_t.state == TRIAL_STUCK && g_t.stuck == TRIAL_STUCK_COUNT_WRITE &&
                                                                                   g_reboots == 0 && g_mod_renames == 0 && !g_t.armed);
    card_trial(TRIAL_PENDING, 0, 1);
    fault_set(0, 'r', TRIAL_PATH_REC_TMP, TRIAL_PATH_REC, 0);
    (void)boot();
    expect("C12 failed count write on a rollback boot: no rollback, no reboot", g_t.stuck == TRIAL_STUCK_COUNT_WRITE && g_reboots == 0 && g_mod_renames == 0);
    (void)r;
}

static void test_c13_ceiling(void)
{
    card_trial(TRIAL_PENDING, 0, 2);
    (void)boot();
    expect("C13 count 3: renames done, ROLLED_BACK, reboot owed, no reboot", g_t.state == TRIAL_ROLLED_BACK && g_t.reboot_owed && g_reboots == 0 && rolled_back_card());
    card_trial(TRIAL_PENDING, 0, 1);
    (void)boot();
    expect("C13 count 2: the reboot is asked", g_reboots == 1 && !g_t.reboot_owed);
    card_trial(TRIAL_PENDING, 0, 1);
    (void)boot_ex(0, 0);
    expect("C13 system not up: no reboot, owed", g_reboots == 0 && g_t.reboot_owed && g_t.state == TRIAL_ROLLED_BACK);
}

static void test_c14_readback(void)
{
    card_trial(TRIAL_PENDING, 0, 1);
    fault_set(0, 'l', TRIAL_PATH_CXI, NULL, 2); /* the third hash of rosalina.cxi (the boot's own, R1, then R6's read-back) lies */
    (void)boot();
    expect("C14 wrong read-back: STUCK reason 3, no reboot, marker kept", g_t.state == TRIAL_STUCK && g_t.stuck == TRIAL_STUCK_READBACK && g_reboots == 0 &&
                                                                         g_marker_drops == 0);
}

static void test_c24_r5(void)
{
    card_trial(TRIAL_PENDING, 0, 1);
    fault_set(0, 'r', TRIAL_PATH_NEW, TRIAL_PATH_CXI, 0);
    (void)boot();
    expect("C24 failed R5 rename: STUCK, .bad renamed back, rosalina.cxi exists", g_t.state == TRIAL_STUCK && g_t.stuck == TRIAL_STUCK_FS_STEP &&
                                                                                  content_is(TRIAL_PATH_CXI, k_new) && !has(TRIAL_PATH_BAD) &&
                                                                                  content_is(TRIAL_PATH_NEW, k_old) && g_reboots == 0);
    /* a later boot (STUCK retries) finishes it */
    power_back();
    g_reboot_ret = 1;
    (void)boot();
    expect("C24 the retry on the next boot finishes the rollback", g_t.state == TRIAL_ROLLED_BACK && rolled_back_card());
}

static void test_c25_reset_not_taken(void)
{
    card_trial(TRIAL_PENDING, 0, 1);
    g_reboot_ret = 0;
    (void)boot();
    expect("C25 reset not taken: ROLLED_BACK, reboot owed, boot goes on", g_t.state == TRIAL_ROLLED_BACK && g_t.reboot_owed && g_reboots == 1 &&
                                                                          rolled_back_card());
}

/* ---- C16 ---- */
static void test_c16_duplicates(void)
{
    /* rollback R2: .new equals rosalina.cxi (and not the old one): kept, STUCK duplicate */
    card_trial(TRIAL_PENDING, 0, 1);
    put(TRIAL_PATH_NEW, k_new);
    (void)boot();
    expect("C16 R2 .new = rosalina.cxi: no delete, STUCK 6", g_t.state == TRIAL_STUCK && g_t.stuck == TRIAL_STUCK_DUPLICATE && has(TRIAL_PATH_NEW) &&
                                                             content_is(TRIAL_PATH_CXI, k_new) && g_mod_deletes == 0 && g_reboots == 0);
    /* R4: a cut in the rename left .bad and rosalina.cxi on one content: the next boot must not delete .bad */
    card_trial(TRIAL_PENDING, 0, 1);
    put(TRIAL_PATH_BAD, k_new);
    (void)boot();
    expect("C16 R4 .bad = rosalina.cxi: kept, STUCK 6, rosalina.cxi intact", g_t.stuck == TRIAL_STUCK_DUPLICATE && content_is(TRIAL_PATH_BAD, k_new) &&
                                                                              content_is(TRIAL_PATH_CXI, k_new) && g_reboots == 0);
    card_trial(TRIAL_PENDING, 0, 1);
    put(TRIAL_PATH_BAD, k_old);
    (void)boot();
    expect("C16 R4 .bad = the good module: kept, STUCK 6", g_t.stuck == TRIAL_STUCK_DUPLICATE && content_is(TRIAL_PATH_BAD, k_old));
    /* apply A3 */
    card_apply();
    put(TRIAL_PATH_BAK, k_old);
    expect("C16 apply: .bak = rosalina.cxi -> DUPLICATE, nothing deleted, record gone", do_apply() == TRIAL_R_DUPLICATE && content_is(TRIAL_PATH_BAK, k_old) &&
                                                                                       content_is(TRIAL_PATH_CXI, k_old) && !has(TRIAL_PATH_REC) &&
                                                                                       g_mod_deletes == 0 && g_mod_renames == 0);
    card_apply();
    put(TRIAL_PATH_BAD, k_old);
    expect("C16 apply: .bad = rosalina.cxi -> DUPLICATE", do_apply() == TRIAL_R_DUPLICATE && content_is(TRIAL_PATH_BAD, k_old) && g_mod_deletes == 0);
    card_apply();
    put(TRIAL_PATH_BAK, "OLDER GOOD");
    put(TRIAL_PATH_BAD, "EARLIER BAD");
    expect("C16 apply: differing .bak and .bad are deleted", do_apply() == TRIAL_R_OK && !has(TRIAL_PATH_BAD) && content_is(TRIAL_PATH_BAK, k_old));
}

/* ---- C18 ---- */
static void test_c18_no_journal(void)
{
    static const char foreign[] = "journal of another boot\n";
    uint8_t before[64], after[64];
    size_t nb = 0, na = 0;
    int ok;
    card_trial(TRIAL_PENDING, 0, 1);
    (void)boot();
    ok = rolled_back_card() && !has(JOURNAL_LOG);
    card_trial(TRIAL_PENDING, 0, 1);
    plat_mem_put(JOURNAL_LOG, foreign, sizeof foreign - 1u);
    (void)plat_mem_get(JOURNAL_LOG, before, sizeof before, &nb);
    (void)boot();
    (void)plat_mem_get(JOURNAL_LOG, after, sizeof after, &na);
    expect("C18 the full rollback ends the same with the journal absent, and leaves another boot's journal untouched",
           ok && rolled_back_card() && nb == na && memcmp(before, after, nb) == 0);
}

/* ---- C20, C21 ---- */
static void test_c20_retry(void)
{
    card_apply();
    put(TRIAL_PATH_BAD, k_new); /* the earlier rollback left the build .new now holds */
    expect("C20 .bad = the build .new holds: deleted, apply OK, no DUPLICATE", do_apply() == TRIAL_R_OK && !has(TRIAL_PATH_BAD) &&
                                                                              content_is(TRIAL_PATH_CXI, k_new) && content_is(TRIAL_PATH_BAK, k_old));
}

static int card_restored(void)
{
    return content_is(TRIAL_PATH_CXI, k_old) && !has(TRIAL_PATH_BAK) && content_is(TRIAL_PATH_NEW, k_new) && !has(TRIAL_PATH_REC) &&
           !has(TRIAL_PATH_REC_TMP) && g_reboots == 0 && g_marker_drops == 0;
}

static void apply_fail_case(const char *name, int step)
{
    char nm[96];
    TrialReply rp = do_apply();
    snprintf(nm, sizeof nm, "C21 failure at %s: FAILED IO step %d, card restored, no reboot, marker kept", name, step);
    expect(nm, rp == TRIAL_R_IO && g_t.fail_step == step && card_restored() && g_t.state != TRIAL_STUCK);
}

static void test_c21_apply_undo(void)
{
    card_apply();
    put(TRIAL_PATH_BAK, "OLDER GOOD");
    fault_set(0, 'd', TRIAL_PATH_BAK, NULL, 0);
    {
        TrialReply rp = do_apply();
        expect("C21 failure at A3 (delete .bak): IO step 3, rosalina.cxi old, record gone, no reboot",
               rp == TRIAL_R_IO && g_t.fail_step == 3 && content_is(TRIAL_PATH_CXI, k_old) && content_is(TRIAL_PATH_NEW, k_new) && !has(TRIAL_PATH_REC) &&
                   g_reboots == 0 && g_marker_drops == 0);
    }
    card_apply();
    fault_set(0, 'r', TRIAL_PATH_CXI, TRIAL_PATH_BAK, 0);
    apply_fail_case("A4", 4);
    card_apply();
    fault_set(0, 'r', TRIAL_PATH_NEW, TRIAL_PATH_CXI, 0);
    apply_fail_case("A5", 5);
    card_apply();
    fault_set(0, 'l', TRIAL_PATH_CXI, NULL, 2); /* the read-back of rosalina.cxi lies (after the self hash and A1's) */
    apply_fail_case("A6", 6);
    card_apply();
    fault_set(0, 'r', TRIAL_PATH_REC_TMP, TRIAL_PATH_REC, 1); /* the second record write (A7) */
    apply_fail_case("A7", 7);
    card_apply();
    fault_set(0, 'r', TRIAL_PATH_NEW, TRIAL_PATH_CXI, 0);
    fault_set(1, 'r', TRIAL_PATH_BAK, TRIAL_PATH_CXI, 0); /* the undo fails too */
    {
        TrialReply rp = do_apply();
        expect("C21 an undo that fails is STUCK, no reboot, marker kept", rp == TRIAL_R_IO && g_t.state == TRIAL_STUCK && g_reboots == 0 && g_marker_drops == 0 &&
                                                                          content_is(TRIAL_PATH_BAK, k_old));
    }
    card_apply();
    fault_set(0, 'r', TRIAL_PATH_REC_TMP, TRIAL_PATH_REC, 0);
    expect("C21 failure at A2 (record write): IO step 2, nothing renamed", do_apply() == TRIAL_R_IO && g_t.fail_step == 2 && g_mod_renames == 0 &&
                                                                          content_is(TRIAL_PATH_CXI, k_old) && !has(TRIAL_PATH_REC_TMP));
    card_apply();
    trial_init(&g_t);
    (void)trial_early_check(&g_t, g_sha_old, 1, 0, 1, T0);
    plat_mem_put(TRIAL_PATH_CXI, "X", 1u);
    g_mut = 0;
    expect("C21 A1: rosalina.cxi is not this boot's own build: IO step 1, nothing written", trial_apply(&g_t, g_sha_new, 11, 10) == TRIAL_R_IO &&
                                                                                             g_t.fail_step == 1 && g_mut == 0);
}

int main(void)
{
    sha_of(k_old, g_sha_old);
    sha_of(k_new, g_sha_new);
    sha_of(k_oth, g_sha_oth);
    world_reset();
    test_c1_record();
    test_c2_decide();
    test_c2_branches();
    test_c3_count_first();
    test_c4_timer();
    test_c23_deadline_thread();
    test_c5_commit();
    test_c6_rollback_cuts();
    test_c7_apply_cuts();
    test_c8_marker();
    test_c12_failures();
    test_c13_ceiling();
    test_c14_readback();
    test_c24_r5();
    test_c25_reset_not_taken();
    test_c16_duplicates();
    test_c18_no_journal();
    test_c20_retry();
    test_c21_apply_undo();
    expect("no card call ran outside the trial lock; the lock is balanced", g_unlocked_fs == 0 && g_lock_depth == 0);
    if (g_failed != 0) {
        printf("%d FAILED\n", g_failed);
        return 1;
    }
    printf("test_trial: all ok\n");
    return 0;
}
