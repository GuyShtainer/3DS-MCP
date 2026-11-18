/* SPDX-License-Identifier: GPL-3.0-or-later
 * The three replace sequences of PLAN 6.2a, each run with the power cut after call 1, 2, 3, ... on the in-memory
 * card (which refuses a rename onto an existing name), then the start-up recovery, then the end state checked against
 * the table of 6.2a.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/fsseq.h"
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
    list_loop();
    list_misc();
    if (g_failed != 0) {
        printf("%d FAILED\n", g_failed);
        return 1;
    }
    printf("test_fsseq: all ok\n");
    return 0;
}
