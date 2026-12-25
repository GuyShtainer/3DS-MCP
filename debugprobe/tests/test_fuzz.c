/* SPDX-License-Identifier: GPL-3.0-or-later */
/* 10^6-iteration fuzz of the request parser and the file-name (marker) parser, with exact-size heap buffers so the
   sanitizers see any read past the end. Plus the path builder and the plain-case edges. */
#include "rig.h"

#ifndef FUZZ_ITERS
#define FUZZ_ITERS 1000000
#endif

static uint64_t rs = 0x9E3779B97F4A7C15ull;
static uint32_t rnd32(void)
{
	rs ^= rs << 13;
	rs ^= rs >> 7;
	rs ^= rs << 17;
	return (uint32_t)(rs >> 16);
}

/* cmd 14's rules, written a second time on purpose */
static int sense_in_range(uint32_t arg)
{
	uint32_t lid = arg & 3u, head = (arg >> 2) & 3u, secs = (arg >> 8) & 0xFFu;
	return (arg & 0xFFFF00F0u) == 0u && head <= 2u && (lid | head) != 0u && (lid == 1u || lid == 2u ? secs >= 1u && secs <= 120u : secs == 0u);
}

static void test_fuzz_request_parser(void)
{
	long i, ok = 0, bad = 0, ok_by_error[8] = {0};
	for (i = 0; i < FUZZ_ITERS; i++) {
		uint32_t mode = rnd32() % 10, len = 64, k;
		uint8_t *buf;
		mcpprobe_req rq, rb, parsed;
		uint8_t clean[64];
		int rc;

		/* a valid request to mutate from */
		memset(&rq, 0, sizeof rq);
		rq.cmd = (uint8_t)(rnd32() % 7);
		if (rq.cmd == 5) {
			rq.cmd = MCPPROBE_CMD_SENSE;
		}
		if (rq.cmd == 6) {
			rq.cmd = MCPPROBE_CMD_FEED;
		}
		rq.session = rnd32() | 1u;
		rq.seq = rnd32() | 1u;
		rq.nonce = rq.cmd == MCPPROBE_CMD_HELLO && rnd32() % 2 ? 0u : rnd32();
		if (rq.cmd == MCPPROBE_CMD_HUSH) {
			rq.arg = 1 + rnd32() % 600;
		}
		if (rq.cmd == MCPPROBE_CMD_SENSE) {
			rq.arg = 2u << 2; /* headset in */
		}
		if (rq.cmd == MCPPROBE_CMD_FEED) {
			rq.arg = (uint32_t)MCPPROBE_FEED_MIC << MCPPROBE_FEED_KIND_SHIFT | (rnd32() % 0x20000u);
		}
		if (rq.cmd == MCPPROBE_CMD_FRAME) {
			rq.screen = (uint8_t)(rnd32() % 4);
			rq.eye = (uint8_t)(rnd32() % 4);
		}
		mcpprobe_req_build(clean, &rq);

		if (mode < 4) { /* purely random, any length near 64 */
			len = rnd32() % 4 == 0 ? rnd32() % 100 : 64;
			buf = malloc(len > 0 ? len : 1);
			for (k = 0; k < len; k++) {
				buf[k] = (uint8_t)rnd32();
			}
			if (len >= 4 && rnd32() % 2) {
				memcpy(buf, "MCPQ", 4);
			}
		} else { /* a valid request with a few mutated bytes; half the time the CRC is repaired */
			buf = malloc(64);
			memcpy(buf, clean, 64);
			if (mode >= 6) {
				uint32_t n = 1 + rnd32() % 3;
				while (n--) {
					buf[rnd32() % 64] = (uint8_t)rnd32();
				}
				if (rnd32() % 2) {
					mcpprobe_put_u32(buf + 0x3C, mcpprobe_crc32(0, buf, 0x3C));
				}
			}
		}
		rc = mcpprobe_req_parse(buf, len, &parsed);
		if (rc == MCPPROBE_REQ_OK) {
			ok++;
			/* an accepted record rebuilds to the very same bytes, and every accepted field is in range */
			rb = parsed;
			{
				uint8_t again[64];
				mcpprobe_req_build(again, &rb);
				if (len != 64 || memcmp(again, buf, 64) != 0) {
					CHECK(0 && "accepted request does not round-trip");
				}
			}
			CHECK(parsed.session != 0 && parsed.seq != 0 && parsed.cmd <= MCPPROBE_CMD_FEED);
			CHECK(parsed.cmd == MCPPROBE_CMD_HUSH ? (parsed.arg >= 1 && parsed.arg <= 600)
			: (parsed.cmd == MCPPROBE_CMD_IDLE || parsed.cmd == MCPPROBE_CMD_HASH_SCREENS) ? parsed.arg <= 1
			: (parsed.cmd == MCPPROBE_CMD_DUMP_FRAMES || parsed.cmd == MCPPROBE_CMD_DUMP_TOUCHES) ? parsed.arg <= MCPPROBE_DUMP_MAX_ARG
			: parsed.cmd == MCPPROBE_CMD_SOUND ? ((parsed.arg & 0xFFFFu) <= MCPPROBE_SND_SECONDS_MAX && (parsed.arg >> 16) <= 2u)
			: (parsed.cmd == MCPPROBE_CMD_SCRIPT || parsed.cmd == MCPPROBE_CMD_RECORD) ? (parsed.arg >= 1 && parsed.arg <= 36000)
			: parsed.cmd == MCPPROBE_CMD_SENSE ? sense_in_range(parsed.arg)
			: parsed.cmd == MCPPROBE_CMD_FEED ? ((parsed.arg >> 30) == 1u || (parsed.arg >> 30) == 2u)
			: parsed.arg == 0);
			CHECK(parsed.cmd == MCPPROBE_CMD_FRAME || (parsed.screen == 0 && parsed.eye == 0));
			CHECK(parsed.cmd != MCPPROBE_CMD_HELLO || parsed.nonce == 0);
		} else {
			bad++;
			CHECK(rc < 0 && rc >= MCPPROBE_REQ_E_FIELD);
			ok_by_error[-rc]++;
		}
		free(buf);
	}
	CHECK(ok > FUZZ_ITERS / 10);
	CHECK(bad > FUZZ_ITERS / 10);
	{
		int e;
		for (e = 1; e <= 7; e++) {
			CHECK(ok_by_error[e] > 0); /* every rejection reason was hit */
		}
	}
	printf("    request parser: %ld accepted, %ld rejected\n", ok, bad);
}

