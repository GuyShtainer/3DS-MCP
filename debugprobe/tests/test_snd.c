/* SPDX-License-Identifier: GPL-3.0-or-later */
/* ABI 1.4 (SOUND-WIFI-PLAN 3.2-3.5, SW-1a): the sound tap's pure core. T1 advance and drain, T3 FIR, T4 golden bytes, T5 cmd 13
   parse and answer, T6 keep window, T7 drop 2, T8 old counters unchanged. T2 (a ring that is not a multiple of 160 does not
   compile) is a negative compile in the Makefile (`make negative`). */
#include <math.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#include "rig.h"
#include "mcpprobe_snd.h"

#define HZ 268111856u
#define TK(ms) ((uint64_t)(ms) * HZ / 1000u)
#define S1 0x22222222u

/* ---- the golden files ---- */
static uint8_t *read_hex(const char *name, size_t *len)
{
	char path[128];
	FILE *fp;
	uint8_t *out = calloc(1, 1u << 20);
	size_t n = 0;
	int hi = -1, c;
	snprintf(path, sizeof path, "golden/%s", name);
	fp = fopen(path, "rb");
	*len = 0;
	if (fp == NULL) {
		printf("  cannot open %s\n", path);
		g_fails++;
		return out;
	}
	while ((c = fgetc(fp)) != EOF) {
		int v = (c >= '0' && c <= '9') ? c - '0' : (c >= 'a' && c <= 'f') ? c - 'a' + 10 : -1;
		if (v < 0) {
			continue;
		}
		if (hi < 0) {
			hi = v;
		} else {
			out[n++] = (uint8_t)(hi * 16 + v);
			hi = -1;
		}
	}
	fclose(fp);
	*len = n;
	return out;
}

/* ---- the drain's simulator: a ring the "DSP" writes, a drain at a 20 ms wake, and a probe thread that just collects the chunks ---- */
#define RING 16320u
typedef struct {
	uint8_t *d;
	uint32_t len;
} got_chunk;
typedef struct {
	mcpprobe_snd s;
	int16_t *ring;
	uint8_t *b0, *b1;
	uint32_t off;
	uint64_t tick;
	uint64_t n;       /* frames written so far (the sine's phase) */
	got_chunk ch[400];
	int nch;
	int harvest;      /* 1: the probe thread empties READY buffers */
} sim;

static void sim_init(sim *m)
{
	memset(m, 0, sizeof *m);
	m->ring = calloc((size_t)RING * 2u, sizeof(int16_t));
	m->b0 = calloc(MCPPROBE_SND_CHUNK_MAX, 1);
	m->b1 = calloc(MCPPROBE_SND_CHUNK_MAX, 1);
	mcpprobe_snd_init(&m->s, m->ring, RING, m->b0, m->b1, 16, HZ);
	m->harvest = 1;
	m->tick = TK(1000);
}

static void sim_free(sim *m)
{
	int i;
	for (i = 0; i < m->nch; i++) {
		free(m->ch[i].d);
	}
	free(m->ring);
	free(m->b0);
	free(m->b1);
}

static void sim_write(sim *m, uint32_t frames, double hz_tone, double amp)
{
	uint32_t i;
	for (i = 0; i < frames; i++) {
		int16_t v = (int16_t)lrint(amp * sin(2.0 * M_PI * hz_tone * (double)m->n / 32728.0));
		m->ring[2u * m->off] = v;
		m->ring[2u * m->off + 1u] = v;
		m->off = (m->off + 1u) % RING;
		m->n++;
	}
}

static void sim_harvest(sim *m)
{
	int i;
	for (i = 0; i < 2; i++) {
		mcpprobe_snd_buf *b = &m->s.buf[i];
		if (b->state == MCPPROBE_SB_READY && m->harvest) {
			m->ch[m->nch].d = malloc(b->len);
			memcpy(m->ch[m->nch].d, b->data, b->len);
			m->ch[m->nch].len = b->len;
			m->nch++;
			b->state = MCPPROBE_SB_FREE;
		}
	}
}

/* one wake: the DSP writes `frames` frames first, then 20 ms pass, then the drain runs */
static void sim_wake(sim *m, uint32_t frames, int susp)
{
	if (frames != 0u) {
		sim_write(m, frames, 1000.0, 8000.0);
	}
	m->tick += TK(20);
	mcpprobe_snd_drain(&m->s, m->off, m->tick, susp, 0xFFFFFFFFu, 0);
	sim_harvest(m);
}

static int ch_hdr(const sim *m, int i, mcpprobe_snd_hdr *h)
{
	return i < m->nch ? mcpprobe_snd_hdr_check(m->ch[i].d, m->ch[i].len, h) : -99;
}

