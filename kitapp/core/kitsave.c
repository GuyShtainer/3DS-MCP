/* SPDX-License-Identifier: GPL-3.0-or-later
 * The kit app's save copies and archive ops. See kitsave.h for the layout and the rules; each rule here is the one
 * KIT-PLAN 2.K10 writes, with its review id beside it. No heap, no libctru, no clock, no secure-value call, no save
 * crypto: archives are opened only through the kitsave_arch table (the console's own FS service).
 */
#include "kitsave.h"

#include <string.h>

#include "kitrules.h"
#include "../../rosalina-mcp/src/core/sha256.h"

#define KS_MAGIC "3ds-mcp-kit-" "manifest 1"
#define KS_ARCH_CALL ((kitsave_rc)(KS__COUNT + 1)) /* internal: an archive call failed, the code is in a fscode */
#define MAX_OPEN 64u

/* ------------------------------------------------------------------------------------------ small text */
static void scopy(char *dst, size_t cap, const char *s)
{
	size_t n = strlen(s);
	if (n >= cap) n = cap - 1;
	memcpy(dst, s, n); dst[n] = 0;
}
static int cat(char *dst, size_t cap, const char *a, const char *b, const char *c, const char *d)
{
	const char *p[4]; size_t n = 0, k, i; p[0] = a; p[1] = b; p[2] = c; p[3] = d;
	for (i = 0; i < 4; i++) {
		if (!p[i]) continue;
		k = strlen(p[i]);
		if (n + k + 1 > cap) return 0;
		memcpy(dst + n, p[i], k); n += k;
	}
	dst[n] = 0;
	return 1;
}
static char *u2s(uint32_t v, char *b)
{
	char t[12]; int n = 0, i;
	if (v == 0) t[n++] = '0';
	while (v) { t[n++] = (char)('0' + v % 10); v /= 10; }
	for (i = 0; i < n; i++) b[i] = t[n - 1 - i];
	b[n] = 0;
	return b;
}
static int parse_dec(const char *s, size_t len, uint32_t *out)
{
	uint64_t v = 0; size_t i;
	if (len == 0 || len > 10 || (len > 1 && s[0] == '0')) return 0;
	for (i = 0; i < len; i++) {
		if (s[i] < '0' || s[i] > '9') return 0;
		v = v * 10 + (uint64_t)(s[i] - '0');
	}
	if (v > 0xFFFFFFFFu) return 0;
	*out = (uint32_t)v;
	return 1;
}
static int is_hexn(const char *s, size_t n)
{
	size_t i;
	if (strlen(s) != n) return 0;
	for (i = 0; i < n; i++) {
		char c = s[i];
		if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F'))) return 0;
	}
	return 1;
}
static int all_zero(const char *s) { while (*s) if (*s++ != '0') return 0; return 1; }
static char lc(char c) { return (c >= 'A' && c <= 'Z') ? (char)(c + 32) : c; }
static int ieq(const char *a, const char *b)
{
	while (*a && *b) { if (lc(*a) != lc(*b)) return 0; a++; b++; }
	return *a == *b;
}
static void to_hex(const uint8_t d[32], char out[65])
{
	int i;
	for (i = 0; i < 32; i++) { out[2 * i] = "0123456789abcdef"[d[i] >> 4]; out[2 * i + 1] = "0123456789abcdef"[d[i] & 15]; }
	out[64] = 0;
}
static const char *kind_str(kitsave_kind k) { return k == KS_KIND_EXT ? "ext" : "save"; }

const char *kitsave_rc_word(kitsave_rc rc)
{
	static const char *const w[KS__COUNT] = {
		"ok", "bad_argument", "archive_open_failed", "extdata_id_unknown", "save_copy_foreign", "restore_refused",
		"restore_partial", "archive_unsure", "seq_taken", "journal_full", "journal_error", "fs_error", "copy_bad",
		"save_unsupported", "path_refused"
	};
	return (unsigned)rc < (unsigned)KS__COUNT ? w[rc] : "unknown";
}

kitsave_rc kitsave_init(kitsave *s, kitj *j, const kitj_fs *fs, const kitsave_arch *arch, const char *tag)
{
	size_t n, i;
	if (!s || !j || !fs || !arch || !tag) return KS_BAD_ARG;
	n = strlen(tag);
	if (n < KITSAVE_TAG_MIN || n > KITSAVE_TAG_MAX) return KS_BAD_ARG;
	for (i = 0; i < n; i++) if (!((tag[i] >= '0' && tag[i] <= '9') || (tag[i] >= 'a' && tag[i] <= 'f'))) return KS_BAD_ARG;
	memset(s, 0, sizeof *s);
	s->j = j; s->fs = fs; s->arch = arch;
	scopy(s->tag, sizeof s->tag, tag);
	return KS_OK;
}

/* ------------------------------------------------------------------------------------------ card helpers */
static int pok(const kitsave *s, const char *p) { return s->j->path_ok && s->j->path_ok(s->j->ok_user, p) != 0; }

/* 0 ok, else a kitsave_rc. mkdir of a present folder is fine. */
static kitsave_rc ensure_dir(kitsave *s, const char *p)
{
	int r;
	if (!pok(s, p)) return KS_PATH_REFUSED;
	r = s->fs->mkdir(s->fs->ctx, p);
	return (r == KITJ_FS_OK || r == KITJ_FS_EXISTS) ? KS_OK : KS_IO;
}
static int cdir_of(char *dst, size_t cap, const char *title, uint32_t seq)
{
	char n[12], base[64];
	if (!cat(base, sizeof base, KITJ_SAVES_DIR, "/", title, "/")) return 0;
	return cat(dst, cap, base, u2s(seq, n), NULL, NULL);
}
static int card_hash(const kitsave *s, const char *path, char out[65], uint32_t *size)
{
	return kitj_hash_file(s->fs, path, out, size) == KITJ_OK;
}

