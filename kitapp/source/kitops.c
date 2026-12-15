/* SPDX-License-Identifier: GPL-3.0-or-later
 * See kitops.h. Static state only (no heap, rule 3); every loop is bounded by a constant. */
#include "kitops.h"

#include <stdio.h>
#include <string.h>

#include "crc32.h"
#include "kitarch.h"
#include "kitio.h"
#include "kitjournal.h"
#include "kitreq.h"
#include "kitrules.h"
#include "kitsave.h"
#include "kitsys.h"
#include "kitwire.h"

#define RES_MAX 12288u
#define MAX_REQS 64u
#define MOD_MAX_FILES (KITRULES_MOD_FILES_MAX + 1u)
#define MOD_MAX_DIRS 128u
#define LIST_FILE_PATH "/luma/mcp/kit-allow.txt"
#define OWNED_FILE_PATH "/luma/mcp/owned.txt"
#define STAGE_LOCALE "/luma/kit/stage-locale"
#define TAG_PLACEHOLDER "00000000"
#define MAX_UNDO_SEQS 400u

typedef struct {
	char b[RES_MAX];
	size_t n;
	int bad;
} res_t;

typedef struct {
	const char *result; /* OK, REFUSED or FAILED */
	const char *reason;
	char detail[120];
} outcome;

typedef struct {
	char rel[KITRULES_PATH_MAX + 1u];
	uint32_t size;
} modfile;

typedef struct {
	kitj j;
	kitsave s;
	kitj_fs fs;
	kitsave_arch arch;
	kitenv env;
	kitallow allow;
	OwnedList owned;
	uint64_t running[KITSYS_MAX_PROCS];
	unsigned n_running;
	int proc_ok;
	int loader_state; /* 1 on, 0 off, -1 unknown */
	int allow_state;  /* 0 ok, 1 bad */
	int owned_state;  /* 0 ok, 1 bad, 2 absent */
	char tag[17];
	int tag_ok;
	kitreq rq;
	uint32_t n;
	uint32_t req_crc;
	res_t body;
	uint32_t jseq;
	modfile files[MOD_MAX_FILES];
	unsigned nfiles;
	char dirs[MOD_MAX_DIRS][KITRULES_PATH_MAX + 1u];
	unsigned ndirs;
} kit_t;

static kit_t K;
#define RAWLIST_MAX (KITALLOW_FILE_MAX > LISTS_OWNED_FILE_MAX ? KITALLOW_FILE_MAX : LISTS_OWNED_FILE_MAX)
static uint8_t g_rawlist[RAWLIST_MAX + 1u];

/* ------------------------------------------------------------------------------------------------ small helpers */
static void rput(res_t *r, const char *s)
{
	size_t l = strlen(s);
	if (r->bad || r->n + l >= sizeof r->b) {
		r->bad = 1;
		return;
	}
	memcpy(r->b + r->n, s, l);
	r->n += l;
	r->b[r->n] = '\0';
}

/* key=value LF, the value made single-line printable ASCII (every other byte is "?"). */
static void rkv(res_t *r, const char *key, const char *val)
{
	char one[2] = { 0, 0 };
	rput(r, key);
	rput(r, "=");
	for (; *val != '\0'; val++) {
		one[0] = (*val >= 0x20 && *val <= 0x7E) ? *val : '?';
		rput(r, one);
	}
	rput(r, "\n");
}

static void rnum(res_t *r, const char *key, uint32_t v)
{
	char t[16];
	(void)snprintf(t, sizeof t, "%lu", (unsigned long)v);
	rkv(r, key, t);
}

static void hex8(uint32_t v, char out[9])
{
	(void)snprintf(out, 9, "%08lx", (unsigned long)v);
}

static void note_of(outcome *o, const char *result, const char *reason, const char *detail)
{
	o->result = result;
	o->reason = reason;
	(void)snprintf(o->detail, sizeof o->detail, "%s", detail != NULL ? detail : "");
}

static void upper_hex(const char *in, char out[17])
{
	unsigned i;
	for (i = 0; i < 16u && in[i] != '\0'; i++) out[i] = (in[i] >= 'a' && in[i] <= 'f') ? (char)(in[i] - 32) : in[i];
	out[i] = '\0';
}

static void fs_hex(res_t *r, const char *key, uint32_t code)
{
	char t[12];
	(void)snprintf(t, sizeof t, "%08lx", (unsigned long)code);
	rkv(r, key, t);
}

/* ------------------------------------------------------------------------------------------------ the console's state */
static int read_list(kit_t *k, const char *path, uint32_t cap, uint32_t *len)
{
	int rc = k->fs.read(NULL, path, 0, g_rawlist, cap, len);
	return rc;
}

static void load_allow(kit_t *k)
{
	uint32_t len = 0;
	int rc = read_list(k, LIST_FILE_PATH, KITALLOW_FILE_MAX + 1u, &len);
	k->env.allow = &k->allow;
	if (rc == KITJ_FS_NOENT) return; /* absent: an empty list */
	if (rc != KITJ_FS_OK || len > KITALLOW_FILE_MAX || kitallow_parse(g_rawlist, len, &k->allow, NULL) != KR_OK) {
		k->allow_state = 1;
		k->env.allow_bad = 1;
	}
}

