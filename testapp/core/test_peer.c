/* Host test for peer.c: cc test_peer.c peer.c && ./a.out */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "peer.h"

static int g_fail;
#define CHECK(c) do { if (!(c)) { printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #c); g_fail++; } } while (0)

#define TPS PEER_TICKS_PER_S

static const char RUN_JOIN_SOCK[] =
	"{\"role\":\"join\",\"transport\":\"sock\",\"gid\":\"g-01\",\"fit_tick\":1000000,\"start_tick\":5000000000,"
	"\"end_tick\":90000000000,\"peer\":\"192.0.2.7\",\"port\":40501,\"scan_s\":20,"
	"\"script\":[\"echo 200 64\",\"hold 30\"]}";
static const char RUN_HOST_UDS[] =
	"{ \"role\" : \"host\", \"transport\" : \"uds\", \"gid\" : \"g-01\", \"fit_tick\" : 10, \"start_tick\" : 10,\n"
	"  \"end_tick\" : 11, \"joins\" : 3, \"script\" : [ \"echo 5 16\" ] }\n";

static int parse(const char *s, peer_run *r, char *err) {
	return peer_run_parse(s, strlen(s), r, err, 80);
}

static void test_parse_ok(void) {
	peer_run r;
	char err[80];
	CHECK(parse(RUN_JOIN_SOCK, &r, err) == 0);
	CHECK(r.role == PEER_ROLE_JOIN && r.transport == PEER_TR_SOCK);
	CHECK(strcmp(r.gid, "g-01") == 0);
	CHECK(r.fit_tick == 1000000ULL && r.start_tick == 5000000000ULL && r.end_tick == 90000000000ULL);
	CHECK(strcmp(r.peer, "192.0.2.7") == 0 && r.port == 40501 && r.scan_s == 20);
	CHECK(r.n_steps == 2 && r.steps[0].kind == PEER_STEP_ECHO && r.steps[0].a == 200 && r.steps[0].b == 64);
	CHECK(r.steps[1].kind == PEER_STEP_HOLD && r.steps[1].a == 30);
	CHECK(parse(RUN_HOST_UDS, &r, err) == 0);
	CHECK(r.role == PEER_ROLE_HOST && r.transport == PEER_TR_UDS && r.joins == 3);
	CHECK(r.port == PEER_PORT_DEFAULT && r.scan_s == PEER_SCAN_S_DEFAULT);
	CHECK(r.fit_tick == r.start_tick);   /* equal is allowed */
}

static void replace_into(char *out, size_t cap, const char *src, const char *from, const char *to) {
	const char *at = strstr(src, from);
	CHECK(at != NULL);
	snprintf(out, cap, "%.*s%s%s", (int)(at - src), src, to, at + strlen(from));
}

