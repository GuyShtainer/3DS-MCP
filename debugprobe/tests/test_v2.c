/* SPDX-License-Identifier: GPL-3.0-or-later */
/* ABI 1.1 (KIT-PLAN 2.K9a): the v2 counters block, its setters, the idle math, cmd 5, and that a v1 reader is unharmed. */
#include "rig.h"
#include "mcpprobe_v2.h"
#include <stddef.h>

#define S1 0x11111111u

static uint32_t g_region_reads;

static void fake_regions(uint32_t out[3])
{
	g_region_reads++;
	out[0] = 100u + g_region_reads;
	out[1] = 200u;
	out[2] = 300u;
}

static void ready(rig *r)
{
	rig_opts o;
	rig_opts_default(&o);
	CHECK_EQ(rig_init(r, &o), 0);
	rig_set_ms(r, 1000);
	rig_start(r);
	rig_session(r, S1);
	rig_advance(r, 250);
}

static void test_v2_offsets(void)
{
#define OFF(f, n) CHECK_EQ((long)offsetof(mcpprobe_counters, v2.f), (long)(n))
	OFF(v2_present, 0x440);
	OFF(idle_ticks, 0x448);
	OFF(idle_since_ticks, 0x468);
	OFF(mem_free, 0x470);
	OFF(linear_free, 0x47C);
	OFF(heap_high_water, 0x480);
	OFF(ndsp_queued, 0x484);
	OFF(ndsp_late, 0x488);
	OFF(ndsp_dry, 0x48C);
	OFF(ndsp_peak_last, 0x490);
	OFF(ndsp_peak_max, 0x492);
	OFF(gpu_us_last, 0x494);
	OFF(gpu_us_max, 0x498);
	OFF(vram_free, 0x49C);
	OFF(gpu_hang_count, 0x4A0);
	OFF(gpu_hang_frame, 0x4A4);
	OFF(clock_mode, 0x4A8);
	OFF(l2_on, 0x4A9);
	OFF(core2_claimed, 0x4AA);
	OFF(step_seq, 0x4AC);
	OFF(step_name, 0x4B0);
	OFF(selftest, 0x4D0);
	CHECK_EQ((long)sizeof(mcpprobe_counters), 0x800);
	CHECK_EQ(MCPPROBE_ABI_MINOR, 7);
#undef OFF
}

static void test_v2_absent_until_set(void)
{
	rig r;
	ready(&r);
	CHECK_EQ(rig_ctr(&r)->v2.v2_present, 0);
	mcpprobe_v2_clock(&r.core, 1, 1, 1);
	CHECK_EQ(rig_ctr(&r)->v2.v2_present, 1u << 4);
	CHECK_EQ(rig_ctr(&r)->v2.clock_mode, 1);
	CHECK_EQ(rig_ctr(&r)->v2.l2_on, 1);
	CHECK_EQ(rig_ctr(&r)->v2.core2_claimed, 1);
	mcpprobe_v2_gpu_time(&r.core, 1234);
	mcpprobe_v2_gpu_time(&r.core, 99);
	CHECK_EQ(rig_ctr(&r)->v2.v2_present, (1u << 4) | (1u << 3));
	CHECK_EQ(rig_ctr(&r)->v2.gpu_us_last, 99);
	CHECK_EQ(rig_ctr(&r)->v2.gpu_us_max, 1234);
	rig_free(&r);
}

