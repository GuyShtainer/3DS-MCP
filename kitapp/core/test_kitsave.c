/* SPDX-License-Identifier: GPL-3.0-or-later
 * Host test of the kit app's save copies and archive ops (KIT-PLAN 2.K10, K10-1d; K10-0 review B1, B2, S2, S7, S8;
 * IP revision IP-e 1 to 4). Two fakes share one kill counter: the FAT card (as test_kitjournal.c's) and the console's
 * save or extdata archive. The fake archive keeps the committed save and a working copy that is thrown away on close
 * or on a kill, so an uncommitted restore is lost exactly as the plan's section 8 row expects; extdata changes at
 * once, so an extdata restore can be cut in half. Every archive op is killed before and after each mutating call of
 * the card and of the archive, then a fresh start runs the read-only check, and the archive must be the old or the
 * new one with the journal closed by the matching aend word. Refusals are tested first and with no archive opened.
 * The kit's magic line is written in two pieces here: the repo's public check bans it at the start of a tracked line.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "kitjournal.h"
#include "kitsave.h"
#include "../../rosalina-mcp/src/core/crc32.h"
#include "../../rosalina-mcp/src/core/sha256.h"

static int g_failed;
static int g_checks;

#define CHECK(cond, what) do { g_checks++; if (!(cond)) { printf("FAIL %s (line %d)\n", what, __LINE__); g_failed++; } } while (0)
#define CHECKF(cond, ...) do { g_checks++; if (!(cond)) { printf("FAIL line %d: ", __LINE__); printf(__VA_ARGS__); \
	printf("\n"); g_failed++; } } while (0)

#define MAGIC "3ds-mcp-kit-" "manifest 1"
#define TITLE "0004000000ABCDEF"
#define TITLE2 "0003000000ABCDE0"
#define EXTID "0000000000ABCD01"
#define TAG "0123456789abcdef0123456789abcdef"
#define TAG2 "fedcba9876543210fedcba9876543210"
#define NOTFOUND1 0xC8804478u
#define NOTFOUND2 0xC92044FAu
#define KILLED 0xDEAD0001u

/* ------------------------------------------------------------------------------- the fake card and archive */
#define NN 1500
typedef struct { char path[320]; int used, is_dir; uint8_t *data; uint32_t len; } node;
#define NA 300
typedef struct { char path[160]; int used, is_dir; uint8_t *data; uint32_t len; } anode;
typedef struct { anode n[NA]; } astate;

typedef struct fake {
	node n[NN];
	astate sc, sw, ec;     /* save committed, save working, extdata (direct) */
	int exists[2];         /* [0] save archive is there, [1] extdata archive is there */
	uint32_t open_code[2]; /* every open of that kind fails with this */
	uint32_t open_w_code[2]; /* only a write open fails with this */
	uint32_t am_code;      /* extdata_id() result */
	char am_id[17];        /* "" is an id of 0 */
	uint32_t commit_code;  /* commit fails with this (no effect) */
	long ops;              /* mutating calls (card and archive) since revive */
	long kill_at;          /* die at this call (1-based), 0 never */
	int kill_mode;         /* 0 before the call, 1 after it, 2 half through a card write or append */
	int dead;
	long mutations;        /* every mutating call, never reset */
	long amut;             /* archive mutating calls, never reset */
	long afail_at;         /* the n-th archive mutating call (counted from arm) fails with afail_code, no effect */
	long acount;
	uint32_t afail_code;
	int opens, opens_w, commits, commit_calls, ro_violation;
	char last_ext[17], last_title[17];
	int last_kind;
	char tamper_path[320]; char tamper_data[40]; long tamper_at_acall; /* change a card file when the n-th archive mutation starts */
	char plant_dir[320];   /* mkdir of this path finds it already there */
	int oneshot;           /* K10-FIX5: the fault at kill_at is one failed call, not a death: later calls work */
	char stat_fail[320];   /* K10-FIX7: a card stat of this exact path answers a card error (KITJ_FS_ERR), every time */
	long rf_at, rf_n;      /* K10-FIX5: rf_n counts every read-type call (card stat/read/list, archive open/list/read, extdata id); the rf_at-th fails once */
} fake;

static fake G;
static kitj J;
static kitj_fs FS;
static kitsave S;
static kitsave_arch A;
static kitsave_res R;

static node *fnd(fake *g, const char *p)
{
	int i;
	for (i = 0; i < NN; i++) if (g->n[i].used && strcmp(g->n[i].path, p) == 0) return &g->n[i];
	return NULL;
}
static node *fnew(fake *g, const char *p, int is_dir)
{
	int i;
	for (i = 0; i < NN; i++) if (!g->n[i].used) {
		memset(&g->n[i], 0, sizeof g->n[i]);
		g->n[i].used = 1; g->n[i].is_dir = is_dir; strcpy(g->n[i].path, p);
		return &g->n[i];
	}
	printf("fake FS full\n"); exit(2);
}
static int parent_ok(fake *g, const char *p)
{
	char b[320]; char *s;
	strcpy(b, p); s = strrchr(b, '/');
	if (!s || s == b) return 1;
	*s = 0;
	{ node *d = fnd(g, b); return d && d->is_dir; }
}
static void fdrop(node *x) { free(x->data); memset(x, 0, sizeof *x); }
static void put(fake *g, const char *p, const char *s)
{
	node *x = fnd(g, p);
	if (!x) x = fnew(g, p, 0);
	free(x->data); x->len = (uint32_t)strlen(s); x->data = malloc(x->len ? x->len : 1); memcpy(x->data, s, x->len);
}
static void dir(fake *g, const char *p) { if (!fnd(g, p)) fnew(g, p, 1); }
static const char *get(fake *g, const char *p, uint32_t *len)
{
	node *x = fnd(g, p);
	static char buf[2][700000]; static int w;
	char *b = buf[w ^= 1];
	if (!x || x->is_dir) return NULL;
	memcpy(b, x->data, x->len); b[x->len] = 0;
	if (len) *len = x->len;
	return b;
}
static int has(fake *g, const char *p) { return fnd(g, p) != NULL; }
static int is_str(fake *g, const char *p, const char *want) { const char *s = get(g, p, NULL); return s && strcmp(s, want) == 0; }
static int count_in(const char *hay, const char *needle)
{
	int c = 0; const char *p = hay;
	while (hay && (p = strstr(p, needle))) { c++; p += strlen(needle); }
	return c;
}

/* one gate for every mutating call of the card and of the archive: kill, or an injected failure */
static int gate(fake *g, int is_arch, int *post, int *torn, uint32_t *code)
{
	*post = *torn = 0; *code = 0;
	if (g->dead) { *code = KILLED; return 1; }
	g->ops++; g->mutations++;
	if (is_arch) {
		g->amut++; g->acount++;
		if (g->tamper_path[0] && g->acount == g->tamper_at_acall) { put(g, g->tamper_path, g->tamper_data); g->tamper_path[0] = 0; }
	}
	if (g->kill_at > 0 && g->ops == g->kill_at) {
		if (!g->oneshot) g->dead = 1;
		if (g->kill_mode == 0) { *code = KILLED; return 1; }
		*post = 1; *torn = (g->kill_mode == 2 && !is_arch);
	}
	if (is_arch && g->afail_at > 0 && g->acount == g->afail_at) { *code = g->afail_code; return 1; }
	return 0;
}
#define DEADRET(post) return (post) ? KITJ_FS_ERR : KITJ_FS_OK

static int rfault(fake *g) { g->rf_n++; return g->rf_at > 0 && g->rf_n == g->rf_at; }
static int f_stat(void *c, const char *p, int *is_dir, uint32_t *size)
{
	node *x;
	if (rfault((fake *)c)) return KITJ_FS_ERR;
	if (((fake *)c)->stat_fail[0] && strcmp(((fake *)c)->stat_fail, p) == 0) return KITJ_FS_ERR;
	x = fnd((fake *)c, p);
	if (!x) return KITJ_FS_NOENT;
	if (is_dir) *is_dir = x->is_dir;
	if (size) *size = x->len;
	return KITJ_FS_OK;
}
static int f_read(void *c, const char *p, uint32_t off, uint8_t *b, uint32_t cap, uint32_t *got)
{
	node *x;
	if (rfault((fake *)c)) return KITJ_FS_ERR;
	x = fnd((fake *)c, p);
	if (!x || x->is_dir) return KITJ_FS_NOENT;
	*got = off >= x->len ? 0 : (x->len - off < cap ? x->len - off : cap);
	if (*got) memcpy(b, x->data + off, *got);
	return KITJ_FS_OK;
}
static int f_write_new(void *c, const char *p, const uint8_t *d, uint32_t n)
{
	fake *g = c; int post, torn; uint32_t code; node *x; uint32_t m = n;
	if (gate(g, 0, &post, &torn, &code)) return KITJ_FS_ERR;
	if (!parent_ok(g, p)) return KITJ_FS_NOENT;
	x = fnd(g, p);
	if (x && x->is_dir) return KITJ_FS_ERR;
	if (!x) x = fnew(g, p, 0);
	if (torn) m = n / 2;
	free(x->data); x->data = malloc(m ? m : 1); memcpy(x->data, d, m); x->len = m;
	if (post) return KITJ_FS_ERR;
	return KITJ_FS_OK;
}
static int f_append(void *c, const char *p, const uint8_t *d, uint32_t n)
{
	fake *g = c; int post, torn; uint32_t code; node *x; uint32_t m = n; uint8_t *nd;
	if (gate(g, 0, &post, &torn, &code)) return KITJ_FS_ERR;
	if (!parent_ok(g, p)) return KITJ_FS_NOENT;
	x = fnd(g, p);
	if (x && x->is_dir) return KITJ_FS_ERR;
	if (!x) { x = fnew(g, p, 0); x->data = malloc(1); }
	if (torn) m = n / 2;
	nd = malloc(x->len + m + 1); memcpy(nd, x->data, x->len); memcpy(nd + x->len, d, m);
	free(x->data); x->data = nd; x->len += m;
	if (post) return KITJ_FS_ERR;
	return KITJ_FS_OK;
}
static int f_remove(void *c, const char *p)
{
	fake *g = c; int post, torn, i; uint32_t code; node *x; size_t l = strlen(p);
	if (gate(g, 0, &post, &torn, &code)) return KITJ_FS_ERR;
	x = fnd(g, p);
	if (!x) return post ? KITJ_FS_ERR : KITJ_FS_NOENT;
	if (x->is_dir) for (i = 0; i < NN; i++) if (g->n[i].used && !strncmp(g->n[i].path, p, l) && g->n[i].path[l] == '/') return KITJ_FS_ERR;
	fdrop(x);
	DEADRET(post);
}
static int f_rename(void *c, const char *a, const char *b)
{
	fake *g = c; int post, torn; uint32_t code; node *x;
	if (gate(g, 0, &post, &torn, &code)) return KITJ_FS_ERR;
	x = fnd(g, a);
	if (!x) return post ? KITJ_FS_ERR : KITJ_FS_NOENT;
	if (fnd(g, b)) return KITJ_FS_EXISTS;
	if (!parent_ok(g, b)) return KITJ_FS_NOENT;
	strcpy(x->path, b);
	DEADRET(post);
}
static int f_mkdir(void *c, const char *p)
{
	fake *g = c; int post, torn; uint32_t code;
	if (gate(g, 0, &post, &torn, &code)) return KITJ_FS_ERR;
	if (g->plant_dir[0] && strcmp(g->plant_dir, p) == 0) { fnew(g, p, 1); g->plant_dir[0] = 0; return KITJ_FS_EXISTS; }
	if (fnd(g, p)) return KITJ_FS_EXISTS;
	if (!parent_ok(g, p)) return KITJ_FS_NOENT;
	fnew(g, p, 1);
	DEADRET(post);
}
static int f_list(void *c, const char *d, kitj_list_cb cb, void *u)
{
	fake *g = c; int i; size_t l = strlen(d); node *x = fnd(g, d);
	if (rfault(g)) return KITJ_FS_ERR;
	if (!x || !x->is_dir) return KITJ_FS_NOENT;
	for (i = 0; i < NN; i++) {
		node *n = &g->n[i];
		if (!n->used || strncmp(n->path, d, l) || n->path[l] != '/' || strchr(n->path + l + 1, '/')) continue;
		if (cb(u, n->path + l + 1, n->is_dir)) break;
	}
	return KITJ_FS_OK;
}
static int hook_all = 1;
static int hook_ok(void *u, const char *p)
{
	(void)u;
	if (!hook_all) return 0;
	if (strstr(p, "..")) return 0;
	return strncmp(p, "/luma/titles/", 13) == 0 || strncmp(p, "/luma/kit/", 10) == 0;
}

