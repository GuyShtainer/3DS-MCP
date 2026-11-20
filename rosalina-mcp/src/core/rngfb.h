/* SPDX-License-Identifier: GPL-3.0-or-later
 * The random fallback of PLAN 9.1 (R1: S17), used when the PS service cannot be opened. SHA-256 over: the clock, the three
 * free-memory figures and the tick counter, 64 tick readings taken after 15 ms sleeps, every button event seen on the page,
 * and a 32-byte pool kept in /3ds-mcp/link/epoch. This file is the mixing only; the glue gathers the inputs. Pure C, no heap.
 *
 * Use: rng_begin(pool); rng_add(...) per input; rng_seed -> seed. Bytes are then rng_expand(seed, &counter, ...), a counter
 * mode over the seed, so one slow gather serves a whole boot and no two blocks are equal. rng_next_pool makes the pool to
 * save for the next boot from the one this boot used, so two boots never start equal. */
#ifndef MCP_RNGFB_H
#define MCP_RNGFB_H

#include <stddef.h>
#include <stdint.h>

#include "sha256.h"

#define RNG_POOL_LEN 32u
#define RNG_JITTER_N 64u        /* the tick readings, one after each ~15 ms sleep */
#define RNG_INPUT_MAX 256u      /* the most one rng_add takes */

typedef struct {
    Sha256Ctx h;
    uint32_t inputs;
} RngMix;

/* Start a mix over the pool (NULL = all zero, for a first boot). Returns 0 or -1 (NULL m). */
int rng_begin(RngMix *m, const uint8_t pool[RNG_POOL_LEN]);
/* Add one input with its tag (a small number naming the source) and length, so two inputs cannot run together. 0 or -1
 * (NULL m, data NULL with len > 0, len over RNG_INPUT_MAX). */
int rng_add(RngMix *m, uint8_t tag, const void *data, size_t len);
/* Finish: the 32-byte seed. 0 or -1 (NULL, or no input was added: a seed from the pool alone is refused). */
int rng_seed(RngMix *m, uint8_t seed[SHA256_DIGEST_LEN]);
/* The pool for the next boot: SHA-256("pool" || old pool || extra). 0 or -1. */
int rng_next_pool(const uint8_t old_pool[RNG_POOL_LEN], const void *extra, size_t extra_len, uint8_t out[RNG_POOL_LEN]);
/* n bytes from the seed: block i is SHA-256("out" || seed || i); *counter advances by the blocks used. 0 or -1. */
int rng_expand(const uint8_t seed[SHA256_DIGEST_LEN], uint32_t *counter, uint8_t *out, size_t n);
/* Folds a later input into a seed already made: seed = SHA-256("rekey" || seed || tag || data). 0 or -1 (NULL seed or data,
 * len 0 or over RNG_INPUT_MAX); a refused call leaves the seed unchanged. The glue resets its output counter after it. */
int rng_rekey(uint8_t seed[SHA256_DIGEST_LEN], uint8_t tag, const void *data, size_t len);
/* A sanity check on the jitter readings: 1 when at least 4 of the n readings differ from the first (a frozen counter or a
 * stubbed clock gives 0). The glue notes the result in boot.log; the seed is made either way. */
int rng_jitter_plausible(const uint32_t *ticks, size_t n);

#endif
