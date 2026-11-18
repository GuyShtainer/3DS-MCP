/* SPDX-License-Identifier: GPL-3.0-or-later
 * The command layer: what an authenticated session may ask (PROTOCOL.md section 4). This slice: PING, STATUS (cmd_sys.c)
 * and SHOT (cmd_shot.c); every other type is answered ERR UNSUPPORTED. Role rule (section 4.2): STATUS and SHOT need the
 * control role, PING any role; a command on the wrong role is ERR UNSUPPORTED (the plan names no better code).
 */
#ifndef MCP_CMD_H
#define MCP_CMD_H

#include <stddef.h>
#include <stdint.h>

#include "proto.h"
#include "session.h"

/* Frame type of SHOT (proto.h has no name for it yet). */
#define CMD_T_SHOT 0x20u

#define CMD_STRIP_BYTES 16384u /* buf_shot: one strip */

/* State shared by every session of the link. The glue (or the fake console) fills the first block. */
typedef struct CmdCtx {
    uint32_t boot_count;   /* STATUS: from /3ds-mcp/link/epoch */
    uint32_t journal_line; /* STATUS: the journal's current line (journal_current_line) */
    uint32_t sys_floor;    /* bytes; the SYSTEM-memory floor in force (PLAN 2.4) */
    uint32_t link_start_ms; /* plat_now_ms() when the link started: STATUS uptime */
    uint16_t state_flags;  /* HELLO_R / STATUS flags except bit 0 (paired), which the session sets */
    uint16_t last_error;   /* the last ERR code sent on any session; STATUS reports it */
    uint8_t strip[CMD_STRIP_BYTES];
} CmdCtx;

void cmd_init(CmdCtx *c, uint32_t boot_count, uint32_t journal_line, uint32_t sys_floor, uint32_t link_start_ms);

/* Answer one authenticated frame (never HELLO, AUTH, PAIR_*, BYE or DATA: the session handles those). Returns 0 to keep
 * the connection, 1 to close it. A failed send is a close. */
int cmd_dispatch(Session *s, const ProtoHeader *h, const uint8_t *payload);

/* STATUS reply layout (PROTOCOL.md section 8 names the fields and their order; this build carries the ones that exist,
 * little-endian, 72 bytes). A later slice that adds a field must say where in this table it goes.
 *   0 u16 fork build   2 u8 Luma major   3 u8 Luma minor   4 [4] Luma commit   8 u32 link uptime s
 *  12 u32 console clock s (since 2000)   16 u64 tick counter   24 u16 state flags   26 u32 boot count
 *  30 u32 journal line   34 u32 free SYSTEM   38 u32 free BASE   42 u32 free APPLICATION (all saturate at 2^32-1)
 *  46 u32 floor   50 u8 job (0 none)   51 u64 job bytes done   59 u64 job bytes total   67 u16 seconds in the SD/AM call
 *  69 u8 random source (0 PS, 1 fallback)   70 u16 last error code */
#define CMD_STATUS_LEN 72u

int cmd_ping(Session *s, const ProtoHeader *h, const uint8_t *payload);
int cmd_status(Session *s, const ProtoHeader *h, const uint8_t *payload);
int cmd_shot(Session *s, const ProtoHeader *h, const uint8_t *payload);

#endif
