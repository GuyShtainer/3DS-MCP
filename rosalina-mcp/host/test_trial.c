/* SPDX-License-Identifier: GPL-3.0-or-later
 * Host test of the trial pair (src/core/trial.c): AUTO-UPDATE-PLAN 10.1 rows C1-C8, C12-C14, C16, C18, C20, C21, C23-C29.
 * The card is plat_mem behind the TrialFs_* functions, defined here as an adapter that counts every changing call, so a
 * power cut can fall after call n and one named call can fail once or every time, work and report an error, leave two
 * names on one content then lose power, or damage the file it just wrote. The clock is a plain number.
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
    int sticky;       /* stays armed after a hit: the call fails every time */
    char kind;        /* 'r' rename fails, 'e' rename works and reports an error, 'c' rename leaves both names on one content then power is lost,
                         'z' rename works then the target is damaged, 'd' delete or write fails, 'h' hash fails, 'l' hash lies, 'q' read fails,
                         'n' rename says OK and did nothing, 'w' write says OK and the file holds wrong bytes, 'x' delete works and reports an error */
} Fault;

#define NFAULT 3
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
static int g_lock_max;
static int g_lock_takes;
static int g_unlocked_fs;   /* card calls made with the trial lock not held */
static int g_require_lock;
static int g_refuse_writes; /* the card takes no new file (full): renames and deletes still work */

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
        if (!f->sticky) {
            f->armed = 0;
        }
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
    if (mut_begin() || fault_hit('d', path, NULL) || g_refuse_writes) {
        return TRIAL_FS_ERR;
    }
    if (plat_fs_open(path, PLAT_O_RDWR | PLAT_O_CREATE, &f) != PLAT_OK) {
        return TRIAL_FS_ERR;
    }
    if (plat_fs_write(f, 0, data, len) != PLAT_OK) {
        (void)plat_fs_close(f);
        return TRIAL_FS_ERR;
    }
    if (plat_fs_close(f) != PLAT_OK) {
        return TRIAL_FS_ERR;
    }
    if (fault_hit('w', path, NULL)) { /* says OK, holds wrong bytes */
        plat_mem_put(path, "DAMAGED", 7u);
    }
    return TRIAL_FS_OK;
}

