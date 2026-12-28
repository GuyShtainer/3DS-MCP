/* SPDX-License-Identifier: GPL-3.0-or-later */
#include "rig.h"

int g_checks, g_fails;

/* ---------------------------------------------------------------- the fake SD folder */

static void viol(fake *f, const char *msg)
{
	if (f->viol == 0) {
		snprintf(f->viol_msg, sizeof f->viol_msg, "%s", msg);
	}
	f->viol++;
}

static const char *base(const char *path)
{
	const char *s = strrchr(path, '/');
	return s != NULL ? s + 1 : path;
}

ffile *fake_find(fake *f, const char *name)
{
	int i;
	for (i = 0; i < F_MAXFILES; i++) {
		if (f->files[i].used && strcmp(f->files[i].name, name) == 0) {
			return &f->files[i];
		}
	}
	return NULL;
}

ffile *fake_put(fake *f, const char *name, const void *data, uint32_t len)
{
	ffile *e = fake_find(f, name);
	int i;
	if (e == NULL) {
		for (i = 0; i < F_MAXFILES && e == NULL; i++) {
			if (!f->files[i].used) {
				e = &f->files[i];
			}
		}
		if (e == NULL) {
			viol(f, "fake folder full");
			return NULL;
		}
		memset(e, 0, sizeof *e);
		e->used = 1;
		snprintf(e->name, sizeof e->name, "%s", name);
	}
	free(e->data);
	e->data = malloc(len > 0 ? len : 1);
	if (len > 0 && data != NULL) {
		memcpy(e->data, data, len);
	}
	e->len = e->cap = len;
	return e;
}

int fake_del(fake *f, const char *name)
{
	ffile *e = fake_find(f, name);
	if (e == NULL) {
		return 0;
	}
	free(e->data);
	memset(e, 0, sizeof *e);
	return 1;
}

int fake_count_prefix(fake *f, const char *prefix)
{
	int i, n = 0;
	for (i = 0; i < F_MAXFILES; i++) {
		if (f->files[i].used && strncmp(f->files[i].name, prefix, strlen(prefix)) == 0) {
			n++;
		}
	}
	return n;
}

void fake_log_clear(fake *f)
{
	f->nlog = 0;
}

int fake_count_ops(fake *f, int op)
{
	int i, n = 0;
	for (i = 0; i < f->nlog; i++) {
		n += f->log[i].op == op;
	}
	return n;
}

void fake_hold(fake *f, const char *name)
{
	if (f->nheld < 8) {
		snprintf(f->held[f->nheld++], sizeof f->held[0], "%s", name);
	}
}

/* is this name the live server's newest group, or on the held list? */
static int is_held(fake *f, const char *name)
{
	mcpprobe_name n;
	int i, kind;
	for (i = 0; i < f->nheld; i++) {
		if (strcmp(f->held[i], name) == 0) {
			return 1;
		}
	}
	kind = mcpprobe_name_parse(name, &n);
	return f->live_session != 0u && f->live_seq != 0u && n.session == f->live_session && n.seq == f->live_seq &&
	       (kind == MCPPROBE_NAME_REQ || kind == MCPPROBE_NAME_GO || kind == MCPPROBE_NAME_RSP);
}

static uint32_t f_ms(fake *f)
{
	return f->core != NULL ? mcpprobe_core_now_ms(f->core) : 0;
}

/* Common prologue of every fake FS call: invariants, the op log, error injection. Returns an error code to inject,
   or 0. */
