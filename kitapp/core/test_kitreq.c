/* SPDX-License-Identifier: GPL-3.0-or-later
 * Host test of the kit request parser (KIT-PLAN 2.K10 "req-<n>.txt"; K10-0 review S1, S6, S8, N7). Every request is
 * built by a helper that appends the crc line, so each refusal below is the one fault the case plants. One literal
 * request carries a CRC taken from Python's zlib, so the helper cannot agree with a wrong CRC by itself.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "kitreq.h"
#include "../../rosalina-mcp/src/core/crc32.h"

static int g_failed;
static int g_checks;

#define CHECK(cond, what) do { g_checks++; if (!(cond)) { printf("FAIL %s (line %d)\n", what, __LINE__); g_failed++; } } while (0)

/* A heap copy of exactly n bytes with no terminator, so any read past n is an ASan/UBSan finding. */
static kitreq_reason parse_exact(const char *s, size_t n, uint32_t id, kitreq *r)
{
	char *p = malloc(n ? n : 1);
	kitreq_reason rc;
	if (n) memcpy(p, s, n);
	rc = kitreq_parse((const uint8_t *)p, n, id, r);
	free(p);
	return rc;
}

/* body is every byte before the crc line; this appends "crc=<8 hex>\n" over it. Returns the length. */
static size_t with_crc(char *out, size_t cap, const char *body, size_t blen)
{
	char tail[16];
	uint32_t c = crc32_of((const uint8_t *)body, blen);
	snprintf(tail, sizeof tail, "crc=%08lx\n", (unsigned long)c);
	if (blen + 13 > cap) { printf("test helper: buffer\n"); exit(2); }
	memcpy(out, body, blen);
	memcpy(out + blen, tail, 13);
	return blen + 13;
}

static kitreq_reason P(const char *body, uint32_t id, kitreq *r)
{
	char buf[8192];
	size_t n = with_crc(buf, sizeof buf, body, strlen(body));
	return parse_exact(buf, n, id, r);
}

#define EXPECT(body, id, want, what) do { kitreq r_; kitreq_reason got_ = P(body, id, &r_); \
	g_checks++; if (got_ != (want)) { printf("FAIL %s: got %s (%d) want %s\n", what, kitreq_reason_word(got_), (int)got_, \
	kitreq_reason_word(want)); g_failed++; } } while (0)

#define HEAD "KIT1\nop=status\nid=5\nrun=ab12\n"
static const char SHA64[] = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";

static void test_literal_vector(void)
{
	/* crc taken from Python zlib.crc32 of the bytes before the crc line */
	static const char a[] = HEAD "crc=db9dccf9\n";
	static const char b[] = "KIT1\nop=save_in\nid=12\nrun=r1\ntitle=0004000000ABCDEF\ncopy=3\n"
		"manifest_sha=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\nack_unsure=2\ncrc=fbcbf9e9\n";
	static const char bad[] = HEAD "crc=db9dccf8\n";
	kitreq r;
	CHECK(parse_exact(a, sizeof a - 1, 5, &r) == KITREQ_OK, "literal status request parses");
	CHECK(r.op == KITOP_STATUS && r.id == 5 && strcmp(r.run, "ab12") == 0 && !r.has_ack_unsure, "literal status fields");
	CHECK(parse_exact(b, sizeof b - 1, 12, &r) == KITREQ_OK, "literal save_in request parses");
	CHECK(r.op == KITOP_SAVE_IN && r.copy == 3 && r.has_ack_unsure && r.ack_unsure == 2, "literal save_in fields");
	CHECK(strcmp(r.title, "0004000000ABCDEF") == 0 && strcmp(r.manifest_sha, SHA64) == 0, "literal save_in strings");
	CHECK(parse_exact(bad, sizeof bad - 1, 5, &r) == KITREQ_BAD_CRC, "one wrong crc digit is refused");
}

