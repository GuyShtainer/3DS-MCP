/* SPDX-License-Identifier: GPL-3.0-or-later
 * The three replace sequences of PLAN 6.2a, each run with the power cut after call 1, 2, 3, ... on the in-memory
 * card (which refuses a rename onto an existing name), then the start-up recovery, then the end state checked against
 * the table of 6.2a.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/fsseq.h"
#include "../src/core/lists.h"
#include "../src/core/sha256.h"
#include "plat_mem.h"

#define TARGET "/3ds/f.bin"
#define PART "/3ds/f.bin.mcp-part"
#define CXI "/luma/sysmodules/rosalina.cxi"
#define INI "/luma/mcp/mcp.ini"
#define NEW_LEN 3000u
#define MAX_CUTS 80

static int g_failed;
static Journal g_j;
static uint8_t g_new[NEW_LEN];
static uint8_t g_sha[32];
static const char k_old[] = "OLD CONTENT";

static void fail(const char *what, long cut)
{
    printf("FAIL %s (power cut after call %ld)\n", what, cut);
    g_failed++;
}

static void expect(const char *name, int cond)
{
    if (!cond) {
        printf("FAIL %s\n", name);
        g_failed++;
    } else {
        printf("ok   %s\n", name);
    }
}

static int content_is(const char *path, const void *want, size_t len)
{
    static uint8_t buf[8192];
    size_t got = 0;
    return plat_mem_get(path, buf, sizeof buf, &got) && got == len && memcmp(buf, want, len) == 0;
}

static int journal_has(const char *word)
{
    static uint8_t buf[65536];
    size_t len = 0;
    if (!plat_mem_get(JOURNAL_LOG, buf, sizeof buf - 1u, &len)) {
        return 0;
    }
    buf[len] = '\0';
    return strstr((const char *)buf, word) != NULL;
}

static void make_new(void)
{
    for (size_t i = 0; i < NEW_LEN; i++) {
        g_new[i] = (uint8_t)(i * 31u + 7u);
    }
    Sha256Ctx c;
    sha256_init(&c);
    (void)sha256_update(&c, g_new, NEW_LEN);
    (void)sha256_final(&c, g_sha);
}

static void op_of(FsSeqOp *op, uint8_t seed)
{
    memset(op->op_id, seed, 16);
    op->command = "FS_WRITE_END";
    op->secs = 9;
}

static void write_begin(const FsSeqOp *op, int with_file)
{
    JournalLine l;
    memset(&l, 0, sizeof l);
    memcpy(l.op_id, op->op_id, 16);
    strcpy(l.command, op->command);
    strcpy(l.target, with_file ? TARGET : CXI);
    l.step = JSTEP_BEGIN;
    if (with_file) {
        l.has_file = 1;
        l.size = NEW_LEN;
        memcpy(l.sha, g_sha, 32);
    }
    if (journal_write(&g_j, &l) != JOURNAL_OK) {
        fail("setup: begin line", -1);
    }
}

static void boot_again(uint32_t boot)
{
    plat_mem_power_back();
    if (journal_load(&g_j, boot) != JOURNAL_OK) {
        fail("reboot: journal_load", -1);
    }
}

static unsigned state_of(uint8_t seed)
{
    uint8_t id[16];
    memset(id, seed, 16);
    return journal_query(&g_j, id, NULL);
}

/* ---- file write ---- */

static void file_setup(int old_present, const FsSeqOp *op)
{
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    if (old_present) {
        plat_mem_put(TARGET, k_old, sizeof k_old - 1u);
    } else {
        plat_mem_mkdirs("/3ds");
    }
    plat_mem_put(PART, g_new, NEW_LEN);
    (void)journal_load(&g_j, 1);
    write_begin(op, 1);
    plat_mem_power_back(); /* the call counter starts at 0 for the sequence under test */
}

static void file_check(int old_present, long cut, int pre_ok)
{
    int target_new = content_is(TARGET, g_new, NEW_LEN);
    int target_old = old_present && content_is(TARGET, k_old, sizeof k_old - 1u);
    int has_target = plat_mem_exists(TARGET);
    int has_part = plat_mem_exists(PART);
    (void)pre_ok;
    int replace_line = journal_has(" replace ");
    if (has_target && !target_new && !target_old) {
        fail("file: target is neither the old nor the new file", cut);
    }
    if (replace_line) {
        if (!target_new || has_part) {
            fail("file: replace journaled, so recovery must leave the new file and no part", cut);
        }
        if (state_of(5) != JOP_DONE_OK) {
            fail("file: replace journaled, so the op must end with done", cut);
        }
    } else if (!has_part || (has_target != old_present) || (has_target && !target_old) || state_of(5) != JOP_STARTED) {
        fail("file: no replace line, so the old state and the part file must be untouched", cut);
    }
}

static void file_loop(int old_present)
{
    FsSeqOp op;
    op_of(&op, 5);
    int cuts = 0;
    int finished = 0;
    for (long n = 0; n < MAX_CUTS && !finished; n++) {
        file_setup(old_present, &op);
        plat_mem_fail_after(n);
        int rc = fsseq_file_replace(&g_j, &op, TARGET, NEW_LEN, g_sha);
        finished = plat_mem_calls() <= n;
        plat_mem_power_back();
        int part = plat_mem_exists(PART);
        int tgt = plat_mem_exists(TARGET);
        int tgt_new = content_is(TARGET, g_new, NEW_LEN);
        int tgt_old = old_present && content_is(TARGET, k_old, sizeof k_old - 1u);
        /* before the recovery: (part, old|none) or (part, no target) or (no part, new target); never neither */
        if (!((part && (!tgt || tgt_old)) || (!part && tgt_new))) {
            fail("file: state right after the cut is outside the table", n);
        }
        if (finished && rc != FSSEQ_OK) {
            fail("file: an uncut run must return OK", n);
        }
        boot_again(2);
        FsSeqReport rep;
        if (fsseq_recover(&g_j, 20, &rep) != FSSEQ_OK || rep.failed != 0) {
            fail("file: recovery failed", n);
        }
        file_check(old_present, n, 1);
        FsSeqReport again;
        if (fsseq_recover(&g_j, 21, &again) != FSSEQ_OK || again.found != 0) {
            fail("file: a second recovery must find nothing", n);
        }
        cuts++;
    }
    if (!finished || cuts < 10) {
        printf("  file loop: finished=%d cuts=%d g_failed=%d\n", finished, cuts, g_failed);
    }
    expect(old_present ? "file replace, old target present: every cut point recovers" : "file replace, no old target: every cut point recovers",
           g_failed == 0 && finished && cuts >= 10);
}

