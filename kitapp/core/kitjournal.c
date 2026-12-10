/* SPDX-License-Identifier: GPL-3.0-or-later
 * The kit app's crash-safe journal and file undo. See kitjournal.h for the format and the rules; every rule here
 * is the one KIT-PLAN 2.K10 writes, with its review id beside it. No heap, no libctru, no clock.
 */
#include "kitjournal.h"

#include <string.h>

#include "kitreq.h"
#include "../../rosalina-mcp/src/core/crc32.h"
#include "../../rosalina-mcp/src/core/sha256.h"

#define CHUNK 1024u
#define MAX_TOK 12
#define MAX_ANC 8u  /* folders one write may create */

/* ------------------------------------------------------------------------------------------ small text */
static char *u2s(uint32_t v, char *b)
{
	char t[12]; int n = 0, i = 0;
	do { t[n++] = (char)('0' + v % 10u); v /= 10u; } while (v);
	while (n) b[i++] = t[--n];
	b[i] = 0;
	return b;
}

static int parse_dec(const char *s, uint32_t *out)
{
	size_t n = strlen(s), i; uint32_t v = 0;
	if (n == 0 || n > 9 || s[0] == '0') return 0;
	for (i = 0; i < n; i++) { if (s[i] < '0' || s[i] > '9') return 0; v = v * 10u + (uint32_t)(s[i] - '0'); }
	*out = v;
	return 1;
}

static int is_word(const char *s, size_t min, size_t max, int underscore)
{
	size_t n = strlen(s), i;
	if (n < min || n > max) return 0;
	for (i = 0; i < n; i++) {
		char c = s[i];
		if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') || (underscore && c == '_'))) return 0;
	}
	return 1;
}

static int is_hex64(const char *s)
{
	size_t i;
	if (strlen(s) != 64) return 0;
	for (i = 0; i < 64; i++) if (!((s[i] >= '0' && s[i] <= '9') || (s[i] >= 'a' && s[i] <= 'f'))) return 0;
	return 1;
}

static int is_abs_path(const char *s)
{
	size_t n = strlen(s), i;
	if (n < 2 || n > KITJ_PATH_MAX || s[0] != '/') return 0;
	for (i = 0; i < n; i++) if ((unsigned char)s[i] <= 0x20 || (unsigned char)s[i] >= 0x7f) return 0;
	return 1;
}

static void hex8(uint32_t v, char *o)
{
	int i;
	for (i = 7; i >= 0; i--) { o[i] = "0123456789abcdef"[v & 15u]; v >>= 4; }
}

static int unhex8(const char *s, uint32_t *v)
{
	int i; uint32_t r = 0;
	for (i = 0; i < 8; i++) {
		char c = s[i]; uint32_t d;
		if (c >= '0' && c <= '9') d = (uint32_t)(c - '0');
		else if (c >= 'a' && c <= 'f') d = (uint32_t)(c - 'a' + 10);
		else return 0;
		r = (r << 4) | d;
	}
	*v = r;
	return 1;
}

/* dst = a b c ...; 0 on overflow */
static int cat(char *dst, size_t cap, const char *a, const char *b, const char *c, const char *d)
{
	const char *p[4]; size_t i, n = 0;
	p[0] = a; p[1] = b; p[2] = c; p[3] = d;
	for (i = 0; i < 4; i++) {
		size_t k;
		if (!p[i]) continue;
		k = strlen(p[i]);
		if (n + k + 1 > cap) return 0;
		memcpy(dst + n, p[i], k); n += k;
	}
	dst[n] = 0;
	return 1;
}

static void scopy(char *dst, size_t cap, const char *s)
{
	size_t n = strlen(s);
	if (n >= cap) n = cap - 1;
	memcpy(dst, s, n); dst[n] = 0;
}

/* ---------------------------------------------------------------------------------------------- the FS */
/* 1 present, 0 absent (the FS said not-found), -1 the stat itself failed: unknown, never "absent" (K10-FIX6) */
static int fexists(const kitj_fs *fs, const char *p, int *is_dir)
{
	int d = 0, r = fs->stat(fs->ctx, p, &d, NULL);
	if (r == KITJ_FS_NOENT) return 0;
	if (r != KITJ_FS_OK) return -1;
	if (is_dir) *is_dir = d;
	return 1;
}

static int ensure_dir(const kitj_fs *fs, const char *p)
{
	int r, e = fexists(fs, p, NULL);
	if (e < 0) return KITJ_FS_ERR;
	if (e) return KITJ_FS_OK;
	r = fs->mkdir(fs->ctx, p);
	return r == KITJ_FS_EXISTS ? KITJ_FS_OK : r;
}

static void to_hex(const uint8_t d[32], char out[65])
{
	int i;
	for (i = 0; i < 32; i++) { out[2 * i] = "0123456789abcdef"[d[i] >> 4]; out[2 * i + 1] = "0123456789abcdef"[d[i] & 15]; }
	out[64] = 0;
}

kitj_rc kitj_hash_file(const kitj_fs *fs, const char *path, char out[65], uint32_t *size)
{
	Sha256Ctx c; uint8_t buf[CHUNK], d[32]; uint32_t off = 0, got;
	sha256_init(&c);
	for (;;) {
		if (fs->read(fs->ctx, path, off, buf, CHUNK, &got) != KITJ_FS_OK) return KITJ_IO;
		if (!got) break;
		sha256_update(&c, buf, got); off += got;
	}
	sha256_final(&c, d); to_hex(d, out);
	if (size) *size = off;
	return KITJ_OK;
}

/* copy from to `to` (create or truncate), hashing the bytes in the same pass that writes them (B1) */
static kitj_rc copy_hash(const kitj_fs *fs, const char *from, const char *to, char out[65])
{
	Sha256Ctx c; uint8_t buf[CHUNK], d[32]; uint32_t off = 0, got; int first = 1;
	sha256_init(&c);
	for (;;) {
		if (fs->read(fs->ctx, from, off, buf, CHUNK, &got) != KITJ_FS_OK) return KITJ_IO;
		if (!got && !first) break;
		sha256_update(&c, buf, got);
		if (first) { if (fs->write_new(fs->ctx, to, buf, got) != KITJ_FS_OK) return KITJ_IO; }
		else if (fs->append(fs->ctx, to, buf, got) != KITJ_FS_OK) return KITJ_IO;
		first = 0;
		if (!got) break;
		off += got;
	}
	sha256_final(&c, d); to_hex(d, out);
	return KITJ_OK;
}

/* ------------------------------------------------------------------------------------------ lines out */
typedef struct { char b[KITJ_LINE_MAX]; size_t n; int bad; } lb;

static void lb_put(lb *l, const char *s)
{
	size_t k = strlen(s);
	if (l->n + k + 14 > KITJ_LINE_MAX) { l->bad = 1; return; }
	memcpy(l->b + l->n, s, k); l->n += k;
}
static void lb_num(lb *l, uint32_t v) { char t[12]; lb_put(l, u2s(v, t)); }
static void lb_seal(lb *l)
{
	char h[8]; uint32_t c = crc32_of((const uint8_t *)l->b, l->n);
	if (l->bad) return;
	hex8(c, h);
	memcpy(l->b + l->n, " crc=", 5); memcpy(l->b + l->n + 5, h, 8); l->b[l->n + 13] = '\n';
	l->n += 14;
}

