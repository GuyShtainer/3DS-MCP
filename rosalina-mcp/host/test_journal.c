/* SPDX-License-Identifier: GPL-3.0-or-later
 * journal.c on the in-memory card: the strict line form, a failed `begin` (nothing changes), rotation, a bad line,
 * a torn tail, the op ring and its eviction, and every row of the OP_QUERY table that is answered from memory.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/journal.h"
#include "plat_mem.h"

static int g_failed;
static Journal g_j;
static Journal g_j2;

static void expect(const char *name, int cond)
{
    if (!cond) {
        printf("FAIL %s\n", name);
        g_failed++;
    } else {
        printf("ok   %s\n", name);
    }
}

static void set_id(uint8_t id[16], uint32_t boot, uint32_t line, uint8_t seed)
{
    for (unsigned i = 0; i < 4u; i++) {
        id[i] = (uint8_t)(boot >> (8u * i));
        id[4u + i] = (uint8_t)(line >> (8u * i));
    }
    for (unsigned i = 0; i < 8u; i++) {
        id[8u + i] = (uint8_t)(seed + i * 7u);
    }
}

/* seed2 makes the 8 random bytes unique past 256 ops */
static void mk(JournalLine *l, uint8_t seed, uint8_t seed2, JournalStep step, uint8_t result)
{
    memset(l, 0, sizeof *l);
    set_id(l->op_id, 0, 0, seed);
    l->op_id[15] = seed2;
    strcpy(l->command, "FS_DELETE");
    strcpy(l->target, "/3ds/a b%c.txt");
    l->step = step;
    l->result = result;
    l->secs = 77;
}

/* the id mk() builds for (seed, seed2), for queries */
static void qid(uint8_t id[16], uint8_t seed, uint8_t seed2, uint32_t boot, uint32_t line)
{
    set_id(id, boot, line, seed);
    id[15] = seed2;
}

static void fresh(void)
{
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    (void)journal_load(&g_j, 1);
}

