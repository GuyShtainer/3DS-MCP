/* SPDX-License-Identifier: GPL-3.0-or-later
 * Host test of the kit app's rules (KIT-PLAN 2.K10, K10-1b; K10-0 review B1, N4, N6, N7, N10, S5, S6, S7).
 * Written before kitrules.c/.h exist: refusals come first in each group, then the cases that must pass.
 * Ids: 0004000000ABCDEF is the listed title, 0004000000ABCD00 the owned one (both are `fake` lines of
 * tools/r14_fake_ids.txt); the others are made up in a class the public check does not scan.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "kitreq.h"
#include "kitrules.h"
#include "../../rosalina-mcp/src/core/plat.h"
#include "../../rosalina-mcp/src/core/crc32.h"

static int g_failed;
static int g_checks;

#define CHECK(cond, what) do { g_checks++; if (!(cond)) { printf("FAIL %s (line %d)\n", what, __LINE__); g_failed++; } } while (0)
#define RE(got, want, what) do { kitrules_reason g_ = (got); g_checks++; if (g_ != (want)) { \
	printf("FAIL %s: got %s want %s (line %d)\n", what, kitrules_reason_word(g_), kitrules_reason_word(want), __LINE__); \
	g_failed++; } } while (0)

#define LISTED "0004000000ABCDEF"   /* in kit-allow.txt, no mark */
#define OWNEDT "0004000000ABCD00"   /* in owned.txt only */
#define MARKED "0005000000000002"   /* in kit-allow.txt with code_ips */
#define BOTH   "0005000000000003"   /* in kit-allow.txt (no mark) and in owned.txt */
#define OTHER  "0005000000000001"   /* in neither */

static kitallow AL;
static OwnedList OW;
static uint64_t RUN[2];
static kitenv env;

static uint64_t hex64(const char *s) { uint64_t v; if (kittitle_parse(s, &v) != 0) { printf("test helper: %s\n", s); exit(2); } return v; }

static void reset_env(void)
{
	static const char allow[] = LISTED "\n" MARKED " code_ips\n" BOTH "\n";
	static const char owned[] = "0004000000abcd00 1 4096\n0005000000000003 2 8192\nend = 1\n";
	unsigned line = 99;
	if (kitallow_parse((const uint8_t *)allow, sizeof allow - 1, &AL, &line) != KR_OK) { printf("test helper: allow\n"); exit(2); }
	if (kitowned_parse((const uint8_t *)owned, sizeof owned - 1, &OW) != KR_OK) { printf("test helper: owned\n"); exit(2); }
	memset(&env, 0, sizeof env);
	env.allow = &AL;
	env.owned = &OW;
	env.running = RUN;
	env.n_running = 0;
	env.loader_on = 1;
	env.game_patching_on = 1;
	env.code_ips_build = 0;
}

static kitreq mk(kitreq_op op, const char *title)
{
	kitreq r;
	memset(&r, 0, sizeof r);
	r.op = op;
	r.id = 1;
	strcpy(r.run, "run1");
	if (title) strcpy(r.title, title);
	return r;
}

static kitmod_scan small_scan(void)
{
	kitmod_scan s;
	memset(&s, 0, sizeof s);
	s.files = 3; s.max_dirs = 2; s.max_rel_len = 40; s.total_bytes = 5000; s.free_bytes = 100u * 1024u * 1024u;
	return s;
}

static kitrules_reason D(const kitreq *r, const kitmod_scan *s)
{
	kitverdict v;
	return kitrules_decide(&env, r, s, &v);
}

/* ---- the reason words ---- */
static void test_reason_words(void)
{
	int i, j;
	CHECK(strcmp(kitrules_reason_word(KR_OK), "ok") == 0, "ok word");
	for (i = 0; i < (int)KR__COUNT; i++) {
		const char *w = kitrules_reason_word((kitrules_reason)i);
		CHECK(w != NULL && w[0] != '\0', "word not empty");
		for (j = 0; j < i; j++) CHECK(strcmp(w, kitrules_reason_word((kitrules_reason)j)) != 0, "words distinct");
	}
	CHECK(strcmp(kitrules_reason_word(KR_MOD_TOO_BIG), "mod_too_big") == 0, "mod_too_big word");
	CHECK(strcmp(kitrules_reason_word(KR_CODE_IPS_NOT_OWNED), "code_ips_not_owned") == 0, "code_ips_not_owned word");
	CHECK(strcmp(kitrules_reason_word(KR_CODE_IPS_NOT_MARKED), "code_ips_not_marked") == 0, "code_ips_not_marked word");
	CHECK(strcmp(kitrules_reason_word(KR_ALLOW_LIST_BAD), "allow_list_bad") == 0, "allow_list_bad word");
	CHECK(strcmp(kitrules_reason_word(KR_ARCHIVE_NOT_ALLOWED), "archive_not_allowed") == 0, "archive_not_allowed word");
	CHECK(strcmp(kitrules_reason_word(KR_ARCHIVE_OPEN_FAILED), "archive_open_failed") == 0, "archive_open_failed word");
	CHECK(strcmp(kitrules_reason_word(KR_EXTDATA_ID_UNKNOWN), "extdata_id_unknown") == 0, "extdata_id_unknown word");
	CHECK(strcmp(kitrules_reason_word(KR_TITLE_RUNNING), "title_running") == 0, "title_running word");
	CHECK(kitrules_reason_word((kitrules_reason)9999) != NULL, "out of range gives a string, not NULL");
	CHECK(KITRULES_PATH_MAX == PLAT_PATH_MAX, "path bound equals the fork's PLAT_PATH_MAX");
}

/* ---- path normalisation ---- */
static kitrules_reason N(const char *in, char *out, size_t cap) { return kitpath_norm(in, out, cap); }

static void test_path_norm(void)
{
	char o[300], big[400];
	size_t i;
	RE(N("/LUMA/Kit/Journal.TXT", o, sizeof o), KR_OK, "case folds");
	CHECK(strcmp(o, "/luma/kit/journal.txt") == 0, "folded text");
	RE(N("/", o, sizeof o), KR_OK, "root is a form");
	RE(N("/luma/a~b/x", o, sizeof o), KR_OK, "a tilde not before a digit is a name");
	RE(N("/luma/my file.bin", o, sizeof o), KR_OK, "an inner space is a name");
	/* refusals */
	RE(N(NULL, o, sizeof o), KR_BAD_PATH, "NULL");
	RE(N("", o, sizeof o), KR_BAD_PATH, "empty");
	RE(N("luma/kit/x", o, sizeof o), KR_BAD_PATH, "relative");
	RE(N("/luma/../boot.firm", o, sizeof o), KR_BAD_PATH, "dot-dot");
	RE(N("/luma/kit/../../boot.firm", o, sizeof o), KR_BAD_PATH, "dot-dot twice");
	RE(N("/..", o, sizeof o), KR_BAD_PATH, "dot-dot at the end");
	RE(N("/luma/./kit", o, sizeof o), KR_BAD_PATH, "single dot component");
	RE(N("/luma//kit", o, sizeof o), KR_BAD_PATH, "double slash");
	RE(N("//luma/kit", o, sizeof o), KR_BAD_PATH, "leading double slash");
	RE(N("/luma/kit/", o, sizeof o), KR_BAD_PATH, "trailing slash");
	RE(N("sdmc:/luma/kit/x", o, sizeof o), KR_BAD_PATH, "sdmc: prefix");
	RE(N("nand:/luma/kit/x", o, sizeof o), KR_BAD_PATH, "nand: prefix");
	RE(N("/sdmc:/luma/kit/x", o, sizeof o), KR_BAD_PATH, "a colon inside");
	RE(N("/luma\\kit\\x", o, sizeof o), KR_BAD_PATH, "backslash");
	RE(N("/luma/PROGRA~1/x", o, sizeof o), KR_BAD_PATH, "short name ~1");
	RE(N("/luma/kit/x~9.txt", o, sizeof o), KR_BAD_PATH, "short name ~9 mid-name");
	RE(N("/luma/kit/x.", o, sizeof o), KR_BAD_PATH, "trailing dot is trimmed by FAT");
	RE(N("/luma/kit/x ", o, sizeof o), KR_BAD_PATH, "trailing space is trimmed by FAT");
	RE(N("/luma/ kit/x", o, sizeof o), KR_BAD_PATH, "leading space in a component");
	RE(N("/luma/kit/a*b", o, sizeof o), KR_BAD_PATH, "star");
	RE(N("/luma/kit/a?b", o, sizeof o), KR_BAD_PATH, "question mark");
	RE(N("/luma/kit/a\"b", o, sizeof o), KR_BAD_PATH, "quote");
	RE(N("/luma/kit/a<b", o, sizeof o), KR_BAD_PATH, "less-than");
	RE(N("/luma/kit/a|b", o, sizeof o), KR_BAD_PATH, "bar");
	RE(N("/luma/kit/a\tb", o, sizeof o), KR_BAD_PATH, "tab");
	RE(N("/luma/kit/a\x7f", o, sizeof o), KR_BAD_PATH, "DEL");
	RE(N("/luma/kit/a\xc3\xa9", o, sizeof o), KR_BAD_PATH, "a byte of 0x80 or more");
	/* long names: 255 bytes pass, 256 do not */
	big[0] = '/';
	for (i = 1; i < 255; i++) big[i] = 'a';
	big[255] = '\0';
	RE(N(big, o, sizeof o), KR_OK, "255 bytes");
	big[255] = 'a'; big[256] = '\0';
	RE(N(big, o, sizeof o), KR_BAD_PATH, "256 bytes");
	RE(N("/luma/kit/x", o, 5), KR_BAD_PATH, "output buffer too small is a refusal, never a cut path");
	RE(N("/luma/kit/x", o, 0), KR_BAD_PATH, "no output buffer");
}

