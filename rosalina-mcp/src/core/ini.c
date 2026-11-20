/* SPDX-License-Identifier: GPL-3.0-or-later
 * mcp.ini parser and writer, see ini.h.
 */
#include "ini.h"

#include <string.h>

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
}

/* ---- value parsers: exact forms, no sign, no leading zero, no spaces ---- */

static int parse_dec(const uint8_t *s, size_t n, uint32_t lo, uint32_t hi, uint32_t *out)
{
    uint64_t v = 0;
    if (n == 0u || n > 10u || (n > 1u && s[0] == (uint8_t)'0')) {
        return -1;
    }
    for (size_t i = 0; i < n; i++) { /* bounded by n <= 10 */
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

static int parse_hex16(const uint8_t *s, uint64_t *out)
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

static int parse_protect(const uint8_t *s, size_t n, McpIni *c)
{
    size_t at = 0;
    c->protect_count = 0;
    if (n == 0u) {
        return 0;
    }
    for (;;) { /* bounded: at advances by 17 each pass and the count is capped */
        uint64_t id;
        if (c->protect_count >= INI_MAX_PROTECT || n - at < 16u || parse_hex16(s + at, &id) != 0) {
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
    uint32_t seen; /* bit per known key */
    int end_seen;
} Parse;

enum { K_ENABLED, K_PORT, K_WRITE, K_INSTALL, K_DELETE, K_PROTECT, K_QUALITY, K_FPS, K_FLOOR, K_HELD, K_COUNT };

static int apply_flag(const uint8_t *v, size_t vn, uint8_t *dst)
{
    uint32_t x;
    if (parse_dec(v, vn, 0, 1, &x) != 0) {
        return -1;
    }
    *dst = (uint8_t)x;
    return 0;
}

static int apply_delete(const uint8_t *v, size_t vn, uint8_t *dst)
{
    if (vn == 3u && memcmp(v, "own", 3) == 0) {
        *dst = INI_DELETE_OWN;
    } else if (vn == 3u && memcmp(v, "any", 3) == 0) {
        *dst = INI_DELETE_ANY;
    } else if (vn == 3u && memcmp(v, "off", 3) == 0) {
        *dst = INI_DELETE_OFF;
    } else {
        return -1;
    }
    return 0;
}

static int apply_num(const uint8_t *v, size_t vn, int which, McpIni *c)
{
    uint32_t x;
    if (which == K_PORT) {
        if (parse_dec(v, vn, INI_PORT_MIN, INI_PORT_MAX, &x) != 0) {
            return -1;
        }
        c->port = (uint16_t)x;
    } else if (which == K_QUALITY) {
        if (parse_dec(v, vn, 0, 3, &x) != 0) {
            return -1;
        }
        c->stream_quality = (uint8_t)x;
    } else if (which == K_FPS) {
        if (parse_dec(v, vn, 1, INI_FPS_MAX, &x) != 0) {
            return -1;
        }
        c->stream_fps = (uint8_t)x;
    } else if (which == K_HELD) {
        if (parse_dec(v, vn, 0, INI_HELD_KB_MAX, &x) != 0) {
            return -1;
        }
        c->held_cap_kb = x;
    } else {
        if (parse_dec(v, vn, INI_FLOOR_KB_MIN, INI_FLOOR_KB_MAX, &x) != 0) {
            return -1;
        }
        c->sys_floor_kb = x;
    }
    return 0;
}

/* One "key = value" line (no line end). Returns 0 or -1 (damaged). */
static int apply_line(Parse *p, const uint8_t *line, size_t n)
{
    size_t kn = 0;
    size_t at;
    const uint8_t *val;
    size_t vn;
    int which = -1;
    int rc;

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
    if (key_is(line, kn, "enabled")) {
        which = K_ENABLED;
    } else if (key_is(line, kn, "port")) {
        which = K_PORT;
    } else if (key_is(line, kn, "allow_write")) {
        which = K_WRITE;
    } else if (key_is(line, kn, "allow_install")) {
        which = K_INSTALL;
    } else if (key_is(line, kn, "allow_delete")) {
        which = K_DELETE;
    } else if (key_is(line, kn, "protect")) {
        which = K_PROTECT;
    } else if (key_is(line, kn, "stream_quality")) {
        which = K_QUALITY;
    } else if (key_is(line, kn, "stream_fps")) {
        which = K_FPS;
    } else if (key_is(line, kn, "sys_floor_kb")) {
        which = K_FLOOR;
    } else if (key_is(line, kn, "held_cap_kb")) {
        which = K_HELD;
    }
    if (which < 0) {
        return 0; /* unknown key, well-formed: ignored */
    }
    if ((p->seen & (1u << (unsigned)which)) != 0u) {
        return -1; /* duplicate */
    }
    p->seen |= 1u << (unsigned)which;
    switch (which) {
    case K_ENABLED: rc = apply_flag(val, vn, &p->cfg.enabled); break;
    case K_WRITE: rc = apply_flag(val, vn, &p->cfg.allow_write); break;
    case K_INSTALL: rc = apply_flag(val, vn, &p->cfg.allow_install); break;
    case K_DELETE: rc = apply_delete(val, vn, &p->cfg.allow_delete); break;
    case K_PROTECT: rc = parse_protect(val, vn, &p->cfg); break;
    default: rc = apply_num(val, vn, which, &p->cfg); break;
    }
    return rc;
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

static void put_str(Out *o, const char *s)
{
    size_t n = strlen(s);
    if (o->bad || n > o->cap - o->at) {
        o->bad = 1;
        return;
    }
    memcpy(o->buf + o->at, s, n);
    o->at += n;
}

static void put_dec(Out *o, uint32_t v)
{
    char tmp[11];
    size_t n = 0;
    do { /* bounded: at most 10 digits */
        tmp[n++] = (char)('0' + (v % 10u));
        v /= 10u;
    } while (v != 0u);
    if (o->bad || n > o->cap - o->at) {
        o->bad = 1;
        return;
    }
    while (n > 0u) {
        o->buf[o->at++] = tmp[--n];
    }
}

static void put_hex16(Out *o, uint64_t v)
{
    static const char digits[] = "0123456789abcdef";
    if (o->bad || 16u > o->cap - o->at) {
        o->bad = 1;
        return;
    }
    for (unsigned i = 0; i < 16u; i++) {
        o->buf[o->at++] = digits[(v >> (60u - 4u * i)) & 15u];
    }
}

int ini_format(const McpIni *c, char *out, size_t cap, size_t *written)
{
    static const char *const k_del[3] = {"own", "any", "off"};
    Out o;
    if (c == NULL || out == NULL || written == NULL) {
        return -1;
    }
    if (c->enabled > 1u || c->allow_write > 1u || c->allow_install > 1u || c->allow_delete > 2u ||
        c->protect_count > INI_MAX_PROTECT || c->port < INI_PORT_MIN || c->stream_quality > 3u ||
        c->stream_fps < 1u || c->stream_fps > INI_FPS_MAX || c->sys_floor_kb < INI_FLOOR_KB_MIN ||
        c->sys_floor_kb > INI_FLOOR_KB_MAX || c->held_cap_kb > INI_HELD_KB_MAX) {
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
    put_str(&o, "enabled = ");
    put_dec(&o, c->enabled);
    put_str(&o, "\nport = ");
    put_dec(&o, c->port);
    put_str(&o, "\nallow_write = ");
    put_dec(&o, c->allow_write);
    put_str(&o, "\nallow_install = ");
    put_dec(&o, c->allow_install);
    put_str(&o, "\nallow_delete = ");
    put_str(&o, k_del[c->allow_delete]);
    put_str(&o, "\nprotect = ");
    for (unsigned i = 0; i < c->protect_count; i++) {
        if (i > 0u) {
            put_str(&o, ",");
        }
        put_hex16(&o, c->protect[i]);
    }
    put_str(&o, "\nstream_quality = ");
    put_dec(&o, c->stream_quality);
    put_str(&o, "\nstream_fps = ");
    put_dec(&o, c->stream_fps);
    put_str(&o, "\nsys_floor_kb = ");
    put_dec(&o, c->sys_floor_kb);
    put_str(&o, "\nheld_cap_kb = ");
    put_dec(&o, c->held_cap_kb);
    put_str(&o, "\nend = 1\n");
    if (o.bad) {
        return -1;
    }
    *written = o.at;
    return 0;
}
