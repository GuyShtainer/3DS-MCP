/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the sound tap's pure part (ABI 1.4). See mcpprobe_snd.h and ../ABI.md. */
#include "mcpprobe_snd.h"

#include <string.h>

#include "mcpprobe_abi.h"
#include "mcpprobe_core_int.h"
#include "mcpprobe_crc.h"
#include "mcpprobe_port.h"
#include "mcpprobe_wire.h"

/* ---------------------------------------------------------------- small helpers */

static void put_u16(uint8_t *p, uint16_t v)
{
	p[0] = (uint8_t)v;
	p[1] = (uint8_t)(v >> 8);
}

static void put_u64(uint8_t *p, uint64_t v)
{
	mcpprobe_put_u32(p, (uint32_t)v);
	mcpprobe_put_u32(p + 4, (uint32_t)(v >> 32));
}

static uint64_t get_u64(const uint8_t *p)
{
	return (uint64_t)mcpprobe_get_u32(p) | ((uint64_t)mcpprobe_get_u32(p + 4) << 32);
}

/* frames at 32,728 Hz in a number of ticks, and back (u64: the products stay far below 2^64 for any span a wake can see) */
static uint64_t ticks_to_frames(uint64_t ticks, uint32_t hz)
{
	return ticks * MCPPROBE_SND_DSP_HZ / hz;
}

static uint64_t frames_to_ticks(uint64_t frames, uint32_t hz)
{
	return frames * hz / MCPPROBE_SND_DSP_HZ;
}

static uint64_t ms_to_ticks(uint32_t ms, uint32_t hz)
{
	return (uint64_t)ms * hz / 1000u;
}

/* ---------------------------------------------------------------- the advance (3.2, M1) */

void mcpprobe_snd_adv_init(mcpprobe_snd_adv *a, uint32_t ring_frames, uint32_t tick_hz)
{
	memset(a, 0, sizeof *a);
	a->ring = ring_frames;
	a->hz = tick_hz;
}

void mcpprobe_snd_adv_base(mcpprobe_snd_adv *a, uint32_t offset, uint64_t tick)
{
	a->last_off = offset % a->ring;
	a->w_abs = 0;
	a->r_abs = 0;
	a->last_tick = tick;
	a->moved_tick = tick;
	a->still_susp = 0;
	a->still_seen = 0;
	a->based = 1;
}

void mcpprobe_snd_advance(mcpprobe_snd_adv *a, uint32_t offset, uint64_t tick, int suspended, mcpprobe_snd_adv_out *out)
{
	uint64_t delta, est, hold, avail, maxkeep, take, fresh = UINT64_MAX;
	uint64_t quiet_ticks = ms_to_ticks(MCPPROBE_SND_QUIET_MS, a->hz);
	uint64_t stop_ticks = ms_to_ticks(MCPPROBE_SND_STOP_MS, a->hz);
	uint32_t ring = a->ring;

	memset(out, 0, sizeof *out);
	offset %= ring;
	delta = (uint64_t)((offset + ring - a->last_off) % ring);
	maxkeep = (uint64_t)ring - 2u * MCPPROBE_SND_DSP_FRAME; /* ring - 320 */
	if (delta == 0u) {
		/* offset stood still: empty DSP frames are never frames. The writer is idle for at least this wake, so the
		   160 frames held back at the last move are complete now. */
		if (suspended) {
			a->still_susp = 1;
		}
		a->still_seen = 1;
		hold = 0;
	} else {
		est = ticks_to_frames(tick - a->last_tick, a->hz);
		if (!suspended && !a->still_susp && est > delta && est >= maxkeep) { /* the writer may have lapped the reader */
			/* m1: the starved time may hold an ndsp stop or a sleep the flags missed, and then the ring's older content is from
			   before it. Only the frames the offset itself moved are known to be new; the rest of the laps is lost, not emitted. */
			fresh = delta;
			delta += (uint64_t)ring * ((est - delta + ring / 2u) / ring);
		}
		if (a->still_susp) { /* the app was away: a new segment, and the tick estimate says nothing */
			out->flags |= MCPPROBE_SNDF_SUSPEND;
		} else if (tick - a->moved_tick >= quiet_ticks || (a->still_seen && tick - a->moved_tick >= stop_ticks)) {
			/* m2: a stall of two drain periods or more, seen as a still offset at some wake, is kept in the timeline; a single late
			   wake over moving audio (no still offset seen) still needs the full quiet time, so a busy drain does not fake a stop */
			out->flags |= MCPPROBE_SNDF_STOPPED;
		}
		a->still_susp = 0;
		a->still_seen = 0;
		a->moved_tick = tick;
		a->w_abs += delta;
		out->moved = 1;
		hold = MCPPROBE_SND_DSP_FRAME; /* libctru's copy is not ordered against its offset store across cores */
	}
	a->last_off = offset;
	a->last_tick = tick;
	avail = a->w_abs > a->r_abs + hold ? a->w_abs - hold - a->r_abs : 0u;
	if (fresh != UINT64_MAX && avail > fresh - (fresh > hold ? hold : fresh)) { /* a suspected lap: only the offset's own span is fresh */
		uint64_t cap = fresh > hold ? fresh - hold : 0u, lost = avail - cap;
		a->r_abs += lost;
		avail = cap;
		out->lost = lost;
		out->flags |= MCPPROBE_SNDF_OVERRUN;
	}
	if (avail > maxkeep) { /* drop 1: keep only the newest ring - 320 frames */
		uint64_t lost = ((avail - maxkeep) / MCPPROBE_SND_DSP_FRAME) * MCPPROBE_SND_DSP_FRAME;
		a->r_abs += lost;
		avail -= lost;
		out->lost = lost;
		if (lost != 0u) {
			out->flags |= MCPPROBE_SNDF_OVERRUN;
		}
	}
	take = avail;
	out->first_abs = a->r_abs;
	out->start1 = (uint32_t)(a->r_abs % ring);
	if (out->start1 + take <= ring) {
		out->count1 = (uint32_t)take;
	} else {
		out->count1 = ring - out->start1;
		out->start2 = 0;
		out->count2 = (uint32_t)(take - out->count1);
	}
	a->r_abs += take;
	out->quiet = (tick - a->moved_tick) >= quiet_ticks ? 1u : 0u;
	out->w_abs = a->w_abs;
}