static void test_ops_and_keys(void)
{
	kitreq r;
	const char *t = "title=0004000000ABCDEF\n";
	char b[1024];

	EXPECT(HEAD, 5, KITREQ_OK, "status");
	snprintf(b, sizeof b, HEAD "%s", t);
	EXPECT(b, 5, KITREQ_KEY_NOT_ALLOWED, "status takes no title");

	snprintf(b, sizeof b, "KIT1\nop=save_out\nid=5\nrun=ab12\n%s", t);
	EXPECT(b, 5, KITREQ_OK, "save_out");
	CHECK(P(b, 5, &r) == KITREQ_OK && r.op == KITOP_SAVE_OUT && strcmp(r.title, "0004000000ABCDEF") == 0, "save_out fields");
	EXPECT("KIT1\nop=save_out\nid=5\nrun=ab12\n", 5, KITREQ_MISSING_KEY, "save_out without a title");

	snprintf(b, sizeof b, "KIT1\nop=save_in\nid=5\nrun=ab12\n%scopy=9\nmanifest_sha=%s\n", t, SHA64);
	EXPECT(b, 5, KITREQ_OK, "save_in");
	snprintf(b, sizeof b, "KIT1\nop=save_in\nid=5\nrun=ab12\n%scopy=9\n", t);
	EXPECT(b, 5, KITREQ_MISSING_KEY, "save_in without manifest_sha");
	snprintf(b, sizeof b, "KIT1\nop=save_in\nid=5\nrun=ab12\n%smanifest_sha=%s\n", t, SHA64);
	EXPECT(b, 5, KITREQ_MISSING_KEY, "save_in without copy");

	snprintf(b, sizeof b, "KIT1\nop=save_wipe\nid=5\nrun=ab12\n%s", t);
	EXPECT(b, 5, KITREQ_OK, "save_wipe");
	snprintf(b, sizeof b, "KIT1\nop=save_wipe\nid=5\nrun=ab12\n%scopy=1\n", t);
	EXPECT(b, 5, KITREQ_KEY_NOT_ALLOWED, "save_wipe takes no copy");

	snprintf(b, sizeof b, "KIT1\nop=ext_out\nid=5\nrun=ab12\n%s", t);
	EXPECT(b, 5, KITREQ_OK, "ext_out");
	snprintf(b, sizeof b, "KIT1\nop=ext_out\nid=5\nrun=ab12\n%sextdata=none\n", t);
	CHECK(P(b, 5, &r) == KITREQ_OK && r.has_extdata && strcmp(r.extdata, "none") == 0, "ext_out extdata=none");
	snprintf(b, sizeof b, "KIT1\nop=ext_out\nid=5\nrun=ab12\n%sextdata=00048000F0000123\n", t);
	CHECK(P(b, 5, &r) == KITREQ_OK && strcmp(r.extdata, "00048000F0000123") == 0, "ext_out extdata=16 hex");
	snprintf(b, sizeof b, "KIT1\nop=ext_out\nid=5\nrun=ab12\n%sextdata=0004800\n", t);
	EXPECT(b, 5, KITREQ_BAD_VALUE, "extdata of 7 hex");
	snprintf(b, sizeof b, "KIT1\nop=ext_out\nid=5\nrun=ab12\n%sextdata=None\n", t);
	EXPECT(b, 5, KITREQ_BAD_VALUE, "extdata=None is not the word");
	snprintf(b, sizeof b, "KIT1\nop=ext_in\nid=5\nrun=ab12\n%scopy=2\nmanifest_sha=%s\nextdata=none\n", t, SHA64);
	EXPECT(b, 5, KITREQ_OK, "ext_in");
	snprintf(b, sizeof b, "KIT1\nop=ext_in\nid=5\nrun=ab12\n%scopy=2\n", t);
	EXPECT(b, 5, KITREQ_MISSING_KEY, "ext_in without manifest_sha");

	snprintf(b, sizeof b, "KIT1\nop=plugin_next\nid=5\nrun=ab12\n%spath=/3ds-mcp/kit/plugins/a.3gx\n", t);
	CHECK(P(b, 5, &r) == KITREQ_OK && r.op == KITOP_PLUGIN_NEXT && strcmp(r.path, "/3ds-mcp/kit/plugins/a.3gx") == 0, "plugin_next");
	snprintf(b, sizeof b, "KIT1\nop=plugin_next\nid=5\nrun=ab12\n%s", t);
	EXPECT(b, 5, KITREQ_MISSING_KEY, "plugin_next without path");

	snprintf(b, sizeof b, "KIT1\nop=locale\nid=5\nrun=ab12\n%sregion=eur\nlanguage=fr\n", t);
	CHECK(P(b, 5, &r) == KITREQ_OK && !r.clear && strcmp(r.region, "eur") == 0 && strcmp(r.language, "fr") == 0, "locale region+language");
	snprintf(b, sizeof b, "KIT1\nop=locale\nid=5\nrun=ab12\n%sclear=1\n", t);
	CHECK(P(b, 5, &r) == KITREQ_OK && r.clear, "locale clear=1");
	snprintf(b, sizeof b, "KIT1\nop=locale\nid=5\nrun=ab12\n%sclear=0\n", t);
	EXPECT(b, 5, KITREQ_BAD_VALUE, "locale clear=0");
	snprintf(b, sizeof b, "KIT1\nop=locale\nid=5\nrun=ab12\n%sregion=eur\n", t);
	EXPECT(b, 5, KITREQ_MISSING_KEY, "locale region without language");
	snprintf(b, sizeof b, "KIT1\nop=locale\nid=5\nrun=ab12\n%s", t);
	EXPECT(b, 5, KITREQ_MISSING_KEY, "locale with neither pair nor clear");
	snprintf(b, sizeof b, "KIT1\nop=locale\nid=5\nrun=ab12\n%sclear=1\nregion=eur\nlanguage=fr\n", t);
	EXPECT(b, 5, KITREQ_KEY_NOT_ALLOWED, "locale clear with a region");
	snprintf(b, sizeof b, "KIT1\nop=locale\nid=5\nrun=ab12\n%sregion=EUR\nlanguage=fr\n", t);
	EXPECT(b, 5, KITREQ_BAD_VALUE, "locale region upper case");

	snprintf(b, sizeof b, "KIT1\nop=mod_write\nid=5\nrun=ab12\n%sfrom=/3ds-mcp/kit/mods/a\n", t);
	CHECK(P(b, 5, &r) == KITREQ_OK && r.op == KITOP_MOD_WRITE && !r.ips_listed && strcmp(r.from, "/3ds-mcp/kit/mods/a") == 0, "mod_write");
	snprintf(b, sizeof b, "KIT1\nop=mod_write\nid=5\nrun=ab12\n%sfrom=/3ds-mcp/kit/mods/a\nips_listed=1\n", t);
	CHECK(P(b, 5, &r) == KITREQ_OK && r.ips_listed, "mod_write ips_listed=1");
	snprintf(b, sizeof b, "KIT1\nop=mod_write\nid=5\nrun=ab12\n%sfrom=/3ds-mcp/kit/mods/a\nips_listed=2\n", t);
	EXPECT(b, 5, KITREQ_BAD_VALUE, "ips_listed=2");
	snprintf(b, sizeof b, "KIT1\nop=plugin_next\nid=5\nrun=ab12\n%spath=/p\nips_listed=1\n", t);
	EXPECT(b, 5, KITREQ_KEY_NOT_ALLOWED, "ips_listed only on mod_write");

	EXPECT("KIT1\nop=undo\nid=5\nrun=ab12\nseq=7\n", 5, KITREQ_OK, "undo seq");
	CHECK(P("KIT1\nop=undo\nid=5\nrun=ab12\nseq=7\n", 5, &r) == KITREQ_OK && r.seq == 7 && !r.undo_all, "undo seq=7 fields");
	CHECK(P("KIT1\nop=undo\nid=5\nrun=ab12\nseq=all\n", 5, &r) == KITREQ_OK && r.undo_all, "undo seq=all");
	EXPECT("KIT1\nop=undo\nid=5\nrun=ab12\n", 5, KITREQ_MISSING_KEY, "undo without seq");
	EXPECT("KIT1\nop=undo\nid=5\nrun=ab12\nseq=ALL\n", 5, KITREQ_BAD_VALUE, "undo seq=ALL");
	EXPECT("KIT1\nop=undo\nid=5\nrun=ab12\nseq=0\n", 5, KITREQ_BAD_VALUE, "undo seq=0");
	EXPECT("KIT1\nop=undo\nid=5\nrun=ab12\nseq=07\n", 5, KITREQ_BAD_VALUE, "undo seq with a leading zero");
	EXPECT("KIT1\nop=undo\nid=5\nrun=ab12\nseq=-1\n", 5, KITREQ_BAD_VALUE, "undo seq negative");
	EXPECT("KIT1\nop=undo\nid=5\nrun=ab12\nseq=4294967295\n", 5, KITREQ_OK, "undo seq at the u32 maximum");
	EXPECT("KIT1\nop=undo\nid=5\nrun=ab12\nseq=4294967296\n", 5, KITREQ_BAD_VALUE, "undo seq past u32");
	EXPECT("KIT1\nop=undo\nid=5\nrun=ab12\nseq=99999999999999999999\n", 5, KITREQ_BAD_VALUE, "undo seq 20 digits");

	EXPECT("KIT1\nop=hbldr_target\nid=5\nrun=ab12\npath=/3ds-mcp/kit/hb/a.3dsx\nargv=one two\n", 5, KITREQ_OK, "hbldr_target");
	CHECK(P("KIT1\nop=hbldr_target\nid=5\nrun=ab12\npath=/3ds-mcp/kit/hb/a.3dsx\nargv=one two\n", 5, &r) == KITREQ_OK
	      && strcmp(r.argv, "one two") == 0, "hbldr_target argv keeps its space");
	EXPECT("KIT1\nop=hbldr_target\nid=5\nrun=ab12\npath=/3ds-mcp/kit/hb/a.3dsx\n", 5, KITREQ_MISSING_KEY, "hbldr_target without argv");
}

