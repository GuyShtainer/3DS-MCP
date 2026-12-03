/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: internals shared by mcpprobe_core.c and mcpprobe_req.c. Not part of the API. */
#ifndef MCPPROBE_CORE_INT_H
#define MCPPROBE_CORE_INT_H

#include "mcpprobe_core.h"
#include "mcpprobe_port.h"

#define PT(c, pt)                                                   \
	do {                                                            \
		if ((c)->p.plat.point != NULL) {                            \
			(c)->p.plat.point((c)->p.plat.ctx, (pt));               \
		}                                                           \
	} while (0)

/* FS wrappers: the busy / in_flight protocol, counters and timings. They return the platform's code, or
   MCPPROBE_FS_SKIPPED when the busy rule skipped the call. */
int mcpprobe_i_fs_mkdir(mcpprobe_core *c, const char *path);
int mcpprobe_i_fs_isdir(mcpprobe_core *c, const char *path);
int mcpprobe_i_fs_list(mcpprobe_core *c, const char *dir, mcpprobe_list_cb cb);
int mcpprobe_i_fs_read(mcpprobe_core *c, const char *path, uint8_t *buf, uint32_t cap, uint32_t *got);
int mcpprobe_i_fs_open_w(mcpprobe_core *c, const char *path, int *handle);
int mcpprobe_i_fs_write(mcpprobe_core *c, int handle, uint32_t off, const void *data, uint32_t len);
int mcpprobe_i_fs_close(mcpprobe_core *c, int handle);
int mcpprobe_i_fs_rename(mcpprobe_core *c, const char *from, const char *to);
int mcpprobe_i_fs_delete(mcpprobe_core *c, const char *path);
int mcpprobe_i_fs_append(mcpprobe_core *c, const char *path, const void *data, uint32_t len);

/* The APT state, read by the probe thread. suspended: ONSUSPEND or ONSLEEP is the last hook. halted: suspended, a wake
   not yet handled by the tick, or a stop request - no FS call may start (fs_enter) and every check aborts. */
int mcpprobe_i_suspended(const mcpprobe_core *c);
int mcpprobe_i_halted(const mcpprobe_core *c);

void mcpprobe_i_max32(uint32_t *p, uint32_t v);
uint32_t mcpprobe_i_elapsed_us(const mcpprobe_core *c, uint64_t t0_ticks);
uint64_t mcpprobe_i_ticks(const mcpprobe_core *c);
void mcpprobe_i_publish(mcpprobe_core *c);

/* mcpprobe_req.c */
void mcpprobe_i_poll(mcpprobe_core *c);
void mcpprobe_i_frame_wait_step(mcpprobe_core *c);
void mcpprobe_i_frame_cancel(mcpprobe_core *c);
int mcpprobe_i_setup(mcpprobe_core *c);
void mcpprobe_i_ovr_publish(mcpprobe_core *c); /* ABI 1.2: copies the override state into the counters (before every pub copy) */
void mcpprobe_i_ovr_tick(mcpprobe_core *c); /* ABI 1.2: writes a finished recording to its file */
/* mcpprobe_snd.c (ABI 1.4) */
void mcpprobe_i_snd_init(mcpprobe_core *c);
void mcpprobe_i_snd_publish(mcpprobe_core *c);
void mcpprobe_i_snd_pump(mcpprobe_core *c); /* the probe thread: write the READY chunk, free its buffer, apply the keep window */
/* mcpprobe_fring.c */
void mcpprobe_i_fring_init(mcpprobe_core *c);
void mcpprobe_i_fring_frame_end(mcpprobe_core *c, uint64_t t);
void mcpprobe_i_fring_publish(mcpprobe_core *c);
void mcpprobe_i_end_hush(mcpprobe_core *c, uint32_t now, int early);

#endif
