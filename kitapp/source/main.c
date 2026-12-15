// SPDX-License-Identifier: GPL-3.0-or-later
// The kit app (K10-2b): one request per launch, then a short screen note and exit. All decisions are in core/ (pure C,
// host-tested); the console calls are in kitio.c, kitarch.c and kitsys.c; kitops.c joins them. The default libctru
// __appInit starts srv, apt, hid, fs and the sdmc: device only: never cfguInit, the AM init call or the version call (they link the
// service names cfg:s, cfg:i, am:net and am:sys, which this app must not carry).
#include <3ds.h>
#include <stdio.h>

#include "kitops.h"

#define SHOW_FRAMES 120u /* about 2 s at 60 Hz */

// the kit app runs in the 64 MB mode; the journal and save workspaces are static (no heap, golden rule 3)
unsigned int __stacksize__ = 0x20000;

int main(void)
{
	char note[96];
	unsigned frames = 0;
	int rc;
	gfxInitDefault();
	consoleInit(GFX_TOP, NULL);
	printf("3DS-MCP kit\n");
	rc = kitops_run(note, sizeof note);
	printf("%s\n%s\n(START closes)\n", rc == 0 ? "done" : rc > 0 ? "idle" : "stopped", note);
	while (aptMainLoop() && frames < SHOW_FRAMES) {
		hidScanInput();
		if (hidKeysDown() & KEY_START) break;
		gfxFlushBuffers();
		gfxSwapBuffers();
		gspWaitForVBlank();
		frames++;
	}
	gfxExit();
	return 0;
}