static void test_v2_idle_math(void)
{
	rig r;
	mcpprobe_counters *c;
	mcpprobe_idle_acc a;
	ready(&r);
	c = rig_ctr(&r);
	mcpprobe_v2_idle_acc_init(&r.core, &a, 100);
	/* not running: nothing counts */
	mcpprobe_v2_idle_note(&r.core, 0, &a, 200, 1000, 0);
	CHECK_EQ(a.last, 200);
	CHECK_EQ(c->v2.idle_ticks[0], 0);
	r.core.t0_ticks = 1234; /* the probe started at tick 1234: since is relative to it */
	mcpprobe_v2_idle_begin(&r.core, r.core.t0_ticks + 5000);
	CHECK_EQ(c->v2.idle_since_ticks, 5000); /* S2: ticks since the probe started, not a raw system tick */
	mcpprobe_v2_idle_present(&r.core);
	CHECK(mcpprobe_v2_idle_running(&r.core));
	CHECK(mcpprobe_v2_idle_active(&r.core));
	/* the first note after a start re-bases the thread (a new generation): it counts nothing */
	mcpprobe_v2_idle_note(&r.core, 1, &a, 5000, 1000, 0);
	CHECK_EQ(a.total, 0);
	mcpprobe_v2_idle_note(&r.core, 1, &a, 5100, 1000, 0);
	mcpprobe_v2_idle_note(&r.core, 1, &a, 5300, 1000, 0);
	CHECK_EQ(c->v2.idle_ticks[1], 300);
	/* a gap over the threshold is a preemption: not counted, the clock moves on */
	mcpprobe_v2_idle_note(&r.core, 1, &a, 9000, 1000, 0);
	CHECK_EQ(a.last, 9000);
	CHECK_EQ(c->v2.idle_ticks[1], 300);
	/* a backwards clock and a bad core count nothing */
	mcpprobe_v2_idle_note(&r.core, 1, &a, 8000, 1000, 0);
	mcpprobe_v2_idle_note(&r.core, 7, &a, 9100, 1000, 0);
	CHECK_EQ(c->v2.idle_ticks[1], 300);
	CHECK_EQ(c->v2.idle_ticks[3], 0);
	CHECK_EQ(r.core.v2.idle_threads, 1);
	mcpprobe_v2_idle_end(&r.core, r.core.t0_ticks + 9000);
	CHECK(!mcpprobe_v2_idle_running(&r.core));
	mcpprobe_v2_idle_note(&r.core, 1, &a, 9200, 1000, 0);
	CHECK_EQ(c->v2.idle_ticks[1], 300); /* stopped counts stay readable, unchanged */
	CHECK(c->v2.v2_present & 1u);
	rig_free(&r);
}

/* N2: a thread stores about once per flush period, and a restart drops what it had gathered */
static void test_v2_idle_flush_and_restart(void)
{
	rig r;
	mcpprobe_counters *c;
	mcpprobe_idle_acc a;
	ready(&r);
	c = rig_ctr(&r);
	mcpprobe_v2_idle_begin(&r.core, r.core.t0_ticks + 10);
	mcpprobe_v2_idle_acc_init(&r.core, &a, 1000);
	mcpprobe_v2_idle_note(&r.core, 0, &a, 1100, 1000, 500);
	mcpprobe_v2_idle_note(&r.core, 0, &a, 1200, 1000, 500);
	CHECK_EQ(a.total, 200);
	CHECK_EQ(c->v2.idle_ticks[0], 0); /* inside the flush period: not stored yet */
	mcpprobe_v2_idle_note(&r.core, 0, &a, 1500, 1000, 500);
	CHECK_EQ(c->v2.idle_ticks[0], 500);
	mcpprobe_v2_idle_note(&r.core, 0, &a, 1600, 1000, 500);
	mcpprobe_v2_idle_flush(&r.core, 0, &a); /* the frozen counts are exact */
	CHECK_EQ(c->v2.idle_ticks[0], 600);
	/* a restart: the old total (600) is not added to the new window, nor stored by a late flush */
	mcpprobe_v2_idle_begin(&r.core, r.core.t0_ticks + 4000);
	CHECK_EQ(c->v2.idle_ticks[0], 0);
	mcpprobe_v2_idle_flush(&r.core, 0, &a);
	CHECK_EQ(c->v2.idle_ticks[0], 0);
	mcpprobe_v2_idle_note(&r.core, 0, &a, 1700, 1000, 0); /* sees the new generation: drops its total */
	CHECK_EQ(a.total, 0);
	mcpprobe_v2_idle_note(&r.core, 0, &a, 1750, 1000, 0);
	CHECK_EQ(c->v2.idle_ticks[0], 50);
	rig_free(&r);
}

/* S3: a suspended app counts no idle time */
static void test_v2_idle_not_while_suspended(void)
{
	rig r;
	mcpprobe_idle_acc a;
	ready(&r);
	mcpprobe_v2_idle_begin(&r.core, r.core.t0_ticks + 10);
	mcpprobe_v2_idle_acc_init(&r.core, &a, 1000);
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_SUSPEND);
	CHECK(mcpprobe_v2_idle_running(&r.core));
	CHECK(!mcpprobe_v2_idle_active(&r.core));
	mcpprobe_v2_idle_note(&r.core, 0, &a, 1100, 1000, 0);
	CHECK_EQ(rig_ctr(&r)->v2.idle_ticks[0], 0);
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_WAKE);
	rig_free(&r);
}

