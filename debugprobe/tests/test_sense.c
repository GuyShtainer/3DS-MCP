/* SPDX-License-Identifier: GPL-3.0-or-later */
/* ABI 1.5 (NOHANDS-PLAN A1): lid, sleep and headset. The hold against a fake port that records what the app was told, then
   cmd 14 through the core. */
#include "rig.h"
#include "mcpprobe_sense.h"
#include "mcpprobe_v2.h"

#define S1 0x11111111u
#define ARG(lid, head, secs) ((uint32_t)(lid) | (uint32_t)(head) << MCPPROBE_SENSE_A_HEADSET_SHIFT | (uint32_t)(secs) << MCPPROBE_SENSE_A_SECONDS_SHIFT)

/* what happened, one letter each: D dsp sleep, W dsp wake, a/b a hook told ONSLEEP, A/B told ONWAKEUP */
static struct {
	char log[64];
	uint32_t now, steps, steps_at_wake;
	int allowed, asleep_calls_closed, held_steps, held_at_sleep_hook, held_at_wake_hook;
	uint32_t act_at; /* the step at which on_step runs */
	void (*on_step)(mcpprobe_sense *s);
	mcpprobe_sense *s;
} w;

static void say(char c)
{
	size_t n = strlen(w.log);
	if (n + 1u < sizeof w.log) {
		w.log[n] = c;
	}
}

static uint32_t p_now(void *ctx) { (void)ctx; return w.now; }
static int p_allowed(void *ctx) { (void)ctx; return w.allowed; }
static int p_dsp_sleep(void *ctx) { (void)ctx; say('D'); return 1; }
static void p_dsp_wake(void *ctx) { (void)ctx; say('W'); w.steps_at_wake = w.steps; }
static void fn_a(void) {}
static void fn_b(void) {}

static void p_hook(void *ctx, mcpprobe_sense_fn fn, void *param, int ev)
{
	(void)ctx;
	(void)param;
	*(ev == MCPPROBE_SENSE_EV_WAKE ? &w.held_at_wake_hook : &w.held_at_sleep_hook) += mcpprobe_sense_sleep_held(w.s, w.now);
	say((char)((fn == fn_a ? 'a' : 'b') - (ev == MCPPROBE_SENSE_EV_WAKE ? 'a' - 'A' : 0)));
}

static int p_step(void *ctx)
{
	(void)ctx;
	w.now += 20u;
	w.steps++;
	w.asleep_calls_closed += mcpprobe_sense_lid_closed(w.s, w.now);
	w.held_steps += mcpprobe_sense_sleep_held(w.s, w.now);
	if (w.steps == w.act_at) {
		w.on_step(w.s);
	}
	return w.steps > 1000u; /* a hold that never ends on its own */
}

static const mcpprobe_sense_port PORT = {NULL, p_now, p_allowed, p_dsp_sleep, p_dsp_wake, p_hook, p_step};
static int cookie_a, cookie_b;

/* a probe state with hooks A then B, the lid asked closed with sleep for 1 s */
static void asked(mcpprobe_sense *s)
{
	memset(s, 0, sizeof *s);
	memset(&w, 0, sizeof w);
	w.s = s;
	w.now = 5000u;
	w.allowed = 1;
	mcpprobe_sense_hook_add(s, &cookie_a, fn_a, NULL);
	mcpprobe_sense_hook_add(s, &cookie_b, fn_b, NULL);
	mcpprobe_sense_apply(s, ARG(MCPPROBE_SENSE_LID_SLEEP, 0, 1), w.now);
}

static void test_sense_sleep_in_full_order(void)
{
	mcpprobe_sense s;
	asked(&s);
	CHECK_EQ(mcpprobe_sense_sleep_asked(&s, w.now), 1);
	CHECK_EQ(mcpprobe_sense_sleep_held(&s, w.now), 0); /* a hang before the next aptMainLoop is a hang */
	mcpprobe_sense_hold(&s, &PORT);
	CHECK_EQ(w.held_at_sleep_hook, 2);
	CHECK_EQ(w.held_steps, 49);
	CHECK_EQ(w.held_at_wake_hook, 0);
	CHECK_EQ(mcpprobe_sense_sleep_held(&s, w.now), 0);
	CHECK(strcmp(w.log, "DbaWBA") == 0); /* dsp, the newest hook first, ..., dsp, the hooks again */
	CHECK_EQ(w.steps_at_wake, 50);       /* 1 s of 20 ms steps */
	CHECK_EQ(w.asleep_calls_closed, 49); /* closed all along, open at the step the time ran out */
	CHECK_EQ(mcpprobe_sense_mask(&s, w.now), 0);
	mcpprobe_sense_hold(&s, &PORT); /* the next aptMainLoop: nothing */
	CHECK(strcmp(w.log, "DbaWBA") == 0);
}

