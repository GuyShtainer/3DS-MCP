/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe ctr layer: the libctru side of the probe (thread, FS, tick, APT hook, default frame getter).
   Compiles only with devkitARM; the portable core is in ../core. */
#ifndef MCPPROBE_CTR_H
#define MCPPROBE_CTR_H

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

/* mcpprobe_stdout.c: stdout and stderr through svcOutputDebugString (MCPPROBE_STDOUT); no-ops when it is 0 */
void mcpprobe_stdout_install(void);
void mcpprobe_stdout_flush(void);

#endif
