/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: init, clock, FS wrappers (busy / in_flight), publication, counters, frames, APT, tick. */
#include <string.h>

#include "mcpprobe_core_int.h"
#include "mcpprobe_crc.h"

typedef uint64_t mp_u64 __attribute__((may_alias, aligned(8)));

/* ---------------------------------------------------------------- layout */

int mcpprobe_layout_make(mcpprobe_layout *l, uint32_t log_size, uint32_t frame_cap)
{
	if (log_size < 4096u || log_size > 65536u || (log_size & (log_size - 1u)) != 0u || (frame_cap % 8u) != 0u) {
		return -1;
	}
	l->counters_off = MCPPROBE_HEADER_BYTES;
	l->pub_off = MCPPROBE_HEADER_BYTES + MCPPROBE_COUNTERS_BYTES;
	l->log_off = l->pub_off + MCPPROBE_PUB_BYTES;
	l->log_bytes = MCPPROBE_RING_HDR_BYTES + log_size;
	l->frame_off = frame_cap != 0u ? l->log_off + l->log_bytes : 0u;
	l->frame_bytes = frame_cap != 0u ? MCPPROBE_FRAME_HDR_BYTES + frame_cap : 0u;
	l->total_bytes = l->log_off + l->log_bytes + l->frame_bytes;
	l->log_size = log_size;
	l->frame_cap = frame_cap;
	return 0;
}

/* ---------------------------------------------------------------- clock */

uint32_t mcpprobe_ticks_to_ms(uint64_t t, uint32_t hz)
{
	return (uint32_t)((t / hz) * 1000u + ((t % hz) * 1000u) / hz);
}

uint32_t mcpprobe_ticks_to_us(uint64_t t, uint32_t hz)
{
	uint64_t us = (t / hz) * 1000000u + ((t % hz) * 1000000u) / hz;
	return us > 0xFFFFFFFFu ? 0xFFFFFFFFu : (uint32_t)us;
}

uint64_t mcpprobe_i_ticks(const mcpprobe_core *c)
{
	return c->p.plat.ticks(c->p.plat.ctx);
}

uint32_t mcpprobe_core_now_ms(const mcpprobe_core *c)
{
	return mcpprobe_ticks_to_ms(mcpprobe_i_ticks(c) - c->t0_ticks, c->p.tick_hz);
}

uint32_t mcpprobe_i_elapsed_us(const mcpprobe_core *c, uint64_t t0)
{
	return mcpprobe_ticks_to_us(mcpprobe_i_ticks(c) - t0, c->p.tick_hz);
}

void mcpprobe_i_max32(uint32_t *p, uint32_t v)
{
	uint32_t cur = MP_LD(p);
	while (v > cur && !__atomic_compare_exchange_n(p, &cur, v, 0, __ATOMIC_RELAXED, __ATOMIC_RELAXED)) {
	}
}

/* ---------------------------------------------------------------- FS wrappers (M1: busy never waits) */

int mcpprobe_i_suspended(const mcpprobe_core *c)
{
	return (MP_LD_ACQ(&c->susp) | MP_LD_ACQ(&c->sleep_f)) != 0u;
}

/* The order matters: the WAKE hook counts the wake first and clears susp / sleep_f with a release store, so a probe that
   sees them clear (acquire) also sees the count. */
int mcpprobe_i_halted(const mcpprobe_core *c)
{
	return mcpprobe_i_suspended(c) || MP_LD(&c->wake_events) != c->wake_seen || MP_LD(&c->stop) != 0u;
}

/* Publish in_flight, barrier, re-check busy; only then may the FS call start. It also refuses while the probe is
   suspended or asleep, with a wake not yet seen, or stopping (M2): every FS call obeys it structurally. The one place
   of the busy barrier; kept out of line so the disassembly gate finds it. */
__attribute__((noinline)) static int fs_enter(mcpprobe_core *c)
{
	MP_ST(&c->in_flight, 1u);
	MCPPROBE_DMB();
	PT(c, MCPPROBE_PT_FS_RECHECK);
	if (MP_LD(&c->busy) != 0u || mcpprobe_i_halted(c)) {
		MP_ST(&c->in_flight, 0u);
		return 0;
	}
	MP_ADD(&c->hdr->fs_calls, 1u);
	return 1;
}

static int fs_leave(mcpprobe_core *c, int is_chunk, uint64_t t0, int rc)
{
	uint32_t us = mcpprobe_i_elapsed_us(c, t0);
	MP_ST_REL(&c->in_flight, 0u);
	mcpprobe_i_max32(is_chunk ? &c->hdr->chunk_us_max : &c->hdr->op_us_max, us);
	if (rc != MCPPROBE_FS_OK && rc != MCPPROBE_FS_ENOENT) {
		MP_ADD(&c->hdr->poll_errors, 1u);
	}
	return rc;
}

#define FS_BEGIN                              \
	uint64_t t0_;                             \
	int rc_;                                  \
	if (!fs_enter(c)) {                       \
		return MCPPROBE_FS_SKIPPED;           \
	}                                         \
	t0_ = mcpprobe_i_ticks(c)

