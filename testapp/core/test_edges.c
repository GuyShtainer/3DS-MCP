/* Host test for edges.c: cc test_edges.c edges.c && ./a.out */
#include <stdio.h>
#include <string.h>

#include "../source/buttons.h"
#include "edges.h"

static int g_fail;
#define CHECK(c) do { if (!(c)) { printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #c); g_fail++; } } while (0)

static void test_names(void) {
	unsigned i;
	CHECK(MCP_IN_COUNT == MCP_N_INPUTS);
	for (i = 0; i < MCP_N_INPUTS; i++) {
		CHECK(strcmp(mcp_input_names[i], mcp_input_name(i)) == 0);
	}
	CHECK(strcmp(mcp_input_name(MCP_N_INPUTS), "?") == 0);
	CHECK(MCP_IN_HOME == MCP_IN_HOME_BIT);
}

static void test_mask(void) {
	static const struct { uint32_t hid; uint32_t in; } map[] = {
		{MCP_HID_A, MCP_IN_A}, {MCP_HID_B, MCP_IN_B}, {MCP_HID_X, MCP_IN_X}, {MCP_HID_Y, MCP_IN_Y},
		{MCP_HID_L, MCP_IN_L}, {MCP_HID_R, MCP_IN_R}, {MCP_HID_ZL, MCP_IN_ZL}, {MCP_HID_ZR, MCP_IN_ZR},
		{MCP_HID_START, MCP_IN_START}, {MCP_HID_SELECT, MCP_IN_SELECT},
		{MCP_HID_DUP, MCP_IN_UP}, {MCP_HID_DDOWN, MCP_IN_DOWN},
		{MCP_HID_DLEFT, MCP_IN_LEFT}, {MCP_HID_DRIGHT, MCP_IN_RIGHT}, {MCP_HID_TOUCH, MCP_IN_TOUCH},
	};
	unsigned i;
	uint32_t all = 0;
	CHECK(sizeof(map) / sizeof(map[0]) == 15);
	for (i = 0; i < sizeof(map) / sizeof(map[0]); i++) {
		CHECK(mcp_mask_from_hid(map[i].hid, 0, 0, 0, 0) == (1u << map[i].in));
		all |= map[i].hid;
	}
	/* all 15 at once: 14 table bits (0..13) plus TOUCH (22) */
	CHECK(mcp_mask_from_hid(all, 0, 0, 0, 0) == (0x3FFFu | (1u << MCP_IN_TOUCH)));
	/* unmapped hid bits (e.g. the libctru stick bits 24..31, bit 12, 13, 16..19) change nothing */
	CHECK(mcp_mask_from_hid(0xFF3F3000u & ~all, 0, 0, 0, 0) == 0u);
	/* circle pad: 77 is below the 50 % threshold, 78 is at it, both signs, both axes */
	CHECK(mcp_mask_from_hid(0, 77, 0, 0, 0) == 0u);
	CHECK(mcp_mask_from_hid(0, -77, 0, 0, 0) == 0u);
	CHECK(mcp_mask_from_hid(0, 0, 77, 0, 0) == 0u);
	CHECK(mcp_mask_from_hid(0, 0, -77, 0, 0) == 0u);
	CHECK(mcp_mask_from_hid(0, 78, 0, 0, 0) == (1u << MCP_IN_CP_RIGHT));
	CHECK(mcp_mask_from_hid(0, -78, 0, 0, 0) == (1u << MCP_IN_CP_LEFT));
	CHECK(mcp_mask_from_hid(0, 0, 78, 0, 0) == (1u << MCP_IN_CP_UP));
	CHECK(mcp_mask_from_hid(0, 0, -78, 0, 0) == (1u << MCP_IN_CP_DOWN));
	CHECK(mcp_mask_from_hid(0, 0, -156, 0, 0) == (1u << MCP_IN_CP_DOWN));
	CHECK(mcp_mask_from_hid(0, 100, 100, 0, 0) == ((1u << MCP_IN_CP_RIGHT) | (1u << MCP_IN_CP_UP)));
	/* C-stick: same one-sided edges on each axis */
	CHECK(mcp_mask_from_hid(0, 0, 0, 0, 77) == 0u && mcp_mask_from_hid(0, 0, 0, 0, -77) == 0u);
	CHECK(mcp_mask_from_hid(0, 0, 0, 77, 0) == 0u && mcp_mask_from_hid(0, 0, 0, -77, 0) == 0u);
	CHECK(mcp_mask_from_hid(0, 0, 0, 0, 78) == (1u << MCP_IN_CS_UP));
	CHECK(mcp_mask_from_hid(0, 0, 0, 0, -78) == (1u << MCP_IN_CS_DOWN));
	CHECK(mcp_mask_from_hid(0, 0, 0, -78, 0) == (1u << MCP_IN_CS_LEFT));
	CHECK(mcp_mask_from_hid(0, 0, 0, 78, 0) == (1u << MCP_IN_CS_RIGHT));
	CHECK((mcp_mask_from_hid(0xFFFFFFFFu, 156, 156, 156, 156) & (1u << MCP_IN_HOME)) == 0u);
}

