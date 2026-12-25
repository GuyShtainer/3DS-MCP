/* SPDX-License-Identifier: GPL-3.0-or-later */
/* ABI 1.6: the microphone feed (cmd 15 and the pump). */
#include "rig.h"

#define S1 0x5E550001u
#define CAP_BYTES 8192u /* the feed's buffer */

static uint8_t g_buf[CAP_BYTES];
static mcpprobe_feed g_feed;

/* a feed file: n samples at `rate`; returns its length */
static uint32_t make_feed(uint8_t *out, uint32_t rate, const int16_t *s, uint32_t n)
{
	uint32_t i;
	memset(out, 0, MCPPROBE_FEED_HDR_BYTES);
	memcpy(out, "MCPF", 4);
	mcpprobe_put_u32(out + 4, MCPPROBE_FEED_VERSION);
	mcpprobe_put_u32(out + 8, MCPPROBE_FEED_MIC);
	mcpprobe_put_u32(out + 12, rate);
	mcpprobe_put_u32(out + 16, 2u * n);
	for (i = 0; i < n; i++) {
		mcpprobe_put_u16(out + MCPPROBE_FEED_HDR_BYTES + 2u * i, (uint16_t)s[i]);
	}
	mcpprobe_put_u32(out + 20, mcpprobe_crc32(0, out + MCPPROBE_FEED_HDR_BYTES, 2u * n));
	return MCPPROBE_FEED_HDR_BYTES + 2u * n;
}

static void ready(rig *r, mcpprobe_feed *f)
{
	rig_opts o;
	rig_opts_default(&o);
	o.feed = f;
	if (f != NULL) {
		f->buf = g_buf;
		f->buf_bytes = CAP_BYTES;
	}
	CHECK_EQ(rig_init(r, &o), 0);
	rig_set_ms(r, 1000);
	rig_start(r);
	rig_session(r, S1);
	rig_advance(r, 250);
}

static void put_mic(rig *r, uint32_t seq, const uint8_t *b, uint32_t len)
{
	char name[64];
	mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_MIC, S1, seq, 0, 0);
	fake_put(&r->f, name, b, len);
}

static int has_mic(rig *r, uint32_t seq)
{
	char name[64];
	mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_MIC, S1, seq, 0, 0);
	return fake_find(&r->f, name) != NULL;
}

static int ask(rig *r, uint32_t seq, int cmd, uint32_t arg, uint32_t *status, uint32_t *value)
{
	reqspec q;
	ffile *f;
	mcpprobe_resp_hdr rh;
	memset(&q, 0, sizeof q);
	q.cmd = cmd;
	q.session = S1;
	q.seq = seq;
	q.nonce = rig_hdr(r)->boot_nonce;
	q.arg = arg;
	q.exp = rig_ms(r) + 3000;
	rig_put_req(r, &q);
	rig_tick_adv(r);
	f = rig_rsp(r, S1, seq);
	if (f == NULL || mcpprobe_resp_check(f->data, f->len, &rh) != 0 || rh.payload_bytes != 8) {
		return -1;
	}
	*status = mcpprobe_get_u32(f->data + 32);
	*value = mcpprobe_get_u32(f->data + 36);
	return rh.result == MCPPROBE_RES_OK ? 0 : -1;
}

static uint32_t mic_arg(uint32_t size)
{
	return (uint32_t)MCPPROBE_FEED_MIC << MCPPROBE_FEED_KIND_SHIFT | size;
}

