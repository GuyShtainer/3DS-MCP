/* SPDX-License-Identifier: GPL-3.0-or-later
 * SHA-256 (FIPS 180-4). Pure C: <stdint.h> and <string.h> only, no heap, so the host tests build it unchanged.
 */
#ifndef MCP_SHA256_H
#define MCP_SHA256_H

#include <stddef.h>
#include <stdint.h>

#define SHA256_DIGEST_LEN 32u
#define SHA256_BLOCK_LEN 64u

typedef struct {
    uint32_t state[8];
    uint64_t total_len;               /* bytes fed so far */
    uint8_t block[SHA256_BLOCK_LEN];  /* pending bytes, block_len of them */
    uint32_t block_len;
} Sha256Ctx;

/* Start a new hash. A NULL ctx does nothing. */
void sha256_init(Sha256Ctx *ctx);

/* Feed len bytes. Returns 0, or -1 when ctx is NULL or (data is NULL and len > 0). */
int sha256_update(Sha256Ctx *ctx, const uint8_t *data, size_t len);

/* Finish and write the 32-byte digest to out. The context must be re-initialised before reuse.
 * Returns 0, or -1 when ctx or out is NULL. */
int sha256_final(Sha256Ctx *ctx, uint8_t out[SHA256_DIGEST_LEN]);

#endif
