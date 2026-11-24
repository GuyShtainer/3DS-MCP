// Debug-build glue (MCPPROBE=1): everything main.c's MCPPROBE(...) hooks call. See testapp_probe.h.
//
// Capture: this app registers NO getter. It is CPU-drawn and single-buffered with consoleInit on both screens, so the
// probe's default getter (gfxGetFramebuffer, with its VRAM guard) is exactly the path INTEGRATION.md documents and PM4
// proves (review m14). The hook runs after the last console write of the frame; the right eye is NO_EYE (the app is 2D).
#include <3ds.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "fsmatrix.h"
#include "mcpprobe.h"
#include "testapp_probe.h"

#define BOOT_FIELDS_CAP 512

static int g_live;       // the probe was initialised (the matrix did not stop)
static int g_span_draw = -1;

void testapp_probe_matrix(void) {
	(void)fsmatrix_run_if_armed();
}

void testapp_probe_init(void) {
	// proc name = the exheader's, core -2 = the exheader's default core, +4 below the main thread
	static const mcpprobe_config cfg = { "0MCPTEST", -2, 4 };
	if (fsmatrix_stopped()) {
		return;   // the matrix stopped: no probe, no file traffic of its own
	}
	(void)mcpprobe_init(&cfg);   // never fatal: on an error the probe records it and the app runs on
	g_span_draw = mcpprobe_span("draw");
	g_live = 1;
	// ABI 1.1 setters (KIT-PLAN 2.K9a): the app's own clock record. app.rsf asks for CpuSpeed 804MHz and EnableL2Cache, which
	// the system grants on a New 3DS (and ignores on an Old one), so the record is (n3ds && cia, n3ds && cia), a .3dsx claims neither; the app makes no thread of its
	// own on core 2, so that claim is 0. A step name and one self-test result follow, so a K8 sitting sees every v2 group a
	// plain app can fill. The GPU group comes only from a citro3d app that calls mcpprobe_c3d_frame_begin/end; this app links
	// no citro3d, so that group is recorded absent here (HK2-2).
	{
		bool n3ds = false;
		if (R_FAILED(APT_CheckNew3DS(&n3ds))) {
			n3ds = false;
		}
		bool cia = !envIsHomebrew(); // the RSF's 804 MHz and L2 flags take effect only for the installed title
		mcpprobe_set_clock((n3ds && cia) ? 1 : 0, (n3ds && cia) ? 1 : 0, 0);
	}
	mcpprobe_step("init");
	mcpprobe_selftest(0, 1);
}

// The lines go BEFORE the app's own fprintf, inside the same block (no blank line between): boot.txt's parser takes
// keys in any order, and the block's terminating blank line is written by the app's format string.
void testapp_probe_boot_fields(FILE *boot_fp) {
	static char buf[BOOT_FIELDS_CAP];
	int n;
	if (!g_live || boot_fp == NULL) {
		return;
	}
	n = mcpprobe_boot_fields(buf, (int)sizeof(buf));
	if (n <= 0 || n >= (int)sizeof(buf)) {
		return;
	}
	while (n > 0 && buf[n - 1] == '\n') {
		n--;   // a blank line would close the block early
	}
	if (n > 0) {
		(void)fwrite(buf, 1, (size_t)n, boot_fp);
		(void)fputc('\n', boot_fp);
	}
}

void testapp_probe_start(void) {
	if (g_live) {
		mcpprobe_start();
		mcpprobe_step("running");
	}
}

void testapp_probe_frame_end(void) {
	if (g_live) {
		mcpprobe_frame_end();
	}
}

void testapp_probe_edge(const char *input, int down, unsigned frame) {
	if (g_live) {
		mcpprobe_log("edge %s %s frame=%u", input, down ? "down" : "up", frame);
	}
}

void testapp_probe_draw_begin(void) {
	if (g_live && g_span_draw >= 0) {
		mcpprobe_span_begin(g_span_draw);
	}
}

void testapp_probe_draw_end(void) {
	if (g_live && g_span_draw >= 0) {
		mcpprobe_span_end(g_span_draw);
	}
}

void testapp_probe_exit(void) {
	if (g_live) {
		g_live = 0;
		(void)mcpprobe_exit();   // -1 = join timed out: nothing is touched, the process ends
	}
}
