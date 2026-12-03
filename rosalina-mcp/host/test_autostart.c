/* SPDX-License-Identifier: GPL-3.0-or-later
 * M2-1: the start-up decisions (autostart.c) and the random fallback's mixing (rngfb.c). L+Y read over the whole 5 s delay, the
 * escape order of PLAN 3.3, the self-check of 3.4, the marker's 10 s rule (with a slow create and a clock wrap), the ini's
 * values for the link, the boot.log line, and the fallback: distinct inputs and boots give distinct bytes.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/autostart.h"
#include "../src/core/rngfb.h"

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

static void delay_reads_the_whole_time(void)
{
    AutoDelay d;
    uint32_t t;
    int done = 0;
    /* L+Y pressed once at each moment of the delay is seen; the pad is polled every 50 ms */
    for (uint32_t press = 0; press <= 5000u; press += 50u) {
        autodelay_init(&d, 1000u);
        done = 0;
        for (t = 0; t <= 5000u && !done; t += 50u) {
            uint32_t keys = (t == press) ? (AUTO_KEY_L | AUTO_KEY_Y) : 0u;
            done = autodelay_step(&d, 1000u + t, keys);
        }
        expect(d.ly_seen == 1 && done == 1, "L+Y at any poll of the 5 s is seen");
    }
    autodelay_init(&d, 7u);
    expect(autodelay_step(&d, 7u + 4999u, 0u) == 0, "4999 ms is not the end");
    expect(autodelay_step(&d, 7u + 5000u, 0u) == 1, "5000 ms is the end");
    expect(d.ly_seen == 0, "no press, not seen");
    autodelay_init(&d, 0xFFFFFF00u); /* the clock wraps inside the delay */
    expect(autodelay_step(&d, 0xFFFFFF00u + 4000u, 0u) == 0 && autodelay_step(&d, 0xFFFFFF00u + 5000u, 0u) == 1,
           "the delay is wrap-safe");
    autodelay_init(&d, 0);
    (void)autodelay_step(&d, 10, AUTO_KEY_L);
    (void)autodelay_step(&d, 20, AUTO_KEY_Y);
    expect(d.ly_seen == 0, "L then Y in two samples is not L+Y");
    (void)autodelay_step(&d, 30, AUTO_KEY_L | AUTO_KEY_Y | 0x1u);
    expect(d.ly_seen == 1, "L+Y with another key down still counts");
    (void)autodelay_step(&d, 40, 0u);
    expect(d.ly_seen == 1, "the sighting is sticky");
    expect(autodelay_step(NULL, 0, 0) == 1, "NULL delay ends");
    autodelay_init(NULL, 0);
}

static void selfcheck(void)
{
    uint32_t bv = (13u << 24) | (4u << 16);
    expect(auto_selfcheck(bv, 0xB3282131u, 1, bv, 0xB3282131u) == AUTO_SELF_OK, "same version and commit: ok");
    expect(auto_selfcheck(bv + (1u << 16), 0xB3282131u, 1, bv, 0xB3282131u) == AUTO_SELF_VERSION, "another version: inert");
    expect(auto_selfcheck(bv, 0xB3282132u, 1, bv, 0xB3282131u) == AUTO_SELF_VERSION, "another commit: inert");
#ifndef MCP_OLD3DS_OK
    expect(auto_selfcheck(bv, 0xB3282131u, 0, bv, 0xB3282131u) == AUTO_SELF_OLD3DS, "Old 3DS: inert");
    expect(auto_selfcheck(bv + 1u, 1u, 0, bv, 0xB3282131u) == AUTO_SELF_OLD3DS, "Old 3DS wins over a version mismatch");
#else
    expect(auto_selfcheck(bv, 0xB3282131u, 0, bv, 0xB3282131u) == AUTO_SELF_OK, "old set, Old 3DS, same version: ok");
    expect(auto_selfcheck(bv + 1u, 1u, 0, bv, 0xB3282131u) == AUTO_SELF_VERSION, "old set, Old 3DS, another version: inert");
#endif
}

