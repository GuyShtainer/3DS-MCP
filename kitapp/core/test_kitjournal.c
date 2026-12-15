/* SPDX-License-Identifier: GPL-3.0-or-later
 * Host test of the kit app's journal and file undo (KIT-PLAN 2.K10, K10-0 review B1, S1, S2, S3, S5, S8, N5, N11).
 * Everything runs on a fake FS that can be killed at any mutating call (before it, after it, or half through a
 * write), so the crash rules are proved at every step instead of by argument. The path hook is a fake: K10-1b's
 * real function is wired at merge. One literal CRC comes from Python's zlib, so the line check cannot agree with a
 * wrong CRC by itself.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "kitjournal.h"
#include "kitreq.h"
#include "../../rosalina-mcp/src/core/crc32.h"
#include "../../rosalina-mcp/src/core/sha256.h"

static int g_failed;
static int g_checks;

#define CHECK(cond, what) do { g_checks++; if (!(cond)) { printf("FAIL %s (line %d)\n", what, __LINE__); g_failed++; } } while (0)
#define CHECKF(cond, ...) do { g_checks++; if (!(cond)) { printf("FAIL line %d: ", __LINE__); printf(__VA_ARGS__); \
	printf("\n"); g_failed++; } } while (0)

/* ------------------------------------------------------------------ the fake FS with kill points */
#define NN 1400
typedef struct { char path[320]; int used, is_dir; uint8_t *data; uint32_t len; } node;
typedef struct fake {
	node n[NN];
	long ops;              /* mutating calls since revive */
	long kill_at;          /* die at this mutating call (1-based); 0 = never */
	int kill_mode;         /* 0 before the call, 1 after it, 2 half through a write or append */
	int dead;
	long mutations;        /* every mutating call that ran, never reset: "touched nothing" checks */
	const char *corrupt_substr;                         /* flip the first byte written to a path holding this */
	void (*on_append)(struct fake *, const char *path, const uint8_t *d, uint32_t n);
} fake;

static fake G;
static kitj J;
static kitj_fs FS;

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
	static char buf[2][600000]; static int w;
	char *b = buf[w ^= 1];
	if (!x || x->is_dir) return NULL;
	memcpy(b, x->data, x->len); b[x->len] = 0;
	if (len) *len = x->len;
	return b;
}
static int has(fake *g, const char *p) { return fnd(g, p) != NULL; }
static int count_suffix(fake *g, const char *suf)
{
	int i, c = 0; size_t sl = strlen(suf);
	for (i = 0; i < NN; i++) if (g->n[i].used) { size_t l = strlen(g->n[i].path); if (l >= sl && !strcmp(g->n[i].path + l - sl, suf)) c++; }
	return c;
}
static int is_str(fake *g, const char *p, const char *want) { const char *s = get(g, p, NULL); return s && strcmp(s, want) == 0; }
static int count_in(const char *hay, const char *needle)
{
	int c = 0; const char *p = hay;
	while (hay && (p = strstr(p, needle))) { c++; p += strlen(needle); }
	return c;
}

static int gate(fake *g, int *post, int *torn)
{
	*post = *torn = 0;
	if (g->dead) return 1;
	g->ops++; g->mutations++;
	if (g->kill_at > 0 && g->ops == g->kill_at) {
		g->dead = 1;
		if (g->kill_mode == 0) return 1;
		*post = 1; *torn = (g->kill_mode == 2);
	}
	return 0;
}
#define DEADRET(post) return (post) ? KITJ_FS_ERR : KITJ_FS_OK

static int f_stat(void *c, const char *p, int *is_dir, uint32_t *size)
{
	node *x = fnd((fake *)c, p);
	if (!x) return KITJ_FS_NOENT;
	if (is_dir) *is_dir = x->is_dir;
	if (size) *size = x->len;
	return KITJ_FS_OK;
}
static int f_read(void *c, const char *p, uint32_t off, uint8_t *b, uint32_t cap, uint32_t *got)
{
	node *x = fnd((fake *)c, p);
	if (!x || x->is_dir) return KITJ_FS_NOENT;
	*got = off >= x->len ? 0 : (x->len - off < cap ? x->len - off : cap);
	if (*got) memcpy(b, x->data + off, *got);
	return KITJ_FS_OK;
}
static void mangle(fake *g, const char *p, uint8_t *d, uint32_t n)
{
	if (g->corrupt_substr && n && strstr(p, g->corrupt_substr)) d[0] ^= 0x55;
}
static int f_write_new(void *c, const char *p, const uint8_t *d, uint32_t n)
{
	fake *g = c; int post, torn; node *x; uint32_t m = n; uint8_t *cp;
	if (gate(g, &post, &torn)) return KITJ_FS_ERR;
	if (!parent_ok(g, p)) return KITJ_FS_NOENT;
	x = fnd(g, p);
	if (x && x->is_dir) return KITJ_FS_ERR;
	if (!x) x = fnew(g, p, 0);
	if (torn) m = n / 2;
	free(x->data); x->data = malloc(m ? m : 1); cp = x->data; memcpy(cp, d, m); x->len = m;
	mangle(g, p, cp, m);
	if (post) return KITJ_FS_ERR;
	return KITJ_FS_OK;
}
static int f_append(void *c, const char *p, const uint8_t *d, uint32_t n)
{
	fake *g = c; int post, torn; node *x; uint32_t m = n; uint8_t *nd;
	if (gate(g, &post, &torn)) return KITJ_FS_ERR;
	if (!parent_ok(g, p)) return KITJ_FS_NOENT;
	x = fnd(g, p);
	if (x && x->is_dir) return KITJ_FS_ERR;
	if (!x) { x = fnew(g, p, 0); x->data = malloc(1); }
	if (torn) m = n / 2;
	nd = malloc(x->len + m + 1); memcpy(nd, x->data, x->len); memcpy(nd + x->len, d, m);
	mangle(g, p, nd + x->len, m);
	free(x->data); x->data = nd; x->len += m;
	if (post) return KITJ_FS_ERR;
	if (g->on_append) g->on_append(g, p, d, n);
	return KITJ_FS_OK;
}
static int f_remove(void *c, const char *p)
{
	fake *g = c; int post, torn, i; node *x; size_t l = strlen(p);
	if (gate(g, &post, &torn)) return KITJ_FS_ERR;
	x = fnd(g, p);
	if (!x) return post ? KITJ_FS_ERR : KITJ_FS_NOENT;
	if (x->is_dir) for (i = 0; i < NN; i++) if (g->n[i].used && !strncmp(g->n[i].path, p, l) && g->n[i].path[l] == '/') return KITJ_FS_ERR;
	fdrop(x);
	DEADRET(post);
}
static int f_rename(void *c, const char *a, const char *b)
{
	fake *g = c; int post, torn; node *x;
	if (gate(g, &post, &torn)) return KITJ_FS_ERR;
	x = fnd(g, a);
	if (!x) return post ? KITJ_FS_ERR : KITJ_FS_NOENT;
	if (fnd(g, b)) return KITJ_FS_EXISTS;
	if (!parent_ok(g, b)) return KITJ_FS_NOENT;
	strcpy(x->path, b);
	DEADRET(post);
}
static int f_mkdir(void *c, const char *p)
{
	fake *g = c; int post, torn;
	if (gate(g, &post, &torn)) return KITJ_FS_ERR;
	if (fnd(g, p)) return KITJ_FS_EXISTS;
	if (!parent_ok(g, p)) return KITJ_FS_NOENT;
	fnew(g, p, 1);
	DEADRET(post);
}
static int f_list(void *c, const char *d, kitj_list_cb cb, void *u)
{
	fake *g = c; int i; size_t l = strlen(d); node *x = fnd(g, d);
	if (!x || !x->is_dir) return KITJ_FS_NOENT;
	for (i = 0; i < NN; i++) {
		node *n = &g->n[i];
		if (!n->used || strncmp(n->path, d, l) || n->path[l] != '/' || strchr(n->path + l + 1, '/')) continue;
		if (cb(u, n->path + l + 1, n->is_dir)) break;
	}
	return KITJ_FS_OK;
}

