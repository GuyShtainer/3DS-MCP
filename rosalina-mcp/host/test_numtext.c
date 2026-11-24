/* SPDX-License-Identifier: GPL-3.0-or-later
 * numtext (WO-2 bytes C2): the shared decimal and hex writers and scanners against FROZEN copies of the per-file
 * code they replace (ini, lists, journal, page, autostart, cmd_title as of main 884da92). ini, lists and cmd_title
 * are switched; journal, page and autostart measured larger and kept inline, their oracles kept for a later switch.
 * The oracles live only in this host test: they cost no console bytes. Compared over a fixed table, every width and
 * pad a caller uses, bad input, and 20,000 random inputs.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/numtext.h"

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

/* ---- frozen oracles ---------------------------------------------------------------------------------------------- */

/* ini.c parse_dec: the whole field, 1 to 10 digits, range lo..hi */
static int o_ini_parse_dec(const uint8_t *s, size_t n, uint32_t lo, uint32_t hi, uint32_t *out)
{
    uint64_t v = 0;
    if (n == 0u || n > 10u || (n > 1u && s[0] == (uint8_t)'0')) {
        return -1;
    }
    for (size_t i = 0; i < n; i++) {
        if (s[i] < (uint8_t)'0' || s[i] > (uint8_t)'9') {
            return -1;
        }
        v = v * 10u + (uint64_t)(s[i] - (uint8_t)'0');
    }
    if (v < lo || v > hi) {
        return -1;
    }
    *out = (uint32_t)v;
    return 0;
}

/* ini.c parse_hex16 and cmd_title.c parse_hex: 16 lower-case hex digits */
static int o_parse_hex16(const uint8_t *s, uint64_t *out)
{
    uint64_t v = 0;
    for (unsigned i = 0; i < 16u; i++) {
        uint8_t c = s[i];
        unsigned d;
        if (c >= (uint8_t)'0' && c <= (uint8_t)'9') {
            d = (unsigned)(c - (uint8_t)'0');
        } else if (c >= (uint8_t)'a' && c <= (uint8_t)'f') {
            d = 10u + (unsigned)(c - (uint8_t)'a');
        } else {
            return -1;
        }
        v = (v << 4) | d;
    }
    *out = v;
    return 0;
}

/* lists.c scan_dec */
static int o_lists_scan_dec(const uint8_t *s, size_t n, size_t max_digits, uint64_t hi, uint64_t *out)
{
    uint64_t v = 0;
    size_t i = 0;
    while (i < n && s[i] >= (uint8_t)'0' && s[i] <= (uint8_t)'9') {
        unsigned d = (unsigned)(s[i] - (uint8_t)'0');
        if (i >= max_digits || v > (UINT64_MAX - d) / 10u) {
            return -1;
        }
        v = v * 10u + d;
        i++;
    }
    if (i == 0u || (i > 1u && s[0] == (uint8_t)'0') || v > hi) {
        return -1;
    }
    *out = v;
    return (int)i;
}

static int o_hex_digit(uint8_t c)
{
    if (c >= (uint8_t)'0' && c <= (uint8_t)'9') {
        return (int)(c - (uint8_t)'0');
    }
    if (c >= (uint8_t)'a' && c <= (uint8_t)'f') {
        return 10 + (int)(c - (uint8_t)'a');
    }
    return -1;
}

/* lists.c scan_hex */
static int o_lists_scan_hex(const uint8_t *s, size_t n, size_t digits, uint8_t *bytes_out)
{
    if (n < digits || digits % 2u != 0u) {
        return -1;
    }
    for (size_t i = 0; i < digits; i += 2u) {
        int hi = o_hex_digit(s[i]);
        int lo = o_hex_digit(s[i + 1u]);
        if (hi < 0 || lo < 0) {
            return -1;
        }
        bytes_out[i / 2u] = (uint8_t)((hi << 4) | lo);
    }
    return 0;
}

/* journal.c parse_u32 */
static int o_journal_parse_u32(const char *s, size_t len, uint32_t *out)
{
    if (len == 0 || len > 10u || (len > 1u && s[0] == '0')) {
        return -1;
    }
    uint64_t v = 0;
    for (size_t i = 0; i < len; i++) {
        if (s[i] < '0' || s[i] > '9') {
            return -1;
        }
        v = v * 10u + (uint64_t)(s[i] - '0');
    }
    if (v > 0xFFFFFFFFull) {
        return -1;
    }
    *out = (uint32_t)v;
    return 0;
}