/* ---- T1: the advance, on its own ---- */
static void t1_advance(void)
{
	mcpprobe_snd_adv a;
	mcpprobe_snd_adv_out o;
	int w;
	mcpprobe_snd_adv_init(&a, 1600, HZ);
	mcpprobe_snd_adv_base(&a, 0, 0);
	/* the copies: the reader stays 160 behind the writer */
	mcpprobe_snd_advance(&a, 320, TK(20), 0, &o);
	CHECK_EQ(o.count1, 160);
	CHECK_EQ(o.count2, 0);
	CHECK_EQ(o.start1, 0);
	CHECK_EQ(o.flags, 0);
	mcpprobe_snd_advance(&a, 640, TK(40), 0, &o);
	CHECK_EQ(o.start1, 160);
	CHECK_EQ(o.count1, 320);
	CHECK_EQ(o.first_abs, 160);
	/* the writer stood still: the held-back 160 frames are complete now, nothing else moves */
	mcpprobe_snd_advance(&a, 640, TK(60), 0, &o);
	CHECK_EQ(o.start1, 480);
	CHECK_EQ(o.count1, 160);
	CHECK_EQ(o.moved, 0);
	CHECK_EQ(o.w_abs, 640);
	/* empty DSP frames (offset still, ticks moving) are never counted as frames: a wake that resets libctru's frame count looks the same */
	for (w = 4; w < 20; w++) {
		mcpprobe_snd_advance(&a, 640, TK(20 * w), 0, &o);
		CHECK_EQ(o.count1 + o.count2, 0);
		CHECK_EQ(o.w_abs, 640);
		CHECK_EQ(o.flags, 0);
	}
	/* a wrap splits the copy in two */
	mcpprobe_snd_advance(&a, 1440, TK(420), 0, &o);
	CHECK_EQ(o.start1, 640);
	CHECK_EQ(o.count1, 640);
	mcpprobe_snd_advance(&a, 400, TK(440), 0, &o); /* writer 1440 -> 400: 560 frames, reader at 1280 */
	CHECK_EQ(o.start1, 1280);
	CHECK_EQ(o.count1, 320);
	CHECK_EQ(o.start2, 0);
	CHECK_EQ(o.count2, 240);
}

static void t1_overrun(void)
{
	mcpprobe_snd_adv a;
	mcpprobe_snd_adv_out o;
	mcpprobe_snd_adv_init(&a, 1600, HZ);
	mcpprobe_snd_adv_base(&a, 0, 0);
	/* 100 ms is 3,272 frames: the writer lapped a 1,600-frame ring twice. Only the 320 frames the offset itself moved are known to be
	   new (m1: a stop or sleep inside the starved time leaves older ring content in the rest), minus the 160 held back; the rest is lost. */
	mcpprobe_snd_advance(&a, 320, TK(100), 0, &o);
	CHECK_EQ(o.flags & MCPPROBE_SNDF_OVERRUN, MCPPROBE_SNDF_OVERRUN);
	CHECK_EQ(o.lost, 3200);
	CHECK_EQ(o.count1 + o.count2, 160);
	CHECK_EQ(o.first_abs, 3200);
	CHECK_EQ(o.w_abs, 3520);
	/* the same jump while the app is suspended is no overrun (the tick estimate says nothing) */
	mcpprobe_snd_adv_base(&a, 0, 0);
	mcpprobe_snd_advance(&a, 320, TK(100), 1, &o);
	CHECK_EQ(o.lost, 0);
	CHECK_EQ(o.flags & MCPPROBE_SNDF_OVERRUN, 0);
	CHECK_EQ(o.count1 + o.count2, 160);
}

/* m1: the drain starves past a whole ring across an ndsp stop; the ring holds stale audio from before the stop, and none of it may be emitted */
static void t1_lap_across_a_stop(void)
{
	sim m;
	mcpprobe_snd_hdr h;
	int i, k;
	uint32_t after = 0;
	int flagged = 0;
	sim_init(&m);
	m.s.req_gen = 2; /* a 3 s mono request, as the probe thread would submit it */
	m.s.req_session = S1;
	m.s.req_seq = 1;
	m.s.req_seconds = 3;
	m.s.req_mode = MCPPROBE_SND_MONO;
	m.s.req_start_tick = m.tick;
	sim_wake(&m, 0, 0);  /* takes the request */
	sim_wake(&m, 0, 0);  /* the baseline */
	for (i = 0; i < 20; i++) {
		sim_wake(&m, 640, 0); /* loud audio fills the ring with 1 kHz at 8000 */
	}
	/* the writer stops for most of 400 ms (the ring keeps the old audio), then writes 320 new frames of 0; the drain slept through it */
	m.tick += TK(520); /* 17,000 frames: a whole ring (16,000 kept) and more */
	for (i = 0; i < 320; i++) {
		m.ring[2u * m.off] = 0;
		m.ring[2u * m.off + 1u] = 0;
		m.off = (m.off + 1u) % RING;
	}
	sim_wake(&m, 0, 0);
	for (i = 0; i < 20; i++) {
		sim_wake(&m, 0, 0);
	}
	mcpprobe_snd_end(&m.s, m.tick);
	sim_harvest(&m);
	/* every sample of every chunk written after the starve must be the new silence, never the old 1 kHz tone (|v| > 1000 after the filter) */
	for (k = 0; k < m.nch; k++) {
		if (ch_hdr(&m, k, &h) == 0 && (h.flags & MCPPROBE_SNDF_OVERRUN) != 0u) {
			flagged++;
			const int16_t *pcm = (const int16_t *)(m.ch[k].d + MCPPROBE_SND_HDR_BYTES);
			uint32_t j;
			for (j = 0; j < h.frames; j++) {
				if (pcm[j] > 1000 || pcm[j] < -1000) {
					after++;
				}
			}
		}
	}
	CHECK(flagged >= 1);
	CHECK(after == 0u);
	sim_free(&m);
}