static int hook_ok(void *u, const char *p)
{
	(void)u;
	if (strstr(p, "..")) return 0;
	return strncmp(p, "/luma/titles/", 13) == 0 || strncmp(p, "/luma/kit/", 10) == 0;
}

#define TF "/luma/titles/0004000000ABCDEF/locale.txt"
#define TF2 "/luma/titles/0004000000ABCDEF/other.txt"
#define SRC "/3ds-mcp/kit/mods/a.bin"
#define SRC2 "/3ds-mcp/kit/mods/b.bin"

static void fake_clear(fake *g)
{
	int i;
	for (i = 0; i < NN; i++) if (g->n[i].used) free(g->n[i].data);
	memset(g, 0, sizeof *g);
}
static void setup(void)
{
	fake_clear(&G);
	dir(&G, "/luma"); dir(&G, "/luma/titles"); dir(&G, "/luma/titles/0004000000ABCDEF");
	dir(&G, "/3ds-mcp"); dir(&G, "/3ds-mcp/kit"); dir(&G, "/3ds-mcp/kit/mods");
	put(&G, SRC, "NEW-BYTES-ONE"); put(&G, SRC2, "NEW-BYTES-TWO");
	FS = (kitj_fs){ &G, f_stat, f_read, f_write_new, f_append, f_remove, f_rename, f_mkdir, f_list };
}
static void revive(void) { G.dead = 0; G.kill_at = 0; G.ops = 0; G.kill_mode = 0; }

static kitj_rc start(kitj_start_kind k, const char *run, kitj_report *rep)
{
	kitj_report r;
	kitj_init(&J, &FS, hook_ok, NULL);
	return kitj_start(&J, k, run, rep ? rep : &r);
}
/* a whole write op as the kit would run it: start, alloc a seq, write */
static kitj_rc wr(const char *run, const char *op, const char *t, const char *src)
{
	uint32_t seq; kitj_rc rc = start(KITJ_START_WRITE, run, NULL);
	if (rc != KITJ_OK) return rc;
	rc = kitj_alloc_seq(&J, &seq);
	if (rc != KITJ_OK) return rc;
	return kitj_write_file(&J, seq, op, run, t, src);
}
static void hex_of(const char *s, char out[65])
{
	Sha256Ctx c; uint8_t d[32]; int i;
	sha256_init(&c); sha256_update(&c, (const uint8_t *)s, strlen(s)); sha256_final(&c, d);
	for (i = 0; i < 32; i++) { out[2 * i] = "0123456789abcdef"[d[i] >> 4]; out[2 * i + 1] = "0123456789abcdef"[d[i] & 15]; }
	out[64] = 0;
}
/* a journal line with its crc, appended to a text buffer */
static void jl(char *buf, const char *line)
{
	char t[40]; size_t n = strlen(buf);
	snprintf(t, sizeof t, " crc=%08lx\n", (unsigned long)crc32_of((const uint8_t *)line, strlen(line)));
	strcat(buf + n, line); strcat(buf, t);
}
static char JB[700000];
static char *planted(void) { JB[0] = 0; return JB; }
static int stray(void)
{
	return count_suffix(&G, ".kit-tmp") + count_suffix(&G, "/backup.tmp") + count_suffix(&G, "journal.txt.tmp");
}

/* ------------------------------------------------------------------------------------------ the tests */
static void test_line_format_and_crc(void)
{
	char h[65], want[700], *p; const char *j; uint32_t len;
	kitj_rc rc;

	setup();
	/* literal crcs from Python zlib.crc32 of the text before " crc=" */
	p = planted();
	strcat(p, "begin 3 locale /luma/titles/0004000000ABCDEF/locale.txt pre=absent new=sha256:"
		"abababababababababababababababababababababababababababababababab run=r1 crc=d0d78e76\n");
	strcat(p, "req 7 crc=31c2c049\n");
	dir(&G, "/luma/kit"); put(&G, KITJ_JOURNAL, p);
	kitj_init(&J, &FS, hook_ok, NULL);
	rc = kitj_load(&J);
	CHECK(rc == KITJ_OK, "a journal with two literal crcs loads");
	CHECK(J.nrecs == 1 && J.recs[0].seq == 3 && J.recs[0].pre_absent && strcmp(J.recs[0].run, "r1") == 0, "begin fields");
	CHECK(J.last_req == 7 && J.max_seq == 3, "req and max seq read");
	CHECK(strcmp(J.recs[0].target, TF) == 0 && J.recs[0].nw[0] == 'a', "begin target and new hash");

	/* a real write makes begin ... end, each line with the crc of the line before it */
	setup();
	CHECK(wr("r1", "locale", TF, SRC) == KITJ_OK, "a write to an absent target is OK");
	hex_of("NEW-BYTES-ONE", h);
	snprintf(want, sizeof want, "begin 1 locale " TF " pre=absent new=sha256:%s run=r1 crc=", h);
	j = get(&G, KITJ_JOURNAL, &len);
	CHECK(j && strncmp(j, want, strlen(want)) == 0, "the begin line has the documented format");
	{
		/* every line's crc is the crc32 of the bytes before " crc=" */
		const char *s = j; int ok = 1, lines = 0;
		while (*s) {
			const char *e = strchr(s, '\n'), *c = strstr(s, " crc=");
			char hx[16];
			if (!e || !c || c > e) { ok = 0; break; }
			snprintf(hx, sizeof hx, "%08lx", (unsigned long)crc32_of((const uint8_t *)s, (size_t)(c - s)));
			if (strncmp(c + 5, hx, 8) != 0 || c + 13 != e) ok = 0;
			lines++; s = e + 1;
		}
		CHECKF(ok && lines == 2, "every line ends in its own crc (%d lines)", lines);
	}
	CHECK(count_in(j, "\nend 1 OK crc=") == 1, "the last line is end 1 OK");
	CHECK(is_str(&G, TF, "NEW-BYTES-ONE"), "T holds the new bytes");
	CHECK(stray() == 0, "no .kit-tmp or .tmp left");
	CHECK(is_str(&G, "/luma/kit/undo/1/backup", "") == 0 && !has(&G, "/luma/kit/undo/1/backup"), "an absent T makes no backup");
}

