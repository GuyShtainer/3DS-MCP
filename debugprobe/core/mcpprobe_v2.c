/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the ABI 1.1 counters. See mcpprobe_v2.h. Compiled only into MCPPROBE=1 builds (the Makefile reaches this
   directory only there) and into the host tests. */
#include <string.h>

#include "mcpprobe_core_int.h"
#include "mcpprobe_v2.h"

static mcpprobe_counters_v2 *v2(mcpprobe_core *c)
{
	return &c->ctr->v2;
}

static void mark(mcpprobe_core *c, uint32_t groups)
{
	if (c->ok) {
		MP_OR(&v2(c)->v2_present, groups);
	}
}

/* ---- idle ---- */

void mcpprobe_v2_idle_acc_init(mcpprobe_core *c, mcpprobe_idle_acc *a, uint64_t now)
{
	a->last = now;
	a->flushed = now;
	a->total = 0u;
	a->gen = MP_LD(&c->v2.idle_gen);
}

void mcpprobe_v2_idle_flush(mcpprobe_core *c, int core, mcpprobe_idle_acc *a)
{
	if (c->ok && core >= 0 && core < 4 && a->gen == MP_LD(&c->v2.idle_gen)) {
		MP_ST(&v2(c)->idle_ticks[core], a->total);
	}
}

void mcpprobe_v2_idle_note(mcpprobe_core *c, int core, mcpprobe_idle_acc *a, uint64_t now, uint64_t gap_max, uint64_t flush_ticks)
{
	uint32_t gen;
	if (!c->ok || core < 0 || core >= 4) {
		return;
	}
	gen = MP_LD(&c->v2.idle_gen);
	if (gen != a->gen) { /* a new window began: what this thread had gathered belongs to the old one */
		a->gen = gen;
		a->total = 0u;
		a->last = now;
		a->flushed = now;
		return;
	}
	if (mcpprobe_v2_idle_active(c) && now >= a->last && now - a->last <= gap_max) {
		a->total += now - a->last;
	}
	a->last = now;
	if (now < a->flushed || now - a->flushed >= flush_ticks) {
		a->flushed = now;
		mcpprobe_v2_idle_flush(c, core, a);
	}
}

void mcpprobe_v2_idle_begin(mcpprobe_core *c, uint64_t now_ticks)
{
	int i;
	if (!c->ok) {
		return;
	}
	MP_ST(&c->v2.idle_run, 0u); /* the threads stop adding before the counts are cleared */
	MP_ADD(&c->v2.idle_gen, 1u);
	for (i = 0; i < 4; i++) {
		MP_ST(&v2(c)->idle_ticks[i], 0u);
	}
	MP_ST(&v2(c)->idle_until_ticks, 0u);
	MP_ST(&v2(c)->idle_since_ticks, now_ticks >= c->t0_ticks ? now_ticks - c->t0_ticks : 0u);
	MP_ST(&c->v2.idle_run, 1u);
}

void mcpprobe_v2_idle_end(mcpprobe_core *c, uint64_t now_ticks)
{
	uint64_t at;
	if (!c->ok || MP_LD(&c->v2.idle_run) != 1u) {
		MP_ST(&c->v2.idle_run, 0u); /* a stop that finds it stopped moves nothing */
		return;
	}
	MP_ST(&c->v2.idle_run, 0u);
	at = now_ticks >= c->t0_ticks ? now_ticks - c->t0_ticks : 0u;
	MP_ST(&v2(c)->idle_until_ticks, at == 0u ? 1u : at); /* 0 means "still counting", so a stop at tick 0 writes 1 */
}

int mcpprobe_v2_idle_running(const mcpprobe_core *c)
{
	return MP_LD(&c->v2.idle_run) == 1u;
}

int mcpprobe_v2_idle_active(const mcpprobe_core *c)
{
	return MP_LD(&c->v2.idle_run) == 1u && !mcpprobe_i_suspended(c);
}

void mcpprobe_v2_idle_present(mcpprobe_core *c)
{
	if (c->ok) {
		MP_ADD(&c->v2.idle_threads, 1u);
	}
	mark(c, MCPPROBE_V2_G_IDLE);
}

/* ---- memory ---- */

void mcpprobe_v2_mem_ask(mcpprobe_core *c)
{
	mcpprobe_counters_v2 *v;
	uint32_t r[3] = { 0, 0, 0 };
	if (!c->ok || c->p.mem_regions == NULL) {
		return;
	}
	v = v2(c);
	c->p.mem_regions(r);
	MP_ST(&v->mem_free[0], r[0]);
	MP_ST(&v->mem_free[1], r[1]);
	MP_ST(&v->mem_free[2], r[2]);
}

