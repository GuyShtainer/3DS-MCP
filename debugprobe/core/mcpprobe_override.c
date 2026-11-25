/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: overrides, input script and recording. See mcpprobe_override.h. */
#include "mcpprobe_override.h"

#include <string.h>

#include "mcpprobe_crc.h"
#include "mcpprobe_port.h"
#include "mcpprobe_wire.h"

void mcpprobe_ovr_init(mcpprobe_ovr *o, uint8_t *script_buf, uint32_t script_frames, uint8_t *rec_buf, uint32_t rec_frames)
{
	memset(o, 0, sizeof *o);
	if (script_buf != NULL && script_frames > 0u) {
		o->script = script_buf;
		o->script_cap = script_frames > MCPPROBE_SCR_MAX_FRAMES ? MCPPROBE_SCR_MAX_FRAMES : script_frames;
	}
	if (rec_buf != NULL && rec_frames > 0u) {
		o->rec = rec_buf;
		o->rec_cap = rec_frames > MCPPROBE_SCR_MAX_FRAMES ? MCPPROBE_SCR_MAX_FRAMES : rec_frames;
	}
}

/* ---------------------------------------------------------------- the request's fields */

static int16_t get_i16(const uint8_t *p)
{
	return (int16_t)mcpprobe_get_u16(p);
}
static void put_i16(uint8_t *p, int16_t v)
{
	mcpprobe_put_u16(p, (uint16_t)v);
}

int mcpprobe_ovr_fields_parse(const uint8_t f[MCPPROBE_OVR_FIELD_BYTES], mcpprobe_ovr_vals *out)
{
	mcpprobe_ovr_vals v;
	int i;
	int64_t t = 0;
	memset(&v, 0, sizeof v);
	v.mask = mcpprobe_get_u32(f);
	if (v.mask == 0u || (v.mask & ~MCPPROBE_OVR_M_ALL) != 0u) {
		return MCPPROBE_OVR_E_RANGE;
	}
	for (i = 0; i < 3; i++) {
		v.accel[i] = get_i16(f + 4 + 2 * i);
		v.gyro[i] = get_i16(f + 10 + 2 * i);
	}
	v.slider = f[16];
	v.volume = f[17];
	v.language = f[18];
	v.region = f[19];
	for (i = 7; i >= 0; i--) {
		t = (int64_t)(((uint64_t)t << 8) | f[20 + i]);
	}
	v.time_ms = t;
	if (((v.mask & MCPPROBE_OVR_M_SLIDER) != 0u && v.slider > MCPPROBE_OVR_SLIDER_MAX) ||
	    ((v.mask & MCPPROBE_OVR_M_VOLUME) != 0u && v.volume > MCPPROBE_OVR_VOLUME_MAX) ||
	    ((v.mask & MCPPROBE_OVR_M_LANGUAGE) != 0u && v.language > MCPPROBE_OVR_LANGUAGE_MAX) ||
	    ((v.mask & MCPPROBE_OVR_M_REGION) != 0u && v.region > MCPPROBE_OVR_REGION_MAX) ||
	    ((v.mask & MCPPROBE_OVR_M_TIME) != 0u && (v.time_ms > MCPPROBE_OVR_TIME_MAX_MS || v.time_ms < -MCPPROBE_OVR_TIME_MAX_MS))) {
		return MCPPROBE_OVR_E_RANGE;
	}
	*out = v;
	return MCPPROBE_OVR_OK;
}

void mcpprobe_ovr_fields_put(uint8_t f[MCPPROBE_OVR_FIELD_BYTES], const mcpprobe_ovr_vals *v)
{
	int i;
	uint64_t t = (uint64_t)v->time_ms;
	memset(f, 0, MCPPROBE_OVR_FIELD_BYTES);
	mcpprobe_put_u32(f, v->mask);
	for (i = 0; i < 3; i++) {
		put_i16(f + 4 + 2 * i, v->accel[i]);
		put_i16(f + 10 + 2 * i, v->gyro[i]);
	}
	f[16] = v->slider;
	f[17] = v->volume;
	f[18] = v->language;
	f[19] = v->region;
	for (i = 0; i < 8; i++) {
		f[20 + i] = (uint8_t)(t >> (8 * i));
	}
}

