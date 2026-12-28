/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe ctr layer: the public API (include/mcpprobe.h) on libctru. Compiled only with devkitARM and only in
   debug builds (-DTHREEDS_MCP_PROBE). Rules this file keeps (plan v3 and the three consults):
   - the probe thread is created inside mcpprobe_init (threadCreate allocates the stack: "no heap after init");
   - nothing here touches the GPU, and gspWaitFor* / C3D_FrameSync are never called;
   - the mailbox is aligned(8), never packed; 64-bit counters are ldrexd/strexd atomics in ARM state;
   - LightLock_TryLock returns 0 on SUCCESS (wrapped below as "1 = got it");
   - hooks only set flags; they make no FS call and take no lock. */
#include <3ds.h>

#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#include "../core/mcpprobe_core.h"
#include "../core/mcpprobe_port.h"
#include "../include/mcpprobe.h"
#include "../include/mcpprobe_cfg.h"
#include "mcpprobe_ctr.h"

#if defined(__thumb__)
#error "debugprobe must be built in ARM state (no -mthumb): in Thumb-1 every 64-bit atomic is a library call"
#endif
_Static_assert(__atomic_always_lock_free(8, 0), "u64 atomics must be inline ldrexd/strexd");

/* ---- the mailbox: one object in .bss, symbol mcpprobe_mailbox, 8-byte aligned ---- */
typedef struct __attribute__((aligned(8))) {
	mcpprobe_header hdr;
	mcpprobe_counters ctr;
	mcpprobe_pub pub;
	mcpprobe_ring_hdr ring;
	uint8_t log_data[MCPPROBE_LOG_BYTES];
#if MCPPROBE_FRAME_BYTES != 0
	mcpprobe_frame_hdr fhdr;
	uint8_t pixels[MCPPROBE_FRAME_BYTES];
#endif
} mcpprobe_mailbox_t;

#define MB_LAYOUT_TOTAL (0x1220u + 16u + MCPPROBE_LOG_BYTES + (MCPPROBE_FRAME_BYTES != 0 ? 32u + MCPPROBE_FRAME_BYTES : 0u))
_Static_assert(offsetof(mcpprobe_mailbox_t, ctr) == 0x100, "counters offset");
_Static_assert(offsetof(mcpprobe_mailbox_t, pub) == 0x900, "pub offset");
_Static_assert(offsetof(mcpprobe_mailbox_t, ring) == 0x1220, "log offset");
_Static_assert(sizeof(mcpprobe_mailbox_t) == MB_LAYOUT_TOTAL, "mailbox size equals the layout the core computes");
_Static_assert(_Alignof(mcpprobe_mailbox_t) >= 8, "mailbox alignment");

mcpprobe_mailbox_t mcpprobe_mailbox; /* zero-initialised: .bss; the core zeroes it again at init */

static uint8_t g_staging[MCPPROBE_STAGING_BYTES(MCPPROBE_LOG_BYTES)] __attribute__((aligned(8)));
static mcpprobe_core g_core;
static LightLock g_loglock;
static LightEvent g_wake;
static Thread g_thread;
static aptHookCookie g_cookie;
static volatile int g_stop;
static int g_inited, g_hooked, g_fs_ref;
static int g_core_id, g_tprio; /* the probe thread's core and priority: the sound drain thread takes the same */

mcpprobe_core *mcpprobe_ctr_core(void)
{
	return &g_core;
}

/* ---- platform callbacks ---- */
static uint64_t p_ticks(void *ctx)
{
	(void)ctx;
	return svcGetSystemTick();
}
static uint64_t p_wall(void *ctx)
{
	(void)ctx;
	return mcpprobe_ctr_wall_ms(); /* the real clock: a time override must not look like a clock jump */
}
static int p_active(void *ctx)
{
	(void)ctx;
	return aptIsActive() ? 1 : 0;
}
static int l_try(void *ctx)
{
	(void)ctx;
	return LightLock_TryLock(&g_loglock) == 0; /* 0 is SUCCESS */
}
static void l_unlock(void *ctx)
{
	(void)ctx;
	LightLock_Unlock(&g_loglock);
}

