/* SPDX-License-Identifier: GPL-3.0-or-later */
/* ABI 1.3 (KIT-PLAN 2.K9c): the frame hash ring, the touch log, the dump (cmds 10 and 11), the screen slots (cmd 12), the saturating
   tick_delta, script header v2 (start_tick, the freeze flag), crc32_combine, the counters layout. */
#include <stddef.h>

#include "rig.h"
#include "mcpprobe_fring.h"
#include "mcpprobe_override.h"
#include "mcpprobe_v2.h"

#define S1 0x22222222u
#define HZ 268111856u

static void ready(rig *r, uint32_t ring, uint32_t touch, uint32_t script)
{
	rig_opts o;
	rig_opts_default(&o);
	o.ring_frames = ring;
	o.touch_frames = touch;
	o.script_frames = script;
	CHECK_EQ(rig_init(r, &o), 0);
	rig_set_ms(r, 1000);
	rig_start(r);
	rig_session(r, S1);
	rig_advance(r, 250);
}

/* one app frame: `dt` ticks pass, the scan runs with `held`, the frame ends */
static void frame_at(rig *r, uint64_t dt, uint32_t held)
{
	r->f.ticks += dt;
	mcpprobe_core_scan(&r->core, held, 11, 22, 0, 0);
	mcpprobe_core_frame_end(&r->core);
}

static void frames(rig *r, uint32_t n)
{
	uint32_t i;
	for (i = 0; i < n; i++) {
		frame_at(r, HZ / 60u, 0);
	}
}

typedef struct {
	int ok;
	uint32_t count, h0, h1, cap, ecrc, flags, ticks_max, frames, tick_hz, eb;
	uint64_t ticks_sum, first_tick;
	const uint8_t *ent;
	uint32_t result;
} dumpinfo;

static uint32_t g_seq = 100;

static void ask_dump(rig *r, int cmd, uint32_t arg, dumpinfo *d)
{
	reqspec s;
	ffile *f;
	mcpprobe_resp_hdr rh;
	const uint8_t *p;
	uint32_t seq = ++g_seq;
	memset(d, 0, sizeof *d);
	memset(&s, 0, sizeof s);
	s.cmd = cmd;
	s.session = S1;
	s.seq = seq;
	s.nonce = rig_hdr(r)->boot_nonce;
	s.arg = arg;
	s.exp = rig_ms(r) + 3000;
	rig_put_req(r, &s);
	rig_tick_adv(r);
	f = rig_rsp(r, S1, seq);
	if (f == NULL || mcpprobe_resp_check(f->data, f->len, &rh) != 0) {
		return;
	}
	d->result = rh.result;
	if (rh.result != MCPPROBE_RES_OK || rh.payload_bytes < MCPPROBE_DUMP_HDR_BYTES) {
		return;
	}
	p = f->data + MCPPROBE_RESP_HDR_BYTES;
	d->eb = mcpprobe_get_u32(p + 8);
	d->count = mcpprobe_get_u32(p + 12);
	d->h0 = mcpprobe_get_u32(p + 16);
	d->h1 = mcpprobe_get_u32(p + 20);
	d->cap = mcpprobe_get_u32(p + 24);
	d->ecrc = mcpprobe_get_u32(p + 28);
	d->flags = mcpprobe_get_u32(p + 32);
	d->ticks_max = mcpprobe_get_u32(p + 36);
	d->ticks_sum = (uint64_t)mcpprobe_get_u32(p + 44) << 32 | mcpprobe_get_u32(p + 40);
	d->frames = mcpprobe_get_u32(p + 48);
	d->tick_hz = mcpprobe_get_u32(p + 52);
	d->first_tick = (uint64_t)mcpprobe_get_u32(p + 60) << 32 | mcpprobe_get_u32(p + 56);
	d->ent = p + MCPPROBE_DUMP_HDR_BYTES;
	d->ok = memcmp(p, cmd == MCPPROBE_CMD_DUMP_FRAMES ? "MCDF" : "MCDT", 4) == 0 && rh.payload_bytes == MCPPROBE_DUMP_HDR_BYTES + d->count * d->eb &&
	        mcpprobe_crc32(0, d->ent, d->count * d->eb) == d->ecrc;
}

static mcpprobe_fr_entry fr_at(const dumpinfo *d, uint32_t i)
{
	mcpprobe_fr_entry e;
	memcpy(&e, d->ent + (size_t)i * MCPPROBE_FR_ENTRY_BYTES, sizeof e);
	return e;
}