/* ---- the read list ---- */
static void test_read_list(void)
{
	/* refusals first */
	RE(kitrules_read_ok(&env, "/luma/mcp/key.bin"), KR_PATH_NOT_READABLE, "key.bin");
	RE(kitrules_read_ok(&env, "/LUMA/MCP/KEY.BIN"), KR_PATH_NOT_READABLE, "key.bin in capitals");
	RE(kitrules_read_ok(&env, "/luma/mcp/sense.key"), KR_PATH_NOT_READABLE, "sense.key");
	RE(kitrules_read_ok(&env, "/luma/mcp/grants.txt"), KR_PATH_NOT_READABLE, "grants.txt");
	RE(kitrules_read_ok(&env, "/luma/mcp/owned.txt.tmp"), KR_PATH_NOT_READABLE, "owned.txt.tmp");
	RE(kitrules_read_ok(&env, "/luma/mcp"), KR_PATH_NOT_READABLE, "the folder itself");
	RE(kitrules_read_ok(&env, "/luma/mcp/../mcp/key.bin"), KR_BAD_PATH, "key.bin by dot-dot");
	RE(kitrules_read_ok(&env, "/luma/mcp//key.bin"), KR_BAD_PATH, "key.bin by double slash");
	RE(kitrules_read_ok(&env, "/luma/mcp/KEY~1.BIN"), KR_BAD_PATH, "key.bin by a short name");
	RE(kitrules_read_ok(&env, "sdmc:/luma/mcp/key.bin"), KR_BAD_PATH, "key.bin by a device prefix");
	RE(kitrules_read_ok(&env, "/luma/config.ini"), KR_PATH_NOT_READABLE, "luma config");
	RE(kitrules_read_ok(&env, "/boot.firm"), KR_PATH_NOT_READABLE, "boot.firm");
	RE(kitrules_read_ok(&env, "/cheats/0004000000ABCDEF.txt"), KR_PATH_NOT_READABLE, "cheats are not read");
	RE(kitrules_read_ok(&env, "/luma/titles/" OTHER "/romfs/a"), KR_PATH_NOT_READABLE, "a title in neither list");
	RE(kitrules_read_ok(&env, "/luma/titles"), KR_PATH_NOT_READABLE, "the titles folder");
	RE(kitrules_read_ok(&env, "/3ds-mcp/link/journal.log"), KR_PATH_NOT_READABLE, "the link's own folder");
	RE(kitrules_read_ok(&env, "/Nintendo 3DS/x"), KR_PATH_NOT_READABLE, "the Nintendo 3DS folder");
	/* the cases that pass */
	RE(kitrules_read_ok(&env, "/luma/mcp/owned.txt"), KR_OK, "owned.txt");
	RE(kitrules_read_ok(&env, "/luma/mcp/kit-allow.txt"), KR_OK, "kit-allow.txt");
	RE(kitrules_read_ok(&env, "/LUMA/MCP/Kit-Allow.TXT"), KR_OK, "kit-allow.txt in any case");
	RE(kitrules_read_ok(&env, "/3ds-mcp/kit/req-4.txt"), KR_OK, "a request");
	RE(kitrules_read_ok(&env, "/3ds-mcp/kit/mods/a/romfs/x.bin"), KR_OK, "a staged mod file");
	RE(kitrules_read_ok(&env, "/luma/kit/journal.txt"), KR_OK, "the journal");
	RE(kitrules_read_ok(&env, "/luma/kit/saves/" LISTED "/3/console"), KR_OK, "a copy's console file (the kit reads it)");
	RE(kitrules_read_ok(&env, "/luma/titles/" LISTED "/romfs/a.bin"), KR_OK, "a listed title's own file");
	RE(kitrules_read_ok(&env, "/luma/titles/" OWNEDT "/locale.txt"), KR_OK, "an owned title's locale.txt");
}