static void test_v2_cmd_idle(void)
{
	rig r;
	ffile *f;
	mcpprobe_resp_hdr rh;
	uint32_t before;
	ready(&r);
	mcpprobe_v2_idle_present(&r.core); /* a thread was made: cmd 5 says how many */
	mcpprobe_v2_idle_present(&r.core);
	before = rig_hdr(&r)->req_rejected;
	rig_put_cmd(&r, MCPPROBE_CMD_IDLE, S1, 2, 1, 3000);
	rig_tick_adv(&r);
	f = rig_rsp(&r, S1, 2);
	CHECK(f != NULL);
	CHECK(f != NULL && mcpprobe_resp_check(f->data, f->len, &rh) == 0);
	if (f != NULL) {
		CHECK_EQ(rh.result, MCPPROBE_RES_OK);
		CHECK_EQ(mcpprobe_get_u32(f->data + 32), 1);
		CHECK_EQ(mcpprobe_get_u32(f->data + 36), 2); /* N4: the live idle threads */
	}
	CHECK(mcpprobe_v2_idle_running(&r.core));
	rig_put_cmd(&r, MCPPROBE_CMD_IDLE, S1, 3, 0, 3000);
	rig_tick_adv(&r);
	CHECK(!mcpprobe_v2_idle_running(&r.core));
	CHECK(rig_rsp(&r, S1, 3) != NULL);
	/* an argument other than 0 or 1 is rejected, like any bad request */
	rig_put_cmd(&r, MCPPROBE_CMD_IDLE, S1, 4, 7, 3000);
	rig_tick_adv(&r);
	CHECK(!mcpprobe_v2_idle_running(&r.core));
	CHECK(rig_hdr(&r)->req_rejected > before);
	/* an unknown command above 13 is still rejected */
	before = rig_hdr(&r)->req_rejected;
	rig_put_cmd(&r, 14, S1, 5, 0, 3000);
	rig_tick_adv(&r);
	CHECK(rig_hdr(&r)->req_rejected > before);
	rig_free(&r);
}

static void test_v2_ndsp_and_peak(void)
{
	rig r;
	mcpprobe_counters *c;
	ready(&r);
	c = rig_ctr(&r);
	mcpprobe_v2_ndsp_queue(&r.core, 0, 0); /* first buffer: not late */
	mcpprobe_v2_ndsp_queue(&r.core, 0, 1); /* queued behind another: channel 0 streams */
	CHECK_EQ(c->v2.ndsp_queued, 2);
	CHECK_EQ(c->v2.ndsp_late, 0);
	mcpprobe_v2_ndsp_check(&r.core, 0, 1);
	CHECK_EQ(c->v2.ndsp_dry, 0);
	mcpprobe_v2_ndsp_check(&r.core, 0, 0); /* ran out */
	mcpprobe_v2_ndsp_check(&r.core, 0, 0); /* same gap: once */
	CHECK_EQ(c->v2.ndsp_dry, 1);
	mcpprobe_v2_ndsp_queue(&r.core, 0, 0); /* arrives after the gap */
	CHECK_EQ(c->v2.ndsp_late, 1);
	CHECK_EQ(c->v2.ndsp_queued, 3);
	mcpprobe_v2_ndsp_check(&r.core, 0, 0); /* a second gap counts again */
	CHECK_EQ(c->v2.ndsp_dry, 2);
	mcpprobe_v2_ndsp_check(&r.core, 5, 0); /* a channel never used is not dry */
	CHECK_EQ(c->v2.ndsp_dry, 2);
	mcpprobe_v2_ndsp_queue(&r.core, 99, 0); /* bad channel ignored */
	CHECK_EQ(c->v2.ndsp_queued, 3);
	mcpprobe_v2_ndsp_peak(&r.core, 1000);
	mcpprobe_v2_ndsp_peak(&r.core, 70000);
	mcpprobe_v2_ndsp_peak(&r.core, 20);
	CHECK_EQ(c->v2.ndsp_peak_last, 20);
	CHECK_EQ(c->v2.ndsp_peak_max, 0xFFFF);
	CHECK(c->v2.v2_present & (1u << 2));
	rig_free(&r);
}