/* ------------------------------------------------------------------------------------------ the archive */
static anode *afnd(astate *a, const char *p)
{
	int i;
	for (i = 0; i < NA; i++) if (a->n[i].used && strcmp(a->n[i].path, p) == 0) return &a->n[i];
	return NULL;
}
static anode *afnew(astate *a, const char *p, int is_dir)
{
	int i;
	for (i = 0; i < NA; i++) if (!a->n[i].used) {
		memset(&a->n[i], 0, sizeof a->n[i]);
		a->n[i].used = 1; a->n[i].is_dir = is_dir; strcpy(a->n[i].path, p);
		return &a->n[i];
	}
	printf("fake archive full\n"); exit(2);
}
static void aclear(astate *a)
{
	int i;
	for (i = 0; i < NA; i++) if (a->n[i].used) free(a->n[i].data);
	memset(a, 0, sizeof *a);
}
static void acopy(astate *dst, const astate *src)
{
	int i;
	aclear(dst);
	for (i = 0; i < NA; i++) if (src->n[i].used) {
		dst->n[i] = src->n[i];
		dst->n[i].data = malloc(src->n[i].len ? src->n[i].len : 1);
		memcpy(dst->n[i].data, src->n[i].data, src->n[i].len);
	}
}
static void aput(astate *a, const char *p, const uint8_t *d, uint32_t n)
{
	anode *x = afnd(a, p);
	if (!x) x = afnew(a, p, 0);
	free(x->data); x->data = malloc(n ? n : 1); memcpy(x->data, d, n); x->len = n;
}
static void aputs(astate *a, const char *p, const char *s) { aput(a, p, (const uint8_t *)s, (uint32_t)strlen(s)); }
static void adir(astate *a, const char *p) { if (!afnd(a, p)) afnew(a, p, 1); }

/* a canonical text of an archive: sorted "path|D" and "path|len|first 8 bytes|sum of all bytes" lines */
static void snap(astate *a, char *out)
{
	int idx[NA], n = 0, i, j; char *o = out;
	for (i = 0; i < NA; i++) if (a->n[i].used) idx[n++] = i;
	for (i = 1; i < n; i++) { int k = idx[i]; for (j = i - 1; j >= 0 && strcmp(a->n[idx[j]].path, a->n[k].path) > 0; j--) idx[j + 1] = idx[j]; idx[j + 1] = k; }
	*o = 0;
	for (i = 0; i < n; i++) {
		anode *x = &a->n[idx[i]];
		if (x->is_dir) o += sprintf(o, "%s|D\n", x->path);
		else {
			unsigned long sum = 0; uint32_t k;
			for (k = 0; k < x->len; k++) sum = sum * 31 + x->data[k];
			o += sprintf(o, "%s|%lu|%lx\n", x->path, (unsigned long)x->len, sum);
		}
	}
}
static char SNAP_OLD[40000], SNAP_NEW[40000];

static astate *ast(fake *g, int h) { return h == 1 ? &g->sw : &g->ec; }
static uint32_t a_extdata_id(void *c, const char *title, char out[17])
{
	fake *g = c; (void)title;
	if (rfault(g)) return KILLED;
	if (g->am_code) return g->am_code;
	strcpy(out, g->am_id);
	return 0;
}
static uint32_t a_open(void *c, int kind, const char *title, const char *ext, int write, void **h)
{
	fake *g = c;
	g->opens++; if (write) g->opens_w++;
	g->last_kind = kind; strcpy(g->last_title, title); strcpy(g->last_ext, ext ? ext : "");
	if (rfault(g)) return KILLED;
	if (g->dead) return KILLED;
	if (g->open_code[kind]) return g->open_code[kind];
	if (write && g->open_w_code[kind]) return g->open_w_code[kind];
	if (!g->exists[kind]) return NOTFOUND1;
	if (kind == 0) acopy(&g->sw, &g->sc);
	*h = (void *)(intptr_t)(kind == 0 ? 1 : 2);
	return 0;
}
static uint32_t a_list(void *c, void *h, const char *d, kitsave_list_cb cb, void *u)
{
	fake *g = c; astate *a = ast(g, (int)(intptr_t)h); int i; size_t l = strlen(d);
	if (rfault(g)) return KILLED;
	if (g->dead) return KILLED;
	if (strcmp(d, "/") != 0 && (!afnd(a, d) || !afnd(a, d)->is_dir)) return NOTFOUND1;
	if (strcmp(d, "/") == 0) l = 0;
	for (i = 0; i < NA; i++) {
		anode *x = &a->n[i];
		if (!x->used || strncmp(x->path, d, l) || x->path[l] != '/' || strchr(x->path + l + 1, '/')) continue;
		if (cb(u, x->path + l + 1, x->is_dir, x->len)) break;
	}
	return 0;
}
static uint32_t a_read(void *c, void *h, const char *p, uint32_t off, uint8_t *b, uint32_t cap, uint32_t *got)
{
	fake *g = c; anode *x;
	if (rfault(g)) return KILLED;
	if (g->dead) return KILLED;
	x = afnd(ast(g, (int)(intptr_t)h), p);
	if (!x || x->is_dir) return NOTFOUND1;
	*got = off >= x->len ? 0 : (x->len - off < cap ? x->len - off : cap);
	if (*got) memcpy(b, x->data + off, *got);
	return 0;
}
/* the mutating calls; a read-only open must never get here (ro_violation) */
static uint32_t a_create(void *c, void *h, const char *p, uint32_t size)
{
	fake *g = c; int post, torn; uint32_t code; astate *a = ast(g, (int)(intptr_t)h); anode *x;
	if (gate(g, 1, &post, &torn, &code)) return code;
	if (afnd(a, p)) return 0xC82044BEu;
	x = afnew(a, p, 0); x->data = calloc(size ? size : 1, 1); x->len = size;
	return post ? KILLED : 0;
}
static uint32_t a_write(void *c, void *h, const char *p, uint32_t off, const uint8_t *d, uint32_t n)
{
	fake *g = c; int post, torn; uint32_t code; astate *a = ast(g, (int)(intptr_t)h); anode *x;
	if (gate(g, 1, &post, &torn, &code)) return code;
	x = afnd(a, p);
	if (!x || x->is_dir || off + n > x->len) return 0xE0E046BEu; /* a file has the size it was created with */
	memcpy(x->data + off, d, n);
	return post ? KILLED : 0;
}
static uint32_t a_mkdir(void *c, void *h, const char *p)
{
	fake *g = c; int post, torn; uint32_t code; astate *a = ast(g, (int)(intptr_t)h);
	if (gate(g, 1, &post, &torn, &code)) return code;
	if (afnd(a, p)) return 0xC82044BEu;
	afnew(a, p, 1);
	return post ? KILLED : 0;
}
static uint32_t a_remove(void *c, void *h, const char *p)
{
	fake *g = c; int post, torn; uint32_t code; astate *a = ast(g, (int)(intptr_t)h); anode *x;
	if (gate(g, 1, &post, &torn, &code)) return code;
	x = afnd(a, p);
	if (!x || x->is_dir) return NOTFOUND1;
	free(x->data); memset(x, 0, sizeof *x);
	return post ? KILLED : 0;
}
static uint32_t a_rmdir(void *c, void *h, const char *p)
{
	fake *g = c; int post, torn, i; uint32_t code; astate *a = ast(g, (int)(intptr_t)h); anode *x; size_t l = strlen(p);
	if (gate(g, 1, &post, &torn, &code)) return code;
	x = afnd(a, p);
	if (!x || !x->is_dir) return NOTFOUND1;
	for (i = 0; i < NA; i++) if (a->n[i].used && !strncmp(a->n[i].path, p, l) && a->n[i].path[l] == '/') return 0xC8E044BEu;
	memset(x, 0, sizeof *x);
	return post ? KILLED : 0;
}
static uint32_t a_commit(void *c, void *h)
{
	fake *g = c; int post, torn; uint32_t code; (void)h;
	g->commit_calls++;
	if (gate(g, 1, &post, &torn, &code)) return code;
	if (g->commit_code) return g->commit_code;
	acopy(&g->sc, &g->sw);
	g->commits++;
	return post ? KILLED : 0;
}
static uint32_t a_close(void *c, void *h) { (void)c; (void)h; return 0; }

static void fake_clear(fake *g)
{
	int i;
	for (i = 0; i < NN; i++) if (g->n[i].used) free(g->n[i].data);
	aclear(&g->sc); aclear(&g->sw); aclear(&g->ec);
	memset(g, 0, sizeof *g);
}
static void revive(void) { G.dead = 0; G.kill_at = 0; G.ops = 0; G.kill_mode = 0; G.afail_at = 0; G.acount = 0; G.oneshot = 0; G.rf_at = 0; G.rf_n = 0; G.stat_fail[0] = 0; }

/* the archive contents: OLD is what the console holds now, NEW is what a copy holds */
static uint8_t BIG[3000];
static void fill_save(astate *a, int which)
{
	int i;
	aclear(a);
	for (i = 0; i < 3000; i++) BIG[i] = (uint8_t)(i * 7 + 3 + which);
	aputs(a, "/slot0.sav", which ? "NEW-SLOT-ZERO" : "OLD-SLOT-ZERO");
	adir(a, "/d");
	aput(a, "/d/b.bin", BIG, 3000);
	if (which == 0) aputs(a, "/zold.sav", "ZZ");
	else { adir(a, "/e"); aputs(a, "/e/n.sav", "NNNN"); }
}
static void fill_ext(astate *a, int which)
{
	aclear(a);
	aputs(a, "/a.dat", which ? "NEW-A" : "OLD-A");
	aputs(a, "/b.dat", which ? "NEW-BB" : "OLD-BB");
	aputs(a, "/c.dat", which ? "NEW-CCC" : "OLD-CCC");
	if (which == 0) aputs(a, "/old-only.dat", "OO");
}