/* offset still for `still_ms` with APT active (or suspended at wake number susp_at, 0 = never), then it moves */
static uint32_t still_then_move(uint32_t still_ms, int susp_at)
{
	mcpprobe_snd_adv a;
	mcpprobe_snd_adv_out o;
	uint32_t t = 20, w = 0;
	mcpprobe_snd_adv_init(&a, 16320, HZ);
	mcpprobe_snd_adv_base(&a, 0, 0);
	mcpprobe_snd_advance(&a, 640, TK(t), 0, &o);
	for (; t < 20 + still_ms; t += 20) {
		w++;
		mcpprobe_snd_advance(&a, 640, TK(t + 20), susp_at != 0 && (int)w == susp_at, &o);
	}
	mcpprobe_snd_advance(&a, 1280, TK(t + 20), 0, &o);
	return o.flags;
}

static void t1_stopped_and_suspended(void)
{
	CHECK_EQ(still_then_move(0, 0), 0);                         /* no still wake at all: not a stop */
	CHECK_EQ(still_then_move(60, 0), MCPPROBE_SNDF_STOPPED);    /* m2: 40 ms or more of still offset (a scene load) is kept: bit 2 */
	CHECK_EQ(still_then_move(200, 0), MCPPROBE_SNDF_STOPPED);
	CHECK_EQ(still_then_move(300, 0), MCPPROBE_SNDF_STOPPED);   /* 250 ms or more with APT active: bit 2 */
	{ /* one late wake over moving audio (the drain was busy 60 ms, the offset never stood still at a wake) is not a stop */
		mcpprobe_snd_adv a;
		mcpprobe_snd_adv_out o;
		mcpprobe_snd_adv_init(&a, 16320, HZ);
		mcpprobe_snd_adv_base(&a, 0, 0);
		mcpprobe_snd_advance(&a, 640, TK(20), 0, &o);
		mcpprobe_snd_advance(&a, 1280, TK(80), 0, &o);
		CHECK_EQ(o.flags & MCPPROBE_SNDF_STOPPED, 0);
	}
	CHECK_EQ(still_then_move(300, 5), MCPPROBE_SNDF_SUSPEND);   /* suspended at any wake: bit 3 */
	CHECK_EQ(still_then_move(60, 2), MCPPROBE_SNDF_SUSPEND);    /* and even a short suspend */
}

/* ---- T1: the drain ---- */
static void t1_drain(void)
{
	sim m;
	mcpprobe_snd_hdr h;
	int i;
	sim_init(&m);
	mcpprobe_snd_submit(&m.s, S1, 7, 2u, m.tick); /* 2 s, mono */
	sim_wake(&m, 0, 0);                            /* the baseline wake */
	CHECK_EQ(m.s.running, 1);
	CHECK(MP_LD(&m.s.c_state) & MCPPROBE_SND_S_RUNNING);
	for (i = 0; i < 5; i++) {
		sim_wake(&m, 640, 0);
	}
	CHECK(MP_LD(&m.s.c_state) & MCPPROBE_SND_S_SEEN); /* sound seen */
	for (i = 0; i < 15; i++) { /* 300 ms of silence */
		sim_wake(&m, 0, 0);
	}
	/* a part chunk closed at 250 ms of silence (bit 6) */
	CHECK_EQ(m.nch, 1);
	CHECK_EQ(ch_hdr(&m, 0, &h), 0);
	CHECK_EQ(h.n, 0);
	CHECK_EQ(h.flags, MCPPROBE_SNDF_EARLY);
	CHECK_EQ(h.frames, 1600); /* 3,200 frames in, 2:1 */
	CHECK_EQ(h.rate, 16364);
	CHECK_EQ(h.channels, 1);
	CHECK_EQ(h.first_frame, 0);
	CHECK_EQ(h.gap_frames_before, 0);
	CHECK_EQ(h.dry, 0xFFFFFFFFu);
	CHECK(!(MP_LD(&m.s.c_state) & MCPPROBE_SND_S_SEEN));
	/* sound again after a stop: the next chunk starts a new segment with bit 2 */
	for (i = 0; i < 2; i++) {
		sim_wake(&m, 640, 0);
	}
	for (i = 0; i < 14; i++) {
		sim_wake(&m, 0, 0);
	}
	CHECK_EQ(m.nch, 2);
	CHECK_EQ(ch_hdr(&m, 1, &h), 0);
	CHECK_EQ(h.n, 1);
	CHECK_EQ(h.flags, MCPPROBE_SNDF_STOPPED | MCPPROBE_SNDF_EARLY);
	CHECK_EQ(MP_LD(&m.s.c_stops), 1);
	/* the end at start_tick + seconds writes bit 0; this one holds no frame (the part chunk was closed early) */
	for (i = 0; i < 80 && m.s.running; i++) {
		sim_wake(&m, 0, 0);
	}
	CHECK_EQ(m.s.running, 0);
	CHECK(!(MP_LD(&m.s.c_state) & MCPPROBE_SND_S_RUNNING));
	CHECK_EQ(m.nch, 3);
	CHECK_EQ(ch_hdr(&m, 2, &h), 0);
	CHECK_EQ(h.n, 2);
	CHECK_EQ(h.flags, MCPPROBE_SNDF_LAST);
	CHECK_EQ(h.frames, 0);
	CHECK_EQ(m.ch[2].len, MCPPROBE_SND_HDR_BYTES);
	CHECK_EQ(MP_LD(&m.s.c_written) + MP_LD(&m.s.c_dropped), 0); /* the pump counts those, not the drain */
	CHECK_EQ(MP_LD(&m.s.c_seq_next), 3);
	sim_free(&m);

	/* a capture over a silent app: one end chunk, bit 0, empty */
	sim_init(&m);
	mcpprobe_snd_submit(&m.s, S1, 8, 1u, m.tick);
	for (i = 0; i < 80; i++) {
		sim_wake(&m, 0, 0);
	}
	CHECK_EQ(m.nch, 1);
	CHECK_EQ(ch_hdr(&m, 0, &h), 0);
	CHECK_EQ(h.flags, MCPPROBE_SNDF_LAST);
	CHECK_EQ(h.frames, 0);
	sim_free(&m);

	/* a full chunk (2 s mono = 32,728 frames out) closes by itself with no flag; a stop (arg 0) ends with bit 0; exit adds bit 5 */
	sim_init(&m);
	mcpprobe_snd_submit(&m.s, S1, 9, 30u, m.tick);
	sim_wake(&m, 0, 0);
	for (i = 0; i < 115; i++) {
		sim_wake(&m, 640, 0);
	}
	CHECK(m.nch >= 1);
	CHECK_EQ(ch_hdr(&m, 0, &h), 0);
	CHECK_EQ(h.frames, 32728);
	CHECK_EQ(h.flags, 0);
	CHECK_EQ(m.ch[0].len, MCPPROBE_SND_CHUNK_MAX);
	mcpprobe_snd_end(&m.s, m.tick); /* mcpprobe_exit */
	sim_harvest(&m);
	CHECK_EQ(m.s.running, 0);
	CHECK_EQ(ch_hdr(&m, m.nch - 1, &h), 0);
	CHECK_EQ(h.flags & (MCPPROBE_SNDF_LAST | MCPPROBE_SNDF_EXITING), MCPPROBE_SNDF_LAST | MCPPROBE_SNDF_EXITING);
	mcpprobe_snd_submit(&m.s, S1, 10, 30u, m.tick);
	sim_wake(&m, 0, 0);
	CHECK_EQ(m.s.running, 1);
	mcpprobe_snd_submit(&m.s, S1, 11, 0u, m.tick); /* stop */
	sim_wake(&m, 0, 0);
	CHECK_EQ(m.s.running, 0);
	CHECK_EQ(ch_hdr(&m, m.nch - 1, &h), 0);
	CHECK_EQ(h.flags, MCPPROBE_SNDF_LAST);
	sim_free(&m);

	/* the capture pointer: offset and nsamples are zeroed only in the NULL state and after two DSP frames (m8) */
	sim_init(&m);
	mcpprobe_snd_ptr_set(&m.s, 1, m.tick);
	CHECK(!mcpprobe_snd_reset_ok(&m.s, m.tick + TK(100)));
	mcpprobe_snd_ptr_set(&m.s, 0, m.tick);
	CHECK(!mcpprobe_snd_reset_ok(&m.s, m.tick + TK(9)));
	CHECK(mcpprobe_snd_reset_ok(&m.s, m.tick + TK(10)));
	CHECK(!mcpprobe_snd_ptr_wanted(&m.s));
	mcpprobe_snd_submit(&m.s, S1, 12, 5u, m.tick);
	sim_wake(&m, 0, 0);
	CHECK(mcpprobe_snd_ptr_wanted(&m.s));
	sim_free(&m);
}