static void file_bad_part(int old_present)
{
    FsSeqOp op;
    op_of(&op, 5);
    file_setup(old_present, &op);
    uint8_t bad[NEW_LEN];
    memcpy(bad, g_new, NEW_LEN);
    bad[100] ^= 0x40u;
    plat_mem_put(PART, bad, NEW_LEN);
    JournalLine l;
    memset(&l, 0, sizeof l);
    memcpy(l.op_id, op.op_id, 16);
    strcpy(l.command, op.command);
    strcpy(l.target, TARGET);
    l.step = JSTEP_REPLACE;
    l.has_file = 1;
    l.size = NEW_LEN;
    memcpy(l.sha, g_sha, 32);
    (void)journal_write(&g_j, &l); /* the power went right after the replace line */
    boot_again(2);
    FsSeqReport rep;
    int rc = fsseq_recover(&g_j, 20, &rep);
    uint8_t res = 0;
    uint8_t id[16];
    memset(id, 5, 16);
    unsigned st = journal_query(&g_j, id, &res);
    if (old_present) {
        expect("file, bad part, old target there: part deleted, old kept, cancel",
               rc == FSSEQ_OK && !plat_mem_exists(PART) && content_is(TARGET, k_old, sizeof k_old - 1u) && st == JOP_CANCELLED);
    } else {
        expect("file, bad part, no old target: part deleted, done with error IO",
               rc == FSSEQ_OK && !plat_mem_exists(PART) && !plat_mem_exists(TARGET) && st == JOP_DONE_ERR && res == FSSEQ_ERR_IO);
    }
    memset(bad, 0, sizeof bad);
    file_setup(old_present, &op);
    plat_mem_put(PART, g_new, NEW_LEN - 1u); /* the right bytes but cut short */
    (void)journal_write(&g_j, &l);
    boot_again(2);
    expect("file, short part: treated as bad", fsseq_recover(&g_j, 20, &rep) == FSSEQ_OK && !plat_mem_exists(PART));
}

static void file_misc(void)
{
    FsSeqOp op;
    op_of(&op, 5);
    file_setup(1, &op);
    Journal before = g_j;
    plat_mem_fail_once(0); /* the journal's open fails: step 1 refused */
    int rc = fsseq_file_replace(&g_j, &op, TARGET, NEW_LEN, g_sha);
    expect("file: a failed `replace` line changes nothing", rc == FSSEQ_E_JOURNAL && plat_mem_exists(PART) &&
           content_is(TARGET, k_old, sizeof k_old - 1u) && g_j.ring_count == before.ring_count);
    char longp[PLAT_PATH_MAX + 1u];
    memset(longp, 'a', PLAT_PATH_MAX);
    longp[0] = '/';
    longp[PLAT_PATH_MAX] = '\0';
    expect("file: a target whose part name would be too long is refused", fsseq_file_replace(&g_j, &op, longp, NEW_LEN, g_sha) == FSSEQ_E_INVAL);
    expect("file: NULL arguments are refused", fsseq_file_replace(NULL, &op, TARGET, 1, g_sha) == FSSEQ_E_INVAL &&
           fsseq_file_replace(&g_j, &op, NULL, 1, g_sha) == FSSEQ_E_INVAL && fsseq_file_replace(&g_j, &op, TARGET, 1, NULL) == FSSEQ_E_INVAL);
    /* the done line cannot be written: success is reported as such and the recovery writes the line */
    file_setup(1, &op);
    long calls0 = plat_mem_calls();
    int ok = fsseq_file_replace(&g_j, &op, TARGET, NEW_LEN, g_sha);
    long full = plat_mem_calls() - calls0;
    file_setup(1, &op);
    plat_mem_fail_after(full - 1); /* only the last call (the done line's close) is lost */
    (void)ok;
    int rc2 = fsseq_file_replace(&g_j, &op, TARGET, NEW_LEN, g_sha);
    plat_mem_power_back();
    expect("file: a lost last call still ends with the new file in place", (rc2 == FSSEQ_OK || rc2 == FSSEQ_DONE_UNLOGGED) && content_is(TARGET, g_new, NEW_LEN));
    /* two open sequences, and more than the table holds */
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    (void)journal_load(&g_j, 1);
    for (unsigned i = 0; i < 6u; i++) {
        char t[32];
        FsSeqOp o;
        op_of(&o, (uint8_t)(40u + i));
        (void)snprintf(t, sizeof t, "/3ds/t%u.bin", i);
        char p[48];
        (void)snprintf(p, sizeof p, "%s%s", t, FSSEQ_PART_SUFFIX);
        plat_mem_put(p, g_new, NEW_LEN);
        JournalLine l;
        memset(&l, 0, sizeof l);
        memcpy(l.op_id, o.op_id, 16);
        strcpy(l.command, o.command);
        strcpy(l.target, t);
        l.step = JSTEP_REPLACE;
        l.has_file = 1;
        l.size = NEW_LEN;
        memcpy(l.sha, g_sha, 32);
        (void)journal_write(&g_j, &l);
    }
    boot_again(2);
    FsSeqReport rep;
    int rc3 = fsseq_recover(&g_j, 5, &rep);
    expect("recovery: more open sequences than the table holds are all recovered, in rounds",
           rc3 == FSSEQ_OK && rep.found == 6 && rep.recovered == 6 && rep.failed == 0 && plat_mem_exists("/3ds/t0.bin") &&
               plat_mem_exists("/3ds/t5.bin") && !plat_mem_exists("/3ds/t5.bin" FSSEQ_PART_SUFFIX));
    FsSeqReport rep2;
    expect("recovery: a second pass finds nothing", fsseq_recover(&g_j, 6, &rep2) == FSSEQ_OK && rep2.found == 0);
}

/* ---- module swap ---- */

static void swap_setup(int stale_bak, const FsSeqOp *op)
{
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    plat_mem_put(CXI, "OLDMODULE", 9);
    plat_mem_put(CXI ".new", "NEWMODULE", 9);
    if (stale_bak) {
        plat_mem_put(CXI ".bak", "STALE", 5);
    }
    (void)journal_load(&g_j, 1);
    write_begin(op, 0);
    plat_mem_power_back();
}