/* ---- the write list ---- */
static void test_write_list(void)
{
	/* refusals first: the never list */
	RE(kitrules_write_ok(&env, "/boot.firm"), KR_PATH_NOT_ALLOWED, "boot.firm");
	RE(kitrules_write_ok(&env, "/boot.3dsx"), KR_PATH_NOT_ALLOWED, "boot.3dsx");
	RE(kitrules_write_ok(&env, "/luma/config.ini"), KR_PATH_NOT_ALLOWED, "luma config");
	RE(kitrules_write_ok(&env, "/luma/sysmodules/x.cxi"), KR_PATH_NOT_ALLOWED, "luma sysmodules");
	RE(kitrules_write_ok(&env, "/luma/plugins/user_param.bin"), KR_PATH_NOT_ALLOWED, "plugin user_param");
	RE(kitrules_write_ok(&env, "/luma/mcp/owned.txt"), KR_PATH_NOT_ALLOWED, "owned.txt");
	RE(kitrules_write_ok(&env, "/luma/mcp/kit-allow.txt"), KR_PATH_NOT_ALLOWED, "kit-allow.txt (only Guy writes it)");
	RE(kitrules_write_ok(&env, "/luma/mcp/key.bin"), KR_PATH_NOT_ALLOWED, "key.bin");
	RE(kitrules_write_ok(&env, "/luma/titles"), KR_PATH_NOT_ALLOWED, "/luma/titles itself");
	RE(kitrules_write_ok(&env, "/luma/titles/" LISTED), KR_PATH_NOT_ALLOWED, "the title folder as a file");
	RE(kitrules_write_ok(&env, "/luma/titles/" LISTED "/other.txt"), KR_PATH_NOT_ALLOWED, "an unnamed file of a listed title");
	RE(kitrules_write_ok(&env, "/luma/titles/" LISTED "/romfs"), KR_PATH_NOT_ALLOWED, "the romfs folder as a file");
	RE(kitrules_write_ok(&env, "/luma/titles/" OTHER "/romfs/a.bin"), KR_TITLE_NOT_LISTED, "romfs of a title in neither list");
	RE(kitrules_write_ok(&env, "/luma/titles/" OTHER "/locale.txt"), KR_TITLE_NOT_LISTED, "locale of a title in neither list");
	RE(kitrules_write_ok(&env, "/luma/titles/" OTHER "/code.ips"), KR_TITLE_NOT_LISTED, "code.ips of a title in neither list");
	RE(kitrules_write_ok(&env, "/cheats/" LISTED ".txt"), KR_PATH_NOT_ALLOWED, "cheats are never written (S6)");
	RE(kitrules_write_ok(&env, "/cheats"), KR_PATH_NOT_ALLOWED, "the cheats folder");
	RE(kitrules_write_ok(&env, "/3ds-mcp/kit/req-3.txt"), KR_PATH_NOT_ALLOWED, "a request is only renamed (B1)");
	RE(kitrules_write_ok(&env, "/3ds-mcp/kit/mods/a/x"), KR_PATH_NOT_ALLOWED, "the inbox's mods folder (B1)");
	RE(kitrules_write_ok(&env, "/3ds-mcp/kit/res-3.txt"), KR_PATH_NOT_ALLOWED, "a result in the inbox (B1)");
	RE(kitrules_write_ok(&env, "/3ds-mcp/link/x"), KR_PATH_NOT_ALLOWED, "the link's folder");
	RE(kitrules_write_ok(&env, "/Nintendo 3DS/x"), KR_PATH_NOT_ALLOWED, "Nintendo 3DS folder");
	RE(kitrules_write_ok(&env, "/luma"), KR_PATH_NOT_ALLOWED, "/luma itself");
	RE(kitrules_write_ok(&env, "/"), KR_PATH_NOT_ALLOWED, "the root");
	/* case, dot-dot, double slash, device prefix, short name, long name */
	RE(kitrules_write_ok(&env, "/LUMA/CONFIG.INI"), KR_PATH_NOT_ALLOWED, "luma config in capitals");
	RE(kitrules_write_ok(&env, "/Boot.Firm"), KR_PATH_NOT_ALLOWED, "boot.firm in mixed case");
	RE(kitrules_write_ok(&env, "/luma/kit/../config.ini"), KR_BAD_PATH, "dot-dot out of the state tree");
	RE(kitrules_write_ok(&env, "/luma/kit/../../boot.firm"), KR_BAD_PATH, "dot-dot to boot.firm");
	RE(kitrules_write_ok(&env, "/luma//kit/x"), KR_BAD_PATH, "double slash");
	RE(kitrules_write_ok(&env, "sdmc:/luma/kit/x"), KR_BAD_PATH, "sdmc: prefix");
	RE(kitrules_write_ok(&env, "nand:/boot.firm"), KR_BAD_PATH, "nand: prefix");
	RE(kitrules_write_ok(&env, "/luma/kit/PROGRA~1"), KR_BAD_PATH, "short name inside the state tree");
	RE(kitrules_write_ok(&env, "/luma/titles/" LISTED "/ROMFS~1/a"), KR_BAD_PATH, "short name for romfs");
	RE(kitrules_write_ok(&env, "/luma/titles/" LISTED "/romfs/../../../boot.firm"), KR_BAD_PATH, "dot-dot out of romfs");
	{
		char big[400];
		size_t n = strlen("/luma/kit/");
		memcpy(big, "/luma/kit/", n);
		memset(big + n, 'a', 260 - n);
		big[260] = '\0';
		RE(kitrules_write_ok(&env, big), KR_BAD_PATH, "a long name inside the state tree");
	}
	/* the cases that pass */
	RE(kitrules_write_ok(&env, "/luma/kit/journal.txt"), KR_OK, "the journal");
	RE(kitrules_write_ok(&env, "/luma/kit/journal.txt.tmp"), KR_OK, "the journal's tmp");
	RE(kitrules_write_ok(&env, "/luma/kit/res-5.txt"), KR_OK, "a result");
	RE(kitrules_write_ok(&env, "/luma/kit/undo/7/backup.tmp"), KR_OK, "a backup tmp");
	RE(kitrules_write_ok(&env, "/luma/kit/saves/" LISTED "/2/manifest.txt"), KR_OK, "a copy's manifest");
	RE(kitrules_write_ok(&env, "/LUMA/KIT/res-5.txt"), KR_OK, "state tree in capitals (FAT case fold)");
	RE(kitrules_write_ok(&env, "/luma/titles/" LISTED "/locale.txt"), KR_OK, "locale of a listed title");
	RE(kitrules_write_ok(&env, "/luma/titles/" OWNEDT "/locale.txt"), KR_OK, "locale of an owned title");
	RE(kitrules_write_ok(&env, "/luma/titles/" LISTED "/locale.txt.kit-tmp"), KR_OK, "the locale file's kit-tmp");
	RE(kitrules_write_ok(&env, "/luma/titles/0004000000abcdef/locale.txt"), KR_OK, "title id in lower case");
	RE(kitrules_write_ok(&env, "/luma/titles/" LISTED "/romfs/a/b.bin"), KR_OK, "romfs file of a listed title");
	RE(kitrules_write_ok(&env, "/luma/titles/" LISTED "/romfs/a/b.bin.kit-tmp"), KR_OK, "a romfs file's kit-tmp");
	RE(kitrules_write_ok(&env, "/luma/titles/" OWNEDT "/romfs/b.bin"), KR_OK, "romfs file of an owned title");
	RE(kitrules_write_ok(&env, "/luma/titles/" OWNEDT "/code.ips"), KR_OK, "code.ips of an owned title");
	RE(kitrules_write_ok(&env, "/luma/titles/" OWNEDT "/code.ips.kit-tmp"), KR_OK, "code.ips's kit-tmp");
	/* code.ips of a listed title: refused in K10's build; K11-L's build needs the mark */
	RE(kitrules_write_ok(&env, "/luma/titles/" LISTED "/code.ips"), KR_CODE_IPS_NOT_OWNED, "code.ips of a listed title (K10)");
	RE(kitrules_write_ok(&env, "/luma/titles/" MARKED "/code.ips"), KR_CODE_IPS_NOT_OWNED, "marked, but K10's build has no effect for the mark");
	env.code_ips_build = 1;
	RE(kitrules_write_ok(&env, "/luma/titles/" LISTED "/code.ips"), KR_CODE_IPS_NOT_MARKED, "K11-L build, no mark");
	RE(kitrules_write_ok(&env, "/luma/titles/" MARKED "/code.ips"), KR_OK, "K11-L build, marked");
	env.code_ips_build = 0;
	/* an unlisted file list: nothing is listed when the list is refused or absent */
	env.allow = NULL;
	RE(kitrules_write_ok(&env, "/luma/titles/" LISTED "/locale.txt"), KR_TITLE_NOT_LISTED, "no list, a listed id is not listed");
	RE(kitrules_write_ok(&env, "/luma/titles/" OWNEDT "/locale.txt"), KR_OK, "no list, an owned title still passes");
	env.allow = &AL;
	env.owned = NULL;
	RE(kitrules_write_ok(&env, "/luma/titles/" OWNEDT "/locale.txt"), KR_TITLE_NOT_LISTED, "no owned list, nothing owned");
	env.owned = &OW;
}