/* ---- T3: the FIR ---- */
static double fir_gain(double hz_tone, double *freq_out)
{
	mcpprobe_snd_fir f;
	uint32_t n, outs = 0, crossings = 0;
	double peak = 0.0, prev = 0.0;
	mcpprobe_snd_fir_reset(&f);
	for (n = 0; n < 32728u; n++) {
		int16_t o;
		if (mcpprobe_snd_fir_push(&f, (int32_t)lrint(10000.0 * sin(2.0 * M_PI * hz_tone * (double)n / 32728.0)), &o)) {
			if (outs > 200u) { /* past the filter's start-up */
				if (fabs((double)o) > peak) {
					peak = fabs((double)o);
				}
				if (prev < 0.0 && o >= 0) {
					crossings++;
				}
			}
			prev = (double)o;
			outs++;
		}
	}
	CHECK_EQ(outs, 16364);
	if (freq_out != NULL) {
		*freq_out = (double)crossings * 16364.0 / (double)(outs - 201u);
	}
	return 20.0 * log10(peak / 10000.0);
}

static void t3_fir(void)
{
	double f1 = 0, g1 = fir_gain(1000.0, &f1), g10 = fir_gain(10000.0, NULL);
	CHECK(fabs(f1 - 1000.0) <= 1.0);
	CHECK(fabs(g1) <= 0.5);
	CHECK(g10 <= -25.0);
	printf("  FIR: 1 kHz reads %.2f Hz, %+.2f dB; 10 kHz %.1f dB\n", f1, g1, g10);
}

