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

/* ---------------------------------------------------------------- the camera (ABI 1.7) */
#define CAM_BUF_BYTES (MCPPROBE_CAM_FILE_BYTES + 32u) /* 192064, as the test app has it */

static uint8_t g_cam_buf[CAM_BUF_BYTES], g_pic[MCPPROBE_CAM_FILE_BYTES], g_frame[MCPPROBE_CAM_BYTES];
static mcpprobe_camfeed g_cam;

typedef struct {
	uint64_t ticks;
	int starts, stops, flushes;
	uint32_t started, stopped;
} cport;
static cport g_cp;

static uint64_t cp_ticks(void *ctx) { (void)ctx; return g_cp.ticks; }
static void cp_flush(void *ctx, const void *p, uint32_t n) { (void)ctx; (void)p; (void)n; g_cp.flushes++; }
static int32_t cp_start(void *ctx, uint32_t port) { (void)ctx; g_cp.starts++; g_cp.started = port; return 0; }
static int32_t cp_stop(void *ctx, uint32_t port) { (void)ctx; g_cp.stops++; g_cp.stopped = port; return 0; }
static const mcpprobe_cam_port g_cam_port = {NULL, HZ, cp_ticks, cp_flush, cp_start, cp_stop};
static const mcpprobe_feed_port g_cam_load = {NULL, HZ, cp_ticks, NULL, cp_flush, NULL, NULL};

/* a picture file whose pixels are all `pixel`; returns its length */
static uint32_t make_picture(uint8_t *out, uint16_t pixel)
{
	uint32_t i;
	memset(out, 0, MCPPROBE_FEED_HDR_BYTES);
	memcpy(out, "MCPF", 4);
	mcpprobe_put_u32(out + 4, MCPPROBE_FEED_VERSION);
	mcpprobe_put_u32(out + 8, MCPPROBE_FEED_CAM);
	mcpprobe_put_u32(out + 12, MCPPROBE_CAM_W | MCPPROBE_CAM_H << 16);
	mcpprobe_put_u32(out + 16, MCPPROBE_CAM_BYTES);
	for (i = 0; i < MCPPROBE_CAM_BYTES; i += 2u) {
		mcpprobe_put_u16(out + MCPPROBE_FEED_HDR_BYTES + i, pixel);
	}
	mcpprobe_put_u32(out + 20, mcpprobe_crc32(0, out + MCPPROBE_FEED_HDR_BYTES, MCPPROBE_CAM_BYTES));
	return MCPPROBE_CAM_FILE_BYTES;
}

static void cam_fresh(void)
{
	memset(&g_cp, 0, sizeof g_cp);
	memset(&g_cam, 0, sizeof g_cam);
	memset(g_frame, 0xAA, sizeof g_frame);
	g_cam.port = &g_cam_port;
	g_cam.f.port = &g_cam_load;
	mcpprobe_feed_reset(&g_cam.f, g_cam_buf, CAM_BUF_BYTES);
}

/* the app sets its outer camera up as the feed takes it */
static void cam_setup(void)
{
	mcpprobe_cam_size(&g_cam, MCPPROBE_CAM_SELECT_OUT1, 400, 240);
	mcpprobe_cam_format(&g_cam, MCPPROBE_CAM_SELECT_OUT1, MCPPROBE_CAM_RGB565);
	mcpprobe_cam_activate(&g_cam, MCPPROBE_CAM_SELECT_OUT1);
}

static void cam_load(uint16_t pixel)
{
	uint32_t len;
	CHECK_EQ(mcpprobe_feed_load_begin(&g_cam.f), 1);
	len = make_picture(g_cam_buf, pixel);
	mcpprobe_feed_load_end(&g_cam.f, len);
	CHECK_EQ(mcpprobe_feed_arm(&g_cam.f), 1);
}

static int cam_frame(uint32_t port)
{
	return mcpprobe_cam_receive(&g_cam, g_frame, port, MCPPROBE_CAM_BYTES);
}

