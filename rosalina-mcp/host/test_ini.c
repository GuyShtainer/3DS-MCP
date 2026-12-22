/* SPDX-License-Identifier: GPL-3.0-or-later
 * mcp.ini (PLAN 8.2, 9.1): the three outcomes (missing, whole, damaged), the damaged state that widens nothing,
 * every refusal, the writer's round trip, and a fuzz run of 10,000 truncated, oversized, binary and mutated inputs.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/ini.h"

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

static uint64_t g_rng = 0xD1B54A32D192ED03ull;

static uint32_t rnd(void)
{
    g_rng ^= g_rng << 13;
    g_rng ^= g_rng >> 7;
    g_rng ^= g_rng << 17;
    return (uint32_t)(g_rng >> 16);
}

static IniOutcome load(const char *text, McpIni *c)
{
    return ini_load((const uint8_t *)text, strlen(text), 1, c);
}

static int is_deny(const McpIni *c)
{
    return c->enabled == 0 && c->allow_write == 0 && c->allow_install == 0 && c->allow_delete == INI_DELETE_OFF &&
           c->allow_launch == INI_DELETE_OFF && c->protect_count == 0;
}

static const char k_full[] =
    "enabled = 1\nport = 5000\nallow_write = 0\nallow_install = 1\nallow_delete = any\n"
    "protect = 0004000000aabbcc,0004000000112233\nstream_quality = 3\nstream_fps = 30\nsys_floor_kb = 2048\nheld_cap_kb = 960\nend = 1\n";

static void outcomes(void)
{
    McpIni c, d;
    ini_defaults(&d);
    expect(d.enabled == 0 && d.port == 4960 && d.allow_write == 1 && d.allow_install == 1 &&
               d.allow_delete == INI_DELETE_OWN && d.protect_count == 0,
           "shipped defaults");
    expect(ini_load(NULL, 0, 0, &c) == INI_MISSING && memcmp(&c, &d, sizeof c) == 0, "missing: the defaults");
    expect(ini_load((const uint8_t *)"garbage", 7, 0, &c) == INI_MISSING && memcmp(&c, &d, sizeof c) == 0,
           "missing wins over any bytes");
    expect(load(k_full, &c) == INI_WHOLE && c.enabled == 1 && c.port == 5000 && c.allow_write == 0 &&
               c.allow_install == 1 && c.allow_delete == INI_DELETE_ANY && c.protect_count == 2 &&
               c.protect[0] == 0x0004000000aabbccull && c.protect[1] == 0x0004000000112233ull &&
               c.stream_quality == 3 && c.stream_fps == 30 && c.sys_floor_kb == 2048 && c.held_cap_kb == 960,
           "whole: every key read");
    expect(d.held_cap_kb == 0, "M2-1: the default held cap is 0 (none)");
    expect(d.allow_launch == INI_DELETE_ANY, "LF-2 G2: the default allow_launch is any");
    expect(load("allow_launch = own\nend = 1\n", &c) == INI_WHOLE && c.allow_launch == INI_DELETE_OWN, "allow_launch = own is read");
    expect(load("allow_launch = off\nend = 1\n", &c) == INI_WHOLE && c.allow_launch == INI_DELETE_OFF, "allow_launch = off is read");
    expect(load("held_cap_kb = 0\nend = 1\n", &c) == INI_WHOLE && c.held_cap_kb == 0, "held_cap_kb = 0 is no cap");
    expect(load("held_cap_kb = 65536\nend = 1\n", &c) == INI_WHOLE && c.held_cap_kb == 65536u, "held_cap_kb at its top");
    expect(load("end = 1\n", &c) == INI_WHOLE && memcmp(&c, &d, sizeof c) == 0, "whole, no keys: the defaults");
    expect(load("", &c) == INI_DAMAGED && is_deny(&c), "present but empty: damaged");
    expect(ini_load(NULL, 0, 1, &c) == INI_DAMAGED && is_deny(&c), "present, NULL data: damaged");
    expect(ini_load((const uint8_t *)"x", 1, 1, NULL) == INI_DAMAGED, "NULL out");
}

static void damaged(const char *what, const char *text)
{
    McpIni c;
    expect(load(text, &c) == INI_DAMAGED && is_deny(&c), what);
}

static void refusals(void)
{
    McpIni c;
    damaged("no end line", "enabled = 1\n");
    damaged("end = 0", "end = 0\n");
    damaged("end = 2", "end = 2\n");
    damaged("end twice", "end = 1\nend = 1\n");
    damaged("data after end", "end = 1\nenabled = 1\n");
    damaged("no final newline", "enabled = 1\nend = 1");
    damaged("truncated in the middle of a line", "enabled = 1\nport = 49");
    damaged("known key twice", "enabled = 0\nenabled = 1\nend = 1\n");
    damaged("enabled = 2", "enabled = 2\nend = 1\n");
    damaged("enabled = yes", "enabled = yes\nend = 1\n");
    damaged("enabled = 01", "enabled = 01\nend = 1\n");
    damaged("enabled = -1", "enabled = -1\nend = 1\n");
    damaged("enabled empty", "enabled =\nend = 1\n");
    damaged("port 1023", "port = 1023\nend = 1\n");
    damaged("port 65536", "port = 65536\nend = 1\n");
    damaged("port 4294967297 (wraps a 32-bit parse)", "port = 4294967297\nend = 1\n");
    damaged("port with a letter", "port = 49x0\nend = 1\n");
    damaged("port, a letter after an in-range number", "port = 4960x\nend = 1\n");
    damaged("fps, a letter after an in-range number", "stream_fps = 3x\nend = 1\n");
    damaged("port leading zero", "port = 04960\nend = 1\n");
    damaged("port 11 digits", "port = 00000004960\nend = 1\n");
    damaged("allow_delete = Own", "allow_delete = Own\nend = 1\n");
    damaged("allow_delete = all", "allow_delete = all\nend = 1\n");
    damaged("LF-2 G2: allow_launch = all (a damaged file reads off, not any)", "allow_launch = all\nend = 1\n");
    damaged("quality 4", "stream_quality = 4\nend = 1\n");
    damaged("fps 0", "stream_fps = 0\nend = 1\n");
    damaged("fps 61", "stream_fps = 61\nend = 1\n");
    damaged("held cap 65537", "held_cap_kb = 65537\nend = 1\n");
    damaged("held cap negative", "held_cap_kb = -1\nend = 1\n");
    damaged("held cap twice", "held_cap_kb = 1\nheld_cap_kb = 2\nend = 1\n");
    damaged("held cap leading zero", "held_cap_kb = 0960\nend = 1\n");
    damaged("floor 127", "sys_floor_kb = 127\nend = 1\n");
    damaged("floor 32769", "sys_floor_kb = 32769\nend = 1\n");
    damaged("protect id too short", "protect = 0004000000aabb\nend = 1\n");
    damaged("protect id upper case", "protect = 0004000000AABBCC\nend = 1\n");
    damaged("protect trailing comma", "protect = 0004000000aabbcc,\nend = 1\n");
    damaged("protect double comma", "protect = 0004000000aabbcc,,0004000000aabbcd\nend = 1\n");
    damaged("protect space after comma", "protect = 0004000000aabbcc, 0004000000aabbcd\nend = 1\n");
    damaged("protect duplicate id", "protect = 0004000000aabbcc,0004000000aabbcc\nend = 1\n");
    damaged("no equals sign", "enabled 1\nend = 1\n");
    damaged("key with a capital", "Enabled = 1\nend = 1\n");
    damaged("empty key", " = 1\nend = 1\n");
    damaged("trailing space after a value", "enabled = 1 \nend = 1\n");
    {
        static const uint8_t nul_file[] = "enabled = 1\n\0\nend = 1\n"; /* a NUL inside */
        expect(ini_load(nul_file, sizeof nul_file - 1u, 1, &c) == INI_DAMAGED && is_deny(&c), "NUL byte");
    }
    damaged("tab", "enabled\t= 1\nend = 1\n");
    damaged("high byte", "# \xc3\xa9\nend = 1\n");
    damaged("a bare CR inside a line", "enabled = 1\rx\nend = 1\n");
    damaged("an unknown key with a bad line shape", "eager!! = 1\nend = 1\n");
    {
        static char big[INI_MAX_FILE + 400u];
        size_t at = 0;
        while (at <= INI_MAX_FILE) { /* comment lines of 80 bytes, then the end line */
            memset(big + at, '#', 79);
            big[at + 79u] = '\n';
            at += 80u;
        }
        memcpy(big + at, "end = 1\n", 8);
        at += 8u;
        expect(at > INI_MAX_FILE && ini_load((const uint8_t *)big, at, 1, &c) == INI_DAMAGED && is_deny(&c),
               "a file over 4,096 bytes");
        expect(ini_load((const uint8_t *)big, INI_MAX_FILE - 80u, 1, &c) == INI_DAMAGED, "(that file cut)");
    }
    {
        char line[INI_MAX_LINE + 40u];
        char file[INI_MAX_LINE + 80u];
        memset(line, 'a', sizeof line);
        line[sizeof line - 1u] = '\0';
        /* an unknown key whose value is 513 bytes long */
        (void)memcpy(file, "zz = ", 5);
        memcpy(file + 5, line, INI_MAX_LINE - 4u);
        strcpy(file + 5 + INI_MAX_LINE - 4u, "\nend = 1\n");
        expect(load(file, &c) == INI_DAMAGED && is_deny(&c), "a line of 513 bytes");
        memcpy(file + 5, line, INI_MAX_LINE - 5u);
        strcpy(file + 5 + INI_MAX_LINE - 5u, "\nend = 1\n");
        expect(load(file, &c) == INI_WHOLE, "a line of exactly 512 bytes is fine");
    }
}

