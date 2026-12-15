/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the sound tap's pure part (ABI 1.4, SOUND-WIFI-PLAN 3.2 to 3.5). Pure C11 + <stdint.h>/<string.h>: no libctru header.
   The ctr layer (SW-1b) owns the static ring that libctru's ndspSetCapture fills and the drain thread; it calls
   mcpprobe_snd_drain every MCPPROBE_SND_DRAIN_MS with the ring's `offset`, the system tick and the APT state.

   Threads: the DRAIN thread owns every field below except `req_*`, `buf[i].state` hand-offs and the counter words.
   The PROBE thread writes the request (cmd 13) and moves buffers READY -> WRITING -> FREE (mcpprobe_i_snd_pump).
   A chunk buffer's state word is the only shared state between the two: no lock is taken on either side. */
#ifndef MCPPROBE_SND_H
#define MCPPROBE_SND_H

#include <stddef.h>
#include <stdint.h>

#define MCPPROBE_SND_DSP_HZ 32728u        /* the DSP's output rate */
#define MCPPROBE_SND_DSP_FRAME 160u       /* stereo frames per DSP frame (4.888 ms) */
#define MCPPROBE_SND_HDR_BYTES 64u
#define MCPPROBE_SND_PAYLOAD_MAX 65456u   /* bytes of a full chunk: 2 s mono, 1 s stereo, 0.5 s full */
#define MCPPROBE_SND_CHUNK_MAX (MCPPROBE_SND_HDR_BYTES + MCPPROBE_SND_PAYLOAD_MAX) /* 65,520 */
#define MCPPROBE_SND_ANSWER_BYTES 28u
#define MCPPROBE_SND_QUIET_MS 250u        /* no frame for this long: ndsp stopped / a part chunk closes */
#define MCPPROBE_SND_STOP_MS 40u          /* a still offset this long (two drain periods) is an ndsp stop, bit 2 (m2) */
#define MCPPROBE_SND_SEEN_MS 50u          /* snd_state bit 1 */
#define MCPPROBE_SND_KEEP_MIN 4u
#define MCPPROBE_SND_KEEP_MAX 64u

/* chunk flags (header 0x0C) */
#define MCPPROBE_SNDF_LAST 0x01u    /* bit 0 last chunk */
#define MCPPROBE_SNDF_OVERRUN 0x02u /* bit 1 ring overrun before it (drop 1) */
#define MCPPROBE_SNDF_STOPPED 0x04u /* bit 2 ndsp stopped before it */
#define MCPPROBE_SNDF_SUSPEND 0x08u /* bit 3 suspended or asleep before it */
#define MCPPROBE_SNDF_SDDROP 0x10u  /* bit 4 SD-stall drop before it (drop 2) */
#define MCPPROBE_SNDF_EXITING 0x20u /* bit 5 the app is exiting */
#define MCPPROBE_SNDF_EARLY 0x40u   /* bit 6 closed early (no frame for 250 ms) */
#define MCPPROBE_SNDF_BREAK (MCPPROBE_SNDF_OVERRUN | MCPPROBE_SNDF_STOPPED | MCPPROBE_SNDF_SUSPEND | MCPPROBE_SNDF_SDDROP) /* bits 1-4: a new segment */

enum { MCPPROBE_SND_MONO = 0, MCPPROBE_SND_STEREO = 1, MCPPROBE_SND_FULL = 2 };
/* the answer's status word */
enum { MCPPROBE_SND_ST_STARTED = 0, MCPPROBE_SND_ST_UNSUPPORTED = 1, MCPPROBE_SND_ST_STOPPED = 2, MCPPROBE_SND_ST_REPLACED = 3 };
/* snd_state (counters 0x548) */
#define MCPPROBE_SND_S_COMPILED 1u
#define MCPPROBE_SND_S_SEEN 2u
#define MCPPROBE_SND_S_RUNNING 4u

/* ---- pure functions ---- */

/* The advance (3.2, M1). The drain never reads libctru's frame count: it gives the ring's writer `offset` (frames, 0 to ring-1), the
   system tick and whether the app is suspended or asleep at this wake. */