/* ---------------------------------------------------------------- values */

void mcpprobe_ovr_apply(mcpprobe_ovr *o, const mcpprobe_ovr_vals *v)
{
	uint32_t g;
	if (MP_LD_ACQ(&o->off) == 1u) {
		return; /* S-R1: the probe is going; a late request must not leave an override on */
	}
	g = MP_LD(&o->vgen);
	MP_ST(&o->vgen, g + 1u); /* odd: a reader retries */
	__atomic_thread_fence(__ATOMIC_RELEASE); /* S2: the odd value is visible before any field write that follows */
	if ((v->mask & MCPPROBE_OVR_M_ACCEL) != 0u) {
		memcpy(o->v.accel, v->accel, sizeof o->v.accel);
	}
	if ((v->mask & MCPPROBE_OVR_M_GYRO) != 0u) {
		memcpy(o->v.gyro, v->gyro, sizeof o->v.gyro);
	}
	if ((v->mask & MCPPROBE_OVR_M_SLIDER) != 0u) {
		o->v.slider = v->slider;
	}
	if ((v->mask & MCPPROBE_OVR_M_VOLUME) != 0u) {
		o->v.volume = v->volume;
	}
	if ((v->mask & MCPPROBE_OVR_M_LANGUAGE) != 0u) {
		o->v.language = v->language;
	}
	if ((v->mask & MCPPROBE_OVR_M_REGION) != 0u) {
		o->v.region = v->region;
	}
	if ((v->mask & MCPPROBE_OVR_M_TIME) != 0u) {
		o->v.time_ms = v->time_ms;
	}
	MP_ST(&o->v.mask, MP_LD(&o->v.mask) | (v->mask & MCPPROBE_OVR_M_ALL));
	MP_ST_REL(&o->vgen, g + 2u);
}

uint32_t mcpprobe_ovr_clear(mcpprobe_ovr *o)
{
	uint32_t was = MP_LD(&o->v.mask), g = MP_LD(&o->vgen);
	MP_ST(&o->vgen, g + 1u);
	__atomic_thread_fence(__ATOMIC_RELEASE); /* S2 */
	memset(&o->v, 0, sizeof o->v);
	MP_ST(&o->v.mask, 0u);
	MP_ST_REL(&o->vgen, g + 2u);
	MP_ST_REL(&o->armed, 0u);
	MP_ST(&o->finished, 0u);
	MP_ST(&o->freeze_arm, 0u); /* a stopped script never freezes the ring */
	MP_ST(&o->cur_valid, 0u);
	return was;
}

void mcpprobe_ovr_exit(mcpprobe_ovr *o)
{
	MP_ST_REL(&o->off, 1u); /* S-R1: first, so a probe thread still inside a request applies nothing after the clear */
	(void)mcpprobe_ovr_clear(o);
	MP_ST(&o->rec_on, 0u); /* a recording stops with the probe; its buffer is never written */
}

uint32_t mcpprobe_ovr_mask(const mcpprobe_ovr *o)
{
	return MP_LD(&o->v.mask);
}

/* a consistent copy of the values: the seqlock, a few tries */
static int snap(const mcpprobe_ovr *o, mcpprobe_ovr_vals *v)
{
	int i;
	if (MP_LD_ACQ(&o->off) == 1u) {
		return 0; /* S-R1: not overridden, whatever a late writer left */
	}
	for (i = 0; i < 8; i++) {
		uint32_t g1 = MP_LD_ACQ(&o->vgen), g2;
		if ((g1 & 1u) != 0u) {
			continue;
		}
		*v = o->v;
		__atomic_thread_fence(__ATOMIC_ACQUIRE); /* S2: the copy is read before the second sequence read */
		g2 = MP_LD(&o->vgen);
		if (g1 == g2) {
			return 1;
		}
	}
	return 0; /* a writer is busy: the real value is used this time */
}

