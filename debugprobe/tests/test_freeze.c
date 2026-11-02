/* SPDX-License-Identifier: GPL-3.0-or-later */
/* Freeze injection (plan v3 7.1, review 2 B1 point 5): a freeze of arbitrary length - the Rosalina menu locks every
   app thread - inserted between every check and its action, for every command, with the invariants:
   - no hush outside [t_check, hush_until), the hush's extent fixed at its check (never later than exp + arg);
   - no FS call while hushed;
   - a late reset changes only frame_us_max / max_epoch, and bumps max_epoch exactly once if it was answered;
   - nothing else in the counters, the frame section or the header's identity changes;
   - every step op follows its own passing check with nothing in between (checked inside the fake FS);
   - no handle left open, nothing counted twice, no torn answer file. */
#include "rig.h"

#define S1 0x11111111u
#define LIFE 3000u
#define HUSH_S 30u

static int g_pt, g_nth, g_hits;
static uint32_t g_freeze;
static uint32_t g_freeze_at_ms;

static void pt_hook(fake *f, int pt)
{
	rig *r = (rig *)f->user;
	if (pt == g_pt && ++g_hits == g_nth) {
		g_freeze_at_ms = rig_ms(r);
		rig_set_ms(r, rig_ms(r) + g_freeze);
	}
}

typedef struct {
	int cases, hit_cases;
	int hush_set, hush_skipped, rsp_made, late_rsp;
} fstat;

static fstat g_stat;

