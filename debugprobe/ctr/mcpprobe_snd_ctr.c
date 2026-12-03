/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe ctr layer: the sound tap's libctru part (ABI 1.4, SOUND-WIFI-PLAN 2.1, 3.2, 3.4). The pure part is ../core/mcpprobe_snd.c.
   Rules this file keeps:
   - the capture ring, its ndspWaveBuf and both chunk buffers are static .bss, never heap and never freed (libctru's ndsp thread may
     still hold the ring after we clear the pointer);
   - the only code on the app's audio side is libctru's own copy per DSP frame: this file adds none;
   - the drain thread never waits on a lock and never makes an FS call (the probe thread writes the chunks);
   - `offset` is zeroed only while the capture pointer is NULL and after two DSP frames (m8, mcpprobe_snd_reset_ok). */
#include <3ds.h>

#include "../core/mcpprobe_core.h"
#include "../core/mcpprobe_core_int.h"
#include "../core/mcpprobe_port.h"
#include "../include/mcpprobe.h"
#include "../include/mcpprobe_cfg.h"
#include "mcpprobe_ctr.h"

#if MCPPROBE_SND

#define SND_STACK_BYTES 4096
#define SND_DRAIN_NS ((s64)MCPPROBE_SND_DRAIN_MS * 1000000LL)

static int16_t g_ring[MCPPROBE_SND_RING_FRAMES * 2] __attribute__((aligned(8)));
static uint8_t g_buf0[MCPPROBE_SND_CHUNK_MAX] __attribute__((aligned(8)));
static uint8_t g_buf1[MCPPROBE_SND_CHUNK_MAX] __attribute__((aligned(8)));
/* data_pcm16 and nsamples are set once, here; libctru writes `offset` (frames, wrapping at nsamples) and reads the rest */
static ndspWaveBuf g_cap = {.data_pcm16 = g_ring, .nsamples = MCPPROBE_SND_RING_FRAMES};
static Thread g_thread;
static volatile int g_stop;

void mcpprobe_snd_ctr_params(mcpprobe_params *p)
{
	p->snd_ring = g_ring;
	p->snd_ring_frames = MCPPROBE_SND_RING_FRAMES;
	p->snd_buf0 = g_buf0;
	p->snd_buf1 = g_buf1;
	p->snd_keep = MCPPROBE_SND_KEEP;
}

static uint32_t read_offset(void)
{
	return __atomic_load_n(&g_cap.offset, __ATOMIC_ACQUIRE);
}

/* one wake of the drain thread */
static void drain_once(mcpprobe_core *c)
{
	mcpprobe_snd *s = &c->snd;
	uint64_t now = svcGetSystemTick();
	uint32_t dry = 0xFFFFFFFFu;
	uint32_t off = read_offset();
	if (c->ctr != NULL && (MP_LD(&c->ctr->v2.v2_present) & MCPPROBE_V2_G_SOUND) != 0u) {
		dry = MP_LD(&c->ctr->v2.ndsp_dry); /* K9a's counter: present only when the app uses the wrapper */
	}
	/* the request is taken inside the drain; it bases the clip on `offset` at this wake, and the pointer is stored just after */
	mcpprobe_snd_drain(s, off, now, mcpprobe_i_suspended(c), dry, ndspGetDroppedFrames());
	if (mcpprobe_snd_ptr_wanted(s)) {
		ndspSetCapture(&g_cap); /* every wake: idempotent, and it re-arms after any ndspExit/ndspInit (M6) */
		if (!s->ptr_set) {
			mcpprobe_snd_ptr_set(s, 1, now);
		}
	} else if (s->ptr_set) {
		ndspSetCapture(NULL);
		mcpprobe_snd_ptr_set(s, 0, now);
	} else if (off != 0u && mcpprobe_snd_reset_ok(s, now)) {
		__atomic_store_n(&g_cap.offset, 0u, __ATOMIC_RELEASE); /* NULL state, two DSP frames after the clear: nothing writes it */
	}
}