static const char alphabet[] = "0123456789abcdefABCDEFgGxX-._ /\\:go-req-rsp-bin.tmp";

static void gen_valid_name(char *out, uint32_t pick)
{
	uint32_t s = rnd32(), q = rnd32(), e = rnd32(), c = rnd32();
	switch (pick % 5) {
	case 0: mcpprobe_name_format(out, 64, MCPPROBE_NAME_REQ, s, q, 0, 0); break;
	case 1: mcpprobe_name_format(out, 64, MCPPROBE_NAME_RSP, s, q, 0, 0); break;
	case 2: mcpprobe_name_format(out, 64, MCPPROBE_NAME_TMP, s, q, 0, 0); break;
	case 3: mcpprobe_name_format(out, 64, MCPPROBE_NAME_GO, s, q, e, c); break;
	default: mcpprobe_name_format(out, 64, MCPPROBE_NAME_BOOT, 0, 0, 0, 0); break;
	}
}

static void test_fuzz_name_parser(void)
{
	long i, known = 0, foreign = 0;
	for (i = 0; i < FUZZ_ITERS; i++) {
		char valid[64];
		uint32_t mode = rnd32() % 10, len, k;
		char *name;
		mcpprobe_name n;
		int kind;

		gen_valid_name(valid, rnd32());
		len = (uint32_t)strlen(valid);
		if (mode < 3) { /* random bytes (never NUL inside), random length */
			len = rnd32() % 50;
			name = malloc(len + 1);
			for (k = 0; k < len; k++) {
				name[k] = (char)(1 + rnd32() % 255);
			}
		} else if (mode < 5) { /* a random string from the alphabet of the grammar */
			len = rnd32() % 45;
			name = malloc(len + 1);
			for (k = 0; k < len; k++) {
				name[k] = alphabet[rnd32() % (sizeof alphabet - 1)];
			}
		} else { /* a valid name with 0..3 mutations, possibly truncated or extended */
			uint32_t m = mode == 5 ? 0 : rnd32() % 4;
			name = malloc(len + 3);
			memcpy(name, valid, len);
			while (m--) {
				name[rnd32() % len] = alphabet[rnd32() % (sizeof alphabet - 1)];
			}
			if (rnd32() % 8 == 0 && len > 1) {
				len -= 1 + rnd32() % 2;
			} else if (rnd32() % 8 == 0) {
				name[len++] = 'a';
			}
		}
		name[len] = '\0';
		kind = mcpprobe_name_parse(name, &n);
		if (kind != MCPPROBE_NAME_FOREIGN) {
			char again[64];
			int l2 = mcpprobe_name_format(again, sizeof again, kind, n.session, n.seq, n.exp, n.crc);
			known++;
			/* a name the parser knows formats back to exactly itself: lower-case hex only, exact length */
			CHECK(l2 == (int)strlen(name) && strcmp(again, name) == 0);
			CHECK_EQ(n.kind, kind);
		} else {
			foreign++;
			CHECK(n.session == 0 && n.seq == 0 && n.exp == 0 && n.crc == 0);
		}
		/* the path builder accepts exactly the known names, and nothing escapes the folder */
		{
			char path[128];
			int pl = mcpprobe_path_file(path, sizeof path, "ABCD_efg", name);
			if (kind == MCPPROBE_NAME_FOREIGN) {
				CHECK_EQ(pl, -1);
			} else {
				CHECK(pl > 0 && strncmp(path, MCPPROBE_ROOT "ABCD_efg/", strlen(MCPPROBE_ROOT) + 9) == 0);
				CHECK(strstr(path + strlen(MCPPROBE_ROOT), "..") == NULL);
				CHECK(strchr(path + strlen(MCPPROBE_ROOT "ABCD_efg/"), '/') == NULL);
			}
		}
		free(name);
	}
	CHECK(known > FUZZ_ITERS / 10);
	CHECK(foreign > FUZZ_ITERS / 5);
	printf("    name parser: %ld known, %ld foreign\n", known, foreign);
}

