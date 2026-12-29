/* SPDX-License-Identifier: GPL-3.0-or-later
 * Replace sequences and their recovery. See fsseq.h. */
#include "small.h"
#include "fsseq.h"

#include <string.h>

#include "sha256.h"
#ifdef MCP_AUTO_UPDATE
#include "trial.h"
#endif

#define MAX_PENDING 4u
#define HASH_CHUNK 1024u

typedef struct {
    int used;
    uint8_t op_id[16];
    char command[JOURNAL_COMMAND_MAX + 1u];
    JournalStep step;
    char target[JOURNAL_TARGET_MAX + 1u];
    uint32_t size;
    uint8_t sha[32];
    uint32_t line;    /* line number of its replace or swap line */
    int superseded;   /* a later open sequence works on the same target: this one must not touch any file */
} Pending;

/* How a recovery closed (or tried to close) a sequence; filled before the line is written. */
typedef struct {
    JournalStep step;
    uint8_t result;
} Closed;

static Pending g_pending[MAX_PENDING]; /* only mcp_work, once at start, uses this */

/* ---- small helpers ---- */

/* dst = base + suffix; 0 or -1 when it would pass PLAT_PATH_MAX. */
static int join(char *dst, const char *base, const char *suffix)
{
    size_t a = strlen(base);
    size_t b = strlen(suffix);
    if (a == 0 || a + b > PLAT_PATH_MAX) {
        return -1;
    }
    memcpy(dst, base, a);
    memcpy(dst + a, suffix, b + 1u);
    return 0;
}

static int exists(const char *path)
{
    PlatStat st;
    return plat_fs_stat(path, &st) == PLAT_OK;
}

/* delete that accepts "already gone" */
static int remove_if_there(const char *path)
{
    int rc = plat_fs_delete(path);
    return (rc == PLAT_OK || rc == PLAT_E_NOENT) ? 0 : -1;
}

static int fill_line(JournalLine *l, const FsSeqOp *op, JournalStep step, const char *target, uint8_t result)
{
    memset(l, 0, sizeof *l);
    memcpy(l->op_id, op->op_id, 16);
    if (strlen(op->command) > JOURNAL_COMMAND_MAX || strlen(target) > JOURNAL_TARGET_MAX) {
        return JOURNAL_E_INVAL;
    }
    strcpy(l->command, op->command);
    strcpy(l->target, target);
    l->secs = op->secs;
    l->step = step;
    l->result = result;
    return JOURNAL_OK;
}

static int log_step(Journal *j, const FsSeqOp *op, JournalStep step, const char *target, uint8_t result,
                    const uint32_t *size, const uint8_t *sha)
{
    JournalLine l;
    if (fill_line(&l, op, step, target, result) != JOURNAL_OK) {
        return JOURNAL_E_INVAL;
    }
    if (size != NULL && sha != NULL) {
        l.has_file = 1;
        l.size = *size;
        memcpy(l.sha, sha, 32);
    }
    return journal_write(j, &l);
}

/* Writes `done`. When it cannot be written the sequence is finished on the card, so the line is owed: the journal
 * writes it before its next `begin` (journal_owe_done) and refuses new writes if it cannot. */
static int finish_done(Journal *j, const FsSeqOp *op, const char *target)
{
    if (log_step(j, op, JSTEP_DONE, target, 0, NULL, NULL) == JOURNAL_OK) {
        return FSSEQ_OK;
    }
    JournalLine l;
    if (fill_line(&l, op, JSTEP_DONE, target, 0) == JOURNAL_OK) {
        journal_owe_done(j, &l);
    }
    return FSSEQ_DONE_UNLOGGED;
}

static int close_line(Journal *j, const FsSeqOp *op, JournalStep step, const char *target, uint8_t result, Closed *c)
{
    if (c != NULL) {
        c->step = step;
        c->result = result;
    }
    return (log_step(j, op, step, target, result, NULL, NULL) == JOURNAL_OK) ? FSSEQ_OK : FSSEQ_E_JOURNAL;
}

static int args_ok(const Journal *j, const FsSeqOp *op, const char *path)
{
    return j != NULL && op != NULL && op->command != NULL && path != NULL && strlen(path) > 0;
}

/* ---- file write ---- */

static int hash_file(const char *path, uint32_t *size, uint8_t sha[32]);