static void test_parse_bad(void) {
	static const struct { const char *from, *to; } bad[] = {
		{"\"role\":\"join\"", "\"role\":\"boss\""},
		{"\"transport\":\"sock\"", "\"transport\":\"tcp\""},
		{"\"gid\":\"g-01\"", "\"gid\":\"\""},
		{"\"gid\":\"g-01\"", "\"gid\":\"a b\""},
		{"\"gid\":\"g-01\"", "\"gid\":\"0123456789012345678901234567890123\""},
		{"\"fit_tick\":1000000", "\"fit_tick\":-1"},
		{"\"fit_tick\":1000000", "\"fit_tick\":01"},
		{"\"fit_tick\":1000000", "\"fit_tick\":99999999999999999999"},
		{"\"fit_tick\":1000000", "\"fit_tick\":4611686018427387904"},
		{"\"fit_tick\":1000000", "\"fit_tick\":6000000000"},      /* after start */
		{"\"end_tick\":90000000000", "\"end_tick\":5000000000"},  /* end == start */
		{"\"peer\":\"192.0.2.7\"", "\"peer\":\"192.0.2\""},
		{"\"peer\":\"192.0.2.7\"", "\"peer\":\"192.0.2.256\""},
		{"\"peer\":\"192.0.2.7\"", "\"peer\":\"192.0.2.07\""},
		{"\"port\":40501", "\"port\":80"},
		{"\"scan_s\":20", "\"scan_s\":1"},
		{"\"scan_s\":20", "\"scan_s\":601"},
		{"\"scan_s\":20", "\"scan_s\":20,\"scan_s\":20"},
		{"\"port\":40501", "\"colour\":1"},
		{"\"echo 200 64\"", "\"echo 0 64\""},
		{"\"echo 200 64\"", "\"echo 200 15\""},
		{"\"echo 200 64\"", "\"echo 200 1025\""},
		{"\"echo 200 64\"", "\"echo 10001 64\""},
		{"\"echo 200 64\"", "\"echo 200\""},
		{"\"echo 200 64\"", "\"run 200 64\""},
		{"\"hold 30\"", "\"hold 0\""},
		{"\"hold 30\"", "\"hold 3601\""},
		{"\"script\":[\"echo 200 64\",\"hold 30\"]", "\"script\":[]"},
		{"\"script\":[\"echo 200 64\",\"hold 30\"]", "\"script\":\"echo 200 64\""},
		{"\"gid\":\"g-01\",", ""},   /* a required key missing */
		{"}", "} x"},
		{"{", "["},
	};
	size_t i;
	char tmp[1024], err[80];
	peer_run r;
	for (i = 0; i < sizeof(bad) / sizeof(bad[0]); i++) {
		replace_into(tmp, sizeof(tmp), RUN_JOIN_SOCK, bad[i].from, bad[i].to);
		if (parse(tmp, &r, err) == 0) {
			printf("bad case %u parsed: %s\n", (unsigned)i, tmp);
			g_fail++;
		}
		CHECK(err[0] != '\0');
	}
	/* nine steps */
	{
		char big[512] = "{\"role\":\"host\",\"transport\":\"uds\",\"gid\":\"g\",\"fit_tick\":1,\"start_tick\":2,\"end_tick\":3,\"script\":[";
		int k;
		for (k = 0; k < 9; k++) {
			strcat(big, k ? ",\"hold 1\"" : "\"hold 1\"");
		}
		strcat(big, "]}");
		CHECK(parse(big, &r, err) != 0);
	}
	/* a socket join with no peer; a peer on a host; joins on a join; port on uds */
	replace_into(tmp, sizeof(tmp), RUN_JOIN_SOCK, ",\"peer\":\"192.0.2.7\"", "");
	CHECK(parse(tmp, &r, err) != 0);
	replace_into(tmp, sizeof(tmp), RUN_JOIN_SOCK, "\"role\":\"join\"", "\"role\":\"host\"");
	CHECK(parse(tmp, &r, err) != 0);
	replace_into(tmp, sizeof(tmp), RUN_JOIN_SOCK, "\"scan_s\":20", "\"joins\":2");
	CHECK(parse(tmp, &r, err) != 0);
	replace_into(tmp, sizeof(tmp), RUN_JOIN_SOCK, "\"transport\":\"sock\"", "\"transport\":\"uds\"");
	CHECK(parse(tmp, &r, err) != 0);
	/* over the cap, an empty file, no text of the file in the reason */
	{
		char *huge = malloc(PEER_RUN_MAX + 10);
		memset(huge, ' ', PEER_RUN_MAX + 10);
		CHECK(peer_run_parse(huge, PEER_RUN_MAX + 1, &r, err, sizeof(err)) != 0);
		free(huge);
	}
	CHECK(peer_run_parse("", 0, &r, err, sizeof(err)) != 0);
	parse("{\"gid\":\"secret-words\",\"zzz\":1}", &r, err);
	CHECK(strstr(err, "secret") == NULL);
}

static void test_ipv4(void) {
	uint8_t b[4];
	CHECK(peer_parse_ipv4("198.51.100.255", b) == 0 && b[0] == 198 && b[3] == 255);
	CHECK(peer_parse_ipv4("1.2.3", b) != 0);
	CHECK(peer_parse_ipv4("1.2.3.4.5", b) != 0);
	CHECK(peer_parse_ipv4("1.2.3.4 ", b) != 0);
	CHECK(peer_parse_ipv4("a.b.c.d", b) != 0);
	CHECK(peer_parse_ipv4("", b) != 0);
}

