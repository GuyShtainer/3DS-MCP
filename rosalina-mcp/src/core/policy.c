/* SPDX-License-Identifier: GPL-3.0-or-later
 * Path policy of the console (PLAN 6.3, 6.3a). See policy.h for the rules. */
#include "small.h"
#include "policy.h"

#include <string.h>

#define MAX_PATH_SCAN (PLAT_PATH_MAX + 1u)
#define POLICY_PART_SUFFIX ".mcp-part"

static const char *const k_never_trees[] = {"/luma", "/Nintendo 3DS", "/gm9", "/boot9strap", "/3ds-mcp/link"};
static const char *const k_never_files[] = {"/boot.firm", "/boot.3dsx"};
static const char *const k_roots[] = {"/3ds-mcp", "/3ds"};
/* M6 step 7: the evidence trees. The folder itself is never deleted, renamed or replaced by a file; below it the normal rules hold. */
static const char *const k_evidence[] = {"/3ds-mcp/probe", "/3ds-mcp/testapp", "/3ds-mcp/fsmatrix"};
#define N_EVIDENCE (sizeof k_evidence / sizeof k_evidence[0])
#define N_NEVER_TREES (sizeof k_never_trees / sizeof k_never_trees[0])
#define N_NEVER_FILES (sizeof k_never_files / sizeof k_never_files[0])
#define N_ROOTS (sizeof k_roots / sizeof k_roots[0])

static unsigned char fold(unsigned char c)
{
    return (c >= 'A' && c <= 'Z') ? (unsigned char)(c + ('a' - 'A')) : c;
}

static int is_digit(unsigned char c) { return c >= '0' && c <= '9'; }

/* Equal, ignoring ASCII case. */
static int eq_nocase(const char *a, const char *b)
{
    size_t i = 0;
    for (; a[i] != '\0' && b[i] != '\0'; i++) {
        if (fold((unsigned char)a[i]) != fold((unsigned char)b[i])) {
            return 0;
        }
    }
    return a[i] == b[i];
}

/* path equals root, or lies below it (the next byte after the root is a slash). root has no trailing slash. */
static int under(const char *path, const char *root)
{
    size_t n = strlen(root);
    for (size_t i = 0; i < n; i++) {
        if (path[i] == '\0' || fold((unsigned char)path[i]) != fold((unsigned char)root[i])) {
            return 0;
        }
    }
    return path[n] == '\0' || path[n] == '/';
}

/* The text after the last slash. */
static const char *last_name(const char *path)
{
    const char *slash = strrchr(path, '/');
    return (slash != NULL) ? slash + 1 : path;
}

static int ends_with_nocase(const char *s, const char *suffix)
{
    size_t n = strlen(s);
    size_t m = strlen(suffix);
    return n >= m && eq_nocase(s + (n - m), suffix);
}

/* One component, [start, start+len), against the alias rules. */
static int component_is_alias(const char *c, size_t len)
{
    for (size_t i = 0; i < len; i++) {
        if (c[i] == '\\') {
            return 1;
        }
        if (c[i] == '~' && i + 1u < len && is_digit((unsigned char)c[i + 1u])) {
            return 1;
        }
    }
    /* a trailing "." or " " is trimmed by FAT, and a leading " " may be (UNVERIFIED on the 3DS): refuse both */
    return len > 0 && (c[0] == ' ' || c[len - 1u] == '.' || c[len - 1u] == ' ');
}

/* strlen, but never reads past limit bytes (strnlen is POSIX, not C11). */
static size_t bounded_len(const char *s, size_t limit)
{
    size_t n = 0;
    while (n < limit && s[n] != '\0') {
        n++;
    }
    return n;
}

PolicyVerdict policy_check_form(const char *path)
{
    if (path == NULL) {
        return POLICY_BAD_FORM;
    }
    size_t len = bounded_len(path, MAX_PATH_SCAN); /* callers hold PLAT_PATH_MAX + 1 bytes */
    if (len == 0 || len > PLAT_PATH_MAX || path[0] != '/') {
        return POLICY_BAD_FORM;
    }
    for (size_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)path[i];
        if (c < 0x20u || c > 0x7Eu || strchr("\"*:<>?|", c) != NULL) {
            return POLICY_BAD_FORM;
        }
    }
    if (len == 1u) {
        return POLICY_OK; /* the root */
    }
    int alias = 0;
    size_t start = 1u;
    for (size_t i = 1; i <= len; i++) {
        if (path[i] != '/' && path[i] != '\0') {
            continue;
        }
        size_t clen = i - start;
        if (clen == 0 || (clen == 2u && path[start] == '.' && path[start + 1u] == '.')) {
            return POLICY_BAD_FORM; /* empty component, or ".." */
        }
        alias = alias || component_is_alias(path + start, clen);
        start = i + 1u;
    }
    if (alias) {
        return POLICY_ALIAS;
    }
    /* PROTOCOL 6.2: a part file belongs to its transfer; the internal sequence does not pass through policy */
    return ends_with_nocase(last_name(path), POLICY_PART_SUFFIX) ? POLICY_PART_FILE : POLICY_OK;
}