static void test_cam_match(void)
{
	cam_fresh();
	CHECK_EQ(mcpprobe_cam_match(&g_cam, MCPPROBE_CAM_PORT_1), 0); /* never set */
	mcpprobe_cam_activate(&g_cam, MCPPROBE_CAM_SELECT_OUT1);
	CHECK_EQ(mcpprobe_cam_match(&g_cam, MCPPROBE_CAM_PORT_1), 0); /* active, never set */
	cam_setup();
	CHECK_EQ(mcpprobe_cam_match(&g_cam, MCPPROBE_CAM_PORT_1), 1);
	CHECK_EQ(mcpprobe_cam_match(&g_cam, MCPPROBE_CAM_PORT_BOTH), 0);
	CHECK_EQ(mcpprobe_cam_match(&g_cam, 0), 0);
	mcpprobe_cam_size(&g_cam, MCPPROBE_CAM_SELECT_OUT1, 640, 480);
	CHECK_EQ(mcpprobe_cam_match(&g_cam, MCPPROBE_CAM_PORT_1), 0);
	cam_setup();
	mcpprobe_cam_format(&g_cam, MCPPROBE_CAM_SELECT_OUT1, 0); /* YUV */
	CHECK_EQ(mcpprobe_cam_match(&g_cam, MCPPROBE_CAM_PORT_1), 0);
	cam_setup();
	mcpprobe_cam_activate(&g_cam, MCPPROBE_CAM_SELECT_IN1); /* the inner camera */
	mcpprobe_cam_size(&g_cam, MCPPROBE_CAM_SELECT_IN1, 400, 240);
	mcpprobe_cam_format(&g_cam, MCPPROBE_CAM_SELECT_IN1, MCPPROBE_CAM_RGB565);
	CHECK_EQ(mcpprobe_cam_match(&g_cam, MCPPROBE_CAM_PORT_1), 0);
	mcpprobe_cam_activate(&g_cam, MCPPROBE_CAM_SELECT_OUT2); /* size and format are per camera: the second is unset */
	CHECK_EQ(mcpprobe_cam_match(&g_cam, MCPPROBE_CAM_PORT_2), 0);
}

/* a feed armed while the real camera captures takes over at the next frame; a clear starts the real one again */
static void test_cam_takes_over(void)
{
	int done = 9, busy = 9;
	cam_fresh();
	cam_setup();
	CHECK_EQ(mcpprobe_cam_start(&g_cam, MCPPROBE_CAM_PORT_1), 0);
	CHECK_EQ(g_cp.starts, 1);
	CHECK_EQ(cam_frame(MCPPROBE_CAM_PORT_1), 0); /* not armed: the real camera */
	CHECK_EQ(mcpprobe_cam_finished(&g_cam, MCPPROBE_CAM_PORT_1, &done), 0);
	cam_load(0xF800);
	CHECK_EQ(g_cp.stops, 0); /* arming alone leaves a frame the app may wait for */
	CHECK_EQ(cam_frame(MCPPROBE_CAM_PORT_1), 1);
	CHECK_EQ(g_cp.stops, 1);
	CHECK_EQ(g_frame[0], 0x00);
	CHECK_EQ(g_frame[1], 0xF8);
	CHECK_EQ(g_frame[MCPPROBE_CAM_BYTES - 1u], 0xF8);
	CHECK_EQ(g_cp.flushes, 1);
	CHECK_EQ(mcpprobe_cam_finished(&g_cam, MCPPROBE_CAM_PORT_1, &done), 1);
	CHECK_EQ(done, 0);
	g_cp.ticks += HZ / MCPPROBE_CAM_FPS;
	CHECK_EQ(mcpprobe_cam_finished(&g_cam, MCPPROBE_CAM_PORT_1, &done), 1);
	CHECK_EQ(done, 1);
	CHECK_EQ(mcpprobe_cam_busy(&g_cam, MCPPROBE_CAM_PORT_1, &busy), 1);
	CHECK_EQ(busy, 1);
	CHECK_EQ(mcpprobe_cam_clear_buffer(&g_cam, MCPPROBE_CAM_PORT_1), 1);
	mcpprobe_cam_pump(&g_cam);
	CHECK_EQ(g_cp.starts, 1); /* still armed */
	mcpprobe_feed_clear(&g_cam.f);
	mcpprobe_cam_pump(&g_cam);
	CHECK_EQ(g_cp.starts, 2);
	CHECK_EQ(g_cp.started, MCPPROBE_CAM_PORT_1);
	CHECK_EQ(mcpprobe_cam_busy(&g_cam, MCPPROBE_CAM_PORT_1, &busy), 0);
	CHECK_EQ(mcpprobe_cam_finished(&g_cam, MCPPROBE_CAM_PORT_1, &done), 1); /* the frame already given still ends */
	CHECK_EQ(cam_frame(MCPPROBE_CAM_PORT_1), 0);
	CHECK_EQ(mcpprobe_cam_finished(&g_cam, MCPPROBE_CAM_PORT_1, &done), 0);
	CHECK_EQ(mcpprobe_cam_stop(&g_cam, MCPPROBE_CAM_PORT_1), 0);
	CHECK_EQ(g_cp.stops, 2);
}

