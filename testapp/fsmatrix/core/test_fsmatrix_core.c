/* Host test for fsmatrix_core:  make -C testapp/fsmatrix/core test
 * Holds the REAL table to the no-corruption rule with a checker written separately from fsmatrix_validate,
 * then attacks fsmatrix_validate with mutated and random cells. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "fsmatrix_core.h"

static int g_fail, g_checks;

#define CHECK(cond) \
	do { \
		g_checks++; \
		if (!(cond)) { \
			g_fail++; \
			printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); \
		} \
	} while (0)
#define CHECK_STR(a, b) CHECK(strcmp((a), (b)) == 0)

#define N FSMATRIX_NONE
#define ST(op, side, slot, file, probe, risky) \
	{ (uint8_t)FSMATRIX_OP_##op, (uint8_t)FSMATRIX_SIDE_##side, (uint8_t)(slot), (uint8_t)(file), (uint8_t)(probe), (uint8_t)(risky) }

/* ---- an independent statement of the rule, for the real table ---- */
static int independent_rule_holds(const fsmatrix_cell *c, char *why, size_t cap) {
	unsigned i, k, writers_mask = 0, nwriters = 0, nmut = 0, risky_at = 0, first_risky = 0;
	unsigned mut_side = 0;
	for (i = 0; i < c->nsteps; i++) {
		const fsmatrix_step *s = &c->steps[i];
		if (s->op == FSMATRIX_OP_WRITE && !((writers_mask >> s->slot) & 1u)) {
			writers_mask |= 1u << s->slot;
			nwriters++;
		}
		if (s->op == FSMATRIX_OP_CREATE || s->op == FSMATRIX_OP_DELETE || s->op == FSMATRIX_OP_RENAME) {
			if (nmut++ > 0 && s->side != mut_side) {
				snprintf(why, cap, "mutations from two sides");
				return 0;
			}
			mut_side = s->side;
		}
		if (s->risky && !first_risky) {
			first_risky = 1;
			risky_at = i;
		}
	}
	if (nwriters > 1) {
		snprintf(why, cap, "two writers");
		return 0;
	}
	if (nwriters > 0 && nmut > 0) {
		snprintf(why, cap, "writer and mutator in one cell");
		return 0;
	}
	if (first_risky) {
		for (k = risky_at + 1; k < c->nsteps; k++) {
			if (c->steps[k].op != FSMATRIX_OP_CLOSE && c->steps[k].op != FSMATRIX_OP_DIR_CLOSE) {
				snprintf(why, cap, "I/O after a risky step at %u", k);
				return 0;
			}
		}
	}
	return 1;
}

static void test_the_real_table(void) {
	size_t i, n = fsmatrix_cell_count();
	char why[96];
	int seen_rww = 0, seen_ww = 0, seen_del = 0, seen_ren = 0;
	CHECK(n == 14);
	CHECK(fsmatrix_run_count() == 30);
	CHECK(fsmatrix_run_count() <= FSMATRIX_MAX_RUNS);
	CHECK(fsmatrix_cell_at(n) == NULL);
	for (i = 0; i < n; i++) {
		const fsmatrix_cell *c = fsmatrix_cell_at(i);
		size_t j;
		int bad = 0;
		const char *err = fsmatrix_validate_ex(c, &bad);
		if (err != NULL) {
			printf("cell %s step %d: %s\n", c->id, bad, err);
		}
		CHECK(err == NULL);
		CHECK(independent_rule_holds(c, why, sizeof(why)) || (printf("cell %s: %s\n", c->id, why), 0));
		for (j = 0; j < i; j++) {
			CHECK(strcmp(c->id, fsmatrix_cell_at(j)->id) != 0);
		}
		/* directory-level cells run all three ways; the Phase 1 case (R-while-W) too */
		if (c->kind == FSMATRIX_KIND_DIR) {
			CHECK(c->modes == FSMATRIX_M_ALL);
		}
		if (strcmp(c->id, "f_rw_while") == 0) {
			seen_rww = 1;
			CHECK(c->modes == FSMATRIX_M_ALL);
		}
		if (strcmp(c->id, "f_ww_second") == 0) {
			seen_ww = 1;
		}
		if (strcmp(c->id, "f_del_open_ro") == 0) {
			seen_del = 1;
		}
		if (strcmp(c->id, "f_ren_open_ro") == 0) {
			seen_ren = 1;
		}
		/* no write-open ever creates or truncates: the only ops are the enumerated ones */
		for (j = 0; j < c->nsteps; j++) {
			CHECK(c->steps[j].op > FSMATRIX_OP_NONE && c->steps[j].op < FSMATRIX_OP__COUNT);
		}
	}
	CHECK(seen_rww && seen_ww && seen_del && seen_ren);
	CHECK_STR(fsmatrix_cell_at(0)->id, "f_rw_while");   /* H0: the R-while-W cell first (review m4) */
	/* review B1 / M1: a close is never a measurement, and only refusable ops are probes; every probe has another slot open */
	for (i = 0; i < n; i++) {
		const fsmatrix_cell *c = fsmatrix_cell_at(i);
		size_t j;
		for (j = 0; j < c->nsteps; j++) {
			const fsmatrix_step *st = &c->steps[j];
			if (st->op == FSMATRIX_OP_CLOSE || st->op == FSMATRIX_OP_DIR_CLOSE || st->op == FSMATRIX_OP_READ ||
				st->op == FSMATRIX_OP_WRITE || st->op == FSMATRIX_OP_DIR_READ1 || st->op == FSMATRIX_OP_DIR_DRAIN ||
				st->op == FSMATRIX_OP_STAT_MISSING) {
				CHECK(st->probe == 0);
			}
			if (st->probe) {
				CHECK(fsmatrix_op_refusable(st->op));
			}
		}
	}
	/* review M4: in the two Rosalina-model directory cells the app (A) lists and renames, the other party (B) opens */
	{
		const char *ids[2] = { "d_open_other_in_rename", "d_open_renamed_in_place" };
		unsigned k;
		for (k = 0; k < 2; k++) {
			const fsmatrix_cell *c = NULL;
			size_t j;
			unsigned renames = 0, opens_b = 0;
			for (i = 0; i < n; i++) {
				if (strcmp(fsmatrix_cell_at(i)->id, ids[k]) == 0) {
					c = fsmatrix_cell_at(i);
				}
			}
			CHECK(c != NULL && c->kind == FSMATRIX_KIND_DIR && c->modes == FSMATRIX_M_ALL);
			for (j = 0; c != NULL && j < c->nsteps; j++) {
				const fsmatrix_step *st = &c->steps[j];
				if (st->op == FSMATRIX_OP_RENAME) {
					renames++;
					CHECK(st->side == FSMATRIX_SIDE_A);
				}
				if (st->op == FSMATRIX_OP_OPEN_R) {
					opens_b++;
					CHECK(st->side == FSMATRIX_SIDE_B);
				}
				if (st->op == FSMATRIX_OP_DIR_OPEN || st->op == FSMATRIX_OP_DIR_DRAIN || st->op == FSMATRIX_OP_DIR_READ1) {
					CHECK(st->side == FSMATRIX_SIDE_A);
				}
				CHECK(st->op != FSMATRIX_OP_OPEN_W && st->op != FSMATRIX_OP_WRITE);
			}
			CHECK(renames == 1 && opens_b >= 1);
		}
	}
	/* the cells named in plan section 11: exactly one risky step in each risky cell */
	{
		const fsmatrix_cell *c = NULL;
		for (i = 0; i < n; i++) {
			if (strcmp(fsmatrix_cell_at(i)->id, "f_ww_second") == 0) {
				c = fsmatrix_cell_at(i);
			}
		}
		CHECK(c != NULL && c->steps[2].op == FSMATRIX_OP_OPEN_W && c->steps[2].risky == 1);
		/* the second W-open's handle is never written through */
		CHECK(c->steps[1].op == FSMATRIX_OP_WRITE && c->steps[1].slot == 0);
	}
}

/* ---- the checker rejects each way of breaking the rule ---- */
static fsmatrix_cell base_rw(void) {
	fsmatrix_cell c = { "x", FSMATRIX_KIND_FILE, FSMATRIX_M_SAME, 1, 0, 6, {
		ST(OPEN_W, A, 0, 0, 0, 0), ST(OPEN_R, B, 1, 0, 1, 0), ST(WRITE, A, 0, 0, 0, 0),
		ST(READ, B, 1, 0, 0, 0), ST(CLOSE, B, 1, 0, 0, 0), ST(CLOSE, A, 0, 0, 0, 0) } };
	return c;
}

static void rejects(const fsmatrix_cell *c, const char *part) {
	const char *e = fsmatrix_validate(c);
	if (e == NULL || strstr(e, part) == NULL) {
		printf("expected a rejection containing '%s', got '%s'\n", part, e ? e : "(accepted)");
		g_fail++;
	}
	g_checks++;
}