/* ------------------------------------------------------------------------------------- archive entries */
static int name_ok(const char *n)
{
	size_t l = strlen(n), i;
	if (l == 0 || l > KITSAVE_PATH_MAX || strcmp(n, ".") == 0 || strcmp(n, "..") == 0) return 0;
	for (i = 0; i < l; i++) if ((unsigned char)n[i] <= 0x20 || (unsigned char)n[i] > 0x7E || n[i] == '/') return 0;
	return 1;
}
/* a whole archive path: absolute, no empty or dot component, plain printable ASCII, at most KITSAVE_PATH_MAX */
static int apath_ok(const char *p, size_t len)
{
	size_t i, start = 1;
	if (len < 2 || len > KITSAVE_PATH_MAX || p[0] != '/' || p[len - 1] == '/') return 0;
	for (i = 1; i <= len; i++) {
		if (i == len || p[i] == '/') {
			size_t cl = i - start;
			if (cl == 0 || (cl == 1 && p[start] == '.') || (cl == 2 && p[start] == '.' && p[start + 1] == '.')) return 0;
			start = i + 1;
		} else if ((unsigned char)p[i] <= 0x20 || (unsigned char)p[i] > 0x7E) return 0;
	}
	return 1;
}

typedef struct { kitsave *s; const char *dir; } ccb;
static int collect_cb(void *u, const char *name, int is_dir, uint32_t size)
{
	ccb *c = u; kitsave *s = c->s; kitsave_ent *e;
	if (!name_ok(name) || s->nent >= KITSAVE_MAX_ENTRIES) { s->unsupported = 1; return 1; }
	e = &s->ent[s->nent];
	if (!(strcmp(c->dir, "/") == 0 ? cat(e->path, sizeof e->path, "/", name, NULL, NULL) : cat(e->path, sizeof e->path, c->dir, "/", name, NULL))) {
		s->unsupported = 1; return 1;
	}
	e->is_dir = is_dir != 0; e->size = is_dir ? 0 : size; e->sha[0] = 0;
	s->nent++;
	return 0;
}
/* every entry below dir, depth first by level; KS_ARCH_CALL (code in *fscode) or KS_UNSUPPORTED on a limit */
static kitsave_rc collect(kitsave *s, void *h, const char *dir, unsigned depth, uint32_t *fscode)
{
	unsigned first = s->nent, last, i; ccb c; uint32_t code; kitsave_rc rc;
	if (depth > KITSAVE_MAX_DEPTH) return KS_UNSUPPORTED;
	c.s = s; c.dir = dir;
	code = s->arch->list(s->arch->ctx, h, dir, collect_cb, &c);
	if (code) { *fscode = code; return KS_ARCH_CALL; }
	if (s->unsupported) return KS_UNSUPPORTED;
	last = s->nent;
	for (i = first; i < last; i++) {
		if (!s->ent[i].is_dir) continue;
		{
			char p[KITSAVE_PATH_MAX + 1];
			scopy(p, sizeof p, s->ent[i].path);
			rc = collect(s, h, p, depth + 1, fscode);
			if (rc != KS_OK) return rc;
		}
	}
	return KS_OK;
}
static void sort_ents(kitsave *s)
{
	unsigned i; int j;
	for (i = 1; i < s->nent; i++) {
		kitsave_ent t = s->ent[i];
		for (j = (int)i - 1; j >= 0 && strcmp(s->ent[j].path, t.path) > 0; j--) s->ent[j + 1] = s->ent[j];
		s->ent[j + 1] = t;
	}
}
static kitsave_rc collect_all(kitsave *s, void *h, uint32_t *fscode)
{
	kitsave_rc rc;
	s->nent = 0; s->unsupported = 0;
	rc = collect(s, h, "/", 0, fscode);
	if (rc == KS_OK) sort_ents(s);
	return rc;
}

/* hash one archive file by reading it; 0 ok, else the FS code in *code */
static int arch_hash(kitsave *s, void *h, const char *path, uint32_t size, char out[65], uint32_t *code)
{
	uint8_t buf[KITSAVE_CHUNK], d[32]; Sha256Ctx c; uint32_t off = 0, got;
	sha256_init(&c);
	for (;;) {
		*code = s->arch->read(s->arch->ctx, h, path, off, buf, KITSAVE_CHUNK, &got);
		if (*code) return 1;
		if (!got) break;
		sha256_update(&c, buf, got); off += got;
		if (off > size) break;
	}
	if (off != size) { *code = 0; return 2; }
	sha256_final(&c, d); to_hex(d, out);
	return 0;
}

/* ------------------------------------------------------------------------------------------ the manifest */
typedef struct { char *b; size_t n, cap; int bad; } mw;
static void mw_put(mw *w, const char *s)
{
	size_t k = strlen(s);
	if (w->bad || w->n + k >= w->cap) { w->bad = 1; return; }
	memcpy(w->b + w->n, s, k); w->n += k;
}
static void mw_num(mw *w, uint32_t v) { char t[12]; mw_put(w, u2s(v, t)); }

