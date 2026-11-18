/* SPDX-License-Identifier: GPL-3.0-or-later
 * SHA-256 vectors: FIPS 180-4 / NIST examples (empty, "abc", the 448-bit and 896-bit messages, one million 'a'),
 * the padding boundaries (55, 56, 63, 64, 65 bytes against a digest cross-checked with a second implementation),
 * and the rule that any split of the input gives the same digest.
 */
#include <stdio.h>
#include <string.h>

#include "../src/core/sha256.h"

static int g_failed;

static void hex(const uint8_t d[SHA256_DIGEST_LEN], char out[65])
{
    static const char digits[] = "0123456789abcdef";
    for (unsigned i = 0; i < SHA256_DIGEST_LEN; i++) {
        out[i * 2u] = digits[d[i] >> 4];
        out[i * 2u + 1u] = digits[d[i] & 15u];
    }
    out[64] = '\0';
}

static void check(const char *name, const char *got, const char *want)
{
    if (strcmp(got, want) != 0) {
        printf("FAIL %s\n  got  %s\n  want %s\n", name, got, want);
        g_failed++;
    } else {
        printf("ok   %s\n", name);
    }
}

static void whole(const char *name, const char *msg, size_t len, const char *want)
{
    Sha256Ctx ctx;
    uint8_t d[SHA256_DIGEST_LEN];
    char h[65];
    sha256_init(&ctx);
    if (sha256_update(&ctx, (const uint8_t *)msg, len) != 0 || sha256_final(&ctx, d) != 0) {
        printf("FAIL %s: call refused\n", name);
        g_failed++;
        return;
    }
    hex(d, h);
    check(name, h, want);
}

static void split_in_pieces(void)
{
    const char *msg = "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq";
    size_t len = strlen(msg);
    for (size_t step = 1; step <= len; step++) {
        Sha256Ctx ctx;
        uint8_t d[SHA256_DIGEST_LEN];
        char h[65];
        sha256_init(&ctx);
        for (size_t at = 0; at < len; at += step) {
            size_t n = (len - at < step) ? (len - at) : step;
            if (sha256_update(&ctx, (const uint8_t *)msg + at, n) != 0) {
                g_failed++;
            }
        }
        (void)sha256_final(&ctx, d);
        hex(d, h);
        if (strcmp(h, "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1") != 0) {
            printf("FAIL split step %zu\n", step);
            g_failed++;
        }
    }
    printf("ok   split at every step 1..%zu\n", len);
}

static void million_a(void)
{
    Sha256Ctx ctx;
    uint8_t d[SHA256_DIGEST_LEN];
    uint8_t chunk[1000];
    char h[65];
    memset(chunk, 'a', sizeof chunk);
    sha256_init(&ctx);
    for (int i = 0; i < 1000; i++) {
        (void)sha256_update(&ctx, chunk, sizeof chunk);
    }
    (void)sha256_final(&ctx, d);
    hex(d, h);
    check("one million 'a'", h, "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0");
}

static void boundaries(void)
{
    static const struct {
        size_t len;
        const char *want;
    } cases[] = {
        {55, "9f4390f8d30c2dd92ec9f095b65e2b9ae9b0a925a5258e241c9f1e910f734318"},
        {56, "b35439a4ac6f0948b6d6f9e3c6af0f5f590ce20f1bde7090ef7970686ec6738a"},
        {63, "7d3e74a05d7db15bce4ad9ec0658ea98e3f06eeecf16b4c6fff2da457ddc2f34"},
        {64, "ffe054fe7ae0cb6dc65c3af9b61d5209f439851db43d0ba5997337df154668eb"},
        {65, "635361c48bb9eab14198e76ea8ab7f1a41685d6ad62aa9146d301d4f17eb0ae0"},
    };
    char msg[65];
    char name[32];
    memset(msg, 'a', sizeof msg);
    for (size_t i = 0; i < sizeof cases / sizeof cases[0]; i++) {
        (void)snprintf(name, sizeof name, "%zu x 'a'", cases[i].len);
        whole(name, msg, cases[i].len, cases[i].want);
    }
}

static void refusals(void)
{
    Sha256Ctx ctx;
    uint8_t d[SHA256_DIGEST_LEN];
    sha256_init(&ctx);
    if (sha256_update(NULL, (const uint8_t *)"x", 1) == 0 || sha256_update(&ctx, NULL, 1) == 0 ||
        sha256_final(NULL, d) == 0 || sha256_final(&ctx, NULL) == 0 || sha256_update(&ctx, NULL, 0) != 0) {
        printf("FAIL NULL handling\n");
        g_failed++;
    } else {
        printf("ok   NULL handling\n");
    }
}

int main(void)
{
    whole("empty", "", 0, "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
    whole("abc", "abc", 3, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
    whole("448-bit message", "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq", 56,
          "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1");
    whole("896-bit message",
          "abcdefghbcdefghicdefghijdefghijkefghijklfghijklmghijklmnhijklmnoijklmnopjklmnopqklmnopqrlmnopqrsmnopqrstnopqrstu",
          112, "cf5b16a778af8380036ce59e7b0492370b249b11e8f07a51afac45037afee9d1");
    million_a();
    boundaries();
    split_in_pieces();
    refusals();
    if (g_failed != 0) {
        printf("%d failed\n", g_failed);
        return 1;
    }
    printf("sha256: all vectors pass\n");
    return 0;
}
