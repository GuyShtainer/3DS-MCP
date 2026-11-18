/* SPDX-License-Identifier: GPL-3.0-or-later
 * owned.txt, grants.txt and epoch (PLAN 9.1): good files, every refusal (each must leave an empty list), the
 * writers' round trip, and a fuzz run of 10,000 inputs per parser under the sanitizers.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/lists.h"

static int g_failed;
static int g_checks;

static void expect(int cond, const char *what)
{
    g_checks++;
    if (!cond) {
        printf("FAIL %s\n", what);
        g_failed++;
    }
}

static uint64_t g_rng = 0xA24BAED4963EE407ull;

static uint32_t rnd(void)
{
    g_rng ^= g_rng << 13;
    g_rng ^= g_rng >> 7;
    g_rng ^= g_rng << 17;
    return (uint32_t)(g_rng >> 16);
}

#define U8(s) ((const uint8_t *)(s))
#define END "end = 1\n" /* the whole-file end line of owned.txt and grants.txt (S11) */

/* text + END into a static buffer (for the "bad" helpers: the end line is there, the rest is what is wrong) */
static const char *with_end(const char *text)
{
    static char b[LISTS_OWNED_FILE_MAX + 64u];
    (void)snprintf(b, sizeof b, "%s%s", text, END);
    return b;
}

/* ---- owned.txt ---- (compared field by field: the entry has padding) */

static int owned_same(const OwnedList *a, const OwnedList *b)
{
    if (a->count != b->count) {
        return 0;
    }
    for (unsigned i = 0; i < a->count; i++) {
        if (a->e[i].id != b->e[i].id || a->e[i].version != b->e[i].version || a->e[i].size != b->e[i].size) {
            return 0;
        }
    }
    return 1;
}

/* an emptied list: count 0 and every byte zero */
static int owned_empty(const OwnedList *l)
{
    static const OwnedList z;
    return memcmp(l, &z, sizeof z) == 0;
}

static void owned_bad(const char *what, const char *text)
{
    OwnedList l;
    memset(&l, 0x77, sizeof l);
    text = with_end(text);
    expect(owned_parse(U8(text), strlen(text), &l) == -1 && owned_empty(&l), what);
}