static void parse_cases(void)
{
    const char *id = "000000000000000000000000000000aa";
    char good[300];
    JournalLine l;
    (void)snprintf(good, sizeof good, "5 2 99 %s FS_WRITE /3ds/a%%20b%%25c replace 0 12 %s", id,
                   "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff");
    expect("parse: a good file-write line", journal_parse_line(good, strlen(good), &l) == 0 && l.has_file && l.size == 12 &&
           l.step == JSTEP_REPLACE && strcmp(l.target, "/3ds/a b%c") == 0 && l.sha[0] == 0x00 && l.sha[31] == 0xff);
    char fmt[JOURNAL_LINE_MAX + 1];
    int n = journal_format_line(&l, fmt, sizeof fmt);
    expect("format reproduces the line", n > 0 && (size_t)n == strlen(good) + 1u && memcmp(fmt, good, strlen(good)) == 0 && fmt[n - 1] == '\n');
    const char *bad[] = {
        "05 2 99 %s C /a begin 0",                  /* leading zero */
        "5 2 99 %s C /a begin 0 ",                  /* trailing space */
        "5 2 99  %s C /a begin 0",                  /* empty field */
        "0 2 99 %s C /a begin 0",                   /* line 0 */
        "5 2 99 %s C /a begin 256",                 /* result over 255 */
        "5 2 99 %s C /a begin -1",                  /* sign */
        "5 2 4294967296 %s C /a begin 0",           /* over u32 */
        "5 2 99 %s C /a bogus 0",                   /* unknown step */
        "5 2 99 %s C /a Begin 0",                   /* case */
        "5 2 99 %s C /a%%2 begin 0",                /* cut escape */
        "5 2 99 %s C /a%%zz begin 0",               /* bad escape */
        "5 2 99 %s C /a%%41 begin 0",               /* only %20 and %25 exist */
        "5 2 99 %s C %%20 begin 0",                 /* target is only a space: valid escape, but see below */
        "5 2 99 %s C /a commit",                    /* too few fields */
        "5 2 99 %s C /a commit 0 3 00",             /* wrong tail */
        "5 2 99 %s C /a commit 0 3 0011223344556677889900112233445566778899001122334455667788990011", /* extra only on begin/replace */
        "5 2 99 %s C /a begin 0 3 0011",            /* short hash */
        "5 2 99 %s C /a begin 0 3 0011223344556677889900112233445566778899001122334455667788990011",  /* 64 chars but uppercase check below */
        "5 2 99 %s C\x01 /a begin 0",               /* control byte */
        "5 2 99 %s C/ /a begin 0",                  /* bad command char */
        "5 2 99 %s C /a begin 0\r",                 /* CR */
        "%.0s5 2 99 ZZ000000000000000000000000000000 C /a begin 0",
        "%.0s5 2 99 0000000000000000000000000000AA00 C /a begin 0", /* upper-case hex */
        "%.0s5 2 99 000000000000000000000000000000 C /a begin 0",   /* short id */
    };
    int rejected = 0;
    int total = 0;
    for (size_t i = 0; i < sizeof bad / sizeof bad[0]; i++) {
        char buf[300];
        (void)snprintf(buf, sizeof buf, bad[i], id);
        total++;
        /* "%20" alone as the target and the 64-char lower-case hash are the two lines that ARE valid */
        int ok = journal_parse_line(buf, strlen(buf), &l) == 0;
        rejected += !ok;
        if (ok && i != 12u && i != 17u) {
            printf("FAIL parse: accepted bad line %zu: %s\n", i, buf);
            g_failed++;
        }
    }
    expect("parse: every malformed line is refused", rejected == total - 2);
    JournalLine w;
    mk(&w, 1, 0, JSTEP_BEGIN, 0);
    w.target[0] = '\0';
    expect("format: empty target is refused", journal_format_line(&w, fmt, sizeof fmt) == JOURNAL_E_INVAL);
    mk(&w, 1, 0, JSTEP_BEGIN, 0);
    strcpy(w.target, "/a\tb");
    expect("format: control byte in target is refused", journal_format_line(&w, fmt, sizeof fmt) == JOURNAL_E_INVAL);
    mk(&w, 1, 0, JSTEP_COMMIT, 0);
    w.has_file = 1;
    expect("format: file fields on a commit line are refused", journal_format_line(&w, fmt, sizeof fmt) == JOURNAL_E_INVAL);
    mk(&w, 1, 0, JSTEP_BEGIN, 0);
    memset(w.target, 'x', 255);
    w.target[255] = '\0';
    expect("format: 255-byte target fits", journal_format_line(&w, fmt, sizeof fmt) > 0);
}

static void basic(void)
{
    fresh();
    JournalLine l;
    mk(&l, 10, 0, JSTEP_BEGIN, 0);
    expect("write begin", journal_write(&g_j, &l) == JOURNAL_OK && l.line == 1 && l.boot == 1);
    uint8_t id[16];
    memcpy(id, l.op_id, 16);
    expect("started", journal_query(&g_j, id, NULL) == JOP_STARTED);
    mk(&l, 10, 0, JSTEP_COMMIT, 0);
    expect("write commit", journal_write(&g_j, &l) == JOURNAL_OK && l.line == 2);
    expect("still started after a middle step", journal_query(&g_j, id, NULL) == JOP_STARTED);
    mk(&l, 10, 0, JSTEP_DONE, 0);
    expect("write done", journal_write(&g_j, &l) == JOURNAL_OK && journal_current_line(&g_j) == 3);
    uint8_t res = 99;
    expect("done ok", journal_query(&g_j, id, &res) == JOP_DONE_OK && res == 0);
    mk(&l, 11, 0, JSTEP_BEGIN, 0);
    (void)journal_write(&g_j, &l);
    mk(&l, 11, 0, JSTEP_DONE, 15);
    (void)journal_write(&g_j, &l);
    mk(&l, 12, 0, JSTEP_BEGIN, 0);
    (void)journal_write(&g_j, &l);
    mk(&l, 12, 0, JSTEP_CANCEL, 0);
    (void)journal_write(&g_j, &l);
    mk(&l, 13, 0, JSTEP_BEGIN, 0);
    (void)journal_write(&g_j, &l);
    mk(&l, 13, 0, JSTEP_CANCEL_AT_BOOT, 0);
    (void)journal_write(&g_j, &l);
    qid(id, 11, 0, 0, 0);
    expect("done with error", journal_query(&g_j, id, &res) == JOP_DONE_ERR && res == 15);
    qid(id, 12, 0, 0, 0);
    expect("cancel", journal_query(&g_j, id, NULL) == JOP_CANCELLED);
    qid(id, 13, 0, 0, 0);
    expect("cancel-at-boot", journal_query(&g_j, id, NULL) == JOP_CANCELLED);
    /* a new boot reads the same answers from the files */
    expect("reload", journal_load(&g_j2, 2) == JOURNAL_OK && g_j2.next_line == journal_current_line(&g_j) + 1u &&
           g_j2.boot_first_line == g_j2.next_line && !g_j2.parse_failed && !g_j2.unreadable);
    qid(id, 11, 0, 0, 0);
    expect("reload: done with error", journal_query(&g_j2, id, &res) == JOP_DONE_ERR && res == 15);
    qid(id, 12, 0, 0, 0);
    expect("reload: cancel", journal_query(&g_j2, id, NULL) == JOP_CANCELLED);
    qid(id, 10, 0, 0, 0);
    expect("reload: done ok", journal_query(&g_j2, id, NULL) == JOP_DONE_OK);
    set_id(id, 1, 7, 200);
    expect("not seen: line at or above the oldest", journal_query(&g_j2, id, NULL) == JOP_NOT_SEEN);
    set_id(id, 3, 7, 200);
    expect("unknown: boot count ahead", journal_query(&g_j2, id, NULL) == JOP_UNKNOWN);
    set_id(id, 2, 99, 200);
    expect("op id ahead in line is refused", !journal_op_id_ok(&g_j2, id));
    set_id(id, 2, journal_current_line(&g_j2), 200);
    expect("op id at the current line is fine", journal_op_id_ok(&g_j2, id));
    set_id(id, 3, 1, 200);
    expect("op id ahead in boot is refused", !journal_op_id_ok(&g_j2, id));
}

