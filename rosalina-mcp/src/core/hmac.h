/* SPDX-License-Identifier: GPL-3.0-or-later
 * HMAC-SHA256 (RFC 2104, vectors of RFC 4231) over sha256.c. Pure C, no heap.
 */
#ifndef MCP_HMAC_H
#define MCP_HMAC_H

#include <stddef.h>
#include <stdint.h>

#include "sha256.h"

#define HMAC_SHA256_LEN 32u

typedef struct {
    Sha256Ctx inner;                 /* running hash of (key xor ipad) || message */
    uint8_t opad[SHA256_BLOCK_LEN];  /* key xor opad, kept for the outer hash */
} HmacCtx;

/* Start a MAC under key (any length, 0 allowed; key may be NULL only when key_len is 0).
 * Returns 0, or -1 on a NULL ctx or a NULL key with key_len > 0 (ctx is then cleared). */
int hmac_init(HmacCtx *ctx, const uint8_t *key, size_t key_len);

/* Feed len bytes. Returns 0, or -1 when ctx is NULL or (data is NULL and len > 0). */
int hmac_update(HmacCtx *ctx, const uint8_t *data, size_t len);

/* Finish, write the 32-byte MAC to out and wipe the context (key material included).
 * Returns 0, or -1 when ctx or out is NULL. */
int hmac_final(HmacCtx *ctx, uint8_t out[HMAC_SHA256_LEN]);

/* One call: MAC of data under key. Returns 0 or -1 as above. */
int hmac_sha256(const uint8_t *key, size_t key_len, const uint8_t *data, size_t len,
                uint8_t out[HMAC_SHA256_LEN]);

/* Constant-time compare of n bytes. Returns 1 when equal, 0 when different or when a or b is NULL. */
int hmac_ct_equal(const uint8_t *a, const uint8_t *b, size_t n);

/* Overwrite n bytes with zero in a way the optimiser may not drop. */
void hmac_wipe(void *p, size_t n);

#endif