/* An owned entry counts only when AM reports the same version and size (lists.c's rule, PLAN 7.3); any other entry is dropped. */
static void filter_owned(kit_t *k)
{
	unsigned i, keep = 0;
	for (i = 0; i < k->owned.count && i < LISTS_MAX_OWNED; i++) {
		uint16_t ver = 0;
		uint64_t size = 0;
		if (kitsys_am_title_info(k->owned.e[i].id, &ver, &size) == 0u && ver == k->owned.e[i].version && size == k->owned.e[i].size)
			k->owned.e[keep++] = k->owned.e[i];
	}
	k->owned.count = (uint16_t)keep;
}

static void load_owned(kit_t *k)
{
	uint32_t len = 0;
	int rc = read_list(k, OWNED_FILE_PATH, LISTS_OWNED_FILE_MAX + 1u, &len);
	k->env.owned = &k->owned;
	if (rc == KITJ_FS_NOENT) {
		k->owned_state = 2;
		return;
	}
	if (rc != KITJ_FS_OK || len > LISTS_OWNED_FILE_MAX || kitowned_parse(g_rawlist, len, &k->owned) != KR_OK) {
		k->owned_state = 1;
		k->owned.count = 0;
		return;
	}
	filter_owned(k);
}

static void env_build(kit_t *k)
{
	int on = 0;
	load_allow(k);
	load_owned(k);
	k->proc_ok = kitsys_running(k->running, KITSYS_MAX_PROCS, &k->n_running) == 0u;
	k->env.running = k->running;
	k->env.n_running = k->n_running;
	k->env.game_patching_on = kitsys_game_patching();
	k->loader_state = kitsys_plg_enabled(&on) == 0u ? on : -1;
	k->env.loader_on = k->loader_state == 1;
	k->env.code_ips_build = 0;
}

/* ------------------------------------------------------------------------------------------------ the result file */
static void emit_head(kit_t *k, res_t *r, const outcome *o)
{
	rput(r, "KIT1\n");
	rnum(r, "id", k->n);
	rkv(r, "result", o->result);
	if (o->reason[0] != '\0') rkv(r, "reason", o->reason);
	if (o->detail[0] != '\0') rkv(r, "detail", o->detail);
}

static void emit_tail(kit_t *k, res_t *r)
{
	char hx[9];
	if (k->jseq != 0u) rnum(r, "journal", k->jseq);
	rnum(r, "last_req", k->j.last_req);
	hex8(k->req_crc, hx);
	rkv(r, "req_crc", hx);
}

static int emit(kit_t *k, const outcome *o)
{
	res_t r;
	char hx[9], path[64], tmp[72];
	int rc;
	memset(&r, 0, sizeof r);
	emit_head(k, &r, o);
	rput(&r, k->body.b);
	emit_tail(k, &r);
	if (r.bad || k->body.bad) { /* the answer would not fit: a short FAILED one instead */
		outcome f;
		memset(&r, 0, sizeof r);
		note_of(&f, "FAILED", "result_too_big", "the answer did not fit the result file");
		emit_head(k, &r, &f);
		/* K10-FIX6: a good ack's echo (the first thing the body holds) rides the short answer too, or the Mac keeps the ack queued */
		if (k->rq.has_ack_unsure && strncmp(k->body.b, "acked=", 6) == 0) rnum(&r, "acked", k->rq.ack_unsure);
		emit_tail(k, &r);
	}
	hex8(crc32_of((const uint8_t *)r.b, r.n), hx);
	rput(&r, "crc=");
	rput(&r, hx);
	rput(&r, "\n");
	if (r.bad) return -1;
	(void)snprintf(path, sizeof path, KITJ_ROOT "/res-%lu.txt", (unsigned long)k->n);
	(void)snprintf(tmp, sizeof tmp, "%s.tmp", path);
	if (k->fs.stat(NULL, path, NULL, NULL) == KITJ_FS_OK) return -1; /* never overwritten */
	rc = k->fs.write_new(NULL, tmp, (const uint8_t *)r.b, (uint32_t)r.n);
	if (rc == KITJ_FS_OK) rc = k->fs.rename(NULL, tmp, path);
	return rc == KITJ_FS_OK ? 0 : -1;
}

/* ------------------------------------------------------------------------------------------------ journal outcomes */
static void unsure_seq_of(kit_t *k, uint32_t *seq)
{
	kitj_status st;
	kitj_status_view(&k->j, k->rq.run, &st);
	*seq = st.n_unsure > 0u ? st.unsure[0] : 0u;
}

static void from_jrc(kit_t *k, outcome *o, kitj_rc rc, uint32_t seq)
{
	if (rc == KITJ_OK) {
		k->jseq = seq;
		return;
	}
	k->jseq = seq;
	if (rc == KITJ_UNSURE) unsure_seq_of(k, &k->jseq);
	if (rc == KITJ_PATH_REFUSED) note_of(o, "REFUSED", kitj_rc_word(rc), "a path is outside the kit's write list");
	else if (rc == KITJ_UNSURE) note_of(o, "REFUSED", "journal_unsure", "a target of this write has an open unsure; nothing was written"); /* m3: the plan's kind */
	else note_of(o, "FAILED", kitj_rc_word(rc), "the journal step stopped; undo or status shows what is open");
}

