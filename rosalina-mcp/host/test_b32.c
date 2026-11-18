/* SPDX-License-Identifier: GPL-3.0-or-later
 * Base32 (RFC 4648 section 10 vectors): encode padded and unpadded, decode, all lengths round-trip, the strict
 * refusals, and a fuzz run of 10,000 inputs whose every success must re-encode to the same text.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../src/core/b32.h"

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

static uint64_t g_rng = 0x9E3779B97F4A7C15ull;

static uint32_t rnd(void)
{
    g_rng ^= g_rng << 13;
    g_rng ^= g_rng >> 7;
    g_rng ^= g_rng << 17;
    return (uint32_t)(g_rng >> 16);
}

static void rfc_vector(const char *plain, const char *padded, const char *bare)
{
    char buf[32];
    uint8_t back[32];
    size_t n = strlen(plain);
    long r = b32_encode((const uint8_t *)plain, n, buf, sizeof buf, 1);
    expect(r == (long)strlen(padded) && memcmp(buf, padded, (size_t)r) == 0, padded);
    r = b32_encode((const uint8_t *)plain, n, buf, sizeof buf, 0);
    expect(r == (long)strlen(bare) && memcmp(buf, bare, (size_t)r) == 0, bare);
    r = b32_decode(padded, strlen(padded), back, sizeof back);
    expect(r == (long)n && memcmp(back, plain, n) == 0, "decode padded");
    r = b32_decode(bare, strlen(bare), back, sizeof back);
    expect(r == (long)n && memcmp(back, plain, n) == 0, "decode unpadded");
}

static void refusals(void)
{
    uint8_t out[16];
    expect(b32_decode("my======", 8, out, sizeof out) == -1, "lower case refused");
    expect(b32_decode("MY=====", 7, out, sizeof out) == -1, "padding short of a group");
    expect(b32_decode("MY=======", 9, out, sizeof out) == -1, "padding past a group");
    expect(b32_decode("MY", 2, out, sizeof out) == 1, "unpadded tail ok");
    expect(b32_decode("MZ======", 8, out, sizeof out) == -1, "non-zero trailing bits (1 byte)");
    expect(b32_decode("MZXX====", 8, out, sizeof out) == -1, "non-zero trailing bits (2 bytes)");
    expect(b32_decode("M", 1, out, sizeof out) == -1, "1 character");
    expect(b32_decode("MZX", 3, out, sizeof out) == -1, "3 characters");
    expect(b32_decode("MZXW6Y", 6, out, sizeof out) == -1, "6 characters");
    expect(b32_decode("MY=A====", 8, out, sizeof out) == -1, "= in the middle");
    expect(b32_decode("========", 8, out, sizeof out) == -1, "padding only");
    expect(b32_decode("MZXW6YTB=", 9, out, sizeof out) == -1, "padding after a full group");
    expect(b32_decode("MZXW6YT1", 8, out, sizeof out) == -1, "digit 1 is not in the alphabet");
    expect(b32_decode("MZXW6YT0", 8, out, sizeof out) == -1, "digit 0 is not in the alphabet");
    expect(b32_decode("MZXW 6YT", 8, out, sizeof out) == -1, "space");
    expect(b32_decode("MZXW6YTB", 8, out, 4) == -1, "output too small");
    expect(b32_decode("MZXW6YTB", 8, out, 5) == 5, "output exactly enough");
    expect(b32_decode(NULL, 8, out, sizeof out) == -1, "NULL input");
    expect(b32_decode(NULL, 0, out, sizeof out) == 0, "NULL empty input");
    expect(b32_decode("", 0, NULL, 0) == 0, "empty input, NULL out");
    expect(b32_decode("MZXW6YTB", 8, NULL, 0) == -1, "NULL out with bytes to write");
    expect(b32_encode((const uint8_t *)"foobar", 6, NULL, 0, 1) == -1, "encode NULL out");
    expect(b32_encode((const uint8_t *)"foobar", 6, (char *)out, 15, 1) == -1, "encode cap too small");
    expect(b32_encode(NULL, 1, (char *)out, 16, 1) == -1, "encode NULL input");
    expect(b32_encode(NULL, 0, NULL, 0, 1) == 0, "encode nothing");
}

static void code_shape(void)
{
    /* the pairing code: 40 bits are exactly 8 characters with no padding and no '=' */
    const uint8_t code[5] = {0xde, 0xad, 0xbe, 0xef, 0x01};
    char buf[16];
    uint8_t back[5];
    expect(b32_encode(code, 5, buf, sizeof buf, 0) == 8 && memcmp(buf, "32W353YB", 8) == 0, "40-bit code");
    expect(b32_decode(buf, 8, back, sizeof back) == 5 && memcmp(back, code, 5) == 0, "40-bit code back");
    expect(b32_encoded_len(5, 0) == 8 && b32_encoded_len(5, 1) == 8 && b32_encoded_len(6, 1) == 16 &&
               b32_encoded_len(0, 1) == 0 && b32_encoded_len(1, 0) == 2 && b32_encoded_len(4, 0) == 7,
           "encoded_len");
}

