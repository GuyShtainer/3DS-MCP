/* SPDX-License-Identifier: GPL-3.0-or-later
 * Host test: the fault walk over the trial pair (src/core/trial.c), AU1c step 2 (review AU1b-RECHECK question 1).
 *
 * A model card of seven files sits behind the TrialFs_* functions. Every file call of five stories (a crash, the timer, a commit,
 * a keep, a go back) is given every fault that fits it: fails; works and reports an error; says OK and did nothing; leaves wrong
 * or half-written data; a power cut before, during or after; a card that stops taking writes (K); a read error once (Q) or for
 * the rest of the boot (U); a file damaged by its own rename (X). All single faults, then pairs of faults, on three start cards.
 * The power cut is a flag: from then on every card call fails and changes nothing, and the next boot starts from that card.
 *
 * It prints counts per outcome (distinct fault orders: an outcome with the call and the fault that made it) and fails when:
 *  - a boot file is missing, with no power cut and a card that still takes writes;
 *  - a damaged module sits in place as the boot file, when no rename damaged a file;
 *  - an N run (the new build, in trial) ends with no record after one fault.
 * The other counts of the review's table are pinned as "at most". Without arguments it walks all singles and all pairs.
 * With the argument "quick" it walks the singles and the pairs of the crash story only.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/trial.h"

enum { MOD_O = 1, MOD_N = 2, MOD_P = 3, MOD_Q = 4, MOD_M3 = 5, MOD_BAD = 99 };
enum { F_CXI, F_BAK, F_NEW, F_BAD, F_REC, F_TMP, F_RES, NFILE };
enum { S_CRASH, S_TIMER, S_COMMIT, S_KEEP, S_BACK, NSTORY };
#define NSTART 3        /* start cards walked with faults: .bak = older, .bak and .bad, no .bak */
#define NSTART_ALL 5    /* the fault-free runs add .bak = the running module (F12) and a rotting .bak */
#define MAXCALL 300
#define MAXBOOT 9
#define NKIND 12
#define CLS_LEN 56
#define KEY_LEN 200
#define MAXKEYS 20000
/* AU3FIX M1: 94, was 80. With a card that refuses new files from boot 2, the rollback now runs uncounted and "Go back" works
 * without a new record; the two-fault orders that this opens end with no rosalina.cxi, and Luma's built-in Rosalina starts
 * (hand repair), where before a bad build started for ever. Measured: pairs 92 (unchanged 78, part 1 88, both parts 92, as the
 * review's two-fault table) plus 2 single faults = 94; the old limit 80 was 78 pairs + 2 singles. */
#define MAX_NOBOOT_WRITES_STOPPED 94
#define MAX_NO_RECORD_TWO_FAULTS 39  /* review table, with F1-F6: a record rename that lies, then a second fault */

static const char *const k_path[NFILE] = {TRIAL_PATH_CXI, TRIAL_PATH_BAK, TRIAL_PATH_NEW, TRIAL_PATH_BAD, TRIAL_PATH_REC, TRIAL_PATH_REC_TMP, TRIAL_PATH_RESULT};
static const char *const k_name[NFILE] = {"cxi", "bak", "new", "bad", "rec", "tmp", "res"};
static const char *const k_story[NSTORY] = {"crash", "timer", "commit", "keep", "back"};
static const char k_kinds[NKIND + 1] = "FUQLGPSTcCKX";

typedef struct {
    int there;
    int mod;
    size_t len;
    uint8_t d[96];
} File;

typedef struct {
    int at;       /* index of the card call that gets the fault */
    char kind;
    int hit;
    int valid;    /* the kind fits the call it hit */
    char desc[64];
} Fault;

typedef struct {
    char key[KEY_LEN];
    int n;
} Group;

typedef struct {
    Group g[MAXKEYS];
    int count;
    int overflow;
} Groups;

