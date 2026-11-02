/* SPDX-License-Identifier: GPL-3.0-or-later */
/* The log ring (4.5): writer with one TryLock, the ring rule with a guard band for readers (3.5). */
#include "rig.h"

#include "../core/mcpprobe_ring.h"

typedef struct {
	int locked, fail;
	int tries, fails;
} tlock;

static int tl_try(void *c)
{
	tlock *l = (tlock *)c;
	l->tries++;
	if (l->locked || l->fail) {
		l->fails++;
		return 0;
	}
	l->locked = 1;
	return 1;
}
static void tl_unlock(void *c)
{
	((tlock *)c)->locked = 0;
}

#define RSIZE 4096u

typedef struct {
	mcpprobe_ring_hdr *r;
	mcpprobe_lock_ops lk;
	tlock l;
	char *ref; /* every committed byte, in order */
	uint32_t ref_n;
	uint32_t ms;
} ringrig;

static ringrig *rr_new(uint32_t size)
{
	ringrig *x = calloc(1, sizeof *x);
	x->r = calloc(1, sizeof(mcpprobe_ring_hdr) + size);
	mcpprobe_ring_init(x->r, size);
	x->lk.ctx = &x->l;
	x->lk.try_lock = tl_try;
	x->lk.unlock = tl_unlock;
	x->ref = calloc(1, 8u << 20);
	return x;
}
static void rr_free(ringrig *x)
{
	free(x->r);
	free(x->ref);
	free(x);
}

/* write a line and record what the ring must now contain */
static int rr_log(ringrig *x, const char *text)
{
	char exp_line[MCPPROBE_MAX_LINE + 8];
	int n = snprintf(exp_line, sizeof exp_line, "%u ", x->ms), i;
	int rc;
	for (i = 0; text[i] != '\0' && n < (int)MCPPROBE_MAX_LINE - 1; i++) {
		unsigned char ch = (unsigned char)text[i];
		exp_line[n++] = (ch >= 0x20 && ch < 0x7F) ? (char)ch : '?';
	}
	exp_line[n++] = '\n';
	rc = mcpprobe_ring_log(x->r, &x->lk, x->ms, text);
	if (rc == 0) {
		memcpy(x->ref + x->ref_n, exp_line, (size_t)n);
		x->ref_n += (uint32_t)n;
	}
	x->ms++;
	return rc;
}

static void test_ring_writer(void)
{
	ringrig *x = rr_new(RSIZE);
	uint8_t out[RSIZE];
	mcpprobe_ring_win w;
	uint32_t n;
	char longtext[400];
	int i;

	n = mcpprobe_ring_snapshot(x->r, out, &w, NULL, NULL);
	CHECK_EQ(n, 0);
	CHECK_EQ(w.from, 0);
	CHECK_EQ(w.to, 0);
	CHECK_EQ(rr_log(x, "hello"), 0);
	x->ms = 123456;
	CHECK_EQ(rr_log(x, "tab\there\nnewline \x7f\xc3\xa9 end"), 0); /* non-printable bytes become '?' */
	for (i = 0; i < 399; i++) {
		longtext[i] = (char)('a' + i % 26);
	}
	longtext[399] = '\0';
	CHECK_EQ(rr_log(x, longtext), 0); /* truncated: at most 160 bytes incl. the newline */
	n = mcpprobe_ring_snapshot(x->r, out, &w, NULL, NULL);
	CHECK_EQ(w.from, 0);
	CHECK_EQ(n, x->ref_n);
	CHECK(memcmp(out, x->ref, n) == 0);
	CHECK_EQ(w.lines, 3);
	CHECK_EQ(w.dropped, 0);
	CHECK(strstr((char *)out, "123456 tab?here?newline ??? end\n") != NULL || strstr((char *)out, "123456 tab?here?newline ?? end\n") != NULL);
	{
		/* the last line is exactly MAX_LINE bytes with its newline */
		uint32_t i2 = n - 1, len = 1;
		while (i2 > 0 && out[i2 - 1] != '\n') {
			i2--;
			len++;
		}
		CHECK_EQ(len, MCPPROBE_MAX_LINE);
	}
	/* a busy lock drops the line at once, counts it, and does not move the ring */
	x->l.fail = 1;
	{
		uint32_t head = x->r->head;
		CHECK_EQ(rr_log(x, "dropped"), -1);
		CHECK_EQ(x->r->head, head);
		CHECK_EQ(x->r->dropped, 1);
		CHECK_EQ(x->l.tries, 4);
	}
	x->l.fail = 0;
	CHECK_EQ(rr_log(x, "after"), 0);
	CHECK_EQ(x->l.locked, 0); /* the lock is released */
	n = mcpprobe_ring_snapshot(x->r, out, &w, NULL, NULL);
	CHECK_EQ(w.dropped, 1);
	CHECK_EQ(w.lines, 4);
	rr_free(x);
}

static void test_ring_wrap_window(void)
{
	ringrig *x = rr_new(RSIZE);
	uint8_t out[RSIZE];
	mcpprobe_ring_win w;
	uint32_t n, i;
	for (i = 0; i < 400; i++) {
		char t[60];
		snprintf(t, sizeof t, "line %u with some padding to fill the ring faster", i);
		rr_log(x, t);
	}
	CHECK(x->ref_n > RSIZE * 3);
	n = mcpprobe_ring_snapshot(x->r, out, &w, NULL, NULL);
	CHECK(n > 0 && n <= RSIZE - MCPPROBE_MAX_LINE);
	CHECK_EQ(w.to, x->ref_n);
	CHECK_EQ(w.to - w.from, n);
	CHECK(memcmp(out, x->ref + w.from, n) == 0); /* a contiguous suffix of the log */
	CHECK(w.from == 0 || x->ref[w.from - 1] == '\n'); /* starts on a line boundary */
	CHECK(out[n - 1] == '\n');
	CHECK(w.from >= w.to - (RSIZE - MCPPROBE_MAX_LINE));
	CHECK(w.to - w.from > RSIZE - MCPPROBE_MAX_LINE - 2 * MCPPROBE_MAX_LINE); /* not needlessly short */
	rr_free(x);
}