/* The default frame source: libctru's framebuffer of the screen / eye, with width and height swapped to "as shown"
   (gfxGetFramebuffer reports 240 x 400). The right eye exists only in 3D mode (gfxIs3D): in 2D the "right" buffer is the
   left one. The pixels are in the GSP layout. Nothing here touches the GPU. VRAM framebuffers are not read. */
static const void *default_getter(int screen, int eye, void *ctx, uint16_t *w, uint16_t *h, uint16_t *fmt, int *is3d)
{
	gfxScreen_t sc = screen == 0 ? GFX_TOP : GFX_BOTTOM;
	gfx3dSide_t side = (screen == 0 && eye == 1) ? GFX_RIGHT : GFX_LEFT;
	u16 fw = 0, fh = 0;
	u8 *fb;
	(void)ctx;
	fb = gfxGetFramebuffer(sc, side, &fw, &fh);
	if ((uintptr_t)fb >= OS_VRAM_VADDR && (uintptr_t)fb < OS_VRAM_VADDR + OS_VRAM_SIZE) {
		return NULL; /* a VRAM framebuffer: how the CPU may read it is unverified, so the answer is NO_FRAME */
	}
	*w = fh;
	*h = fw;
	*fmt = (uint16_t)gfxGetScreenFormat(sc);
	*is3d = (screen == 0 && gfxIs3D()) ? 1 : 0;
	return fb;
}

/* APT hooks run on the thread that runs aptMainLoop / aptJumpToHomeMenu: flags only (3.4). The final state follows the
   LAST hook. ONSLEEP is its own event (only a wake ends it); ONRESTORE is skipped on a plain WAKEUP, so the core also
   ends an ONSUSPEND (never a sleep) when two polls in a row see aptIsActive(). */
static void apt_cb(APT_HookType hook, void *param)
{
	(void)param;
	switch (hook) {
	case APTHOOK_ONSUSPEND:
		mcpprobe_core_apt_event(&g_core, MCPPROBE_APT_SUSPEND);
		break;
	case APTHOOK_ONSLEEP:
		mcpprobe_core_apt_event(&g_core, MCPPROBE_APT_SLEEP);
		mcpprobe_sense_ctr_real_sleep(); /* a hold in progress ends without telling the app twice */
		break;
	case APTHOOK_ONRESTORE:
	case APTHOOK_ONWAKEUP:
		mcpprobe_core_apt_event(&g_core, MCPPROBE_APT_WAKE);
		break;
	default:
		break;
	}
}

static void probe_main(void *arg)
{
	(void)arg;
	while (!__atomic_load_n(&g_stop, __ATOMIC_ACQUIRE)) {
		uint32_t ms = mcpprobe_core_tick(&g_core);
		mcpprobe_v2_ctr_watch();
		LightEvent_WaitTimeout(&g_wake, (s64)ms * 1000000LL); /* non-zero on timeout: either way, loop */
	}
}