static void run_case(int cmd, int pt, int nth, uint32_t freeze, uint32_t pre_starve)
{
	rig r;
	rig_opts o;
	reqspec s;
	uint8_t base_ctr[0x800], base_hdr[0x100], base_frame_hdr[32];
	mcpprobe_header *h;
	uint32_t T0, exp, seq = 2, iter, polls_hushed_seen = 0;
	ffile *f;
	int k, observed_hushed = 0, hit;
	uint32_t base_rej, base_exp, base_epoch;
	char msg[160];

	rig_opts_default(&o);
	o.frame_cap = RIG_FRAME_CAP; /* a frame request really captures: the default shape is 400 x 240 RGB565 */
	CHECK_EQ(rig_init(&r, &o), 0);
	rig_set_ms(&r, 5000);
	rig_start(&r);
	rig_session(&r, S1);
	for (k = 0; k < 40; k++) {
		char t[80];
		snprintf(t, sizeof t, "a log line to make the state answer span several chunks, number %d", k);
		mcpprobe_core_log(&r.core, t);
	}
	/* a non-zero frame_us_max, so a reset has something to clear */
	mcpprobe_core_frame_end(&r.core);
	rig_advance(&r, 33);
	mcpprobe_core_frame_end(&r.core);
	rig_advance(&r, 300);
	rig_tick(&r);
	h = rig_hdr(&r);
	memcpy(base_ctr, r.core.ctr, sizeof base_ctr);
	memcpy(base_hdr, r.core.hdr, sizeof base_hdr);
	memcpy(base_frame_hdr, r.core.fhdr, sizeof base_frame_hdr);
	base_rej = h->req_rejected;
	base_exp = h->req_expired;
	base_epoch = h->clock_epoch;

	T0 = rig_ms(&r);
	exp = cmd == MCPPROBE_CMD_HELLO ? 0u : T0 + LIFE;
	memset(&s, 0, sizeof s);
	s.cmd = cmd;
	s.session = S1;
	s.seq = seq;
	s.nonce = cmd == MCPPROBE_CMD_HELLO ? 0u : h->boot_nonce;
	s.arg = cmd == MCPPROBE_CMD_HUSH ? HUSH_S : 0u;
	s.exp = exp;
	rig_put_req(&r, &s);

	g_pt = pt;
	g_nth = nth;
	g_hits = 0;
	g_freeze = freeze;
	g_freeze_at_ms = 0;
	r.f.user = &r;
	r.f.user_pt = pt_hook;
	if (pre_starve != 0) {
		rig_advance(&r, pre_starve); /* the probe thread was not scheduled for a while */
	}

	for (iter = 0; iter < 700; iter++) {
		if (cmd == MCPPROBE_CMD_FRAME) {
			mcpprobe_core_frame_end(&r.core); /* the render thread */
		}
		rig_tick(&r);
		if (h->state & MCPPROBE_ST_HUSHED) {
			observed_hushed = 1;
			polls_hushed_seen++;
		}
		rig_advance(&r, iter < 80 ? 50u : (iter < 300 ? 250u : 20000u));
	}
	hit = g_hits >= nth || pt == 0;
	g_stat.cases++;
	if (!hit) {
		rig_free(&r);
		return;
	}
	g_stat.hit_cases++;
	snprintf(msg, sizeof msg, "cmd %d pt %d nth %d freeze %u starve %u", cmd, pt, nth, freeze, pre_starve);

	/* 1. the fake FS saw no violation: step ops follow their check hooks, before exp; no FS call while hushed; no write
	      outside the folder; no handle misuse; no rename onto an existing name */
	if (r.f.viol != 0) {
		printf("  [%s]\n", msg);
	}
	CHECK_CLEAN(&r.f);
	CHECK_EQ(r.f.viol_hushed, 0);
	/* 2. nothing left open, no flag stuck */
	{
		int open_files = 0;
		for (k = 0; k < F_MAXFILES; k++) {
			open_files += r.f.files[k].used && r.f.files[k].open_w;
		}
		CHECK_EQ(open_files, 0);
	}
	CHECK_EQ(MP_LD(&r.core.in_flight), 0);
	CHECK_EQ(h->state & (MCPPROBE_ST_HUSHED | MCPPROBE_ST_BUSY | MCPPROBE_ST_SUSPENDED), 0);
	CHECK_EQ(r.core.wait.active, 0);
	CHECK_EQ(MP_LD(&r.core.fstate), 0);
	/* 3. counted at most once */
	CHECK((h->req_rejected - base_rej) + (h->req_expired - base_exp) <= 1);
	CHECK_EQ(h->clock_epoch, base_epoch);
	CHECK_EQ(r.core.cur_session, S1);
	/* 4. the answer file, if any, is whole and honest */
	f = rig_rsp(&r, S1, seq);
	if (f != NULL) {
		mcpprobe_resp_hdr rh;
		g_stat.rsp_made++;
		CHECK_EQ(mcpprobe_resp_check(f->data, f->len, &rh), 0);
		CHECK_EQ(rh.cmd, cmd);
		CHECK_EQ(rh.seq, seq);
		CHECK_EQ(rh.session, S1);
		if (exp != 0 && g_freeze_at_ms >= exp) {
			g_stat.late_rsp++;
		}
	}
	/* 5. the identity part of the header is unchanged; the counters change only as the command allows */
	CHECK(memcmp(r.core.hdr, base_hdr, 0x14) == 0);        /* magic, abi, sizes, nonce */
	CHECK(memcmp((uint8_t *)r.core.hdr + 0x80, base_hdr + 0x80, 0x80) == 0);
	{
		uint8_t now_ctr[0x800];
		uint32_t diff = 0, i, allowed_lo = 0, allowed_hi = 0;
		memcpy(now_ctr, r.core.ctr, sizeof now_ctr);
		if (cmd == MCPPROBE_CMD_FRAME) {
			allowed_lo = 0x008; allowed_hi = 0x038; /* frames, frame_us_last/max, hist: the render thread's own */
		}
		for (i = 0; i < 0x800; i++) {
			int allowed = (i >= allowed_lo && i < allowed_hi) ||
			              (cmd == MCPPROBE_CMD_RESET && ((i >= 0x14 && i < 0x1C)));
			if (now_ctr[i] != base_ctr[i] && !allowed) {
				diff++;
			}
		}
		CHECK_EQ(diff, 0);
	}
	if (cmd == MCPPROBE_CMD_RESET) {
		/* a late reset only moves frame_us_max and max_epoch, and exactly once if it was answered */
		CHECK_EQ(rig_ctr(&r)->max_epoch, f != NULL ? 1u : 0u);
		CHECK(f != NULL ? rig_ctr(&r)->frame_us_max == 0 : rig_ctr(&r)->frame_us_max != 0);
	}
	if (cmd != MCPPROBE_CMD_FRAME) {
		CHECK(memcmp(r.core.fhdr, base_frame_hdr, 32) == 0); /* the frame section is untouched */
	}
	/* 6. hush: no hush outside [t_check, hush_until); its extent is fixed at its check */
	if (cmd == MCPPROBE_CMD_HUSH) {
		if (h->hush_count == 1) {
			uint32_t until = h->hush_until_ms, t_check = until - HUSH_S * 1000u, started = h->hush_started_ms;
			g_stat.hush_set++;
			CHECK(f != NULL);
			CHECK(polls_hushed_seen > 0 && polls_hushed_seen < 700); /* seen hushed, and not for the whole run */
			CHECK(!mcpprobe_before(t_check, T0));                 /* t_check >= T0 */
			CHECK(mcpprobe_before(t_check, exp));                  /* the check was before exp */
			CHECK(!mcpprobe_before(started, t_check));             /* started >= t_check */
			CHECK(mcpprobe_before(started, until));                /* started < until */
			CHECK(!mcpprobe_before(exp + HUSH_S * 1000u, until));  /* until <= exp + arg: the server's window covers it */
			CHECK_EQ(h->hush_polls_at_end, h->hush_polls_at_start);
			CHECK_EQ(h->hush_fs_calls_at_end, h->hush_fs_calls_at_start);
			CHECK(observed_hushed);
		} else {
			g_stat.hush_skipped++;
			CHECK_EQ(h->hush_count, 0);
			CHECK(!observed_hushed);
			CHECK_EQ(h->hush_until_ms, 0);
		}
		if (f == NULL) {
			CHECK_EQ(h->hush_count, 0); /* no answer: no hush */
		}
	} else {
		CHECK_EQ(h->hush_count, 0);
		CHECK(!observed_hushed);
	}
	rig_free(&r);
}