/* the reader's drop rule (the Python reader's twin): an entry is kept unless it was being written or was overwritten */
static int kept(const dumpinfo *d, uint32_t idx, uint32_t frame)
{
	return frame != MCPPROBE_ENTRY_BUSY && !(d->h1 > d->cap && idx < d->h1 - d->cap);
}

/* ---- the layout ---- */
static void test_fr_layout(void)
{
	CHECK_EQ(offsetof(mcpprobe_counters_v2, ring_head), 0x510 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, ring_total), 0x514 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, touch_head), 0x518 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, touch_total), 0x51C - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, ring_cap), 0x520 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, touch_cap), 0x524 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, hash_flags), 0x528 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, hash_ticks_max), 0x52C - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, hash_ticks_sum), 0x530 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, script_first_tick), 0x538 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, hash_frames), 0x540 - 0x440);
	CHECK_EQ(MCPPROBE_ABI_MINOR, 7);
	CHECK_EQ(MCPPROBE_CMD_DUMP_FRAMES, 10);
	CHECK_EQ(MCPPROBE_CMD_DUMP_TOUCHES, 11);
	CHECK_EQ(MCPPROBE_CMD_HASH_SCREENS, 12);
}

static void test_fr_crc_combine(void)
{
	uint8_t a[300], b[777];
	uint32_t i;
	for (i = 0; i < sizeof a; i++) a[i] = (uint8_t)(i * 5u + 1u);
	for (i = 0; i < sizeof b; i++) b[i] = (uint8_t)(i * 11u + 7u);
	CHECK_EQ(mcpprobe_crc32_combine(mcpprobe_crc32(0, a, sizeof a), mcpprobe_crc32(0, b, sizeof b), sizeof b),
	         mcpprobe_crc32(mcpprobe_crc32(0, a, sizeof a), b, sizeof b));
	CHECK_EQ(mcpprobe_crc32_combine(mcpprobe_crc32(0, a, sizeof a), 0, 0), mcpprobe_crc32(0, a, sizeof a));
}

/* ---- the ring ---- */
static void test_fr_ring_wraps_in_order(void)
{
	rig r;
	dumpinfo d;
	uint32_t i;
	ready(&r, 256, 64, 0);
	CHECK_EQ(rig_ctr(&r)->v2.ring_cap, 256);
	CHECK_EQ(rig_ctr(&r)->v2.touch_cap, 64);
	CHECK((rig_ctr(&r)->v2.v2_present & MCPPROBE_V2_G_RING) != 0);
	for (i = 0; i < 700; i++) {
		mcpprobe_core_frame_hash(&r.core, 0, &i, sizeof i);
		frame_at(&r, HZ / 60u, 0);
	}
	CHECK_EQ(rig_ctr(&r)->v2.ring_total, 700);
	CHECK_EQ(rig_ctr(&r)->v2.ring_head, 700 & 255);
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 0, &d);
	CHECK(d.ok);
	CHECK_EQ(d.count, 256);
	CHECK_EQ(d.h0, 700);
	CHECK_EQ(d.h1, 700);
	CHECK_EQ(d.cap, 256);
	CHECK_EQ(d.tick_hz, HZ);
	for (i = 0; d.ok && i < d.count; i++) {
		mcpprobe_fr_entry e = fr_at(&d, i);
		uint32_t idx = d.h0 - d.count + i;
		CHECK_EQ(e.frame, idx + 1);           /* the scan count including this frame's scan */
		CHECK_EQ(e.slot_mask, 1);
		CHECK_EQ(e.hash[0], mcpprobe_crc32(0, &idx, sizeof idx));
		CHECK_EQ(e.hash[1], 0);
	}
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 10, &d); /* the last ten only */
	CHECK(d.ok);
	CHECK_EQ(d.count, 10);
	CHECK_EQ(fr_at(&d, 9).frame, 700);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

static void test_fr_tick_delta(void)
{
	rig r;
	dumpinfo d;
	ready(&r, 256, 0, 0);
	frame_at(&r, HZ / 60u, 0);               /* the first frame has no predecessor: 0 */
	frame_at(&r, HZ / 60u, 0);
	frame_at(&r, 2u * (HZ / 30u), 0);        /* a long frame */
	frame_at(&r, (uint64_t)HZ * 20u, 0);     /* a 20 s gap: 5.3e9 ticks, past 32 bits */
	frame_at(&r, HZ / 60u, 0);
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 0, &d);
	CHECK(d.ok);
	CHECK_EQ(d.count, 5);
	CHECK_EQ(fr_at(&d, 0).tick_delta, 0);
	CHECK_EQ(fr_at(&d, 1).tick_delta, HZ / 60u);
	CHECK_EQ(fr_at(&d, 2).tick_delta, 2u * (HZ / 30u));
	CHECK_EQ(fr_at(&d, 3).tick_delta, 0xFFFFFFFFu); /* saturated, not wrapped to 1.0e9 */
	CHECK_EQ(fr_at(&d, 4).tick_delta, HZ / 60u);
	rig_free(&r);
}