static void tolerated(void)
{
    McpIni c;
    expect(load("# comment\n\nenabled = 1\n# another\nend = 1\n\n# after end\n", &c) == INI_WHOLE && c.enabled == 1,
           "comments and blank lines, also after the end line");
    expect(load("enabled = 1\r\nport = 4961\r\nend = 1\r\n", &c) == INI_WHOLE && c.enabled == 1 && c.port == 4961,
           "CRLF line ends");
    expect(load("eager = 1\nfuture_key = whatever 123\nend = 1\n", &c) == INI_WHOLE && c.enabled == 0,
           "unknown keys are ignored (an old file with eager in it changes nothing)");
    expect(load("enabled=1\nend=1\n", &c) == INI_WHOLE && c.enabled == 1, "no spaces around =");
    expect(load("enabled   =   1\nend = 1\n", &c) == INI_WHOLE && c.enabled == 1, "several spaces around =");
    expect(load("protect = \nend = 1\n", &c) == INI_WHOLE && c.protect_count == 0, "empty protect list");
    expect(load("allow_write = 0\nallow_install = 0\nallow_delete = off\nend = 1\n", &c) == INI_WHOLE &&
               c.allow_write == 0 && c.allow_install == 0 && c.allow_delete == INI_DELETE_OFF,
           "a read-only file");
}