static void decide(void)
{
    AutoIn in;
    memset(&in, 0, sizeof in);
    in.ini = INI_WHOLE;
    in.enabled = 1;
    expect(auto_decide(&in) == AUTO_WHY_RUN, "enabled, nothing else: run");
    in.ini = INI_MISSING;
    in.enabled = 0;
    expect(auto_decide(&in) == AUTO_WHY_OFF, "no ini: the defaults are off");
    in.ini = INI_WHOLE;
    expect(auto_decide(&in) == AUTO_WHY_OFF, "enabled = 0: off");
    in.enabled = 1;
    in.marker_present = 1;
    expect(auto_decide(&in) == AUTO_WHY_MARKER, "marker there: paused (E2)");
    in.ly_seen = 1;
    expect(auto_decide(&in) == AUTO_WHY_LY, "L+Y beats the marker (E3)");
    in.marker_present = 0;
    expect(auto_decide(&in) == AUTO_WHY_LY, "L+Y alone: skipped");
    in.enabled = 0;
    expect(auto_decide(&in) == AUTO_WHY_OFF, "disabled: off, whatever the pad says");
    in.enabled = 1;
    in.ini = INI_DAMAGED;
    expect(auto_decide(&in) == AUTO_WHY_INI_DAMAGED, "damaged ini: off with the word");
    in.inert = 1;
    expect(auto_decide(&in) == AUTO_WHY_INERT, "inert beats everything");
    in.ini = INI_WHOLE;
    in.ly_seen = 0;
    expect(auto_decide(&in) == AUTO_WHY_INERT, "inert, enabled: still inert");
    expect(auto_decide(NULL) == AUTO_WHY_INERT, "NULL: do nothing");
}

static void marker(void)
{
    expect(auto_marker_due(1000, 0, 999999) == 0, "link not up: never due");
    expect(auto_marker_due(1000, 1500, 1500 + 9999) == 0, "9999 ms after the link is up: not yet");
    expect(auto_marker_due(1000, 1500, 1500 + 10000) == 1, "10 s after the link is up");
    /* a slow create call (SD stall): the 10 s run from the create's return, not from before it */
    expect(auto_marker_due(20000, 20500, 20500 + 9000) == 0, "slow create: counted from the later time");
    expect(auto_marker_due(20000, 15000, 29999) == 0 && auto_marker_due(20000, 15000, 30000) == 1,
           "link up before the create returned: counted from the create");
    expect(auto_marker_due(0xFFFFFF00u, 0xFFFFFF80u, 0xFFFFFF80u + 10000u) == 1, "wrap-safe, due");
    expect(auto_marker_due(0xFFFFFF00u, 0xFFFFFF80u, 0xFFFFFF80u + 9999u) == 0, "wrap-safe, not yet");
}

/* auto_marker_act: the 10 s count from READY, and the 120 s cap when READY never comes */
static void marker_act_at(uint32_t c, const char *tag)
{
    char m[80];
    (void)snprintf(m, sizeof m, "%s: READY never seen, KEEP at 10 s", tag);
    expect(auto_marker_act(c, 0, c + 10000u) == AUTO_MARK_KEEP, m);
    (void)snprintf(m, sizeof m, "%s: KEEP at 60 s", tag);
    expect(auto_marker_act(c, 0, c + 60000u) == AUTO_MARK_KEEP, m);
    (void)snprintf(m, sizeof m, "%s: KEEP at 119.999 s", tag);
    expect(auto_marker_act(c, 0, c + 119999u) == AUTO_MARK_KEEP, m);
    (void)snprintf(m, sizeof m, "%s: DELETE_CAP at 120 s", tag);
    expect(auto_marker_act(c, 0, c + 120000u) == AUTO_MARK_DELETE_CAP, m);
    (void)snprintf(m, sizeof m, "%s: READY at 30 s, KEEP at 39.999 s", tag);
    expect(auto_marker_act(c, c + 30000u, c + 39999u) == AUTO_MARK_KEEP, m);
    (void)snprintf(m, sizeof m, "%s: READY at 30 s, DELETE_UP at 40 s", tag);
    expect(auto_marker_act(c, c + 30000u, c + 40000u) == AUTO_MARK_DELETE_UP, m);
    (void)snprintf(m, sizeof m, "%s: READY before the create counts from the create", tag);
    expect(auto_marker_act(c + 5000u, c + 1000u, c + 14999u) == AUTO_MARK_KEEP &&
           auto_marker_act(c + 5000u, c + 1000u, c + 15000u) == AUTO_MARK_DELETE_UP, m);
    (void)snprintf(m, sizeof m, "%s: READY up, the cap does not apply (KEEP at 119 s, no early delete)", tag);
    expect(auto_marker_act(c, c + 115000u, c + 119000u) == AUTO_MARK_KEEP, m);
}