/* ------------------------------------------------------------------------------------------------ requests */
typedef struct {
	uint32_t n[MAX_REQS];
	unsigned c;
} reqlist;

static int req_name(const char *name, uint32_t *n)
{
	uint32_t v = 0;
	unsigned i = 4;
	if (strncmp(name, "req-", 4u) != 0 || name[i] < '1' || name[i] > '9') return 0;
	for (; name[i] >= '0' && name[i] <= '9' && i < 13u; i++) v = v * 10u + (uint32_t)(name[i] - '0');
	if (strcmp(name + i, ".txt") != 0 || v == 0u) return 0;
	*n = v;
	return 1;
}

static int req_cb(void *u, const char *name, int is_dir)
{
	reqlist *l = u;
	uint32_t n = 0;
	if (!is_dir && req_name(name, &n) && l->c < MAX_REQS) l->n[l->c++] = n;
	return 0;
}

static int res_exists(kit_t *k, uint32_t n)
{
	char p[64];
	(void)snprintf(p, sizeof p, KITJ_ROOT "/res-%lu.txt", (unsigned long)n);
	return k->fs.stat(NULL, p, NULL, NULL) == KITJ_FS_OK;
}

/* The request to serve: the lowest above the journal's last `req`; with a damaged journal the lowest with no answer yet. */
static uint32_t pick(kit_t *k, int damaged)
{
	reqlist l;
	unsigned i;
	uint32_t best = 0;
	memset(&l, 0, sizeof l);
	if (k->fs.list(NULL, KITJ_INBOX, req_cb, &l) != KITJ_FS_OK) return 0;
	if (!damaged) return kitj_pick_request(&k->j, l.n, l.c);
	for (i = 0; i < l.c; i++) {
		if (!res_exists(k, l.n[i]) && (best == 0u || l.n[i] < best)) best = l.n[i];
	}
	return best;
}

/* The last crc= line of a request's bytes as req_crc when the file is unparsable (0 when there is none). */
static uint32_t crc_of_bytes(const uint8_t *buf, size_t len)
{
	size_t i, at = len;
	uint32_t v = 0;
	for (i = 0; i + 5u <= len; i++) {
		if (buf[i] == 'c' && buf[i + 1u] == 'r' && buf[i + 2u] == 'c' && buf[i + 3u] == '=' && (i == 0u || buf[i - 1u] == '\n')) at = i + 4u;
	}
	if (at + 8u > len) return 0;
	for (i = 0; i < 8u; i++) {
		uint8_t c = buf[at + i];
		if (c >= '0' && c <= '9') v = (v << 4) | (uint32_t)(c - '0');
		else if (c >= 'a' && c <= 'f') v = (v << 4) | (uint32_t)(c - 'a' + 10);
		else return 0;
	}
	return v;
}

static kitreq_reason load_request(kit_t *k, uint32_t n)
{
	static uint8_t raw[KITREQ_MAX_FILE + 1u];
	char p[64];
	uint32_t got = 0;
	kitreq_reason r;
	(void)snprintf(p, sizeof p, KITJ_INBOX "/req-%lu.txt", (unsigned long)n);
	if (k->fs.read(NULL, p, 0, raw, sizeof raw, &got) != KITJ_FS_OK) got = 0;
	k->req_crc = 0;
	r = kitreq_parse(raw, got, n, &k->rq);
	k->req_crc = r == KITREQ_OK ? k->rq.request_crc : crc_of_bytes(raw, got);
	return r;
}

/* ------------------------------------------------------------------------------------------------ the title of a seq */
static int title_of_target(const char *t, uint64_t *id)
{
	char hex[17];
	if (strncmp(t, "/luma/titles/", 13u) != 0) return 0;
	memcpy(hex, t + 13, 16u);
	hex[16] = '\0';
	return t[29] == '/' && kittitle_parse(hex, id) == 0;
}

static const kitj_rec *rec_of(const kit_t *k, uint32_t seq)
{
	unsigned i;
	for (i = 0; i < k->j.nrecs && i < KITJ_MAX_RECS; i++) {
		if (k->j.recs[i].seq == seq && !k->j.recs[i].is_archive) return &k->j.recs[i];
	}
	return NULL;
}

/* 1 when any of the seqs changed a file of a title that is running now (S5: an undo never runs on a running title). */
static int any_running(const kit_t *k, const uint32_t *seqs, unsigned n)
{
	unsigned i;
	for (i = 0; i < n; i++) {
		const kitj_rec *r = rec_of(k, seqs[i]);
		uint64_t id;
		if (r != NULL && title_of_target(r->target, &id) && kitrules_undo_title_ok(&k->env, id) != KR_OK) return 1;
	}
	return 0;
}