static void test_run_and_ack(void)
{
	kitreq r;
	char b[512];
	/* run= is required and 1..16 of [0-9a-z] (S1) */
	EXPECT("KIT1\nop=status\nid=5\n", 5, KITREQ_MISSING_KEY, "run missing");
	EXPECT("KIT1\nop=status\nid=5\nrun=\n", 5, KITREQ_BAD_VALUE, "run empty");
	EXPECT("KIT1\nop=status\nid=5\nrun=a\n", 5, KITREQ_OK, "run of 1");
	EXPECT("KIT1\nop=status\nid=5\nrun=0123456789abcdef\n", 5, KITREQ_OK, "run of 16");
	EXPECT("KIT1\nop=status\nid=5\nrun=0123456789abcdefg\n", 5, KITREQ_BAD_VALUE, "run of 17");
	EXPECT("KIT1\nop=status\nid=5\nrun=AB\n", 5, KITREQ_BAD_VALUE, "run upper case");
	EXPECT("KIT1\nop=status\nid=5\nrun=a_b\n", 5, KITREQ_BAD_VALUE, "run with underscore");
	EXPECT("KIT1\nop=status\nid=5\nrun=a b\n", 5, KITREQ_BAD_VALUE, "run with space");
	CHECK(P("KIT1\nop=status\nid=5\nrun=0123456789abcdef\n", 5, &r) == KITREQ_OK && strlen(r.run) == 16, "run of 16 kept whole");

	/* ack_unsure= (S8): optional, on any op, a seq */
	CHECK(P(HEAD, 5, &r) == KITREQ_OK && !r.has_ack_unsure && r.ack_unsure == 0, "no ack_unsure by default");
	EXPECT(HEAD "ack_unsure=3\n", 5, KITREQ_OK, "ack_unsure on status");
	CHECK(P(HEAD "ack_unsure=3\n", 5, &r) == KITREQ_OK && r.has_ack_unsure && r.ack_unsure == 3, "ack_unsure value");
	snprintf(b, sizeof b, "KIT1\nop=save_out\nid=5\nrun=ab12\ntitle=0004000000ABCDEF\nack_unsure=4294967295\n");
	CHECK(P(b, 5, &r) == KITREQ_OK && r.ack_unsure == 4294967295u, "ack_unsure on save_out, u32 maximum");
	EXPECT("KIT1\nop=undo\nid=5\nrun=ab12\nseq=all\nack_unsure=3\n", 5, KITREQ_OK, "ack_unsure on undo");
	EXPECT(HEAD "ack_unsure=0\n", 5, KITREQ_BAD_VALUE, "ack_unsure=0");
	EXPECT(HEAD "ack_unsure=all\n", 5, KITREQ_BAD_VALUE, "ack_unsure=all");
	EXPECT(HEAD "ack_unsure=\n", 5, KITREQ_BAD_VALUE, "ack_unsure empty");
	EXPECT(HEAD "ack_unsure=4294967296\n", 5, KITREQ_BAD_VALUE, "ack_unsure past u32");
	EXPECT(HEAD "ack_unsure=3\nack_unsure=3\n", 5, KITREQ_REPEATED_KEY, "ack_unsure twice");

	/* id= equals the file's n */
	EXPECT(HEAD, 6, KITREQ_ID_MISMATCH, "id differs from the file's n");
	EXPECT("KIT1\nop=status\nid=05\nrun=ab\n", 5, KITREQ_BAD_VALUE, "id with a leading zero");
	EXPECT("KIT1\nop=status\nid=0\nrun=ab\n", 0, KITREQ_BAD_VALUE, "id 0");
	EXPECT("KIT1\nop=status\nrun=ab\n", 5, KITREQ_MISSING_KEY, "id missing");
	CHECK(P("KIT1\nop=status\nid=4294967295\nrun=ab\n", 4294967295u, &r) == KITREQ_OK && r.id == 4294967295u, "id at the u32 maximum");
}

