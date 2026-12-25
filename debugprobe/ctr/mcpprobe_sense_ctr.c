/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe ctr layer (ABI 1.5): lid, sleep and headset as the app sees them (cmd 14; core/mcpprobe_sense.h).
   The console itself never sleeps: only the app is told.

   Off by default. An app turns it on with -DMCPPROBE_SENSES=1 and adds, in its MCPPROBE build only:
     -Wl,--wrap=PTMU_GetShellState -Wl,--wrap=aptHook -Wl,--wrap=aptUnhook -Wl,--wrap=aptMainLoop
   With MCPPROBE_SENSES 0 this file defines no wrap, needs no __real_ symbol, and cmd 14 answers "unsupported".
   A wrap flag only changes calls the linker sees: a hook registered through libctru's own inside calls is not copied.

   mcpprobe_get_headset() is opt-in, like the 3D slider: osIsHeadsetConnected is a static inline and cannot be wrapped.

   Limits: the app's other threads keep running while the app is held "asleep" (a real sleep stops them), and an app that
   calls aptHandleSleep itself, without aptMainLoop, never sees the closed lid's sleep. */
#include <3ds.h>

#include "../core/mcpprobe_core.h"
#include "../core/mcpprobe_sense.h"
#include "../include/mcpprobe.h"
#include "../include/mcpprobe_cfg.h"
#include "mcpprobe_ctr.h"

#if MCPPROBE_SENSES

_Static_assert((int)APTHOOK_ONSLEEP == MCPPROBE_SENSE_EV_SLEEP && (int)APTHOOK_ONWAKEUP == MCPPROBE_SENSE_EV_WAKE,
	"the hook events of core/mcpprobe_sense.h are libctru's");

/* libctru's dsp.o defines both (apt.o only holds weak stubs): the sound sleeps and wakes with the app */
extern bool aptDspSleep(void);
extern void aptDspWakeup(void);

extern Result __real_PTMU_GetShellState(u8 *out);
extern void __real_aptHook(aptHookCookie *cookie, aptHookFn callback, void *param);
extern void __real_aptUnhook(aptHookCookie *cookie);
extern bool __real_aptMainLoop(void);

/* static, not set by the core's init: hooks an app registers before mcpprobe_init stay in the table */
static mcpprobe_sense g_sense;

static uint32_t p_now(void *ctx)
{
	const mcpprobe_core *c = mcpprobe_ctr_core();
	(void)ctx;
	return c->ok ? mcpprobe_core_now_ms(c) : 0u;
}
static int p_sleep_allowed(void *ctx)
{
	(void)ctx;
	return aptIsSleepAllowed() ? 1 : 0;
}
static int p_dsp_sleep(void *ctx)
{
	(void)ctx;
	return aptDspSleep() ? 1 : 0;
}
static void p_dsp_wake(void *ctx)
{
	(void)ctx;
	aptDspWakeup();
}
static void p_hook(void *ctx, mcpprobe_sense_fn fn, void *param, int ev)
{
	(void)ctx;
	((aptHookFn)fn)((APT_HookType)ev, param);
}
static int p_step(void *ctx)
{
	(void)ctx;
	svcSleepThread(20000000LL);
	aptHandleSleep(); /* a real sleep asked meanwhile is taken here */
	return aptShouldClose() || aptShouldJumpToHome();
}

static const mcpprobe_sense_port g_port = { NULL, p_now, p_sleep_allowed, p_dsp_sleep, p_dsp_wake, p_hook, p_step };

Result __wrap_PTMU_GetShellState(u8 *out)
{
	if (out != NULL && mcpprobe_sense_lid_closed(&g_sense, p_now(NULL))) {
		*out = 0; /* 0 closed, 1 open */
		return 0;
	}
	return __real_PTMU_GetShellState(out);
}
void __wrap_aptHook(aptHookCookie *cookie, aptHookFn callback, void *param)
{
	__real_aptHook(cookie, callback, param);
	mcpprobe_sense_hook_add(&g_sense, cookie, (mcpprobe_sense_fn)callback, param);
}
void __wrap_aptUnhook(aptHookCookie *cookie)
{
	mcpprobe_sense_hook_remove(&g_sense, cookie);
	__real_aptUnhook(cookie);
}
bool __wrap_aptMainLoop(void)
{
	mcpprobe_sense_hold(&g_sense, &g_port); /* returns at once unless a closed lid with sleep was asked */
	return __real_aptMainLoop();
}

void mcpprobe_sense_ctr_params(mcpprobe_params *p)
{
	p->sense = &g_sense;
}
void mcpprobe_sense_ctr_real_sleep(void)
{
	mcpprobe_sense_real_sleep(&g_sense);
}
/* the probe's own hook goes to libctru directly: it is not one of the app's */
void mcpprobe_sense_ctr_hook(aptHookCookie *cookie, aptHookFn callback)
{
	__real_aptHook(cookie, callback, NULL);
}
void mcpprobe_sense_ctr_unhook(aptHookCookie *cookie)
{
	__real_aptUnhook(cookie);
}

bool mcpprobe_get_headset(void)
{
	int h = mcpprobe_sense_headset(&g_sense);
	return h >= 0 ? h != 0 : osIsHeadsetConnected();
}

#else /* MCPPROBE_SENSES 0: no wrap; p->sense stays NULL and cmd 14 answers "unsupported" */

void mcpprobe_sense_ctr_params(mcpprobe_params *p)
{
	(void)p;
}
void mcpprobe_sense_ctr_real_sleep(void)
{
}
void mcpprobe_sense_ctr_hook(aptHookCookie *cookie, aptHookFn callback)
{
	aptHook(cookie, callback, NULL);
}
void mcpprobe_sense_ctr_unhook(aptHookCookie *cookie)
{
	aptUnhook(cookie);
}

bool mcpprobe_get_headset(void)
{
	return osIsHeadsetConnected();
}

#endif