/* journal.c parse_hex */
static int o_journal_hex_val(char c)
{
    if (c >= '0' && c <= '9') {
        return c - '0';
    }
    return (c >= 'a' && c <= 'f') ? c - 'a' + 10 : -1;
}

static int o_journal_parse_hex(const char *s, size_t len, uint8_t *out, size_t nbytes)
{
    if (len != nbytes * 2u) {
        return -1;
    }
    for (size_t i = 0; i < nbytes; i++) {
        int hi = o_journal_hex_val(s[i * 2u]);
        int lo = o_journal_hex_val(s[i * 2u + 1u]);
        if (hi < 0 || lo < 0) {
            return -1;
        }
        out[i] = (uint8_t)(hi * 16 + lo);
    }
    return 0;
}

/* page.c w_u and lists.c put_dec: a u64 in decimal */
static size_t o_dec64(char *o, uint64_t v)
{
    char t[20];
    size_t k = 0;
    size_t n = 0;
    do {
        t[k++] = (char)('0' + (unsigned)(v % 10u));
        v /= 10u;
    } while (v != 0u && k < sizeof t);
    while (k != 0u) {
        o[n++] = t[--k];
    }
    return n;
}

/* ini.c put_dec and journal.c put_u32: a u32 in decimal */
static size_t o_dec32(char *o, uint32_t v)
{
    char tmp[11];
    size_t n = 0;
    size_t at = 0;
    do {
        tmp[n++] = (char)('0' + (v % 10u));
        v /= 10u;
    } while (v != 0u);
    while (n > 0u) {
        o[at++] = tmp[--n];
    }
    return at;
}

/* page.c w_hex (a u32) and autostart.c put_num's hex branch */
static size_t o_hexmin(char *o, uint32_t v)
{
    static const char hexd[] = "0123456789abcdef";
    char t[8];
    size_t k = 0;
    size_t n = 0;
    do {
        t[k++] = hexd[v & 15u];
        v >>= 4;
    } while (v != 0u && k < sizeof t);
    while (k != 0u) {
        o[n++] = t[--k];
    }
    return n;
}

/* ini.c put_hex16 and cmd_title.c hex16 */
static void o_hex16(char *o, uint64_t v)
{
    static const char digits[] = "0123456789abcdef";
    for (unsigned i = 0; i < 16u; i++) {
        o[i] = digits[(v >> (60u - 4u * i)) & 15u];
    }
}

/* lists.c put_hex and journal.c put_hex */
static void o_hexbytes(char *o, const uint8_t *b, size_t n)
{
    static const char digits[] = "0123456789abcdef";
    for (size_t i = 0; i < n; i++) {
        o[2u * i] = digits[b[i] >> 4];
        o[2u * i + 1u] = digits[b[i] & 15u];
    }
}

/* ---- the table --------------------------------------------------------------------------------------------------- */

static const uint64_t k_vals[] = {0u, 1u, 9u, 10u, 11u, 15u, 16u, 99u, 100u, 255u, 256u, 999u, 1000u, 65535u, 65536u,
                                  0x7FFFFFFFu, 0x80000000u, 0xFFFFFFFFu, 0x100000000ull, 9999999999ull,
                                  10000000000ull, 0x7FFFFFFFFFFFFFFFull, 0x8000000000000000ull, UINT64_MAX};