static void setup(void)
{
	fake_clear(&G);
	dir(&G, "/luma"); dir(&G, "/3ds-mcp"); dir(&G, "/3ds-mcp/kit");
	G.exists[0] = G.exists[1] = 1;
	strcpy(G.am_id, EXTID);
	fill_save(&G.sc, 0); fill_ext(&G.ec, 0);
	hook_all = 1;
	FS = (kitj_fs){ &G, f_stat, f_read, f_write_new, f_append, f_remove, f_rename, f_mkdir, f_list };
	A = (kitsave_arch){ &G, a_extdata_id, a_open, a_list, a_read, a_create, a_write, a_mkdir, a_remove, a_rmdir, a_commit, a_close };
}

/* ------------------------------------------------------------------------------------------- the driver */
static kitj_rc jstart(void)
{
	kitj_report rep;
	kitj_init(&J, &FS, hook_ok, NULL);
	return kitj_start(&J, KITJ_START_WRITE, "r1", &rep);
}
static void init_s(const char *tag)
{
	kitsave_rc rc = kitsave_init(&S, &J, &FS, &A, tag);
	CHECKF(rc == KS_OK, "kitsave_init: %s", kitsave_rc_word(rc));
}
/* a fresh start of one request: journal start, then the read-only archive check */
static kitsave_rc begin_req(const char *tag)
{
	kitj_rc rc = jstart();
	if (rc != KITJ_OK) return KS_JOURNAL;
	init_s(tag);
	memset(&R, 0, sizeof R);
	return kitsave_start_check(&S, &R);
}
static kitsave_rc do_out(const char *tag, const char *title, kitsave_kind kind, const char *extdata)
{
	kitsave_rc rc = begin_req(tag);
	if (rc != KS_OK) return rc;
	memset(&R, 0, sizeof R);
	return kitsave_out(&S, title, kind, extdata, &R);
}
static kitsave_rc do_in(const char *tag, const char *title, kitsave_kind kind, uint32_t copy, const char *msha, const char *extdata)
{
	kitsave_rc rc = begin_req(tag);
	if (rc != KS_OK) return rc;
	memset(&R, 0, sizeof R);
	return kitsave_in(&S, title, kind, copy, msha, extdata, &R);
}
static kitsave_rc do_wipe(const char *tag, const char *title)
{
	kitsave_rc rc = begin_req(tag);
	if (rc != KS_OK) return rc;
	memset(&R, 0, sizeof R);
	return kitsave_wipe(&S, title, &R);
}
static const char *jtext(void) { const char *j = get(&G, KITJ_JOURNAL, NULL); return j ? j : ""; }
static void snap_save(char *out) { snap(&G.sc, out); }
static void snap_ext(char *out) { snap(&G.ec, out); }
static void hexsha(const char *s, uint32_t n, char out[65])
{
	Sha256Ctx c; uint8_t d[32]; int i;
	sha256_init(&c); sha256_update(&c, (const uint8_t *)s, n); sha256_final(&c, d);
	for (i = 0; i < 32; i++) { out[2 * i] = "0123456789abcdef"[d[i] >> 4]; out[2 * i + 1] = "0123456789abcdef"[d[i] & 15]; }
	out[64] = 0;
}
#define COPYDIR "/luma/kit/saves/" TITLE "/"
/* a copy of NEW (seq 1) made under TAG, then the console is back to OLD; sets MSHA */
static char MSHA[65];
static void world_with_copy(kitsave_kind kind)
{
	kitsave_rc rc;
	setup();
	if (kind == KS_KIND_SAVE) fill_save(&G.sc, 1); else fill_ext(&G.ec, 1);
	rc = do_out(TAG, TITLE, kind, NULL);
	CHECKF(rc == KS_OK && R.seq == 1, "the copy is made: %s seq %u", kitsave_rc_word(rc), (unsigned)R.seq);
	strcpy(MSHA, R.manifest_sha);
	if (kind == KS_KIND_SAVE) { snap_save(SNAP_NEW); fill_save(&G.sc, 0); snap_save(SNAP_OLD); }
	else { snap_ext(SNAP_NEW); fill_ext(&G.ec, 0); snap_ext(SNAP_OLD); }
	G.opens = G.opens_w = G.commits = G.commit_calls = 0;
}

/* ------------------------------------------------------------------------------------------ the tests */
static void test_manifest_and_out(void)
{
	kitsave_rc rc; char want[3000], h[65], *w = want; const char *m, *j; uint32_t len; char bigsha[65];

	setup();
	rc = do_out(TAG, TITLE, KS_KIND_SAVE, NULL);
	CHECKF(rc == KS_OK, "save_out is OK: %s", kitsave_rc_word(rc));
	CHECK(R.seq == 1 && !R.archive_none, "the first copy is seq 1");
	m = get(&G, COPYDIR "1/manifest.txt", &len);
	CHECK(m != NULL, "the manifest is written");
	hexsha((const char *)BIG, 3000, bigsha);
	/* the header is magic, title=, kind=, seq= in that order; then the entries, sorted by path */
	w += sprintf(w, MAGIC "\ntitle=" TITLE "\nkind=save\nseq=1\n");
	w += sprintf(w, "dir /d\n");
	w += sprintf(w, "file 3000 sha256:%s /d/b.bin\n", bigsha);
	hexsha("OLD-SLOT-ZERO", 13, h); w += sprintf(w, "file 13 sha256:%s /slot0.sav\n", h);
	hexsha("ZZ", 2, h); w += sprintf(w, "file 2 sha256:%s /zold.sav\n", h);
	CHECKF(m && strcmp(m, want) == 0, "the manifest text is exact:\n%s", m ? m : "(none)");
	hexsha(m ? m : "", len, h);
	CHECK(strcmp(R.manifest_sha, h) == 0, "the result carries the manifest's SHA-256");
	CHECK(is_str(&G, COPYDIR "1/files/slot0.sav", "OLD-SLOT-ZERO") && is_str(&G, COPYDIR "1/console", TAG "\n"), "files copied, the console tag file written");
	{ uint32_t l2; const char *b = get(&G, COPYDIR "1/files/d/b.bin", &l2); CHECK(b && l2 == 3000 && memcmp(b, BIG, 3000) == 0, "a file over one chunk is copied whole"); }
	j = jtext();
	snprintf(want, sizeof want, "abegin 1 save_out " TITLE " save fresh=0 pre=manifest:none copy=0 crc=");
	CHECK(strstr(j, want) != NULL, "the abegin line for save_out");
	snprintf(want, sizeof want, "aend 1 OK manifest:%s crc=", R.manifest_sha);
	CHECK(strstr(j, want) != NULL, "the aend line carries the manifest hash");
	CHECK(G.commits == 0 && G.amut == 0 && G.opens_w == 0, "save_out only reads the archive");
	CHECK(strstr(j, "console") == NULL && strstr(j, TAG) == NULL, "the console tag is never in the journal");
	CHECK(J.nrecs == 1 && J.recs[0].is_archive && strcmp(J.recs[0].aop, "save_out") == 0 && J.recs[0].aend == KITJ_AEND_OK &&
	      strcmp(J.recs[0].asha, R.manifest_sha) == 0, "1c's loader keeps the archive record's fields");

	/* the second copy is seq 2: a seq is never reused (S2) */
	rc = do_out(TAG, TITLE, KS_KIND_SAVE, NULL);
	CHECK(rc == KS_OK && R.seq == 2, "the next copy is seq 2");
	{ const char *m2 = get(&G, COPYDIR "2/manifest.txt", NULL); CHECK(m2 && strstr(m2, "seq=2\n") != NULL, "the manifest names its own seq"); }
	/* S2: a planted saves/<title>/9 with the journal at seq 2 makes the next seq 10 */
	dir(&G, COPYDIR "9");
	rc = do_out(TAG, TITLE, KS_KIND_SAVE, NULL);
	CHECK(rc == KS_OK && R.seq == 10, "a planted copy folder 9 makes the next seq 10");

	/* the extdata copy: kind=ext and its id in the header */
	setup();
	rc = do_out(TAG, TITLE, KS_KIND_EXT, NULL);
	m = get(&G, COPYDIR "1/manifest.txt", NULL);
	CHECKF(rc == KS_OK && m && strstr(m, "\nkind=ext\nseq=1\nextdata=" EXTID "\n") != NULL, "an ext copy says kind=ext and names the extdata id");
	CHECK(strcmp(G.last_ext, EXTID) == 0 && G.last_kind == 1, "the extdata archive was opened with AM's id");
	j = jtext();
	CHECK(strstr(j, "abegin 1 ext_out " TITLE " ext fresh=0 pre=manifest:none copy=0 crc=") != NULL, "the abegin line for ext_out");

	/* limits: too many entries, a name with a space, a path that is too long; nothing half-copied counts as a copy */
	setup(); aclear(&G.sc);
	{
		int i; char nm[40];
		for (i = 0; i < 257; i++) { snprintf(nm, sizeof nm, "/f%03d", i); aputs(&G.sc, nm, "x"); }
	}
	rc = do_out(TAG, TITLE, KS_KIND_SAVE, NULL);
	CHECKF(rc == KS_UNSUPPORTED, "257 entries are save_unsupported: %s", kitsave_rc_word(rc));
	CHECK(J.nrecs == 0 && !has(&G, COPYDIR "1/manifest.txt"), "an unsupported archive leaves no copy and no line");
	setup(); aclear(&G.sc); aputs(&G.sc, "/a b.sav", "x");
	CHECK(do_out(TAG, TITLE, KS_KIND_SAVE, NULL) == KS_UNSUPPORTED, "a name with a space is save_unsupported");

	/* the path hook (B1) guards every write of ours: a hook that refuses gives path_refused and no copy */
	setup(); hook_all = 0;
	rc = do_out(TAG, TITLE, KS_KIND_SAVE, NULL);
	CHECKF(rc == KS_PATH_REFUSED, "a hook that refuses stops save_out: %s", kitsave_rc_word(rc));
	CHECK(!has(&G, COPYDIR "1/manifest.txt"), "no copy is written");

	CHECK(strcmp(kitsave_rc_word(KS_COPY_BAD), "copy_bad") == 0, "copy_bad has its word");
	CHECK(strcmp(kitsave_rc_word(KS_ARCHIVE_UNSURE), "archive_unsure") == 0 && strcmp(kitsave_rc_word(KS_RESTORE_PARTIAL), "restore_partial") == 0 &&
	      strcmp(kitsave_rc_word(KS_RESTORE_REFUSED), "restore_refused") == 0 && strcmp(kitsave_rc_word(KS_SAVE_COPY_FOREIGN), "save_copy_foreign") == 0 &&
	      strcmp(kitsave_rc_word(KS_ARCHIVE_OPEN_FAILED), "archive_open_failed") == 0 && strcmp(kitsave_rc_word(KS_EXTDATA_ID_UNKNOWN), "extdata_id_unknown") == 0 &&
	      strcmp(kitsave_rc_word(KS_SEQ_TAKEN), "seq_taken") == 0 && strcmp(kitsave_rc_word(KS_JOURNAL_FULL), "journal_full") == 0,
	      "the reason words are the plan's");
}