/* the writer overwrites slots while the dump is being copied: the reader's rule drops them, and what it keeps is never mixed */
static void burst_cb(fake *f, int op)
{
	static int done;
	rig *r = (rig *)f->user;
	if (op == OP_WRITE && !done && r != NULL) {
		done = 1;
		for (uint32_t i = 0; i < 100; i++) {
			frame_at(r, 1000, 0); /* short frames: the request must not expire */
		}
	} else if (op == OP_OPEN_W) {
		done = 0;
	}
}

static void test_fr_drop_rule_overwritten_during_copy(void)
{
	rig r;
	dumpinfo d;
	uint32_t i, kept_n = 0;
	ready(&r, 256, 0, 0);
	frames(&r, 600);
	r.f.user = &r;
	r.f.on_op = burst_cb;
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 0, &d);
	r.f.on_op = NULL;
	CHECK(d.ok);
	CHECK_EQ(d.h0, 600);
	CHECK_EQ(d.h1, 700);
	CHECK_EQ(d.count, 256);
	for (i = 0; d.ok && i < d.count; i++) {
		mcpprobe_fr_entry e = fr_at(&d, i);
		uint32_t idx = d.h0 - d.count + i;
		if (kept(&d, idx, e.frame)) {
			kept_n++;
			CHECK_EQ(e.frame, idx + 1); /* every kept entry is the frame it says */
		}
	}
	CHECK(kept_n > 0 && kept_n < d.count); /* the early chunk survived, the later ones were dropped */
	rig_free(&r);
}

static void test_fr_drop_rule_busy_entry(void)
{
	rig r;
	dumpinfo d;
	ready(&r, 256, 0, 0);
	frames(&r, 300);
	r.ring_buf[299 & 255].frame = MCPPROBE_ENTRY_BUSY; /* the writer is inside this entry */
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 8, &d);
	CHECK(d.ok);
	CHECK_EQ(fr_at(&d, 7).frame, MCPPROBE_ENTRY_BUSY);
	CHECK(!kept(&d, d.h0 - 1, fr_at(&d, 7).frame));
	CHECK(kept(&d, d.h0 - 2, fr_at(&d, 6).frame));
	rig_free(&r);
}

/* ---- the hash slots and the screens ---- */
static void test_fr_slots_and_cost(void)
{
	rig r;
	dumpinfo d;
	uint8_t buf[64];
	mcpprobe_fr_entry e;
	memset(buf, 9, sizeof buf);
	ready(&r, 256, 0, 0);
	r.f.ms_per_call = 0;
	mcpprobe_core_frame_hash(&r.core, 1, buf, sizeof buf);
	mcpprobe_core_frame_hash(&r.core, 2, buf, 32);
	mcpprobe_core_frame_hash_gpu(&r.core, 3);
	mcpprobe_core_frame_hash(&r.core, 4, buf, 8);  /* out of range: ignored */
	mcpprobe_core_frame_hash(&r.core, -1, buf, 8);
	frame_at(&r, HZ / 60u, 0);
	frame_at(&r, HZ / 60u, 0);                       /* nothing hashed: the masks start clean */
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 0, &d);
	CHECK(d.ok);
	e = fr_at(&d, 0);
	CHECK_EQ(e.slot_mask, 6);
	CHECK_EQ(e.gpu_mask, 8);
	CHECK_EQ(e.hash[1], mcpprobe_crc32(0, buf, 64));
	CHECK_EQ(e.hash[2], mcpprobe_crc32(0, buf, 32));
	CHECK_EQ(e.hash[3], 0);
	e = fr_at(&d, 1);
	CHECK_EQ(e.slot_mask, 0);
	CHECK_EQ(e.gpu_mask, 0);
	CHECK_EQ(d.frames, 1);                          /* only the frame that hashed counts */
	/* a slot hashed on the CPU after being gpu is no longer gpu */
	mcpprobe_core_frame_hash_gpu(&r.core, 0);
	mcpprobe_core_frame_hash(&r.core, 0, buf, 4);
	frame_at(&r, HZ / 60u, 0);
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 1, &d);
	CHECK_EQ(fr_at(&d, 0).gpu_mask, 0);
	CHECK_EQ(fr_at(&d, 0).slot_mask, 1);
	rig_free(&r);
}