/* A `begin` that cannot be written: at every cut point, nothing changes and the next write works. */
static void failed_begin(void)
{
    int cuts = 0;
    for (long n = 0; n < 40; n++) {
        fresh();
        JournalLine l;
        mk(&l, 1, 0, JSTEP_BEGIN, 0);
        (void)journal_write(&g_j, &l);
        mk(&l, 1, 0, JSTEP_DONE, 0);
        (void)journal_write(&g_j, &l);
        Journal before = g_j;
        size_t nodes = plat_mem_node_count();
        plat_mem_fail_after(n);
        mk(&l, 2, 0, JSTEP_BEGIN, 0);
        int rc = journal_write(&g_j, &l);
        plat_mem_power_back();
        if (rc == JOURNAL_OK) {
            expect("failed begin: the loop reached a clean write", n > 0 && g_j.next_line == before.next_line + 1u);
            break;
        }
        cuts++;
        uint8_t id[16];
        qid(id, 2, 0, 0, 0);
        if (rc != JOURNAL_E_IO || g_j.next_line != before.next_line + 1u || g_j.ring_count != before.ring_count ||
            journal_query(&g_j, id, NULL) != JOP_NOT_SEEN || plat_mem_node_count() != nodes) {
            printf("FAIL failed begin at cut %ld changed state\n", n);
            g_failed++;
        }
        /* the next write works and the number is not reused; a reload finds no phantom begin */
        mk(&l, 3, 0, JSTEP_BEGIN, 0);
        if (journal_write(&g_j, &l) != JOURNAL_OK || l.line != before.next_line + 1u) {
            printf("FAIL failed begin at cut %ld: next write\n", n);
            g_failed++;
        }
        if (journal_load(&g_j2, 2) != JOURNAL_OK || g_j2.next_line != before.next_line + 2u || g_j2.unreadable) {
            printf("FAIL failed begin at cut %ld: reload\n", n);
            g_failed++;
        }
        if (journal_query(&g_j2, id, NULL) == JOP_STARTED) {
            printf("FAIL failed begin at cut %ld: phantom begin\n", n);
            g_failed++;
        }
    }
    expect("failed begin: every cut point refused cleanly", cuts >= 3 && g_failed == 0);
    fresh();
    JournalLine l;
    mk(&l, 4, 0, JSTEP_BEGIN, 0);
    Journal before = g_j;
    plat_mem_fail_once(plat_mem_calls() + 1); /* the 2nd call from here (the write) fails once; the card is fine afterwards */
    int rc = journal_write(&g_j, &l);
    expect("one failed call: refused, ring untouched, number burned", rc == JOURNAL_E_IO && g_j.next_line == before.next_line + 1u && g_j.ring_count == 0);
    expect("then the retry goes through under a new number", journal_write(&g_j, &l) == JOURNAL_OK && l.line == 2 && g_j.ring_count == 1);
    plat_mem_power_back();
    expect("reload after the retry has no bad line", journal_load(&g_j2, 2) == JOURNAL_OK && g_j2.next_line == 3 && !g_j2.parse_failed);
}