static void test_unknown_and_repeated(void)
{
	char b[512];
	EXPECT(HEAD "color=red\n", 5, KITREQ_UNKNOWN_KEY, "unknown key");
	EXPECT(HEAD "Title=1\n", 5, KITREQ_UNKNOWN_KEY, "key match is exact (case)");
	EXPECT(HEAD "ack_unsure =3\n", 5, KITREQ_UNKNOWN_KEY, "key with a space before =");
	EXPECT(HEAD "=3\n", 5, KITREQ_BAD_LINE, "empty key");
	EXPECT(HEAD "noequals\n", 5, KITREQ_BAD_LINE, "line without =");
	EXPECT(HEAD "\n", 5, KITREQ_BAD_LINE, "blank line");
	EXPECT("KIT1\nop=status\nop=status\nid=5\nrun=ab\n", 5, KITREQ_REPEATED_KEY, "op twice");
	EXPECT("KIT1\nop=status\nid=5\nid=5\nrun=ab\n", 5, KITREQ_REPEATED_KEY, "id twice");
	EXPECT("KIT1\nop=status\nid=5\nrun=ab\nrun=ab\n", 5, KITREQ_REPEATED_KEY, "run twice");
	snprintf(b, sizeof b, "KIT1\nop=save_out\nid=5\nrun=ab\ntitle=0004000000ABCDEF\ntitle=0004000000ABCDEF\n");
	EXPECT(b, 5, KITREQ_REPEATED_KEY, "title twice");
	EXPECT("KIT1\nop=bogus\nid=5\nrun=ab\n", 5, KITREQ_UNKNOWN_OP, "unknown op");
	EXPECT("KIT1\nop=STATUS\nid=5\nrun=ab\n", 5, KITREQ_UNKNOWN_OP, "op is case sensitive");
	EXPECT("KIT1\nop=\nid=5\nrun=ab\n", 5, KITREQ_UNKNOWN_OP, "empty op");
	EXPECT("KIT1\nop=status \nid=5\nrun=ab\n", 5, KITREQ_UNKNOWN_OP, "op with a trailing space");
	EXPECT("KIT1\nid=5\nrun=ab\n", 5, KITREQ_MISSING_KEY, "op missing");
	/* S6: K20 is parked, so codes_put is an unknown op even with every key a future one would carry */
	EXPECT("KIT1\nop=codes_put\nid=5\nrun=ab\n", 5, KITREQ_UNKNOWN_OP, "codes_put is an unknown op (S6)");
	EXPECT("KIT1\nop=codes_put\nid=5\nrun=ab\ntitle=0004000000ABCDEF\n", 5, KITREQ_UNKNOWN_OP, "codes_put with a title (S6)");
	EXPECT("KIT1\nop=codes_put\nid=5\nrun=ab\ntitle=0004000000ABCDEF\ncodes=x\n", 5, KITREQ_UNKNOWN_KEY, "codes= is not a key while K20 is parked");
	/* title is 16 hex */
	EXPECT("KIT1\nop=save_out\nid=5\nrun=ab\ntitle=0004000000ABCDE\n", 5, KITREQ_BAD_VALUE, "title of 15 hex");
	EXPECT("KIT1\nop=save_out\nid=5\nrun=ab\ntitle=0004000000ABCDEFF\n", 5, KITREQ_BAD_VALUE, "title of 17 hex");
	EXPECT("KIT1\nop=save_out\nid=5\nrun=ab\ntitle=0004000000ABCDEG\n", 5, KITREQ_BAD_VALUE, "title with a non-hex digit");
	EXPECT("KIT1\nop=save_out\nid=5\nrun=ab\ntitle=0004000000abcdef\n", 5, KITREQ_OK, "title in lower case");
	EXPECT("KIT1\nop=save_in\nid=5\nrun=ab\ntitle=0004000000ABCDEF\ncopy=1\nmanifest_sha=aaaa\n", 5, KITREQ_BAD_VALUE, "manifest_sha of 4 hex");
}

