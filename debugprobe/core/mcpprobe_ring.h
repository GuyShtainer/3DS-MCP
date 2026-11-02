/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the log ring (plan v3 4.5) - writer with one TryLock, lock-free reader with a guard band. */
#ifndef MCPPROBE_RING_H
#define MCPPROBE_RING_H

#include <stdint.h>

#include "mcpprobe_abi.h"

/* The writer lock. try_lock returns 1 when it took the lock, 0 when it did not (the caller never waits). The ctr
   layer must invert LightLock_TryLock, which returns 0 on SUCCESS. */
typedef struct {
	void *ctx;
	int (*try_lock)(void *ctx);
	void (*unlock)(void *ctx);
} mcpprobe_lock_ops;

/* size: a power of two. data[size] follows the header in memory. */
void mcpprobe_ring_init(mcpprobe_ring_hdr *r, uint32_t size);

/* Appends "<ms> <text>\n" (at most MCPPROBE_MAX_LINE bytes, printable ASCII; other bytes become '?').
   The line is formatted on the stack before the lock; the critical section is a copy. Returns 0 written,
   -1 dropped (lock busy; counted in `dropped`, never waits). */
int mcpprobe_ring_log(mcpprobe_ring_hdr *r, const mcpprobe_lock_ops *lk, uint32_t ms, const char *text);

typedef struct {
	uint32_t from, to; /* absolute byte positions of the returned bytes: [from, to) */
	uint32_t lines, dropped;
	uint32_t bytes;    /* to - from */
} mcpprobe_ring_win;

/* The ring rule (plan 3.5): read head (h1), copy the data, read head (h2); keep only
   [h2 - size + MAX_LINE, h1) - a writer holding the lock may be writing up to one line past h2 - and drop a partial
   first line. All positions are mod 2^32 (modular differences). One limit remains: `head` counts from 0, so a reader
   cannot tell a head just past the 4 GiB wrap from a young ring; for the first window after the wrap the window may be
   shorter than the ring and its first line may be partial. out needs room for size - MAX_LINE bytes. `between` (tests only) runs after each piece is copied.
   Returns the number of bytes in out; *w says which log bytes they are. */
uint32_t mcpprobe_ring_snapshot(const mcpprobe_ring_hdr *r, uint8_t *out, mcpprobe_ring_win *w,
                                void (*between)(void *ctx), void *between_ctx);

#endif