/* The seqs the undo op itself would undo: seq=all, or the seq and every newer not-undone seq on the same target. */
static unsigned undo_set(const kit_t *k, uint32_t out[MAX_UNDO_SEQS])
{
	unsigned i, c = 0;
	const kitj_rec *base = k->rq.undo_all ? NULL : rec_of(k, k->rq.seq);
	for (i = 0; i < k->j.nrecs && i < KITJ_MAX_RECS && c < MAX_UNDO_SEQS; i++) {
		const kitj_rec *r = &k->j.recs[i];
		if (r->is_archive || !r->begun || r->undone) continue;
		if (k->rq.undo_all || (base != NULL && r->seq >= base->seq && strcmp(r->target, base->target) == 0)) out[c++] = r->seq;
	}
	return c;
}

/* Everything the op's start and the op would undo, checked against the running titles; 1 when one is running. */
static int undo_blocked(kit_t *k)
{
	uint32_t seqs[MAX_UNDO_SEQS + KITJ_MAX_SEQS_OUT];
	kitj_status st;
	unsigned c = 0, i;
	if (!kitrules_op_undoes_at_start(k->rq.op)) return 0;
	kitj_status_view(&k->j, k->rq.run, &st);
	for (i = 0; i < st.n_would && c < KITJ_MAX_SEQS_OUT; i++) seqs[c++] = st.would_undo[i];
	if (k->rq.op == KITOP_UNDO) c += undo_set(k, seqs + c);
	return any_running(k, seqs, c);
}

/* ------------------------------------------------------------------------------------------------ mod_write scan */
typedef struct {
	kit_t *k;
	const char *dir; /* rel path of the folder being listed, "" for the top */
	int top;
	int over;
	kitmod_scan *sc;
} scanctx;

static void join_rel(const char *dir, const char *name, char *out, size_t cap, int *over)
{
	int n = dir[0] == '\0' ? snprintf(out, cap, "%s", name) : snprintf(out, cap, "%s/%s", dir, name);
	if (n < 0 || (size_t)n >= cap) *over = 1;
}

static int scan_cb(void *u, const char *name, int is_dir)
{
	scanctx *c = u;
	kit_t *k = c->k;
	char rel[KITRULES_PATH_MAX + 1u];
	char full[2u * KITRULES_PATH_MAX + 2u];
	uint32_t size = 0;
	int isd = 0;
	unsigned i, comps = 1;
	join_rel(c->dir, name, rel, sizeof rel, &c->over);
	if (c->over) return 1;
	if (c->top && !(is_dir && strcmp(name, "romfs") == 0) && !(!is_dir && strcmp(name, "code.ips") == 0)) {
		c->over = 2; /* a top-level entry that is neither romfs/ nor code.ips */
		return 1;
	}
	if (is_dir) {
		if (k->ndirs >= MOD_MAX_DIRS) { c->over = 1; return 1; }
		memcpy(k->dirs[k->ndirs++], rel, strlen(rel) + 1u);
		return 0;
	}
	if (k->nfiles >= MOD_MAX_FILES) { c->over = 1; return 1; }
	(void)snprintf(full, sizeof full, "%s/%s", k->rq.from, rel);
	if (k->fs.stat(NULL, full, &isd, &size) != KITJ_FS_OK || isd) { c->over = 1; return 1; }
	memcpy(k->files[k->nfiles].rel, rel, strlen(rel) + 1u);
	k->files[k->nfiles].size = size;
	k->nfiles++;
	c->sc->files++;
	c->sc->total_bytes += size;
	if (c->top && strcmp(name, "code.ips") == 0) {
		c->sc->has_code_ips = 1;
		return 0;
	}
	for (i = 0; rel[i] != '\0'; i++) comps += rel[i] == '/';
	if (comps >= 2u && comps - 2u > c->sc->max_dirs) c->sc->max_dirs = comps - 2u;
	if (strlen(rel) >= 6u && strlen(rel) - 6u > c->sc->max_rel_len) c->sc->max_rel_len = (uint32_t)strlen(rel) - 6u;
	return 0;
}

/* Breadth first over the staged folder: dirs[] is the queue, filled as folders are found. Returns 0, or 1 when it was cut
 * short (too many entries or a path too long: the counts are then pushed over a bound), 2 for a foreign top-level entry. */
static int scan_stage(kit_t *k, kitmod_scan *sc)
{
	scanctx c;
	unsigned i = 0;
	memset(sc, 0, sizeof *sc);
	k->nfiles = 0;
	k->ndirs = 0;
	k->dirs[0][0] = '\0';
	c.k = k;
	c.sc = sc;
	c.over = 0;
	c.top = 1;
	c.dir = "";
	if (k->fs.list(NULL, k->rq.from, scan_cb, &c) != KITJ_FS_OK && c.over == 0) c.over = 1;
	c.top = 0;
	while (c.over == 0 && i < k->ndirs) {
		char full[2u * KITRULES_PATH_MAX + 2u];
		c.dir = k->dirs[i];
		(void)snprintf(full, sizeof full, "%s/%s", k->rq.from, k->dirs[i]);
		if (k->fs.list(NULL, full, scan_cb, &c) != KITJ_FS_OK && c.over == 0) c.over = 1;
		i++;
	}
	sc->free_bytes = kitio_free_bytes();
	if (c.over == 1) {
		sc->files = KITRULES_MOD_FILES_MAX + 1u; /* pushes the verdict past a bound: the verdict names "files" */
	}
	return c.over;
}