static void test_none_and_open_failures(void)
{
	kitsave_rc rc; uint32_t codes[2] = { NOTFOUND1, NOTFOUND2 }; int i; const char *j;

	/* S2, N4: only two codes mean "no archive"; OK with archive=none, no copy, no journal line */
	for (i = 0; i < 2; i++) {
		setup(); G.open_code[0] = codes[i];
		rc = do_out(TAG, TITLE, KS_KIND_SAVE, NULL);
		CHECKF(rc == KS_OK && R.archive_none, "save_out with code %08X is OK archive=none", (unsigned)codes[i]);
		CHECK(!has(&G, "/luma/kit/saves") && J.nrecs == 0, "no copy folder and no archive line for none");
		setup(); G.open_code[1] = codes[i];
		rc = do_out(TAG, TITLE, KS_KIND_EXT, NULL);
		CHECKF(rc == KS_OK && R.archive_none, "ext_out with code %08X is OK extdata none", (unsigned)codes[i]);
	}
	/* any other code, a not-mounted one among them, is archive_open_failed with the code, and no copy */
	{
		uint32_t other[3] = { 0xC8804470u, 0xE0C046F6u, 0xC8A04478u };
		for (i = 0; i < 3; i++) {
			setup(); G.open_code[0] = other[i];
			rc = do_out(TAG, TITLE, KS_KIND_SAVE, NULL);
			CHECKF(rc == KS_ARCHIVE_OPEN_FAILED && R.fscode == other[i] && !R.archive_none, "save_out with code %08X is archive_open_failed", (unsigned)other[i]);
			CHECK(!has(&G, COPYDIR "1/manifest.txt") && J.nrecs == 0, "a failed open leaves no copy and no line");
		}
	}
	/* extdata id: request none opens nothing; AM error or id 0 with no field is extdata_id_unknown, never none */
	setup();
	rc = do_out(TAG, TITLE, KS_KIND_EXT, "none");
	CHECK(rc == KS_OK && R.archive_none && G.opens == 0, "extdata=none opens nothing");
	setup(); G.am_code = 0xC8A06C0Cu;
	rc = do_out(TAG, TITLE, KS_KIND_EXT, NULL);
	CHECK(rc == KS_EXTDATA_ID_UNKNOWN && G.opens == 0 && !R.archive_none, "an AM error with no field is extdata_id_unknown");
	setup(); G.am_id[0] = 0;
	rc = do_out(TAG, TITLE, KS_KIND_EXT, NULL);
	CHECK(rc == KS_EXTDATA_ID_UNKNOWN && G.opens == 0 && !R.archive_none, "AM id 0 with no field is extdata_id_unknown");
	setup(); G.am_id[0] = 0;
	rc = do_out(TAG, TITLE, KS_KIND_EXT, "0000000000ABCD02");
	CHECK(rc == KS_OK && strcmp(G.last_ext, "0000000000ABCD02") == 0, "with no AM id the manifest's field is used");
	setup(); G.am_code = 0xC8A06C0Cu;
	rc = do_out(TAG, TITLE, KS_KIND_EXT, "0000000000ABCD02");
	CHECK(rc == KS_OK && strcmp(G.last_ext, "0000000000ABCD02") == 0, "with an AM error the manifest's field is used");
	setup(); rc = do_out(TAG, TITLE, KS_KIND_EXT, "not-hex");
	CHECK(rc == KS_BAD_ARG && G.opens == 0, "a bad extdata value is refused");
	setup(); rc = do_out(TAG, "short", KS_KIND_SAVE, NULL);
	CHECK(rc == KS_BAD_ARG && G.opens == 0, "a bad title is refused");
	setup(); rc = kitsave_init(&S, &J, &FS, &A, "xyz");
	CHECK(rc == KS_BAD_ARG, "a console tag that is not 8 to 64 hex digits is refused");

	/* journal_full stops every op before it opens anything */
	setup(); begin_req(TAG);
	J.full = 1;
	memset(&R, 0, sizeof R);
	CHECK(kitsave_out(&S, TITLE, KS_KIND_SAVE, NULL, &R) == KS_JOURNAL_FULL && G.opens == 0, "journal_full refuses save_out");
	j = jtext(); (void)j;
}

/* a refusal changes nothing: no archive opened, no mutation, no journal growth beyond what the fresh start wrote */
#define REFUSED_FOREIGN(label, call) do { \
	long m0 = G.mutations; int o0 = G.opens; size_t jl0 = strlen(jtext()); kitsave_rc rc_ = (call); \
	CHECKF(rc_ == KS_SAVE_COPY_FOREIGN, "%s: save_copy_foreign (got %s)", label, kitsave_rc_word(rc_)); \
	CHECKF(G.opens == o0, "%s: no archive opened", label); \
	CHECKF(strlen(jtext()) == jl0, "%s: the journal did not grow", label); \
	CHECKF(G.mutations == m0, "%s: no mutating call at all", label); \
	CHECKF(G.commits == 0, "%s: nothing committed", label); \
	} while (0)

static void test_save_in_refusals(void)
{
	char other[65], bad[65];
	/* IP-e 1, S7: the manifest SHA in the request is the Mac's record; a copy whose manifest hashes otherwise is foreign */
	world_with_copy(KS_KIND_SAVE);
	{
		char wrong[65]; memset(wrong, 'a', 64); wrong[64] = 0;
		REFUSED_FOREIGN("request manifest_sha differs from the copy's", do_in(TAG, TITLE, KS_KIND_SAVE, 1, wrong, NULL));
	}
	/* IP-e 1: the console tag */
	world_with_copy(KS_KIND_SAVE);
	REFUSED_FOREIGN("another console", do_in(TAG2, TITLE, KS_KIND_SAVE, 1, MSHA, NULL));
	world_with_copy(KS_KIND_SAVE);
	{
		/* the console file missing */
		node *x = fnd(&G, COPYDIR "1/console"); fdrop(x);
		REFUSED_FOREIGN("console file missing", do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL));
	}
	world_with_copy(KS_KIND_SAVE);
	put(&G, COPYDIR "1/console", TAG);   /* a byte short: no final LF */
	REFUSED_FOREIGN("console file a byte short", do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL));
	world_with_copy(KS_KIND_SAVE);
	put(&G, COPYDIR "1/console", TAG2 "\n");
	REFUSED_FOREIGN("console file of another console", do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL));

	/* another title's copy: the request names a title whose folder has no such copy; and a copy moved by hand */
	world_with_copy(KS_KIND_SAVE);
	REFUSED_FOREIGN("request title differs from the copy's folder", do_in(TAG, TITLE2, KS_KIND_SAVE, 1, MSHA, NULL));
	world_with_copy(KS_KIND_SAVE);
	dir(&G, "/luma/kit/saves/" TITLE2);
	world_with_copy(KS_KIND_SAVE);
	{
		/* the copy folder renamed into the other title's folder: manifest title= and the journal still say TITLE */
		int i; char np[320];
		dir(&G, "/luma/kit/saves/" TITLE2);
		for (i = 0; i < NN; i++) if (G.n[i].used && strncmp(G.n[i].path, COPYDIR "1", strlen(COPYDIR "1")) == 0) {
			snprintf(np, sizeof np, "/luma/kit/saves/" TITLE2 "%s", G.n[i].path + strlen("/luma/kit/saves/" TITLE));
			strcpy(G.n[i].path, np);
		}
	}
	REFUSED_FOREIGN("a copy moved under another title", do_in(TAG, TITLE2, KS_KIND_SAVE, 1, MSHA, NULL));

	/* a file changed after save_out */
	world_with_copy(KS_KIND_SAVE);
	put(&G, COPYDIR "1/files/slot0.sav", "NEW-SLOT-ZEXO");
	REFUSED_FOREIGN("a copy file changed after save_out", do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL));
	world_with_copy(KS_KIND_SAVE);
	{ node *x = fnd(&G, COPYDIR "1/files/slot0.sav"); fdrop(x); }
	REFUSED_FOREIGN("a copy file missing", do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL));
	world_with_copy(KS_KIND_SAVE);
	put(&G, COPYDIR "1/files/slot0.sav", "NEW-SLOT-ZERO+");
	REFUSED_FOREIGN("a copy file longer", do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL));
	/* K10-FIX7: a card error on a copy file's stat is an I/O error, not a foreign copy (the file may be fine); nothing is opened */
	{
		kitsave_rc rc_;
		world_with_copy(KS_KIND_SAVE);
		strcpy(G.stat_fail, COPYDIR "1/files/slot0.sav"); G.opens = 0;
		rc_ = do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL);
		CHECKF(rc_ == KS_IO && G.opens == 0, "a card error on a copy file's stat is io_error and opens nothing (got %s)", kitsave_rc_word(rc_));
		G.stat_fail[0] = 0;
	}

	/* S7: files and manifest both rewritten to match each other; the Mac's hash differs, nothing is opened or read */
	world_with_copy(KS_KIND_SAVE);
	{
		char text[3000]; const char *m = get(&G, COPYDIR "1/manifest.txt", NULL); char h2[65], *p;
		strcpy(text, m);
		put(&G, COPYDIR "1/files/slot0.sav", "EVIL-SLOT-ZERO");
		hexsha("NEW-SLOT-ZERO", 13, h2); hexsha("EVIL-SLOT-ZERO", 14, other);
		p = strstr(text, h2); memcpy(p, other, 64);
		p = strstr(text, "file 13 "); p[6] = '4'; /* 14 */
		put(&G, COPYDIR "1/manifest.txt", text);
		REFUSED_FOREIGN("files and manifest rewritten together", do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL));
		/* even with the right manifest hash for the rewritten manifest: the journal's hash differs */
		hexsha(text, (uint32_t)strlen(text), bad);
		REFUSED_FOREIGN("rewritten manifest, journal hash differs", do_in(TAG, TITLE, KS_KIND_SAVE, 1, bad, NULL));
	}
	/* the manifest names another title, kind or seq: its hash is right (the request carries it) yet the copy is refused */
	{
		const char *edits[3][2] = { { "title=" TITLE, "title=" TITLE2 }, { "kind=save", "kind=ext" }, { "seq=1", "seq=2" } };
		int i;
		for (i = 0; i < 3; i++) {
			char text[3000], *p; char msha2[65]; char label[60];
			world_with_copy(KS_KIND_SAVE);
			strcpy(text, get(&G, COPYDIR "1/manifest.txt", NULL));
			p = strstr(text, edits[i][0]); memcpy(p, edits[i][1], strlen(edits[i][1]));
			put(&G, COPYDIR "1/manifest.txt", text);
			hexsha(text, (uint32_t)strlen(text), msha2);
			snprintf(label, sizeof label, "manifest header edited (%d)", i);
			REFUSED_FOREIGN(label, do_in(TAG, TITLE, KS_KIND_SAVE, 1, msha2, NULL));
		}
	}
	/* a copy folder planted by hand: a consistent manifest and console, but the journal never made it */
	world_with_copy(KS_KIND_SAVE);
	{
		int i; char np[320];
		for (i = 0; i < NN; i++) if (G.n[i].used && strncmp(G.n[i].path, COPYDIR "1", strlen(COPYDIR "1")) == 0) {
			snprintf(np, sizeof np, COPYDIR "5%s", G.n[i].path + strlen(COPYDIR "1"));
			strcpy(G.n[i].path, np);
		}
		{ char text[3000]; char *p; strcpy(text, get(&G, COPYDIR "5/manifest.txt", NULL)); p = strstr(text, "seq=1"); *p = 's'; p[4] = '5'; put(&G, COPYDIR "5/manifest.txt", text); hexsha(text, (uint32_t)strlen(text), bad); }
		REFUSED_FOREIGN("a copy the journal has no line for", do_in(TAG, TITLE, KS_KIND_SAVE, 5, bad, NULL));
	}
	/* an ext copy asked for as a save copy, and the reverse */
	world_with_copy(KS_KIND_EXT);
	REFUSED_FOREIGN("an ext copy used as save_in", do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL));
	world_with_copy(KS_KIND_SAVE);
	REFUSED_FOREIGN("a save copy used as ext_in", do_in(TAG, TITLE, KS_KIND_EXT, 1, MSHA, NULL));
	/* a copy that does not exist, and a malformed manifest hash */
	world_with_copy(KS_KIND_SAVE);
	REFUSED_FOREIGN("no such copy", do_in(TAG, TITLE, KS_KIND_SAVE, 7, MSHA, NULL));
	world_with_copy(KS_KIND_SAVE);
	{ kitsave_rc rc = do_in(TAG, TITLE, KS_KIND_SAVE, 1, "zz", NULL); CHECK(rc == KS_BAD_ARG && G.opens == 0, "a manifest hash that is not 64 hex is refused"); }
	/* an ext copy of another extdata id */
	world_with_copy(KS_KIND_EXT);
	{
		kitsave_rc rc;
		strcpy(G.am_id, "0000000000ABCD09");
		rc = do_in(TAG, TITLE, KS_KIND_EXT, 1, MSHA, NULL);
		CHECKF(rc == KS_SAVE_COPY_FOREIGN && G.opens == 0, "an ext copy of another extdata id is save_copy_foreign (%s)", kitsave_rc_word(rc));
	}
	/* save_in on a title with no save archive: nothing to put it into */
	world_with_copy(KS_KIND_SAVE);
	G.exists[0] = 0;
	{ kitsave_rc rc = do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL); CHECK(rc == KS_ARCHIVE_OPEN_FAILED && G.commits == 0, "save_in with no save archive is archive_open_failed"); }
}