static kitsave_rc build_manifest(kitsave *s, const char *title, kitsave_kind kind, uint32_t seq, const char *extid)
{
	mw w; unsigned i;
	w.b = s->mbuf; w.n = 0; w.cap = KITSAVE_MANIFEST_MAX; w.bad = 0;
	mw_put(&w, KS_MAGIC "\ntitle="); mw_put(&w, title);
	mw_put(&w, "\nkind="); mw_put(&w, kind_str(kind));
	mw_put(&w, "\nseq="); mw_num(&w, seq); mw_put(&w, "\n");
	if (kind == KS_KIND_EXT) { mw_put(&w, "extdata="); mw_put(&w, extid); mw_put(&w, "\n"); }
	for (i = 0; i < s->nent; i++) {
		const kitsave_ent *e = &s->ent[i];
		if (e->is_dir) { mw_put(&w, "dir "); mw_put(&w, e->path); mw_put(&w, "\n"); }
		else {
			mw_put(&w, "file "); mw_num(&w, e->size); mw_put(&w, " sha256:"); mw_put(&w, e->sha); mw_put(&w, " "); mw_put(&w, e->path); mw_put(&w, "\n");
		}
	}
	if (w.bad) return KS_UNSUPPORTED;
	s->mlen = (uint32_t)w.n; s->mbuf[w.n] = 0;
	return KS_OK;
}

/* one LF-terminated line at *pos; 0 when there is none */
static int take(const char *b, uint32_t n, uint32_t *pos, const char **ln, size_t *l)
{
	uint32_t i;
	for (i = *pos; i < n; i++) if (b[i] == '\n') { *ln = b + *pos; *l = i - *pos; *pos = i + 1; return 1; }
	return 0;
}
static int starts(const char *ln, size_t l, const char *pre)
{
	size_t k = strlen(pre);
	return l >= k && memcmp(ln, pre, k) == 0;
}
static int hex_run(const char *s, size_t n)
{
	size_t i;
	for (i = 0; i < n; i++) if (!((s[i] >= '0' && s[i] <= '9') || (s[i] >= 'a' && s[i] <= 'f'))) return 0;
	return 1;
}

/* the header: magic, title=, kind=, seq=, (ext) extdata=; fills s->mtitle, mkind, mseq, mext; *pos after it */
static int parse_header(kitsave *s, uint32_t *pos)
{
	const char *b = s->mbuf, *ln; size_t l; uint32_t n = s->mlen;
	*pos = 0;
	s->mtitle[0] = s->mkind[0] = s->mext[0] = 0; s->mseq = 0;
	if (!take(b, n, pos, &ln, &l) || l != strlen(KS_MAGIC) || memcmp(ln, KS_MAGIC, l) != 0) return 0;
	if (!take(b, n, pos, &ln, &l) || l != 22 || !starts(ln, l, "title=")) return 0;
	{ char t[17]; memcpy(t, ln + 6, 16); t[16] = 0; if (!is_hexn(t, 16)) return 0; memcpy(s->mtitle, t, 17); }
	if (!take(b, n, pos, &ln, &l)) return 0;
	if (l == 9 && memcmp(ln, "kind=save", 9) == 0) scopy(s->mkind, sizeof s->mkind, "save");
	else if (l == 8 && memcmp(ln, "kind=ext", 8) == 0) scopy(s->mkind, sizeof s->mkind, "ext");
	else return 0;
	if (!take(b, n, pos, &ln, &l) || !starts(ln, l, "seq=") || !parse_dec(ln + 4, l - 4, &s->mseq)) return 0;
	if (strcmp(s->mkind, "ext") == 0) {
		char t[17];
		if (!take(b, n, pos, &ln, &l) || l != 24 || !starts(ln, l, "extdata=")) return 0;
		memcpy(t, ln + 8, 16); t[16] = 0;
		if (!is_hexn(t, 16)) return 0;
		memcpy(s->mext, t, 17);
	}
	return 1;
}
/* one entry line into *e: 1 ok, 0 at the end of the text, -1 a fault */
static int entry_line(const char *b, uint32_t n, uint32_t *pos, kitsave_ent *e)
{
	const char *ln; size_t l;
	if (*pos >= n) return 0;
	if (!take(b, n, pos, &ln, &l)) return -1;
	e->sha[0] = 0; e->size = 0;
	if (starts(ln, l, "dir ")) {
		if (!apath_ok(ln + 4, l - 4)) return -1;
		memcpy(e->path, ln + 4, l - 4); e->path[l - 4] = 0; e->is_dir = 1;
		return 1;
	}
	if (starts(ln, l, "file ")) {
		size_t i = 5, k;
		while (i < l && ln[i] != ' ') i++;
		if (i >= l || !parse_dec(ln + 5, i - 5, &e->size)) return -1;
		i++;
		if (l < i + 7 + 64 + 1 || memcmp(ln + i, "sha256:", 7) != 0 || !hex_run(ln + i + 7, 64) || ln[i + 71] != ' ') return -1;
		memcpy(e->sha, ln + i + 7, 64); e->sha[64] = 0;
		k = i + 72;
		if (!apath_ok(ln + k, l - k)) return -1;
		memcpy(e->path, ln + k, l - k); e->path[l - k] = 0; e->is_dir = 0;
		return 1;
	}
	return -1;
}
/* the whole manifest, entries stored and checked: sorted strictly, every parent a folder of the list */
static int parse_manifest(kitsave *s)
{
	uint32_t pos; int r; unsigned i;
	if (!parse_header(s, &pos)) return 0;
	s->nent = 0;
	for (;;) {
		kitsave_ent *e;
		if (s->nent >= KITSAVE_MAX_ENTRIES) return 0;
		e = &s->ent[s->nent];
		r = entry_line(s->mbuf, s->mlen, &pos, e);
		if (r == 0) break;
		if (r < 0) return 0;
		if (s->nent > 0 && strcmp(s->ent[s->nent - 1].path, e->path) >= 0) return 0;
		{
			char par[KITSAVE_PATH_MAX + 1]; char *sl;
			scopy(par, sizeof par, e->path);
			sl = strrchr(par, '/');
			if (sl != par) {
				int found = 0;
				*sl = 0;
				for (i = 0; i < s->nent; i++) if (s->ent[i].is_dir && strcmp(s->ent[i].path, par) == 0) found = 1;
				if (!found) return 0;
			}
		}
		s->nent++;
	}
	return 1;
}