static int a_rename(void *c, const char *from, const char *to)
{
    int rc;
    (void)c;
    if (mut_begin() || fault_hit('r', from, to)) {
        return TRIAL_FS_ERR;
    }
    if (fault_hit('c', from, to)) { /* the cut falls inside the rename: both names hold one content, then the card is dead */
        uint8_t cp[1024];
        size_t cn = 0;
        if (plat_mem_get(from, cp, sizeof cp, &cn) && !plat_mem_exists(to)) {
            plat_mem_put(to, cp, cn);
        }
        g_dead = 1;
        return TRIAL_FS_ERR;
    }
    if (fault_hit('n', from, to)) { /* says OK and did nothing */
        return TRIAL_FS_OK;
    }
    rc = plat_fs_rename(from, to);
    if (rc == PLAT_OK && (is_mod(from) || is_mod(to))) {
        g_mod_renames++;
    }
    if (rc == PLAT_OK && fault_hit('z', from, to)) {
        plat_mem_put(to, "DAMAGED", 7u);
    }
    if (rc == PLAT_OK && fault_hit('e', from, to)) { /* it worked, and the call says it did not */
        return TRIAL_FS_ERR;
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
    if (rc == PLAT_OK && fault_hit('x', path, NULL)) { /* it worked, and the call says it did not */
        return TRIAL_FS_ERR;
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
    if (g_lock_depth > g_lock_max) {
        g_lock_max = g_lock_depth;
    }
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
    g_lock_max = 0;
    g_lock_takes = 0;
    g_unlocked_fs = 0;
    g_require_lock = 1;
    g_refuse_writes = 0;
}

static void put(const char *path, const char *content)
{
    plat_mem_put(path, content, strlen(content));
}

static void put_rec_at(const char *path, uint8_t state, uint8_t verdict, uint8_t boots)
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
    plat_mem_put(path, buf, n);
}

static void put_rec(uint8_t state, uint8_t verdict, uint8_t boots)
{
    put_rec_at(TRIAL_PATH_REC, state, verdict, boots);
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

static int cxi_is_a_build(void)
{
    return content_is(TRIAL_PATH_CXI, k_old) || content_is(TRIAL_PATH_CXI, k_new);
}

/* both good builds are still somewhere on the card (any of the four module names) */
static int builds_on_card(void)
{
    static const char *const p[4] = {TRIAL_PATH_CXI, TRIAL_PATH_BAK, TRIAL_PATH_NEW, TRIAL_PATH_BAD};
    int o = 0, n = 0, i;
    for (i = 0; i < 4; i++) {
        o |= content_is(p[i], k_old);
        n |= content_is(p[i], k_new);
    }
    return o && n;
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
    expect("C1 format is exactly 84 bytes", n == 84u && TRIAL_REC_MAX == 84u);
    expect("C1 parse(format(r)) == r", trial_rec_parse(buf, n, &b) == 0 && memcmp(&a, &b, sizeof a) == 0);
    expect("C1 a small cap gives 0", trial_rec_format(&a, tmp, 40u) == 0);

    {   /* the 84-byte layout, written by hand: UPT1, state, verdict, boots, 0, u32 new_build, u32 bak_build, 2 shas, FNV-1a LE */
        uint32_t h = 2166136261u;
        size_t i;
        for (i = 0; i < 80u; i++) {
            h = (h ^ buf[i]) * 16777619u;
        }
        expect("C1 layout: magic, state, verdict, boots, zero byte", memcmp(buf, "UPT1", 4u) == 0 && buf[4] == TRIAL_APPLYING && buf[5] == TRIAL_VERDICT_PAGE &&
                                                                  buf[6] == 255 && buf[7] == 0);
        expect("C1 layout: little-endian builds at 8 and 12, shas at 16 and 48", buf[8] == (4000000000u & 0xFFu) && buf[11] == (uint8_t)(4000000000u >> 24) &&
                                                                              buf[12] == 12 && buf[13] == 0 && buf[16] == 0xAB && buf[47] == 0xAB && buf[48] == 0x07 &&
                                                                              buf[79] == 0x07);
        expect("C1 layout: the check word is the FNV-1a of bytes 0..79, little-endian", buf[80] == (uint8_t)(h & 0xFFu) && buf[81] == (uint8_t)((h >> 8) & 0xFFu) &&
                                                                                       buf[82] == (uint8_t)((h >> 16) & 0xFFu) && buf[83] == (uint8_t)(h >> 24));
    }
    {   /* 85 bytes (one more at the end) and a zero byte 7 gone wrong are refused */
        uint8_t big[TRIAL_REC_MAX + 1u];
        memcpy(big, buf, n);
        big[n] = 0;
        expect("C1 85 bytes are refused", trial_rec_parse(big, n + 1u, &b) != 0);
        expect("C1 83 bytes are refused", trial_rec_parse(buf, n - 1u, &b) != 0);
    }
    for (k = 0; k < n; k++) { /* every cut of the record is refused */
        if (trial_rec_parse(buf, k, &b) == 0) {
            cuts_ok = 0;
        }
    }
    expect("C1 every cut of the record is damaged", cuts_ok);
    for (k = 0; k < n; k++) { /* every one of the 84 bytes, flipped three ways, is refused */
        static const uint8_t masks[3] = {0x01, 0x80, 0xFF};
        unsigned mi;
        for (mi = 0; mi < 3u; mi++) {
            memcpy(tmp, buf, n);
            tmp[k] ^= masks[mi];
            if (trial_rec_parse(tmp, n, &b) == 0) {
                printf("  flipped byte %u mask %02x was accepted\n", (unsigned)k, masks[mi]);
                bad_ok = 0;
            }
        }
    }
    expect("C1 every one of the 84 bytes flipped is refused", bad_ok);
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
    f.record_present = 0;
    expect("C2 decide: L+Y with no record is NONE (the flag stays with the caller)", trial_decide(&f).kind == TRIAL_D_NONE);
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
        {"self=bak STUCK boots 0, no verdict (apply not done)", k_old, TRIAL_STUCK, 0, 0, 0, 0, TRIAL_NONE, TRIAL_RES_APPLY_NOT_DONE, 0},
        {"self=bak ROLLBACK_OWED boots 2, no verdict", k_old, TRIAL_ROLLBACK_OWED, 0, 2, 0, 0, TRIAL_NONE, TRIAL_RES_RB_BOOTS, 0},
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
    expect("C3 cut after the count write: boots 1, state PENDING, nothing else changed",
           rec_read_back(&r) && r.boots == 1 && r.state == TRIAL_PENDING && content_is(TRIAL_PATH_CXI, k_new) && content_is(TRIAL_PATH_BAK, k_old) &&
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
    /* AU3FIX M1: a refused count write on a rollback boot must still bring the old module back (it needs no new file), uncounted, no reset */
    expect("C12 failed count write on a rollback boot: the old module is back, no reboot, a restart owed", g_t.state == TRIAL_ROLLED_BACK && g_t.reboot_owed &&
                                                                                                     g_reboots == 0 && rolled_back_card());
    (void)boot();
    expect("C12 and the next boot runs the old module with no record left", g_t.state == TRIAL_NONE && !has(TRIAL_PATH_REC) && content_is(TRIAL_PATH_CXI, k_old));
    (void)r;
}

/* AU3FIX M1: a card that takes no new file, kept so over four boots in a row */
static void test_au3fix_m1_refused_writes(void)
{
    int i;
    int ok = 1;
    TrialRecord r;
    card_trial(TRIAL_PENDING, 0, 1);
    g_refuse_writes = 1;
    (void)boot();
    expect("M1 writes refused from boot 2: the old module is back in that boot, no reset", g_t.state == TRIAL_ROLLED_BACK && g_t.reboot_owed && g_reboots == 0 &&
                                                                                           rolled_back_card() && g_t.boots == 1);
    for (i = 0; i < 3; i++) { /* boots 3, 4, 5: the old module runs and the record goes by a delete */
        (void)boot();
        ok = ok && content_is(TRIAL_PATH_CXI, k_old) && g_reboots == 0 && g_t.state == TRIAL_NONE && !has(TRIAL_PATH_REC);
    }
    expect("M1 and over the next three boots with writes still refused the old module runs and the record stays gone", ok);
    /* refused from boot 1: every boot is STUCK 1, the count stays what the card says, and Go back works without a new file */
    card_trial(TRIAL_APPLIED, 0, 0);
    g_refuse_writes = 1;
    ok = 1;
    for (i = 0; i < 4; i++) {
        (void)boot();
        ok = ok && g_t.state == TRIAL_STUCK && g_t.stuck == TRIAL_STUCK_COUNT_WRITE && g_t.boots == 0 && content_is(TRIAL_PATH_CXI, k_new) && g_reboots == 0;
    }
    expect("M1 writes refused from boot 1, four boots: STUCK 1 each time, the count read from the card, the new module stays", ok);
    expect("M1 Go back with writes refused: no action, but the old module is back and a restart is owed",
           trial_page_go_back(&g_t, T0 + 1000u) == TRIAL_ACT_NONE && g_t.state == TRIAL_ROLLED_BACK && g_t.stuck == TRIAL_STUCK_NONE &&
               g_t.reboot_owed && rolled_back_card() && g_reboots == 0);
    (void)boot();
    expect("M1 and the next boot runs the old module", content_is(TRIAL_PATH_CXI, k_old) && g_t.state == TRIAL_NONE && !has(TRIAL_PATH_REC));
    (void)r;
}

/* AU3FIX m6: the STATUS bytes (136 state, 137 result, 138 boots, 139 stuck) tell the truth in the five cases of the review */
static void test_au3fix_m6_status(void)
{
    uint8_t st[TRIAL_STATUS_LEN];
    uint8_t n4[32];
    /* row 1: a duplicate was found: no record, STUCK 6 (readers use byte 139 only when 136 is 5): unchanged */
    card_apply();
    put(TRIAL_PATH_BAK, k_old);
    expect("m6 row 1 setup: a duplicate .bak is found", do_apply() == TRIAL_R_DUPLICATE);
    trial_status_fill(&g_t, T0, 1, 0, 0, st);
    expect("m6 row 1: STUCK 6, no record on the card", st[0] == TRIAL_STUCK && st[3] == TRIAL_STUCK_DUPLICATE && !has(TRIAL_PATH_REC));
    /* row 2: a good apply in that same boot is not stuck */
    (void)plat_fs_delete(TRIAL_PATH_BAK);
    (void)trial_apply(&g_t, g_sha_new, 11, 10);
    trial_status_fill(&g_t, T0, 1, 0, 0, st);
    expect("m6 row 2: a good apply after it: APPLIED, stuck 0", st[0] == TRIAL_APPLIED && st[3] == TRIAL_STUCK_NONE);
    /* row 3: a count write that failed at the rollback boot shows the count the card holds */
    card_trial(TRIAL_PENDING, 0, 1);
    g_refuse_writes = 1;
    (void)boot();
    trial_status_fill(&g_t, T0, 1, 0, 0, st);
    expect("m6 row 3: a refused count write at boot 2 shows the card's count 1, not 3 and not 0", st[2] == 1 && st[0] == TRIAL_ROLLED_BACK);
    /* row 4: Go back after STUCK is no longer stuck */
    card_trial(TRIAL_APPLIED, 0, 0);
    g_refuse_writes = 1;
    (void)boot();
    trial_status_fill(&g_t, T0, 1, 0, 0, st);
    expect("m6 row 4 setup: STUCK 1", st[0] == TRIAL_STUCK && st[3] == TRIAL_STUCK_COUNT_WRITE);
    g_refuse_writes = 0;
    (void)trial_page_go_back(&g_t, T0 + 1000u);
    trial_status_fill(&g_t, T0, 1, 0, 0, st);
    expect("m6 row 4: Go back after STUCK: no longer stuck", st[3] == TRIAL_STUCK_NONE && st[0] == TRIAL_ROLLBACK_OWED);
    /* row 5: a second apply in the boot that committed shows nothing of the earlier trial */
    card_trial(TRIAL_APPLIED, 0, 0);
    (void)boot();
    expect("m6 row 5 setup: the trial commits", trial_commit(&g_t, g_sha_new) == TRIAL_R_OK && g_t.result == TRIAL_RES_COMMITTED && g_t.boots == 1);
    put(TRIAL_PATH_NEW, k_oth);
    sha_of(k_oth, n4);
    expect("m6 row 5 setup: the second apply works", trial_apply(&g_t, n4, 12, 11) == TRIAL_R_OK);
    trial_status_fill(&g_t, T0, 1, 0, 0, st);
    expect("m6 row 5: APPLIED with no result and no count of the earlier trial", st[0] == TRIAL_APPLIED && st[1] == TRIAL_RES_NONE && st[2] == 0 && st[3] == 0);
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
    g_fault[0].sticky = 1; /* a single failure now recovers (put any back); only a lasting one ends in STUCK */
    (void)boot();
    expect("C24 failed R5 rename (every time): STUCK, .bad renamed back, rosalina.cxi exists", g_t.state == TRIAL_STUCK && g_t.stuck == TRIAL_STUCK_FS_STEP &&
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
    fault_set(1, 'r', TRIAL_PATH_BAK, TRIAL_PATH_CXI, 0); /* the undo fails too, every time (a one-off failure ends in a clean undo: see C30) */
    g_fault[1].sticky = 1;
    {
        TrialReply rp = do_apply();
        expect("C21 an undo that fails still leaves a rosalina.cxi (a good build), STUCK, no reboot, marker kept",
               rp == TRIAL_R_IO && g_t.state == TRIAL_STUCK && g_reboots == 0 && g_marker_drops == 0 && has(TRIAL_PATH_CXI) && cxi_is_a_build() && builds_on_card());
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


/* ---- C30: AU1c, the re-check's F1-F6 ---- */
#define C30_SKIPS 10

/* a hash of rosalina.cxi that fails from its skip-th call on, every time */
static void cxi_hash_fails_from(int skip)
{
    fault_set(2, 'h', TRIAL_PATH_CXI, NULL, skip);
    g_fault[2].sticky = 1;
}

static void test_c30_f1_unreadable_is_not_there(void)
{
    int skip, put_ok = 1, undo_ok = 1, undo2_ok = 1;
    for (skip = 0; skip < C30_SKIPS; skip++) {
        /* put_any_back (rollback R5 fails once, then the boot file cannot be read) */
        card_trial(TRIAL_PENDING, 0, 1);
        fault_set(0, 'r', TRIAL_PATH_NEW, TRIAL_PATH_CXI, 0);
        cxi_hash_fails_from(skip);
        (void)boot();
        if (!(has(TRIAL_PATH_CXI) && cxi_is_a_build() && builds_on_card())) {
            printf("  C30 F1 put_any_back: skip %d left no boot file\n", skip);
            put_ok = 0;
        }
        /* apply_undo (A5 fails, then the boot file cannot be read) */
        card_apply();
        fault_set(0, 'r', TRIAL_PATH_NEW, TRIAL_PATH_CXI, 0);
        cxi_hash_fails_from(skip + 2);
        (void)do_apply();
        if (!(has(TRIAL_PATH_CXI) && cxi_is_a_build() && builds_on_card())) {
            printf("  C30 F1 apply_undo (A5): skip %d left no boot file\n", skip);
            undo_ok = 0;
        }
        /* apply_undo's second rename (the record write after the swap fails, the new build is moved off, the boot file cannot be read) */
        card_apply();
        fault_set(0, 'r', TRIAL_PATH_REC_TMP, TRIAL_PATH_REC, 1);
        cxi_hash_fails_from(skip + 3);
        (void)do_apply();
        if (!(has(TRIAL_PATH_CXI) && cxi_is_a_build() && builds_on_card())) {
            printf("  C30 F1 apply_undo (A7): skip %d left no boot file\n", skip);
            undo2_ok = 0;
        }
    }
    expect("C30 F1 a rollback whose boot file cannot be read still ends with a boot file (every read-error start)", put_ok);
    expect("C30 F1 an apply undo (A5) whose boot file cannot be read still ends with a boot file", undo_ok);
    expect("C30 F1 an apply undo (A7) whose boot file cannot be read still ends with a boot file", undo2_ok);
}

static void test_c30_f2_temp_read_back(void)
{
    TrialReply rp;
    card_apply();
    fault_set(0, 'w', TRIAL_PATH_REC_TMP, NULL, 1); /* the record write after the swap says OK and holds wrong bytes */
    rp = do_apply();
    expect("C30 F2 a wrong record temp after the swap: IO step 7, the undo ran, card restored", rp == TRIAL_R_IO && g_t.fail_step == 7 && card_restored());
}

static void test_c30_f3_delete_that_worked(void)
{
    TrialRecord r;
    uint8_t b[TRIAL_REC_MAX + 1u];
    size_t n = 0;
    trial_boot_pending();
    fault_set(0, 'x', TRIAL_PATH_REC, NULL, 0); /* the old record is deleted and the call says it failed */
    expect("C30 F3 go back with a record delete that failed in words only: no action", trial_page_go_back(&g_t, T0) == TRIAL_ACT_NONE);
    faults_clear();
    g_mut = 0;
    g_cut = 1; /* the next write: power is lost after its first changing call */
    (void)trial_page_go_back(&g_t, T0);
    power_back();
    expect("C30 F3 the next record write first renames the temp into place: a whole record is on the card after a cut",
           (plat_mem_get(TRIAL_PATH_REC, b, sizeof b, &n) && trial_rec_parse(b, n, &r) == 0) ||
               (plat_mem_get(TRIAL_PATH_REC_TMP, b, sizeof b, &n) && trial_rec_parse(b, n, &r) == 0));
}

static void test_c30_f4_one_bak_read_error(void)
{
    card_trial(TRIAL_PENDING, 0, 1);
    fault_set(0, 'h', TRIAL_PATH_BAK, NULL, 0); /* the first read of .bak fails, once */
    (void)boot();
    expect("C30 F4 one read error on .bak is not 'no good copy': the rollback goes on", g_t.stuck != TRIAL_STUCK_NO_GOOD_COPY && has(TRIAL_PATH_CXI) &&
                                                                                      builds_on_card());
    card_trial(TRIAL_PENDING, 0, 1);
    fault_set(0, 'h', TRIAL_PATH_BAK, NULL, 0);
    fault_set(1, 'h', TRIAL_PATH_NEW, NULL, 0);
    (void)boot();
    expect("C30 F4 one read error on .new (the other good-copy call) is not 'no good copy' either", g_t.stuck != TRIAL_STUCK_NO_GOOD_COPY && has(TRIAL_PATH_CXI));
}

static void test_c30_f5_go_back_needs_a_boot_file(void)
{
    TrialRecord r;
    trial_boot_pending();
    (void)plat_fs_delete(TRIAL_PATH_CXI); /* .bak holds the old build */
    expect("C30 F5 go back with the boot file missing and .bak good: the boot file is put back first, then the reboot is asked",
           trial_page_go_back(&g_t, T0) == TRIAL_ACT_REBOOT_ASK && has(TRIAL_PATH_CXI) && cxi_is_a_build() && rec_read_back(&r) && r.verdict == TRIAL_VERDICT_PAGE);
    trial_boot_pending();
    (void)plat_fs_delete(TRIAL_PATH_CXI);
    (void)plat_fs_delete(TRIAL_PATH_BAK);
    g_mut = 0;
    expect("C30 F5 go back with the boot file missing and no copy to put back: refused, nothing written", trial_page_go_back(&g_t, T0) == TRIAL_ACT_NONE &&
                                                                                                         rec_read_back(&r) && r.verdict == TRIAL_VERDICT_NONE &&
                                                                                                         g_t.state != TRIAL_ROLLBACK_OWED && g_mut == 0);
}

static void test_c30_f6_a_rename_that_did_nothing(void)
{
    card_trial(TRIAL_PENDING, 0, 1);
    fault_set(0, 'n', TRIAL_PATH_NEW, TRIAL_PATH_CXI, 0); /* R5 says OK and did nothing */
    (void)boot();
    expect("C30 F6 a last rollback rename that says OK and did nothing: the boot file is put back, ROLLED_BACK", has(TRIAL_PATH_CXI) && content_is(TRIAL_PATH_CXI, k_old) &&
                                                                                                                g_t.state == TRIAL_ROLLED_BACK);
}

static void test_c30_one_off_undo_failure(void)
{
    card_apply();
    fault_set(0, 'r', TRIAL_PATH_NEW, TRIAL_PATH_CXI, 0);
    fault_set(1, 'r', TRIAL_PATH_BAK, TRIAL_PATH_CXI, 0); /* the undo's rename fails once */
    {
        TrialReply rp = do_apply();
        expect("C30 an undo whose rename fails once ends in a clean undo: old build in place, record gone, not STUCK", rp == TRIAL_R_IO && g_t.state != TRIAL_STUCK &&
                                                                                                                      card_restored());
    }
}

static void test_c31_result_digit(void)
{
    card_trial(TRIAL_PENDING, 0, 1);
    (void)boot();
    expect("C31 the result file holds one digit, the TrialResult number (rolled back by boots = 3)", content_is(TRIAL_PATH_RESULT, "3") && g_t.result == TRIAL_RES_RB_BOOTS);
    trial_boot_pending();
    expect("C31 keep by page writes the digit 7", trial_page_keep(&g_t) == TRIAL_R_OK && content_is(TRIAL_PATH_RESULT, "7"));
}

/* ---- C26: a failure never leaves the card without rosalina.cxi while a good copy is on it ---- */
typedef struct {
    const char *name;
    const char *from;
    const char *to;
    int undo; /* the rename sits in the apply's undo: the record write of A7 is made to fail so the undo runs */
} RenCase;

static void mode_fault(int slot, char mode, const char *from, const char *to)
{
    if (mode == 'f') { /* fails every time */
        fault_set(slot, 'r', from, to, 0);
        g_fault[slot].sticky = 1;
    } else { /* works, reports an error */
        fault_set(slot, 'e', from, to, 0);
    }
}

static void test_c26_apply_renames(void)
{
    static const RenCase cases[] = {
        {"A4 cxi->bak", TRIAL_PATH_CXI, TRIAL_PATH_BAK, 0},
        {"A5 new->cxi", TRIAL_PATH_NEW, TRIAL_PATH_CXI, 0},
        {"undo cxi->new", TRIAL_PATH_CXI, TRIAL_PATH_NEW, 1},
        {"undo bak->cxi", TRIAL_PATH_BAK, TRIAL_PATH_CXI, 1},
    };
    static const char modes[2] = {'e', 'f'};
    unsigned i, m;
    int all = 1;
    for (i = 0; i < sizeof cases / sizeof cases[0]; i++) {
        for (m = 0; m < 2u; m++) {
            const RenCase *c = &cases[i];
            TrialReply rp;
            int ok;
            card_apply();
            mode_fault(0, modes[m], c->from, c->to);
            if (c->undo) {
                fault_set(1, 'r', TRIAL_PATH_REC_TMP, TRIAL_PATH_REC, 1); /* A7's record write fails: the undo runs */
            }
            rp = do_apply();
            ok = rp == TRIAL_R_IO && has(TRIAL_PATH_CXI) && cxi_is_a_build() && builds_on_card() && g_reboots == 0 && g_marker_drops == 0;
            if (content_is(TRIAL_PATH_CXI, k_old)) { /* a clean undo: no record left */
                ok = ok && !has(TRIAL_PATH_REC) && !has(TRIAL_PATH_REC_TMP) && g_t.state != TRIAL_STUCK;
            } else { /* the new build stays: STUCK, the record kept */
                ok = ok && g_t.state == TRIAL_STUCK && (has(TRIAL_PATH_REC) || has(TRIAL_PATH_REC_TMP));
            }
            if (!ok) {
                printf("  C26 apply scenario failed: %s mode %c (reply %d, cxi %s)\n", c->name, modes[m], (int)rp, has(TRIAL_PATH_CXI) ? "there" : "MISSING");
                all = 0;
            }
        }
    }
    expect("C26 apply: every rename that works-but-errors or fails every time ends with rosalina.cxi = old or new, both builds kept", all);
    /* .bak damaged right after A4: the new module stays, STUCK 4, never the damaged file in place */
    card_apply();
    fault_set(0, 'z', TRIAL_PATH_CXI, TRIAL_PATH_BAK, 0);
    (void)do_apply();
    expect("C26 .bak damaged after A4: the new module stays in place, STUCK 4, record kept, no damaged file as rosalina.cxi",
           content_is(TRIAL_PATH_CXI, k_new) && g_t.state == TRIAL_STUCK && g_t.stuck == TRIAL_STUCK_NO_GOOD_COPY && has(TRIAL_PATH_REC) && g_reboots == 0);
}

static void test_c26_rollback_renames(void)
{
    static const RenCase cases[] = {
        {"R3 bak->new", TRIAL_PATH_BAK, TRIAL_PATH_NEW, 0},
        {"R4 cxi->bad", TRIAL_PATH_CXI, TRIAL_PATH_BAD, 0},
        {"R5 new->cxi", TRIAL_PATH_NEW, TRIAL_PATH_CXI, 0},
    };
    static const char modes[2] = {'e', 'f'};
    unsigned i, m;
    int all = 1, later = 1;
    for (i = 0; i < sizeof cases / sizeof cases[0]; i++) {
        for (m = 0; m < 2u; m++) {
            const RenCase *c = &cases[i];
            card_trial(TRIAL_PENDING, 0, 1);
            mode_fault(0, modes[m], c->from, c->to);
            (void)boot();
            if (!(has(TRIAL_PATH_CXI) && cxi_is_a_build() && builds_on_card())) {
                printf("  C26 rollback scenario failed: %s mode %c (cxi %s)\n", c->name, modes[m], has(TRIAL_PATH_CXI) ? "there" : "MISSING");
                all = 0;
            }
            power_back(); /* the next boot, the fault gone */
            (void)boot();
            if (!(content_is(TRIAL_PATH_CXI, k_old) && builds_on_card())) {
                printf("  C26 rollback scenario did not finish on the next boot: %s mode %c\n", c->name, modes[m]);
                later = 0;
            }
        }
    }
    expect("C26 rollback: every rename that works-but-errors or fails every time leaves rosalina.cxi = old or new", all);
    expect("C26 rollback: the next boot then finishes with rosalina.cxi = the old build", later);
    /* a rollback R5 that fails once is no longer STUCK: the old build goes in through put-any-back */
    card_trial(TRIAL_PENDING, 0, 1);
    fault_set(0, 'r', TRIAL_PATH_NEW, TRIAL_PATH_CXI, 0);
    (void)boot();
    expect("C26 one failed R5 rename recovers in the same boot: ROLLED_BACK, cxi = old", g_t.state == TRIAL_ROLLED_BACK && content_is(TRIAL_PATH_CXI, k_old));
}

/* ---- C27: the record is never lost or read as absent ---- */
static void test_c27_record_kept(void)
{
    TrialRecord r;
    /* only a whole temp, the adopting rename fails once: it is used from RAM, then adopted by the count write */
    card_trial(TRIAL_APPLIED, 0, 0);
    (void)plat_fs_delete(TRIAL_PATH_REC);
    put_rec_at(TRIAL_PATH_REC_TMP, TRIAL_APPLIED, 0, 0);
    fault_set(0, 'r', TRIAL_PATH_REC_TMP, TRIAL_PATH_REC, 0);
    (void)boot();
    expect("C27 a whole temp whose adopting rename fails once: the trial goes on (PENDING, boots 1), the record is on the card",
           g_t.state == TRIAL_PENDING && rec_read_back(&r) && r.boots == 1 && !has(TRIAL_PATH_REC_TMP));
    /* the rename fails every time: the temp is kept, the record used from RAM, no trial dropped */
    card_trial(TRIAL_APPLIED, 0, 0);
    (void)plat_fs_delete(TRIAL_PATH_REC);
    put_rec_at(TRIAL_PATH_REC_TMP, TRIAL_APPLIED, 0, 0);
    fault_set(0, 'r', TRIAL_PATH_REC_TMP, TRIAL_PATH_REC, 0);
    g_fault[0].sticky = 1;
    (void)boot();
    expect("C27 a whole temp whose adopting rename fails every time is kept and used from RAM (not NONE, not deleted)",
           has(TRIAL_PATH_REC_TMP) && g_t.have_rec && g_t.trial_open && g_t.state != TRIAL_NONE && content_is(TRIAL_PATH_CXI, k_new) && content_is(TRIAL_PATH_BAK, k_old));
    /* a read error on the record is damaged (STUCK 7), never "no record" */
    card_trial(TRIAL_APPLIED, 0, 0);
    fault_set(0, 'q', TRIAL_PATH_REC, NULL, 0);
    (void)boot();
    expect("C27 a read error on the record: STUCK 7, record kept, nothing touched", g_t.state == TRIAL_STUCK && g_t.stuck == TRIAL_STUCK_RECORD_DAMAGED &&
                                                                                  has(TRIAL_PATH_REC) && g_mut == 0 && g_mod_renames == 0 && g_reboots == 0);
    /* a read error on the temp with the record missing is damaged too, and the temp is not deleted */
    card_trial(TRIAL_APPLIED, 0, 0);
    (void)plat_fs_delete(TRIAL_PATH_REC);
    put_rec_at(TRIAL_PATH_REC_TMP, TRIAL_APPLIED, 0, 0);
    fault_set(0, 'q', TRIAL_PATH_REC_TMP, NULL, 0);
    (void)boot();
    expect("C27 a read error on the temp (record missing): STUCK 7, the temp is not deleted", g_t.state == TRIAL_STUCK && g_t.stuck == TRIAL_STUCK_RECORD_DAMAGED &&
                                                                                           has(TRIAL_PATH_REC_TMP) && g_mod_renames == 0);
    /* the last rename of a write failed (record deleted, only the temp left); the next write must not delete the only copy first */
    card_trial(TRIAL_APPLIED, 0, 0);
    fault_set(0, 'r', TRIAL_PATH_REC_TMP, TRIAL_PATH_REC, 0);
    (void)boot();
    expect("C27 setup: the count write's last rename failed: STUCK 1, only the temp is left", g_t.state == TRIAL_STUCK && g_t.stuck == TRIAL_STUCK_COUNT_WRITE &&
                                                                                           !has(TRIAL_PATH_REC) && has(TRIAL_PATH_REC_TMP));
    fault_set(0, 'r', TRIAL_PATH_REC_TMP, TRIAL_PATH_REC, 0); /* the temp cannot be moved into place any more */
    g_fault[0].sticky = 1;
    /* AU3fix M1: the refused write no longer leaves the console on the new build: the renames need no new file */
    expect("C27 the next record write fails: no reset asked, the old build is put back (M1)",
           trial_page_go_back(&g_t, T0) == TRIAL_ACT_NONE && g_t.state == TRIAL_ROLLED_BACK && content_is(TRIAL_PATH_CXI, k_old));
    {
        uint8_t b[TRIAL_REC_MAX + 1u];
        size_t n = 0;
        int whole = (plat_mem_get(TRIAL_PATH_REC, b, sizeof b, &n) && trial_rec_parse(b, n, &r) == 0) ||
                    (plat_mem_get(TRIAL_PATH_REC_TMP, b, sizeof b, &n) && trial_rec_parse(b, n, &r) == 0);
        expect("C27 the only copy of the record is not deleted before the new one is written", whole);
    }
    faults_clear();
    card_trial(TRIAL_APPLIED, 0, 0);
    fault_set(0, 'r', TRIAL_PATH_REC_TMP, TRIAL_PATH_REC, 0);
    (void)boot();
    faults_clear();
    expect("C27 and the write after that works: go back, verdict page on the card", trial_page_go_back(&g_t, T0) == TRIAL_ACT_REBOOT_ASK && rec_read_back(&r) &&
                                                                                    r.verdict == TRIAL_VERDICT_PAGE && !has(TRIAL_PATH_REC_TMP));
}

static void test_c27_rec_drop_cut(void)
{
    uint8_t s4[4];
    long k;
    int ok = 1;
    memcpy(s4, g_sha_new, 4u);
    for (k = 0; k < 4; k++) { /* a cut inside rec_drop with a leftover whole temp beside the record */
        trial_boot_pending();
        put_rec_at(TRIAL_PATH_REC_TMP, TRIAL_PENDING, 0, 1);
        g_mut = 0;
        g_cut = k;
        (void)trial_commit(&g_t, s4);
        power_back();
        if (has(TRIAL_PATH_REC_TMP) && !has(TRIAL_PATH_REC)) { /* an ended trial would be adopted back from the temp */
            printf("  C27 rec_drop cut after %ld changing calls left a temp with no record\n", k);
            ok = 0;
        }
    }
    expect("C27 a cut at every point inside rec_drop never leaves a temp without its record", ok);
}

/* ---- C28: page actions ---- */
static void test_c28_page(void)
{
    TrialRecord r;
    uint8_t zero[32];
    memset(zero, 0, sizeof zero);
    card_apply();
    expect("C28 setup: apply done, state APPLIED", do_apply() == TRIAL_R_OK && g_t.state == TRIAL_APPLIED);
    expect("C28 keep in APPLIED is refused, the record is kept", trial_page_keep(&g_t) != TRIAL_R_OK && has(TRIAL_PATH_REC) && g_t.state == TRIAL_APPLIED);
    trial_boot_pending();
    plat_mem_put(TRIAL_PATH_CXI, "NOT THE RUNNING MODULE", 22u);
    expect("C28 keep is refused when rosalina.cxi does not hash to the running module's sha", trial_page_keep(&g_t) != TRIAL_R_OK && has(TRIAL_PATH_REC));
    trial_boot_pending();
    expect("C28 keep in PENDING with rosalina.cxi = the running module: kept, record gone", trial_page_keep(&g_t) == TRIAL_R_OK && !has(TRIAL_PATH_REC) &&
                                                                                           g_t.result == TRIAL_RES_KEPT_BY_PAGE);
    /* go back from ESCAPED (the real X of sitting row H7) */
    card_trial(TRIAL_PENDING, 0, 1);
    (void)boot_ex(1, 1);
    expect("C28 setup: L+Y with a record is ESCAPED", g_t.state == TRIAL_ESCAPED && g_t.have_rec);
    expect("C28 go back from ESCAPED: one reboot ask, verdict page written", trial_page_go_back(&g_t, T0 + 1000u) == TRIAL_ACT_REBOOT_ASK && rec_read_back(&r) &&
                                                                             r.verdict == TRIAL_VERDICT_PAGE && r.state == TRIAL_ROLLBACK_OWED);
    expect("C28 the tick right after go back asks nothing", trial_deadline_step(&g_t, T0 + 1000u) == TRIAL_ACT_NONE);
    expect("C28 and nothing at +29.999 s", trial_deadline_step(&g_t, T0 + 1000u + 29999u) == TRIAL_ACT_NONE);
    expect("C28 and the retry at +30 s", trial_deadline_step(&g_t, T0 + 1000u + 30000u) == TRIAL_ACT_REBOOT_ASK);
    /* the same from PENDING */
    trial_boot_pending();
    expect("C28 go back from PENDING, then no second ask within 30 s", trial_page_go_back(&g_t, T0 + 5000u) == TRIAL_ACT_REBOOT_ASK &&
                                                                         trial_deadline_step(&g_t, T0 + 5000u + 100u) == TRIAL_ACT_NONE);
    (void)zero;
}

/* ---- C29: state and result words ---- */
static int cut_after_a5(void)
{
    long n;
    TrialRecord r;
    for (n = 0; n < 40; n++) {
        card_apply();
        g_cut = n;
        (void)do_apply();
        if (!g_dead) {
            return 0;
        }
        power_back();
        if (content_is(TRIAL_PATH_CXI, k_new) && rec_read_back(&r) && r.state == TRIAL_APPLYING) {
            return 1;
        }
    }
    return 0;
}

static void test_c29_words(void)
{
    TrialRecord r;
    long m;
    int seen = 0, bad = 0;
    uint8_t zero[32];
    uint8_t st[TRIAL_STATUS_LEN];
    memset(zero, 0, sizeof zero);
    expect("C29 setup: a cut after A5 leaves the new module with a record in APPLYING", cut_after_a5());
    (void)boot();
    expect("C29 a cut after A5, then boot 1: the card says PENDING, boots 1 (not APPLYING)", g_t.state == TRIAL_PENDING && rec_read_back(&r) && r.state == TRIAL_PENDING && r.boots == 1);
    card_trial(TRIAL_PENDING, 0, 1);
    g_cut = 4; /* the count write of a rollback boot */
    (void)boot();
    power_back();
    expect("C29 the count write of a rollback boot says ROLLBACK_OWED, boots 2", rec_read_back(&r) && r.state == TRIAL_ROLLBACK_OWED && r.boots == 2);
    /* a cut between R5 and R6 after a cut-after-A5 apply: a real rollback, not "apply not done" */
    for (m = 0; m < 40; m++) {
        if (!cut_after_a5()) {
            bad++;
            break;
        }
        (void)boot(); /* trial boot 1 */
        power_back();
        g_cut = m;
        (void)boot(); /* the rollback boot, cut at m */
        if (!g_dead) {
            break;
        }
        power_back();
        if (content_is(TRIAL_PATH_CXI, k_old) && has(TRIAL_PATH_REC)) { /* the cut fell between R5 and R6 */
            seen++;
            (void)boot();
            if (g_t.result != TRIAL_RES_RB_BOOTS) {
                bad++;
            }
        }
    }
    expect("C29 a cut between R5 and R6 reads 'rolled back (boots)', never 'apply not done'", seen >= 1 && bad == 0);
    /* STUCK and ESCAPED carry the card's boots */
    card_trial(TRIAL_PENDING, 0, 1);
    (void)plat_fs_delete(TRIAL_PATH_BAK);
    (void)boot();
    expect("C29 STUCK (no good copy) shows the record's boots", g_t.state == TRIAL_STUCK && g_t.boots == 1);
    card_trial(TRIAL_PENDING, 0, 1);
    (void)boot_ex(1, 1);
    expect("C29 ESCAPED shows the card's boots", g_t.state == TRIAL_ESCAPED && g_t.boots == 1);
    /* L+Y with no record: NONE, flag still set */
    world_reset();
    put(TRIAL_PATH_CXI, k_new);
    (void)boot_ex(1, 1);
    trial_status_fill(&g_t, T0, 1, 0, 0, st);
    expect("C29 L+Y with no record: NONE, no write, and STATUS flag bit 1 still set", g_t.state == TRIAL_NONE && g_mut == 0 && (st[16] & 2u) != 0 && st[0] == TRIAL_NONE);
    /* the zero-hash check runs before the L+Y branch */
    card_trial(TRIAL_PENDING, 0, 1);
    trial_init(&g_t);
    (void)trial_early_check(&g_t, zero, 1, 1, 1, T0);
    expect("C29 L+Y with an all-zero self hash: self_ok is 0 (the check is above the L+Y branch)", g_t.self_ok == 0);
    /* a stage equal to the running module is refused at step 1 */
    card_apply();
    put(TRIAL_PATH_NEW, k_old);
    trial_init(&g_t);
    (void)trial_early_check(&g_t, g_sha_old, 1, 0, 1, T0);
    g_mut = 0;
    expect("C29 a stage equal to the running module: IO step 1, nothing written", trial_apply(&g_t, g_sha_old, 10, 10) == TRIAL_R_IO && g_t.fail_step == 1 && g_mut == 0 &&
                                                                              content_is(TRIAL_PATH_CXI, k_old));
}

/* ---- A7: one lock per public call ---- */
#define LOCKED(name, setup, call)                                                                                                         \
    do {                                                                                                                                  \
        int t0_;                                                                                                                          \
        setup;                                                                                                                            \
        t0_ = g_lock_takes;                                                                                                               \
        g_lock_max = 0;                                                                                                                   \
        call;                                                                                                                             \
        expect("A7 " name " takes the trial lock once, never nested", g_lock_takes - t0_ == 1 && g_lock_max == 1 && g_lock_depth == 0); \
    } while (0)

static void test_a7_locks(void)
{
    uint8_t s4[4];
    uint8_t st[TRIAL_STATUS_LEN];
    uint8_t self[32];
    memcpy(s4, g_sha_new, 4u);
    LOCKED("trial_early_check", (void)0, (void)boot());
    LOCKED("trial_apply", (card_apply(), trial_init(&g_t), (void)trial_early_check(&g_t, g_sha_old, 1, 0, 1, T0)), (void)trial_apply(&g_t, g_sha_new, 11, 10));
    LOCKED("trial_commit", trial_boot_pending(), (void)trial_commit(&g_t, s4));
    LOCKED("trial_set_ready", trial_boot_pending(), trial_set_ready(&g_t, T0 + 1u));
    LOCKED("trial_deadline_ms", trial_boot_pending(), (void)trial_deadline_ms(&g_t));
    LOCKED("trial_deadline_step", trial_boot_pending(), (void)trial_deadline_step(&g_t, T0 + 400000u));
    LOCKED("trial_page_keep", trial_boot_pending(), (void)trial_page_keep(&g_t));
    LOCKED("trial_page_go_back", trial_boot_pending(), (void)trial_page_go_back(&g_t, T0));
    LOCKED("trial_status_fill", trial_boot_pending(), trial_status_fill(&g_t, T0 + 10u, 1, 0, 0, st));
    LOCKED("trial_is_open", trial_boot_pending(), (void)trial_is_open(&g_t));
    expect("A7 trial_is_open answers 1 with a record, 0 without", trial_is_open(&g_t) == 1 && (world_reset(), put(TRIAL_PATH_CXI, k_new), (void)boot(), trial_is_open(&g_t) == 0));
    /* trial_apply reads self_ok under the lock: a refusal for a zero self hash also takes it once */
    card_apply();
    g_require_lock = 0;
    (void)a_hash(NULL, TRIAL_PATH_CXI, self);
    g_require_lock = 1;
    trial_init(&g_t);
    (void)trial_early_check(&g_t, self, 0, 0, 1, T0);
    {
        int t0 = g_lock_takes;
        expect("A7 trial_apply with a failed self hash: KEY_MISMATCH, the lock taken once", trial_apply(&g_t, g_sha_new, 11, 10) == TRIAL_R_KEY_MISMATCH && g_lock_takes - t0 == 1);
    }
}

/* ---- A8 / C16: a cut inside a rename leaves two names on one content ---- */
static void test_a8_cut_inside_rename(void)
{
    static const RenCase cases[] = {
        {"apply A4 cxi->bak", TRIAL_PATH_CXI, TRIAL_PATH_BAK, 0},
        {"apply A5 new->cxi", TRIAL_PATH_NEW, TRIAL_PATH_CXI, 0},
        {"apply undo cxi->new", TRIAL_PATH_CXI, TRIAL_PATH_NEW, 1},
        {"apply undo bak->cxi", TRIAL_PATH_BAK, TRIAL_PATH_CXI, 1},
        {"rollback R3 bak->new", TRIAL_PATH_BAK, TRIAL_PATH_NEW, 2},
        {"rollback R4 cxi->bad", TRIAL_PATH_CXI, TRIAL_PATH_BAD, 2},
        {"rollback R5 new->cxi", TRIAL_PATH_NEW, TRIAL_PATH_CXI, 2},
    };
    unsigned i;
    int all = 1;
    for (i = 0; i < sizeof cases / sizeof cases[0]; i++) {
        const RenCase *c = &cases[i];
        int cut_happened, both_names, ok;
        if (c->undo == 2) {
            card_trial(TRIAL_PENDING, 0, 1);
            fault_set(0, 'c', c->from, c->to, 0);
            (void)boot();
        } else {
            card_apply();
            fault_set(0, 'c', c->from, c->to, 0);
            if (c->undo == 1) {
                fault_set(1, 'r', TRIAL_PATH_REC_TMP, TRIAL_PATH_REC, 1); /* the undo runs */
            }
            (void)do_apply();
        }
        cut_happened = g_dead;
        power_back();
        both_names = has(c->from) && has(c->to);
        g_mod_deletes = 0;
        (void)boot();
        ok = cut_happened && both_names && g_mod_deletes == 0 && has(TRIAL_PATH_CXI) && cxi_is_a_build() && builds_on_card();
        if (!ok) {
            printf("  A8 scenario failed: %s (cut %d, both names %d, deletes %d, cxi %s)\n", c->name, cut_happened, both_names, g_mod_deletes,
                   has(TRIAL_PATH_CXI) ? "there" : "MISSING");
            all = 0;
        }
    }
    expect("A8 a cut inside every rename of apply, its undo and rollback: no name deleted by the next boot, rosalina.cxi there, both builds kept", all);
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
    test_au3fix_m1_refused_writes();
    test_au3fix_m6_status();
    test_c13_ceiling();
    test_c14_readback();
    test_c24_r5();
    test_c25_reset_not_taken();
    test_c16_duplicates();
    test_c18_no_journal();
    test_c20_retry();
    test_c21_apply_undo();
    test_c26_apply_renames();
    test_c30_f1_unreadable_is_not_there();
    test_c30_f2_temp_read_back();
    test_c30_f3_delete_that_worked();
    test_c30_f4_one_bak_read_error();
    test_c30_f5_go_back_needs_a_boot_file();
    test_c30_f6_a_rename_that_did_nothing();
    test_c30_one_off_undo_failure();
    test_c31_result_digit();
    test_c26_rollback_renames();
    test_c27_record_kept();
    test_c27_rec_drop_cut();
    test_c28_page();
    test_c29_words();
    test_a7_locks();
    test_a8_cut_inside_rename();
    expect("no card call ran outside the trial lock; the lock is balanced", g_unlocked_fs == 0 && g_lock_depth == 0);
    if (g_failed != 0) {
        printf("%d FAILED\n", g_failed);
        return 1;
    }
    printf("test_trial: all ok\n");
    return 0;
}
