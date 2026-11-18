/* SPDX-License-Identifier: GPL-3.0-or-later
 * The frame of PROTOCOL.md section 2 (frame version 3): encode, decode, the sequence rule and the tag.
 * Pure C: <stdint.h>, <stddef.h>, <string.h> and hmac.c only; no heap, no I/O, no clock.
 *
 *   0  2  magic 'M' '3'      4  4  seq       12  2  flags
 *   2  1  version 3          8  4  len       14  2  reserved, 0
 *   3  1  type              16  len payload  16+len  8  tag (when present)
 *
 * tag = first 8 bytes of HMAC-SHA256(session key, dir || header(16) || payload). dir is one byte that is not
 * sent: 0x4D when the Mac made the frame, 0x43 when the console did. A frame has a tag when the session is
 * authenticated and its type is not DATA. Whether the session is authenticated is the caller's state: pass the
 * session key (32 bytes) once auth has finished, NULL before.
 */
#ifndef MCP_PROTO_H
#define MCP_PROTO_H

#include <stddef.h>
#include <stdint.h>

#define PROTO_VERSION 3u
#define PROTO_HEADER_LEN 16u
#define PROTO_TAG_LEN 8u
#define PROTO_KEY_LEN 32u
#define PROTO_MAX_LEN_BULK 65536u /* DATA and FRAME */
#define PROTO_MAX_LEN_CMD 4096u   /* every other type */
#define PROTO_MAX_FRAME (PROTO_HEADER_LEN + PROTO_MAX_LEN_BULK + PROTO_TAG_LEN)

#define PROTO_DIR_MAC 0x4Du
#define PROTO_DIR_CONSOLE 0x43u

/* Frame types (PROTOCOL.md section 4). The codec does not reject an unknown type: it applies the 4,096 cap and
 * leaves the UNSUPPORTED answer to the command layer. */
enum {
    PT_HELLO = 0x01, PT_HELLO_R = 0x02, PT_PAIR_BEGIN = 0x03, PT_PAIR_R = 0x04, PT_PAIR_FINISH = 0x05,
    PT_PAIR_OK = 0x06, PT_AUTH = 0x07, PT_AUTH_R = 0x08, PT_PING = 0x10, PT_STATUS = 0x11,
    PT_FRAME = 0x2B, PT_DATA = 0x70, PT_END = 0x71, PT_ABORT = 0x72, PT_PROGRESS = 0x73,
    PT_BYE = 0x7D, PT_OK = 0x7E, PT_ERR = 0x7F
};

typedef enum {
    PROTO_OK = 0,
    PROTO_NEED_MORE = 1,   /* not an error: *consumed says how many bytes the whole frame needs */
    PROTO_E_ARG = -1,      /* NULL pointer, bad dir byte, or a payload pointer missing for len > 0 */
    PROTO_E_MAGIC = -2,
    PROTO_E_VERSION = -3,
    PROTO_E_LEN = -4,      /* over the cap for the type */
    PROTO_E_RESERVED = -5, /* reserved bytes not 0 */
    PROTO_E_TAG = -6,
    PROTO_E_SEQ = -7,      /* not the next number, or the 32-bit counter is used up */
    PROTO_E_SPACE = -8     /* output buffer too small */
} ProtoStatus;

typedef struct {
    uint8_t type;
    uint32_t seq;
    uint32_t len;
    uint16_t flags;
} ProtoHeader;

/* The next sequence number one side of a connection expects (or sends). A 64-bit counter so that the 2^32nd
 * frame is refused instead of wrapping to 0. */
typedef struct {
    uint64_t next;
} ProtoSeq;

void proto_seq_init(ProtoSeq *s);

/* Accept seq when it is the next number: advance and return PROTO_OK. Otherwise PROTO_E_SEQ, state unchanged. */
int proto_seq_take(ProtoSeq *s, uint32_t seq);

/* The payload cap for a type: 65,536 for DATA and FRAME, 4,096 for all others. */
uint32_t proto_max_len(uint8_t type);

/* 1 when a frame of this type carries a tag in a session that is (authed != 0) authenticated. */
int proto_has_tag(uint8_t type, int authed);

/* Bytes of a whole frame, or 0 when h is NULL or h->len is over the cap. */
size_t proto_frame_size(const ProtoHeader *h, int authed);

/* Header to 16 bytes / 16 bytes to header. Decode checks magic, version, reserved and the length cap. Returns a
 * ProtoStatus (PROTO_OK or an error). */
int proto_header_encode(uint8_t out[PROTO_HEADER_LEN], const ProtoHeader *h);
int proto_header_decode(const uint8_t in[PROTO_HEADER_LEN], ProtoHeader *h);

/* The 8-byte tag over dir || header || payload. dir must be PROTO_DIR_MAC or PROTO_DIR_CONSOLE. */
int proto_tag(const uint8_t key[PROTO_KEY_LEN], uint8_t dir, const uint8_t header[PROTO_HEADER_LEN],
              const uint8_t *payload, size_t len, uint8_t out[PROTO_TAG_LEN]);

/* Build one frame in out (cap bytes). The sequence number comes from tx and advances only on success.
 * dir = the side that makes this frame. key = session key, or NULL before auth finished. h->seq is ignored
 * (tx decides); h->len is the payload length. *written gets the frame size. Returns a ProtoStatus. */
int proto_encode(uint8_t *out, size_t cap, size_t *written, uint8_t dir, const uint8_t *key, ProtoSeq *tx,
                 const ProtoHeader *h, const uint8_t *payload);

/* Parse one frame from the front of in (n bytes). sender_dir = the side that made it (the other side's byte).
 * key = session key, or NULL before auth finished. rx = the next sequence number expected from that sender;
 * it advances only on PROTO_OK. On PROTO_OK *h is set, *payload points into in, and *consumed is the frame size.
 * PROTO_NEED_MORE: *consumed is the size the whole frame needs (the header was already valid). Any error: the
 * connection must be closed; nothing is resynchronised. The order of checks: header fields, then the tag, then
 * the sequence. */
int proto_decode(const uint8_t *in, size_t n, uint8_t sender_dir, const uint8_t *key, ProtoSeq *rx,
                 ProtoHeader *h, const uint8_t **payload, size_t *consumed);

#endif