static void test_the_checker_rejects(void) {
	fsmatrix_cell c = base_rw();
	CHECK(fsmatrix_validate(&c) == NULL);

	{   /* a second writing slot (on another file, so no second-write-open flag hides it) */
		fsmatrix_cell d = { "d", FSMATRIX_KIND_FILE, FSMATRIX_M_SAME, 2, 0, 6, {
			ST(OPEN_W, A, 0, 0, 0, 0), ST(OPEN_W, B, 1, 1, 1, 0), ST(WRITE, A, 0, 0, 0, 0),
			ST(WRITE, B, 1, 1, 0, 0), ST(CLOSE, B, 1, 1, 0, 0), ST(CLOSE, A, 0, 0, 0, 0) } };
		rejects(&d, "more than one writing slot");
		d.steps[3] = (fsmatrix_step)ST(CLOSE, B, 1, 1, 0, 0);
		d.steps[4] = (fsmatrix_step)ST(CLOSE, A, 0, 0, 0, 0);
		d.nsteps = 5;
		CHECK(fsmatrix_validate(&d) == NULL);
	}

	c = base_rw();   /* write through a read-only handle */
	c.steps[3].op = FSMATRIX_OP_WRITE;
	rejects(&c, "read-only");

	c = base_rw();   /* a writer that also mutates */
	c.nsteps = 7;
	c.late_mask = 0x2;
	c.nfiles = 2;
	memmove(&c.steps[2], &c.steps[1], sizeof(c.steps[0]) * 5);
	c.steps[1] = (fsmatrix_step)ST(CREATE, B, N, 1, 1, 0);
	/* steps: OPEN_W, CREATE, OPEN_R(file0), WRITE, READ, CLOSE, CLOSE */
	c.steps[2].probe = 1;
	rejects(&c, "two writers");

	c = base_rw();   /* second write-open not marked risky */
	c.steps[1].op = FSMATRIX_OP_OPEN_W;
	c.steps[3].op = FSMATRIX_OP_READ;
	rejects(&c, "risky flag");

	c = base_rw();   /* I/O after a second write-open */
	c.steps[1].op = FSMATRIX_OP_OPEN_W;
	c.steps[1].risky = 1;
	c.steps[3].op = FSMATRIX_OP_READ;
	rejects(&c, "I/O after a risky step");

	{   /* delete of a file with a write handle open */
		fsmatrix_cell d = { "d", FSMATRIX_KIND_FILE, FSMATRIX_M_SAME, 1, 0, 3, {
			ST(OPEN_W, A, 0, 0, 0, 0), ST(DELETE, B, N, 0, 1, 1), ST(CLOSE, A, 0, 0, 0, 0) } };
		rejects(&d, "write handle");
		d.steps[0].op = FSMATRIX_OP_OPEN_R;
		CHECK(fsmatrix_validate(&d) == NULL);
		d.steps[1].risky = 0;   /* delete of an open file not marked risky */
		rejects(&d, "risky flag");
		d.steps[1].risky = 1;
		d.steps[2].op = FSMATRIX_OP_READ;   /* a read after the allowed delete */
		rejects(&d, "I/O after a risky step");
	}
	{   /* rename twice */
		fsmatrix_cell d = { "d", FSMATRIX_KIND_FILE, FSMATRIX_M_SAME, 1, 0, 2, {
			ST(RENAME, B, N, 0, 0, 0), ST(RENAME, B, N, 0, 0, 0) } };
		rejects(&d, "renamed twice");
	}
	{   /* mutations from two sides */
		fsmatrix_cell d = { "d", FSMATRIX_KIND_DIR, FSMATRIX_M_ALL, 2, 0, 2, {
			ST(RENAME, B, N, 0, 0, 0), ST(DELETE, A, N, 1, 0, 0) } };
		rejects(&d, "two sides");
	}
	{   /* slot left open / used after close / reused */
		fsmatrix_cell d = { "d", FSMATRIX_KIND_FILE, FSMATRIX_M_SAME, 1, 0, 1, { ST(OPEN_R, A, 0, 0, 0, 0) } };
		rejects(&d, "left open");
		d.nsteps = 3;
		d.steps[1] = (fsmatrix_step)ST(CLOSE, A, 0, 0, 0, 0);
		d.steps[2] = (fsmatrix_step)ST(READ, A, 0, 0, 0, 0);
		rejects(&d, "not an open file");
	}
	{   /* growth past the ceiling */
		fsmatrix_cell d = { "d", FSMATRIX_KIND_FILE, FSMATRIX_M_SAME, 1, 0, 6, {
			ST(OPEN_W, A, 0, 0, 0, 0), ST(WRITE, A, 0, 0, 0, 0), ST(WRITE, A, 0, 0, 0, 0),
			ST(WRITE, A, 0, 0, 0, 0), ST(WRITE, A, 0, 0, 0, 0), ST(CLOSE, A, 0, 0, 0, 0) } };
		rejects(&d, "ceiling");
		d.nsteps = 4;
		d.steps[3] = (fsmatrix_step)ST(CLOSE, A, 0, 0, 0, 0);
		CHECK(fsmatrix_validate(&d) == NULL);
	}
	{   /* a probe flag that does not match the derived rule */
		fsmatrix_cell d = base_rw();
		d.steps[1].probe = 0;
		rejects(&d, "probe flag");
		d = base_rw();
		d.steps[5].probe = 1;   /* a close is never a measurement (review B1) */
		rejects(&d, "probe flag");
		d = base_rw();
		d.steps[3].probe = 1;   /* nor is a read through a handle that opened (review M1) */
		rejects(&d, "probe flag");
		d = base_rw();
		d.steps[0].probe = 1;   /* the first open has nobody to be refused by */
		rejects(&d, "probe flag");
	}
	{   /* field range */
		fsmatrix_cell d = base_rw();
		d.steps[0].slot = FSMATRIX_MAX_SLOTS;
		rejects(&d, "slot");
		d = base_rw();
		d.steps[0].file = 1;   /* nfiles = 1 */
		rejects(&d, "file");
		d = base_rw();
		d.steps[0].op = FSMATRIX_OP__COUNT;
		rejects(&d, "bad op");
		d = base_rw();
		d.id = "Bad,Id";
		rejects(&d, "id");
		d = base_rw();
		d.modes = 0;
		rejects(&d, "modes");
		d = base_rw();
		d.nsteps = 0;
		rejects(&d, "step count");
		d.nsteps = FSMATRIX_MAX_STEPS + 1;
		rejects(&d, "step count");
		CHECK(fsmatrix_validate(NULL) != NULL);
	}
}

/* ---- random cells: the checker never misbehaves, and whatever it accepts obeys the independent rule ---- */
static uint32_t g_rng = 0x2545F491u;
static uint32_t rnd(void) {
	g_rng ^= g_rng << 13;
	g_rng ^= g_rng >> 17;
	g_rng ^= g_rng << 5;
	return g_rng;
}

static void test_random_cells(void) {
	unsigned iter, accepted = 0;
	char why[96];
	for (iter = 0; iter < 400000u; iter++) {
		fsmatrix_cell c;
		unsigned i;
		memset(&c, 0, sizeof(c));
		c.id = "r";
		c.kind = (uint8_t)(rnd() % 2u);
		c.modes = FSMATRIX_M_SAME;
		c.nfiles = (uint8_t)(1u + rnd() % 3u);
		c.late_mask = (uint8_t)(rnd() % (1u << c.nfiles));
		c.nsteps = (uint8_t)(1u + rnd() % 8u);
		for (i = 0; i < c.nsteps; i++) {
			c.steps[i].op = (uint8_t)(1u + rnd() % (FSMATRIX_OP__COUNT - 1u));
			c.steps[i].side = (uint8_t)(rnd() % 2u);
			c.steps[i].slot = (uint8_t)(rnd() % 3u);
			c.steps[i].file = (uint8_t)(rnd() % 4u);
			if (rnd() % 2u) {
				c.steps[i].slot = N;
			}
			if (rnd() % 3u == 0) {
				c.steps[i].file = N;
			}
			c.steps[i].probe = (uint8_t)(rnd() % 2u);
			c.steps[i].risky = (uint8_t)(rnd() % 2u);
		}
		if (fsmatrix_validate(&c) == NULL) {
			accepted++;
			if (!independent_rule_holds(&c, why, sizeof(why))) {
				printf("checker accepted a cell that breaks the rule: %s\n", why);
				g_fail++;
			}
			g_checks++;
		}
	}
	printf("random cells accepted by the checker: %u\n", accepted);
}

