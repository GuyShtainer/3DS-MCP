/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the frame hash ring and the touch log (ABI 1.3, KIT-PLAN 2.K9c). Pure C11: no libctru header.
   The entry arrays are the app's own named .bss arrays (`mcpprobe_frame_ring`, `mcpprobe_touch_ring`, ../ctr/), handed over
   through mcpprobe_params; a reader on the emulator side finds them by their ELF symbols. Everything here is written by the app
   thread (scan, hash, frame end) and read by the probe thread (the dump, cmds 10 and 11). */
#ifndef MCPPROBE_FRING_H
#define MCPPROBE_FRING_H

#include <stddef.h>
#include <stdint.h>

#define MCPPROBE_FR_ENTRY_BYTES 40u
#define MCPPROBE_TR_ENTRY_BYTES 12u
#define MCPPROBE_FR_SLOTS 6u          /* slots 0 to 3 the app's buffers, 4 the top screen (left eye), 5 the bottom screen */
#define MCPPROBE_FR_SLOT_TOP 4u
#define MCPPROBE_FR_SLOT_BOTTOM 5u
#define MCPPROBE_FR_MIN_CAP 256u
#define MCPPROBE_FR_MAX_CAP 4096u
#define MCPPROBE_TR_MAX_CAP 4096u
#define MCPPROBE_ENTRY_BUSY 0xFFFFFFFFu /* a frame field of this value: the entry is being written */
#define MCPPROBE_NO_SCRIPT_FRAME 0xFFFFFFFFu
#define MCPPROBE_KEY_TOUCH (1u << 20)   /* libctru's KEY_TOUCH bit of hidKeysHeld */
#define MCPPROBE_TOUCH_UP 0xFFFFu       /* an up entry's raw x and y; "no mapped point" */

/* 40 B: frame (written last), tick_delta (saturating), script_frame, slot_mask (u16), gpu_mask (u16), six CRC-32s */
typedef struct {
	uint32_t frame;
	uint32_t tick_delta;
	uint32_t script_frame;
	uint16_t slot_mask, gpu_mask;
	uint32_t hash[MCPPROBE_FR_SLOTS];
} mcpprobe_fr_entry;

/* 12 B: frame (written last), the raw touch point, the app's own mapped point */
typedef struct {
	uint32_t frame;
	uint16_t rx, ry, mx, my;
} mcpprobe_tr_entry;

/* The dump (the payload of cmd 10's and cmd 11's answer): this 64-byte header, then `count` entries oldest first, the entry with
   index h0 - count first. */
#define MCPPROBE_DUMP_HDR_BYTES 64u
#define MCPPROBE_DUMP_VERSION 1u
/* 0 "MCDF" (frames) or "MCDT" (touches), 4 version, 8 entry_bytes, 0xC count, 0x10 h0 (the total before the copy), 0x14 h1 (the
   total after it), 0x18 cap (0: this build has none), 0x1C CRC-32 of the entries, 0x20 hash_flags, 0x24 hash_ticks_max, 0x28
   hash_ticks_sum (u64), 0x30 hash_frames, 0x34 tick_hz, 0x38 script_first_tick (u64) */

_Static_assert(sizeof(mcpprobe_fr_entry) == MCPPROBE_FR_ENTRY_BYTES, "frame ring entry is 40 bytes");
_Static_assert(sizeof(mcpprobe_tr_entry) == MCPPROBE_TR_ENTRY_BYTES, "touch log entry is 12 bytes");

/* the core's private state of the ring and the log (app thread, except `screens_on` which the probe thread sets) */
typedef struct {
	mcpprobe_fr_entry *fr;
	uint32_t fr_cap;       /* a power of two, 256 to 4096; 0: no ring */
	mcpprobe_tr_entry *tr;
	uint32_t tr_cap;       /* a power of two; 0: no log */
	uint32_t fr_total, tr_total;
	uint32_t scan_count;   /* the hidScanInput calls since start */
	uint32_t screens_on;   /* cmd 12 */
	uint32_t frozen;       /* the ring is frozen at a script's end */
	/* what the app hashed since the last frame end */
	uint32_t slot_mask, gpu_mask;
	uint32_t hash[MCPPROBE_FR_SLOTS];
	uint64_t hash_ticks;
	/* the touch log's edge detector */
	uint32_t touch_prev;
	uint32_t touch_last;   /* the touch log index of this frame's down entry + 1 (0: none), for mcpprobe_core_touch_mapped */
	uint32_t touch_last_frame;
} mcpprobe_fring;

#endif