/* ---------------------------------------------------------------- the 2:1 half-band FIR (3.1) */

/* 7 taps {a, 0, b, c, b, 0, a} in Q15: DC gain 1 (2a + 2b + c = 32768), a zero at 10 kHz (an input at 32,728 Hz), about +0.25 dB at 1 kHz */
#define FIR_A (-4512)
#define FIR_B 12704
#define FIR_C 16384

void mcpprobe_snd_fir_reset(mcpprobe_snd_fir *f)
{
	memset(f, 0, sizeof *f);
}

int mcpprobe_snd_fir_push(mcpprobe_snd_fir *f, int32_t x, int16_t *out)
{
	int32_t acc;
	memmove(f->h + 1, f->h, 6u * sizeof f->h[0]);
	f->h[0] = x;
	f->phase ^= 1u;
	if (f->phase != 0u) {
		return 0;
	}
	acc = FIR_A * (f->h[0] + f->h[6]) + FIR_B * (f->h[2] + f->h[4]) + FIR_C * f->h[3];
	acc = (acc + 16384) >> 15;
	*out = (int16_t)(acc > 32767 ? 32767 : (acc < -32768 ? -32768 : acc));
	return 1;
}

/* ---------------------------------------------------------------- packing (3.3, 3.4) */

void mcpprobe_snd_hdr_pack(uint8_t out[MCPPROBE_SND_HDR_BYTES], const mcpprobe_snd_hdr *h, const uint8_t *payload, uint32_t payload_bytes)
{
	memset(out, 0, MCPPROBE_SND_HDR_BYTES);
	memcpy(out, "MCPA", 4);
	put_u16(out + 0x04, 1);
	put_u16(out + 0x06, MCPPROBE_SND_HDR_BYTES);
	mcpprobe_put_u32(out + 0x08, h->n);
	mcpprobe_put_u32(out + 0x0C, h->flags);
	mcpprobe_put_u32(out + 0x10, h->rate);
	put_u16(out + 0x14, (uint16_t)h->channels);
	put_u16(out + 0x16, 16);
	mcpprobe_put_u32(out + 0x18, h->frames);
	mcpprobe_put_u32(out + 0x1C, h->gap_frames_before);
	put_u64(out + 0x20, h->first_frame);
	put_u64(out + 0x28, h->first_tick);
	mcpprobe_put_u32(out + 0x30, h->dry);
	mcpprobe_put_u32(out + 0x34, h->dropped);
	mcpprobe_put_u32(out + 0x38, mcpprobe_crc32(0, payload, payload_bytes));
	mcpprobe_put_u32(out + 0x3C, mcpprobe_crc32(0, out, 0x3Cu));
}