static void test_names_and_paths_edges(void)
{
	mcpprobe_name n;
	char out[128];
	char p8[9];
	/* near misses are foreign */
	CHECK_EQ(mcpprobe_name_parse("req-00000001-00000002.bin", &n), MCPPROBE_NAME_REQ);
	CHECK_EQ(mcpprobe_name_parse("req-00000001-00000002.BIN", &n), MCPPROBE_NAME_FOREIGN);
	CHECK_EQ(mcpprobe_name_parse("req-0000000A-00000002.bin", &n), MCPPROBE_NAME_FOREIGN); /* upper-case hex */
	CHECK_EQ(mcpprobe_name_parse("req-00000001-00000002.tmp", &n), MCPPROBE_NAME_FOREIGN);
	CHECK_EQ(mcpprobe_name_parse("req-00000001-0000002.bin", &n), MCPPROBE_NAME_FOREIGN);
	CHECK_EQ(mcpprobe_name_parse("rsp-00000001-00000002.tmp", &n), MCPPROBE_NAME_TMP);
	CHECK_EQ(mcpprobe_name_parse("go-00000001-00000002-00000003-00000004", &n), MCPPROBE_NAME_GO);
	CHECK_EQ(n.exp, 3);
	CHECK_EQ(n.crc, 4);
	CHECK_EQ(mcpprobe_name_parse("go-00000001-00000002-00000003-00000004.bin", &n), MCPPROBE_NAME_FOREIGN);
	CHECK_EQ(mcpprobe_name_parse("go-00000001-00000002-00000003", &n), MCPPROBE_NAME_FOREIGN);
	CHECK_EQ(mcpprobe_name_parse("boot.txt", &n), MCPPROBE_NAME_BOOT);
	CHECK_EQ(mcpprobe_name_parse("boot.txt2", &n), MCPPROBE_NAME_FOREIGN);
	CHECK_EQ(mcpprobe_name_parse("", &n), MCPPROBE_NAME_FOREIGN);
	CHECK_EQ(mcpprobe_name_parse("..", &n), MCPPROBE_NAME_FOREIGN);
	/* the formatter refuses what does not fit */
	CHECK_EQ(mcpprobe_name_format(out, 10, MCPPROBE_NAME_GO, 1, 2, 3, 4), -1);
	CHECK_EQ(mcpprobe_name_format(out, 26, MCPPROBE_NAME_REQ, 1, 2, 0, 0), 25);
	CHECK_EQ(mcpprobe_name_format(out, 25, MCPPROBE_NAME_REQ, 1, 2, 0, 0), -1);
	CHECK_EQ(mcpprobe_name_format(out, 64, MCPPROBE_NAME_FOREIGN, 1, 2, 0, 0), -1);

	/* proc8: 1..8 characters of [0-9A-Za-z_-], and only the first 8 of a longer process name count */
	CHECK(mcpprobe_proc8_valid("0MCPTEST"));
	CHECK(mcpprobe_proc8_valid("a"));
	CHECK(mcpprobe_proc8_valid("A_b-9"));
	CHECK(!mcpprobe_proc8_valid(""));
	CHECK(!mcpprobe_proc8_valid("123456789"));
	CHECK(!mcpprobe_proc8_valid("a.b"));
	CHECK(!mcpprobe_proc8_valid(".."));
	CHECK(!mcpprobe_proc8_valid("."));
	CHECK(!mcpprobe_proc8_valid("a/b"));
	CHECK(!mcpprobe_proc8_valid("a b"));
	CHECK(!mcpprobe_proc8_valid("a\\b"));
	CHECK(!mcpprobe_proc8_valid("caf\xc3\xa9"));
	CHECK_EQ(mcpprobe_proc8_from("0MCPTEST-and-a-longer-name", p8), 0);
	CHECK(strcmp(p8, "0MCPTEST") == 0);
	CHECK_EQ(mcpprobe_proc8_from("abc", p8), 0);
	CHECK(strcmp(p8, "abc") == 0);
	CHECK_EQ(mcpprobe_proc8_from("", p8), -1);
	CHECK_EQ(mcpprobe_proc8_from("ab cdefgh", p8), -1);
	CHECK_EQ(mcpprobe_proc8_from(NULL, p8), -1);

	/* paths stay inside sdmc:/3ds-mcp/probe/<proc8>/ */
	CHECK_EQ(mcpprobe_path_dir(out, sizeof out, "0MCPTEST"), (int)strlen("sdmc:/3ds-mcp/probe/0MCPTEST"));
	CHECK(strcmp(out, "sdmc:/3ds-mcp/probe/0MCPTEST") == 0);
	CHECK_EQ(mcpprobe_path_dir(out, sizeof out, "../x"), -1);
	CHECK_EQ(mcpprobe_path_dir(out, 10, "0MCPTEST"), -1);
	CHECK(mcpprobe_path_file(out, sizeof out, "0MCPTEST", "boot.txt") > 0);
	CHECK(strcmp(out, "sdmc:/3ds-mcp/probe/0MCPTEST/boot.txt") == 0);
	CHECK_EQ(mcpprobe_path_file(out, sizeof out, "0MCPTEST", "../../boot.txt"), -1);
	CHECK_EQ(mcpprobe_path_file(out, sizeof out, "0MCPTEST", "x/boot.txt"), -1);
	CHECK_EQ(mcpprobe_path_file(out, sizeof out, "..", "boot.txt"), -1);
	CHECK_EQ(mcpprobe_path_file(out, 20, "0MCPTEST", "boot.txt"), -1);

	/* request parse edge cases, one reason each */
	{
		mcpprobe_req rq, got;
		uint8_t b[64];
		memset(&rq, 0, sizeof rq);
		rq.cmd = MCPPROBE_CMD_STATE; rq.session = 5; rq.seq = 6;
		mcpprobe_req_build(b, &rq);
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_OK);
		CHECK_EQ(mcpprobe_req_parse(b, 63, &got), MCPPROBE_REQ_E_SIZE);
		CHECK_EQ(mcpprobe_req_parse(b, 65, &got), MCPPROBE_REQ_E_SIZE);
		b[0] = 'X';
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_MAGIC);
		b[0] = 'M'; b[4] = 2;
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_VERSION);
		b[4] = 1; b[5] = 16;
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_CMD);
		b[5] = 1; b[0x3B] = 1;
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_PAD);
		b[0x3B] = 0; b[0x3C] ^= 1;
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_CRC);
		/* session 0 and seq 0 are field errors even with a good CRC */
		rq.session = 0; rq.seq = 6;
		mcpprobe_req_build(b, &rq);
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_FIELD);
		rq.session = 5; rq.seq = 0;
		mcpprobe_req_build(b, &rq);
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_FIELD);
		rq.seq = 6; rq.arg = 1; /* arg on a non-hush */
		mcpprobe_req_build(b, &rq);
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_FIELD);
		rq.arg = 0; rq.screen = 1; /* screen on a non-frame */
		mcpprobe_req_build(b, &rq);
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_FIELD);
		rq.cmd = MCPPROBE_CMD_FRAME; rq.screen = 9; rq.eye = 7; /* BAD_SCREEN is an answer, not a parse error */
		mcpprobe_req_build(b, &rq);
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_OK);
		rq.cmd = MCPPROBE_CMD_HELLO; rq.screen = 0; rq.eye = 0; rq.nonce = 0xDEADBEEF; /* m1: a hello carries nonce 0 */
		mcpprobe_req_build(b, &rq);
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_FIELD);
		rq.nonce = 0;
		mcpprobe_req_build(b, &rq);
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_OK);
		rq.cmd = MCPPROBE_CMD_STATE; rq.nonce = 0xDEADBEEF; /* the other commands keep their nonce */
		mcpprobe_req_build(b, &rq);
		CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_OK);
	}
	/* the layout function refuses what the ABI does not allow */
	{
		mcpprobe_layout l;
		CHECK_EQ(mcpprobe_layout_make(&l, 4096, 0), 0);
		CHECK_EQ(l.total_bytes, 0x1220 + 16 + 4096);
		CHECK_EQ(l.frame_off, 0);
		CHECK_EQ(mcpprobe_layout_make(&l, 65536, 288000), 0);
		CHECK_EQ(mcpprobe_layout_make(&l, 2048, 0), -1);
		CHECK_EQ(mcpprobe_layout_make(&l, 131072, 0), -1);
		CHECK_EQ(mcpprobe_layout_make(&l, 6000, 0), -1);
		CHECK_EQ(mcpprobe_layout_make(&l, 4096, 100001), -1);
		CHECK_EQ((l.frame_off & 7u) | (l.log_off & 7u), 0);
	}
	/* the boot text refuses a buffer that is too small, and never overruns it */
	{
		char small[40];
		CHECK_EQ(mcpprobe_boot_text(small, sizeof small, 1, "0123456789ab+probe", 1, 2, 3, 250, 1), -1);
		CHECK_EQ(mcpprobe_boot_text(small, 0, 1, "x", 1, 2, 3, 250, 1), -1);
	}
}

void run_fuzz(void)
{
	RUN(test_names_and_paths_edges);
	RUN(test_fuzz_request_parser);
	RUN(test_fuzz_name_parser);
}