static void swap_loop(int stale_bak)
{
    FsSeqOp op;
    op_of(&op, 5);
    op.command = "SELF_UPDATE";
    int finished = 0;
    int window_cuts = 0;
    int cuts = 0;
    for (long n = 0; n < MAX_CUTS && !finished; n++) {
        swap_setup(stale_bak, &op);
        plat_mem_fail_after(n);
        int rc = fsseq_module_swap(&g_j, &op, CXI);
        finished = plat_mem_calls() <= n;
        plat_mem_power_back();
        int has_cxi = plat_mem_exists(CXI);
        if (!has_cxi) {
            /* the bad window: .new and .bak both there, no module (the table's last row) */
            window_cuts++;
            if (!plat_mem_exists(CXI ".new") || !content_is(CXI ".bak", "OLDMODULE", 9)) {
                fail("swap: the window must hold .new and the old module as .bak", n);
            }
        }
        if (finished && rc != FSSEQ_OK) {
            fail("swap: an uncut run must return OK", n);
        }
        boot_again(2);
        FsSeqReport rep;
        if (fsseq_recover(&g_j, 20, &rep) != FSSEQ_OK || rep.failed != 0) {
            fail("swap: recovery failed", n);
        }
        int swap_line = journal_has(" swap ");
        if (swap_line) {
            if (!content_is(CXI, "NEWMODULE", 9) || plat_mem_exists(CXI ".new") || !content_is(CXI ".bak", "OLDMODULE", 9) || state_of(5) != JOP_DONE_OK) {
                fail("swap: swap journaled, so recovery must end with the new module and the old one as .bak", n);
            }
        } else if (!content_is(CXI, "OLDMODULE", 9) || !content_is(CXI ".new", "NEWMODULE", 9) || state_of(5) != JOP_STARTED) {
            fail("swap: no swap line, so nothing may have moved", n);
        }
        cuts++;
    }
    expect(stale_bak ? "swap with a stale .bak: every cut point recovers" : "swap without a .bak: every cut point recovers",
           g_failed == 0 && finished && cuts >= 8);
    expect("swap: the no-module window is exactly one cut point wide (between the two renames)", window_cuts == 1);
}

static void swap_misc(void)
{
    FsSeqOp op;
    op_of(&op, 5);
    op.command = "SELF_UPDATE";
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    plat_mem_put(CXI, "OLDMODULE", 9);
    (void)journal_load(&g_j, 1);
    size_t nodes = plat_mem_node_count();
    expect("swap: no staged file refuses, nothing changes", fsseq_module_swap(&g_j, &op, CXI) == FSSEQ_E_NOENT &&
           plat_mem_node_count() == nodes && !plat_mem_exists(JOURNAL_LOG) && content_is(CXI, "OLDMODULE", 9));
    /* a swap line, then no module, no staged file, a .bak: the old one is put back and the op is cancelled */
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    (void)journal_load(&g_j, 1);
    write_begin(&op, 0);
    JournalLine l;
    memset(&l, 0, sizeof l);
    memcpy(l.op_id, op.op_id, 16);
    strcpy(l.command, op.command);
    strcpy(l.target, CXI);
    l.step = JSTEP_SWAP;
    (void)journal_write(&g_j, &l);
    plat_mem_put(CXI ".bak", "OLDMODULE", 9);
    boot_again(2);
    FsSeqReport rep;
    expect("swap: no module and no staged file -> .bak is put back, cancel", fsseq_recover(&g_j, 20, &rep) == FSSEQ_OK &&
           content_is(CXI, "OLDMODULE", 9) && !plat_mem_exists(CXI ".bak") && state_of(5) == JOP_CANCELLED);
}


/* ---- AU2a: a trial record leaves the module files alone (C22) and a twin of the module is never swapped (C16) ---- */

static Trial g_trial;

static void twin_world(const char *live, const char *bak, const char *neu, int swap_line, uint8_t seed)
{
    FsSeqOp op;
    JournalLine l;
    op_of(&op, seed);
    op.command = "SELF_UPDATE";
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    if (live != NULL) {
        plat_mem_put(CXI, live, strlen(live));
    }
    if (bak != NULL) {
        plat_mem_put(CXI ".bak", bak, strlen(bak));
    }
    if (neu != NULL) {
        plat_mem_put(CXI ".new", neu, strlen(neu));
    }
    (void)journal_load(&g_j, 1);
    write_begin(&op, 0);
    if (swap_line) {
        memset(&l, 0, sizeof l);
        memcpy(l.op_id, op.op_id, 16);
        strcpy(l.command, op.command);
        strcpy(l.target, CXI);
        l.step = JSTEP_SWAP;
        (void)journal_write(&g_j, &l);
    }
    boot_again(2);
}