static void test_freeze_injection_matrix(void)
{
	static const int cmds[] = {MCPPROBE_CMD_HELLO, MCPPROBE_CMD_STATE, MCPPROBE_CMD_FRAME, MCPPROBE_CMD_HUSH, MCPPROBE_CMD_RESET};
	static const struct { int pt, nth; } points[] = {
		{MCPPROBE_PT_READ, 1},        {MCPPROBE_PT_OPEN, 1},       {MCPPROBE_PT_HEADER, 1},
		{MCPPROBE_PT_CHUNK, 1},       {MCPPROBE_PT_CHUNK, 3},      {MCPPROBE_PT_CHUNK, 5},
		{MCPPROBE_PT_RENAME, 1},      {MCPPROBE_PT_HUSH_SET, 1},   {MCPPROBE_PT_RESET_APPLY, 1},
		{MCPPROBE_PT_FRAME_ARM, 1},   {MCPPROBE_PT_FRAME_COPY, 1}, {MCPPROBE_PT_FS_RECHECK, 1},
		{MCPPROBE_PT_FS_RECHECK, 2},  {MCPPROBE_PT_FS_RECHECK, 3}, {MCPPROBE_PT_FS_RECHECK, 5},
		{MCPPROBE_PT_FS_RECHECK, 8},  {MCPPROBE_PT_FS_RECHECK, 12},
	};
	static const uint32_t freezes[] = {1, 400, 2900, 3001, 5000, 29999, 31000, 700000};
	size_t ci, pi, fi;
	int before = g_fails;
	for (ci = 0; ci < sizeof cmds / sizeof cmds[0]; ci++) {
		for (pi = 0; pi < sizeof points / sizeof points[0]; pi++) {
			for (fi = 0; fi < sizeof freezes / sizeof freezes[0]; fi++) {
				run_case(cmds[ci], points[pi].pt, points[pi].nth, freezes[fi], 0);
				if (g_fails != before) {
					printf("  (first failing case above: cmd %d, point %d #%d, freeze %u)\n", cmds[ci], points[pi].pt,
					       points[pi].nth, freezes[fi]);
					return;
				}
			}
		}
		/* whole-poll starvation: the probe thread sleeps through part or all of the window before it lists */
		for (fi = 0; fi < 6; fi++) {
			static const uint32_t starve[] = {0, 1500, 2999, 3000, 6000, 900000};
			run_case(cmds[ci], 0, 1, 0, starve[fi]);
		}
	}
	/* the matrix exercised what it claims to */
	CHECK(g_stat.hit_cases > 400);
	CHECK(g_stat.hush_set > 20);
	CHECK(g_stat.hush_skipped > 20);
	CHECK(g_stat.rsp_made > 100);
	CHECK(g_stat.late_rsp > 5); /* late-but-whole answers happen (the table allows them) */
	printf("    %d cases, %d reached their point, %d answers (%d made after a freeze past exp), %d hushes set, %d skipped\n",
	       g_stat.cases, g_stat.hit_cases, g_stat.rsp_made, g_stat.late_rsp, g_stat.hush_set, g_stat.hush_skipped);
}

