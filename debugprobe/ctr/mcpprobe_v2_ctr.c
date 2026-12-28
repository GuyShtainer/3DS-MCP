/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe ctr layer: the libctru side of the ABI 1.1 counters (KIT-PLAN 2.K9a): the idle threads, the memory reads, the
   opt-in ndsp and GPU wrappers. The pure part is ../core/mcpprobe_v2.c. Compiled only with devkitARM and only in
   MCPPROBE=1 builds (the Makefile reaches this directory only there). Rules this file keeps:
   - nothing here starts a GPU call of its own: mcpprobe_c3d_frame_begin calls the app's C3D_FrameBegin under the hang watch
     (where citro3d waits), mcpprobe_c3d_frame_end calls C3D_FrameEnd (it never waits) and reads the frame's GPU time;
   - the idle threads are created at init (never later: no heap after init), run at the lowest user priority (0x3F), never on
     core 3, yield on every loop, and make none on a core whose probe thread itself runs at 0x3F;
   - nothing here takes the malloc lock on the render thread: the heap is read by the probe thread (mcpprobe_v2_ctr_watch);
   - citro3d is referenced weakly, so an app that does not link it still links (the GPU group then stays absent). */
#include <3ds.h>

#include <malloc.h>
#include <string.h>

#include "../core/mcpprobe_core.h"
#include "../core/mcpprobe_port.h"
#include "../core/mcpprobe_v2.h"
#include "../include/mcpprobe.h"
#include "../include/mcpprobe_cfg.h"
#include "mcpprobe_ctr.h"

#if defined(__thumb__)
#error "debugprobe must be built in ARM state (no -mthumb)"
#endif

/* citro3d, weak: libctru's own prototypes (c3d/renderqueue.h) without its header */
extern bool C3D_FrameBegin(u8 flags) __attribute__((weak));
extern void C3D_FrameEnd(u8 flags) __attribute__((weak));
extern float C3D_GetDrawingTime(void) __attribute__((weak));

#define IDLE_CORES 3 /* 0, 1, 2; never 3 */

static Thread g_idle_thread[IDLE_CORES];
static volatile int g_idle_stop;
static LightLock g_wblock;
static int g_wblock_init;

/* ndsp buffers queued through the wrapper, watched at frame end */
#define WB_MAX 32
static struct {
	int chn;
	ndspWaveBuf *buf;
} g_wb[WB_MAX];
static int g_nwb;

static mcpprobe_core *core(void)
{
	return mcpprobe_ctr_core();
}

/* ---- the idle threads ---- */
#if MCPPROBE_IDLE
#define IDLE_FLUSH_TICKS 268112ULL /* about 1 ms: each thread stores its total this often */

static void idle_main(void *arg)
{
	int cid = (int)(intptr_t)arg;
	mcpprobe_core *c = core();
	mcpprobe_idle_acc acc;
	int was_active = 0;
	mcpprobe_v2_idle_acc_init(c, &acc, svcGetSystemTick());
	while (!__atomic_load_n(&g_idle_stop, __ATOMIC_ACQUIRE)) {
		uint64_t now;
		if (!mcpprobe_v2_idle_active(c)) {
			if (was_active) { /* the counting just stopped: the frozen counts are exact */
				mcpprobe_v2_idle_flush(c, cid, &acc);
				was_active = 0;
			}
			svcSleepThread(5000000LL); /* 5 ms: not counting (or the app is suspended), only watching */
			now = svcGetSystemTick();
			(void)mcpprobe_v2_gpu_watch(c, now, MCPPROBE_GPU_HANG_MS);
			mcpprobe_v2_idle_note(c, cid, &acc, now, 0u, IDLE_FLUSH_TICKS); /* a gap of 0 counts nothing: it re-bases */
			continue;
		}
		was_active = 1;
		now = svcGetSystemTick();
		mcpprobe_v2_idle_note(c, cid, &acc, now, MCPPROBE_IDLE_GAP_TICKS, IDLE_FLUSH_TICKS);
		(void)mcpprobe_v2_gpu_watch(c, now, MCPPROBE_GPU_HANG_MS);
		svcSleepThread(0); /* a yield: an app thread at the same priority is never starved by the spinner (S3) */
	}
}