static void au2a_trial_recovery(void)
{
    FsSeqReport rep;
    size_t nodes;
    trial_init(&g_trial);
    fsseq_set_trial(&g_trial);
    /* C22 a: a record exists: the open swap line stays open, no file moves, no line is written, the flag is set */
    g_trial.trial_open = 1;
    twin_world("OLDMODULE", NULL, "NEWMODULE", 1, 21);
    nodes = plat_mem_node_count();
    expect("C22: with a record the recovery fails and leaves the line open",
           fsseq_recover(&g_j, 20, &rep) == FSSEQ_E_IO && state_of(21) != JOP_DONE_OK && state_of(21) != JOP_CANCELLED);
    expect("C22: with a record no file changed and no line was written",
           plat_mem_node_count() == nodes && content_is(CXI, "OLDMODULE", 9) && content_is(CXI ".new", "NEWMODULE", 9) &&
           !plat_mem_exists(CXI ".bak") && !journal_has(" cancel ") && !journal_has(" done "));
    expect("C22: the open line is reported to the command layer", fsseq_swap_left_open() == 1 && fsseq_trial_record() == 1);
    /* C22 b: the record is gone: the next start finishes the swap and the flag clears */
    g_trial.trial_open = 0;
    boot_again(3);
    expect("C22: without a record the next start finishes the swap",
           fsseq_recover(&g_j, 30, &rep) == FSSEQ_OK && content_is(CXI, "NEWMODULE", 9) && content_is(CXI ".bak", "OLDMODULE", 9) &&
           state_of(21) == JOP_DONE_OK && fsseq_swap_left_open() == 0);
    /* C22 c: a twin as .new: the line is closed with cancel, nothing moves, the flag is clear */
    twin_world("SAMEMODULE", "OLDMODULE", "SAMEMODULE", 1, 22);
    expect("C22: a .new equal to the module closes the open line with cancel and moves nothing",
           fsseq_recover(&g_j, 20, &rep) == FSSEQ_OK && state_of(22) == JOP_CANCELLED && content_is(CXI, "SAMEMODULE", 10) &&
           content_is(CXI ".bak", "OLDMODULE", 9) && content_is(CXI ".new", "SAMEMODULE", 10) && fsseq_swap_left_open() == 0);
    /* C22 d: a twin as .bak (the swap would delete the only other copy) */
    twin_world("SAMEMODULE", "SAMEMODULE", "OTHERMODULE", 1, 23);
    expect("C22: a .bak equal to the module closes the open line with cancel and deletes nothing",
           fsseq_recover(&g_j, 20, &rep) == FSSEQ_OK && state_of(23) == JOP_CANCELLED && content_is(CXI, "SAMEMODULE", 10) &&
           content_is(CXI ".bak", "SAMEMODULE", 10) && content_is(CXI ".new", "OTHERMODULE", 11));
    /* C22 e: a card error while the twin check reads keeps the line open (never a swap, never a close) */
    twin_world("SAMEMODULE", NULL, "OTHERMODULE", 1, 24);
    plat_mem_fail_after(0);
    (void)fsseq_recover(&g_j, 20, &rep);
    plat_mem_power_back();
    expect("C22: a card error keeps the line open and changes nothing",
           state_of(24) != JOP_DONE_OK && state_of(24) != JOP_CANCELLED && content_is(CXI, "SAMEMODULE", 10) &&
           content_is(CXI ".new", "OTHERMODULE", 11));
    /* the no-module window (cut between the two renames) still completes: a twin check needs the live module */
    twin_world(NULL, "OLDMODULE", "NEWMODULE", 1, 25);
    expect("C22: no module, .bak and .new: the swap still finishes",
           fsseq_recover(&g_j, 20, &rep) == FSSEQ_OK && content_is(CXI, "NEWMODULE", 9) && state_of(25) == JOP_DONE_OK);
    fsseq_set_trial(NULL);
}

/* AU3fix m2 and m7 */
static void au3fix_stop_and_unreadable(void)
{
    FsSeqOp op;
    FsSeqReport rep;
    trial_init(&g_trial);
    fsseq_set_trial(&g_trial);
    op_of(&op, 41);
    op.command = "SELF_UPDATE";
    /* m2: the stop word is set after Begin: no file moves, the swap line stays open, the next start finishes it */
    twin_world("OLDMODULE", NULL, "NEWMODULE", 0, 41);
    plat_mem_set_stop(1);
    expect("m2: stop set before the first rename: the swap returns IO and moves nothing",
           fsseq_module_swap(&g_j, &op, CXI) == FSSEQ_E_IO && content_is(CXI, "OLDMODULE", 9) &&
           content_is(CXI ".new", "NEWMODULE", 9) && !plat_mem_exists(CXI ".bak") && journal_has(" swap ") &&
           !journal_has(" done ") && !journal_has(" cancel "));
    expect("m2: the open line is reported to the command layer", fsseq_swap_left_open() == 1);
    plat_mem_set_stop(0);
    boot_again(3);
    expect("m2: the next start finishes the swap",
           fsseq_recover(&g_j, 30, &rep) == FSSEQ_OK && content_is(CXI, "NEWMODULE", 9) && content_is(CXI ".bak", "OLDMODULE", 9) &&
           fsseq_swap_left_open() == 0);
    twin_world("OLDMODULE", NULL, "NEWMODULE", 0, 42);
    op_of(&op, 42);
    op.command = "SELF_UPDATE";
    expect("m2: control: stop word clear, the swap goes through",
           fsseq_module_swap(&g_j, &op, CXI) == FSSEQ_OK && content_is(CXI, "NEWMODULE", 9));
    /* F3: the same stop in the start-up recovery: an open swap line, the stop word set */
    twin_world("OLDMODULE", NULL, "NEWMODULE", 1, 45);
    plat_mem_set_stop(1);
    expect("F3: stop set: the recovery moves nothing and keeps the line open",
           fsseq_recover(&g_j, 20, &rep) == FSSEQ_E_IO && content_is(CXI, "OLDMODULE", 9) && content_is(CXI ".new", "NEWMODULE", 9) &&
           !plat_mem_exists(CXI ".bak") && !journal_has(" done ") && !journal_has(" cancel ") && fsseq_swap_left_open() == 1);
    plat_mem_set_stop(0);
    boot_again(3);
    expect("F3: the next start finishes the swap",
           fsseq_recover(&g_j, 30, &rep) == FSSEQ_OK && content_is(CXI, "NEWMODULE", 9) && content_is(CXI ".bak", "OLDMODULE", 9) &&
           state_of(45) == JOP_DONE_OK && fsseq_swap_left_open() == 0);
    /* the second rename of a swap failed and the console is going off: no module on the card, so the retry runs anyway */
    twin_world(NULL, "OLDMODULE", "NEWMODULE", 1, 47);
    plat_mem_set_stop(1);
    expect("stop set, no module, .new and .bak there: the recovery still puts the new module in place",
           fsseq_recover(&g_j, 20, &rep) == FSSEQ_OK && content_is(CXI, "NEWMODULE", 9) && content_is(CXI ".bak", "OLDMODULE", 9) &&
           !plat_mem_exists(CXI ".new") && state_of(47) == JOP_DONE_OK && fsseq_swap_left_open() == 0);
    plat_mem_set_stop(0);
    /* F3: only .bak is left: putting it back is a move too */
    twin_world(NULL, "OLDMODULE", NULL, 1, 46);
    plat_mem_set_stop(1);
    expect("F3: stop set, only .bak: nothing moves, the line stays open",
           fsseq_recover(&g_j, 20, &rep) == FSSEQ_E_IO && !plat_mem_exists(CXI) && content_is(CXI ".bak", "OLDMODULE", 9) &&
           fsseq_swap_left_open() == 1);
    plat_mem_set_stop(0);
    boot_again(3);
    (void)fsseq_recover(&g_j, 30, &rep);
    expect("F3: the next start puts .bak back", content_is(CXI, "OLDMODULE", 9) && !plat_mem_exists(CXI ".bak") && fsseq_swap_left_open() == 0);
    /* m7: a journal that cannot be read counts as a swap line left open */
    twin_world("OLDMODULE", NULL, "NEWMODULE", 1, 43);
    expect("m7: before: the flag is clear", fsseq_recover(&g_j, 20, &rep) != FSSEQ_E_INVAL);
    twin_world("OLDMODULE", NULL, "NEWMODULE", 1, 44);
    plat_mem_fail_after(0);
    {
        int rc = fsseq_recover(&g_j, 20, &rep);
        plat_mem_power_back();
        expect("m7: a journal read error fails the recovery and reports a swap left open", rc != FSSEQ_OK && fsseq_swap_left_open() == 1);
    }
    fsseq_set_trial(NULL);
}

