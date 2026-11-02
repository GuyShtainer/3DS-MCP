/* SPDX-License-Identifier: GPL-3.0-or-later */
#ifndef MCPPROBE_CRC_H
#define MCPPROBE_CRC_H

#include <stddef.h>
#include <stdint.h>

/* CRC-32 (IEEE 802.3, the zlib crc32). Start with crc = 0 and pass the previous result to continue. */
uint32_t mcpprobe_crc32(uint32_t crc, const void *data, size_t len);

#endif