static void test_mkdir_and_rename(void)
{
	RE(kitrules_mkdir_ok(&env, "/luma/titles"), KR_PATH_NOT_ALLOWED, "mkdir /luma/titles (a journal line would name it)");
	RE(kitrules_mkdir_ok(&env, "/luma"), KR_PATH_NOT_ALLOWED, "mkdir /luma");
	RE(kitrules_mkdir_ok(&env, "/luma/titles/" OTHER), KR_TITLE_NOT_LISTED, "mkdir of a title in neither list");
	RE(kitrules_mkdir_ok(&env, "/luma/titles/" LISTED "/other"), KR_PATH_NOT_ALLOWED, "mkdir of another subfolder");
	RE(kitrules_mkdir_ok(&env, "/luma/titles/" LISTED "/../" OTHER), KR_BAD_PATH, "mkdir by dot-dot");
	RE(kitrules_mkdir_ok(&env, "/3ds-mcp/kit/x"), KR_PATH_NOT_ALLOWED, "mkdir in the inbox");
	RE(kitrules_mkdir_ok(&env, "/cheats"), KR_PATH_NOT_ALLOWED, "mkdir /cheats");
	RE(kitrules_mkdir_ok(&env, "/luma/kit"), KR_OK, "mkdir the state root");
	RE(kitrules_mkdir_ok(&env, "/luma/kit/undo/4"), KR_OK, "mkdir an undo folder");
	RE(kitrules_mkdir_ok(&env, "/luma/titles/" LISTED), KR_OK, "mkdir the title folder");
	RE(kitrules_mkdir_ok(&env, "/luma/titles/" LISTED "/romfs"), KR_OK, "mkdir romfs");
	RE(kitrules_mkdir_ok(&env, "/luma/titles/" LISTED "/romfs/a/b"), KR_OK, "mkdir below romfs");

	/* the request renames (S1, B1): n for n, to .done or .stale only */
	RE(kitrules_rename_ok(&env, "/3ds-mcp/kit/req-4.txt", "/3ds-mcp/kit/req-4.done"), KR_OK, "req to done");
	RE(kitrules_rename_ok(&env, "/3ds-mcp/kit/req-4.txt", "/3ds-mcp/kit/req-4.stale"), KR_OK, "req to stale");
	RE(kitrules_rename_ok(&env, "/3ds-mcp/kit/REQ-4.TXT", "/3ds-mcp/kit/REQ-4.DONE"), KR_OK, "req rename in capitals");
	RE(kitrules_rename_ok(&env, "/3ds-mcp/kit/req-4.txt", "/3ds-mcp/kit/req-5.done"), KR_PATH_NOT_ALLOWED, "another n");
	RE(kitrules_rename_ok(&env, "/3ds-mcp/kit/req-4.txt", "/3ds-mcp/kit/req-4.txt2"), KR_PATH_NOT_ALLOWED, "another suffix");
	RE(kitrules_rename_ok(&env, "/3ds-mcp/kit/req-4.txt", "/luma/kit/req-4.done"), KR_PATH_NOT_ALLOWED, "to the state tree");
	RE(kitrules_rename_ok(&env, "/3ds-mcp/kit/req-04.txt", "/3ds-mcp/kit/req-04.done"), KR_PATH_NOT_ALLOWED, "a leading zero");
	RE(kitrules_rename_ok(&env, "/3ds-mcp/kit/req-4.txt", "/3ds-mcp/kit/../kit/req-4.done"), KR_BAD_PATH, "dot-dot in the target");
	RE(kitrules_rename_ok(&env, "/3ds-mcp/kit/mods/a", "/3ds-mcp/kit/mods/b"), KR_PATH_NOT_ALLOWED, "a staged folder is not renamed");
	RE(kitrules_rename_ok(&env, "/luma/kit/journal.txt.tmp", "/luma/kit/journal.txt"), KR_OK, "journal rotation");
	RE(kitrules_rename_ok(&env, "/luma/titles/" LISTED "/locale.txt.kit-tmp", "/luma/titles/" LISTED "/locale.txt"), KR_OK, "kit-tmp to T");
	RE(kitrules_rename_ok(&env, "/luma/kit/undo/2/backup", "/luma/config.ini"), KR_PATH_NOT_ALLOWED, "a backup over luma's config");
	RE(kitrules_rename_ok(&env, "/luma/config.ini", "/luma/kit/x"), KR_PATH_NOT_ALLOWED, "luma's config moved away");
}

/* ---- kit-allow.txt (N6, S7) ---- */
static kitrules_reason AP(const char *s, size_t n, unsigned *line)
{
	static kitallow a;
	return kitallow_parse((const uint8_t *)s, n, &a, line);
}
#define APS(s, line) AP(s, sizeof(s) - 1, line)

static void test_allow_parser(void)
{
	unsigned ln = 77;
	kitallow a;
	char big[20000];
	size_t i;
	/* refusals first: each names its line */
	RE(APS(LISTED " code_ips extra\n", &ln), KR_ALLOW_LIST_BAD, "a second word");
	CHECK(ln == 1, "second word: line 1");
	RE(APS(LISTED " code_ips code_ips\n", &ln), KR_ALLOW_LIST_BAD, "a second mark");
	RE(APS("# c\n" LISTED " cheats\n", &ln), KR_ALLOW_LIST_BAD, "any word but code_ips");
	CHECK(ln == 2, "unknown word: line 2");
	RE(APS(LISTED "  code_ips\n", &ln), KR_ALLOW_LIST_BAD, "two spaces");
	RE(APS(LISTED "\tcode_ips\n", &ln), KR_ALLOW_LIST_BAD, "a tab");
	RE(APS(LISTED " \n", &ln), KR_ALLOW_LIST_BAD, "a trailing space");
	RE(APS(LISTED " CODE_IPS\n", &ln), KR_ALLOW_LIST_BAD, "the mark in capitals");
	RE(APS("0004000000ABCDE\n", &ln), KR_ALLOW_LIST_BAD, "15 digits");
	RE(APS("0004000000ABCDEF0\n", &ln), KR_ALLOW_LIST_BAD, "17 digits");
	RE(APS("0004000000ABCDEG\n", &ln), KR_ALLOW_LIST_BAD, "a non-hex digit");
	RE(APS("0x04000000ABCDEFA\n", &ln), KR_ALLOW_LIST_BAD, "a 0x prefix");
	RE(APS("  " LISTED "\n", &ln), KR_ALLOW_LIST_BAD, "a leading space");
	RE(APS(LISTED "\n" "0004000000abcdef\n", &ln), KR_ALLOW_LIST_BAD, "a duplicate (second line, other case)");
	CHECK(ln == 2, "duplicate: names line 2");
	RE(APS("# top\n\n" LISTED "\r\n" "\n" LISTED " code_ips\r\n", &ln), KR_ALLOW_LIST_BAD, "a duplicate with a mark");
	CHECK(ln == 5, "duplicate: names line 5");
	RE(APS(LISTED "\n" "ab\0cd\n", &ln), KR_ALLOW_LIST_BAD, "a NUL");
	CHECK(ln == 2, "NUL: names line 2");
	RE(APS("# comment with a NUL \0 inside\n", &ln), KR_ALLOW_LIST_BAD, "a NUL in a comment");
	RE(APS(LISTED "\rX\n", &ln), KR_ALLOW_LIST_BAD, "a lone CR inside a line");
	RE(APS("# top\n\xEF\xBB\xBF" LISTED "\n", &ln), KR_ALLOW_LIST_BAD, "a BOM that is not at the file's start");
	RE(APS("\xEF\xBB" LISTED "\n", &ln), KR_ALLOW_LIST_BAD, "half a BOM");
	RE(APS("\xEF\xBB\xBF\xEF\xBB\xBF" LISTED "\n", &ln), KR_ALLOW_LIST_BAD, "two BOMs");
	RE(AP(NULL, 3, &ln), KR_ALLOW_LIST_BAD, "NULL data with a length");
	/* 256 lines pass, 257 do not; 16 KiB pass, one more does not */
	big[0] = '\0';
	for (i = 0; i < 256; i++) { size_t at = i * 17; snprintf(big + at, 18, "%016zX\n", i + 1); }
	RE(AP(big, 256 * 17, &ln), KR_OK, "256 lines");
	snprintf(big + 256 * 17, 18, "%016zX\n", (size_t)257);
	RE(AP(big, 257 * 17, &ln), KR_ALLOW_LIST_BAD, "257 lines");
	CHECK(ln == 257, "over 256 lines names line 257");
	memset(big, '#', sizeof big);
	for (i = 127; i < sizeof big; i += 128) big[i] = '\n';
	RE(AP(big, 16384, &ln), KR_OK, "16 KiB of comments");
	RE(AP(big, 16385, &ln), KR_ALLOW_LIST_BAD, "16 KiB and one byte");
	/* the cases that pass */
	RE(AP(NULL, 0, &ln), KR_OK, "an empty file is an empty list");
	RE(APS("", &ln), KR_OK, "empty string");
	RE(APS("# only comments\n\n   \n", &ln), KR_ALLOW_LIST_BAD, "a blank line of spaces is malformed");
	RE(APS("# only comments\n\n# more \xC3\xA9\n", &ln), KR_OK, "comments and blank lines, UTF-8 in a comment");
	RE(APS(LISTED, &ln), KR_OK, "no final newline");
	RE(APS("\xEF\xBB\xBF" LISTED "\r\n" MARKED " code_ips\r\n", &ln), KR_OK, "BOM and CRLF (N6)");
	RE(kitallow_parse((const uint8_t *)"0004000000abcdef\n0005000000000002 code_ips\n", 43, &a, &ln), KR_OK, "lower-case hex (N6)");
	CHECK(a.count == 2, "two entries");
	CHECK(a.e[0].id == hex64(LISTED) && a.e[0].code_ips == 0, "lower case folded to the same id, no mark");
	CHECK(a.e[1].id == hex64(MARKED) && a.e[1].code_ips == 1, "the mark");
	CHECK(kitallow_find(&a, hex64(MARKED)) == 1 && kitallow_find(&a, hex64(OTHER)) == -1, "find");
	/* a refused file lists nothing */
	RE(kitallow_parse((const uint8_t *)LISTED "\nzz\n", 20, &a, &ln), KR_ALLOW_LIST_BAD, "refused");
	CHECK(a.count == 0, "a refused file leaves an empty list (fail closed)");
}

