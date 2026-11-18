/* SPDX-License-Identifier: GPL-3.0-or-later
 * owned.txt, grants.txt and epoch: strict parsers and writers, see lists.h.
 */
#include "lists.h"

#include <string.h>

/* ---- shared helpers ---- */

/* The next line of data from *pos: start and length (no newline). Returns 0, or -1 when there is no newline
 * before len or the line is longer than max. */
static int next_line(const uint8_t *data, size_t len, size_t *pos, size_t max, size_t *start, size_t *n)
{
    size_t i = *pos;
    while (i < len && data[i] != (uint8_t)'\n' && i - *pos <= max) { /* bounded by len */
        i++;
    }
    if (i >= len || data[i] != (uint8_t)'\n' || i - *pos > max) {
        return -1;
    }
    *start = *pos;
    *n = i - *pos;
    *pos = i + 1u;
    return 0;
}

/* The whole-file end line of owned.txt and grants.txt (PLAN 6.2a): the last line is exactly "end = 1". Sets *body to
 * the length of the data before it. Returns 0, or -1 when the line is missing or does not start a line. An empty list
 * is a file holding only this line, so a torn or empty file is never mistaken for an empty list. */
static int strip_end(const uint8_t *data, size_t len, size_t *body)
{
    size_t n = LISTS_END_LINE_LEN;
    if (data == NULL || len < n || memcmp(data + (len - n), LISTS_END_LINE, n) != 0 ||
        (len > n && data[len - n - 1u] != (uint8_t)'\n')) {
        return -1;
    }
    *body = len - n;
    return 0;
}

/* decimal without sign or leading zero, at most max_digits digits, value <= hi. Returns bytes used or -1. */
static int scan_dec(const uint8_t *s, size_t n, size_t max_digits, uint64_t hi, uint64_t *out)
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

static int hex_digit(uint8_t c)
{
    if (c >= (uint8_t)'0' && c <= (uint8_t)'9') {
        return (int)(c - (uint8_t)'0');
    }
    if (c >= (uint8_t)'a' && c <= (uint8_t)'f') {
        return 10 + (int)(c - (uint8_t)'a');
    }
    return -1;
}

static int scan_hex(const uint8_t *s, size_t n, size_t digits, uint8_t *bytes_out)
{
    if (n < digits || digits % 2u != 0u) {
        return -1;
    }
    for (size_t i = 0; i < digits; i += 2u) {
        int hi = hex_digit(s[i]);
        int lo = hex_digit(s[i + 1u]);
        if (hi < 0 || lo < 0) {
            return -1;
        }
        bytes_out[i / 2u] = (uint8_t)((hi << 4) | lo);
    }
    return 0;
}

/* ---- owned.txt ---- */

static int owned_line(const uint8_t *s, size_t n, OwnedEntry *e)
{
    uint8_t idb[8];
    uint64_t ver;
    uint64_t size;
    int used;
    size_t at = 16u;
    if (n < 16u + 1u + 1u + 1u + 1u || scan_hex(s, n, 16u, idb) != 0 || s[16] != (uint8_t)' ') {
        return -1;
    }
    e->id = 0;
    for (unsigned i = 0; i < 8u; i++) {
        e->id = (e->id << 8) | idb[i];
    }
    at++;
    used = scan_dec(s + at, n - at, 5u, 0xFFFFu, &ver);
    if (used < 0) {
        return -1;
    }
    at += (size_t)used;
    if (at >= n || s[at] != (uint8_t)' ') {
        return -1;
    }
    at++;
    used = scan_dec(s + at, n - at, 20u, UINT64_MAX, &size);
    if (used < 0 || at + (size_t)used != n) {
        return -1;
    }
    e->version = (uint16_t)ver;
    e->size = size;
    return 0;
}