static kitj_rc append_line(kitj *j, lb *l)
{
	const kitj_fs *fs = j->fs;
	lb_seal(l);
	if (l->bad) return KITJ_BAD_ARG;
	if (ensure_dir(fs, KITJ_ROOT) != KITJ_FS_OK) return KITJ_IO;
	if (fs->append(fs->ctx, KITJ_JOURNAL, (const uint8_t *)l->b, (uint32_t)l->n) != KITJ_FS_OK) return KITJ_IO;
	return KITJ_OK;
}

/* "<kind> <seq>[ <word>]" */
static kitj_rc line_seq(kitj *j, const char *kind, uint32_t seq, const char *word)
{
	lb l;
	l.n = 0; l.bad = 0;
	lb_put(&l, kind); lb_put(&l, " "); lb_num(&l, seq);
	if (word) { lb_put(&l, " "); lb_put(&l, word); }
	return append_line(j, &l);
}

/* ----------------------------------------------------------------------------------------- lines in */
typedef struct { const char *s; size_t n; int complete; int toolong; } kj_line;
typedef int (*line_cb)(void *u, const kj_line *ln);

/* 0 done, positive: the callback's stop value, negative: an FS error (KITJ_FS_NOENT for an absent file) */
static int iter_lines(const kitj_fs *fs, const char *path, line_cb cb, void *u, uint32_t *size_out)
{
	uint8_t buf[CHUNK]; char line[KITJ_LINE_MAX]; size_t ln = 0; int toolong = 0, r;
	uint32_t off = 0, got, i, size = 0; int is_dir = 0;
	r = fs->stat(fs->ctx, path, &is_dir, &size);
	if (r != KITJ_FS_OK) return r;
	if (is_dir) return KITJ_FS_ERR;
	if (size_out) *size_out = size;
	for (;;) {
		r = fs->read(fs->ctx, path, off, buf, CHUNK, &got);
		if (r != KITJ_FS_OK) return r;
		if (!got) break;
		for (i = 0; i < got; i++) {
			if (buf[i] == '\n') {
				kj_line L; L.s = line; L.n = ln; L.complete = 1; L.toolong = toolong;
				r = cb(u, &L);
				if (r) return r;
				ln = 0; toolong = 0;
			} else if (ln < KITJ_LINE_MAX - 1) line[ln++] = (char)buf[i];
			else toolong = 1;
		}
		off += got;
	}
	if (ln || toolong) { kj_line L; L.s = line; L.n = ln; L.complete = 0; L.toolong = toolong; r = cb(u, &L); if (r) return r; }
	return 0;
}

/* the line's crc suffix: 1 and the text length without it when it is right */
static int line_crc_ok(const kj_line *L, size_t *textlen)
{
	uint32_t want;
	if (L->toolong || L->n < 14 || memcmp(L->s + L->n - 13, " crc=", 5) != 0) return 0;
	if (!unhex8(L->s + L->n - 8, &want)) return 0;
	if (crc32_of((const uint8_t *)L->s, L->n - 13) != want) return 0;
	*textlen = L->n - 13;
	return 1;
}

static int tokenize(char *s, char **tok, int max)
{
	int n = 0;
	if (*s == 0) return -1;
	for (;;) {
		if (n >= max) return -1;
		tok[n++] = s;
		while (*s && *s != ' ') s++;
		if (!*s) return n;
		*s++ = 0;
		if (*s == 0 || *s == ' ') return -1;
	}
}

static kitj_rec *find_rec(kitj *j, uint32_t seq)
{
	unsigned i;
	for (i = 0; i < j->nrecs; i++) if (j->recs[i].seq == seq) return &j->recs[i];
	return NULL;
}
static const kitj_rec *find_rec_c(const kitj *j, uint32_t seq) { return find_rec((kitj *)j, seq); }

static int hash_field(const char *tok, const char *prefix, int absent_ok, int *absent, char *out)
{
	size_t pl = strlen(prefix);
	if (strncmp(tok, prefix, pl) != 0) return 0;
	tok += pl;
	if (absent_ok && strcmp(tok, "absent") == 0) { *absent = 1; out[0] = 0; return 1; }
	if (strncmp(tok, "sha256:", 7) != 0 || !is_hex64(tok + 7)) return 0;
	*absent = 0; memcpy(out, tok + 7, 65);
	return 1;
}

/* applies one valid-crc line; KITJ_OK, or KITJ_DAMAGED for a line the format does not know or that contradicts the
 * lines before it, or KITJ_TOO_BIG */
/* the fields of an abegin line; every one in shape gives aok, otherwise the record keeps only its seq and open state */
static int parse_dec0(const char *s, uint32_t *out)
{
	if (strcmp(s, "0") == 0) { *out = 0; return 1; }
	return parse_dec(s, out);
}
static void parse_abegin_fields(kitj_rec *r, char **t, int n)
{
	uint32_t fresh = 0, copy = 0;
	r->aok = 0;
	if (n != 8) return;
	if (!is_word(t[2], 1, 16, 1) || strlen(t[3]) != 16 || (strcmp(t[4], "save") != 0 && strcmp(t[4], "ext") != 0)) return;
	if (strncmp(t[5], "fresh=", 6) != 0 || !parse_dec0(t[5] + 6, &fresh)) return;
	if (strncmp(t[6], "pre=manifest:", 13) != 0) return;
	if (strcmp(t[6] + 13, "none") != 0 && !is_hex64(t[6] + 13)) return;
	if (strncmp(t[7], "copy=", 5) != 0 || !parse_dec0(t[7] + 5, &copy)) return;
	scopy(r->aop, sizeof r->aop, t[2]); scopy(r->atitle, sizeof r->atitle, t[3]); scopy(r->akind, sizeof r->akind, t[4]);
	r->afresh = fresh; r->acopy = copy;
	if (strcmp(t[6] + 13, "none") == 0) r->apre[0] = 0; else memcpy(r->apre, t[6] + 13, 65);
	r->aok = 1;
}

