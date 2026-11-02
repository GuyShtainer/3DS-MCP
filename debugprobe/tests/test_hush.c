/* SPDX-License-Identifier: GPL-3.0-or-later */
/* hush (3.6), reset, wake epochs (3.4), busy (4.9). */
#include "rig.h"

#define S1 0x11111111u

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

/* ------------------------------------------------------------------ hush */

static void test_hush_ordering_and_counters(void)
{
	rig r;
	mcpprobe_header *h;
	uint32_t t_check, until, pubs;
	int calls, mark;
	ffile *f;
	mcpprobe_resp_hdr rh;

	ready(&r);
	h = rig_hdr(&r);
	t_check = rig_ms(&r);
	rig_put_cmd(&r, MCPPROBE_CMD_HUSH, S1, 2, 30, 3000);
	rig_tick(&r);
	until = t_check + 30000;
	f = rig_rsp(&r, S1, 2);
	CHECK(f != NULL);
	CHECK(f != NULL && mcpprobe_resp_check(f->data, f->len, &rh) == 0);
	if (f != NULL) {
		CHECK_EQ(rh.result, MCPPROBE_RES_HUSH_SET);
		CHECK_EQ(mcpprobe_get_u32(f->data + 32), until);     /* hush_until_ms in the answer */
		CHECK_EQ(mcpprobe_get_u32(f->data + 36), 0);         /* clock_epoch */
	}
	CHECK(h->state & MCPPROBE_ST_HUSHED);
	CHECK_EQ(h->hush_until_ms, until);
	CHECK_EQ(h->hush_started_ms, t_check);
	CHECK_EQ(h->hush_polls_at_start, h->polls);
	CHECK_EQ(h->hush_fs_calls_at_start, h->fs_calls);
	CHECK_EQ(h->hush_count, 0);
	/* the hush ordering: nothing but the answer's rename came between the check and the set; the very last FS call
	   made is the rename of the answer */
	CHECK_EQ(r.f.log[r.f.nlog - 1].op, OP_RENAME);

	/* during the hush: no request is read, no FS call is made, whatever the app does; memory-only work goes on */
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 3, 0, 60000);
	calls = r.f.calls_total;
	mark = r.f.nlog;
	pubs = r.core.pub->pub_done;
	while (rig_ms(&r) + 250 < until) {
		rig_advance(&r, 250);
		rig_tick(&r);
		CHECK((h->state & MCPPROBE_ST_HUSHED) != 0);
	}
	CHECK_EQ(r.f.calls_total, calls);
	CHECK_EQ(r.f.nlog, mark);
	CHECK_EQ(h->polls, h->hush_polls_at_start);
	CHECK_EQ(h->fs_calls, h->hush_fs_calls_at_start);
	CHECK(r.core.pub->pub_done > pubs + 5); /* pub keeps republishing: memory only */
	CHECK(rig_rsp(&r, S1, 3) == NULL);

	/* it ends at hush_until, whatever happened: the end counters are recorded before the first FS call */
	rig_set_ms(&r, until - 1);
	rig_tick(&r);
	CHECK((h->state & MCPPROBE_ST_HUSHED) != 0);
	rig_set_ms(&r, until);
	{
		uint32_t polls_end = 0, calls_end = 0;
		(void)polls_end;
		(void)calls_end;
		rig_tick(&r);
		CHECK_EQ(h->state & MCPPROBE_ST_HUSHED, 0);
		CHECK_EQ(h->hush_count, 1);
		CHECK_EQ(h->hush_polls_at_end, h->hush_polls_at_start);
		CHECK_EQ(h->hush_fs_calls_at_end, h->hush_fs_calls_at_start);
		CHECK(h->polls > h->hush_polls_at_end);      /* the poll right after the hush came after the record */
		CHECK(h->fs_calls > h->hush_fs_calls_at_end);
	}
	CHECK_EQ(h->hush_until_ms, until);           /* kept after the hush */
	CHECK_EQ(h->hush_started_ms, t_check);
	CHECK(rig_rsp(&r, S1, 3) != NULL);           /* the request that waited (its life was long enough) is served */
	CHECK_EQ(r.f.viol_hushed, 0);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