int mcpprobe_i_fs_mkdir(mcpprobe_core *c, const char *path)
{
	FS_BEGIN;
	rc_ = c->p.plat.fs_mkdir(c->p.plat.ctx, path);
	(void)fs_leave(c, 0, t0_, MCPPROBE_FS_OK); /* a create that fails because the folder exists is normal: not a poll error */
	return rc_;
}

int mcpprobe_i_fs_isdir(mcpprobe_core *c, const char *path)
{
	FS_BEGIN;
	rc_ = c->p.plat.fs_isdir(c->p.plat.ctx, path);
	(void)fs_leave(c, 0, t0_, rc_ == MCPPROBE_FS_ENOENT ? -3 : rc_); /* the folder must exist: a miss here is an error */
	return rc_;
}

int mcpprobe_i_fs_list(mcpprobe_core *c, const char *dir, mcpprobe_list_cb cb)
{
	FS_BEGIN;
	MP_ADD(&c->hdr->polls, 1u);
	rc_ = c->p.plat.fs_list(c->p.plat.ctx, dir, cb, c);
	return fs_leave(c, 0, t0_, rc_);
}

int mcpprobe_i_fs_read(mcpprobe_core *c, const char *path, uint8_t *buf, uint32_t cap, uint32_t *got)
{
	FS_BEGIN;
	*got = 0;
	rc_ = c->p.plat.fs_read(c->p.plat.ctx, path, buf, cap, got);
	return fs_leave(c, 0, t0_, rc_);
}

int mcpprobe_i_fs_open_w(mcpprobe_core *c, const char *path, int *handle)
{
	FS_BEGIN;
	rc_ = c->p.plat.fs_open_w(c->p.plat.ctx, path, handle);
	return fs_leave(c, 0, t0_, rc_);
}

int mcpprobe_i_fs_write(mcpprobe_core *c, int handle, uint32_t off, const void *data, uint32_t len)
{
	FS_BEGIN;
	rc_ = c->p.plat.fs_write(c->p.plat.ctx, handle, off, data, len);
	return fs_leave(c, 1, t0_, rc_);
}

int mcpprobe_i_fs_close(mcpprobe_core *c, int handle)
{
	FS_BEGIN;
	rc_ = c->p.plat.fs_close(c->p.plat.ctx, handle);
	return fs_leave(c, 0, t0_, rc_);
}

int mcpprobe_i_fs_rename(mcpprobe_core *c, const char *from, const char *to)
{
	FS_BEGIN;
	rc_ = c->p.plat.fs_rename(c->p.plat.ctx, from, to);
	return fs_leave(c, 0, t0_, rc_);
}

int mcpprobe_i_fs_delete(mcpprobe_core *c, const char *path)
{
	FS_BEGIN;
	rc_ = c->p.plat.fs_delete(c->p.plat.ctx, path);
	return fs_leave(c, 0, t0_, rc_);
}

int mcpprobe_i_fs_append(mcpprobe_core *c, const char *path, const void *data, uint32_t len)
{
	FS_BEGIN;
	rc_ = c->p.plat.fs_append(c->p.plat.ctx, path, data, len);
	return fs_leave(c, 1, t0_, rc_);
}

/* ---------------------------------------------------------------- boot fields */

static int put_str(char *buf, int cap, int n, const char *s)
{
	while (*s != '\0') {
		if (n + 1 >= cap) {
			return -1;
		}
		buf[n++] = *s++;
	}
	buf[n] = '\0';
	return n;
}

static int put_hex(char *buf, int cap, int n, uint32_t v, int prefix)
{
	static const char digits[] = "0123456789abcdef";
	char t[11];
	int i, k = 0;
	if (prefix) {
		t[k++] = '0';
		t[k++] = 'x';
	}
	for (i = 7; i >= 0; i--) {
		t[k++] = digits[(v >> (4 * i)) & 0xFu];
	}
	t[k] = '\0';
	return put_str(buf, cap, n, t);
}

static int put_dec(char *buf, int cap, int n, uint32_t v)
{
	char t[11];
	int i = 10;
	t[i] = '\0';
	do {
		t[--i] = (char)('0' + v % 10u);
		v /= 10u;
	} while (v != 0u);
	return put_str(buf, cap, n, t + i);
}

int mcpprobe_boot_text(char *buf, int cap, int with_build_id, const char *build_id, uint32_t build_id_addr,
                       uint32_t mailbox_addr, uint32_t nonce, uint32_t poll_ms, int with_blank)
{
	int n = 0;
	if (cap < 1) {
		return -1;
	}
	buf[0] = '\0';
#define STEP(expr)          \
	do {                    \
		n = (expr);         \
		if (n < 0) {        \
			return -1;      \
		}                   \
	} while (0)
	if (with_build_id) {
		STEP(put_str(buf, cap, n, "build_id="));
		STEP(put_str(buf, cap, n, build_id));
		STEP(put_str(buf, cap, n, "\n"));
	}
	STEP(put_str(buf, cap, n, "mcpprobe_build_id_addr="));
	STEP(put_hex(buf, cap, n, build_id_addr, 1));
	STEP(put_str(buf, cap, n, "\nmcpprobe_mailbox_addr="));
	STEP(put_hex(buf, cap, n, mailbox_addr, 1));
	STEP(put_str(buf, cap, n, "\nmcpprobe_abi="));
	STEP(put_dec(buf, cap, n, MCPPROBE_ABI_MAJOR));
	STEP(put_str(buf, cap, n, "."));
	STEP(put_dec(buf, cap, n, MCPPROBE_ABI_MINOR));
	STEP(put_str(buf, cap, n, "\nmcpprobe_nonce="));
	STEP(put_hex(buf, cap, n, nonce, 0));
	STEP(put_str(buf, cap, n, "\nmcpprobe_poll_ms="));
	STEP(put_dec(buf, cap, n, poll_ms));
	STEP(put_str(buf, cap, n, "\n"));
	if (with_blank) {
		STEP(put_str(buf, cap, n, "\n"));
	}
#undef STEP
	return n;
}