/* ---- the API ---- */
int mcpprobe_init(const mcpprobe_config *cfg)
{
	mcpprobe_params p;
	char proc8[9];
	const char *pname = (cfg != NULL && cfg->proc_name != NULL) ? cfg->proc_name : "";
	int core = (cfg != NULL) ? cfg->core : MCPPROBE_CORE, off = (cfg != NULL && cfg->prio_offset > 0) ? cfg->prio_offset : MCPPROBE_PRIO_OFFSET;
	s32 prio = 0x30;
	int tprio;

	if (g_inited) {
		return 0;
	}
	memset(&p, 0, sizeof p);
	if (mcpprobe_proc8_from(pname, proc8) != 0) {
		proc8[0] = '\0'; /* the core sets init_error on an empty proc8 */
	}
	if (R_SUCCEEDED(fsInit())) { /* refcounted: the probe never closes the app's session */
		g_fs_ref = 1;
	}
	LightLock_Init(&g_loglock);
	LightEvent_Init(&g_wake, RESET_ONESHOT);

	p.mailbox = (uint8_t *)&mcpprobe_mailbox;
	p.mailbox_bytes = (uint32_t)sizeof mcpprobe_mailbox;
	p.log_size = MCPPROBE_LOG_BYTES;
	p.frame_cap = MCPPROBE_FRAME_BYTES;
	p.staging = g_staging;
	p.staging_bytes = (uint32_t)sizeof g_staging;
	p.chunk_bytes = MCPPROBE_CHUNK_BYTES;
	p.poll_ms = MCPPROBE_POLL_MS;
	p.pub_ms = MCPPROBE_PUB_MS;
	p.jump_ms = MCPPROBE_JUMP_MS;
	p.tick_hz = MCPPROBE_TICK_HZ;
	p.mem_regions = mcpprobe_v2_ctr_regions;
	p.proc8 = proc8;
	p.build_id = mcpprobe_build_id;
	p.nonce_seed = (uint32_t)svcGetSystemTick() ^ (uint32_t)(mcpprobe_ctr_wall_ms() >> 3);
	p.build_id_addr = (uint32_t)(uintptr_t)mcpprobe_build_id;
	p.mailbox_addr = (uint32_t)(uintptr_t)&mcpprobe_mailbox;
	p.plat.ctx = NULL;
	p.plat.ticks = p_ticks;
	p.plat.wall_ms = p_wall;
	p.plat.apt_active = p_active;
	p.plat.default_getter = default_getter;
	p.plat.point = NULL;
	mcpprobe_ctr_fs_fill(&p.plat);
	mcpprobe_override_ctr_params(&p);
	mcpprobe_snd_ctr_params(&p);
	mcpprobe_sense_ctr_params(&p);
	mcpprobe_feed_ctr_params(&p);
	p.lock.ctx = NULL;
	p.lock.try_lock = l_try;
	p.lock.unlock = l_unlock;

	if (mcpprobe_core_init(&g_core, &p) != 0) {
		return -1; /* the header, if it fits, has init_error set; the app runs on */
	}
	if (mcpprobe_ctr_fs_open() != 0) {
		MP_OR(&g_core.hdr->state, MCPPROBE_ST_INIT_ERROR);
		g_core.ok = 0;
		return -1;
	}

	/* priority: the main thread's + offset, clamped to the user range (a higher number is a lower priority) */
	if (R_FAILED(svcGetThreadPriority(&prio, CUR_THREAD_HANDLE))) {
		prio = 0x30;
	}
	tprio = (int)prio + off;
	if (tprio > 0x3F) {
		tprio = 0x3F;
	}
	if (tprio < 0x18) {
		tprio = 0x18;
	}
	if (core != -2 && core != 0 && core != 1) {
		core = -2; /* never core 2 or 3 */
	}
	g_thread = threadCreate(probe_main, NULL, MCPPROBE_STACK_BYTES, tprio, core, false);
	if (g_thread == NULL && core != -2) {
		g_thread = threadCreate(probe_main, NULL, MCPPROBE_STACK_BYTES, tprio, -2, false); /* the core-1 slot may be taken */
		core = -2;
	}
	if (g_thread == NULL) {
		MP_OR(&g_core.hdr->state, MCPPROBE_ST_INIT_ERROR);
		g_core.ok = 0;
		return -1;
	}
	g_core_id = core;
	g_tprio = tprio;
	mcpprobe_sense_ctr_hook(&g_cookie, apt_cb); /* registered from the main thread, before mcpprobe_start */
	g_hooked = 1;
	g_inited = 1;
	mcpprobe_stdout_install(); /* stdout and stderr to the debugger (no-op when MCPPROBE_STDOUT is 0) */
	mcpprobe_v2_ctr_init(core, tprio); /* ABI 1.1: the idle threads (counting starts at mcpprobe_start) */
	return 0;
}