/* ---- names, expected state, verdicts ---- */
static void test_names_and_state(void) {
	char b[16];
	CHECK(fsmatrix_file_name(b, sizeof(b), 7, 1, 0, 0) == 6 && strcmp(b, "c07m1a") == 0);
	CHECK(fsmatrix_file_name(b, sizeof(b), 13, 2, 2, 1) == 7 && strcmp(b, "c13m2cr") == 0);
	CHECK(fsmatrix_file_name(b, 6, 7, 1, 0, 0) == 0 && b[0] == '\0');
	CHECK(fsmatrix_file_name(b, 7, 7, 1, 0, 1) == 0);
	CHECK(fsmatrix_file_name(b, sizeof(b), 100, 0, 0, 0) == 0);
	CHECK(fsmatrix_file_name(b, sizeof(b), 0, 3, 0, 0) == 0);
	CHECK(fsmatrix_file_name(b, sizeof(b), 0, 0, 4, 0) == 0);
	CHECK(fsmatrix_file_name(NULL, 8, 0, 0, 0, 0) == 0);
	{   /* uniqueness over the whole table, without a big array: compare pairwise by recomputing */
		size_t i1, i2;
		unsigned m1, m2, f1, f2;
		int dup = 0;
		for (i1 = 0; i1 < fsmatrix_cell_count(); i1++) {
			for (m1 = 0; m1 < 3; m1++) {
				for (f1 = 0; f1 < 4; f1++) {
					char x[12], y[12];
					(void)fsmatrix_file_name(x, sizeof(x), (unsigned)i1, m1, f1, 0);
					for (i2 = 0; i2 < fsmatrix_cell_count(); i2++) {
						for (m2 = 0; m2 < 3; m2++) {
							for (f2 = 0; f2 < 4; f2++) {
								(void)fsmatrix_file_name(y, sizeof(y), (unsigned)i2, m2, f2, 0);
								if (strcmp(x, y) == 0 && (i1 != i2 || m1 != m2 || f1 != f2)) {
									dup = 1;
								}
							}
						}
					}
				}
			}
		}
		CHECK(!dup);
	}
	{   /* expected state after the steps that succeeded */
		fsmatrix_expect e;
		const fsmatrix_cell *c = NULL;
		size_t i;
		for (i = 0; i < fsmatrix_cell_count(); i++) {
			if (strcmp(fsmatrix_cell_at(i)->id, "d_create_while_list") == 0) {
				c = fsmatrix_cell_at(i);
			}
		}
		fsmatrix_expect_init(&e, c);
		CHECK(e.exists[0] && e.exists[1] && !e.exists[2] && e.size[0] == 16 && e.size[2] == 0);
		fsmatrix_expect_apply(&e, &c->steps[2]);   /* CREATE c */
		CHECK(e.exists[2] && e.size[2] == 0);
		for (i = 0; i < fsmatrix_cell_count(); i++) {
			if (strcmp(fsmatrix_cell_at(i)->id, "f_rw_while") == 0) {
				c = fsmatrix_cell_at(i);
			}
		}
		fsmatrix_expect_init(&e, c);
		fsmatrix_expect_apply(&e, &c->steps[2]);   /* WRITE */
		CHECK(e.size[0] == 32);
		for (i = 0; i < fsmatrix_cell_count(); i++) {
			if (strcmp(fsmatrix_cell_at(i)->id, "f_ren_open_ro") == 0) {
				c = fsmatrix_cell_at(i);
			}
		}
		fsmatrix_expect_init(&e, c);
		fsmatrix_expect_apply(&e, &c->steps[2]);   /* RENAME */
		CHECK(e.exists[0] && e.renamed[0] && e.size[0] == 16);
		for (i = 0; i < fsmatrix_cell_count(); i++) {
			if (strcmp(fsmatrix_cell_at(i)->id, "f_del_open_ro") == 0) {
				c = fsmatrix_cell_at(i);
			}
		}
		fsmatrix_expect_init(&e, c);
		fsmatrix_expect_apply(&e, &c->steps[2]);   /* DELETE */
		CHECK(!e.exists[0]);
		fsmatrix_expect_init(&e, NULL);
		CHECK(!e.exists[0] && e.size[0] == 0);
	}
	{   /* verdicts: only the refusable open of a probe counts; a failed read is never a refusal */
		const fsmatrix_cell *c = NULL;
		uint8_t r[FSMATRIX_MAX_STEPS];
		size_t i;
		for (i = 0; i < fsmatrix_cell_count(); i++) {
			if (strcmp(fsmatrix_cell_at(i)->id, "f_rr") == 0) {
				c = fsmatrix_cell_at(i);
			}
		}
		memset(r, FSMATRIX_RES_NOT_EXECUTED, sizeof(r));
		CHECK_STR(fsmatrix_verdict(c, r), "none");
		r[1] = FSMATRIX_RES_OK;
		CHECK_STR(fsmatrix_verdict(c, r), "allowed");
		r[3] = FSMATRIX_RES_FAIL;   /* READ B: not a probe */
		CHECK_STR(fsmatrix_verdict(c, r), "allowed");
		r[1] = FSMATRIX_RES_FAIL;
		CHECK_STR(fsmatrix_verdict(c, r), "refused");
		memset(r, FSMATRIX_RES_FAIL, sizeof(r));
		r[1] = FSMATRIX_RES_NOT_EXECUTED;
		CHECK_STR(fsmatrix_verdict(c, r), "none");   /* a non-probe failure is not a verdict */
		CHECK_STR(fsmatrix_verdict(NULL, r), "none");
	}
	CHECK_STR(fsmatrix_result_name(FSMATRIX_PASS), "pass");
	CHECK_STR(fsmatrix_result_name(FSMATRIX_STOP_DIR_REFUSED), "stop_dir_refused");
	CHECK_STR(fsmatrix_result_name(FSMATRIX_STOP_CSV), "stop_csv");
	CHECK_STR(fsmatrix_result_name(99), "?");
}

/* ---- CSV ---- */
static void test_csv(void) {
	char b[96];
	fsmatrix_row r = { "f_rw_while", FSMATRIX_MODE_SESSION2, 1, "open_r", 0xC8804478u, 0, "fail" };
	CHECK_STR(FSMATRIX_CSV_HEADER, "cell,mode,step,op,rc,val,outcome\n");
	CHECK(fsmatrix_csv_row(b, sizeof(b), &r) > 0);
	CHECK_STR(b, "f_rw_while,session2,1,open_r,0xc8804478,0,fail\n");
	r.step = -1;
	r.op = "sum";
	r.rc = 0;
	r.val = 4294967295u;
	r.outcome = "refused";
	CHECK(fsmatrix_csv_row(b, sizeof(b), &r) > 0);
	CHECK_STR(b, "f_rw_while,session2,-1,sum,0x00000000,4294967295,refused\n");
	r.step = -2;
	r.val = 0;
	CHECK(fsmatrix_csv_row(b, sizeof(b), &r) > 0);
	CHECK(strstr(b, ",-2,") != NULL);
	r.step = 0;
	CHECK(fsmatrix_csv_row(b, sizeof(b), &r) > 0 && strstr(b, ",0,sum,") != NULL);
	{   /* injection and truncation */
		const char *bad[] = { "a,b", "a\nb", "a\"b", "A", "a b", "", "a;b", "a\r" };
		unsigned i;
		for (i = 0; i < sizeof(bad) / sizeof(bad[0]); i++) {
			fsmatrix_row x = { bad[i], 0, 0, "read", 0, 0, "ok" };
			CHECK(fsmatrix_csv_row(b, sizeof(b), &x) == 0 && b[0] == '\0');
			x.cell = "c";
			x.op = bad[i];
			CHECK(fsmatrix_csv_row(b, sizeof(b), &x) == 0);
			x.op = "read";
			x.outcome = bad[i];
			CHECK(fsmatrix_csv_row(b, sizeof(b), &x) == 0);
		}
		{
			fsmatrix_row x = { "c", 0, 0, "read", 0, 0, "ok" };
			size_t full = fsmatrix_csv_row(b, sizeof(b), &x), cap;
			CHECK(full > 0);
			for (cap = 1; cap <= full; cap++) {
				CHECK(fsmatrix_csv_row(b, cap, &x) == 0 && b[0] == '\0');
			}
			CHECK(fsmatrix_csv_row(b, full + 1, &x) == full);
			x.mode = 9;
			CHECK(fsmatrix_csv_row(b, sizeof(b), &x) == 0);
			CHECK(fsmatrix_csv_row(b, sizeof(b), NULL) == 0);
			CHECK(fsmatrix_csv_row(NULL, 4, &x) == 0);
			CHECK(fsmatrix_csv_row(b, 0, &x) == 0);
		}
	}
	{   /* every op and mode name is a legal CSV token; every real cell id is too */
		unsigned i;
		for (i = 0; i < FSMATRIX_OP__COUNT; i++) {
			fsmatrix_row x = { "c", 0, 0, fsmatrix_op_name(i), 0, 0, "ok" };
			CHECK(fsmatrix_csv_row(b, sizeof(b), &x) > 0);
		}
		for (i = 0; i < FSMATRIX_MODE__COUNT; i++) {
			fsmatrix_row x = { "c", i, 0, "read", 0, 0, "ok" };
			CHECK(fsmatrix_csv_row(b, sizeof(b), &x) > 0);
		}
		for (i = 0; i < fsmatrix_cell_count(); i++) {
			fsmatrix_row x = { fsmatrix_cell_at(i)->id, 0, 0, "read", 0, 0, "ok" };
			CHECK(fsmatrix_csv_row(b, sizeof(b), &x) > 0);
		}
		CHECK_STR(fsmatrix_op_name(999), "?");
		CHECK_STR(fsmatrix_mode_name(999), "?");
		for (i = 0; i < fsmatrix_cell_count(); i++) {
			fsmatrix_row x = { "matrix", 0, -1, "end", 0, 0, fsmatrix_result_name(FSMATRIX_STOP_DIR_REFUSED) };
			CHECK(fsmatrix_csv_row(b, sizeof(b), &x) > 0);
		}
	}
}

