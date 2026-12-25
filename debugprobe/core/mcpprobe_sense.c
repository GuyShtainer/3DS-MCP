/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: lid, sleep and headset (see mcpprobe_sense.h). Pure C11. */
#include "mcpprobe_sense.h"

#include <string.h>

#include "mcpprobe_port.h"

#define MODE(w) ((w) & 3u)

/* the next lid word: a new generation, so a compare-exchange against an older word fails */
static uint32_t lid_next(uint32_t w, uint32_t mode)
{
	return (((w >> 2) + 1u) << 2) | mode;
}

void mcpprobe_sense_reset(mcpprobe_sense *s)
{
	mcpprobe_sense_clear(s);
	MP_ST_REL(&s->off, 0u);
}

void mcpprobe_sense_exit(mcpprobe_sense *s)
{
	MP_ST_REL(&s->off, 1u); /* first, as mcpprobe_ovr_exit: a request still being applied applies nothing */
	mcpprobe_sense_clear(s);
}

void mcpprobe_sense_clear(mcpprobe_sense *s)
{
	MP_ST_REL(&s->lid, lid_next(MP_LD(&s->lid), MCPPROBE_SENSE_LID_NONE));
	MP_ST_REL(&s->headset, 0u);
}

int mcpprobe_sense_arg_ok(uint32_t arg)
{
	uint32_t lid = arg & MCPPROBE_SENSE_A_LID, head = (arg >> MCPPROBE_SENSE_A_HEADSET_SHIFT) & 3u;
	uint32_t secs = (arg >> MCPPROBE_SENSE_A_SECONDS_SHIFT) & 0xFFu;
	if ((arg & 0xFFFF00F0u) != 0u || head > 2u || (lid == 0u && head == 0u)) {
		return 0;
	}
	if (lid == MCPPROBE_SENSE_LID_CLOSED || lid == MCPPROBE_SENSE_LID_SLEEP) {
		return secs >= 1u && secs <= MCPPROBE_SENSE_MAX_S;
	}
	return secs == 0u;
}

int mcpprobe_sense_refused(const mcpprobe_sense *s, uint32_t arg)
{
	return (arg & MCPPROBE_SENSE_A_LID) == MCPPROBE_SENSE_LID_SLEEP && MP_LD(&s->full) != 0u;
}

void mcpprobe_sense_apply(mcpprobe_sense *s, uint32_t arg, uint32_t now_ms)
{
	uint32_t lid = arg & MCPPROBE_SENSE_A_LID, head = (arg >> MCPPROBE_SENSE_A_HEADSET_SHIFT) & 3u;
	if (MP_LD_ACQ(&s->off) != 0u) {
		return;
	}
	if (head != 0u) {
		MP_ST_REL(&s->headset, head);
	}
	if (lid != 0u) {
		if (lid != MCPPROBE_SENSE_LID_OPEN) {
			MP_ST(&s->until_ms, now_ms + 1000u * ((arg >> MCPPROBE_SENSE_A_SECONDS_SHIFT) & 0xFFu));
		}
		MP_ST_REL(&s->lid, lid_next(MP_LD(&s->lid), lid == MCPPROBE_SENSE_LID_OPEN ? MCPPROBE_SENSE_LID_NONE : lid));
	}
}

/* The lid word now; a lid whose time is up is reopened here, by whoever looks first. */
static uint32_t lid_now(mcpprobe_sense *s, uint32_t now_ms)
{
	uint32_t w = MP_LD_ACQ(&s->lid), open;
	if (MODE(w) == MCPPROBE_SENSE_LID_NONE || mcpprobe_before(now_ms, MP_LD(&s->until_ms))) {
		return w;
	}
	open = w & ~3u;
	return MP_CAS(&s->lid, &w, open) ? open : w;
}

int mcpprobe_sense_lid_closed(mcpprobe_sense *s, uint32_t now_ms)
{
	return MP_LD(&s->off) == 0u && MODE(lid_now(s, now_ms)) != MCPPROBE_SENSE_LID_NONE;
}

int mcpprobe_sense_sleep_asked(mcpprobe_sense *s, uint32_t now_ms)
{
	return MP_LD(&s->off) == 0u && MODE(lid_now(s, now_ms)) == MCPPROBE_SENSE_LID_SLEEP;
}

int mcpprobe_sense_sleep_held(mcpprobe_sense *s, uint32_t now_ms)
{
	return MP_LD_ACQ(&s->holding) != 0u && mcpprobe_sense_sleep_asked(s, now_ms);
}