int mcpprobe_snd_hdr_check(const uint8_t *file, uint32_t bytes, mcpprobe_snd_hdr *h)
{
	uint32_t chan, frames;
	if (bytes < MCPPROBE_SND_HDR_BYTES || memcmp(file, "MCPA", 4) != 0) {
		return -1;
	}
	if (mcpprobe_get_u16(file + 4) != 1u || mcpprobe_get_u16(file + 6) != MCPPROBE_SND_HDR_BYTES || mcpprobe_get_u16(file + 0x16) != 16u) {
		return -2;
	}
	if (mcpprobe_crc32(0, file, 0x3Cu) != mcpprobe_get_u32(file + 0x3C)) {
		return -3;
	}
	chan = mcpprobe_get_u16(file + 0x14);
	frames = mcpprobe_get_u32(file + 0x18);
	if ((chan != 1u && chan != 2u) || (mcpprobe_get_u32(file + 0x0C) & ~0x7Fu) != 0u ||
	    (uint64_t)bytes != (uint64_t)MCPPROBE_SND_HDR_BYTES + (uint64_t)frames * chan * 2u) {
		return -4;
	}
	if (mcpprobe_crc32(0, file + MCPPROBE_SND_HDR_BYTES, bytes - MCPPROBE_SND_HDR_BYTES) != mcpprobe_get_u32(file + 0x38)) {
		return -5;
	}
	if (h != NULL) {
		h->n = mcpprobe_get_u32(file + 0x08);
		h->flags = mcpprobe_get_u32(file + 0x0C);
		h->rate = mcpprobe_get_u32(file + 0x10);
		h->channels = chan;
		h->frames = frames;
		h->gap_frames_before = mcpprobe_get_u32(file + 0x1C);
		h->first_frame = get_u64(file + 0x20);
		h->first_tick = get_u64(file + 0x28);
		h->dry = mcpprobe_get_u32(file + 0x30);
		h->dropped = mcpprobe_get_u32(file + 0x34);
	}
	return 0;
}

void mcpprobe_snd_answer_pack(uint8_t out[MCPPROBE_SND_ANSWER_BYTES], const mcpprobe_snd_answer *a)
{
	memset(out, 0, MCPPROBE_SND_ANSWER_BYTES);
	mcpprobe_put_u32(out + 0x00, a->status);
	mcpprobe_put_u32(out + 0x04, a->rate);
	put_u16(out + 0x08, a->channels);
	mcpprobe_put_u32(out + 0x0C, a->chunk_frames);
	mcpprobe_put_u32(out + 0x10, a->keep);
	put_u64(out + 0x14, a->start_tick);
}

void mcpprobe_snd_mode_params(uint32_t mode, uint32_t *rate, uint32_t *channels, uint32_t *chunk_frames)
{
	*rate = mode == MCPPROBE_SND_FULL ? MCPPROBE_SND_DSP_HZ : MCPPROBE_SND_DSP_HZ / 2u;
	*channels = mode == MCPPROBE_SND_MONO ? 1u : 2u;
	*chunk_frames = MCPPROBE_SND_PAYLOAD_MAX / (*channels * 2u);
}

static void hex8(char *p, uint32_t v)
{
	static const char d[] = "0123456789abcdef";
	int i;
	for (i = 7; i >= 0; i--) {
		p[i] = d[v & 15u];
		v >>= 4;
	}
}

int mcpprobe_snd_name_format(char *out, size_t cap, uint32_t s, uint32_t q, uint32_t n, int tmp)
{
	if (cap < MCPPROBE_SND_NAME_LEN + 1u) {
		return -1;
	}
	memcpy(out, "snd-", 4);
	hex8(out + 4, s);
	out[12] = '-';
	hex8(out + 13, q);
	out[21] = '-';
	hex8(out + 22, n);
	memcpy(out + 30, tmp ? ".tmp" : ".bin", 4);
	out[34] = '\0';
	return (int)MCPPROBE_SND_NAME_LEN;
}

static int unhex8(const char *p, uint32_t *v)
{
	uint32_t r = 0;
	int i;
	for (i = 0; i < 8; i++) {
		char ch = p[i];
		uint32_t d;
		if (ch >= '0' && ch <= '9') {
			d = (uint32_t)(ch - '0');
		} else if (ch >= 'a' && ch <= 'f') {
			d = (uint32_t)(ch - 'a') + 10u;
		} else {
			return 0;
		}
		r = (r << 4) | d;
	}
	*v = r;
	return 1;
}

int mcpprobe_snd_name_parse(const char *name, uint32_t *s, uint32_t *q, uint32_t *n, int *tmp)
{
	size_t len = 0;
	uint32_t a, b, c;
	while (len <= MCPPROBE_SND_NAME_LEN && name[len] != '\0') {
		len++;
	}
	if (len != MCPPROBE_SND_NAME_LEN || memcmp(name, "snd-", 4) != 0 || name[12] != '-' || name[21] != '-') {
		return 0;
	}
	if (memcmp(name + 30, ".bin", 4) != 0 && memcmp(name + 30, ".tmp", 4) != 0) {
		return 0;
	}
	if (!unhex8(name + 4, &a) || !unhex8(name + 13, &b) || !unhex8(name + 22, &c)) {
		return 0;
	}
	if (s != NULL) {
		*s = a;
	}
	if (q != NULL) {
		*q = b;
	}
	if (n != NULL) {
		*n = c;
	}
	if (tmp != NULL) {
		*tmp = name[31] == 't';
	}
	return 1;
}

/* ---------------------------------------------------------------- the drain */

