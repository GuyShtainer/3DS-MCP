/* SPDX-License-Identifier: GPL-3.0-or-later
 * One connection of the link: HELLO, auth by key (PROTOCOL.md section 3), the frame loop, and the replies every command
 * layer uses. Pure C over plat.h (sockets, time, random, key), proto.c, hmac.c. One Session per connection, no heap.
 *
 * Driving it: session_init once, then session_pump whenever the network thread has time (it is non-blocking: it reads
 * what is waiting, answers every complete frame, and returns). 0 = keep the connection, 1 = close it (the caller closes
 * the socket and calls session_wipe).
 *
 * Before auth only HELLO, AUTH, BYE and the PAIR_* types (answered UNSUPPORTED: pairing by code is capability bit 2,
 * from M2) are accepted; any other type is BAD_FRAME and ends the connection. After auth every frame but DATA is tagged;
 * a DATA frame from the Mac is BAD_FRAME in this build (no upload exists yet).
 */
#ifndef MCP_SESSION_H
#define MCP_SESSION_H

#include <stddef.h>
#include <stdint.h>

#include "proto.h"

/* PROTOCOL.md section 5, the whole table. */
enum {
    MCP_E_BAD_FRAME = 1, MCP_E_BAD_AUTH = 2, MCP_E_NOT_PAIRED = 3, MCP_E_BUSY = 4, MCP_E_POLICY = 5,
    MCP_E_PERM_OFF = 6, MCP_E_NOT_FOUND = 7, MCP_E_EXISTS = 8, MCP_E_TOO_BIG = 9, MCP_E_LOW_MEMORY = 10,
    MCP_E_SYSTEM_TITLE = 11, MCP_E_RUNNING_TITLE = 12, MCP_E_BAD_CIA = 13, MCP_E_HASH_MISMATCH = 14, MCP_E_IO = 15,
    MCP_E_AM = 16, MCP_E_INERT = 17, MCP_E_UNSUPPORTED = 18, MCP_E_TORN = 19, MCP_E_JOURNAL = 20,
    MCP_E_BAD_OP_ID = 21, MCP_E_NOT_OWNED = 22, MCP_E_NO_TITLE_DB = 23, MCP_E_AM_BUSY = 24, MCP_E_BAD_MODULE = 25,
    MCP_E_PROTECTED = 26, MCP_E_NOT_EMPTY = 27, MCP_E_NO_SPACE = 28, MCP_E_BAD_FB = 29
};

/* Roles of AUTH (PROTOCOL.md section 1). */
#define MCP_ROLE_CONTROL 1u
#define MCP_ROLE_BULK 2u
#define MCP_ROLE_STREAM 3u

/* The build this core reports in HELLO_R and STATUS. Luma base: v13.4, commit b3282131 (rosalina-mcp/pins.env). */
#define MCP_BUILD_NUMBER 1u
#define MCP_LUMA_MAJOR 13u
#define MCP_LUMA_MINOR 4u
#define MCP_LUMA_COMMIT0 0xB3u
#define MCP_LUMA_COMMIT1 0x28u
#define MCP_LUMA_COMMIT2 0x21u
#define MCP_LUMA_COMMIT3 0x31u

/* Capability bits (PROTOCOL.md section 7) that this build sets: bit 0 hello, auth, ping, status; bit 1 raw shot. */
#define MCP_CAPS 0x00000003u

/* HELLO_R state flags (section 3.1). Bit 0 is set by the session itself from the key. */
#define MCP_SF_PAIRED 0x0001u

#define MCP_AUTH_TIMEOUT_MS 5000u  /* PROTOCOL.md section 1 */
#define MCP_IDLE_TIMEOUT_MS 60000u
#define MCP_SEND_STALL_MS 60000u   /* a peer that stopped reading */

#define SESSION_RX_CAP (PROTO_HEADER_LEN + PROTO_MAX_LEN_CMD + PROTO_TAG_LEN)
#define SESSION_DATA_CHUNK 16384u /* payload of one DATA frame the console sends (buf_shot, PLAN 2.3) */
#define SESSION_TX_CAP (PROTO_HEADER_LEN + SESSION_DATA_CHUNK + PROTO_TAG_LEN)

enum { SESS_NEW = 0, SESS_HELLO = 1, SESS_AUTHED = 2 };

struct CmdCtx;

typedef struct Session {
    int conn;
    int state;
    uint8_t role;
    int have_key; /* 1 once auth has finished: key is the session key and tags are on */
    ProtoSeq tx;
    ProtoSeq rx;
    uint8_t key[PROTO_KEY_LEN];
    uint8_t nc[16]; /* the console nonce of this connection's HELLO_R */
    uint32_t start_ms;
    uint32_t last_rx_ms;
    size_t rx_len;
    struct CmdCtx *cmd;
    uint8_t rx_buf[SESSION_RX_CAP];
    uint8_t tx_buf[SESSION_TX_CAP];
} Session;

/* Little-endian helpers shared by the command files. */
static inline void wr_u16(uint8_t *p, uint16_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
}
static inline void wr_u32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}
static inline void wr_u64(uint8_t *p, uint64_t v)
{
    wr_u32(p, (uint32_t)v);
    wr_u32(p + 4, (uint32_t)(v >> 32));
}
static inline uint16_t rd_u16(const uint8_t *p)
{
    return (uint16_t)((uint16_t)p[0] | (uint16_t)((uint16_t)p[1] << 8));
}
static inline uint32_t rd_u32(const uint8_t *p)
{
    return (uint32_t)rd_u16(p) | ((uint32_t)rd_u16(p + 2) << 16);
}
static inline uint64_t rd_u64(const uint8_t *p)
{
    return (uint64_t)rd_u32(p) | ((uint64_t)rd_u32(p + 4) << 32);
}

/* conn = the id plat_net_* uses; cmd = the command layer's context (may be shared by all sessions; not owned). */
void session_init(Session *s, int conn, struct CmdCtx *cmd);
/* Zero the key material. Call when the connection is closed. */
void session_wipe(Session *s);

/* Read what is waiting, answer every complete frame, apply the 5 s auth and 60 s idle limits. 0 keep, 1 close. */
int session_pump(Session *s);

/* Send one frame (tagged when auth has finished and the type is not DATA). 0, or a negative PLAT_E_* / ProtoStatus. */
int session_send(Session *s, uint8_t type, uint16_t flags, const uint8_t *payload, size_t len);
/* ERR: u16 code, u32 detail. OK: payload as given. Same returns. */
int session_err(Session *s, unsigned code, uint32_t detail);
int session_ok(Session *s, const uint8_t *payload, size_t len);

#endif