static void torn_tail(void)
{
    fresh();
    JournalLine l;
    mk(&l, 1, 0, JSTEP_BEGIN, 0);
    (void)journal_write(&g_j, &l);
    uint8_t buf[4096];
    size_t len = 0;
    (void)plat_mem_get(JOURNAL_LOG, buf, sizeof buf, &len);
    memcpy(buf + len, "2 1 5 0000", 10);
    plat_mem_put(JOURNAL_LOG, buf, len + 10u);
    expect("torn tail: load flags a bad line", journal_load(&g_j, 2) == JOURNAL_OK && g_j.parse_failed && g_j.next_line == 2);
    mk(&l, 2, 0, JSTEP_BEGIN, 0);
    expect("torn tail: the next write closes the torn line first", journal_write(&g_j, &l) == JOURNAL_OK && l.line == 2);
    expect("torn tail: reload finds both good lines", journal_load(&g_j2, 3) == JOURNAL_OK && g_j2.next_line == 3 && g_j2.ring_count == 2);
    uint8_t id[16];
    qid(id, 2, 0, 1, 0);
    expect("torn tail: the op after it is in the ring", journal_query(&g_j2, id, NULL) == JOP_STARTED);
    qid(id, 99, 0, 1, 0);
    expect("bad line: an id from before this boot is unknown", journal_query(&g_j2, id, NULL) == JOP_UNKNOWN);
    qid(id, 99, 0, 3, 3);
    expect("bad line: an id from this boot is not seen", journal_query(&g_j2, id, NULL) == JOP_NOT_SEEN);
}

static void bad_lines(void)
{
    fresh();
    const char *text =
        "1 1 5 00000000000000000000000000000001 A /a begin 0\n"
        "garbage here\n"
        "\n"
        "2 1 5 00000000000000000000000000000002 A /a begin 0\n"
        "2 1 5 00000000000000000000000000000003 A /a begin 0\n" /* number does not rise */
        "1 1 5 00000000000000000000000000000004 A /a begin 0\n"
        "3 1 5 00000000000000000000000000000002 A /a done 0\n";
    plat_mem_put(JOURNAL_LOG, text, strlen(text));
    expect("bad lines: load keeps the good ones", journal_load(&g_j, 2) == JOURNAL_OK && g_j.parse_failed && g_j.next_line == 4 && g_j.ring_count == 2);
    uint8_t id[16];
    set_id(id, 0, 0, 0);
    id[8] = id[9] = id[10] = id[11] = id[12] = id[13] = id[14] = 0;
    id[15] = 2;
    expect("bad lines: op 2 is done", journal_query(&g_j, id, NULL) == JOP_DONE_OK);
    id[15] = 3;
    expect("bad lines: the out-of-order line did not count", journal_query(&g_j, id, NULL) != JOP_STARTED);
    /* a line over the cap is one bad line, and the next line is still read */
    char big[1500];
    memset(big, 'a', sizeof big);
    big[sizeof big - 1u] = '\n';
    uint8_t file[2200];
    memcpy(file, big, sizeof big);
    const char *tail = "1 1 5 00000000000000000000000000000009 A /a begin 0\n";
    memcpy(file + sizeof big, tail, strlen(tail));
    plat_mem_put(JOURNAL_LOG, file, sizeof big + strlen(tail));
    expect("long line: skipped, next line kept", journal_load(&g_j, 2) == JOURNAL_OK && g_j.parse_failed && g_j.ring_count == 1);
    plat_mem_reset();
    plat_mem_mkdirs(JOURNAL_DIR);
    expect("history gone on a later boot is flagged", journal_load(&g_j, 5) == JOURNAL_OK && g_j.parse_failed && g_j.next_line == 1);
    expect("first boot with no files is clean", journal_load(&g_j, 1) == JOURNAL_OK && !g_j.parse_failed);
}