static void test_hush_argument_bounds(void)
{
	rig r;
	uint32_t args[] = {0, 601, 100000};
	size_t i;
	ready(&r);
	for (i = 0; i < 3; i++) {
		reqspec s;
		uint8_t buf[64];
		char name[64];
		mcpprobe_req rq;
		memset(&rq, 0, sizeof rq);
		rq.cmd = MCPPROBE_CMD_HUSH;
		rq.session = S1;
		rq.seq = 2 + (uint32_t)i;
		rq.nonce = rig_hdr(&r)->boot_nonce;
		rq.arg = args[i];
		mcpprobe_req_build(buf, &rq);
		mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_REQ, S1, rq.seq, 0, 0);
		fake_put(&r.f, name, buf, 64);
		mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_GO, S1, rq.seq, rig_ms(&r) + 5000, rq.crc);
		fake_put(&r.f, name, "go\n\0", 4);
		(void)s;
		rig_tick_adv(&r);
		rig_tick_adv(&r);
		CHECK_EQ(rig_hdr(&r)->req_rejected, i + 1);
		CHECK_EQ(rig_hdr(&r)->state & MCPPROBE_ST_HUSHED, 0);
	}
	/* 600 s is the maximum and is accepted */
	rig_put_cmd(&r, MCPPROBE_CMD_HUSH, S1, 9, 600, 5000);
	rig_tick_adv(&r);
	CHECK(rig_hdr(&r)->state & MCPPROBE_ST_HUSHED);
	CHECK_EQ(rig_hdr(&r)->hush_until_ms - rig_hdr(&r)->hush_started_ms, 600000);
	rig_free(&r);
}

static uint32_t g_freeze_len;
static void pt_hush_set_freeze(fake *f, int pt)
{
	if (pt == MCPPROBE_PT_HUSH_SET) {
		rig_set_ms((rig *)f->user, rig_ms((rig *)f->user) + g_freeze_len);
	}
}

static void test_hush_freeze_between_rename_and_set(void)
{
	/* a freeze after the rename can only shorten or skip the hush (review 2 B1) */
	uint32_t freezes[] = {0, 1, 5000, 29999, 30000, 30001, 400000};
	size_t i;
	for (i = 0; i < sizeof freezes / sizeof freezes[0]; i++) {
		rig r;
		uint32_t t_check, until;
		ready(&r);
		t_check = rig_ms(&r);
		until = t_check + 30000;
		g_freeze_len = freezes[i];
		r.f.user = &r;
		r.f.user_pt = pt_hush_set_freeze;
		rig_put_cmd(&r, MCPPROBE_CMD_HUSH, S1, 2, 30, 3000);
		rig_tick(&r);
		CHECK(rig_rsp(&r, S1, 2) != NULL);
		if (freezes[i] < 30000) {
			CHECK(rig_hdr(&r)->state & MCPPROBE_ST_HUSHED);
			CHECK_EQ(rig_hdr(&r)->hush_until_ms, until);           /* never later than t_check + arg */
			CHECK_EQ(rig_hdr(&r)->hush_started_ms, t_check + freezes[i]);
		} else {
			CHECK_EQ(rig_hdr(&r)->state & MCPPROBE_ST_HUSHED, 0);   /* skipped, not extended */
			CHECK_EQ(rig_hdr(&r)->hush_count, 0);
			CHECK_EQ(rig_hdr(&r)->hush_until_ms, 0);
		}
		CHECK_CLEAN(&r.f);
		rig_free(&r);
	}
}

/* ------------------------------------------------------------------ reset */

