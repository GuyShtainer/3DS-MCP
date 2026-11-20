/* SPDX-License-Identifier: GPL-3.0-or-later
 * The CIA header check of INSTALL_BEGIN (PLAN 7.2 step 3; PROTOCOL 5 BAD_CIA). Pure C, no OS: it reads the first
 * min(size, 16384) bytes of the file, which the console holds in memory before anything changes.
 *
 * CIA layout (all offsets from the file start; u32 and u64 little-endian in the archive header, big-endian in the
 * ticket and the TMD): header size at 0 (0x2020), certificate chain size at 8, ticket size at 12, TMD size at 16, meta
 * size at 20, content size at 24 (u64). The certificate chain starts at the header size rounded up to 64, the ticket at
 * the end of the chain rounded up to 64, the TMD at the end of the ticket rounded up to 64. A ticket or a TMD starts with
 * a 4 byte big-endian signature type; the signed body follows the signature block, whose length the type fixes
 * (0x240 / 0x140 / 0x80 bytes with the type bytes). The title id is at +0x9C of the ticket body and +0x4C of the TMD body.
 *
 * cia_check accepts only when: the header size is 0x2020; the sizes are consistent with the declared file size (the
 * three parts and the content end inside it); the ticket and the TMD both start inside the bytes given and carry a known
 * signature type and a title id that equals the one INSTALL_BEGIN named. It never reads past len.
 */
#ifndef MCP_CIA_H
#define MCP_CIA_H

#include <stddef.h>
#include <stdint.h>

#define CIA_HEADER_BYTES 16384u /* the console holds this much (or the whole file when smaller) before step 4 */
#define CIA_ARCHIVE_HEADER 0x2020u

typedef struct {
    uint64_t ticket_off;
    uint64_t tmd_off;
    uint64_t ticket_tid;
    uint64_t tmd_tid;
} CiaInfo;

/* 0 = the header is good for title tid; -1 = BAD_CIA. info may be NULL. size = the declared size of the whole file;
 * len = bytes in hdr (min(size, 16384) in the protocol, any smaller value just fails the check). */
int cia_check(const uint8_t *hdr, size_t len, uint64_t size, uint64_t tid, CiaInfo *info);

#endif
