/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the ABI 1.1 counters (KIT-PLAN 2.K9a), the pure part. Pure C11 + <stdint.h>/<string.h>: no libctru
   header. The libctru reads (memory regions, ndsp buffers, citro3d, the idle threads) are in ../ctr/mcpprobe_v2_ctr.c and
   call these setters. Every setter sets its group's bit of v2_present; a group nobody set stays absent (bit 0). Any thread
   may call any of them. */
#ifndef MCPPROBE_V2_H
#define MCPPROBE_V2_H

#include "mcpprobe_core.h"

/* Idle. Each idle thread keeps one mcpprobe_idle_acc and loops: mcpprobe_v2_idle_note(c, core, &acc, now, gap_max,
   flush_ticks). While the run flag is set and the probe is not suspended it adds now - acc.last to a running total when the gap
   is at most gap_max ticks (a longer gap means the thread was preempted, so that time was not idle), and stores the total to
   idle_ticks[core] (one writer per slot: a plain store, no read-modify-write on the shared line) every flush_ticks. A new
   idle_gen (an idle start) makes it drop its total first, so a restart cannot be topped up by a stale gap. */
typedef struct {
	uint64_t last, total, flushed;
	uint32_t gen;
} mcpprobe_idle_acc;
void mcpprobe_v2_idle_acc_init(mcpprobe_core *c, mcpprobe_idle_acc *a, uint64_t now);
void mcpprobe_v2_idle_note(mcpprobe_core *c, int core, mcpprobe_idle_acc *a, uint64_t now, uint64_t gap_max, uint64_t flush_ticks);
/* Store the local total now (a thread that finds the counting stopped calls it, so the frozen counts are exact). */
void mcpprobe_v2_idle_flush(mcpprobe_core *c, int core, mcpprobe_idle_acc *a);
/* Start counting: zero idle_ticks and idle_until_ticks, idle_since_ticks = ticks since the probe started (so one read gives the
   window: pub uptime minus this), new generation, run flag 1. Stop: run flag 0 (the counts stay readable) and, when it was
   running, idle_until_ticks = now_ticks since the probe started (ABI 1.2: the window's end, 0 while counting; a second stop
   does not move it). */
void mcpprobe_v2_idle_begin(mcpprobe_core *c, uint64_t now_ticks);
void mcpprobe_v2_idle_end(mcpprobe_core *c, uint64_t now_ticks);
int mcpprobe_v2_idle_running(const mcpprobe_core *c);
/* 1 while an idle thread should spin: the run flag is set and the app is not suspended or asleep. */
int mcpprobe_v2_idle_active(const mcpprobe_core *c);
/* Marks the idle group present and counts one more idle thread (the ctr layer calls it for each thread it creates). */
void mcpprobe_v2_idle_present(mcpprobe_core *c);

/* Memory: linear and VRAM free bytes and the heap in use now (raises heap_high_water); the first sample also reads the
   three regions. */
void mcpprobe_v2_mem(mcpprobe_core *c, uint32_t linear_free, uint32_t vram_free, uint32_t heap_used);
/* Reads the three regions' free bytes through mcpprobe_params.mem_regions. The probe thread only, and never on a period:
   reading them over and over crashed a console (a race in the kernel's free lists). */
void mcpprobe_v2_mem_ask(mcpprobe_core *c);

/* 1 when a memory sample is due: the probe is up (0 whenever init failed or never ran) and either no sample was taken yet or
   `every` frames passed since the last one; it records the frame count it answered 1 at. Never dereferences a missing mailbox. */
int mcpprobe_v2_mem_due(mcpprobe_core *c, uint32_t every);

/* Sound. queue: a buffer is about to be queued on channel chn with pending_before buffers (queued or playing) still there;
   ndsp_check: the frame-end look at a channel. Only a streaming channel counts (one that has had a buffer queued while
   another was pending; a one-shot effect channel never does, S8). A streaming channel with none pending at the check is "dry"
   (counted once until it is refilled); a buffer queued onto it with none pending is "late" (it arrives after the gap began). */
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
/* Any thread, repeatedly: counts the guarded call as a hang once it has run hang_ms (never while the app is suspended or
   asleep: the console sleeping inside the call is not a hang). Returns 1 when it counted one now. */
int mcpprobe_v2_gpu_watch(mcpprobe_core *c, uint64_t now_ticks, uint32_t hang_ms);

/* Clock record: mode 0 = 268 MHz, 1 = 804 MHz; the L2 cache; core 2 claimed. */
void mcpprobe_v2_clock(mcpprobe_core *c, int mode, int l2_on, int core2_claimed);
/* Steps and self-tests. The name is cut to 31 characters and printable ASCII. step_seq is odd while the name is being written
   and even when it is whole (a reader retries on an odd value or a change); one thread at a time should call the step setter. */
void mcpprobe_v2_step(mcpprobe_core *c, const char *name);
void mcpprobe_v2_selftest(mcpprobe_core *c, int i, int ok); /* i in 0..31, else ignored; 1 pass, 2 fail */

/* reset request: gpu_us_max and heap_high_water are NOT touched (a reset moves frame_us_max and max_epoch only); the ndsp peak
   max is zeroed, and the ndsp channels' history (seen, streaming, dry) is forgotten. */
void mcpprobe_v2_reset(mcpprobe_core *c);

#endif