/* ---- known contents (review M2) ---- */
static void test_contents(void) {
	uint8_t pat[FSMATRIX_BASE_BYTES], other[FSMATRIX_BASE_BYTES], got[64];
	fsmatrix_expect e;
	const fsmatrix_cell *c = fsmatrix_cell_at(0);   /* f_rw_while: one file, set up */
	size_t i;
	fsmatrix_pattern(pat, 7, 1, 0);
	CHECK(memcmp(pat, "c07m1a-fsmatrix-", 16) == 0);
	fsmatrix_pattern(other, 7, 1, 1);
	CHECK(memcmp(pat, other, 16) != 0);   /* a neighbour's bytes in place of this file's are caught */
	fsmatrix_pattern(other, 8, 1, 0);
	CHECK(memcmp(pat, other, 16) != 0);
	fsmatrix_pattern(other, 7, 2, 0);
	CHECK(memcmp(pat, other, 16) != 0);
	fsmatrix_expect_init(&e, c);
	fsmatrix_pattern(pat, 0, 0, 0);
	memcpy(got, pat, 16);
	CHECK(fsmatrix_expect_check(&e, 0, 0, 0, got, 16) == -1);
	got[9] ^= 1;
	CHECK(fsmatrix_expect_check(&e, 0, 0, 0, got, 16) == 9);
	got[9] ^= 1;
	CHECK(fsmatrix_expect_check(&e, 0, 0, 0, got, 15) == 15);   /* short */
	CHECK(fsmatrix_expect_check(&e, 0, 0, 0, got, 17) == 16);   /* long */
	fsmatrix_expect_apply(&e, &c->steps[2]);   /* one WRITE */
	for (i = 16; i < 32; i++) {
		got[i] = (uint8_t)FSMATRIX_WRITE_BYTE;
	}
	CHECK(fsmatrix_expect_check(&e, 0, 0, 0, got, 32) == -1);
	got[31] = 0;
	CHECK(fsmatrix_expect_check(&e, 0, 0, 0, got, 32) == 31);
	CHECK(fsmatrix_expect_check(NULL, 0, 0, 0, got, 32) == 0);
	{   /* a late file has no pattern: size 0, and a created file stays empty until written */
		const fsmatrix_cell *d = NULL;
		size_t k;
		for (k = 0; k < fsmatrix_cell_count(); k++) {
			if (strcmp(fsmatrix_cell_at(k)->id, "d_create_while_list") == 0) {
				d = fsmatrix_cell_at(k);
			}
		}
		fsmatrix_expect_init(&e, d);
		CHECK(!e.patterned[2] && e.size[2] == 0 && e.patterned[0]);
		fsmatrix_expect_apply(&e, &d->steps[2]);   /* CREATE c */
		CHECK(!e.patterned[2] && e.size[2] == 0);
		CHECK(fsmatrix_expect_check(&e, 0, 0, 2, got, 0) == -1);
	}
}

/* ---- the engine against a fake file system ---- */
#define MAXLOG 8192
typedef struct {
	const char *cell;   /* cell id, NULL = any */
	int mode;           /* -1 = any */
	int step;           /* >= 0 a step; -2 verify / final; -10 mode_open; -20 make_file (outcome unused) */
	int result;         /* FSMATRIX_STEP_* for steps; ignored for verify */
	uint32_t rc, rc2;
	const char *outcome;   /* verify: the outcome word */
	int final_only;        /* verify: only in the final pass */
	int file;              /* verify / make_file: the file index, -1 any */
} inj_t;

typedef struct {
	char kind;
	unsigned a, b;
} call_t;

typedef struct {
	const inj_t *inj;
	unsigned ninj;
	call_t log[MAXLOG];
	unsigned nlog;
	char *csv;
	size_t csvlen, csvcap;
	int csv_fail;          /* csv_append returns an error */
	int slot_open[FSMATRIX_MAX_SLOTS];
	unsigned handles;
	unsigned cur_cell, cur_mode;
	int in_final;
	unsigned violations;   /* a csv_append while a handle was open */
	unsigned flushes;
	unsigned progress_calls, mode_opens;
	int risky_seen, io_after_risky;   /* steps after a risky step that are not closes */
} fake_t;

static void flog(fake_t *f, char kind, unsigned a, unsigned b) {
	if (f->nlog < MAXLOG) {
		f->log[f->nlog].kind = kind;
		f->log[f->nlog].a = a;
		f->log[f->nlog].b = b;
		f->nlog++;
	}
}

static const inj_t *find_inj(const fake_t *f, unsigned cell_no, unsigned mode, int step, int file) {
	unsigned i;
	const char *id = fsmatrix_cell_at(cell_no) ? fsmatrix_cell_at(cell_no)->id : "";
	for (i = 0; i < f->ninj; i++) {
		const inj_t *j = &f->inj[i];
		if (j->step != step || (j->cell != NULL && strcmp(j->cell, id) != 0) || (j->mode >= 0 && (unsigned)j->mode != mode)) {
			continue;
		}
		if ((step == -2 || step == -20) && j->file >= 0 && j->file != file) {
			continue;
		}
		return j;
	}
	return NULL;
}

