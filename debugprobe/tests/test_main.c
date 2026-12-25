/* SPDX-License-Identifier: GPL-3.0-or-later */
#include "rig.h"

void run_golden(void);
void run_core(void);
void run_hush(void);
void run_ring(void);
void run_frame(void);
void run_freeze(void);
void run_fuzz(void);
void run_v2(void);
void run_override(void);
void run_fring(void);
void run_snd(void);
void run_sense(void);
void run_feed(void);

int main(void)
{
	run_golden();
	run_core();
	run_hush();
	run_ring();
	run_frame();
	run_freeze();
	run_fuzz();
	run_v2();
	run_override();
	run_fring();
	run_snd();
	run_sense();
	run_feed();
	printf("\n%d checks, %d failures\n", g_checks, g_fails);
	return g_fails == 0 ? 0 : 1;
}