static void test_edges(void) {
	mcp_edge_state st;
	mcp_edge ev[8];
	int n;
	mcp_edge_init(&st);
	CHECK(mcp_edge_update(&st, 0, ev, 8) == 0);
	n = mcp_edge_update(&st, (1u << MCP_IN_A) | (1u << MCP_IN_ZL), ev, 8);
	CHECK(n == 2);
	CHECK(ev[0].input == MCP_IN_A && ev[0].down == 1);
	CHECK(ev[1].input == MCP_IN_ZL && ev[1].down == 1);
	CHECK(mcp_edge_update(&st, (1u << MCP_IN_A) | (1u << MCP_IN_ZL), ev, 8) == 0);   /* held: no edge */
	n = mcp_edge_update(&st, (1u << MCP_IN_ZL) | (1u << MCP_IN_B), ev, 8);
	CHECK(n == 2);
	CHECK(ev[0].input == MCP_IN_A && ev[0].down == 0);
	CHECK(ev[1].input == MCP_IN_B && ev[1].down == 1);
	CHECK(st.presses[MCP_IN_A] == 1 && st.releases[MCP_IN_A] == 1);
	CHECK(st.presses[MCP_IN_ZL] == 1 && st.releases[MCP_IN_ZL] == 0);
	/* output buffer too small: counted, not written */
	CHECK(mcp_edge_update(&st, 0, ev, 1) == 1);
	CHECK(st.releases[MCP_IN_ZL] == 1 && st.releases[MCP_IN_B] == 1);
	CHECK(mcp_edge_update(NULL, 0, ev, 1) == -1);
	CHECK(mcp_edge_update(&st, 0, NULL, 1) == -1);
	CHECK(mcp_edge_update(&st, 0, NULL, 0) == 0);
	/* bits above the table are ignored */
	CHECK(mcp_edge_update(&st, 0xFF000000u, ev, 8) == 0);
}

static void test_csv(void) {
	char b[64];
	char tiny[8];
	CHECK(mcp_fmt_edge(b, sizeof(b), 3917000123456ULL, 42, MCP_IN_CP_LEFT, 1) > 0);
	CHECK(strcmp(b, "3917000123456,42,CP_LEFT,down\n") == 0);
	CHECK(mcp_fmt_edge(b, sizeof(b), 0, 0, MCP_IN_A, 0) == 9);
	CHECK(strcmp(b, "0,0,A,up\n") == 0);
	CHECK(mcp_fmt_edge(tiny, sizeof(tiny), 1000, 1, MCP_IN_A, 1) == -1);
	CHECK(mcp_fmt_edge(b, sizeof(b), 0, 0, MCP_N_INPUTS, 1) == -1);
	CHECK(mcp_fmt_edge(NULL, 10, 0, 0, 0, 0) == -1);
	CHECK(mcp_fmt_edge(b, 1, 0, 0, 0, 0) == -1);
	CHECK(mcp_fmt_edge(b, sizeof(b), 18446744073709551615ULL, 4294967295u, MCP_IN_HOME, 1) > 0);
	CHECK(strcmp(b, "18446744073709551615,4294967295,HOME,down\n") == 0);
}