static void check_writers(uint64_t v)
{
    char a[24], b[24];
    size_t na, nb;
    memset(a, '#', sizeof a);
    memset(b, '#', sizeof b);
    na = o_dec64(a, v);
    nb = nt_dec(b, v);
    expect(na == nb && memcmp(a, b, sizeof a) == 0, "nt_dec equals the u64 decimal writer (lists, page)");
    if (v <= 0xFFFFFFFFull) {
        memset(a, '#', sizeof a);
        na = o_dec32(a, (uint32_t)v);
        memset(b, '#', sizeof b);
        nb = nt_dec(b, v);
        expect(na == nb && memcmp(a, b, sizeof a) == 0, "nt_dec equals the u32 decimal writer (ini, journal)");
        memset(a, '#', sizeof a);
        na = o_hexmin(a, (uint32_t)v);
        memset(b, '#', sizeof b);
        nb = nt_hex(b, v);
        expect(na == nb && memcmp(a, b, sizeof a) == 0, "nt_hex equals the minimal u32 hex writer (page, autostart)");
    }
    memset(a, '#', sizeof a);
    memset(b, '#', sizeof b);
    o_hex16(a, v);
    nt_hex_fixed(b, v, 16u);
    expect(memcmp(a, b, sizeof a) == 0, "nt_hex_fixed 16 equals hex16 (ini, cmd_title)");
    {
        uint8_t by[8];
        for (unsigned i = 0; i < 8u; i++) {
            by[i] = (uint8_t)(v >> (56u - 8u * i));
        }
        memset(a, '#', sizeof a);
        memset(b, '#', sizeof b);
        o_hexbytes(a, by, 8u);
        nt_hex_bytes(b, by, 8u);
        expect(memcmp(a, b, sizeof a) == 0, "nt_hex_bytes equals put_hex (lists, journal)");
        o_hexbytes(a, by, 3u);
        nt_hex_bytes(b, by, 3u);
        expect(memcmp(a, b, 6u) == 0, "nt_hex_bytes of 3 bytes");
    }
}

static void check_text(const char *t)
{
    size_t n = strlen(t);
    const uint8_t *s = (const uint8_t *)t;
    uint64_t a64, b64;
    uint32_t a32, b32;
    int ra, rb;
    static const size_t caps[] = {1, 2, 3, 5, 10, 20};
    static const uint64_t his[] = {0xFFu, 0xFFFFu, 0xFFFFFFFFu, UINT64_MAX};
    for (size_t c = 0; c < sizeof caps / sizeof caps[0]; c++) {
        for (size_t h = 0; h < sizeof his / sizeof his[0]; h++) {
            a64 = b64 = 7u;
            ra = o_lists_scan_dec(s, n, caps[c], his[h], &a64);
            rb = nt_scan_dec(s, n, caps[c], his[h], &b64);
            expect(ra == rb && (ra < 0 || a64 == b64), "nt_scan_dec equals scan_dec (lists)");
        }
    }
    /* ini's whole-field form: the scan used with max 10 digits and the whole field consumed */
    {
        static const uint32_t los[] = {0u, 1u, 5u};
        static const uint32_t his32[] = {1u, 100u, 65535u, 0xFFFFFFFFu};
        for (size_t l = 0; l < 3u; l++) {
            for (size_t h = 0; h < 4u; h++) {
                if (los[l] > his32[h]) {
                    continue;
                }
                a32 = b32 = 7u;
                ra = o_ini_parse_dec(s, n, los[l], his32[h], &a32);
                rb = nt_scan_dec(s, n, 10u, his32[h], &b64);
                if (rb >= 0 && ((size_t)rb != n || b64 < los[l])) {
                    rb = -1;
                }
                b32 = (uint32_t)b64;
                expect((ra == 0) == (rb >= 0) && (ra != 0 || a32 == b32), "ini whole-field form from nt_scan_dec");
            }
        }
    }
    a32 = b32 = 7u;
    ra = o_journal_parse_u32(t, n, &a32);
    rb = nt_scan_dec(s, n, 10u, 0xFFFFFFFFu, &b64);
    if (rb >= 0 && (size_t)rb != n) {
        rb = -1;
    }
    b32 = (uint32_t)b64;
    expect((ra == 0) == (rb >= 0) && (ra != 0 || a32 == b32), "journal u32 form from nt_scan_dec");
    /* hex */
    for (size_t d = 0; d <= 18u; d++) {
        uint8_t ba[16] = {0}, bb[16] = {0};
        ra = o_lists_scan_hex(s, n, d, ba);
        rb = (d <= 16u) ? nt_scan_hex(s, n, d, bb) : -1;
        if (d <= 16u) {
            expect(ra == rb && (ra != 0 || memcmp(ba, bb, d / 2u) == 0), "nt_scan_hex equals scan_hex (lists)");
        }
    }
    for (size_t nb2 = 0; nb2 <= 8u; nb2++) {
        uint8_t ba[8] = {0}, bb[8] = {0};
        ra = o_journal_parse_hex(t, n, ba, nb2);
        rb = (n == nb2 * 2u) ? nt_scan_hex(s, n, nb2 * 2u, bb) : -1;
        expect(ra == rb && (ra != 0 || memcmp(ba, bb, nb2) == 0), "journal parse_hex form from nt_scan_hex");
    }
    if (n >= 16u) {
        a64 = b64 = 7u;
        ra = o_parse_hex16(s, &a64);
        rb = nt_scan_hex16(s, &b64);
        expect(ra == rb && (ra != 0 || a64 == b64), "nt_scan_hex16 equals parse_hex16 (ini, cmd_title)");
    }
}