/* S8: a channel used for one-shot effects (never a buffer behind another) counts neither late nor dry */
static void test_v2_ndsp_one_shot_channel_counts_nothing(void)
{
	rig r;
	mcpprobe_counters *c;
	int k;
	ready(&r);
	c = rig_ctr(&r);
	for (k = 0; k < 5; k++) {
		mcpprobe_v2_ndsp_queue(&r.core, 3, 0); /* an effect starts on an idle channel */
		mcpprobe_v2_ndsp_check(&r.core, 3, 1); /* it plays */
		mcpprobe_v2_ndsp_check(&r.core, 3, 0); /* it ends */
	}
	CHECK_EQ(c->v2.ndsp_queued, 5);
	CHECK_EQ(c->v2.ndsp_late, 0);
	CHECK_EQ(c->v2.ndsp_dry, 0);
	/* a reset forgets the channel history ("since the last reset") */
	mcpprobe_v2_ndsp_queue(&r.core, 4, 1);
	CHECK_EQ(r.core.v2.ndsp_stream[4], 1);
	mcpprobe_v2_reset(&r.core);
	CHECK_EQ(r.core.v2.ndsp_seen[4], 0);
	CHECK_EQ(r.core.v2.ndsp_stream[4], 0);
	mcpprobe_v2_ndsp_check(&r.core, 4, 0);
	CHECK_EQ(c->v2.ndsp_dry, 0);
	rig_free(&r);
}

static void test_v2_gpu_hang_once(void)
{
	rig r;
	mcpprobe_counters *c;
	uint64_t hz;
	ready(&r);
	c = rig_ctr(&r);
	hz = r.p.tick_hz;
	CHECK_EQ(mcpprobe_v2_gpu_watch(&r.core, 10 * hz, 500), 0); /* no guarded call */
	mcpprobe_v2_gpu_begin(&r.core, 1000);
	CHECK_EQ(mcpprobe_v2_gpu_watch(&r.core, 1000 + hz / 10, 500), 0);
	CHECK_EQ(mcpprobe_v2_gpu_watch(&r.core, 1000 + hz, 500), 1);
	CHECK_EQ(mcpprobe_v2_gpu_watch(&r.core, 1000 + 2 * hz, 500), 0); /* once per call */
	CHECK_EQ(c->v2.gpu_hang_count, 1);
	mcpprobe_v2_gpu_end(&r.core);
	mcpprobe_v2_gpu_begin(&r.core, 50 * hz);
	CHECK_EQ(mcpprobe_v2_gpu_watch(&r.core, 51 * hz, 500), 1); /* the next call can hang again */
	CHECK_EQ(c->v2.gpu_hang_count, 2);
	rig_free(&r);
}

/* review B2: the watch wraps the call that waits (C3D_FrameBegin); a begin that stalls is counted while it has not returned */
static uint64_t g_fake_now;
static mcpprobe_core *g_guard_core;
static int g_guard_seen_in, g_guard_watch;
static uint64_t fake_now(void)
{
	return g_fake_now;
}
static int stalled_call(void *ctx)
{
	uint64_t hz = *(const uint64_t *)ctx;
	g_fake_now += 2 * hz;                                     /* the call stalls for two seconds ... */
	g_guard_watch = mcpprobe_v2_gpu_watch(g_guard_core, g_fake_now, 500); /* ... and the probe thread's watch looks in */
	g_guard_seen_in = (int)g_guard_core->v2.gpu_in;
	return 7;
}
static void test_v2_guarded_begin_counts_a_stall(void)
{
	rig r;
	uint64_t hz;
	ready(&r);
	hz = r.p.tick_hz;
	g_fake_now = 1000;
	g_guard_core = &r.core;
	CHECK_EQ(mcpprobe_v2_guarded(&r.core, stalled_call, &hz, fake_now), 7); /* the result passes through */
	CHECK_EQ(g_guard_watch, 1);
	CHECK_EQ(g_guard_seen_in, 1);
	CHECK_EQ(r.core.v2.gpu_in, 0); /* ended on return */
	CHECK_EQ(rig_ctr(&r)->v2.gpu_hang_count, 1);
	CHECK(rig_ctr(&r)->v2.v2_present & (1u << 3));
	rig_free(&r);
}

