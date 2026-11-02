/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe: the public API (plan v3 4.9, frozen).

   Release builds define the two macros on the command line (-D'MCPPROBE(...)=' -D'MCPPROBE_DECL(...)=') and
   never include this header. There are no prototypes in a release build, so a hook left outside MCPPROBE(...) is an
   implicit declaration, an error under -Werror. Each hook carries its own semicolon inside the parentheses:
   MCPPROBE(mcpprobe_log("x");)

   Debug builds (MCPPROBE=1): -DTHREEDS_MCP_PROBE -include <debugprobe>/include/mcpprobe.h. The symbol
   mcpprobe_build_id is defined by the app's Makefile in build/build_id.c (".rodata", "<id>+probe"). */
#ifndef MCPPROBE_H
#define MCPPROBE_H

#include <stdint.h>
#include "mcpprobe_types.h"

#define MCPPROBE(...)      __VA_ARGS__
#define MCPPROBE_DECL(...) __VA_ARGS__

#ifdef __cplusplus
extern "C" {
#endif

extern const char mcpprobe_build_id[];

/* 0 ok; never fatal: on an error the header's init_error bit is set and the app runs on. Creates the probe thread
   (the only allocation) and registers the APT hook. Call from the main thread, after the app's SD/diag init. */
int mcpprobe_init(const mcpprobe_config *cfg);
/* The boot lines of plan 3.8 (key=value, one per line, no build_id line, no blank line), for an app's own boot
   block. Returns the length (without a NUL), or -1 if cap is too small. */
int mcpprobe_boot_fields(char *buf, int cap);
/* Call after the app's boot block is closed; answering begins. If mcpprobe_boot_fields was not called since init,
   the probe appends its own block to <folder>/boot.txt here. */
void mcpprobe_start(void);
/* 0 joined; -1 join timed out: nothing was touched, let the process end and do not call fsExit yourself. */
int mcpprobe_exit(void);
/* Render thread, once per frame, at the point named in INTEGRATION.md. */
void mcpprobe_frame_end(void);
/* Any thread; never blocks (one TryLock; a busy lock drops the line and counts it). */
void mcpprobe_log(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
int  mcpprobe_counter(const char *name);
void mcpprobe_add(int idx, uint64_t d);
void mcpprobe_set(int idx, uint64_t v);
int  mcpprobe_span(const char *name);
void mcpprobe_span_begin(int idx);
void mcpprobe_span_end(int idx);
/* Replace the frame source of (screen, eye); NULL restores the default (libctru's gfxGetFramebuffer). */
void mcpprobe_capture_source(int screen, int eye, mcpprobe_getter g, void *ctx);
/* Wrap the app's SD saves: busy(1) sets a flag and returns at once (it never waits); the probe makes no new FS call
   while it is set. The app's next FS request may queue behind at most one probe FS request. busy(0) clears it. */
void mcpprobe_busy(int on);

#ifdef __cplusplus
}
#endif

#endif