static File g_fs[NFILE];
static int g_calls;
static int g_last_calls;
static Fault g_fault[2];
static int g_nfault;
static int g_dead;
static int g_sticky_w;
static int g_sticky_r[NFILE];
static const char *g_phase = "?";
static Trial g_t;
static int g_kept;
static int g_applied;
static int g_refuse_from = -1; /* W8: from this boot index on TrialFs_Write refuses (the card takes no new file); renames and deletes work */
static int g_refuse_now;
static int g_n_boots;          /* boots of the new module in this run */
static char g_single[3][NSTORY][MAXCALL][NKIND][CLS_LEN];

/* ---- the model card ---- */

static int file_of(const char *p)
{
    int i;
    for (i = 0; i < NFILE; i++) {
        if (strcmp(p, k_path[i]) == 0) {
            return i;
        }
    }
    printf("unknown path %s\n", p);
    exit(3);
}

/* the kinds that fit a call: a hash or read can fail, be lost for good (U) or lie (Q); a rename can damage a module (X) */
static const char *kinds_of(char op, int mod_file)
{
    switch (op) {
    case 'H':
    case 'R':
        return "FUQ";
    case 'W':
        return "FLGPcCTK";
    case 'N':
        return mod_file ? "FLScCKX" : "FLScCK";
    case 'D':
        return "FLScCK";
    default:
        return "F";
    }
}

static void fault_hit(int i, char op, int a, int b, char kind)
{
    Fault *f = &g_fault[i];
    f->hit = 1;
    f->valid = strchr(kinds_of(op, a >= 0 && a <= F_BAD), kind) != NULL;
    (void)snprintf(f->desc, sizeof f->desc, "%s:%c(%s%s%s):%c", g_phase, op, a >= 0 ? k_name[a] : "", b >= 0 ? ">" : "", b >= 0 ? k_name[b] : "", kind);
}

/* what a call must do: 0 nothing special, else the fault kind in force. A dead card fails every call. */
static char pre(char op, int a, int b)
{
    char k = 0;
    int me = g_calls++;
    int i;
    if (g_dead) {
        return 'F';
    }
    for (i = 0; i < g_nfault; i++) {
        if (g_fault[i].at == me && !g_fault[i].hit) {
            k = g_fault[i].kind;
            fault_hit(i, op, a, b, k);
        }
    }
    if (k == 'K') {
        g_sticky_w = 1;
    }
    if (k == 'U' && a >= 0) {
        g_sticky_r[a] = 1;
    }
    if ((op == 'H' || op == 'R') && a >= 0 && g_sticky_r[a]) {
        return 'F';
    }
    if ((op == 'W' || op == 'N' || op == 'D') && g_sticky_w) {
        return 'F';
    }
    if (k == 'c') {
        g_dead = 1;
        return 'F';
    }
    return k;
}

int TrialFs_Hash(const char *p, uint8_t out[32])
{
    int a = file_of(p);
    char k = pre('H', a, -1);
    if (k == 'F') {
        return TRIAL_FS_ERR;
    }
    if (!g_fs[a].there) {
        return TRIAL_FS_NOENT;
    }
    memset(out, k == 'Q' ? 77 : g_fs[a].mod, 32u);
    return TRIAL_FS_OK;
}

int TrialFs_Read(const char *p, uint8_t *buf, size_t cap, size_t *len)
{
    int a = file_of(p);
    char k = pre('R', a, -1);
    if (k == 'F') {
        return TRIAL_FS_ERR;
    }
    if (!g_fs[a].there) {
        return TRIAL_FS_NOENT;
    }
    if (g_fs[a].len > cap) {
        return TRIAL_FS_ERR;
    }
    memcpy(buf, g_fs[a].d, g_fs[a].len);
    *len = g_fs[a].len;
    if (k == 'Q') {
        buf[20] ^= 1u;
    }
    return TRIAL_FS_OK;
}