/* ---- T4: the golden bytes ---- */
static void t4_golden(void)
{
	size_t n;
	uint8_t *g = read_hex("snd-chunk-v1.hex", &n), out[MCPPROBE_SND_HDR_BYTES], ans[MCPPROBE_SND_ANSWER_BYTES];
	mcpprobe_snd_hdr h;
	mcpprobe_snd_answer a;
	uint8_t bad[80];
	static const int16_t pcm[8] = {0, 1000, -1000, 32767, -32768, 1, -1, 4660};
	uint8_t payload[16];
	int i;
	for (i = 0; i < 8; i++) {
		payload[2 * i] = (uint8_t)((uint16_t)pcm[i] & 0xFFu);
		payload[2 * i + 1] = (uint8_t)((uint16_t)pcm[i] >> 8);
	}
	memset(&h, 0, sizeof h);
	h.n = 3;
	h.flags = 0x45;
	h.rate = 16364;
	h.channels = 1;
	h.frames = 8;
	h.gap_frames_before = 320;
	h.first_frame = 0x0000000100000010ull;
	h.first_tick = 0x0123456789ABCDEFull;
	h.dry = 0xFFFFFFFFu;
	h.dropped = 7;
	mcpprobe_snd_hdr_pack(out, &h, payload, sizeof payload);
	CHECK_EQ(n, 80);
	CHECK(memcmp(g, out, 64) == 0);
	CHECK(memcmp(g + 64, payload, 16) == 0);
	CHECK_EQ(mcpprobe_get_u32(out + 0x38), 0x4152652Bu); /* the payload CRC of the plan */
	CHECK_EQ(mcpprobe_get_u32(out + 0x3C), 0xC5B9EABDu); /* the header CRC */
	CHECK_EQ(mcpprobe_snd_hdr_check(g, (uint32_t)n, &h), 0);
	CHECK_EQ(h.frames, 8);
	CHECK_EQ(h.first_tick, 0x0123456789ABCDEFull);
	memcpy(bad, g, 80);
	bad[70] ^= 1; /* a payload bit */
	CHECK(mcpprobe_snd_hdr_check(bad, 80, NULL) != 0);
	memcpy(bad, g, 80);
	bad[0x1C] ^= 1; /* a header bit */
	CHECK(mcpprobe_snd_hdr_check(bad, 80, NULL) != 0);
	CHECK(mcpprobe_snd_hdr_check(g, 79, NULL) != 0);
	free(g);

	g = read_hex("snd-answer-v1.hex", &n);
	memset(&a, 0, sizeof a);
	a.status = 0;
	a.rate = 16364;
	a.channels = 1;
	a.chunk_frames = 32728;
	a.keep = 16;
	a.start_tick = 0x0000001122334455ull;
	mcpprobe_snd_answer_pack(ans, &a);
	CHECK_EQ(n, 28);
	CHECK(memcmp(g, ans, 28) == 0);
	free(g);

	{
		char nm[64], nm2[64];
		uint32_t s, q, k;
		int tmp;
		CHECK_EQ(mcpprobe_snd_name_format(nm, sizeof nm, 0xA1B2C3D4u, 0x2, 0x1F, 0), 34);
		CHECK(strcmp(nm, "snd-a1b2c3d4-00000002-0000001f.bin") == 0);
		CHECK(mcpprobe_snd_name_parse(nm, &s, &q, &k, &tmp) && s == 0xA1B2C3D4u && q == 2u && k == 0x1Fu && tmp == 0);
		(void)mcpprobe_snd_name_format(nm2, sizeof nm2, 1, 2, 3, 1);
		CHECK(mcpprobe_snd_name_parse(nm2, &s, &q, &k, &tmp) && tmp == 1);
		CHECK(!mcpprobe_snd_name_parse("snd-a1b2c3d4-00000002-0000001F.bin", NULL, NULL, NULL, NULL)); /* upper case */
		CHECK(!mcpprobe_snd_name_parse("snd-a1b2c3d4-00000002-0000001f.bak", NULL, NULL, NULL, NULL));
		CHECK(!mcpprobe_snd_name_parse("snd-a1b2c3d4-00000002.bin", NULL, NULL, NULL, NULL));
		CHECK(!mcpprobe_snd_name_parse("snd-a1b2c3d4-00000002-0000001f.binx", NULL, NULL, NULL, NULL));
	}
}

/* ---- T5: cmd 13 ---- */
static int parse_arg(uint32_t arg)
{
	uint8_t buf[64];
	mcpprobe_req rq, out;
	memset(&rq, 0, sizeof rq);
	rq.cmd = MCPPROBE_CMD_SOUND;
	rq.nonce = 0x5EED1234u;
	rq.session = S1;
	rq.seq = 3;
	rq.arg = arg;
	mcpprobe_req_build(buf, &rq);
	return mcpprobe_req_parse(buf, 64, &out);
}

/* one cmd 13 request through the rig; returns the answer payload length (28) or -1 */
static int ask_snd(rig *r, uint32_t seq, uint32_t arg, uint8_t pl[MCPPROBE_SND_ANSWER_BYTES])
{
	ffile *f;
	mcpprobe_resp_hdr rh;
	rig_put_cmd(r, MCPPROBE_CMD_SOUND, S1, seq, arg, 5000);
	rig_tick_adv(r);
	f = rig_rsp(r, S1, seq);
	if (f == NULL || mcpprobe_resp_check(f->data, f->len, &rh) != 0 || rh.payload_bytes != MCPPROBE_SND_ANSWER_BYTES || rh.result != MCPPROBE_RES_OK) {
		return -1;
	}
	memcpy(pl, f->data + 32, MCPPROBE_SND_ANSWER_BYTES);
	return 0;
}

static void ready(rig *r, uint32_t snd_ring_frames, uint32_t keep)
{
	rig_opts o;
	rig_opts_default(&o);
	o.snd_ring_frames = snd_ring_frames;
	o.snd_keep = keep;
	CHECK_EQ(rig_init(r, &o), 0);
	r->f.check_steps = 0; /* the sound pump writes without the answer's hook points */
	rig_set_ms(r, 1000);
	rig_start(r);
	rig_session(r, S1);
	rig_advance(r, 250);
}