/* N7: a console that sleeps inside a guarded call is not a hang */
static void test_v2_gpu_hang_not_while_suspended(void)
{
	rig r;
	uint64_t hz;
	ready(&r);
	hz = r.p.tick_hz;
	mcpprobe_v2_gpu_begin(&r.core, 1000);
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_SLEEP);
	CHECK_EQ(mcpprobe_v2_gpu_watch(&r.core, 1000 + 5 * hz, 500), 0);
	CHECK_EQ(rig_ctr(&r)->v2.gpu_hang_count, 0);
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_WAKE);
	rig_free(&r);
}

/* O4: a guarded call that spans a sleep is not a hang just after the wake (the suspended watch re-bases gpu_t0) */
static void test_v2_gpu_hang_not_after_sleep_wake(void)
{
	rig r;
	uint64_t hz;
	ready(&r);
	hz = r.p.tick_hz;
	mcpprobe_v2_gpu_begin(&r.core, 1000);
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_SLEEP);
	CHECK_EQ(mcpprobe_v2_gpu_watch(&r.core, 1000 + 5 * hz, 500), 0); /* the probe thread looks in at the end of the sleep */
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_WAKE);
	CHECK_EQ(mcpprobe_v2_gpu_watch(&r.core, 1000 + 5 * hz + hz / 10, 500), 0); /* awake 100 ms after a 5 s sleep */
	CHECK_EQ(rig_ctr(&r)->v2.gpu_hang_count, 0);
	rig_free(&r);
}

static void test_v2_step_selftest_mem_reset(void)
{
	rig r;
	mcpprobe_counters *c;
	ready(&r);
	c = rig_ctr(&r);
	mcpprobe_v2_step(&r.core, "loading the save game with a very long name indeed");
	CHECK_EQ(c->v2.step_seq, 2); /* N1: odd while writing, even when whole */
	CHECK_EQ(strlen((const char *)c->v2.step_name), 31);
	CHECK(memcmp(c->v2.step_name, "loading the save game with a ve", 31) == 0);
	mcpprobe_v2_step(&r.core, "b\x01" "c");
	CHECK_EQ(c->v2.step_seq, 4);
	CHECK(strncmp((const char *)c->v2.step_name, "b", 1) == 0);
	CHECK(c->v2.step_name[1] >= 0x20 || c->v2.step_name[1] == 0);
	mcpprobe_v2_selftest(&r.core, 3, 1);
	mcpprobe_v2_selftest(&r.core, 4, 0);
	mcpprobe_v2_selftest(&r.core, 32, 1);
	mcpprobe_v2_selftest(&r.core, -1, 1);
	CHECK_EQ(c->v2.selftest[3], 1);
	CHECK_EQ(c->v2.selftest[4], 2);
	CHECK_EQ(c->v2.selftest[0], 0);
	r.core.p.mem_regions = fake_regions;
	g_region_reads = 0;
	mcpprobe_v2_mem(&r.core, 40, 50, 600);
	mcpprobe_v2_mem(&r.core, 41, 51, 400);
	CHECK_EQ(c->v2.mem_free[0], 101);
	CHECK_EQ(c->v2.mem_free[2], 300);
	CHECK_EQ(c->v2.linear_free, 41);
	CHECK_EQ(c->v2.vram_free, 51);
	CHECK_EQ(c->v2.heap_high_water, 600);
	mcpprobe_v2_ndsp_peak(&r.core, 900);
	mcpprobe_v2_gpu_time(&r.core, 700);
	rig_put_cmd(&r, MCPPROBE_CMD_RESET, S1, 2, 0, 3000);
	rig_tick_adv(&r);
	CHECK_EQ(c->v2.ndsp_peak_max, 0);
	CHECK_EQ(c->v2.heap_high_water, 600);
	CHECK_EQ(c->v2.gpu_us_max, 700);
	rig_free(&r);
}

