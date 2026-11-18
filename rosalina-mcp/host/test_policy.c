/* SPDX-License-Identifier: GPL-3.0-or-later
 * policy.c against host/policy_vectors.txt (the same file tests/files/test_policy_vectors.py runs against the Mac's
 * wall), plus the cases only C can have: NULL, unterminated grant entries, the grant count clamp, the reasons given.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/policy.h"

static int g_failed;
static int g_checked;

static int hexv(int c)
{
    if (c >= '0' && c <= '9') {
        return c - '0';
    }
    if (c >= 'A' && c <= 'F') {
        return c - 'A' + 10;
    }
    return (c >= 'a' && c <= 'f') ? c - 'a' + 10 : -1;
}

/* Percent-decodes src[0..n) into dst (cap bytes incl. NUL). Returns the length or -1. */
static int decode(const char *src, size_t n, char *dst, size_t cap)
{
    size_t o = 0;
    for (size_t i = 0; i < n; i++) {
        int c = (unsigned char)src[i];
        if (c == '%') {
            if (i + 2u >= n) {
                return -1;
            }
            int hi = hexv(src[i + 1u]);
            int lo = hexv(src[i + 2u]);
            if (hi < 0 || lo < 0 || (hi == 0 && lo == 0)) {
                return -1;
            }
            c = hi * 16 + lo;
            i += 2u;
        }
        if (o + 1u >= cap) {
            return -1;
        }
        dst[o++] = (char)c;
    }
    dst[o] = '\0';
    return (int)o;
}

static int parse_grants(const char *field, PolicyGrants *g)
{
    memset(g, 0, sizeof *g);
    if (strcmp(field, "-") == 0) {
        return 0;
    }
    size_t len = strlen(field);
    size_t start = 0;
    for (size_t i = 0; i <= len; i++) {
        if (i == len || field[i] == ',') {
            if (g->count >= POLICY_MAX_GRANTS || decode(field + start, i - start, g->folder[g->count], sizeof g->folder[0]) < 0) {
                return -1;
            }
            g->count++;
            start = i + 1u;
        }
    }
    return 0;
}

static int run_op(const char *op, const char *p1, const char *p2, const PolicyGrants *g, int *known)
{
    *known = 1;
    if (strcmp(op, "read") == 0) {
        return policy_may_read(p1) == POLICY_OK;
    }
    if (strcmp(op, "write") == 0) {
        return policy_may_write(p1, g) == POLICY_OK;
    }
    if (strcmp(op, "mkdir") == 0) {
        return policy_may_mkdir(p1, g) == POLICY_OK;
    }
    if (strcmp(op, "delete") == 0) {
        return policy_may_delete(p1, g) == POLICY_OK;
    }
    if (strcmp(op, "rename") == 0) {
        return policy_may_rename(p1, p2, g) == POLICY_OK;
    }
    if (strcmp(op, "grant") == 0) {
        return policy_may_grant(p1, 0) == POLICY_OK;
    }
    if (strcmp(op, "grantfile") == 0) {
        return policy_may_grant(p1, 1) == POLICY_OK;
    }
    *known = 0;
    return 0;
}

/* One vector line. Returns 0, or 1 when the line is wrong in the file or the policy disagrees. */
static int one_line(char *line, unsigned lineno)
{
    char *f[6];
    unsigned n = 0;
    for (char *p = strtok(line, " "); p != NULL && n < 6u; p = strtok(NULL, " ")) {
        f[n++] = p;
    }
    if (n < 4u || n > 5u) {
        printf("FAIL line %u: %u fields\n", lineno, n);
        return 1;
    }
    char p1[512];
    char p2[512];
    PolicyGrants g;
    if (parse_grants(f[2], &g) != 0 || decode(f[3], strlen(f[3]), p1, sizeof p1) < 0 ||
        (n == 5u && decode(f[4], strlen(f[4]), p2, sizeof p2) < 0)) {
        printf("FAIL line %u: cannot decode\n", lineno);
        return 1;
    }
    int known;
    int got = run_op(f[0], p1, p2, &g, &known);
    int want = strcmp(f[1], "allow") == 0;
    if (!known || (!want && strcmp(f[1], "deny") != 0) || got != want) {
        printf("FAIL line %u: %s %s grants=%s path=%s -> %s\n", lineno, f[0], f[1], f[2], f[3], got ? "allow" : "deny");
        return 1;
    }
    g_checked++;
    return 0;
}