void mcpprobe_snd_init(mcpprobe_snd *s, const int16_t *ring, uint32_t ring_frames, uint8_t *buf0, uint8_t *buf1, uint32_t keep, uint32_t tick_hz)
{
	memset(s, 0, sizeof *s);
	s->cur = -1;
	if (ring == NULL || buf0 == NULL || buf1 == NULL || ring_frames < 1600u || ring_frames > 65440u || ring_frames % MCPPROBE_SND_DSP_FRAME != 0u ||
	    keep < MCPPROBE_SND_KEEP_MIN || keep > MCPPROBE_SND_KEEP_MAX || tick_hz == 0u) {
		return;
	}
	s->ring = ring;
	s->ring_frames = ring_frames;
	s->tick_hz = tick_hz;
	s->keep = keep;
	s->buf[0].data = buf0;
	s->buf[1].data = buf1;
	s->c_state = MCPPROBE_SND_S_COMPILED;
}

int mcpprobe_snd_supported(const mcpprobe_snd *s)
{
	return s->ring != NULL;
}

void mcpprobe_snd_plan(const mcpprobe_snd *s, uint32_t arg, uint64_t tick, mcpprobe_snd_answer *ans)
{
	uint32_t seconds = arg & 0xFFFFu, mode = (arg >> 16) & 3u, ch, cf;
	memset(ans, 0, sizeof *ans);
	ans->start_tick = tick;
	if (!mcpprobe_snd_supported(s)) {
		ans->status = MCPPROBE_SND_ST_UNSUPPORTED;
		return;
	}
	mcpprobe_snd_mode_params(mode, &ans->rate, &ch, &cf);
	ans->channels = (uint16_t)ch;
	ans->chunk_frames = cf;
	ans->keep = s->keep;
	if (seconds == 0u) {
		ans->status = MCPPROBE_SND_ST_STOPPED;
		return;
	}
	/* a capture counts as running if the drain runs one, or a start was submitted and not yet picked up */
	ans->status = ((MP_LD(&s->c_state) & MCPPROBE_SND_S_RUNNING) != 0u || (MP_LD_ACQ(&s->req_gen) != MP_LD(&s->seen_gen) && MP_LD(&s->req_seconds) != 0u))
	                  ? MCPPROBE_SND_ST_REPLACED
	                  : MCPPROBE_SND_ST_STARTED;
}

void mcpprobe_snd_submit(mcpprobe_snd *s, uint32_t session, uint32_t seq, uint32_t arg, uint64_t tick)
{
	uint32_t gen;
	if (!mcpprobe_snd_supported(s)) {
		return;
	}
	gen = s->req_gen; /* only the probe thread writes it */
	MP_ST_REL(&s->req_gen, gen + 1u); /* odd: a write is in progress */
	__atomic_thread_fence(__ATOMIC_SEQ_CST);
	MP_ST(&s->req_session, session);
	MP_ST(&s->req_seq, seq);
	MP_ST(&s->req_seconds, arg & 0xFFFFu);
	MP_ST(&s->req_mode, (arg >> 16) & 3u);
	__atomic_store_n(&s->req_start_tick, tick, __ATOMIC_RELAXED);
	MP_ST_REL(&s->req_gen, gen + 2u);
}

static int acquire(mcpprobe_snd *s)
{
	int i;
	for (i = 0; i < 2; i++) {
		if (MP_LD_ACQ(&s->buf[i].state) == MCPPROBE_SB_FREE) {
			MP_ST(&s->buf[i].state, MCPPROBE_SB_FILLING);
			return i;
		}
	}
	return -1;
}

/* open a chunk at the first frame (abs index `abs`) or for an empty end chunk (abs = UINT64_MAX): take a FREE buffer, the pending flags and gap */
static int open_chunk(mcpprobe_snd *s, uint64_t tick, uint64_t abs)
{
	int i = acquire(s);
	if (i < 0) {
		return -1;
	}
	if ((s->pend_flags & MCPPROBE_SNDF_BREAK) != 0u) { /* a new segment starts with an empty filter */
		mcpprobe_snd_fir_reset(&s->fir[0]);
		mcpprobe_snd_fir_reset(&s->fir[1]);
	}
	s->cur = i;
	s->cur_frames = 0;
	s->cur_flags = s->pend_flags;
	s->pend_flags = 0;
	s->cur_gap = s->gap_pending;
	s->gap_pending = 0;
	s->drop_acc = 0;
	if (abs == UINT64_MAX) {
		s->cur_first_frame = s->adv.r_abs;
		s->cur_first_tick = tick;
	} else {
		uint64_t back = frames_to_ticks(s->adv.w_abs - abs, s->tick_hz);
		s->cur_first_frame = abs;
		s->cur_first_tick = tick > back ? tick - back : 0u;
	}
	return i;
}