static int is_root(const char *path) { return path[0] == '/' && path[1] == '\0'; }

static int is_never(const char *path)
{
    for (size_t i = 0; i < N_NEVER_TREES; i++) {
        if (under(path, k_never_trees[i])) {
            return 1;
        }
    }
    const char *name = last_name(path);
    if (eq_nocase(name, "boot.firm") || eq_nocase(name, "boot.3dsx")) {
        return 1; /* these final names, in any folder */
    }
    return strchr(path + 1, '/') == NULL && ends_with_nocase(name, ".firm"); /* *.firm in the root */
}

/* "/" or a proper ancestor of a never path. */
static int is_root_or_parent(const char *path)
{
    if (is_root(path)) {
        return 1;
    }
    for (size_t i = 0; i < N_NEVER_TREES; i++) {
        if (!eq_nocase(path, k_never_trees[i]) && under(k_never_trees[i], path)) {
            return 1;
        }
    }
    for (size_t i = 0; i < N_NEVER_FILES; i++) {
        if (!eq_nocase(path, k_never_files[i]) && under(k_never_files[i], path)) {
            return 1;
        }
    }
    return 0;
}

PolicyVerdict policy_may_grant(const char *folder, int exists_as_file)
{
    PolicyVerdict v = policy_check_form(folder);
    if (v != POLICY_OK) {
        return v;
    }
    if (exists_as_file || is_root(folder) || is_never(folder) || is_root_or_parent(folder)) {
        return POLICY_NOT_GRANTABLE;
    }
    return POLICY_OK;
}

/* Is path inside an allowed root? strict: the root itself does not count. */
static int in_allowed_root(const char *path, const PolicyGrants *grants, int strict)
{
    for (size_t i = 0; i < N_ROOTS; i++) {
        if (under(path, k_roots[i]) && !(strict && eq_nocase(path, k_roots[i]))) {
            return 1;
        }
    }
    if (grants == NULL) {
        return 0;
    }
    uint32_t n = (grants->count < POLICY_MAX_GRANTS) ? grants->count : POLICY_MAX_GRANTS;
    for (uint32_t i = 0; i < n; i++) {
        const char *g = grants->folder[i];
        if (memchr(g, '\0', sizeof grants->folder[i]) == NULL || policy_may_grant(g, 0) != POLICY_OK) {
            continue; /* unterminated or not grantable: ignored, never widens */
        }
        if (under(path, g) && !(strict && eq_nocase(path, g))) {
            return 1;
        }
    }
    return 0;
}

/* Exactly one of the evidence tree roots (ASCII case folded). */
static int is_evidence_root(const char *path)
{
    for (size_t i = 0; i < N_EVIDENCE; i++) {
        if (eq_nocase(path, k_evidence[i])) {
            return 1;
        }
    }
    return 0;
}

static PolicyVerdict state_change(const char *path, const PolicyGrants *grants, int strict)
{
    PolicyVerdict v = policy_check_form(path);
    if (v != POLICY_OK) {
        return v;
    }
    if (is_never(path)) {
        return POLICY_NEVER; /* wins over every grant */
    }
    if (is_root_or_parent(path)) {
        return POLICY_ROOT_OR_PARENT;
    }
    return in_allowed_root(path, grants, strict) ? POLICY_OK : POLICY_NOT_ALLOWED;
}

PolicyVerdict policy_may_read(const char *path)
{
    PolicyVerdict v = policy_check_form(path);
    if (v != POLICY_OK) {
        return v;
    }
    if (eq_nocase(path, "/luma/mcp/key.bin") || eq_nocase(path, "/luma/mcp/key.bin.tmp")) {
        return POLICY_NOT_READABLE; /* the key and its temp file (mcp_plat writes the key to the .tmp first) */
    }
    return POLICY_OK;
}

/* A write, delete or rename end: the evidence roots are refused as POLICY_NEVER after the form check. */
static PolicyVerdict state_change_kept(const char *path, const PolicyGrants *grants)
{
    PolicyVerdict v = state_change(path, grants, 1);
    return (v == POLICY_OK && is_evidence_root(path)) ? POLICY_NEVER : v;
}

PolicyVerdict policy_may_write(const char *path, const PolicyGrants *grants)
{
    return state_change_kept(path, grants);
}

PolicyVerdict policy_may_mkdir(const char *path, const PolicyGrants *grants)
{
    return state_change(path, grants, 0);
}

PolicyVerdict policy_may_delete(const char *path, const PolicyGrants *grants)
{
    return state_change_kept(path, grants);
}

PolicyVerdict policy_may_rename(const char *from, const char *to, const PolicyGrants *grants)
{
    PolicyVerdict v = policy_may_delete(from, grants);
    return (v != POLICY_OK) ? v : policy_may_write(to, grants);
}
