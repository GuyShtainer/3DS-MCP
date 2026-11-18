/* SPDX-License-Identifier: GPL-3.0-or-later
 * HMAC-SHA256, see hmac.h.
 */
#include "hmac.h"

#include <string.h>

void hmac_wipe(void *p, size_t n)
{
    volatile uint8_t *v = (volatile uint8_t *)p;
    if (p == NULL) {
        return;
    }
    for (size_t i = 0; i < n; i++) { /* bounded by n */
        v[i] = 0;
    }
}

int hmac_init(HmacCtx *ctx, const uint8_t *key, size_t key_len)
{
    uint8_t k[SHA256_BLOCK_LEN];
    uint8_t ipad[SHA256_BLOCK_LEN];
    int rc = 0;

    if (ctx == NULL) {
        return -1;
    }
    if (key == NULL && key_len > 0) {
        memset(ctx, 0, sizeof *ctx);
        return -1;
    }
    memset(k, 0, sizeof k);
    if (key_len > SHA256_BLOCK_LEN) { /* a long key is replaced by its digest */
        Sha256Ctx h;
        sha256_init(&h);
        rc |= sha256_update(&h, key, key_len);
        rc |= sha256_final(&h, k);
        hmac_wipe(&h, sizeof h);
    } else if (key_len > 0) {
        memcpy(k, key, key_len);
    }
    for (unsigned i = 0; i < SHA256_BLOCK_LEN; i++) {
        ipad[i] = (uint8_t)(k[i] ^ 0x36u);
        ctx->opad[i] = (uint8_t)(k[i] ^ 0x5cu);
    }
    sha256_init(&ctx->inner);
    rc |= sha256_update(&ctx->inner, ipad, sizeof ipad);
    hmac_wipe(k, sizeof k);
    hmac_wipe(ipad, sizeof ipad);
    if (rc != 0) {
        hmac_wipe(ctx, sizeof *ctx);
        return -1;
    }
    return 0;
}

int hmac_update(HmacCtx *ctx, const uint8_t *data, size_t len)
{
    if (ctx == NULL) {
        return -1;
    }
    return sha256_update(&ctx->inner, data, len);
}

int hmac_final(HmacCtx *ctx, uint8_t out[HMAC_SHA256_LEN])
{
    uint8_t digest[SHA256_DIGEST_LEN];
    Sha256Ctx outer;
    int rc = 0;

    if (ctx == NULL || out == NULL) {
        return -1;
    }
    rc |= sha256_final(&ctx->inner, digest);
    sha256_init(&outer);
    rc |= sha256_update(&outer, ctx->opad, sizeof ctx->opad);
    rc |= sha256_update(&outer, digest, sizeof digest);
    rc |= sha256_final(&outer, out);
    hmac_wipe(digest, sizeof digest);
    hmac_wipe(&outer, sizeof outer);
    hmac_wipe(ctx, sizeof *ctx);
    return rc == 0 ? 0 : -1;
}

int hmac_sha256(const uint8_t *key, size_t key_len, const uint8_t *data, size_t len,
                uint8_t out[HMAC_SHA256_LEN])
{
    HmacCtx ctx;
    if (hmac_init(&ctx, key, key_len) != 0) {
        return -1;
    }
    if (hmac_update(&ctx, data, len) != 0) {
        hmac_wipe(&ctx, sizeof ctx);
        return -1;
    }
    return hmac_final(&ctx, out);
}

int hmac_ct_equal(const uint8_t *a, const uint8_t *b, size_t n)
{
    uint8_t diff = 0;
    if (a == NULL || b == NULL) {
        return 0;
    }
    for (size_t i = 0; i < n; i++) { /* bounded by n; no early exit */
        diff = (uint8_t)(diff | (a[i] ^ b[i]));
    }
    return diff == 0 ? 1 : 0;
}
