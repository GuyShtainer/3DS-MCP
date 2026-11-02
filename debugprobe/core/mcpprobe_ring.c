/* SPDX-License-Identifier: GPL-3.0-or-later */
#include "mcpprobe_ring.h"

#include <string.h>

#include "mcpprobe_port.h"

static uint8_t *ring_data(mcpprobe_ring_hdr *r)
{
	return (uint8_t *)(r + 1);
}
static const uint8_t *ring_data_c(const mcpprobe_ring_hdr *r)
{
	return (const uint8_t *)(r + 1);
}

void mcpprobe_ring_init(mcpprobe_ring_hdr *r, uint32_t size)
{
	r->head = 0;
	r->size = size;
	r->lines = 0;
	r->dropped = 0;
	memset(ring_data(r), 0, size);
}

static uint32_t put_dec(char *p, uint32_t v)
{
	char tmp[10];
	uint32_t n = 0, i;
	do {
		tmp[n++] = (char)('0' + v % 10u);
		v /= 10u;
	} while (v != 0);
	for (i = 0; i < n; i++) {
		p[i] = tmp[n - 1 - i];
	}
	return n;
}

int mcpprobe_ring_log(mcpprobe_ring_hdr *r, const mcpprobe_lock_ops *lk, uint32_t ms, const char *text)
{
	char line[MCPPROBE_MAX_LINE];
	uint32_t n, head, size, mask, first;
	uint8_t *data;

	/* format before the lock */
	n = put_dec(line, ms);
	line[n++] = ' ';
	while (*text != '\0' && n < MCPPROBE_MAX_LINE - 1u) {
		unsigned char c = (unsigned char)*text++;
		line[n++] = (c >= 0x20 && c < 0x7F) ? (char)c : '?';
	}
	line[n++] = '\n';

	if (!lk->try_lock(lk->ctx)) {
		MP_ADD(&r->dropped, 1u);
		return -1;
	}
	size = r->size;
	mask = size - 1u;
	data = ring_data(r);
	head = MP_LD(&r->head);
	first = size - (head & mask);
	if (first > n) {
		first = n;
	}
	memcpy(data + (head & mask), line, first);
	if (first < n) {
		memcpy(data, line + first, n - first);
	}
	MP_ST_REL(&r->head, head + n); /* the bytes are in place before head moves */
	MP_ST(&r->lines, r->lines + 1u);
	lk->unlock(lk->ctx);
	return 0;
}

uint32_t mcpprobe_ring_snapshot(const mcpprobe_ring_hdr *r, uint8_t *out, mcpprobe_ring_win *w,
                                void (*between)(void *ctx), void *between_ctx)
{
	uint32_t size = r->size, mask = size - 1u, maxwin = size - MCPPROBE_MAX_LINE;
	uint32_t h1, h2, lo1, avail, start, delta, i, p, first;
	int32_t shift;
	const uint8_t *data = ring_data_c(r);

	/* All positions are mod 2^32 (head wraps after 4 GiB of log), so every difference below is a modular subtraction
	   and every ordering a signed test of one. The only ambiguity left is a head just past the wrap (see mcpprobe_ring.h). */
	h1 = MP_LD_ACQ(&r->head);
	avail = (h1 > maxwin) ? maxwin : h1;
	lo1 = h1 - avail;
	p = lo1 & mask;
	first = size - p;
	if (first > avail) {
		first = avail;
	}
	memcpy(out, data + p, first);
	if (between != NULL) {
		between(between_ctx);
	}
	if (first < avail) {
		memcpy(out + first, data, avail - first);
		if (between != NULL) {
			between(between_ctx);
		}
	}
	/* The data loads above must complete before h2 is read (the classic seqlock reader); an acquire load orders only
	   what comes AFTER it, and ARM may reorder load-load. */
	__atomic_thread_fence(__ATOMIC_ACQUIRE);
	h2 = MP_LD_ACQ(&r->head);
	w->lines = MP_LD(&r->lines);
	w->dropped = MP_LD(&r->dropped);

	/* keep only [h2 - maxwin, h1): how far has the writer's guard band eaten into the window we copied? */
	delta = h2 - h1;
	shift = (int32_t)(delta - (maxwin - avail));
	start = lo1;
	if (shift > 0) {
		start = ((uint32_t)shift >= avail) ? h1 : lo1 + (uint32_t)shift;
	}
	if (start != 0u && start != h1) {
		/* a partial first line: drop up to and including the first newline */
		for (i = start - lo1; i < avail; i++) {
			if (out[i] == '\n') {
				start = lo1 + i + 1u;
				break;
			}
		}
		if (i == avail) {
			start = h1; /* no newline at all: nothing whole in the window */
		}
	}
	w->from = start;
	w->to = h1;
	w->bytes = h1 - start;
	if (start != lo1) {
		memmove(out, out + (start - lo1), w->bytes);
	}
	return w->bytes;
}