static int f_mode_open(void *ctx, unsigned mode, uint32_t *rc) {
	fake_t *f = ctx;
	const inj_t *j;
	f->mode_opens++;
	f->in_final = f->mode_opens > f->progress_calls;   /* the final pass is the one mode_open no progress call announced */
	j = find_inj(f, f->in_final ? 99u : f->cur_cell, mode, -10, -1);
	if (j != NULL && (j->final_only != 0) != f->in_final) {
		j = NULL;
	}
	flog(f, 'M', mode, 0);
	*rc = 0;
	if (j != NULL) {
		*rc = j->rc;
		return 1;
	}
	return 0;
}
static void f_mode_close(void *ctx) {
	flog((fake_t *)ctx, 'm', 0, 0);
}
static void f_clean_names(void *ctx, unsigned cell_no, unsigned mode, unsigned nfiles) {
	fake_t *f = ctx;
	(void)mode;
	(void)nfiles;
	f->risky_seen = 0;
	flog(f, 'n', cell_no, 0);
}
static int f_make_file(void *ctx, unsigned cell_no, unsigned mode, unsigned file, uint32_t *rc, uint32_t *rc2) {
	fake_t *f = ctx;
	const inj_t *j = find_inj(f, cell_no, mode, -20, (int)file);
	flog(f, 'k', cell_no, file);
	*rc = *rc2 = 0;
	if (j != NULL) {
		*rc = j->rc;
		*rc2 = j->rc2;
		return j->result;
	}
	return FSMATRIX_STEP_OK;
}
static int f_step(void *ctx, const fsmatrix_step *s, unsigned cell_no, unsigned mode, const fsmatrix_expect *e,
	uint32_t *rc, uint32_t *val, uint32_t *rc2) {
	fake_t *f = ctx;
	const fsmatrix_cell *c = fsmatrix_cell_at(cell_no);
	int idx = (int)(s - c->steps);
	const inj_t *j = find_inj(f, cell_no, mode, idx, -1);
	int is_close = s->op == FSMATRIX_OP_CLOSE || s->op == FSMATRIX_OP_DIR_CLOSE;
	flog(f, 's', cell_no, (unsigned)idx);
	*rc = *rc2 = *val = 0;
	if (f->risky_seen && !is_close) {
		f->io_after_risky++;
	}
	if (s->risky) {
		f->risky_seen = 1;
	}
	if (s->slot < FSMATRIX_MAX_SLOTS && !(s->op == FSMATRIX_OP_OPEN_R || s->op == FSMATRIX_OP_OPEN_W || s->op == FSMATRIX_OP_DIR_OPEN) &&
		!f->slot_open[s->slot]) {
		return FSMATRIX_STEP_SKIPPED;
	}
	if (j != NULL) {
		*rc = j->rc;
		*rc2 = j->rc2;
		if (j->result != FSMATRIX_STEP_OK) {
			if (is_close) {
				f->slot_open[s->slot] = 0;   /* the executor dropped the handle */
				f->handles--;
			}
			return j->result;
		}
	}
	switch (s->op) {
	case FSMATRIX_OP_OPEN_R:
	case FSMATRIX_OP_OPEN_W:
	case FSMATRIX_OP_DIR_OPEN:
		f->slot_open[s->slot] = 1;
		f->handles++;
		break;
	case FSMATRIX_OP_CLOSE:
	case FSMATRIX_OP_DIR_CLOSE:
		f->slot_open[s->slot] = 0;
		f->handles--;
		break;
	case FSMATRIX_OP_READ:
		*val = e->size[s->file];
		break;
	case FSMATRIX_OP_WRITE:
		*val = FSMATRIX_APPEND_BYTES;
		break;
	case FSMATRIX_OP_DIR_READ1:
		*val = 1;
		break;
	case FSMATRIX_OP_DIR_DRAIN:
		*val = 3;
		break;
	case FSMATRIX_OP_STAT_FOLDER:
		*rc = 0xdead0003u;   /* the folder refuses to open as a file, as it should */
		break;
	case FSMATRIX_OP_STAT_MISSING:
		*rc = 0xdead0003u;
		*rc2 = 0xdead0003u;
		break;
	default:
		break;
	}
	if (j != NULL && j->result == FSMATRIX_STEP_OK) {
		*rc = j->rc;
	}
	return FSMATRIX_STEP_OK;
}
static int f_close_slot(void *ctx, unsigned slot, uint32_t *rc, uint32_t *rc2) {
	fake_t *f = ctx;
	const inj_t *j = find_inj(f, f->cur_cell, f->cur_mode, 100 + (int)slot, -1);   /* a close after a stop */
	flog(f, 'c', slot, 0);
	*rc = *rc2 = 0;
	f->slot_open[slot] = 0;
	f->handles--;
	if (j != NULL) {
		*rc = j->rc;
		*rc2 = j->rc2;
		return FSMATRIX_STEP_CLOSE_FAILED;
	}
	return FSMATRIX_STEP_OK;
}
static const char *f_verify(void *ctx, unsigned cell_no, unsigned mode, const fsmatrix_expect *e, unsigned file,
	uint32_t *rc, uint32_t *val, uint32_t *rc2) {
	fake_t *f = ctx;
	const inj_t *j = find_inj(f, cell_no, mode, -2, (int)file);
	flog(f, 'v', cell_no, file);
	*rc = *rc2 = 0;
	*val = e->exists[file] ? e->size[file] : 0u;
	if (j != NULL && (!j->final_only || f->in_final)) {
		*rc = j->rc;
		*rc2 = j->rc2;
		return j->outcome;
	}
	return FSMATRIX_V_OK;
}
static void f_remove_file(void *ctx, unsigned cell_no, unsigned mode, unsigned file) {
	(void)mode;
	flog((fake_t *)ctx, 'r', cell_no, file);
}
static int f_csv_append(void *ctx, const char *text, size_t len) {
	fake_t *f = ctx;
	flog(f, 'f', (unsigned)len, 0);
	f->flushes++;
	if (f->handles > 0) {
		f->violations++;
	}
	if (f->csv_fail) {
		return -1;
	}
	if (f->csvlen + len + 1 > f->csvcap) {
		f->csvcap = (f->csvlen + len + 1) * 2;
		f->csv = realloc(f->csv, f->csvcap);
	}
	memcpy(f->csv + f->csvlen, text, len);
	f->csvlen += len;
	f->csv[f->csvlen] = '\0';
	return 0;
}
static void f_progress(void *ctx, const char *cell, unsigned mode, unsigned done, unsigned total) {
	fake_t *f = ctx;
	size_t i;
	(void)done;
	(void)total;
	f->progress_calls++;
	for (i = 0; i < fsmatrix_cell_count(); i++) {
		if (strcmp(fsmatrix_cell_at(i)->id, cell) == 0) {
			f->cur_cell = (unsigned)i;
		}
	}
	f->cur_mode = mode;
}

static fsmatrix_io fake_io(fake_t *f) {
	fsmatrix_io io;
	memset(&io, 0, sizeof(io));
	io.ctx = f;
	io.mode_open = f_mode_open;
	io.mode_close = f_mode_close;
	io.clean_names = f_clean_names;
	io.make_file = f_make_file;
	io.step = f_step;
	io.close_slot = f_close_slot;
	io.verify = f_verify;
	io.remove_file = f_remove_file;
	io.csv_append = f_csv_append;
	io.progress = f_progress;
	return io;
}

static fake_t g_fake;
static fsmatrix_work g_work;

static unsigned run_with(const inj_t *inj, unsigned n) {
	fsmatrix_io io;
	free(g_fake.csv);
	memset(&g_fake, 0, sizeof(g_fake));
	g_fake.inj = inj;
	g_fake.ninj = n;
	io = fake_io(&g_fake);
	return fsmatrix_run(&io, &g_work);
}

static unsigned count_kind(char kind) {
	unsigned i, n = 0;
	for (i = 0; i < g_fake.nlog; i++) {
		n += g_fake.log[i].kind == kind;
	}
	return n;
}

static int last_step_index(void) {
	int i;
	for (i = (int)g_fake.nlog - 1; i >= 0; i--) {
		if (g_fake.log[i].kind == 's') {
			return i;
		}
	}
	return -1;
}

static int csv_has(const char *line) {
	return g_fake.csv != NULL && strstr(g_fake.csv, line) != NULL;
}

/* "<cell>,<mode>,<step>,<op>,<rc>,<val>,<outcome>\n" built from parts */
static int csv_has_row(const char *cell, unsigned mode, int step, const char *op, uint32_t rc, uint32_t val, const char *outcome) {
	char line[160];
	snprintf(line, sizeof(line), "%s,%s,%d,%s,0x%08x,%u,%s\n", cell, fsmatrix_mode_name(mode), step, op, (unsigned)rc, (unsigned)val, outcome);
	return csv_has(line);
}

static int csv_ends_with(const char *tail) {
	size_t n = strlen(tail);
	return g_fake.csvlen >= n && strcmp(g_fake.csv + g_fake.csvlen - n, tail) == 0;
}

/* The last line starts with `head` and (when tail is not empty) ends with `tail`. */
static int csv_last_line_is(const char *head, const char *tail) {
	const char *end = g_fake.csv + g_fake.csvlen, *start = end;
	size_t tl = strlen(tail);
	if (g_fake.csvlen < 2) {
		return 0;
	}
	start--;   /* the final newline */
	while (start > g_fake.csv && start[-1] != '\n') {
		start--;
	}
	return strncmp(start, head, strlen(head)) == 0 && (tl == 0 || ((size_t)(end - start) >= tl && strcmp(end - tl, tail) == 0));
}

static unsigned csv_count(const char *needle) {
	unsigned n = 0;
	const char *p = g_fake.csv;
	while (p != NULL && (p = strstr(p, needle)) != NULL) {
		n++;
		p += strlen(needle);
	}
	return n;
}

/* Every cell that began has one sum row; no run writes more rows than the buffer bound; the file ends with the end row. */
static void check_csv_shape(int expect_end) {
	const char *p = g_fake.csv;
	unsigned in_run = 0, rows = 0, maxrows = 0;
	char begin_cell[40] = "";
	CHECK(g_fake.csv != NULL);
	if (g_fake.csv == NULL) {
		return;
	}
	while (*p != '\0') {
		const char *eol = strchr(p, '\n');
		size_t len = eol ? (size_t)(eol - p) : strlen(p);
		char line[200];
		const char *c2, *c3, *c4;
		CHECK(eol != NULL && len < sizeof(line));
		memcpy(line, p, len);
		line[len] = '\0';
		CHECK(line[0] != '\0' && strchr(line, ' ') == NULL && strchr(line, '"') == NULL);
		c2 = strchr(line, ',');
		c3 = c2 ? strchr(c2 + 1, ',') : NULL;
		c4 = c3 ? strchr(c3 + 1, ',') : NULL;
		CHECK(c2 && c3 && c4);
		if (strstr(line, ",-1,begin,") != NULL && strncmp(line, "matrix,", 7) != 0) {
			CHECK(!in_run);   /* the previous run closed with a sum row */
			in_run = 1;
			rows = 0;
			memcpy(begin_cell, line, (size_t)(c2 - line));
			begin_cell[c2 - line] = '\0';
		}
		if (in_run) {
			rows++;
			if (rows > maxrows) {
				maxrows = rows;
			}
		}
		if (strstr(line, ",-1,sum,") != NULL) {
			CHECK(in_run && strncmp(line, begin_cell, strlen(begin_cell)) == 0);
			in_run = 0;
		}
		p = eol ? eol + 1 : p + len;
	}
	CHECK(!in_run);
	CHECK(maxrows <= FSMATRIX_RUN_ROWS_MAX);
	if (expect_end) {
		CHECK(csv_count(",-1,end,") == 1 && csv_count("matrix,same,-1,begin,") == 1);
		CHECK(csv_last_line_is("matrix,same,-1,end,", ""));
	}
	CHECK(g_fake.violations == 0);   /* no csv_append while a handle was open (review m2) */
}

