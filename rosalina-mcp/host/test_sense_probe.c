/* SPDX-License-Identifier: GPL-3.0-or-later
 * SN-1: the sensor probe's pure parts. Made data only: no real picture, sound or motion sample is used anywhere.
 * The writer and the parser agree; the parser refuses a line that holds anything but numbers; the holder-check
 * decision for every case of SENSORS.md 25.6 (a holder on each port, a system-holder port idle and busy, the open that
 * found a full port); the canary; the numbers of a made gradient, a made tone and a made box list.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/sense_probe.h"

static int g_failed;
static int g_checks;

static void check(const char *what, int cond)
{
    g_checks++;
    if (!cond) {
        printf("FAIL %s\n", what);
        g_failed++;
    } else {
        printf("ok   %s\n", what);
    }
}

static void expect_u32(const char *what, uint32_t got, uint32_t want)
{
    g_checks++;
    if (got != want) {
        printf("FAIL %s: got 0x%08lx want 0x%08lx\n", what, (unsigned long)got, (unsigned long)want);
        g_failed++;
    } else {
        printf("ok   %s\n", what);
    }
}

static void lines(void)
{
    char buf[SENSE_LINE_MAX + 20];
    SenseLine l;
    SenseParsed p;
    int64_t v = 0;
    const char *s;
    int i;

    sense_line_begin(&l, buf, sizeof buf, "H1b-15", "sense-hold", "port");
    sense_line_dec(&l, "port", 3u);
    sense_line_hex(&l, "steal", 0x09401BFEu);
    sense_line_sdec(&l, "delta", -17);
    sense_line_sdec(&l, "big", -2147483647 - 1);
    s = sense_line_end(&l);
    check("writer: a line", s != NULL);
    check("writer: exact text", s != NULL && strcmp(s, "H1b-15 sense-hold port port=3 steal=0x09401bfe delta=-17 big=-2147483648") == 0);
    check("parser: reads it back", s != NULL && sense_line_parse(s, &p) == 0);
    check("parser: row, name, kind", strcmp(p.row, "H1b-15") == 0 && strcmp(p.name, "sense-hold") == 0 && strcmp(p.kind, "port") == 0);
    check("parser: four fields", p.n == 4u);
    check("get: dec", sense_line_get(&p, "port", &v) == 0 && v == 3);
    check("get: hex", sense_line_get(&p, "steal", &v) == 0 && v == 0x09401BFE);
    check("get: negative", sense_line_get(&p, "delta", &v) == 0 && v == -17);
    check("get: min int", sense_line_get(&p, "big", &v) == 0 && v == -2147483648LL);
    check("get: missing key", sense_line_get(&p, "nope", &v) == -1);

    /* numbers only: each of these must be refused */
    check("parser refuses a word value", sense_line_parse("H1b-19 sense-nfc result tag=yes", &p) == -1);
    check("parser refuses a hex-looking name", sense_line_parse("H1b-19 sense-nfc result id=04AABBCCDD", &p) == -1);
    check("parser refuses a dotted address", sense_line_parse("H1b-20 sense-scan result ip=1.2.3", &p) == -1);
    check("parser refuses a colon", sense_line_parse("H1b-20 sense-scan result mac=aa:bb", &p) == -1);
    check("parser refuses an empty value", sense_line_parse("H1b-20 sense-scan result n=", &p) == -1);
    check("parser refuses a repeated key", sense_line_parse("H1b-20 sense-scan result n=1 n=2", &p) == -1);
    check("parser refuses a field with no equals", sense_line_parse("H1b-20 sense-scan result n", &p) == -1);
    check("parser refuses a bad hex digit", sense_line_parse("H1b-20 sense-scan result n=0xZZ", &p) == -1);
    check("parser refuses 9 hex digits", sense_line_parse("H1b-20 sense-scan result n=0x123456789", &p) == -1);
    check("parser refuses 11 decimal digits", sense_line_parse("H1b-20 sense-scan result n=12345678901", &p) == -1);
    check("parser refuses a trailing space", sense_line_parse("H1b-20 sense-scan result n=1 ", &p) == -1);
    check("parser refuses two words only", sense_line_parse("H1b-20 sense-scan", &p) == -1);
    check("parser refuses an upper-case key", sense_line_parse("H1b-20 sense-scan result N=1", &p) == -1);
    check("parser leaves a cleared struct", p.n == 0u && p.row[0] == '\0');
    check("parser accepts a line with no field", sense_line_parse("H1b-20 sense-scan done", &p) == 0 && p.n == 0u);

    /* the writer refuses a key or word outside the set, and a line that does not fit */
    sense_line_begin(&l, buf, sizeof buf, "H1b-19", "sense-nfc", "result");
    sense_line_dec(&l, "bad key", 1u);
    check("writer refuses a space in a key", sense_line_end(&l) == NULL);
    sense_line_begin(&l, buf, sizeof buf, "H1b-19", "sense nfc", "result");
    check("writer refuses a space in the name", sense_line_end(&l) == NULL);
    sense_line_begin(&l, buf, sizeof buf, "H1b-19", "sense-nfc", "result");
    sense_line_dec(&l, "Key", 1u);
    check("writer refuses an upper-case key", sense_line_end(&l) == NULL);
    sense_line_begin(&l, buf, sizeof buf, "H1b-19", "sense-nfc", "result");
    for (i = 0; i < 80; i++)
        sense_line_dec(&l, "k", 1u);
    check("writer refuses a line over its limit", sense_line_end(&l) == NULL);
    sense_line_begin(&l, buf, 8u, "H1b-19", "sense-nfc", "result");
    check("writer refuses a buffer too small", sense_line_end(&l) == NULL);
    sense_line_begin(&l, NULL, 100u, "H1b-19", "sense-nfc", "result");
    check("writer refuses a NULL buffer", sense_line_end(&l) == NULL);

    /* a line at the limit still parses */
    sense_line_begin(&l, buf, sizeof buf, "H1b-15", "sense-hold", "result");
    for (i = 0; i < 12; i++) {
        char key[8];
        key[0] = 'k';
        key[1] = (char)('a' + i);
        key[2] = '\0';
        sense_line_hex(&l, key, 0xFFFFFFFFu);
    }
    s = sense_line_end(&l);
    check("writer: twelve hex fields fit", s != NULL && strlen(s) <= 254u);
    check("parser: twelve hex fields", s != NULL && sense_line_parse(s, &p) == 0 && p.n == 12u && p.val[11] == 0xFFFFFFFFLL);
    check("parser refuses a line over 254", sense_line_parse("H1b-15 sense-hold result n=1 aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa=1", &p) == -1);
}