/* read manifest.txt of copy <seq> into mbuf and hash it; KS_OK, KS_SAVE_COPY_FOREIGN (absent or too big), KS_IO */
static kitsave_rc load_manifest(kitsave *s, const char *title, uint32_t seq, char sha[65])
{
	char cd[128], p[160]; uint32_t size = 0, off = 0, got; int is_dir = 0, r; uint8_t d[32]; Sha256Ctx c;
	if (!cdir_of(cd, sizeof cd, title, seq) || !cat(p, sizeof p, cd, "/manifest.txt", NULL, NULL)) return KS_SAVE_COPY_FOREIGN;
	r = s->fs->stat(s->fs->ctx, p, &is_dir, &size);
	if (r == KITJ_FS_NOENT || (r == KITJ_FS_OK && (is_dir || size > KITSAVE_MANIFEST_MAX))) return KS_SAVE_COPY_FOREIGN;
	if (r != KITJ_FS_OK) return KS_IO;
	while (off < size) {
		r = s->fs->read(s->fs->ctx, p, off, (uint8_t *)s->mbuf + off, size - off, &got);
		if (r != KITJ_FS_OK) return KS_IO;
		if (!got) return KS_SAVE_COPY_FOREIGN;
		off += got;
	}
	s->mlen = size; s->mbuf[size] = 0;
	sha256_init(&c); sha256_update(&c, (const uint8_t *)s->mbuf, size); sha256_final(&c, d); to_hex(d, sha);
	return KS_OK;
}

static const kitj_rec *find_arec(const kitsave *s, uint32_t seq)
{
	unsigned i;
	for (i = 0; i < s->j->nrecs; i++) if (s->j->recs[i].is_archive && s->j->recs[i].seq == seq) return &s->j->recs[i];
	return NULL;
}

/* IP-e 1, B1, S7: is copy <copy> the kit's own copy of this title, kind and console, as the request's manifest_sha= says?
 * Nothing is opened and nothing written. verify_files hashes every copy file too. On KS_OK the entries are in s->ent. */
static kitsave_rc check_copy(kitsave *s, const char *title, kitsave_kind kind, uint32_t copy, const char *msha, const char *want_ext, int verify_files)
{
	char h[65], cd[128], p[320], tagbuf[KITSAVE_TAG_MAX + 2]; kitsave_rc rc; const kitj_rec *r; uint32_t got = 0, size = 0; unsigned i; int is_dir = 0;
	rc = load_manifest(s, title, copy, h);
	if (rc != KS_OK) return rc;
	if (strcmp(h, msha) != 0) return KS_SAVE_COPY_FOREIGN;
	if (!parse_manifest(s)) return KS_SAVE_COPY_FOREIGN;
	if (strcmp(s->mtitle, title) != 0 || strcmp(s->mkind, kind_str(kind)) != 0 || s->mseq != copy) return KS_SAVE_COPY_FOREIGN;
	if (kind == KS_KIND_EXT && !ieq(s->mext, want_ext)) return KS_SAVE_COPY_FOREIGN;
	r = find_arec(s, copy);
	if (!r || !r->aok || r->aend != KITJ_AEND_OK || strcmp(r->aop, kind == KS_KIND_EXT ? "ext_out" : "save_out") != 0 ||
	    strcmp(r->atitle, title) != 0 || strcmp(r->akind, kind_str(kind)) != 0 || strcmp(r->asha, h) != 0) return KS_SAVE_COPY_FOREIGN;
	/* the console tag: the file must be exactly the tag made now and one LF */
	if (!cdir_of(cd, sizeof cd, title, copy) || !cat(p, sizeof p, cd, "/console", NULL, NULL)) return KS_SAVE_COPY_FOREIGN;
	{
		int rr = s->fs->stat(s->fs->ctx, p, &is_dir, &size);
		size_t tl = strlen(s->tag);
		if (rr != KITJ_FS_OK || is_dir || size != tl + 1) return rr == KITJ_FS_OK || rr == KITJ_FS_NOENT ? KS_SAVE_COPY_FOREIGN : KS_IO;
		if (s->fs->read(s->fs->ctx, p, 0, (uint8_t *)tagbuf, (uint32_t)(tl + 2), &got) != KITJ_FS_OK) return KS_IO;
		if (got != tl + 1 || memcmp(tagbuf, s->tag, tl) != 0 || tagbuf[tl] != '\n') return KS_SAVE_COPY_FOREIGN;
	}
	if (verify_files) {
		for (i = 0; i < s->nent; i++) {
			char fp[400], fh[65]; uint32_t fsz = 0; int rr;
			if (s->ent[i].is_dir) continue;
			if (!cat(fp, sizeof fp, cd, "/files", s->ent[i].path, NULL)) return KS_SAVE_COPY_FOREIGN;
			rr = s->fs->stat(s->fs->ctx, fp, &is_dir, &fsz);
			if (rr != KITJ_FS_OK && rr != KITJ_FS_NOENT) return KS_IO; /* a card error says nothing about the file */
			if (rr != KITJ_FS_OK || is_dir || fsz != s->ent[i].size) return KS_SAVE_COPY_FOREIGN;
			if (!card_hash(s, fp, fh, &fsz) || strcmp(fh, s->ent[i].sha) != 0) return KS_SAVE_COPY_FOREIGN;
		}
	}
	return KS_OK;
}