static kitj_rc apply_line(kitj *j, char *text)
{
	char *t[MAX_TOK]; int n = tokenize(text, t, MAX_TOK); uint32_t seq = 0; kitj_rec *r;
	if (n < 2) return KITJ_DAMAGED;
	if (strcmp(t[0], "req") == 0) {
		if (n != 2 || !parse_dec(t[1], &seq)) return KITJ_DAMAGED;
		if (seq > j->last_req) j->last_req = seq;
		return KITJ_OK;
	}
	if (!parse_dec(t[1], &seq)) return KITJ_DAMAGED;
	if (seq > j->max_seq) j->max_seq = seq;
	if (strcmp(t[0], "begin") == 0 || strcmp(t[0], "abegin") == 0) {
		int arch = t[0][0] == 'a';
		if (find_rec(j, seq)) return KITJ_DAMAGED;
		if (j->nrecs >= KITJ_MAX_RECS) return KITJ_TOO_BIG;
		r = &j->recs[j->nrecs];
		memset(r, 0, sizeof *r);
		r->seq = seq;
		if (arch) {
			if (n < 3) return KITJ_DAMAGED;
			r->is_archive = 1; r->archive_open = 1;
			parse_abegin_fields(r, t, n);
		} else {
			if (n != 7 || !is_word(t[2], 1, 16, 1) || !is_abs_path(t[3])) return KITJ_DAMAGED;
			if (!hash_field(t[4], "pre=", 1, &r->pre_absent, r->pre) || !hash_field(t[5], "new=", 1, &r->new_absent, r->nw)) return KITJ_DAMAGED;
			if (strncmp(t[6], "run=", 4) != 0 || !is_word(t[6] + 4, 1, 16, 0)) return KITJ_DAMAGED;
			scopy(r->op, sizeof r->op, t[2]); scopy(r->target, sizeof r->target, t[3]); scopy(r->run, sizeof r->run, t[6] + 4);
			r->begun = 1;
		}
		j->nrecs++;
		return KITJ_OK;
	}
	r = find_rec(j, seq);
	if (!r) return KITJ_DAMAGED;
	if (strcmp(t[0], "aend") == 0) {
		if (!r->is_archive || (n != 3 && n != 4)) return KITJ_DAMAGED;
		r->archive_open = 0;
		r->aend = KITJ_AEND_NONE;
		if (strcmp(t[2], "OK") == 0) r->aend = KITJ_AEND_OK;
		else if (strcmp(t[2], "FAILED") == 0) r->aend = KITJ_AEND_FAILED;
		else if (strcmp(t[2], "UNCHANGED") == 0) r->aend = KITJ_AEND_UNCHANGED;
		else if (strcmp(t[2], "UNSURE") == 0) r->aend = KITJ_AEND_UNSURE;
		r->asha[0] = 0;
		if (n == 4 && strncmp(t[3], "manifest:", 9) == 0 && is_hex64(t[3] + 9)) memcpy(r->asha, t[3] + 9, 65);
		return KITJ_OK;
	}
	if (r->is_archive) return KITJ_DAMAGED;
	if (strcmp(t[0], "mkdir") == 0) {
		if (n != 3 || !is_abs_path(t[2])) return KITJ_DAMAGED;
		if (j->nmk >= KITJ_MAX_MKDIR) return KITJ_TOO_BIG;
		j->mk[j->nmk].seq = seq; scopy(j->mk[j->nmk].path, sizeof j->mk[j->nmk].path, t[2]); j->nmk++;
		return KITJ_OK;
	}
	if (strcmp(t[0], "saved") == 0) {
		int absent;
		if (n != 3 || strncmp(t[2], "sha256:", 7) != 0 || !is_hex64(t[2] + 7)) return KITJ_DAMAGED;
		(void)absent;
		r->saved = 1; memcpy(r->saved_hash, t[2] + 7, 65);
		return KITJ_OK;
	}
	if (strcmp(t[0], "end") == 0) {
		if (n != 3) return KITJ_DAMAGED;
		if (strcmp(t[2], "OK") == 0) r->end = 1;
		else if (strcmp(t[2], "FAILED") == 0) r->end = 2;
		else return KITJ_DAMAGED;
		return KITJ_OK;
	}
	if (n != 2) return KITJ_DAMAGED;
	if (strcmp(t[0], "undo") == 0) { r->undo_started = 1; return KITJ_OK; }
	if (strcmp(t[0], "undone") == 0) { r->undone = 1; return KITJ_OK; }
	if (strcmp(t[0], "unsure") == 0) { r->unsure = 1; r->cleared = 0; return KITJ_OK; }
	if (strcmp(t[0], "cleared") == 0) { r->unsure = 0; r->cleared = 1; return KITJ_OK; }
	return KITJ_DAMAGED;
}

typedef struct { kitj *j; int bad_pending; int torn; } pstate;

static int parse_cb(void *u, const kj_line *L)
{
	pstate *p = u; size_t tl; char text[KITJ_LINE_MAX]; kitj_rc rc;
	if (p->bad_pending) return KITJ_DAMAGED; /* a bad line with another line after it is damage, not a torn append (N5) */
	if (!L->complete) { p->torn = 1; return 0; }
	if (!line_crc_ok(L, &tl)) { p->bad_pending = 1; return 0; }
	memcpy(text, L->s, tl); text[tl] = 0;
	rc = apply_line(p->j, text);
	return rc == KITJ_OK ? 0 : (int)rc;
}

static void sort_recs(kitj *j)
{
	unsigned i, k;
	for (i = 1; i < j->nrecs; i++) {
		kitj_rec tmp = j->recs[i];
		for (k = i; k > 0 && j->recs[k - 1].seq > tmp.seq; k--) j->recs[k] = j->recs[k - 1];
		j->recs[k] = tmp;
	}
}

void kitj_init(kitj *j, const kitj_fs *fs, kitjournal_path_ok ok, void *ok_user)
{
	memset(j, 0, sizeof *j);
	j->fs = fs; j->path_ok = ok; j->ok_user = ok_user;
}

static kitj_rc parse_file(kitj *j, const char *path)
{
	pstate p; int r; uint32_t size = 0;
	j->nrecs = 0; j->nmk = 0; j->max_seq = 0; j->last_req = 0; j->exists = 0; j->torn_tail = 0; j->file_size = 0;
	p.j = j; p.bad_pending = 0; p.torn = 0;
	r = iter_lines(j->fs, path, parse_cb, &p, &size);
	if (r == KITJ_FS_NOENT) return KITJ_OK;
	if (r < 0) return KITJ_IO;
	if (r > 0) return (kitj_rc)r;
	j->exists = 1; j->file_size = size;
	j->torn_tail = p.bad_pending || p.torn;
	sort_recs(j);
	return KITJ_OK;
}

kitj_rc kitj_load(kitj *j)
{
	int full = j->full;
	kitj_rc rc = parse_file(j, KITJ_JOURNAL);
	j->full = full;
	return rc;
}

const char *kitj_rc_word(kitj_rc rc)
{
	static const char *const w[KITJ__COUNT] = { "ok", "journal_damaged", "fs_error", "seq_taken", "backup_bad", "source_changed",
		"journal_unsure", "journal_full", "no_such_seq", "path_refused", "journal_too_big", "bad_argument" };
	return (unsigned)rc < KITJ__COUNT ? w[rc] : "";
}

/* -------------------------------------------------------------------------------- seq folders and allocation */
typedef struct { uint32_t max; unsigned titles; char name[128][20]; } fscan;

static int cb_undo_names(void *u, const char *name, int is_dir)
{
	fscan *f = u; uint32_t v;
	if (is_dir && parse_dec(name, &v) && v > f->max) f->max = v;
	return 0;
}
static int cb_titles(void *u, const char *name, int is_dir)
{
	fscan *f = u;
	if (!is_dir) return 0;
	if (f->titles >= 128 || strlen(name) >= 20) { f->titles = 129; return 1; }
	scopy(f->name[f->titles++], 20, name);
	return 0;
}

/* the largest seq among undo/<seq> and saves/<title>/<seq> folders; 0 when none */
static kitj_rc scan_seq_folders(kitj *j, uint32_t *max)
{
	fscan f; unsigned i; char p[96]; int r;
	memset(&f, 0, sizeof f);
	*max = 0;
	r = j->fs->list(j->fs->ctx, KITJ_UNDO_DIR, cb_undo_names, &f);
	if (r != KITJ_FS_OK && r != KITJ_FS_NOENT) return KITJ_IO;
	*max = f.max;
	f.titles = 0;
	r = j->fs->list(j->fs->ctx, KITJ_SAVES_DIR, cb_titles, &f);
	if (r != KITJ_FS_OK && r != KITJ_FS_NOENT) return KITJ_IO;
	if (f.titles > 128) return KITJ_TOO_BIG;
	{
		unsigned nt = f.titles;
		for (i = 0; i < nt; i++) {
			char names[20];
			scopy(names, sizeof names, f.name[i]);
			if (!cat(p, sizeof p, KITJ_SAVES_DIR, "/", names, NULL)) return KITJ_BAD_ARG;
			f.max = *max;
			r = j->fs->list(j->fs->ctx, p, cb_undo_names, &f);
			if (r != KITJ_FS_OK && r != KITJ_FS_NOENT) return KITJ_IO;
			*max = f.max;
		}
	}
	return KITJ_OK;
}