/* m2: the swap asks fsseq_stop_now() (the glue answers from the same word McpMain_SwapBegin reads) directly before its first
 * rename: Begin ran before the hashes and the journal line, which can take long on a slow card. A plain call, not a pointer:
 * the stack check refuses indirect calls on the work thread's path. */
#ifdef MCP_AUTO_UPDATE
/* AU2a: a module-sized file that is byte for byte the live module (a "twin") must never be swapped in or deleted:
 * the swap would delete .bak (a twin of the module on the card is the only other copy) or move the module onto itself. */
static Trial *g_trial;
static int g_swap_left;

void fsseq_set_trial(Trial *t)
{
    g_trial = t;
}

int fsseq_swap_left_open(void)
{
    return g_swap_left;
}

/* 1 = same size and hash, 0 = differ or `other` is not there, -1 = a card error on either file */
static int twin_of(const char *live, const char *other)
{
    uint32_t sa = 0;
    uint32_t sb = 0;
    uint8_t ha[32];
    uint8_t hb[32];
    if (!exists(other)) {
        return 0;
    }
    if (hash_file(live, &sa, ha) != 0 || hash_file(other, &sb, hb) != 0) {
        return -1;
    }
    return (sa == sb && memcmp(ha, hb, 32) == 0) ? 1 : 0;
}

int fsseq_trial_record(void)
{
    return g_trial != NULL && trial_is_open(g_trial);
}

/* 1 when `other` is a twin of `live` or a card error hid the answer (keep it, refuse); 0 when it is not there or differs */
int fsseq_is_twin(const char *live, const char *other)
{
    return (live != NULL && other != NULL && twin_of(live, other) != 0) ? 1 : 0;
}

/* 0 = no twin among .bak and .new; 1 = a twin; -1 = unreadable (refuse the same way) */
static int twin_any(const char *live, const char *bak, const char *neu)
{
    int a = twin_of(live, bak);
    int b = twin_of(live, neu);
    if (a == 1 || b == 1) {
        return 1;
    }
    return (a < 0 || b < 0) ? -1 : 0;
}
#endif

static int recover_file(Journal *j, const Pending *p, const FsSeqOp *op, Closed *c);
static int recover_swap(Journal *j, const Pending *p, const FsSeqOp *op, Closed *c);

/* A file call failed after the `replace` or `swap` line: the old file may be gone while the new one is not in place,
 * so the sequence is never closed with `cancel` here. Run its recovery at once (the same code the next start runs).
 * Returns FSSEQ_OK when that finished the sequence with `done` OK, FSSEQ_DONE_UNLOGGED when it finished on the card
 * but the line is owed, else FSSEQ_E_IO: the sequence is then closed by recovery, or left open for the next start. */
static int after_io(Journal *j, const FsSeqOp *op, JournalStep kind, const char *target, uint32_t size,
                    const uint8_t *sha)
{
    Pending p;
    Closed c = {JSTEP_COUNT, 0};
    memset(&p, 0, sizeof p);
    p.used = 1;
    p.step = kind;
    p.size = size;
    if (sha != NULL) {
        memcpy(p.sha, sha, 32);
    }
    strcpy(p.target, target); /* the caller checked its length */
    int r = (kind == JSTEP_REPLACE) ? recover_file(j, &p, op, &c) : recover_swap(j, &p, op, &c);
    int ok_end = (c.step == JSTEP_DONE && c.result == 0);
    if (r == FSSEQ_OK && ok_end) {
        return FSSEQ_OK;
    }
    if (r == FSSEQ_E_JOURNAL && ok_end) {
        JournalLine l;
        if (fill_line(&l, op, JSTEP_DONE, target, 0) == JOURNAL_OK) {
            journal_owe_done(j, &l);
        }
        return FSSEQ_DONE_UNLOGGED;
    }
    return FSSEQ_E_IO;
}

int fsseq_file_replace(Journal *j, const FsSeqOp *op, const char *target, uint32_t size, const uint8_t sha[32])
{
    char part[PLAT_PATH_MAX + 1u];
    if (!args_ok(j, op, target) || sha == NULL || join(part, target, FSSEQ_PART_SUFFIX) != 0) {
        return FSSEQ_E_INVAL;
    }
    if (log_step(j, op, JSTEP_REPLACE, target, 0, &size, sha) != JOURNAL_OK) {
        return FSSEQ_E_JOURNAL; /* nothing changed: part file and old target are both as they were */
    }
    if (remove_if_there(target) != 0 || plat_fs_rename(part, target) != PLAT_OK) {
        return after_io(j, op, JSTEP_REPLACE, target, size, sha); /* the old file may already be gone */
    }
    return finish_done(j, op, target);
}

