/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe ctr layer (ABI 1.2, KIT-PLAN 2.K9b): the -Wl,--wrap overrides. Each __wrap_<symbol> asks the core's override
   state (core/mcpprobe_override.c) and returns the override when one is set, else __real_<symbol>(). The app's MCPPROBE LDFLAGS
   name every symbol below (INTEGRATION.md section 5b); a release build has no wrap and none of this file.
   Signatures confirmed in libctru's headers (devkitPro libctru 2.x): hidScanInput(void), hidKeysHeld/Down/Up(void) -> u32,
   hidTouchRead(touchPosition *), hidCircleRead(circlePosition *), hidAccelRead(accelVector *), hidGyroRead(angularRate *),
   HIDUSER_GetSoundVolume(u8 *) -> Result, CFGU_GetSystemLanguage(u8 *) and CFGU_SecureInfoGetRegion(u8 *) -> Result,
   osGetTime(void) -> u64, and newlib's time(time_t *) (computed from the real osGetTime, 1900 epoch to 1970). osGet3DSliderState is a static inline and cannot be wrapped: the app
   calls mcpprobe_get_3d_slider() instead (opt-in). An app that reads the same values another way (the HID shared memory
   directly) is not overridden.
   Threading: the app thread calls the wraps; the probe thread changes the state (core/mcpprobe_override.h). */
#include <3ds.h>

#include <stdio.h>
#include <time.h>

#include "../core/mcpprobe_core.h"
#include "../include/mcpprobe.h"
#include "../include/mcpprobe_cfg.h"
#include "mcpprobe_ctr.h"

#if MCPPROBE_OVERRIDE && MCPPROBE_SCRIPT_FRAMES > 0
static uint8_t g_script[MCPPROBE_SCR_HDR_V2_BYTES + MCPPROBE_SCR_FRAME_BYTES * MCPPROBE_SCRIPT_FRAMES + 1u] __attribute__((aligned(8)));
#endif
#if MCPPROBE_OVERRIDE && MCPPROBE_REC_FRAMES > 0
static uint8_t g_rec[MCPPROBE_SCR_FRAME_BYTES * MCPPROBE_REC_FRAMES] __attribute__((aligned(8)));
#endif

/* ABI 1.3 (KIT-PLAN 2.K9c): the frame hash ring and the touch log are named .bss arrays, one symbol each, the same on the console
   and in the emulator build, so a reader finds them by their ELF symbol. */
#if MCPPROBE_RING_FRAMES > 0
mcpprobe_fr_entry mcpprobe_frame_ring[MCPPROBE_RING_FRAMES] __attribute__((aligned(8)));
#endif
#if MCPPROBE_TOUCH_ENTRIES > 0
mcpprobe_tr_entry mcpprobe_touch_ring[MCPPROBE_TOUCH_ENTRIES] __attribute__((aligned(8)));
#endif

void mcpprobe_override_ctr_params(mcpprobe_params *p)
{
#if MCPPROBE_RING_FRAMES > 0
	p->ring_buf = mcpprobe_frame_ring;
	p->ring_frames = MCPPROBE_RING_FRAMES;
#endif
#if MCPPROBE_TOUCH_ENTRIES > 0
	p->touch_buf = mcpprobe_touch_ring;
	p->touch_frames = MCPPROBE_TOUCH_ENTRIES;
#endif
#if MCPPROBE_OVERRIDE && MCPPROBE_SCRIPT_FRAMES > 0
	p->script_buf = g_script;
	p->script_frames = MCPPROBE_SCRIPT_FRAMES;
#endif
#if MCPPROBE_OVERRIDE && MCPPROBE_REC_FRAMES > 0
	p->rec_buf = g_rec;
	p->rec_frames = MCPPROBE_REC_FRAMES;
#endif
	(void)p;
}

