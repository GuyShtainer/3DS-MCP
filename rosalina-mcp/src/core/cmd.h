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
    LinkState link;        /* roles, the pairing code and the QUIET / KEEP_AWAKE / NET_RELEASE timers (session.h) */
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

/* cmd_link.c (M1b-1): control commands that are plat.h calls plus a timer in LinkState. All need the control role (a
 * session of another role gets ERR UNSUPPORTED, as STATUS and SHOT do). A payload of the wrong length is BAD_FRAME and
 * the connection closes. */
#define CMD_T_ARM 0x12u
#define CMD_T_DISARM 0x13u
#define CMD_T_QUIET 0x14u
#define CMD_T_KEEP_AWAKE 0x15u
#define CMD_T_NET_RELEASE 0x18u
/* ARM / DISARM / NET_RELEASE are S commands: the payload starts with the 16-byte op_id (PROTOCOL.md 4.1). This slice
 * only skips it; the op id check, the journal line and the pending list are M1b-2's (cmd_s_prelude is where they go).
 *   ARM payload: op_id(16), u8 bits (1 input, 2 debugger). DISARM the same.
 *   reply of both (10 bytes): for input then debugger: u8 state (0 not asked, 1 started / stopped, 2 already on / not ours,
 *   3 failed), i32 LE code (0 unless state 3). ERR UNSUPPORTED when the build has no arming (plat_arm: PLAT_E_NOSYS).
 *   QUIET: u32 ms (0 ends). KEEP_AWAKE: u16 minutes, 0 to 30 (over 30: ERR TOO_BIG). NET_RELEASE: op_id(16), u16 minutes
 *   1 to 60 (0: BAD_FRAME; over 60: TOO_BIG); OK, then disarm, then plat_net_release; the connection closes. */
#define CMD_ARM_REPLY_LEN 10u
int cmd_arm(Session *s, const ProtoHeader *h, const uint8_t *payload, int disarm);
int cmd_quiet(Session *s, const ProtoHeader *h, const uint8_t *payload);
int cmd_keep_awake(Session *s, const ProtoHeader *h, const uint8_t *payload);
int cmd_net_release(Session *s, const ProtoHeader *h, const uint8_t *payload);

#endif