/* S7 drills: the rebooted console and the late member */
static void test_ticks(void) {
	peer_run r;
	char err[80];
	uint64_t fit, start;
	CHECK(parse(RUN_JOIN_SOCK, &r, err) == 0);
	fit = r.fit_tick;
	start = r.start_tick;
	CHECK(peer_tick_check(fit, &r) == PEER_T_WAIT);
	CHECK(peer_tick_check(start - 1, &r) == PEER_T_WAIT);
	CHECK(peer_tick_check(start, &r) == PEER_T_GO);
	CHECK(peer_tick_check(start + 60 * TPS, &r) == PEER_T_GO);
	CHECK(peer_tick_check(start + 60 * TPS + 1, &r) == PEER_T_MISSED);
	/* the rebooted-console drill: the tick restarted near zero, far below fit_tick */
	CHECK(peer_tick_check(0, &r) == PEER_T_REBOOTED);
	CHECK(peer_tick_check(fit - 1, &r) == PEER_T_REBOOTED);
	{
		const char *why;
		peer_stats s;
		peer_stats_init(&s);
		CHECK(peer_verdict(&r, &s, PEER_T_REBOOTED, 0, &why) == PEER_V_MISSED && strstr(why, "restarted") != NULL);
		CHECK(peer_verdict(&r, &s, PEER_T_MISSED, 0, &why) == PEER_V_MISSED && strstr(why, "later") != NULL);
	}
	CHECK(!peer_past_end(r.end_tick - 1, &r) && peer_past_end(r.end_tick, &r));
	CHECK(peer_ticks_to_ms(0) == 0 && peer_ticks_to_ms(TPS) == 1000 && peer_ticks_to_ms(TPS / 2) == 500);
	CHECK(peer_ticks_to_ms(~0ULL) == 0xFFFFFFFFu);
}

static void test_scan_left(void) {
	peer_run r;
	char err[80];
	CHECK(parse(RUN_JOIN_SOCK, &r, err) == 0);   /* scan_s 20 */
	r.end_tick = r.start_tick + 100 * TPS;
	CHECK(peer_scan_left_ms(r.start_tick, r.start_tick, &r) == 20000);
	CHECK(peer_scan_left_ms(r.start_tick + 19 * TPS, r.start_tick, &r) == 1000);
	CHECK(peer_scan_left_ms(r.start_tick + 20 * TPS, r.start_tick, &r) == 0);
	/* the end tick cuts the retries short */
	r.end_tick = r.start_tick + 5 * TPS;
	CHECK(peer_scan_left_ms(r.start_tick, r.start_tick, &r) == 5000);
	CHECK(peer_scan_left_ms(r.end_tick, r.start_tick, &r) == 0);
	CHECK(peer_scan_left_ms(r.end_tick + 7, r.start_tick, &r) == 0);
}