typedef struct {
	uint32_t ring;        /* ring length in frames, a multiple of 160 */
	uint32_t hz;          /* ticks per second */
	uint32_t last_off;
	uint64_t w_abs, r_abs; /* frames the writer has written / the reader has taken, since the baseline (laps included) */
	uint64_t last_tick, moved_tick;
	uint32_t still_susp;  /* the app was suspended at some wake while offset stood still */
	uint32_t still_seen;  /* offset stood still at some wake since it last moved */
	uint32_t based;
} mcpprobe_snd_adv;

typedef struct {
	uint32_t start1, count1, start2, count2; /* ring frame indexes of the readable span, in up to two pieces */
	uint64_t first_abs;   /* absolute index of the first frame of the span */
	uint64_t lost;        /* frames lost to a ring overrun at this wake (drop 1) */
	uint32_t flags;       /* bits 1 to 3 to carry on the next chunk that has frames */
	uint32_t quiet;       /* offset has not moved for 250 ms */
	uint32_t moved;       /* offset moved at this wake */
	uint64_t w_abs;       /* the writer's absolute count after this wake */
} mcpprobe_snd_adv_out;

void mcpprobe_snd_adv_init(mcpprobe_snd_adv *a, uint32_t ring_frames, uint32_t tick_hz);
void mcpprobe_snd_adv_base(mcpprobe_snd_adv *a, uint32_t offset, uint64_t tick);
void mcpprobe_snd_advance(mcpprobe_snd_adv *a, uint32_t offset, uint64_t tick, int suspended, mcpprobe_snd_adv_out *out);

/* The 2:1 half-band FIR (7 taps, Q15): the ring of 7 history samples of one channel, push, and an output sample every second input. */
typedef struct {
	int32_t h[7];
	uint32_t phase;
} mcpprobe_snd_fir;
void mcpprobe_snd_fir_reset(mcpprobe_snd_fir *f);
/* push one input sample; returns 1 and sets *out when this input completes an output sample */
int mcpprobe_snd_fir_push(mcpprobe_snd_fir *f, int32_t x, int16_t *out);

typedef struct {
	uint32_t n, flags, rate, channels, frames, gap_frames_before;
	uint64_t first_frame, first_tick;
	uint32_t dry, dropped;
} mcpprobe_snd_hdr;
/* Pack the 64-byte chunk header; the payload CRC and the header CRC are computed here. */
void mcpprobe_snd_hdr_pack(uint8_t out[MCPPROBE_SND_HDR_BYTES], const mcpprobe_snd_hdr *h, const uint8_t *payload, uint32_t payload_bytes);
/* Parse and check a chunk's header (magic, version, sizes, both CRCs). 0 = fine, else a negative code. */
int mcpprobe_snd_hdr_check(const uint8_t *file, uint32_t bytes, mcpprobe_snd_hdr *h);

typedef struct {
	uint32_t status, rate;
	uint16_t channels;
	uint32_t chunk_frames, keep;
	uint64_t start_tick;
} mcpprobe_snd_answer;
void mcpprobe_snd_answer_pack(uint8_t out[MCPPROBE_SND_ANSWER_BYTES], const mcpprobe_snd_answer *a);
/* mode -> rate, channels, frames of a full chunk */
void mcpprobe_snd_mode_params(uint32_t mode, uint32_t *rate, uint32_t *channels, uint32_t *chunk_frames);

/* The chunk file names: snd-<s>-<q>-<n>.bin (.tmp while written), 8 lower-case hex digits each (34 characters). */
#define MCPPROBE_SND_NAME_LEN 34u
int mcpprobe_snd_name_format(char *out, size_t cap, uint32_t s, uint32_t q, uint32_t n, int tmp);
/* 1 and the fields when `name` is exactly such a name (a .bin or a .tmp); anything else 0 */
int mcpprobe_snd_name_parse(const char *name, uint32_t *s, uint32_t *q, uint32_t *n, int *tmp);

/* ---- the drain's state ---- */