/* ---- the owned list through the fork's owned_parse (N7) ---- */
static void test_owned(void)
{
	static OwnedList o;
	static const char good[] = "0004000000abcd00 1 4096\nend = 1\n";
	static const char upper[] = "0004000000ABCD00 1 4096\nend = 1\n";
	static const char noend[] = "0004000000abcd00 1 4096\n";
	static const char dup[] = "0004000000abcd00 1 4096\n0004000000abcd00 1 4096\nend = 1\n";
	RE(kitowned_parse((const uint8_t *)upper, sizeof upper - 1, &o), KR_OWNED_LIST_BAD, "upper-case hex is the fork's refusal");
	CHECK(o.count == 0, "refused leaves nothing owned");
	RE(kitowned_parse((const uint8_t *)noend, sizeof noend - 1, &o), KR_OWNED_LIST_BAD, "a file without its end line");
	RE(kitowned_parse((const uint8_t *)dup, sizeof dup - 1, &o), KR_OWNED_LIST_BAD, "a duplicate");
	RE(kitowned_parse(NULL, 0, &o), KR_OWNED_LIST_BAD, "an empty file");
	RE(kitowned_parse((const uint8_t *)good, sizeof good - 1, &o), KR_OK, "good");
	CHECK(kitowned_has(&o, hex64(OWNEDT)) == 1, "owned id found");
	CHECK(kitowned_has(&o, hex64(LISTED)) == 0, "other id not found");
	CHECK(kitowned_has(NULL, hex64(OWNEDT)) == 0, "no list owns nothing");
	/* the same function the fork uses: a line the fork refuses is refused here */
	{
		OwnedList f;
		CHECK(owned_parse((const uint8_t *)upper, sizeof upper - 1, &f) == -1, "the fork's own parser refuses it too");
	}
}

/* ---- the archive allow table (IP-e 4) ---- */
static void test_archives(void)
{
	static const uint32_t refused[] = {
		0x3u, 0x4u, 0x7u, 0x8u, 0xAu, 0x12345678u, 0x12345679u, 0x1234567Bu, 0x1234567Cu, 0x1234567Du, 0x1234567Eu,
		0x1234567Fu, 0x2345678Au, 0x2345678Eu, 0x567890ABu, 0x567890ACu, 0x567890ADu, 0x567890AEu, 0x567890AFu,
		0x567890B1u, 0x567890B4u, 0x0u, 0x1u, 0x2u, 0x5u, 0xBu, 0xFFFFFFFFu, 0x567890B0u, 0x567890B3u,
	};
	size_t i;
	uint64_t t = hex64(LISTED);
	for (i = 0; i < sizeof refused / sizeof refused[0]; i++) {
		char w[64];
		snprintf(w, sizeof w, "archive id 0x%X refused", (unsigned)refused[i]);
		RE(kitrules_archive_ok(refused[i], 1, t, t), KR_ARCHIVE_NOT_ALLOWED, w);
	}
	RE(kitrules_archive_ok(KITARCHIVE_USER_SAVEDATA, 1, hex64(OTHER), t), KR_ARCHIVE_NOT_ALLOWED, "another title's save");
	RE(kitrules_archive_ok(KITARCHIVE_USER_SAVEDATA, 0, t, t), KR_ARCHIVE_NOT_ALLOWED, "the save on a game card (SD only, N8)");
	RE(kitrules_archive_ok(KITARCHIVE_EXTDATA, 1, hex64(OTHER), t), KR_ARCHIVE_NOT_ALLOWED, "another title's extdata");
	RE(kitrules_archive_ok(KITARCHIVE_EXTDATA, 0, t, t), KR_ARCHIVE_NOT_ALLOWED, "extdata of a card title");
	RE(kitrules_archive_ok(KITARCHIVE_USER_SAVEDATA, 1, 0, t), KR_ARCHIVE_NOT_ALLOWED, "a save with no title");
	RE(kitrules_archive_ok(KITARCHIVE_SDMC, 1, t, t), KR_OK, "sdmc");
	RE(kitrules_archive_ok(KITARCHIVE_USER_SAVEDATA, 1, t, t), KR_OK, "own save on SD");
	RE(kitrules_archive_ok(KITARCHIVE_EXTDATA, 1, t, t), KR_OK, "own extdata on SD");
	CHECK(KITARCHIVE_SDMC == 0x9u && KITARCHIVE_USER_SAVEDATA == 0x567890B2u && KITARCHIVE_EXTDATA == 0x6u, "ids as libctru fs.h");
}

/* ---- the not-found table (N4, S2) ---- */
static void test_open_table(void)
{
	CHECK(kitrules_open_result(0xC8804478u) == KITOPEN_NONE, "0xC8804478 is none");
	CHECK(kitrules_open_result(0xC92044FAu) == KITOPEN_NONE, "0xC92044FA is none");
	CHECK(kitrules_open_result(0xC8804477u) == KITOPEN_FAILED, "one below is a failure");
	CHECK(kitrules_open_result(0xC8804479u) == KITOPEN_FAILED, "one above is a failure");
	CHECK(kitrules_open_result(0xC92044FBu) == KITOPEN_FAILED, "second code, near miss");
	CHECK(kitrules_open_result(0xC8A04554u) == KITOPEN_FAILED, "another FS code (not formatted, say)");
	CHECK(kitrules_open_result(0xE0E046BEu) == KITOPEN_FAILED, "a permission-shaped code");
	CHECK(kitrules_open_result(0xC8804470u) == KITOPEN_FAILED, "a not-mounted-shaped code");
	CHECK(kitrules_open_result(0xFFFFFFFFu) == KITOPEN_FAILED, "all ones");
	CHECK(kitrules_open_result(0x00000001u) == KITOPEN_OK, "a success summary bit (a positive result)");
	CHECK(kitrules_open_result(0u) == KITOPEN_OK, "zero is success");
	CHECK(kitrules_open_reason(KITOPEN_FAILED) == KR_ARCHIVE_OPEN_FAILED, "failure reason");
	CHECK(kitrules_open_reason(KITOPEN_NONE) == KR_OK && kitrules_open_reason(KITOPEN_OK) == KR_OK, "none and ok are not refusals");
}

static void test_extdata_id(void)
{
	kitreq r = mk(KITOP_EXT_OUT, LISTED);
	uint64_t id = 5;
	CHECK(kitrules_extdata_decide(&r, 0, 0, &id) == KITEXT_UNKNOWN, "no AM id and no manifest field is unknown");
	CHECK(kitrules_extdata_decide(&r, 1, 0, &id) == KITEXT_UNKNOWN, "AM answers id 0, no field: unknown (S2)");
	CHECK(kitrules_extdata_decide(&r, 0, 0x1234, &id) == KITEXT_UNKNOWN, "AM error with a stale id value: unknown");
	r.has_extdata = 1; strcpy(r.extdata, "none");
	CHECK(kitrules_extdata_decide(&r, 0, 0, &id) == KITEXT_NONE, "extdata=none with an AM error: none, no open");
	CHECK(kitrules_extdata_decide(&r, 1, 0x1234, &id) == KITEXT_NONE, "extdata=none wins over an AM id");
	r.has_extdata = 1; strcpy(r.extdata, "00000000000ABCDE");
	CHECK(kitrules_extdata_decide(&r, 0, 0, &id) == KITEXT_USE && id == 0xABCDEu, "a hex field is used");
	r.has_extdata = 0; r.extdata[0] = '\0';
	CHECK(kitrules_extdata_decide(&r, 1, 0x4321, &id) == KITEXT_USE && id == 0x4321u, "AM's id is used");
	r.has_extdata = 1; strcpy(r.extdata, "00000000");
	CHECK(kitrules_extdata_decide(&r, 1, 0x4321, &id) == KITEXT_UNKNOWN, "a malformed field is unknown, never AM's");
}