/* a "concurrent" writer, simulated: lines committed between the reader's pieces, and a line half-written beyond head */
static ringrig *g_rr;
static uint32_t g_rng;
static uint32_t rnd(void)
{
	g_rng ^= g_rng << 13;
	g_rng ^= g_rng >> 17;
	g_rng ^= g_rng << 5;
	return g_rng;
}
static void writer_between(void *ctx)
{
	ringrig *x = (ringrig *)ctx;
	uint32_t k = rnd() % 6, i, size = x->r->size, head = x->r->head;
	uint8_t *data = (uint8_t *)(x->r + 1);
	for (i = 0; i < k; i++) {
		char t[120];
		uint32_t len = rnd() % 100;
		memset(t, 'a' + (int)(rnd() % 26), len);
		t[len] = '\0';
		rr_log(x, t);
	}
	/* a writer holding the lock has copied part of the next line over the oldest bytes but not advanced head yet */
	head = x->r->head;
	{
		uint32_t junk = rnd() % MCPPROBE_MAX_LINE;
		for (i = 0; i < junk; i++) {
			data[(head + i) & (size - 1u)] = (uint8_t)'#';
		}
	}
}

static void test_ring_reader_rule_guard_band(void)
{
	int iter;
	g_rng = 0x2545F491u;
	for (iter = 0; iter < 3000; iter++) {
		ringrig *x = rr_new(RSIZE);
		uint8_t out[RSIZE];
		mcpprobe_ring_win w;
		uint32_t n, pre = rnd() % 200, i;
		g_rr = x;
		for (i = 0; i < pre; i++) {
			char t[120];
			uint32_t len = rnd() % 110;
			memset(t, 'A' + (int)(rnd() % 26), len);
			t[len] = '\0';
			rr_log(x, t);
		}
		{
			uint32_t h1 = x->r->head;
			n = mcpprobe_ring_snapshot(x->r, out, &w, writer_between, x);
			CHECK_EQ(w.to, h1); /* the window ends at the head the reader first saw */
		}
		CHECK_EQ(w.to - w.from, n);
		CHECK(n <= RSIZE - MCPPROBE_MAX_LINE);
		/* whatever the writer did meanwhile, the bytes are exactly the committed log: no torn or junk byte */
		if (memcmp(out, x->ref + w.from, n) != 0) {
			CHECK(0 && "reader returned bytes that differ from the committed log");
			rr_free(x);
			break;
		}
		CHECK(w.from == 0 || x->ref[w.from - 1] == '\n');
		CHECK(n == 0 || out[n - 1] == '\n');
		rr_free(x);
	}
}

/* m6: head counts mod 2^32. A writer that carries head across the wrap while the reader copies must still be seen:
   the guard band is computed modularly, so no byte the writer may be overwriting reaches the answer. (One limit is
   documented in mcpprobe_ring.h: a head just past the wrap looks like a young ring.) */
static void test_ring_head_wraps_2_32(void)
{
	int iter, crossed = 0;
	g_rng = 0x1B873593u;
	for (iter = 0; iter < 3000; iter++) {
		ringrig *x = rr_new(RSIZE);
		uint8_t out[RSIZE];
		mcpprobe_ring_win w;
		uint32_t n, base = 0xFFFFE000u + rnd() % 0x1000u, target = 0xFFFFFE40u + rnd() % 0xA0u; /* a line is at most 160 bytes: head stops short of 2^32 */
		g_rr = x;
		x->r->head = base; /* absolute position of the first byte; data[] is zero */
		while (x->r->head < target) { /* bytes written so far: head - base; head has not wrapped yet */
			char t[120];
			uint32_t len = rnd() % 110;
			memset(t, 'A' + (int)(rnd() % 26), len);
			t[len] = '\0';
			rr_log(x, t);
		}
		{
			uint32_t h1 = x->r->head;
			n = mcpprobe_ring_snapshot(x->r, out, &w, writer_between, x);
			CHECK_EQ(w.to, h1);
			if (x->r->head < h1) {
				crossed++; /* the writer carried head across 2^32 during the snapshot */
			}
		}
		CHECK_EQ(w.to - w.from, n);
		CHECK(n <= RSIZE - MCPPROBE_MAX_LINE);
		if (memcmp(out, x->ref + (uint32_t)(w.from - base), n) != 0) {
			CHECK(0 && "reader returned bytes that differ from the committed log across the 2^32 wrap");
			rr_free(x);
			break;
		}
		CHECK(w.from == base || x->ref[(uint32_t)(w.from - base) - 1] == '\n');
		CHECK(n == 0 || out[n - 1] == '\n');
		rr_free(x);
	}
	CHECK(crossed > 100); /* the cases did cross the wrap while the reader copied */
}

void run_ring(void)
{
	RUN(test_ring_writer);
	RUN(test_ring_wrap_window);
	RUN(test_ring_reader_rule_guard_band);
	RUN(test_ring_head_wraps_2_32);
}