/* ---- ABI 1.3 hooks of the app (not wraps; they exist in every build that includes this file) ---- */
void mcpprobe_frame_hash(int slot, const void *buf, size_t len)
{
	mcpprobe_core_frame_hash(mcpprobe_ctr_core(), slot, buf, len);
}
void mcpprobe_frame_hash_gpu(int slot)
{
	mcpprobe_core_frame_hash_gpu(mcpprobe_ctr_core(), slot);
}
void mcpprobe_touch_mapped(int x, int y)
{
	mcpprobe_core_touch_mapped(mcpprobe_ctr_core(), x, y);
}
void mcpprobe_hash_screens(int on)
{
	mcpprobe_core_hash_screens(mcpprobe_ctr_core(), on);
}

/* A script file the Mac put in the app's granted folder, for a run where the link is away (MC-L): checked like cmd 8 (v1 or v2),
   then armed. 0 on success, else minus the MCPPROBE_OVR_E_* code. */
int mcpprobe_script_from_file(const char *path)
{
#if MCPPROBE_OVERRIDE && MCPPROBE_SCRIPT_FRAMES > 0
	mcpprobe_ovr *o = &mcpprobe_ctr_core()->ovr;
	FILE *fp;
	size_t got;
	uint32_t frames;
	int st;
	if (o->script == NULL) {
		return -MCPPROBE_OVR_E_UNSUPPORTED;
	}
	fp = fopen(path, "rb");
	if (fp == NULL) {
		return -MCPPROBE_OVR_E_READ;
	}
	mcpprobe_ovr_script_load_begin(o);
	got = fread(o->script, 1, MCPPROBE_SCR_HDR_V2_BYTES + (size_t)MCPPROBE_SCR_FRAME_BYTES * o->script_cap + 1u, fp);
	fclose(fp);
	frames = got >= 12u ? mcpprobe_get_u32(o->script + 8) : 0u;
	st = mcpprobe_ovr_script_check(o->script, (uint32_t)got, frames);
	mcpprobe_ovr_script_load_end(o, st == MCPPROBE_OVR_OK ? frames : 0u);
	if (st != MCPPROBE_OVR_OK) {
		return -st;
	}
	return mcpprobe_ovr_script_arm(o) ? 0 : -MCPPROBE_OVR_E_UNSUPPORTED;
#else
	(void)path;
	return -MCPPROBE_OVR_E_UNSUPPORTED;
#endif
}

#if MCPPROBE_OVERRIDE

extern void __real_hidScanInput(void);
extern u32 __real_hidKeysHeld(void);
extern u32 __real_hidKeysDown(void);
extern u32 __real_hidKeysUp(void);
extern void __real_hidTouchRead(touchPosition *pos);
extern void __real_hidCircleRead(circlePosition *pos);
extern void __real_hidAccelRead(accelVector *vector);
extern void __real_hidGyroRead(angularRate *rate);
extern Result __real_HIDUSER_GetSoundVolume(u8 *volume);
extern Result __real_CFGU_GetSystemLanguage(u8 *language);
extern Result __real_CFGU_SecureInfoGetRegion(u8 *region);
extern u64 __real_osGetTime(void);

static mcpprobe_ovr *ovr(void)
{
	return &mcpprobe_ctr_core()->ovr;
}

uint64_t mcpprobe_ctr_wall_ms(void)
{
	return __real_osGetTime();
}

/* the frame index of a script counts the app's own calls to hidScanInput */
void __wrap_hidScanInput(void)
{
	touchPosition t;
	circlePosition c;
	__real_hidScanInput();
	__real_hidTouchRead(&t);
	__real_hidCircleRead(&c);
	mcpprobe_core_scan(mcpprobe_ctr_core(), __real_hidKeysHeld(), t.px, t.py, c.dx, c.dy); /* the script, then the touch log (ABI 1.3) */
}

