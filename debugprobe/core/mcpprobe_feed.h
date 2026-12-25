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

typedef struct mcpprobe_feed {
	uint8_t *buf;       /* the file: buf_bytes - 1 of it at most; one byte more so that a long file is seen as long */
	uint32_t buf_bytes;
	uint32_t off;       /* set by mcpprobe_feed_exit: nothing is loaded or faked any more */
	uint32_t state;     /* MCPPROBE_FEED_OFF, _LOADING or _ARMED */
	uint32_t rate;      /* of the loaded file */
	uint32_t nsamples;  /* of the loaded file; 0: nothing loaded */
} mcpprobe_feed;

/* Disarms and forgets the file. */
void mcpprobe_feed_reset(mcpprobe_feed *f, uint8_t *buf, uint32_t buf_bytes);
/* 0 or MCPPROBE_OVR_E_SIZE, _MAGIC or _CRC: `len` bytes were read of a file said to be `want_len` long */
int mcpprobe_feed_check(const uint8_t *file, uint32_t len, uint32_t want_len, uint32_t kind);
/* the largest file the buffer takes */
uint32_t mcpprobe_feed_cap(const mcpprobe_feed *f);
/* before the buffer is overwritten: the feed is not armed from here on */
void mcpprobe_feed_load_begin(mcpprobe_feed *f);
/* after the check: len != 0 keeps the loaded file (still unarmed), 0 drops it */
void mcpprobe_feed_load_end(mcpprobe_feed *f, uint32_t len);
/* 1: the loaded file is now what the app records */
int mcpprobe_feed_arm(mcpprobe_feed *f);
void mcpprobe_feed_clear(mcpprobe_feed *f);
void mcpprobe_feed_exit(mcpprobe_feed *f);
/* the MCPPROBE_FEED_M_* bits in force now */
uint32_t mcpprobe_feed_mask(const mcpprobe_feed *f);

#endif