/* ------------------------------------------------------------------------------------ extdata id */
/* the id comes only from AM (the title's own exheader) or from the request's field (the manifest's), never from
 * the title id's bits (S2). A request value of "none" says the title has no extdata. */
static kitsave_rc resolve_ext(kitsave *s, const char *title, const char *req, char id[17], int *none)
{
	char am[17]; uint32_t code;
	*none = 0; id[0] = 0; am[0] = 0;
	if (req) {
		if (strcmp(req, "none") == 0) { *none = 1; return KS_OK; }
		if (!is_hexn(req, 16)) return KS_BAD_ARG;
	}
	code = s->arch->extdata_id(s->arch->ctx, title, am);
	if (code == 0 && is_hexn(am, 16) && !all_zero(am)) { scopy(id, 17, am); return KS_OK; }
	if (req) { scopy(id, 17, req); return KS_OK; }
	return KS_EXTDATA_ID_UNKNOWN;
}

/* ------------------------------------------------------------------------------------------- save_out */
/* copy one archive file to the card, hashing while it is read; e->sha is set. */
static kitsave_rc copy_one(kitsave *s, void *h, kitsave_ent *e, const char *target, uint32_t *fscode)
{
	uint8_t buf[KITSAVE_CHUNK], d[32]; Sha256Ctx c; uint32_t off = 0, got; int first = 1, r; char back[65]; uint32_t bsz = 0;
	sha256_init(&c);
	for (;;) {
		uint32_t code = s->arch->read(s->arch->ctx, h, e->path, off, buf, KITSAVE_CHUNK, &got);
		if (code) { *fscode = code; return KS_ARCH_CALL; }
		if (!got) break;
		sha256_update(&c, buf, got);
		r = first ? s->fs->write_new(s->fs->ctx, target, buf, got) : s->fs->append(s->fs->ctx, target, buf, got);
		if (r != KITJ_FS_OK) return KS_IO;
		first = 0; off += got;
		if (off > e->size) return KS_COPY_BAD;
	}
	if (first && s->fs->write_new(s->fs->ctx, target, buf, 0) != KITJ_FS_OK) return KS_IO;
	if (off != e->size) return KS_COPY_BAD;
	sha256_final(&c, d); to_hex(d, e->sha);
	if (!card_hash(s, target, back, &bsz)) return KS_IO;
	if (bsz != e->size || strcmp(back, e->sha) != 0) return KS_COPY_BAD;
	return KS_OK;
}

static kitsave_rc write_copy(kitsave *s, void *h, const char *title, kitsave_kind kind, const char *extid, uint32_t seq, kitsave_res *res)
{
	char cd[128], fd[160], p[420], tagline[KITSAVE_TAG_MAX + 2]; kitsave_rc rc; unsigned i; int r;
	if (!cdir_of(cd, sizeof cd, title, seq) || !cat(fd, sizeof fd, cd, "/files", NULL, NULL)) return KS_BAD_ARG;
	rc = ensure_dir(s, KITJ_SAVES_DIR); if (rc) return rc;
	if (!cat(p, sizeof p, KITJ_SAVES_DIR, "/", title, NULL)) return KS_BAD_ARG;
	rc = ensure_dir(s, p); if (rc) return rc;
	if (!pok(s, cd)) return KS_PATH_REFUSED;
	r = s->fs->mkdir(s->fs->ctx, cd);
	if (r == KITJ_FS_EXISTS) return KS_SEQ_TAKEN;
	if (r != KITJ_FS_OK) return KS_IO;
	rc = ensure_dir(s, fd); if (rc) return rc;
	for (i = 0; i < s->nent; i++) {
		kitsave_ent *e = &s->ent[i];
		if (!cat(p, sizeof p, fd, e->path, NULL, NULL)) return KS_UNSUPPORTED;
		if (e->is_dir) { rc = ensure_dir(s, p); if (rc) return rc; }
		else {
			if (!pok(s, p)) return KS_PATH_REFUSED;
			rc = copy_one(s, h, e, p, &res->fscode);
			if (rc != KS_OK) return rc;
		}
	}
	/* the console tag file, then the manifest last */
	if (!cat(p, sizeof p, cd, "/console", NULL, NULL) || !cat(tagline, sizeof tagline, s->tag, "\n", NULL, NULL)) return KS_BAD_ARG;
	if (!pok(s, p)) return KS_PATH_REFUSED;
	if (s->fs->write_new(s->fs->ctx, p, (const uint8_t *)tagline, (uint32_t)strlen(tagline)) != KITJ_FS_OK) return KS_IO;
	rc = build_manifest(s, title, kind, seq, extid);
	if (rc != KS_OK) return rc;
	if (!cat(p, sizeof p, cd, "/manifest.txt", NULL, NULL) || !pok(s, p)) return KS_PATH_REFUSED;
	if (s->fs->write_new(s->fs->ctx, p, (const uint8_t *)s->mbuf, s->mlen) != KITJ_FS_OK) return KS_IO;
	{
		char back[65]; uint32_t bsz = 0; Sha256Ctx c; uint8_t d[32]; char want[65];
		sha256_init(&c); sha256_update(&c, (const uint8_t *)s->mbuf, s->mlen); sha256_final(&c, d); to_hex(d, want);
		if (!card_hash(s, p, back, &bsz)) return KS_IO;
		if (bsz != s->mlen || strcmp(back, want) != 0) return KS_COPY_BAD;
		memcpy(res->manifest_sha, want, 65);
	}
	return KS_OK;
}