static SenseHolderIn hin(uint32_t steal, int made, uint32_t scode, int busy, int sys, int presence)
{
    SenseHolderIn h;
    h.steal_code = steal;
    h.status_made = made;
    h.status_code = scode;
    h.status_busy = busy;
    h.system_holder = sys;
    h.presence_only = presence;
    return h;
}

static void holder(void)
{
    SenseHolderIn h;
    SenseHolderOut o;
    uint8_t port;

    h = hin(SENSE_RES_STEAL_NONE, 0, 0, 0, 0, 0);
    o = sense_holder_decide(0u, SENSE_PORT_CAM_U, &h);
    check("none found: free", o.verdict == SENSE_VERDICT_FREE && o.detail == 0u);

    for (port = 0; port <= SENSE_PORT_MIC_U; port++) {
        h = hin(0u, 1, 0u, 1, 0, 0);
        o = sense_holder_decide(2u, port, &h);
        check("holder, busy status: BUSY", o.verdict == SENSE_VERDICT_BUSY);
        expect_u32("holder, busy status: detail", o.detail, 2u | ((uint32_t)port << 8) | (1u << 12) | (1u << 13));
        h = hin(0u, 1, 0u, 0, 0, 0);
        o = sense_holder_decide(2u, port, &h);
        expect_u32("holder, idle status: detail", o.detail, 2u | ((uint32_t)port << 8) | (1u << 12));
        h = hin(0u, 1, 0xC8A18008u, 1, 0, 0);
        o = sense_holder_decide(2u, port, &h);
        expect_u32("holder, status failed: bit 12 and 13 clear", o.detail, 2u | ((uint32_t)port << 8));
        h = hin(0u, 0, 0u, 0, 0, 0);
        o = sense_holder_decide(2u, port, &h);
        expect_u32("holder, no status made: bit 12 clear", o.detail, 2u | ((uint32_t)port << 8));
    }

    h = hin(0u, 1, 0u, 0, 1, 0);
    o = sense_holder_decide(0u, SENSE_PORT_CAM_Q, &h);
    check("system-holder port, idle: free", o.verdict == SENSE_VERDICT_FREE && o.detail == 0u);
    o = sense_holder_decide(0u, SENSE_PORT_CAM_C, &h);
    check("port number does not change a system-holder verdict (review S3)", o.verdict == SENSE_VERDICT_FREE && o.detail == 0u);
    h = hin(0u, 1, 0u, 1, 1, 0);
    o = sense_holder_decide(0u, SENSE_PORT_CAM_Q, &h);
    expect_u32("system-holder port, busy: BUSY", o.detail, 0u | (3u << 8) | (1u << 12) | (1u << 13));
    h = hin(0u, 1, 0x1234u, 0, 1, 0);
    o = sense_holder_decide(0u, SENSE_PORT_CAM_Q, &h);
    check("system-holder port, status unreadable: held (conservative)", o.verdict == SENSE_VERDICT_BUSY && (o.detail & (1u << 12)) == 0u);
    h = hin(0u, 0, 0u, 0, 1, 0);
    o = sense_holder_decide(0u, SENSE_PORT_CAM_Q, &h);
    check("system-holder port, no status: held", o.verdict == SENSE_VERDICT_BUSY);

    h = hin(0u, 1, 0u, 1, 0, 1); /* nfc: presence only, even when a status were given */
    o = sense_holder_decide(5u, SENSE_PORT_NFC, &h);
    expect_u32("nfc presence only: bit 12 clear", o.detail, 5u | (5u << 8));
    h = hin(0u, 1, 0u, 0, 1, 1);
    o = sense_holder_decide(5u, SENSE_PORT_NFC, &h);
    check("presence only wins over system-holder", o.verdict == SENSE_VERDICT_BUSY);

    h = hin(0xD8E06406u, 0, 0, 0, 0, 0);
    o = sense_holder_decide(1u, SENSE_PORT_CAM_C, &h);
    check("steal failed some other way: FAIL with the code", o.verdict == SENSE_VERDICT_FAIL && o.detail == 0xD8E06406u);
    o = sense_holder_decide(1u, SENSE_PORT_CAM_C, NULL);
    check("NULL input: FAIL", o.verdict == SENSE_VERDICT_FAIL);

    o = sense_open_decide(3u, 0u);
    check("open ok: free", o.verdict == SENSE_VERDICT_FREE);
    o = sense_open_decide(3u, SENSE_RES_PORT_FULL);
    expect_u32("open found the port full: port 0xF", o.detail, 3u | (0xFu << 8));
    check("open found the port full: BUSY", o.verdict == SENSE_VERDICT_BUSY);
    o = sense_open_decide(3u, SENSE_RES_NOT_REGISTERED);
    check("open not registered: FAIL with the code", o.verdict == SENSE_VERDICT_FAIL && o.detail == SENSE_RES_NOT_REGISTERED);

    check("open class: ok", sense_open_class(0u) == SENSE_OPEN_OK);
    check("open class: full", sense_open_class(SENSE_RES_PORT_FULL) == SENSE_OPEN_FULL);
    check("open class: not registered", sense_open_class(SENSE_RES_NOT_REGISTERED) == SENSE_OPEN_NOT_REGISTERED);
    check("open class: refused", sense_open_class(SENSE_RES_REFUSED) == SENSE_OPEN_REFUSED);
    check("open class: other", sense_open_class(0x1u) == SENSE_OPEN_OTHER);

    expect_u32("canary: all found", sense_canary_detail(0u, 0u, 0u), 0u);
    expect_u32("canary: fs:USER not found", sense_canary_detail(SENSE_RES_STEAL_NONE, 0u, 0u), 2u);
    expect_u32("canary: the fresh session not found", sense_canary_detail(0u, 0u, SENSE_RES_STEAL_NONE), 2u);
    expect_u32("canary: the fresh open failed", sense_canary_detail(0u, SENSE_RES_PORT_FULL, 0u), 2u);
}