static void owned_tests(void)
{
    static OwnedList l, l2;
    static char buf[LISTS_OWNED_FILE_MAX + 64u];
    size_t w;
    const char *good = "00040000001a2b00 3 123456\n0004000000ffee00 65535 18446744073709551615\n0004000000000100 0 0\n" END;

    expect(owned_parse(U8(good), strlen(good), &l) == 0 && l.count == 3 && l.e[0].id == 0x00040000001a2b00ull &&
               l.e[0].version == 3 && l.e[0].size == 123456 && l.e[1].version == 65535 &&
               l.e[1].size == UINT64_MAX && l.e[2].version == 0 && l.e[2].size == 0,
           "owned: good file");
    expect(owned_parse(U8(END), 8, &l) == 0 && l.count == 0, "owned: only the end line is the empty list");
    expect(owned_parse(NULL, 0, &l) == -1 && owned_empty(&l), "owned: no file bytes is refused (S11)");
    expect(owned_parse(U8(""), 0, &l) == -1 && owned_empty(&l), "owned: empty file is refused, not an empty list");
    {
        size_t full = strlen(good);
        size_t cut;
        int all = 1;
        for (cut = 0; cut < full; cut++) { /* a file torn anywhere is refused */
            all = all && owned_parse(U8(good), cut, &l) == -1 && owned_empty(&l);
        }
        expect(all, "owned: every proper prefix of a good file is refused");
    }
    owned_bad("owned: end line twice", "end = 1\n");
    expect(owned_parse(U8("00040000001a2b00 3 12\n" "end = 2\n"), 30, &l) == -1, "owned: wrong end line");
    expect(owned_parse(U8("00040000001a2b00 3 12\n" "end = 1\n" "00040000001a2b01 3 12\n"), 52, &l) == -1,
           "owned: data after the end line");
    expect(owned_parse(U8("00040000001a2b00 3 12 end = 1\n"), 30, &l) == -1, "owned: end line not at a line start");
    expect(owned_parse(U8("x"), 1, NULL) == -1, "owned: NULL out");
    expect(owned_parse(NULL, 5, &l) == -1 && owned_empty(&l), "owned: NULL data with length");

    owned_bad("owned: no final newline", "00040000001a2b00 3 12");
    owned_bad("owned: blank line", "00040000001a2b00 3 12\n\n");
    owned_bad("owned: only a newline", "\n");
    owned_bad("owned: CRLF", "00040000001a2b00 3 12\r\n");
    owned_bad("owned: upper-case hex", "00040000001A2B00 3 12\n");
    owned_bad("owned: 15 hex digits", "0004000001a2b00 3 12\n");
    owned_bad("owned: 17 hex digits", "000400000001a2b00 3 12\n");
    owned_bad("owned: non-hex digit", "00040000001g2b00 3 12\n");
    owned_bad("owned: two spaces", "00040000001a2b00  3 12\n");
    owned_bad("owned: tab", "00040000001a2b00\t3 12\n");
    owned_bad("owned: trailing space", "00040000001a2b00 3 12 \n");
    owned_bad("owned: fourth field", "00040000001a2b00 3 12 4\n");
    owned_bad("owned: two fields", "00040000001a2b00 3\n");
    owned_bad("owned: version 65536", "00040000001a2b00 65536 12\n");
    owned_bad("owned: version 6 digits", "00040000001a2b00 000003 12\n");
    owned_bad("owned: version leading zero", "00040000001a2b00 03 12\n");
    owned_bad("owned: version sign", "00040000001a2b00 +3 12\n");
    owned_bad("owned: size sign", "00040000001a2b00 3 -12\n");
    owned_bad("owned: size leading zero", "00040000001a2b00 3 012\n");
    owned_bad("owned: size 2^64", "00040000001a2b00 3 18446744073709551616\n");
    owned_bad("owned: size 21 digits", "00040000001a2b00 3 100000000000000000000\n");
    owned_bad("owned: size hex", "00040000001a2b00 3 0x12\n");
    owned_bad("owned: second line bad", "00040000001a2b00 3 12\n0004000000ffee00 3\n");
    owned_bad("owned: duplicate id", "00040000001a2b00 3 12\n00040000001a2b00 4 13\n");
    {
        static const uint8_t nul[] = "00040000001a2b00 3 1\0" "2\n" END;
        expect(owned_parse(nul, sizeof nul - 1u, &l) == -1 && owned_empty(&l), "owned: NUL inside");
    }

    /* 256 lines fit, 257 do not */
    for (unsigned n = 256; n <= 257; n++) {
        size_t at = 0;
        for (unsigned i = 0; i < n; i++) {
            at += (size_t)snprintf(buf + at, sizeof buf - at, "00040000%08x 1 %u\n", i + 1u, i);
        }
        at += (size_t)snprintf(buf + at, sizeof buf - at, END);
        if (n == 256) {
            expect(owned_parse(U8(buf), at, &l) == 0 && l.count == 256 && l.e[255].size == 255, "owned: 256 lines");
            expect(owned_format(&l, buf, sizeof buf, &w) == 0 && owned_parse(U8(buf), w, &l2) == 0 &&
                       owned_same(&l, &l2),
                   "owned: 256 lines round trip");
        } else {
            expect(owned_parse(U8(buf), at, &l) == -1 && owned_empty(&l), "owned: 257 lines");
        }
    }

    /* writer */
    expect(owned_parse(U8(good), strlen(good), &l) == 0 && owned_format(&l, buf, sizeof buf, &w) == 0 &&
               w == strlen(good) && memcmp(buf, good, w) == 0,
           "owned: format gives the same text");
    for (size_t cap = 0; cap < w; cap++) {
        size_t t = 0;
        expect(owned_format(&l, buf, cap, &t) == -1, "owned: short buffer");
    }
    l.e[1].id = l.e[0].id;
    expect(owned_format(&l, buf, sizeof buf, &w) == -1, "owned: format refuses a duplicate");
    l.count = 257;
    expect(owned_format(&l, buf, sizeof buf, &w) == -1, "owned: format refuses 257 entries");
    l.count = 0;
    expect(owned_format(&l, buf, sizeof buf, &w) == 0 && w == 8 && memcmp(buf, END, 8) == 0 &&
               owned_parse(U8(buf), w, &l2) == 0 && l2.count == 0,
           "owned: an empty list is the end line alone, and reads back");
}