/* Hash a file: 0 and *size, sha set; -1 on a card error. */
static int hash_file(const char *path, uint32_t *size, uint8_t sha[32])
{
    PlatFile f;
    uint8_t chunk[HASH_CHUNK];
    Sha256Ctx ctx;
    uint64_t off = 0;
    if (plat_fs_open(path, PLAT_O_READ, &f) != PLAT_OK) {
        return -1;
    }
    sha256_init(&ctx);
    int rc = PLAT_OK;
    while (rc == PLAT_OK) {
        size_t got = 0;
        rc = plat_fs_read(f, off, chunk, sizeof chunk, &got);
        if (rc != PLAT_OK || got == 0) {
            break;
        }
        if (sha256_update(&ctx, chunk, got) != 0 || off + got > 0xFFFFFFFFull) {
            rc = PLAT_E_IO;
        }
        off += got;
    }
    int crc = plat_fs_close(f);
    if (rc != PLAT_OK || crc != PLAT_OK || sha256_final(&ctx, sha) != 0) {
        return -1;
    }
    *size = (uint32_t)off;
    return 0;
}

static int recover_file(Journal *j, const Pending *p, const FsSeqOp *op, Closed *c)
{
    char part[PLAT_PATH_MAX + 1u];
    uint32_t size = 0;
    uint8_t sha[32];
    if (join(part, p->target, FSSEQ_PART_SUFFIX) != 0) {
        return FSSEQ_E_INVAL;
    }
    if (!exists(part)) {
        /* step 3 had happened, if the target is there; if not, the new file is gone too and nothing says it was OK */
        uint8_t result = exists(p->target) ? 0u : (uint8_t)FSSEQ_ERR_IO;
        return close_line(j, op, JSTEP_DONE, p->target, result, c);
    }
    if (hash_file(part, &size, sha) != 0) {
        return FSSEQ_E_IO;
    }
    if (size == p->size && memcmp(sha, p->sha, 32) == 0) {
        if (remove_if_there(p->target) != 0 || plat_fs_rename(part, p->target) != PLAT_OK) {
            return FSSEQ_E_IO;
        }
        return close_line(j, op, JSTEP_DONE, p->target, 0, c);
    }
    if (remove_if_there(part) != 0) {
        return FSSEQ_E_IO;
    }
    int old_there = exists(p->target);
    return close_line(j, op, old_there ? JSTEP_CANCEL : JSTEP_DONE, p->target,
                      old_there ? 0u : (uint8_t)FSSEQ_ERR_IO, c); /* else the old file is lost and the new one is bad */
}

/* ---- module swap ---- */

/* The idempotent steps after the `swap` line; safe to run again from any cut. 0 or -1. */
static int swap_steps(const char *cxi, const char *bak, const char *neu)
{
    if (exists(cxi)) {
        if (remove_if_there(bak) != 0 || plat_fs_rename(cxi, bak) != PLAT_OK) {
            return -1;
        }
    } /* else the cut was between the renames: .bak holds the old file and must be kept */
    return (plat_fs_rename(neu, cxi) == PLAT_OK) ? 0 : -1;
}

static int swap_paths(char *bak, char *neu, const char *cxi)
{
    return (join(bak, cxi, ".bak") == 0 && join(neu, cxi, ".new") == 0) ? 0 : -1;
}

int fsseq_module_swap(Journal *j, const FsSeqOp *op, const char *cxi)
{
    char bak[PLAT_PATH_MAX + 1u];
    char neu[PLAT_PATH_MAX + 1u];
    if (!args_ok(j, op, cxi) || swap_paths(bak, neu, cxi) != 0) {
        return FSSEQ_E_INVAL;
    }
    if (!exists(neu)) {
        return FSSEQ_E_NOENT;
    }
#ifdef MCP_AUTO_UPDATE
    if (exists(cxi) && twin_any(cxi, bak, neu) != 0) {
        return FSSEQ_E_TWIN; /* nothing changed */
    }
#endif
    if (log_step(j, op, JSTEP_SWAP, cxi, 0, NULL, NULL) != JOURNAL_OK) {
        return FSSEQ_E_JOURNAL;
    }
    if (fsseq_stop_now() != 0) {
#ifdef MCP_AUTO_UPDATE
        g_swap_left = 1; /* the `swap` line stays open for the next start's recovery: no new apply meanwhile */
#endif
        return FSSEQ_E_IO; /* no file was touched; the line is open, so the next start recovers it */
    }
    if (swap_steps(cxi, bak, neu) != 0) {
        return after_io(j, op, JSTEP_SWAP, cxi, 0, NULL);
    }
    return finish_done(j, op, cxi);
}

