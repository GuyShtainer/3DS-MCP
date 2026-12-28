/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe: compile-time settings (plan v3 8.3). Override with -D on the command line. The values an app was
   built with are published in the mailbox header (and in the hello answer), so the server never assumes them. */
#ifndef MCPPROBE_CFG_H
#define MCPPROBE_CFG_H

#ifndef MCPPROBE_POLL_MS
#define MCPPROBE_POLL_MS 250 /* 100-2000 */
#endif
#ifndef MCPPROBE_LOG_BYTES
#define MCPPROBE_LOG_BYTES 16384 /* power of two, 4096-65536 */
#endif
#ifndef MCPPROBE_FRAME_BYTES
#define MCPPROBE_FRAME_BYTES 288000 /* 0 (frames compiled out) or >= 153600, a multiple of 8 */
#endif
#ifndef MCPPROBE_CHUNK_BYTES
#define MCPPROBE_CHUNK_BYTES 16384 /* 4096-65536 */
#endif
#ifndef MCPPROBE_PRIO_OFFSET
#define MCPPROBE_PRIO_OFFSET 4 /* 1-16 */
#endif
#ifndef MCPPROBE_CORE
#define MCPPROBE_CORE (-2) /* -2, 0, 1 (1 only with an app CPU time limit) */
#endif
#ifndef MCPPROBE_PUB_MS
#define MCPPROBE_PUB_MS 2000 /* 500-10000 */
#endif
#ifndef MCPPROBE_JUMP_MS
#define MCPPROBE_JUMP_MS 1000 /* 200-10000 */
#endif
/* Not in the plan's table; internal bounds. */
#ifndef MCPPROBE_CHUNK_MS_MAX
#define MCPPROBE_CHUNK_MS_MAX 1000 /* join timeout of mcpprobe_exit = this + poll_ms */
#endif
/* ABI 1.1 (helper v2 counters). */
#ifndef MCPPROBE_IDLE
#define MCPPROBE_IDLE 1 /* 1 = mcpprobe_init creates the idle threads (cores 0, 1, 2 where allowed), mcpprobe_start() starts the counting; 0 = none */
#endif
#ifndef MCPPROBE_IDLE_STACK_BYTES
#define MCPPROBE_IDLE_STACK_BYTES 2048
#endif
#ifndef MCPPROBE_IDLE_GAP_TICKS
#define MCPPROBE_IDLE_GAP_TICKS 13400 /* a longer gap between two tick reads (about 50 us) means the thread was preempted */
#endif
#ifndef MCPPROBE_GPU_HANG_MS
#define MCPPROBE_GPU_HANG_MS 500 /* a guarded GPU call that has not returned in this long counts as a hang */
#endif
#ifndef MCPPROBE_MEM_EVERY
#define MCPPROBE_MEM_EVERY 30 /* the heap reads (linear, VRAM, mallinfo) run every this many frame ends; the three region reads do not */
#endif
#ifndef MCPPROBE_STDOUT
#define MCPPROBE_STDOUT 1 /* 1: mcpprobe_init sends stdout and stderr to the debugger (svcOutputDebugString, lines of 256 bytes at most) */
#endif
/* ABI 1.5 (lid, sleep and headset as the app sees them; cmd 14). */
#ifndef MCPPROBE_SENSES
#define MCPPROBE_SENSES 0 /* 1 = ctr/mcpprobe_sense_ctr.c compiles its wraps (the app's LDFLAGS then need the four --wrap flags named at its head); 0 = none, cmd 14 answers "unsupported" */
#endif
/* ABI 1.6 (a file as the app's microphone; cmd 15). */
#ifndef MCPPROBE_MIC_FEED_BYTES
#define MCPPROBE_MIC_FEED_BYTES 0 /* static bytes for the fed file, its header and one more (131072 holds 4 s); above 0, ctr/mcpprobe_feed_ctr.c compiles its wraps (the app's LDFLAGS then need the seven --wrap flags named at its head); 0 = none, cmd 15 answers "unsupported" */
#endif
/* ABI 1.7 (a picture as the app's camera; cmd 15). */
#ifndef MCPPROBE_CAM_FEED_BYTES
#define MCPPROBE_CAM_FEED_BYTES 0 /* static bytes for the fed picture's file and one more (192064 in the test app); above 0, ctr/mcpprobe_feed_ctr.c compiles its wraps (the app's LDFLAGS then need the ten --wrap flags named at its head); 0 = none, cmd 15 answers "unsupported" for it */
#endif
/* ABI 1.2 (helper v2 overrides and replay, KIT-PLAN 2.K9b). */
#ifndef MCPPROBE_OVERRIDE
#define MCPPROBE_OVERRIDE 1 /* 1 = the -Wl,--wrap overrides are compiled (the app's LDFLAGS then need every --wrap of INTEGRATION.md section 5b); 0 = none, cmds 8 and 9 answer "unsupported" */
#endif
#ifndef MCPPROBE_SCRIPT_FRAMES
#define MCPPROBE_SCRIPT_FRAMES 36000 /* the input script buffer holds this many frames (16 bytes each, in .bss); 0 = no script (1-36000) */
#endif
#ifndef MCPPROBE_REC_FRAMES
#define MCPPROBE_REC_FRAMES 3600 /* the recording buffer holds this many frames (16 bytes each, in .bss); 0 = no recording (1-36000) */
#endif
/* ABI 1.3 (the frame hash ring and the touch log, KIT-PLAN 2.K9c). */
#ifndef MCPPROBE_RING_FRAMES
#define MCPPROBE_RING_FRAMES 4096 /* frame ring entries (40 bytes each, a named .bss array mcpprobe_frame_ring); a power of two, 256-4096; 0 = no ring */
#endif
#ifndef MCPPROBE_TOUCH_ENTRIES
#define MCPPROBE_TOUCH_ENTRIES 1024 /* touch log entries (12 bytes each, mcpprobe_touch_ring); a power of two, 1-4096; 0 = no log */
#endif
/* ABI 1.4 (the sound tap, SOUND-WIFI-PLAN 3.4). */
#ifndef MCPPROBE_SND
#define MCPPROBE_SND 1 /* 1 = the sound tap is compiled in (an MCPPROBE build only); 0 = compiled out, cmd 13 answers "unsupported" (an app that calls ndspSetCapture itself) */
#endif
#ifndef MCPPROBE_SND_RING_FRAMES
#define MCPPROBE_SND_RING_FRAMES 16320 /* the capture ring, in stereo frames (4 bytes each, static .bss); a multiple of 160 (one DSP frame), 1600-65440 */
#endif
#ifndef MCPPROBE_SND_KEEP
#define MCPPROBE_SND_KEEP 16 /* the newest chunk files kept on the card, 4-64 */
#endif
#ifndef MCPPROBE_SND_DRAIN_MS
#define MCPPROBE_SND_DRAIN_MS 20 /* the drain thread's wake, 10-100 */
#endif
#ifndef MCPPROBE_STACK_BYTES
#define MCPPROBE_STACK_BYTES 16384
#endif