void mcpprobe_v2_mem(mcpprobe_core *c, uint32_t linear_free, uint32_t vram_free, uint32_t heap_used)
{
	mcpprobe_counters_v2 *v;
	if (!c->ok) {
		return;
	}
	v = v2(c);
	if ((MP_LD(&v->v2_present) & MCPPROBE_V2_G_MEM) == 0u) {
		mcpprobe_v2_mem_ask(c); /* the one reading that nobody asked for */
	}
	MP_ST(&v->linear_free, linear_free);
	MP_ST(&v->vram_free, vram_free);
	mcpprobe_i_max32(&v->heap_high_water, heap_used);
	mark(c, MCPPROBE_V2_G_MEM);
}

int mcpprobe_v2_mem_due(mcpprobe_core *c, uint32_t every)
{
	uint32_t frames;
	if (!c->ok || c->ctr == NULL) {
		return 0;
	}
	frames = (uint32_t)MP_LD(&c->ctr->frames);
	if ((MP_LD(&v2(c)->v2_present) & MCPPROBE_V2_G_MEM) == 0u || frames - c->v2.last_mem_frame >= every) {
		c->v2.last_mem_frame = frames;
		return 1;
	}
	return 0;
}

/* ---- sound ---- */

void mcpprobe_v2_ndsp_queue(mcpprobe_core *c, int chn, uint32_t pending_before)
{
	if (!c->ok || chn < 0 || chn >= MCPPROBE_V2_NDSP_CHN) {
		return;
	}
	MP_ADD(&v2(c)->ndsp_queued, 1u);
	if (pending_before > 0u) {
		c->v2.ndsp_stream[chn] = 1u; /* a buffer queued behind another: this channel streams */
	} else if (c->v2.ndsp_stream[chn] != 0u) {
		MP_ADD(&v2(c)->ndsp_late, 1u); /* it arrives after the streaming channel had run out */
	}
	c->v2.ndsp_seen[chn] = 1u;
	c->v2.ndsp_dry[chn] = 0u; /* refilled: a new gap counts again */
	mark(c, MCPPROBE_V2_G_SOUND);
}

void mcpprobe_v2_ndsp_check(mcpprobe_core *c, int chn, uint32_t pending)
{
	if (!c->ok || chn < 0 || chn >= MCPPROBE_V2_NDSP_CHN) {
		return;
	}
	if (pending == 0u && c->v2.ndsp_stream[chn] != 0u && c->v2.ndsp_dry[chn] == 0u) {
		c->v2.ndsp_dry[chn] = 1u;
		MP_ADD(&v2(c)->ndsp_dry, 1u);
		mark(c, MCPPROBE_V2_G_SOUND);
	}
}

void mcpprobe_v2_ndsp_peak(mcpprobe_core *c, uint32_t level)
{
	mcpprobe_counters_v2 *v;
	uint16_t cur;
	if (!c->ok) {
		return;
	}
	v = v2(c);
	if (level > 0xFFFFu) {
		level = 0xFFFFu;
	}
	__atomic_store_n(&v->ndsp_peak_last, (uint16_t)level, __ATOMIC_RELAXED);
	cur = __atomic_load_n(&v->ndsp_peak_max, __ATOMIC_RELAXED);
	while ((uint16_t)level > cur && !__atomic_compare_exchange_n(&v->ndsp_peak_max, &cur, (uint16_t)level, 0, __ATOMIC_RELAXED, __ATOMIC_RELAXED)) {
	}
	mark(c, MCPPROBE_V2_G_SOUND);
}

/* ---- GPU ---- */

void mcpprobe_v2_gpu_time(mcpprobe_core *c, uint32_t us)
{
	if (!c->ok) {
		return;
	}
	MP_ST(&v2(c)->gpu_us_last, us);
	mcpprobe_i_max32(&v2(c)->gpu_us_max, us);
	mark(c, MCPPROBE_V2_G_GPU);
}

void mcpprobe_v2_gpu_begin(mcpprobe_core *c, uint64_t now_ticks)
{
	MP_ST(&c->v2.gpu_t0, now_ticks);
	MP_ST(&c->v2.gpu_reported, 0u);
	MP_ST_REL(&c->v2.gpu_in, 1u); /* gpu_t0 and gpu_reported are visible before the flag (O3) */
	mark(c, MCPPROBE_V2_G_GPU);
}

void mcpprobe_v2_gpu_end(mcpprobe_core *c)
{
	MP_ST(&c->v2.gpu_in, 0u);
}