kitj_rc kitj_alloc_seq(kitj *j, uint32_t *seq)
{
	uint32_t m; kitj_rc rc = scan_seq_folders(j, &m);
	if (rc != KITJ_OK) return rc;
	if (j->max_seq > m) m = j->max_seq;
	if (m >= 999999999u) return KITJ_TOO_BIG;
	*seq = m + 1;
	return KITJ_OK;
}

int kitj_write_allowed(const kitj *j, const char *target)
{
	unsigned i;
	for (i = 0; i < j->nrecs; i++) if (j->recs[i].unsure && strcmp(j->recs[i].target, target) == 0) return 0;
	return 1;
}

/* ------------------------------------------------------------------------------------------ archive lines */
kitj_rc kitj_archive_begin(kitj *j, uint32_t seq, const char *op, const char *title, const char *kind,
                           uint32_t fresh, const char *pre_manifest_sha, uint32_t copy)
{
	lb l; kitj_rc rc;
	if (!op || !is_word(op, 1, 16, 1) || !title || strlen(title) != 16 || !kind || (strcmp(kind, "save") != 0 && strcmp(kind, "ext") != 0)) return KITJ_BAD_ARG;
	if (pre_manifest_sha && !is_hex64(pre_manifest_sha)) return KITJ_BAD_ARG;
	if (seq == 0) return KITJ_BAD_ARG;
	l.n = 0; l.bad = 0;
	lb_put(&l, "abegin "); lb_num(&l, seq); lb_put(&l, " "); lb_put(&l, op); lb_put(&l, " "); lb_put(&l, title);
	lb_put(&l, " "); lb_put(&l, kind); lb_put(&l, " fresh="); lb_num(&l, fresh);
	lb_put(&l, " pre=manifest:"); lb_put(&l, pre_manifest_sha ? pre_manifest_sha : "none");
	lb_put(&l, " copy="); lb_num(&l, copy);
	rc = append_line(j, &l);
	if (rc != KITJ_OK) return rc;
	return kitj_load(j);
}

kitj_rc kitj_archive_end(kitj *j, uint32_t seq, const char *word, const char *manifest_sha)
{
	lb l; kitj_rc rc;
	if (seq == 0) return KITJ_BAD_ARG; /* as archive_begin: a seq is never 0 */
	if (!word || (strcmp(word, "OK") != 0 && strcmp(word, "FAILED") != 0 && strcmp(word, "UNCHANGED") != 0 && strcmp(word, "UNSURE") != 0)) return KITJ_BAD_ARG;
	if (manifest_sha && !is_hex64(manifest_sha)) return KITJ_BAD_ARG;
	l.n = 0; l.bad = 0;
	lb_put(&l, "aend "); lb_num(&l, seq); lb_put(&l, " "); lb_put(&l, word);
	if (manifest_sha) { lb_put(&l, " manifest:"); lb_put(&l, manifest_sha); }
	rc = append_line(j, &l);
	if (rc != KITJ_OK) return rc;
	return kitj_load(j);
}

/* ------------------------------------------------------------------------------------- the seven steps */
static int path_ok(const kitj *j, const char *p) { return j->path_ok && j->path_ok(j->ok_user, p) != 0; }

static int seq_paths(char *dir, char *backup, char *backup_tmp, size_t cap, uint32_t seq)
{
	char n[12];
	u2s(seq, n);
	return cat(dir, cap, KITJ_UNDO_DIR, "/", n, NULL) && cat(backup, cap, dir, "/backup", NULL, NULL) &&
	       cat(backup_tmp, cap, dir, "/backup.tmp", NULL, NULL);
}

static int parent_of(const char *p, char *out, size_t cap)
{
	size_t n = strlen(p);
	while (n > 1 && p[n - 1] != '/') n--;
	if (n <= 1) return 0;
	n--; /* drop the slash */
	if (n == 0 || n >= cap) return 0;
	memcpy(out, p, n); out[n] = 0;
	return 1;
}

static kitj_rc fail_end(kitj *j, uint32_t seq)
{
	kitj_rc rc = line_seq(j, "end", seq, "FAILED");
	return rc;
}

kitj_rc kitj_write_file(kitj *j, uint32_t seq, const char *op, const char *run, const char *target, const char *src_path)
{
	const kitj_fs *fs = j->fs;
	char dir[300], backup[300], backup_tmp[300], ktmp[300], pre[65], nw[65], got[65];
	int t_exists = 0, t_dir = 0, new_absent = !src_path, pre_absent;
	char anc[MAX_ANC][KITJ_PATH_MAX + 1]; unsigned nanc = 0, i; lb l; kitj_rc rc; char p[KITJ_PATH_MAX + 1];

	if (seq == 0 || !op || !is_word(op, 1, 16, 1) || !run || !is_word(run, 1, 16, 0) || !target || !is_abs_path(target)) return KITJ_BAD_ARG;
	if (!seq_paths(dir, backup, backup_tmp, sizeof dir, seq) || !cat(ktmp, sizeof ktmp, target, ".kit-tmp", NULL, NULL)) return KITJ_BAD_ARG;
	/* the second wall, before anything is touched */
	if (!path_ok(j, target) || !path_ok(j, ktmp) || !path_ok(j, backup) || !path_ok(j, backup_tmp)) return KITJ_PATH_REFUSED;
	if (j->full) return KITJ_FULL;
	if (!kitj_write_allowed(j, target)) return KITJ_UNSURE;
	if (find_rec(j, seq)) return KITJ_SEQ_TAKEN;
	t_exists = fexists(fs, dir, NULL);
	if (t_exists < 0) return KITJ_IO;
	if (t_exists) return KITJ_SEQ_TAKEN;
	if (j->nrecs >= KITJ_MAX_RECS) return KITJ_TOO_BIG;

	t_exists = fexists(fs, target, &t_dir);
	if (t_exists < 0) return KITJ_IO;
	if (t_exists && t_dir) return KITJ_PATH_REFUSED;
	pre_absent = !t_exists;
	if (t_exists && kitj_hash_file(fs, target, pre, NULL) != KITJ_OK) return KITJ_IO;
	if (src_path) {
		int sd = 0;
		if (fexists(fs, src_path, &sd) != 1 || sd) return KITJ_IO;
		if (kitj_hash_file(fs, src_path, nw, NULL) != KITJ_OK) return KITJ_IO;
	}
	/* folders the kit will create, top first */
	{
		char cur[KITJ_PATH_MAX + 1]; unsigned k;
		scopy(cur, sizeof cur, target);
		while (parent_of(cur, p, sizeof p)) {
			int d = 0, e = fexists(fs, p, &d);
			if (e < 0) return KITJ_IO;
			if (e) { if (!d) return KITJ_PATH_REFUSED; break; }
			if (nanc >= MAX_ANC) return KITJ_TOO_BIG;
			if (!path_ok(j, p)) return KITJ_PATH_REFUSED;
			scopy(anc[nanc++], sizeof anc[0], p);
			scopy(cur, sizeof cur, p);
		}
		(void)k;
	}
	if (j->nmk + nanc > KITJ_MAX_MKDIR) return KITJ_TOO_BIG;

	/* 1. begin, then the folders, each line durable before its step */
	l.n = 0; l.bad = 0;
	lb_put(&l, "begin "); lb_num(&l, seq); lb_put(&l, " "); lb_put(&l, op); lb_put(&l, " "); lb_put(&l, target);
	lb_put(&l, pre_absent ? " pre=absent" : " pre=sha256:"); if (!pre_absent) lb_put(&l, pre);
	lb_put(&l, new_absent ? " new=absent" : " new=sha256:"); if (!new_absent) lb_put(&l, nw);
	lb_put(&l, " run="); lb_put(&l, run);
	rc = append_line(j, &l);
	if (rc != KITJ_OK) return rc;
	for (i = nanc; i > 0; i--) {
		l.n = 0; l.bad = 0;
		lb_put(&l, "mkdir "); lb_num(&l, seq); lb_put(&l, " "); lb_put(&l, anc[i - 1]);
		rc = append_line(j, &l);
		if (rc != KITJ_OK) return rc;
		if (fs->mkdir(fs->ctx, anc[i - 1]) != KITJ_FS_OK) return KITJ_IO;
	}
	if (ensure_dir(fs, KITJ_UNDO_DIR) != KITJ_FS_OK) return KITJ_IO;
	{
		int r = fs->mkdir(fs->ctx, dir);
		if (r == KITJ_FS_EXISTS) return KITJ_SEQ_TAKEN;
		if (r != KITJ_FS_OK) return KITJ_IO;
	}
	/* 2 and 3. the backup, read back */
	if (t_exists) {
		if (copy_hash(fs, target, backup_tmp, got) != KITJ_OK) return KITJ_IO;
		if (fs->rename(fs->ctx, backup_tmp, backup) != KITJ_FS_OK) return KITJ_IO;
		if (kitj_hash_file(fs, backup, got, NULL) != KITJ_OK) return KITJ_IO;
		if (strcmp(got, pre) != 0) {
			if (fs->remove(fs->ctx, backup) != KITJ_FS_OK) return KITJ_IO; /* the bad copy stays in undo/<seq>/ for good and nothing reads it (no `saved` line vouches for it); the line stays open and the next undo closes it */
			rc = fail_end(j, seq);
			return rc != KITJ_OK ? rc : KITJ_BACKUP_BAD;
		}
		l.n = 0; l.bad = 0;
		lb_put(&l, "saved "); lb_num(&l, seq); lb_put(&l, " sha256:"); lb_put(&l, pre);
		rc = append_line(j, &l);
		if (rc != KITJ_OK) return rc;
	}
	/* 4. the new bytes to T.kit-tmp, hashed in the same pass */
	if (!new_absent) {
		if (copy_hash(fs, src_path, ktmp, got) != KITJ_OK) return KITJ_IO;
		if (strcmp(got, nw) != 0) {
			if (fs->remove(fs->ctx, ktmp) != KITJ_FS_OK) return KITJ_IO;
			rc = fail_end(j, seq);
			return rc != KITJ_OK ? rc : KITJ_SOURCE_CHANGED;
		}
	}
	/* 5 and 6. delete T (FAT's rename does not replace), rename */
	{
		int e = fexists(fs, target, NULL);
		if (e < 0 || (e && fs->remove(fs->ctx, target) != KITJ_FS_OK)) return KITJ_IO;
	}
	if (!new_absent && fs->rename(fs->ctx, ktmp, target) != KITJ_FS_OK) return KITJ_IO;
	/* 7. */
	rc = line_seq(j, "end", seq, "OK");
	if (rc != KITJ_OK) return rc;
	return kitj_load(j);
}