int mcpprobe_core_boot_fields(mcpprobe_core *c, char *buf, int cap)
{
	if (!c->ok) {
		return -1;
	}
	MP_ST_REL(&c->boot_fields_used, 1u);
	return mcpprobe_boot_text(buf, cap, 0, c->hdr->build_id, c->p.build_id_addr, c->p.mailbox_addr, c->hdr->boot_nonce,
	                          c->p.poll_ms, 0);
}

/* ---------------------------------------------------------------- init */

static uint32_t make_nonce(const char *build_id, uint32_t seed)
{
	uint32_t h = 2166136261u;
	int i;
	for (i = 0; i < 4; i++) {
		h = (h ^ ((seed >> (8 * i)) & 0xFFu)) * 16777619u;
	}
	while (*build_id != '\0') {
		h = (h ^ (uint8_t)*build_id++) * 16777619u;
	}
	h ^= h >> 15;
	h *= 2246822519u;
	h ^= h >> 13;
	return h != 0u ? h : 1u;
}

static void header_basic(uint8_t *mb, uint32_t state)
{
	mcpprobe_header *h = (mcpprobe_header *)mb;
	memset(mb, 0, MCPPROBE_HEADER_BYTES);
	memcpy(h->magic, "MCPB", 4);
	h->abi_major = MCPPROBE_ABI_MAJOR;
	h->abi_minor = MCPPROBE_ABI_MINOR;
	h->header_bytes = MCPPROBE_HEADER_BYTES;
	h->state = state;
}

int mcpprobe_core_init(mcpprobe_core *c, const mcpprobe_params *p)
{
	mcpprobe_layout lay;
	mcpprobe_header *h;
	size_t n;
	int good;

	memset(c, 0, sizeof *c);
	c->p = *p;
	c->wh = -1;
	mcpprobe_ovr_init(&c->ovr, p->script_buf, p->script_frames, p->rec_buf, p->rec_frames);
	if (p->sense != NULL) {
		mcpprobe_sense_reset(p->sense);
	}
	if (p->feed != NULL) {
		mcpprobe_feed_reset(p->feed, p->feed->buf, p->feed->buf_bytes);
	}
	if (p->cam != NULL) {
		mcpprobe_feed_reset(&p->cam->f, p->cam->f.buf, p->cam->f.buf_bytes);
	}
	good = p->mailbox != NULL && p->mailbox_bytes >= MCPPROBE_HEADER_BYTES && (((uintptr_t)p->mailbox) & 7u) == 0u;
	if (!good) {
		return -1;
	}
	good = mcpprobe_layout_make(&lay, p->log_size, p->frame_cap) == 0 && p->mailbox_bytes >= lay.total_bytes &&
	       p->staging != NULL && (((uintptr_t)p->staging) & 7u) == 0u &&
	       p->staging_bytes >= MCPPROBE_STAGING_BYTES(p->log_size) && p->proc8 != NULL &&
	       mcpprobe_proc8_valid(p->proc8) && p->build_id != NULL && p->tick_hz != 0u && p->chunk_bytes >= 64u &&
	       p->poll_ms != 0u && p->pub_ms != 0u && p->jump_ms != 0u && p->plat.ticks != NULL &&
	       p->plat.fs_mkdir != NULL && p->plat.fs_isdir != NULL && p->plat.fs_list != NULL && p->plat.fs_read != NULL &&
	       p->plat.fs_open_w != NULL && p->plat.fs_write != NULL && p->plat.fs_close != NULL &&
	       p->plat.fs_rename != NULL && p->plat.fs_delete != NULL && p->plat.fs_append != NULL &&
	       p->lock.try_lock != NULL && p->lock.unlock != NULL;
	if (!good) {
		header_basic(p->mailbox, MCPPROBE_ST_INIT_ERROR);
		return -1;
	}
	c->lay = lay;
	memcpy(c->proc8buf, p->proc8, strlen(p->proc8) + 1u);
	c->p.proc8 = c->proc8buf;
	c->p.build_id = NULL; /* the header holds the only copy */
	memset(p->mailbox, 0, lay.total_bytes);
	h = (mcpprobe_header *)p->mailbox;
	c->hdr = h;
	c->ctr = (mcpprobe_counters *)(p->mailbox + lay.counters_off);
	c->pub = (mcpprobe_pub *)(p->mailbox + lay.pub_off);
	c->ring = (mcpprobe_ring_hdr *)(p->mailbox + lay.log_off);
	if (lay.frame_cap != 0u) {
		c->fhdr = (mcpprobe_frame_hdr *)(p->mailbox + lay.frame_off);
		c->fpix = p->mailbox + lay.frame_off + MCPPROBE_FRAME_HDR_BYTES;
	}
	header_basic(p->mailbox, lay.frame_cap != 0u ? MCPPROBE_ST_FRAME_CAPABLE : 0u);
	h->total_bytes = lay.total_bytes;
	h->boot_nonce = make_nonce(p->build_id, p->nonce_seed);
	h->poll_ms = p->poll_ms;
	n = strlen(p->build_id);
	memcpy(h->build_id, p->build_id, n > 63u ? 63u : n);
	memcpy(h->proc8, p->proc8, strlen(p->proc8));
	h->counters_off = lay.counters_off;
	h->counters_bytes = MCPPROBE_COUNTERS_BYTES;
	h->pub_off = lay.pub_off;
	h->pub_bytes = MCPPROBE_PUB_BYTES;
	h->log_off = lay.log_off;
	h->log_bytes = lay.log_bytes;
	h->frame_off = lay.frame_off;
	h->frame_bytes = lay.frame_bytes;
	h->pub_ms = p->pub_ms;
	mcpprobe_ring_init(c->ring, lay.log_size);
	mcpprobe_i_fring_init(c);
	mcpprobe_i_snd_init(c);
	if (mcpprobe_path_dir(c->dir, sizeof c->dir, p->proc8) < 0) {
		MP_OR(&h->state, MCPPROBE_ST_INIT_ERROR);
		return -1;
	}
	c->t0_ticks = p->plat.ticks(p->plat.ctx);
	c->ok = 1;
	mcpprobe_i_publish(c);
	return 0;
}