static kitsave_rc copy_out(kitsave *s, const char *title, kitsave_kind kind, const char *extdata, kitsave_res *res)
{
	char extid[17]; int none = 0; void *h = NULL; uint32_t code; kitsave_rc rc; uint32_t seq; const char *op;
	extid[0] = 0;
	if (!title || !is_hexn(title, 16) || (kind != KS_KIND_SAVE && kind != KS_KIND_EXT)) return KS_BAD_ARG;
	if (kind == KS_KIND_SAVE && extdata) return KS_BAD_ARG;
	if (s->j->full) return KS_JOURNAL_FULL;
	if (kind == KS_KIND_EXT) {
		rc = resolve_ext(s, title, extdata, extid, &none);
		if (rc != KS_OK) return rc;
		if (none) { res->archive_none = 1; return KS_OK; }
	}
	code = s->arch->open(s->arch->ctx, (int)kind, title, kind == KS_KIND_EXT ? extid : NULL, 0, &h);
	if (code) {
		if (kitrules_open_result(code) == KITOPEN_NONE) { res->archive_none = 1; return KS_OK; }
		res->fscode = code;
		return KS_ARCHIVE_OPEN_FAILED;
	}
	rc = collect_all(s, h, &res->fscode);
	if (rc != KS_OK) { s->arch->close(s->arch->ctx, h); return rc == KS_ARCH_CALL ? KS_ARCHIVE_OPEN_FAILED : rc; }
	op = kind == KS_KIND_EXT ? "ext_out" : "save_out";
	res->jrc = kitj_alloc_seq(s->j, &seq);
	if (res->jrc != KITJ_OK) { s->arch->close(s->arch->ctx, h); return KS_JOURNAL; }
	res->jrc = kitj_archive_begin(s->j, seq, op, title, kind_str(kind), 0, NULL, 0);
	if (res->jrc != KITJ_OK) { s->arch->close(s->arch->ctx, h); return KS_JOURNAL; }
	res->seq = seq;
	rc = write_copy(s, h, title, kind, extid, seq, res);
	s->arch->close(s->arch->ctx, h);
	if (rc != KS_OK) {
		kitj_archive_end(s->j, seq, "FAILED", NULL);
		return rc == KS_ARCH_CALL ? KS_ARCHIVE_OPEN_FAILED : rc;
	}
	res->jrc = kitj_archive_end(s->j, seq, "OK", res->manifest_sha);
	if (res->jrc != KITJ_OK) return KS_JOURNAL;
	res->files = s->nent;
	return KS_OK;
}

kitsave_rc kitsave_out(kitsave *s, const char *title, kitsave_kind kind, const char *extdata, kitsave_res *res)
{
	kitsave_rc rc;
	memset(res, 0, sizeof *res);
	rc = copy_out(s, title, kind, extdata, res);
	res->rc = rc;
	return rc;
}

/* ------------------------------------------------------------------------------------ restore and wipe */
/* write the copy's entries (already in s->ent) into the open archive, hashing each file in the pass that writes it (B1) */
static kitsave_rc write_archive(kitsave *s, void *h, const char *title, uint32_t copy, int *mutated, uint32_t *fscode)
{
	char cd[128], p[420]; unsigned i; uint8_t buf[KITSAVE_CHUNK], d[32]; char got_sha[65];
	if (!cdir_of(cd, sizeof cd, title, copy)) return KS_BAD_ARG;
	for (i = 0; i < s->nent; i++) {
		kitsave_ent *e = &s->ent[i]; uint32_t code;
		if (e->is_dir) {
			code = s->arch->mkdir(s->arch->ctx, h, e->path);
			if (code) { *fscode = code; return KS_ARCH_CALL; }
			*mutated = 1;
			continue;
		}
		if (!cat(p, sizeof p, cd, "/files", e->path, NULL)) return KS_SAVE_COPY_FOREIGN;
		code = s->arch->create(s->arch->ctx, h, e->path, e->size);
		if (code) { *fscode = code; return KS_ARCH_CALL; }
		*mutated = 1;
		{
			Sha256Ctx c; uint32_t off = 0, got;
			sha256_init(&c);
			for (;;) {
				int r = s->fs->read(s->fs->ctx, p, off, buf, KITSAVE_CHUNK, &got);
				if (r != KITJ_FS_OK) return r == KITJ_FS_NOENT ? KS_SAVE_COPY_FOREIGN : KS_IO;
				if (!got) break;
				if (off + got > e->size) return KS_SAVE_COPY_FOREIGN;
				sha256_update(&c, buf, got);
				code = s->arch->write(s->arch->ctx, h, e->path, off, buf, got);
				if (code) { *fscode = code; return KS_ARCH_CALL; }
				off += got;
			}
			sha256_final(&c, d); to_hex(d, got_sha);
			if (off != e->size || strcmp(got_sha, e->sha) != 0) return KS_SAVE_COPY_FOREIGN;
		}
	}
	return KS_OK;
}

/* a failed restore: close without commit, close the line, name the reason (B2). An extdata restore that already
 * changed the archive is restore_partial; an archive-call failure is restore_refused. */
static kitsave_rc fail_restore(kitsave *s, void *h, uint32_t seq, kitsave_kind kind, int mutated, kitsave_rc rc, kitsave_res *res)
{
	if (h) s->arch->close(s->arch->ctx, h);
	kitj_archive_end(s->j, seq, "FAILED", NULL);
	if (kind == KS_KIND_EXT && mutated) return KS_RESTORE_PARTIAL;
	if (rc == KS_ARCH_CALL) return KS_RESTORE_REFUSED;
	(void)res;
	return rc;
}