/* -------------------------------------------------------------------------------------------------- undo */
static int undoable(const kitj_rec *r)
{
	return r->begun && !r->is_archive && !r->undone && !r->cleared && r->end != 2;
}
static int run_scoped(const char *op) { return strcmp(op, "locale") == 0 || strcmp(op, "mod_write") == 0; }

/* the undo of one seq by the hash rules. Works on a copy, so the caller's reload cannot invalidate it. */
static kitj_rc undo_one(kitj *j, uint32_t seq, int *became_unsure)
{
	const kitj_fs *fs = j->fs;
	kitj_rec r; const kitj_rec *src = find_rec_c(j, seq);
	char dir[300], backup[300], backup_tmp[300], ktmp[300], ht[65], got[65];
	int t_exists, t_dir = 0, at_pre, at_new, gap, unsure = 0; unsigned i; kitj_rc rc;

	*became_unsure = 0;
	if (!src || !undoable(src)) return src ? KITJ_OK : KITJ_NO_SEQ;
	r = *src;
	if (!seq_paths(dir, backup, backup_tmp, sizeof dir, seq) || !cat(ktmp, sizeof ktmp, r.target, ".kit-tmp", NULL, NULL)) unsure = 1;
	/* B1: every path an undo touches is checked first, by the write list's own function */
	if (!unsure && (!path_ok(j, r.target) || !path_ok(j, ktmp) || !path_ok(j, backup) || !path_ok(j, backup_tmp))) unsure = 1;
	for (i = 0; !unsure && i < j->nmk; i++) if (j->mk[i].seq == seq && !path_ok(j, j->mk[i].path)) unsure = 1;
	if (unsure) goto mark_unsure;

	if (!r.undo_started) { rc = line_seq(j, "undo", seq, NULL); if (rc != KITJ_OK) return rc; }
	t_exists = fexists(fs, r.target, &t_dir);
	if (t_exists < 0) return KITJ_IO; /* a failed stat is not "absent": never write undone on a guess */
	if (t_exists && t_dir) goto mark_unsure;
	ht[0] = 0;
	if (t_exists && kitj_hash_file(fs, r.target, ht, NULL) != KITJ_OK) return KITJ_IO;
	at_pre = r.pre_absent ? !t_exists : (t_exists && strcmp(ht, r.pre) == 0);
	at_new = r.new_absent ? !t_exists : (t_exists && strcmp(ht, r.nw) == 0);
	gap = !t_exists && !r.pre_absent && r.saved && !r.new_absent; /* between step 5 and 6 */
	if (!at_pre) {
		if (!(at_new || gap)) goto mark_unsure; /* neither ours nor the old one: a hand edit */
		if (r.pre_absent) {
			if (fs->remove(fs->ctx, r.target) != KITJ_FS_OK) return KITJ_IO;
		} else {
			/* restore: only with a saved line whose backup hashes right now */
			if (!r.saved || strcmp(r.saved_hash, r.pre) != 0) goto mark_unsure;
			{ int be = fexists(fs, backup, NULL); if (be < 0) return KITJ_IO; if (!be) goto mark_unsure; }
			if (kitj_hash_file(fs, backup, got, NULL) != KITJ_OK) return KITJ_IO;
			if (strcmp(got, r.pre) != 0) goto mark_unsure;
			if (copy_hash(fs, backup, ktmp, got) != KITJ_OK) return KITJ_IO;
			if (strcmp(got, r.pre) != 0) { fs->remove(fs->ctx, ktmp); goto mark_unsure; }
			if (t_exists && fs->remove(fs->ctx, r.target) != KITJ_FS_OK) return KITJ_IO;
			if (fs->rename(fs->ctx, ktmp, r.target) != KITJ_FS_OK) return KITJ_IO;
			if (kitj_hash_file(fs, r.target, got, NULL) != KITJ_OK) return KITJ_IO;
			if (strcmp(got, r.pre) != 0) goto mark_unsure;
		}
	}
	/* leftovers of this seq, then its folders newest first, only when empty */
	{
		int e = fexists(fs, ktmp, NULL);
		if (e < 0 || (e && fs->remove(fs->ctx, ktmp) != KITJ_FS_OK)) return KITJ_IO;
		e = fexists(fs, backup_tmp, NULL);
		if (e < 0 || (e && fs->remove(fs->ctx, backup_tmp) != KITJ_FS_OK)) return KITJ_IO;
	}
	for (i = j->nmk; i > 0; i--) {
		const kitj_mk *m = &j->mk[i - 1]; int d = 0, e;
		if (m->seq != seq) continue;
		e = fexists(fs, m->path, &d);
		if (e < 0) return KITJ_IO;
		if (!e || !d) continue;
		/* a folder with something in it stays; the FS cannot tell a full folder from an I/O error on remove, so a
		 * failed removal is left (the plan: "only if empty") */
		(void)fs->remove(fs->ctx, m->path);
	}
	return line_seq(j, "undone", seq, NULL);

mark_unsure:
	*became_unsure = 1;
	if (!r.unsure) { rc = line_seq(j, "unsure", seq, NULL); if (rc != KITJ_OK) return rc; }
	return KITJ_UNSURE;
}