static void test_sense_clear_ends_early(void)
{
	mcpprobe_sense s;
	asked(&s);
	w.act_at = 5;
	w.on_step = mcpprobe_sense_clear;
	mcpprobe_sense_hold(&s, &PORT);
	CHECK(strcmp(w.log, "DbaWBA") == 0);
	CHECK_EQ(w.steps, 5);
}

static void test_sense_real_sleep_during_the_hold(void)
{
	mcpprobe_sense s;
	asked(&s);
	w.act_at = 3;
	w.on_step = mcpprobe_sense_real_sleep;
	mcpprobe_sense_hold(&s, &PORT);
	CHECK(strcmp(w.log, "DbaW") == 0); /* the sound is woken; the hooks are not told a second wake-up */
	CHECK_EQ(w.steps, 3);
	CHECK_EQ(mcpprobe_sense_mask(&s, w.now), 0);
}

static void test_sense_sleep_not_allowed(void)
{
	mcpprobe_sense s;
	asked(&s);
	w.allowed = 0;
	mcpprobe_sense_hold(&s, &PORT);
	CHECK(strcmp(w.log, "") == 0);
	CHECK_EQ(w.steps, 0);
	CHECK_EQ(mcpprobe_sense_sleep_asked(&s, w.now), 1);
	CHECK_EQ(mcpprobe_sense_sleep_held(&s, w.now), 0); /* a hang now is a hang */
	CHECK_EQ(mcpprobe_sense_lid_closed(&s, w.now), 1); /* only the shell state changed */
	CHECK_EQ(mcpprobe_sense_lid_closed(&s, w.now + 1000u), 0); /* and it reopens by itself */
}

static void test_sense_seventeenth_hook(void)
{
	mcpprobe_sense s;
	int cookies[17], i;
	memset(&s, 0, sizeof s);
	for (i = 0; i < 17; i++) {
		CHECK_EQ(mcpprobe_sense_refused(&s, ARG(MCPPROBE_SENSE_LID_SLEEP, 0, 10)), 0);
		mcpprobe_sense_hook_add(&s, &cookies[i], fn_a, NULL);
	}
	CHECK_EQ(s.nhooks, 16);
	mcpprobe_sense_hook_remove(&s, &cookies[0]); /* the copy missed one, so it stays refused */
	CHECK_EQ(mcpprobe_sense_refused(&s, ARG(MCPPROBE_SENSE_LID_SLEEP, 0, 10)), 1);
	CHECK_EQ(mcpprobe_sense_refused(&s, ARG(MCPPROBE_SENSE_LID_CLOSED, 0, 10)), 0);
}

/* ---- cmd 14 through the core ---- */
static int ask14(rig *r, uint32_t seq, int cmd, uint32_t arg, uint32_t *status, uint32_t *value)
{
	reqspec q;
	ffile *f;
	mcpprobe_resp_hdr rh;
	memset(&q, 0, sizeof q);
	q.cmd = cmd;
	q.session = S1;
	q.seq = seq;
	q.nonce = rig_hdr(r)->boot_nonce;
	q.arg = arg;
	q.exp = rig_ms(r) + 3000;
	rig_put_req(r, &q);
	rig_tick_adv(r);
	f = rig_rsp(r, S1, seq);
	if (f == NULL || mcpprobe_resp_check(f->data, f->len, &rh) != 0 || rh.payload_bytes != 8) {
		return -1;
	}
	*status = mcpprobe_get_u32(f->data + 32);
	*value = mcpprobe_get_u32(f->data + 36);
	return rh.result == MCPPROBE_RES_OK ? 0 : -1;
}

static void ready(rig *r, mcpprobe_sense *s)
{
	rig_opts o;
	rig_opts_default(&o);
	o.sense = s;
	CHECK_EQ(rig_init(r, &o), 0);
	rig_set_ms(r, 1000);
	rig_start(r);
	rig_session(r, S1);
	rig_advance(r, 250);
}

