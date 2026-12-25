/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the ABI 1.6 microphone feed (mcpprobe_feed.h). */
#include <string.h>

#include "mcpprobe_crc.h"
#include "mcpprobe_feed.h"
#include "mcpprobe_override.h"
#include "mcpprobe_port.h"
#include "mcpprobe_wire.h"

#define LOAD_TRIES 100 /* about 100 ms: a pump copies at most one app buffer */

static const uint32_t mic_millihertz[MCPPROBE_MIC_RATES] = {32728498u, 16364479u, 10909499u, 8182125u};

static int try_lock(mcpprobe_feed *f)
{
	uint32_t old = 0u;
	return MP_CAS(&f->lock, &old, 1u);
}

static void relax(const mcpprobe_feed *f)
{
	if (f->port != NULL && f->port->wait != NULL) {
		f->port->wait(f->port->ctx);
	}
}

static void lock_wait(mcpprobe_feed *f)
{
	while (!try_lock(f)) {
		relax(f);
	}
}

static void unlock(mcpprobe_feed *f)
{
	MP_ST_REL(&f->lock, 0u);
}

void mcpprobe_feed_reset(mcpprobe_feed *f, uint8_t *buf, uint32_t buf_bytes)
{
	f->buf = buf;
	f->buf_bytes = buf != NULL ? buf_bytes : 0u;
	f->rate = 0u;
	f->nsamples = 0u;
	MP_ST(&f->off, 0u);
	MP_ST_REL(&f->state, MCPPROBE_FEED_OFF);
}

int mcpprobe_feed_check(const uint8_t *file, uint32_t len, uint32_t want_len, uint32_t kind)
{
	uint32_t data, rate;
	if (len != want_len || len < MCPPROBE_FEED_HDR_BYTES + 2u) {
		return MCPPROBE_OVR_E_SIZE;
	}
	data = len - MCPPROBE_FEED_HDR_BYTES;
	rate = mcpprobe_get_u32(file + 12);
	if (memcmp(file, "MCPF", 4) != 0 || mcpprobe_get_u32(file + 4) != MCPPROBE_FEED_VERSION || mcpprobe_get_u32(file + 8) != kind ||
	    rate < MCPPROBE_FEED_RATE_MIN || rate > MCPPROBE_FEED_RATE_MAX || mcpprobe_get_u32(file + 24) != 0u ||
	    mcpprobe_get_u32(file + 28) != 0u) {
		return MCPPROBE_OVR_E_MAGIC;
	}
	if (mcpprobe_get_u32(file + 16) != data || (data & 1u) != 0u) {
		return MCPPROBE_OVR_E_SIZE;
	}
	if (mcpprobe_crc32(0, file + MCPPROBE_FEED_HDR_BYTES, data) != mcpprobe_get_u32(file + 20)) {
		return MCPPROBE_OVR_E_CRC;
	}
	return MCPPROBE_OVR_OK;
}

uint32_t mcpprobe_feed_cap(const mcpprobe_feed *f)
{
	return f->buf_bytes != 0u ? f->buf_bytes - 1u : 0u;
}

int mcpprobe_feed_load_begin(mcpprobe_feed *f)
{
	int i;
	MP_ST_REL(&f->state, MCPPROBE_FEED_LOADING);
	for (i = 0; i < LOAD_TRIES; i++) {
		if (try_lock(f)) {
			unlock(f); /* whoever takes it from here on sees LOADING */
			return 1;
		}
		relax(f);
	}
	return 0;
}

void mcpprobe_feed_load_end(mcpprobe_feed *f, uint32_t len)
{
	if (len == 0u) {
		f->nsamples = 0u;
		MP_ST_REL(&f->state, MCPPROBE_FEED_OFF);
		return;
	}
	f->rate = mcpprobe_get_u32(f->buf + 12);
	f->nsamples = (len - MCPPROBE_FEED_HDR_BYTES) / 2u;
}

int mcpprobe_feed_arm(mcpprobe_feed *f)
{
	if (f->nsamples == 0u || MP_LD(&f->off) != 0u) {
		return 0;
	}
	MP_ADD(&f->gen, 1u);
	MP_ST_REL(&f->state, MCPPROBE_FEED_ARMED);
	return 1;
}

void mcpprobe_feed_clear(mcpprobe_feed *f)
{
	MP_ST_REL(&f->state, MCPPROBE_FEED_OFF);
}

/* ---------------------------------------------------------------- the pump (everything here runs with the lock held) */