static void test_fr_hash_cost_counters(void)
{
	rig r;
	dumpinfo d;
	uint8_t buf[16] = {1};
	ready(&r, 256, 0, 0);
	/* a hash call that takes 100 ticks, then one that takes 300 */
	r.f.ticks += 0;
	mcpprobe_core_frame_hash(&r.core, 0, buf, sizeof buf);
	frame_at(&r, HZ / 60u, 0);
	CHECK_EQ(rig_ctr(&r)->v2.hash_frames, 1);
	CHECK_EQ(rig_ctr(&r)->v2.hash_ticks_max, 0);
	r.f.ms_per_call = 0;
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 1, &d);
	CHECK_EQ(d.ticks_max, rig_ctr(&r)->v2.hash_ticks_max);
	CHECK_EQ(d.ticks_sum, rig_ctr(&r)->v2.hash_ticks_sum);
	CHECK_EQ(d.frames, 1);
	rig_free(&r);
}

static void test_fr_screens_cmd12(void)
{
	rig r;
	dumpinfo d;
	reqspec s;
	ffile *f;
	uint32_t seq;
	mcpprobe_fr_entry e;
	ready(&r, 256, 0, 0);
	frame_at(&r, HZ / 60u, 0);
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 1, &d);
	CHECK_EQ(fr_at(&d, 0).slot_mask, 0);
	CHECK_EQ(d.flags & MCPPROBE_HF_SCREENS, 0);
	/* cmd 12 arg 1: both screens are hashed through the default source at each frame end */
	seq = ++g_seq;
	memset(&s, 0, sizeof s);
	s.cmd = MCPPROBE_CMD_HASH_SCREENS; s.session = S1; s.seq = seq; s.nonce = rig_hdr(&r)->boot_nonce; s.arg = 1; s.exp = rig_ms(&r) + 3000;
	rig_put_req(&r, &s);
	rig_tick_adv(&r);
	f = rig_rsp(&r, S1, seq);
	CHECK(f != NULL);
	if (f != NULL) {
		CHECK_EQ(mcpprobe_get_u32(f->data + 32), 0);
		CHECK((mcpprobe_get_u32(f->data + 36) & MCPPROBE_HF_SCREENS) != 0);
	}
	frame_at(&r, HZ / 60u, 0);
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 1, &d);
	e = fr_at(&d, 0);
	CHECK_EQ(e.slot_mask, 0x30);
	CHECK(e.hash[4] != 0 && e.hash[5] != 0);
	CHECK((d.flags & MCPPROBE_HF_SCREENS) != 0);
	/* a frame source with no linear buffer: no hash, bit 2 */
	r.g_null = 1;
	frame_at(&r, HZ / 60u, 0);
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 1, &d);
	CHECK_EQ(fr_at(&d, 0).slot_mask, 0);
	CHECK((d.flags & MCPPROBE_HF_NONLINEAR) != 0);
	/* arg 0 turns them off again */
	r.g_null = 0;
	s.seq = ++g_seq; s.arg = 0;
	rig_put_req(&r, &s);
	rig_tick_adv(&r);
	frame_at(&r, HZ / 60u, 0);
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 1, &d);
	CHECK_EQ(fr_at(&d, 0).slot_mask, 0);
	CHECK_EQ(d.flags & MCPPROBE_HF_SCREENS, 0);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* ---- the touch log ---- */