/* started while armed: the real camera is never opened; one the app did not start is not started by a clear */
static void test_cam_never_opens(void)
{
	cam_fresh();
	cam_setup();
	cam_load(0x07E0);
	CHECK_EQ(mcpprobe_cam_start(&g_cam, MCPPROBE_CAM_PORT_1), 0);
	CHECK_EQ(cam_frame(MCPPROBE_CAM_PORT_1), 1);
	CHECK_EQ(mcpprobe_cam_stop(&g_cam, MCPPROBE_CAM_PORT_1), 0);
	mcpprobe_feed_clear(&g_cam.f);
	mcpprobe_cam_pump(&g_cam);
	CHECK_EQ(g_cp.starts, 0);
	CHECK_EQ(g_cp.stops, 0);
	cam_load(0x001F);
	CHECK_EQ(cam_frame(MCPPROBE_CAM_PORT_1), 1); /* a frame asked for before any start */
	mcpprobe_cam_exit(&g_cam);
	CHECK_EQ(g_cp.starts, 0);
}

/* another size, a short buffer or both ports: the real camera answers, started again first; exit gives it back too */
static void test_cam_falls_back(void)
{
	cam_fresh();
	cam_setup();
	cam_load(0x1234);
	CHECK_EQ(mcpprobe_cam_start(&g_cam, MCPPROBE_CAM_PORT_1), 0);
	CHECK_EQ(cam_frame(MCPPROBE_CAM_PORT_1), 1);
	CHECK_EQ(g_cam.missed, 0);
	CHECK_EQ(mcpprobe_cam_receive(&g_cam, g_frame, MCPPROBE_CAM_PORT_1, MCPPROBE_CAM_BYTES - 2u), 0);
	CHECK_EQ(g_cp.starts, 1);
	CHECK_EQ(g_cam.missed, 1);
	CHECK_EQ(cam_frame(MCPPROBE_CAM_PORT_1), 1);
	CHECK_EQ(cam_frame(MCPPROBE_CAM_PORT_BOTH), 0);
	CHECK_EQ(g_cp.starts, 2);
	CHECK_EQ(cam_frame(MCPPROBE_CAM_PORT_1), 1);
	/* the next file is being loaded: the frame stays as it was and the real camera stays shut */
	memset(g_frame, 0x55, sizeof g_frame);
	CHECK_EQ(mcpprobe_feed_load_begin(&g_cam.f), 1);
	CHECK_EQ(cam_frame(MCPPROBE_CAM_PORT_1), 1);
	CHECK_EQ(g_frame[0], 0x55);
	CHECK_EQ(g_cp.starts, 2);
	cam_load(0x1234);
	mcpprobe_cam_exit(&g_cam);
	CHECK_EQ(g_cp.starts, 3);
	CHECK_EQ(mcpprobe_cam_mask(&g_cam), 0);
}

/* camExit without CAMU_StopCapture: a later clear starts no camera the app did not ask for */
static void test_cam_closed_while_fed(void)
{
	int out = 9;
	cam_fresh();
	cam_setup();
	cam_load(0x1234);
	CHECK_EQ(mcpprobe_cam_start(&g_cam, MCPPROBE_CAM_PORT_1), 0);
	CHECK_EQ(cam_frame(MCPPROBE_CAM_PORT_1), 1);
	mcpprobe_cam_closed(&g_cam);
	CHECK_EQ(mcpprobe_cam_busy(&g_cam, MCPPROBE_CAM_PORT_1, &out), 0);
	CHECK_EQ(mcpprobe_cam_finished(&g_cam, MCPPROBE_CAM_PORT_1, &out), 0);
	CHECK_EQ(mcpprobe_cam_match(&g_cam, MCPPROBE_CAM_PORT_1), 0);
	mcpprobe_feed_clear(&g_cam.f);
	mcpprobe_cam_pump(&g_cam);
	CHECK_EQ(g_cp.starts, 0);
	/* opened again: the picture still answers once the app has set its camera up */
	cam_load(0x1234);
	cam_setup();
	CHECK_EQ(mcpprobe_cam_start(&g_cam, MCPPROBE_CAM_PORT_1), 0);
	CHECK_EQ(cam_frame(MCPPROBE_CAM_PORT_1), 1);
	CHECK_EQ(g_cp.starts, 0);
}