int mcpprobe_boot_fields(char *buf, int cap)
{
	return mcpprobe_core_boot_fields(&g_core, buf, cap);
}

void mcpprobe_start(void)
{
	if (g_inited) {
		mcpprobe_core_start(&g_core);
		LightEvent_Signal(&g_wake);
		mcpprobe_v2_ctr_start();
		(void)mcpprobe_snd_ctr_start(g_core_id, g_tprio); /* ABI 1.4: the sound drain thread (a no-op when the tap is compiled out) */
	}
}

int mcpprobe_exit(void)
{
	Result rc;
	if (!g_inited) {
		return 0;
	}
	mcpprobe_stdout_flush();
	mcpprobe_snd_ctr_exit(); /* ABI 1.4: end a running capture (bits 0 and 5), clear the pointer, wait 10 ms ... */
	{
		/* ... then give the probe thread its tick to write the end chunk: after mcpprobe_core_stop no FS call starts */
		int waited;
		for (waited = 0; waited < 40 && mcpprobe_snd_ctr_pending(); waited++) {
			LightEvent_Signal(&g_wake);
			svcSleepThread(25000000LL); /* 25 ms x 40 = 1 s at most */
		}
	}
	mcpprobe_core_stop(&g_core); /* no FS call starts from here on; the tick ends at its next check */
	mcpprobe_v2_ctr_exit();
	__atomic_store_n(&g_stop, 1, __ATOMIC_RELEASE);
	LightEvent_Signal(&g_wake);
	rc = threadJoin(g_thread, (u64)(MCPPROBE_CHUNK_MS_MAX + MCPPROBE_POLL_MS) * 1000000ULL);
	if (R_FAILED(rc)) {
		return -1; /* timed out: touch nothing, never threadFree an unjoined thread, never close the archive */
	}
	threadFree(g_thread);
	g_thread = NULL;
	mcpprobe_core_finish(&g_core); /* the thread is gone: close an answer file it left open */
	if (g_hooked) {
		mcpprobe_sense_ctr_unhook(&g_cookie);
		g_hooked = 0;
	}
	mcpprobe_ctr_fs_close();
	if (g_fs_ref) {
		fsExit();
		g_fs_ref = 0;
	}
	g_inited = 0;
	return 0;
}

void mcpprobe_frame_end(void)
{
	mcpprobe_core_frame_end(&g_core);
	mcpprobe_v2_ctr_frame_end();
}

void mcpprobe_log(const char *fmt, ...)
{
	char buf[MCPPROBE_MAX_LINE]; /* formatted before the lock: the critical section is a memcpy */
	va_list ap;
	va_start(ap, fmt);
	vsnprintf(buf, sizeof buf, fmt, ap);
	va_end(ap);
	(void)mcpprobe_core_log(&g_core, buf);
}

int mcpprobe_counter(const char *name) { return mcpprobe_core_counter(&g_core, name); }
void mcpprobe_add(int idx, uint64_t d) { mcpprobe_core_add(&g_core, idx, d); }
void mcpprobe_set(int idx, uint64_t v) { mcpprobe_core_set(&g_core, idx, v); }
int mcpprobe_span(const char *name) { return mcpprobe_core_span(&g_core, name); }
void mcpprobe_span_begin(int idx) { mcpprobe_core_span_begin(&g_core, idx); }
void mcpprobe_span_end(int idx) { mcpprobe_core_span_end(&g_core, idx); }

void mcpprobe_capture_source(int screen, int eye, mcpprobe_getter g, void *ctx)
{
	mcpprobe_core_set_getter(&g_core, screen, eye, g, ctx);
}

void mcpprobe_busy(int on)
{
	mcpprobe_core_busy(&g_core, on);
}