static int begin_op(fake *f, int op, const char *path, const char *path2, uint32_t off, uint32_t len)
{
	fop *l;
	mcpprobe_core *c = f->core;
	const char *nm = path != NULL ? base(path) : "";
	int expect = 0;

	f->calls_total++;
	if (f->nlog < F_MAXLOG) {
		l = &f->log[f->nlog++];
		memset(l, 0, sizeof *l);
		l->op = op;
		snprintf(l->name, sizeof l->name, "%s", nm);
		if (path2 != NULL) {
			snprintf(l->name2, sizeof l->name2, "%s", base(path2));
		}
		l->t_ms = f_ms(f);
		l->off = off;
		l->len = len;
		l->exp = c != NULL ? c->cur.exp : 0u;
		l->busy_at_start = c != NULL ? (int)MP_LD(&c->busy) : 0;
	}
	if (c != NULL) {
		if (MP_LD(&c->in_flight) != 1u) {
			viol(f, "FS call without in_flight published");
		}
		if ((MP_LD(&c->hdr->state) & MCPPROBE_ST_HUSHED) != 0u) {
			f->viol_hushed++;
			viol(f, "FS call while hushed");
		}
		if (f->busy_called) {
			f->fs_after_busy++;
		}
		if ((MP_LD(&c->hdr->state) & MCPPROBE_ST_SUSPENDED) != 0u) {
			f->viol_suspended++;
			viol(f, "FS call while suspended or asleep");
		}
		if (MP_LD(&c->stop) != 0u) {
			f->viol_stopped++;
			viol(f, "FS call after stop");
		}
		if (op == OP_DELETE && is_held(f, nm)) {
			f->viol_held++;
			viol(f, "delete of a file the live server may still open");
		}
	}
	if (path != NULL && op != OP_MKDIR && op != OP_ISDIR && op != OP_LIST && strncmp(path, F_DIR, strlen(F_DIR)) != 0) {
		viol(f, "FS call outside the probe folder");
	}
	if (op == OP_LIST && strcmp(path, "sdmc:/3ds-mcp/probe/" F_PROC8) != 0) {
		viol(f, "FS call outside the probe folder");
	}
	/* check-to-act: a step op must follow its hook point with nothing in between, and that check was before exp */
	if (f->check_steps) {
		if (op == OP_READ && strncmp(nm, "req-", 4) == 0) {
			expect = MCPPROBE_PT_READ;
		} else if (op == OP_OPEN_W) {
			expect = MCPPROBE_PT_OPEN;
		} else if (op == OP_WRITE) {
			expect = off == 0 ? MCPPROBE_PT_HEADER : MCPPROBE_PT_CHUNK;
		} else if (op == OP_RENAME) {
			expect = MCPPROBE_PT_RENAME;
		}
		if (expect != 0) {
			if (f->last_pt != expect) {
				viol(f, "step op without its check hook right before it");
			} else if (c != NULL && c->cur.exp != 0u && !mcpprobe_before(f->last_pt_ms, c->cur.exp)) {
				viol(f, "step op after a check that was past exp");
			}
		}
	}
	f->last_pt = 0;
	if (f->on_op != NULL) {
		f->on_op(f, op);
	}
	if (f->fail_op == op && f->fail_nth > 0 && ++f->op_count[op] == f->fail_nth) {
		return 77;
	}
	return 0;
}

static void end_op(fake *f)
{
	f->ticks += (uint64_t)f->ms_per_call * f->hz / 1000u;
}

static uint64_t p_ticks(void *ctx)
{
	return ((fake *)ctx)->ticks;
}

static uint64_t p_wall(void *ctx)
{
	fake *f = (fake *)ctx;
	return (uint64_t)((int64_t)(f->ticks / (f->hz / 1000u)) + f->wall_off_ms);
}

static int p_active(void *ctx)
{
	return ((fake *)ctx)->apt_active;
}

static int p_mkdir(void *ctx, const char *path)
{
	fake *f = (fake *)ctx;
	int e = begin_op(f, OP_MKDIR, path, NULL, 0, 0), i;
	if (e) {
		end_op(f);
		return e;
	}
	for (i = 0; i < f->ndirs; i++) {
		if (strcmp(f->dirs[i], path) == 0) {
			end_op(f);
			return 81; /* already exists: the core then asks isdir, a request of its own */
		}
	}
	if (f->ndirs < 4) {
		snprintf(f->dirs[f->ndirs++], sizeof f->dirs[0], "%s", path);
	}
	end_op(f);
	return 0;
}

static int p_isdir(void *ctx, const char *path)
{
	fake *f = (fake *)ctx;
	int e = begin_op(f, OP_ISDIR, path, NULL, 0, 0), i;
	if (e) {
		end_op(f);
		return e;
	}
	for (i = 0; i < f->ndirs; i++) {
		if (strcmp(f->dirs[i], path) == 0) {
			end_op(f);
			return 0;
		}
	}
	end_op(f);
	return MCPPROBE_FS_ENOENT;
}