static void test_framing(void)
{
	kitreq r;
	char b[8192];
	char body[8192];
	size_t n, i;

	/* empty, null, size */
	CHECK(kitreq_parse(NULL, 0, 5, &r) == KITREQ_EMPTY, "NULL with length 0 is empty");
	CHECK(parse_exact("", 0, 5, &r) == KITREQ_EMPTY, "empty file");
	memset(b, 'x', 4096);
	CHECK(parse_exact(b, 4096, 5, &r) != KITREQ_TOO_BIG, "4096 bytes are read, not refused for size");
	CHECK(parse_exact(b, 4097, 5, &r) == KITREQ_TOO_BIG, "4097 bytes are too big");
	memset(b, 'x', 8000);
	CHECK(parse_exact(b, 8000, 5, &r) == KITREQ_TOO_BIG, "8000 bytes are too big");

	/* magic */
	EXPECT("KIT2\nop=status\nid=5\nrun=ab\n", 5, KITREQ_BAD_MAGIC, "KIT2");
	EXPECT("op=status\nKIT1\nid=5\nrun=ab\n", 5, KITREQ_BAD_MAGIC, "magic not first");
	EXPECT("kit1\nop=status\nid=5\nrun=ab\n", 5, KITREQ_BAD_MAGIC, "kit1 lower case");
	EXPECT("KIT1 \nop=status\nid=5\nrun=ab\n", 5, KITREQ_BAD_MAGIC, "magic with a trailing space");

	/* bytes: NUL, high bit, control, CR, BOM */
	EXPECT("KIT1\nop=status\nid=5\nrun=a\x01" "b\n", 5, KITREQ_BAD_BYTE, "control byte");
	EXPECT("KIT1\nop=status\nid=5\nrun=a\tb\n", 5, KITREQ_BAD_BYTE, "tab");
	EXPECT("KIT1\r\nop=status\r\nid=5\r\nrun=ab\r\n", 5, KITREQ_BAD_BYTE, "CRLF lines");
	EXPECT("KIT1\nop=status\nid=5\nrun=a\x7f" "b\n", 5, KITREQ_BAD_BYTE, "DEL");
	EXPECT("KIT1\nop=status\nid=5\nrun=a\xc3\xa9\n", 5, KITREQ_NON_ASCII, "UTF-8 byte");
	EXPECT("\xef\xbb\xbfKIT1\nop=status\nid=5\nrun=ab\n", 5, KITREQ_NON_ASCII, "a BOM");
	{
		/* a NUL inside the file, the crc over every byte including it, so only the NUL is wrong */
		static const char z[] = "KIT1\nop=status\nid=5\nrun=a\0b\n";
		n = with_crc(b, sizeof b, z, sizeof z - 1);
		CHECK(parse_exact(b, n, 5, &r) == KITREQ_NUL_BYTE, "a NUL byte");
	}
	/* the line number is named */
	P("KIT1\nop=status\nid=5\nrun=a\x01" "b\n", 5, &r);
	CHECK(r.err_line == 4, "a bad byte on line 4 names line 4");
	P(HEAD "color=red\n", 5, &r);
	CHECK(r.err_line == 5, "an unknown key on line 5 names line 5");
	P("KIT2\nop=status\n", 5, &r);
	CHECK(r.err_line == 1, "bad magic names line 1");

	/* line length: 256 bytes without the LF are allowed, 257 refused, before any value is read */
	{
		char line[400];
		size_t k;
		strcpy(line, "path=");
		for (k = 5; k < 256; k++) line[k] = 'a';
		line[256] = 0;
		snprintf(body, sizeof body, "KIT1\nop=hbldr_target\nid=5\nrun=ab\n%s\nargv=x\n", line);
		CHECK(strlen(line) == 256, "test line is 256 bytes");
		EXPECT(body, 5, KITREQ_BAD_VALUE, "a 256-byte path line is read (its path is not under the allowed form)");
		line[256] = 'a';
		line[257] = 0;
		snprintf(body, sizeof body, "KIT1\nop=hbldr_target\nid=5\nrun=ab\n%s\nargv=x\n", line);
		EXPECT(body, 5, KITREQ_LINE_TOO_LONG, "a 257-byte line");
		(void)P(body, 5, &r);
		CHECK(r.err_line == 5, "the long line is named");
		/* a 250-char path (255 bytes line) is fine when it starts with / */
		strcpy(line, "path=/");
		for (k = 6; k < 255; k++) line[k] = 'a';
		line[255] = 0;
		snprintf(body, sizeof body, "KIT1\nop=hbldr_target\nid=5\nrun=ab\n%s\nargv=x\n", line);
		EXPECT(body, 5, KITREQ_OK, "a 255-byte path line with an absolute path");
	}
	/* a long argv value stops at its own bound, and a long unknown line is a long line first */
	{
		char long_argv[400];
		memset(long_argv, 'a', sizeof long_argv);
		memcpy(long_argv, "argv=", 5);
		long_argv[205] = 0;  /* 200 chars after "argv=" */
		snprintf(body, sizeof body, "KIT1\nop=hbldr_target\nid=5\nrun=ab\npath=/p\n%s\n", long_argv);
		EXPECT(body, 5, KITREQ_OK, "argv of 200 chars");
		long_argv[206 - 1] = 'a';
		long_argv[206] = 0;
		snprintf(body, sizeof body, "KIT1\nop=hbldr_target\nid=5\nrun=ab\npath=/p\n%s\n", long_argv);
		EXPECT(body, 5, KITREQ_BAD_VALUE, "argv of 201 chars");
	}

	/* the crc line: missing, not last, bad format, bad value, lower and upper case, covers every earlier byte */
	{
		static const char nocrc[] = HEAD;
		CHECK(parse_exact(nocrc, sizeof nocrc - 1, 5, &r) == KITREQ_CRC_MISSING, "no crc line");
	}
	{
		static const char nolf[] = HEAD "crc=db9dccf9";
		CHECK(parse_exact(nolf, sizeof nolf - 1, 5, &r) == KITREQ_NO_FINAL_LF, "last line without its LF");
	}
	{
		static const char after[] = HEAD "crc=db9dccf9\nrun=zz\n";
		CHECK(parse_exact(after, sizeof after - 1, 5, &r) == KITREQ_CRC_MISSING, "a line after the crc line");
	}
	{
		static const char mid[] = "KIT1\nop=status\ncrc=00000000\nid=5\nrun=ab\ncrc=00000000\n";
		CHECK(parse_exact(mid, sizeof mid - 1, 5, &r) == KITREQ_CRC_NOT_LAST, "a crc line in the middle");
	}
	{
		static const char shortc[] = HEAD "crc=db9dccf\n";
		static const char longc[] = HEAD "crc=db9dccf90\n";
		static const char nonhex[] = HEAD "crc=db9dccfg\n";
		static const char upper[] = HEAD "crc=DB9DCCF9\n";
		static const char sp[] = HEAD "crc= db9dccf9\n";
		CHECK(parse_exact(shortc, sizeof shortc - 1, 5, &r) == KITREQ_BAD_CRC_FORMAT, "crc of 7 hex");
		CHECK(parse_exact(longc, sizeof longc - 1, 5, &r) == KITREQ_BAD_CRC_FORMAT, "crc of 9 hex");
		CHECK(parse_exact(nonhex, sizeof nonhex - 1, 5, &r) == KITREQ_BAD_CRC_FORMAT, "crc with g");
		CHECK(parse_exact(upper, sizeof upper - 1, 5, &r) == KITREQ_OK, "crc in upper case is accepted");
		CHECK(parse_exact(sp, sizeof sp - 1, 5, &r) == KITREQ_BAD_CRC_FORMAT, "crc with a leading space");
	}
	/* a byte changed anywhere before the crc line is a bad crc, wherever it is */
	n = with_crc(b, sizeof b, "KIT1\nop=undo\nid=5\nrun=ab12\nseq=7\n", strlen("KIT1\nop=undo\nid=5\nrun=ab12\nseq=7\n"));
	CHECK(parse_exact(b, n, 5, &r) == KITREQ_OK, "base request for the byte flips");
	for (i = 0; i + 13 < n; i++) {
		char c[256];
		memcpy(c, b, n);
		c[i] = (char)(c[i] == 'x' ? 'y' : 'x');
		if (c[i] == '\n' || b[i] == '\n') continue;  /* a changed LF changes the line structure, a different refusal */
		CHECK(parse_exact(c, n, 5, &r) != KITREQ_OK, "a changed byte never parses");
	}
	{
		char c[256];
		memcpy(c, b, n);
		c[5] ^= 0x01;  /* 'o' of op */
		CHECK(parse_exact(c, n, 5, &r) == KITREQ_BAD_CRC || parse_exact(c, n, 5, &r) == KITREQ_UNKNOWN_KEY, "a flipped byte in a key name is refused");
	}
	{
		/* the crc is checked before the keys: an unknown key with a wrong crc is a bad crc */
		static const char wrong[] = HEAD "color=red\ncrc=00000000\n";
		CHECK(parse_exact(wrong, sizeof wrong - 1, 5, &r) == KITREQ_BAD_CRC, "bad crc wins over an unknown key");
	}

	/* every truncation of a valid request is refused, none aborts, none reads past its length */
	for (i = 0; i < n; i++)
		CHECK(parse_exact(b, i, 5, &r) != KITREQ_OK, "a truncated request never parses");
}