static int recover_swap_in(Journal *j, const Pending *p, const FsSeqOp *op, Closed *c)
{
    char bak[PLAT_PATH_MAX + 1u];
    char neu[PLAT_PATH_MAX + 1u];
    if (swap_paths(bak, neu, p->target) != 0) {
        return FSSEQ_E_INVAL;
    }
#ifdef MCP_AUTO_UPDATE
    if (g_trial != NULL && trial_is_open(g_trial)) {
        return FSSEQ_E_IO; /* a record exists: no file changes and no line is written; the line stays open */
    }
    if (exists(p->target) && exists(neu)) {
        int tw = twin_any(p->target, bak, neu);
        if (tw < 0) {
            return FSSEQ_E_IO;
        }
        if (tw == 1) {
            return close_line(j, op, JSTEP_CANCEL, p->target, 0, c); /* the swap would delete the only other copy */
        }
    }
#endif
    if (exists(neu)) {
        /* the console is going off: nothing moves, the line stays open. Not when the module is missing (the second rename of a
         * swap failed): without it our recovery never runs again, so that one rename is tried even then */
        if ((exists(p->target) && fsseq_stop_now() != 0) || swap_steps(p->target, bak, neu) != 0) {
            return FSSEQ_E_IO;
        }
        return close_line(j, op, JSTEP_DONE, p->target, 0, c);
    }
    if (exists(p->target)) {
        return close_line(j, op, JSTEP_DONE, p->target, 0, c); /* the swap had finished */
    }
    if (exists(bak)) { /* no staged file and no module: put the old one back */
        if (fsseq_stop_now() != 0 || plat_fs_rename(bak, p->target) != PLAT_OK) {
            return FSSEQ_E_IO;
        }
        return close_line(j, op, JSTEP_CANCEL, p->target, 0, c);
    }
    return close_line(j, op, JSTEP_DONE, p->target, (uint8_t)FSSEQ_ERR_IO, c);
}

static int recover_swap(Journal *j, const Pending *p, const FsSeqOp *op, Closed *c)
{
    int rc = recover_swap_in(j, p, op, c);
#ifdef MCP_AUTO_UPDATE
    g_swap_left = (rc < 0 && rc != FSSEQ_E_INVAL) ? 1 : 0;
#endif
    return rc;
}

/* ---- list rewrite ---- */

static int ends_with_line(const uint8_t *d, size_t len, const char *end_line)
{
    size_t n = strlen(end_line);
    if (len < n + 1u || d[len - 1u] != '\n' || memcmp(d + (len - 1u - n), end_line, n) != 0) {
        return 0;
    }
    return len == n + 1u || d[len - 2u - n] == '\n';
}

static int write_whole(const char *path, const uint8_t *data, size_t len)
{
    PlatFile f;
    if (plat_fs_open(path, PLAT_O_RDWR | PLAT_O_CREATE, &f) != PLAT_OK) {
        return -1;
    }
    int rc = plat_fs_set_size(f, 0);
    if (rc == PLAT_OK && len > 0) {
        rc = plat_fs_write(f, 0, data, len);
    }
    if (rc == PLAT_OK) {
        rc = plat_fs_flush(f);
    }
    int crc = plat_fs_close(f);
    return (rc == PLAT_OK && crc == PLAT_OK) ? 0 : -1;
}

int fsseq_list_replace(const char *final_path, const uint8_t *data, size_t len, const char *end_line)
{
    char tmp[PLAT_PATH_MAX + 1u];
    if (final_path == NULL || data == NULL || len == 0 || join(tmp, final_path, ".tmp") != 0 ||
        (end_line != NULL && !ends_with_line(data, len, end_line))) {
        return FSSEQ_E_INVAL;
    }
    if (write_whole(tmp, data, len) != 0 || remove_if_there(final_path) != 0 ||
        plat_fs_rename(tmp, final_path) != PLAT_OK) {
        return FSSEQ_E_IO;
    }
    return FSSEQ_OK;
}