static uint32_t samples_in(uint64_t ticks, uint32_t tick_hz, uint32_t millihertz)
{
	uint64_t whole = ticks / tick_hz * millihertz, rest = ticks % tick_hz;
	return (uint32_t)(whole / 1000u + (whole % 1000u * tick_hz + rest * millihertz) / ((uint64_t)tick_hz * 1000u));
}

/* the nearest file sample for output sample k at the app's rate */
static uint32_t file_index(const mcpprobe_feed *f, uint32_t k)
{
	uint32_t out = mic_millihertz[f->args.rate];
	return (uint32_t)(((uint64_t)k * f->rate * 1000u + out / 2u) / out);
}

/* The place the app asked for, never the last 4 bytes (libctru's offset word): its end, and how many samples it holds. */
static uint32_t region(const mcpprobe_feed *f, uint32_t bytes_per_sample)
{
	uint32_t limit, size;
	if (f->app_buf == NULL || f->app_bytes < 4u) {
		return 0u;
	}
	limit = f->app_bytes - 4u;
	if (f->args.offset >= limit) {
		return 0u;
	}
	size = f->args.size < limit - f->args.offset ? f->args.size : limit - f->args.offset;
	return size / bytes_per_sample;
}

static void put_sample(uint8_t *p, uint32_t encoding, uint16_t s)
{
	switch (encoding) {
	case MCPPROBE_MIC_PCM8:
		p[0] = (uint8_t)((s >> 8) ^ 0x80u);
		break;
	case MCPPROBE_MIC_PCM8_SIGNED:
		p[0] = (uint8_t)(s >> 8);
		break;
	case MCPPROBE_MIC_PCM16:
		mcpprobe_put_u16(p, (uint16_t)(s ^ 0x8000u));
		break;
	default:
		mcpprobe_put_u16(p, s);
		break;
	}
}

static void put_offset_word(mcpprobe_feed *f, uint32_t bytes_per_sample, uint32_t cap)
{
	uint32_t total = f->ring0 + f->done;
	uint8_t *word;
	if (f->app_buf == NULL || f->app_bytes < 4u) {
		return;
	}
	if (cap != 0u && f->args.loop != 0u) {
		total %= cap;
	}
	word = f->app_buf + f->app_bytes - 4u;
	mcpprobe_put_u32(word, f->args.offset + total * bytes_per_sample);
	f->port->flush(f->port->ctx, word, 4u);
}

/* sampling becomes ours, from now and from the file's start */
static void take_over(mcpprobe_feed *f)
{
	f->faking = 1u;
	f->faked = 1u;
	f->done = 0u;
	f->ring0 = 0u;
	f->src0 = 0u;
	f->seen_gen = MP_LD(&f->gen);
	f->t0 = f->port->ticks(f->port->ctx);
}

/* a new origin in time: what was written stays written */
static void rebase(mcpprobe_feed *f, uint64_t now)
{
	f->src0 += file_index(f, f->done);
	f->ring0 += f->done;
	f->done = 0u;
	f->t0 = now;
}

static void pump_locked(mcpprobe_feed *f)
{
	uint32_t state = MP_LD_ACQ(&f->state), bps, cap, due, k;
	uint64_t now;
	if (f->port == NULL || state == MCPPROBE_FEED_LOADING) {
		return;
	}
	if (state != MCPPROBE_FEED_ARMED) {
		if (f->faking != 0u) { /* cleared: the app gets back the device it started */
			f->faking = 0u;
			if (f->sampling != 0u && f->port->real_start(f->port->ctx, &f->args) < 0) {
				f->sampling = 0u;
			}
		}
		return;
	}
	if (f->sampling == 0u || f->args.rate >= MCPPROBE_MIC_RATES) {
		return;
	}
	if (f->faking == 0u) {
		(void)f->port->real_stop(f->port->ctx);
		take_over(f);
		put_offset_word(f, 1u, 0u);
	}
	now = f->port->ticks(f->port->ctx);
	if (MP_LD_ACQ(&f->state) != MCPPROBE_FEED_ARMED) {
		return; /* a load began: the buffer is about to change */
	}
	if (MP_LD(&f->gen) != f->seen_gen) {
		f->seen_gen = MP_LD(&f->gen);
		f->src0 = f->nsamples - file_index(f, f->done) % f->nsamples; /* the new file from its first sample */
	}
	bps = (f->args.encoding & 1u) != 0u ? 2u : 1u;
	cap = region(f, bps);
	if (cap == 0u) {
		return;
	}
	due = samples_in(now - f->t0, f->port->tick_hz, mic_millihertz[f->args.rate]);
	k = f->done;
	if (f->args.loop == 0u) {
		uint32_t room = cap > f->ring0 ? cap - f->ring0 : 0u;
		if (due >= room) {
			due = room; /* a one-shot stops at the size the app asked for */
			f->sampling = 0u;
		}
	} else if (due > k && due - k > cap) {
		k = due - cap; /* after a long gap only the last buffer's worth is left to see */
	}
	for (; k < due; k++) {
		uint32_t at = (f->ring0 + k) % cap, src;
		src = (f->src0 + file_index(f, k)) % f->nsamples;
		put_sample(f->app_buf + f->args.offset + at * bps, f->args.encoding,
		           mcpprobe_get_u16(f->buf + MCPPROBE_FEED_HDR_BYTES + 2u * src));
	}
	f->done = k;
	f->port->flush(f->port->ctx, f->app_buf + f->args.offset, cap * bps);
	put_offset_word(f, bps, cap);
}