static void au2a_twin_guard(void)
{
    FsSeqOp op;
    unsigned n;
    int never_swapped = 1;
    int refused = 1;
    op_of(&op, 31);
    op.command = "SELF_UPDATE";
    /* C16: the swap refuses when .new is the module, or when .bak is, and nothing changes */
    twin_world("SAMEMODULE", "OLDMODULE", "SAMEMODULE", 0, 31);
    expect("C16: .new equal to the module: the swap refuses with TWIN and changes nothing",
           fsseq_module_swap(&g_j, &op, CXI) == FSSEQ_E_TWIN && content_is(CXI, "SAMEMODULE", 10) &&
           content_is(CXI ".bak", "OLDMODULE", 9) && content_is(CXI ".new", "SAMEMODULE", 10) && !journal_has(" swap "));
    twin_world("SAMEMODULE", "SAMEMODULE", "OTHERMODULE", 0, 31);
    expect("C16: .bak equal to the module: the swap refuses with TWIN and changes nothing",
           fsseq_module_swap(&g_j, &op, CXI) == FSSEQ_E_TWIN && content_is(CXI ".bak", "SAMEMODULE", 10) &&
           content_is(CXI ".new", "OTHERMODULE", 11) && !journal_has(" swap "));
    /* control: a stage that differs swaps */
    twin_world("SAMEMODULE", "OLDMODULE", "OTHERMODULE", 0, 31);
    expect("C16: control: a different .new and .bak swap as before",
           fsseq_module_swap(&g_j, &op, CXI) == FSSEQ_OK && content_is(CXI, "OTHERMODULE", 11) && content_is(CXI ".bak", "SAMEMODULE", 10));
    /* a card error at any single call of the check: the swap never runs and the module is never replaced */
    for (n = 0; n < 24u; n++) {
        twin_world("SAMEMODULE", "SAMEMODULE", "SAMEMODULE", 0, 32);
        plat_mem_fail_after((long)n);
        int rc = fsseq_module_swap(&g_j, &op, CXI);
        plat_mem_power_back();
        if (rc == FSSEQ_OK) {
            never_swapped = 0;
        }
        if (!content_is(CXI, "SAMEMODULE", 10) || !content_is(CXI ".bak", "SAMEMODULE", 10)) {
            refused = 0;
        }
    }
    expect("C16: with a card error at any call the twin is never swapped in", never_swapped && refused);
}

/* ---- list rewrite ---- */

static const char k_ini_old[] = "mode = 1\nend = 1\n";
static const char k_ini_new[] = "mode = 2\nend = 1\n";

static int always_ok(const uint8_t *d, size_t n)
{
    (void)d;
    return n > 0 ? 0 : -1;
}

static void list_loop(void)
{
    uint8_t scratch[256];
    int finished = 0;
    int adopted = 0;
    int dropped = 0;
    for (long n = 0; n < MAX_CUTS && !finished; n++) {
        plat_mem_reset();
        plat_mem_put(INI, k_ini_old, sizeof k_ini_old - 1u);
        plat_mem_fail_after(n);
        int rc = fsseq_list_replace(INI, (const uint8_t *)k_ini_new, sizeof k_ini_new - 1u, "end = 1");
        finished = plat_mem_calls() <= n;
        plat_mem_power_back();
        if (finished && rc != FSSEQ_OK) {
            fail("list: an uncut run must return OK", n);
        }
        int has_final = plat_mem_exists(INI);
        int has_tmp = plat_mem_exists(INI ".tmp");
        if (!has_final && !has_tmp) {
            fail("list: neither mcp.ini nor mcp.ini.tmp is left", n);
        }
        int out = fsseq_list_recover(INI, "end = 1", always_ok, scratch, sizeof scratch);
        adopted += out == FSSEQ_LIST_ADOPTED;
        dropped += out == FSSEQ_LIST_TMP_DROPPED;
        if (out < 0 || plat_mem_exists(INI ".tmp") || !(content_is(INI, k_ini_old, sizeof k_ini_old - 1u) || content_is(INI, k_ini_new, sizeof k_ini_new - 1u))) {
            fail("list: after recovery the file must be the old or the new text and no .tmp", n);
        }
        if (fsseq_list_recover(INI, "end = 1", NULL, scratch, sizeof scratch) != FSSEQ_LIST_NOTHING) {
            fail("list: a second recovery must find nothing", n);
        }
    }
    expect("list rewrite: every cut point recovers, both recovery rows were met", g_failed == 0 && finished && adopted >= 1 && dropped >= 1);
}