static void test_torn_tail_and_damage(void)
{
	char *p; uint32_t len; long m; const char *j;
	kitj_report rep;

	/* a torn last line (no LF) is ignored, trimmed at the next start, and appends work after it */
	setup(); dir(&G, "/luma/kit");
	p = planted(); jl(p, "req 1");
	strcat(p, "begin 2 locale /luma/tit");
	put(&G, KITJ_JOURNAL, p);
	CHECK(start(KITJ_START_STATUS, "r1", &rep) == KITJ_OK, "a torn last line is not damage");
	CHECK(J.nrecs == 0 && J.last_req == 1, "the torn line is ignored");
	j = get(&G, KITJ_JOURNAL, &len);
	CHECK(j && strstr(j, "begin 2") == NULL && count_in(j, "\n") == 1, "the torn tail is trimmed so the next append starts a clean line");
	CHECK(wr("r2", "locale", TF, SRC) == KITJ_OK, "a write after the trim works");
	CHECK(start(KITJ_START_STATUS, "r2", NULL) == KITJ_OK, "and the journal reads whole afterwards");

	/* a last line with a bad crc but an LF is ignored too */
	setup(); dir(&G, "/luma/kit");
	p = planted(); jl(p, "req 1"); strcat(p, "req 2 crc=00000000\n");
	put(&G, KITJ_JOURNAL, p);
	CHECK(start(KITJ_START_STATUS, "r1", NULL) == KITJ_OK && J.last_req == 1, "a bad crc on the last line is ignored");

	/* a bad crc on a middle line is damage; nothing is touched */
	setup(); dir(&G, "/luma/kit");
	p = planted(); jl(p, "req 1"); strcat(p, "req 2 crc=00000000\n"); jl(p, "req 3");
	put(&G, KITJ_JOURNAL, p);
	put(&G, TF, "USER");
	m = G.mutations;
	CHECK(start(KITJ_START_WRITE, "r2", NULL) == KITJ_DAMAGED, "a bad crc on a middle line is journal_damaged");
	CHECK(G.mutations == m && is_str(&G, TF, "USER"), "damage touches nothing");

	/* N5: a torn append that damaged the line before it reads as damage */
	setup(); dir(&G, "/luma/kit");
	p = planted(); jl(p, "req 1"); strcat(p, "req 2 crc=0000"); /* the previous line lost its tail */
	strcat(p, "\nbegin 3 loc");
	put(&G, KITJ_JOURNAL, p);
	CHECK(start(KITJ_START_WRITE, "r2", NULL) == KITJ_DAMAGED, "N5: a torn append that damages the line before it is journal_damaged");

	/* a well-formed crc over a line the format does not know is damage too */
	setup(); dir(&G, "/luma/kit");
	p = planted(); jl(p, "bogus 1"); jl(p, "req 2");
	put(&G, KITJ_JOURNAL, p);
	CHECK(start(KITJ_START_STATUS, "r1", NULL) == KITJ_DAMAGED, "an unknown line kind with a good crc is damage");
	setup(); dir(&G, "/luma/kit");
	p = planted(); jl(p, "saved 4 sha256:abababababababababababababababababababababababababababababababab"); jl(p, "req 2");
	put(&G, KITJ_JOURNAL, p);
	CHECK(start(KITJ_START_STATUS, "r1", NULL) == KITJ_DAMAGED, "a saved line for a seq with no begin is damage");
}

static void test_seq_allocation(void)
{
	char *p; uint32_t seq;

	setup();
	kitj_init(&J, &FS, hook_ok, NULL);
	CHECK(kitj_start(&J, KITJ_START_WRITE, "r1", NULL) == KITJ_OK && kitj_alloc_seq(&J, &seq) == KITJ_OK && seq == 1, "the first seq is 1");

	/* S2: a journal at seq 5, a planted undo/9/ and saves/<title>/12/ push the next seq past both */
	setup(); dir(&G, "/luma/kit");
	p = planted();
	jl(p, "begin 5 locale " TF " pre=absent new=sha256:abababababababababababababababababababababababababababababababab run=r1");
	jl(p, "end 5 OK"); jl(p, "undo 5"); jl(p, "undone 5");
	put(&G, KITJ_JOURNAL, p);
	CHECK(start(KITJ_START_WRITE, "r1", NULL) == KITJ_OK && kitj_alloc_seq(&J, &seq) == KITJ_OK && seq == 6, "a journal at seq 5: next is 6");
	dir(&G, "/luma/kit/undo"); dir(&G, "/luma/kit/undo/9"); dir(&G, "/luma/kit/undo/notanumber");
	CHECK(start(KITJ_START_WRITE, "r1", NULL) == KITJ_OK && kitj_alloc_seq(&J, &seq) == KITJ_OK && seq == 10, "a planted undo/9 makes the next seq 10");
	dir(&G, "/luma/kit/saves"); dir(&G, "/luma/kit/saves/" "0004000000ABCDEF"); dir(&G, "/luma/kit/saves/0004000000ABCDEF/12");
	CHECK(start(KITJ_START_WRITE, "r1", NULL) == KITJ_OK && kitj_alloc_seq(&J, &seq) == KITJ_OK && seq == 13, "a planted saves/<title>/12 makes it 13");

	/* an existing seq folder is seq_taken, nothing touched */
	setup(); dir(&G, "/luma/kit");
	CHECK(start(KITJ_START_WRITE, "r1", NULL) == KITJ_OK, "start");
	dir(&G, "/luma/kit/undo"); dir(&G, "/luma/kit/undo/1");
	put(&G, TF, "USER");
	{
		long m = G.mutations;
		CHECK(kitj_write_file(&J, 1, "locale", "r1", TF, SRC) == KITJ_SEQ_TAKEN, "an existing seq folder gives seq_taken");
		CHECK(G.mutations == m && is_str(&G, TF, "USER"), "seq_taken touches nothing");
	}
}

static void test_mkdirs(void)
{
	const char *t = "/luma/titles/0004000000ABCDEF/romfs/a/b.bin"; const char *j;
	setup();
	CHECK(wr("r1", "mod_write", t, SRC) == KITJ_OK, "a write that makes two folders is OK");
	CHECK(is_str(&G, t, "NEW-BYTES-ONE"), "file written under the new folders");
	j = get(&G, KITJ_JOURNAL, NULL);
	CHECK(count_in(j, "mkdir 1 /luma/titles/0004000000ABCDEF/romfs crc=") == 1 &&
	      count_in(j, "mkdir 1 /luma/titles/0004000000ABCDEF/romfs/a crc=") == 1, "both folders are journalled");
	CHECK(strstr(j, "begin 1") < strstr(j, "mkdir 1"), "the begin comes before the mkdir lines");
	CHECK(start(KITJ_START_WRITE, "r2", NULL) == KITJ_OK, "a new run's start undoes it");
	CHECK(!has(&G, t) && !has(&G, "/luma/titles/0004000000ABCDEF/romfs/a") && !has(&G, "/luma/titles/0004000000ABCDEF/romfs"),
	      "the file and its two folders are gone");

	/* a folder that is not empty is kept */
	setup();
	CHECK(wr("r1", "mod_write", t, SRC) == KITJ_OK, "again");
	put(&G, "/luma/titles/0004000000ABCDEF/romfs/a/user.bin", "USER");
	{ kitj_report rep; CHECK(start(KITJ_START_WRITE, "r2", &rep) == KITJ_OK && rep.unsure_new == 0, "undo with a user file in the folder"); }
	CHECK(!has(&G, t) && is_str(&G, "/luma/titles/0004000000ABCDEF/romfs/a/user.bin", "USER"), "the user's file stays");
}

static void hook_change_src(fake *g, const char *p, const uint8_t *d, uint32_t n)
{
	(void)n;
	if (strcmp(p, KITJ_JOURNAL) == 0 && strncmp((const char *)d, "begin", 5) == 0) put(g, SRC, "CHANGED-UNDER-THE-COPY");
}

