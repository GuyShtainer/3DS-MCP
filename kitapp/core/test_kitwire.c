/* SPDX-License-Identifier: GPL-3.0-or-later
 * Host test of K10-INT's wiring: 1b's real path function as 1c's journal hook (KIT-PLAN 2.K10, review B1).
 * The journal's own suite (test_kitjournal.c, its fake FS and its fake hook) is included whole and run first, so
 * its checks stay green beside the wiring; then the checks below run the same journal with the real hook.
 */
#define main kitj_suite_main
#include "test_kitjournal.c"
#undef main

#include "kitwire.h"

#define ID_LISTED "0004000000abcdef"

static kitallow ALLOW_ON, ALLOW_OFF;
static kitenv ENV_ON, ENV_OFF;

static void wire_env(void)
{
	static const char list[] = ID_LISTED "\n";
	memset(&ALLOW_ON, 0, sizeof ALLOW_ON); memset(&ALLOW_OFF, 0, sizeof ALLOW_OFF);
	CHECK(kitallow_parse((const uint8_t *)list, sizeof list - 1, &ALLOW_ON, NULL) == KR_OK && ALLOW_ON.count == 1, "the listed title parses");
	memset(&ENV_ON, 0, sizeof ENV_ON); memset(&ENV_OFF, 0, sizeof ENV_OFF);
	ENV_ON.allow = &ALLOW_ON;
	ENV_OFF.allow = &ALLOW_OFF; /* an empty list: nothing is listed */
}

static void wire_start(const kitenv *env, kitj_start_kind kind, const char *run, kitj_report *rep)
{
	kitj_init(&J, &FS, kitwire_path_ok, (void *)env);
	CHECK(kitj_start(&J, kind, run, rep) == KITJ_OK, "start with the wired hook");
}

static void test_wired_hook(void)
{
	kitj_report rep; uint32_t seq; kitj_rc rc;

	/* the hook itself */
	CHECK(kitwire_path_ok(NULL, TF) == 0, "no env: refused");
	wire_env();
	CHECK(kitwire_path_ok(&ENV_ON, NULL) == 0, "no path: refused");
	CHECK(kitwire_path_ok(&ENV_ON, TF) == 1, "a listed title's locale.txt passes");
	CHECK(kitwire_path_ok(&ENV_ON, TF ".kit-tmp") == 1, "and its .kit-tmp");
	CHECK(kitwire_path_ok(&ENV_ON, "/luma/kit/undo/1/backup.tmp") == 1, "the undo folder's backup passes");
	CHECK(kitwire_path_ok(&ENV_ON, "/luma/titles/0004000000ABCDEF/romfs/a") == 1 && kitwire_path_ok(&ENV_ON, "/luma/titles/0004000000ABCDEF") == 1, "a listed title's romfs file and its folder pass");
	CHECK(kitwire_path_ok(&ENV_ON, "/luma/config.ini") == 0 && kitwire_path_ok(&ENV_ON, "/luma/titles/0004000000ABCDEF/../../config.ini") == 0, "config.ini and a .. path are refused");
	CHECK(kitwire_path_ok(&ENV_ON, "/luma/titles/0004000000FFEE00/locale.txt") == 0, "another title is refused");
	CHECK(kitwire_path_ok(&ENV_OFF, TF) == 0, "an unlisted title is refused");

	/* a write through the wired journal */
	setup(); wire_env();
	wire_start(&ENV_ON, KITJ_START_WRITE, "r1", &rep);
	CHECK(kitj_alloc_seq(&J, &seq) == KITJ_OK, "seq");
	CHECK(kitj_write_file(&J, seq, "locale", "r1", TF, SRC) == KITJ_OK && is_str(&G, TF, "NEW-BYTES-ONE"), "a listed path is written");
	/* a path 1b refuses is refused by the write, and nothing is made */
	{
		long m = G.mutations;
		CHECK(kitj_alloc_seq(&J, &seq) == KITJ_OK, "seq 2");
		CHECK(kitj_write_file(&J, seq, "locale", "r1", "/luma/config.ini", SRC) == KITJ_PATH_REFUSED, "config.ini is refused by the real function");
		CHECK(kitj_write_file(&J, seq, "locale", "r1", "/luma/titles/0004000000FFEE00/locale.txt", SRC) == KITJ_PATH_REFUSED, "an unlisted title is refused by the write");
		CHECK(G.mutations == m, "nothing was touched");
	}

	/* the undo's own re-check goes through the same real function: the title is no longer listed, so the undo of
	 * seq 1 touches nothing and ends unsure (B1) */
	wire_start(&ENV_OFF, KITJ_START_STATUS, "r2", &rep);
	memset(&rep, 0, sizeof rep);
	rc = kitj_undo_all(&J, &rep);
	CHECK(rc == KITJ_OK, "undo all returns");
	CHECK(rep.undone == 0 && rep.unsure_new == 1 && rep.first_unsure == 1, "the refused path is not undone: it ends unsure");
	CHECK(is_str(&G, TF, "NEW-BYTES-ONE"), "T is untouched by the refused undo");
	CHECK(kitj_write_allowed(&J, TF) == 0, "and a new write on that T is journal_unsure");

	/* the same journal under the listing undoes it cleanly */
	setup(); wire_env();
	wire_start(&ENV_ON, KITJ_START_WRITE, "r1", &rep);
	CHECK(kitj_alloc_seq(&J, &seq) == KITJ_OK && kitj_write_file(&J, seq, "locale", "r1", TF, SRC) == KITJ_OK, "write again");
	wire_start(&ENV_ON, KITJ_START_STATUS, "r2", &rep);
	memset(&rep, 0, sizeof rep);
	CHECK(kitj_undo_all(&J, &rep) == KITJ_OK && rep.undone == 1 && rep.unsure_new == 0 && !has(&G, TF), "a listed path is undone (T removed)");
}

int main(void)
{
	int rc = kitj_suite_main(), before;
	before = g_checks;
	test_wired_hook();
	printf("test_kitwire: %d checks, %d failed\n", g_checks - before, g_failed);
	return (rc || g_failed) ? 1 : 0;
}
