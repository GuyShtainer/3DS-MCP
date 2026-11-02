/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe: types shared by the public header and the pure core. Plain C11, <stdint.h> only. */
#ifndef MCPPROBE_TYPES_H
#define MCPPROBE_TYPES_H

#include <stdint.h>

/* core: -2 = the process's default core (never core 2), 0, or 1 (only with an app CPU time limit). The default is -2 only
   when you write it: a zero-initialised config (`{ .proc_name = "x" }`) means core 0.
   prio_offset: added to the main thread's priority (clamped to 0x3F); 0 means the default MCPPROBE_PRIO_OFFSET. */
typedef struct {
	const char *proc_name;
	int core;
	int prio_offset;
} mcpprobe_config;

/* A frame source. Returns the pixel buffer (or NULL: the frame answer is NO_FRAME) and fills the size as shown
   (400x240 top, 320x240 bottom), the format (0 RGBA8, 1 BGR8, 2 RGB565, 3 RGB5A1, 4 RGBA4) and whether the
   right eye exists (3D mode). The pixels are in the GSP layout: 240-pixel columns, rotated. */
typedef const void *(*mcpprobe_getter)(int screen, int eye, void *ctx, uint16_t *w, uint16_t *h, uint16_t *fmt,
                                       int *is3d);

#endif