int TrialFs_Write(const char *p, const uint8_t *d, size_t n)
{
    int a = file_of(p);
    char k = pre('W', a, -1);
    if (n > sizeof g_fs[a].d) {
        printf("record too long for the model card\n");
        exit(4);
    }
    if (k == 'F' || g_fs[a].there || g_refuse_now) {
        return TRIAL_FS_ERR;
    }
    g_fs[a].there = 1;
    g_fs[a].len = n;
    memcpy(g_fs[a].d, d, n);
    if (k == 'G') {
        g_fs[a].d[20] ^= 0x40u;
    }
    if (k == 'T' || k == 'P') {
        g_fs[a].len = n / 2u;
    }
    if (k == 'T' || k == 'C') {
        g_dead = 1;
    }
    return (k == 'L' || k == 'P') ? TRIAL_FS_ERR : TRIAL_FS_OK;
}

int TrialFs_Rename(const char *from, const char *to)
{
    int a = file_of(from);
    int b = file_of(to);
    char k = pre('N', a, b);
    if (k == 'F') {
        return TRIAL_FS_ERR;
    }
    if (k == 'S') {
        return TRIAL_FS_OK;
    }
    if (!g_fs[a].there) {
        return TRIAL_FS_NOENT;
    }
    if (g_fs[b].there) {
        return TRIAL_FS_ERR;
    }
    g_fs[b] = g_fs[a];
    if (k == 'X') {
        g_fs[b].mod = MOD_BAD;
    }
    memset(&g_fs[a], 0, sizeof g_fs[a]);
    if (k == 'C') {
        g_dead = 1;
    }
    return k == 'L' ? TRIAL_FS_ERR : TRIAL_FS_OK;
}

int TrialFs_Del(const char *p)
{
    int a = file_of(p);
    char k = pre('D', a, -1);
    int was;
    if (k == 'F') {
        return TRIAL_FS_ERR;
    }
    if (k == 'S') {
        return TRIAL_FS_OK;
    }
    was = g_fs[a].there;
    memset(&g_fs[a], 0, sizeof g_fs[a]);
    if (k == 'C') {
        g_dead = 1;
    }
    if (k == 'L') {
        return TRIAL_FS_ERR;
    }
    return was ? TRIAL_FS_OK : TRIAL_FS_NOENT;
}

int TrialFs_Reboot(void)
{
    return pre('B', -1, -1) == 'F' ? 0 : 1;
}

void TrialFs_MarkerDrop(void)
{
}

void TrialFs_Lock(void)
{
}

void TrialFs_Unlock(void)
{
}

/* ---- one run of one story on one start card ---- */

static void sha_of(uint8_t *out, int mod)
{
    memset(out, mod, 32u);
}

static int good_anywhere(void)
{
    int i;
    for (i = 0; i <= F_BAD; i++) {
        if (g_fs[i].there && (g_fs[i].mod == MOD_O || g_fs[i].mod == MOD_N)) {
            return 1;
        }
    }
    return 0;
}

static void start_card(int start)
{
    memset(g_fs, 0, sizeof g_fs);
    g_fs[F_CXI].there = 1;
    g_fs[F_CXI].mod = MOD_O;
    g_fs[F_NEW].there = 1;
    g_fs[F_NEW].mod = MOD_N;
    if (start == 0 || start == 1) {
        g_fs[F_BAK].there = 1;
        g_fs[F_BAK].mod = MOD_P;
    }
    if (start == 1) {
        g_fs[F_BAD].there = 1;
        g_fs[F_BAD].mod = MOD_Q;
    }
    if (start == 4) {
        g_fs[F_BAK].there = 1;
        g_fs[F_BAK].mod = MOD_O;
    }
}

/* the story's action in a boot of the new build while the trial is open (STUCK retries too) */
static void story_act(int story)
{
    uint8_t q[4] = {MOD_N, MOD_N, MOD_N, MOD_N};
    TrialReply r;
    if (story == S_TIMER) {
        g_phase = "timer";
        (void)trial_deadline_step(&g_t, 400000u);
    } else if (story == S_COMMIT) {
        g_phase = "commit";
        if (g_t.state == TRIAL_PENDING) {
            g_kept = 1;
            r = trial_commit(&g_t, q);
            g_kept = (r == TRIAL_R_OK || r == TRIAL_R_IO);
        }
    } else if (story == S_KEEP) {
        g_phase = "keep";
        g_kept = 1;
        r = trial_page_keep(&g_t);
        g_kept = (r == TRIAL_R_OK || r == TRIAL_R_IO);
    } else if (story == S_BACK) {
        g_phase = "back";
        (void)trial_page_go_back(&g_t, 2000u);
    }
}

