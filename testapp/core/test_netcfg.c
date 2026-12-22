/* Host test for netcfg.c (B5 T31): cc test_netcfg.c netcfg.c && ./a.out
 * Five address files (ok, with nonce and an unknown key, missing service, bad port, over-long line) and the CSV row. */
#include <stdio.h>
#include <string.h>

#include "netcfg.h"

static int g_fail;
#define CHECK(c) do { if (!(c)) { printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #c); g_fail++; } } while (0)

/* Loopback and TEST-NET-1 only: no real address in a test. */
static const char FILE_OK[] = "api=127.0.0.1:40080\nraw=127.0.0.1:40081\necho=127.0.0.1:40082\n";
static const char FILE_NONCE[] =
	"nonce=0123456789abcdef0123456789ABCDEF\r\n"
	"# a comment, then a key this app has never heard of\n"
	"\n"
	"future_key=whatever\n"
	"api=192.0.2.7:8080\r\n"
	"raw=192.0.2.7:9090\n";
static const char FILE_MISSING[] = "api=127.0.0.1:40080\nraw=127.0.0.1:40081\n";   /* no echo */
static const char FILE_BAD_PORT[] = "api=127.0.0.1:40080\nraw=127.0.0.1:70000\n";
static const char FILE_ZERO_PORT[] = "api=127.0.0.1:0\n";

static int parse(const char *s, netcfg *c, char *err) {
	return netcfg_parse(s, strlen(s), c, err, 80);
}

static void test_ok(void) {
	netcfg c;
	char err[80];
	const netcfg_svc *s;
	CHECK(parse(FILE_OK, &c, err) == 0);
	CHECK(c.n == 3u && !c.has_nonce);
	s = netcfg_find(&c, "api");
	CHECK(s != NULL && strcmp(s->host, "127.0.0.1") == 0 && s->port == 40080u);
	s = netcfg_find(&c, "echo");
	CHECK(s != NULL && s->port == 40082u);
	CHECK(netcfg_find(&c, "nope") == NULL);
}

static void test_nonce_and_unknown_key(void) {
	netcfg c;
	char err[80];
	const netcfg_svc *s;
	CHECK(parse(FILE_NONCE, &c, err) == 0);   /* the nonce line and the unknown key break nothing */
	CHECK(c.has_nonce && strcmp(c.nonce, "0123456789abcdef0123456789ABCDEF") == 0);
	CHECK(c.n == 2u);                          /* the nonce and the unknown key are not services */
	s = netcfg_find(&c, "raw");
	CHECK(s != NULL && strcmp(s->host, "192.0.2.7") == 0 && s->port == 9090u);
	CHECK(netcfg_find(&c, "nonce") == NULL && netcfg_find(&c, "future_key") == NULL);
	/* a nonce that is not 32 hex digits is a bad file: the host never writes one */
	CHECK(parse("nonce=short\napi=127.0.0.1:1\n", &c, err) != 0);
}

static void test_missing_service(void) {
	netcfg c;
	char err[80];
	CHECK(parse(FILE_MISSING, &c, err) == 0);  /* the file is well formed; the app asks for the name it needs */
	CHECK(netcfg_find(&c, "echo") == NULL);
	CHECK(netcfg_find(&c, "raw") != NULL);
}

static void test_bad_port(void) {
	netcfg c;
	char err[80];
	CHECK(parse(FILE_BAD_PORT, &c, err) != 0 && err[0] != '\0');
	CHECK(parse(FILE_ZERO_PORT, &c, err) != 0);
	CHECK(parse("api=127.0.0.1:12ab\n", &c, err) != 0);
	CHECK(parse("api=:80\n", &c, err) != 0);   /* empty host */
}

static void test_long_line(void) {
	netcfg c;
	char err[80];
	char big[NETCFG_LINE_MAX + 64];
	size_t n = 0;
	memcpy(big, "api=", 4);
	n = 4;
	memset(big + n, 'a', NETCFG_LINE_MAX + 8u);
	n += NETCFG_LINE_MAX + 8u;
	memcpy(big + n, ":80\n", 5);
	CHECK(netcfg_parse(big, strlen(big), &c, err, sizeof(err)) != 0);
	CHECK(parse("", &c, err) == 0 && c.n == 0u);  /* an empty file is well formed, every lookup then misses */
}

static void test_csv_row(void) {
	char out[96];
	size_t n = netcfg_csv_row(out, sizeof(out), 1234u, "api", "GET /ping", "ok", 200, 4u, 17u);
	CHECK(n > 0u && strcmp(out, "1234,api,GET /ping,ok,200,4,17\n") == 0 && n == strlen(out));
	/* a field with a comma, quote or newline cannot split the row */
	n = netcfg_csv_row(out, sizeof(out), 0u, "a,b", "x\ny", "q\"r", -1, 0u, 4294967295u);
	CHECK(n > 0u && strcmp(out, "0,a_b,x_y,q_r,-1,0,4294967295\n") == 0);
	/* a row that does not fit is refused whole, never cut */
	CHECK(netcfg_csv_row(out, 10u, 1u, "api", "GET /ping", "ok", 200, 4u, 17u) == 0u);
}

int main(void) {
	test_ok();
	test_nonce_and_unknown_key();
	test_missing_service();
	test_bad_port();
	test_long_line();
	test_csv_row();
	if (g_fail == 0) {
		printf("test_netcfg: all passed\n");
	}
	return g_fail == 0 ? 0 : 1;
}