static kitsave_rc restore(kitsave *s, const char *title, kitsave_kind kind, int wipe, uint32_t copy, const char *msha,
                          const char *extid, kitsave_res *res)
{
	kitsave_rc rc; uint32_t fresh, op_seq, code; char fresh_sha[65]; void *h = NULL; int mutated = 0; const char *op; int i;
	op = wipe ? "save_wipe" : (kind == KS_KIND_EXT ? "ext_in" : "save_in");

	/* the fresh copy first (IP-e 3, B2): the way back for whatever happens next */
	rc = copy_out(s, title, kind, kind == KS_KIND_EXT ? extid : NULL, res);
	if (rc != KS_OK) return rc;
	if (res->archive_none) { res->archive_none = 0; res->fscode = KITRULES_FS_NOT_FOUND_A; return KS_ARCHIVE_OPEN_FAILED; }
	fresh = res->seq; memcpy(fresh_sha, res->manifest_sha, 65);

	res->jrc = kitj_alloc_seq(s->j, &op_seq);
	if (res->jrc != KITJ_OK) return KS_JOURNAL;
	res->jrc = kitj_archive_begin(s->j, op_seq, op, title, kind_str(kind), fresh, fresh_sha, wipe ? 0 : copy);
	if (res->jrc != KITJ_OK) return KS_JOURNAL;
	res->op_seq = op_seq;

	code = s->arch->open(s->arch->ctx, (int)kind, title, kind == KS_KIND_EXT ? extid : NULL, 1, &h);
	if (code) { res->fscode = code; return fail_restore(s, NULL, op_seq, kind, 0, KS_ARCH_CALL, res); }

	/* every file and folder of the archive goes, newest path first */
	rc = collect_all(s, h, &res->fscode);
	if (rc != KS_OK) return fail_restore(s, h, op_seq, kind, 0, rc, res);
	for (i = (int)s->nent - 1; i >= 0; i--) {
		code = s->nent && s->ent[i].is_dir ? s->arch->remove_dir(s->arch->ctx, h, s->ent[i].path)
		                                    : s->arch->remove_file(s->arch->ctx, h, s->ent[i].path);
		if (code) { res->fscode = code; return fail_restore(s, h, op_seq, kind, mutated, KS_ARCH_CALL, res); }
		mutated = 1;
	}
	if (!wipe) {
		rc = check_copy(s, title, kind, copy, msha, extid, 0);
		if (rc == KS_OK) rc = write_archive(s, h, title, copy, &mutated, &res->fscode);
		if (rc != KS_OK) return fail_restore(s, h, op_seq, kind, mutated, rc, res);
	}
	if (kind == KS_KIND_SAVE) {
		code = s->arch->commit(s->arch->ctx, h);   /* one attempt, never a retry (IP-e 3) */
		if (code) { res->fscode = code; return fail_restore(s, h, op_seq, kind, mutated, KS_ARCH_CALL, res); }
	}
	s->arch->close(s->arch->ctx, h);
	res->jrc = kitj_archive_end(s->j, op_seq, "OK", NULL);
	if (res->jrc != KITJ_OK) return KS_JOURNAL;
	res->seq = fresh; memcpy(res->manifest_sha, fresh_sha, 65);
	res->files = s->nent;
	return KS_OK;
}

kitsave_rc kitsave_in(kitsave *s, const char *title, kitsave_kind kind, uint32_t copy, const char *manifest_sha,
                      const char *extdata, kitsave_res *res)
{
	kitsave_rc rc; char extid[17], msha[65]; int none = 0; size_t i;
	memset(res, 0, sizeof *res);
	extid[0] = 0;
	if (!title || !is_hexn(title, 16) || (kind != KS_KIND_SAVE && kind != KS_KIND_EXT) || copy == 0 || !manifest_sha || !is_hexn(manifest_sha, 64)) {
		res->rc = KS_BAD_ARG; return KS_BAD_ARG;
	}
	if (kind == KS_KIND_SAVE && extdata) { res->rc = KS_BAD_ARG; return KS_BAD_ARG; }
	for (i = 0; i < 64; i++) msha[i] = lc(manifest_sha[i]);
	msha[64] = 0;
	if (s->j->full) { res->rc = KS_JOURNAL_FULL; return KS_JOURNAL_FULL; }
	if (kind == KS_KIND_EXT) {
		rc = resolve_ext(s, title, extdata, extid, &none);
		if (rc == KS_OK && none) { res->fscode = KITRULES_FS_NOT_FOUND_A; rc = KS_ARCHIVE_OPEN_FAILED; }
		if (rc != KS_OK) { res->rc = rc; return rc; }
	}
	rc = check_copy(s, title, kind, copy, msha, extid, 1);   /* before anything is opened */
	if (rc == KS_OK) rc = restore(s, title, kind, 0, copy, msha, extid, res);
	res->rc = rc;
	return rc;
}

kitsave_rc kitsave_wipe(kitsave *s, const char *title, kitsave_res *res)
{
	kitsave_rc rc;
	memset(res, 0, sizeof *res);
	if (!title || !is_hexn(title, 16)) { res->rc = KS_BAD_ARG; return KS_BAD_ARG; }
	if (s->j->full) { res->rc = KS_JOURNAL_FULL; return KS_JOURNAL_FULL; }
	rc = restore(s, title, KS_KIND_SAVE, 1, 0, NULL, NULL, res);
	res->rc = rc;
	return rc;
}

