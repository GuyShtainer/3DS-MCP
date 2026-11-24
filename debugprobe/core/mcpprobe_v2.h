/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the ABI 1.1 counters (KIT-PLAN 2.K9a), the pure part. Pure C11 + <stdint.h>/<string.h>: no libctru
   header. The libctru reads (memory regions, ndsp buffers, citro3d, the idle threads) are in ../ctr/mcpprobe_v2_ctr.c and
   call these setters. Every setter sets its group's bit of v2_present; a group nobody set stays absent (bit 0). Any thread
   may call any of them. */
#ifndef MCPPROBE_V2_H
#define MCPPROBE_V2_H

#include "mcpprobe_core.h"

/* Idle. A thread's loop: last = mcpprobe_v2_idle_note(c, core, last, now, gap_max). It adds now - last to idle_ticks[core]
   when the run flag is set and the gap is at most gap_max ticks (a longer gap means the thread was preempted, so that time
   was not idle); returns now. */
uint64_t mcpprobe_v2_idle_note(mcpprobe_core *c, int core, uint64_t last, uint64_t now, uint64_t gap_max);
/* Start counting: zero idle_ticks, idle_since_ticks = now, run flag 1. Stop: run flag 0 (the counts stay readable). */
void mcpprobe_v2_idle_begin(mcpprobe_core *c, uint64_t now_ticks);
void mcpprobe_v2_idle_end(mcpprobe_core *c);
int mcpprobe_v2_idle_running(const mcpprobe_core *c);
/* Marks the idle group present (the ctr layer calls it once an idle thread exists). */
void mcpprobe_v2_idle_present(mcpprobe_core *c);
/* The idle share of a window in permille (0..1000): idle_ticks * 1000 / (now - since); 0 for an empty or backwards window. */
uint32_t mcpprobe_v2_idle_permille(uint64_t idle_ticks, uint64_t since_ticks, uint64_t now_ticks);

/* Memory: the three regions, linear and VRAM free bytes, and the heap in use now (raises heap_high_water). */
void mcpprobe_v2_mem(mcpprobe_core *c, uint32_t app_free, uint32_t sys_free, uint32_t base_free, uint32_t linear_free,
                     uint32_t vram_free, uint32_t heap_used);

/* 1 when a memory sample is due: the probe is up (0 whenever init failed or never ran) and either no sample was taken yet or
   `every` frames passed since the last one; it records the frame count it answered 1 at. Never dereferences a missing mailbox. */
int mcpprobe_v2_mem_due(mcpprobe_core *c, uint32_t every);

/* Sound. queue_note: a buffer is about to be queued on channel chn while pending buffers (queued or playing) remain;
   ndsp_check: the frame-end look at a channel with pending buffers. A channel that had a buffer and has none pending at the
   check is "dry" (counted once until it is refilled); a buffer queued onto a channel with none pending that had one before
   is "late" (it arrives after the gap began). */
void mcpprobe_v2_ndsp_queue(mcpprobe_core *c, int chn, uint32_t pending_before);
void mcpprobe_v2_ndsp_check(mcpprobe_core *c, int chn, uint32_t pending);
void mcpprobe_v2_ndsp_peak(mcpprobe_core *c, uint32_t level); /* clamps to 0xFFFF; last, and max since a reset */

/* GPU: processing time of the last frame in microseconds (marks the group), and the hang watch. */
void mcpprobe_v2_gpu_time(mcpprobe_core *c, uint32_t us);
void mcpprobe_v2_gpu_begin(mcpprobe_core *c, uint64_t now_ticks);
void mcpprobe_v2_gpu_end(mcpprobe_core *c);
/* Runs call(ctx) between gpu_begin and gpu_end and returns its result. The ctr layer wraps C3D_FrameBegin with it (review B2:
   citro3d waits for the previous frame in C3D_FrameBegin, never in C3D_FrameEnd). now() reads the system tick. */
int mcpprobe_v2_guarded(mcpprobe_core *c, int (*call)(void *ctx), void *ctx, uint64_t (*now)(void));
/* Any thread, repeatedly: counts the guarded call as a hang once it has run hang_ms. Returns 1 when it counted one now. */
int mcpprobe_v2_gpu_watch(mcpprobe_core *c, uint64_t now_ticks, uint32_t hang_ms);

/* Clock record: mode 0 = 268 MHz, 1 = 804 MHz; the L2 cache; core 2 claimed. */
void mcpprobe_v2_clock(mcpprobe_core *c, int mode, int l2_on, int core2_claimed);
/* Steps and self-tests. The name is cut to 31 characters and printable ASCII; the seq is bumped after the name is written. */
void mcpprobe_v2_step(mcpprobe_core *c, const char *name);
void mcpprobe_v2_selftest(mcpprobe_core *c, int i, int ok); /* i in 0..31, else ignored; 1 pass, 2 fail */

/* reset request: gpu_us_max, heap_high_water... are NOT touched (a reset moves frame_us_max and max_epoch only);
   the ndsp peak max is. */
void mcpprobe_v2_reset(mcpprobe_core *c);

#endif