static void test_msg(void) {
	uint8_t buf[PEER_MSG_MAX], c[PEER_MSG_MAX];
	uint32_t h = peer_gid_hash("g-01"), seq = 0;
	uint8_t type = 9;
	size_t sizes[] = {16, 17, 64, 1024};
	size_t i, k;
	CHECK(peer_gid_hash("g-01") != peer_gid_hash("g-02"));
	CHECK(peer_gid_hash("") == 2166136261u);
	for (i = 0; i < 4; i++) {
		CHECK(peer_msg_build(buf, sizeof(buf), h, 12345u + (uint32_t)i, PEER_MSG_DATA, sizes[i]) == (int)sizes[i]);
		CHECK(peer_msg_check(buf, sizes[i], h, &seq, &type) == PEER_MC_OK && seq == 12345u + i && type == PEER_MSG_DATA);
		CHECK(peer_msg_frame_len(buf, sizes[i]) == (int)sizes[i]);
		CHECK(peer_msg_frame_len(buf, 15) == 0);
		CHECK(peer_msg_check(buf, sizes[i] - 1, h, &seq, &type) == (sizes[i] == 16 ? PEER_MC_SHORT : PEER_MC_LEN));
		CHECK(peer_msg_check(buf, sizes[i], h + 1, &seq, &type) == PEER_MC_GID);
		memcpy(c, buf, sizes[i]);
		c[0] = 'X';
		CHECK(peer_msg_check(c, sizes[i], h, &seq, &type) == PEER_MC_MAGIC);
		CHECK(peer_msg_frame_len(c, sizes[i]) == -1);
		if (sizes[i] > PEER_MSG_HDR) {   /* flip each fill byte in turn */
			for (k = PEER_MSG_HDR; k < sizes[i]; k++) {
				memcpy(c, buf, sizes[i]);
				c[k] ^= 0x01;
				if (peer_msg_check(c, sizes[i], h, &seq, &type) != PEER_MC_FILL) {
					g_fail++;
					printf("FAIL fill flip %u\n", (unsigned)k);
					break;
				}
			}
		}
	}
	CHECK(peer_msg_check(buf, 8, h, &seq, &type) == PEER_MC_SHORT);
	CHECK(peer_msg_build(buf, sizeof(buf), h, 1, PEER_MSG_BYE, 16) == 16);
	CHECK(peer_msg_check(buf, 16, h, &seq, &type) == PEER_MC_OK && type == PEER_MSG_BYE);
	CHECK(peer_msg_build(buf, sizeof(buf), h, 1, 0, 15) == -1);
	CHECK(peer_msg_build(buf, sizeof(buf), h, 1, 0, 1025) == -1);
	CHECK(peer_msg_build(buf, 20, h, 1, 0, 64) == -1);
	/* a header whose length field is out of range */
	peer_msg_build(buf, sizeof(buf), h, 1, 0, 64);
	buf[14] = 4;
	buf[15] = 0;
	CHECK(peer_msg_frame_len(buf, 64) == -1);
	buf[14] = 0;
	buf[15] = 8;   /* 2048 */
	CHECK(peer_msg_frame_len(buf, 64) == -1);
}

static void test_rtt(void) {
	peer_rtt r;
	peer_rtt_init(&r);
	CHECK(peer_rtt_avg(&r) == 0);
	peer_rtt_add(&r, 500);
	peer_rtt_add(&r, 100);
	peer_rtt_add(&r, 300);
	CHECK(r.n == 3 && r.min_us == 100 && r.max_us == 500 && peer_rtt_avg(&r) == 300);
}