/* ---- grants.txt ---- */

static int grants_empty(const GrantList *l)
{
    static const GrantList z;
    return memcmp(l, &z, sizeof z) == 0;
}

static void grants_bad(const char *what, const char *text)
{
    GrantList l;
    memset(&l, 0x77, sizeof l);
    text = with_end(text);
    expect(grants_parse(U8(text), strlen(text), &l) == -1 && grants_empty(&l), what);
}

static void grants_tests(void)
{
    static GrantList l, l2;
    static char buf[LISTS_GRANTS_FILE_MAX + 64u];
    size_t w;
    const char *good = "/Games/My Saves\n/3ds/apps\n/Backups/2026\n" END;

    expect(grants_parse(U8(good), strlen(good), &l) == 0 && l.count == 3 && strcmp(l.path[0], "/Games/My Saves") == 0 &&
               strcmp(l.path[2], "/Backups/2026") == 0,
           "grants: good file (a space inside a name is fine)");
    expect(grants_parse(U8(END), 8, &l) == 0 && l.count == 0, "grants: only the end line is the empty list (S11)");
    expect(grants_parse(NULL, 0, &l) == -1 && grants_empty(&l), "grants: no file bytes is refused");
    expect(grants_parse(U8(""), 0, &l) == -1 && grants_empty(&l), "grants: an empty file is refused, not an empty list");
    {
        size_t full = strlen(good);
        size_t cut;
        int all = 1;
        for (cut = 0; cut < full; cut++) {
            all = all && grants_parse(U8(good), cut, &l) == -1 && grants_empty(&l);
        }
        expect(all, "grants: every proper prefix of a good file is refused");
    }
    expect(grants_parse(U8("/a\nend = 2\n"), 11, &l) == -1, "grants: wrong end line");
    expect(grants_parse(U8("/a\n" END "/b\n"), 14, &l) == -1, "grants: data after the end line");
    expect(grants_parse(U8("/a end = 1\n"), 11, &l) == -1, "grants: end line not at a line start");
    expect(grants_parse(U8("/a\n" END), 11, NULL) == -1, "grants: NULL out");
    grants_bad("grants: no final newline", "/a/b");
    grants_bad("grants: blank line", "/a\n\n/b\n");
    grants_bad("grants: relative", "a/b\n");
    grants_bad("grants: root only", "/\n");
    grants_bad("grants: trailing slash", "/a/\n");
    grants_bad("grants: double slash", "/a//b\n");
    grants_bad("grants: dot component", "/a/./b\n");
    grants_bad("grants: dot-dot component", "/a/../b\n");
    grants_bad("grants: dot-dot at the end", "/a/..\n");
    grants_bad("grants: dot at the start", "/./a\n");
    grants_bad("grants: backslash", "/a\\b\n");
    grants_bad("grants: colon", "/a:b\n");
    grants_bad("grants: star", "/a*\n");
    grants_bad("grants: question mark", "/a?\n");
    grants_bad("grants: quote", "/a\"b\n");
    grants_bad("grants: angle", "/a<b\n");
    grants_bad("grants: pipe", "/a|b\n");
    grants_bad("grants: CR", "/a\r\n");
    grants_bad("grants: tab", "/a\tb\n");
    grants_bad("grants: high byte", "/caf\xc3\xa9\n");
    grants_bad("grants: duplicate", "/a/b\n/a/b\n");
    grants_bad("grants: second line bad", "/a/b\nc\n");
    {
        static const uint8_t nul[] = "/a\0b\n" END;
        expect(grants_parse(nul, sizeof nul - 1u, &l) == -1 && grants_empty(&l), "grants: NUL inside");
    }
    {
        char longp[300];
        longp[0] = '/';
        memset(longp + 1, 'a', 254); /* 255 bytes in all */
        longp[255] = '\n';
        memcpy(longp + 256, END, 9);
        expect(grants_parse(U8(longp), 264, &l) == 0 && strlen(l.path[0]) == 255, "grants: a path of 255 bytes");
        longp[255] = 'a';
        longp[256] = '\n';
        memcpy(longp + 257, END, 9);
        expect(grants_parse(U8(longp), 265, &l) == -1 && grants_empty(&l), "grants: a path of 256 bytes");
    }
    for (unsigned n = 16; n <= 17; n++) {
        size_t at = 0;
        for (unsigned i = 0; i < n; i++) {
            at += (size_t)snprintf(buf + at, sizeof buf - at, "/g/f%u\n", i);
        }
        at += (size_t)snprintf(buf + at, sizeof buf - at, END);
        if (n == 16) {
            expect(grants_parse(U8(buf), at, &l) == 0 && l.count == 16, "grants: 16 folders");
            expect(grants_format(&l, buf, sizeof buf, &w) == 0 && grants_parse(U8(buf), w, &l2) == 0 &&
                       memcmp(&l, &l2, sizeof l) == 0,
                   "grants: 16 folders round trip");
        } else {
            expect(grants_parse(U8(buf), at, &l) == -1 && grants_empty(&l), "grants: 17 folders");
        }
    }
    expect(grants_parse(U8(good), strlen(good), &l) == 0 && grants_format(&l, buf, sizeof buf, &w) == 0 &&
               w == strlen(good) && memcmp(buf, good, w) == 0,
           "grants: format gives the same text");
    for (size_t cap = 0; cap < w; cap++) {
        size_t t = 0;
        expect(grants_format(&l, buf, cap, &t) == -1, "grants: short buffer");
    }
    strcpy(l.path[1], "/3ds/apps/..");
    expect(grants_format(&l, buf, sizeof buf, &w) == -1, "grants: format refuses a bad path");
    strcpy(l.path[1], l.path[0]);
    expect(grants_format(&l, buf, sizeof buf, &w) == -1, "grants: format refuses a duplicate");
    memset(l.path[1], 'a', sizeof l.path[1]);
    expect(grants_format(&l, buf, sizeof buf, &w) == -1, "grants: format refuses an unterminated path");
    expect(grants_path_ok("/a") == 1 && grants_path_ok("/a b/c.d") == 1 && grants_path_ok("/.hidden") == 1 &&
               grants_path_ok("/a..b") == 1 && grants_path_ok(NULL) == 0 && grants_path_ok("") == 0,
           "grants_path_ok: edge cases");
}