/* ------------------------------------------------------------------------------------------------ ops */
static void jfail(kit_t *k, outcome *o, kitj_rc rc) { from_jrc(k, o, rc, 0u); }

/* N1: an undo that ended unsure (at the start of a write, or in a rollback) answers FAILED journal_unsure with the seq, so the Mac latches it. */
static int unsure_answer(kit_t *k, outcome *o, const kitj_report *rep)
{
	if (rep->unsure_new == 0u) return 0;
	k->jseq = rep->first_unsure;
	note_of(o, "FAILED", "journal_unsure", "a file is neither ours nor the old one; nothing of it was touched");
	return 1;
}

static void csv_seqs(res_t *r, const char *key, const uint32_t *s, unsigned n)
{
	char t[KITJ_MAX_SEQS_OUT * 11u + 1u];
	size_t at = 0;
	unsigned i;
	t[0] = '\0';
	for (i = 0; i < n && i < KITJ_MAX_SEQS_OUT && at + 12u < sizeof t; i++)
		at += (size_t)snprintf(t + at, sizeof t - at, i == 0u ? "%lu" : ",%lu", (unsigned long)s[i]);
	rkv(r, key, t);
}

static void ids_out(res_t *r, const char *key, const uint64_t *ids, unsigned n)
{
	char t[21u * 17u + 1u];
	size_t at = 0;
	unsigned i;
	t[0] = '\0';
	for (i = 0; i < n && i < 20u; i++)
		at += (size_t)snprintf(t + at, sizeof t - at, i == 0u ? "%08lx%08lx" : ",%08lx%08lx",
		                       (unsigned long)(ids[i] >> 32), (unsigned long)(ids[i] & 0xFFFFFFFFu));
	rkv(r, key, t);
}

static void tail_out(kit_t *k, res_t *r)
{
	static char raw[3600];
	static char joined[3800];
	size_t i, at = 0;
	size_t n = kitj_tail(&k->j, 20u, raw, sizeof raw);
	for (i = 0; i < n && at + 4u < sizeof joined; i++) {
		if (raw[i] == '\n') {
			if (i + 1u < n) { memcpy(joined + at, " | ", 3u); at += 3u; }
		} else {
			joined[at++] = raw[i];
		}
	}
	joined[at] = '\0';
	rkv(r, "journal_tail", joined);
}

static void op_status(kit_t *k, outcome *o, int damaged, const kitsave_res *chk, kitsave_rc chk_rc)
{
	kitj_status st;
	uint64_t ids[KITALLOW_MAX];
	unsigned i, n = 0;
	res_t *r = &k->body;
	note_of(o, "OK", "", "");
	for (i = 0; i < k->allow.count && i < KITALLOW_MAX; i++) ids[n++] = k->allow.e[i].id;
	rnum(r, "allow", n);
	ids_out(r, "allow_ids", ids, n);
	if (k->allow_state) rkv(r, "allow_list", "bad");
	for (n = 0, i = 0; i < k->owned.count && i < LISTS_MAX_OWNED; i++) ids[n++] = k->owned.e[i].id;
	rnum(r, "owned", n);
	ids_out(r, "owned_ids", ids, n);
	if (k->owned_state == 1) rkv(r, "owned_list", "bad");
	rkv(r, "loader", k->loader_state < 0 ? "unknown" : k->loader_state ? "on" : "off");
	rkv(r, "game_patching", k->env.game_patching_on ? "on" : "off");
	rkv(r, "processes", k->proc_ok ? "ok" : "unreadable");
	if (damaged) {
		rkv(r, "journal_state", "damaged");
		return;
	}
	kitj_status_view(&k->j, "status", &st);
	csv_seqs(r, "unsure", st.unsure, st.n_unsure);
	csv_seqs(r, "would_undo", st.would_undo, st.n_would);
	if (chk_rc == KS_ARCHIVE_UNSURE) rnum(r, "archive_unsure", chk->unsure_seq);
	else if (chk_rc != KS_OK) rkv(r, "archive_check", kitsave_rc_word(chk_rc)); /* K10-FIX5: a start check that failed is not silent */
	tail_out(k, r);
}

static void op_locale(kit_t *k, outcome *o)
{
	char up[17], target[64], content[40], seq_s[12];
	uint32_t seq = 0;
	kitj_rc rc = kitj_alloc_seq(&k->j, &seq);
	if (rc != KITJ_OK) { jfail(k, o, rc); return; }
	upper_hex(k->rq.title, up);
	(void)snprintf(target, sizeof target, "/luma/titles/%s/locale.txt", up);
	if (k->rq.clear) {
		rc = kitj_write_file(&k->j, seq, "locale", k->rq.run, target, NULL);
	} else {
		unsigned i, at = 0;
		for (i = 0; k->rq.region[i] != '\0' && at < 16u; i++) content[at++] = (k->rq.region[i] >= 'a' && k->rq.region[i] <= 'z') ? (char)(k->rq.region[i] - 32) : k->rq.region[i];
		content[at++] = ' ';
		for (i = 0; k->rq.language[i] != '\0' && at < 38u; i++) content[at++] = (k->rq.language[i] >= 'a' && k->rq.language[i] <= 'z') ? (char)(k->rq.language[i] - 32) : k->rq.language[i];
		content[at] = '\0';
		if (k->fs.write_new(NULL, STAGE_LOCALE, (const uint8_t *)content, at) != KITJ_FS_OK) {
			note_of(o, "FAILED", "fs_error", "the staged locale file could not be written");
			return;
		}
		rc = kitj_write_file(&k->j, seq, "locale", k->rq.run, target, STAGE_LOCALE);
		(void)k->fs.remove(NULL, STAGE_LOCALE);
	}
	if (rc != KITJ_OK) { jfail(k, o, rc); k->jseq = seq; return; }
	(void)snprintf(seq_s, sizeof seq_s, "%lu", (unsigned long)seq);
	rkv(&k->body, "seq", seq_s);
	note_of(o, "OK", "", "");
}