/* seqs to undo for a start or a status view: open begins, and run-scoped ones of another run; newest first;
 * skipping the open unsure seqs and every older seq on their T (S8) */
static unsigned select_start(const kitj *j, const char *run, uint32_t *out, unsigned cap, unsigned *skipped)
{
	unsigned i, n = 0, k;
	if (skipped) *skipped = 0;
	for (i = j->nrecs; i > 0; i--) {
		const kitj_rec *r = &j->recs[i - 1]; int blocked = 0;
		if (!undoable(r)) continue;
		if (!(r->end == 0 || (run_scoped(r->op) && strcmp(r->run, run) != 0))) continue;
		if (r->unsure) { if (skipped) (*skipped)++; continue; }
		for (k = 0; k < j->nrecs; k++)
			if (j->recs[k].unsure && j->recs[k].seq > r->seq && strcmp(j->recs[k].target, r->target) == 0) blocked = 1;
		if (blocked) { if (skipped) (*skipped)++; continue; }
		if (n < cap) out[n++] = r->seq;
	}
	return n;
}

/* undo each listed seq (newest first), re-reading the journal after each; a seq that ends unsure blocks the older
 * seqs on its T for the rest of the pass */
static kitj_rc undo_list(kitj *j, const uint32_t *list, unsigned n, kitj_report *rep)
{
	unsigned i, k; kitj_rc rc;
	for (i = 0; i < n; i++) {
		const kitj_rec *r = find_rec_c(j, list[i]); int blocked = 0, unsure = 0;
		if (!r || !undoable(r)) continue;
		for (k = 0; k < j->nrecs; k++)
			if (j->recs[k].unsure && j->recs[k].seq > r->seq && strcmp(j->recs[k].target, r->target) == 0) blocked = 1;
		if (blocked || r->unsure) { if (rep) rep->skipped++; continue; }
		rc = undo_one(j, list[i], &unsure);
		/* K10-FIX5: count when undo_one marked the seq, whatever rc says: an append that fails AFTER its bytes reached
		 * the card (fsync or close) leaves the `unsure` line there with rc KITJ_IO, and that seq must still be answered */
		if (rc == KITJ_UNSURE || unsure) {
			if (rep) { rep->unsure_new++; if (!rep->first_unsure) rep->first_unsure = list[i]; }
			if (rc != KITJ_UNSURE) return rc;
		} else if (rc != KITJ_OK) return rc;
		else if (rep) rep->undone++;
		rc = kitj_load(j);
		if (rc != KITJ_OK) return rc;
	}
	return KITJ_OK;
}

kitj_rc kitj_undo_seq(kitj *j, uint32_t seq)
{
	int u; kitj_rc rc = undo_one(j, seq, &u), rl;
	if (rc == KITJ_NO_SEQ) return rc;
	rl = kitj_load(j);
	if (u) return KITJ_UNSURE; /* K10-FIX5: marked, even when the line's own append then reported an error */
	return rc != KITJ_OK ? rc : rl;
}

kitj_rc kitj_undo_from(kitj *j, uint32_t seq, kitj_report *rep)
{
	uint32_t list[KITJ_MAX_RECS]; unsigned i, n = 0; const kitj_rec *s = find_rec_c(j, seq); char target[KITJ_PATH_MAX + 1];
	if (rep) memset(rep, 0, sizeof *rep);
	if (!s || s->is_archive) return KITJ_NO_SEQ;
	scopy(target, sizeof target, s->target);
	for (i = j->nrecs; i > 0; i--) {
		const kitj_rec *r = &j->recs[i - 1];
		if (r->seq >= seq && undoable(r) && strcmp(r->target, target) == 0) list[n++] = r->seq;
	}
	return undo_list(j, list, n, rep);
}

kitj_rc kitj_undo_range(kitj *j, uint32_t first, uint32_t last, kitj_report *rep)
{
	uint32_t list[KITJ_MAX_RECS]; unsigned i, n = 0;
	if (rep) memset(rep, 0, sizeof *rep);
	for (i = j->nrecs; i > 0; i--) {
		const kitj_rec *r = &j->recs[i - 1];
		if (r->seq >= first && r->seq <= last && undoable(r)) list[n++] = r->seq;
	}
	return undo_list(j, list, n, rep);
}

kitj_rc kitj_undo_all(kitj *j, kitj_report *rep)
{
	uint32_t list[KITJ_MAX_RECS]; unsigned i, n = 0;
	if (rep) memset(rep, 0, sizeof *rep);
	for (i = j->nrecs; i > 0; i--) if (undoable(&j->recs[i - 1])) list[n++] = j->recs[i - 1].seq;
	return undo_list(j, list, n, rep);
}

kitj_rc kitj_ack_unsure(kitj *j, uint32_t seq)
{
	const kitj_rec *r = find_rec_c(j, seq); kitj_rc rc;
	if (!r || !r->unsure) return KITJ_NO_SEQ;
	rc = line_seq(j, "cleared", seq, NULL);
	if (rc != KITJ_OK) return rc;
	return kitj_load(j);
}

void kitj_status_view(const kitj *j, const char *run, kitj_status *out)
{
	unsigned i;
	memset(out, 0, sizeof *out);
	out->last_req = j->last_req;
	for (i = 0; i < j->nrecs; i++)
		if (j->recs[i].unsure && out->n_unsure < KITJ_MAX_SEQS_OUT) out->unsure[out->n_unsure++] = j->recs[i].seq;
	out->n_would = select_start(j, run, out->would_undo, KITJ_MAX_SEQS_OUT, NULL);
}

size_t kitj_tail(kitj *j, unsigned n, char *buf, size_t cap)
{
	uint8_t raw[4096]; uint32_t size = 0, off, got = 0, i; size_t end, start, len; unsigned lines = 0;
	if (cap == 0) return 0;
	buf[0] = 0;
	if (!j->exists || j->fs->stat(j->fs->ctx, KITJ_JOURNAL, NULL, &size) != KITJ_FS_OK || size == 0) return 0;
	off = size > sizeof raw ? size - (uint32_t)sizeof raw : 0;
	if (j->fs->read(j->fs->ctx, KITJ_JOURNAL, off, raw, sizeof raw, &got) != KITJ_FS_OK) return 0;
	end = got;
	while (end > 0 && raw[end - 1] == '\n') end--;
	start = end;
	for (i = (uint32_t)end; i > 0; i--) {
		if (raw[i - 1] == '\n') { if (lines + 1 >= n) break; lines++; }
		start = i - 1;
	}
	len = end - start;
	if (len + 1 > cap) { start += len + 1 - cap; len = cap - 1; }
	memcpy(buf, raw + start, len); buf[len] = 0;
	return len;
}