/* Close the chunk being filled with `flags` added. `end` makes an empty end chunk when none is open. */
static void close_chunk(mcpprobe_snd *s, uint64_t tick, uint32_t flags, int end)
{
	mcpprobe_snd_buf *b;
	mcpprobe_snd_hdr h;
	uint32_t payload;
	if (s->cur < 0) {
		if (!end) {
			return;
		}
		if (open_chunk(s, tick, UINT64_MAX) < 0) { /* no FREE buffer: the end chunk is dropped, counted (drop 2) */
			MP_ADD(&s->c_dropped, 1u);
			return;
		}
	}
	b = &s->buf[s->cur];
	payload = s->cur_frames * s->channels * 2u;
	memset(&h, 0, sizeof h);
	h.n = s->n_next++;
	h.flags = s->cur_flags | flags;
	h.rate = s->rate;
	h.channels = s->channels;
	h.frames = s->cur_frames;
	h.gap_frames_before = s->cur_gap;
	h.first_frame = s->cur_first_frame;
	h.first_tick = s->cur_first_tick;
	h.dry = s->dry;
	h.dropped = s->dropped;
	mcpprobe_snd_hdr_pack(b->data, &h, b->data + MCPPROBE_SND_HDR_BYTES, payload);
	b->len = MCPPROBE_SND_HDR_BYTES + payload;
	b->session = s->session;
	b->seq = s->seq;
	b->n = h.n;
	MP_ST(&s->c_seq_next, s->n_next);
	MP_ST_REL(&b->state, MCPPROBE_SB_READY);
	s->cur = -1;
	s->cur_frames = 0;
}

static void end_capture(mcpprobe_snd *s, uint64_t tick, uint32_t flags)
{
	close_chunk(s, tick, flags | MCPPROBE_SNDF_LAST, 1);
	s->running = 0;
	MP_AND(&s->c_state, ~(MCPPROBE_SND_S_RUNNING | MCPPROBE_SND_S_SEEN));
}

static void begin_capture(mcpprobe_snd *s, uint32_t session, uint32_t seq, uint32_t seconds, uint32_t mode, uint64_t start_tick)
{
	uint32_t ch, cf;
	s->running = 1;
	s->based = 0;
	s->session = session;
	s->seq = seq;
	s->mode = mode;
	mcpprobe_snd_mode_params(mode, &s->rate, &ch, &cf);
	s->channels = ch;
	s->chunk_cap = cf;
	s->start_tick = start_tick;
	s->end_tick = start_tick + (uint64_t)seconds * s->tick_hz;
	s->n_next = 0;
	s->cur = -1;
	s->cur_frames = 0;
	s->pend_flags = 0;
	s->gap_pending = 0;
	s->drop_acc = 0;
	(void)__atomic_exchange_n(&s->sd_lost, 0u, __ATOMIC_RELAXED); /* a refused chunk of an earlier capture is not this one's */
	mcpprobe_snd_adv_init(&s->adv, s->ring_frames, s->tick_hz);
	mcpprobe_snd_fir_reset(&s->fir[0]);
	mcpprobe_snd_fir_reset(&s->fir[1]);
	MP_ST(&s->c_seq_next, 0u);
	MP_OR(&s->c_state, MCPPROBE_SND_S_RUNNING);
	MP_AND(&s->c_state, ~MCPPROBE_SND_S_SEEN);
}

static void take_request(mcpprobe_snd *s, uint64_t tick)
{
	uint32_t g1 = MP_LD_ACQ(&s->req_gen), g2, session, seq, seconds, mode;
	uint64_t st;
	if ((g1 & 1u) != 0u || g1 == s->seen_gen) {
		return;
	}
	__atomic_thread_fence(__ATOMIC_SEQ_CST);
	session = MP_LD(&s->req_session);
	seq = MP_LD(&s->req_seq);
	seconds = MP_LD(&s->req_seconds);
	mode = MP_LD(&s->req_mode);
	st = __atomic_load_n(&s->req_start_tick, __ATOMIC_RELAXED);
	__atomic_thread_fence(__ATOMIC_SEQ_CST);
	g2 = MP_LD_ACQ(&s->req_gen);
	if (g1 != g2) {
		return; /* the probe thread wrote while we read: the next wake sees the new request */
	}
	MP_ST(&s->seen_gen, g1);
	if (s->running) {
		end_capture(s, tick, 0u); /* replaced or stopped: the old capture ends with its end chunk */
	}
	if (seconds != 0u) {
		begin_capture(s, session, seq, seconds, mode, st);
	}
}

/* drop `n` frames that no buffer could take (drop 2): they become the next chunk's gap, and the drops are counted a chunk's worth at a time */
static void drop_frames(mcpprobe_snd *s, uint32_t n)
{
	uint32_t per = s->chunk_cap * (s->mode == MCPPROBE_SND_FULL ? 1u : 2u);
	if (n == 0u) {
		return;
	}
	if (s->drop_acc == 0u) {
		MP_ADD(&s->c_dropped, 1u);
	}
	s->drop_acc += n;
	while (s->drop_acc > per) {
		s->drop_acc -= per;
		MP_ADD(&s->c_dropped, 1u);
	}
	s->gap_pending += n;
	s->pend_flags |= MCPPROBE_SNDF_SDDROP;
}

static void put_s16(uint8_t *p, int16_t v)
{
	p[0] = (uint8_t)((uint16_t)v & 0xFFu);
	p[1] = (uint8_t)((uint16_t)v >> 8);
}