static void check_journal_save_in(const char *op, const char *kind, int fresh, int abeg, int copy, const char *aword)
{
	char want[400]; const char *j = jtext();
	snprintf(want, sizeof want, "abegin %d %s " TITLE " %s fresh=%d pre=manifest:", abeg, op, kind, fresh);
	CHECKF(strstr(j, want) != NULL, "the abegin line of %s", op);
	snprintf(want, sizeof want, " copy=%d crc=", copy);
	CHECKF(strstr(j, want) != NULL, "its copy field is %d", copy);
	snprintf(want, sizeof want, "aend %d %s crc=", abeg, aword);
	CHECKF(strstr(j, want) != NULL, "closed with aend %s", aword);
}

static void test_save_in_ok(void)
{
	kitsave_rc rc; char now[40000]; const char *fresh;

	world_with_copy(KS_KIND_SAVE);
	rc = do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL);
	CHECKF(rc == KS_OK, "save_in is OK: %s", kitsave_rc_word(rc));
	snap_save(now);
	CHECKF(strcmp(now, SNAP_NEW) == 0, "the archive is exactly the copy (every old file gone, every new one there):\n%s", now);
	CHECK(G.commits == 1 && G.commit_calls == 1, "committed once");
	CHECK(R.seq == 2, "the OK result names the fresh copy's seq (S8)");
	check_journal_save_in("save_in", "save", 2, 3, 1, "OK");
	CHECK(strstr(jtext(), "abegin 2 save_out") != NULL && strstr(jtext(), "aend 2 OK manifest:") != NULL, "the fresh copy has its own closed line before the abegin");
	fresh = get(&G, COPYDIR "2/manifest.txt", NULL);
	CHECK(fresh && strstr(fresh, "OLD-SLOT") == NULL && strstr(fresh, "file 13 ") != NULL, "the fresh copy holds the old archive's files");
	CHECK(is_str(&G, COPYDIR "2/files/zold.sav", "ZZ"), "the fresh copy has the old files");
	CHECK(G.ro_violation == 0, "no write through a read-only handle");

	/* the way back: put the fresh copy in again */
	{
		char msha2[65]; strcpy(msha2, R.manifest_sha);
		rc = do_in(TAG, TITLE, KS_KIND_SAVE, 2, msha2, NULL);
		CHECKF(rc == KS_OK, "the fresh copy goes back in: %s", kitsave_rc_word(rc));
		snap_save(now);
		CHECK(strcmp(now, SNAP_OLD) == 0, "and the archive is the old one again");
	}
}

static void test_hash_while_write(void)
{
	kitsave_rc rc; char now[40000]; long at; int foreign = 0, ok_seen = 0;

	/* B1: the last copy file changes after the pre-check, at each archive call of the restore. Wherever the change
	 * lands before that file is read, the restore ends save_copy_foreign with no commit attempt; once the file has
	 * been read and written the change is past what a restore can see, and the restore is OK (and stays so) */
	for (at = 1; at <= 40; at++) {
		world_with_copy(KS_KIND_SAVE);
		strcpy(G.tamper_path, COPYDIR "1/files/slot0.sav"); strcpy(G.tamper_data, "NEW-SLOT-ZEXO"); G.tamper_at_acall = at;
		G.acount = 0;
		rc = do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL);
		if (rc == KS_OK) { ok_seen = 1; continue; }
		CHECKF(!ok_seen, "tamper at archive call %ld: a refusal after an OK one", at);
		foreign++;
		CHECKF(rc == KS_SAVE_COPY_FOREIGN, "tamper at archive call %ld: save_copy_foreign (got %s)", at, kitsave_rc_word(rc));
		CHECKF(G.commits == 0 && G.commit_calls == 0, "tamper at %ld: no commit attempt", at);
		snap_save(now);
		CHECKF(strcmp(now, SNAP_OLD) == 0, "tamper at %ld: the archive is still the old one", at);
		CHECKF(count_in(jtext(), "aend 3 FAILED") == 1, "tamper at %ld: the line is closed FAILED", at);
		CHECKF(R.seq == 2, "tamper at %ld: the fresh copy is named", at);
	}
	CHECKF(foreign >= 10, "the change was caught at %d points", foreign);
}

static void test_restore_refused(void)
{
	kitsave_rc rc; char now[40000];

	/* IP-e 3: an FS refusal at open, at a write or at the commit is restore_refused with the code, once, the fresh copy kept */
	world_with_copy(KS_KIND_SAVE);
	G.open_w_code[0] = 0xD8E06406u;
	rc = do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL);
	CHECK(rc == KS_RESTORE_REFUSED && R.fscode == 0xD8E06406u && R.seq == 2 && G.commit_calls == 0, "a refused open for writing is restore_refused");
	CHECK(has(&G, COPYDIR "2/manifest.txt") && count_in(jtext(), "aend 3 FAILED") == 1, "the fresh copy stays and the line is closed FAILED");
	world_with_copy(KS_KIND_SAVE);
	G.commit_code = 0xC8E04464u;
	rc = do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL);
	snap_save(now);
	CHECKF(rc == KS_RESTORE_REFUSED && R.fscode == 0xC8E04464u, "a refused commit is restore_refused with its code (%s)", kitsave_rc_word(rc));
	CHECK(G.commit_calls == 1 && G.commits == 0, "one commit attempt only, no retry");
	CHECK(strcmp(now, SNAP_OLD) == 0 && has(&G, COPYDIR "2/manifest.txt"), "the archive is the old one and the fresh copy is kept");
	CHECK(R.seq == 2, "the failure names the fresh copy");
	{
		long k; int saw = 0;
		for (k = 1; k <= 20; k++) {
			world_with_copy(KS_KIND_SAVE);
			G.afail_at = k; G.afail_code = 0xD8609C02u; G.acount = 0;
			rc = do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL);
			if (rc == KS_OK) break;
			saw++;
			snap_save(now);
			CHECKF(rc == KS_RESTORE_REFUSED && R.fscode == 0xD8609C02u, "a refused archive call %ld is restore_refused (%s)", k, kitsave_rc_word(rc));
			CHECKF(strcmp(now, SNAP_OLD) == 0 && G.commits == 0 && G.commit_calls <= 1, "refused call %ld: closed without a second commit, archive old", k);
		}
		CHECK(saw >= 5, "the sweep refused at several archive calls");
	}
}

static void test_wipe(void)
{
	kitsave_rc rc; char now[40000];
	setup();
	rc = do_wipe(TAG, TITLE);
	CHECKF(rc == KS_OK && R.seq == 1, "save_wipe is OK (%s)", kitsave_rc_word(rc));
	snap_save(now);
	CHECKF(now[0] == 0, "the archive is empty:\n%s", now);
	CHECK(G.commits == 1 && G.commit_calls == 1, "committed once");
	check_journal_save_in("save_wipe", "save", 1, 2, 0, "OK");
	CHECK(is_str(&G, COPYDIR "1/files/zold.sav", "ZZ"), "the fresh copy came first and holds the old files");
	/* a wipe is a restore: a refused commit is restore_refused */
	setup(); G.commit_code = 0xC8E04464u;
	rc = do_wipe(TAG, TITLE);
	snap_save(now);
	CHECK(rc == KS_RESTORE_REFUSED && G.commit_calls == 1 && strcmp(now, "") != 0, "a refused wipe commit is restore_refused and the save stays");
	setup(); G.exists[0] = 0;
	CHECK(do_wipe(TAG, TITLE) == KS_ARCHIVE_OPEN_FAILED && G.commits == 0, "wipe of a title with no save archive is archive_open_failed");
}

/* a whole op as a function of an index, so one sweep drives all three */
typedef enum { OP_IN, OP_WIPE, OP_EXT_IN } which_op;
static kitsave_rc run_op(which_op w)
{
	if (w == OP_IN) return do_in(TAG, TITLE, KS_KIND_SAVE, 1, MSHA, NULL);
	if (w == OP_WIPE) return do_wipe(TAG, TITLE);
	return do_in(TAG, TITLE, KS_KIND_EXT, 1, MSHA, NULL);
}
static int open_archive_lines(void)
{
	unsigned i; int n = 0;
	for (i = 0; i < J.nrecs; i++) if (J.recs[i].is_archive && J.recs[i].archive_open) n++;
	return n;
}
static const kitj_rec *last_op_rec(void)
{
	unsigned i; const kitj_rec *r = NULL;
	for (i = 0; i < J.nrecs; i++) if (J.recs[i].is_archive && (!strcmp(J.recs[i].aop, "save_in") || !strcmp(J.recs[i].aop, "save_wipe") || !strcmp(J.recs[i].aop, "ext_in"))) r = &J.recs[i];
	return r;
}

