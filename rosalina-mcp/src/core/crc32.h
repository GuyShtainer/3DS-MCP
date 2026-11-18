/* SPDX-License-Identifier: GPL-3.0-or-later
 * CRC-32 (IEEE 802.3, reflected, polynomial 0xEDB88320; the zlib and PNG one). Check value of "123456789" is
 * 0xCBF43926. Pure C, no heap, a 64-byte table.
 */
#ifndef MCP_CRC32_H
#define MCP_CRC32_H

#include <stddef.h>
#include <stdint.h>

#define CRC32_START 0u

/* Continue a CRC over len bytes. Start with CRC32_START; the return value is the CRC so far and can be fed back,
 * so any split of the input gives the same result. A NULL data with len > 0 leaves crc unchanged. */
uint32_t crc32_update(uint32_t crc, const uint8_t *data, size_t len);

/* One call over a whole buffer. */
uint32_t crc32_of(const uint8_t *data, size_t len);

#endif