int owned_parse(const uint8_t *data, size_t len, OwnedList *out)
{
    size_t pos = 0;
    if (out == NULL) {
        return -1;
    }
    memset(out, 0, sizeof *out);
    if (len > LISTS_OWNED_FILE_MAX || strip_end(data, len, &len) != 0) {
        return -1;
    }
    while (pos < len) { /* bounded: pos grows by at least one per pass */
        size_t start;
        size_t n;
        OwnedEntry *slot = &out->e[out->count < LISTS_MAX_OWNED ? out->count : 0u];
        if (next_line(data, len, &pos, 44u, &start, &n) != 0 || out->count >= LISTS_MAX_OWNED ||
            owned_line(data + start, n, slot) != 0) {
            memset(out, 0, sizeof *out);
            return -1;
        }
        for (unsigned i = 0; i < out->count; i++) {
            if (out->e[i].id == slot->id) {
                memset(out, 0, sizeof *out);
                return -1;
            }
        }
        out->count++;
    }
    return 0;
}

/* ---- output buffer ---- */

typedef struct {
    char *buf;
    size_t cap;
    size_t at;
    int bad;
} Out;

static void put_bytes(Out *o, const char *s, size_t n)
{
    if (o->bad || n > o->cap - o->at) {
        o->bad = 1;
        return;
    }
    memcpy(o->buf + o->at, s, n);
    o->at += n;
}

static void put_dec(Out *o, uint64_t v)
{
    char tmp[20];
    size_t n = 0;
    do { /* bounded: at most 20 digits */
        tmp[n++] = (char)('0' + (unsigned)(v % 10u));
        v /= 10u;
    } while (v != 0u);
    while (n > 0u) {
        n--;
        put_bytes(o, &tmp[n], 1u);
    }
}

static void put_hex(Out *o, const uint8_t *b, size_t n)
{
    static const char digits[] = "0123456789abcdef";
    for (size_t i = 0; i < n; i++) {
        char two[2];
        two[0] = digits[b[i] >> 4];
        two[1] = digits[b[i] & 15u];
        put_bytes(o, two, 2u);
    }
}

int owned_format(const OwnedList *l, char *out, size_t cap, size_t *written)
{
    Out o;
    if (l == NULL || out == NULL || written == NULL || l->count > LISTS_MAX_OWNED) {
        return -1;
    }
    o.buf = out;
    o.cap = cap;
    o.at = 0;
    o.bad = 0;
    for (unsigned i = 0; i < l->count; i++) {
        uint8_t idb[8];
        for (unsigned j = 0; j < i; j++) {
            if (l->e[j].id == l->e[i].id) {
                return -1;
            }
        }
        for (unsigned k = 0; k < 8u; k++) {
            idb[k] = (uint8_t)(l->e[i].id >> (56u - 8u * k));
        }
        put_hex(&o, idb, 8u);
        put_bytes(&o, " ", 1u);
        put_dec(&o, l->e[i].version);
        put_bytes(&o, " ", 1u);
        put_dec(&o, l->e[i].size);
        put_bytes(&o, "\n", 1u);
    }
    put_bytes(&o, LISTS_END_LINE, LISTS_END_LINE_LEN);
    if (o.bad) {
        return -1;
    }
    *written = o.at;
    return 0;
}

/* ---- grants.txt ---- */

int grants_path_ok(const char *path)
{
    size_t n;
    size_t comp_start = 1;
    if (path == NULL || path[0] != '/') {
        return 0;
    }
    n = 0;
    while (n <= LISTS_PATH_MAX && path[n] != '\0') { /* bounded */
        n++;
    }
    if (n < 2u || n > LISTS_PATH_MAX || path[n - 1u] == '/') {
        return 0;
    }
    for (size_t i = 1; i <= n; i++) { /* bounded by n; i == n closes the last component */
        char c = path[i];
        if (i < n && ((unsigned char)c < 0x20u || (unsigned char)c > 0x7Eu || strchr("\\:*?\"<>|", c) != NULL)) {
            return 0;
        }
        if (i == n || c == '/') {
            size_t clen = i - comp_start;
            if (clen == 0u || (clen == 1u && path[comp_start] == '.') ||
                (clen == 2u && path[comp_start] == '.' && path[comp_start + 1u] == '.')) {
                return 0;
            }
            comp_start = i + 1u;
        }
    }
    return 1;
}