static int p_list(void *ctx, const char *dir, mcpprobe_list_cb cb, void *cbctx)
{
	fake *f = (fake *)ctx;
	int e = begin_op(f, OP_LIST, dir, NULL, 0, 0), i, n = 0;
	char names[F_MAXFILES][64];
	if (e) {
		end_op(f);
		return e;
	}
	for (i = 0; i < F_MAXFILES; i++) {
		if (f->files[i].used) {
			snprintf(names[n++], 64, "%s", f->files[i].name);
		}
	}
	for (i = 0; i < n; i++) {
		if (f->on_list_name != NULL) {
			f->on_list_name(f, i);
		}
		f->list_delivered++;
		if (cb(names[i], cbctx)) {
			break;
		}
	}
	end_op(f);
	return 0;
}

static int p_read(void *ctx, const char *path, uint8_t *buf, uint32_t cap, uint32_t *got)
{
	fake *f = (fake *)ctx;
	int e = begin_op(f, OP_READ, path, NULL, 0, cap);
	ffile *x;
	if (e) {
		end_op(f);
		return e;
	}
	x = fake_find(f, base(path));
	if (x == NULL) {
		end_op(f);
		return MCPPROBE_FS_ENOENT;
	}
	*got = x->len < cap ? x->len : cap;
	memcpy(buf, x->data, *got);
	end_op(f);
	return 0;
}

static int p_open_w(void *ctx, const char *path, int *handle)
{
	fake *f = (fake *)ctx;
	int e = begin_op(f, OP_OPEN_W, path, NULL, 0, 0), i;
	ffile *x;
	if (e) {
		end_op(f);
		return e;
	}
	x = fake_put(f, base(path), NULL, 0);
	if (x == NULL) {
		end_op(f);
		return 78;
	}
	x->open_w = 1;
	for (i = 0; i < F_MAXFILES; i++) {
		if (&f->files[i] == x) {
			*handle = i + 1;
		}
	}
	end_op(f);
	return 0;
}

static int p_write(void *ctx, int handle, uint32_t off, const void *data, uint32_t len)
{
	fake *f = (fake *)ctx;
	int e;
	ffile *x;
	char full[128];
	if (handle < 1 || handle > F_MAXFILES || !f->files[handle - 1].used || !f->files[handle - 1].open_w) {
		viol(f, "write through a bad handle");
		return 79;
	}
	x = &f->files[handle - 1];
	snprintf(full, sizeof full, F_DIR "%s", x->name);
	e = begin_op(f, OP_WRITE, full, NULL, off, len);
	if (e) {
		end_op(f);
		return e;
	}
	if (off + len > x->cap) {
		uint8_t *n = malloc(off + len);
		memset(n, 0, off + len);
		memcpy(n, x->data, x->len);
		free(x->data);
		x->data = n;
		x->cap = off + len;
	}
	memcpy(x->data + off, data, len);
	if (off + len > x->len) {
		x->len = off + len;
	}
	end_op(f);
	return 0;
}

static int p_close(void *ctx, int handle)
{
	fake *f = (fake *)ctx;
	int e;
	char full[128];
	if (handle < 1 || handle > F_MAXFILES || !f->files[handle - 1].used || !f->files[handle - 1].open_w) {
		viol(f, "close of a bad handle");
		return 79;
	}
	snprintf(full, sizeof full, F_DIR "%s", f->files[handle - 1].name);
	e = begin_op(f, OP_CLOSE, full, NULL, 0, 0);
	f->files[handle - 1].open_w = 0;
	end_op(f);
	return e;
}

static int p_rename(void *ctx, const char *from, const char *to)
{
	fake *f = (fake *)ctx;
	int e = begin_op(f, OP_RENAME, from, to, 0, 0);
	ffile *x;
	if (e) {
		end_op(f);
		return e;
	}
	x = fake_find(f, base(from));
	if (x == NULL) {
		end_op(f);
		return MCPPROBE_FS_ENOENT;
	}
	if (x->open_w) {
		viol(f, "rename of an open file");
	}
	if (fake_find(f, base(to)) != NULL && !f->allow_rename_over) {
		viol(f, "rename onto an existing name");
		fake_del(f, base(to));
	}
	snprintf(x->name, sizeof x->name, "%s", base(to));
	end_op(f);
	return 0;
}

