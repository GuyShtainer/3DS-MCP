/* Glue for the matrix-only build (FSMATRIX=1): no debugprobe, no probe header, no probe source.
 * The Makefile force-includes this into main.c ONLY (main.o: -include); main.c never names it, so a release build has
 * no trace of it. main.c's MCPPROBE(...) hooks expand to their arguments here (the command line defines them empty,
 * as in every release object; this header turns them on for main.c alone), and every hook except the matrix is an
 * empty inline function, so the generated code differs from the release build only by the matrix call.
 * Plain types only: it must not pull a libctru header ahead of main.c's own includes. */
#ifndef TESTAPP_FSMATRIX_H
#define TESTAPP_FSMATRIX_H

#include <stdio.h>

#include "fsmatrix.h"

#undef MCPPROBE
#undef MCPPROBE_DECL
#define MCPPROBE(...) __VA_ARGS__
#define MCPPROBE_DECL(...) __VA_ARGS__

static inline void testapp_probe_matrix(void) { (void)fsmatrix_run_if_armed(); }
static inline void testapp_probe_init(void) {}
static inline void testapp_probe_boot_fields(FILE *boot_fp) { (void)boot_fp; }
static inline void testapp_probe_start(void) {}
static inline void testapp_probe_frame_end(void) {}
static inline void testapp_probe_edge(const char *input, int down, unsigned frame) { (void)input; (void)down; (void)frame; }
static inline void testapp_probe_draw_begin(void) {}
static inline void testapp_probe_draw_end(void) {}
static inline void testapp_probe_exit(void) {}

#endif