/* ---- plg:ldr ---- */
static void test_plg(void)
{
	RE(kitrules_plg_ok(3, 0), KR_PLG_COMMAND_REFUSED, "command 3");
	RE(kitrules_plg_ok(3, 1), KR_PLG_COMMAND_REFUSED, "command 3 persistent");
	RE(kitrules_plg_ok(4, 1), KR_PLG_PERSISTENT_REFUSED, "command 4 with persistent=1");
	RE(kitrules_plg_ok(4, 2), KR_PLG_PERSISTENT_REFUSED, "command 4 with any non-zero persistent");
	RE(kitrules_plg_ok(0, 0), KR_PLG_COMMAND_REFUSED, "command 0 is not on the list");
	RE(kitrules_plg_ok(1, 0), KR_PLG_COMMAND_REFUSED, "command 1 is not on the list");
	RE(kitrules_plg_ok(5, 0), KR_PLG_COMMAND_REFUSED, "command 5 is not on the list");
	RE(kitrules_plg_ok(0xFFFFFFFFu, 0), KR_PLG_COMMAND_REFUSED, "a wild command");
	RE(kitrules_plg_ok(2, 0), KR_OK, "command 2 (state read)");
	RE(kitrules_plg_ok(4, 0), KR_OK, "command 4 with persistent=0");
}

/* ---- each op's decision ---- */
static void test_decide_basics(void)
{
	kitreq r;
	kitverdict v;
	kitmod_scan s = small_scan();
	/* status: always */
	r = mk(KITOP_STATUS, NULL);
	RE(D(&r, NULL), KR_OK, "status");
	env.allow = NULL; env.allow_bad = 1; env.loader_on = 0; env.game_patching_on = 0;
	RE(D(&r, NULL), KR_OK, "status with a bad allow list, loader and patching off");
	reset_env();
	/* the op none and a stray op */
	r = mk(KITOP_NONE, NULL);
	RE(D(&r, NULL), KR_BAD_ARGUMENT, "KITOP_NONE");
	r = mk(KITOP__COUNT, NULL);
	RE(D(&r, NULL), KR_BAD_ARGUMENT, "an op out of range");
	RE(kitrules_decide(NULL, &r, NULL, &v), KR_BAD_ARGUMENT, "no env");
	RE(kitrules_decide(&env, NULL, NULL, &v), KR_BAD_ARGUMENT, "no request");
	/* a title that is not a hex id */
	r = mk(KITOP_SAVE_OUT, "nothex");
	RE(D(&r, NULL), KR_BAD_ARGUMENT, "title not 16 hex");
	r = mk(KITOP_SAVE_OUT, NULL);
	RE(D(&r, NULL), KR_BAD_ARGUMENT, "no title");

	/* save_out and ext_out: listed or owned (B3), not running */
	r = mk(KITOP_SAVE_OUT, OTHER);
	RE(D(&r, NULL), KR_TITLE_NOT_LISTED, "save_out of a title in neither list");
	r = mk(KITOP_EXT_OUT, OTHER);
	RE(D(&r, NULL), KR_TITLE_NOT_LISTED, "ext_out of a title in neither list");
	r = mk(KITOP_SAVE_OUT, LISTED);
	RE(D(&r, NULL), KR_OK, "save_out listed");
	r = mk(KITOP_SAVE_OUT, OWNEDT);
	RE(D(&r, NULL), KR_OK, "save_out owned (B3)");
	r = mk(KITOP_EXT_OUT, OWNEDT);
	RE(D(&r, NULL), KR_OK, "ext_out owned");
	r = mk(KITOP_SAVE_OUT, "0004000000abcdef");
	RE(D(&r, NULL), KR_OK, "lower-case title in the request");
	RUN[0] = hex64(LISTED); env.n_running = 1;
	r = mk(KITOP_SAVE_OUT, LISTED);
	RE(D(&r, NULL), KR_TITLE_RUNNING, "save_out of a running title (S5)");
	r = mk(KITOP_SAVE_OUT, "0004000000abcdef");
	RE(D(&r, NULL), KR_TITLE_RUNNING, "running, request in lower case");
	r = mk(KITOP_SAVE_OUT, OWNEDT);
	RE(D(&r, NULL), KR_OK, "another title running does not matter");
	env.n_running = 0;

	/* save_in, save_wipe, ext_in: listed only */
	{
		static const kitreq_op ops[] = { KITOP_SAVE_IN, KITOP_SAVE_WIPE, KITOP_EXT_IN };
		size_t i;
		for (i = 0; i < 3; i++) {
			r = mk(ops[i], OWNEDT);
			RE(D(&r, NULL), KR_TITLE_NOT_LISTED, "owned but not listed: refused");
			r = mk(ops[i], OTHER);
			RE(D(&r, NULL), KR_TITLE_NOT_LISTED, "in neither list");
			r = mk(ops[i], LISTED);
			RE(D(&r, NULL), KR_OK, "listed");
			r = mk(ops[i], BOTH);
			RE(D(&r, NULL), KR_OK, "listed and owned");
			env.n_running = 1; RUN[0] = hex64(LISTED);
			r = mk(ops[i], LISTED);
			RE(D(&r, NULL), KR_TITLE_RUNNING, "running");
			env.n_running = 0;
			env.allow = NULL; env.allow_bad = 1;
			r = mk(ops[i], LISTED);
			RE(D(&r, NULL), KR_ALLOW_LIST_BAD, "a refused allow file lists nothing, and says why");
			reset_env();
		}
	}
	/* a bad allow file does not stop an owned title's copy-out, but does stop a listed one */
	env.allow = NULL; env.allow_bad = 1;
	r = mk(KITOP_SAVE_OUT, OWNEDT);
	RE(D(&r, NULL), KR_OK, "save_out owned with a bad allow file");
	r = mk(KITOP_SAVE_OUT, LISTED);
	RE(D(&r, NULL), KR_ALLOW_LIST_BAD, "save_out listed with a bad allow file");
	reset_env();

	/* plugin_next: owned or listed, path, loader on */
	r = mk(KITOP_PLUGIN_NEXT, OTHER); strcpy(r.path, "/3ds-mcp/kit/plugins/a.3gx");
	RE(D(&r, NULL), KR_TITLE_NOT_LISTED, "plugin_next, title in neither list");
	r = mk(KITOP_PLUGIN_NEXT, OWNEDT); strcpy(r.path, "/3ds-mcp/kit/plugins/a.3gx");
	RE(D(&r, NULL), KR_OK, "plugin_next, owned");
	r = mk(KITOP_PLUGIN_NEXT, LISTED); strcpy(r.path, "/3ds-mcp/kit/plugins/sub/a.3gx");
	RE(D(&r, NULL), KR_OK, "plugin_next, listed, deeper path");
	strcpy(r.path, "/3ds-mcp/kit/plugins/../hb/a.3gx");
	RE(D(&r, NULL), KR_BAD_PATH, "plugin path by dot-dot");
	strcpy(r.path, "/3ds-mcp/kit/hb/a.3gx");
	RE(D(&r, NULL), KR_PATH_NOT_ALLOWED, "plugin path in the hb folder");
	strcpy(r.path, "/3ds-mcp/kit/plugins");
	RE(D(&r, NULL), KR_PATH_NOT_ALLOWED, "the plugins folder itself");
	strcpy(r.path, "/luma/plugins/default.3gx");
	RE(D(&r, NULL), KR_PATH_NOT_ALLOWED, "luma's own plugin folder");
	strcpy(r.path, "/3DS-MCP/KIT/PLUGINS/A.3GX");
	RE(D(&r, NULL), KR_OK, "plugin path in capitals");
	strcpy(r.path, "/3ds-mcp/kit/plugins/a.3gx");
	env.loader_on = 0;
	RE(D(&r, NULL), KR_LOADER_OFF, "loader off");
	reset_env();

	/* hbldr_target: path under /3ds-mcp/kit/hb/ */
	r = mk(KITOP_HBLDR_TARGET, NULL); strcpy(r.path, "/3ds-mcp/kit/hb/a.3dsx"); strcpy(r.argv, "x y");
	RE(D(&r, NULL), KR_OK, "hbldr_target");
	strcpy(r.path, "/3ds-mcp/kit/mods/a.3dsx");
	RE(D(&r, NULL), KR_PATH_NOT_ALLOWED, "hbldr_target outside hb");
	strcpy(r.path, "sdmc:/3ds-mcp/kit/hb/a.3dsx");
	RE(D(&r, NULL), KR_BAD_PATH, "hbldr_target with a device prefix");
	strcpy(r.path, "/3ds-mcp/kit/hb/../a.3dsx");
	RE(D(&r, NULL), KR_BAD_PATH, "hbldr_target by dot-dot");

	/* undo: a request needs no title; each title's running check is the function below */
	r = mk(KITOP_UNDO, NULL); r.seq = 3;
	RE(D(&r, NULL), KR_OK, "undo");
	RUN[0] = hex64(LISTED); env.n_running = 1;
	RE(kitrules_undo_title_ok(&env, hex64(LISTED)), KR_TITLE_RUNNING, "undo on a running title (S5)");
	RE(kitrules_undo_title_ok(&env, hex64(OWNEDT)), KR_OK, "undo on another title");
	env.n_running = 0;
	(void)s;
}