enum { MCPPROBE_SB_FREE = 0, MCPPROBE_SB_FILLING = 1, MCPPROBE_SB_READY = 2, MCPPROBE_SB_WRITING = 3 };
typedef struct {
	uint32_t state; /* the only word the two threads share: the drain sets FREE->FILLING->READY, the probe thread READY->WRITING->FREE */
	uint32_t len;   /* bytes in data (header + payload) */
	uint32_t session, seq, n;
	uint8_t *data;  /* MCPPROBE_SND_CHUNK_MAX bytes */
} mcpprobe_snd_buf;

typedef struct mcpprobe_snd {
	/* set once by init */
	const int16_t *ring;  /* interleaved L,R stereo frames, ring_frames of them (the DSP writes it); NULL = unsupported */
	uint32_t ring_frames, tick_hz, keep;
	mcpprobe_snd_buf buf[2];

	/* the request (written by the probe thread, then req_gen; read by the drain) */
	uint32_t req_session, req_seq, req_seconds, req_mode, req_gen;
	uint64_t req_start_tick;
	uint32_t seen_gen;

	/* the capture (drain thread only) */
	uint32_t running, based, session, seq, mode, rate, channels, chunk_cap;
	uint64_t start_tick, end_tick;
	uint32_t n_next;
	mcpprobe_snd_adv adv;
	int cur;               /* the buffer being filled, or -1 */
	uint32_t cur_frames, cur_flags, cur_gap;
	uint64_t cur_first_frame, cur_first_tick;
	uint32_t pend_flags, gap_pending, drop_acc;
	mcpprobe_snd_fir fir[2];
	uint32_t ptr_set;      /* 1 while the ctr layer has the capture pointer registered */
	uint64_t ptr_cleared;  /* the tick it was cleared */
	uint32_t dry, dropped; /* the last values the drain was given (chunk header fields 0x30, 0x34) */

	/* the counters (0x548..), written with MP_ST by the drain thread, read by the publisher */
	uint32_t c_state, c_written, c_dropped, c_overruns, c_stops, c_seq_next;
	uint64_t c_frames;

	/* the probe thread's keep-window work */
	uint32_t newest_s, newest_q, newest_n, have_newest;
	uint32_t sd_lost; /* ring frames of chunks the card refused (m3), added here by the probe thread, taken by the drain at its next wake */
	char sweep_names[6][MCPPROBE_SND_NAME_LEN + 1u]; /* the names one keep-window pass will delete */
	uint32_t sweep_n;
} mcpprobe_snd;

/* NULL ring or buffers: the tap is unsupported (cmd 13 answers status 1). */
void mcpprobe_snd_init(mcpprobe_snd *s, const int16_t *ring, uint32_t ring_frames, uint8_t *buf0, uint8_t *buf1, uint32_t keep, uint32_t tick_hz);
int mcpprobe_snd_supported(const mcpprobe_snd *s);

/* Probe thread: take cmd 13 in two steps, like the other commands: plan the answer (no side effect), then, once the answer file is
   renamed, submit the request to the drain. `arg` is the request's argument (already range-checked by the wire parser). */
void mcpprobe_snd_plan(const mcpprobe_snd *s, uint32_t arg, uint64_t tick, mcpprobe_snd_answer *ans);
void mcpprobe_snd_submit(mcpprobe_snd *s, uint32_t session, uint32_t seq, uint32_t arg, uint64_t tick);

/* Drain thread. `offset` is the ring writer's offset; `dry` and `dropped` go into the headers. Never waits, never locks. */
void mcpprobe_snd_drain(mcpprobe_snd *s, uint32_t offset, uint64_t tick, int suspended, uint32_t dry, uint32_t dropped);
/* Drain thread (mcpprobe_exit): end a running capture now with bits 0 and 5. */
void mcpprobe_snd_end(mcpprobe_snd *s, uint64_t tick);
/* 1 while the ctr layer must keep the capture pointer registered (a capture runs); the drain re-stores it at every wake. */
int mcpprobe_snd_ptr_wanted(const mcpprobe_snd *s);
/* The ctr layer calls these around clearing the pointer: `offset` and `nsamples` may be zeroed only in the NULL state, and
   only after two DSP frames have passed since it was cleared (m8). */
void mcpprobe_snd_ptr_set(mcpprobe_snd *s, int on, uint64_t tick);
int mcpprobe_snd_reset_ok(const mcpprobe_snd *s, uint64_t tick);

#endif
