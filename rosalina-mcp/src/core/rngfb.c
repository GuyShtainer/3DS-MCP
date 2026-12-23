/* SPDX-License-Identifier: GPL-3.0-or-later
 * The random fallback's mixing, see rngfb.h.
 */
#include "small.h"
#include "rngfb.h"

#include <string.h>

static const uint8_t k_label[] = {'M', 'C', 'P', '-', 'R', 'N', 'G', '-', 'F', 'B', '1'};

int rng_begin(RngMix *m, const uint8_t pool[RNG_POOL_LEN])
{
    uint8_t zero[RNG_POOL_LEN];
    if (m == NULL) {
        return -1;
    }
    memset(zero, 0, sizeof zero);
    sha256_init(&m->h);
    m->inputs = 0;
    (void)sha256_update(&m->h, k_label, sizeof k_label);
    return sha256_update(&m->h, pool != NULL ? pool : zero, RNG_POOL_LEN);
}

int rng_add(RngMix *m, uint8_t tag, const void *data, size_t len)
{
    uint8_t head[3];
    if (m == NULL || (data == NULL && len > 0u) || len > RNG_INPUT_MAX) {
        return -1;
    }
    head[0] = tag;
    head[1] = (uint8_t)(len >> 8);
    head[2] = (uint8_t)len;
    (void)sha256_update(&m->h, head, sizeof head);
    if (len > 0u) {
        (void)sha256_update(&m->h, (const uint8_t *)data, len);
    }
    m->inputs++;
    return 0;
}

int rng_seed(RngMix *m, uint8_t seed[SHA256_DIGEST_LEN])
{
    if (m == NULL || seed == NULL || m->inputs == 0u) {
        return -1;
    }
    return sha256_final(&m->h, seed);
}

int rng_next_pool(const uint8_t old_pool[RNG_POOL_LEN], const void *extra, size_t extra_len, uint8_t out[RNG_POOL_LEN])
{
    Sha256Ctx h;
    static const uint8_t label[4] = {'p', 'o', 'o', 'l'};
    if (old_pool == NULL || out == NULL || (extra == NULL && extra_len > 0u)) {
        return -1;
    }
    sha256_init(&h);
    (void)sha256_update(&h, label, sizeof label);
    (void)sha256_update(&h, old_pool, RNG_POOL_LEN);
    if (extra_len > 0u) {
        (void)sha256_update(&h, (const uint8_t *)extra, extra_len);
    }
    return sha256_final(&h, out);
}

int rng_expand(const uint8_t seed[SHA256_DIGEST_LEN], uint32_t *counter, uint8_t *out, size_t n)
{
    static const uint8_t label[3] = {'o', 'u', 't'};
    size_t at = 0;
    if (seed == NULL || counter == NULL || (out == NULL && n > 0u)) {
        return -1;
    }
    while (at < n) { /* bounded: at grows by 1..32 per pass */
        Sha256Ctx h;
        uint8_t blk[SHA256_DIGEST_LEN];
        uint8_t ctr[4];
        size_t take = n - at < SHA256_DIGEST_LEN ? n - at : SHA256_DIGEST_LEN;
        ctr[0] = (uint8_t)(*counter >> 24);
        ctr[1] = (uint8_t)(*counter >> 16);
        ctr[2] = (uint8_t)(*counter >> 8);
        ctr[3] = (uint8_t)*counter;
        sha256_init(&h);
        (void)sha256_update(&h, label, sizeof label);
        (void)sha256_update(&h, seed, SHA256_DIGEST_LEN);
        (void)sha256_update(&h, ctr, sizeof ctr);
        (void)sha256_final(&h, blk);
        memcpy(out + at, blk, take);
        memset(blk, 0, sizeof blk);
        at += take;
        (*counter)++;
    }
    return 0;
}

int rng_rekey(uint8_t seed[SHA256_DIGEST_LEN], uint8_t tag, const void *data, size_t len)
{
    static const uint8_t label[5] = {'r', 'e', 'k', 'e', 'y'};
    Sha256Ctx h;
    uint8_t out[SHA256_DIGEST_LEN];
    if (seed == NULL || data == NULL || len == 0u || len > RNG_INPUT_MAX) {
        return -1;
    }
    sha256_init(&h);
    (void)sha256_update(&h, label, sizeof label);
    (void)sha256_update(&h, seed, SHA256_DIGEST_LEN);
    (void)sha256_update(&h, &tag, 1u);
    (void)sha256_update(&h, (const uint8_t *)data, len);
    if (sha256_final(&h, out) != 0) {
        return -1;
    }
    memcpy(seed, out, sizeof out);
    memset(out, 0, sizeof out);
    return 0;
}

int rng_jitter_plausible(const uint32_t *ticks, size_t n)
{
    size_t differ = 0;
    if (ticks == NULL || n < 5u) {
        return 0;
    }
    for (size_t i = 1; i < n; i++) {
        if (ticks[i] != ticks[0]) {
            differ++;
        }
    }
    return differ >= 4u;
}