/* Reads a whole small file into buf. Returns its length, or -1 (card error, or larger than cap). */
static long read_small(const char *path, uint8_t *buf, size_t cap)
{
    PlatStat st;
    PlatFile f;
    size_t got = 0;
    if (plat_fs_stat(path, &st) != PLAT_OK || st.is_dir || st.size > cap) {
        return -1;
    }
    if (st.size == 0) {
        return 0;
    }
    if (plat_fs_open(path, PLAT_O_READ, &f) != PLAT_OK) {
        return -1;
    }
    int rc = plat_fs_read(f, 0, buf, (size_t)st.size, &got);
    int crc = plat_fs_close(f);
    return (rc == PLAT_OK && crc == PLAT_OK && got == st.size) ? (long)got : -1;
}

static int tmp_is_whole(const char *tmp, const char *end_line, FsSeqValidateFn validate, uint8_t *buf, size_t cap)
{
    if (end_line == NULL && validate == NULL) {
        return 0; /* nothing can say it is whole: fail closed */
    }
    long n = read_small(tmp, buf, cap);
    if (n <= 0) {
        return 0;
    }
    if (end_line != NULL && !ends_with_line(buf, (size_t)n, end_line)) {
        return 0;
    }
    return validate == NULL || validate(buf, (size_t)n) == 0;
}

int fsseq_list_recover(const char *final_path, const char *end_line, FsSeqValidateFn validate, uint8_t *buf, size_t cap)
{
    char tmp[PLAT_PATH_MAX + 1u];
    if (final_path == NULL || buf == NULL || join(tmp, final_path, ".tmp") != 0) {
        return FSSEQ_E_INVAL;
    }
    int has_final = exists(final_path);
    if (!exists(tmp)) {
        return FSSEQ_LIST_NOTHING;
    }
    if (has_final) {
        return (remove_if_there(tmp) == 0) ? FSSEQ_LIST_TMP_DROPPED : FSSEQ_E_IO;
    }
    if (tmp_is_whole(tmp, end_line, validate, buf, cap)) {
        return (plat_fs_rename(tmp, final_path) == PLAT_OK) ? FSSEQ_LIST_ADOPTED : FSSEQ_E_IO;
    }
    return (remove_if_there(tmp) == 0) ? FSSEQ_LIST_TMP_REJECTED : FSSEQ_E_IO;
}

/* ---- start-up recovery ---- */

static int is_end(JournalStep s) { return s == JSTEP_DONE || s == JSTEP_CANCEL || s == JSTEP_CANCEL_AT_BOOT; }

typedef struct {
    uint32_t from_line; /* lines below this one belong to sequences an earlier round already handled */
    uint32_t overflow;  /* open sequences that did not fit the table */
    uint32_t first_overflow_line;
    uint32_t bad_lines; /* replace lines without size and hash */
} Scan;

static int same_target(const char *a, const char *b)
{
    for (size_t i = 0;; i++) {
        unsigned char x = (unsigned char)a[i];
        unsigned char y = (unsigned char)b[i];
        x = (x >= 'A' && x <= 'Z') ? (unsigned char)(x + 32u) : x;
        y = (y >= 'A' && y <= 'Z') ? (unsigned char)(y + 32u) : y;
        if (x != y) {
            return 0;
        }
        if (x == '\0') {
            return 1;
        }
    }
}

static void note_line(const JournalLine *l, Scan *sc)
{
    if (l->line < sc->from_line) {
        return;
    }
    for (unsigned i = 0; i < MAX_PENDING; i++) {
        if (g_pending[i].used && memcmp(g_pending[i].op_id, l->op_id, 16) == 0) {
            if (is_end(l->step)) {
                g_pending[i].used = 0;
            }
            return;
        }
    }
    int self_rm = strcmp(l->command, "SELF_REMOVE") == 0 && !is_end(l->step);
    if (!self_rm && l->step != JSTEP_REPLACE && l->step != JSTEP_SWAP) {
        return;
    }
    if (l->step == JSTEP_REPLACE && !l->has_file) {
        sc->bad_lines++; /* no size and hash to compare with: acting on it could destroy a good part file */
        return;
    }
    for (unsigned i = 0; i < MAX_PENDING && !self_rm; i++) { /* only the newest open sequence of a target may touch its files */
        if (g_pending[i].used && same_target(g_pending[i].target, l->target)) {
            g_pending[i].superseded = 1;
        }
    }
    for (unsigned i = 0; i < MAX_PENDING; i++) {
        if (!g_pending[i].used) {
            g_pending[i].used = 1;
            g_pending[i].superseded = 0;
            g_pending[i].line = l->line;
            memcpy(g_pending[i].op_id, l->op_id, 16);
            strcpy(g_pending[i].command, l->command);
            g_pending[i].step = l->step;
            strcpy(g_pending[i].target, l->target);
            g_pending[i].size = l->size;
            memcpy(g_pending[i].sha, l->sha, 32);
            return;
        }
    }
    if (sc->overflow == 0) {
        sc->first_overflow_line = l->line;
    }
    sc->overflow++;
}