static void idle_spawn(int cid)
{
	if (cid < 0 || cid >= IDLE_CORES || g_idle_thread[cid] != NULL) {
		return;
	}
	g_idle_thread[cid] = threadCreate(idle_main, (void *)(intptr_t)cid, MCPPROBE_IDLE_STACK_BYTES, 0x3F, cid, false);
	if (g_idle_thread[cid] != NULL) {
		mcpprobe_v2_idle_present(core());
	}
}
#endif

void mcpprobe_v2_ctr_init(int probe_core, int probe_prio)
{
	if (!g_wblock_init) {
		LightLock_Init(&g_wblock);
		g_wblock_init = 1;
	}
	g_idle_stop = 0;
	g_nwb = 0;
#if MCPPROBE_IDLE
	{
		int cid;
		/* probe_core -2 is the process's own core: core 0 on an app. A probe thread at 0x3F would share its core with an idle
		   thread at 0x3F, and the spinner could then delay the very request that stops it: no idle thread on that core. */
		int skip = probe_prio >= 0x3F ? (probe_core == -2 ? 0 : probe_core) : -1;
		for (cid = 0; cid < IDLE_CORES; cid++) {
			if (cid != skip) {
				idle_spawn(cid); /* NULL where the exheader denies that core (core 1 without a time limit, core 2 without
				                    CanAccessCore2): that core stays 0 in the counters */
			}
		}
	}
#else
	(void)probe_core;
	(void)probe_prio;
#endif
}

void mcpprobe_v2_ctr_start(void)
{
#if MCPPROBE_IDLE
	mcpprobe_idle_start();
#endif
}

void mcpprobe_v2_ctr_exit(void)
{
	int i;
	mcpprobe_v2_idle_end(core(), svcGetSystemTick());
	__atomic_store_n(&g_idle_stop, 1, __ATOMIC_RELEASE);
	for (i = 0; i < IDLE_CORES; i++) {
		if (g_idle_thread[i] != NULL) {
			if (R_SUCCEEDED(threadJoin(g_idle_thread[i], 200000000ULL))) {
				threadFree(g_idle_thread[i]);
			} /* a join that timed out is left alone, as the probe thread is */
			g_idle_thread[i] = NULL;
		}
	}
	g_nwb = 0;
}

void mcpprobe_idle_start(void)
{
	mcpprobe_core *c = core();
	if (!c->ok) {
		return;
	}
	mcpprobe_v2_idle_begin(c, svcGetSystemTick());
}

void mcpprobe_idle_stop(void)
{
	mcpprobe_v2_idle_end(core(), svcGetSystemTick());
}

void mcpprobe_set_clock(int mode, int l2_on, int core2_claimed)
{
	mcpprobe_v2_clock(core(), mode, l2_on, core2_claimed); /* a record only: the idle threads were made at init */
}

void mcpprobe_step(const char *name)
{
	mcpprobe_v2_step(core(), name);
}

void mcpprobe_selftest(int i, int ok)
{
	mcpprobe_v2_selftest(core(), i, ok);
}

/* ---- ndsp ---- */
static unsigned pending_on(int chn) /* WB lock held */
{
	unsigned n = 0;
	int i, j = 0;
	for (i = 0; i < g_nwb; i++) {
		u8 st = g_wb[i].buf->status;
		if (st == NDSP_WBUF_DONE || st == NDSP_WBUF_FREE) {
			continue; /* finished (or taken back by the app): forget it */
		}
		if (g_wb[i].chn == chn) {
			n++;
		}
		g_wb[j++] = g_wb[i];
	}
	g_nwb = j;
	return n;
}

void mcpprobe_ndsp_queue(int chn, struct tag_ndspWaveBuf *buf)
{
	mcpprobe_core *c = core();
	if (buf == NULL) {
		return;
	}
	if (g_wblock_init && c->ok) {
		LightLock_Lock(&g_wblock);
		mcpprobe_snd_attach(); /* ABI 1.4: the capture pointer first, while a capture runs, so no tone start is lost */
		mcpprobe_v2_ndsp_queue(c, chn, pending_on(chn));
		ndspChnWaveBufAdd(chn, buf);
		if (g_nwb < WB_MAX) { /* a full table is not tracked: that channel may then read "dry" at the next check */
			g_wb[g_nwb].chn = chn;
			g_wb[g_nwb].buf = buf;
			g_nwb++;
		}
		LightLock_Unlock(&g_wblock);
	} else {
		ndspChnWaveBufAdd(chn, buf); /* the probe is not up: the app's call, unchanged */
	}
}