/* ------------------------------------------------------------------ M2: a suspend inside a tick stops FS work at once */

static int g_sp_pt, g_sp_nth, g_sp_hits, g_sp_kind, g_sp_calls_at, g_sp_fired, g_sp_cases, g_sp_fired_cases;

static void susp_hook(fake *f, int pt)
{
	rig *r = (rig *)f->user;
	if (pt == g_sp_pt && ++g_sp_hits == g_sp_nth) {
		g_sp_calls_at = f->calls_total;
		g_sp_fired = 1;
		mcpprobe_core_apt_event(&r->core, g_sp_kind == 0 ? MCPPROBE_APT_SUSPEND : MCPPROBE_APT_SLEEP);
	}
}

/* ONSUSPEND / ONSLEEP fires at a hook point (the app's APT hook runs on another thread, so it can fire between any
   check and its action). The rig fails any FS call that starts while the suspended bit is set. */
static void run_susp_case(int cmd, int pt, int nth, int kind)
{
	rig r;
	rig_opts o;
	reqspec s;
	uint32_t iter, seq = 2;
	int k, open_files = 0;
	mcpprobe_header *h;

	rig_opts_default(&o);
	o.frame_cap = RIG_FRAME_CAP;
	CHECK_EQ(rig_init(&r, &o), 0);
	rig_set_ms(&r, 5000);
	rig_start(&r);
	rig_session(&r, S1);
	for (k = 0; k < 40; k++) {
		char t[80];
		snprintf(t, sizeof t, "a log line to make the state answer span several chunks, number %d", k);
		mcpprobe_core_log(&r.core, t);
	}
	rig_advance(&r, 300);
	rig_tick(&r);
	h = rig_hdr(&r);
	memset(&s, 0, sizeof s);
	s.cmd = cmd;
	s.session = S1;
	s.seq = seq;
	s.nonce = cmd == MCPPROBE_CMD_HELLO ? 0u : h->boot_nonce;
	s.arg = cmd == MCPPROBE_CMD_HUSH ? HUSH_S : 0u;
	s.exp = cmd == MCPPROBE_CMD_HELLO ? 0u : rig_ms(&r) + 60000u;
	rig_put_req(&r, &s);
	g_sp_pt = pt;
	g_sp_nth = nth;
	g_sp_hits = 0;
	g_sp_kind = kind;
	g_sp_fired = 0;
	g_sp_calls_at = 0;
	r.f.user = &r;
	r.f.user_pt = susp_hook;
	for (iter = 0; iter < 60; iter++) {
		if (cmd == MCPPROBE_CMD_FRAME) {
			mcpprobe_core_frame_end(&r.core);
		}
		rig_tick(&r);
		rig_advance(&r, 250);
		if (g_sp_fired && kind == 1) {
			/* asleep (aptIsActive may even say true): not one FS call after the event, however long it lasts */
			r.f.apt_active = 1;
			CHECK_EQ(r.f.calls_total, g_sp_calls_at);
			CHECK(h->state & MCPPROBE_ST_SUSPENDED);
		}
	}
	g_sp_cases++;
	g_sp_fired_cases += g_sp_fired;
	if (g_sp_fired) {
		CHECK_EQ(r.f.viol_suspended, 0);
		CHECK_EQ(r.f.viol_hushed, 0);
		if (kind == 1) {
			CHECK_EQ(r.f.calls_total, g_sp_calls_at);
			mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_WAKE);
		}
	}
	/* resumed (the sighting rule ends an ONSUSPEND; a wake ended the sleep): the handle the cut answer left open is
	   closed by the tick, and the probe answers a hello again */
	r.f.user_pt = NULL;
	rig_hello(&r, S1, 3);
	for (iter = 0; iter < 12; iter++) {
		rig_tick_adv(&r);
	}
	if (g_sp_fired) {
		CHECK(rig_rsp(&r, S1, 3) != NULL);
	}
	for (k = 0; k < F_MAXFILES; k++) {
		open_files += r.f.files[k].used && r.f.files[k].open_w;
	}
	CHECK_EQ(open_files, 0);
	CHECK_EQ(MP_LD(&r.core.in_flight), 0);
	CHECK_EQ(r.core.wh_open, 0);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