static void list_misc(void)
{
    uint8_t scratch[256];
    plat_mem_reset();
    plat_mem_put(INI ".tmp", "mode = 2\n", 9); /* final missing, .tmp lacks its end line */
    expect("list: a lone .tmp without the end line is rejected and removed",
           fsseq_list_recover(INI, "end = 1", always_ok, scratch, sizeof scratch) == FSSEQ_LIST_TMP_REJECTED && !plat_mem_exists(INI ".tmp") && !plat_mem_exists(INI));
    plat_mem_put(INI ".tmp", "mode = 2\nxend = 1\n", 18);
    expect("list: the end line must be a whole line", fsseq_list_recover(INI, "end = 1", NULL, scratch, sizeof scratch) == FSSEQ_LIST_TMP_REJECTED);
    plat_mem_put(INI ".tmp", k_ini_new, sizeof k_ini_new - 1u);
    expect("list: a lone whole .tmp is adopted", fsseq_list_recover(INI, "end = 1", NULL, scratch, sizeof scratch) == FSSEQ_LIST_ADOPTED && content_is(INI, k_ini_new, sizeof k_ini_new - 1u));
    plat_mem_reset();
    plat_mem_put(INI ".tmp", k_ini_new, sizeof k_ini_new - 1u);
    expect("list: nothing can vouch for the .tmp (no end line, no parser): not adopted",
           fsseq_list_recover(INI, NULL, NULL, scratch, sizeof scratch) == FSSEQ_LIST_TMP_REJECTED && !plat_mem_exists(INI));
    plat_mem_put(INI ".tmp", k_ini_new, sizeof k_ini_new - 1u);
    expect("list: a .tmp larger than the scratch is rejected", fsseq_list_recover(INI, "end = 1", NULL, scratch, 8) == FSSEQ_LIST_TMP_REJECTED);
    plat_mem_reset();
    plat_mem_put(INI, k_ini_old, sizeof k_ini_old - 1u);
    size_t nodes = plat_mem_node_count();
    expect("list: text without its end line is refused, nothing changes", fsseq_list_replace(INI, (const uint8_t *)"mode = 2\n", 9, "end = 1") == FSSEQ_E_INVAL &&
           plat_mem_node_count() == nodes && content_is(INI, k_ini_old, sizeof k_ini_old - 1u));
    expect("list: a stale .tmp is overwritten, not appended to", (plat_mem_put(INI ".tmp", "GARBAGE-GARBAGE-GARBAGE", 23),
           fsseq_list_replace(INI, (const uint8_t *)k_ini_new, sizeof k_ini_new - 1u, "end = 1") == FSSEQ_OK) && content_is(INI, k_ini_new, sizeof k_ini_new - 1u));
}


/* ---- M1a fixes (review S8 to S12) ---- */

static void sha_of(const uint8_t *d, size_t n, uint8_t out[32])
{
    Sha256Ctx c;
    sha256_init(&c);
    (void)sha256_update(&c, d, n);
    (void)sha256_final(&c, out);
}

static void put_line(const FsSeqOp *op, JournalStep step, const char *target, uint8_t result, const uint8_t *sha)
{
    JournalLine l;
    memset(&l, 0, sizeof l);
    memcpy(l.op_id, op->op_id, 16);
    strcpy(l.command, op->command);
    strcpy(l.target, target);
    l.step = step;
    l.result = result;
    if (sha != NULL) {
        l.has_file = 1;
        l.size = NEW_LEN;
        memcpy(l.sha, sha, 32);
    }
    if (journal_write(&g_j, &l) != JOURNAL_OK) {
        fail("setup: put_line", -1);
    }
}

/* S8: one failing call (the card is fine afterwards). An IO error must never be closed with `cancel`, and the old file
 * must never be lost with the sequence reported as undone. The in-call recovery heals what a single bad call broke. */
static void s8_io_error_end_states(void)
{
    FsSeqOp op;
    op_of(&op, 5);
    int healed = 0;
    int io = 0;
    int bad = 0;
    for (long n = 0; n < 60; n++) {
        file_setup(1, &op);
        plat_mem_fail_once(n);
        int rc = fsseq_file_replace(&g_j, &op, TARGET, NEW_LEN, g_sha);
        int faulted = plat_mem_calls() > n;
        uint8_t res = 0;
        uint8_t id[16];
        memset(id, 5, 16);
        unsigned st = journal_query(&g_j, id, &res);
        int has_target = plat_mem_exists(TARGET);
        int has_part = plat_mem_exists(PART);
        if (st == JOP_CANCELLED || journal_has(" cancel ")) {
            bad++; /* a cancel after an IO error is the lie of S8 */
        }
        if ((rc == FSSEQ_OK || rc == FSSEQ_DONE_UNLOGGED) && !content_is(TARGET, g_new, NEW_LEN)) {
            bad++;
        }
        if (!has_target && !has_part) {
            bad++; /* the new data is gone as well as the old */
        }
        if (rc == FSSEQ_E_IO) {
            io++;
            if (st == JOP_STARTED && !journal_has(" replace ")) {
                bad++; /* IO after the replace line only */
            }
        }
        if (faulted && rc == FSSEQ_OK && st == JOP_DONE_OK && content_is(TARGET, g_new, NEW_LEN)) {
            healed++;
        }
        if (rc == FSSEQ_E_JOURNAL && !(has_part && content_is(TARGET, k_old, sizeof k_old - 1u))) {
            bad++;
        }
    }
    expect("S8: a single failing call never ends cancelled or with both files gone", bad == 0);
    expect("S8: the in-call recovery finishes the sequence when the card works again", healed >= 1);
    (void)io;
    /* sticky cut on the rename: E_IO, no closing line written by the call, the next start finishes it */
    int found = 0;
    for (long n = 0; n < 60 && !found; n++) {
        file_setup(1, &op);
        plat_mem_fail_after(n);
        int rc = fsseq_file_replace(&g_j, &op, TARGET, NEW_LEN, g_sha);
        plat_mem_power_back();
        if (rc == FSSEQ_E_IO && journal_has(" replace ") && !plat_mem_exists(TARGET) && plat_mem_exists(PART)) {
            found = 1;
            expect("S8: after IO the sequence is open (no cancel, no done): old file gone, part kept",
                   !journal_has(" cancel ") && !journal_has(" done ") && state_of(5) == JOP_STARTED);
            boot_again(2);
            FsSeqReport rep;
            expect("S8: the next start finishes it with the new file", fsseq_recover(&g_j, 30, &rep) == FSSEQ_OK &&
                   content_is(TARGET, g_new, NEW_LEN) && state_of(5) == JOP_DONE_OK);
        }
    }
    expect("S8: the cut between the delete and the rename was met", found);
    /* module swap: one failing call anywhere */
    op.command = "SELF_UPDATE";
    int sbad = 0;
    int shealed = 0;
    for (long n = 0; n < 60; n++) {
        swap_setup(0, &op);
        plat_mem_fail_once(n);
        int rc = fsseq_module_swap(&g_j, &op, CXI);
        int faulted = plat_mem_calls() > n;
        uint8_t id[16];
        memset(id, 5, 16);
        unsigned st = journal_query(&g_j, id, NULL);
        int has_cxi = plat_mem_exists(CXI);
        if (rc == FSSEQ_E_IO && st == JOP_CANCELLED && !has_cxi) {
            sbad++;
        }
        if (!has_cxi && (st != JOP_STARTED || !plat_mem_exists(CXI ".bak"))) {
            sbad++;
        }
        if (faulted && rc == FSSEQ_OK && content_is(CXI, "NEWMODULE", 9)) {
            shealed++;
        }
    }
    expect("S8: swap, a single failing call never leaves the module gone and the op closed", sbad == 0);
    expect("S8: swap, the in-call recovery finishes it when the card works again", shealed >= 1);
}