static int p_delete(void *ctx, const char *path)
{
	fake *f = (fake *)ctx;
	int e = begin_op(f, OP_DELETE, path, NULL, 0, 0);
	if (e) {
		end_op(f);
		return e;
	}
	if (fake_find(f, base(path)) != NULL && fake_find(f, base(path))->open_w) {
		viol(f, "delete of an open file");
	}
	e = fake_del(f, base(path)) ? 0 : MCPPROBE_FS_ENOENT;
	end_op(f);
	return e;
}

static int p_append(void *ctx, const char *path, const void *data, uint32_t len)
{
	fake *f = (fake *)ctx;
	int e = begin_op(f, OP_APPEND, path, NULL, 0, len);
	ffile *x;
	if (e) {
		end_op(f);
		return e;
	}
	x = fake_find(f, base(path));
	if (x == NULL) {
		x = fake_put(f, base(path), NULL, 0);
	}
	{
		uint8_t *n = malloc(x->len + len);
		memcpy(n, x->data, x->len);
		memcpy(n + x->len, data, len);
		free(x->data);
		x->data = n;
		x->len += len;
		x->cap = x->len;
	}
	end_op(f);
	return 0;
}

static void p_point(void *ctx, int pt)
{
	fake *f = (fake *)ctx;
	if (pt != MCPPROBE_PT_FS_RECHECK) {
		f->last_pt = pt;
		f->last_pt_ms = f_ms(f);
	}
	if (f->user_pt != NULL) {
		f->user_pt(f, pt);
	}
}

static int l_try(void *ctx)
{
	fake *f = (fake *)ctx;
	f->lock_calls++;
	if (f->locked || f->lock_fail) {
		return 0;
	}
	f->locked = 1;
	return 1;
}

static void l_unlock(void *ctx)
{
	((fake *)ctx)->locked = 0;
}

static const void *g_get(int screen, int eye, void *ctx, uint16_t *w, uint16_t *h, uint16_t *fmt, int *is3d)
{
	rig *r = (rig *)ctx;
	(void)screen;
	(void)eye;
	*w = r->g_w;
	*h = r->g_h;
	*fmt = r->g_fmt;
	*is3d = r->g_is3d;
	return r->g_null ? NULL : r->g_pix;
}

/* ---------------------------------------------------------------- the rig */

void rig_opts_default(rig_opts *o)
{
	memset(o, 0, sizeof *o);
	o->log_size = 4096;
	o->frame_cap = 4096;
	o->chunk_bytes = 1024;
	o->poll_ms = 250;
	o->pub_ms = 2000;
	o->jump_ms = 1000;
}