static void test_jw_and_caps(void) {
	char buf[PEER_EV_LINE_MAX + 64];
	peer_jw w;
	peer_ev e;
	int n, i;
	peer_run r;
	char err[80];
	peer_stats s;
	/* escaping, hex, order */
	peer_jw_begin(&w, buf, sizeof(buf));
	peer_jw_str(&w, "a", "x\"y\\z\n");
	peer_jw_u(&w, "b", 18446744073709551615ULL);
	peer_jw_hex(&w, "rc", 0xC86113F0u);
	n = peer_jw_end(&w);
	CHECK(n > 0 && strcmp(buf, "{\"a\":\"x\\\"y\\\\z\\u000a\",\"b\":18446744073709551615,\"rc\":\"0xc86113f0\"}\n") == 0);
	CHECK((size_t)n == strlen(buf));
	/* a line over the 4 KiB cap is refused, not cut */
	peer_jw_begin(&w, buf, sizeof(buf));
	{
		char big[PEER_EV_LINE_MAX + 10];
		memset(big, 'a', sizeof(big) - 1);
		big[sizeof(big) - 1] = '\0';
		peer_jw_str(&w, "x", big);
	}
	CHECK(peer_jw_end(&w) == -1);
	/* a line that just fits and one a byte over */
	{
		char val[PEER_EV_LINE_MAX];
		size_t fixed = strlen("{\"k\":\"\"}\n");
		memset(val, 'a', sizeof(val));
		val[PEER_EV_LINE_MAX - fixed - 1] = '\0';   /* total == cap - 1 (room for the NUL) */
		peer_jw_begin(&w, buf, sizeof(buf));
		peer_jw_str(&w, "k", val);
		n = peer_jw_end(&w);
		CHECK(n == (int)(PEER_EV_LINE_MAX - 1));
		val[PEER_EV_LINE_MAX - fixed] = '\0';
		memset(val + strlen(val), 'a', 1);
		val[PEER_EV_LINE_MAX - fixed + 1] = '\0';
		peer_jw_begin(&w, buf, sizeof(buf));
		peer_jw_str(&w, "k", val);
		CHECK(peer_jw_end(&w) == -1);
	}
	/* a buffer that is too small */
	peer_jw_begin(&w, buf, 10);
	peer_jw_str(&w, "key", "value that is long");
	CHECK(peer_jw_end(&w) == -1);
	/* the evidence file's caps: ordinary lines stop at cap - reserve; the final line may use the reserve */
	peer_ev_init(&e);
	for (i = 0; i < 63; i++) {
		CHECK(peer_ev_admit(&e, 4000, 0) == 1);
	}
	CHECK(e.total == 252000u && e.lines == 63);
	CHECK(peer_ev_admit(&e, 4000, 0) == 1 && e.total == 256000u);
	CHECK(peer_ev_admit(&e, 4000, 0) == 1 && e.total == 260000u);   /* 260000 <= 262144 - 1024 */
	CHECK(peer_ev_admit(&e, 4000, 0) == 0);                          /* 264000 would pass the ordinary limit */
	CHECK(peer_ev_admit(&e, 1200, 0) == 0);                          /* 261200 > 261120 */
	CHECK(peer_ev_admit(&e, 4097, 1) == 0);   /* over the line cap, even as the final line */
	{
		uint32_t before = e.total;
		CHECK(peer_ev_admit(&e, 600, 1) == 1 && e.total == before + 600 && e.closed);
		CHECK(peer_ev_admit(&e, 10, 1) == 0 && peer_ev_admit(&e, 10, 0) == 0);   /* nothing after the final line */
		CHECK(e.total <= PEER_EV_FILE_MAX);
	}
	CHECK(e.dropped == 5);
	peer_ev_init(&e);
	peer_ev_refuse(&e);
	CHECK(e.dropped == 1);
	/* the final line never goes past the file cap */
	peer_ev_init(&e);
	e.total = PEER_EV_FILE_MAX - 100;
	CHECK(peer_ev_admit(&e, 101, 1) == 0 && peer_ev_admit(&e, 100, 1) == 1 && e.total == PEER_EV_FILE_MAX);

	/* the real lines: every one parses as one line, names gid and role, and never the peer address */
	CHECK(parse(RUN_JOIN_SOCK, &r, err) == 0);
	peer_stats_init(&s);
	s.sent = 200;
	s.recv = 199;
	s.lost = 1;
	peer_rtt_add(&s.rtt, 4000);
	peer_ev_init(&e);
	{
		int lens[6];
		char b[6][PEER_EV_LINE_MAX];
		lens[0] = peer_fmt_start(b[0], sizeof(b[0]), &r, 123, peer_gid_hash(r.gid));
		lens[1] = peer_fmt_event(b[1], sizeof(b[1]), &r, 124, "connected", 1);
		lens[2] = peer_fmt_err(b[2], sizeof(b[2]), &r, 125, "udsConnectNetwork", 0xD8A0A0C3u);
		lens[3] = peer_fmt_summary(b[3], sizeof(b[3]), &r, 126, &s, &e);
		lens[4] = peer_fmt_verdict(b[4], sizeof(b[4]), &r, 127, PEER_V_PASS, "script done");
		lens[5] = peer_fmt_badrun(b[5], sizeof(b[5]), 128, "bad value");
		for (i = 0; i < 6; i++) {
			CHECK(lens[i] > 0 && b[i][lens[i] - 1] == '\n' && strchr(b[i], '\n') == b[i] + lens[i] - 1);
			CHECK(b[i][0] == '{' && b[i][lens[i] - 2] == '}');
			CHECK(strstr(b[i], "192.0.2") == NULL && strstr(b[i], "peer") == NULL);
			if (i < 5) {
				CHECK(strstr(b[i], "\"gid\":\"g-01\"") != NULL && strstr(b[i], "\"role\":\"join\"") != NULL);
			}
		}
		CHECK(strstr(b[4], "\"result\":\"PASS\"") != NULL);
		CHECK(strstr(b[3], "\"rtt_avg_us\":4000") != NULL && strstr(b[3], "\"lost\":1") != NULL);
		CHECK(strstr(b[2], "\"rc\":\"0xd8a0a0c3\"") != NULL);
		CHECK(strstr(b[5], "\"result\":\"MISSED\"") != NULL);
	}
}

