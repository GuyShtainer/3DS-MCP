/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the ABI 1.6 microphone feed, the pure part (cmd 15). Pure C11 + <stdint.h>: no libctru header. The
   libctru side (../ctr/mcpprobe_feed_ctr.c) holds the -Wl,--wrap functions and fills the port below.

   A file from the server (header + signed 16-bit mono samples) is what the app's microphone records: nothing is read
   from the room while it is armed.

   Threads: the probe thread loads, arms and clears (cmd 15, cmd 7). The pump runs on whichever app thread calls frame end
   or asks for the offset, and only under a try-lock. */
#ifndef MCPPROBE_FEED_H
#define MCPPROBE_FEED_H

#include <stdint.h>

/* cmd 15's argument word: bits 30-31 the kind, bits 0-29 the file's size in bytes */
#define MCPPROBE_FEED_KIND_SHIFT 30
#define MCPPROBE_FEED_SIZE_MASK 0x3FFFFFFFu
enum { MCPPROBE_FEED_MIC = 1, MCPPROBE_FEED_CAM = 2 /* no camera feed in this version: answered unsupported */ };

/* the file's 32-byte header: "MCPF", version, kind, rate in Hz, data bytes, CRC-32 of the data, 8 zero bytes */
#define MCPPROBE_FEED_HDR_BYTES 32u
#define MCPPROBE_FEED_VERSION 1u
#define MCPPROBE_FEED_RATE_MIN 8000u
#define MCPPROBE_FEED_RATE_MAX 48000u

/* the bit an armed microphone feed adds to ovr_mask (cmd 6 keeps refusing it: it is not in MCPPROBE_OVR_M_ALL) */
#define MCPPROBE_FEED_M_MIC 0x400u

/* state */
enum { MCPPROBE_FEED_OFF = 0, MCPPROBE_FEED_LOADING = 1, MCPPROBE_FEED_ARMED = 2 };

/* libctru's MICU_Encoding and MICU_SampleRate numbers */
enum { MCPPROBE_MIC_PCM8 = 0, MCPPROBE_MIC_PCM16 = 1, MCPPROBE_MIC_PCM8_SIGNED = 2, MCPPROBE_MIC_PCM16_SIGNED = 3 };
#define MCPPROBE_MIC_RATES 4u /* 32728, 16364, 10909 and 8182 Hz */

/* the arguments of MICU_StartSampling, as the app gave them (the rate follows MICU_AdjustSampling) */
typedef struct {
	uint32_t encoding, rate, offset, size, loop;
} mcpprobe_mic_args;

/* what the pump and the app side call; every member but wait is required */
typedef struct {
	void *ctx;
	uint32_t tick_hz;
	uint64_t (*ticks)(void *ctx);
	void (*wait)(void *ctx);                                        /* about 1 ms, for a lock that is taken */
	void (*flush)(void *ctx, const void *p, uint32_t len);          /* the app reads what was written */
	int32_t (*real_start)(void *ctx, const mcpprobe_mic_args *a);   /* the real device */
	int32_t (*real_stop)(void *ctx);
} mcpprobe_feed_port;

typedef struct mcpprobe_feed {
	uint8_t *buf;       /* the file: buf_bytes - 1 of it at most; one byte more so that a long file is seen as long */
	uint32_t buf_bytes;
	uint32_t off;       /* set by mcpprobe_feed_exit: nothing is loaded or faked any more */
	uint32_t state;     /* MCPPROBE_FEED_OFF, _LOADING or _ARMED */
	uint32_t rate;      /* of the loaded file */
	uint32_t nsamples;  /* of the loaded file; 0: nothing loaded */
	uint32_t gen;       /* bumped by every arm: the pump starts the new file from its first sample */
	uint32_t lock;      /* held by whoever touches the fields below */
	const mcpprobe_feed_port *port; /* NULL: nothing is pumped */
	/* the app side, kept across mcpprobe_feed_reset: an app may open its microphone before the probe starts */
	uint8_t *app_buf; /* the buffer it gave micInit, and its size */
	uint32_t app_bytes;
	mcpprobe_mic_args args;
	uint32_t sampling;  /* the app started it, and neither stopped it nor did a one-shot run out */
	uint32_t faking;    /* what the app is told comes from here: the real device is not sampling */
	uint32_t seen_gen;
	uint32_t done;      /* samples written since t0 */
	uint32_t ring0;     /* samples written before t0 since sampling started: the place in the app's buffer */
	uint32_t src0;      /* the file sample that plays at t0 */
	uint64_t t0;
	uint32_t faked;     /* sampling was faked at least once */
	uint32_t noted;     /* and the core logged what that leaves out */
} mcpprobe_feed;

/* Disarms and forgets the file. */
void mcpprobe_feed_reset(mcpprobe_feed *f, uint8_t *buf, uint32_t buf_bytes);
/* 0 or MCPPROBE_OVR_E_SIZE, _MAGIC or _CRC: `len` bytes were read of a file said to be `want_len` long */
int mcpprobe_feed_check(const uint8_t *file, uint32_t len, uint32_t want_len, uint32_t kind);
/* the largest file the buffer takes */
uint32_t mcpprobe_feed_cap(const mcpprobe_feed *f);
/* Before the buffer is overwritten: the feed is not armed from here on. 1: no pump is running any more; 0: one still is
   after about 100 waits, and the buffer must not be touched. */
int mcpprobe_feed_load_begin(mcpprobe_feed *f);
/* after the check: len != 0 keeps the loaded file (still unarmed), 0 drops it */
void mcpprobe_feed_load_end(mcpprobe_feed *f, uint32_t len);
/* 1: the loaded file is now what the app records */
int mcpprobe_feed_arm(mcpprobe_feed *f);
void mcpprobe_feed_clear(mcpprobe_feed *f);
void mcpprobe_feed_exit(mcpprobe_feed *f);
/* the MCPPROBE_FEED_M_* bits in force now */
uint32_t mcpprobe_feed_mask(const mcpprobe_feed *f);

/* Writes the samples due by now. Runs only when it gets the lock at once. A feed armed while the real device samples stops
   it first; a cleared one starts it again with the app's arguments. */
void mcpprobe_feed_pump(mcpprobe_feed *f);

/* app side */
void mcpprobe_feed_mic_buffer(mcpprobe_feed *f, uint8_t *buf, uint32_t bytes); /* after micInit; (NULL, 0) before micExit */
int32_t mcpprobe_feed_mic_start(mcpprobe_feed *f, const mcpprobe_mic_args *a);
int32_t mcpprobe_feed_mic_stop(mcpprobe_feed *f);
/* 1: the answer is *out, not the real device's */
int mcpprobe_feed_mic_sampling(mcpprobe_feed *f, int *out);
int mcpprobe_feed_mic_offset(mcpprobe_feed *f, uint32_t *out);
/* 1: taken (sampling is faked); 0: the real device takes it */
int mcpprobe_feed_mic_adjust(mcpprobe_feed *f, uint32_t rate);

#endif