static void round_trip(void)
{
    uint8_t in[70];
    uint8_t back[70];
    char txt[128];
    for (size_t n = 0; n <= 64u; n++) {
        for (int pad = 0; pad < 2; pad++) {
            long e;
            for (size_t i = 0; i < n; i++) {
                in[i] = (uint8_t)rnd();
            }
            e = b32_encode(in, n, txt, sizeof txt, pad);
            expect(e == (long)b32_encoded_len(n, pad), "length matches b32_encoded_len");
            expect(b32_decode(txt, (size_t)e, back, sizeof back) == (long)n && memcmp(in, back, n) == 0,
                   "round trip");
        }
    }
}

static void fuzz(void)
{
    static const char alpha[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567=abc01 \xff";
    unsigned accepted = 0;
    for (unsigned it = 0; it < 10000u; it++) {
        size_t n = rnd() % 40u;
        char *s = (char *)malloc(n + 1u);
        uint8_t *out = (uint8_t *)malloc(n * 5u / 8u + 1u);
        long r;
        if (s == NULL || out == NULL) {
            printf("FAIL out of memory\n");
            g_failed++;
            free(s);
            free(out);
            return;
        }
        for (size_t i = 0; i < n; i++) {
            s[i] = (it % 3u == 0u) ? (char)rnd() : alpha[rnd() % (sizeof alpha - 1u)];
        }
        if (it % 5u == 0u && n >= 8u) { /* valid-ish shape: a real encoding with one byte mutated */
            uint8_t raw[5] = {(uint8_t)rnd(), (uint8_t)rnd(), (uint8_t)rnd(), (uint8_t)rnd(), (uint8_t)rnd()};
            (void)b32_encode(raw, 5, s, 8, 0);
            s[rnd() % 8u] = alpha[rnd() % (sizeof alpha - 1u)];
        }
        r = b32_decode(s, n, out, n * 5u / 8u);
        if (r >= 0) {
            char *again = (char *)malloc(n + 9u);
            int padded = (n > 0u && s[n - 1u] == '=');
            long e;
            accepted++;
            e = (again != NULL) ? b32_encode(out, (size_t)r, again, n + 9u, padded) : -1;
            expect(e == (long)n && memcmp(again, s, n) == 0, "every accepted input is canonical");
            free(again);
        }
        free(s);
        free(out);
    }
    printf("fuzz: 10000 inputs, %u accepted\n", accepted);
    expect(accepted > 0u, "fuzz reached the accept path");
}

int main(void)
{
    rfc_vector("", "", "");
    rfc_vector("f", "MY======", "MY");
    rfc_vector("fo", "MZXQ====", "MZXQ");
    rfc_vector("foo", "MZXW6===", "MZXW6");
    rfc_vector("foob", "MZXW6YQ=", "MZXW6YQ");
    rfc_vector("fooba", "MZXW6YTB", "MZXW6YTB");
    rfc_vector("foobar", "MZXW6YTBOI======", "MZXW6YTBOI");
    refusals();
    code_shape();
    round_trip();
    fuzz();
    if (g_failed != 0) {
        printf("FAIL: %d of %d checks\n", g_failed, g_checks);
        return 1;
    }
    printf("OK: %d checks\n", g_checks);
    return 0;
}
