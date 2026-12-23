/* SPDX-License-Identifier: GPL-3.0-or-later
 * mcp.ini parser and writer, see ini.h.
 */
#include "small.h"
#include "ini.h"

#include <stddef.h>
#include <string.h>

#include "numtext.h"

void ini_defaults(McpIni *c)
{
    if (c == NULL) {
        return;
    }
    memset(c, 0, sizeof *c);
    c->enabled = 0;
    c->port = 4960u;
    c->allow_write = 1;
    c->allow_install = 1;
    c->allow_delete = INI_DELETE_OWN;
    c->allow_launch = INI_DELETE_ANY; /* LF-1: who APP_LAUNCH may start (APP_CLOSE is always refused since LF-CLOSE, without MCP_APP_CLOSE; with it, this also decides who may be closed); off / own / any; default any (G2, Guy 2026-12-03) */
    c->protect_count = 0;
    c->stream_quality = 2;
    c->stream_fps = 10;
    c->sys_floor_kb = 1024u;
    c->held_cap_kb = 0u; /* 0 = no cap beyond the floor (PLAN 2.4, G1 rev4) */
}

void ini_deny_all(McpIni *c)
{
    if (c == NULL) {
        return;
    }
    ini_defaults(c);
    c->enabled = 0;
    c->allow_write = 0;
    c->allow_install = 0;
    c->allow_delete = INI_DELETE_OFF;
    c->allow_launch = INI_DELETE_OFF;
}

/* ---- value parsers: exact forms, no sign, no leading zero, no spaces ---- */

static int parse_dec(const uint8_t *s, size_t n, uint32_t lo, uint32_t hi, uint32_t *out)
{
    uint64_t v;
    if (nt_scan_dec(s, n, 10u, hi, &v) != (int)n || v < lo) { /* the whole field is the number */
        return -1;
    }
    *out = (uint32_t)v;
    return 0;
}

static int parse_protect(const uint8_t *s, size_t n, McpIni *c)
{
    size_t at = 0;
    c->protect_count = 0;
    if (n == 0u) {
        return 0;
    }
    for (;;) { /* bounded: at advances by 17 each pass and the count is capped */
        uint64_t id;
        if (c->protect_count >= INI_MAX_PROTECT || n - at < 16u || nt_scan_hex16(s + at, &id) != 0) {
            return -1;
        }
        for (unsigned i = 0; i < c->protect_count; i++) {
            if (c->protect[i] == id) {
                return -1;
            }
        }
        c->protect[c->protect_count++] = id;
        at += 16u;
        if (at == n) {
            return 0;
        }
        if (s[at] != (uint8_t)',') {
            return -1;
        }
        at++;
    }
}

static int key_is(const uint8_t *k, size_t kn, const char *name)
{
    size_t nn = strlen(name);
    return kn == nn && memcmp(k, name, nn) == 0;
}

typedef struct {
    McpIni cfg;
    uint32_t seen; /* bit per row of k_field */
    int end_seen;
} Parse;

/* The keys of the file, once, for the reader and the writer, in the order the writer uses. size 1, 2 or 4: a decimal number of
 * that many bytes in lo..hi; F_WORD: one byte, an index into k_word; F_LIST: the protect ids. */
#define F_WORD 0u
#define F_LIST 8u
typedef struct {
    char name[15];
    uint8_t size;
    uint8_t off;
    uint16_t lo;
    uint32_t hi;
} Field;
#define FIELD(key, sz, lo_, hi_) { #key, sz, (uint8_t)offsetof(McpIni, key), lo_, hi_ }

static const Field k_field[] = {
    FIELD(enabled, 1u, 0u, 1u),
    FIELD(port, 2u, INI_PORT_MIN, INI_PORT_MAX),
    FIELD(allow_write, 1u, 0u, 1u),
    FIELD(allow_install, 1u, 0u, 1u),
    FIELD(allow_delete, F_WORD, 0u, 2u),
    FIELD(allow_launch, F_WORD, 0u, 2u),
#ifdef MCP_AUTO_UPDATE
    FIELD(auto_update, 1u, 0u, 1u),
#endif
    FIELD(protect, F_LIST, 0u, 0u),
    FIELD(stream_quality, 1u, 0u, 3u),
    FIELD(stream_fps, 1u, 1u, INI_FPS_MAX),
    FIELD(sys_floor_kb, 4u, INI_FLOOR_KB_MIN, INI_FLOOR_KB_MAX),
    FIELD(held_cap_kb, 4u, 0u, INI_HELD_KB_MAX),
};
#define FIELDS (sizeof k_field / sizeof k_field[0])
static const char k_word[3][4] = {"own", "any", "off"}; /* by IniDelete */
_Static_assert(offsetof(McpIni, held_cap_kb) < 256u, "Field.off is one byte");
_Static_assert(__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__, "the number copies below start at the low byte");

static int apply_field(const Field *f, const uint8_t *v, size_t vn, McpIni *c)
{
    uint32_t x = 0;
    size_t size = f->size;
    if (size == F_LIST) {
        return parse_protect(v, vn, c);
    }
    if (size == F_WORD) {
        while (x < 3u && !(vn == 3u && memcmp(v, k_word[x], 3) == 0)) {
            x++;
        }
        if (x == 3u) {
            return -1;
        }
        size = 1u;
    } else if (parse_dec(v, vn, f->lo, f->hi, &x) != 0) {
        return -1;
    }
    memcpy((uint8_t *)c + f->off, &x, size);
    return 0;
}