static void test_fr_touch_log(void)
{
	rig r;
	dumpinfo d;
	uint32_t i;
	mcpprobe_tr_entry e;
	ready(&r, 256, 64, 0);
	for (i = 0; i < 1000; i++) {
		frame_at(&r, HZ / 60u, 0);
	}
	CHECK_EQ(rig_ctr(&r)->v2.touch_total, 0);        /* untouched frames write nothing */
	for (i = 0; i < 3; i++) frame_at(&r, HZ / 60u, MCPPROBE_KEY_TOUCH);
	if (1) { mcpprobe_core_touch_mapped(&r.core, 5, 6); }  /* this is after the frame end: its scan's entry is the last one */
	frame_at(&r, HZ / 60u, 0);                       /* the up edge */
	frame_at(&r, HZ / 60u, 0);                       /* nothing */
	for (i = 0; i < 3; i++) frame_at(&r, HZ / 60u, MCPPROBE_KEY_TOUCH);
	frame_at(&r, HZ / 60u, 0);
	CHECK_EQ(rig_ctr(&r)->v2.touch_total, 8);
	ask_dump(&r, MCPPROBE_CMD_DUMP_TOUCHES, 0, &d);
	CHECK(d.ok);
	CHECK_EQ(d.count, 8);
	CHECK_EQ(d.eb, 12);
	memcpy(&e, d.ent + 0, sizeof e);
	CHECK_EQ(e.rx, 11);
	CHECK_EQ(e.ry, 22);
	memcpy(&e, d.ent + 3 * 12, sizeof e);            /* the up entry */
	CHECK_EQ(e.rx, 0xFFFF);
	CHECK_EQ(e.ry, 0xFFFF);
	CHECK_EQ(e.mx, 0xFFFF);
	memcpy(&e, d.ent + 7 * 12, sizeof e);
	CHECK_EQ(e.rx, 0xFFFF);
	/* frames are the scan counts: 1001..1003, up at 1004, down at 1006..1008, up at 1009 */
	memcpy(&e, d.ent + 0, sizeof e);
	CHECK_EQ(e.frame, 1001);
	memcpy(&e, d.ent + 3 * 12, sizeof e);
	CHECK_EQ(e.frame, 1004);
	memcpy(&e, d.ent + 7 * 12, sizeof e);
	CHECK_EQ(e.frame, 1009);
	rig_free(&r);
}

static void test_fr_touch_mapped(void)
{
	rig r;
	dumpinfo d;
	mcpprobe_tr_entry e;
	ready(&r, 256, 64, 0);
	mcpprobe_core_scan(&r.core, MCPPROBE_KEY_TOUCH, 100, 120, 0, 0);
	mcpprobe_core_touch_mapped(&r.core, 103, 118);   /* the app's own mapping of the point */
	mcpprobe_core_frame_end(&r.core);
	mcpprobe_core_scan(&r.core, 0, 0, 0, 0, 0);
	mcpprobe_core_touch_mapped(&r.core, 1, 1);       /* this frame logged no down entry: ignored */
	mcpprobe_core_frame_end(&r.core);
	ask_dump(&r, MCPPROBE_CMD_DUMP_TOUCHES, 0, &d);
	CHECK(d.ok);
	CHECK_EQ(d.count, 2);
	memcpy(&e, d.ent, sizeof e);
	CHECK_EQ(e.rx, 100);
	CHECK_EQ(e.ry, 120);
	CHECK_EQ(e.mx, 103);
	CHECK_EQ(e.my, 118);
	memcpy(&e, d.ent + 12, sizeof e);
	CHECK_EQ(e.mx, 0xFFFF);
	rig_free(&r);
}

/* ---- script header v2 ---- */
static uint32_t make_v2(uint8_t *buf, uint32_t n, uint64_t start_tick, uint32_t flags)
{
	uint32_t i;
	memset(buf, 0, 32 + 16u * n);
	for (i = 0; i < n; i++) {
		mcpprobe_put_u32(buf + 32 + 16u * i, i % 2u == 0u ? MCPPROBE_KEY_TOUCH : 0u);
		mcpprobe_put_u16(buf + 32 + 16u * i + 4, (uint16_t)(50 + i));
		mcpprobe_put_u16(buf + 32 + 16u * i + 6, 60);
	}
	memcpy(buf, "MCPS", 4);
	mcpprobe_put_u32(buf + 4, 2);
	mcpprobe_put_u32(buf + 8, n);
	mcpprobe_put_u32(buf + 12, mcpprobe_crc32(0, buf + 32, 16u * n));
	mcpprobe_put_u32(buf + 16, (uint32_t)start_tick);
	mcpprobe_put_u32(buf + 20, (uint32_t)(start_tick >> 32));
	mcpprobe_put_u32(buf + 24, flags);
	return 32 + 16u * n;
}

/* the check as it stood before header v2: the file is 16 + 16 x frames bytes, version 1 */
static int old_v1_check(const uint8_t *file, uint32_t len, uint32_t frames)
{
	if (len != 16u + 16u * frames) return MCPPROBE_OVR_E_SIZE;
	if (memcmp(file, "MCPS", 4) != 0 || mcpprobe_get_u32(file + 4) != 1u || mcpprobe_get_u32(file + 8) != frames) return MCPPROBE_OVR_E_MAGIC;
	return MCPPROBE_OVR_OK;
}