static int collect(Scan *sc)
{
    static JournalReader reader;
    JournalLine line;
    memset(g_pending, 0, sizeof g_pending);
    if (journal_reader_open(&reader) != JOURNAL_OK) {
        return FSSEQ_E_IO;
    }
    int rc;
    while ((rc = journal_reader_next(&reader, &line)) != 0) {
        if (rc < 0) {
            journal_reader_close(&reader);
            return FSSEQ_E_IO;
        }
        if (rc == 1) {
            note_line(&line, sc);
        }
    }
    journal_reader_close(&reader);
    return FSSEQ_OK;
}

#define MAX_ROUNDS 32u

/* An interrupted SELF_REMOVE: the module still under its own name = the rename did not happen (cancel), else it did (done 0). */
static int close_self_remove(Journal *j, const FsSeqOp *op, const char *target)
{
    if (exists(FSSEQ_SELF_REMOVE_CXI)) {
        return close_line(j, op, JSTEP_CANCEL, target, 0, NULL);
    }
    return close_line(j, op, JSTEP_DONE, target, 0, NULL);
}

/* One round: runs the sequences the table holds. */
static void run_round(Journal *j, uint32_t secs, FsSeqReport *rep)
{
    for (unsigned i = 0; i < MAX_PENDING; i++) {
        if (!g_pending[i].used) {
            continue;
        }
        FsSeqOp op;
        memcpy(op.op_id, g_pending[i].op_id, 16);
        op.command = g_pending[i].command;
        op.secs = secs;
        rep->found++;
        int r;
        if (strcmp(op.command, "SELF_REMOVE") == 0) { /* its target is "-": the module's own place decides */
            r = close_self_remove(j, &op, g_pending[i].target);
        } else if (g_pending[i].superseded) { /* a newer sequence owns the target (and the part file name): no file action */
            r = close_line(j, &op, JSTEP_DONE, g_pending[i].target, (uint8_t)FSSEQ_ERR_IO, NULL);
        } else {
            r = (g_pending[i].step == JSTEP_REPLACE) ? recover_file(j, &g_pending[i], &op, NULL)
                                                     : recover_swap(j, &g_pending[i], &op, NULL);
        }
        if (r == FSSEQ_OK) {
            rep->recovered++;
        } else {
            rep->failed++;
        }
    }
}

/* The table holds a few open sequences. When more are open, the scan runs again from the first one that did not
 * fit (the earlier ones are handled, and their end lines come later in the log than the ones that did not fit, so
 * the table could never reach those otherwise). A sequence still left after MAX_ROUNDS counts as failed. */
int fsseq_recover(Journal *j, uint32_t secs, FsSeqReport *rep)
{
    if (j == NULL || rep == NULL) {
        return FSSEQ_E_INVAL;
    }
    memset(rep, 0, sizeof *rep);
#ifdef MCP_AUTO_UPDATE
    g_swap_left = 0;
#endif
    Scan sc;
    sc.from_line = 0;
    sc.bad_lines = 0;
    for (unsigned round = 0; round < MAX_ROUNDS; round++) {
        sc.overflow = 0;
        sc.first_overflow_line = 0;
        int rc = collect(&sc);
        if (rc != FSSEQ_OK) {
#ifdef MCP_AUTO_UPDATE
            g_swap_left = 1; /* an unreadable journal is not "no swap open": no apply over it (m7) */
#endif
            return rc;
        }
        if (sc.bad_lines != 0) {
            j->parse_failed = 1;
        }
        run_round(j, secs, rep);
        if (sc.overflow == 0) {
            return (rep->failed == 0) ? FSSEQ_OK : FSSEQ_E_IO;
        }
        sc.from_line = sc.first_overflow_line;
    }
    rep->failed += sc.overflow; /* never silently dropped */
    return FSSEQ_E_IO;
}