/* ---- cmd 15 ---- */
static void test_feed_command(void)
{
	rig r;
	uint8_t b[256];
	int16_t s[4] = {1, -2, 3, -4};
	uint32_t st, val, len = make_feed(b, 16364, s, 4);
	ready(&r, &g_feed);
	put_mic(&r, 2, b, len);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_FEED, mic_arg(len), &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	CHECK_EQ(val, len);
	CHECK_EQ(mcpprobe_feed_mask(&g_feed), MCPPROBE_FEED_M_MIC);
	CHECK(!has_mic(&r, 2)); /* served: removed */
	/* cmd 7 clears it, and its value is the mask that was in force */
	CHECK_EQ(ask(&r, 3, MCPPROBE_CMD_OVERRIDE_CLEAR, 0, &st, &val), 0);
	CHECK_EQ(val, MCPPROBE_FEED_M_MIC);
	CHECK_EQ(mcpprobe_feed_mask(&g_feed), 0);
	/* stop ends it too */
	put_mic(&r, 4, b, len);
	CHECK_EQ(ask(&r, 4, MCPPROBE_CMD_FEED, mic_arg(len), &st, &val), 0);
	mcpprobe_core_stop(&r.core);
	CHECK_EQ(mcpprobe_feed_mask(&g_feed), 0);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* a bad file answers with the existing status words and the feed stays off (a good one before it is gone too: the buffer
   was overwritten) */
static void test_feed_bad_files(void)
{
	rig r;
	uint8_t b[256];
	int16_t s[4] = {1, -2, 3, -4};
	uint32_t st, val, len = make_feed(b, 16364, s, 4);
	ready(&r, &g_feed);
	put_mic(&r, 2, b, len);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_FEED, mic_arg(len), &st, &val), 0);
	b[MCPPROBE_FEED_HDR_BYTES] ^= 0x10; /* the data no longer match the header's CRC */
	put_mic(&r, 3, b, len);
	CHECK_EQ(ask(&r, 3, MCPPROBE_CMD_FEED, mic_arg(len), &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_CRC);
	CHECK_EQ(val, 0);
	CHECK_EQ(mcpprobe_feed_mask(&g_feed), 0);
	b[MCPPROBE_FEED_HDR_BYTES] ^= 0x10;
	put_mic(&r, 4, b, len - 1u); /* size one short */
	CHECK_EQ(ask(&r, 4, MCPPROBE_CMD_FEED, mic_arg(len), &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_SIZE);
	b[0] = 'X';
	put_mic(&r, 5, b, len);
	CHECK_EQ(ask(&r, 5, MCPPROBE_CMD_FEED, mic_arg(len), &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_MAGIC);
	CHECK_EQ(ask(&r, 6, MCPPROBE_CMD_FEED, mic_arg(len), &st, &val), 0); /* no file */
	CHECK_EQ(st, MCPPROBE_OVR_E_READ);
	CHECK_EQ(ask(&r, 7, MCPPROBE_CMD_FEED, mic_arg(CAP_BYTES), &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_RANGE);
	CHECK_EQ(val, CAP_BYTES - 1u);
	CHECK_EQ(ask(&r, 8, MCPPROBE_CMD_FEED, (uint32_t)MCPPROBE_FEED_CAM << 30 | len, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_UNSUPPORTED);
	CHECK_EQ(mcpprobe_feed_mask(&g_feed), 0);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

static void test_feed_without_buffer(void)
{
	rig r;
	uint32_t st, val;
	ready(&r, NULL);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_FEED, mic_arg(40), &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_UNSUPPORTED);
	rig_free(&r);
}

/* armed only once the answer is renamed: a rename that fails leaves the app's microphone as it was */
static uint32_t g_mask_at_rename;
static void on_rename(fake *f, int op)
{
	(void)f;
	if (op == OP_RENAME) {
		g_mask_at_rename = mcpprobe_feed_mask(&g_feed);
	}
}

static void test_feed_armed_after_answer(void)
{
	rig r;
	uint8_t b[256];
	int16_t s[4] = {1, -2, 3, -4};
	uint32_t st, val, len = make_feed(b, 16364, s, 4);
	ready(&r, &g_feed);
	g_mask_at_rename = 0xFFFFFFFFu;
	r.f.on_op = on_rename;
	put_mic(&r, 2, b, len);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_FEED, mic_arg(len), &st, &val), 0);
	CHECK_EQ(g_mask_at_rename, 0);
	CHECK_EQ(mcpprobe_feed_mask(&g_feed), MCPPROBE_FEED_M_MIC);
	mcpprobe_feed_clear(&g_feed);
	r.f.on_op = NULL;
	r.f.fail_op = OP_RENAME;
	r.f.fail_nth = r.f.op_count[OP_RENAME] + 1;
	put_mic(&r, 3, b, len);
	CHECK(ask(&r, 3, MCPPROBE_CMD_FEED, mic_arg(len), &st, &val) != 0);
	CHECK_EQ(mcpprobe_feed_mask(&g_feed), 0);
	CHECK_EQ(g_feed.state, MCPPROBE_FEED_OFF);
	rig_free(&r);
}

void run_feed(void)
{
	RUN(test_feed_command);
	RUN(test_feed_bad_files);
	RUN(test_feed_without_buffer);
	RUN(test_feed_armed_after_answer);
}