static void sixteen_ids(void)
{
    char text[INI_MAX_FILE];
    McpIni c;
    size_t at = 0;
    for (unsigned n = 16; n <= 17; n++) {
        at = (size_t)snprintf(text, sizeof text, "protect = ");
        for (unsigned i = 0; i < n; i++) {
            at += (size_t)snprintf(text + at, sizeof text - at, "%s00040000000000%02x", i ? "," : "", i + 1u);
        }
        strcpy(text + at, "\nend = 1\n");
        if (n == 16) {
            expect(load(text, &c) == INI_WHOLE && c.protect_count == 16, "16 protect ids");
        } else {
            expect(load(text, &c) == INI_DAMAGED && is_deny(&c), "17 protect ids");
        }
    }
}

static void round_trip(void)
{
    McpIni a, b;
    char buf[INI_MAX_FILE];
    size_t w = 0;
    ini_defaults(&a);
    expect(ini_format(&a, buf, sizeof buf, &w) == 0 && ini_load((const uint8_t *)buf, w, 1, &b) == INI_WHOLE &&
               memcmp(&a, &b, sizeof a) == 0,
           "defaults round trip");
    expect(load(k_full, &a) == INI_WHOLE && ini_format(&a, buf, sizeof buf, &w) == 0 &&
               ini_load((const uint8_t *)buf, w, 1, &b) == INI_WHOLE && memcmp(&a, &b, sizeof a) == 0,
           "full file round trip");
    expect(w >= 8u && memcmp(buf + w - 8u, "end = 1\n", 8) == 0, "the written file ends with the end line");
    for (size_t cap = 0; cap < w; cap++) {
        size_t tmp = 0;
        expect(ini_format(&a, buf, cap, &tmp) == -1, "a short buffer is refused");
    }
    a.port = 80;
    expect(ini_format(&a, buf, sizeof buf, &w) == -1, "a value the parser would refuse is not written");
    ini_defaults(&a);
    a.held_cap_kb = INI_HELD_KB_MAX + 1u;
    expect(ini_format(&a, buf, sizeof buf, &w) == -1, "M2-1: a held cap over the top is not written");
    ini_defaults(&a);
    a.allow_delete = 3;
    expect(ini_format(&a, buf, sizeof buf, &w) == -1, "bad delete value");
    ini_defaults(&a);
    a.protect_count = 2;
    a.protect[0] = 0x0004000000123400ULL;
    a.protect[1] = 0x0004000000123400ULL;
    expect(ini_format(&a, buf, sizeof buf, &w) == -1, "N2: a duplicate protect id is not written (the reader calls it damaged)");
    a.protect[1] = 0x0004000000123500ULL;
    expect(ini_format(&a, buf, sizeof buf, &w) == 0 && ini_load((const uint8_t *)buf, w, 1, &b) == INI_WHOLE,
           "N2: two different protect ids are written and read back");
    ini_defaults(&a);
    expect(ini_format(NULL, buf, sizeof buf, &w) == -1 && ini_format(&a, NULL, 10, &w) == -1 &&
               ini_format(&a, buf, sizeof buf, NULL) == -1,
           "NULL arguments");
    {
        char partial[INI_MAX_FILE];
        size_t cut;
        expect(ini_format(&a, partial, sizeof partial, &w) == 0, "format for the truncation walk");
        for (cut = 0; cut < w; cut++) { /* a power cut leaves any prefix of a good file: never "whole" */
            McpIni t;
            expect(ini_load((const uint8_t *)partial, cut, 1, &t) == INI_DAMAGED && is_deny(&t),
                   "every proper prefix of a whole file is damaged");
        }
    }
}