static void marker_act(void)
{
    marker_act_at(1000u, "plain");
    marker_act_at(0xFFFFFF00u, "wrap");
    marker_act_at(0xFFFF0000u, "wrap2");
}

static void cfg(void)
{
    McpIni c;
    AutoCfg a;
    ini_defaults(&c);
    auto_cfg(&c, 0x800000u, &a);
    expect(a.port == 4960 && a.perm_bits == 3 && a.delete_setting == 1, "defaults: port, write and install, delete own");
    expect(a.launch_setting == 2, "LF-2 G2: allow_launch defaults to any (2)");
    c.allow_launch = INI_DELETE_OWN;
    auto_cfg(&c, 0x800000u, &a);
    expect(a.launch_setting == 1, "allow_launch own is 1");
    ini_deny_all(&c);
    auto_cfg(&c, 0x800000u, &a);
    expect(a.launch_setting == 0, "a damaged file's allow_launch is off (0)");
    ini_defaults(&c);
    auto_cfg(&c, 0x800000u, &a);
    expect(a.floor_bytes == 0x800000u, "a 1 MB floor setting is ignored: the 8 MB floor stays");
    expect(a.held_cap_bytes == 0u, "no held cap by default");
    c.sys_floor_kb = 12288u;
    c.held_cap_kb = 960u;
    c.allow_write = 0;
    c.allow_delete = INI_DELETE_ANY;
    auto_cfg(&c, 0x800000u, &a);
    expect(a.floor_bytes == 12288u * 1024u, "a higher floor is taken");
    expect(a.held_cap_bytes == 960u * 1024u, "held_cap_kb 960 is 983040 bytes");
    expect(a.perm_bits == 2 && a.delete_setting == 2, "write off, install on, delete any");
    c.allow_delete = INI_DELETE_OFF;
    c.allow_install = 0;
    auto_cfg(&c, 0x800000u, &a);
    expect(a.perm_bits == 0 && a.delete_setting == 0, "all off");
    c.held_cap_kb = INI_HELD_KB_MAX;
    auto_cfg(&c, 0x800000u, &a);
    expect(a.held_cap_bytes == INI_HELD_KB_MAX * 1024u, "the top held cap does not overflow");
    c.sys_floor_kb = INI_FLOOR_KB_MAX;
    auto_cfg(&c, 0x800000u, &a);
    expect(a.floor_bytes == INI_FLOOR_KB_MAX * 1024u, "the top floor does not overflow");
    auto_cfg(NULL, 0x800000u, &a);
    expect(a.perm_bits == 0 && a.delete_setting == 0, "NULL cfg: deny-all");
    auto_cfg(&c, 0x800000u, NULL);
}

