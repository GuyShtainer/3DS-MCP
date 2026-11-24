/* SPDX-License-Identifier: GPL-3.0-or-later
 * Decimal and lower-case hex text, written and read in one place (WO-2 bytes C2). Each caller keeps its own rule
 * (range, digit cap, width, output struct) in a thin wrapper; these are the shared loops. Pure C, no heap.
 */
#ifndef MCP_NUMTEXT_H
#define MCP_NUMTEXT_H

#include <stddef.h>
#include <stdint.h>

/* Decimal text of v, most significant digit first, no leading zero, no terminator. Writes 1 to 20 bytes into out.
 * Returns how many. */
size_t nt_dec(char out[20], uint64_t v);

/* Lower-case hex of v, minimal width (0 is "0"), no prefix, no terminator. Writes 1 to 16 bytes. Returns how many. */
size_t nt_hex(char out[16], uint64_t v);

/* The low `digits` hex digits of v (digits 1 to 16), lower case, zero padded, no terminator. */
void nt_hex_fixed(char *out, uint64_t v, size_t digits);

/* 2 * n lower-case hex digits for n bytes, no terminator. */
void nt_hex_bytes(char *out, const uint8_t *b, size_t n);

/* Value of one lower-case hex digit, or -1 (upper case is refused). */
int nt_hexd(uint8_t c);

/* Decimal scan without sign: reads digits from s (at most n bytes), at most max_digits of them, no leading zero,
 * value <= hi, no overflow. Stops at the first non-digit. Returns the digits used (and *out), or -1. */
int nt_scan_dec(const uint8_t *s, size_t n, size_t max_digits, uint64_t hi, uint64_t *out);

/* Exactly `digits` (even) lower-case hex digits to digits/2 bytes. n is the bytes available in s (at least digits).
 * Returns 0 or -1. */
int nt_scan_hex(const uint8_t *s, size_t n, size_t digits, uint8_t *bytes_out);

/* 16 lower-case hex digits at s to a u64. Returns 0 or -1. */
int nt_scan_hex16(const uint8_t *s, uint64_t *out);

#endif
