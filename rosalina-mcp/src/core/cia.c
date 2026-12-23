/* SPDX-License-Identifier: GPL-3.0-or-later
 * The CIA header check, see cia.h. Written from the file format (3dbrew "CIA"), nothing copied.
 */
#include "small.h"
#include "cia.h"

#include <string.h>


#ifdef MCP_TITLES
static uint32_t le32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static uint32_t be32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static uint64_t be64(const uint8_t *p)
{
    return ((uint64_t)be32(p) << 32) | be32(p + 4);
}

static uint64_t align64(uint64_t v)
{
    return (v + 63u) & ~(uint64_t)63u;
}

/* Bytes from the start of a ticket or TMD to its signed body (the type bytes included); 0 for a type not known. */
static uint32_t body_offset(uint32_t type)
{
    switch (type) {
    case 0x010000u:
    case 0x010003u:
        return 0x240u;
    case 0x010001u:
    case 0x010004u:
        return 0x140u;
    case 0x010002u:
    case 0x010005u:
        return 0x80u;
    default:
        return 0u;
    }
}

/* The title id of the part at off, whose id sits at body + id_off. 0 and *tid, or -1. Reads only inside [0, len). */
static int read_tid(const uint8_t *hdr, size_t len, uint64_t off, uint32_t id_off, uint64_t *tid)
{
    uint32_t bo;
    uint64_t at;
    if (off > len || len - off < 4u) {
        return -1;
    }
    bo = body_offset(be32(hdr + off));
    if (bo == 0u) {
        return -1;
    }
    at = off + bo + id_off;
    if (at > len || len - at < 8u) {
        return -1;
    }
    *tid = be64(hdr + at);
    return 0;
}

int cia_check(const uint8_t *hdr, size_t len, uint64_t size, uint64_t tid, CiaInfo *info)
{
    uint64_t cert_size, tik_size, tmd_size, meta_size, content_size;
    uint64_t cert_off, tik_off, tmd_off, content_off, meta_off, end;
    uint64_t tik_tid = 0, tmd_tid = 0;
    if (hdr == NULL || len < 0x20u || len > size || size > 0xFFFFFFFFull || le32(hdr) != CIA_ARCHIVE_HEADER) {
        return -1;
    }
    cert_size = le32(hdr + 8);
    tik_size = le32(hdr + 12);
    tmd_size = le32(hdr + 16);
    meta_size = le32(hdr + 20);
    content_size = (uint64_t)le32(hdr + 24) | ((uint64_t)le32(hdr + 28) << 32);
    if (tik_size == 0u || tmd_size == 0u || content_size > size) {
        return -1;
    }
    cert_off = align64(CIA_ARCHIVE_HEADER);
    tik_off = align64(cert_off + cert_size);
    tmd_off = align64(tik_off + tik_size);
    content_off = align64(tmd_off + tmd_size);
    meta_off = align64(content_off + content_size);
    end = (meta_size != 0u) ? meta_off + meta_size : content_off + content_size; /* the last part is not padded */
    if (end > size || tmd_off + tmd_size > size || tik_off + tik_size > size) {
        return -1;
    }
    if (read_tid(hdr, len, tik_off, 0x9Cu, &tik_tid) != 0 || read_tid(hdr, len, tmd_off, 0x4Cu, &tmd_tid) != 0) {
        return -1;
    }
    if (tik_tid != tid || tmd_tid != tid) {
        return -1;
    }
    if (info != NULL) {
        info->ticket_off = tik_off;
        info->tmd_off = tmd_off;
        info->ticket_tid = tik_tid;
        info->tmd_tid = tmd_tid;
    }
    return 0;
}

#endif /* MCP_TITLES */