static peer_run mk(int role) {
	peer_run r;
	char err[80];
	CHECK(parse(role == PEER_ROLE_JOIN ? RUN_JOIN_SOCK : RUN_HOST_UDS, &r, err) == 0);
	return r;
}

static void test_guards(void) {
	peer_run r = mk(PEER_ROLE_JOIN);
	peer_stats s;
	uint32_t byed = 0;
	char b[PEER_EV_LINE_MAX];
	int n;
	/* S2: no blocking UDS call with under 10 s left; over_ms */
	CHECK(peer_may_block(r.end_tick - 10 * TPS, &r) == 1);
	CHECK(peer_may_block(r.end_tick - 10 * TPS + 1, &r) == 0);
	CHECK(peer_may_block(r.end_tick, &r) == 0 && peer_may_block(r.end_tick + 5, &r) == 0);
	CHECK(peer_over_ms(r.end_tick - 1, &r) == 0 && peer_over_ms(r.end_tick, &r) == 0);
	CHECK(peer_over_ms(r.end_tick + TPS, &r) == 1000);
	n = peer_fmt_timed(b, sizeof(b), &r, 5, "scan", 3, 1234);
	CHECK(n > 0 && strstr(b, "\"ev\":\"scan\"") != NULL && strstr(b, "\"ms\":1234") != NULL);
	n = peer_fmt_closed(b, sizeof(b), &r, 9, "udsExit", 250);
	CHECK(n > 0 && strstr(b, "\"ev\":\"closed\"") != NULL && strstr(b, "\"over_ms\":250") != NULL);
	CHECK(strstr(b, "\"tick\":9") != NULL && strstr(b, "192.0.2") == NULL);
	/* S5: DATA counts in recv, BYE only in byes, once per source */
	peer_stats_init(&s);
	CHECK(peer_host_take(&s, &byed, 1, PEER_MSG_DATA) == 1 && s.recv == 1 && s.byes == 0);
	CHECK(peer_host_take(&s, &byed, 1, PEER_MSG_BYE) == 0 && s.recv == 1 && s.byes == 1);
	CHECK(peer_host_take(&s, &byed, 1, PEER_MSG_BYE) == 0 && peer_host_take(&s, &byed, 1, PEER_MSG_BYE) == 0);
	CHECK(s.recv == 1 && s.byes == 1);
	CHECK(peer_host_take(&s, &byed, 2, PEER_MSG_BYE) == 0 && s.byes == 2);
	CHECK(peer_host_take(&s, &byed, 40, PEER_MSG_BYE) == 0 && s.byes == 2);
}