static void test_fr_header_v2_check(void)
{
	uint8_t b[32 + 16 * 8 + 16];
	uint32_t len = make_v2(b, 8, 12345, 0);
	CHECK_EQ(mcpprobe_ovr_script_check(b, len, 8), MCPPROBE_OVR_OK);
	CHECK_EQ(mcpprobe_ovr_script_check(b, len, 7), MCPPROBE_OVR_E_SIZE);
	CHECK_EQ(mcpprobe_ovr_script_check(b, len - 16, 8), MCPPROBE_OVR_E_SIZE);
	CHECK_EQ(mcpprobe_ovr_script_check(b, 4, 8), MCPPROBE_OVR_E_SIZE);
	/* an old v1-only reader on a v2 file: E_SIZE at the real count, E_MAGIC at the count that makes the size match */
	CHECK_EQ(old_v1_check(b, len, 8), MCPPROBE_OVR_E_SIZE);
	CHECK_EQ(old_v1_check(b, len, 9), MCPPROBE_OVR_E_MAGIC);
	/* flags above bit 0, a nonzero reserved word, a bad version */
	len = make_v2(b, 8, 0, 2);
	CHECK_EQ(mcpprobe_ovr_script_check(b, len, 8), MCPPROBE_OVR_E_MAGIC);
	len = make_v2(b, 8, 0, 1);
	CHECK_EQ(mcpprobe_ovr_script_check(b, len, 8), MCPPROBE_OVR_OK);
	b[28] = 1;
	CHECK_EQ(mcpprobe_ovr_script_check(b, len, 8), MCPPROBE_OVR_E_MAGIC);
	len = make_v2(b, 8, 0, 0);
	mcpprobe_put_u32(b + 4, 3);                       /* an unknown version is read as v1: the v2 size does not fit */
	CHECK_EQ(mcpprobe_ovr_script_check(b, len, 8), MCPPROBE_OVR_E_SIZE);
	len = make_v2(b, 8, 0, 0);
	b[0] = 'X';
	CHECK_EQ(mcpprobe_ovr_script_check(b, len, 8), MCPPROBE_OVR_E_MAGIC);
	len = make_v2(b, 8, 0, 0);
	b[32] ^= 1; /* a frame byte: the CRC */
	CHECK_EQ(mcpprobe_ovr_script_check(b, len, 8), MCPPROBE_OVR_E_CRC);
}

static void load_script(rig *r, uint32_t seq, const uint8_t *b, uint32_t len, uint32_t frames, uint32_t *status)
{
	reqspec s;
	ffile *f;
	char name[64];
	mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_SCR, S1, seq, 0, 0);
	fake_put(&r->f, name, b, len);
	memset(&s, 0, sizeof s);
	s.cmd = MCPPROBE_CMD_SCRIPT; s.session = S1; s.seq = seq; s.nonce = rig_hdr(r)->boot_nonce; s.arg = frames; s.exp = rig_ms(r) + 3000;
	rig_put_req(r, &s);
	rig_tick_adv(r);
	f = rig_rsp(r, S1, seq);
	*status = f != NULL && f->len >= 40 ? mcpprobe_get_u32(f->data + 32) : 0xFFFFu;
}

static void test_fr_v2_start_tick_and_first_tick(void)
{
	rig r;
	uint8_t b[32 + 16 * 4 + 16];
	uint32_t len, st;
	dumpinfo d;
	uint64_t start;
	ready(&r, 256, 64, 8);
	start = r.f.ticks + (uint64_t)HZ * 2u;
	len = make_v2(b, 4, start, 0);
	load_script(&r, ++g_seq, b, len, 4, &st);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	/* before start_tick nothing is served: the real input shows (here: no touch) and no script frame is stamped */
	frame_at(&r, HZ / 10u, 0);
	CHECK_EQ(rig_ctr(&r)->v2.touch_total, 0);
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 1, &d);
	CHECK_EQ(fr_at(&d, 0).script_frame, MCPPROBE_NO_SCRIPT_FRAME);
	r.f.ticks = start;                               /* the tick is reached: frame 0 plays on this scan */
	frame_at(&r, 0, 0);
	frame_at(&r, HZ / 60u, 0);
	frame_at(&r, HZ / 60u, 0);
	frame_at(&r, HZ / 60u, 0);
	frame_at(&r, HZ / 60u, 0);                       /* past the script: unscripted again */
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 5, &d);
	CHECK(d.ok);
	CHECK_EQ(fr_at(&d, 0).script_frame, 0);
	CHECK_EQ(fr_at(&d, 3).script_frame, 3);
	CHECK_EQ(fr_at(&d, 4).script_frame, MCPPROBE_NO_SCRIPT_FRAME);
	CHECK_EQ(d.first_tick, start);
	CHECK_EQ(rig_ctr(&r)->v2.script_first_tick, start);
	/* the scripted frames 0 and 2 touch */
	CHECK_EQ(rig_ctr(&r)->v2.touch_total, 2 + 2);    /* two down frames and the up edges after each */
	rig_free(&r);
}