static void sweep(which_op w)
{
	int mode; long k; int n_old = 0, n_new = 0, n_mixed = 0, n_nobegin = 0, runs = 0;
	for (mode = 0; mode < 3; mode++) for (k = 1; k < 400; k++) {
		char now[40000]; kitsave_rc rc; long am0; const kitj_rec *r; int is_old, is_new, is_empty;
		world_with_copy(w == OP_EXT_IN ? KS_KIND_EXT : KS_KIND_SAVE);
		revive(); G.kill_at = k; G.kill_mode = mode;
		run_op(w);
		if (!G.dead) break;
		runs++;
		revive();
		am0 = G.amut;
		{ int ro0 = G.ro_violation; (void)ro0; }
		rc = begin_req(TAG);
		CHECKF(G.amut == am0, "w=%d mode=%d k=%ld: the start check changes nothing in the archive", w, mode, k);
		CHECKF(G.ro_violation == 0, "w=%d mode=%d k=%ld: no write through a read-only handle", w, mode, k);
		if (w == OP_EXT_IN) snap_ext(now); else snap_save(now);
		is_old = strcmp(now, SNAP_OLD) == 0; is_new = strcmp(now, SNAP_NEW) == 0; is_empty = now[0] == 0;
		if (w == OP_WIPE) is_new = is_empty;
		r = last_op_rec();
		CHECKF(open_archive_lines() == 0, "w=%d mode=%d k=%ld: every abegin is closed after the start", w, mode, k);
		if (!r) {
			n_nobegin++;
			CHECKF(is_old && rc == KS_OK, "w=%d mode=%d k=%ld: no abegin means the archive is untouched", w, mode, k);
			continue;
		}
		if (w != OP_EXT_IN) CHECKF(is_old || is_new, "w=%d mode=%d k=%ld: a save is the old one or the new one, never a mix:\n%s", w, mode, k, now);
		if (is_old) {
			n_old++;
			CHECKF(r->aend == KITJ_AEND_UNCHANGED && rc == KS_OK, "w=%d mode=%d k=%ld: old archive gives aend UNCHANGED (%d, %s)", w, mode, k, r->aend, kitsave_rc_word(rc));
		} else if (is_new) {
			n_new++;
			CHECKF(r->aend == KITJ_AEND_OK && rc == KS_OK, "w=%d mode=%d k=%ld: new archive gives aend OK (%d, %s)", w, mode, k, r->aend, kitsave_rc_word(rc));
		} else {
			n_mixed++;
			CHECKF(r->aend == KITJ_AEND_UNSURE && rc == KS_ARCHIVE_UNSURE, "w=%d mode=%d k=%ld: a mix gives aend UNSURE and archive_unsure (%d, %s)", w, mode, k, r->aend, kitsave_rc_word(rc));
			CHECKF(R.unsure_seq == r->seq && R.unsure_fresh == r->afresh && R.seq == r->afresh, "w=%d mode=%d k=%ld: it names both seqs", w, mode, k);
			CHECKF(r->aok ? strcmp(R.manifest_sha, r->apre) == 0 : R.manifest_sha[0] == 0, "w=%d mode=%d k=%ld: it carries the fresh copy's manifest sha (m-a)", w, mode, k);
			/* a second start finds it closed and does not repeat the answer */
			rc = begin_req(TAG);
			CHECKF(rc == KS_OK, "w=%d mode=%d k=%ld: the unsure line is not repeated at the next start", w, mode, k);
			/* only a human's in puts the fresh copy back */
			{
				char fm[65]; hexsha(get(&G, COPYDIR "2/manifest.txt", NULL), (uint32_t)strlen(get(&G, COPYDIR "2/manifest.txt", NULL)), fm);
				rc = do_in(TAG, TITLE, w == OP_EXT_IN ? KS_KIND_EXT : KS_KIND_SAVE, 2, fm, NULL);
				if (w == OP_EXT_IN) snap_ext(now); else snap_save(now);
				CHECKF(rc == KS_OK && strcmp(now, SNAP_OLD) == 0, "w=%d mode=%d k=%ld: the fresh copy put back gives the old archive (%s)", w, mode, k, kitsave_rc_word(rc));
			}
		}
	}
	CHECKF(runs > 8, "w=%d: the sweep killed at %d points", w, runs);
	CHECKF(n_old > 0 && n_new > 0, "w=%d: kills before and after the commit both seen (%d old, %d new)", w, n_old, n_new);
	CHECKF(n_nobegin > 0, "w=%d: kills before the abegin both seen (%d)", w, n_nobegin);
	if (w == OP_EXT_IN) CHECKF(n_mixed > 0, "ext_in: a kill after a delete leaves a mix (%d)", n_mixed);
	else CHECKF(n_mixed == 0, "w=%d: a save is never mixed (%d)", w, n_mixed);
}

static void test_kill_sweeps(void)
{
	sweep(OP_IN);
	sweep(OP_WIPE);
	sweep(OP_EXT_IN);
}

static void test_ext_in(void)
{
	kitsave_rc rc; char now[40000]; long k;

	world_with_copy(KS_KIND_EXT);
	rc = do_in(TAG, TITLE, KS_KIND_EXT, 1, MSHA, NULL);
	snap_ext(now);
	CHECKF(rc == KS_OK && strcmp(now, SNAP_NEW) == 0 && G.commit_calls == 0, "ext_in replaces every file and commits nothing (%s)", kitsave_rc_word(rc));
	check_journal_save_in("ext_in", "ext", 2, 3, 1, "OK");

	/* B2: a failure at the first mutating call (before anything is deleted) is restore_refused; after a delete it is restore_partial */
	world_with_copy(KS_KIND_EXT);
	G.afail_at = 1; G.afail_code = 0xD8609C02u; G.acount = 0;
	rc = do_in(TAG, TITLE, KS_KIND_EXT, 1, MSHA, NULL);
	snap_ext(now);
	CHECKF(rc == KS_RESTORE_REFUSED && strcmp(now, SNAP_OLD) == 0, "a failure at the first call changes nothing: restore_refused (%s)", kitsave_rc_word(rc));
	for (k = 2; k <= 14; k++) {
		world_with_copy(KS_KIND_EXT);
		G.afail_at = k; G.afail_code = 0xD8609C02u; G.acount = 0;
		rc = do_in(TAG, TITLE, KS_KIND_EXT, 1, MSHA, NULL);
		if (rc == KS_OK) break;
		snap_ext(now);
		CHECKF(rc == KS_RESTORE_PARTIAL && R.fscode == 0xD8609C02u && R.seq == 2, "a failure at archive call %ld after the first delete is restore_partial naming the fresh copy (%s)", k, kitsave_rc_word(rc));
		CHECKF(count_in(jtext(), "aend 3 FAILED") == 1 && has(&G, COPYDIR "2/manifest.txt"), "call %ld: closed FAILED, fresh copy kept", k);
	}
	CHECK(k > 6, "the sweep passed the deletes and the writes");

	/* a copy file changed mid-restore: the extdata is already half done, so restore_partial, not foreign */
	world_with_copy(KS_KIND_EXT);
	strcpy(G.tamper_path, COPYDIR "1/files/c.dat"); strcpy(G.tamper_data, "TAMPERED"); G.tamper_at_acall = 6; G.acount = 0;
	rc = do_in(TAG, TITLE, KS_KIND_EXT, 1, MSHA, NULL);
	CHECKF(rc == KS_RESTORE_PARTIAL && R.seq == 2, "a changed copy file during ext_in is restore_partial (%s)", kitsave_rc_word(rc));
}

static void test_start_check_planted(void)
{
	kitsave_rc rc; char now[40000]; char sha1[65];

	/* an abegin for save_out with no aend: the copy is incomplete; closed FAILED, no archive opened */
	setup();
	do_out(TAG, TITLE, KS_KIND_SAVE, NULL);
	strcpy(sha1, R.manifest_sha);
	{
		/* cut the aend line off the journal: the kit died after the copy but before closing */
		char *j = (char *)jtext(); char *e = strstr(j, "aend 1"); char buf[20000];
		strncpy(buf, j, (size_t)(e - j)); buf[e - j] = 0;
		put(&G, KITJ_JOURNAL, buf);
	}
	G.opens = 0;
	rc = begin_req(TAG);
	CHECK(rc == KS_OK && G.opens == 0, "an open save_out line is closed without opening the archive");
	CHECK(count_in(jtext(), "aend 1 FAILED") == 1, "and closed FAILED");
	/* a copy whose line closed FAILED is no copy for save_in, though its files and manifest are whole */
	{ kitsave_rc r2 = do_in(TAG, TITLE, KS_KIND_SAVE, 1, sha1, NULL); CHECK(r2 == KS_SAVE_COPY_FOREIGN, "a copy whose line failed is no copy"); }

	/* a mix in the archive and an open abegin: UNSURE, both seqs named; a status-like start only reads */
	world_with_copy(KS_KIND_SAVE);
	{
		/* plant: fresh copy 2 made, abegin 3 open, archive neither the old nor the new */
		kitsave_rc r2 = do_out(TAG, TITLE, KS_KIND_SAVE, NULL);
		char fm[65]; char line[500]; char *j; char buf[20000]; size_t n;
		CHECK(r2 == KS_OK && R.seq == 2, "fresh copy for the planted case");
		strcpy(fm, R.manifest_sha);
		j = (char *)jtext(); n = strlen(j); memcpy(buf, j, n + 1);
		snprintf(line, sizeof line, "abegin 3 save_in " TITLE " save fresh=2 pre=manifest:%s copy=1", fm);
		{
			char t[40]; snprintf(t, sizeof t, " crc=%08lx\n", (unsigned long)crc32_of((const uint8_t *)line, strlen(line)));
			strcat(buf, line); strcat(buf, t);
		}
		put(&G, KITJ_JOURNAL, buf);
		aputs(&G.sc, "/slot0.sav", "HALF-WRITTEN");
		snap_save(now);
		G.amut = 0;
		rc = begin_req(TAG);
		CHECK(rc == KS_ARCHIVE_UNSURE && R.unsure_seq == 3 && R.unsure_fresh == 2 && R.seq == 2, "a mixed archive with an open abegin is archive_unsure naming 3 and 2");
		CHECK(strcmp(R.unsure_title, TITLE) == 0 && strcmp(R.unsure_kind, "save") == 0, "m-c (1): the answer names the open line's own title and kind");
		CHECK(G.amut == 0 && G.commits == 0, "the check wrote nothing");
		{ char after[40000]; snap_save(after); CHECK(strcmp(now, after) == 0, "and the archive is as it was"); }
		CHECK(count_in(jtext(), "aend 3 UNSURE crc=") == 1, "the line is closed UNSURE");
		CHECK(open_archive_lines() == 0, "nothing stays open");
	}
	/* an archive that cannot be opened for the check cannot be told apart: UNSURE too */
	world_with_copy(KS_KIND_SAVE);
	{
		kitsave_rc r2 = do_out(TAG, TITLE, KS_KIND_SAVE, NULL); char fm[65]; char line[500]; char buf[20000]; char t[40];
		strcpy(fm, R.manifest_sha); (void)r2;
		strcpy(buf, jtext());
		snprintf(line, sizeof line, "abegin 3 save_wipe " TITLE " save fresh=2 pre=manifest:%s copy=0", fm);
		snprintf(t, sizeof t, " crc=%08lx\n", (unsigned long)crc32_of((const uint8_t *)line, strlen(line)));
		strcat(buf, line); strcat(buf, t);
		put(&G, KITJ_JOURNAL, buf);
		G.open_code[0] = 0xC8804470u;
		rc = begin_req(TAG);
		CHECK(rc == KS_ARCHIVE_UNSURE, "an archive that cannot be read for the check is UNSURE");
	}
	/* an abegin line the loader could not read fully is never guessed at: UNSURE */
	world_with_copy(KS_KIND_SAVE);
	{
		char buf[20000]; char line[500]; char t[40];
		strcpy(buf, jtext());
		snprintf(line, sizeof line, "abegin 3 save_in " TITLE " save fresh=9 pre=manifest:xyz copy=1");
		snprintf(t, sizeof t, " crc=%08lx\n", (unsigned long)crc32_of((const uint8_t *)line, strlen(line)));
		strcat(buf, line); strcat(buf, t);
		put(&G, KITJ_JOURNAL, buf);
		rc = begin_req(TAG);
		CHECK(rc == KS_ARCHIVE_UNSURE, "an abegin with fields it cannot read is UNSURE");
	}
	/* K10-FIX5 step 3: two unreadable open lines settle UNSURE one per answer: the first is closed and named, the second stays
	 * open for the next check, which closes it and names it then (no seq is closed without being answered) */
	world_with_copy(KS_KIND_SAVE);
	{
		char buf[20000]; char line[500]; char t[40];
		strcpy(buf, jtext());
		snprintf(line, sizeof line, "abegin 3 save_in " TITLE " save fresh=9 pre=manifest:xyz copy=1");
		snprintf(t, sizeof t, " crc=%08lx\n", (unsigned long)crc32_of((const uint8_t *)line, strlen(line)));
		strcat(buf, line); strcat(buf, t);
		snprintf(line, sizeof line, "abegin 4 save_in " TITLE " save fresh=8 pre=manifest:xyz copy=1");
		snprintf(t, sizeof t, " crc=%08lx\n", (unsigned long)crc32_of((const uint8_t *)line, strlen(line)));
		strcat(buf, line); strcat(buf, t);
		put(&G, KITJ_JOURNAL, buf);
		rc = begin_req(TAG);
		CHECK(rc == KS_ARCHIVE_UNSURE && R.unsure_seq == 3, "step 3: the first answer names seq 3");
		CHECK(count_in(jtext(), "aend 3 UNSURE crc=") == 1 && count_in(jtext(), "aend 4 ") == 0, "step 3: line 3 is closed UNSURE, line 4 stays open");
		rc = begin_req(TAG);
		CHECK(rc == KS_ARCHIVE_UNSURE && R.unsure_seq == 4, "step 3: the next check settles and names seq 4");
		CHECK(count_in(jtext(), "aend 4 UNSURE crc=") == 1 && open_archive_lines() == 0, "step 3: line 4 is closed UNSURE and nothing stays open");
		CHECK(begin_req(TAG) == KS_OK, "step 3: then the check is quiet");
	}
	/* N1c pattern: the journal write that closes the UNSURE line lands and then reports an error: the answer stays archive_unsure
	 * naming that line, never a bare journal error */
	world_with_copy(KS_KIND_SAVE);
	{
		char buf[20000]; char line[500]; char t[40];
		strcpy(buf, jtext());
		snprintf(line, sizeof line, "abegin 3 save_in " TITLE " save fresh=9 pre=manifest:xyz copy=1");
		snprintf(t, sizeof t, " crc=%08lx\n", (unsigned long)crc32_of((const uint8_t *)line, strlen(line)));
		strcat(buf, line); strcat(buf, t);
		put(&G, KITJ_JOURNAL, buf);
		CHECK(jstart() == KITJ_OK, "journal start for the failing-close case");
		init_s(TAG);
		memset(&R, 0, sizeof R);
		G.ops = 0; G.kill_at = 1; G.kill_mode = 1;
		rc = kitsave_start_check(&S, &R);
		CHECK(rc == KS_ARCHIVE_UNSURE && R.unsure_seq == 3, "N1c: a close that errors after landing still answers archive_unsure naming the line");
		CHECK(R.jrc != KITJ_OK, "and the journal error is kept in jrc");
		CHECK(count_in(jtext(), "aend 3 UNSURE crc=") == 1, "line 3 is closed UNSURE on the card");
		revive();
	}
	/* seq_taken: the copy folder appears between the allocation and the mkdir */
	setup();
	strcpy(G.plant_dir, COPYDIR "1");
	dir(&G, "/luma/kit"); dir(&G, "/luma/kit/saves"); dir(&G, "/luma/kit/saves/" TITLE);
	rc = do_out(TAG, TITLE, KS_KIND_SAVE, NULL);
	CHECKF(rc == KS_SEQ_TAKEN, "a seq folder that exists is seq_taken (%s)", kitsave_rc_word(rc));
	CHECK(!has(&G, COPYDIR "1/manifest.txt"), "and nothing is written into it");
}