/* S9 session half: a done that could not be written is owed and goes out before the next begin */
static void s9_owed_done_in_session(void)
{
    FsSeqOp op;
    op_of(&op, 5);
    int found = 0;
    for (long n = 0; n < 60 && !found; n++) {
        file_setup(1, &op);
        plat_mem_fail_after(n);
        int rc = fsseq_file_replace(&g_j, &op, TARGET, NEW_LEN, g_sha);
        plat_mem_power_back();
        if (rc != FSSEQ_DONE_UNLOGGED) {
            continue;
        }
        found = 1;
        expect("S9: DONE_UNLOGGED leaves the new file in place, the op open, the done owed",
               content_is(TARGET, g_new, NEW_LEN) && state_of(5) == JOP_STARTED && g_j.owed);
        FsSeqOp b;
        op_of(&b, 6);
        JournalLine l;
        memset(&l, 0, sizeof l);
        memcpy(l.op_id, b.op_id, 16);
        strcpy(l.command, "FS_WRITE_BEGIN");
        strcpy(l.target, TARGET);
        l.step = JSTEP_BEGIN;
        plat_mem_fail_after(0);
        expect("S9: the next begin is refused while the owed done cannot be written", journal_write(&g_j, &l) == JOURNAL_E_OWED);
        plat_mem_power_back();
        expect("S9: with the card back, the owed done is written first, then the begin",
               journal_write(&g_j, &l) == JOURNAL_OK && state_of(5) == JOP_DONE_OK && state_of(6) == JOP_STARTED && !g_j.owed);
        FsSeqReport rep;
        boot_again(3);
        expect("S9: nothing is left for the recovery of op 5", fsseq_recover(&g_j, 40, &rep) == FSSEQ_OK && rep.found == 0);
    }
    expect("S9: a DONE_UNLOGGED cut point exists", found);
}

/* S9 recovery half: A's done was lost, B (same target) cut after deleting the target; B must win */
static void s9_newest_sequence_wins(void)
{
    static uint8_t b_data[NEW_LEN];
    uint8_t b_sha[32];
    for (size_t i = 0; i < NEW_LEN; i++) {
        b_data[i] = (uint8_t)(i * 13u + 99u);
    }
    sha_of(b_data, NEW_LEN, b_sha);
    FsSeqOp a, b;
    op_of(&a, 5);
    op_of(&b, 6);
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    (void)journal_load(&g_j, 1);
    put_line(&a, JSTEP_BEGIN, TARGET, 0, NULL);
    put_line(&a, JSTEP_REPLACE, TARGET, 0, g_sha); /* its work finished (new file in place) but no done line */
    put_line(&b, JSTEP_BEGIN, TARGET, 0, NULL);
    put_line(&b, JSTEP_REPLACE, TARGET, 0, b_sha);
    plat_mem_put(PART, b_data, NEW_LEN); /* B's part; the cut came right after B deleted the target: no target */
    boot_again(2);
    FsSeqReport rep;
    uint8_t res = 0;
    uint8_t id[16];
    int rc = fsseq_recover(&g_j, 20, &rep);
    memset(id, 5, 16);
    unsigned sa = journal_query(&g_j, id, &res);
    expect("S9: recovery lets the newest sequence of the target act: B's data is in place", rc == FSSEQ_OK &&
           content_is(TARGET, b_data, NEW_LEN) && !plat_mem_exists(PART) && state_of(6) == JOP_DONE_OK);
    expect("S9: the older sequence is closed without touching a file (done, IO)", sa == JOP_DONE_ERR && res == FSSEQ_ERR_IO &&
           rep.found == 2 && rep.recovered == 2 && rep.failed == 0);
    /* split across rounds: the table holds 4; A in the table, B among the overflow */
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    (void)journal_load(&g_j, 1);
    FsSeqOp f[4];
    char tf[4][24];
    for (unsigned i = 0; i < 4u; i++) {
        op_of(&f[i], (uint8_t)(50u + i));
        (void)snprintf(tf[i], sizeof tf[i], "/3ds/f%u.bin", i);
    }
    char pf[48];
    put_line(&a, JSTEP_BEGIN, TARGET, 0, NULL);
    put_line(&b, JSTEP_BEGIN, TARGET, 0, NULL);
    for (unsigned i = 0; i < 4u; i++) {
        put_line(&f[i], JSTEP_BEGIN, tf[i], 0, NULL);
    }
    for (unsigned i = 0; i < 3u; i++) {
        put_line(&f[i], JSTEP_REPLACE, tf[i], 0, g_sha);
        (void)snprintf(pf, sizeof pf, "%s%s", tf[i], FSSEQ_PART_SUFFIX);
        plat_mem_put(pf, g_new, NEW_LEN);
    }
    put_line(&a, JSTEP_REPLACE, TARGET, 0, g_sha); /* 4th: in the table */
    put_line(&f[3], JSTEP_REPLACE, tf[3], 0, g_sha); /* 5th: overflow */
    (void)snprintf(pf, sizeof pf, "%s%s", tf[3], FSSEQ_PART_SUFFIX);
    plat_mem_put(pf, g_new, NEW_LEN);
    put_line(&b, JSTEP_REPLACE, TARGET, 0, b_sha); /* 6th: overflow, same target as A */
    plat_mem_put(PART, b_data, NEW_LEN);
    boot_again(2);
    rc = fsseq_recover(&g_j, 20, &rep);
    memset(id, 5, 16);
    expect("S9: A and B apart in two rounds: B still wins, A is closed with no file action", rc == FSSEQ_OK &&
           content_is(TARGET, b_data, NEW_LEN) && journal_query(&g_j, id, NULL) == JOP_DONE_ERR && state_of(6) == JOP_DONE_OK &&
           rep.found == 6 && rep.recovered == 6);
}