static int grants_dup(const GrantList *l, unsigned upto, const char *path)
{
    for (unsigned i = 0; i < upto; i++) {
        if (strcmp(l->path[i], path) == 0) {
            return 1;
        }
    }
    return 0;
}

int grants_parse(const uint8_t *data, size_t len, GrantList *out)
{
    size_t pos = 0;
    if (out == NULL) {
        return -1;
    }
    memset(out, 0, sizeof *out);
    if (len > LISTS_GRANTS_FILE_MAX || strip_end(data, len, &len) != 0) {
        return -1;
    }
    while (pos < len) { /* bounded: pos grows by at least one per pass */
        size_t start;
        size_t n;
        if (next_line(data, len, &pos, LISTS_PATH_MAX, &start, &n) != 0 || out->count >= LISTS_MAX_GRANTS) {
            memset(out, 0, sizeof *out);
            return -1;
        }
        memcpy(out->path[out->count], data + start, n);
        out->path[out->count][n] = '\0';
        if (memchr(data + start, 0, n) != NULL || !grants_path_ok(out->path[out->count]) ||
            grants_dup(out, out->count, out->path[out->count])) {
            memset(out, 0, sizeof *out);
            return -1;
        }
        out->count++;
    }
    return 0;
}

int grants_format(const GrantList *l, char *out, size_t cap, size_t *written)
{
    Out o;
    if (l == NULL || out == NULL || written == NULL || l->count > LISTS_MAX_GRANTS) {
        return -1;
    }
    o.buf = out;
    o.cap = cap;
    o.at = 0;
    o.bad = 0;
    for (unsigned i = 0; i < l->count; i++) {
        if (memchr(l->path[i], 0, sizeof l->path[i]) == NULL || !grants_path_ok(l->path[i]) ||
            grants_dup(l, i, l->path[i])) {
            return -1;
        }
        put_bytes(&o, l->path[i], strlen(l->path[i]));
        put_bytes(&o, "\n", 1u);
    }
    put_bytes(&o, LISTS_END_LINE, LISTS_END_LINE_LEN);
    if (o.bad) {
        return -1;
    }
    *written = o.at;
    return 0;
}

/* ---- epoch ---- */

int epoch_parse(const uint8_t *data, size_t len, EpochRec *out)
{
    uint64_t boot;
    int used;
    if (out == NULL) {
        return -1;
    }
    memset(out, 0, sizeof *out);
    if (data == NULL || len < 2u + 64u + 1u || len > LISTS_EPOCH_FILE_MAX) {
        return -1;
    }
    used = scan_dec(data, len, 10u, 0xFFFFFFFEu, &boot); /* 0xFFFFFFFF would wrap on the caller's increment */
    if (used < 0 || (size_t)used + 1u + 64u + 1u != len || data[used] != (uint8_t)' ' ||
        data[len - 1u] != (uint8_t)'\n' || scan_hex(data + used + 1, 64u, 64u, out->pool) != 0) {
        memset(out, 0, sizeof *out);
        return -1;
    }
    out->boot_count = (uint32_t)boot;
    return 0;
}

int epoch_format(const EpochRec *r, char *out, size_t cap, size_t *written)
{
    Out o;
    if (r == NULL || out == NULL || written == NULL) {
        return -1;
    }
    o.buf = out;
    o.cap = cap;
    o.at = 0;
    o.bad = 0;
    put_dec(&o, r->boot_count);
    put_bytes(&o, " ", 1u);
    put_hex(&o, r->pool, LISTS_EPOCH_POOL_LEN);
    put_bytes(&o, "\n", 1u);
    if (o.bad) {
        return -1;
    }
    *written = o.at;
    return 0;
}