/* feed `count` ring frames from ring index `start` (absolute index `abs` of the first) into the chunks */
static void ingest(mcpprobe_snd *s, uint64_t tick, uint32_t start, uint32_t count, uint64_t abs)
{
	uint32_t k;
	for (k = 0; k < count; k++) {
		const int16_t *fr = s->ring + 2u * (size_t)((start + k) % s->ring_frames);
		int16_t o0 = 0, o1 = 0;
		int got = 0;
		uint8_t *dst;
		if (s->cur < 0 && open_chunk(s, tick, abs + k) < 0) {
			drop_frames(s, count - k); /* no FREE buffer: the rest of this span is gone, and the drain returns at once */
			return;
		}
		if (s->mode == MCPPROBE_SND_FULL) {
			o0 = fr[0];
			o1 = fr[1];
			got = 1;
		} else if (s->mode == MCPPROBE_SND_STEREO) {
			int g0 = mcpprobe_snd_fir_push(&s->fir[0], fr[0], &o0);
			int g1 = mcpprobe_snd_fir_push(&s->fir[1], fr[1], &o1);
			got = g0 && g1;
		} else {
			got = mcpprobe_snd_fir_push(&s->fir[0], ((int32_t)fr[0] + (int32_t)fr[1]) >> 1, &o0);
		}
		if (!got) {
			continue;
		}
		dst = s->buf[s->cur].data + MCPPROBE_SND_HDR_BYTES + (size_t)s->cur_frames * s->channels * 2u;
		put_s16(dst, o0);
		if (s->channels == 2u) {
			put_s16(dst + 2, o1);
		}
		s->cur_frames++;
		if (s->cur_frames >= s->chunk_cap) {
			close_chunk(s, tick, 0u, 0);
		}
	}
}

/* m3: the probe thread lost a chunk to the card (its number is missing on the card). The chunk after it says so: bit 4 and the lost
   frames in its gap, which the Mac reads as an SD drop and not a link loss. The chunk being filled is that one, or the next to open. */
static void take_sd_lost(mcpprobe_snd *s)
{
	uint32_t n = __atomic_exchange_n(&s->sd_lost, 0u, __ATOMIC_RELAXED);
	if (n == 0u) {
		return;
	}
	if (s->cur >= 0) {
		s->cur_flags |= MCPPROBE_SNDF_SDDROP;
		s->cur_gap += n;
	} else {
		s->pend_flags |= MCPPROBE_SNDF_SDDROP;
		s->gap_pending += n;
	}
}

void mcpprobe_snd_drain(mcpprobe_snd *s, uint32_t offset, uint64_t tick, int suspended, uint32_t dry, uint32_t dropped)
{
	mcpprobe_snd_adv_out o;
	if (!mcpprobe_snd_supported(s)) {
		return;
	}
	s->dry = dry;
	s->dropped = dropped;
	take_request(s, tick);
	if (!s->running) {
		return;
	}
	if (!s->based) { /* the first wake of a capture sets the baseline: frames before it are not part of the clip */
		mcpprobe_snd_adv_base(&s->adv, offset, tick);
		s->based = 1;
		return;
	}
	take_sd_lost(s);
	mcpprobe_snd_advance(&s->adv, offset, tick, suspended, &o);
	if ((o.flags & (MCPPROBE_SNDF_OVERRUN | MCPPROBE_SNDF_STOPPED | MCPPROBE_SNDF_SUSPEND)) != 0u) {
		close_chunk(s, tick, 0u, 0); /* what was held before the break ends there */
		s->pend_flags |= o.flags;
		if ((o.flags & MCPPROBE_SNDF_OVERRUN) != 0u) {
			MP_ADD(&s->c_overruns, 1u);
			s->gap_pending += (uint32_t)o.lost;
		}
		if ((o.flags & MCPPROBE_SNDF_STOPPED) != 0u) {
			MP_ADD(&s->c_stops, 1u);
		}
	}
	if (o.count1 + o.count2 != 0u) {
		MP_ST(&s->c_frames, MP_LD(&s->c_frames) + o.count1 + o.count2);
		ingest(s, tick, o.start1, o.count1, o.first_abs);
		ingest(s, tick, o.start2, o.count2, o.first_abs + o.count1);
	}
	if (o.quiet && s->cur >= 0 && s->cur_frames > 0u) {
		close_chunk(s, tick, MCPPROBE_SNDF_EARLY, 0); /* a short tone is on the card 0.25 s after it ends */
	}
	if (tick - s->adv.moved_tick < ms_to_ticks(MCPPROBE_SND_SEEN_MS, s->tick_hz)) {
		MP_OR(&s->c_state, MCPPROBE_SND_S_SEEN);
	} else {
		MP_AND(&s->c_state, ~MCPPROBE_SND_S_SEEN);
	}
	if (tick >= s->end_tick) {
		end_capture(s, tick, 0u);
	}
}

void mcpprobe_snd_end(mcpprobe_snd *s, uint64_t tick)
{
	if (mcpprobe_snd_supported(s) && s->running) {
		end_capture(s, tick, MCPPROBE_SNDF_EXITING);
	}
}