void mcpprobe_feed_pump(mcpprobe_feed *f)
{
	if (!try_lock(f)) {
		return; /* the other thread is pumping */
	}
	pump_locked(f);
	unlock(f);
}

/* ---------------------------------------------------------------- the app side */

void mcpprobe_feed_mic_buffer(mcpprobe_feed *f, uint8_t *buf, uint32_t bytes)
{
	lock_wait(f);
	if (buf == NULL && f->sampling != 0u && f->faking == 0u && f->port != NULL) {
		(void)f->port->real_stop(f->port->ctx);
	}
	f->app_buf = buf;
	f->app_bytes = buf != NULL ? bytes : 0u;
	f->sampling = 0u;
	f->faking = 0u;
	unlock(f);
}

int32_t mcpprobe_feed_mic_start(mcpprobe_feed *f, const mcpprobe_mic_args *a)
{
	int32_t res = 0;
	lock_wait(f);
	if (MP_LD_ACQ(&f->state) == MCPPROBE_FEED_ARMED && a->rate < MCPPROBE_MIC_RATES) {
		if (f->sampling != 0u && f->faking == 0u) {
			(void)f->port->real_stop(f->port->ctx);
		}
		f->args = *a;
		f->sampling = 1u;
		take_over(f);
		put_offset_word(f, 1u, 0u);
	} else {
		f->args = *a;
		res = f->port->real_start(f->port->ctx, a);
		f->sampling = res < 0 ? 0u : 1u;
		f->faking = 0u;
	}
	unlock(f);
	return res;
}

int32_t mcpprobe_feed_mic_stop(mcpprobe_feed *f)
{
	int32_t res = 0;
	lock_wait(f);
	if (f->faking == 0u) {
		res = f->port->real_stop(f->port->ctx);
	}
	f->sampling = 0u;
	f->faking = 0u;
	unlock(f);
	return res;
}

int mcpprobe_feed_mic_sampling(mcpprobe_feed *f, int *out)
{
	int ours;
	mcpprobe_feed_pump(f);
	lock_wait(f);
	ours = f->faking != 0u;
	if (ours) {
		*out = f->sampling != 0u;
	}
	unlock(f);
	return ours;
}

int mcpprobe_feed_mic_offset(mcpprobe_feed *f, uint32_t *out)
{
	int ours;
	mcpprobe_feed_pump(f);
	lock_wait(f);
	ours = f->faking != 0u && f->app_buf != NULL && f->app_bytes >= 4u;
	if (ours) {
		*out = mcpprobe_get_u32(f->app_buf + f->app_bytes - 4u);
	}
	unlock(f);
	return ours;
}

int mcpprobe_feed_mic_adjust(mcpprobe_feed *f, uint32_t rate)
{
	int ours;
	mcpprobe_feed_pump(f); /* what is due at the old rate */
	lock_wait(f);
	ours = f->faking != 0u && rate < MCPPROBE_MIC_RATES;
	if (ours) {
		rebase(f, f->port->ticks(f->port->ctx));
	}
	if (rate < MCPPROBE_MIC_RATES) {
		f->args.rate = rate; /* kept for the restart when the feed ends */
	}
	unlock(f);
	return ours;
}

void mcpprobe_feed_exit(mcpprobe_feed *f)
{
	MP_ST(&f->off, 1u);
	mcpprobe_feed_clear(f);
	lock_wait(f);
	pump_locked(f); /* no frame end may follow: the real device comes back now */
	unlock(f);
}

uint32_t mcpprobe_feed_mask(const mcpprobe_feed *f)
{
	return MP_LD(&f->state) == MCPPROBE_FEED_ARMED ? MCPPROBE_FEED_M_MIC : 0u;
}
