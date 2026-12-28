/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe ctr layer: the libctru side of the probe (thread, FS, tick, APT hook, default frame getter).
   Compiles only with devkitARM; the portable core is in ../core. */
#ifndef MCPPROBE_CTR_H
#define MCPPROBE_CTR_H

#include <3ds.h>
#include <stdint.h>

#include "../core/mcpprobe_core.h"

#define MCPPROBE_TICK_HZ 268111856u /* SYSCLOCK_ARM11: what libctru and Luma convert system ticks with */

/* mcpprobe_ctr_fs.c: the SD archive the probe owns (never the fs:USER session) and the core's FS operations */
int mcpprobe_ctr_fs_open(void);   /* 0 ok */
void mcpprobe_ctr_fs_close(void);
void mcpprobe_ctr_fs_fill(mcpprobe_plat *p);

/* mcpprobe_ctr.c: the core, for the v2 layer */
mcpprobe_core *mcpprobe_ctr_core(void);

/* mcpprobe_v2_ctr.c (ABI 1.1): called from mcpprobe_ctr.c at init, start, frame end, exit, and once per probe-thread loop */
void mcpprobe_v2_ctr_init(int probe_core, int probe_prio); /* the probe thread's core (-2 own) and priority: no idle thread beside a 0x3F probe */
void mcpprobe_v2_ctr_start(void);
void mcpprobe_v2_ctr_frame_end(void);
void mcpprobe_v2_ctr_exit(void);
void mcpprobe_v2_ctr_watch(void);
void mcpprobe_v2_ctr_regions(uint32_t out[3]); /* mcpprobe_params.mem_regions */

/* mcpprobe_snd_ctr.c (ABI 1.4): the sound tap's static ring, chunk buffers and drain thread. params: the ring and buffers into the core's
   params (NULL fields when MCPPROBE_SND is 0); start: the drain thread (0, or -1 when it could not be made); exit: ends a running
   capture (bits 0 and 5), clears the capture pointer and waits 10 ms; pending: 1 while a chunk is waiting for the probe thread's write */
void mcpprobe_snd_ctr_params(mcpprobe_params *p);
int mcpprobe_snd_ctr_start(int core, int prio);
void mcpprobe_snd_ctr_exit(void);
int mcpprobe_snd_ctr_pending(void);

/* mcpprobe_override_ctr.c (ABI 1.2): the script and recording buffers into the core's params, and the clock the probe itself reads
   (the time override must not move the probe's own jump detector) */
void mcpprobe_override_ctr_params(mcpprobe_params *p);
uint64_t mcpprobe_ctr_wall_ms(void);

/* mcpprobe_sense_ctr.c (ABI 1.5): the senses state into the core's params (left NULL when MCPPROBE_SENSES is 0); real_sleep: the
   probe's own APT hook saw the console sleep; hook / unhook: the probe's own cookie, past the wraps so it is not copied */
void mcpprobe_sense_ctr_params(mcpprobe_params *p);
void mcpprobe_sense_ctr_real_sleep(void);
void mcpprobe_sense_ctr_hook(aptHookCookie *cookie, aptHookFn callback);
void mcpprobe_sense_ctr_unhook(aptHookCookie *cookie);

/* mcpprobe_feed_ctr.c (ABI 1.6): the microphone feed into the core's params (left NULL when MCPPROBE_MIC_FEED_BYTES is 0) */
void mcpprobe_feed_ctr_params(mcpprobe_params *p);

/* mcpprobe_stdout.c: stdout and stderr through svcOutputDebugString (MCPPROBE_STDOUT); no-ops when it is 0 */
void mcpprobe_stdout_install(void);
void mcpprobe_stdout_flush(void);

#endif