static unsigned total_files_of_passed(void) {
	unsigned i, n = 0;
	for (i = 0; i < g_work.npassed; i++) {
		n += fsmatrix_cell_at(g_work.passed[i].cell_no)->nfiles;
	}
	return n;
}

static void test_engine_clean(void) {
	unsigned r = run_with(NULL, 0);
	unsigned maxrows_bound = 1u + 1u + FSMATRIX_MAX_STEPS + 1u + 2u * FSMATRIX_MAX_SLOTS + FSMATRIX_MAX_FILES + 1u;
	CHECK(r == FSMATRIX_PASS && g_work.result == FSMATRIX_PASS && g_work.npassed == 30 && g_work.where[0] == '\0');
	CHECK(g_fake.progress_calls == 30 && g_fake.handles == 0 && g_fake.io_after_risky == 0);
	CHECK(count_kind('r') == total_files_of_passed());
	CHECK(count_kind('M') == 31 && count_kind('m') == 31);   /* 30 runs + the final pass */
	CHECK(csv_ends_with("matrix,same,-1,end,0x00000000,30,pass\n"));
	CHECK(csv_has("matrix,same,-1,begin,0x00000000,30,armed\n"));
	CHECK(csv_count(",-1,begin,0x00000000,0,start\n") == 30 && csv_count(",-1,sum,") == 30);
	check_csv_shape(1);
	CHECK(FSMATRIX_RUN_ROWS_MAX >= maxrows_bound);   /* the static bound covers the worst run the engine can write */
	/* the stat rows carry both codes */
	CHECK(csv_has_row("d_stat_while_list", 0, 2, "stat_folder", 0xdead0003u, 0, "ok"));
	CHECK(csv_has_row("d_stat_while_list", 0, 2, "stat_dir", 0, 0, "ok"));
	CHECK(csv_has_row("d_stat_while_list", 0, 3, "stat_missing", 0xdead0003u, 0, "ok"));
	CHECK(csv_has_row("d_stat_while_list", 0, 3, "stat_dir", 0xdead0003u, 0, "fail"));
	CHECK(csv_has_row("f_rw_while", 1, 1, "open_r", 0, 0, "ok"));
	CHECK(csv_has_row("f_rw_while", 2, -1, "sum", 0, 0, "allowed"));
	CHECK(csv_has_row("f_rw_while", 2, -2, "verify", 0, 32, "ok"));
	CHECK(csv_has_row("f_rw_while", 2, -2, "final", 0, 32, "ok"));
}

/* The slots open just before step `si` of `c`, in the order they were opened (all earlier steps succeeded). */
static unsigned slots_open_before(const fsmatrix_cell *c, unsigned si, unsigned out[FSMATRIX_MAX_SLOTS]) {
	unsigned i, k, n = 0;
	for (i = 0; i < si; i++) {
		const fsmatrix_step *s = &c->steps[i];
		if (s->op == FSMATRIX_OP_OPEN_R || s->op == FSMATRIX_OP_OPEN_W || s->op == FSMATRIX_OP_DIR_OPEN) {
			out[n++] = s->slot;
		} else if (s->op == FSMATRIX_OP_CLOSE || s->op == FSMATRIX_OP_DIR_CLOSE) {
			for (k = 0; k < n; k++) {
				if (out[k] == s->slot) {
					memmove(&out[k], &out[k + 1], (n - k - 1) * sizeof(out[0]));
					n--;
					break;
				}
			}
		}
	}
	return n;
}

/* After the failing step: only closes (newest first, the failed slot excluded) and the end-of-cell flush; nothing touched
 * a cell file again. `fail_slot` = the slot whose handle the failing step dropped, or FSMATRIX_NONE. */
static void check_stopped_after(const fsmatrix_cell *c, unsigned si, unsigned fail_slot, int mode_closed) {
	int li = last_step_index();
	unsigned open[FSMATRIX_MAX_SLOTS], n = slots_open_before(c, si, open), k, j = 0, expect[FSMATRIX_MAX_SLOTS], ne = 0;
	unsigned i;
	for (k = n; k-- > 0;) {
		if (open[k] != fail_slot) {
			expect[ne++] = open[k];
		}
	}
	CHECK(li >= 0);
	for (i = (unsigned)li + 1; i < g_fake.nlog; i++) {
		char kind = g_fake.log[i].kind;
		CHECK(kind == 'c' || kind == 'f' || (kind == 'm' && mode_closed));
		if (kind == 'c') {
			CHECK(j < ne && g_fake.log[i].a == expect[j]);
			j++;
		}
	}
	CHECK(j == ne);
	CHECK(count_kind('r') == 0);
}

static void test_failed_close_is_a_hard_stop(void) {
	size_t ci;
	unsigned runs = 0;
	for (ci = 0; ci < fsmatrix_cell_count(); ci++) {
		const fsmatrix_cell *c = fsmatrix_cell_at(ci);
		unsigned si, mode;
		for (si = 0; si < c->nsteps; si++) {
			if (c->steps[si].op != FSMATRIX_OP_CLOSE && c->steps[si].op != FSMATRIX_OP_DIR_CLOSE) {
				continue;
			}
			for (mode = 0; mode < FSMATRIX_MODE__COUNT; mode++) {
				inj_t inj;
				unsigned r, kcount;
				if (!((c->modes >> mode) & 1u)) {
					continue;
				}
				memset(&inj, 0, sizeof(inj));
				inj.cell = c->id;
				inj.mode = (int)mode;
				inj.step = (int)si;
				inj.result = FSMATRIX_STEP_CLOSE_FAILED;
				inj.rc = 0xc0de0001u;
				inj.rc2 = 0xc0de0002u;
				r = run_with(&inj, 1);
				runs++;
				CHECK(r == FSMATRIX_STOP_CLOSE && g_work.result == FSMATRIX_STOP_CLOSE && strcmp(g_work.where, c->id) == 0);
				CHECK(csv_has_row(c->id, mode, (int)si, fsmatrix_op_name(c->steps[si].op), 0xc0de0001u, 0, "close_failed"));
				CHECK(csv_has_row(c->id, mode, (int)si, "svc_close", 0xc0de0002u, 0, "fail"));
				CHECK(csv_has_row(c->id, mode, -1, "sum", 0, 0, "stop_close"));
				CHECK(csv_last_line_is("matrix,same,-1,end,0x00000000,", ",stop_close\n"));
				/* nothing but closes after it: no verify, no clean-up, no later cell, no mode_close, no final pass */
				check_stopped_after(c, si, c->steps[si].slot, 0);
				CHECK(count_kind('M') == count_kind('m') + 1);   /* the failing cell's mode was never closed */
				kcount = count_kind('n');
				CHECK(kcount >= 1);
				check_csv_shape(1);
			}
		}
	}
	CHECK(runs > 20);
}

static void test_failed_close_after_an_unexpected_stop_keeps_closing(void) {
	/* f_rr step 2 (READ A) fails with both slots open; the newest (slot 1) fails to close: slot 0 is still closed */
	inj_t inj[2];
	unsigned r, i;
	int saw1 = 0, saw0 = 0;
	memset(inj, 0, sizeof(inj));
	inj[0].cell = "f_rr"; inj[0].mode = 0; inj[0].step = 2; inj[0].result = FSMATRIX_STEP_FAILED; inj[0].rc = 0xdead0100u;
	inj[1].cell = "f_rr"; inj[1].mode = 0; inj[1].step = 101; inj[1].result = FSMATRIX_STEP_CLOSE_FAILED; inj[1].rc = 0xc0de0003u; inj[1].rc2 = 0xc0de0004u;
	r = run_with(inj, 2);
	CHECK(r == FSMATRIX_STOP_CLOSE);
	for (i = 0; i < g_fake.nlog; i++) {
		if (g_fake.log[i].kind == 'c') {
			if (g_fake.log[i].a == 1) {
				saw1 = 1;
				CHECK(!saw0);   /* newest first */
			} else if (g_fake.log[i].a == 0) {
				saw0 = 1;
			}
		}
	}
	CHECK(saw0 && saw1);
	CHECK(csv_has_row("f_rr", 0, -3, "close", 0xc0de0003u, 0, "close_failed"));
	CHECK(csv_has_row("f_rr", 0, -3, "svc_close", 0xc0de0004u, 0, "fail"));
	CHECK(csv_has_row("f_rr", 0, -3, "close", 0, 0, "ok"));
	CHECK(count_kind('r') == 0 && count_kind('m') + 1 == count_kind('M'));
	check_csv_shape(1);
}