void mcpprobe_ndsp_peak(const int16_t *pcm, uint32_t n)
{
	uint32_t i, peak = 0;
	if (pcm == NULL || n == 0u) {
		return;
	}
	for (i = 0; i < n; i++) {
		int32_t s = pcm[i];
		uint32_t a = (uint32_t)(s < 0 ? -s : s);
		if (a > peak) {
			peak = a;
		}
	}
	mcpprobe_v2_ndsp_peak(core(), peak);
}

/* ---- GPU ---- */
void mcpprobe_gpu_guard_begin(void)
{
	mcpprobe_v2_gpu_begin(core(), svcGetSystemTick());
}

void mcpprobe_gpu_guard_end(void)
{
	mcpprobe_v2_gpu_end(core());
}

static int call_frame_begin(void *ctx)
{
	return C3D_FrameBegin(*(const u8 *)ctx) ? 1 : 0;
}

static uint64_t now_ticks(void)
{
	return svcGetSystemTick();
}

bool mcpprobe_c3d_frame_begin(uint8_t flags)
{
	if (C3D_FrameBegin == NULL) {
		return false; /* citro3d is not linked: nothing to begin */
	}
	return mcpprobe_v2_guarded(core(), call_frame_begin, &flags, now_ticks) != 0;
}

void mcpprobe_c3d_frame_end(uint8_t flags)
{
	if (C3D_FrameEnd == NULL) {
		return; /* citro3d is not linked: nothing to end */
	}
	C3D_FrameEnd(flags);
	if (C3D_GetDrawingTime != NULL) {
		float ms = C3D_GetDrawingTime(); /* the GPU's time (C3D_GetProcessingTime is the CPU's) */
		mcpprobe_v2_gpu_time(core(), ms > 0.0f ? (uint32_t)(ms * 1000.0f) : 0u);
	}
}

/* ---- frame end (render thread): the ndsp check only. The memory reads are on the probe thread (S5) ---- */
void mcpprobe_v2_ctr_frame_end(void)
{
	mcpprobe_core *c = core();
	if (!c->ok) {
		return; /* init failed or never ran: c->ctr is NULL (review B1) */
	}
	if (g_wblock_init && g_nwb > 0 && LightLock_TryLock(&g_wblock) == 0) {
		int chn;
		for (chn = 0; chn < MCPPROBE_V2_NDSP_CHN; chn++) {
			if (c->v2.ndsp_seen[chn] != 0u) {
				mcpprobe_v2_ndsp_check(c, chn, pending_on(chn));
			}
		}
		LightLock_Unlock(&g_wblock);
	}
}

/* svcGetSystemInfo walks the region's free list without the lock the allocator holds: read over and over it crashed a
   console. The core calls this at the first memory sample and for a state request, never on a period. */
void mcpprobe_v2_ctr_regions(uint32_t out[3])
{
	out[0] = osGetMemRegionFree(MEMREGION_APPLICATION);
	out[1] = osGetMemRegionFree(MEMREGION_SYSTEM);
	out[2] = osGetMemRegionFree(MEMREGION_BASE);
}

/* the probe thread, once per loop: a hang is also noticed when no idle thread runs, and the memory is read here, off the render
   thread, because mallinfo takes the malloc lock (S5). It is due every MCPPROBE_MEM_EVERY frame ends, and once at the start.
   The three region readings are not on that period (mcpprobe_v2_ctr_regions). */
void mcpprobe_v2_ctr_watch(void)
{
	mcpprobe_core *c = core();
	(void)mcpprobe_v2_gpu_watch(c, svcGetSystemTick(), MCPPROBE_GPU_HANG_MS);
	if (mcpprobe_v2_mem_due(c, MCPPROBE_MEM_EVERY)) {
		struct mallinfo mi = mallinfo();
		mcpprobe_v2_mem(c, linearSpaceFree(), vramSpaceFree(), (uint32_t)mi.uordblks);
	}
}
