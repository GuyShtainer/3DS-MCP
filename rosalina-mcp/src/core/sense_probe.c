/* SPDX-License-Identifier: GPL-3.0-or-later
 * The pure parts of the sensor probe (slice SN-1). See sense_probe.h. */
#include "sense_probe.h"

#include <string.h>

/* ---- open results ---- */
int sense_open_class(uint32_t code)
{
    if (code == 0u)
        return SENSE_OPEN_OK;
    if (code == SENSE_RES_PORT_FULL)
        return SENSE_OPEN_FULL;
    if (code == SENSE_RES_NOT_REGISTERED)
        return SENSE_OPEN_NOT_REGISTERED;
    if (code == SENSE_RES_REFUSED)
        return SENSE_OPEN_REFUSED;
    return SENSE_OPEN_OTHER;
}

/* ---- the holder check ---- */
static uint32_t busy_detail(uint8_t bit, uint8_t port, int status_read, int capturing)
{
    uint32_t d = (uint32_t)bit & 0xFFu;
    d |= ((uint32_t)port & 0xFu) << 8;
    if (status_read)
        d |= 1u << 12;
    if (capturing)
        d |= 1u << 13;
    return d;
}

SenseHolderOut sense_holder_decide(uint8_t sensor_bit, uint8_t port, const SenseHolderIn *in)
{
    SenseHolderOut out = {SENSE_VERDICT_FREE, 0u};
    int status_ok;
    if (in == NULL) {
        out.verdict = SENSE_VERDICT_FAIL;
        return out;
    }
    if (in->steal_code == SENSE_RES_STEAL_NONE)
        return out;
    if (in->steal_code != 0u) { /* neither found nor "none": the check itself failed */
        out.verdict = SENSE_VERDICT_FAIL;
        out.detail = in->steal_code;
        return out;
    }
    status_ok = !in->presence_only && in->status_made && in->status_code == 0u;
    if (in->system_holder && !in->presence_only) {
        /* a system-holder port: presence proves nothing; busy is held, idle is free. A status that could not be read is
         * not "idle": the conservative answer is held, with bit 12 clear. */
        if (status_ok && !in->status_busy)
            return out;
    }
    out.verdict = SENSE_VERDICT_BUSY;
    out.detail = busy_detail(sensor_bit, port, status_ok, status_ok && in->status_busy);
    return out;
}

SenseHolderOut sense_open_decide(uint8_t sensor_bit, uint32_t open_code)
{
    SenseHolderOut out = {SENSE_VERDICT_FREE, 0u};
    int cls = sense_open_class(open_code);
    if (cls == SENSE_OPEN_OK)
        return out;
    if (cls == SENSE_OPEN_FULL) {
        out.verdict = SENSE_VERDICT_BUSY;
        out.detail = busy_detail(sensor_bit, SENSE_PORT_OPEN, 0, 0);
        return out;
    }
    out.verdict = SENSE_VERDICT_FAIL;
    out.detail = open_code;
    return out;
}

uint32_t sense_canary_detail(uint32_t fs_steal_code, uint32_t fresh_open_code, uint32_t fresh_steal_code)
{
    if (fs_steal_code != 0u)
        return 2u;
    if (fresh_open_code != 0u || fresh_steal_code != 0u)
        return 2u;
    return 0u;
}

/* ---- result lines ---- */
static int word_char(char c)
{
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '-';
}