static void test_failures_of_the_seven_steps(void)
{
	const char *j; kitj_report rep;

	/* B1: the staged source changes between begin and step 4 */
	setup(); put(&G, TF, "USER");
	G.on_append = hook_change_src; /* when the begin line is appended, the staged source changes under the copy */
	CHECK(wr("r1", "locale", TF, SRC) == KITJ_SOURCE_CHANGED, "a source that changed after begin is source_changed");
	G.on_append = NULL;
	CHECK(is_str(&G, TF, "USER"), "source_changed leaves T untouched");
	j = get(&G, KITJ_JOURNAL, NULL);
	CHECK(strstr(j, "\nend 1 FAILED crc=") != NULL && stray() == 0, "end FAILED written, no .kit-tmp left");
	CHECK(start(KITJ_START_WRITE, "r2", &rep) == KITJ_OK && rep.unsure_new == 0 && rep.undone == 0 && is_str(&G, TF, "USER"),
	      "a later start has nothing to undo");

	/* S1 rev 2: a backup that does not hash to T's old bytes */
	setup(); put(&G, TF, "USER");
	G.corrupt_substr = "/backup.tmp";
	CHECK(wr("r1", "locale", TF, SRC) == KITJ_BACKUP_BAD, "a corrupt backup is backup_bad");
	G.corrupt_substr = NULL;
	j = get(&G, KITJ_JOURNAL, NULL);
	CHECK(is_str(&G, TF, "USER") && stray() == 0 && !has(&G, "/luma/kit/undo/1/backup"), "T byte-equal, no .kit-tmp, no backup");
	CHECK(strstr(j, "\nend 1 FAILED crc=") != NULL && strstr(j, "saved 1") == NULL, "end FAILED, never a saved line");
	CHECK(start(KITJ_START_WRITE, "r2", &rep) == KITJ_OK && rep.unsure_new == 0 && is_str(&G, TF, "USER"), "its undo finds the old hash and does nothing");

	/* the hook is the second wall: a NULL hook and a refused path write nothing */
	setup();
	kitj_init(&J, &FS, NULL, NULL);
	CHECK(kitj_start(&J, KITJ_START_WRITE, "r1", NULL) == KITJ_OK, "start");
	{
		long m = G.mutations;
		CHECK(kitj_write_file(&J, 1, "locale", "r1", TF, SRC) == KITJ_PATH_REFUSED, "no hook: every path is refused");
		CHECK(G.mutations == m && !has(&G, TF), "and nothing was touched");
	}
	CHECK(wr("r1", "locale", "/luma/config.ini", SRC) == KITJ_PATH_REFUSED && !has(&G, "/luma/config.ini"), "a path outside the list is refused");
}

/* ----------------------------------------------------------------- kill matrices */
typedef enum { SC_WRITE, SC_TWO_SEQS, SC_UNDO } scenario;
#define MAXK 400

/* one scenario run; the kill point counts only the calls of the step under test */
static void run_scenario(scenario sc, int pre_exists, long k, int mode, int *completed)
{
	setup();
	if (pre_exists) put(&G, TF, "USER-OWN-BYTES");
	*completed = 0;
	switch (sc) {
	case SC_WRITE:
		G.kill_at = k; G.kill_mode = mode;
		*completed = wr("r1", "locale", TF, SRC) == KITJ_OK;
		break;
	case SC_TWO_SEQS:
		if (wr("r1", "locale", TF, SRC) != KITJ_OK) { printf("scenario: first write failed\n"); g_failed++; return; }
		G.ops = 0; G.kill_at = k; G.kill_mode = mode;
		*completed = wr("r1", "locale", TF, SRC2) == KITJ_OK;
		break;
	case SC_UNDO:
		if (wr("r1", "locale", TF, SRC) != KITJ_OK) { printf("scenario: write failed\n"); g_failed++; return; }
		G.ops = 0; G.kill_at = k; G.kill_mode = mode;
		*completed = start(KITJ_START_WRITE, "r2", NULL) == KITJ_OK;
		break;
	}
	if (G.kill_at > 0 && !G.dead) { /* the scenario finished before the kill point */
		G.kill_at = 0;
	} else if (G.dead) *completed = 0;
}

static void matrix(scenario sc, int pre_exists, const char *name)
{
	static const int modes[] = { 0, 1, 2 };
	int mi; long k, iters = 0;
	for (mi = 0; mi < 3; mi++) for (k = 1; k < MAXK; k++) {
		int done; kitj_report rep; kitj_rc rc;
		run_scenario(sc, pre_exists, k, modes[mi], &done);
		if (!G.dead) break; /* ran past its last call: every kill point of this mode is covered */
		iters++;
		revive();
		rc = start(KITJ_START_WRITE, "r2", &rep);
		CHECKF(rc == KITJ_OK, "%s pre=%d k=%ld mode=%d: the fresh start is %s", name, pre_exists, k, modes[mi], kitj_rc_word(rc));
		if (rc != KITJ_OK) { const char *jj = get(&G, KITJ_JOURNAL, NULL); printf("--- journal:\n%s\n---\n", jj ? jj : "(none)"); }
		CHECKF(rep.unsure_new == 0, "%s pre=%d k=%ld mode=%d: no journal_unsure", name, pre_exists, k, modes[mi]);
		if (pre_exists) CHECKF(is_str(&G, TF, "USER-OWN-BYTES"), "%s k=%ld mode=%d: the user's file is byte-equal (got %s)", name, k, modes[mi], get(&G, TF, NULL) ? get(&G, TF, NULL) : "absent");
		else CHECKF(!has(&G, TF), "%s k=%ld mode=%d: T is gone", name, k, modes[mi]);
		CHECKF(stray() == 0, "%s k=%ld mode=%d: no .kit-tmp, .tmp left", name, k, modes[mi]);
		/* a second start changes nothing more */
		{ long m = G.mutations; rc = start(KITJ_START_WRITE, "r2", &rep);
		  CHECKF(rc == KITJ_OK && G.mutations == m, "%s k=%ld mode=%d: a second start is quiet", name, k, modes[mi]); }
	}
	CHECKF(iters >= 8, "%s pre=%d: the matrix ran %ld kill points", name, pre_exists, iters);
}

static void test_kill_matrices(void)
{
	matrix(SC_WRITE, 0, "write");
	matrix(SC_WRITE, 1, "write");
	matrix(SC_TWO_SEQS, 0, "two seqs");
	matrix(SC_TWO_SEQS, 1, "two seqs");
	matrix(SC_UNDO, 0, "undo");   /* the undo itself killed at each call, then a fresh start finishes it */
	matrix(SC_UNDO, 1, "undo");
}

static void test_two_basenames_killed(void)
{
	/* S1 rev 2: mod_write of two files with one basename in two folders, killed on the second */
	const char *a = "/luma/titles/0004000000ABCDEF/romfs/x/data.bin", *b = "/luma/titles/0004000000ABCDEF/romfs/y/data.bin";
	long k; kitj_report rep;
	for (k = 1; k < 200; k++) {
		setup(); put(&G, "/3ds-mcp/kit/mods/a.bin", "SRC-A");
		dir(&G, "/luma/titles/0004000000ABCDEF/romfs"); dir(&G, "/luma/titles/0004000000ABCDEF/romfs/x");
		dir(&G, "/luma/titles/0004000000ABCDEF/romfs/y");
		put(&G, a, "OLD-A"); put(&G, b, "OLD-B");
		if (wr("r1", "mod_write", a, "/3ds-mcp/kit/mods/a.bin") != KITJ_OK) { CHECK(0, "first of two"); return; }
		G.ops = 0; G.kill_at = k; G.kill_mode = 1;
		wr("r1", "mod_write", b, "/3ds-mcp/kit/mods/a.bin");
		if (!G.dead) break;
		revive();
		CHECKF(start(KITJ_START_WRITE, "r2", &rep) == KITJ_OK && rep.unsure_new == 0, "k=%ld: start", k);
		CHECKF(is_str(&G, a, "OLD-A") && is_str(&G, b, "OLD-B"), "k=%ld: both files as before", k);
	}
	CHECK(k > 5, "the two-basename run covered its kill points");
}