/* ---- epoch ---- */

static void epoch_bad(const char *what, const char *text)
{
    EpochRec r;
    static const EpochRec z;
    memset(&r, 0x77, sizeof r);
    expect(epoch_parse(U8(text), strlen(text), &r) == -1 && memcmp(&r, &z, sizeof r) == 0, what);
}

static void epoch_tests(void)
{
    static const char pool[] = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f";
    char text[256];
    char out[128];
    EpochRec r, r2;
    size_t w;

    (void)snprintf(text, sizeof text, "7 %s\n", pool);
    expect(epoch_parse(U8(text), strlen(text), &r) == 0 && r.boot_count == 7 && r.pool[0] == 0 && r.pool[31] == 0x1f,
           "epoch: good file");
    (void)snprintf(text, sizeof text, "4294967294 %s\n", pool);
    expect(epoch_parse(U8(text), strlen(text), &r) == 0 && r.boot_count == 4294967294u, "epoch: boot count 2^32-2");
    {
        char wrap[128];
        (void)snprintf(wrap, sizeof wrap, "4294967295 %s\n", pool);
        epoch_bad("epoch: boot count 2^32-1 would wrap on the increment (N6)", wrap);
    }
    expect(epoch_format(&r, out, sizeof out, &w) == 0 && w == strlen(text) && memcmp(out, text, w) == 0 &&
               epoch_parse(U8(out), w, &r2) == 0 && memcmp(&r, &r2, sizeof r) == 0,
           "epoch: format round trip");
    expect(w == LISTS_EPOCH_FILE_MAX, "epoch: the longest file matches the stated cap");
    for (size_t cap = 0; cap < w; cap++) {
        size_t t = 0;
        expect(epoch_format(&r, out, cap, &t) == -1, "epoch: short buffer");
    }
    expect(epoch_parse(NULL, 0, &r) == -1 && epoch_parse(U8("x"), 1, NULL) == -1, "epoch: NULL cases");
    epoch_bad("epoch: empty", "");
    (void)snprintf(text, sizeof text, "4294967296 %s\n", pool);
    epoch_bad("epoch: boot count 2^32", text);
    (void)snprintf(text, sizeof text, "07 %s\n", pool);
    epoch_bad("epoch: leading zero", text);
    (void)snprintf(text, sizeof text, "-1 %s\n", pool);
    epoch_bad("epoch: sign", text);
    (void)snprintf(text, sizeof text, "7  %s\n", pool);
    epoch_bad("epoch: two spaces", text);
    (void)snprintf(text, sizeof text, "7 %s", pool);
    epoch_bad("epoch: no newline", text);
    (void)snprintf(text, sizeof text, "7 %s\r\n", pool);
    epoch_bad("epoch: CRLF", text);
    (void)snprintf(text, sizeof text, "7 %s\n\n", pool);
    epoch_bad("epoch: second line", text);
    (void)snprintf(text, sizeof text, "7 %s\n8 %s\n", pool, pool);
    epoch_bad("epoch: two records", text);
    (void)snprintf(text, sizeof text, "7 %.63s\n", pool);
    epoch_bad("epoch: 63 hex digits", text);
    (void)snprintf(text, sizeof text, "7 %sa\n", pool);
    epoch_bad("epoch: 65 hex digits", text);
    (void)snprintf(text, sizeof text, "7 %s\n", pool);
    text[5] = 'g';
    epoch_bad("epoch: non-hex digit", text);
    (void)snprintf(text, sizeof text, "7 %s\n", pool);
    text[5] = 'A';
    epoch_bad("epoch: upper-case hex", text);
    epoch_bad("epoch: no pool", "7\n");
    epoch_bad("epoch: no number", " 0001\n");
}

