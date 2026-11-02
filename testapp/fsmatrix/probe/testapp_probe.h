/* Debug-build glue between main.c's hooks and the probe + the PM0 matrix (MCPPROBE=1 only; the matrix-only build uses ../ctr/testapp_fsmatrix.h).
 * The Makefile force-includes this into main.c with -include; main.c never names it, so a release build has no
 * trace of it. Plain types only: it must not pull a libctru header ahead of main.c's own includes.
 *
 * Every function is safe to call in any order; the ones after testapp_probe_init do nothing unless the probe
 * was brought up (no stop by the matrix). */
#ifndef TESTAPP_PROBE_H
#define TESTAPP_PROBE_H

#include <stdio.h>

void testapp_probe_matrix(void);                               /* armed matrix, before the probe exists */
void testapp_probe_init(void);                                 /* mcpprobe_init + capture getters + the draw span */
void testapp_probe_boot_fields(FILE *boot_fp);                 /* the probe's lines, inside the app's boot block */
void testapp_probe_start(void);                                /* after the boot block is closed */
void testapp_probe_frame_end(void);                            /* render thread, once per frame, after the draw */
void testapp_probe_edge(const char *input, int down, unsigned frame);   /* one log line per input edge */
void testapp_probe_draw_begin(void);
void testapp_probe_draw_end(void);
void testapp_probe_exit(void);                                 /* before gfxExit; on a join timeout the process just ends */

#endif
