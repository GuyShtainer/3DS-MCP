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

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include "mcpprobe_types.h"

#define MCPPROBE(...)      __VA_ARGS__
#define MCPPROBE_DECL(...) __VA_ARGS__

struct tag_ndspWaveBuf; /* libctru's ndspWaveBuf: the wrapper below takes a pointer, so no libctru header is pulled in here */

#ifdef __cplusplus
extern "C" {
#endif

extern const char mcpprobe_build_id[];

/* 0 ok; never fatal: on an error the header's init_error bit is set and the app runs on. Creates the probe thread
   (the only allocation, with the idle threads' stacks) and registers the APT hook. Call from the main thread, after the app's SD/diag init. */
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

/* ---- ABI 1.1, helper v2 counters (INTEGRATION.md section 9). All opt-in: a call you do not make leaves its group absent. ---- */
/* Record what the app is running on: mode 0 = 268 MHz, 1 = 804 MHz (libctru has no getter, so this is the app's own record),
   the L2 cache and whether the app claims core 2 (a record only). */
void mcpprobe_set_clock(int mode, int l2_on, int core2_claimed);
/* A named step of a scripted run (31 characters), and a self-test result i in 0..31 (ok != 0 pass, 0 fail). */
void mcpprobe_step(const char *name);
void mcpprobe_selftest(int i, int ok);
/* The idle threads: mcpprobe_init creates them when MCPPROBE_IDLE is 1 (cores 0, 1 and 2 where the app may use them, lowest
   priority) and mcpprobe_start() starts the counting. idle_start zeroes the counts and starts a window, idle_stop ends it (the counts stay readable); the
   server's `idle` request (cmd 5) does the same. */
void mcpprobe_idle_start(void);
void mcpprobe_idle_stop(void);
/* In place of ndspChnWaveBufAdd(chn, buf): queues it, and counts queued / late / dry from the buffers' status at each frame
   end. mcpprobe_ndsp_peak: the largest |sample| of n signed 16-bit samples the app is about to play (PCM16 only). */
void mcpprobe_ndsp_queue(int chn, struct tag_ndspWaveBuf *buf);
void mcpprobe_ndsp_peak(const int16_t *pcm, uint32_t n);

/* ---- ABI 1.4, the sound tap (INTEGRATION.md section 5d). ---- */
/* Store the capture pointer at once while a sound capture runs (the drain thread stores it every 20 ms anyway). For an app that queues
   through ndspChnWaveBufAdd and wants its first 20 ms after an ndspInit too: call it right after ndspInit. A no-op outside a capture. */
void mcpprobe_snd_attach(void);
/* An app that links citro3d: call mcpprobe_c3d_frame_begin(flags) in place of C3D_FrameBegin(flags) (it returns citro3d's result)
   and mcpprobe_c3d_frame_end(flags) in place of C3D_FrameEnd(flags). Begin is where citro3d waits for the previous frame, so
   begin carries the hang watch: a call that did not return in MCPPROBE_GPU_HANG_MS counts as a hang. End never waits; it only
   reads C3D_GetDrawingTime (the GPU time of the last frame). mcpprobe_gpu_guard_begin/end wrap any other wait that may hang
   (a fence); never nest them. */
bool mcpprobe_c3d_frame_begin(uint8_t flags);
void mcpprobe_c3d_frame_end(uint8_t flags);
void mcpprobe_gpu_guard_begin(void);
void mcpprobe_gpu_guard_end(void);

/* ABI 1.2: the 3D slider cannot be overridden by a linker wrap (osGet3DSliderState is a static inline that reads shared
   memory), so an app that wants its slider overridable calls this in place of osGet3DSliderState(): the overridden value
   (0 to 100 percent as 0.0 to 1.0) when the server set one, libctru's value otherwise. */
float mcpprobe_get_3d_slider(void);

/* ABI 1.5: osIsHeadsetConnected is a static inline too, so an app that wants its headphones overridable calls this instead:
   the overridden state when the server set one (cmd 14, needs MCPPROBE_SENSES 1), libctru's otherwise. */
bool mcpprobe_get_headset(void);

/* ---- ABI 1.3, the frame hash ring and the touch log (KIT-PLAN 2.K9c). Opt-in: a call you do not make leaves its slot empty. ---- */
/* Hash (CRC-32) a buffer the app made on the CPU into slot 0 to 3 for this frame, before mcpprobe_frame_end: a screen the app draws
   in software, or the state it draws from. The _gpu form marks a slot as made by the GPU (not compared by K13). */
void mcpprobe_frame_hash(int slot, const void *buf, size_t len);
void mcpprobe_frame_hash_gpu(int slot);
/* After the app mapped this frame's touch point to its own pixels: "where the app thought the tap landed". */
void mcpprobe_touch_mapped(int x, int y);
/* The screen slots (4 top left eye, 5 bottom) on or off (default off; a whole screen costs 4 to 8 ms a frame). The server's cmd 12 does the same. */
void mcpprobe_hash_screens(int on);
/* Load and arm an input script (header v1 or v2) from a file the Mac put in the app's granted folder, for a run where the link is
   away. 0, or minus the status of cmd 8 (MCPPROBE_OVR_E_*). */
int mcpprobe_script_from_file(const char *path);

#ifdef __cplusplus
}
#endif

#endif