static int log_lines_with(rig *r, const char *what)
{
	static uint8_t out[65536];
	mcpprobe_ring_win win;
	const char *p;
	uint32_t len = mcpprobe_ring_snapshot(r->core.ring, out, &win, NULL, NULL);
	int n = 0;
	out[len < sizeof out ? len : sizeof out - 1u] = 0;
	for (p = strstr((char *)out, what); p != NULL; p = strstr(p + 1, what)) {
		n++;
	}
	return n;
}

static void test_sense_cmd14_through_the_core(void)
{
	rig r;
	mcpprobe_sense s;
	mcpprobe_counters_v2 *v;
	uint32_t st = 9, val = 9;
	memset(&s, 0, sizeof s);
	ready(&r, &s);
	v = &r.core.ctr->v2;
	CHECK_EQ(ask14(&r, 2, MCPPROBE_CMD_SENSE, ARG(MCPPROBE_SENSE_LID_SLEEP, 2, 10), &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	CHECK_EQ(val, 0x300);
	CHECK_EQ(mcpprobe_sense_lid_closed(&s, rig_ms(&r)), 1);
	CHECK_EQ(mcpprobe_sense_headset(&s), 1);
	rig_tick_adv(&r);
	mcpprobe_core_pub_copy(&r.core, rig_ms(&r));
	CHECK_EQ(v->ovr_mask, 0x300);
	CHECK_EQ(v->ovr_state, 0); /* asked, not held yet */
	s.holding = 1u;            /* as inside the hold */
	mcpprobe_core_pub_copy(&r.core, rig_ms(&r));
	CHECK_EQ(v->ovr_state, MCPPROBE_OVR_ST_LID_SLEEP);
	CHECK(v->v2_present & MCPPROBE_V2_G_OVR);
	CHECK_EQ(ask14(&r, 3, MCPPROBE_CMD_OVERRIDE_CLEAR, 0, &st, &val), 0);
	CHECK_EQ(val, 0x300); /* what was in force */
	CHECK_EQ(mcpprobe_sense_lid_closed(&s, rig_ms(&r)), 0);
	CHECK_EQ(mcpprobe_sense_headset(&s), -1);
	mcpprobe_core_pub_copy(&r.core, rig_ms(&r));
	CHECK_EQ(v->ovr_mask, 0);
	CHECK_EQ(v->ovr_state, 0);
	/* stop: nothing stays faked */
	CHECK_EQ(ask14(&r, 4, MCPPROBE_CMD_SENSE, ARG(MCPPROBE_SENSE_LID_CLOSED, 1, 60), &st, &val), 0);
	CHECK_EQ(mcpprobe_sense_headset(&s), 0);
	mcpprobe_core_stop(&r.core);
	mcpprobe_core_finish(&r.core);
	CHECK_EQ(mcpprobe_sense_lid_closed(&s, rig_ms(&r)), 0);
	CHECK_EQ(mcpprobe_sense_headset(&s), -1);
	CHECK_EQ(v->ovr_mask, 0);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

static void test_sense_cmd14_full_table_and_no_senses(void)
{
	rig r;
	mcpprobe_sense s;
	int cookies[17], i;
	uint32_t st = 9, val = 9;
	memset(&s, 0, sizeof s);
	for (i = 0; i < 17; i++) { /* an app's hooks come before the probe starts: init keeps them */
		mcpprobe_sense_hook_add(&s, &cookies[i], fn_a, NULL);
	}
	ready(&r, &s);
	CHECK_EQ(s.nhooks, 16);
	CHECK_EQ(ask14(&r, 2, MCPPROBE_CMD_SENSE, ARG(MCPPROBE_SENSE_LID_SLEEP, 2, 10), &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_UNSUPPORTED);
	CHECK_EQ(val, 0);
	CHECK_EQ(mcpprobe_sense_headset(&s), -1); /* a refused request changes nothing */
	rig_tick_adv(&r);
	rig_tick_adv(&r);
	CHECK_EQ(log_lines_with(&r, "lid sleep is refused"), 1);
	rig_free(&r);

	ready(&r, NULL);
	CHECK_EQ(ask14(&r, 2, MCPPROBE_CMD_SENSE, ARG(0, 2, 0), &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_UNSUPPORTED);
	CHECK_EQ(val, 0);
	rig_free(&r);
}

void run_sense(void)
{
	RUN(test_sense_sleep_in_full_order);
	RUN(test_sense_clear_ends_early);
	RUN(test_sense_real_sleep_during_the_hold);
	RUN(test_sense_sleep_not_allowed);
	RUN(test_sense_seventeenth_hook);
	RUN(test_sense_cmd14_through_the_core);
	RUN(test_sense_cmd14_full_table_and_no_senses);
}