int mcpprobe_ovr_get_accel(const mcpprobe_ovr *o, int16_t out[3])
{
	mcpprobe_ovr_vals v;
	if (MP_LD(&o->v.mask) == 0u || !snap(o, &v) || (v.mask & MCPPROBE_OVR_M_ACCEL) == 0u) {
		return 0;
	}
	memcpy(out, v.accel, sizeof v.accel);
	return 1;
}
int mcpprobe_ovr_get_gyro(const mcpprobe_ovr *o, int16_t out[3])
{
	mcpprobe_ovr_vals v;
	if (MP_LD(&o->v.mask) == 0u || !snap(o, &v) || (v.mask & MCPPROBE_OVR_M_GYRO) == 0u) {
		return 0;
	}
	memcpy(out, v.gyro, sizeof v.gyro);
	return 1;
}
#define GET_U8(name, bit, field)                                                          \
	int mcpprobe_ovr_get_##name(const mcpprobe_ovr *o, uint8_t *out)                      \
	{                                                                                     \
		mcpprobe_ovr_vals v;                                                              \
		if (MP_LD(&o->v.mask) == 0u || !snap(o, &v) || (v.mask & (bit)) == 0u) {          \
			return 0;                                                                     \
		}                                                                                 \
		*out = v.field;                                                                   \
		return 1;                                                                         \
	}
GET_U8(slider, MCPPROBE_OVR_M_SLIDER, slider)
GET_U8(volume, MCPPROBE_OVR_M_VOLUME, volume)
GET_U8(language, MCPPROBE_OVR_M_LANGUAGE, language)
GET_U8(region, MCPPROBE_OVR_M_REGION, region)

int64_t mcpprobe_ovr_time_offset(const mcpprobe_ovr *o)
{
	mcpprobe_ovr_vals v;
	if (MP_LD(&o->v.mask) == 0u || !snap(o, &v) || (v.mask & MCPPROBE_OVR_M_TIME) == 0u) {
		return 0;
	}
	return v.time_ms;
}

/* ---------------------------------------------------------------- the script */

int mcpprobe_ovr_script_check(const uint8_t *file, uint32_t len, uint32_t frames)
{
	uint32_t ver, hdr;
	if (frames == 0u || frames > MCPPROBE_SCR_MAX_FRAMES || len < 8u) {
		return MCPPROBE_OVR_E_SIZE;
	}
	ver = mcpprobe_get_u32(file + 4);
	hdr = ver == 2u ? MCPPROBE_SCR_HDR_V2_BYTES : MCPPROBE_SCR_HDR_BYTES;
	if (len != hdr + MCPPROBE_SCR_FRAME_BYTES * frames) {
		return MCPPROBE_OVR_E_SIZE;
	}
	if (memcmp(file, "MCPS", 4) != 0 || (ver != 1u && ver != 2u) || mcpprobe_get_u32(file + 8) != frames) {
		return MCPPROBE_OVR_E_MAGIC;
	}
	if (ver == 2u && ((mcpprobe_get_u32(file + 24) & ~MCPPROBE_SCR_F_FREEZE) != 0u || mcpprobe_get_u32(file + 28) != 0u)) {
		return MCPPROBE_OVR_E_MAGIC;
	}
	if (mcpprobe_crc32(0, file + hdr, len - hdr) != mcpprobe_get_u32(file + 12)) {
		return MCPPROBE_OVR_E_CRC;
	}
	return MCPPROBE_OVR_OK;
}

void mcpprobe_ovr_script_load_begin(mcpprobe_ovr *o)
{
	MP_ST_REL(&o->armed, 0u);
	MP_ST(&o->sgen, MP_LD(&o->sgen) | 1u); /* odd */
	MP_ST(&o->finished, 0u);
	MP_ST(&o->nframes, 0u);
	__atomic_thread_fence(__ATOMIC_RELEASE); /* S2: the odd generation is visible before the buffer is overwritten */
}