int mcpprobe_snd_ptr_wanted(const mcpprobe_snd *s)
{
	return mcpprobe_snd_supported(s) && s->running;
}

void mcpprobe_snd_ptr_set(mcpprobe_snd *s, int on, uint64_t tick)
{
	s->ptr_set = on ? 1u : 0u;
	if (!on) {
		s->ptr_cleared = tick;
	}
}

int mcpprobe_snd_reset_ok(const mcpprobe_snd *s, uint64_t tick)
{
	return s->ptr_set == 0u && tick - s->ptr_cleared >= frames_to_ticks(2u * MCPPROBE_SND_DSP_FRAME, s->tick_hz);
}

/* ---------------------------------------------------------------- the probe thread: the chunk write and the keep window */

void mcpprobe_i_snd_init(mcpprobe_core *c)
{
	mcpprobe_snd_init(&c->snd, c->p.snd_ring, c->p.snd_ring_frames, c->p.snd_buf0, c->p.snd_buf1, c->p.snd_keep, c->p.tick_hz);
	if (mcpprobe_snd_supported(&c->snd) && c->ctr != NULL) {
		c->ctr->v2.v2_present |= MCPPROBE_V2_G_SNDTAP;
	}
}

void mcpprobe_i_snd_publish(mcpprobe_core *c)
{
	mcpprobe_snd *s = &c->snd;
	mcpprobe_counters_v2 *v;
	if (!c->ok || c->ctr == NULL || !mcpprobe_snd_supported(s)) {
		return;
	}
	v = &c->ctr->v2;
	MP_ST(&v->snd_state, MP_LD(&s->c_state));
	MP_ST(&v->snd_chunks_written, MP_LD(&s->c_written));
	MP_ST(&v->snd_chunks_dropped, MP_LD(&s->c_dropped));
	MP_ST(&v->snd_ring_overruns, MP_LD(&s->c_overruns));
	MP_ST(&v->snd_stops, MP_LD(&s->c_stops));
	MP_ST(&v->snd_seq_next, MP_LD(&s->c_seq_next));
	MP_ST(&v->snd_frames, MP_LD(&s->c_frames));
}

/* the full path of a snd- file in this probe's folder (mcpprobe_path_file refuses names that are not the probe's own) */
static int snd_path(char *out, size_t cap, const char *proc8, const char *name)
{
	int dir = mcpprobe_path_dir(out, cap, proc8), n = (int)strlen(name);
	if (dir < 0 || cap < (size_t)dir + 1u + (size_t)n + 1u) {
		return -1;
	}
	out[dir] = '/';
	memcpy(out + dir + 1, name, (size_t)n + 1u);
	return dir + 1 + n;
}

#define SND_DEL_MAX 6

/* A name is deleted when it is a .tmp (the pump writes one file at a time, so none is in flight here), a chunk of an older capture, or a
   chunk of this one more than `keep` behind the newest. Only exact snd- names are looked at. */
static int sweep_cb(const char *name, void *ctx)
{
	mcpprobe_snd *s = &((mcpprobe_core *)ctx)->snd;
	uint32_t a, b, n;
	int tmp;
	if (s->sweep_n >= SND_DEL_MAX || !mcpprobe_snd_name_parse(name, &a, &b, &n, &tmp)) {
		return s->sweep_n >= SND_DEL_MAX;
	}
	if (tmp || a != s->newest_s || b != s->newest_q || n + s->keep <= s->newest_n) {
		memcpy(s->sweep_names[s->sweep_n++], name, MCPPROBE_SND_NAME_LEN + 1u);
	}
	return 0;
}

static void keep_window(mcpprobe_core *c)
{
	mcpprobe_snd *s = &c->snd;
	uint32_t i;
	char path[MCPPROBE_PATH_MAX];
	s->sweep_n = 0;
	if (mcpprobe_i_fs_list(c, c->dir, sweep_cb) != MCPPROBE_FS_OK) {
		return;
	}
	for (i = 0; i < s->sweep_n; i++) {
		int rc;
		if (snd_path(path, sizeof path, c->p.proc8, s->sweep_names[i]) < 0) {
			return;
		}
		rc = mcpprobe_i_fs_delete(c, path);
		if (rc == MCPPROBE_FS_SKIPPED) {
			return;
		}
		/* a refused delete (the link has the file open) is simply listed again after the next chunk */
	}
}