static void bootlog(void)
{
    char b[96];
    size_t n = bootlog_step(b, sizeof b, 7u, 1234u, "delay_done ly", 1u, 0);
    expect(n == strlen("b=7 t=1234 delay_done ly 1\n") && memcmp(b, "b=7 t=1234 delay_done ly 1\n", n) == 0, "decimal line with the boot count");
    n = bootlog_step(b, sizeof b, 0u, 0u, "net_start", 0xC8A04002u, 1);
    expect(n == strlen("b=0 t=0 net_start 0xc8a04002\n") && memcmp(b, "b=0 t=0 net_start 0xc8a04002\n", n) == 0, "hex line");
    n = bootlog_step(b, sizeof b, 4294967295u, 4294967295u, "x", 4294967295u, 0);
    expect(n == strlen("b=4294967295 t=4294967295 x 4294967295\n"), "the largest numbers fit");
    n = bootlog_step(b, sizeof b, 4294967295u, 4294967295u, "0123456789012345678901234567890123456789", 0xFFFFFFFFu, 1);
    expect(n == strlen("b=4294967295 t=4294967295 0123456789012345678901234567890123456789 0xffffffff\n") && n <= 96u,
           "the widest line fits 96");
    expect(bootlog_step(b, 95, 1, 1, "a", 1, 0) == 0, "cap under 96 refused");
    expect(bootlog_step(b, sizeof b, 1, 1, "", 1, 0) == 0, "empty name refused");
    expect(bootlog_step(b, sizeof b, 1, 1, "a\nb", 1, 0) == 0, "a name with a line end refused");
    expect(bootlog_step(b, sizeof b, 1, 1, "0123456789012345678901234567890123456789", 1, 0) != 0, "40 characters fit");
    expect(bootlog_step(b, sizeof b, 1, 1, "01234567890123456789012345678901234567890", 1, 0) == 0, "41 characters refused");
    expect(bootlog_step(NULL, sizeof b, 1, 1, "a", 1, 0) == 0 && bootlog_step(b, sizeof b, 1, 1, NULL, 1, 0) == 0, "NULL refused");
}

static int seed_of(const uint8_t *pool, uint32_t tick, uint8_t seed[32])
{
    RngMix m;
    uint8_t j[4] = {(uint8_t)tick, (uint8_t)(tick >> 8), (uint8_t)(tick >> 16), (uint8_t)(tick >> 24)};
    if (rng_begin(&m, pool) != 0 || rng_add(&m, 1, j, 4) != 0) {
        return -1;
    }
    return rng_seed(&m, seed);
}

