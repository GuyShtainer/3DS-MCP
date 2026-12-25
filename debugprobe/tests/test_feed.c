/* SPDX-License-Identifier: GPL-3.0-or-later */
/* ABI 1.6: the microphone feed (cmd 15 and the pump). */
#include <math.h>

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
	memset(&g_feed, 0, sizeof g_feed);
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

/* ---- the pump, on a fake port ---- */
#define HZ 268111856u
#define APP_BYTES 8192u
#define TONE_N 2000u

typedef struct {
	uint64_t ticks;
	int tick_calls, starts, stops;
	mcpprobe_mic_args started;
	void (*on_ticks)(void); /* one shot, from inside the pump */
} fport;

static fport g_fp;
static int16_t g_tone[TONE_N];
static uint8_t g_app[APP_BYTES + 16];

static uint64_t fp_ticks(void *ctx)
{
	void (*hook)(void) = g_fp.on_ticks;
	(void)ctx;
	g_fp.tick_calls++;
	g_fp.on_ticks = NULL;
	if (hook != NULL) {
		hook();
	}
	return g_fp.ticks;
}
static void fp_flush(void *ctx, const void *p, uint32_t n) { (void)ctx; (void)p; (void)n; }
static int32_t fp_start(void *ctx, const mcpprobe_mic_args *a) { (void)ctx; g_fp.starts++; g_fp.started = *a; return 0; }
static int32_t fp_stop(void *ctx) { (void)ctx; g_fp.stops++; return 0; }
static const mcpprobe_feed_port g_port = {NULL, HZ, fp_ticks, NULL, fp_flush, fp_start, fp_stop};

static void load(const int16_t *s, uint32_t n)
{
	uint32_t len;
	CHECK_EQ(mcpprobe_feed_load_begin(&g_feed), 1);
	len = make_feed(g_buf, 16364, s, n);
	mcpprobe_feed_load_end(&g_feed, len);
	CHECK_EQ(mcpprobe_feed_arm(&g_feed), 1);
}

/* a fresh feed with `bytes` of app buffer (filled with 0xAA), armed with a 440 Hz sine */
static void pump_ready(uint32_t bytes)
{
	uint32_t i;
	for (i = 0; i < TONE_N; i++) {
		g_tone[i] = (int16_t)lround(30000.0 * sin(2.0 * 3.14159265358979 * 440.0 * i / 16364.0));
	}
	memset(&g_fp, 0, sizeof g_fp);
	memset(&g_feed, 0, sizeof g_feed);
	memset(g_app, 0xAA, sizeof g_app);
	g_feed.port = &g_port;
	mcpprobe_feed_reset(&g_feed, g_buf, CAP_BYTES);
	mcpprobe_feed_mic_buffer(&g_feed, g_app, bytes);
	load(g_tone, TONE_N);
}

static void after_ms(uint32_t ms)
{
	g_fp.ticks += (uint64_t)HZ * ms / 1000u + 1u;
	mcpprobe_feed_pump(&g_feed);
}

static void start(uint32_t encoding, uint32_t rate, uint32_t offset, uint32_t size, uint32_t loop)
{
	mcpprobe_mic_args a = {encoding, rate, offset, size, loop};
	CHECK_EQ(mcpprobe_feed_mic_start(&g_feed, &a), 0);
}

static void test_pump_plain(void)
{
	uint32_t i, bad = 0, word = 0, n;
	pump_ready(APP_BYTES);
	start(MCPPROBE_MIC_PCM16_SIGNED, 1, 0, APP_BYTES - 4u, 1);
	after_ms(100);
	CHECK_EQ(mcpprobe_feed_mic_offset(&g_feed, &word), 1);
	n = word / 2u;
	CHECK(n >= 1635u && n <= 1637u);
	for (i = 0; i < n && i < TONE_N; i++) {
		bad += mcpprobe_get_u16(g_app + 2u * i) != (uint16_t)g_tone[i];
	}
	CHECK_EQ(bad, 0);
	CHECK_EQ(g_app[2u * n], 0xAA);
	CHECK_EQ(g_fp.starts, 0); /* the real device was never started */
}