static void test_locale(void)
{
	kitreq r = mk(KITOP_LOCALE, LISTED);
	strcpy(r.region, "usa"); strcpy(r.language, "en");
	RE(D(&r, NULL), KR_OK, "locale usa en");
	strcpy(r.region, "jpn"); strcpy(r.language, "jp");
	RE(D(&r, NULL), KR_OK, "locale jpn jp");
	strcpy(r.region, "eur"); strcpy(r.language, "pt");
	RE(D(&r, NULL), KR_OK, "locale eur pt");
	strcpy(r.region, "usa"); strcpy(r.language, "xx");
	RE(D(&r, NULL), KR_BAD_ARGUMENT, "unknown language word");
	strcpy(r.region, "mars"); strcpy(r.language, "en");
	RE(D(&r, NULL), KR_BAD_ARGUMENT, "unknown region word");
	strcpy(r.region, "usa"); strcpy(r.language, "en");
	r.clear = 1;
	RE(D(&r, NULL), KR_OK, "clear");
	r.region[0] = r.language[0] = '\0';
	RE(D(&r, NULL), KR_OK, "clear alone");
	r.clear = 0;
	RE(D(&r, NULL), KR_BAD_ARGUMENT, "no words and no clear");
	r = mk(KITOP_LOCALE, OTHER); strcpy(r.region, "usa"); strcpy(r.language, "en");
	RE(D(&r, NULL), KR_TITLE_NOT_LISTED, "locale, neither list");
	r = mk(KITOP_LOCALE, OWNEDT); strcpy(r.region, "usa"); strcpy(r.language, "en");
	RE(D(&r, NULL), KR_OK, "locale, owned");
	RUN[0] = hex64(OWNEDT); env.n_running = 1;
	RE(D(&r, NULL), KR_TITLE_RUNNING, "locale on a running title (N10)");
	env.n_running = 0;
	env.game_patching_on = 0;
	RE(D(&r, NULL), KR_GAME_PATCHING_OFF, "locale needs game patching");
	reset_env();
}

static void test_mod_write(void)
{
	kitreq r = mk(KITOP_MOD_WRITE, LISTED);
	kitmod_scan s = small_scan();
	kitverdict v;
	strcpy(r.from, "/3ds-mcp/kit/mods/m1");
	RE(D(&r, &s), KR_OK, "a small mod, listed");
	RE(D(&r, NULL), KR_BAD_ARGUMENT, "mod_write without a scan");
	r.title[0] = '\0'; strcpy(r.title, OWNEDT);
	RE(D(&r, &s), KR_OK, "a small mod, owned");
	strcpy(r.title, OTHER);
	RE(D(&r, &s), KR_TITLE_NOT_LISTED, "neither list");
	strcpy(r.title, LISTED);
	/* from */
	strcpy(r.from, "/3ds-mcp/kit/mods");
	RE(D(&r, &s), KR_PATH_NOT_ALLOWED, "from is the mods folder itself");
	strcpy(r.from, "/3ds-mcp/kit/hb/m1");
	RE(D(&r, &s), KR_PATH_NOT_ALLOWED, "from outside mods");
	strcpy(r.from, "/luma/kit/saves/" LISTED "/2");
	RE(D(&r, &s), KR_PATH_NOT_ALLOWED, "from under /luma/kit (never bytes from a copy)");
	strcpy(r.from, "/3ds-mcp/kit/mods/../../../luma/config.ini");
	RE(D(&r, &s), KR_BAD_PATH, "from by dot-dot");
	strcpy(r.from, "/3ds-mcp/kit/mods/m1");
	/* running, patching */
	RUN[0] = hex64(LISTED); env.n_running = 1;
	RE(D(&r, &s), KR_TITLE_RUNNING, "mod_write on a running title (N10)");
	env.n_running = 0;
	env.game_patching_on = 0;
	RE(D(&r, &s), KR_GAME_PATCHING_OFF, "game patching off");
	env.game_patching_on = 1;
	/* the bounds (N10): the last passing value and the first refused one, each naming its bound */
	s = small_scan(); s.files = 256;
	RE(kitrules_decide(&env, &r, &s, &v), KR_OK, "256 files");
	s.files = 257;
	RE(kitrules_decide(&env, &r, &s, &v), KR_MOD_TOO_BIG, "257 files");
	CHECK(strcmp(v.bound, "files") == 0, "257 files names files");
	s.files = 0;
	RE(kitrules_decide(&env, &r, &s, &v), KR_BAD_ARGUMENT, "no files");
	s = small_scan(); s.max_dirs = 8;
	RE(D(&r, &s), KR_OK, "depth 8");
	s.max_dirs = 9;
	RE(kitrules_decide(&env, &r, &s, &v), KR_MOD_TOO_BIG, "depth 9");
	CHECK(strcmp(v.bound, "depth") == 0, "depth 9 names depth");
	s = small_scan(); s.max_rel_len = PLAT_PATH_MAX - 36u;   /* "/luma/titles/" + 16 + "/romfs/" */
	RE(D(&r, &s), KR_OK, "full target path of PLAT_PATH_MAX");
	s.max_rel_len = PLAT_PATH_MAX - 36u + 1u;
	RE(kitrules_decide(&env, &r, &s, &v), KR_MOD_TOO_BIG, "full target path one over");
	CHECK(strcmp(v.bound, "path") == 0, "path names path");
	s = small_scan(); s.total_bytes = 64u * 1024u * 1024u; s.free_bytes = 1000ull * 1024u * 1024u;
	RE(D(&r, &s), KR_OK, "64 MiB");
	s.total_bytes += 1;
	RE(kitrules_decide(&env, &r, &s, &v), KR_MOD_TOO_BIG, "64 MiB and a byte");
	CHECK(strcmp(v.bound, "bytes") == 0, "bytes names bytes");
	s = small_scan(); s.total_bytes = 10000; s.free_bytes = 10000u + 1024u * 1024u;
	RE(D(&r, &s), KR_OK, "free space is total plus 1 MiB exactly");
	s.free_bytes -= 1;
	RE(kitrules_decide(&env, &r, &s, &v), KR_MOD_TOO_BIG, "free space one byte short");
	CHECK(strcmp(v.bound, "space") == 0, "space names space");
	s = small_scan(); s.total_bytes = 64u * 1024u * 1024u; s.free_bytes = 0;
	RE(D(&r, &s), KR_MOD_TOO_BIG, "no free space at all");
	s = small_scan(); s.total_bytes = UINT64_MAX; s.free_bytes = UINT64_MAX;
	RE(D(&r, &s), KR_MOD_TOO_BIG, "a total that would overflow total plus 1 MiB");
	/* code.ips (rev2 B2, rev3 S4, S7): K10's build never lets a listed title through */
	s = small_scan(); s.has_code_ips = 1;
	r = mk(KITOP_MOD_WRITE, OWNEDT); strcpy(r.from, "/3ds-mcp/kit/mods/m1");
	RE(D(&r, &s), KR_OK, "code.ips for an owned title");
	r = mk(KITOP_MOD_WRITE, LISTED); strcpy(r.from, "/3ds-mcp/kit/mods/m1");
	RE(D(&r, &s), KR_CODE_IPS_NOT_OWNED, "code.ips for a listed title");
	r.ips_listed = 1;
	RE(D(&r, &s), KR_CODE_IPS_NOT_OWNED, "with the request key, still not owned (K10)");
	r = mk(KITOP_MOD_WRITE, MARKED); strcpy(r.from, "/3ds-mcp/kit/mods/m1"); r.ips_listed = 1;
	RE(D(&r, &s), KR_CODE_IPS_NOT_OWNED, "key and mark, K10's build: read, no effect");
	s.has_code_ips = 0;
	RE(D(&r, &s), KR_OK, "the same title without a code.ips file");
	s.has_code_ips = 1;
	env.code_ips_build = 1;
	r = mk(KITOP_MOD_WRITE, LISTED); strcpy(r.from, "/3ds-mcp/kit/mods/m1"); r.ips_listed = 1;
	RE(D(&r, &s), KR_CODE_IPS_NOT_MARKED, "K11-L build: key without the mark");
	r = mk(KITOP_MOD_WRITE, MARKED); strcpy(r.from, "/3ds-mcp/kit/mods/m1");
	RE(D(&r, &s), KR_CODE_IPS_NOT_MARKED, "K11-L build: mark without the key");
	r.ips_listed = 1;
	RE(D(&r, &s), KR_OK, "K11-L build: key and mark");
	r = mk(KITOP_MOD_WRITE, OWNEDT); strcpy(r.from, "/3ds-mcp/kit/mods/m1");
	RE(D(&r, &s), KR_OK, "K11-L build: owned needs neither");
	reset_env();
}