static void fuzz(void)
{
    static uint8_t in[INI_MAX_FILE + 512u];
    unsigned whole = 0, damaged_n = 0;
    size_t seed_len = strlen(k_full);
    for (unsigned it = 0; it < 10000u; it++) {
        McpIni c;
        size_t len;
        IniOutcome o;
        switch (it % 5u) {
        case 0: /* pure binary */
            len = rnd() % 600u;
            for (size_t i = 0; i < len; i++) {
                in[i] = (uint8_t)rnd();
            }
            break;
        case 1: /* a valid file with random bytes replaced */
            len = seed_len;
            memcpy(in, k_full, len);
            for (unsigned m = rnd() % 4u; m > 0u; m--) {
                in[rnd() % len] = (uint8_t)rnd();
            }
            break;
        case 2: /* a valid file cut short */
            len = rnd() % (seed_len + 1u);
            memcpy(in, k_full, len);
            break;
        case 3: /* oversized: the valid file repeated, then the end line */
            len = 0;
            while (len + seed_len < sizeof in - 16u) {
                memcpy(in + len, k_full, seed_len);
                len += seed_len;
            }
            len -= rnd() % 8u;
            break;
        default: /* text from the file's own alphabet */
            len = rnd() % 200u;
            for (size_t i = 0; i < len; i++) {
                static const char alpha[] = "ab_= 01\n#,9fAx\r";
                in[i] = (uint8_t)alpha[rnd() % (sizeof alpha - 1u)];
            }
            if (len >= 8u && (it & 8u) != 0u) {
                memcpy(in + len - 8u, "end = 1\n", 8);
            }
            break;
        }
        o = ini_load(in, len, 1, &c);
        if (o == INI_DAMAGED) {
            damaged_n++;
            if (!is_deny(&c)) {
                printf("FAIL fuzz %u: damaged but not deny-all\n", it);
                g_failed++;
                return;
            }
        } else if (o == INI_WHOLE) {
            McpIni again;
            char out[INI_MAX_FILE];
            size_t w;
            whole++;
            if (ini_format(&c, out, sizeof out, &w) != 0 || ini_load((const uint8_t *)out, w, 1, &again) != INI_WHOLE ||
                memcmp(&c, &again, sizeof c) != 0) {
                printf("FAIL fuzz %u: a whole result does not survive format and parse\n", it);
                g_failed++;
                return;
            }
        } else {
            printf("FAIL fuzz %u: MISSING for a present file\n", it);
            g_failed++;
            return;
        }
    }
    printf("fuzz: 10000 inputs, %u whole, %u damaged\n", whole, damaged_n);
    expect(whole > 0u && damaged_n > 0u, "fuzz reached both outcomes");
}