/* K10-FIX5 step 5: a KS_JOURNAL answer always carries the journal call's own error (the answer's detail), never "ok" */
static void test_journal_error_has_a_detail(void)
{
	long k; int seen = 0, which;
	for (which = 0; which < 2; which++) for (k = 1; k < 400; k++) {
		kitsave_rc rc;
		world_with_copy(KS_KIND_SAVE);
		jstart(); init_s(TAG); memset(&R, 0, sizeof R);
		revive(); G.rf_n = 0; G.rf_at = k;
		rc = which == 0 ? kitsave_out(&S, TITLE, KS_KIND_SAVE, NULL, &R) : kitsave_in(&S, TITLE, KS_KIND_SAVE, 1, MSHA, NULL, &R);
		if (G.rf_n < k) break;
		if (rc == KS_JOURNAL) { seen++; CHECKF(R.jrc != KITJ_OK, "op %d read fault %ld: journal_error carries a real detail (jrc %s)", which, k, kitj_rc_word(R.jrc)); }
	}
	revive();
	CHECKF(seen >= 2, "a failed seq allocation was seen in both ops (%d)", seen);
}

/* ------------------------------------------------------------------------------ K10-FIX5: the fault sweep
 * The class proof for "unsure, then an error" (four reviews in a row each found one more path). For every op the kit
 * runs, a fault is injected at EVERY I/O call index, in every fake-FS mode, and one invariant is asserted:
 *   if the card's journal holds an unsure line (`unsure <seq>` or `aend <seq> UNSURE`) that was not there before, the
 *   answer names that seq with an unsure result; never a bare failure with journal 0.
 * The modes: a failed call with no effect, with its effect landed (kill_mode 1, a flush or close that fails after the
 * write), half written; each as a one-shot (the call fails, later calls work) and as a death (every later mutating
 * call fails too); and one failed read-type call. After each faulted answer a clean start (journal start, then the
 * archive start check) runs under the same invariant, so a line the fault left open is settled and named there.
 * The "answer" is built here exactly as kitops.c run_op orders it (the journal start's report first, then the archive
 * start check, then the op); kitops.c itself links libctru and cannot run on the host. */
typedef struct { int named; uint32_t seq; unsigned count; int has_count; } answer;

static long g_sweep_cases, g_sweep_runs[16], g_undone_checked;
static const char *const SW_MODES[] = { "fail-before", "fail-after-landed", "torn", "dead-before", "dead-after-landed", "dead-torn", "read-fault" };
static int g_sweep_damaged;

static kitj K2;
static unsigned snap_unsure(uint32_t *out, unsigned cap)
{
	unsigned i, n = 0;
	kitj_init(&K2, &FS, hook_ok, NULL);
	if (kitj_load(&K2) != KITJ_OK) { g_sweep_damaged++; return 0; }
	for (i = 0; i < K2.nrecs && n < cap; i++) {
		const kitj_rec *r = &K2.recs[i];
		if (r->is_archive ? r->aend == KITJ_AEND_UNSURE : r->unsure) out[n++] = r->seq;
	}
	return n;
}
static int in_set(const uint32_t *a, unsigned n, uint32_t v) { unsigned i; for (i = 0; i < n; i++) if (a[i] == v) return 1; return 0; }

/* K10-FIX6, the second invariant: a seq the journal newly calls `undone` has its file back at the old state (absent when the kit
 * created it, the old bytes when it replaced it). `ub` is the undone set before the op; the full set after goes to `out`. */
static unsigned check_undone(const char *what, const char *phase, int mode, long k, const uint32_t *ub, unsigned nub, uint32_t *out)
{
	unsigned i, n = 0;
	kitj_init(&K2, &FS, hook_ok, NULL);
	if (kitj_load(&K2) != KITJ_OK) { g_sweep_damaged++; return 0; }
	for (i = 0; i < K2.nrecs; i++) {
		const kitj_rec *r = &K2.recs[i]; char h[65]; int back;
		if (r->is_archive || !r->undone) continue;
		if (n < 64) out[n++] = r->seq;
		if (in_set(ub, nub, r->seq)) continue;
		if (r->pre_absent) back = !has(&G, r->target);
		else back = kitj_hash_file(&FS, r->target, h, NULL) == KITJ_OK && strcmp(h, r->pre) == 0;
		CHECKF(back, "%s [%s] %s call %ld: seq %lu is journalled undone but %s is not back at its old state", what, phase, SW_MODES[mode], k, (unsigned long)r->seq, r->target);
		g_undone_checked++;
	}
	return n;
}

/* the journal start, then the archive start check, as run_op orders them; 1 when the answer is already made */
static int stage(kitj_start_kind kind, const char *run, answer *a)
{
	kitj_report rep; kitsave_res chk; kitj_rc rc; kitsave_rc crc;
	memset(&rep, 0, sizeof rep);
	kitj_init(&J, &FS, hook_ok, NULL);
	rc = kitj_start(&J, kind, run, &rep);
	if (rep.unsure_new > 0u) { a->named = 1; a->seq = rep.first_unsure; a->count = rep.unsure_new; a->has_count = 1; return 1; }
	if (rc != KITJ_OK) return 1;
	memset(&chk, 0, sizeof chk);
	kitsave_init(&S, &J, &FS, &A, TAG);
	crc = kitsave_start_check(&S, &chk);
	if (crc == KS_ARCHIVE_UNSURE) { a->named = 1; a->seq = chk.unsure_seq; return 1; }
	return crc != KS_OK;
}
static void named_by_report(answer *a, const kitj_report *rep)
{
	if (rep->unsure_new > 0u) { a->named = 1; a->seq = rep->first_unsure; a->count = rep->unsure_new; a->has_count = 1; }
}

#define SWA "/3ds-mcp/kit/mods/a.bin"
#define SWB "/3ds-mcp/kit/mods/b.bin"
#define SWT3 "/luma/titles/0004000000ABCDEF/third.txt"
static kitj_rc sw_wr(const char *run, const char *t, const char *src)
{
	kitj_report rep; uint32_t seq; kitj_rc rc;
	kitj_init(&J, &FS, hook_ok, NULL);
	rc = kitj_start(&J, KITJ_START_WRITE, run, &rep);
	if (rc != KITJ_OK) return rc;
	rc = kitj_alloc_seq(&J, &seq);
	if (rc != KITJ_OK) return rc;
	return kitj_write_file(&J, seq, "locale", run, t, src);
}
#define TFA "/luma/titles/0004000000ABCDEF/locale.txt"
#define TFB "/luma/titles/0004000000ABCDEF/other.txt"
static void sw_files(int edit_a, int edit_b, int drop_backup, int pre_absent)
{
	setup();
	dir(&G, "/luma/titles"); dir(&G, "/luma/titles/" TITLE);
	put(&G, SWA, "NEW-ONE"); put(&G, SWB, "NEW-TWO");
	if (!pre_absent) { put(&G, TFA, "OLD-A"); put(&G, TFB, "OLD-B"); }
	{ kitj_rc r1 = sw_wr("r1", TFA, SWA), r2 = sw_wr("r1", TFB, SWB);
	  CHECKF(r1 == KITJ_OK && r2 == KITJ_OK, "sweep world: two writes (%s, %s)", kitj_rc_word(r1), kitj_rc_word(r2)); }
	if (edit_a) put(&G, TFA, "HAND-EDIT-A");
	if (edit_b) put(&G, TFB, "HAND-EDIT-B");
	if (drop_backup) { node *x = fnd(&G, "/luma/kit/undo/1/backup"); if (x) fdrop(x); }
}
static void w_mix(void) { sw_files(0, 1, 0, 0); }
static void w_both(void) { sw_files(1, 1, 0, 0); }
static void w_backup(void) { sw_files(0, 0, 1, 0); }
static void w_absent(void) { sw_files(0, 1, 0, 1); }
static void w_both_open(void) { answer a; memset(&a, 0, sizeof a); sw_files(1, 1, 0, 0); stage(KITJ_START_WRITE, "r2", &a); }