void mcpprobe_core_start(mcpprobe_core *c)
{
	if (c->ok) {
		MP_ST_REL(&c->started, 1u); /* after boot_fields_used, which the app may have set: the probe reads it acquire */
		MP_OR(&c->hdr->state, MCPPROBE_ST_READY);
	}
}

/* ---------------------------------------------------------------- publication (pub bracket, 3.5) */

void mcpprobe_core_pub_copy(mcpprobe_core *c, uint32_t pub_uptime_ms)
{
	mcpprobe_pub *pub = c->pub;
	const mp_u64 *src;
	uint32_t n = MP_LD(&pub->pub_done) + 1u, i;
	mcpprobe_i_ovr_publish(c);
	mcpprobe_i_fring_publish(c);
	mcpprobe_i_snd_publish(c);
	MP_ST(&pub->pub_begin, n);
	__atomic_thread_fence(__ATOMIC_SEQ_CST);
	MP_ST(&pub->pub_uptime_ms, pub_uptime_ms);
	src = (const mp_u64 *)c->hdr;
	for (i = 0; i < MCPPROBE_HEADER_BYTES / 8u; i++) {
		pub->header_copy[i] = __atomic_load_n(&src[i], __ATOMIC_RELAXED);
	}
	src = (const mp_u64 *)c->ctr;
	for (i = 0; i < MCPPROBE_COUNTERS_BYTES / 8u; i++) {
		pub->counters_copy[i] = __atomic_load_n(&src[i], __ATOMIC_RELAXED);
	}
	__atomic_thread_fence(__ATOMIC_SEQ_CST);
	MP_ST_REL(&pub->pub_done, n);
}

void mcpprobe_i_publish(mcpprobe_core *c)
{
	uint32_t now = mcpprobe_core_now_ms(c);
	MP_ST(&c->hdr->uptime_ms, now);
	mcpprobe_core_pub_copy(c, now);
	c->last_pub_ms = now;
}

/* ---------------------------------------------------------------- log, counters, spans */

int mcpprobe_core_log(mcpprobe_core *c, const char *text)
{
	if (!c->ok) {
		return -1;
	}
	return mcpprobe_ring_log(c->ring, &c->p.lock, mcpprobe_core_now_ms(c), text);
}

static void norm_name(char out[16], const char *name)
{
	size_t i;
	memset(out, 0, 16);
	for (i = 0; i < MCPPROBE_NAME_LEN && name[i] != '\0'; i++) {
		out[i] = name[i];
	}
}