/* One boot. Returns 0 to go on, 1 when the run ends (cls says why, or stays empty). */
static int boot_once(int story, int start, int nboot, char *cls)
{
    int self;
    uint8_t s[32];
    TrialAction a;
    g_sticky_w = 0;
    g_refuse_now = g_refuse_from >= 0 && nboot >= g_refuse_from;
    memset(g_sticky_r, 0, sizeof g_sticky_r);
    if (!g_fs[F_CXI].there) {
        (void)snprintf(cls, CLS_LEN, "NOBOOT%s", good_anywhere() ? "" : "-nogood");
        return 1;
    }
    self = g_fs[F_CXI].mod;
    if (self != MOD_O && self != MOD_N) {
        (void)snprintf(cls, CLS_LEN, "DAMAGED-BOOT");
        return 1;
    }
    if (start == 3 && nboot == 2 && g_fs[F_BAK].there && g_fs[F_BAK].mod == MOD_O) {
        g_fs[F_BAK].mod = MOD_BAD; /* the good copy rots after the first trial boot */
    }
    trial_init(&g_t);
    sha_of(s, self);
    g_n_boots += self == MOD_N;
    g_phase = self == MOD_O ? "bootO" : "bootN";
    a = trial_early_check(&g_t, s, 1, 0, 1, 1000u);
    if (g_dead || a == TRIAL_ACT_REBOOTED) {
        g_dead = 0;
        return 0;
    }
    if (self == MOD_N && !g_kept && a != TRIAL_ACT_PENDING && g_fs[F_CXI].there && g_fs[F_CXI].mod == MOD_N && cls[0] == 0) {
        (void)snprintf(cls, CLS_LEN, "UNTRIED st=%d why=%d rec=%s", g_t.state, g_t.stuck, g_t.trial_open ? "yes" : "NO");
    }
    if (self == MOD_O && !g_applied) {
        uint8_t n[32];
        g_applied = 1;
        g_phase = "apply";
        sha_of(n, MOD_N);
        if (nboot == 0) {
            (void)trial_apply(&g_t, n, 20u, 10u);
        }
    } else if (self == MOD_O) {
        return g_t.trial_open == 0 && nboot >= 3;
    } else if (g_kept) {
        return 1;
    } else if (g_t.state == TRIAL_PENDING || g_t.state == TRIAL_STUCK) {
        story_act(story);
    }
    g_dead = 0;
    return 0;
}

/* can a later update still be applied after two clean boots? */
static void probe_later(char *cls)
{
    uint8_t s[32];
    uint8_t n[32];
    TrialReply r;
    int i;
    int saved = g_nfault;
    g_nfault = 0;
    g_sticky_w = 0;
    memset(g_sticky_r, 0, sizeof g_sticky_r);
    for (i = 0; i < 2; i++) {
        uint8_t q[4] = {MOD_N, MOD_N, MOD_N, MOD_N};
        trial_init(&g_t);
        sha_of(s, g_fs[F_CXI].mod);
        g_phase = "later";
        (void)trial_early_check(&g_t, s, 1, 0, 1, 1000u);
        if (g_t.state == TRIAL_PENDING) {
            (void)trial_commit(&g_t, q);
        }
    }
    g_fs[F_NEW].there = 1;
    g_fs[F_NEW].mod = MOD_M3;
    sha_of(n, MOD_M3);
    r = trial_apply(&g_t, n, 30u, 20u);
    if (r != TRIAL_R_OK) {
        (void)snprintf(cls, CLS_LEN, "BLOCKED reply=%d st=%d why=%d step=%d", (int)r, g_t.state, g_t.stuck, g_t.fail_step);
    }
    g_nfault = saved;
}

