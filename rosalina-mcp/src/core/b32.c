/* SPDX-License-Identifier: GPL-3.0-or-later
 * Base32 (RFC 4648), see b32.h.
 */
#include "small.h"
#include "b32.h"

static const char k_alpha[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";

/* characters carrying data for a final group of 1..4 bytes: 2, 4, 5, 7 */
static size_t chars_for_tail(size_t tail)
{
    static const unsigned char k_chars[5] = {0u, 2u, 4u, 5u, 7u};
    return tail <= 4u ? k_chars[tail] : 0u;
}

size_t b32_encoded_len(size_t n, int pad)
{
    size_t groups = n / 5u;
    size_t tail = n % 5u;
    if (pad) {
        return (groups + (tail != 0u ? 1u : 0u)) * 8u;
    }
    return groups * 8u + chars_for_tail(tail);
}

long b32_encode(const uint8_t *in, size_t n, char *out, size_t cap, int pad)
{
    size_t need = b32_encoded_len(n, pad);
    size_t o = 0;
    if ((in == NULL && n > 0) || (out == NULL && need > 0) || need > cap || need > (size_t)0x7fffffffL) {
        return -1;
    }
    for (size_t i = 0; i < n; i += 5u) { /* bounded: i grows by 5 */
        uint8_t b[5] = {0, 0, 0, 0, 0};
        size_t take = (n - i < 5u) ? (n - i) : 5u;
        size_t chars = (take == 5u) ? 8u : chars_for_tail(take);
        uint64_t acc;
        for (size_t j = 0; j < take; j++) {
            b[j] = in[i + j];
        }
        acc = ((uint64_t)b[0] << 32) | ((uint64_t)b[1] << 24) | ((uint64_t)b[2] << 16) | ((uint64_t)b[3] << 8) |
              (uint64_t)b[4];
        for (size_t c = 0; c < 8u; c++) {
            if (c < chars) {
                out[o++] = k_alpha[(acc >> (35u - 5u * c)) & 31u];
            } else if (pad) {
                out[o++] = '=';
            }
        }
    }
    return (long)o;
}

static int digit_value(char c)
{
    if (c >= 'A' && c <= 'Z') {
        return c - 'A';
    }
    if (c >= '2' && c <= '7') {
        return 26 + (c - '2');
    }
    return -1;
}

/* data characters left after removing canonical padding, or -1 */
static long data_chars(const char *in, size_t n)
{
    size_t pads = 0;
    size_t data;
    if (n == 0u) {
        return 0;
    }
    while (pads < n && in[n - 1u - pads] == '=') { /* bounded by n */
        pads++;
    }
    data = n - pads;
    if (pads > 0u) {
        if (n % 8u != 0u) {
            return -1;
        }
        /* padding must complete the group exactly: 2, 4, 5 or 7 data characters before it */
        size_t r = data % 8u;
        if (r != 2u && r != 4u && r != 5u && r != 7u) {
            return -1;
        }
    }
    {
        size_t r = data % 8u;
        if (r == 1u || r == 3u || r == 6u) { /* no byte string encodes to these lengths */
            return -1;
        }
    }
    return (long)data;
}

long b32_decode(const char *in, size_t n, uint8_t *out, size_t cap)
{
    long data;
    size_t o = 0;
    size_t i = 0;
    if (in == NULL && n > 0) {
        return -1;
    }
    data = data_chars(in, n);
    if (data < 0) {
        return -1;
    }
    {
        size_t full = (size_t)data / 8u;
        size_t rem = (size_t)data % 8u;
        size_t bytes = full * 5u + (rem == 2u ? 1u : rem == 4u ? 2u : rem == 5u ? 3u : rem == 7u ? 4u : 0u);
        if (bytes > cap || (out == NULL && bytes > 0)) {
            return -1;
        }
    }
    while (i < (size_t)data) { /* bounded by data */
        size_t chars = ((size_t)data - i >= 8u) ? 8u : ((size_t)data - i);
        uint64_t acc = 0;
        size_t bytes = (chars == 8u) ? 5u : (chars == 2u ? 1u : chars == 4u ? 2u : chars == 5u ? 3u : 4u);
        size_t used_bits = bytes * 8u;
        for (size_t c = 0; c < 8u; c++) {
            int v = 0;
            if (c < chars) {
                v = digit_value(in[i + c]);
                if (v < 0) {
                    return -1;
                }
            }
            acc = (acc << 5) | (uint64_t)v;
        }
        if ((acc & ((((uint64_t)1) << (40u - used_bits)) - 1u)) != 0u) { /* non-canonical trailing bits */
            return -1;
        }
        for (size_t k = 0; k < bytes; k++) {
            out[o++] = (uint8_t)(acc >> (32u - 8u * k));
        }
        i += chars;
    }
    return (long)o;
}