static int key_char(char c)
{
    return (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_';
}

static int all_chars(const char *s, int is_key, uint32_t max)
{
    uint32_t n = 0;
    if (s == NULL || *s == '\0')
        return 0;
    for (; *s != '\0'; s++, n++)
        if (!(is_key ? key_char(*s) : word_char(*s)) || n >= max)
            return 0;
    return 1;
}

static void put(SenseLine *l, const char *s)
{
    size_t n = strlen(s);
    if (l->bad)
        return;
    if (l->len + n + 1u > l->cap || l->len + n > SENSE_LINE_MAX) {
        l->bad = 1;
        return;
    }
    memcpy(l->buf + l->len, s, n);
    l->len += (uint32_t)n;
    l->buf[l->len] = '\0';
}

static void put_word(SenseLine *l, const char *w, uint32_t max)
{
    if (!all_chars(w, 0, max)) {
        l->bad = 1;
        return;
    }
    put(l, w);
}

void sense_line_begin(SenseLine *l, char *buf, uint32_t cap, const char *row, const char *name, const char *kind)
{
    l->buf = buf;
    l->cap = cap;
    l->len = 0;
    l->bad = (buf == NULL || cap < 2u);
    if (l->bad)
        return;
    buf[0] = '\0';
    put_word(l, row, 11u);
    put(l, " ");
    put_word(l, name, 19u);
    put(l, " ");
    put_word(l, kind, 11u);
}

static void put_key(SenseLine *l, const char *key)
{
    if (!all_chars(key, 1, 23u)) {
        l->bad = 1;
        return;
    }
    put(l, " ");
    put(l, key);
    put(l, "=");
}

static void put_u32_dec(SenseLine *l, uint32_t v)
{
    char t[12];
    int i = 11;
    t[i] = '\0';
    do {
        t[--i] = (char)('0' + (v % 10u));
        v /= 10u;
    } while (v != 0u);
    put(l, &t[i]);
}

void sense_line_dec(SenseLine *l, const char *key, uint32_t v)
{
    put_key(l, key);
    put_u32_dec(l, v);
}

void sense_line_sdec(SenseLine *l, const char *key, int32_t v)
{
    put_key(l, key);
    if (v < 0) {
        put(l, "-");
        put_u32_dec(l, (uint32_t)0 - (uint32_t)v);
    } else {
        put_u32_dec(l, (uint32_t)v);
    }
}

void sense_line_hex(SenseLine *l, const char *key, uint32_t v)
{
    static const char digits[] = "0123456789abcdef";
    char t[11];
    int i;
    put_key(l, key);
    t[0] = '0';
    t[1] = 'x';
    for (i = 0; i < 8; i++)
        t[2 + i] = digits[(v >> (28 - 4 * i)) & 0xFu];
    t[10] = '\0';
    put(l, t);
}

const char *sense_line_end(SenseLine *l)
{
    if (l->bad || l->buf == NULL)
        return NULL;
    return l->buf;
}

static int hexval(char c)
{
    if (c >= '0' && c <= '9')
        return c - '0';
    if (c >= 'a' && c <= 'f')
        return c - 'a' + 10;
    if (c >= 'A' && c <= 'F')
        return c - 'A' + 10;
    return -1;
}

/* A number: [-]digits (at most 10) or 0x and 1 to 8 hex digits. */
static int parse_number(const char *s, size_t n, int64_t *out)
{
    int64_t v = 0;
    size_t i = 0;
    int neg = 0;
    if (n >= 3u && s[0] == '0' && s[1] == 'x') {
        if (n > 10u)
            return -1;
        for (i = 2; i < n; i++) {
            int h = hexval(s[i]);
            if (h < 0)
                return -1;
            v = v * 16 + h;
        }
        *out = v;
        return 0;
    }
    if (n >= 1u && s[0] == '-') {
        neg = 1;
        i = 1;
    }
    if (i >= n || n - i > 10u)
        return -1;
    for (; i < n; i++) {
        if (s[i] < '0' || s[i] > '9')
            return -1;
        v = v * 10 + (s[i] - '0');
    }
    *out = neg ? -v : v;
    return 0;
}

static int copy_word(char *dst, size_t cap, const char *s, size_t n)
{
    size_t i;
    if (n == 0u || n >= cap)
        return -1;
    for (i = 0; i < n; i++)
        if (!word_char(s[i]))
            return -1;
    memcpy(dst, s, n);
    dst[n] = '\0';
    return 0;
}

int sense_line_parse(const char *line, SenseParsed *p)
{
    const char *s = line;
    uint32_t tok = 0;
    if (p == NULL)
        return -1;
    memset(p, 0, sizeof *p);
    if (line == NULL || strlen(line) > 254u)
        return -1;
    while (*s != '\0') {
        const char *e = s;
        size_t n;
        while (*e != '\0' && *e != ' ')
            e++;
        n = (size_t)(e - s);
        if (tok < 3u) {
            char *dst = tok == 0u ? p->row : tok == 1u ? p->name : p->kind;
            size_t cap = tok == 0u ? sizeof p->row : tok == 1u ? sizeof p->name : sizeof p->kind;
            if (copy_word(dst, cap, s, n) != 0)
                goto bad;
        } else {
            const char *eq = s;
            size_t kl, i;
            while (eq < e && *eq != '=')
                eq++;
            if (eq == e || p->n >= SENSE_PARSE_FIELDS)
                goto bad;
            kl = (size_t)(eq - s);
            if (kl == 0u || kl >= sizeof p->key[0])
                goto bad;
            for (i = 0; i < kl; i++)
                if (!key_char(s[i]))
                    goto bad;
            memcpy(p->key[p->n], s, kl);
            p->key[p->n][kl] = '\0';
            for (i = 0; i < p->n; i++)
                if (strcmp(p->key[i], p->key[p->n]) == 0)
                    goto bad;
            if (parse_number(eq + 1, (size_t)(e - eq - 1), &p->val[p->n]) != 0)
                goto bad;
            p->n++;
        }
        tok++;
        s = (*e == ' ') ? e + 1 : e;
        if (*e == ' ' && *s == '\0')
            goto bad; /* a trailing space */
    }
    if (tok < 3u)
        goto bad;
    return 0;
bad:
    memset(p, 0, sizeof *p);
    return -1;
}

int sense_line_get(const SenseParsed *p, const char *key, int64_t *out)
{
    uint32_t i;
    if (p == NULL || key == NULL)
        return -1;
    for (i = 0; i < p->n; i++) {
        if (strcmp(p->key[i], key) == 0) {
            if (out != NULL)
                *out = p->val[i];
            return 0;
        }
    }
    return -1;
}

/* ---- numbers of a picture or a sound ---- */
uint32_t sense_fnv1a(const uint8_t *data, uint32_t len)
{
    uint32_t h = 0x811C9DC5u;
    size_t i;
    if (data == NULL)
        return h;
    for (i = 0; i < len; i++) {
        h ^= data[i];
        h *= 0x01000193u;
    }
    return h;
}

uint32_t sense_mean_green_x100(const uint8_t *rgb565, uint32_t len)
{
    uint64_t sum = 0;
    size_t i, n = len / 2u;
    if (rgb565 == NULL || n == 0u)
        return 0u;
    for (i = 0; i < n; i++) {
        uint32_t px = (uint32_t)rgb565[2u * i] | ((uint32_t)rgb565[2u * i + 1u] << 8);
        sum += (px >> 5) & 0x3Fu;
    }
    return (uint32_t)((sum * 100u) / n);
}

uint32_t sense_settle_frame(const uint32_t *means, uint32_t n)
{
    uint32_t i;
    if (means == NULL)
        return n;
    for (i = 0; i + 1u < n; i++) {
        uint32_t a = means[i], b = means[i + 1u];
        uint32_t diff = a > b ? a - b : b - a;
        uint32_t hi = a > b ? a : b;
        if (diff * 50u <= hi) /* diff <= 2 % of the larger; equal frames (both 0) settle */
            return i;
    }
    return n;
}

uint32_t sense_isqrt64(uint64_t v)
{
    uint64_t lo = 0, hi = 0xFFFFFFFFu;
    while (lo < hi) {
        uint64_t mid = (lo + hi + 1u) / 2u;
        if (mid * mid <= v)
            lo = mid;
        else
            hi = mid - 1u;
    }
    return (uint32_t)lo;
}

void sense_pcm16_stats(const uint8_t *pcm, uint32_t len, uint32_t *rms, uint32_t *peak)
{
    uint64_t sq = 0;
    uint32_t pk = 0;
    size_t i, n = len / 2u;
    if (pcm == NULL || n == 0u) {
        if (rms != NULL)
            *rms = 0;
        if (peak != NULL)
            *peak = 0;
        return;
    }
    for (i = 0; i < n; i++) {
        int32_t s = (int16_t)((uint16_t)pcm[2u * i] | ((uint16_t)pcm[2u * i + 1u] << 8));
        uint32_t a = (uint32_t)(s < 0 ? -s : s);
        sq += (uint64_t)a * a;
        if (a > pk)
            pk = a;
    }
    if (rms != NULL)
        *rms = sense_isqrt64(sq / n);
    if (peak != NULL)
        *peak = pk;
}

uint32_t sense_rate_per_s(uint32_t count, uint32_t ms)
{
    if (ms == 0u)
        return 0u;
    return (uint32_t)(((uint64_t)count * 1000u) / ms);
}

int sense_any_nonzero16(const uint16_t *v, uint32_t n)
{
    uint32_t i;
    if (v == NULL)
        return 0;
    for (i = 0; i < n; i++)
        if (v[i] != 0u)
            return 1;
    return 0;
}

uint32_t sense_cec_box_count(const uint8_t *list, uint32_t len)
{
    uint32_t count = 0, i;
    if (list == NULL)
        return 0u;
    for (i = 0; i < 24u; i++) {
        size_t off = 0xCu + 16u * (size_t)i;
        size_t j;
        int used = 0;
        if (off + 16u > len)
            break;
        for (j = 0; j < 16u; j++)
            if (list[off + j] != 0u)
                used = 1;
        if (used)
            count++;
    }
    return count;
}

/* ---- does a written value stay? ---- */
void sense_held_wrote(SenseHeld *h, uint32_t v)
{
    if (h != NULL)
        h->last = v;
}

int sense_held_look(SenseHeld *h, uint32_t ms, uint32_t v)
{
    static const uint32_t mark_ms[3] = {1000u, 10000u, 60000u};
    uint32_t i;
    int changed;
    if (h == NULL)
        return 0;
    changed = v != h->last;
    if (changed) {
        if (h->changes == 0u) {
            h->first_ms = ms;
            h->first_val = v;
        }
        if (h->changes < UINT32_MAX)
            h->changes++;
        h->last = v;
    }
    for (i = 0; i < 3u; i++)
        if (ms >= mark_ms[i] && (h->at_set & (1u << i)) == 0u) {
            h->at[i] = v;
            h->at_set |= 1u << i;
        }
    return changed;
}

int sense_held_verdict(const SenseHeld *h)
{
    if (h == NULL || h->changes == 0u)
        return SENSE_HELD_STAYS;
    return h->changes == 1u ? SENSE_HELD_CHANGED : SENSE_HELD_REWRITTEN;
}

void sense_held_line(SenseLine *l, char *buf, uint32_t cap, const char *row, const char *name, const SenseHeld *h,
                     uint32_t reg, uint32_t wrote)
{
    static const char *const word[3] = {"stays", "changed", "rewritten"};
    static const char *const at_key[3] = {"v1s", "v10s", "v60s"};
    uint32_t i;
    sense_line_begin(l, buf, cap, row, name, word[sense_held_verdict(h)]);
    if (h == NULL) {
        if (l != NULL)
            l->bad = 1;
        return;
    }
    sense_line_hex(l, "reg", reg);
    sense_line_hex(l, "wrote", wrote);
    sense_line_dec(l, "changes", h->changes);
    if (h->changes != 0u) {
        sense_line_dec(l, "first_ms", h->first_ms);
        sense_line_hex(l, "first", h->first_val);
    }
    for (i = 0; i < 3u; i++)
        if ((h->at_set & (1u << i)) != 0u)
            sense_line_hex(l, at_key[i], h->at[i]);
}

/* ---- one hold probe ---- */
#ifdef MCP_PROBE_SETSENSE
static void hold_emit(void *ctx, SenseLine *l)
{
    const char *s = sense_line_end(l);
    if (s != NULL)
        sense_io_line(ctx, s);
}

int sense_hold_orig(void *ctx, const SenseHoldPlan *p, uint32_t orig[SENSE_HOLD_REGS])
{
    char buf[SENSE_LINE_MAX + 24u];
    SenseLine l;
    uint32_t r;
    int bad = 0;
    for (r = 0; r < p->regs && r < SENSE_HOLD_REGS; r++) {
        orig[r] = 0;
        if (sense_io_read(ctx, r, &orig[r]) != 0) {
            bad = -1;
            continue;
        }
        sense_line_begin(&l, buf, sizeof buf, p->row, p->name, "orig");
        sense_line_hex(&l, "reg", p->reg_id[r]);
        sense_line_hex(&l, "value", orig[r]);
        hold_emit(ctx, &l);
    }
    return bad;
}

typedef struct {
    uint32_t stopped, write_failed, rewrites;
} HoldEnd;

/* One look at every register. The slider's one rewrite is made here, at the first change. */
static void hold_look(void *ctx, const SenseHoldPlan *p, const SenseHoldPhase *ph, SenseHeld *held,
                      uint32_t ms, HoldEnd *end)
{
    uint32_t r, v;
    for (r = 0; r < p->regs && r < SENSE_HOLD_REGS; r++) {
        if (sense_io_read(ctx, r, &v) != 0)
            continue;
        if (sense_held_look(&held[r], ms, v) == 0 || p->rewrite_once == 0 || end->rewrites != 0u)
            continue;
        end->rewrites = 1u;
        if (sense_io_write(ctx, r, ph->val[r]) == 0)
            sense_held_wrote(&held[r], ph->val[r]);
        else
            end->write_failed = 1u;
    }
}

static void hold_phase(void *ctx, const SenseHoldPlan *p, uint32_t k, HoldEnd *end)
{
    const SenseHoldPhase *ph = &p->phase[k];
    SenseHeld held[SENSE_HOLD_REGS];
    char buf[SENSE_LINE_MAX + 24u];
    SenseLine l;
    uint32_t r, i, t0, ms;
    if (sense_io_stop(ctx) != 0) {
        end->stopped = 1u;
        return;
    }
    memset(held, 0, sizeof held);
    for (r = 0; r < p->regs && r < SENSE_HOLD_REGS; r++) {
        if (sense_io_write(ctx, r, ph->val[r]) != 0) {
            end->write_failed = 1u;
            return;
        }
        sense_held_wrote(&held[r], ph->val[r]);
    }
    t0 = sense_io_ms(ctx);
    for (i = 0; i < ph->look_ms; i++) { /* a bound: every wait takes more than a millisecond */
        if (sense_io_stop(ctx) != 0) {
            end->stopped = 1u;
            break;
        }
        sense_io_wait(ctx);
        ms = sense_io_ms(ctx) - t0;
        hold_look(ctx, p, ph, held, ms, end);
        if (ms >= ph->look_ms)
            break;
    }
    if (end->stopped != 0u)
        return; /* told to end: the restore comes before any more lines are written */
    for (r = 0; r < p->regs && r < SENSE_HOLD_REGS; r++) {
        sense_held_line(&l, buf, sizeof buf, p->row, p->name, &held[r], p->reg_id[r], ph->val[r]);
        sense_line_dec(&l, "phase", k);
        hold_emit(ctx, &l);
    }
}

uint32_t sense_hold_run(void *ctx, const SenseHoldPlan *p, const uint32_t orig[SENSE_HOLD_REGS])
{
    HoldEnd end = {0u, 0u, 0u};
    char buf[SENSE_LINE_MAX + 24u];
    SenseLine l;
    uint32_t k, r, now, ok, bad = 0;
    for (k = 0; k < p->phases && k < SENSE_HOLD_PHASES && end.stopped == 0u && end.write_failed == 0u; k++)
        hold_phase(ctx, p, k, &end);
    /* the restore: on every way out, every register, also after a failed write */
    for (r = 0; r < p->regs && r < SENSE_HOLD_REGS; r++)
        if (sense_io_write(ctx, r, orig[r]) != 0)
            end.write_failed = 1u;
    for (r = 0; r < p->regs && r < SENSE_HOLD_REGS; r++) {
        now = 0;
        ok = sense_io_read(ctx, r, &now) == 0 && now == orig[r];
        bad += ok ? 0u : 1u;
        sense_line_begin(&l, buf, sizeof buf, p->row, p->name, "restored");
        sense_line_hex(&l, "reg", p->reg_id[r]);
        sense_line_hex(&l, "orig", orig[r]);
        sense_line_hex(&l, "now", now);
        sense_line_dec(&l, "ok", ok);
        hold_emit(ctx, &l);
    }
    sense_line_begin(&l, buf, sizeof buf, p->row, p->name, "end");
    sense_line_dec(&l, "stopped", end.stopped);
    sense_line_dec(&l, "write_failed", end.write_failed);
    sense_line_dec(&l, "rewrites", end.rewrites);
    hold_emit(ctx, &l);
    return bad;
}
#endif /* MCP_PROBE_SETSENSE */

void sense_loud_values(uint32_t percent, uint32_t mux116, uint32_t mux49, uint32_t out[SENSE_HOLD_REGS])
{
    uint32_t pc = percent > 100u ? 100u : percent;
    int32_t raw = (int32_t)(127u - (71u * pc + 50u) / 100u);
    int32_t vol = raw <= 90 ? 36 - raw : raw <= 126 ? 126 - 2 * raw : -128;
    out[0] = out[1] = out[2] = (uint32_t)vol & 0xFFu;
    out[3] = mux116 & 0x7Fu;
    out[4] = (mux49 | 0x20u) & 0xFFu;
}

void sense_loud_fixed(uint32_t mux116, uint32_t mux49, uint32_t out[SENSE_HOLD_REGS])
{
    out[0] = out[1] = 0xFDu; /* -3: -1.5 dB */
    out[2] = 0xECu;          /* -20: -10 dB */
    out[3] = (mux116 | 0x80u) & 0xFFu;
    out[4] = mux49 & 0xDFu;
}