int mcpprobe_v2_guarded(mcpprobe_core *c, int (*call)(void *ctx), void *ctx, uint64_t (*now)(void))
{
	int r;
	mcpprobe_v2_gpu_begin(c, now());
	r = call(ctx);
	mcpprobe_v2_gpu_end(c);
	return r;
}

int mcpprobe_v2_gpu_watch(mcpprobe_core *c, uint64_t now_ticks, uint32_t hang_ms)
{
	uint64_t t0, limit;
	uint32_t zero = 0u;
	if (!c->ok || MP_LD_ACQ(&c->v2.gpu_in) != 1u) {
		return 0;
	}
	if (mcpprobe_i_suspended(c)) {
		/* a console asleep inside the call is not a hang (N7); re-base so the sleep is not counted after the wake (O4) */
		MP_ST(&c->v2.gpu_t0, now_ticks);
		return 0;
	}
	t0 = MP_LD(&c->v2.gpu_t0);
	limit = (uint64_t)hang_ms * c->p.tick_hz / 1000u;
	if (now_ticks < t0 || now_ticks - t0 < limit) {
		return 0;
	}
	/* once per call, even when two threads watch */
	if (!__atomic_compare_exchange_n(&c->v2.gpu_reported, &zero, 1u, 0, __ATOMIC_RELAXED, __ATOMIC_RELAXED)) {
		return 0;
	}
	MP_ST(&v2(c)->gpu_hang_frame, (uint32_t)MP_LD(&c->ctr->frames));
	MP_ADD(&v2(c)->gpu_hang_count, 1u);
	mark(c, MCPPROBE_V2_G_GPU);
	return 1;
}

/* ---- clock, steps, self-tests ---- */

void mcpprobe_v2_clock(mcpprobe_core *c, int mode, int l2_on, int core2_claimed)
{
	mcpprobe_counters_v2 *v;
	if (!c->ok) {
		return;
	}
	v = v2(c);
	__atomic_store_n(&v->clock_mode, (uint8_t)(mode != 0), __ATOMIC_RELAXED);
	__atomic_store_n(&v->l2_on, (uint8_t)(l2_on != 0), __ATOMIC_RELAXED);
	__atomic_store_n(&v->core2_claimed, (uint8_t)(core2_claimed != 0), __ATOMIC_RELAXED);
	mark(c, MCPPROBE_V2_G_CLOCK);
}

void mcpprobe_v2_step(mcpprobe_core *c, const char *name)
{
	mcpprobe_counters_v2 *v;
	char buf[MCPPROBE_V2_STEP_NAME];
	size_t i;
	if (!c->ok || name == NULL) {
		return;
	}
	v = v2(c);
	memset(buf, 0, sizeof buf);
	for (i = 0; i < MCPPROBE_V2_STEP_NAME - 1u && name[i] != '\0'; i++) {
		buf[i] = (name[i] >= 0x20 && name[i] < 0x7F) ? name[i] : '?';
	}
	__atomic_fetch_add(&v->step_seq, 1u, __ATOMIC_ACQ_REL); /* odd: the name is being written (N1) */
	for (i = 0; i < MCPPROBE_V2_STEP_NAME; i++) {
		__atomic_store_n((uint8_t *)&v->step_name[i], (uint8_t)buf[i], __ATOMIC_RELAXED);
	}
	__atomic_fetch_add(&v->step_seq, 1u, __ATOMIC_RELEASE); /* even: whole */
	mark(c, MCPPROBE_V2_G_STEPS);
}

void mcpprobe_v2_selftest(mcpprobe_core *c, int i, int ok)
{
	if (!c->ok || i < 0 || i >= (int)MCPPROBE_V2_SELFTESTS) {
		return;
	}
	__atomic_store_n(&v2(c)->selftest[i], (uint8_t)(ok ? 1 : 2), __ATOMIC_RELAXED);
	mark(c, MCPPROBE_V2_G_SELFTEST);
}

void mcpprobe_v2_reset(mcpprobe_core *c)
{
	/* O8: these flags are cleared without the wave-buffer lock (it lives in the port layer). A queue or check that races
	 * this clear can lose a flag, which costs at most one count. */
	if (c->ok) {
		__atomic_store_n(&v2(c)->ndsp_peak_max, (uint16_t)0, __ATOMIC_RELAXED);
		memset(c->v2.ndsp_seen, 0, sizeof c->v2.ndsp_seen); /* "since the last reset" */
		memset(c->v2.ndsp_stream, 0, sizeof c->v2.ndsp_stream);
		memset(c->v2.ndsp_dry, 0, sizeof c->v2.ndsp_dry);
	}
}