int mcpprobe_sense_headset(const mcpprobe_sense *s)
{
	uint32_t h = MP_LD_ACQ(&s->headset);
	return MP_LD(&s->off) != 0u || h == 0u ? -1 : (int)(h - 1u);
}

uint32_t mcpprobe_sense_mask(mcpprobe_sense *s, uint32_t now_ms)
{
	return (mcpprobe_sense_lid_closed(s, now_ms) ? MCPPROBE_SENSE_M_LID : 0u) |
	       (mcpprobe_sense_headset(s) >= 0 ? MCPPROBE_SENSE_M_HEADSET : 0u);
}

uint32_t mcpprobe_sense_mask_after(mcpprobe_sense *s, uint32_t arg, uint32_t now_ms)
{
	uint32_t m = mcpprobe_sense_mask(s, now_ms), lid = arg & MCPPROBE_SENSE_A_LID;
	if (lid != 0u) {
		m = lid == MCPPROBE_SENSE_LID_OPEN ? m & ~MCPPROBE_SENSE_M_LID : m | MCPPROBE_SENSE_M_LID;
	}
	if (((arg >> MCPPROBE_SENSE_A_HEADSET_SHIFT) & 3u) != 0u) {
		m |= MCPPROBE_SENSE_M_HEADSET;
	}
	return m;
}

void mcpprobe_sense_hook_add(mcpprobe_sense *s, const void *cookie, mcpprobe_sense_fn fn, void *param)
{
	if (fn == 0) {
		return; /* libctru ignores a hook with no function */
	}
	if (s->nhooks >= MCPPROBE_SENSE_HOOKS) {
		MP_ST_REL(&s->full, 1u);
		return;
	}
	s->hooks[s->nhooks].cookie = cookie;
	s->hooks[s->nhooks].fn = fn;
	s->hooks[s->nhooks].param = param;
	s->nhooks++;
}

void mcpprobe_sense_hook_remove(mcpprobe_sense *s, const void *cookie)
{
	uint32_t i;
	for (i = 0; i < s->nhooks; i++) {
		if (s->hooks[i].cookie == cookie) {
			memmove(&s->hooks[i], &s->hooks[i + 1u], (s->nhooks - i - 1u) * sizeof s->hooks[0]);
			s->nhooks--;
			return;
		}
	}
}

void mcpprobe_sense_real_sleep(mcpprobe_sense *s)
{
	MP_ST_REL(&s->real_sleep, 1u);
}

/* Newest first, over a copy: a hook may register or drop hooks. */
static void run_hooks(const mcpprobe_sense *s, const mcpprobe_sense_port *port, int ev)
{
	mcpprobe_sense copy = *s;
	uint32_t i;
	for (i = copy.nhooks; i > 0u; i--) {
		port->hook(port->ctx, copy.hooks[i - 1u].fn, copy.hooks[i - 1u].param, ev);
	}
}

void mcpprobe_sense_hold(mcpprobe_sense *s, const mcpprobe_sense_port *port)
{
	uint32_t w;
	int dsp;
	if (!mcpprobe_sense_sleep_asked(s, port->now_ms(port->ctx)) || !port->sleep_allowed(port->ctx)) {
		return; /* with sleep not allowed only the shell state changes, as on a real console */
	}
	MP_ST_REL(&s->real_sleep, 0u);
	MP_ST_REL(&s->holding, 1u);
	dsp = port->dsp_sleep(port->ctx);
	run_hooks(s, port, MCPPROBE_SENSE_EV_SLEEP);
	for (;;) {
		int leave = port->step(port->ctx);
		w = lid_now(s, port->now_ms(port->ctx)); /* cleared, opened, changed to a plain close, or time up */
		if (leave || MP_LD(&s->off) != 0u || MP_LD_ACQ(&s->real_sleep) != 0u || MODE(w) != MCPPROBE_SENSE_LID_SLEEP) {
			break;
		}
	}
	MP_ST_REL(&s->holding, 0u); /* a wake-up that hangs is the app's own hang */
	if (dsp) {
		port->dsp_wake(port->ctx);
	}
	if (MP_LD_ACQ(&s->real_sleep) == 0u) { /* after a real sleep the app's hooks have already had their wake-up */
		run_hooks(s, port, MCPPROBE_SENSE_EV_WAKE);
	}
	if (MODE(w) == MCPPROBE_SENSE_LID_SLEEP) {
		(void)MP_CAS(&s->lid, &w, w & ~3u); /* left early: the lid is open again (a newer request stays) */
	}
}