static void test_fr_v1_script_still_loads(void)
{
	rig r;
	uint8_t b[16 + 16 * 3];
	uint32_t i, st;
	ready(&r, 256, 0, 8);
	memset(b, 0, sizeof b);
	memcpy(b, "MCPS", 4);
	mcpprobe_put_u32(b + 4, 1);
	mcpprobe_put_u32(b + 8, 3);
	for (i = 0; i < 3; i++) mcpprobe_put_u16(b + 16 + 16 * i + 4, (uint16_t)i);
	mcpprobe_put_u32(b + 12, mcpprobe_crc32(0, b + 16, 48));
	load_script(&r, ++g_seq, b, sizeof b, 3, &st);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	frames(&r, 4);
	CHECK_EQ(rig_ctr(&r)->v2.ring_total, 4);
	rig_free(&r);
}

/* ---- the freeze ---- */
static void test_fr_freeze_at_script_end(void)
{
	rig r;
	uint8_t b[32 + 16 * 5 + 16];
	uint32_t len, st;
	dumpinfo d;
	ready(&r, 256, 0, 8);
	len = make_v2(b, 5, 0, MCPPROBE_SCR_F_FREEZE);
	load_script(&r, ++g_seq, b, len, 5, &st);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	frames(&r, 5);
	CHECK_EQ(rig_ctr(&r)->v2.ring_total, 5);          /* the last script frame has its entry ... */
	frames(&r, 5000);
	CHECK_EQ(rig_ctr(&r)->v2.ring_total, 5);          /* ... and the ring stays as it was */
	CHECK((rig_ctr(&r)->v2.hash_flags & MCPPROBE_HF_FROZEN) != 0);
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 0, &d);
	CHECK(d.ok);
	CHECK_EQ(d.count, 5);
	CHECK_EQ(fr_at(&d, 4).script_frame, 4);
	CHECK_EQ(d.h0, 5);
	frames(&r, 3);                                    /* the dump ended the freeze */
	CHECK_EQ(rig_ctr(&r)->v2.ring_total, 8);
	CHECK_EQ(rig_ctr(&r)->v2.hash_flags & MCPPROBE_HF_FROZEN, 0);
	rig_free(&r);
}

static void freeze_during_cb(fake *f, int op)
{
	static int done;
	rig *r = (rig *)f->user;
	if (op == OP_WRITE && !done && r != NULL) {
		done = 1;
		for (uint32_t i = 0; i < 3; i++) {
			frame_at(r, 1000, 0); /* the script's 5th frame ends here: the freeze starts during the dump */
		}
	} else if (op == OP_OPEN_W) {
		done = 0;
	}
}

/* S1: a dump whose head was taken before the freeze does not hold the frozen tail, so it must not end the freeze */
static void test_fr_freeze_started_during_a_dump_stays(void)
{
	rig r;
	uint8_t b[32 + 16 * 5 + 16];
	uint32_t len, st;
	dumpinfo d;
	ready(&r, 256, 0, 8);
	len = make_v2(b, 5, 0, MCPPROBE_SCR_F_FREEZE);
	load_script(&r, ++g_seq, b, len, 5, &st);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	frames(&r, 3);
	CHECK_EQ(rig_ctr(&r)->v2.hash_flags & MCPPROBE_HF_FROZEN, 0);
	r.f.user = &r;
	r.f.on_op = freeze_during_cb;
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 0, &d);
	r.f.on_op = NULL;
	CHECK(d.ok);
	CHECK_EQ(d.h0, 3);
	CHECK((rig_ctr(&r)->v2.hash_flags & MCPPROBE_HF_FROZEN) != 0); /* the script ended during the copy: still frozen */
	frames(&r, 50);
	CHECK_EQ(rig_ctr(&r)->v2.ring_total, 5);
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 0, &d);                 /* a dump that read it frozen ends it */
	CHECK(d.ok);
	CHECK_EQ(d.h0, 5);
	frames(&r, 2);
	CHECK_EQ(rig_ctr(&r)->v2.ring_total, 7);
	rig_free(&r);
}

static void test_fr_no_freeze_without_flag(void)
{
	rig r;
	uint8_t b[32 + 16 * 5 + 16];
	uint32_t len, st;
	ready(&r, 256, 0, 8);
	len = make_v2(b, 5, 0, 0);
	load_script(&r, ++g_seq, b, len, 5, &st);
	frames(&r, 50);
	CHECK_EQ(rig_ctr(&r)->v2.ring_total, 50);
	rig_free(&r);
}

