/* SPDX-License-Identifier: GPL-3.0-or-later
 * S1-1: the send levers (PLAN 5.2, "The send levers") and the timing record (PLAN 5.2, "The timing record").
 *
 * Levers: one bit each, held in RAM until the reboot. A release build takes MCP_SHOT_LEVERS (default 0 until H1c-2
 * picks); a debug build changes them with SELFTEST 7.
 *   s1 64 KB DATA frames, payload sent from the arena with no copy into tx_buf (header and payload as separate sends)
 *   s2 no poll before a send (the plat layer polls only after a would-block; session_send_judge decides)
 *   s3 TCP_NODELAY on each link socket     s4 SO_SNDBUF of 64 KB on each link socket
 *
 * Timing record (MCP_SELFTEST_TIMING builds only, T5b; release builds compile every st_* call to nothing): the ticks of one SHOT
 * split over the phases, one phase at a time: st_mark(p) adds the ticks since the last mark to phase p, so the phases
 * sum to the total exactly. A ring of 64 per-frame records serves a burst. mcp_net writes nothing to the SD.
 *
 * SELFTEST 6 payload (st_serialize), little-endian:
 *   record, 72 bytes (version 2; version 1 is the same up to byte 67, 68 bytes):
 *     0 u8 version (2)   1 u8 mode (0 whole, 1 split, 2 strip, 255 no shot yet)   2 u8 lever mask   3 u8 screens
 *     4 u32 total ticks   8 arena   12 copy   16 convert   20 encode   24 hash   28 send   (u32 ticks each)
 *     32 u32 send calls   36 u32 largest bytes of one call   40 u32 passes that moved nothing   44 u32 ms slept
 *     48 u32 longest single send call, ticks   52 u32 bytes sent   56 i32 TCP_NODELAY code   60 i32 SO_SNDBUF code
 *     64 u32 held_at_take (bytes held in all arenas right after the shot took its own)
 *     68 u32 split_gap ticks (group 0's capture to the last group's capture; 0 unless split)
 *   Mode 1 "split" covers pair and single; the Mac tells them apart by how many SHOT headers carry a non-zero tick.
 *   then u16 n (ring entries, at most 64), u16 0, then n entries of 28 bytes, oldest first:
 *     u32 seq (bit 31: the capture was torn)   u32 bytes   u32 capture   convert   encode   hash   send (ticks)
 */
#ifndef MCP_SHOT_TIMING_H
#define MCP_SHOT_TIMING_H

#include <stddef.h>
#include <stdint.h>

#ifndef MCP_SHOT_LEVERS /* build.sh may pass -DMCP_SHOT_LEVERS=<mask>u */
#define MCP_SHOT_LEVERS 0u
#endif

#define LEVER_S1 1u
#define LEVER_S2 2u
#define LEVER_S3 4u
#define LEVER_S4 8u
#define LEVER_MASK 15u

/* Option numbers as the soc and minisoc take them (libctru soc: SOL_SOCKET 0xFFFF, SO_SNDBUF 0x1001, IPPROTO_TCP 6,
 * TCP_NODELAY 1). The glue hands them straight to socSetsockoptCode. */
#define NET_LVL_SOCKET 0xFFFF
#define NET_OPT_SNDBUF 0x1001
#define NET_LVL_TCP 6
#define NET_OPT_NODELAY 1
#define NET_SNDBUF_BYTES 65536

#define ST_RING 64u
#define ST_REC_LEN 72u
#define ST_ENT_LEN 28u
#define ST_SER_MAX (ST_REC_LEN + 4u + ST_RING * ST_ENT_LEN)
#define ST_TORN 0x80000000u

typedef enum { ST_ARENA = 0, ST_COPY, ST_CONVERT, ST_ENCODE, ST_HASH, ST_SEND, ST_PHASES } StPhase;

uint8_t shot_levers(void);
void shot_levers_set(uint8_t mask); /* ignores bits above LEVER_MASK */

#ifdef MCP_SELFTEST_TIMING
extern const char mcp_tag_selftest_timing[]; /* T5b's tag (PLAN 3.5), read by st_serialize */
void st_begin(unsigned screens);       /* reset the record and start the clock */
void st_mode(uint8_t mode);            /* ShotMode of this shot */
void st_mark(StPhase p);
void st_add(StPhase p, uint64_t ticks); /* add a measured span to a phase (and to the total); the clock is not touched */
void st_end(uint64_t bytes_sent);      /* stop recording */
int st_recording(void);
void st_send_call(uint32_t ticks, size_t n);
void st_idle(uint32_t slept_ms);
void st_gap(uint32_t ticks);           /* split_gap of this shot */
void st_held(uint32_t bytes);          /* bytes held in all arenas right after the shot took its own (held_at_take) */
void st_opt(unsigned which, int32_t code); /* 0 TCP_NODELAY, 1 SO_SNDBUF */
void st_ring_clear(void);
/* Add a frame's entry (st_ring_add then adds the send side by seq). */
void st_ring_push(uint32_t seq, uint32_t bytes, uint32_t capture, uint32_t convert, uint32_t encode, int torn);
void st_ring_add(uint32_t seq, uint32_t hash, uint32_t send); /* adds to the entry named seq if still in the ring */
size_t st_serialize(uint8_t *out, size_t cap); /* bytes written, 0 when cap is too small */
uint32_t st_total(void);
uint32_t st_phase(StPhase p);
uint32_t st_ring_count(void);
#else
static inline void st_begin(unsigned screens) { (void)screens; }
static inline void st_mode(uint8_t mode) { (void)mode; }
static inline void st_mark(StPhase p) { (void)p; }
static inline void st_add(StPhase p, uint64_t ticks) { (void)p; (void)ticks; }
static inline void st_end(uint64_t bytes_sent) { (void)bytes_sent; }
static inline int st_recording(void) { return 0; }
static inline void st_send_call(uint32_t ticks, size_t n) { (void)ticks; (void)n; }
static inline void st_idle(uint32_t slept_ms) { (void)slept_ms; }
static inline void st_gap(uint32_t ticks) { (void)ticks; }
static inline void st_held(uint32_t bytes) { (void)bytes; }
static inline void st_opt(unsigned which, int32_t code) { (void)which; (void)code; }
static inline void st_ring_clear(void) {}
static inline void st_ring_push(uint32_t seq, uint32_t bytes, uint32_t capture, uint32_t convert, uint32_t encode, int torn)
{
    (void)seq; (void)bytes; (void)capture; (void)convert; (void)encode; (void)torn;
}
static inline void st_ring_add(uint32_t seq, uint32_t hash, uint32_t send) { (void)seq; (void)hash; (void)send; }
#endif

#endif