static void test_suspend_inside_a_tick(void)
{
	static const int cmds[] = {MCPPROBE_CMD_HELLO, MCPPROBE_CMD_STATE, MCPPROBE_CMD_FRAME, MCPPROBE_CMD_HUSH, MCPPROBE_CMD_RESET};
	static const struct { int pt, nth; } points[] = {
		{MCPPROBE_PT_READ, 1},       {MCPPROBE_PT_OPEN, 1},      {MCPPROBE_PT_HEADER, 1},    {MCPPROBE_PT_CHUNK, 1},
		{MCPPROBE_PT_CHUNK, 2},      {MCPPROBE_PT_RENAME, 1},    {MCPPROBE_PT_HUSH_SET, 1},  {MCPPROBE_PT_RESET_APPLY, 1},
		{MCPPROBE_PT_FRAME_ARM, 1},  {MCPPROBE_PT_FS_RECHECK, 1}, {MCPPROBE_PT_FS_RECHECK, 2}, {MCPPROBE_PT_FS_RECHECK, 3},
		{MCPPROBE_PT_FS_RECHECK, 4}, {MCPPROBE_PT_FS_RECHECK, 5}, {MCPPROBE_PT_FS_RECHECK, 6}, {MCPPROBE_PT_FS_RECHECK, 7},
		{MCPPROBE_PT_FS_RECHECK, 8}, {MCPPROBE_PT_FS_RECHECK, 10}, {MCPPROBE_PT_FS_RECHECK, 14},
	};
	size_t ci, pi;
	int kind, before = g_fails;
	for (kind = 0; kind < 2; kind++) {
		for (ci = 0; ci < sizeof cmds / sizeof cmds[0]; ci++) {
			for (pi = 0; pi < sizeof points / sizeof points[0]; pi++) {
				run_susp_case(cmds[ci], points[pi].pt, points[pi].nth, kind);
				if (g_fails != before) {
					printf("  (first failing case above: kind %d, cmd %d, point %d #%d)\n", kind, cmds[ci], points[pi].pt,
					       points[pi].nth);
					return;
				}
			}
		}
	}
	CHECK(g_sp_fired_cases > 120); /* the matrix reached what it claims to */
	printf("    %d suspend cases, %d fired inside a tick\n", g_sp_cases, g_sp_fired_cases);
}

void run_freeze(void)
{
	RUN(test_freeze_injection_matrix);
	RUN(test_suspend_inside_a_tick);
}