/* One "key = value" line (no line end). Returns 0 or -1 (damaged). */
static int apply_line(Parse *p, const uint8_t *line, size_t n)
{
    size_t kn = 0;
    size_t at;
    const uint8_t *val;
    size_t vn;
    unsigned which = 0;

    while (kn < n && ((line[kn] >= (uint8_t)'a' && line[kn] <= (uint8_t)'z') ||
                      (line[kn] >= (uint8_t)'0' && line[kn] <= (uint8_t)'9') || line[kn] == (uint8_t)'_')) {
        kn++;
    }
    if (kn == 0u || kn > 32u) {
        return -1;
    }
    at = kn;
    while (at < n && line[at] == (uint8_t)' ') {
        at++;
    }
    if (at >= n || line[at] != (uint8_t)'=') {
        return -1;
    }
    at++;
    while (at < n && line[at] == (uint8_t)' ') {
        at++;
    }
    val = line + at;
    vn = n - at;
    if (vn > 0u && val[vn - 1u] == (uint8_t)' ') { /* no trailing spaces */
        return -1;
    }
    if (key_is(line, kn, "end")) {
        uint32_t x;
        if (p->end_seen || parse_dec(val, vn, 1, 1, &x) != 0) {
            return -1;
        }
        p->end_seen = 1;
        return 0;
    }
    while (which < FIELDS && !key_is(line, kn, k_field[which].name)) {
        which++;
    }
    if (which == FIELDS) {
        return 0; /* unknown key, well-formed: ignored */
    }
    if ((p->seen & (1u << which)) != 0u) {
        return -1; /* duplicate */
    }
    p->seen |= 1u << which;
    return apply_field(&k_field[which], val, vn, &p->cfg);
}

static int parse_all(Parse *p, const uint8_t *data, size_t len)
{
    size_t pos = 0;
    if (len == 0u || len > INI_MAX_FILE || data == NULL) {
        return -1;
    }
    while (pos < len) { /* bounded: pos grows by at least one per pass */
        size_t eol = pos;
        size_t n;
        while (eol < len && data[eol] != (uint8_t)'\n' && eol - pos <= INI_MAX_LINE + 1u) {
            eol++;
        }
        if (eol >= len || data[eol] != (uint8_t)'\n') {
            return -1; /* a last line without its newline, or a line that is too long */
        }
        n = eol - pos;
        if (n > 0u && data[eol - 1u] == (uint8_t)'\r') {
            n--; /* CRLF */
        }
        if (n > INI_MAX_LINE) {
            return -1;
        }
        for (size_t i = 0; i < n; i++) {
            if (data[pos + i] < 0x20u || data[pos + i] > 0x7Eu) {
                return -1;
            }
        }
        if (n > 0u && data[pos] != (uint8_t)'#') {
            if (p->end_seen || apply_line(p, data + pos, n) != 0) {
                return -1; /* data after the end line, or a bad line */
            }
        }
        pos = eol + 1u;
    }
    return p->end_seen ? 0 : -1;
}

IniOutcome ini_load(const uint8_t *data, size_t len, int present, McpIni *out)
{
    Parse p;
    if (out == NULL) {
        return INI_DAMAGED;
    }
    if (!present) {
        ini_defaults(out);
        return INI_MISSING;
    }
    memset(&p, 0, sizeof p);
    ini_defaults(&p.cfg);
    if (parse_all(&p, data, len) != 0) {
        ini_deny_all(out);
        return INI_DAMAGED;
    }
    *out = p.cfg;
    return INI_WHOLE;
}

/* ---- writer ---- */

typedef struct {
    char *buf;
    size_t cap;
    size_t at;
    int bad;
} Out;

static void put_mem(Out *o, const char *s, size_t n)
{
    if (o->bad || n > o->cap - o->at) {
        o->bad = 1;
        return;
    }
    memcpy(o->buf + o->at, s, n);
    o->at += n;
}

static void put_str(Out *o, const char *s)
{
    put_mem(o, s, strlen(s));
}

static void put_dec(Out *o, uint32_t v)
{
    char t[20];
    put_mem(o, t, nt_dec(t, v));
}

static void put_hex16(Out *o, uint64_t v)
{
    char t[16];
    nt_hex_fixed(t, v, 16u);
    put_mem(o, t, 16u);
}

static uint32_t field_num(const McpIni *c, const Field *f)
{
    uint32_t v = 0;
    memcpy(&v, (const uint8_t *)c + f->off, f->size == F_WORD ? 1u : f->size);
    return v;
}

int ini_format(const McpIni *c, char *out, size_t cap, size_t *written)
{
    Out o;
    if (c == NULL || out == NULL || written == NULL || c->protect_count > INI_MAX_PROTECT) {
        return -1;
    }
    for (unsigned i = 0; i < c->protect_count; i++) {
        for (unsigned k = 0; k < i; k++) {
            if (c->protect[k] == c->protect[i]) {
                return -1; /* ini_load calls a duplicate DAMAGED: never write a file the reader would refuse */
            }
        }
    }
    o.buf = out;
    o.cap = cap;
    o.at = 0;
    o.bad = 0;
    for (const Field *f = k_field; f < k_field + FIELDS; f++) {
        put_str(&o, f->name);
        put_str(&o, " = ");
        if (f->size == F_LIST) {
            for (unsigned i = 0; i < c->protect_count; i++) {
                if (i > 0u) {
                    put_str(&o, ",");
                }
                put_hex16(&o, c->protect[i]);
            }
        } else {
            uint32_t v = field_num(c, f);
            if (v < f->lo || v > f->hi) {
                return -1; /* the reader would refuse it */
            }
            if (f->size == F_WORD) {
                put_str(&o, k_word[v]);
            } else {
                put_dec(&o, v);
            }
        }
        put_str(&o, "\n");
    }
    put_str(&o, "end = 1\n");
    if (o.bad) {
        return -1;
    }
    *written = o.at;
    return 0;
}