static void t5_cmd13(void)
{
	rig r;
	uint8_t pl[MCPPROBE_SND_ANSWER_BYTES];
	size_t n;
	uint8_t *g = read_hex("snd-answer-v1.hex", &n);
	/* the five request args of 3.5: three accepted, three rejected */
	CHECK_EQ(parse_arg(0x00000005u), MCPPROBE_REQ_OK);
	CHECK_EQ(parse_arg(0x0001001Eu), MCPPROBE_REQ_OK);
	CHECK_EQ(parse_arg(0x00000000u), MCPPROBE_REQ_OK);
	CHECK_EQ(parse_arg(0x00030005u), MCPPROBE_REQ_E_FIELD);
	CHECK_EQ(parse_arg(0x00000259u), MCPPROBE_REQ_E_FIELD);
	CHECK_EQ(parse_arg(0x00040005u), MCPPROBE_REQ_E_FIELD);
	CHECK_EQ(parse_arg(0x00000258u), MCPPROBE_REQ_OK); /* 600 s is the top */
	CHECK_EQ(parse_arg(0x00020001u), MCPPROBE_REQ_OK);
	{ /* cmd 14 is still unknown */
		uint8_t buf[64];
		mcpprobe_req rq, out;
		memset(&rq, 0, sizeof rq);
		rq.cmd = 14;
		rq.nonce = 1;
		rq.session = S1;
		rq.seq = 3;
		mcpprobe_req_build(buf, &rq);
		CHECK_EQ(mcpprobe_req_parse(buf, 64, &out), MCPPROBE_REQ_E_CMD);
	}
	/* a build that has the tap: the answer is the plan's golden answer but for start_tick */
	ready(&r, RING, 0);
	CHECK_EQ(rig_hdr(&r)->abi_minor, 4);
	CHECK_EQ(ask_snd(&r, 5, 5u, pl), 0);
	CHECK(memcmp(pl, g, 20) == 0);                               /* status 0, 16,364 Hz, 1 channel, 32,728 frames, keep 16 */
	CHECK(mcpprobe_get_u32(pl + 0x14) != 0u || mcpprobe_get_u32(pl + 0x18) == 0u);
	CHECK_EQ(MP_LD(&r.core.snd.c_state) & MCPPROBE_SND_S_COMPILED, MCPPROBE_SND_S_COMPILED);
	CHECK_EQ(rig_ctr(&r)->v2.v2_present & MCPPROBE_V2_G_SNDTAP, MCPPROBE_V2_G_SNDTAP);
	CHECK_EQ(ask_snd(&r, 6, 0x0001001Eu, pl), 0); /* a second start before the drain saw the first: replaced */
	CHECK_EQ(mcpprobe_get_u32(pl), MCPPROBE_SND_ST_REPLACED);
	CHECK_EQ(mcpprobe_get_u32(pl + 4), 16364);
	CHECK_EQ(pl[8], 2);                                            /* stereo */
	CHECK_EQ(mcpprobe_get_u32(pl + 0x0C), 16364);                 /* a stereo chunk holds 16,364 frames */
	CHECK_EQ(ask_snd(&r, 7, 0x00020002u, pl), 0);
	CHECK_EQ(mcpprobe_get_u32(pl + 4), 32728);                    /* full */
	CHECK_EQ(mcpprobe_get_u32(pl + 0x0C), 16364);
	CHECK_EQ(ask_snd(&r, 8, 0u, pl), 0);
	CHECK_EQ(mcpprobe_get_u32(pl), MCPPROBE_SND_ST_STOPPED);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
	/* a build without the tap answers "unsupported" and nothing else changes: hello, state and the old commands still work */
	ready(&r, 0, 0);
	CHECK_EQ(ask_snd(&r, 5, 5u, pl), 0);
	CHECK_EQ(mcpprobe_get_u32(pl), MCPPROBE_SND_ST_UNSUPPORTED);
	CHECK_EQ(rig_ctr(&r)->v2.v2_present & MCPPROBE_V2_G_SNDTAP, 0);
	CHECK_EQ(MP_LD(&r.core.snd.c_state), 0);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
	free(g);
}

/* ---- T6/T7: through the core ---- */
static void rig_snd_run(rig *r, uint32_t *off, int wakes, uint32_t frames, int pump_every)
{
	int w;
	for (w = 0; w < wakes; w++) {
		uint32_t i;
		for (i = 0; i < frames; i++) {
			r->snd_ring[2u * *off] = (int16_t)(1000 + (int)(i & 7u));
			r->snd_ring[2u * *off + 1u] = (int16_t)(-1000);
			*off = (*off + 1u) % RING;
		}
		rig_advance(r, 20);
		mcpprobe_snd_drain(&r->core.snd, *off, r->f.ticks, 0, 0xFFFFFFFFu, 0);
		if (pump_every != 0 && w % pump_every == 0) {
			rig_tick(r);
		}
	}
}

static int snd_files(rig *r, uint32_t *lo, uint32_t *hi)
{
	int i, n = 0;
	*lo = 0xFFFFFFFFu;
	*hi = 0;
	for (i = 0; i < F_MAXFILES; i++) {
		uint32_t s, q, k;
		int tmp;
		if (r->f.files[i].used && mcpprobe_snd_name_parse(r->f.files[i].name, &s, &q, &k, &tmp)) {
			n++;
			if (k < *lo) {
				*lo = k;
			}
			if (k > *hi) {
				*hi = k;
			}
		}
	}
	return n;
}