u32 __wrap_hidKeysHeld(void)
{
	uint32_t v;
	return mcpprobe_ovr_get_held(ovr(), &v) ? v : __real_hidKeysHeld();
}
u32 __wrap_hidKeysDown(void)
{
	uint32_t v;
	return mcpprobe_ovr_get_down(ovr(), &v) ? v : __real_hidKeysDown();
}
u32 __wrap_hidKeysUp(void)
{
	uint32_t v;
	return mcpprobe_ovr_get_up(ovr(), &v) ? v : __real_hidKeysUp();
}
void __wrap_hidTouchRead(touchPosition *pos)
{
	uint16_t x, y;
	if (mcpprobe_ovr_get_touch(ovr(), &x, &y)) {
		pos->px = x;
		pos->py = y;
		return;
	}
	__real_hidTouchRead(pos);
}
void __wrap_hidCircleRead(circlePosition *pos)
{
	int16_t x, y;
	if (mcpprobe_ovr_get_circle(ovr(), &x, &y)) {
		pos->dx = x;
		pos->dy = y;
		return;
	}
	__real_hidCircleRead(pos);
}
void __wrap_hidAccelRead(accelVector *vector)
{
	int16_t a[3];
	if (mcpprobe_ovr_get_accel(ovr(), a)) {
		vector->x = a[0];
		vector->y = a[1];
		vector->z = a[2];
		return;
	}
	__real_hidAccelRead(vector);
}
void __wrap_hidGyroRead(angularRate *rate)
{
	int16_t g[3]; /* x, y, z (libctru's struct lists x, z, y) */
	if (mcpprobe_ovr_get_gyro(ovr(), g)) {
		rate->x = g[0];
		rate->y = g[1];
		rate->z = g[2];
		return;
	}
	__real_hidGyroRead(rate);
}
Result __wrap_HIDUSER_GetSoundVolume(u8 *volume)
{
	uint8_t v;
	if (volume != NULL && mcpprobe_ovr_get_volume(ovr(), &v)) {
		*volume = v;
		return 0;
	}
	return __real_HIDUSER_GetSoundVolume(volume);
}
Result __wrap_CFGU_GetSystemLanguage(u8 *language)
{
	uint8_t v;
	if (language != NULL && mcpprobe_ovr_get_language(ovr(), &v)) {
		*language = v;
		return 0;
	}
	return __real_CFGU_GetSystemLanguage(language);
}
Result __wrap_CFGU_SecureInfoGetRegion(u8 *region)
{
	uint8_t v;
	if (region != NULL && mcpprobe_ovr_get_region(ovr(), &v)) {
		*region = v;
		return 0;
	}
	return __real_CFGU_SecureInfoGetRegion(region);
}
u64 __wrap_osGetTime(void)
{
	int64_t off = mcpprobe_ovr_time_offset(ovr());
	u64 real = __real_osGetTime();
	if (off == 0) {
		return real;
	}
	return off < 0 && (u64)(-off) > real ? 0 : real + (u64)off;
}
time_t __wrap_time(time_t *t)
{
	/* from the real clock, so the offset is applied once whatever libctru's gettimeofday calls (osGetTime is itself wrapped):
	   osGetTime counts ms from 1900, time() seconds from 1970 */
	time_t r = (time_t)((int64_t)(__real_osGetTime() / 1000u) - 2208988800LL + mcpprobe_ovr_time_offset(ovr()) / 1000);
	if (t != NULL) {
		*t = r;
	}
	return r;
}

float mcpprobe_get_3d_slider(void)
{
	uint8_t v;
	return mcpprobe_ovr_get_slider(ovr(), &v) ? (float)v / 100.0f : osGet3DSliderState();
}

#else /* MCPPROBE_OVERRIDE 0: no wrap; the probe reads the plain clock */

uint64_t mcpprobe_ctr_wall_ms(void)
{
	return osGetTime();
}

float mcpprobe_get_3d_slider(void)
{
	return osGet3DSliderState();
}

#endif