/* half the file's rate, signed 8-bit, a 512-byte buffer: every second sample, its high byte, wrapping before the word */
static void test_pump_converted_wrapping(void)
{
	uint32_t i, bad = 0, n = 818, cap = 508;
	pump_ready(512);
	start(MCPPROBE_MIC_PCM8_SIGNED, 3, 0, 512, 1);
	after_ms(100);
	for (i = 0; i < cap; i++) {
		uint32_t k = i < n - cap ? i + cap : i; /* the newest output sample at this place */
		bad += g_app[i] != (uint8_t)((uint16_t)g_tone[2u * k] >> 8);
	}
	CHECK_EQ(bad, 0);
	CHECK_EQ(mcpprobe_get_u32(g_app + 508), n - cap); /* the word holds the write position, never a sample */
	CHECK_EQ(g_app[512], 0xAA);
}

static void test_pump_one_shot(void)
{
	int sampling = -1;
	pump_ready(1024);
	start(MCPPROBE_MIC_PCM16_SIGNED, 1, 64, 512, 0);
	CHECK_EQ(mcpprobe_feed_mic_sampling(&g_feed, &sampling), 1);
	CHECK_EQ(sampling, 1);
	after_ms(100);
	CHECK_EQ(mcpprobe_feed_mic_sampling(&g_feed, &sampling), 1);
	CHECK_EQ(sampling, 0);
	CHECK_EQ(mcpprobe_get_u16(g_app + 64 + 510), (uint16_t)g_tone[255]);
	CHECK_EQ(g_app[63], 0xAA);
	CHECK_EQ(g_app[64 + 512], 0xAA);
	CHECK_EQ(mcpprobe_get_u32(g_app + 1020), 64 + 512);
	after_ms(100);
	CHECK_EQ(mcpprobe_get_u32(g_app + 1020), 64 + 512);
}

static int g_begin_inside;
static void begin_inside_pump(void)
{
	g_begin_inside = mcpprobe_feed_load_begin(&g_feed); /* the pump holds the lock: the buffer must not be touched */
}

static void test_pump_load_during_step(void)
{
	static int16_t next[64];
	uint32_t i, bad = 0;
	for (i = 0; i < 64; i++) {
		next[i] = (int16_t)(1000 + i);
	}
	pump_ready(APP_BYTES);
	start(MCPPROBE_MIC_PCM16_SIGNED, 1, 0, 128, 1);
	g_begin_inside = -1;
	g_fp.on_ticks = begin_inside_pump;
	after_ms(1);
	CHECK_EQ(g_begin_inside, 0);
	CHECK_EQ(g_app[0], 0xAA); /* it left without writing */
	load(next, 64);
	after_ms(1); /* 16 samples of the new file, from its first one */
	for (i = 0; i < 16; i++) {
		bad += mcpprobe_get_u16(g_app + 2u * i) != (uint16_t)next[i];
	}
	CHECK_EQ(bad, 0);
}

static void pump_inside_pump(void)
{
	mcpprobe_feed_pump(&g_feed); /* the other thread's */
}

static void test_pump_loser_skips(void)
{
	pump_ready(APP_BYTES);
	start(MCPPROBE_MIC_PCM16_SIGNED, 1, 0, 128, 1);
	g_fp.tick_calls = 0;
	g_fp.on_ticks = pump_inside_pump;
	after_ms(1);
	CHECK_EQ(g_fp.tick_calls, 1);
}

/* a feed armed while the real device samples stops it first; a clear starts it again as the app had */
static void test_pump_takes_over(void)
{
	pump_ready(APP_BYTES);
	mcpprobe_feed_clear(&g_feed);
	start(MCPPROBE_MIC_PCM8, 2, 32, 640, 1);
	CHECK_EQ(g_fp.starts, 1);
	mcpprobe_feed_pump(&g_feed);
	CHECK_EQ(g_app[32], 0xAA); /* nothing armed: the app's buffer is the real device's */
	load(g_tone, TONE_N);
	after_ms(10); /* takes over */
	CHECK_EQ(g_fp.stops, 1);
	after_ms(10);
	CHECK_EQ(g_app[32], 0x80); /* the sine's first sample, unsigned 8-bit */
	mcpprobe_feed_clear(&g_feed);
	after_ms(1);
	CHECK_EQ(g_fp.starts, 2);
	CHECK(g_fp.started.encoding == MCPPROBE_MIC_PCM8 && g_fp.started.rate == 2u && g_fp.started.offset == 32u &&
	      g_fp.started.size == 640u && g_fp.started.loop == 1u);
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
	RUN(test_pump_plain);
	RUN(test_pump_converted_wrapping);
	RUN(test_pump_one_shot);
	RUN(test_pump_load_during_step);
	RUN(test_pump_loser_skips);
	RUN(test_pump_takes_over);
}