static void test_reset_is_its_own_command(void)
{
	rig r;
	uint32_t seq = 2;
	ffile *f;
	ready(&r);
	/* frames 18, 60 and 16 ms apart (the tick-to-us conversion rounds down: allow 1 us) */
	mcpprobe_core_frame_end(&r.core);
	rig_advance(&r, 18);
	mcpprobe_core_frame_end(&r.core);
	rig_advance(&r, 60);
	mcpprobe_core_frame_end(&r.core);
	rig_advance(&r, 16);
	mcpprobe_core_frame_end(&r.core);
	CHECK_EQ(rig_ctr(&r)->frames, 4);
	CHECK(rig_ctr(&r)->frame_us_max >= 59999 && rig_ctr(&r)->frame_us_max <= 60000);
	CHECK(rig_ctr(&r)->frame_us_last >= 15999 && rig_ctr(&r)->frame_us_last <= 16000);
	CHECK_EQ(rig_ctr(&r)->hist[2], 1); /* 18 ms: < 20 */
	CHECK_EQ(rig_ctr(&r)->hist[6], 1); /* 60 ms: >= 50 */
	CHECK_EQ(rig_ctr(&r)->hist[1], 1); /* 16 ms: < 17.5 */
	CHECK_EQ(rig_ctr(&r)->max_epoch, 0);

	/* a state request does not reset anything */
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, seq++, 0, 3000);
	rig_tick_adv(&r);
	CHECK(rig_ctr(&r)->frame_us_max >= 59999);
	CHECK_EQ(rig_ctr(&r)->max_epoch, 0);

	rig_put_cmd(&r, MCPPROBE_CMD_RESET, S1, seq, 0, 3000);
	rig_tick_adv(&r);
	f = rig_rsp(&r, S1, seq);
	CHECK(f != NULL);
	if (f != NULL) {
		CHECK_EQ(f->len, 32 + 4);
		CHECK_EQ(mcpprobe_get_u32(f->data + 32), 1); /* max_epoch after the reset */
	}
	CHECK_EQ(rig_ctr(&r)->frame_us_max, 0);
	CHECK_EQ(rig_ctr(&r)->max_epoch, 1);
	CHECK_EQ(rig_ctr(&r)->frames, 4);        /* nothing else moved */
	CHECK(rig_ctr(&r)->frame_us_last >= 15999 && rig_ctr(&r)->frame_us_last <= 16000);
	seq++;
	rig_put_cmd(&r, MCPPROBE_CMD_RESET, S1, seq, 0, 3000);
	rig_tick_adv(&r);
	CHECK_EQ(rig_ctr(&r)->max_epoch, 2);
	seq++;

	/* a failed rename: no answer, so no reset */
	r.f.fail_op = OP_RENAME;
	r.f.fail_nth = 1;
	r.f.op_count[OP_RENAME] = 0;
	mcpprobe_core_frame_end(&r.core);
	rig_advance(&r, 40);
	mcpprobe_core_frame_end(&r.core);
	rig_put_cmd(&r, MCPPROBE_CMD_RESET, S1, seq, 0, 3000);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, seq) == NULL);
	CHECK_EQ(rig_ctr(&r)->max_epoch, 2);
	CHECK(rig_ctr(&r)->frame_us_max >= 40000);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* ------------------------------------------------------------------ wake epochs */

static void test_wake_epoch_and_hello_only(void)
{
	rig r;
	mcpprobe_header *h;
	ready(&r);
	h = rig_hdr(&r);
	CHECK_EQ(h->clock_epoch, 0);

	/* ONSUSPEND/ONSLEEP: the probe stops all FS work */
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_SUSPEND);
	r.f.apt_active = 0;
	CHECK(h->state & MCPPROBE_ST_SUSPENDED);
	{
		int calls = r.f.calls_total;
		rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 600000);
		rig_tick_adv(&r);
		rig_tick_adv(&r);
		CHECK_EQ(r.f.calls_total, calls);
	}
	/* ONWAKEUP: epoch bumps, suspended clears; only a hello is accepted until one is answered */
	r.f.apt_active = 0;
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_WAKE);
	rig_tick_adv(&r);
	CHECK_EQ(h->clock_epoch, 1);
	CHECK_EQ(h->state & MCPPROBE_ST_SUSPENDED, 0);
	CHECK(rig_rsp(&r, S1, 2) == NULL);
	CHECK_EQ(h->req_rejected, 1); /* the old state request: rejected once, never reconsidered */
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 3, 0, 600000);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 3) == NULL);
	CHECK_EQ(h->req_rejected, 2);
	rig_hello(&r, S1, 4);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 4) != NULL);
	{
		mcpprobe_header hc;
		memcpy(&hc, rig_rsp(&r, S1, 4)->data + 32 + 0x10, sizeof hc);
		CHECK_EQ(hc.clock_epoch, 1);
	}
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 5, 0, 600000);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 5) != NULL); /* back to normal after the hello */
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