#if MCPPROBE_IDLE != 0 && MCPPROBE_IDLE != 1
#error "MCPPROBE_IDLE must be 0 or 1"
#endif
#if MCPPROBE_SENSES != 0 && MCPPROBE_SENSES != 1
#error "MCPPROBE_SENSES must be 0 or 1"
#endif
#if MCPPROBE_CAM_FEED_BYTES != 0 && (MCPPROBE_CAM_FEED_BYTES < 192033 || MCPPROBE_CAM_FEED_BYTES > 1048576)
#error "MCPPROBE_CAM_FEED_BYTES is 0 or at least 192033 (one 400x240 RGB565 frame, its header and one byte)"
#endif
#if MCPPROBE_MIC_FEED_BYTES != 0 && (MCPPROBE_MIC_FEED_BYTES < 64 || MCPPROBE_MIC_FEED_BYTES > 1048576)
#error "MCPPROBE_MIC_FEED_BYTES must be 0 or 64 to 1048576"
#endif
#if MCPPROBE_OVERRIDE != 0 && MCPPROBE_OVERRIDE != 1
#error "MCPPROBE_OVERRIDE must be 0 or 1"
#endif
#if MCPPROBE_SCRIPT_FRAMES < 0 || MCPPROBE_SCRIPT_FRAMES > 36000 || MCPPROBE_REC_FRAMES < 0 || MCPPROBE_REC_FRAMES > 36000
#error "MCPPROBE_SCRIPT_FRAMES and MCPPROBE_REC_FRAMES must be 0-36000"
#endif
#if MCPPROBE_RING_FRAMES != 0 && (MCPPROBE_RING_FRAMES < 256 || MCPPROBE_RING_FRAMES > 4096 || (MCPPROBE_RING_FRAMES & (MCPPROBE_RING_FRAMES - 1)) != 0)
#error "MCPPROBE_RING_FRAMES must be 0 or a power of two from 256 to 4096"
#endif
#if MCPPROBE_TOUCH_ENTRIES != 0 && (MCPPROBE_TOUCH_ENTRIES > 4096 || (MCPPROBE_TOUCH_ENTRIES & (MCPPROBE_TOUCH_ENTRIES - 1)) != 0)
#error "MCPPROBE_TOUCH_ENTRIES must be 0 or a power of two up to 4096"
#endif
#if MCPPROBE_SND != 0 && MCPPROBE_SND != 1
#error "MCPPROBE_SND must be 0 or 1"
#endif
#if MCPPROBE_SND_RING_FRAMES < 1600 || MCPPROBE_SND_RING_FRAMES > 65440 || (MCPPROBE_SND_RING_FRAMES % 160) != 0
#error "MCPPROBE_SND_RING_FRAMES must be a multiple of 160 (one DSP frame), 1600-65440"
#endif
#if MCPPROBE_SND_KEEP < 4 || MCPPROBE_SND_KEEP > 64
#error "MCPPROBE_SND_KEEP must be 4-64"
#endif
#if MCPPROBE_SND_DRAIN_MS < 10 || MCPPROBE_SND_DRAIN_MS > 100
#error "MCPPROBE_SND_DRAIN_MS must be 10-100"
#endif
#if MCPPROBE_GPU_HANG_MS < 50 || MCPPROBE_GPU_HANG_MS > 60000
#error "MCPPROBE_GPU_HANG_MS must be 50-60000"
#endif
#if MCPPROBE_MEM_EVERY < 1 || MCPPROBE_MEM_EVERY > 3600
#error "MCPPROBE_MEM_EVERY must be 1-3600"
#endif
#if MCPPROBE_POLL_MS < 100 || MCPPROBE_POLL_MS > 2000
#error "MCPPROBE_POLL_MS must be 100-2000"
#endif
#if MCPPROBE_LOG_BYTES < 4096 || MCPPROBE_LOG_BYTES > 65536 || (MCPPROBE_LOG_BYTES & (MCPPROBE_LOG_BYTES - 1)) != 0
#error "MCPPROBE_LOG_BYTES must be a power of two, 4096-65536"
#endif
#if MCPPROBE_FRAME_BYTES != 0 && (MCPPROBE_FRAME_BYTES < 153600 || (MCPPROBE_FRAME_BYTES % 8) != 0)
#error "MCPPROBE_FRAME_BYTES must be 0 or >= 153600 and a multiple of 8"
#endif
#if MCPPROBE_CHUNK_BYTES < 4096 || MCPPROBE_CHUNK_BYTES > 65536
#error "MCPPROBE_CHUNK_BYTES must be 4096-65536"
#endif
#if MCPPROBE_PRIO_OFFSET < 1 || MCPPROBE_PRIO_OFFSET > 16
#error "MCPPROBE_PRIO_OFFSET must be 1-16"
#endif
#if MCPPROBE_CORE != -2 && MCPPROBE_CORE != 0 && MCPPROBE_CORE != 1
#error "MCPPROBE_CORE must be -2, 0 or 1"
#endif
#if MCPPROBE_PUB_MS < 500 || MCPPROBE_PUB_MS > 10000
#error "MCPPROBE_PUB_MS must be 500-10000"
#endif
#if MCPPROBE_JUMP_MS < 200 || MCPPROBE_JUMP_MS > 10000
#error "MCPPROBE_JUMP_MS must be 200-10000"
#endif

#endif
