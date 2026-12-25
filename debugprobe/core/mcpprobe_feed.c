/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the ABI 1.6 microphone feed (mcpprobe_feed.h). */
#include <string.h>

#include "mcpprobe_crc.h"
#include "mcpprobe_feed.h"
#include "mcpprobe_override.h"
#include "mcpprobe_port.h"
#include "mcpprobe_wire.h"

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

void mcpprobe_feed_load_begin(mcpprobe_feed *f)
{
	MP_ST_REL(&f->state, MCPPROBE_FEED_LOADING);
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
	MP_ST_REL(&f->state, MCPPROBE_FEED_ARMED);
	return 1;
}

void mcpprobe_feed_clear(mcpprobe_feed *f)
{
	MP_ST_REL(&f->state, MCPPROBE_FEED_OFF);
}

void mcpprobe_feed_exit(mcpprobe_feed *f)
{
	MP_ST(&f->off, 1u);
	mcpprobe_feed_clear(f);
}

uint32_t mcpprobe_feed_mask(const mcpprobe_feed *f)
{
	return MP_LD(&f->state) == MCPPROBE_FEED_ARMED ? MCPPROBE_FEED_M_MIC : 0u;
}