static void test_restore_skipped_on_wakeup(void)
{
	/* ONRESTORE is skipped on a plain WAKEUP: a poll that sees the app active twice ends the suspend and bumps the epoch */
	rig r;
	mcpprobe_header *h;
	ready(&r);
	h = rig_hdr(&r);
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_SUSPEND);
	r.f.apt_active = 0;
	rig_tick_adv(&r);
	CHECK(h->state & MCPPROBE_ST_SUSPENDED);
	r.f.apt_active = 1;
	rig_tick_adv(&r);
	CHECK(h->state & MCPPROBE_ST_SUSPENDED); /* one sighting is not enough (the hook runs before the status flips) */
	rig_tick_adv(&r);
	CHECK_EQ(h->state & MCPPROBE_ST_SUSPENDED, 0);
	CHECK_EQ(h->clock_epoch, 1);
	rig_free(&r);
}

static void test_tick_vs_wall_clock_jump(void)
{
	rig r;
	rig_opts o;
	mcpprobe_header *h;
	int i;
	rig_opts_default(&o);
	o.wall = 1;
	CHECK_EQ(rig_init(&r, &o), 0);
	rig_set_ms(&r, 1000);
	rig_start(&r);
	rig_session(&r, S1);
	h = rig_hdr(&r);
	for (i = 0; i < 8; i++) {
		rig_tick_adv(&r);
	}
	CHECK_EQ(h->clock_epoch, 0);
	r.f.wall_off_ms += 900; /* a jump below MCPPROBE_JUMP_MS: nothing */
	rig_tick_adv(&r);
	CHECK_EQ(h->clock_epoch, 0);
	r.f.wall_off_ms += 1500; /* above it: the epoch bumps */
	rig_tick_adv(&r);
	CHECK_EQ(h->clock_epoch, 1);
	rig_tick_adv(&r);
	CHECK_EQ(h->clock_epoch, 1); /* once */
	r.f.wall_off_ms -= 3000; /* backwards too */
	rig_tick_adv(&r);
	CHECK_EQ(h->clock_epoch, 2);
	/* a starved probe thread is not a jump: both clocks advanced together */
	rig_advance(&r, 30000);
	rig_tick_adv(&r);
	CHECK_EQ(h->clock_epoch, 2);
	rig_free(&r);
}

static void test_wake_ends_hush_early(void)
{
	rig r;
	mcpprobe_header *h;
	uint32_t t0;
	ready(&r);
	h = rig_hdr(&r);
	t0 = rig_ms(&r);
	rig_put_cmd(&r, MCPPROBE_CMD_HUSH, S1, 2, 60, 3000);
	rig_tick(&r);
	CHECK(h->state & MCPPROBE_ST_HUSHED);
	rig_advance(&r, 10000);
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_WAKE);
	rig_tick(&r);
	CHECK_EQ(h->state & MCPPROBE_ST_HUSHED, 0);
	CHECK_EQ(h->hush_count, 1);
	CHECK_EQ(h->clock_epoch, 1);
	CHECK_EQ(h->hush_until_ms, t0 + 10000); /* the record says when the hush really ended */
	CHECK_EQ(h->hush_polls_at_end, h->hush_polls_at_start);
	rig_free(&r);
}

