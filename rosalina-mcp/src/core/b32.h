/* SPDX-License-Identifier: GPL-3.0-or-later
 * Base32 of RFC 4648 section 6 (alphabet A-Z 2-7). Used for the pairing code (PROTOCOL.md 3.2: 8 characters,
 * 40 bits, upper case, no padding). Pure C, no heap.
 */
#ifndef MCP_B32_H
#define MCP_B32_H

#include <stddef.h>
#include <stdint.h>

/* Characters b32_encode writes for n input bytes: 8 per started group of 5 bytes when padded, else the
 * minimum. Returns 0 for n = 0. */
size_t b32_encoded_len(size_t n, int pad);

/* Encode n bytes to out (no terminator). pad != 0 appends '=' to a multiple of 8 characters.
 * Returns the characters written, or -1 on a NULL pointer (with n > 0) or when cap is too small. */
long b32_encode(const uint8_t *in, size_t n, char *out, size_t cap, int pad);

/* Decode strictly: upper-case alphabet only; padding either absent or the exact canonical amount; nothing after
 * the padding; the unused low bits of the last character must be zero; a length no byte string can have is
 * refused. Returns the bytes written, or -1 on any violation or when cap is too small (out is then unspecified). */
long b32_decode(const char *in, size_t n, uint8_t *out, size_t cap);

#endif
