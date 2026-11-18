/* SPDX-License-Identifier: GPL-3.0-or-later
 * HMAC-SHA256: the seven test cases of RFC 4231 (keys of 4, 20, 25 and 131 bytes; case 5 compares the first 128
 * bits), the block-size boundaries of the key, split input, wipe on final, constant-time compare, bad arguments.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/hmac.h"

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

static void hex(const uint8_t *d, size_t n, char *out)
{
    static const char digits[] = "0123456789abcdef";
    for (size_t i = 0; i < n; i++) {
        out[i * 2u] = digits[d[i] >> 4];
        out[i * 2u + 1u] = digits[d[i] & 15u];
    }
    out[n * 2u] = '\0';
}

static void vec(const char *name, const uint8_t *key, size_t klen, const uint8_t *msg, size_t mlen,
                const char *want, size_t hex_chars)
{
    uint8_t mac[HMAC_SHA256_LEN];
    char h[65];
    expect(hmac_sha256(key, klen, msg, mlen, mac) == 0, name);
    hex(mac, sizeof mac, h);
    if (strncmp(h, want, hex_chars) != 0) {
        printf("FAIL %s\n  got  %s\n  want %s\n", name, h, want);
        g_failed++;
    } else {
        printf("ok   %s\n", name);
    }
    g_checks++;
}

static void rfc4231(void)
{
    uint8_t k[131];
    uint8_t d[150];
    const char *m6 = "Test Using Larger Than Block-Size Key - Hash Key First";
    const char *m7 = "This is a test using a larger than block-size key and a larger than block-size data. "
                     "The key needs to be hashed before being used by the HMAC algorithm.";

    memset(k, 0x0b, 20);
    vec("rfc4231 case 1", k, 20, (const uint8_t *)"Hi There", 8,
        "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7", 64);
    vec("rfc4231 case 2", (const uint8_t *)"Jefe", 4, (const uint8_t *)"what do ya want for nothing?", 28,
        "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843", 64);
    memset(k, 0xaa, 20);
    memset(d, 0xdd, 50);
    vec("rfc4231 case 3", k, 20, d, 50, "773ea91e36800e46854db8ebd09181a72959098b3ef8c122d9635514ced565fe", 64);
    for (unsigned i = 0; i < 25u; i++) {
        k[i] = (uint8_t)(i + 1u);
    }
    memset(d, 0xcd, 50);
    vec("rfc4231 case 4", k, 25, d, 50, "82558a389a443c0ea4cc819899f2083a85f0faa3e578f8077a2e3ff46729665b", 64);
    memset(k, 0x0c, 20);
    vec("rfc4231 case 5 (first 128 bits)", k, 20, (const uint8_t *)"Test With Truncation", 20,
        "a3b6167473100ee06e0c796c2955552b", 32);
    memset(k, 0xaa, 131);
    vec("rfc4231 case 6", k, 131, (const uint8_t *)m6, strlen(m6),
        "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54", 64);
    vec("rfc4231 case 7", k, 131, (const uint8_t *)m7, strlen(m7),
        "9b09ffa71b942fcb27635fbcd5b0e944bfdc63644f0713938a7f51535c3a35e2", 64);
}

/* a key of 63, 64 and 65 bytes (just under, at and over the block size) against a second computation: the key
 * padded to 64 bytes with zeros gives the same MAC as the key itself; 65 bytes equals the key's own SHA-256. */