static void vectors(void)
{
    FILE *fp = fopen("policy_vectors.txt", "rb");
    if (fp == NULL) {
        fp = fopen("rosalina-mcp/host/policy_vectors.txt", "rb");
    }
    if (fp == NULL) {
        printf("FAIL cannot open policy_vectors.txt\n");
        g_failed++;
        return;
    }
    char line[2048];
    unsigned no = 0;
    while (fgets(line, sizeof line, fp) != NULL) {
        no++;
        size_t n = strlen(line);
        while (n > 0 && (line[n - 1u] == '\n' || line[n - 1u] == '\r')) {
            line[--n] = '\0';
        }
        if (n == 0 || line[0] == '#') {
            continue;
        }
        g_failed += one_line(line, no);
    }
    (void)fclose(fp);
    printf("%s vectors: %d lines checked\n", (g_failed == 0) ? "ok  " : "FAIL", g_checked);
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

static void c_only(void)
{
    PolicyGrants g;
    memset(&g, 0, sizeof g);
    expect("NULL path is refused by every call", policy_may_read(NULL) != POLICY_OK && policy_may_write(NULL, NULL) != POLICY_OK &&
           policy_may_mkdir(NULL, NULL) != POLICY_OK && policy_may_delete(NULL, NULL) != POLICY_OK &&
           policy_may_rename(NULL, "/3ds/a", NULL) != POLICY_OK && policy_may_rename("/3ds/a", NULL, NULL) != POLICY_OK &&
           policy_may_grant(NULL, 0) != POLICY_OK);
    expect("reasons", policy_may_write("/luma/x", NULL) == POLICY_NEVER && policy_may_write("/", NULL) == POLICY_ROOT_OR_PARENT &&
           policy_may_write("/3ds-mcp", NULL) == POLICY_ROOT_OR_PARENT && policy_may_write("/zz/a", NULL) == POLICY_NOT_ALLOWED &&
           policy_may_write("/3ds/a~1", NULL) == POLICY_ALIAS && policy_may_write("/3ds/a?", NULL) == POLICY_BAD_FORM &&
           policy_may_read("/luma/mcp/key.bin") == POLICY_NOT_READABLE && policy_may_grant("/luma", 0) == POLICY_NOT_GRANTABLE);
    /* an entry that is not NUL-terminated within its array is ignored, never read past */
    memset(g.folder[0], 'a', sizeof g.folder[0]);
    g.folder[0][0] = '/';
    g.count = 1;
    expect("unterminated grant entry is ignored", policy_may_write("/aaa/x", &g) == POLICY_NOT_ALLOWED);
    /* a count above the table size is clamped, not trusted */
    memset(&g, 0, sizeof g);
    strcpy(g.folder[POLICY_MAX_GRANTS - 1u], "/Last");
    g.count = 1000;
    expect("grant count is clamped", policy_may_write("/Last/x", &g) == POLICY_OK && policy_may_write("/Other/x", &g) != POLICY_OK);
    expect("count 0 grants nothing", (g.count = 0, policy_may_write("/Last/x", &g) != POLICY_OK));
    char big[PLAT_PATH_MAX + 40u];
    memset(big, 'a', sizeof big);
    big[0] = '/';
    big[sizeof big - 1u] = '\0';
    expect("a very long path is refused, not overrun", policy_check_form(big) == POLICY_BAD_FORM);
}

int main(void)
{
    vectors();
    c_only();
    if (g_failed != 0) {
        printf("%d FAILED\n", g_failed);
        return 1;
    }
    printf("test_policy: all ok\n");
    return 0;
}