/* cls = "" when the run ended well */
static void run(int story, int start, char *cls, int probe)
{
    int nboot;
    int i;
    memset(g_fs, 0, sizeof g_fs);
    g_calls = 0;
    g_kept = 0;
    g_applied = 0;
    g_n_boots = 0;
    g_dead = 0;
    cls[0] = 0;
    for (i = 0; i < g_nfault; i++) {
        g_fault[i].hit = 0;
        g_fault[i].valid = 0;
        g_fault[i].desc[0] = 0;
    }
    start_card(start);
    for (nboot = 0; nboot < MAXBOOT; nboot++) {
        if (boot_once(story, start, nboot, cls) != 0) {
            if (cls[0] != 0) {
                return;
            }
            break;
        }
    }
    g_last_calls = g_calls;
    if (probe && cls[0] == 0 && g_fs[F_CXI].there) {
        probe_later(cls);
    }
}

/* ---- the groups ---- */

static void add(Groups *gs, const char *key)
{
    int i;
    for (i = 0; i < gs->count; i++) {
        if (strcmp(gs->g[i].key, key) == 0) {
            gs->g[i].n++;
            return;
        }
    }
    if (gs->count >= MAXKEYS) {
        gs->overflow = 1;
        return;
    }
    (void)snprintf(gs->g[gs->count].key, KEY_LEN, "%s", key);
    gs->g[gs->count].n = 1;
    gs->count++;
}

/* a fault kind c or C (a power cut) in the key's call part: "...:c" or "...:C" followed by a space or the end */
static int key_has_cut(const char *key)
{
    const char *p = key;
    while ((p = strchr(p, ':')) != NULL) {
        if ((p[1] == 'c' || p[1] == 'C') && (p[2] == ' ' || p[2] == 0)) {
            return 1;
        }
        p++;
    }
    return 0;
}

static int key_has_kind(const char *key, char kind)
{
    const char *p = key;
    while ((p = strchr(p, ':')) != NULL) {
        if (p[1] == kind && (p[2] == ' ' || p[2] == 0)) {
            return 1;
        }
        p++;
    }
    return 0;
}

typedef struct {
    int noboot_writes;   /* no boot file, no cut, the card still takes writes */
    int noboot_stopped;  /* no boot file, no cut, the card stopped taking writes (K) */
    int noboot_cut;
    int damaged_plain;   /* a damaged module in place, no rename damaged a file */
    int damaged_x;
    int norecord;        /* an N run with no record */
    int untried_other;
    int blocked;
} Counts;

static void count_groups(const Groups *gs, Counts *c)
{
    int i;
    memset(c, 0, sizeof *c);
    for (i = 0; i < gs->count; i++) {
        const char *k = gs->g[i].key;
        if (strncmp(k, "NOBOOT", 6) == 0) {
            if (key_has_cut(k)) {
                c->noboot_cut++;
            } else if (key_has_kind(k, 'K')) {
                c->noboot_stopped++;
            } else {
                c->noboot_writes++;
            }
        } else if (strncmp(k, "DAMAGED", 7) == 0) {
            if (key_has_kind(k, 'X')) {
                c->damaged_x++;
            } else {
                c->damaged_plain++;
            }
        } else if (strstr(k, "rec=NO") != NULL) {
            c->norecord++;
        } else if (strncmp(k, "UNTRIED", 7) == 0) {
            c->untried_other++;
        } else if (strncmp(k, "BLOCKED", 7) == 0) {
            c->blocked++;
        }
    }
}