static void drain_main(void *arg)
{
	mcpprobe_core *c = mcpprobe_ctr_core();
	(void)arg;
	while (!__atomic_load_n(&g_stop, __ATOMIC_ACQUIRE)) {
		if (c->ok && mcpprobe_snd_supported(&c->snd)) {
			drain_once(c);
		}
		svcSleepThread(SND_DRAIN_NS);
	}
}

int mcpprobe_snd_ctr_start(int core, int prio)
{
	mcpprobe_core *c = mcpprobe_ctr_core();
	if (g_thread != NULL || !c->ok || !mcpprobe_snd_supported(&c->snd)) {
		return 0;
	}
	g_stop = 0;
	g_thread = threadCreate(drain_main, NULL, SND_STACK_BYTES, prio, core, false);
	if (g_thread == NULL && core != -2) {
		g_thread = threadCreate(drain_main, NULL, SND_STACK_BYTES, prio, -2, false);
	}
	return g_thread != NULL ? 0 : -1; /* no drain thread: cmd 13 is answered, but no chunk ever comes (the end chunk is missing) */
}

/* mcpprobe_exit, after the probe thread is still running: end the capture (bits 0 and 5), clear the pointer, wait the 10 ms of m8 */
void mcpprobe_snd_ctr_exit(void)
{
	mcpprobe_core *c = mcpprobe_ctr_core();
	if (g_thread == NULL) {
		return;
	}
	__atomic_store_n(&g_stop, 1, __ATOMIC_RELEASE);
	if (R_FAILED(threadJoin(g_thread, 200000000ULL))) {
		return; /* the drain thread did not end: touch nothing, leave the pointer where it is (the ring is static) */
	}
	threadFree(g_thread);
	g_thread = NULL;
	mcpprobe_snd_end(&c->snd, svcGetSystemTick()); /* the drain thread is gone, so its fields are ours now */
	ndspSetCapture(NULL);
	mcpprobe_snd_ptr_set(&c->snd, 0, svcGetSystemTick());
	svcSleepThread(10000000LL); /* two DSP frames: an ndsp pass that already read the pointer has finished with the ring */
}

/* 1 while a chunk is waiting for the probe thread's write (READY or WRITING) */
int mcpprobe_snd_ctr_pending(void)
{
	mcpprobe_core *c = mcpprobe_ctr_core();
	int i;
	for (i = 0; i < 2; i++) {
		uint32_t st = __atomic_load_n(&c->snd.buf[i].state, __ATOMIC_ACQUIRE);
		if (st == MCPPROBE_SB_READY || st == MCPPROBE_SB_WRITING) {
			return 1;
		}
	}
	return 0;
}

/* mcpprobe_ndsp_queue and mcpprobe_snd_attach: store the pointer now, while a capture runs */
void mcpprobe_snd_attach(void)
{
	mcpprobe_core *c = mcpprobe_ctr_core();
	if (!c->ok || !mcpprobe_snd_ptr_wanted(&c->snd)) {
		return;
	}
	ndspSetCapture(&g_cap);
	if (!mcpprobe_snd_ptr_wanted(&c->snd)) { /* the capture ended meanwhile: take the pointer back (the drain thread's own clear may have run first) */
		ndspSetCapture(NULL);
	}
}

#else /* MCPPROBE_SND 0: compiled out; the app may call ndspSetCapture itself */

void mcpprobe_snd_ctr_params(mcpprobe_params *p)
{
	(void)p; /* the fields stay NULL: cmd 13 answers "unsupported" */
}
int mcpprobe_snd_ctr_start(int core, int prio)
{
	(void)core;
	(void)prio;
	return 0;
}
void mcpprobe_snd_ctr_exit(void) {}
int mcpprobe_snd_ctr_pending(void) { return 0; }
void mcpprobe_snd_attach(void) {}

#endif