static void test_a_belt_and_braces_close(void) {
	/* an executor that reports an ordinary FAILED for a close is still a hard stop, whatever the probe flag says */
	inj_t inj;
	memset(&inj, 0, sizeof(inj));
	inj.cell = "f_rw_while"; inj.mode = 0; inj.step = 5; inj.result = FSMATRIX_STEP_FAILED; inj.rc = 0xdead0101u;
	CHECK(run_with(&inj, 1) == FSMATRIX_STOP_CLOSE);
	CHECK(count_kind('r') == 0);
	memset(&inj, 0, sizeof(inj));
	inj.cell = "f_rw_while"; inj.mode = 0; inj.step = 4; inj.result = FSMATRIX_STEP_FAILED; inj.rc = 0xdead0101u;   /* CLOSE B */
	CHECK(run_with(&inj, 1) == FSMATRIX_STOP_CLOSE);
	/* slot A (the writer) is still closed afterwards */
	{
		int li = last_step_index();
		CHECK(li >= 0 && g_fake.log[li + 1].kind == 'c' && g_fake.log[li + 1].a == 0);
	}
}

static void test_setup_and_verify_close_failures(void) {
	inj_t inj;
	unsigned r;
	memset(&inj, 0, sizeof(inj));
	inj.cell = "f_rr"; inj.mode = 0; inj.step = -20; inj.file = 0; inj.result = FSMATRIX_STEP_CLOSE_FAILED; inj.rc = 0xc0de0005u; inj.rc2 = 0;
	r = run_with(&inj, 1);
	CHECK(r == FSMATRIX_STOP_CLOSE && csv_has_row("f_rr", 0, -1, "setup", 0xc0de0005u, 0, "close_failed"));
	CHECK(csv_has_row("f_rr", 0, -1, "svc_close", 0, 0, "ok"));
	CHECK(count_kind('r') == 0 && count_kind('m') + 1 == count_kind('M'));
	memset(&inj, 0, sizeof(inj));
	inj.cell = "f_rr"; inj.mode = 0; inj.step = -20; inj.file = 0; inj.result = FSMATRIX_STEP_FAILED; inj.rc = 0xdead0102u;
	r = run_with(&inj, 1);
	CHECK(r == FSMATRIX_STOP_UNEXPECTED && csv_has_row("f_rr", 0, -1, "setup", 0xdead0102u, 0, "create_failed"));
	CHECK(count_kind('r') == 0 && g_fake.handles == 0);
	memset(&inj, 0, sizeof(inj));
	inj.cell = "f_rr"; inj.mode = 0; inj.step = -2; inj.file = 0; inj.outcome = FSMATRIX_V_CLOSE_FAILED; inj.rc = 0xc0de0006u; inj.rc2 = 0xc0de0007u;
	r = run_with(&inj, 1);
	CHECK(r == FSMATRIX_STOP_CLOSE && csv_has_row("f_rr", 0, -2, "verify", 0xc0de0006u, 16, "close_failed"));
	CHECK(csv_has_row("f_rr", 0, -2, "svc_close", 0xc0de0007u, 0, "fail"));
	CHECK(count_kind('r') == 0 && count_kind('m') + 1 == count_kind('M'));
	/* in the final pass */
	memset(&inj, 0, sizeof(inj));
	inj.cell = "f_rr"; inj.mode = 0; inj.step = -2; inj.file = 0; inj.final_only = 1; inj.outcome = FSMATRIX_V_CLOSE_FAILED; inj.rc = 0xc0de0008u;
	r = run_with(&inj, 1);
	CHECK(r == FSMATRIX_STOP_CLOSE && strcmp(g_work.where, "final pass") == 0 && csv_has_row("f_rr", 0, -2, "final", 0xc0de0008u, 16, "close_failed"));
	CHECK(count_kind('r') == 0 && count_kind('m') + 1 == count_kind('M'));
	check_csv_shape(1);
}

static void test_unexpected_failures_stop(void) {
	size_t ci;
	unsigned runs = 0;
	for (ci = 0; ci < fsmatrix_cell_count(); ci++) {
		const fsmatrix_cell *c = fsmatrix_cell_at(ci);
		unsigned si, mode;
		for (si = 0; si < c->nsteps; si++) {
			const fsmatrix_step *st = &c->steps[si];
			int anomaly;
			if (st->op == FSMATRIX_OP_CLOSE || st->op == FSMATRIX_OP_DIR_CLOSE) {
				continue;
			}
			for (anomaly = 0; anomaly < 2; anomaly++) {
				if (anomaly && st->op != FSMATRIX_OP_STAT_FOLDER && st->op != FSMATRIX_OP_STAT_MISSING) {
					continue;
				}
				if (!anomaly && st->probe) {
					continue;   /* a refusal, not a stop: the next test */
				}
				for (mode = 0; mode < FSMATRIX_MODE__COUNT; mode++) {
					inj_t inj;
					unsigned r;
					if (!((c->modes >> mode) & 1u)) {
						continue;
					}
					memset(&inj, 0, sizeof(inj));
					inj.cell = c->id;
					inj.mode = (int)mode;
					inj.step = (int)si;
					inj.result = anomaly ? FSMATRIX_STEP_ANOMALY : FSMATRIX_STEP_FAILED;
					inj.rc = 0xdead0200u;
					r = run_with(&inj, 1);
					runs++;
					CHECK(r == FSMATRIX_STOP_UNEXPECTED && strcmp(g_work.where, c->id) == 0);
					CHECK(csv_has_row(c->id, mode, -1, "sum", 0, 0, "stop_unexpected"));
					CHECK(csv_has_row(c->id, mode, (int)si, fsmatrix_op_name(st->op), 0xdead0200u, 0, anomaly ? "unexpected" : "fail"));
					check_stopped_after(c, si, FSMATRIX_NONE, 1);
					CHECK(count_kind('M') == count_kind('m'));   /* a soft stop closes its mode */
					CHECK(g_fake.handles == 0);
					check_csv_shape(1);
				}
			}
		}
	}
	CHECK(runs > 40);
}

static void test_refusals_are_measurements(void) {
	size_t ci;
	unsigned runs = 0;
	for (ci = 0; ci < fsmatrix_cell_count(); ci++) {
		const fsmatrix_cell *c = fsmatrix_cell_at(ci);
		unsigned si, mode;
		for (si = 0; si < c->nsteps; si++) {
			if (!c->steps[si].probe) {
				continue;
			}
			for (mode = 0; mode < FSMATRIX_MODE__COUNT; mode++) {
				inj_t inj;
				unsigned r;
				if (!((c->modes >> mode) & 1u)) {
					continue;
				}
				memset(&inj, 0, sizeof(inj));
				inj.cell = c->id;
				inj.mode = (int)mode;
				inj.step = (int)si;
				inj.result = FSMATRIX_STEP_FAILED;
				inj.rc = 0xdead0300u;
				r = run_with(&inj, 1);
				runs++;
				CHECK(csv_has_row(c->id, mode, -1, "sum", 0, 0, "refused"));
				CHECK(g_fake.io_after_risky == 0 && g_fake.handles == 0);
				CHECK(g_work.npassed == 30);   /* every run still passed its own verify */
				CHECK(count_kind('r') == total_files_of_passed());   /* the clean-up ran */
				if (c->kind == FSMATRIX_KIND_DIR) {
					CHECK(r == FSMATRIX_STOP_DIR_REFUSED && strcmp(g_work.where, c->id) == 0);
					CHECK(csv_ends_with("matrix,same,-1,end,0x00000000,30,stop_dir_refused\n"));
				} else {
					CHECK(r == FSMATRIX_PASS);
				}
				check_csv_shape(1);
			}
		}
	}
	CHECK(runs > 15);
}