/* ------------------------------------------------------------------ busy */

static int g_busy_at_call, g_busy_seen;
static void busy_on_recheck(fake *f, int pt)
{
	rig *r = (rig *)f->user;
	if (pt == MCPPROBE_PT_FS_RECHECK && ++g_busy_seen == g_busy_at_call) {
		mcpprobe_core_busy(&r->core, 1); /* in_flight is published, busy is not yet re-checked */
		f->busy_called = 1;
	}
}

static void busy_in_call(fake *f, int op)
{
	rig *r = (rig *)f->user;
	(void)op;
	if (++g_busy_seen == g_busy_at_call) {
		mcpprobe_core_busy(&r->core, 1); /* the call has started: it may finish, nothing may start after it */
		f->busy_called = 1;
	}
}

static void test_busy_never_waits_and_bounds_fs(void)
{
	int k, i;
	for (int mode = 0; mode < 2; mode++) {
		for (k = 1; k <= 9; k++) {
			rig r;
			int open_files = 0, calls_at_busy, started_in_call;
			ready(&r);
			rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 600000);
			g_busy_at_call = k;
			g_busy_seen = 0;
			r.f.user = &r;
			if (mode == 0) {
				r.f.user_pt = busy_on_recheck;
			} else {
				r.f.on_op = busy_in_call;
			}
			rig_tick(&r); /* an answer is a list, read, open, header, chunks, close, rename, deletes */
			calls_at_busy = r.f.calls_total;
			started_in_call = r.f.fs_after_busy;
			/* busy(1) returned: more ticks make no FS call whatever happens */
			for (i = 0; i < 6; i++) {
				rig_tick_adv(&r);
			}
			CHECK_EQ(r.f.calls_total, calls_at_busy);
			CHECK_EQ(started_in_call, 0); /* at most one call starts after busy(1) returns, and here none did */
			CHECK_EQ(MP_LD(&r.core.in_flight), 0);
			CHECK(rig_hdr(&r)->state & MCPPROBE_ST_BUSY);
			if (mode == 0 && g_busy_seen >= k) {
				/* the call whose in_flight was published first was skipped, not started */
				CHECK_EQ(r.f.fs_after_busy, 0);
			}
			/* busy(0): the work resumes; an aborted answer's open handle is closed first, the request is not retried */
			mcpprobe_core_busy(&r.core, 0);
			r.f.busy_called = 0;
			r.f.user_pt = NULL;
			r.f.on_op = NULL;
			rig_tick_adv(&r);
			rig_tick_adv(&r);
			for (i = 0; i < F_MAXFILES; i++) {
				open_files += r.f.files[i].used && r.f.files[i].open_w;
			}
			CHECK_EQ(open_files, 0);
			CHECK_EQ(rig_hdr(&r)->state & MCPPROBE_ST_BUSY, 0);
			/* the probe is alive again */
			rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 3, 0, 600000);
			rig_tick_adv(&r);
			rig_tick_adv(&r);
			CHECK(rig_rsp(&r, S1, 3) != NULL);
			CHECK_CLEAN(&r.f);
			rig_free(&r);
		}
	}
}

static void test_busy_returns_at_once(void)
{
	/* busy(1) is a store, a barrier and a state bit: it works with the probe thread never scheduled */
	rig r;
	rig_opts o;
	rig_opts_default(&o);
	CHECK_EQ(rig_init(&r, &o), 0);
	rig_set_ms(&r, 100);
	mcpprobe_core_start(&r.core);
	mcpprobe_core_busy(&r.core, 1);
	CHECK(rig_hdr(&r)->state & MCPPROBE_ST_BUSY);
	CHECK_EQ(MP_LD(&r.core.busy), 1);
	rig_tick(&r); /* started, but busy: even the folder chain is not touched */
	rig_tick(&r);
	CHECK_EQ(r.f.calls_total, 0);
	CHECK_EQ(rig_hdr(&r)->fs_calls, 0);
	mcpprobe_core_busy(&r.core, 0);
	rig_tick(&r); /* a busy skip of the setup is retried at once */
	rig_tick(&r);
	CHECK(rig_hdr(&r)->fs_calls > 0);
	CHECK(r.core.setup_done);
	rig_free(&r);
}