static void test_mod_target(void)
{
	char o[300];
	RE(kitrules_mod_target(LISTED, "romfs/a/b.bin", o, sizeof o), KR_OK, "romfs target");
	CHECK(strcmp(o, "/luma/titles/" LISTED "/romfs/a/b.bin") == 0, "romfs target text (case of the title kept)");
	RE(kitrules_mod_target(LISTED, "code.ips", o, sizeof o), KR_OK, "code.ips target");
	CHECK(strcmp(o, "/luma/titles/" LISTED "/code.ips") == 0, "code.ips target text");
	RE(kitrules_mod_target(LISTED, "CODE.IPS", o, sizeof o), KR_OK, "code.ips in capitals");
	RE(kitrules_mod_target(LISTED, "locale.txt", o, sizeof o), KR_PATH_NOT_ALLOWED, "locale.txt through a mod");
	RE(kitrules_mod_target(LISTED, "exheader.bin", o, sizeof o), KR_PATH_NOT_ALLOWED, "another file of the title folder");
	RE(kitrules_mod_target(LISTED, "romfs", o, sizeof o), KR_PATH_NOT_ALLOWED, "the romfs folder as a file");
	RE(kitrules_mod_target(LISTED, "romfs/../exheader.bin", o, sizeof o), KR_BAD_PATH, "dot-dot");
	RE(kitrules_mod_target(LISTED, "/romfs/a", o, sizeof o), KR_BAD_PATH, "absolute rel");
	RE(kitrules_mod_target(LISTED, "romfs//a", o, sizeof o), KR_BAD_PATH, "double slash");
	RE(kitrules_mod_target(LISTED, "romfs/a~1", o, sizeof o), KR_BAD_PATH, "short name");
	RE(kitrules_mod_target(LISTED, "romfs/a:b", o, sizeof o), KR_BAD_PATH, "colon");
	RE(kitrules_mod_target("nothex", "romfs/a", o, sizeof o), KR_BAD_ARGUMENT, "title not hex");
	RE(kitrules_mod_target(LISTED, "romfs/a", o, 10), KR_BAD_PATH, "buffer too small");
	{
		char rel[300];
		size_t n = 6;
		memcpy(rel, "romfs/", n);
		memset(rel + n, 'a', 219);
		rel[n + 219] = '\0';          /* "/luma/titles/" + 16 + "/romfs/" is 36 bytes, so 36 + 219 is 255 */
		RE(kitrules_mod_target(LISTED, rel, o, sizeof o), KR_OK, "target of exactly PLAT_PATH_MAX");
		rel[n + 219] = 'a'; rel[n + 220] = '\0';
		RE(kitrules_mod_target(LISTED, rel, o, sizeof o), KR_BAD_PATH, "target one over PLAT_PATH_MAX");
	}
}

/* ---- which ops undo at the start (S5) ---- */
static void test_op_class(void)
{
	CHECK(kitrules_op_undoes_at_start(KITOP_STATUS) == 0, "status touches nothing");
	CHECK(kitrules_op_undoes_at_start(KITOP_SAVE_OUT) == 0, "save_out");
	CHECK(kitrules_op_undoes_at_start(KITOP_EXT_OUT) == 0, "ext_out");
	CHECK(kitrules_op_undoes_at_start(KITOP_PLUGIN_NEXT) == 0, "plugin_next");
	CHECK(kitrules_op_undoes_at_start(KITOP_HBLDR_TARGET) == 0, "hbldr_target");
	CHECK(kitrules_op_undoes_at_start(KITOP_LOCALE) == 1, "locale");
	CHECK(kitrules_op_undoes_at_start(KITOP_MOD_WRITE) == 1, "mod_write");
	CHECK(kitrules_op_undoes_at_start(KITOP_SAVE_IN) == 1, "save_in");
	CHECK(kitrules_op_undoes_at_start(KITOP_SAVE_WIPE) == 1, "save_wipe");
	CHECK(kitrules_op_undoes_at_start(KITOP_EXT_IN) == 1, "ext_in");
	CHECK(kitrules_op_undoes_at_start(KITOP_UNDO) == 1, "undo");
	CHECK(kitrules_op_undoes_at_start(KITOP_NONE) == 0 && kitrules_op_undoes_at_start(KITOP__COUNT) == 0, "none and out of range");
}

/* ---- one request through the real parser into the rules ---- */
static void test_through_parser(void)
{
	static const char body[] = "KIT1\nop=save_in\nid=7\nrun=r1\ntitle=" OTHER "\ncopy=3\n"
		"manifest_sha=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n";
	char buf[512], tail[16];
	kitreq r;
	size_t n = strlen(body);
	uint32_t c = crc32_of((const uint8_t *)body, n);
	snprintf(tail, sizeof tail, "crc=%08lx\n", (unsigned long)c);
	memcpy(buf, body, n);
	memcpy(buf + n, tail, 13);
	CHECK(kitreq_parse((const uint8_t *)buf, n + 13, 7, &r) == KITREQ_OK, "the parser takes the request");
	RE(D(&r, NULL), KR_TITLE_NOT_LISTED, "the unlisted title is refused by the rules");
}

static void test_process_list_ok(void)
{
	const uint64_t l[3] = { 0x11ULL, 0x22ULL, 0x33ULL };
	const uint64_t self = 0x22ULL;
	CHECK(kitrules_process_list_ok(l, 3, 0, self) == 1, "a full list with the kit's own id is real");
	CHECK(kitrules_process_list_ok(l, 3, 1, self) == 0, "one process that could not be opened fails closed");
	CHECK(kitrules_process_list_ok(l, 0, 0, self) == 0, "an empty list is never real");
	CHECK(kitrules_process_list_ok(l, 1, 0, self) == 0, "a list without the kit's own id is never real");
	CHECK(kitrules_process_list_ok(NULL, 3, 0, self) == 0, "no list is never real");
}

int main(void)
{
	test_process_list_ok();
	reset_env();
	test_reason_words();
	test_path_norm();
	test_read_list();
	test_write_list();
	test_mkdir_and_rename();
	test_allow_parser();
	test_owned();
	test_archives();
	test_open_table();
	test_extdata_id();
	test_plg();
	reset_env();
	test_decide_basics();
	reset_env();
	test_locale();
	reset_env();
	test_mod_write();
	test_mod_target();
	test_op_class();
	reset_env();
	test_through_parser();
	printf("test_kitrules: %d checks, %d failed\n", g_checks, g_failed);
	return g_failed ? 1 : 0;
}