static void print_counts(const char *title, const Groups *gs, const Counts *c)
{
    printf("%s: %d outcome groups%s\n", title, gs->count, gs->overflow ? " (TABLE FULL)" : "");
    printf("  no boot file, no power cut, card still takes writes : %d\n", c->noboot_writes);
    printf("  no boot file, no power cut, card stopped writes (K) : %d\n", c->noboot_stopped);
    printf("  no boot file after a power cut (accepted gaps)      : %d\n", c->noboot_cut);
    printf("  damaged module in place, no rename damaged a file   : %d\n", c->damaged_plain);
    printf("  damaged module in place, a rename damaged a file    : %d\n", c->damaged_x);
    printf("  N run with no record at all                         : %d\n", c->norecord);
    printf("  N run untried, a record kept                        : %d\n", c->untried_other);
    printf("  a later update blocked                              : %d\n", c->blocked);
}

/* ---- the walk ---- */

static void note(Groups *gs, const char *cls, int nf)
{
    char key[KEY_LEN];
    int i;
    int n = snprintf(key, sizeof key, "%s | ", cls);
    for (i = 0; i < nf && n > 0 && (size_t)n < sizeof key; i++) {
        n += snprintf(key + n, sizeof key - (size_t)n, "%s%s", i > 0 ? " + " : "", g_fault[i].desc);
    }
    add(gs, key);
}

static void walk_nofault(Groups *gs, int *bad_start)
{
    int start;
    int story;
    char cls[CLS_LEN];
    for (start = 0; start < NSTART_ALL; start++) {
        for (story = 0; story < NSTORY; story++) {
            g_nfault = 0;
            run(story, start, cls, 1);
            if (cls[0] != 0) {
                char key[KEY_LEN];
                (void)snprintf(key, sizeof key, "%s | start%d %s | no fault", cls, start, k_story[story]);
                add(gs, key);
                /* start 3 (the good copy rots) ends STUCK 4 by design; start 4 (.bak = the running module) is review F12, fixed in AU2a */
                if (start != 3 && start != 4) {
                    (*bad_start)++;
                }
            }
        }
    }
}

static int fault_used(int i)
{
    return g_fault[i].hit && g_fault[i].valid;
}

static void walk_singles(Groups *gs, int stories)
{
    int start;
    int story;
    int i;
    int j;
    char cls[CLS_LEN];
    int calls;
    memset(g_single, 0, sizeof g_single);
    for (start = 0; start < NSTART; start++) {
        for (story = 0; story < stories; story++) {
            g_nfault = 0;
            run(story, start, cls, 0);
            calls = g_last_calls + 30 > MAXCALL ? MAXCALL : g_last_calls + 30;
            for (i = 0; i < calls; i++) {
                for (j = 0; j < NKIND; j++) {
                    g_nfault = 1;
                    g_fault[0].at = i;
                    g_fault[0].kind = k_kinds[j];
                    run(story, start, cls, 1);
                    if (!fault_used(0)) {
                        continue;
                    }
                    (void)snprintf(g_single[start][story][i][j], CLS_LEN, "%s", cls);
                    if (cls[0] != 0) {
                        note(gs, cls, 1);
                    }
                }
            }
        }
    }
}

/* every second fault after the first one at call i2 > i, for one first fault */
static void walk_second(Groups *gs, int story, int start, int i, int j)
{
    int i2;
    int j2;
    int calls2 = g_last_calls + 10;
    char cls[CLS_LEN];
    for (i2 = i + 1; i2 < calls2; i2++) {
        for (j2 = 0; j2 < NKIND; j2++) {
            g_nfault = 2;
            g_fault[0].at = i;
            g_fault[0].kind = k_kinds[j];
            g_fault[1].at = i2;
            g_fault[1].kind = k_kinds[j2];
            run(story, start, cls, 0);
            if (!fault_used(1) || cls[0] == 0) {
                continue;
            }
            if (i2 < MAXCALL && strcmp(g_single[start][story][i2][j2], cls) == 0) {
                continue; /* the second fault alone does it */
            }
            note(gs, cls, 2);
        }
    }
}