static void test_reason_words(void)
{
	int i;
	char seen[KITREQ__COUNT][24];
	CHECK(strcmp(kitreq_reason_word(KITREQ_OK), "ok") == 0, "ok word");
	for (i = 0; i < KITREQ__COUNT; i++) {
		const char *w = kitreq_reason_word((kitreq_reason)i);
		int j, ok = w && w[0] && strlen(w) < 24;
		CHECK(ok, "every reason has a short word");
		if (!ok) continue;
		strcpy(seen[i], w);
		for (j = 0; j < i; j++) CHECK(strcmp(seen[j], w) != 0, "reason words are distinct");
	}
	CHECK(strcmp(kitreq_reason_word((kitreq_reason)KITREQ__COUNT), "unknown") == 0, "out of range word");
	CHECK(strcmp(kitreq_reason_word((kitreq_reason)-1), "unknown") == 0, "negative word");
	CHECK(strcmp(kitreq_op_name(KITOP_SAVE_IN), "save_in") == 0, "op name");
	CHECK(strcmp(kitreq_op_name(KITOP_NONE), "") == 0, "no op name");
}

static void test_failure_leaves_no_op(void)
{
	kitreq r;
	/* a refused request never reports an op to act on, whatever it parsed before the fault */
	P("KIT1\nop=save_out\nid=5\nrun=ab\ntitle=zz\n", 5, &r);
	CHECK(r.op == KITOP_NONE, "a refused request carries no op");
	P(HEAD "color=red\n", 5, &r);
	CHECK(r.op == KITOP_NONE, "an unknown-key request carries no op");
	{
		char buf[256];
		size_t n = with_crc(buf, sizeof buf, HEAD, strlen(HEAD));
		CHECK(kitreq_parse((const uint8_t *)buf, n, 5, NULL) == KITREQ_OK, "a NULL result pointer only validates");
	}
}

int main(void)
{
	test_literal_vector();
	test_ops_and_keys();
	test_run_and_ack();
	test_unknown_and_repeated();
	test_framing();
	test_reason_words();
	test_failure_leaves_no_op();
	printf("test_kitreq: %d checks, %d failed\n", g_checks, g_failed);
	return g_failed ? 1 : 0;
}