/* N1b (K10-FIX3): an undo pass that counted an unsure and then hit an I/O error returns the error AND keeps the unsure in the report,
 * so kitops.c run_op answers journal_unsure with that seq (the Mac latches) and never a plain FAILED with journal 0. */
static void test_start_keeps_unsure_when_a_later_undo_fails(void)
{
	long k; int both = 0;
	for (k = 1; k < 80; k++) {
		kitj_report rep; kitj_rc rc;
		setup(); put(&G, TF, "OLD-A"); put(&G, TF2, "OLD-B");
		if (wr("r1", "locale", TF, SRC) != KITJ_OK || wr("r1", "locale", TF2, SRC2) != KITJ_OK) { CHECK(0, "two writes"); return; }
		put(&G, TF2, "HAND-EDIT"); /* seq 2 (newest, undone first) ends unsure; seq 1 is then undone, and that is the call killed */
		G.ops = 0; G.kill_at = k; G.kill_mode = 0;
		rc = start(KITJ_START_WRITE, "r2", &rep);
		if (!G.dead) { CHECK(rc == KITJ_OK && rep.unsure_new == 1 && rep.first_unsure == 2, "no kill: the unsure is counted"); break; }
		if (rc != KITJ_OK && rep.unsure_new > 0) {
			CHECKF(rep.first_unsure == 2 && rep.unsure_new == 1, "k=%ld: the error keeps the unsure seq (%u, %lu)", k, rep.unsure_new, (unsigned long)rep.first_unsure);
			both++;
		}
	}
	CHECK(both > 0, "some kill point is an I/O error after an unsure was counted");
}

static void test_undo_rules(void)
{
	kitj_report rep; const char *j; char h[65];
	char *p;

	/* a T rewritten by hand between the write and the undo: journal_unsure, T left, an unsure line */
	setup(); put(&G, TF, "USER");
	CHECK(wr("r1", "locale", TF, SRC) == KITJ_OK, "write");
	put(&G, TF, "HAND-EDIT");
	CHECK(start(KITJ_START_WRITE, "r2", &rep) == KITJ_OK && rep.unsure_new == 1 && rep.first_unsure == 1, "a hand-edited T ends journal_unsure");
	CHECK(is_str(&G, TF, "HAND-EDIT"), "the hand-edited file is left as it is");
	j = get(&G, KITJ_JOURNAL, NULL);
	CHECK(count_in(j, "\nunsure 1 crc=") == 1, "one unsure line");
	/* S8: later starts skip it, a write on that T is refused, another T runs, status lists it */
	CHECK(start(KITJ_START_WRITE, "r3", &rep) == KITJ_OK && rep.unsure_new == 0 && rep.skipped >= 1, "a later start skips the unsure seq");
	CHECK(count_in(get(&G, KITJ_JOURNAL, NULL), "\nunsure 1 crc=") == 1, "and does not add a second unsure line");
	CHECK(kitj_write_allowed(&J, TF) == 0 && kitj_write_allowed(&J, TF2) == 1, "a write on that T is refused, another T is fine");
	{
		uint32_t seq; kitj_status st;
		CHECK(kitj_alloc_seq(&J, &seq) == KITJ_OK && kitj_write_file(&J, seq, "locale", "r3", TF, SRC2) == KITJ_UNSURE,
		      "a write op on the unsure T is REFUSED journal_unsure");
		CHECK(is_str(&G, TF, "HAND-EDIT"), "and writes nothing");
		CHECK(kitj_write_file(&J, seq, "locale", "r3", TF2, SRC2) == KITJ_OK && is_str(&G, TF2, "NEW-BYTES-TWO"), "another T runs");
		kitj_status_view(&J, "r3", &st);
		CHECK(st.n_unsure == 1 && st.unsure[0] == 1, "status lists the open unsure seq");
	}
	CHECK(kitj_ack_unsure(&J, 7) == KITJ_NO_SEQ, "ack_unsure for a seq with no open unsure is refused");
	CHECK(kitj_ack_unsure(&J, 1) == KITJ_OK, "only ack_unsure closes it");
	CHECK(strstr(get(&G, KITJ_JOURNAL, NULL), "\ncleared 1 crc=") != NULL, "a cleared line");
	CHECK(kitj_write_allowed(&J, TF) == 1, "after the clear the T is writable again");
	CHECK(start(KITJ_START_WRITE, "r4", &rep) == KITJ_OK && rep.unsure_new == 0 && is_str(&G, TF, "HAND-EDIT"), "a cleared seq is not tried again");

	/* a saved line whose backup was changed: T is at the new bytes, the backup no longer hashes right */
	setup(); put(&G, TF, "OLD-USER");
	CHECK(wr("r1", "locale", TF, SRC) == KITJ_OK, "write over a user file");
	put(&G, "/luma/kit/undo/1/backup", "EVIL");
	CHECK(start(KITJ_START_WRITE, "r2", &rep) == KITJ_OK && rep.unsure_new == 1, "a changed backup gives journal_unsure");
	CHECK(is_str(&G, TF, "NEW-BYTES-ONE") && is_str(&G, "/luma/kit/undo/1/backup", "EVIL"), "nothing was touched");

	/* the same-run completed op is not undone by a start of the same run; another run undoes it */
	setup(); put(&G, TF, "USER");
	CHECK(wr("r1", "locale", TF, SRC) == KITJ_OK, "write");
	CHECK(start(KITJ_START_WRITE, "r1", &rep) == KITJ_OK && rep.undone == 0 && is_str(&G, TF, "NEW-BYTES-ONE"), "same run: not undone");
	CHECK(start(KITJ_START_WRITE, "r2", &rep) == KITJ_OK && rep.undone == 1 && is_str(&G, TF, "USER"), "new run: undone");
	/* an op that is not run-scoped (not locale, mod_write) stays until `undo` */
	setup(); put(&G, TF, "USER");
	CHECK(wr("r1", "other", TF, SRC) == KITJ_OK, "write with another op name");
	CHECK(start(KITJ_START_WRITE, "r2", &rep) == KITJ_OK && rep.undone == 0 && is_str(&G, TF, "NEW-BYTES-ONE"), "not run-scoped: kept by a new run");
	CHECK(start(KITJ_START_UNDO, "r2", &rep) == KITJ_OK && rep.undone == 0, "an undo start undoes only the open and the old-run scoped ones");
	CHECK(kitj_undo_all(&J, &rep) == KITJ_OK && rep.undone == 1 && is_str(&G, TF, "USER"), "undo all takes it back");

	/* B1: planted lines naming files the kit must never touch. Each ends journal_unsure, every file byte-equal. */
	hex_of("x", h);
	{
		static const char *names[] = { "/boot.firm", "/luma/config.ini", "/luma/mcp/owned.txt" };
		int i, v;
		char hp[65];
		hex_of("PRECIOUS", hp);
		/* the planted new= is the file's own hash, and the seq folder exists: only the path hook stands in the way */
		for (i = 0; i < 3; i++) for (v = 0; v < 2; v++) {
			char line[400];
			setup(); dir(&G, "/luma/kit"); dir(&G, "/luma/mcp"); dir(&G, "/luma/kit/undo"); dir(&G, "/luma/kit/undo/1");
			put(&G, names[i], "PRECIOUS");
			p = planted();
			if (v == 0) snprintf(line, sizeof line, "begin 1 locale %s pre=absent new=sha256:%s run=r1", names[i], hp);
			else snprintf(line, sizeof line, "begin 1 locale %s pre=sha256:%s new=sha256:%s run=r1", names[i], h, hp);
			jl(p, line);
			if (v == 1) { snprintf(line, sizeof line, "saved 1 sha256:%s", h); jl(p, line); put(&G, "/luma/kit/undo/1/backup", "x"); }
			put(&G, KITJ_JOURNAL, p);
			CHECKF(start(KITJ_START_WRITE, "r2", &rep) == KITJ_OK && rep.unsure_new == 1, "%s v%d: planted line gives journal_unsure", names[i], v);
			CHECKF(is_str(&G, names[i], "PRECIOUS"), "%s v%d byte-equal", names[i], v);
		}
		/* a listed title's romfs file with pre=absent and the user's own hash on the card; the hook allows the path,
		 * and there is no undo/1 folder, so the kit's own step 2 never ran for it */
		setup(); dir(&G, "/luma/kit"); dir(&G, "/luma/titles/0004000000ABCDEF/romfs");
		put(&G, "/luma/titles/0004000000ABCDEF/romfs/own.bin", "USERS-OWN");
		p = planted();
		{ char line[500]; snprintf(line, sizeof line, "begin 1 mod_write /luma/titles/0004000000ABCDEF/romfs/own.bin pre=absent new=sha256:%s run=r1", h); jl(p, line); }
		put(&G, KITJ_JOURNAL, p);
		CHECK(start(KITJ_START_WRITE, "r2", &rep) == KITJ_OK && rep.unsure_new == 1 && is_str(&G, "/luma/titles/0004000000ABCDEF/romfs/own.bin", "USERS-OWN"),
		      "a listed title's romfs file with the user's own hash is left alone");
		/* a mkdir line naming /luma/titles: the whole seq is unsure, even though T itself would pass */
		setup(); dir(&G, "/luma/kit");
		put(&G, TF, "SRC-LOOKING");
		{
			char line[500]; char hh[65]; hex_of("SRC-LOOKING", hh);
			p = planted();
			snprintf(line, sizeof line, "begin 1 locale " TF " pre=absent new=sha256:%s run=r1", hh); jl(p, line);
			jl(p, "mkdir 1 /luma/titles");
			put(&G, KITJ_JOURNAL, p);
		}
		CHECK(start(KITJ_START_WRITE, "r2", &rep) == KITJ_OK && rep.unsure_new == 1 && is_str(&G, TF, "SRC-LOOKING") && has(&G, "/luma/titles"),
		      "a planted mkdir of /luma/titles makes the seq unsure and touches nothing");
	}
}