static void test_hist(void) {
	mcp_hist h;
	mcp_loss loss = {1, 2, 3, 1, 4};
	char b[160];
	mcp_hist_init(&h);
	mcp_hist_add(&h, 16667);
	mcp_hist_add(&h, 16700);
	mcp_hist_add(&h, 14999);
	mcp_hist_add(&h, 33500);
	mcp_hist_add(&h, 90000);
	CHECK(h.frames == 5 && h.max_us == 90000);
	CHECK(h.bucket[0] == 1 && h.bucket[1] == 2 && h.bucket[5] == 1 && h.bucket[6] == 1);
	CHECK(mcp_fmt_hist(b, sizeof(b), 7, &h, &loss, NULL) > 0);
	CHECK(strcmp(b, "7,5,1,2,0,0,0,1,1,90000,1,2,3,1,4,tick\n") == 0);
	mcp_hist_init(&h);
	CHECK(mcp_fmt_hist(b, sizeof(b), 9, &h, &loss, "resume") > 0);
	CHECK(strcmp(b, "9,0,0,0,0,0,0,0,0,0,1,2,3,1,4,resume\n") == 0);
	CHECK(mcp_fmt_hist(b, 10, 7, &h, &loss, NULL) == -1);
	CHECK(mcp_fmt_hist(b, sizeof(b), 7, NULL, &loss, NULL) == -1);
	CHECK(mcp_fmt_hist(b, sizeof(b), 7, &h, NULL, NULL) == -1);
}

static void test_ring(void) {
	static mcp_ring r;
	mcp_edge_rec in, out;
	uint32_t i;
	mcp_ring_init(&r);
	CHECK(mcp_ring_pop(&r, &out) == -1);
	for (i = 0; i < MCP_RING_CAP; i++) {
		in.ms = i; in.frame = i; in.input = (uint8_t)(i % MCP_N_INPUTS); in.down = (uint8_t)(i & 1u);
		CHECK(mcp_ring_push(&r, &in) == 0);
	}
	CHECK(mcp_ring_count(&r) == MCP_RING_CAP);
	CHECK(mcp_ring_push(&r, &in) == -1 && r.dropped == 1);
	for (i = 0; i < MCP_RING_CAP; i++) {
		CHECK(mcp_ring_pop(&r, &out) == 0);
		CHECK(out.ms == i && out.frame == i && out.input == i % MCP_N_INPUTS);
	}
	CHECK(mcp_ring_count(&r) == 0);
	/* wrap-around across the index boundary */
	r.head = r.tail = 0xFFFFFFFEu;
	for (i = 0; i < 5; i++) {
		in.ms = 100 + i; in.frame = i; in.input = 1; in.down = 1;
		CHECK(mcp_ring_push(&r, &in) == 0);
	}
	CHECK(mcp_ring_count(&r) == 5);
	for (i = 0; i < 5; i++) {
		CHECK(mcp_ring_pop(&r, &out) == 0 && out.ms == 100 + i);
	}
	CHECK(mcp_ring_push(NULL, &in) == -1 && mcp_ring_push(&r, NULL) == -1);
	/* full ring across the index wrap, then pop one and push one */
	r.head = r.tail = 0xFFFFFFFFu - 10u;
	for (i = 0; i < MCP_RING_CAP; i++) {
		in.ms = i; in.frame = 0; in.input = 0; in.down = 0;
		CHECK(mcp_ring_push(&r, &in) == 0);
	}
	CHECK(mcp_ring_count(&r) == MCP_RING_CAP && mcp_ring_push(&r, &in) == -1);
	CHECK(mcp_ring_pop(&r, &out) == 0 && out.ms == 0);
	in.ms = 5000;
	CHECK(mcp_ring_push(&r, &in) == 0 && mcp_ring_count(&r) == MCP_RING_CAP);
}