static void op_mod(kit_t *k, outcome *o)
{
	char up[17], target[2u * KITRULES_PATH_MAX], src[2u * KITRULES_PATH_MAX + 2u];
	uint32_t first = 0, last = 0, seq = 0; /* m2: seq stays 0 when the first alloc fails */
	unsigned i;
	kitj_report rep;
	upper_hex(k->rq.title, up);
	for (i = 0; i < k->nfiles; i++) {
		kitj_rc rc = kitj_alloc_seq(&k->j, &seq);
		if (rc == KITJ_OK && kitrules_mod_target(up, k->files[i].rel, target, sizeof target) != KR_OK) rc = KITJ_PATH_REFUSED;
		if (rc == KITJ_OK) {
			(void)snprintf(src, sizeof src, "%s/%s", k->rq.from, k->files[i].rel);
			rc = kitj_write_file(&k->j, seq, "mod_write", k->rq.run, target, src);
		}
		if (first == 0u) first = seq;
		if (rc != KITJ_OK) {
			jfail(k, o, rc);
			memset(&rep, 0, sizeof rep);
			if (first != 0u) (void)kitj_undo_range(&k->j, first, seq, &rep); /* all or nothing: every file written so far is undone (M1) */
			k->jseq = seq;
			(void)unsure_answer(k, o, &rep); /* N1: a rollback that turned unsure is the stronger answer */
			return;
		}
		last = seq;
	}
	rnum(&k->body, "seq", first);
	rnum(&k->body, "last_seq", last);
	rnum(&k->body, "files", k->nfiles);
	note_of(o, "OK", "", "");
}

static void op_undo(kit_t *k, outcome *o)
{
	kitj_report rep;
	kitj_rc rc;
	memset(&rep, 0, sizeof rep);
	rc = k->rq.undo_all ? kitj_undo_all(&k->j, &rep) : kitj_undo_from(&k->j, k->rq.seq, &rep);
	/* N1c: the unsure count first, whatever rc says (an I/O error after a seq was marked unsure still names that seq) */
	if (rep.unsure_new > 0u) {
		rnum(&k->body, "undone", rep.undone);
		(void)unsure_answer(k, o, &rep);
		return;
	}
	if (rc == KITJ_NO_SEQ) { note_of(o, "FAILED", "no_such_seq", "that seq is not in the journal"); return; }
	if (rc != KITJ_OK && rc != KITJ_UNSURE) { jfail(k, o, rc); return; }
	rnum(&k->body, "undone", rep.undone);
	if (rc == KITJ_UNSURE) {
		k->jseq = rep.first_unsure;
		note_of(o, "FAILED", "journal_unsure", "a file is neither ours nor the old one; nothing of it was touched");
		return;
	}
	note_of(o, "OK", "", "");
}

static void hex_code(char out[16], uint32_t code) { (void)snprintf(out, 16, "fscode=%08lx", (unsigned long)code); }

static void op_sys(kit_t *k, outcome *o)
{
	uint32_t code;
	uint64_t id = 0;
	char d[16];
	if (k->rq.op == KITOP_PLUGIN_NEXT) {
		(void)kittitle_parse(k->rq.title, &id);
		code = kitsys_plg_next((uint32_t)(id & 0xFFFFFFFFu), k->rq.path);
	} else {
		code = kitsys_hb_target(k->rq.path, k->rq.argv);
	}
	if (code == 0u) { note_of(o, "OK", "", ""); return; }
	hex_code(d, code);
	note_of(o, "FAILED", k->rq.op == KITOP_PLUGIN_NEXT ? "plg_failed" : "hb_failed", d);
}