#ifdef MCP_AUTO_UPDATE
/* C9: the auto_update key reads 1, 0, missing, damaged file as 1, 0, 0, 0; format then load gives it back; 2 is damaged */
static void auto_update_key(void)
{
    McpIni c, d, back;
    char buf[INI_MAX_FILE];
    size_t n = 0;
    ini_defaults(&d);
    expect(d.auto_update == 0, "C9 the default auto_update is 0");
    expect(load("auto_update = 1\nend = 1\n", &c) == INI_WHOLE && c.auto_update == 1, "C9 auto_update = 1 is read");
    expect(load("auto_update = 0\nend = 1\n", &c) == INI_WHOLE && c.auto_update == 0, "C9 auto_update = 0 is read");
    expect(load("end = 1\n", &c) == INI_WHOLE && c.auto_update == 0, "C9 a missing key reads 0");
    expect(load("auto_update = 1\nenabled = 1\ngarbage line\n", &c) == INI_DAMAGED && c.auto_update == 0, "C9 a damaged file reads 0 even with the key present");
    expect(ini_load(NULL, 0, 0, &c) == INI_MISSING && c.auto_update == 0, "C9 a missing file reads 0");
    expect(load("auto_update = 2\nend = 1\n", &c) == INI_DAMAGED && c.auto_update == 0 && is_deny(&c), "C9 auto_update = 2 is damaged");
    expect(load("auto_update = 1\nauto_update = 1\nend = 1\n", &c) == INI_DAMAGED, "C9 a duplicate auto_update is damaged");
    expect(load("auto_update = yes\nend = 1\n", &c) == INI_DAMAGED, "C9 a word is damaged");
    ini_defaults(&c);
    c.auto_update = 1;
    expect(ini_format(&c, buf, sizeof buf, &n) == 0 && ini_load((const uint8_t *)buf, n, 1, &back) == INI_WHOLE && back.auto_update == 1, "C9 format then load gives auto_update 1 back");
    c.auto_update = 0;
    expect(ini_format(&c, buf, sizeof buf, &n) == 0 && ini_load((const uint8_t *)buf, n, 1, &back) == INI_WHOLE && back.auto_update == 0, "C9 format then load gives auto_update 0 back");
    c.auto_update = 2;
    expect(ini_format(&c, buf, sizeof buf, &n) == -1, "C9 the writer refuses auto_update 2");
}
#endif

int main(void)
{
    outcomes();
    refusals();
    tolerated();
    sixteen_ids();
    round_trip();
#ifdef MCP_AUTO_UPDATE
    auto_update_key();
#endif
    fuzz();
    if (g_failed != 0) {
        printf("FAIL: %d of %d checks\n", g_failed, g_checks);
        return 1;
    }
    printf("OK: %d checks\n", g_checks);
    return 0;
}