/* Names are assembled at run time so no literal screenshot name sits in the source. */
static void mkname(char *dst, size_t cap, int mo, int d, int h, int mi, int sec, int ms, const char *suffix) {
	(void)snprintf(dst, cap, "%04d-%02d-%02d_%02d-%02d-%02d.%03d%s", 2026, mo, d, h, mi, sec, ms, suffix);
}

static void test_shots(void) {
	char dst[MCP_SHOT_NAME_MAX];
	char a[64], b[64], c[64], bad[64];
	mkname(a, sizeof(a), 10, 19, 12, 0, 0, 123, "_top.bmp");
	mkname(b, sizeof(b), 10, 19, 12, 0, 0, 456, "_top.bmp");
	mkname(c, sizeof(c), 10, 19, 12, 1, 0, 0, "_top.bmp");
	CHECK(strlen(a) == MCP_SHOT_NAME_LEN);
	CHECK(mcp_shot_is_top(a) && mcp_shot_is_top(b) && mcp_shot_is_top(c));
	mkname(bad, sizeof(bad), 10, 19, 12, 0, 0, 123, "_bot.bmp");
	CHECK(!mcp_shot_is_top(bad));
	/* malformed: wrong or missing parts */
	CHECK(!mcp_shot_is_top("_top.bmp"));
	CHECK(!mcp_shot_is_top("zz_top.bmp"));
	CHECK(!mcp_shot_is_top(""));
	CHECK(!mcp_shot_is_top(NULL));
	mkname(bad, sizeof(bad), 10, 19, 12, 0, 0, 123, "_top.bmp.tmp");
	CHECK(!mcp_shot_is_top(bad));                                  /* too long */
	mkname(bad, sizeof(bad), 10, 19, 12, 0, 0, 123, "_top.bm");
	CHECK(!mcp_shot_is_top(bad));                                  /* too short */
	strcpy(bad, a); bad[4] = '_';  CHECK(!mcp_shot_is_top(bad));   /* wrong separator */
	strcpy(bad, a); bad[10] = '-'; CHECK(!mcp_shot_is_top(bad));
	strcpy(bad, a); bad[19] = ',' ; CHECK(!mcp_shot_is_top(bad));
	strcpy(bad, a); bad[0] = 'x';  CHECK(!mcp_shot_is_top(bad));   /* letter for a digit */
	strcpy(bad, a); bad[22] = '/'; CHECK(!mcp_shot_is_top(bad));   /* just below '0' */
	strcpy(bad, a); bad[22] = ':'; CHECK(!mcp_shot_is_top(bad));   /* just above '9' */
	strcpy(bad, a); bad[5] = ' ';  CHECK(!mcp_shot_is_top(bad));
	strcpy(bad, "x"); strcat(bad, a); CHECK(!mcp_shot_is_top(bad));
	strcpy(bad, a); bad[23] = 'T'; CHECK(!mcp_shot_is_top(bad));   /* suffix is case exact */
	CHECK(mcp_shot_cmp(a, b) < 0 && mcp_shot_cmp(b, a) > 0 && mcp_shot_cmp(a, a) == 0);
	CHECK(mcp_shot_cmp(b, c) < 0);
	CHECK(mcp_shot_cmp(NULL, a) < 0 && mcp_shot_cmp(a, NULL) > 0 && mcp_shot_cmp(NULL, NULL) == 0);
	CHECK(mcp_shot_copy(dst, sizeof(dst), a) == 0 && strcmp(dst, a) == 0);
	CHECK(mcp_shot_copy(dst, 8, a) == -1 && dst[0] == '\0');
	CHECK(mcp_shot_copy(NULL, 8, a) == -1 && mcp_shot_copy(dst, 0, a) == -1);
}

int main(void) {
	test_names();
	test_mask();
	test_edges();
	test_csv();
	test_hist();
	test_ring();
	test_shots();
	if (g_fail != 0) {
		printf("test_edges: %d failure(s)\n", g_fail);
		return 1;
	}
	printf("test_edges: all passed\n");
	return 0;
}