/* 0 written, 1 skipped (retry later), 2 failed (given up) */
static int write_chunk(mcpprobe_core *c, const mcpprobe_snd_buf *b)
{
	char tmp[MCPPROBE_PATH_MAX], bin[MCPPROBE_PATH_MAX];
	char nm[MCPPROBE_SND_NAME_LEN + 1u];
	uint32_t done = 0, n;
	int h = -1, rc;
	(void)mcpprobe_snd_name_format(nm, sizeof nm, b->session, b->seq, b->n, 1);
	if (snd_path(tmp, sizeof tmp, c->p.proc8, nm) < 0) {
		return 2;
	}
	(void)mcpprobe_snd_name_format(nm, sizeof nm, b->session, b->seq, b->n, 0);
	if (snd_path(bin, sizeof bin, c->p.proc8, nm) < 0) {
		return 2;
	}
	rc = mcpprobe_i_fs_open_w(c, tmp, &h);
	if (rc == MCPPROBE_FS_SKIPPED) {
		return 1;
	}
	if (rc != MCPPROBE_FS_OK) {
		return 2;
	}
	c->wh = h;
	c->wh_open = 1;
	while (done < b->len) {
		n = b->len - done;
		if (n > c->p.chunk_bytes) {
			n = c->p.chunk_bytes;
		}
		rc = mcpprobe_i_fs_write(c, h, done, b->data + done, n);
		if (rc != MCPPROBE_FS_OK) {
			goto fail; /* a skipped write leaves the handle for the next tick to close, and the chunk is written again */
		}
		done += n;
	}
	rc = mcpprobe_i_fs_close(c, h);
	if (rc == MCPPROBE_FS_SKIPPED) {
		return 1;
	}
	c->wh_open = 0;
	if (rc != MCPPROBE_FS_OK) {
		(void)mcpprobe_i_fs_delete(c, tmp);
		return 2;
	}
	rc = mcpprobe_i_fs_rename(c, tmp, bin);
	if (rc == MCPPROBE_FS_SKIPPED) {
		return 1;
	}
	return rc == MCPPROBE_FS_OK ? 0 : 2;
fail:
	if (rc == MCPPROBE_FS_SKIPPED) {
		return 1;
	}
	if (mcpprobe_i_fs_close(c, h) != MCPPROBE_FS_SKIPPED) {
		c->wh_open = 0;
		(void)mcpprobe_i_fs_delete(c, tmp);
	}
	return 2;
}

/* m3: tell the Mac the card, not the link, lost chunk `b`. If the next chunk is already closed (READY: only this thread touches it)
   its header gets bit 4 and the gap now; otherwise the drain puts them on the chunk it is filling or opens next. */
static void sd_refused(mcpprobe_snd *s, const mcpprobe_snd_buf *b, mcpprobe_snd_buf *other)
{
	mcpprobe_snd_hdr h, o;
	uint32_t frames;
	if (mcpprobe_snd_hdr_check(b->data, b->len, &h) != 0 || b->session != s->session || b->seq != s->seq) {
		return;
	}
	frames = h.frames * (h.rate == MCPPROBE_SND_DSP_HZ ? 1u : 2u); /* in ring frames, as every gap is */
	if (MP_LD_ACQ(&other->state) == MCPPROBE_SB_READY && other->session == b->session && other->seq == b->seq && other->n == b->n + 1u &&
	    mcpprobe_snd_hdr_check(other->data, other->len, &o) == 0) {
		o.flags |= MCPPROBE_SNDF_SDDROP;
		o.gap_frames_before += frames;
		mcpprobe_snd_hdr_pack(other->data, &o, other->data + MCPPROBE_SND_HDR_BYTES, other->len - MCPPROBE_SND_HDR_BYTES);
		return;
	}
	MP_ADD(&s->sd_lost, frames);
}

/* The probe thread: take the READY chunk with the lowest n, write it, free the buffer. The drain thread is never waited on and no lock is taken. */
void mcpprobe_i_snd_pump(mcpprobe_core *c)
{
	mcpprobe_snd *s = &c->snd;
	int round;
	if (!mcpprobe_snd_supported(s)) {
		return;
	}
	for (round = 0; round < 2; round++) {
		int i, pick = -1, rc;
		mcpprobe_snd_buf *b;
		for (i = 0; i < 2; i++) {
			if (MP_LD_ACQ(&s->buf[i].state) == MCPPROBE_SB_READY && (pick < 0 || (int32_t)(s->buf[i].n - s->buf[pick].n) < 0)) {
				pick = i;
			}
		}
		if (pick < 0) {
			return;
		}
		b = &s->buf[pick];
		MP_ST(&b->state, MCPPROBE_SB_WRITING);
		rc = write_chunk(c, b);
		if (rc == 1) { /* the busy / suspend / hush rule skipped a call: the whole chunk is tried again at a later tick */
			MP_ST_REL(&b->state, MCPPROBE_SB_READY);
			return;
		}
		if (rc == 0) {
			s->newest_s = b->session;
			s->newest_q = b->seq;
			s->newest_n = b->n;
			s->have_newest = 1;
			MP_ADD(&s->c_written, 1u);
			MP_ST_REL(&b->state, MCPPROBE_SB_FREE);
			keep_window(c);
		} else { /* the card refused it: the chunk is lost and its number is missing; the chunk after it carries bit 4 (m3) */
			sd_refused(s, b, &s->buf[1 - pick]);
			MP_ADD(&s->c_dropped, 1u);
			MP_ST_REL(&b->state, MCPPROBE_SB_FREE);
		}
	}
}