static uint64_t g_rng = 0x9E3779B97F4A7C15ull;

static uint32_t rnd(void)
{
    g_rng ^= g_rng << 13;
    g_rng ^= g_rng >> 7;
    g_rng ^= g_rng << 17;
    return (uint32_t)(g_rng >> 16);
}

int main(void)
{
    static const char *const texts[] = {
        "", "0", "1", "9", "10", "99", "100", "00", "01", "007", "255", "256", "65535", "65536", "4294967295",
        "4294967296", "9999999999", "10000000000", "18446744073709551615", "18446744073709551616",
        "99999999999999999999", "-1", "+1", "1 ", " 1", "1a", "a1", "12 34", "0x10", "1.5",
        "0123456789abcdef", "ffffffffffffffff", "FFFFFFFFFFFFFFFF", "0000000000000000", "0123456789abcdeg",
        "0123456789abcde", "0123456789abcdef0", "ab", "AB", "abc", "abcd", "g0", "0g", "00ff", "00FF",
        "5 7", "12345 6", "123456 7"};
    char buf[24];
    for (size_t i = 0; i < sizeof k_vals / sizeof k_vals[0]; i++) {
        check_writers(k_vals[i]);
    }
    /* exact expected text, not only equal to the oracle */
    expect(nt_dec(buf, 0u) == 1u && buf[0] == '0', "0 is one digit");
    expect(nt_dec(buf, 10u) == 2u && memcmp(buf, "10", 2u) == 0, "10");
    expect(nt_dec(buf, UINT64_MAX) == 20u && memcmp(buf, "18446744073709551615", 20u) == 0, "UINT64_MAX text");
    expect(nt_dec(buf, 0xFFFFFFFFu) == 10u && memcmp(buf, "4294967295", 10u) == 0, "UINT32_MAX text");
    expect(nt_dec(buf, (uint64_t)(uint32_t)INT32_MIN) == 10u && memcmp(buf, "2147483648", 10u) == 0, "INT32_MIN as u32");
    expect(nt_dec(buf, (uint64_t)INT32_MAX) == 10u && memcmp(buf, "2147483647", 10u) == 0, "INT32_MAX text");
    expect(nt_hex(buf, 0u) == 1u && buf[0] == '0', "hex 0");
    expect(nt_hex(buf, 255u) == 2u && memcmp(buf, "ff", 2u) == 0, "hex 255");
    expect(nt_hex(buf, UINT64_MAX) == 16u && memcmp(buf, "ffffffffffffffff", 16u) == 0, "hex UINT64_MAX");
    nt_hex_fixed(buf, 0xABCu, 4u);
    expect(memcmp(buf, "0abc", 4u) == 0, "fixed width pads and keeps the low digits");
    nt_hex_fixed(buf, 0x12345u, 3u);
    expect(memcmp(buf, "345", 3u) == 0, "fixed width drops the high digits");
    for (size_t i = 0; i < sizeof texts / sizeof texts[0]; i++) {
        check_text(texts[i]);
    }
    for (unsigned it = 0; it < 20000u; it++) {
        char t[24];
        size_t len = rnd() % 22u;
        for (size_t i = 0; i < len; i++) {
            uint32_t r = rnd() % 20u;
            t[i] = (r < 10u) ? (char)('0' + r) : (r < 16u) ? (char)('a' + (r - 10u)) : (r == 16u) ? 'A' : (r == 17u) ? ' ' : (r == 18u) ? '-' : 'z';
        }
        t[len] = '\0';
        check_text(t);
        {
            uint64_t v = ((uint64_t)rnd() << 32) ^ rnd();
            v >>= rnd() % 64u;
            check_writers(v);
        }
    }
    if (g_failed != 0) {
        printf("FAIL: %d of %d checks\n", g_failed, g_checks);
        return 1;
    }
    printf("OK: %d checks\n", g_checks);
    return 0;
}