int rig_init(rig *r, const rig_opts *o)
{
	mcpprobe_layout lay;
	uint32_t i;
	memset(r, 0, sizeof *r);
	r->f.hz = 268111856u;
	r->f.log = calloc(F_MAXLOG, sizeof(fop));
	r->f.check_steps = 1;
	r->f.apt_active = 1;
	mcpprobe_layout_make(&lay, o->log_size, o->frame_cap);
	r->mb_bytes = lay.total_bytes;
	r->mb = aligned_alloc(8, (r->mb_bytes + 7u) & ~7u);
	memset(r->mb, 0xA5, r->mb_bytes); /* init must zero it itself */
	r->staging = aligned_alloc(8, (MCPPROBE_STAGING_BYTES(o->log_size) + 7u) & ~7u);
	r->g_pix_cap = o->frame_cap >= 153600u ? 800u * 240u * 4u : 4096u;
	r->g_pix = malloc(r->g_pix_cap);
	r->g_w = o->frame_cap >= 153600u ? 400 : 32; /* a rig without room for a screen never captures a valid shape */
	r->g_h = o->frame_cap >= 153600u ? 240 : 16;
	r->g_fmt = MCPPROBE_FMT_RGB565;
	for (i = 0; i < r->g_pix_cap; i++) {
		r->g_pix[i] = (uint8_t)(i * 7u + 3u);
	}
	r->p.mailbox = r->mb;
	r->p.mailbox_bytes = r->mb_bytes;
	r->p.log_size = o->log_size;
	r->p.frame_cap = o->frame_cap;
	r->p.staging = r->staging;
	r->p.staging_bytes = MCPPROBE_STAGING_BYTES(o->log_size);
	r->p.chunk_bytes = o->chunk_bytes;
	r->p.poll_ms = o->poll_ms;
	r->p.pub_ms = o->pub_ms;
	r->p.jump_ms = o->jump_ms;
	r->p.tick_hz = r->f.hz;
	snprintf(r->proc8_src, sizeof r->proc8_src, "%s", F_PROC8);
	snprintf(r->bid_src, sizeof r->bid_src, "%s", "0123456789ab+probe");
	r->p.proc8 = r->proc8_src;
	r->p.build_id = r->bid_src;
	r->p.sense = o->sense;
	r->p.feed = o->feed;
	r->p.cam = o->cam;
	if (o->script_frames != 0u) {
		r->script_buf = calloc(MCPPROBE_SCR_HDR_V2_BYTES + (size_t)MCPPROBE_SCR_FRAME_BYTES * o->script_frames + 1u, 1);
		r->p.script_buf = r->script_buf;
		r->p.script_frames = o->script_frames;
	}
	if (o->rec_frames != 0u) {
		r->rec_buf = calloc((size_t)MCPPROBE_SCR_FRAME_BYTES * o->rec_frames, 1);
		r->p.rec_buf = r->rec_buf;
		r->p.rec_frames = o->rec_frames;
	}
	if (o->ring_frames != 0u) {
		r->ring_buf = calloc(o->ring_frames, sizeof *r->ring_buf);
		r->p.ring_buf = r->ring_buf;
		r->p.ring_frames = o->ring_frames;
	}
	if (o->touch_frames != 0u) {
		r->touch_buf = calloc(o->touch_frames, sizeof *r->touch_buf);
		r->p.touch_buf = r->touch_buf;
		r->p.touch_frames = o->touch_frames;
	}
	if (o->snd_ring_frames != 0u) {
		r->snd_ring = calloc((size_t)o->snd_ring_frames * 2u, sizeof(int16_t));
		r->snd_b0 = calloc(MCPPROBE_SND_CHUNK_MAX, 1);
		r->snd_b1 = calloc(MCPPROBE_SND_CHUNK_MAX, 1);
		r->p.snd_ring = r->snd_ring;
		r->p.snd_ring_frames = o->snd_ring_frames;
		r->p.snd_buf0 = r->snd_b0;
		r->p.snd_buf1 = r->snd_b1;
		r->p.snd_keep = o->snd_keep != 0u ? o->snd_keep : 16u;
	}
	r->p.nonce_seed = 0x1234u;
	r->p.build_id_addr = 0x00300000u;
	r->p.mailbox_addr = 0x00310000u;
	r->p.plat.ctx = &r->f;
	r->p.plat.ticks = p_ticks;
	r->p.plat.wall_ms = o->wall ? p_wall : NULL;
	r->p.plat.apt_active = p_active;
	r->p.plat.fs_mkdir = p_mkdir;
	r->p.plat.fs_isdir = p_isdir;
	r->p.plat.fs_list = p_list;
	r->p.plat.fs_read = p_read;
	r->p.plat.fs_open_w = p_open_w;
	r->p.plat.fs_write = p_write;
	r->p.plat.fs_close = p_close;
	r->p.plat.fs_rename = p_rename;
	r->p.plat.fs_delete = p_delete;
	r->p.plat.fs_append = p_append;
	r->p.plat.default_getter = g_get;
	r->p.plat.default_getter_ctx = r;
	r->p.plat.point = p_point;
	r->p.lock.ctx = &r->f;
	r->p.lock.try_lock = l_try;
	r->p.lock.unlock = l_unlock;
	r->f.core = &r->core;
	r->init_rc = mcpprobe_core_init(&r->core, &r->p);
	memset(r->proc8_src, 'X', sizeof r->proc8_src - 1);
	memset(r->bid_src, 'Y', sizeof r->bid_src - 1);
	return r->init_rc;
}

void rig_free(rig *r)
{
	int i;
	for (i = 0; i < F_MAXFILES; i++) {
		free(r->f.files[i].data);
	}
	free(r->f.log);
	free(r->mb);
	free(r->staging);
	free(r->script_buf);
	free(r->rec_buf);
	free(r->ring_buf);
	free(r->touch_buf);
	free(r->snd_ring);
	free(r->snd_b0);
	free(r->snd_b1);
	free(r->g_pix);
}