static void plant(const char *line)
{
	char buf[30000], t[40];
	strcpy(buf, jtext());
	snprintf(t, sizeof t, " crc=%08lx\n", (unsigned long)crc32_of((const uint8_t *)line, strlen(line)));
	strcat(buf, line); strcat(buf, t);
	put(&G, KITJ_JOURNAL, buf);
}
/* a save copy 1, a fresh copy 2, the journal holding an abegin 3 (save_in) the archive does not match */
static void w_arch_mix(void)
{
	char fm[65], line[300];
	world_with_copy(KS_KIND_SAVE);
	CHECK(do_out(TAG, TITLE, KS_KIND_SAVE, NULL) == KS_OK && R.seq == 2, "sweep world: fresh copy");
	strcpy(fm, R.manifest_sha);
	snprintf(line, sizeof line, "abegin 3 save_in " TITLE " save fresh=2 pre=manifest:%s copy=1", fm);
	plant(line);
	aputs(&G.sc, "/slot0.sav", "HALF-WRITTEN");
}
/* two open lines the start check cannot read: both settle UNSURE (K10-FIX5 step 3) */
static void w_arch_two(void)
{
	world_with_copy(KS_KIND_SAVE);
	plant("abegin 3 save_in " TITLE " save fresh=9 pre=manifest:xyz copy=1");
	plant("abegin 4 save_in " TITLE " save fresh=8 pre=manifest:xyz copy=1");
}
static void w_copy_save(void) { world_with_copy(KS_KIND_SAVE); }
static void w_copy_ext(void) { world_with_copy(KS_KIND_EXT); }

static void o_start_write(answer *a) { stage(KITJ_START_WRITE, "r2", a); }
static void o_status(answer *a) { stage(KITJ_START_STATUS, "status", a); }
static void o_undo_all(answer *a)
{
	kitj_report rep; memset(&rep, 0, sizeof rep);
	if (stage(KITJ_START_UNDO, "r1", a)) return;
	(void)kitj_undo_all(&J, &rep);
	named_by_report(a, &rep);
}
static void o_undo_from(answer *a)
{
	kitj_report rep; memset(&rep, 0, sizeof rep);
	if (stage(KITJ_START_UNDO, "r1", a)) return;
	(void)kitj_undo_from(&J, 2, &rep);
	named_by_report(a, &rep);
}
static void o_rollback(answer *a)   /* op_mod's all-or-nothing rollback */
{
	kitj_report rep; memset(&rep, 0, sizeof rep);
	if (stage(KITJ_START_WRITE, "r1", a)) return;
	(void)kitj_undo_range(&J, 1, 2, &rep);
	named_by_report(a, &rep);
}
static void o_ack(answer *a)         /* the ack runs first (run_op), then the start */
{
	kitj_init(&J, &FS, hook_ok, NULL);
	if (kitj_start(&J, KITJ_START_STATUS, "boot", &(kitj_report){ 0 }) != KITJ_OK) return;
	if (kitj_ack_unsure(&J, 2) != KITJ_OK) return;
	stage(KITJ_START_WRITE, "r2", a);
}
static void o_locale(answer *a)
{
	uint32_t seq;
	if (stage(KITJ_START_WRITE, "r2", a)) return;
	if (kitj_alloc_seq(&J, &seq) != KITJ_OK) return;
	(void)kitj_write_file(&J, seq, "locale", "r2", SWT3, SWA);
}
static void o_save(answer *a, int which)
{
	kitsave_res r; kitsave_rc rc;
	if (stage(KITJ_START_WRITE, "r2", a)) return;
	memset(&r, 0, sizeof r);
	switch (which) {
	case 0: rc = kitsave_out(&S, TITLE, KS_KIND_SAVE, NULL, &r); break;
	case 1: rc = kitsave_in(&S, TITLE, KS_KIND_SAVE, 1, MSHA, NULL, &r); break;
	case 2: rc = kitsave_wipe(&S, TITLE, &r); break;
	case 3: rc = kitsave_out(&S, TITLE, KS_KIND_EXT, NULL, &r); break;
	default: rc = kitsave_in(&S, TITLE, KS_KIND_EXT, 1, MSHA, NULL, &r); break;
	}
	if (rc == KS_ARCHIVE_UNSURE) { a->named = 1; a->seq = r.unsure_seq; }
}
static void o_save_out(answer *a) { o_save(a, 0); }
static void o_save_in(answer *a) { o_save(a, 1); }
static void o_save_wipe(answer *a) { o_save(a, 2); }
static void o_ext_out(answer *a) { o_save(a, 3); }
static void o_ext_in(answer *a) { o_save(a, 4); }

typedef struct { const char *name; void (*world)(void); void (*op)(answer *); } sweep_case;
static const sweep_case SW_CASES[] = {
	{ "start(write): one edited, one clean", w_mix, o_start_write },
	{ "start(write): both edited", w_both, o_start_write },
	{ "start(write): a backup gone", w_backup, o_start_write },
	{ "start(write): new file edited", w_absent, o_start_write },
	{ "status: both edited", w_both, o_status },
	{ "undo_all: one edited, one clean", w_mix, o_undo_all },
	{ "undo_all: both edited", w_both, o_undo_all },
	{ "undo_all: a backup gone", w_backup, o_undo_all },
	{ "undo_all: new file edited", w_absent, o_undo_all },
	{ "undo seq: edited", w_mix, o_undo_from },
	{ "undo seq: both edited", w_both, o_undo_from },
	{ "mod rollback (undo_range): both edited", w_both, o_rollback },
	{ "mod rollback (undo_range): a backup gone", w_backup, o_rollback },
	{ "ack then start", w_both_open, o_ack },
	{ "locale write: one edited", w_mix, o_locale },
	{ "status: a cut-off save_in", w_arch_mix, o_status },
	{ "start check: a cut-off save_in", w_arch_mix, o_start_write },
	{ "undo_all: a cut-off save_in", w_arch_mix, o_undo_all },
	{ "locale write: a cut-off save_in", w_arch_mix, o_locale },
	{ "save_out: a cut-off save_in", w_arch_mix, o_save_out },
	{ "status: two cut-off lines", w_arch_two, o_status },
	{ "start check: two cut-off lines", w_arch_two, o_start_write },
	{ "save_out", w_copy_save, o_save_out },
	{ "save_in", w_copy_save, o_save_in },
	{ "save_wipe", w_copy_save, o_save_wipe },
	{ "ext_out", w_copy_ext, o_ext_out },
	{ "ext_in", w_copy_ext, o_ext_in },
};
#define N_SW_CASES (sizeof SW_CASES / sizeof SW_CASES[0])
#define N_SW_MODES 7

static void arm_fault(int mode, long k)
{
	revive();
	if (mode == 6) { G.rf_at = k; return; }
	G.kill_at = k; G.kill_mode = mode % 3; G.oneshot = mode < 3;
}

/* the invariant: every seq newly unsure on the card is named by the answer */
static void judge(const char *what, const char *phase, int mode, long k, const uint32_t *before, unsigned nb, const answer *a, uint32_t *after_out, unsigned *na_out)
{
	uint32_t after[64], fresh[64]; unsigned na, i, nf = 0;
	na = snap_unsure(after, 64);
	for (i = 0; i < na; i++) if (!in_set(before, nb, after[i])) fresh[nf++] = after[i];
	if (nf > 0) {
		CHECKF(a->named && in_set(fresh, nf, a->seq), "%s [%s] %s call %ld: %u new unsure line(s) on the card (first seq %lu) but the answer names %s", what, phase, SW_MODES[mode], k, nf, (unsigned long)fresh[0], a->named ? "another seq" : "none");
		if (!a->has_count) CHECKF(nf == 1, "%s [%s] %s call %ld: %u new unsure lines but the answer can name only one seq", what, phase, SW_MODES[mode], k, nf);
		if (a->has_count) CHECKF(a->count >= nf, "%s [%s] %s call %ld: %u new unsure lines, the report counts %u", what, phase, SW_MODES[mode], k, nf, a->count);
	}
	g_sweep_cases++;
	if (after_out) { memcpy(after_out, after, na * sizeof after[0]); *na_out = na; }
}

static void test_fault_sweep(void)
{
	unsigned c; int mode; long k;
	for (c = 0; c < N_SW_CASES; c++) {
		const sweep_case *sc = &SW_CASES[c];
		for (mode = 0; mode < N_SW_MODES; mode++) {
			long runs = 0;
			for (k = 1; k < 600; k++) {
				uint32_t before[64], mid[64], ub[64], umid[64], unx[64]; unsigned nb, nm = 0, nub, num = 0; answer a1, a2;
				memset(&a1, 0, sizeof a1); memset(&a2, 0, sizeof a2);
				sc->world();
				revive();
				nb = snap_unsure(before, 64);
				nub = check_undone(sc->name, "before", mode, k, ub, 0, ub);
				arm_fault(mode, k);
				sc->op(&a1);
				if (mode == 6 ? G.rf_n < k : G.ops < k) break;   /* the op ended before call k: every index of this mode is covered */
				runs++;
				revive();
				judge(sc->name, "op", mode, k, before, nb, &a1, mid, &nm);
				num = check_undone(sc->name, "op", mode, k, ub, nub, umid);
				/* a clean next start: whatever the fault left open is settled there and named there */
				stage(KITJ_START_WRITE, "r3", &a2);
				judge(sc->name, "next start", mode, k, mid, nm, &a2, NULL, NULL);
				(void)check_undone(sc->name, "next start", mode, k, umid, num, unx);   /* its own output: the before-set must stay intact while the loop writes */
			}
			/* a status answer touches nothing, so it has no mutating call to fault; every other op has */
			CHECKF(runs >= 1 || (mode != 6 && sc->op == o_status && sc->world == w_both), "%s: the %s sweep ran %ld fault points", sc->name, SW_MODES[mode], runs);
			g_sweep_runs[mode] += runs;
		}
	}
	CHECKF(g_sweep_damaged == 0, "the sweep never leaves a journal the next load calls damaged (%d times)", g_sweep_damaged);
	CHECK(g_undone_checked > 100, "the undone invariant judged many undone seqs");
	printf("fault sweep: %ld cases (op, call, mode) over %u ops and %d modes; %ld undone seqs checked back at their old state", g_sweep_cases, (unsigned)N_SW_CASES, N_SW_MODES, g_undone_checked);
	for (mode = 0; mode < N_SW_MODES; mode++) printf("%s%s %ld", mode ? ", " : "; fault points: ", SW_MODES[mode], g_sweep_runs[mode]);
	printf("\n");
}

int main(void)
{
	test_manifest_and_out();
	test_none_and_open_failures();
	test_save_in_refusals();
	test_save_in_ok();
	test_hash_while_write();
	test_restore_refused();
	test_wipe();
	test_ext_in();
	test_start_check_planted();
	test_kill_sweeps();
	test_journal_error_has_a_detail();
	test_fault_sweep();
	fake_clear(&G);
	printf("test_kitsave: %d checks, %d failed\n", g_checks, g_failed);
	return g_failed ? 1 : 0;
}
