/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the frame hash ring and the touch log (ABI 1.3). See mcpprobe_fring.h and ../ABI.md.

   Write protocol of one ring entry (app thread): its `frame` field is set to 0xFFFFFFFF first, the total is bumped, the other
   fields are written, and `frame` is written last, each step after a barrier. A reader (the probe thread's dump) that copies the
   entries and then reads the total again can tell an entry that was being written (frame 0xFFFFFFFF) and an entry whose slot
   was written again during the copy (its index is below total - cap): both are dropped, never guessed. */
#include <string.h>

#include "mcpprobe_core_int.h"
#include "mcpprobe_crc.h"

static int pow2_in(uint32_t n, uint32_t lo, uint32_t hi)
{
	return n >= lo && n <= hi && (n & (n - 1u)) == 0u;
}

void mcpprobe_i_fring_init(mcpprobe_core *c)
{
	mcpprobe_fring *f = &c->fr;
	mcpprobe_counters_v2 *v = &c->ctr->v2;
	if (c->p.ring_buf != NULL && pow2_in(c->p.ring_frames, MCPPROBE_FR_MIN_CAP, MCPPROBE_FR_MAX_CAP)) {
		f->fr = c->p.ring_buf;
		f->fr_cap = c->p.ring_frames;
		memset(f->fr, 0, (size_t)f->fr_cap * sizeof *f->fr);
	}
	if (c->p.touch_buf != NULL && pow2_in(c->p.touch_frames, 1u, MCPPROBE_TR_MAX_CAP)) {
		f->tr = c->p.touch_buf;
		f->tr_cap = c->p.touch_frames;
		memset(f->tr, 0, (size_t)f->tr_cap * sizeof *f->tr);
	}
	if (f->fr_cap != 0u || f->tr_cap != 0u) {
		v->ring_cap = f->fr_cap;
		v->touch_cap = f->tr_cap;
		v->v2_present |= MCPPROBE_V2_G_RING; /* the group is meaningful only in a build that has a ring or a log */
	}
}

/* ---------------------------------------------------------------- the touch log (scan, app thread) */

void mcpprobe_core_scan(mcpprobe_core *c, uint32_t real_held, uint16_t real_tx, uint16_t real_ty, int16_t real_cx, int16_t real_cy)
{
	mcpprobe_fring *f = &c->fr;
	mcpprobe_ovr *o = &c->ovr;
	uint32_t down, was;
	mcpprobe_ovr_scan_at(o, mcpprobe_i_ticks(c), real_held, real_tx, real_ty, real_cx, real_cy);
	f->scan_count++;
	if (!c->ok || f->tr_cap == 0u) {
		return;
	}
	down = (o->cur_held & MCPPROBE_KEY_TOUCH) != 0u;
	was = f->touch_prev;
	f->touch_prev = down;
	f->touch_last = 0u;
	if (down || was) { /* only the down frames and the one frame where it goes up */
		uint32_t idx = f->tr_total;
		mcpprobe_tr_entry *e = &f->tr[idx & (f->tr_cap - 1u)];
		MP_ST(&e->frame, MCPPROBE_ENTRY_BUSY);
		__atomic_thread_fence(__ATOMIC_RELEASE);
		MP_ST_REL(&f->tr_total, idx + 1u);
		__atomic_thread_fence(__ATOMIC_RELEASE);
		e->rx = down ? o->cur_tx : MCPPROBE_TOUCH_UP;
		e->ry = down ? o->cur_ty : MCPPROBE_TOUCH_UP;
		e->mx = MCPPROBE_TOUCH_UP;
		e->my = MCPPROBE_TOUCH_UP;
		__atomic_thread_fence(__ATOMIC_RELEASE);
		MP_ST_REL(&e->frame, f->scan_count);
		MP_ST(&c->ctr->v2.touch_total, idx + 1u);
		MP_ST(&c->ctr->v2.touch_head, (idx + 1u) & (f->tr_cap - 1u));
		if (down) {
			f->touch_last = idx + 1u;
			f->touch_last_frame = f->scan_count;
		}
	}
}

void mcpprobe_core_touch_mapped(mcpprobe_core *c, int x, int y)
{
	mcpprobe_fring *f = &c->fr;
	if (!c->ok || f->tr_cap == 0u || f->touch_last == 0u || f->touch_last_frame != f->scan_count) {
		return; /* this frame's scan logged no down entry: nothing to attach the point to */
	}
	f->tr[(f->touch_last - 1u) & (f->tr_cap - 1u)].mx = (uint16_t)(x < 0 ? 0 : (x > 0xFFFE ? 0xFFFE : x));
	f->tr[(f->touch_last - 1u) & (f->tr_cap - 1u)].my = (uint16_t)(y < 0 ? 0 : (y > 0xFFFE ? 0xFFFE : y));
}

/* ---------------------------------------------------------------- the hashes (app thread) */

void mcpprobe_core_frame_hash(mcpprobe_core *c, int slot, const void *buf, size_t len)
{
	mcpprobe_fring *f = &c->fr;
	uint64_t t0;
	if (!c->ok || f->fr_cap == 0u || slot < 0 || slot > 3 || buf == NULL) {
		return;
	}
	t0 = mcpprobe_i_ticks(c);
	f->hash[slot] = mcpprobe_crc32(0, buf, len);
	f->slot_mask |= 1u << slot;
	f->gpu_mask &= ~(1u << slot);
	f->hash_ticks += mcpprobe_i_ticks(c) - t0;
}

void mcpprobe_core_frame_hash_gpu(mcpprobe_core *c, int slot)
{
	mcpprobe_fring *f = &c->fr;
	if (!c->ok || f->fr_cap == 0u || slot < 0 || slot > 3) {
		return;
	}
	f->hash[slot] = 0u;
	f->slot_mask &= ~(1u << slot);
	f->gpu_mask |= 1u << slot;
}

void mcpprobe_core_hash_screens(mcpprobe_core *c, int on)
{
	if (!c->ok || c->fr.fr_cap == 0u) {
		return;
	}
	MP_ST(&c->fr.screens_on, on ? 1u : 0u);
	if (on) {
		MP_OR(&c->ctr->v2.hash_flags, MCPPROBE_HF_SCREENS);
	} else {
		MP_AND(&c->ctr->v2.hash_flags, ~MCPPROBE_HF_SCREENS);
	}
}

/* a screen's framebuffer into slot 4 (top, left eye) or 5 (bottom): through the getter set for it, else the default frame source;
   a source with no linear buffer (a VRAM one) gives hash_flags bit 2 and no hash */
static void hash_screen(mcpprobe_core *c, int screen)
{
	mcpprobe_fring *f = &c->fr;
	int g = screen * 2;
	mcpprobe_getter get = c->getters[g] != NULL ? c->getters[g] : c->p.plat.default_getter;
	void *ctx = c->getters[g] != NULL ? c->getter_ctx[g] : c->p.plat.default_getter_ctx;
	uint16_t w = 0, h = 0, fmt = 0;
	int is3d = 0;
	const void *px;
	static const uint32_t bpp[5] = {4u, 3u, 2u, 2u, 2u};
	uint32_t slot = screen == 0 ? MCPPROBE_FR_SLOT_TOP : MCPPROBE_FR_SLOT_BOTTOM;
	px = get != NULL ? get(screen, 0, ctx, &w, &h, &fmt, &is3d) : NULL;
	if (px == NULL || fmt >= 5u || w == 0u || h == 0u) {
		MP_OR(&c->ctr->v2.hash_flags, MCPPROBE_HF_NONLINEAR);
		return;
	}
	f->hash[slot] = mcpprobe_crc32(0, px, (size_t)w * h * bpp[fmt]);
	f->slot_mask |= 1u << slot;
}

/* ---------------------------------------------------------------- the ring (frame end, app thread) */

void mcpprobe_i_fring_frame_end(mcpprobe_core *c, uint64_t t)
{
	mcpprobe_fring *f = &c->fr;
	mcpprobe_counters_v2 *v = &c->ctr->v2;
	mcpprobe_ovr *o = &c->ovr;
	mcpprobe_fr_entry *e;
	uint64_t d = c->have_last_frame ? t - c->last_frame_ticks : 0u;
	uint32_t idx, i, delta = d > 0xFFFFFFFFu ? 0xFFFFFFFFu : (uint32_t)d; /* saturates: "16 s or more", never a length */
	if (f->fr_cap == 0u) {
		return;
	}
	if (MP_LD(&f->frozen) == 1u) {
		f->slot_mask = f->gpu_mask = 0u;
		f->hash_ticks = 0u;
		return;
	}
	if (MP_LD(&f->screens_on) == 1u) {
		uint64_t t0 = mcpprobe_i_ticks(c);
		hash_screen(c, 0);
		hash_screen(c, 1);
		f->hash_ticks += mcpprobe_i_ticks(c) - t0;
	}
	if (f->slot_mask != 0u) { /* the cost per frame that hashed anything */
		uint32_t cost = f->hash_ticks > 0xFFFFFFFFu ? 0xFFFFFFFFu : (uint32_t)f->hash_ticks;
		mcpprobe_i_max32(&v->hash_ticks_max, cost);
		(void)__atomic_fetch_add(&v->hash_ticks_sum, f->hash_ticks, __ATOMIC_RELAXED);
		MP_ADD(&v->hash_frames, 1u);
	}
	idx = f->fr_total;
	e = &f->fr[idx & (f->fr_cap - 1u)];
	MP_ST(&e->frame, MCPPROBE_ENTRY_BUSY);
	__atomic_thread_fence(__ATOMIC_RELEASE);
	MP_ST_REL(&f->fr_total, idx + 1u);
	__atomic_thread_fence(__ATOMIC_RELEASE);
	e->tick_delta = delta;
	e->script_frame = o->cur_script_idx;
	e->slot_mask = (uint16_t)f->slot_mask;
	e->gpu_mask = (uint16_t)f->gpu_mask;
	for (i = 0; i < MCPPROBE_FR_SLOTS; i++) {
		e->hash[i] = (f->slot_mask & (1u << i)) != 0u ? f->hash[i] : 0u;
	}
	__atomic_thread_fence(__ATOMIC_RELEASE);
	MP_ST_REL(&e->frame, f->scan_count);
	MP_ST(&v->ring_total, idx + 1u);
	MP_ST(&v->ring_head, (idx + 1u) & (f->fr_cap - 1u));
	f->slot_mask = f->gpu_mask = 0u;
	f->hash_ticks = 0u;
	if (MP_LD(&o->freeze_arm) == 1u && MP_LD(&o->finished) == 1u) {
		/* the script's last frame has an entry: freeze here, until the next dump (cmd 10) reads the ring */
		MP_ST(&o->freeze_arm, 0u);
		MP_ST(&f->frozen, 1u);
		MP_OR(&v->hash_flags, MCPPROBE_HF_FROZEN);
	}
}

void mcpprobe_i_fring_publish(mcpprobe_core *c)
{
	mcpprobe_counters_v2 *v = &c->ctr->v2;
	if ((MP_LD(&v->v2_present) & MCPPROBE_V2_G_RING) != 0u) {
		__atomic_store_n(&v->script_first_tick, c->ovr.first_tick, __ATOMIC_RELAXED);
	}
}