static void fallback(void)
{
    uint8_t pool_a[32], pool_b[32], s1[32], s2[32], s3[32], s4[32], o1[40], o2[40], np[32], np2[32];
    uint32_t ctr = 0, ctr2 = 0;
    RngMix m;
    uint32_t ticks[64];
    memset(pool_a, 0x11, sizeof pool_a);
    memset(pool_b, 0x12, sizeof pool_b);
    expect(seed_of(pool_a, 5, s1) == 0 && seed_of(pool_a, 5, s2) == 0 && memcmp(s1, s2, 32) == 0, "same inputs, same seed");
    expect(seed_of(pool_a, 6, s3) == 0 && memcmp(s1, s3, 32) != 0, "another tick, another seed");
    expect(seed_of(pool_b, 5, s4) == 0 && memcmp(s1, s4, 32) != 0, "another pool, another seed");
    expect(rng_begin(&m, NULL) == 0 && rng_seed(&m, s1) == -1, "a seed from the pool alone is refused");
    expect(rng_begin(&m, NULL) == 0 && rng_add(&m, 1, "a", 1) == 0 && rng_add(&m, 2, "b", 1) == 0 && rng_seed(&m, s1) == 0 &&
               rng_begin(&m, NULL) == 0 && rng_add(&m, 1, "ab", 2) == 0 && rng_seed(&m, s2) == 0 && memcmp(s1, s2, 32) != 0,
           "inputs carry their length: a|b is not ab");
    expect(rng_begin(&m, NULL) == 0 && rng_add(&m, 1, "a", 1) == 0 && rng_seed(&m, s1) == 0 &&
               rng_begin(&m, NULL) == 0 && rng_add(&m, 2, "a", 1) == 0 && rng_seed(&m, s2) == 0 && memcmp(s1, s2, 32) != 0,
           "inputs carry their tag");
    expect(rng_add(&m, 1, NULL, 1) == -1 && rng_add(&m, 1, "a", RNG_INPUT_MAX + 1u) == -1 && rng_add(NULL, 1, "a", 1) == -1,
           "bad add arguments refused");
    expect(rng_expand(s1, &ctr, o1, 40) == 0 && ctr == 2u, "40 bytes use two blocks");
    expect(rng_expand(s1, &ctr, o2, 40) == 0 && ctr == 4u && memcmp(o1, o2, 40) != 0, "the next call gives other bytes");
    expect(rng_expand(s1, &ctr2, o2, 40) == 0 && memcmp(o1, o2, 40) == 0, "the same counter gives the same bytes");
    expect(memcmp(o1, o1 + 32, 8) != 0, "blocks differ");
    expect(rng_expand(s1, &ctr, NULL, 0) == 0 && rng_expand(NULL, &ctr, o1, 1) == -1 && rng_expand(s1, NULL, o1, 1) == -1,
           "expand argument checks");
    expect(rng_next_pool(pool_a, "x", 1, np) == 0 && memcmp(np, pool_a, 32) != 0, "the next pool differs from the old one");
    expect(rng_next_pool(pool_a, "y", 1, np2) == 0 && memcmp(np, np2, 32) != 0, "another extra, another pool");
    expect(rng_next_pool(np, "x", 1, np2) == 0 && memcmp(np, np2, 32) != 0, "two boots never start equal");
    expect(rng_next_pool(NULL, "x", 1, np) == -1 && rng_next_pool(pool_a, NULL, 1, np) == -1, "next pool refuses NULL");
    for (unsigned i = 0; i < 64u; i++) {
        ticks[i] = 1000u + i * 37u;
    }
    {
        uint8_t k1[32], k2[32], k3[32], keep[32];
        expect(rng_begin(&m, NULL) == 0 && rng_add(&m, 1, "a", 1) == 0 && rng_seed(&m, k1) == 0, "rekey: a seed");
        memcpy(k2, k1, 32);
        memcpy(k3, k1, 32);
        expect(rng_rekey(k1, 7, "key", 3) == 0 && memcmp(k1, k2, 32) != 0, "rekey: the seed changes");
        expect(rng_rekey(k2, 7, "key", 3) == 0 && memcmp(k1, k2, 32) == 0, "rekey: the same inputs give the same seed");
        expect(rng_rekey(k3, 8, "key", 3) == 0 && memcmp(k3, k1, 32) != 0, "rekey: another tag, another seed");
        memcpy(keep, k1, 32);
        expect(rng_rekey(k1, 7, "key", 0) == -1 && rng_rekey(k1, 7, NULL, 3) == -1 && rng_rekey(NULL, 7, "key", 3) == -1 &&
                   memcmp(k1, keep, 32) == 0,
               "rekey: len 0 or NULL refused, the seed unchanged");
    }
    expect(rng_jitter_plausible(ticks, 64) == 1, "moving readings are plausible");
    for (unsigned i = 0; i < 64u; i++) {
        ticks[i] = 77u;
    }
    expect(rng_jitter_plausible(ticks, 64) == 0, "a frozen counter is not");
    expect(rng_jitter_plausible(NULL, 64) == 0 && rng_jitter_plausible(ticks, 3) == 0, "NULL or too few is not");
}

int main(void)
{
    delay_reads_the_whole_time();
    selfcheck();
    decide();
    marker();
    marker_act();
    cfg();
    bootlog();
    fallback();
    if (g_failed != 0) {
        printf("FAIL: %d of %d checks\n", g_failed, g_checks);
        return 1;
    }
    printf("OK: %d checks\n", g_checks);
    return 0;
}