static void test_mode_and_csv_and_size_stops(void) {
	inj_t inj[2];
	unsigned r;
	memset(inj, 0, sizeof(inj));
	inj[0].mode = 2; inj[0].step = -10; inj[0].rc = 0xdead0400u;
	r = run_with(inj, 1);
	CHECK(r == FSMATRIX_STOP_MODE && strcmp(g_work.where, "f_rw_while") == 0);
	CHECK(csv_has_row("f_rw_while", 2, -1, "mode", 0xdead0400u, 0, "open_failed"));
	CHECK(csv_has_row("f_rw_while", 2, -1, "sum", 0, 0, "stop_mode"));
	CHECK(g_work.npassed == 2 && count_kind('r') == 0 && count_kind('n') == 2);
	CHECK(count_kind('M') == count_kind('m') + 1);
	check_csv_shape(1);
	/* the final pass cannot open its mode */
	memset(inj, 0, sizeof(inj));
	inj[0].mode = 0; inj[0].step = -10; inj[0].final_only = 1; inj[0].rc = 0xdead0401u;
	r = run_with(inj, 1);
	CHECK(r == FSMATRIX_STOP_MODE && strcmp(g_work.where, "final pass") == 0 && count_kind('r') == 0);
	CHECK(csv_has_row("matrix", 0, -1, "mode", 0xdead0401u, 0, "open_failed"));
	/* a size / content mismatch in a cell, and in the final pass */
	memset(inj, 0, sizeof(inj));
	inj[0].cell = "f_w_then_r"; inj[0].mode = 0; inj[0].step = -2; inj[0].file = 0; inj[0].outcome = "size"; inj[0].rc = 0; 
	r = run_with(inj, 1);
	CHECK(r == FSMATRIX_STOP_SIZE && strcmp(g_work.where, "f_w_then_r") == 0 && count_kind('r') == 0);
	CHECK(csv_has_row("f_w_then_r", 0, -2, "verify", 0, 32, "size") && csv_has_row("f_w_then_r", 0, -1, "sum", 0, 0, "stop_size"));
	CHECK(g_work.npassed == 5);   /* f_rw_while x3, f_rr, f_r_then_w passed; f_w_then_r stopped */
	memset(inj, 0, sizeof(inj));
	inj[0].cell = "f_rr"; inj[0].mode = 0; inj[0].step = -2; inj[0].file = 0; inj[0].final_only = 1; inj[0].outcome = "content";
	r = run_with(inj, 1);
	CHECK(r == FSMATRIX_STOP_SIZE && strcmp(g_work.where, "final pass") == 0 && count_kind('r') == 0);
	CHECK(csv_has_row("f_rr", 0, -2, "final", 0, 16, "content"));
	CHECK(g_work.npassed == 30);
	check_csv_shape(1);
	/* fsmatrix.csv cannot be written */
	{
		fsmatrix_io io;
		free(g_fake.csv);
		memset(&g_fake, 0, sizeof(g_fake));
		g_fake.csv_fail = 1;
		io = fake_io(&g_fake);
		r = fsmatrix_run(&io, &g_work);
		CHECK(r == FSMATRIX_STOP_CSV && strcmp(g_work.where, "f_rw_while") == 0 && count_kind('r') == 0);
		CHECK(g_work.npassed == 1);
	}
}

static void test_ends_without_a_run(void) {
	fsmatrix_io io;
	free(g_fake.csv);
	memset(&g_fake, 0, sizeof(g_fake));
	io = fake_io(&g_fake);
	CHECK(fsmatrix_end_without_run(&io, &g_work, FSMATRIX_STOP_ARM) == FSMATRIX_STOP_ARM);
	CHECK_STR(g_fake.csv, "matrix,same,-1,begin,0x00000000,30,armed\nmatrix,same,-1,end,0x00000000,0,stop_arm\n");
	CHECK(g_fake.nlog == 1 && g_fake.log[0].kind == 'f');
}

/* ---- golden CSVs: the formatter and the engine produce exactly the files lane R parses ---- */
typedef struct {
	const char *file;
	const inj_t *inj;
	unsigned n;
	unsigned result;
} golden_t;

static const inj_t kInjClean[] = {
	{ "f_rw_while", 2, 1, FSMATRIX_STEP_FAILED, 0xdead0001u, 0, NULL, 0, -1 },        /* R-while-W refused in the Rosalina model */
	{ "f_del_open_ro", 0, 2, FSMATRIX_STEP_FAILED, 0xdead0002u, 0, NULL, 0, -1 },     /* delete of an open file refused */
};
static const inj_t kInjStop[] = {
	{ "f_r_then_w", 0, 4, FSMATRIX_STEP_FAILED, 0xdead0004u, 0, NULL, 0, -1 },        /* READ A fails after B's write */
};
static const inj_t kInjClose[] = {
	{ "f_rw_while", 1, 5, FSMATRIX_STEP_CLOSE_FAILED, 0xdead0005u, 0xdead0006u, NULL, 0, -1 },
};
static const inj_t kInjMode[] = {
	{ NULL, 2, -10, 0, 0xdead0007u, 0, NULL, 0, -1 },
};
static const inj_t kInjDir[] = {
	{ "d_create_while_list", 2, 2, FSMATRIX_STEP_FAILED, 0xdead0008u, 0, NULL, 0, -1 },
};
static const inj_t kInjSize[] = {
	{ "f_w_then_r", 0, -2, 0, 0, 0, "size", 0, 0 },
};
static const golden_t kGolden[] = {
	{ "fsmatrix-clean.csv", kInjClean, 2, FSMATRIX_PASS },
	{ "fsmatrix-stop.csv", kInjStop, 1, FSMATRIX_STOP_UNEXPECTED },
	{ "fsmatrix-stop-close.csv", kInjClose, 1, FSMATRIX_STOP_CLOSE },
	{ "fsmatrix-stop-mode.csv", kInjMode, 1, FSMATRIX_STOP_MODE },
	{ "fsmatrix-stop-dir.csv", kInjDir, 1, FSMATRIX_STOP_DIR_REFUSED },
	{ "fsmatrix-stop-size.csv", kInjSize, 1, FSMATRIX_STOP_SIZE },
};

static const char *g_golden_dir;
static int g_regen;

static char *slurp(const char *path, size_t *len) {
	FILE *fp = fopen(path, "rb");
	char *buf;
	long n;
	if (fp == NULL) {
		return NULL;
	}
	fseek(fp, 0, SEEK_END);
	n = ftell(fp);
	fseek(fp, 0, SEEK_SET);
	buf = malloc((size_t)n + 1);
	if (buf != NULL && fread(buf, 1, (size_t)n, fp) != (size_t)n) {
		free(buf);
		buf = NULL;
	}
	fclose(fp);
	if (buf != NULL) {
		buf[n] = '\0';
		*len = (size_t)n;
	}
	return buf;
}

static void test_golden_files(void) {
	unsigned i, matched = 0;
	if (g_golden_dir == NULL) {
		printf("golden: skipped (no directory given)\n");
		return;
	}
	for (i = 0; i < sizeof(kGolden) / sizeof(kGolden[0]); i++) {
		char path[512];
		char *want, *text;
		size_t wlen = 0, tlen;
		unsigned r = run_with(kGolden[i].inj, kGolden[i].n);
		CHECK(r == kGolden[i].result);
		check_csv_shape(1);
		tlen = strlen(FSMATRIX_CSV_HEADER) + g_fake.csvlen;
		text = malloc(tlen + 1);
		strcpy(text, FSMATRIX_CSV_HEADER);   /* the app writes the header when it creates the file */
		strcat(text, g_fake.csv);
		snprintf(path, sizeof(path), "%s/%s", g_golden_dir, kGolden[i].file);
		if (g_regen) {
			FILE *fp = fopen(path, "wb");
			CHECK(fp != NULL);
			if (fp != NULL) {
				fwrite(text, 1, tlen, fp);
				fclose(fp);
			}
			free(text);
			continue;
		}
		want = slurp(path, &wlen);
		if (want == NULL || wlen != tlen || memcmp(want, text, tlen) != 0) {
			printf("golden %s differs from what the formatter and engine produce (regenerate with --regen)\n", kGolden[i].file);
			g_fail++;
		} else {
			matched++;
		}
		g_checks++;
		free(want);
		free(text);
	}
	printf("golden: %u files match\n", matched);
}

int main(int argc, char **argv) {
	if (argc > 1) {
		g_golden_dir = argv[1];
	}
	g_regen = argc > 2 && strcmp(argv[2], "--regen") == 0;
	test_the_real_table();
	test_the_checker_rejects();
	test_random_cells();
	test_names_and_state();
	test_csv();
	test_contents();
	test_engine_clean();
	test_failed_close_is_a_hard_stop();
	test_failed_close_after_an_unexpected_stop_keeps_closing();
	test_a_belt_and_braces_close();
	test_setup_and_verify_close_failures();
	test_unexpected_failures_stop();
	test_refusals_are_measurements();
	test_mode_and_csv_and_size_stops();
	test_ends_without_a_run();
	test_golden_files();
	printf("%d checks, %d failed\n", g_checks, g_fail);
	return g_fail == 0 ? 0 : 1;
}