/* ---- fuzz: 10,000 inputs per parser ---- */

static size_t make_input(unsigned it, const char *seed, size_t seed_len, uint8_t *in, size_t cap)
{
    static const char alpha[] = "0123456789abcdefABCDEF /\n.:x-\r";
    size_t len;
    switch (it % 5u) {
    case 0:
        len = rnd() % 300u;
        for (size_t i = 0; i < len; i++) {
            in[i] = (uint8_t)rnd();
        }
        return len;
    case 1:
        len = seed_len < cap ? seed_len : cap;
        memcpy(in, seed, len);
        for (unsigned m = rnd() % 4u; m > 0u && len > 0u; m--) {
            in[rnd() % len] = (uint8_t)rnd();
        }
        return len;
    case 2:
        len = rnd() % (seed_len + 1u);
        memcpy(in, seed, len);
        return len;
    case 3:
        len = 0;
        while (len + seed_len + 1u < cap && seed_len > 0u) {
            memcpy(in + len, seed, seed_len);
            len += seed_len;
        }
        return len;
    default:
        len = rnd() % 200u;
        for (size_t i = 0; i < len; i++) {
            in[i] = (uint8_t)alpha[rnd() % (sizeof alpha - 1u)];
        }
        return len;
    }
}

static void fuzz(void)
{
    static uint8_t in[20000];
    static OwnedList ol, ol2;
    static GrantList gl, gl2;
    static char fmt[20000];
    static const char owned_seed[] = "00040000001a2b00 3 123456\n0004000000ffee00 65535 18446744073709551615\n" END;
    static const char grants_seed[] = "/Games/My Saves\n/3ds/apps\n/Backups/2026\n" END;
    static const char epoch_seed[] = "12 000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f\n";
    unsigned ok[3] = {0, 0, 0};

    for (unsigned it = 0; it < 10000u; it++) {
        size_t len = make_input(it, owned_seed, sizeof owned_seed - 1u, in, sizeof in);
        size_t w;
        if (owned_parse(in, len, &ol) == 0) {
            ok[0]++;
            if (owned_format(&ol, fmt, sizeof fmt, &w) != 0 || owned_parse((const uint8_t *)fmt, w, &ol2) != 0 ||
                !owned_same(&ol, &ol2)) {
                printf("FAIL fuzz owned %u: accepted input does not survive format and parse\n", it);
                g_failed++;
                return;
            }
        } else if (!owned_empty(&ol)) {
            printf("FAIL fuzz owned %u: refused but not emptied\n", it);
            g_failed++;
            return;
        }
    }
    for (unsigned it = 0; it < 10000u; it++) {
        size_t len = make_input(it, grants_seed, sizeof grants_seed - 1u, in, sizeof in);
        size_t w;
        if (grants_parse(in, len, &gl) == 0) {
            ok[1]++;
            if (grants_format(&gl, fmt, sizeof fmt, &w) != 0 || grants_parse((const uint8_t *)fmt, w, &gl2) != 0 ||
                memcmp(&gl, &gl2, sizeof gl) != 0) {
                printf("FAIL fuzz grants %u: accepted input does not survive format and parse\n", it);
                g_failed++;
                return;
            }
        } else if (!grants_empty(&gl)) {
            printf("FAIL fuzz grants %u: refused but not emptied\n", it);
            g_failed++;
            return;
        }
    }
    for (unsigned it = 0; it < 10000u; it++) {
        EpochRec r, r2;
        static const EpochRec z;
        size_t len = make_input(it, epoch_seed, sizeof epoch_seed - 1u, in, sizeof in);
        size_t w;
        if (epoch_parse(in, len, &r) == 0) {
            ok[2]++;
            if (epoch_format(&r, fmt, sizeof fmt, &w) != 0 || epoch_parse((const uint8_t *)fmt, w, &r2) != 0 ||
                memcmp(&r, &r2, sizeof r) != 0) {
                printf("FAIL fuzz epoch %u: accepted input does not survive format and parse\n", it);
                g_failed++;
                return;
            }
        } else if (memcmp(&r, &z, sizeof r) != 0) {
            printf("FAIL fuzz epoch %u: refused but not cleared\n", it);
            g_failed++;
            return;
        }
    }
    printf("fuzz: 3 x 10000 inputs; accepted: owned %u, grants %u, epoch %u\n", ok[0], ok[1], ok[2]);
    expect(ok[0] > 0u && ok[1] > 0u && ok[2] > 0u, "fuzz reached the accept path of each parser");
}

int main(void)
{
    owned_tests();
    grants_tests();
    epoch_tests();
    fuzz();
    if (g_failed != 0) {
        printf("FAIL: %d of %d checks\n", g_failed, g_checks);
        return 1;
    }
    printf("OK: %d checks\n", g_checks);
    return 0;
}
