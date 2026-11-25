/* SPDX-License-Identifier: GPL-3.0-or-later */
#ifndef MCPPROBE_CRC_H
#define MCPPROBE_CRC_H

#include <stddef.h>
#include <stdint.h>

/* CRC-32 (IEEE 802.3, the zlib crc32). Start with crc = 0 and pass the previous result to continue. */
uint32_t mcpprobe_crc32(uint32_t crc, const void *data, size_t len);

/* The CRC-32 of A followed by B from crc(A), crc(B) and len(B) (zlib's crc32_combine). Lets a file whose first bytes are known last
   (the dump header) still get one CRC over the whole payload without a second read. */
uint32_t mcpprobe_crc32_combine(uint32_t crc_a, uint32_t crc_b, uint64_t len_b);

#endif