static void numbers(void)
{
    uint8_t px[8 * 2];
    uint8_t pcm[16 * 2];
    uint32_t means[6];
    uint32_t rms = 99, peak = 99;
    uint16_t steps[4] = {0, 0, 0, 0};
    uint8_t box[0xC + 16 * 24];
    unsigned i;

    expect_u32("fnv1a of nothing", sense_fnv1a((const uint8_t *)"", 0), 0x811C9DC5u);
    expect_u32("fnv1a of a", sense_fnv1a((const uint8_t *)"a", 1), 0xE40C292Cu);
    expect_u32("fnv1a of foobar", sense_fnv1a((const uint8_t *)"foobar", 6), 0xBF9CF968u);

    for (i = 0; i < 8u; i++) { /* made gradient: green = i * 8 (6 bits), little-endian */
        uint16_t v = (uint16_t)((i * 8u) << 5);
        px[2 * i] = (uint8_t)(v & 0xFFu);
        px[2 * i + 1] = (uint8_t)(v >> 8);
    }
    expect_u32("mean green of a gradient", sense_mean_green_x100(px, sizeof px), (uint32_t)((0 + 8 + 16 + 24 + 32 + 40 + 48 + 56) * 100 / 8));
    expect_u32("mean green of nothing", sense_mean_green_x100(px, 0), 0u);
    expect_u32("mean green ignores an odd byte", sense_mean_green_x100(px, 3), 0u);

    means[0] = 1000; means[1] = 1500; means[2] = 1900; means[3] = 2000; means[4] = 2010; means[5] = 2010;
    expect_u32("settle frame: within 2 % of the next", sense_settle_frame(means, 6u), 3u);
    means[3] = 2100;
    expect_u32("settle frame: later when the step is larger", sense_settle_frame(means, 6u), 4u);
    means[0] = 100; means[1] = 200; means[2] = 400; means[3] = 800; means[4] = 1600; means[5] = 3200;
    expect_u32("settle frame: never", sense_settle_frame(means, 6u), 6u);
    expect_u32("settle frame: one frame", sense_settle_frame(means, 1u), 1u);
    means[0] = 0; means[1] = 0;
    expect_u32("settle frame: both zero settle", sense_settle_frame(means, 2u), 0u);

    for (i = 0; i < 16u; i++) { /* made square tone +-1000 */
        int16_t s = (i & 1u) ? (int16_t)-1000 : (int16_t)1000;
        pcm[2 * i] = (uint8_t)((uint16_t)s & 0xFFu);
        pcm[2 * i + 1] = (uint8_t)((uint16_t)s >> 8);
    }
    sense_pcm16_stats(pcm, sizeof pcm, &rms, &peak);
    check("square tone: rms 1000, peak 1000", rms == 1000u && peak == 1000u);
    pcm[0] = 0x00; pcm[1] = 0x80; /* -32768 */
    sense_pcm16_stats(pcm, 2u, &rms, &peak);
    check("min sample: peak 32768", peak == 32768u && rms == 32768u);
    sense_pcm16_stats(pcm, 0u, &rms, &peak);
    check("no samples: zeros", rms == 0u && peak == 0u);
    expect_u32("isqrt 0", sense_isqrt64(0), 0u);
    expect_u32("isqrt 99", sense_isqrt64(99), 9u);
    expect_u32("isqrt 100", sense_isqrt64(100), 10u);
    expect_u32("isqrt max", sense_isqrt64(0xFFFFFFFFFFFFFFFFull), 0xFFFFFFFFu);

    expect_u32("rate 3270 in 1000 ms", sense_rate_per_s(3270u, 1000u), 3270u);
    expect_u32("rate 100 in 2000 ms", sense_rate_per_s(100u, 2000u), 50u);
    expect_u32("rate with no time", sense_rate_per_s(5u, 0u), 0u);

    check("steps: all zero", sense_any_nonzero16(steps, 4u) == 0);
    steps[3] = 1u;
    check("steps: one non-zero", sense_any_nonzero16(steps, 4u) == 1);
    check("steps: NULL", sense_any_nonzero16(NULL, 4u) == 0);

    memset(box, 0, sizeof box);
    expect_u32("box list: empty", sense_cec_box_count(box, sizeof box), 0u);
    memset(box + 0xC, 0x31, 8u);
    memset(box + 0xC + 32, 0x32, 8u);
    expect_u32("box list: two names", sense_cec_box_count(box, sizeof box), 2u);
    expect_u32("box list: cut short", sense_cec_box_count(box, 0xC + 20u), 1u);
    expect_u32("box list: NULL", sense_cec_box_count(NULL, 100u), 0u);
}