void rig_set_ms(rig *r, uint32_t ms)
{
	r->f.ticks = ((uint64_t)ms * r->f.hz + 999u) / 1000u; /* rounded up: the core's floor then reads back exactly ms */
}

uint32_t rig_ms(rig *r)
{
	return mcpprobe_core_now_ms(&r->core);
}

uint32_t rig_tick(rig *r)
{
	return mcpprobe_core_tick(&r->core);
}

void rig_start(rig *r)
{
	int i;
	mcpprobe_core_start(&r->core);
	for (i = 0; i < 6 && !r->core.setup_done; i++) {
		rig_tick(r);
	}
}

mcpprobe_header *rig_hdr(rig *r)
{
	return r->core.hdr;
}

mcpprobe_counters *rig_ctr(rig *r)
{
	return r->core.ctr;
}

void rig_names(uint32_t s, uint32_t q, char *req, char *rsp)
{
	if (req != NULL) {
		mcpprobe_name_format(req, 64, MCPPROBE_NAME_REQ, s, q, 0, 0);
	}
	if (rsp != NULL) {
		mcpprobe_name_format(rsp, 64, MCPPROBE_NAME_RSP, s, q, 0, 0);
	}
}

ffile *rig_rsp(rig *r, uint32_t s, uint32_t q)
{
	char rsp[64];
	rig_names(s, q, NULL, rsp);
	return fake_find(&r->f, rsp);
}

void rig_put_req(rig *r, reqspec *s)
{
	uint8_t buf[64];
	mcpprobe_req rq;
	char name[64];
	memset(&rq, 0, sizeof rq);
	rq.cmd = (uint8_t)s->cmd;
	rq.screen = (uint8_t)s->screen;
	rq.eye = (uint8_t)s->eye;
	rq.nonce = s->nonce;
	rq.session = s->session;
	rq.seq = s->seq;
	rq.arg = s->arg;
	memcpy(rq.fields, s->fields, sizeof rq.fields);
	mcpprobe_req_build(buf, &rq);
	s->crc_out = rq.crc;
	if (s->session == r->f.live_session && s->seq > r->f.live_seq) {
		r->f.live_seq = s->seq; /* the live server's newest group */
	}
	if (!s->no_req) {
		mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_REQ, s->session, s->seq, 0, 0);
		fake_put(&r->f, name, buf, 64);
	}
	if (!s->no_marker) {
		mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_GO, s->session, s->seq, s->exp,
		                     s->bad_marker_crc ? rq.crc ^ 1u : rq.crc);
		fake_put(&r->f, name, "go\n\0", 4);
	}
}

uint32_t rig_hello(rig *r, uint32_t session, uint32_t seq)
{
	reqspec s;
	memset(&s, 0, sizeof s);
	s.cmd = MCPPROBE_CMD_HELLO;
	s.session = session;
	s.seq = seq;
	rig_put_req(r, &s);
	return seq + 1;
}

void rig_advance(rig *r, uint32_t ms)
{
	rig_set_ms(r, rig_ms(r) + ms);
}

void rig_tick_adv(rig *r)
{
	rig_tick(r);
	rig_advance(r, r->p.poll_ms);
}

void rig_set_live(rig *r, uint32_t session)
{
	r->f.live_session = session;
	r->f.live_seq = 0;
}

uint32_t rig_session(rig *r, uint32_t session)
{
	rig_set_live(r, session);
	rig_hello(r, session, 1);
	rig_tick(r);
	return 2;
}

/* a request that expires `life_ms` after now (nonce = the boot's) */
void rig_put_cmd(rig *r, int cmd, uint32_t session, uint32_t seq, uint32_t arg, uint32_t life_ms)
{
	reqspec s;
	memset(&s, 0, sizeof s);
	s.cmd = cmd;
	s.session = session;
	s.seq = seq;
	s.nonce = rig_hdr(r)->boot_nonce;
	s.arg = arg;
	s.exp = rig_ms(r) + life_ms;
	rig_put_req(r, &s);
}

int rig_ops_after(rig *r, int from_log, int op)
{
	int i, n = 0;
	for (i = from_log; i < r->f.nlog; i++) {
		n += r->f.log[i].op == op;
	}
	return n;
}