static void ring(void)
{
    fresh();
    JournalLine l;
    int ok = 1;
    for (unsigned i = 0; i < 600u; i++) {
        mk(&l, (uint8_t)i, (uint8_t)(i >> 8), JSTEP_BEGIN, 0);
        ok = ok && journal_write(&g_j, &l) == JOURNAL_OK;
    }
    expect("ring: 600 begins written", ok && g_j.next_line == 601);
    expect("ring: holds the newest 512", g_j.ring_count == JOURNAL_RING_CAP && g_j.evicted && g_j.ring_oldest_line == 89);
    uint8_t id[16];
    qid(id, 0, 0, 1, 0);
    expect("ring: the evicted op is unknown", journal_query(&g_j, id, NULL) == JOP_UNKNOWN);
    set_id(id, 1, 88, 77);
    id[15] = 7;
    expect("ring: a line older than the oldest is unknown", journal_query(&g_j, id, NULL) == JOP_UNKNOWN);
    set_id(id, 1, 89, 77);
    id[15] = 7;
    expect("ring: a line at the oldest and not in the ring is not seen", journal_query(&g_j, id, NULL) == JOP_NOT_SEEN);
    set_id(id, 0, 0, (uint8_t)599);
    id[15] = (uint8_t)(599 >> 8);
    expect("ring: the newest is there", journal_query(&g_j, id, NULL) == JOP_STARTED);
    expect("ring: reload from the files gives the same window", journal_load(&g_j2, 2) == JOURNAL_OK && g_j2.ring_count == JOURNAL_RING_CAP && g_j2.ring_oldest_line == 89);
}

static void rotation(void)
{
    fresh();
    JournalLine l;
    uint32_t rotated_at = 0;
    for (unsigned i = 0; i < 1300u && rotated_at == 0; i++) {
        mk(&l, (uint8_t)i, 0, JSTEP_COMMIT, 0);
        memset(l.target, 'p', 255);
        l.target[0] = '/';
        l.target[255] = '\0';
        if (journal_write(&g_j, &l) != JOURNAL_OK) {
            printf("FAIL rotation: write %u\n", i);
            g_failed++;
            return;
        }
        if (plat_mem_exists(JOURNAL_PREV)) {
            rotated_at = l.line;
        }
    }
    static uint8_t buf[300000];
    size_t len = 0;
    expect("rotation: journal.1 appears once the log would pass 256 KB", rotated_at > 300u && plat_mem_get(JOURNAL_PREV, buf, sizeof buf, &len) && len <= JOURNAL_ROTATE_BYTES && len > JOURNAL_ROTATE_BYTES - 1024u);
    expect("rotation: the new log starts with the line that did not fit", plat_mem_get(JOURNAL_LOG, buf, sizeof buf, &len) && len > 0 && len < 2000u && g_j.log_first_line == rotated_at);
    expect("rotation: numbers continue across the files on reload", journal_load(&g_j2, 2) == JOURNAL_OK && g_j2.next_line == rotated_at + 1u && !g_j2.parse_failed);
    for (unsigned i = 0; i < 900u; i++) { /* a second rotation drops the first journal.1: two files kept */
        mk(&l, 0, 0, JSTEP_COMMIT, 0);
        memset(l.target, 'p', 255);
        l.target[0] = '/';
        l.target[255] = '\0';
        (void)journal_write(&g_j, &l);
    }
    expect("rotation: only two files are kept", journal_load(&g_j2, 3) == JOURNAL_OK && g_j2.next_line == g_j.next_line &&
           !g_j2.parse_failed);
    expect("rotation: the dropped lines are not claimed", g_j2.ring_oldest_line > 1u);
}

int main(void)
{
    parse_cases();
    basic();
    failed_begin();
    torn_tail();
    bad_lines();
    ring();
    rotation();
    if (g_failed != 0) {
        printf("%d FAILED\n", g_failed);
        return 1;
    }
    printf("test_journal: all ok\n");
    return 0;
}
