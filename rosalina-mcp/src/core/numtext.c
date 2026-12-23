/* SPDX-License-Identifier: GPL-3.0-or-later */
#include "small.h"
#include "numtext.h"

static const char k_digits[] = "0123456789abcdef";

size_t nt_dec(char out[20], uint64_t v)
{
    char tmp[20];
    size_t n = 0;
    size_t i;
    do { /* bounded: 20 digits hold any u64 */
        tmp[n++] = (char)('0' + (unsigned)(v % 10u));
        v /= 10u;
    } while (v != 0u);
    for (i = 0; i < n; i++) {
        out[i] = tmp[n - 1u - i];
    }
    return n;
}

size_t nt_hex(char out[16], uint64_t v)
{
    char tmp[16];
    size_t n = 0;
    size_t i;
    do {
        tmp[n++] = k_digits[v & 15u];
        v >>= 4;
    } while (v != 0u);
    for (i = 0; i < n; i++) {
        out[i] = tmp[n - 1u - i];
    }
    return n;
}

void nt_hex_fixed(char *out, uint64_t v, size_t digits)
{
    size_t i;
    for (i = 0; i < digits; i++) {
        out[i] = k_digits[(v >> (4u * (digits - 1u - i))) & 15u];
    }
}

void nt_hex_bytes(char *out, const uint8_t *b, size_t n)
{
    size_t i;
    for (i = 0; i < n; i++) {
        out[2u * i] = k_digits[b[i] >> 4];
        out[2u * i + 1u] = k_digits[b[i] & 15u];
    }
}

int nt_hexd(uint8_t c)
{
    if (c >= (uint8_t)'0' && c <= (uint8_t)'9') {
        return (int)(c - (uint8_t)'0');
    }
    if (c >= (uint8_t)'a' && c <= (uint8_t)'f') {
        return 10 + (int)(c - (uint8_t)'a');
    }
    return -1;
}

int nt_scan_dec(const uint8_t *s, size_t n, size_t max_digits, uint64_t hi, uint64_t *out)
{
    uint64_t v = 0;
    size_t i = 0;
    while (i < n && s[i] >= (uint8_t)'0' && s[i] <= (uint8_t)'9') {
        unsigned d = (unsigned)(s[i] - (uint8_t)'0');
        if (i >= max_digits || v > (UINT64_MAX - d) / 10u) {
            return -1;
        }
        v = v * 10u + d;
        i++;
    }
    if (i == 0u || (i > 1u && s[0] == (uint8_t)'0') || v > hi) {
        return -1;
    }
    *out = v;
    return (int)i;
}

int nt_scan_hex(const uint8_t *s, size_t n, size_t digits, uint8_t *bytes_out)
{
    size_t i;
    if (n < digits || digits % 2u != 0u) {
        return -1;
    }
    for (i = 0; i < digits; i += 2u) {
        int hi = nt_hexd(s[i]);
        int lo = nt_hexd(s[i + 1u]);
        if (hi < 0 || lo < 0) {
            return -1;
        }
        bytes_out[i / 2u] = (uint8_t)((hi << 4) | lo);
    }
    return 0;
}

int nt_scan_hex16(const uint8_t *s, uint64_t *out)
{
    uint8_t b[8];
    uint64_t v = 0;
    unsigned i;
    if (nt_scan_hex(s, 16u, 16u, b) != 0) {
        return -1;
    }
    for (i = 0; i < 8u; i++) {
        v = (v << 8) | b[i];
    }
    *out = v;
    return 0;
}