static void test_verdict(void) {
	peer_run j = mk(PEER_ROLE_JOIN), h = mk(PEER_ROLE_HOST);
	peer_stats s;
	const char *why = NULL;
	peer_stats_init(&s);
	/* nothing connected: the scan limit ran out, or the end came first */
	CHECK(peer_verdict(&j, &s, PEER_T_GO, 0, &why) == PEER_V_FAIL && strstr(why, "no host") != NULL);
	CHECK(peer_verdict(&j, &s, PEER_T_GO, 1, &why) == PEER_V_ENDED);
	CHECK(peer_verdict(&h, &s, PEER_T_GO, 0, &why) == PEER_V_FAIL);
	/* a join that ran its script */
	s.connected = 1;
	s.sent = s.recv = 200;
	s.script_done = 1;
	s.steps_done = j.n_steps;
	CHECK(peer_verdict(&j, &s, PEER_T_GO, 0, &why) == PEER_V_PASS && strcmp(why, "script done") == 0);
	/* B1: a closed app (script_done set by a glue bug, or steps short) is never PASS */
	s.steps_done = (uint8_t)(j.n_steps - 1);
	CHECK(peer_verdict(&j, &s, PEER_T_GO, 0, &why) == PEER_V_FAIL && strstr(why, "steps") != NULL);
	s.steps_done = j.n_steps;
	s.quit = 1;
	CHECK(peer_verdict(&j, &s, PEER_T_GO, 0, &why) == PEER_V_FAIL && strstr(why, "closed") != NULL);
	CHECK(peer_verdict(&j, &s, PEER_T_GO, 1, &why) == PEER_V_FAIL);
	CHECK(peer_verdict(&j, &s, PEER_T_MISSED, 0, &why) == PEER_V_MISSED);
	s.quit = 0;
	/* N6: a failed udsInit says so in plain words */
	s.init_failed = 1;
	s.errors = 1;
	CHECK(peer_verdict(&j, &s, PEER_T_GO, 0, &why) == PEER_V_FAIL && strstr(why, "udsInit") != NULL);
	s.init_failed = 0;
	s.errors = 0;
	/* S1: every echo lost is FAIL, a few lost is not */
	{
		peer_stats z = s;
		z.recv = 0;
		z.lost = 200;
		CHECK(peer_verdict(&j, &z, PEER_T_GO, 0, &why) == PEER_V_FAIL && strstr(why, "no echo") != NULL);
		z.recv = 1;
		CHECK(peer_verdict(&j, &z, PEER_T_GO, 0, &why) == PEER_V_PASS);
	}
	/* loss alone does not fail one app (the Mac applies the script's limit) */
	s.recv = 150;
	s.lost = 50;
	CHECK(peer_verdict(&j, &s, PEER_T_GO, 0, &why) == PEER_V_PASS);
	s.bad = 1;
	CHECK(peer_verdict(&j, &s, PEER_T_GO, 0, &why) == PEER_V_FAIL);
	s.bad = 0;
	s.errors = 1;
	CHECK(peer_verdict(&j, &s, PEER_T_GO, 0, &why) == PEER_V_FAIL);
	s.errors = 0;
	/* end tick hit mid-script */
	s.script_done = 0;
	CHECK(peer_verdict(&j, &s, PEER_T_GO, 1, &why) == PEER_V_ENDED);
	CHECK(peer_verdict(&j, &s, PEER_T_GO, 0, &why) == PEER_V_FAIL);
	/* the host needs every expected join (3) */
	peer_stats_init(&s);
	s.connected = 1;
	s.joins_seen = 2;
	s.byes = 2;
	s.script_done = 1;
	CHECK(peer_verdict(&h, &s, PEER_T_GO, 0, &why) == PEER_V_FAIL && strstr(why, "joins") != NULL);
	s.joins_seen = 3;
	CHECK(peer_verdict(&h, &s, PEER_T_GO, 0, &why) == PEER_V_PASS);
	s.script_done = 0;
	CHECK(peer_verdict(&h, &s, PEER_T_GO, 1, &why) == PEER_V_ENDED);
	s.joins_seen = 1;
	CHECK(peer_verdict(&h, &s, PEER_T_GO, 1, &why) == PEER_V_FAIL);
	/* the late member (a join that never started: MISSED, whatever else the counters say) */
	CHECK(peer_verdict(&j, &s, PEER_T_MISSED, 1, &why) == PEER_V_MISSED);
	CHECK(strcmp(peer_verdict_name(PEER_V_ENDED), "ENDED") == 0 && strcmp(peer_verdict_name(99), "FAIL") == 0);
	CHECK(peer_verdict(&j, &s, PEER_T_MISSED, 1, NULL) == PEER_V_MISSED);
}

int main(void) {
	test_parse_ok();
	test_parse_bad();
	test_ipv4();
	test_ticks();
	test_scan_left();
	test_msg();
	test_rtt();
	test_jw_and_caps();
	test_verdict();
	test_guards();
	if (g_fail != 0) {
		printf("%d check(s) FAILED\n", g_fail);
		return 1;
	}
	printf("peer: all checks passed\n");
	return 0;
}