void mcpprobe_ovr_script_load_end(mcpprobe_ovr *o, uint32_t frames_or_0)
{
	if (frames_or_0 != 0u && o->script != NULL) { /* a script that checked out: its header's fields */
		int v2 = mcpprobe_get_u32(o->script + 4) == 2u;
		o->hdr_bytes = v2 ? MCPPROBE_SCR_HDR_V2_BYTES : MCPPROBE_SCR_HDR_BYTES;
		o->start_tick = v2 ? ((uint64_t)mcpprobe_get_u32(o->script + 20) << 32) | mcpprobe_get_u32(o->script + 16) : 0u;
		MP_ST(&o->freeze_arm, v2 && (mcpprobe_get_u32(o->script + 24) & MCPPROBE_SCR_F_FREEZE) != 0u ? 1u : 0u);
	} else {
		o->hdr_bytes = MCPPROBE_SCR_HDR_BYTES;
		o->start_tick = 0u;
		MP_ST(&o->freeze_arm, 0u);
	}
	MP_ST(&o->nframes, frames_or_0);
	MP_ST_REL(&o->sgen, (MP_LD(&o->sgen) | 1u) + 1u); /* even, and a new value */
}

int mcpprobe_ovr_script_arm(mcpprobe_ovr *o)
{
	if (MP_LD_ACQ(&o->off) == 1u || o->script == NULL || MP_LD(&o->nframes) == 0u || (MP_LD(&o->sgen) & 1u) != 0u) {
		return 0;
	}
	MP_ST(&o->idx, 0u);
	MP_ST(&o->played, 0u);
	MP_ST(&o->finished, 0u);
	o->first_tick = 0u;
	MP_ST_REL(&o->armed, 1u);
	return 1;
}

int mcpprobe_ovr_script_playing(const mcpprobe_ovr *o)
{
	return MP_LD_ACQ(&o->armed) == 1u;
}

/* ---------------------------------------------------------------- the app's frame */

static void put_frame(uint8_t *p, uint32_t held, uint16_t tx, uint16_t ty, int16_t cx, int16_t cy)
{
	mcpprobe_put_u32(p, held);
	mcpprobe_put_u16(p + 4, tx);
	mcpprobe_put_u16(p + 6, ty);
	put_i16(p + 8, cx);
	put_i16(p + 10, cy);
	mcpprobe_put_u32(p + 12, 0u);
}

void mcpprobe_ovr_scan(mcpprobe_ovr *o, uint32_t real_held, uint16_t real_tx, uint16_t real_ty, int16_t real_cx, int16_t real_cy)
{
	mcpprobe_ovr_scan_at(o, ~(uint64_t)0, real_held, real_tx, real_ty, real_cx, real_cy); /* no tick: a start_tick never holds it back */
}

void mcpprobe_ovr_scan_at(mcpprobe_ovr *o, uint64_t tick, uint32_t real_held, uint16_t real_tx, uint16_t real_ty, int16_t real_cx,
                          int16_t real_cy)
{
	uint32_t held = real_held;
	uint16_t tx = real_tx, ty = real_ty;
	int16_t cx = real_cx, cy = real_cy;
	int scripted = 0;
	int off = MP_LD_ACQ(&o->off) == 1u; /* S-R1 */
	o->cur_script_idx = 0xFFFFFFFFu;
	if (!off && MP_LD_ACQ(&o->armed) == 1u && (o->start_tick == 0u || tick >= o->start_tick)) {
		uint32_t g1 = MP_LD_ACQ(&o->sgen), idx = MP_LD(&o->idx), n = MP_LD(&o->nframes);
		if ((g1 & 1u) == 0u && idx < n) {
			const uint8_t *p = o->script + o->hdr_bytes + (size_t)idx * MCPPROBE_SCR_FRAME_BYTES;
			uint32_t h = mcpprobe_get_u32(p);
			uint16_t x = mcpprobe_get_u16(p + 4), y = mcpprobe_get_u16(p + 6);
			int16_t ax = get_i16(p + 8), ay = get_i16(p + 10);
			__atomic_thread_fence(__ATOMIC_ACQUIRE);
			if (MP_LD(&o->sgen) == g1) { /* no load began while the frame was read */
				held = h;
				tx = x;
				ty = y;
				cx = ax;
				cy = ay;
				scripted = 1;
				o->cur_script_idx = idx;
				if (idx == 0u) {
					o->first_tick = tick == ~(uint64_t)0 ? 0u : tick;
				}
				idx++;
				MP_ST(&o->idx, idx);
				MP_ST(&o->played, idx);
				if (idx >= n) {
					MP_ST(&o->finished, 1u);
					MP_ST_REL(&o->armed, 0u);
				}
			}
		}
	}
	o->cur_down = scripted ? (held & ~o->last_held) : 0u;
	o->cur_up = scripted ? (~held & o->last_held) : 0u;
	o->last_held = held;
	o->cur_held = held;
	o->cur_tx = tx;
	o->cur_ty = ty;
	o->cur_cx = cx;
	o->cur_cy = cy;
	MP_ST(&o->cur_valid, scripted ? 1u : 0u);
	if (!off && MP_LD_ACQ(&o->rec_on) == 1u && o->rec != NULL) {
		uint32_t n = o->rec_n;
		if (n < o->rec_want && n < o->rec_cap) {
			put_frame(o->rec + (size_t)n * MCPPROBE_SCR_FRAME_BYTES, held, tx, ty, cx, cy);
			o->rec_n = n + 1u;
		}
		if (o->rec_n >= o->rec_want) {
			MP_ST(&o->rec_on, 0u);
			MP_ST_REL(&o->rec_done, 1u);
		}
	}
}

