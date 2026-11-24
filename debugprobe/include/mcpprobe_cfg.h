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
#ifndef MCPPROBE_STDOUT
#define MCPPROBE_STDOUT 1 /* 1: mcpprobe_init sends stdout and stderr to the debugger (svcOutputDebugString, lines of 256 bytes at most) */
#endif
#ifndef MCPPROBE_STACK_BYTES
#define MCPPROBE_STACK_BYTES 16384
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