static void key_boundaries(void)
{
    uint8_t key[65];
    uint8_t padded[64];
    uint8_t a[HMAC_SHA256_LEN];
    uint8_t b[HMAC_SHA256_LEN];
    uint8_t dk[SHA256_DIGEST_LEN];
    Sha256Ctx h;
    const uint8_t msg[] = "boundary";
    for (unsigned i = 0; i < sizeof key; i++) {
        key[i] = (uint8_t)(i * 7u + 3u);
    }
    memset(padded, 0, sizeof padded);
    memcpy(padded, key, 63);
    expect(hmac_sha256(key, 63, msg, 8, a) == 0 && hmac_sha256(padded, 64, msg, 8, b) == 0 &&
               memcmp(a, b, sizeof a) == 0,
           "63-byte key equals its zero-padded 64-byte form");
    sha256_init(&h);
    expect(sha256_update(&h, key, 65) == 0 && sha256_final(&h, dk) == 0, "sha256 of 65-byte key");
    expect(hmac_sha256(key, 65, msg, 8, a) == 0 && hmac_sha256(dk, 32, msg, 8, b) == 0 &&
               memcmp(a, b, sizeof a) == 0,
           "65-byte key equals its SHA-256 used as the key");
    expect(hmac_sha256(NULL, 0, msg, 8, a) == 0 && hmac_sha256(padded + 63, 0, msg, 8, b) == 0 &&
               memcmp(a, b, sizeof a) == 0,
           "empty key, NULL or not, is the same key");
}

static void pieces(void)
{
    uint8_t key[32];
    uint8_t msg[200];
    uint8_t whole[HMAC_SHA256_LEN];
    uint8_t part[HMAC_SHA256_LEN];
    for (unsigned i = 0; i < sizeof key; i++) {
        key[i] = (uint8_t)i;
    }
    for (unsigned i = 0; i < sizeof msg; i++) {
        msg[i] = (uint8_t)(i * 13u + 1u);
    }
    expect(hmac_sha256(key, sizeof key, msg, sizeof msg, whole) == 0, "whole");
    for (size_t step = 1; step <= sizeof msg; step += 7) {
        HmacCtx c;
        int ok = hmac_init(&c, key, sizeof key) == 0;
        for (size_t at = 0; at < sizeof msg; at += step) {
            size_t n = (sizeof msg - at < step) ? (sizeof msg - at) : step;
            ok = ok && hmac_update(&c, msg + at, n) == 0;
        }
        ok = ok && hmac_final(&c, part) == 0 && memcmp(whole, part, sizeof whole) == 0;
        expect(ok, "any split of the input gives the same MAC");
    }
}

static void wipe_and_args(void)
{
    HmacCtx c;
    HmacCtx zero;
    uint8_t key[4] = {1, 2, 3, 4};
    uint8_t out[HMAC_SHA256_LEN];
    uint8_t x[4] = {1, 2, 3, 4};
    uint8_t y[4] = {1, 2, 3, 5};
    memset(&zero, 0, sizeof zero);
    expect(hmac_init(&c, key, sizeof key) == 0 && hmac_final(&c, out) == 0 &&
               memcmp(&c, &zero, sizeof c) == 0,
           "final wipes the context");
    expect(hmac_init(NULL, key, 4) == -1, "init NULL ctx");
    expect(hmac_init(&c, NULL, 4) == -1 && memcmp(&c, &zero, sizeof c) == 0, "init NULL key with length");
    expect(hmac_init(&c, key, 4) == 0 && hmac_update(&c, NULL, 1) == -1, "update NULL data with length");
    expect(hmac_update(&c, NULL, 0) == 0, "update NULL data, no length");
    expect(hmac_final(&c, NULL) == -1, "final NULL out");
    expect(hmac_update(NULL, x, 1) == -1 && hmac_final(NULL, out) == -1, "NULL ctx");
    expect(hmac_ct_equal(x, x, 4) == 1 && hmac_ct_equal(x, y, 4) == 0 && hmac_ct_equal(x, y, 3) == 1 &&
               hmac_ct_equal(x, y, 0) == 1 && hmac_ct_equal(NULL, y, 4) == 0 && hmac_ct_equal(x, NULL, 4) == 0,
           "constant-time compare");
    hmac_wipe(x, sizeof x);
    expect(x[0] == 0 && x[3] == 0, "wipe");
    hmac_wipe(NULL, 5);
}

int main(void)
{
    rfc4231();
    key_boundaries();
    pieces();
    wipe_and_args();
    if (g_failed != 0) {
        printf("FAIL: %d of %d checks\n", g_failed, g_checks);
        return 1;
    }
    printf("OK: %d checks\n", g_checks);
    return 0;
}