static void ks_outcome(kit_t *k, outcome *o, kitsave_rc rc, const kitsave_res *r, int is_in)
{
	res_t *b = &k->body;
	if (rc == KS_OK) {
		if (!is_in) {
			if (r->archive_none) rkv(b, k->rq.op == KITOP_EXT_OUT ? "extdata" : "archive", "none");
			else { rnum(b, "seq", r->seq); rkv(b, "manifest_sha", r->manifest_sha); rnum(b, "files", r->files); }
		} else {
			if (r->archive_none) rkv(b, "fresh_archive", "none");
			else { rnum(b, "fresh", r->seq); rkv(b, "fresh_manifest_sha", r->manifest_sha); }
			rkv(b, "console_match", "yes");
			rnum(b, "files", r->files);
		}
		note_of(o, "OK", "", "");
		return;
	}
	if (rc == KS_SAVE_COPY_FOREIGN || rc == KS_EXTDATA_ID_UNKNOWN || rc == KS_PATH_REFUSED || rc == KS_UNSUPPORTED)
		note_of(o, "REFUSED", kitsave_rc_word(rc), "");
	else
		note_of(o, "FAILED", kitsave_rc_word(rc), "");
	if (rc == KS_ARCHIVE_UNSURE) {
		rnum(b, "fresh", r->unsure_fresh);
		rnum(b, "unsure", r->unsure_seq);
		if (r->manifest_sha[0] != '\0') rkv(b, "fresh_manifest_sha", r->manifest_sha); /* m-a: the fresh copy of a cut-off restore is recorded on the Mac */
	}
	if (rc == KS_RESTORE_REFUSED || rc == KS_RESTORE_PARTIAL) {
		rnum(b, "fresh", r->seq);
		rkv(b, "fresh_manifest_sha", r->manifest_sha);
	}
	if (rc == KS_ARCHIVE_OPEN_FAILED || rc == KS_RESTORE_REFUSED || rc == KS_RESTORE_PARTIAL) {
		fs_hex(b, "fscode", r->fscode);
	}
	if (rc == KS_JOURNAL) note_of(o, "FAILED", "journal_error", kitj_rc_word(r->jrc));
}

static void op_save(kit_t *k, outcome *o)
{
	kitsave_res r;
	kitsave_rc rc;
	const char *ext = k->rq.has_extdata ? k->rq.extdata : NULL;
	memset(&r, 0, sizeof r);
	switch (k->rq.op) {
	case KITOP_SAVE_OUT: rc = kitsave_out(&k->s, k->rq.title, KS_KIND_SAVE, NULL, &r); break;
	case KITOP_EXT_OUT: rc = kitsave_out(&k->s, k->rq.title, KS_KIND_EXT, ext, &r); break;
	case KITOP_SAVE_IN: rc = kitsave_in(&k->s, k->rq.title, KS_KIND_SAVE, k->rq.copy, k->rq.manifest_sha, NULL, &r); break;
	case KITOP_EXT_IN: rc = kitsave_in(&k->s, k->rq.title, KS_KIND_EXT, k->rq.copy, k->rq.manifest_sha, ext, &r); break;
	default: rc = kitsave_wipe(&k->s, k->rq.title, &r); break;
	}
	ks_outcome(k, o, rc, &r, k->rq.op == KITOP_SAVE_IN || k->rq.op == KITOP_EXT_IN || k->rq.op == KITOP_SAVE_WIPE);
}

static int is_save_op(kitreq_op op)
{
	return op == KITOP_SAVE_OUT || op == KITOP_SAVE_IN || op == KITOP_SAVE_WIPE || op == KITOP_EXT_OUT || op == KITOP_EXT_IN;
}

/* Runs the op after the rules said yes: the ack, the undo of open entries, the archive start check, then the op itself. */
static void run_op(kit_t *k, outcome *o)
{
	kitj_report rep;
	kitsave_res chk;
	kitsave_rc chk_rc;
	kitj_rc rc;
	if (k->rq.has_ack_unsure && (rc = kitj_ack_unsure(&k->j, k->rq.ack_unsure)) != KITJ_OK) {
		if (rc == KITJ_NO_SEQ) note_of(o, "FAILED", "no_such_seq", "no open unsure line for that seq");
		else jfail(k, o, rc);
		return;
	}
	if (k->rq.has_ack_unsure) rnum(&k->body, "acked", k->rq.ack_unsure); /* K10-FIX5: the Mac drops its queued ack only on this echo */
	if (undo_blocked(k)) { note_of(o, "REFUSED", "title_running", "a title of an entry that would be undone is running"); return; }
	if (kitrules_op_undoes_at_start(k->rq.op)) {
		memset(&rep, 0, sizeof rep);
		rc = kitj_start(&k->j, k->rq.op == KITOP_UNDO ? KITJ_START_UNDO : KITJ_START_WRITE, k->rq.run, &rep);
		if (unsure_answer(k, o, &rep)) return; /* N1, and N1b: before the rc test, so an undo that counted an unsure and then hit an I/O error still names the seq */
		if (rc != KITJ_OK) { jfail(k, o, rc); return; }
	}
	if (is_save_op(k->rq.op) && !k->tag_ok) { note_of(o, "FAILED", "console_tag_failed", "the console tag could not be read"); return; }
	memset(&chk, 0, sizeof chk);
	(void)kitsave_init(&k->s, &k->j, &k->fs, &k->arch, is_save_op(k->rq.op) ? k->tag : TAG_PLACEHOLDER);
	chk_rc = kitsave_start_check(&k->s, &chk);
	if (k->rq.op == KITOP_STATUS) { op_status(k, o, 0, &chk, chk_rc); return; }
	if (chk_rc == KS_ARCHIVE_UNSURE) {
		rnum(&k->body, "fresh", chk.unsure_fresh);
		rnum(&k->body, "unsure", chk.unsure_seq);
		if (chk.manifest_sha[0] != '\0') rkv(&k->body, "fresh_manifest_sha", chk.manifest_sha); /* m-a */
		if (chk.unsure_title[0] != '\0') rkv(&k->body, "unsure_title", chk.unsure_title); /* m-c (1): the open line's own title and kind */
		if (chk.unsure_kind[0] != '\0') rkv(&k->body, "unsure_kind", chk.unsure_kind);
		note_of(o, "FAILED", "archive_unsure", "a cut-off archive op is unsettled");
		return;
	}
	if (chk_rc != KS_OK) { note_of(o, "FAILED", kitsave_rc_word(chk_rc), "the archive start check failed"); return; }
	switch (k->rq.op) {
	case KITOP_LOCALE: op_locale(k, o); break;
	case KITOP_MOD_WRITE: op_mod(k, o); break;
	case KITOP_UNDO: op_undo(k, o); break;
	case KITOP_PLUGIN_NEXT:
	case KITOP_HBLDR_TARGET: op_sys(k, o); break;
	default: op_save(k, o); break;
	}
}