/* ---- the wire and the builds without a ring ---- */
static void test_fr_wire_args(void)
{
	uint8_t b[64];
	mcpprobe_req rq, got;
	memset(&rq, 0, sizeof rq);
	rq.session = 5; rq.seq = 6; rq.nonce = 7;
	rq.cmd = MCPPROBE_CMD_DUMP_FRAMES; rq.arg = 4096;
	mcpprobe_req_build(b, &rq);
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_OK);
	rq.arg = 4097;
	mcpprobe_req_build(b, &rq);
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_FIELD);
	rq.cmd = MCPPROBE_CMD_DUMP_TOUCHES; rq.arg = 0;
	mcpprobe_req_build(b, &rq);
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_OK);
	rq.arg = 4097;
	mcpprobe_req_build(b, &rq);
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_FIELD);
	rq.cmd = MCPPROBE_CMD_HASH_SCREENS; rq.arg = 1;
	mcpprobe_req_build(b, &rq);
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_OK);
	rq.arg = 2;
	mcpprobe_req_build(b, &rq);
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_FIELD);
	rq.cmd = 14; rq.arg = 0;
	mcpprobe_req_build(b, &rq);
	CHECK(mcpprobe_req_parse(b, 64, &got) != MCPPROBE_REQ_OK);
}

static void test_fr_no_ring_build(void)
{
	rig r;
	dumpinfo d;
	reqspec s;
	ffile *f;
	ready(&r, 0, 0, 0);
	CHECK_EQ(rig_ctr(&r)->v2.ring_cap, 0);
	CHECK_EQ(rig_ctr(&r)->v2.v2_present & MCPPROBE_V2_G_RING, 0);
	frames(&r, 10);                                   /* the hooks are no-ops */
	mcpprobe_core_frame_hash(&r.core, 0, "ab", 2);
	mcpprobe_core_touch_mapped(&r.core, 1, 2);
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 0, &d);
	CHECK(d.ok);
	CHECK_EQ(d.cap, 0);
	CHECK_EQ(d.count, 0);
	ask_dump(&r, MCPPROBE_CMD_DUMP_TOUCHES, 0, &d);
	CHECK(d.ok);
	CHECK_EQ(d.cap, 0);
	memset(&s, 0, sizeof s);
	s.cmd = MCPPROBE_CMD_HASH_SCREENS; s.session = S1; s.seq = ++g_seq; s.nonce = rig_hdr(&r)->boot_nonce; s.arg = 1; s.exp = rig_ms(&r) + 3000;
	rig_put_req(&r, &s);
	rig_tick_adv(&r);
	f = rig_rsp(&r, S1, g_seq);
	CHECK(f != NULL);
	if (f != NULL) {
		CHECK_EQ(mcpprobe_get_u32(f->data + 32), MCPPROBE_OVR_E_UNSUPPORTED);
	}
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* the answer's steps follow the rig's rule (check before every step, rename last), also when the dump is the largest one */
static void test_fr_big_dump_clean(void)
{
	rig r;
	dumpinfo d;
	ready(&r, 4096, 1024, 0);
	frames(&r, 5000);
	ask_dump(&r, MCPPROBE_CMD_DUMP_FRAMES, 4096, &d);
	CHECK(d.ok);
	CHECK_EQ(d.count, 4096);
	CHECK_EQ(fake_count_prefix(&r.f, "tmp-"), 0);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

void run_fring(void)
{
	RUN(test_fr_layout);
	RUN(test_fr_crc_combine);
	RUN(test_fr_ring_wraps_in_order);
	RUN(test_fr_tick_delta);
	RUN(test_fr_drop_rule_overwritten_during_copy);
	RUN(test_fr_drop_rule_busy_entry);
	RUN(test_fr_slots_and_cost);
	RUN(test_fr_hash_cost_counters);
	RUN(test_fr_screens_cmd12);
	RUN(test_fr_touch_log);
	RUN(test_fr_touch_mapped);
	RUN(test_fr_header_v2_check);
	RUN(test_fr_v2_start_tick_and_first_tick);
	RUN(test_fr_v1_script_still_loads);
	RUN(test_fr_freeze_at_script_end);
	RUN(test_fr_freeze_started_during_a_dump_stays);
	RUN(test_fr_no_freeze_without_flag);
	RUN(test_fr_wire_args);
	RUN(test_fr_no_ring_build);
	RUN(test_fr_big_dump_clean);
}