static int reg_lock(mcpprobe_core *c)
{
	int i;
	for (i = 0; i < 256; i++) {
		uint32_t z = 0;
		if (__atomic_compare_exchange_n(&c->reg_busy, &z, 1u, 0, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) {
			return 1;
		}
	}
	return 0;
}

int mcpprobe_core_counter(mcpprobe_core *c, const char *name)
{
	char key[16];
	uint32_t i, n;
	int idx = -1;
	if (!c->ok || name == NULL) {
		return -1;
	}
	norm_name(key, name);
	n = MP_LD_ACQ(&c->ctr->n_counters);
	for (i = 0; i < n; i++) {
		if (memcmp(c->ctr->counters[i].name, key, 16) == 0) {
			return (int)i;
		}
	}
	if (!reg_lock(c)) {
		return -1;
	}
	n = MP_LD(&c->ctr->n_counters);
	for (i = 0; i < n; i++) {
		if (memcmp(c->ctr->counters[i].name, key, 16) == 0) {
			idx = (int)i;
		}
	}
	if (idx < 0 && n < MCPPROBE_MAX_COUNTERS) {
		memcpy(c->ctr->counters[n].name, key, 16);
		MP_ST_REL(&c->ctr->n_counters, n + 1u);
		idx = (int)n;
	}
	MP_ST_REL(&c->reg_busy, 0u);
	return idx;
}

void mcpprobe_core_add(mcpprobe_core *c, int idx, uint64_t d)
{
	if (c->ok && idx >= 0 && (uint32_t)idx < MP_LD_ACQ(&c->ctr->n_counters)) {
		(void)__atomic_fetch_add(&c->ctr->counters[idx].value, d, __ATOMIC_RELAXED);
	}
}

void mcpprobe_core_set(mcpprobe_core *c, int idx, uint64_t v)
{
	if (c->ok && idx >= 0 && (uint32_t)idx < MP_LD_ACQ(&c->ctr->n_counters)) {
		__atomic_store_n(&c->ctr->counters[idx].value, v, __ATOMIC_RELAXED);
	}
}

int mcpprobe_core_span(mcpprobe_core *c, const char *name)
{
	char key[16];
	uint32_t i, n;
	int idx = -1;
	if (!c->ok || name == NULL) {
		return -1;
	}
	norm_name(key, name);
	n = MP_LD_ACQ(&c->ctr->n_spans);
	for (i = 0; i < n; i++) {
		if (memcmp(c->ctr->spans[i].name, key, 16) == 0) {
			return (int)i;
		}
	}
	if (!reg_lock(c)) {
		return -1;
	}
	n = MP_LD(&c->ctr->n_spans);
	for (i = 0; i < n; i++) {
		if (memcmp(c->ctr->spans[i].name, key, 16) == 0) {
			idx = (int)i;
		}
	}
	if (idx < 0 && n < MCPPROBE_MAX_SPANS) {
		memcpy(c->ctr->spans[n].name, key, 16);
		MP_ST_REL(&c->ctr->n_spans, n + 1u);
		idx = (int)n;
	}
	MP_ST_REL(&c->reg_busy, 0u);
	return idx;
}

void mcpprobe_core_span_begin(mcpprobe_core *c, int idx)
{
	if (c->ok && idx >= 0 && (uint32_t)idx < MP_LD_ACQ(&c->ctr->n_spans)) {
		c->span_t0[idx] = mcpprobe_i_ticks(c);
	}
}

void mcpprobe_core_span_end(mcpprobe_core *c, int idx)
{
	uint64_t dt;
	if (c->ok && idx >= 0 && (uint32_t)idx < MP_LD_ACQ(&c->ctr->n_spans)) {
		mcpprobe_span_slot *s = &c->ctr->spans[idx];
		dt = mcpprobe_i_ticks(c) - c->span_t0[idx];
		(void)__atomic_fetch_add(&s->busy_ticks, dt, __ATOMIC_RELAXED);
		MP_ADD(&s->count, 1u);
		mcpprobe_i_max32(&s->max_us, mcpprobe_ticks_to_us(dt, c->p.tick_hz));
	}
}

/* ---------------------------------------------------------------- frames (render thread) */

static const uint32_t hist_us[6] = {15000u, 17500u, 20000u, 25000u, 33500u, 50000u};

/* Screen 0 is 400 or 800 (wide mode) x 240, screen 1 is 320 x 240 - as shown, the getter having swapped libctru's 240 x N. */
static int shape_ok(uint8_t screen, uint16_t w, uint16_t h)
{
	if (h != 240u) {
		return 0;
	}
	return screen == 0u ? (w == 400u || w == 800u) : (screen == 1u && w == 320u);
}

static uint32_t fmt_bpp(uint32_t fmt)
{
	static const uint32_t bpp[5] = {4u, 3u, 2u, 2u, 2u};
	return fmt < 5u ? bpp[fmt] : 0u;
}

void mcpprobe_core_set_getter(mcpprobe_core *c, int screen, int eye, mcpprobe_getter g, void *ctx)
{
	if (c->ok && (screen == 0 || screen == 1) && (eye == 0 || eye == 1)) {
		c->getters[screen * 2 + eye] = g;
		c->getter_ctx[screen * 2 + eye] = ctx;
	}
}

static void frame_hdr_publish(mcpprobe_core *c, const mcpprobe_frame_hdr *src)
{
	mcpprobe_frame_hdr *f = c->fhdr;
	uint32_t seq = MP_LD(&f->seq) | 1u; /* odd while we write */
	MP_ST(&f->seq, seq);
	__atomic_thread_fence(__ATOMIC_SEQ_CST);
	f->req_session = src->req_session;
	f->req_seq = src->req_seq;
	f->screen = src->screen;
	f->eye = src->eye;
	f->format = src->format;
	f->width = src->width;
	f->height = src->height;
	f->layout = src->layout;
	f->pad = 0;
	f->pixel_bytes = src->pixel_bytes;
	f->app_frame = src->app_frame;
}

static void frame_capture(mcpprobe_core *c)
{
	uint32_t pending = 1u, now, bytes32;
	uint64_t t0, bytes;
	mcpprobe_frame_hdr fh;
	const void *px;
	uint16_t w = 0, h = 0, fmt = 0;
	int is3d = 0, slot;
	mcpprobe_getter g;

	if (!__atomic_compare_exchange_n(&c->fstate, &pending, 2u, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
		return;
	}
	c->freq.result = MCPPROBE_RES_OK;
	now = mcpprobe_core_now_ms(c);
	if (c->freq.exp != 0u && !mcpprobe_before(now, c->freq.exp)) { /* the check (3.4) */
		c->freq.result = MCPPROBE_RES_NO_FRAME;
		goto done;
	}
	PT(c, MCPPROBE_PT_FRAME_COPY); /* no FS call and no wait between the check and the copy */
	t0 = mcpprobe_i_ticks(c);
	slot = (int)c->freq.screen * 2 + (int)c->freq.eye;
	g = c->getters[slot] != NULL ? c->getters[slot] : c->p.plat.default_getter;
	px = g != NULL ? g(c->freq.screen, c->freq.eye, c->getters[slot] != NULL ? c->getter_ctx[slot] : c->p.plat.default_getter_ctx,
	                   &w, &h, &fmt, &is3d)
	             : NULL;
	if (px == NULL || fmt_bpp(fmt) == 0u || !shape_ok(c->freq.screen, w, h)) {
		c->freq.result = MCPPROBE_RES_NO_FRAME; /* no buffer, an unknown format, or a shape no screen has: a getter bug */
		goto done;
	}
	if (c->freq.eye == 1u && !is3d) {
		c->freq.result = MCPPROBE_RES_NO_EYE;
		goto done;
	}
	bytes = (uint64_t)w * h * fmt_bpp(fmt);
	bytes32 = bytes > 0xFFFFFFFFu ? 0xFFFFFFFFu : (uint32_t)bytes;
	memset(&fh, 0, sizeof fh);
	fh.req_session = c->freq.session;
	fh.req_seq = c->freq.seq;
	fh.screen = c->freq.screen;
	fh.eye = c->freq.eye;
	fh.format = fmt;
	fh.width = w;
	fh.height = h;
	fh.layout = MCPPROBE_LAYOUT_GSP;
	fh.pixel_bytes = bytes32;
	fh.app_frame = (uint32_t)__atomic_load_n(&c->ctr->frames, __ATOMIC_RELAXED);
	if (bytes > c->lay.frame_cap) {
		/* the size needed goes out in a header of its own; the frame section (the last good frame) is left alone */
		fh.seq = MP_LD(&c->fhdr->seq) & ~1u;
		c->freq.toobig = fh;
		c->freq.result = MCPPROBE_RES_TOO_BIG;
	} else {
		frame_hdr_publish(c, &fh);
		memcpy(c->fpix, px, bytes32);
		__atomic_thread_fence(__ATOMIC_SEQ_CST);
		MP_ST_REL(&c->fhdr->seq, MP_LD(&c->fhdr->seq) + 1u);
	}
	mcpprobe_i_max32(&c->hdr->frame_copy_us_max, mcpprobe_i_elapsed_us(c, t0));
done:
	MP_ST_REL(&c->fstate, 3u);
}

void mcpprobe_core_frame_end(mcpprobe_core *c)
{
	uint64_t t;
	if (!c->ok) {
		return;
	}
	if (c->p.feed != NULL) {
		mcpprobe_feed_pump(c->p.feed); /* ABI 1.6: the samples due by this frame */
		if (MP_LD(&c->p.feed->faked) != 0u && c->p.feed->noted == 0u) {
			c->p.feed->noted = mcpprobe_core_log(c, "mic feed: the microphone event is not signalled by the feed") == 0;
		}
	}
	if (c->p.cam != NULL) {
		mcpprobe_cam_pump(c->p.cam); /* ABI 1.7: after a clear the real camera captures again */
		if (MP_LD(&c->p.cam->missed) != 0u && c->p.cam->noted == 0u) {
			c->p.cam->noted = mcpprobe_core_log(c, "cam feed: not 400x240 RGB565 on one outer port, the real camera answers") == 0;
		}
	}
	t = mcpprobe_i_ticks(c);
	mcpprobe_i_fring_frame_end(c, t); /* before last_frame_ticks moves: the entry's tick_delta is this frame's end minus the last one's */
	if (c->have_last_frame) {
		uint32_t us = mcpprobe_ticks_to_us(t - c->last_frame_ticks, c->p.tick_hz), b = 0;
		MP_ST(&c->ctr->frame_us_last, us);
		mcpprobe_i_max32(&c->ctr->frame_us_max, us);
		while (b < 6u && us >= hist_us[b]) {
			b++;
		}
		MP_ADD(&c->ctr->hist[b], 1u);
	}
	c->last_frame_ticks = t;
	c->have_last_frame = 1;
	(void)__atomic_fetch_add(&c->ctr->frames, 1u, __ATOMIC_RELAXED);
	if (MP_LD_ACQ(&c->fstate) == 1u) {
		frame_capture(c);
	}
}

/* ---------------------------------------------------------------- busy (M1) and APT hooks */

/* The header bit is derived from the word it mirrors; recompute until the word stops changing under us. */
static uint32_t any_set(uint32_t *word0, uint32_t *word1)
{
	return (MP_LD(word0) | (word1 != NULL ? MP_LD(word1) : 0u)) != 0u;
}

/* relaxed loads and out of line: mcpprobe_core_busy must hold exactly one barrier (the disassembly gate counts it) */
__attribute__((noinline)) static void sync_bit(uint32_t *word0, uint32_t *word1, uint32_t *state, uint32_t bit)
{
	for (;;) {
		uint32_t on = any_set(word0, word1);
		if (on) {
			MP_OR(state, bit);
		} else {
			MP_AND(state, ~bit);
		}
		if (any_set(word0, word1) == on) {
			return;
		}
	}
}

/* A count, so two threads that save at once do not clear each other's flag (m12). busy(0) never goes below 0. */
void mcpprobe_core_busy(mcpprobe_core *c, int on)
{
	if (!c->ok) {
		return;
	}
	if (on) {
		MP_ADD(&c->busy, 1u);
		MCPPROBE_DMB(); /* returns at once: it never waits for the probe thread */
	} else {
		uint32_t cur = MP_LD(&c->busy);
		while (cur != 0u && !__atomic_compare_exchange_n(&c->busy, &cur, cur - 1u, 0, __ATOMIC_RELAXED, __ATOMIC_RELAXED)) {
		}
	}
	sync_bit(&c->busy, NULL, &c->hdr->state, MCPPROBE_ST_BUSY);
}

static void sync_susp(mcpprobe_core *c)
{
	sync_bit(&c->susp, &c->sleep_f, &c->hdr->state, MCPPROBE_ST_SUSPENDED);
}

void mcpprobe_core_apt_event(mcpprobe_core *c, int ev)
{
	if (!c->ok) {
		return;
	}
	if (ev == MCPPROBE_APT_SUSPEND) {
		MP_ADD(&c->susp_events, 1u);
		MP_ST_REL(&c->susp, 1u);
		sync_susp(c);
	} else if (ev == MCPPROBE_APT_SLEEP) {
		MP_ST_REL(&c->sleep_f, 1u);
		sync_susp(c);
	} else if (ev == MCPPROBE_APT_WAKE) {
		/* the last hook wins: count the wake, then clear both words (release), then the bit; the probe thread never
		   clears them for a wake it merely sees */
		MP_ADD(&c->wake_events, 1u);
		MP_ST_REL(&c->susp, 0u);
		MP_ST_REL(&c->sleep_f, 0u);
		sync_susp(c);
	}
}

void mcpprobe_core_stop(mcpprobe_core *c)
{
	if (c->ok) {
		MP_ST_REL(&c->stop, 1u);
		mcpprobe_ovr_exit(&c->ovr); /* B1: an override or a script never outlives the probe */
		if (c->p.sense != NULL) {
			mcpprobe_sense_exit(c->p.sense);
		}
		if (c->p.feed != NULL) {
			mcpprobe_feed_exit(c->p.feed);
		}
		if (c->p.cam != NULL) {
			mcpprobe_cam_exit(c->p.cam);
		}
	}
}

void mcpprobe_core_finish(mcpprobe_core *c)
{
	if (c->ok) {
		mcpprobe_ovr_exit(&c->ovr); /* the probe thread is gone: a request it was applying when stop came is undone too */
		if (c->p.sense != NULL) {
			mcpprobe_sense_exit(c->p.sense);
		}
		if (c->p.feed != NULL) {
			mcpprobe_feed_exit(c->p.feed);
		}
		if (c->p.cam != NULL) {
			mcpprobe_cam_exit(c->p.cam);
		}
		mcpprobe_i_publish(c);      /* S-R1: single-threaded here, so the mailbox now reads no override (the tick no longer publishes) */
	}
	if (c->ok && c->wh_open) {
		(void)c->p.plat.fs_close(c->p.plat.ctx, c->wh); /* the probe thread is gone: no other FS call can overlap */
		c->wh_open = 0;
	}
}

/* ---------------------------------------------------------------- tick */

void mcpprobe_i_end_hush(mcpprobe_core *c, uint32_t now, int early)
{
	mcpprobe_header *h = c->hdr;
	/* recorded BEFORE the first FS call after the hush */
	MP_ST(&h->hush_polls_at_end, MP_LD(&h->polls));
	MP_ST(&h->hush_fs_calls_at_end, MP_LD(&h->fs_calls));
	if (early) {
		MP_ST(&h->hush_until_ms, now); /* the record says when it really ended */
	}
	MP_ADD(&h->hush_count, 1u);
	MP_AND(&h->state, ~MCPPROBE_ST_HUSHED);
}

static void bump_epoch(mcpprobe_core *c, uint32_t now)
{
	MP_ADD(&c->hdr->clock_epoch, 1u);
	c->wake_pending = 1; /* only a hello is accepted until one is answered */
	if ((MP_LD(&c->hdr->state) & MCPPROBE_ST_HUSHED) != 0u) {
		mcpprobe_i_end_hush(c, now, 1); /* a paused tick would stretch the hush: end it, truthfully */
	}
	mcpprobe_i_frame_cancel(c);
}

static void clock_events(mcpprobe_core *c, uint32_t now)
{
	int bump = 0, jump = 0;
	uint32_t ev = MP_LD(&c->wake_events);

	if (ev != c->wake_seen) {
		/* the WAKE hook already cleared suspend and sleep; a SUSPEND that came after it must stay (M1) */
		c->wake_seen = ev;
		c->active_seen = 0;
		bump = 1;
	}
	{
		uint32_t se = MP_LD(&c->susp_events);
		if (se != c->susp_seen) { /* a new ONSUSPEND: the sightings before it say nothing */
			c->susp_seen = se;
			c->active_seen = 0;
		}
	}
	if (!bump && MP_LD_ACQ(&c->susp) != 0u && MP_LD_ACQ(&c->sleep_f) == 0u && c->p.plat.apt_active != NULL) {
		/* ONRESTORE is skipped on a plain WAKEUP: a poll that sees the app active twice in a row ends an ONSUSPEND.
		   Never a sleep: aptIsActive may stay true through one. */
		if (c->p.plat.apt_active(c->p.plat.ctx)) {
			if (++c->active_seen >= 2u) {
				uint32_t one = 1u;
				if (__atomic_compare_exchange_n(&c->susp, &one, 0u, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
					sync_susp(c);
					bump = 1;
				}
				c->active_seen = 0;
			}
		} else {
			c->active_seen = 0;
		}
	}
	if (c->p.plat.wall_ms != NULL) {
		uint64_t wall = c->p.plat.wall_ms(c->p.plat.ctx);
		if (c->have_last_ms) {
			int64_t dt = (int64_t)(int32_t)(now - c->last_ms), dw = (int64_t)(wall - c->last_wall), d = dt - dw;
			if (d > (int64_t)c->p.jump_ms || d < -(int64_t)c->p.jump_ms) {
				bump = 1;
				jump = 1;
			}
		}
		c->last_wall = wall;
	}
	c->last_ms = now;
	c->have_last_ms = 1;
	if (jump && MP_LD_ACQ(&c->sleep_f) != 0u) { /* the clocks diverged: the app slept and is awake again */
		MP_ST_REL(&c->sleep_f, 0u);
		sync_susp(c);
	}
	if (bump) {
		bump_epoch(c, now);
	}
}

uint32_t mcpprobe_core_tick(mcpprobe_core *c)
{
	uint32_t now, state;
	if (!c->ok) {
		return 1000u;
	}
	if (MP_LD_ACQ(&c->stop) != 0u) {
		return c->p.poll_ms;
	}
	now = mcpprobe_core_now_ms(c);
	clock_events(c, now);
	state = MP_LD(&c->hdr->state);
	if ((state & MCPPROBE_ST_HUSHED) != 0u && !mcpprobe_before(now, c->hush_until)) {
		mcpprobe_i_end_hush(c, now, 0);
		state = MP_LD(&c->hdr->state);
	}
	if (!mcpprobe_before(now, c->last_pub_ms + c->p.pub_ms)) { /* memory only: also while hushed */
		mcpprobe_i_publish(c);
	}
	if (MP_LD_ACQ(&c->started) == 0u || (state & MCPPROBE_ST_HUSHED) != 0u || mcpprobe_i_suspended(c)) {
		return c->p.poll_ms;
	}
	if (c->wh_open) { /* a handle left open by an aborted answer is closed first */
		if (mcpprobe_i_fs_close(c, c->wh) == MCPPROBE_FS_SKIPPED) {
			return c->p.poll_ms;
		}
		c->wh_open = 0;
	}
	if (c->wait.active) {
		mcpprobe_i_frame_wait_step(c);
		return c->wait.active ? (c->p.poll_ms < 20u ? c->p.poll_ms : 20u) : c->p.poll_ms;
	}
	if (!c->setup_done) {
		if (c->setup_wait > 0u) {
			c->setup_wait--;
			return c->p.poll_ms;
		}
		if (!mcpprobe_i_setup(c)) {
			c->setup_wait = (MP_LD(&c->busy) != 0u || mcpprobe_i_halted(c)) ? 0u : 20u; /* a skip is retried at once */
			return c->p.poll_ms;
		}
	}
	mcpprobe_i_ovr_tick(c);
	if (c->p.sense != NULL && MP_LD_ACQ(&c->p.sense->full) != 0u && c->p.sense->full_logged == 0u) {
		c->p.sense->full_logged = mcpprobe_core_log(c, "sense: more app hooks than the copy holds, lid sleep is refused") == 0;
	}
	mcpprobe_i_snd_pump(c); /* ABI 1.4: a finished sound chunk goes to the card before the next request is looked at */
	mcpprobe_i_poll(c);
	if (c->wait.active) {
		return c->p.poll_ms < 20u ? c->p.poll_ms : 20u;
	}
	return c->p.poll_ms;
}