/* review B1: a core whose init failed (or never ran) has ctr NULL; no v2 call may read through it */
static void test_v2_failed_init_is_safe(void)
{
	mcpprobe_core c;
	memset(&c, 0, sizeof c);
	CHECK_EQ(mcpprobe_v2_mem_due(&c, 30), 0);
	mcpprobe_v2_mem(&c, 1, 2, 3);
	mcpprobe_v2_mem_ask(&c);
	mcpprobe_v2_ndsp_queue(&c, 0, 1);
	mcpprobe_v2_ndsp_check(&c, 0, 0);
	mcpprobe_v2_gpu_time(&c, 5);
	mcpprobe_v2_step(&c, "x");
	mcpprobe_v2_idle_begin(&c, 5);
	mcpprobe_v2_idle_present(&c);
	CHECK_EQ(mcpprobe_v2_gpu_watch(&c, 99999999u, 50), 0);
}

static void test_v2_mem_due(void)
{
	rig r;
	mcpprobe_counters *c;
	ready(&r);
	c = rig_ctr(&r);
	CHECK_EQ(mcpprobe_v2_mem_due(&r.core, 30), 1); /* nothing sampled yet */
	mcpprobe_v2_mem(&r.core, 4, 5, 6);
	CHECK_EQ(mcpprobe_v2_mem_due(&r.core, 30), 0);
	c->frames = 29;
	CHECK_EQ(mcpprobe_v2_mem_due(&r.core, 30), 0);
	c->frames = 30;
	CHECK_EQ(mcpprobe_v2_mem_due(&r.core, 30), 1);
	CHECK_EQ(mcpprobe_v2_mem_due(&r.core, 30), 0); /* once per period */
	rig_free(&r);
}

/* the kernel walks its free lists for a region's free bytes without a lock: once at the start, then only when asked */
static void test_v2_regions_once_then_asked(void)
{
	rig r;
	mcpprobe_counters *c;
	uint32_t k;
	ready(&r);
	c = rig_ctr(&r);
	r.core.p.mem_regions = fake_regions;
	g_region_reads = 0;
	for (k = 0; k < 20; k++) {
		c->frames = k * 30u;
		if (mcpprobe_v2_mem_due(&r.core, 30)) {
			mcpprobe_v2_mem(&r.core, 4, 5, 6);
		}
	}
	CHECK_EQ(g_region_reads, 1);
	CHECK_EQ(c->v2.mem_free[0], 101);
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 3000);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 2) != NULL);
	CHECK_EQ(g_region_reads, 2);
	CHECK_EQ(c->v2.mem_free[0], 102); /* the answer's own reading */
	rig_free(&r);
}

/* a v1 reader of a v2 mailbox: every v1 field unchanged by any v2 write (the v2 block is inside the old reserved space) */
static void test_v2_v1_reader_unharmed(void)
{
	rig r;
	mcpprobe_counters before, *c;
	uint8_t a[0x440], b[0x440];
	ready(&r);
	c = rig_ctr(&r);
	before = *c;
	memcpy(a, c, 0x440);
	mcpprobe_v2_clock(&r.core, 1, 1, 0);
	mcpprobe_v2_mem(&r.core, 4, 5, 6);
	mcpprobe_v2_step(&r.core, "x");
	memcpy(b, c, 0x440);
	CHECK(memcmp(a, b, 0x440) == 0);
	CHECK_EQ(c->n_counters, before.n_counters);
	CHECK_EQ(c->n_spans, before.n_spans);
	CHECK_EQ(rig_hdr(&r)->abi_major, 1);
	CHECK_EQ(rig_hdr(&r)->abi_minor, 7);
	rig_free(&r);
}

void run_v2(void)
{
	RUN(test_v2_offsets);
	RUN(test_v2_absent_until_set);
	RUN(test_v2_idle_math);
	RUN(test_v2_idle_flush_and_restart);
	RUN(test_v2_idle_not_while_suspended);
	RUN(test_v2_cmd_idle);
	RUN(test_v2_ndsp_and_peak);
	RUN(test_v2_ndsp_one_shot_channel_counts_nothing);
	RUN(test_v2_gpu_hang_once);
	RUN(test_v2_gpu_hang_not_while_suspended);
	RUN(test_v2_gpu_hang_not_after_sleep_wake);
	RUN(test_v2_guarded_begin_counts_a_stall);
	RUN(test_v2_step_selftest_mem_reset);
	RUN(test_v2_failed_init_is_safe);
	RUN(test_v2_mem_due);
	RUN(test_v2_regions_once_then_asked);
	RUN(test_v2_v1_reader_unharmed);
}