/* ------------------------------------------------------------------------ rotation (S3, N11) and recovery */
typedef struct { const kitj_fs *fs; char out[2048]; size_t n; int started; kitj_rc rc; const kitj *j; int req_done; } wstate;

static int w_flush(wstate *w)
{
	int r;
	if (!w->n && w->started) return 0;
	r = w->started ? w->fs->append(w->fs->ctx, KITJ_JOURNAL_TMP, (const uint8_t *)w->out, (uint32_t)w->n)
	               : w->fs->write_new(w->fs->ctx, KITJ_JOURNAL_TMP, (const uint8_t *)w->out, (uint32_t)w->n);
	w->started = 1; w->n = 0;
	return r;
}

/* does this line stay? tokens: kind, seq or req number */
static int keep_line(wstate *w, const char *text)
{
	char tmp[KITJ_LINE_MAX]; char *t[MAX_TOK]; int n; uint32_t seq; const kitj_rec *r;
	scopy(tmp, sizeof tmp, text);
	n = tokenize(tmp, t, MAX_TOK);
	if (n < 2 || !parse_dec(t[1], &seq)) return 0;
	if (strcmp(t[0], "req") == 0) {
		if (seq != w->j->last_req || w->req_done) return 0;
		w->req_done = 1;
		return 1;
	}
	r = find_rec_c(w->j, seq);
	return r && !r->drop;
}

static int w_cb(void *u, const kj_line *L)
{
	wstate *w = u; size_t tl; char text[KITJ_LINE_MAX];
	if (!L->complete || !line_crc_ok(L, &tl)) return 0; /* the torn last line is not copied */
	memcpy(text, L->s, tl); text[tl] = 0;
	if (!keep_line(w, text)) return 0;
	if (w->n + L->n + 1 > sizeof w->out && w_flush(w) != KITJ_FS_OK) return KITJ_IO;
	memcpy(w->out + w->n, L->s, L->n); w->n += L->n; w->out[w->n++] = '\n';
	return 0;
}

static int verify_cb(void *u, const kj_line *L)
{
	size_t tl; (void)u;
	return (L->complete && line_crc_ok(L, &tl)) ? 0 : KITJ_DAMAGED;
}

static int dir_names_cb(void *u, const char *name, int is_dir)
{
	struct { char n[40][24]; unsigned c; } *s = u; (void)is_dir;
	if (s->c < 40 && strlen(name) < 24) scopy(s->n[s->c++], 24, name);
	return 0;
}

/* remove undo/<seq>/ and what is in it */
static void remove_seq_folder(kitj *j, uint32_t seq)
{
	char dir[300], b[300], b2[300]; struct { char n[40][24]; unsigned c; } s; unsigned i; char nm[12];
	if (!seq_paths(dir, b, b2, sizeof dir, seq)) return;
	memset(&s, 0, sizeof s);
	if (j->fs->list(j->fs->ctx, dir, dir_names_cb, &s) != KITJ_FS_OK) return;
	for (i = 0; i < s.c; i++) {
		if (cat(b, sizeof b, dir, "/", s.n[i], NULL)) j->fs->remove(j->fs->ctx, b);
	}
	j->fs->remove(j->fs->ctx, dir);
	(void)nm;
}

/* which seqs the rotation may drop (N11): undone, cleared or FAILED, of a run older than the last 8, never the
 * largest seq, never an open unsure or begin or an archive op */
static unsigned mark_drops(kitj *j)
{
	char runs[KITJ_MAX_RECS][17]; unsigned nr = 0, i, k, ndrop = 0;
	for (i = 0; i < j->nrecs; i++) {
		kitj_rec *r = &j->recs[i];
		int seen = 0;
		r->drop = 0;
		if (r->is_archive || !r->begun) continue;
		for (k = 0; k < nr; k++) if (strcmp(runs[k], r->run) == 0) { seen = 1; break; }
		if (!seen) scopy(runs[nr++], 17, r->run);
	}
	for (i = 0; i < j->nrecs; i++) {
		kitj_rec *r = &j->recs[i]; int recent = 0;
		if (r->is_archive || !r->begun || r->seq == j->max_seq || r->unsure) continue;
		if (!(r->undone || r->cleared || r->end == 2)) continue;
		for (k = nr > KITJ_KEEP_RUNS ? nr - KITJ_KEEP_RUNS : 0; k < nr; k++) if (strcmp(runs[k], r->run) == 0) recent = 1;
		if (recent) continue;
		r->drop = 1; ndrop++;
	}
	return ndrop;
}

static kitj_rc rewrite_journal(kitj *j)
{
	wstate w; int r; unsigned i; uint32_t gone[KITJ_MAX_RECS]; unsigned ng = 0;
	memset(&w, 0, sizeof w);
	w.fs = j->fs; w.j = j;
	for (i = 0; i < j->nrecs; i++) if (j->recs[i].drop) gone[ng++] = j->recs[i].seq;
	r = iter_lines(j->fs, KITJ_JOURNAL, w_cb, &w, NULL);
	if (r != 0) return KITJ_IO;
	if (w_flush(&w) != KITJ_FS_OK) return KITJ_IO;
	/* the new journal must be whole before the old one goes (S3) */
	if (iter_lines(j->fs, KITJ_JOURNAL_TMP, verify_cb, NULL, NULL) != 0) return KITJ_IO;
	if (j->fs->remove(j->fs->ctx, KITJ_JOURNAL) != KITJ_FS_OK) return KITJ_IO;
	if (j->fs->rename(j->fs->ctx, KITJ_JOURNAL_TMP, KITJ_JOURNAL) != KITJ_FS_OK) return KITJ_IO;
	for (i = 0; i < ng; i++) remove_seq_folder(j, gone[i]);
	return KITJ_OK;
}

static int res_cb(void *u, const char *name, int is_dir)
{
	struct { char n[64][24]; unsigned c; uint32_t last; } *s = u; uint32_t v; char num[16]; size_t l = strlen(name);
	if (is_dir || l < 9 || l > 22 || strncmp(name, "res-", 4) != 0 || strcmp(name + l - 4, ".txt") != 0) return 0;
	if (l - 8 >= sizeof num) return 0;
	memcpy(num, name + 4, l - 8); num[l - 8] = 0;
	if (!parse_dec(num, &v) || v + KITJ_KEEP_RES > s->last) return 0;
	if (s->c < 64) scopy(s->n[s->c++], 24, name);
	return 0;
}

static void prune_results(kitj *j)
{
	struct { char n[64][24]; unsigned c; uint32_t last; } s; unsigned i; char p[64];
	if (j->last_req <= KITJ_KEEP_RES) return;
	memset(&s, 0, sizeof s); s.last = j->last_req;
	if (j->fs->list(j->fs->ctx, KITJ_ROOT, res_cb, &s) != KITJ_FS_OK) return;
	for (i = 0; i < s.c; i++) if (cat(p, sizeof p, KITJ_ROOT, "/", s.n[i], NULL)) j->fs->remove(j->fs->ctx, p);
}