/* ------------------------------------------------------------------------------------------------ the run */
static int decide(kit_t *k, outcome *o)
{
	kitmod_scan sc;
	kitverdict v;
	kitrules_reason r;
	int sr = 0;
	memset(&sc, 0, sizeof sc);
	v.reason = KR_OK;
	v.bound = "";
	if (!k->proc_ok && k->rq.op != KITOP_STATUS) {
		note_of(o, "REFUSED", "process_check_failed", "the running titles could not be read");
		return 0;
	}
	if (k->rq.op == KITOP_MOD_WRITE) {
		if (kitrules_read_ok(&k->env, k->rq.from) == KR_OK) sr = scan_stage(k, &sc);
		if (sr == 2) { note_of(o, "REFUSED", "path_not_allowed", "the staged folder holds more than romfs and code.ips"); return 0; }
	}
	r = kitrules_decide(&k->env, &k->rq, &sc, &v);
	if (r != KR_OK) {
		note_of(o, "REFUSED", kitrules_reason_word(r), r == KR_MOD_TOO_BIG ? v.bound : "");
		return 0;
	}
	return 1;
}

static void serve(kit_t *k, outcome *o, int damaged)
{
	kitreq_reason pr = load_request(k, k->n);
	if (pr != KITREQ_OK) {
		if (!damaged) (void)kitj_req_begin(&k->j, k->n); /* m8: the number is spent even when the answer write fails, so the inbox cannot stall on it */
		note_of(o, "REFUSED", kitreq_reason_word(pr), "");
		return;
	}
	if (damaged) {
		if (k->rq.op == KITOP_STATUS) op_status(k, o, 1, NULL, KS_OK);
		else { k->jseq = k->j.max_seq; note_of(o, "FAILED", "journal_damaged", "journal.txt is damaged; nothing was touched"); }
		return;
	}
	if (kitj_req_begin(&k->j, k->n) != KITJ_OK) {
		note_of(o, "FAILED", "fs_error", "the request line could not be written");
		return;
	}
	if (decide(k, o)) run_op(k, o);
}

static void ensure_dirs(kit_t *k)
{
	(void)k->fs.mkdir(NULL, "/luma");
	(void)k->fs.mkdir(NULL, KITJ_ROOT);
	/* K10-INBOX: a fresh card has no inbox, so the first put would fail NOT_FOUND; made before any request is read.
	 * An existing folder is fine; any other error shows later as the inbox listing failing (the existing path). */
	(void)k->fs.mkdir(NULL, "/3ds-mcp");
	(void)k->fs.mkdir(NULL, KITJ_INBOX);
}

int kitops_run(char *note, size_t cap)
{
	outcome o;
	kitj_report rep;
	unsigned answered = 0;
	kitj_rc rc;
	int damaged;
	memset(&K, 0, sizeof K);
	kitio_table(&K.fs);
	kitarch_table(&K.arch);
	K.tag_ok = kitsys_console_tag(K.tag) == 0u;
	ensure_dirs(&K);
	env_build(&K);
	kitj_init(&K.j, &K.fs, kitwire_path_ok, &K.env);
	memset(&rep, 0, sizeof rep);
	rc = kitj_start(&K.j, KITJ_START_STATUS, "boot", &rep);
	if (rc != KITJ_OK && rc != KITJ_DAMAGED) {
		(void)snprintf(note, cap, "journal start failed (%s)", kitj_rc_word(rc));
		return -1;
	}
	damaged = rc == KITJ_DAMAGED;
	if (!damaged) (void)kitj_answer_replays(&K.j, &answered);
	K.n = pick(&K, damaged);
	if (K.n == 0u) {
		(void)snprintf(note, cap, damaged ? "journal damaged, no request waiting" : "no request waiting");
		return 1;
	}
	memset(&o, 0, sizeof o);
	note_of(&o, "FAILED", "internal", "");
	serve(&K, &o, damaged);
	if (emit(&K, &o) != 0) {
		(void)snprintf(note, cap, "request %lu: the result file could not be written", (unsigned long)K.n);
		return -1;
	}
	if (!damaged) (void)kitj_req_done(&K.j, K.n);
	(void)snprintf(note, cap, "request %lu: %s %s", (unsigned long)K.n, o.result, o.reason);
	return 0;
}