/* One made series: the probe writes `wrote`, then looks at back(ms) every 16 ms for 60 s. */
static uint32_t series_stays(uint32_t ms) { (void)ms; return 7u; }
static uint32_t series_back(uint32_t ms) { (void)ms; return 3u; } /* back at every look, after each rewrite */
static uint32_t series_once(uint32_t ms) { return ms >= 12000u ? 3u : 7u; }

static void held_one(const char *what, uint32_t (*series)(uint32_t), uint32_t rewrites, const char *kind,
                     uint32_t changes, uint32_t first_ms)
{
    char buf[SENSE_LINE_MAX + 24u];
    SenseHeld h;
    SenseLine l;
    SenseParsed p;
    int64_t v = -1;
    uint32_t ms;
    const char *s;
    memset(&h, 0, sizeof h);
    sense_held_wrote(&h, 7u);
    for (ms = 16u; ms <= 60016u; ms += 16u) { /* 12,000 is a multiple of 16: one look lands on it */
        if (sense_held_look(&h, ms, series(ms)) && rewrites > 0u) {
            sense_held_wrote(&h, 7u);
            rewrites--;
        }
    }
    sense_held_line(&l, buf, sizeof buf, "N5", "slider", &h, 0x1FF81080u, 7u);
    s = sense_line_end(&l);
    check(what, s != NULL && sense_line_parse(s, &p) == 0 && strcmp(p.kind, kind) == 0 && strcmp(p.row, "N5") == 0 &&
                    strcmp(p.name, "slider") == 0);
    if (s == NULL || sense_line_parse(s, &p) != 0)
        return;
    check("  reg and wrote", sense_line_get(&p, "reg", &v) == 0 && v == 0x1FF81080 && sense_line_get(&p, "wrote", &v) == 0 && v == 7);
    expect_u32("  changes", sense_line_get(&p, "changes", &v) == 0 ? (uint32_t)v : 999u, changes);
    if (changes != 0u)
        expect_u32("  first_ms", sense_line_get(&p, "first_ms", &v) == 0 ? (uint32_t)v : 999u, first_ms);
    else
        check("  no first_ms when nothing changed", sense_line_get(&p, "first_ms", &v) != 0);
    check("  the values at 1, 10 and 60 s", sense_line_get(&p, "v1s", &v) == 0 && sense_line_get(&p, "v10s", &v) == 0 &&
                                              sense_line_get(&p, "v60s", &v) == 0);
}