int mcpprobe_ovr_get_held(const mcpprobe_ovr *o, uint32_t *v)
{
	if (MP_LD_ACQ(&o->off) == 1u || MP_LD(&o->cur_valid) != 1u) {
		return 0;
	}
	*v = o->cur_held;
	return 1;
}
int mcpprobe_ovr_get_down(const mcpprobe_ovr *o, uint32_t *v)
{
	if (MP_LD_ACQ(&o->off) == 1u || MP_LD(&o->cur_valid) != 1u) {
		return 0;
	}
	*v = o->cur_down;
	return 1;
}
int mcpprobe_ovr_get_up(const mcpprobe_ovr *o, uint32_t *v)
{
	if (MP_LD_ACQ(&o->off) == 1u || MP_LD(&o->cur_valid) != 1u) {
		return 0;
	}
	*v = o->cur_up;
	return 1;
}
int mcpprobe_ovr_get_touch(const mcpprobe_ovr *o, uint16_t *x, uint16_t *y)
{
	if (MP_LD_ACQ(&o->off) == 1u || MP_LD(&o->cur_valid) != 1u) {
		return 0;
	}
	*x = o->cur_tx;
	*y = o->cur_ty;
	return 1;
}
int mcpprobe_ovr_get_circle(const mcpprobe_ovr *o, int16_t *x, int16_t *y)
{
	if (MP_LD_ACQ(&o->off) == 1u || MP_LD(&o->cur_valid) != 1u) {
		return 0;
	}
	*x = o->cur_cx;
	*y = o->cur_cy;
	return 1;
}

/* ---------------------------------------------------------------- the recording */

int mcpprobe_ovr_rec_start(mcpprobe_ovr *o, uint32_t session, uint32_t seq, uint32_t frames)
{
	if (o->rec == NULL || MP_LD_ACQ(&o->off) == 1u) {
		return MCPPROBE_OVR_E_UNSUPPORTED; /* no buffer, or the probe is going (S-R1) */
	}
	if (frames == 0u || frames > o->rec_cap) {
		return MCPPROBE_OVR_E_RANGE;
	}
	if (MP_LD(&o->rec_on) == 1u || MP_LD(&o->rec_done) == 1u) {
		return MCPPROBE_OVR_E_BUSY;
	}
	o->rec_session = session;
	o->rec_seq = seq;
	o->rec_want = frames;
	o->rec_n = 0;
	MP_ST(&o->rec_done, 0u);
	MP_ST_REL(&o->rec_on, 1u);
	return MCPPROBE_OVR_OK;
}

uint32_t mcpprobe_ovr_rec_header(const mcpprobe_ovr *o, uint8_t hdr[MCPPROBE_SCR_HDR_BYTES])
{
	uint32_t body = o->rec_n * MCPPROBE_SCR_FRAME_BYTES;
	memcpy(hdr, "MCPT", 4);
	mcpprobe_put_u32(hdr + 4, 1u);
	mcpprobe_put_u32(hdr + 8, o->rec_n);
	mcpprobe_put_u32(hdr + 12, mcpprobe_crc32(0, o->rec, body));
	return body;
}
