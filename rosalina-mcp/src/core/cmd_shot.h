/* SPDX-License-Identifier: GPL-3.0-or-later
 * SHOT (PROTOCOL.md sections 4 and 9; PLAN 2.4, 5.1, 5.2) and its pure parts, exposed for the host tests.
 *
 * Request (4 bytes): screens (1 top, 2 bottom, 3 both, +4 right eye), format (0 raw; 1 jpeg is UNSUPPORTED until M8a),
 * quality (0..3, ignored for raw), scale (1 or 2, ignored for raw). Frame flag bit 0 asks for a hashed END.
 * Reply: OK with one 21-byte image header per screen (order top left, bottom, top right), then DATA frames of at most
 * 16 KB carrying the screens' bytes one after the other, then END (u64 total, flag bit 0: SHA-256 of the DATA bytes
 * follows; flag bit 1: a screen read after the headers were sent was still torn, see below).
 */
#ifndef MCP_CMD_SHOT_H
#define MCP_CMD_SHOT_H

#include <stddef.h>
#include <stdint.h>

#include "plat.h"

/* The ranges a framebuffer may lie in (libctru os.h:60-72 OS_VRAM_PADDR/SIZE, OS_FCRAM_PADDR/SIZE; the glue build asserts
 * these equal libctru's). */
#define SHOT_VRAM_PA 0x18000000u
#define SHOT_VRAM_SIZE 0x00600000u
#define SHOT_FCRAM_PA 0x20000000u
#define SHOT_FCRAM_SIZE 0x10000000u

#define SHOT_PIXELS 240u            /* pixels per stored line */
#define SHOT_STRIP_BYTES 16384u     /* one kernel copy at most (PLAN 5.1) */
#define SHOT_MAX_STRIDE 16384u      /* a stride above this is not a framebuffer */
#define SHOT_MAX_SCREEN_BYTES 0x200000u /* stride x lines above this is refused (the real worst case is 768,000) */
#define SHOT_TRIES 3u               /* one copy and up to two more (PLAN 5.1 "Tearing") */

#define SHOT_HDR_LEN 21u
#define SHOT_F_TORN 0x01u
#define SHOT_F_3D 0x02u
#define SHOT_F_HALF 0x04u
#define SHOT_F_STRIP 0x08u
#define SHOT_F_SPLIT 0x10u

#define SHOT_END_HASH 0x0001u /* END flag bit 0 */
#define SHOT_END_LATE_TORN 0x0002u /* END flag bit 1 (this build's addition, see cmd_shot.c) */

typedef enum { SHOT_WHOLE = 0, SHOT_SPLIT = 1, SHOT_STRIP = 2 } ShotMode;

typedef struct {
    uint8_t screen; /* 0 top left, 1 bottom, 2 top right */
    uint8_t format;
    uint16_t pixels; /* per stored line: 240 */
    uint16_t lines;  /* stored lines: 400, 320 or 800 */
    uint16_t stride; /* bytes between stored lines */
    uint8_t flags;
    uint32_t bytes;  /* stride x lines */
    uint64_t tick;
} ShotHdr;

typedef struct {
    ShotHdr hdr;       /* flags here: only SHOT_F_3D */
    uint32_t addr;     /* physical address of the active buffer */
    PlatFbRegs regs;   /* the set this geometry came from */
} ShotGeom;

/* 1 when [pa, pa + len) lies wholly inside VRAM or wholly inside FCRAM (len > 0; no wrap-around). */
int shot_range_ok(uint64_t pa, uint64_t len);

/* Geometry of screen (0..2) from its register set, never from a table: format = low three bits, stored lines = 400, 320
 * or 800 (the 800 wide mode is the top screen with neither bit 5 nor bit 6 of the format register set), bytes = stride x
 * lines, and the address of the buffer the SELECT register of that screen names (bit 0: address 2, else address 1).
 * Returns 0, or MCP_E_BAD_FB for a format above 4, a stride under 240 x bytes-per-pixel or over SHOT_MAX_STRIDE, a size
 * over SHOT_MAX_SCREEN_BYTES, or a buffer that is not wholly inside VRAM or FCRAM. Nothing is read from memory. */
int shot_geom(unsigned screen, const PlatFbRegs *r, ShotGeom *g);

/* The arena choice as a pure function of "free bytes, floor, menu open" (PLAN 2.4). WHOLE: one arena for every screen
 * asked for (total bytes); SPLIT: one arena for the largest group, one group at a time; STRIP: no arena. An arena is
 * taken only when free - bytes stays at or above floor, and never while the menu is open. best caps the answer (after a
 * refused arena the caller asks again with the next mode). */
ShotMode shot_choose(uint64_t free_bytes, uint64_t floor_bytes, int menu_open, uint64_t total, uint64_t largest,
                     ShotMode best);

/* The same ladder with the two eyes as one group (S1-2, PLAN 2.4 rev4). WHOLE: every screen in one take. PAIR: the arena
 * holds the left and right eye together (pair_largest = the larger of that pair and the other screen; 0 = there is no pair
 * to take, or it is no smaller than WHOLE), so the stereo pair is one instant. SINGLE: one screen at a time (largest = the
 * biggest one). STRIP: no arena. best is the first rung the caller may still use (after a refused arena, the next one). */
typedef enum { SHOT_RUNG_WHOLE = 0, SHOT_RUNG_PAIR = 1, SHOT_RUNG_SINGLE = 2, SHOT_RUNG_STRIP = 3 } ShotRung;
ShotRung shot_choose_rung(uint64_t free_bytes, uint64_t floor_bytes, int menu_open, uint64_t total, uint64_t pair_largest,
                          uint64_t largest, ShotRung best);

/* The order and the groups of a split shot (S1-2). g[0..n) are the screens in ascending id (top 0, bottom 1, right 2). They
 * are reordered in place to capture order: three screens go left, right, bottom; two go the smaller first (a tie keeps
 * the order given); one stays. gsz[] gets the screens per group and the return value is the number of groups: with pair
 * set and three screens the eyes are one group of two, then the bottom; otherwise every screen is its own group. The
 * headers then come in this order (PROTOCOL.md v3.6: in split any order, no screen twice; whole and strip ascend). */
unsigned shot_split_layout(ShotGeom *g, unsigned n, int pair, uint8_t gsz[3]);

int shot_hdr_encode(uint8_t out[SHOT_HDR_LEN], const ShotHdr *h);
int shot_hdr_decode(const uint8_t in[SHOT_HDR_LEN], ShotHdr *h);

#endif