static void test_newest_first(void)
{
	kitj_report rep; const char *j; const char *u2, *u1;

	setup(); put(&G, TF, "H0");
	CHECK(wr("r1", "locale", TF, SRC) == KITJ_OK, "seq 1");
	CHECK(wr("r1", "locale", TF, SRC2) == KITJ_OK && is_str(&G, TF, "NEW-BYTES-TWO"), "seq 2 on the same T");
	CHECK(wr("r1", "locale", TF2, SRC) == KITJ_OK, "seq 3 on another T");
	/* undo seq=1: 1 and every newer not-undone seq on the same T, newest first; seq 3 stays */
	CHECK(kitj_undo_from(&J, 1, &rep) == KITJ_OK && rep.undone == 2, "undo seq=1 undoes two seqs");
	CHECK(is_str(&G, TF, "H0") && is_str(&G, TF2, "NEW-BYTES-ONE"), "T ends at h0, the other T stays");
	j = get(&G, KITJ_JOURNAL, NULL);
	u2 = strstr(j, "\nundone 2 crc="); u1 = strstr(j, "\nundone 1 crc=");
	CHECK(u2 && u1 && u2 < u1, "seq 2 was undone before seq 1");
	CHECK(strstr(j, "\nundone 3 crc=") == NULL, "seq 3 untouched");
	CHECK(kitj_undo_from(&J, 1, &rep) == KITJ_OK && rep.undone == 0, "undo of an undone seq is a no-op");
	CHECK(kitj_undo_from(&J, 99, &rep) == KITJ_NO_SEQ, "an unknown seq is no_such_seq");
	CHECK(kitj_undo_all(&J, &rep) == KITJ_OK && rep.undone == 1 && !has(&G, TF2), "undo all takes the rest");

	/* undo seq=2 alone leaves seq 1's bytes */
	setup(); put(&G, TF, "H0");
	CHECK(wr("r1", "locale", TF, SRC) == KITJ_OK && wr("r1", "locale", TF, SRC2) == KITJ_OK, "two writes");
	CHECK(kitj_undo_from(&J, 2, &rep) == KITJ_OK && rep.undone == 1 && is_str(&G, TF, "NEW-BYTES-ONE"), "undo seq=2 brings back seq 1's bytes");

	/* a delete of T (locale clear=1) is journalled and undone */
	setup(); put(&G, TF, "KEEP-ME");
	CHECK(wr("r1", "locale", TF, NULL) == KITJ_OK && !has(&G, TF), "T deleted");
	CHECK(start(KITJ_START_WRITE, "r2", &rep) == KITJ_OK && is_str(&G, TF, "KEEP-ME"), "its undo puts it back");
}

/* K10-FIX M1: a 3-file mod failing on file 3 is rolled back over every target, not only the failing one */
static void test_undo_range_rolls_back_every_file(void)
{
	kitj_report rep;
	setup(); put(&G, TF, "A0"); put(&G, TF2, "B0");
	CHECK(wr("r1", "mod_write", TF, SRC) == KITJ_OK && wr("r1", "mod_write", TF2, SRC2) == KITJ_OK, "files 1 and 2 written");
	/* file 3 dies after its begin: the begin stays open */
	G.ops = 0; G.kill_at = 3; G.kill_mode = 0;
	CHECK(wr("r1", "mod_write", "/luma/titles/0004000000ABCDEF/third.bin", SRC) != KITJ_OK, "file 3 fails");
	revive();
	CHECK(kitj_undo_from(&J, 1, &rep) == KITJ_OK && is_str(&G, TF2, "NEW-BYTES-TWO"), "undo_from alone leaves file 2 written (the old bug)");
	CHECK(kitj_undo_range(&J, 1, 3, &rep) == KITJ_OK && is_str(&G, TF, "A0") && is_str(&G, TF2, "B0")
	      && !has(&G, "/luma/titles/0004000000ABCDEF/third.bin"), "undo_range puts back files 1 and 2 and removes file 3");
}