/* S3: the crash gap of the rotation */
static kitj_rc recover(kitj *j)
{
	const kitj_fs *fs = j->fs; int have_j = fexists(fs, KITJ_JOURNAL, NULL), have_t = fexists(fs, KITJ_JOURNAL_TMP, NULL);
	if (have_j < 0 || have_t < 0) return KITJ_IO;
	if (have_j) {
		if (have_t && fs->remove(fs->ctx, KITJ_JOURNAL_TMP) != KITJ_FS_OK) return KITJ_IO; /* a rotation that died before its delete */
		return KITJ_OK;
	}
	if (have_t) {
		kitj_rc rc = parse_file(j, KITJ_JOURNAL_TMP);
		if (rc != KITJ_OK) return rc == KITJ_IO ? rc : KITJ_DAMAGED;
		if (j->torn_tail) return KITJ_DAMAGED;
		if (fs->rename(fs->ctx, KITJ_JOURNAL_TMP, KITJ_JOURNAL) != KITJ_FS_OK) return KITJ_IO;
		return KITJ_OK;
	}
	{
		uint32_t m; kitj_rc rc = scan_seq_folders(j, &m);
		if (rc != KITJ_OK) return rc;
		if (m) return KITJ_DAMAGED; /* a lost journal, never a fresh one */
	}
	return KITJ_OK;
}

kitj_rc kitj_start(kitj *j, kitj_start_kind kind, const char *run, kitj_report *rep)
{
	kitj_rc rc; uint32_t list[KITJ_MAX_RECS]; unsigned n;
	if (rep) memset(rep, 0, sizeof *rep);
	if (!run || !is_word(run, 1, 16, 0)) return KITJ_BAD_ARG;
	rc = recover(j);
	if (rc != KITJ_OK) return rc;
	j->full = 0;
	rc = kitj_load(j);
	if (rc != KITJ_OK) return rc;
	if (j->exists && j->torn_tail) { /* the torn last line goes first: nothing may be appended after it (N5) */
		unsigned i;
		for (i = 0; i < j->nrecs; i++) j->recs[i].drop = 0;
		rc = rewrite_journal(j);
		if (rc != KITJ_OK) return rc;
		rc = kitj_load(j);
		if (rc != KITJ_OK) return rc;
	}
	if (kind != KITJ_START_STATUS) {
		unsigned skipped = 0;
		n = select_start(j, run, list, KITJ_MAX_RECS, &skipped);
		if (rep) rep->skipped += skipped;
		rc = undo_list(j, list, n, rep);
		if (rc != KITJ_OK) return rc;
	}
	/* the journal's own housekeeping: a torn tail, the seqs older than 8 runs (N11), old results */
	if (j->exists && mark_drops(j) > 0) {
		rc = rewrite_journal(j);
		if (rc != KITJ_OK) return rc;
		rc = kitj_load(j);
		if (rc != KITJ_OK) return rc;
	}
	prune_results(j);
	j->full = j->file_size > KITJ_FULL_BYTES;
	return KITJ_OK;
}

/* ---------------------------------------------------------------------------------------------- requests */
uint32_t kitj_pick_request(const kitj *j, const uint32_t *ns, size_t count)
{
	uint32_t best = 0; size_t i;
	for (i = 0; i < count; i++) if (ns[i] > j->last_req && (best == 0 || ns[i] < best)) best = ns[i];
	return best;
}

kitj_rc kitj_req_begin(kitj *j, uint32_t n)
{
	kitj_rc rc;
	if (n == 0 || n <= j->last_req) return KITJ_BAD_ARG;
	rc = line_seq(j, "req", n, NULL);
	return rc != KITJ_OK ? rc : kitj_load(j);
}

static int req_path(char *dst, size_t cap, const char *dir, uint32_t n, const char *ext)
{
	char num[12], name[24];
	u2s(n, num);
	return cat(name, sizeof name, "/req-", num, ext, NULL) && cat(dst, cap, dir, name, NULL, NULL);
}

kitj_rc kitj_req_done(kitj *j, uint32_t n)
{
	char a[64], b[64];
	if (!req_path(a, sizeof a, KITJ_INBOX, n, ".txt") || !req_path(b, sizeof b, KITJ_INBOX, n, ".done")) return KITJ_BAD_ARG;
	return j->fs->rename(j->fs->ctx, a, b) == KITJ_FS_OK ? KITJ_OK : KITJ_IO;
}

typedef struct { uint32_t n[64]; unsigned c; uint32_t last; } reqlist;

static int req_cb(void *u, const char *name, int is_dir)
{
	reqlist *s = u; size_t l = strlen(name); char num[16]; uint32_t v;
	if (is_dir || l < 9 || l > 20 || strncmp(name, "req-", 4) != 0 || strcmp(name + l - 4, ".txt") != 0) return 0;
	memcpy(num, name + 4, l - 8); num[l - 8] = 0;
	if (parse_dec(num, &v) && v <= s->last && s->c < 64) s->n[s->c++] = v;
	return 0;
}

kitj_rc kitj_answer_replays(kitj *j, unsigned *answered)
{
	const kitj_fs *fs = j->fs; reqlist s; unsigned i;
	memset(&s, 0, sizeof s); s.last = j->last_req;
	if (answered) *answered = 0;
	if (fs->list(fs->ctx, KITJ_INBOX, req_cb, &s) != KITJ_FS_OK) return KITJ_OK; /* no inbox: nothing to answer */
	for (i = 0; i < s.c; i++) {
		uint32_t m = s.n[i]; char rp[64], stale[64], res[64], tmp[72], num[12]; uint8_t raw[KITREQ_MAX_FILE]; uint32_t got = 0;
		kitreq q; uint32_t req_crc = 0; lb l; char hx[9], body[320]; size_t bl; int have_res;
		if (!req_path(rp, sizeof rp, KITJ_INBOX, m, ".txt") || !req_path(stale, sizeof stale, KITJ_INBOX, m, ".stale")) continue;
		u2s(m, num);
		if (!cat(res, sizeof res, KITJ_ROOT "/res-", num, "-replayed.txt", NULL) || !cat(tmp, sizeof tmp, res, ".tmp", NULL, NULL)) continue;
		have_res = fexists(fs, res, NULL);
		if (have_res < 0) return KITJ_IO;
		if (!have_res) {
			if (fs->read(fs->ctx, rp, 0, raw, sizeof raw, &got) == KITJ_FS_OK && kitreq_parse(raw, got, m, &q) == KITREQ_OK)
				req_crc = q.request_crc;
			l.n = 0; l.bad = 0;
			lb_put(&l, "KIT1\nid="); lb_num(&l, m);
			lb_put(&l, "\nresult=REFUSED\nreason=req_replayed\ndetail=the request number is at or below the last one run\nlast_req=");
			lb_num(&l, j->last_req);
			hex8(req_crc, hx); hx[8] = 0;
			lb_put(&l, "\nreq_crc="); lb_put(&l, hx); lb_put(&l, "\n");
			if (l.bad) continue;
			hex8(crc32_of((const uint8_t *)l.b, l.n), hx);
			bl = l.n; memcpy(body, l.b, bl); memcpy(body + bl, "crc=", 4); memcpy(body + bl + 4, hx, 8); body[bl + 12] = '\n';
			if (ensure_dir(fs, KITJ_ROOT) != KITJ_FS_OK) return KITJ_IO;
			if (fs->write_new(fs->ctx, tmp, (const uint8_t *)body, (uint32_t)(bl + 13)) != KITJ_FS_OK) return KITJ_IO;
			if (fs->rename(fs->ctx, tmp, res) != KITJ_FS_OK) return KITJ_IO;
		}
		{ int se = fexists(fs, stale, NULL); if (se < 0 || (se && fs->remove(fs->ctx, stale) != KITJ_FS_OK)) return KITJ_IO; }
		if (fs->rename(fs->ctx, rp, stale) != KITJ_FS_OK) return KITJ_IO;
		if (answered) (*answered)++;
	}
	return KITJ_OK;
}