/* ------------------------------------------------------------------ M1: the last APT hook wins */

static void test_wake_then_suspend_before_a_tick(void)
{
	/* ONWAKEUP and then ONSUSPEND (HOME pressed at once) before the probe's next tick: the app sits in HOME, so the
	   probe must stay silent; the wake is counted (the epoch bumps) but does not end the later suspend */
	rig r;
	mcpprobe_header *h;
	int calls, i;
	ready(&r);
	h = rig_hdr(&r);
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_WAKE);
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_SUSPEND);
	r.f.apt_active = 0;
	CHECK(h->state & MCPPROBE_ST_SUSPENDED);
	calls = r.f.calls_total;
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 600000);
	for (i = 0; i < 5; i++) {
		rig_tick_adv(&r);
	}
	CHECK(h->state & MCPPROBE_ST_SUSPENDED);
	CHECK_EQ(r.f.calls_total, calls); /* no listing, no FS call at all */
	CHECK_EQ(h->clock_epoch, 1);
	CHECK_EQ(r.f.viol_suspended, 0);
	/* the next wake ends it, and the epoch moves again */
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_WAKE);
	CHECK_EQ(h->state & MCPPROBE_ST_SUSPENDED, 0); /* cleared by the hook itself */
	rig_tick_adv(&r);
	CHECK_EQ(h->clock_epoch, 2);
	rig_hello(&r, S1, 3);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 3) != NULL);
	CHECK_CLEAN(&r.f);
	rig_free(&r);

	/* the reverse order: a suspend, then a wake: running again, whatever aptIsActive says */
	ready(&r);
	h = rig_hdr(&r);
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_SUSPEND);
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_WAKE);
	r.f.apt_active = 0;
	CHECK_EQ(h->state & MCPPROBE_ST_SUSPENDED, 0);
	rig_hello(&r, S1, 2);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 2) != NULL);
	rig_free(&r);
}

static void test_sleep_is_not_ended_by_aptisactive(void)
{
	rig r;
	mcpprobe_header *h;
	int calls, i;
	ready(&r);
	h = rig_hdr(&r);
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_SLEEP);
	r.f.apt_active = 1; /* aptIsActive may stay true through a sleep: polls between ONSLEEP and the sleep see it */
	CHECK(h->state & MCPPROBE_ST_SUSPENDED);
	calls = r.f.calls_total;
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 600000);
	for (i = 0; i < 20; i++) {
		rig_tick_adv(&r);
	}
	CHECK(h->state & MCPPROBE_ST_SUSPENDED);
	CHECK_EQ(r.f.calls_total, calls);
	CHECK_EQ(h->clock_epoch, 0);
	/* a suspend on top of the sleep, then the sighting rule: still asleep */
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_SUSPEND);
	for (i = 0; i < 6; i++) {
		rig_tick_adv(&r);
	}
	CHECK(h->state & MCPPROBE_ST_SUSPENDED);
	CHECK_EQ(r.f.calls_total, calls);
	/* only a wake ends it (bit 6 is the OR of both words) */
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_WAKE);
	CHECK_EQ(h->state & MCPPROBE_ST_SUSPENDED, 0);
	rig_tick_adv(&r);
	CHECK_EQ(h->clock_epoch, 1);
	CHECK_EQ(r.f.viol_suspended, 0);
	rig_free(&r);

	/* ... or a clock jump: the tick and osGetTime diverged, so the app slept and is awake again */
	{
		rig_opts o;
		rig_opts_default(&o);
		o.wall = 1;
		CHECK_EQ(rig_init(&r, &o), 0);
		rig_set_ms(&r, 1000);
		rig_start(&r);
		rig_session(&r, S1);
		h = rig_hdr(&r);
		for (i = 0; i < 4; i++) {
			rig_tick_adv(&r);
		}
		mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_SLEEP);
		rig_tick_adv(&r);
		CHECK(h->state & MCPPROBE_ST_SUSPENDED);
		r.f.wall_off_ms += 5000;
		rig_tick_adv(&r);
		CHECK_EQ(h->state & MCPPROBE_ST_SUSPENDED, 0);
		CHECK_EQ(h->clock_epoch, 1);
		rig_free(&r);
	}
}