static void test_status_touches_nothing(void)
{
	kitj_status st; long m; kitj_report rep;
	/* S5: a status start with an open begin and an old run's mod touches nothing and lists them; a write op undoes them */
	setup(); put(&G, TF, "USER");
	CHECK(wr("r1", "locale", TF, SRC) == KITJ_OK, "an old run's locale");
	G.kill_at = 0;
	{ kitj_rc rc = wr("r1", "mod_write", TF2, SRC2); CHECK(rc == KITJ_OK, "a second"); }
	m = G.mutations;
	CHECK(start(KITJ_START_STATUS, "r2", NULL) == KITJ_OK, "status start");
	kitj_status_view(&J, "r2", &st);
	CHECK(G.mutations == m, "status touches nothing");
	CHECK(st.n_would == 2 && st.would_undo[0] == 2 && st.would_undo[1] == 1, "status lists what it would undo, newest first");
	CHECK(is_str(&G, TF, "NEW-BYTES-ONE") && is_str(&G, TF2, "NEW-BYTES-TWO"), "both mods still in place");
	CHECK(start(KITJ_START_WRITE, "r2", &rep) == KITJ_OK && rep.undone == 2 && is_str(&G, TF, "USER") && !has(&G, TF2), "a write op's start undoes both");
	setup(); put(&G, TF, "USER");
	CHECK(wr("r1", "locale", TF, SRC) == KITJ_OK, "again");
	CHECK(start(KITJ_START_UNDO, "r2", &rep) == KITJ_OK && rep.undone == 1 && is_str(&G, TF, "USER"), "an undo request's start undoes it too");
	{ char t[2000]; size_t n = kitj_tail(&J, 3, t, sizeof t); CHECK(n > 0 && count_in(t, "\n") <= 3, "the tail holds at most 3 lines"); }
}

/* ------------------------------------------------------------------------------ rotation (S3, N11) */
static void ten_runs(void)
{
	int i; char run[8], t[120], src[8];
	(void)src;
	setup();
	for (i = 1; i <= 10; i++) {
		snprintf(run, sizeof run, "r%d", i);
		snprintf(t, sizeof t, "/luma/titles/0004000000ABCDEF/f%d.txt", i);
		if (wr(run, "other", t, SRC) != KITJ_OK) { CHECK(0, "ten runs setup"); return; }
	}
}

static void test_rotation(void)
{
	const char *j; kitj_report rep; uint32_t seq; kitj_rc rc;

	ten_runs();
	CHECK(kitj_undo_all(&J, &rep) == KITJ_OK && rep.undone == 10, "ten seqs of ten runs, all undone");
	CHECK(has(&G, "/luma/kit/undo/1") && has(&G, "/luma/kit/undo/2"), "undo folders still there");
	CHECK(start(KITJ_START_STATUS, "r11", NULL) == KITJ_OK, "start rotates");
	j = get(&G, KITJ_JOURNAL, NULL);
	CHECK(strstr(j, "begin 1 ") == NULL && strstr(j, "begin 2 ") == NULL, "seqs of the two oldest runs are dropped");
	CHECK(strstr(j, "begin 3 ") != NULL && strstr(j, "begin 10 ") != NULL && strstr(j, "\nundone 10 crc=") != NULL, "the last 8 runs are kept");
	CHECK(!has(&G, "/luma/kit/undo/1") && !has(&G, "/luma/kit/undo/2") && has(&G, "/luma/kit/undo/3"), "their undo folders go with them");
	CHECK(kitj_alloc_seq(&J, &seq) == KITJ_OK && seq == 11, "the largest seq is kept: next is 11");
	CHECK(stray() == 0, "no journal.txt.tmp left");

	/* an unsure seq, an open begin and the last req line are never dropped; older req lines are */
	ten_runs();
	put(&G, "/luma/titles/0004000000ABCDEF/f1.txt", "HAND");
	CHECK(kitj_req_begin(&J, 5) == KITJ_OK && kitj_req_begin(&J, 6) == KITJ_OK, "two req lines");
	CHECK(kitj_undo_all(&J, &rep) == KITJ_OK && rep.undone == 9 && rep.unsure_new == 1, "seq 1 ends unsure");
	CHECK(start(KITJ_START_STATUS, "r11", NULL) == KITJ_OK, "start");
	j = get(&G, KITJ_JOURNAL, NULL);
	CHECK(strstr(j, "begin 1 ") != NULL && strstr(j, "\nunsure 1 crc=") != NULL, "an open unsure is never dropped");
	CHECK(strstr(j, "begin 2 ") == NULL, "an undone seq of an old run is");
	CHECK(count_in(j, "req 5 crc=") == 0 && count_in(j, "req 6 crc=") == 1 && J.last_req == 6, "only the last req line is kept");

	/* res-<n>.txt older than the last 64 requests */
	setup(); dir(&G, "/luma/kit");
	{ char *p = planted(); jl(p, "req 100"); put(&G, KITJ_JOURNAL, p); }
	put(&G, "/luma/kit/res-30.txt", "x"); put(&G, "/luma/kit/res-36.txt", "x"); put(&G, "/luma/kit/res-37.txt", "x");
	put(&G, "/luma/kit/res-100.txt", "x");
	CHECK(start(KITJ_START_STATUS, "r1", NULL) == KITJ_OK, "start");
	CHECK(!has(&G, "/luma/kit/res-30.txt") && !has(&G, "/luma/kit/res-36.txt") && has(&G, "/luma/kit/res-37.txt") && has(&G, "/luma/kit/res-100.txt"),
	      "results of requests older than the last 64 are dropped");

	/* journal_full: over 256 KiB after the rotation */
	setup(); dir(&G, "/luma/kit");
	{
		int i, d; char line[700]; char *p = planted(); char path[260]; char hh[65]; char folder[300];
		hex_of("x", hh);
		memset(path, 'a', 225); path[225] = 0;
		for (i = 1; i <= 168; i++) {
			snprintf(line, sizeof line, "begin %d other /luma/titles/%s/%d.bin pre=absent new=sha256:%s run=r1", i, path, i, hh);
			jl(p, line);
			for (d = 0; d < 3; d++) { snprintf(line, sizeof line, "mkdir %d /luma/titles/%s/d%d_%d", i, path, i, d); jl(p, line); }
			snprintf(line, sizeof line, "end %d OK", i); jl(p, line);
			snprintf(line, sizeof line, "abegin %d save_in 0004000000ABCDEF save fresh=%d pre=manifest:%s %s%s", 1000 + i, i, hh, path, path + 40); jl(p, line);
		}
		(void)folder;
		put(&G, KITJ_JOURNAL, p);
	}
	CHECK(strlen(get(&G, KITJ_JOURNAL, NULL)) > KITJ_FULL_BYTES, "the planted journal is over 256 KiB");
	rc = start(KITJ_START_STATUS, "r1", NULL);
	CHECKF(rc == KITJ_OK, "start: %s", kitj_rc_word(rc));
	CHECK(J.full, "the journal is marked full");
	{
		uint32_t s2;
		CHECK(kitj_alloc_seq(&J, &s2) == KITJ_OK && kitj_write_file(&J, s2, "locale", "r1", TF, SRC) == KITJ_FULL && !has(&G, TF),
		      "a write op is REFUSED journal_full");
	}
}