static void walk_pairs(Groups *gs, int stories)
{
    int start;
    int story;
    int i;
    int j;
    char cls[CLS_LEN];
    int calls;
    for (start = 0; start < NSTART; start++) {
        for (story = 0; story < stories; story++) {
            g_nfault = 0;
            run(story, start, cls, 0);
            calls = g_last_calls + 30 > MAXCALL ? MAXCALL : g_last_calls + 30;
            for (i = 0; i < calls; i++) {
                for (j = 0; j < NKIND; j++) {
                    g_nfault = 1;
                    g_fault[0].at = i;
                    g_fault[0].kind = k_kinds[j];
                    run(story, start, cls, 0);
                    if (!fault_used(0) || g_single[start][story][i][j][0] != 0) {
                        continue;
                    }
                    walk_second(gs, story, start, i, j);
                }
            }
        }
    }
}

/* W8: the card refuses new files from the second boot of the new module (boot index 2) and keeps refusing. No story, on no
 * start card, may keep the new module running for more than two boots (a kept module is the person's choice). Returns the
 * worst count of boots, and in *left the runs that ended with the old build not back in place. */
static int walk_refused(int *runs, int *left)
{
    int start;
    int story;
    int worst = 0;
    char cls[CLS_LEN];
    g_refuse_from = 2;
    *runs = 0;
    *left = 0;
    for (start = 0; start < NSTART; start++) {
        for (story = 0; story < NSTORY; story++) {
            g_nfault = 0;
            run(story, start, cls, 0);
            (*runs)++;
            if (g_kept) {
                continue;
            }
            if (g_n_boots > worst) {
                worst = g_n_boots;
            }
            if (!g_fs[F_CXI].there || g_fs[F_CXI].mod != MOD_O) {
                (*left)++;
            }
        }
    }
    g_refuse_from = -1;
    g_refuse_now = 0;
    return worst;
}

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

int main(int argc, char **argv)
{
    static Groups none, one, two;
    Counts c1, c2;
    int bad_start = 0;
    int worst_refused;
    int refused_runs;
    int refused_left;
    int i;
    int quick = argc > 1 && strcmp(argv[1], "quick") == 0;
    int stories = quick ? 1 : NSTORY;
    walk_nofault(&none, &bad_start);
    walk_singles(&one, NSTORY);
    walk_pairs(&two, stories);
    worst_refused = walk_refused(&refused_runs, &refused_left);
    count_groups(&one, &c1);
    count_groups(&two, &c2);
    printf("fault walk (%s)\n", quick ? "quick: all singles, pairs of the crash story" : "full: all singles, all pairs");
    print_counts("single faults", &one, &c1);
    print_counts("pairs of faults", &two, &c2);
    printf("writes refused from boot 2 on: %d runs, the new module ran at most %d boots, %d runs ended without the old build in place\n",
           refused_runs, worst_refused, refused_left);
    printf("fault-free runs: %d groups, %d unexpected\n", none.count, bad_start);
    for (i = 0; i < none.count; i++) {
        printf("  %s\n", none.g[i].key);
    }
    expect("W1 no fault: every story on every start card ends well (starts 3 and 4 are known outcomes)", bad_start == 0);
    expect("W2 no boot file with no power cut and a card that takes writes: none, single or paired", c1.noboot_writes == 0 && c2.noboot_writes == 0);
    expect("W3 no damaged module in place when no rename damaged a file", c1.damaged_plain == 0 && c2.damaged_plain == 0);
    expect("W4 an N run never ends with no record after one fault", c1.norecord == 0);
    expect("W5 a card that stops taking writes: no boot file in at most the reviewed number of fault orders",
           c1.noboot_stopped + c2.noboot_stopped <= MAX_NOBOOT_WRITES_STOPPED);
    expect("W6 an N run with no record after two faults: at most the reviewed number of fault orders", c2.norecord <= MAX_NO_RECORD_TWO_FAULTS);
    expect("W8 writes refused from boot 2 on and kept refused: no order keeps the new module running for more than two boots",
           worst_refused <= 2 && refused_left == 0);
    expect("W7 the group tables did not overflow", !one.overflow && !two.overflow && !none.overflow);
    if (g_failed != 0) {
        printf("%d FAILED\n", g_failed);
        return 1;
    }
    printf("test_trial_walk: all ok\n");
    return 0;
}