static void held(void)
{
    held_one("a written value that stays", series_stays, 0u, "stays", 0u, 0u);
    held_one("back after 16 ms and again after the rewrite", series_back, 1u, "rewritten", 2u, 16u);
    held_one("changes once at 12 s", series_once, 0u, "changed", 1u, 12000u);
}

/* A made console: five registers, a clock the wait moves on, a stop time, a system that puts register 0 back at every
 * look, a write that fails once. */
typedef struct {
    uint32_t reg[SENSE_HOLD_REGS], ms, stop_at, writes0, fail_write, ok_lines, lines, rewritten_2;
    int reverts;
} Fake;

static int f_read(void *c, uint32_t i, uint32_t *v) { *v = ((Fake *)c)->reg[i]; return 0; }
static int f_write(void *c, uint32_t i, uint32_t v)
{
    Fake *f = c;
    if (f->fail_write != 0u && --f->fail_write == 0u)
        return -1;
    f->writes0 += i == 0u ? 1u : 0u;
    f->reg[i] = v;
    return 0;
}
static uint32_t f_ms(void *c) { return ((Fake *)c)->ms; }
static void f_wait(void *c)
{
    Fake *f = c;
    f->ms += 20u;
    if (f->reverts)
        f->reg[0] = 11u;
}
static int f_stop(void *c) { return ((Fake *)c)->ms >= ((Fake *)c)->stop_at; }
static void f_line(void *c, const char *s)
{
    Fake *f = c;
    SenseParsed p;
    int64_t v = 0;
    if (sense_line_parse(s, &p) != 0)
        return;
    f->lines++;
    if (strcmp(p.kind, "restored") == 0 && sense_line_get(&p, "ok", &v) == 0 && v == 1)
        f->ok_lines++;
    if (strcmp(p.kind, "rewritten") == 0 && sense_line_get(&p, "changes", &v) == 0 && v == 2)
        f->rewritten_2++;
}