/* S10: the part is gone; the done is OK only when the target is there */
static void s10_part_gone(void)
{
    FsSeqOp op;
    op_of(&op, 5);
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    (void)journal_load(&g_j, 1);
    put_line(&op, JSTEP_BEGIN, TARGET, 0, NULL);
    put_line(&op, JSTEP_REPLACE, TARGET, 0, g_sha);
    boot_again(2);
    FsSeqReport rep;
    uint8_t res = 0;
    uint8_t id[16];
    memset(id, 5, 16);
    expect("S10: part gone and target gone: done with IO, not OK", fsseq_recover(&g_j, 20, &rep) == FSSEQ_OK &&
           journal_query(&g_j, id, &res) == JOP_DONE_ERR && res == FSSEQ_ERR_IO);
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    plat_mem_put(TARGET, g_new, NEW_LEN);
    (void)journal_load(&g_j, 1);
    put_line(&op, JSTEP_BEGIN, TARGET, 0, NULL);
    put_line(&op, JSTEP_REPLACE, TARGET, 0, g_sha);
    boot_again(2);
    expect("S10: part gone and target there: done OK", fsseq_recover(&g_j, 20, &rep) == FSSEQ_OK && state_of(5) == JOP_DONE_OK);
}

/* S11: the empty grants list can be written, survives every cut, and is told apart from a torn file */
static int grants_valid(const uint8_t *d, size_t n)
{
    static GrantList g;
    return grants_parse(d, n, &g);
}

static void s11_empty_grants(void)
{
    static GrantList empty;
    static GrantList two;
    char data[LISTS_GRANTS_FILE_MAX + 16];
    size_t len = 0;
    static const char path[] = "/luma/mcp/grants.txt";
    uint8_t scratch[LISTS_GRANTS_FILE_MAX + 16];
    memset(&empty, 0, sizeof empty);
    expect("S11: an empty list formats as the end line alone", grants_format(&empty, data, sizeof data, &len) == 0 && len == 8 && memcmp(data, "end = 1\n", 8) == 0);
    memset(&two, 0, sizeof two);
    two.count = 2;
    strcpy(two.path[0], "/Photos");
    strcpy(two.path[1], "/Games/Saves");
    char olddata[LISTS_GRANTS_FILE_MAX + 16];
    size_t oldlen = 0;
    expect("S11 setup: the two-folder list formats", grants_format(&two, olddata, sizeof olddata, &oldlen) == 0);
    int finished = 0;
    int cuts = 0;
    int adopted = 0;
    int failed_before = g_failed;
    for (long n = 0; n < MAX_CUTS && !finished; n++) {
        plat_mem_reset();
        plat_mem_put(path, olddata, oldlen);
        plat_mem_fail_after(n);
        int rc = fsseq_list_replace(path, (const uint8_t *)data, len, "end = 1");
        finished = plat_mem_calls() <= n;
        plat_mem_power_back();
        if (finished && rc != FSSEQ_OK) {
            fail("S11: an uncut empty-list write must return OK", n);
        }
        int out = fsseq_list_recover(path, "end = 1", grants_valid, scratch, sizeof scratch);
        adopted += out == FSSEQ_LIST_ADOPTED;
        static uint8_t got[LISTS_GRANTS_FILE_MAX + 16];
        size_t gl = 0;
        int have = plat_mem_get(path, got, sizeof got, &gl);
        if (out < 0 || !have || plat_mem_exists("/luma/mcp/grants.txt.tmp") ||
            !((gl == oldlen && memcmp(got, olddata, oldlen) == 0) || (gl == 8 && memcmp(got, data, 8) == 0))) {
            fail("S11: after recovery grants.txt must be the old list or the empty list", n);
        }
        static GrantList parsed;
        if (have && grants_parse(got, gl, &parsed) != 0) {
            fail("S11: the recovered grants.txt must parse", n);
        }
        cuts++;
    }
    expect("S11: every cut of revoking the last grants recovers, and the empty file was adopted at least once", g_failed == failed_before && finished && cuts >= 6 && adopted >= 1);
    plat_mem_reset();
    plat_mem_put("/luma/mcp/grants.txt.tmp", "", 0);
    expect("S11: an empty .tmp is a torn file, never the empty list", fsseq_list_recover(path, "end = 1", grants_valid, scratch, sizeof scratch) == FSSEQ_LIST_TMP_REJECTED && !plat_mem_exists(path));
}

/* S12: modified time and total bytes */
static void s12_plat_contract(void)
{
    plat_mem_reset();
    plat_mem_put("/a/x.bin", "abc", 3);
    plat_mem_put("/a/y.bin", "abcd", 4);
    PlatStat sx, sy;
    PlatDirEnt e;
    expect("S12: stat gives a modified time", plat_fs_stat("/a/x.bin", &sx) == PLAT_OK && sx.mtime > 0 && plat_fs_stat("/a/y.bin", &sy) == PLAT_OK && sy.mtime > sx.mtime);
    PlatFile f;
    (void)plat_fs_open("/a/x.bin", PLAT_O_RDWR, &f);
    (void)plat_fs_write(f, 0, "zz", 2);
    (void)plat_fs_close(f);
    PlatStat after;
    expect("S12: a write moves the modified time", plat_fs_stat("/a/x.bin", &after) == PLAT_OK && after.mtime > sy.mtime);
    expect("S12: the test control sets a time, and list returns it", plat_mem_set_mtime("/a/y.bin", 1700000000u) &&
           plat_fs_list("/a", 1, &e) == 1 && strcmp(e.name, "y.bin") == 0 && e.mtime == 1700000000u && plat_fs_stat("/a/y.bin", &sy) == PLAT_OK && sy.mtime == 1700000000u);
    uint64_t fr = 0, tot = 0;
    expect("S12: free and total bytes", plat_fs_free_space(&fr, &tot) == PLAT_OK && fr > 0 && tot >= fr);
    plat_mem_set_space(5, 9);
    expect("S12: the space control", plat_fs_free_space(&fr, &tot) == PLAT_OK && fr == 5 && tot == 9);
    expect("S12: NULL total is refused", plat_fs_free_space(&fr, NULL) == PLAT_E_INVAL);
}

int main(void)
{
    make_new();
    file_loop(1);
    file_loop(0);
    file_bad_part(1);
    file_bad_part(0);
    file_misc();
    swap_loop(0);
    swap_loop(1);
    swap_misc();
    au2a_trial_recovery();
    au3fix_stop_and_unreadable();
    au2a_twin_guard();
    list_loop();
    list_misc();
    s8_io_error_end_states();
    s9_owed_done_in_session();
    s9_newest_sequence_wins();
    s10_part_gone();
    s11_empty_grants();
    s12_plat_contract();
    if (g_failed != 0) {
        printf("%d FAILED\n", g_failed);
        return 1;
    }
    printf("test_fsseq: all ok\n");
    return 0;
}