static void t6_keep_window(void)
{
	rig r;
	uint8_t pl[MCPPROBE_SND_ANSWER_BYTES];
	uint32_t off = 0, lo, hi, kept_deletes;
	mcpprobe_snd_hdr h;
	ffile *f;
	char nm[64];
	ready(&r, RING, 4);
	/* leftovers: a chunk of an older capture, a .tmp, a name that only looks like one, and a file that is not ours */
	(void)mcpprobe_snd_name_format(nm, sizeof nm, 0x11111111u, 1u, 0u, 0);
	fake_put(&r.f, nm, "old", 3);
	(void)mcpprobe_snd_name_format(nm, sizeof nm, 0x22222222u, 99u, 5u, 1);
	fake_put(&r.f, nm, "tmp", 3);
	fake_put(&r.f, "snd-x.bin", "x", 1);
	fake_put(&r.f, "keepme.txt", "k", 1);
	CHECK_EQ(ask_snd(&r, 5, 0x00020014u, pl), 0); /* 20 s, full rate: a chunk every 0.5 s */
	rig_snd_run(&r, &off, 1, 0, 0);                /* the baseline wake */
	rig_snd_run(&r, &off, 300, 640, 3);            /* 6 s of sound: about 11 chunks */
	CHECK(r.core.snd.n_next >= 8u);
	CHECK(snd_files(&r, &lo, &hi) >= 4);
	CHECK(fake_find(&r.f, "snd-x.bin") != NULL);
	CHECK(fake_find(&r.f, "keepme.txt") != NULL);
	(void)mcpprobe_snd_name_format(nm, sizeof nm, 0x11111111u, 1u, 0u, 0);
	CHECK(fake_find(&r.f, nm) == NULL); /* an older capture's chunk went */
	(void)mcpprobe_snd_name_format(nm, sizeof nm, 0x22222222u, 99u, 5u, 1);
	CHECK(fake_find(&r.f, nm) == NULL); /* so did the .tmp */
	CHECK_EQ(snd_files(&r, &lo, &hi), 4); /* "snd-x.bin" is not a chunk name: only the newest 4 chunks remain */
	CHECK_EQ(hi, r.core.snd.newest_n);
	CHECK_EQ(hi - lo, 3); /* only the newest four */
	(void)mcpprobe_snd_name_format(nm, sizeof nm, S1, 5u, hi, 0);
	f = fake_find(&r.f, nm);
	CHECK(f != NULL);
	if (f != NULL) {
		CHECK_EQ(mcpprobe_snd_hdr_check(f->data, f->len, &h), 0);
		CHECK_EQ(h.n, hi);
		CHECK_EQ(h.channels, 2);
		CHECK_EQ(h.rate, 32728);
	}
	CHECK_EQ(rig_hdr(&r)->foreign_files, 2); /* snd-x.bin and keepme.txt; the real chunk names are the probe's own */
	/* a delete the link refuses is tried again after the next chunk */
	r.f.fail_op = OP_DELETE;
	r.f.fail_nth = 1;
	r.f.op_count[OP_DELETE] = 0;
	kept_deletes = (uint32_t)fake_count_ops(&r.f, OP_DELETE);
	rig_snd_run(&r, &off, 60, 640, 3);
	CHECK(snd_files(&r, &lo, &hi) == 4 || snd_files(&r, &lo, &hi) == 5);
	rig_snd_run(&r, &off, 60, 640, 3);
	CHECK_EQ(snd_files(&r, &lo, &hi), 4);
	CHECK(fake_count_ops(&r.f, OP_DELETE) > (int)kept_deletes);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

static void t7_drop2(void)
{
	rig r;
	uint8_t pl[MCPPROBE_SND_ANSWER_BYTES];
	uint32_t off = 0, lo, hi, dropped, k;
	int calls, locks, flagged = 0;
	mcpprobe_snd_hdr h;
	char nm[64];
	ready(&r, RING, 0);
	CHECK_EQ(ask_snd(&r, 5, 0x00020014u, pl), 0); /* 20 s full rate */
	rig_snd_run(&r, &off, 1, 0, 0);
	mcpprobe_core_busy(&r.core, 1); /* the FS gate never opens: nothing is written, no chunk leaves READY */
	calls = r.f.calls_total;
	locks = r.f.lock_calls;
	rig_snd_run(&r, &off, 100, 640, 0); /* 2 s: two chunks fill both buffers, the rest is dropped */
	CHECK(MP_LD(&r.core.snd.c_dropped) >= 1u);
	dropped = MP_LD(&r.core.snd.c_dropped);
	CHECK_EQ(r.f.calls_total, calls); /* the drain made no FS call and returned at once */
	CHECK_EQ(r.f.lock_calls, locks);  /* and took no lock */
	CHECK(r.core.snd.buf[0].state == MCPPROBE_SB_READY && r.core.snd.buf[1].state == MCPPROBE_SB_READY);
	CHECK(r.core.snd.pend_flags & MCPPROBE_SNDF_SDDROP);
	CHECK(r.core.snd.gap_pending > 0u);
	mcpprobe_core_busy(&r.core, 0);
	rig_tick(&r);
	rig_tick(&r);
	rig_snd_run(&r, &off, 40, 640, 2);
	CHECK(snd_files(&r, &lo, &hi) >= 3);
	CHECK(MP_LD(&r.core.snd.c_dropped) >= dropped);
	/* the chunks on the card carry consecutive n (a dropped chunk takes no number), and the first one after the drop says bit 4 and its gap */
	for (k = 0; k <= hi; k++) {
		ffile *f;
		(void)mcpprobe_snd_name_format(nm, sizeof nm, S1, 5u, k, 0);
		f = fake_find(&r.f, nm);
		CHECK(f != NULL);
		if (f != NULL && mcpprobe_snd_hdr_check(f->data, f->len, &h) == 0) {
			CHECK_EQ(h.n, k);
			if ((h.flags & MCPPROBE_SNDF_SDDROP) != 0u) {
				flagged++;
				CHECK(h.gap_frames_before > 0u);
			}
		}
	}
	CHECK_EQ(flagged, 1);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* ---- m3: the card refuses a chunk: its number is missing, and the chunk after it says bit 4 with the lost frames (not a link loss) ---- */
static void t7b_card_refuses_a_chunk(void)
{
	rig r;
	uint8_t pl[MCPPROBE_SND_ANSWER_BYTES];
	uint32_t off = 0, k;
	int w, found = 0;
	mcpprobe_snd_hdr h;
	char nm[64];
	ready(&r, RING, 0);
	CHECK_EQ(ask_snd(&r, 5, 0x00020014u, pl), 0); /* 20 s full rate */
	rig_snd_run(&r, &off, 1, 0, 0);
	for (w = 0; w < 80 && MP_LD(&r.core.snd.c_written) < 1u; w++) {
		rig_snd_run(&r, &off, 1, 640, 1);
	}
	CHECK(MP_LD(&r.core.snd.c_written) >= 1u);
	r.f.fail_op = OP_OPEN_W; /* the next chunk the probe thread opens fails */
	r.f.fail_nth = 1;
	r.f.op_count[OP_OPEN_W] = 0;
	for (w = 0; w < 120; w++) {
		rig_snd_run(&r, &off, 1, 640, 1);
	}
	rig_tick(&r);
	rig_tick(&r);
	CHECK(MP_LD(&r.core.snd.c_dropped) >= 1u);
	for (k = 0; k < 8u; k++) {
		ffile *f;
		(void)mcpprobe_snd_name_format(nm, sizeof nm, S1, 5u, k, 0);
		f = fake_find(&r.f, nm);
		if (f == NULL) {
			/* the missing number: the very next present one carries bit 4 and a gap */
			ffile *g;
			(void)mcpprobe_snd_name_format(nm, sizeof nm, S1, 5u, k + 1u, 0);
			g = fake_find(&r.f, nm);
			CHECK(g != NULL);
			if (g != NULL && mcpprobe_snd_hdr_check(g->data, g->len, &h) == 0) {
				CHECK(h.flags & MCPPROBE_SNDF_SDDROP);
				CHECK(h.gap_frames_before > 0u);
			}
			found++;
			break;
		}
	}
	CHECK_EQ(found, 1);
	rig_free(&r);
}

/* ---- T8: a 1.3 reader on a 1.4 counter block ---- */
static void t8_old_counters(void)
{
	rig a, b;
	size_t n;
	uint8_t *g = read_hex("counters.hex", &n);
	uint32_t i, bad = 0;
	uint8_t pl[MCPPROBE_SND_ANSWER_BYTES];
	/* every old field keeps its offset */
	CHECK_EQ(offsetof(mcpprobe_counters, v2), 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, idle_ticks), 0x448 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, mem_free), 0x470 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, step_name), 0x4B0 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, selftest), 0x4D0 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, idle_until_ticks), 0x4F0 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, ring_head), 0x510 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, hash_frames), 0x540 - 0x440);
	CHECK_EQ(offsetof(mcpprobe_counters_v2, reserved1), 0x544 - 0x440);
	CHECK_EQ(sizeof(mcpprobe_counters), 0x800);
	/* the golden counters (a 1.0 block) still hold the old values, and its v2 area is zero */
	CHECK_EQ(n, 0x800);
	CHECK_EQ(mcpprobe_get_u32(g), 2);
	CHECK_EQ(mcpprobe_get_u32(g + 0x10), 16650);
	for (i = 0x440; i < 0x800; i++) {
		bad += g[i] != 0;
	}
	CHECK_EQ(bad, 0);
	/* the same activity in a build without and with the tap gives the same bytes below 0x548 (v2_present's new bit apart) */
	ready(&a, 0, 0);
	ready(&b, RING, 0);
	CHECK_EQ(ask_snd(&a, 5, 5u, pl), 0);
	CHECK_EQ(ask_snd(&b, 5, 5u, pl), 0);
	mcpprobe_core_pub_copy(&a.core, 5);
	mcpprobe_core_pub_copy(&b.core, 5);
	{
		const uint8_t *ca = (const uint8_t *)rig_ctr(&a), *cb = (const uint8_t *)rig_ctr(&b);
		uint32_t pa = mcpprobe_get_u32(ca + 0x440), pb = mcpprobe_get_u32(cb + 0x440);
		CHECK_EQ(pb & ~MCPPROBE_V2_G_SNDTAP, pa);
		CHECK(memcmp(ca, cb, 0x440) == 0);
		CHECK(memcmp(ca + 0x444, cb + 0x444, 0x548 - 0x444) == 0);
	}
	rig_free(&a);
	rig_free(&b);
	free(g);
}

void run_snd(void)
{
	RUN(t1_advance);
	RUN(t1_overrun);
	RUN(t1_lap_across_a_stop);
	RUN(t1_stopped_and_suspended);
	RUN(t1_drain);
	RUN(t3_fir);
	RUN(t4_golden);
	RUN(t5_cmd13);
	RUN(t6_keep_window);
	RUN(t7_drop2);
	RUN(t7b_card_refuses_a_chunk);
	RUN(t8_old_counters);
}