static uint32_t fake_run(Fake *f, uint32_t regs, int rewrite_once)
{
    SenseHoldIo io = {f, f_read, f_write, f_ms, f_wait, f_stop, f_line};
    SenseHoldPlan p;
    uint32_t orig[SENSE_HOLD_REGS], r, k;
    memset(&p, 0, sizeof p);
    p.row = "N6";
    p.name = "loudness";
    p.regs = regs;
    p.phases = 2u;
    p.rewrite_once = rewrite_once;
    for (r = 0; r < regs; r++) {
        f->reg[r] = 11u + r;
        p.reg_id[r] = r;
        for (k = 0; k < p.phases; k++)
            p.phase[k].val[r] = 100u + r;
    }
    p.phase[0].look_ms = 200u;
    p.phase[1].look_ms = 200u;
    if (sense_hold_orig(&io, &p, orig) != 0)
        return 99u;
    return sense_hold_run(&io, &p, orig);
}

static void hold_runs(void)
{
    Fake f;
    uint32_t r, back;
    memset(&f, 0, sizeof f);
    f.stop_at = 60u; /* stopped in the first phase */
    check("an early stop still restores", fake_run(&f, 5u, 0) == 0u && f.ok_lines == 5u);
    for (r = 0, back = 0; r < 5u; r++)
        back += f.reg[r] == 11u + r ? 1u : 0u;
    expect_u32("  every register reads as before", back, 5u);
    expect_u32("  no second phase was written", f.writes0, 2u);

    memset(&f, 0, sizeof f);
    f.stop_at = 100000u;
    f.fail_write = 3u;
    check("a failed write still restores", fake_run(&f, 5u, 0) == 0u && f.ok_lines == 5u);

    memset(&f, 0, sizeof f);
    f.stop_at = 100000u;
    f.reverts = 1;
    check("put back at every look: one rewrite only", fake_run(&f, 1u, 1) == 0u && f.rewritten_2 == 1u);
    expect_u32("  writes: two phases, one rewrite, one restore", f.writes0, 4u);
}

static void loud(void)
{
    static const uint32_t pct[3] = {10u, 50u, 100u}, vol[3] = {0x8Eu, 0xC8u, 0xECu};
    uint32_t out[SENSE_HOLD_REGS], i;
    for (i = 0; i < 3u; i++) {
        sense_loud_values(pct[i], 0x83u, 0x01u, out);
        check("loudness values as Luma computes them",
              out[0] == vol[i] && out[1] == vol[i] && out[2] == vol[i] && out[3] == 0x03u && out[4] == 0x21u);
    }
    sense_loud_fixed(0x03u, 0x21u, out);
    check("the fixed values with no menu override",
          out[0] == 0xFDu && out[1] == 0xFDu && out[2] == 0xECu && out[3] == 0x83u && out[4] == 0x01u);
}

int main(void)
{
    lines();
    holder();
    numbers();
    held();
    hold_runs();
    loud();
    printf("%d checks, %d failed\n", g_checks, g_failed);
    return g_failed ? 1 : 0;
}