/* ------------------------------------------------------------------------------------- the start check */
/* 1 when the open archive h holds exactly the entries of the manifest in mbuf; 0 when it differs; -1 when it cannot be read */
static int archive_equals_manifest(kitsave *s, void *h)
{
	uint32_t pos; unsigned i = 0; kitsave_ent m; int r; uint32_t fscode = 0, code;
	if (!parse_header(s, &pos)) return -1;
	{
		/* the archive's entries go in s->ent, the manifest's are read line by line from mbuf */
		kitsave_rc rc = collect_all(s, h, &fscode);
		if (rc == KS_UNSUPPORTED) return 0;
		if (rc != KS_OK) return -1;
	}
	for (;;) {
		r = entry_line(s->mbuf, s->mlen, &pos, &m);
		if (r == 0) break;
		if (r < 0) return -1;
		if (i >= s->nent || strcmp(s->ent[i].path, m.path) != 0 || s->ent[i].is_dir != m.is_dir) return 0;
		if (!m.is_dir) {
			char hs[65]; int hr;
			if (s->ent[i].size != m.size) return 0;
			hr = arch_hash(s, h, m.path, m.size, hs, &code);
			if (hr == 1) return -1;
			if (hr == 2 || strcmp(hs, m.sha) != 0) return 0;
		}
		i++;
	}
	return i == s->nent ? 1 : 0;
}

/* settle one open in/wipe line, read only; returns the aend word */
static const char *settle(kitsave *s, const kitj_rec *r, kitsave_res *res)
{
	char sha[65]; void *h = NULL; kitsave_kind kind; char extid[17]; uint32_t code; int eq_fresh, eq_target = 0;
	const char *word = "UNSURE";
	kind = strcmp(r->akind, "ext") == 0 ? KS_KIND_EXT : KS_KIND_SAVE;
	if (load_manifest(s, r->atitle, r->afresh, sha) != KS_OK || strcmp(sha, r->apre) != 0 || !parse_header(s, &(uint32_t){0})) return word;
	if (strcmp(s->mkind, r->akind) != 0 || strcmp(s->mtitle, r->atitle) != 0 || s->mseq != r->afresh) return word;
	scopy(extid, sizeof extid, s->mext);
	code = s->arch->open(s->arch->ctx, (int)kind, r->atitle, kind == KS_KIND_EXT ? extid : NULL, 0, &h);
	if (code) { res->fscode = code; return word; }
	eq_fresh = archive_equals_manifest(s, h);
	if (eq_fresh == 1) word = "UNCHANGED";
	else if (eq_fresh == 0) {
		if (strcmp(r->aop, "save_wipe") == 0) {
			/* the archive after a wipe is empty: re-collect it */
			uint32_t fs2 = 0;
			if (collect_all(s, h, &fs2) == KS_OK && s->nent == 0) eq_target = 1;
		} else {
			const kitj_rec *c = find_arec(s, r->acopy);
			if (c && c->aok && c->aend == KITJ_AEND_OK && load_manifest(s, r->atitle, r->acopy, sha) == KS_OK && strcmp(sha, c->asha) == 0)
				eq_target = archive_equals_manifest(s, h) == 1;
		}
		if (eq_target) word = "OK";
	}
	s->arch->close(s->arch->ctx, h);
	(void)kind;
	return word;
}

kitsave_rc kitsave_start_check(kitsave *s, kitsave_res *res)
{
	uint32_t open[MAX_OPEN]; unsigned n = 0, i; kitsave_rc out = KS_OK;
	memset(res, 0, sizeof *res);
	for (i = 0; i < s->j->nrecs && n < MAX_OPEN; i++) if (s->j->recs[i].is_archive && s->j->recs[i].archive_open) open[n++] = s->j->recs[i].seq;
	for (i = 0; i < n; i++) {
		const kitj_rec *r = find_arec(s, open[i]); const char *word; kitj_rc jr;
		if (!r) continue;
		if (!r->aok) word = "UNSURE";
		else if (strcmp(r->aop, "save_out") == 0 || strcmp(r->aop, "ext_out") == 0) word = "FAILED"; /* an incomplete copy; no archive touched */
		else if (strcmp(r->aop, "save_in") == 0 || strcmp(r->aop, "ext_in") == 0 || strcmp(r->aop, "save_wipe") == 0) word = settle(s, r, res);
		else word = "UNSURE";
		if (strcmp(word, "UNSURE") == 0 && out == KS_OK) {
			out = KS_ARCHIVE_UNSURE;
			res->unsure_seq = r->seq; res->unsure_fresh = r->aok ? r->afresh : 0; res->seq = res->unsure_fresh;
			scopy(res->unsure_title, sizeof res->unsure_title, r->atitle); scopy(res->unsure_kind, sizeof res->unsure_kind, r->akind);
			if (r->aok) memcpy(res->manifest_sha, r->apre, 65); /* m-a: the sha of that fresh copy, "" when none */
		}
		jr = kitj_archive_end(s->j, open[i], word, NULL);
		if (jr != KITJ_OK) {
			res->jrc = jr;
			/* N1c pattern: a line already settled UNSURE (or this one, still open) must still be answered: the stronger answer wins */
			res->rc = out == KS_ARCHIVE_UNSURE ? KS_ARCHIVE_UNSURE : KS_JOURNAL;
			return res->rc;
		}
		/* K10-FIX5: one unsure line per answer. A second line is left open for the next check, which settles it and names
		 * it then; closing it here would drop its seq (the answer names one) */
		if (out == KS_ARCHIVE_UNSURE) break;
	}
	res->rc = out;
	return out;
}