/* ------------------------------------------------------------------ m12: busy nests */

static void test_busy_is_a_count(void)
{
	rig r;
	mcpprobe_header *h;
	ready(&r);
	h = rig_hdr(&r);
	mcpprobe_core_busy(&r.core, 1); /* two threads that save at once */
	mcpprobe_core_busy(&r.core, 1);
	mcpprobe_core_busy(&r.core, 0); /* one is done: the other still saves */
	CHECK(h->state & MCPPROBE_ST_BUSY);
	CHECK_EQ(MP_LD(&r.core.busy), 1);
	{
		int calls = r.f.calls_total;
		rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 600000);
		rig_tick_adv(&r);
		rig_tick_adv(&r);
		CHECK_EQ(r.f.calls_total, calls);
	}
	mcpprobe_core_busy(&r.core, 0);
	CHECK_EQ(h->state & MCPPROBE_ST_BUSY, 0);
	mcpprobe_core_busy(&r.core, 0); /* an unmatched busy(0) never goes below zero ... */
	CHECK_EQ(MP_LD(&r.core.busy), 0);
	mcpprobe_core_busy(&r.core, 1); /* ... so the next busy(1) is a busy */
	CHECK(h->state & MCPPROBE_ST_BUSY);
	mcpprobe_core_busy(&r.core, 0);
	CHECK_EQ(h->state & MCPPROBE_ST_BUSY, 0);
	rig_free(&r);
}

/* ------------------------------------------------------------------ m7: a busy-skipped answer is counted and retried */

static int g_skip_op, g_skip_nth, g_skip_n;
static void busy_at_op(fake *f, int op)
{
	rig *r = (rig *)f->user;
	if (op == g_skip_op && ++g_skip_n == g_skip_nth) {
		mcpprobe_core_busy(&r->core, 1);
		f->busy_called = 1;
	}
}

static void test_skipped_answer_is_counted_and_retried(void)
{
	static const struct { int op, nth; } cuts[] = {{OP_OPEN_W, 1}, {OP_WRITE, 1}, {OP_WRITE, 2}, {OP_CLOSE, 1}};
	size_t k;
	int kind, i;
	for (kind = 0; kind < 4; kind++) { /* 0 state, 1 hello of the current session, 2 hello of another session, 3 frame */
		for (k = 0; k < sizeof cuts / sizeof cuts[0]; k++) {
			rig r;
			rig_opts o;
			uint32_t sess = kind == 2 ? 0x22222222u : S1, open_files = 0;
			mcpprobe_header *h;
			rig_opts_default(&o);
			o.frame_cap = RIG_FRAME_CAP;
			CHECK_EQ(rig_init(&r, &o), 0);
			rig_set_ms(&r, 1000);
			rig_start(&r);
			rig_session(&r, S1);
			rig_advance(&r, 250);
			h = rig_hdr(&r);
			if (kind == 0) {
				rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 600000);
			} else if (kind == 3) {
				rig_put_cmd(&r, MCPPROBE_CMD_FRAME, S1, 2, 0, 600000);
			} else {
				rig_hello(&r, sess, 2 - (sess != S1));
			}
			g_skip_op = cuts[k].op;
			g_skip_nth = cuts[k].nth;
			g_skip_n = 0;
			r.f.user = &r;
			r.f.on_op = busy_at_op;
			for (i = 0; i < 3; i++) {
				if (kind == 3) {
					mcpprobe_core_frame_end(&r.core);
				}
				rig_tick(&r);
			}
			CHECK_EQ(h->answers_skipped, 1);
			CHECK(rig_rsp(&r, sess, sess == S1 ? 2 : 1) == NULL);
			CHECK_EQ(r.f.fs_after_busy, 0);
			r.f.on_op = NULL;
			mcpprobe_core_busy(&r.core, 0);
			r.f.busy_called = 0;
			for (i = 0; i < 6; i++) {
				if (kind == 3) {
					mcpprobe_core_frame_end(&r.core);
				}
				rig_tick_adv(&r);
			}
			CHECK(rig_rsp(&r, sess, sess == S1 ? 2 : 1) != NULL); /* retried and answered */
			CHECK_EQ(h->answers_skipped, 1);
			CHECK_EQ(h->req_rejected, 0);
			CHECK_EQ(h->req_superseded, 0);
			if (kind == 2) {
				CHECK_EQ(r.core.cur_session, sess);
			}
			{
				int f;
				for (f = 0; f < F_MAXFILES; f++) {
					open_files += r.f.files[f].used && r.f.files[f].open_w;
				}
			}
			CHECK_EQ(open_files, 0);
			CHECK_CLEAN(&r.f);
			rig_free(&r);
		}
	}
}