static void cam_ready(rig *r)
{
	rig_opts o;
	cam_fresh();
	memset(&g_feed, 0, sizeof g_feed);
	g_feed.buf = g_buf;
	g_feed.buf_bytes = CAP_BYTES;
	rig_opts_default(&o);
	o.feed = &g_feed;
	o.cam = &g_cam;
	CHECK_EQ(rig_init(r, &o), 0);
	rig_set_ms(r, 1000);
	rig_start(r);
	rig_session(r, S1);
	rig_advance(r, 250);
}

static void put_cam(rig *r, uint32_t seq, const uint8_t *b, uint32_t len)
{
	char name[64];
	mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_CAM, S1, seq, 0, 0);
	fake_put(&r->f, name, b, len);
}

static uint32_t cam_arg(uint32_t size)
{
	return (uint32_t)MCPPROBE_FEED_CAM << MCPPROBE_FEED_KIND_SHIFT | size;
}

static void test_cam_command(void)
{
	rig r;
	uint8_t b[256];
	int16_t s[4] = {1, -2, 3, -4};
	uint32_t st, val, len = make_picture(g_pic, 0xF800), mic = make_feed(b, 16364, s, 4);
	char name[64];
	cam_ready(&r);
	put_cam(&r, 2, g_pic, len);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_FEED, cam_arg(len), &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	CHECK_EQ(val, len);
	CHECK_EQ(mcpprobe_cam_mask(&g_cam), MCPPROBE_FEED_M_CAM);
	mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_CAM, S1, 2, 0, 0);
	CHECK(fake_find(&r.f, name) == NULL); /* served: removed */
	put_mic(&r, 3, b, mic);
	CHECK_EQ(ask(&r, 3, MCPPROBE_CMD_FEED, mic_arg(mic), &st, &val), 0);
	CHECK_EQ(mcpprobe_feed_mask(&g_feed), MCPPROBE_FEED_M_MIC);
	CHECK_EQ(ask(&r, 4, MCPPROBE_CMD_OVERRIDE_CLEAR, 0, &st, &val), 0);
	CHECK_EQ(val, MCPPROBE_FEED_M_MIC | MCPPROBE_FEED_M_CAM);
	CHECK_EQ(mcpprobe_cam_mask(&g_cam), 0);
	CHECK_EQ(mcpprobe_feed_mask(&g_feed), 0);
	/* bad files leave the feed off */
	g_pic[MCPPROBE_FEED_HDR_BYTES] ^= 1;
	put_cam(&r, 5, g_pic, len);
	CHECK_EQ(ask(&r, 5, MCPPROBE_CMD_FEED, cam_arg(len), &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_CRC);
	g_pic[MCPPROBE_FEED_HDR_BYTES] ^= 1;
	put_cam(&r, 6, g_pic, len - 1u);
	CHECK_EQ(ask(&r, 6, MCPPROBE_CMD_FEED, cam_arg(len), &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_SIZE);
	CHECK_EQ(mcpprobe_cam_mask(&g_cam), 0);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
	/* another width and height, and a picture that is not one whole frame */
	mcpprobe_put_u32(g_pic + 12, 640u | 480u << 16);
	CHECK_EQ(mcpprobe_feed_check(g_pic, len, len, MCPPROBE_FEED_CAM), MCPPROBE_OVR_E_MAGIC);
	mcpprobe_put_u32(g_pic + 12, MCPPROBE_CAM_W | MCPPROBE_CAM_H << 16);
	mcpprobe_put_u32(g_pic + 16, 4u);
	mcpprobe_put_u32(g_pic + 20, mcpprobe_crc32(0, g_pic + MCPPROBE_FEED_HDR_BYTES, 4u));
	CHECK_EQ(mcpprobe_feed_check(g_pic, 36, 36, MCPPROBE_FEED_CAM), MCPPROBE_OVR_E_SIZE);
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
	RUN(test_cam_match);
	RUN(test_cam_takes_over);
	RUN(test_cam_never_opens);
	RUN(test_cam_falls_back);
	RUN(test_cam_closed_while_fed);
	RUN(test_cam_command);
}