static void test_rotation_recovery(void)
{
	long k; int mi, iters = 0; char *p; const char *j; kitj_rc rc;

	/* S3: kill at each call of the rotation (three steps and what is around them), then a start */
	for (mi = 0; mi < 3; mi++) for (k = 1; k < 300; k++) {
		kitj_report rep;
		ten_runs();
		kitj_undo_all(&J, &rep);
		revive();
		G.ops = 0; G.kill_at = k; G.kill_mode = mi;
		start(KITJ_START_STATUS, "r11", NULL);
		if (!G.dead) break;
		iters++;
		revive();
		rc = start(KITJ_START_STATUS, "r11", NULL);
		CHECKF(rc == KITJ_OK, "rotation kill k=%ld mode=%d: the next start is %s", k, mi, kitj_rc_word(rc));
		j = get(&G, KITJ_JOURNAL, NULL);
		CHECKF(j != NULL && strstr(j, "begin 3 ") != NULL && strstr(j, "begin 10 ") != NULL, "rotation kill k=%ld mode=%d: the journal is whole", k, mi);
		CHECKF(stray() == 0, "rotation kill k=%ld mode=%d: no journal.txt.tmp", k, mi);
	}
	CHECKF(iters >= 6, "the rotation matrix ran %d kill points", iters);

	/* the gap itself: journal.txt gone, journal.txt.tmp whole -> renamed; bad -> damage */
	ten_runs();
	{
		const char *src = get(&G, KITJ_JOURNAL, NULL); static char copy[100000];
		strcpy(copy, src);
		f_remove(&G, KITJ_JOURNAL); put(&G, KITJ_JOURNAL_TMP, copy);
	}
	CHECK(start(KITJ_START_STATUS, "r1", NULL) == KITJ_OK && has(&G, KITJ_JOURNAL) && !has(&G, KITJ_JOURNAL_TMP), "a whole .tmp is renamed to journal.txt");
	CHECK(J.nrecs == 10, "and read");
	ten_runs();
	{ static char copy[100000]; strcpy(copy, get(&G, KITJ_JOURNAL, NULL)); copy[40] ^= 1;
	  f_remove(&G, KITJ_JOURNAL); put(&G, KITJ_JOURNAL_TMP, copy); }
	CHECK(start(KITJ_START_WRITE, "r1", NULL) == KITJ_DAMAGED, "a .tmp with a bad line and no journal.txt is journal_damaged");

	/* a lost journal with seq folders is damage, never a fresh journal */
	ten_runs();
	{ long m; f_remove(&G, KITJ_JOURNAL); m = G.mutations;
	  CHECK(start(KITJ_START_WRITE, "r1", NULL) == KITJ_DAMAGED, "journal gone, seq folders remain: journal_damaged");
	  CHECK(G.mutations == m && !has(&G, KITJ_JOURNAL), "and no fresh journal is started"); }
	/* saves/<title>/<seq> counts as a seq folder too */
	setup(); dir(&G, "/luma/kit"); dir(&G, "/luma/kit/saves"); dir(&G, "/luma/kit/saves/0004000000ABCDEF"); dir(&G, "/luma/kit/saves/0004000000ABCDEF/4");
	CHECK(start(KITJ_START_WRITE, "r1", NULL) == KITJ_DAMAGED, "a saves/<title>/<seq> folder with no journal is damage");
	/* an empty /luma/kit starts a fresh journal */
	setup(); dir(&G, "/luma/kit");
	CHECK(start(KITJ_START_WRITE, "r1", NULL) == KITJ_OK, "an empty /luma/kit starts fresh");
	setup();
	CHECK(start(KITJ_START_WRITE, "r1", NULL) == KITJ_OK, "no /luma/kit at all starts fresh too");
	(void)p;
}

/* ------------------------------------------------------------------------------- requests (S1) */
static void test_requests(void)
{
	uint32_t ns[4]; unsigned ans; const char *rs; char *p;

	setup(); dir(&G, "/luma/kit");
	p = planted(); jl(p, "req 3"); put(&G, KITJ_JOURNAL, p);
	CHECK(start(KITJ_START_WRITE, "r1", NULL) == KITJ_OK && J.last_req == 3, "last req read");
	ns[0] = 5; ns[1] = 4; ns[2] = 3; ns[3] = 2;
	CHECK(kitj_pick_request(&J, ns, 4) == 4, "the lowest request above the last req line is picked; two requests run the lowest only");
	ns[0] = 3; ns[1] = 1;
	CHECK(kitj_pick_request(&J, ns, 2) == 0, "no request above the last: none");

	/* replayed: req-2 and req-3 at or below last_req are renamed .stale and answered; req-4 waits */
	put(&G, "/3ds-mcp/kit/req-2.txt", "KIT1\nop=status\nid=2\nrun=r1\ncrc=00000000\n");
	put(&G, "/3ds-mcp/kit/req-3.txt", "REQ3");
	put(&G, "/3ds-mcp/kit/req-4.txt", "REQ4");
	put(&G, "/luma/kit/res-3.txt", "REAL-ANSWER-3");
	CHECK(kitj_answer_replays(&J, &ans) == KITJ_OK && ans == 2, "two replayed requests answered");
	CHECK(!has(&G, "/3ds-mcp/kit/req-2.txt") && has(&G, "/3ds-mcp/kit/req-2.stale") && has(&G, "/3ds-mcp/kit/req-3.stale") && has(&G, "/3ds-mcp/kit/req-4.txt"),
	      "they are renamed .stale; the newer request stays");
	rs = get(&G, "/luma/kit/res-2-replayed.txt", NULL);
	CHECK(rs && strstr(rs, "KIT1\nid=2\nresult=REFUSED\nreason=req_replayed\n") == rs && strstr(rs, "last_req=3\n") && strstr(rs, "crc=") && strstr(rs, "req_crc="),
	      "res-<m>-replayed.txt says REFUSED req_replayed with last_req and req_crc");
	CHECK(is_str(&G, "/luma/kit/res-3.txt", "REAL-ANSWER-3"), "res-<m>.txt is unchanged");
	{
		/* the answer's own crc is the crc32 of the bytes before its crc line */
		const char *c = strstr(rs, "\ncrc="); char hx[16];
		CHECK(c != NULL, "answer has a crc line");
		if (c) { snprintf(hx, sizeof hx, "%08lx", (unsigned long)crc32_of((const uint8_t *)rs, (size_t)(c + 1 - rs))); CHECK(strncmp(c + 5, hx, 8) == 0, "its crc is right"); }
	}
	/* an existing replayed answer is never overwritten */
	put(&G, "/3ds-mcp/kit/req-2.txt", "AGAIN");
	put(&G, "/luma/kit/res-2-replayed.txt", "FIRST-ANSWER");
	CHECK(kitj_answer_replays(&J, &ans) == KITJ_OK, "a second pass");
	CHECK(is_str(&G, "/luma/kit/res-2-replayed.txt", "FIRST-ANSWER"), "the first replayed answer is never overwritten");
	CHECK(!has(&G, "/3ds-mcp/kit/req-2.txt"), "the file is still moved aside");

	/* req line before acting, .done after the result */
	CHECK(kitj_req_begin(&J, 4) == KITJ_OK && J.last_req == 4, "req 4 appended before the request acts");
	CHECK(kitj_req_done(&J, 4) == KITJ_OK && has(&G, "/3ds-mcp/kit/req-4.done") && !has(&G, "/3ds-mcp/kit/req-4.txt"), "renamed .done");
	/* a request killed after its req line is never run again */
	CHECK(start(KITJ_START_STATUS, "r1", NULL) == KITJ_OK && kitj_pick_request(&J, (uint32_t[]){ 4 }, 1) == 0, "req 4 never runs twice");
}

int main(void)
{
	test_line_format_and_crc();
	test_torn_tail_and_damage();
	test_seq_allocation();
	test_mkdirs();
	test_failures_of_the_seven_steps();
	test_kill_matrices();
	test_two_basenames_killed();
	test_undo_rules();
	test_start_keeps_unsure_when_a_later_undo_fails();
	test_newest_first();
	test_undo_range_rolls_back_every_file();
	test_status_touches_nothing();
	test_rotation();
	test_rotation_recovery();
	test_requests();
	fake_clear(&G);
	printf("test_kitjournal: %d checks, %d failed\n", g_checks, g_failed);
	return g_failed ? 1 : 0;
}