/* ------------------------------------------------------------------ m8: stop */

static int g_stop_chunks;
static void stop_at_chunk(fake *f, int pt)
{
	rig *r = (rig *)f->user;
	if (pt == MCPPROBE_PT_CHUNK && ++g_stop_chunks == 2) {
		mcpprobe_core_stop(&r->core);
	}
}

static void test_stop_ends_fs_work_at_once(void)
{
	rig r;
	int i, calls, open_files = 0;
	ready(&r);
	for (i = 0; i < 40; i++) {
		char t[80];
		snprintf(t, sizeof t, "a log line so that the state answer takes several chunks %d", i);
		mcpprobe_core_log(&r.core, t);
	}
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 600000);
	g_stop_chunks = 0;
	r.f.user = &r;
	r.f.user_pt = stop_at_chunk;
	rig_tick(&r); /* stopped between the second chunk's check and its write */
	CHECK_EQ(g_stop_chunks, 2);
	calls = r.f.calls_total;
	for (i = 0; i < 4; i++) {
		rig_tick_adv(&r);
	}
	CHECK_EQ(r.f.calls_total, calls); /* nothing starts after the stop, not even the close or the clean-up */
	CHECK_EQ(r.f.viol_stopped, 0);
	CHECK(r.core.wh_open); /* the .tmp is still open: the joiner closes it */
	r.f.core = NULL; /* the probe thread is gone by now: finish() is the one FS call outside the in_flight protocol */
	mcpprobe_core_finish(&r.core);
	r.f.core = &r.core;
	CHECK(!r.core.wh_open);
	for (i = 0; i < F_MAXFILES; i++) {
		open_files += r.f.files[i].used && r.f.files[i].open_w;
	}
	CHECK_EQ(open_files, 0);
	CHECK(rig_rsp(&r, S1, 2) == NULL);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

void run_hush(void)
{
	RUN(test_hush_ordering_and_counters);
	RUN(test_hush_argument_bounds);
	RUN(test_hush_freeze_between_rename_and_set);
	RUN(test_reset_is_its_own_command);
	RUN(test_wake_epoch_and_hello_only);
	RUN(test_restore_skipped_on_wakeup);
	RUN(test_tick_vs_wall_clock_jump);
	RUN(test_wake_ends_hush_early);
	RUN(test_busy_never_waits_and_bounds_fs);
	RUN(test_busy_returns_at_once);
	RUN(test_wake_then_suspend_before_a_tick);
	RUN(test_sleep_is_not_ended_by_aptisactive);
	RUN(test_busy_is_a_count);
	RUN(test_skipped_answer_is_counted_and_retried);
	RUN(test_stop_ends_fs_work_at_once);
}
