/* SPDX-License-Identifier: GPL-3.0-or-later */
/* Frame requests (4.6): the hand-off between the probe thread and the render thread, every result code. */
#include "rig.h"

#define S1 0x11111111u

static void ready_frame(rig *r)
{
	rig_opts o;
	rig_opts_default(&o);
	o.frame_cap = RIG_FRAME_CAP;
	CHECK_EQ(rig_init(r, &o), 0);
	rig_set_ms(r, 1000);
	rig_start(r);
	rig_session(r, S1);
	rig_advance(r, 250);
}

#define FRAME_PX (400u * 240u * 2u)

static void put_frame(rig *r, uint32_t seq, uint32_t screen, uint32_t eye, uint32_t life)
{
	reqspec s;
	memset(&s, 0, sizeof s);
	s.cmd = MCPPROBE_CMD_FRAME;
	s.session = S1;
	s.seq = seq;
	s.nonce = rig_hdr(r)->boot_nonce;
	s.screen = screen;
	s.eye = eye;
	s.exp = rig_ms(r) + life;
	rig_put_req(r, &s);
}

static mcpprobe_resp_hdr rsp_hdr(rig *r, uint32_t seq, const uint8_t **payload)
{
	mcpprobe_resp_hdr h;
	ffile *f = rig_rsp(r, S1, seq);
	memset(&h, 0, sizeof h);
	CHECK(f != NULL);
	if (f != NULL) {
		CHECK_EQ(mcpprobe_resp_check(f->data, f->len, &h), 0);
		if (payload != NULL) {
			*payload = f->data + 32;
		}
	}
	return h;
}

static void test_frame_ok(void)
{
	rig r;
	const uint8_t *pl = NULL;
	mcpprobe_resp_hdr h;
	mcpprobe_frame_hdr fh;
	int mark;
	uint32_t seq0;

	ready_frame(&r);
	r.g_w = 320; /* the bottom screen */
	mcpprobe_core_frame_end(&r.core); /* frames before the request count too */
	put_frame(&r, 2, 1, 0, 5000);     /* bottom, left */
	rig_tick(&r);
	mark = r.f.nlog;
	CHECK(r.core.wait.active);
	CHECK_EQ(MP_LD(&r.core.fstate), 1);
	/* while a frame is awaited the probe lists nothing: one request at a time */
	CHECK_EQ(rig_ops_after(&r, mark, OP_LIST), 0);
	CHECK_EQ(rig_tick(&r), 20); /* a short sleep while waiting */
	CHECK_EQ(rig_ops_after(&r, mark, OP_LIST), 0);
	CHECK(rig_rsp(&r, S1, 2) == NULL);
	seq0 = r.core.fhdr->seq;
	CHECK_EQ(seq0 & 1u, 0);
	rig_advance(&r, 16);
	mcpprobe_core_frame_end(&r.core); /* the render thread takes it */
	CHECK_EQ(MP_LD(&r.core.fstate), 3);
	CHECK_EQ(r.core.fhdr->seq, seq0 + 2); /* odd while copying, even when stable */
	rig_tick(&r);
	CHECK_EQ(MP_LD(&r.core.fstate), 0);
	CHECK(!r.core.wait.active);
	h = rsp_hdr(&r, 2, &pl);
	CHECK_EQ(h.cmd, MCPPROBE_CMD_FRAME);
	CHECK_EQ(h.result, MCPPROBE_RES_OK);
	CHECK_EQ(h.payload_bytes, 32 + 320 * 240 * 2);
	if (pl != NULL) {
		memcpy(&fh, pl, sizeof fh);
		CHECK_EQ(fh.req_session, S1);
		CHECK_EQ(fh.req_seq, 2);
		CHECK_EQ(fh.screen, 1);
		CHECK_EQ(fh.eye, 0);
		CHECK_EQ(fh.format, MCPPROBE_FMT_RGB565);
		CHECK_EQ(fh.width, 320);
		CHECK_EQ(fh.height, 240);
		CHECK_EQ(fh.layout, MCPPROBE_LAYOUT_GSP);
		CHECK_EQ(fh.pixel_bytes, 320u * 240u * 2u);
		CHECK_EQ(fh.app_frame, 2); /* the frames counter at capture */
		CHECK_EQ(fh.seq & 1u, 0);
		CHECK(memcmp(pl + 32, r.g_pix, 320u * 240u * 2u) == 0);
	}
	/* a later frame end changes nothing: the request is done */
	r.g_pix[0] ^= 0xFF;
	rig_advance(&r, 16);
	mcpprobe_core_frame_end(&r.core);
	CHECK_EQ(r.core.fhdr->seq, seq0 + 2);
	CHECK(r.core.fpix[0] != r.g_pix[0]);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

static void test_frame_results(void)
{
	rig r;
	mcpprobe_resp_hdr h;
	const uint8_t *pl = NULL;
	uint32_t seq = 2;

	ready_frame(&r);

	/* BAD_SCREEN: answered at once by the probe thread */
	put_frame(&r, seq, 2, 0, 5000);
	rig_tick_adv(&r);
	h = rsp_hdr(&r, seq, NULL);
	CHECK_EQ(h.result, MCPPROBE_RES_BAD_SCREEN);
	CHECK_EQ(h.payload_bytes, 0);
	CHECK(!r.core.wait.active);
	seq++;

	/* NO_EYE: the right eye of a 2D app */
	put_frame(&r, seq, 0, 1, 5000);
	rig_tick(&r);
	mcpprobe_core_frame_end(&r.core);
	rig_tick(&r);
	h = rsp_hdr(&r, seq, NULL);
	CHECK_EQ(h.result, MCPPROBE_RES_NO_EYE);
	CHECK_EQ(h.payload_bytes, 0);
	seq++;

	/* ... and in 3D mode the right eye is delivered */
	r.g_is3d = 1;
	rig_advance(&r, 250);
	put_frame(&r, seq, 0, 1, 5000);
	rig_tick(&r);
	mcpprobe_core_frame_end(&r.core);
	rig_tick(&r);
	h = rsp_hdr(&r, seq, &pl);
	CHECK_EQ(h.result, MCPPROBE_RES_OK);
	CHECK(pl != NULL && pl[0x0D] == 1); /* eye */
	r.g_is3d = 0;
	seq++;

	/* NO_FRAME: a getter that has no buffer (VRAM framebuffers), and a format the probe does not know */
	r.g_null = 1;
	rig_advance(&r, 250);
	put_frame(&r, seq, 0, 0, 5000);
	rig_tick(&r);
	mcpprobe_core_frame_end(&r.core);
	rig_tick(&r);
	h = rsp_hdr(&r, seq, NULL);
	CHECK_EQ(h.result, MCPPROBE_RES_NO_FRAME);
	r.g_null = 0;
	seq++;
	r.g_fmt = 9;
	rig_advance(&r, 250);
	put_frame(&r, seq, 0, 0, 5000);
	rig_tick(&r);
	mcpprobe_core_frame_end(&r.core);
	rig_tick(&r);
	h = rsp_hdr(&r, seq, NULL);
	CHECK_EQ(h.result, MCPPROBE_RES_NO_FRAME);
	r.g_fmt = MCPPROBE_FMT_BGR8;
	seq++;
	rig_advance(&r, 250);
	put_frame(&r, seq, 0, 0, 5000);
	rig_tick(&r);
	mcpprobe_core_frame_end(&r.core);
	rig_tick(&r);
	h = rsp_hdr(&r, seq, &pl);
	CHECK_EQ(h.result, MCPPROBE_RES_OK);
	CHECK_EQ(h.payload_bytes, 32 + 400 * 240 * 3); /* bytes per pixel from the format */
	seq++;
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* m2: a shape no screen has is NO_FRAME (a getter bug reads as "no frame", not a bad answer) */
static void test_frame_shape_is_checked(void)
{
	static const struct { int screen; uint16_t w, h; int ok; } shapes[] = {
		{0, 400, 240, 1}, {0, 800, 240, 1}, {1, 320, 240, 1},
		{0, 240, 400, 0}, /* libctru's unswapped 240 x N */
		{1, 240, 320, 0}, {0, 320, 240, 0}, {1, 400, 240, 0}, {0, 400, 239, 0}, {0, 0, 0, 0}, {0, 1, 1, 0}, {0, 800, 480, 0},
	};
	rig r;
	rig_opts o;
	size_t i;
	uint32_t seq = 2;
	rig_opts_default(&o);
	o.frame_cap = 384000u; /* room for an 800 x 240 RGB565 frame (wide mode) */
	CHECK_EQ(rig_init(&r, &o), 0);
	rig_set_ms(&r, 1000);
	rig_start(&r);
	rig_session(&r, S1);
	rig_advance(&r, 250);
	for (i = 0; i < sizeof shapes / sizeof shapes[0]; i++) {
		mcpprobe_resp_hdr h;
		r.g_w = shapes[i].w;
		r.g_h = shapes[i].h;
		r.g_fmt = MCPPROBE_FMT_RGBA4; /* 2 bytes per pixel */
		rig_advance(&r, 250);
		put_frame(&r, seq, (uint32_t)shapes[i].screen, 0, 5000);
		rig_tick(&r);
		mcpprobe_core_frame_end(&r.core);
		rig_tick(&r);
		h = rsp_hdr(&r, seq, NULL);
		if (shapes[i].ok) {
			CHECK_EQ(h.result, MCPPROBE_RES_OK);
			CHECK_EQ(h.payload_bytes, 32u + (uint32_t)shapes[i].w * shapes[i].h * 2u);
		} else {
			CHECK_EQ(h.result, MCPPROBE_RES_NO_FRAME);
			CHECK_EQ(h.payload_bytes, 0);
		}
		seq++;
	}
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* m4: TOO_BIG carries the size needed in a header of its own; the frame section (the last good frame) is not touched */
static void test_frame_too_big_leaves_the_section(void)
{
	rig r;
	rig_opts o;
	mcpprobe_resp_hdr h;
	const uint8_t *pl = NULL;
	uint8_t *before;
	uint32_t section;
	rig_opts_default(&o);
	o.frame_cap = 153600u; /* the smallest legal section: a 320 x 240 RGB565 frame fits, 400 x 240 does not */
	CHECK_EQ(rig_init(&r, &o), 0);
	rig_set_ms(&r, 1000);
	rig_start(&r);
	rig_session(&r, S1);
	rig_advance(&r, 250);
	section = 32u + o.frame_cap;
	/* a good frame first (the bottom screen) */
	r.g_w = 320;
	put_frame(&r, 2, 1, 0, 5000);
	rig_tick(&r);
	mcpprobe_core_frame_end(&r.core);
	rig_tick(&r);
	h = rsp_hdr(&r, 2, NULL);
	CHECK_EQ(h.result, MCPPROBE_RES_OK);
	before = malloc(section);
	memcpy(before, r.core.fhdr, section);
	/* now the top screen at 400 x 240: 192 000 bytes of pixels do not fit */
	r.g_w = 400;
	memset(r.g_pix, 0x5A, r.g_pix_cap);
	rig_advance(&r, 250);
	put_frame(&r, 3, 0, 0, 5000);
	rig_tick(&r);
	mcpprobe_core_frame_end(&r.core);
	rig_tick(&r);
	h = rsp_hdr(&r, 3, &pl);
	CHECK_EQ(h.result, MCPPROBE_RES_TOO_BIG);
	CHECK_EQ(h.payload_bytes, 32);
	if (pl != NULL) {
		mcpprobe_frame_hdr fh;
		memcpy(&fh, pl, sizeof fh);
		CHECK_EQ(fh.pixel_bytes, 400u * 240u * 2u);
		CHECK_EQ(fh.width, 400);
		CHECK_EQ(fh.height, 240);
		CHECK_EQ(fh.format, MCPPROBE_FMT_RGB565);
		CHECK_EQ(fh.req_session, S1);
		CHECK_EQ(fh.req_seq, 3);
		CHECK_EQ(fh.screen, 0);
		CHECK_EQ(fh.pad, 0);
		CHECK_EQ(fh.seq & 1u, 0);
	}
	CHECK(memcmp(before, r.core.fhdr, section) == 0); /* header and pixels: byte for byte what they were */
	free(before);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

static void test_frame_no_frame_in_window(void)
{
	/* no frame end within the window: NO_FRAME after half of it, and a late frame end copies nothing */
	rig r;
	mcpprobe_resp_hdr h;
	uint32_t seq0;
	ready_frame(&r);
	seq0 = r.core.fhdr->seq;
	put_frame(&r, 2, 0, 0, 4000);
	rig_tick(&r);
	CHECK(r.core.wait.active);
	rig_advance(&r, 1900);
	rig_tick(&r);
	CHECK(r.core.wait.active);
	CHECK(rig_rsp(&r, S1, 2) == NULL);
	rig_advance(&r, 200); /* past exp - (exp - t) / 2 */
	rig_tick(&r);
	CHECK(!r.core.wait.active);
	h = rsp_hdr(&r, 2, NULL);
	CHECK_EQ(h.result, MCPPROBE_RES_NO_FRAME);
	mcpprobe_core_frame_end(&r.core);
	CHECK_EQ(r.core.fhdr->seq, seq0);
	CHECK_EQ(MP_LD(&r.core.fstate), 0);
	CHECK_CLEAN(&r.f);
	rig_free(&r);

	/* the whole window passes with the probe thread starved: expired, counted once, nothing copied */
	ready_frame(&r);
	seq0 = r.core.fhdr->seq;
	put_frame(&r, 2, 0, 0, 4000);
	rig_tick(&r);
	CHECK(r.core.wait.active);
	rig_advance(&r, 4100);
	rig_tick(&r);
	CHECK(!r.core.wait.active);
	CHECK_EQ(rig_hdr(&r)->req_expired, 1);
	CHECK(rig_rsp(&r, S1, 2) == NULL);
	mcpprobe_core_frame_end(&r.core);
	CHECK_EQ(r.core.fhdr->seq, seq0);
	rig_free(&r);

	/* the render thread takes the request after <exp>: no copy (the check of 3.4), a result the answer cannot use */
	ready_frame(&r);
	seq0 = r.core.fhdr->seq;
	put_frame(&r, 2, 0, 0, 4000);
	rig_tick(&r);
	rig_advance(&r, 4100);
	mcpprobe_core_frame_end(&r.core);
	CHECK_EQ(r.core.fhdr->seq, seq0);
	CHECK_EQ(r.core.freq.result, MCPPROBE_RES_NO_FRAME);
	rig_tick(&r);
	CHECK_EQ(rig_hdr(&r)->req_expired, 1);
	CHECK(rig_rsp(&r, S1, 2) == NULL);
	CHECK_EQ(MP_LD(&r.core.fstate), 0);
	rig_free(&r);
}

static void test_frame_cancelled_by_wake_and_compiled_out(void)
{
	rig r;
	rig_opts o;
	uint32_t seq0;
	mcpprobe_resp_hdr h;

	ready_frame(&r);
	seq0 = r.core.fhdr->seq;
	put_frame(&r, 2, 0, 0, 4000);
	rig_tick(&r);
	CHECK(r.core.wait.active);
	mcpprobe_core_apt_event(&r.core, MCPPROBE_APT_WAKE);
	rig_tick(&r);
	CHECK(!r.core.wait.active);
	CHECK_EQ(rig_hdr(&r)->req_rejected, 1);
	mcpprobe_core_frame_end(&r.core);
	CHECK_EQ(r.core.fhdr->seq, seq0);
	rig_free(&r);

	/* frames compiled out: NO_FRAME at once */
	rig_opts_default(&o);
	o.frame_cap = 0;
	CHECK_EQ(rig_init(&r, &o), 0);
	rig_set_ms(&r, 1000);
	rig_start(&r);
	rig_session(&r, S1);
	rig_advance(&r, 250);
	put_frame(&r, 2, 0, 0, 4000);
	rig_tick(&r);
	h = rsp_hdr(&r, 2, NULL);
	CHECK_EQ(h.result, MCPPROBE_RES_NO_FRAME);
	mcpprobe_core_frame_end(&r.core); /* harmless */
	rig_free(&r);
}

static const void *custom_getter(int screen, int eye, void *ctx, uint16_t *w, uint16_t *h, uint16_t *fmt, int *is3d)
{
	static uint8_t px[320 * 240 * 2];
	int i;
	for (i = 0; i < 64; i++) {
		px[i] = (uint8_t)(screen * 100 + eye * 10 + i);
	}
	*w = 320;
	*h = 240;
	*fmt = MCPPROBE_FMT_RGB565;
	*is3d = 1;
	(*(int *)ctx)++;
	return px;
}

static void test_frame_custom_getter(void)
{
	rig r;
	int calls = 0;
	const uint8_t *pl = NULL;
	ready_frame(&r);
	mcpprobe_core_set_getter(&r.core, 1, 1, custom_getter, &calls); /* bottom, right: registered */
	put_frame(&r, 2, 1, 1, 4000);
	rig_tick(&r);
	mcpprobe_core_frame_end(&r.core);
	rig_tick(&r);
	CHECK_EQ(calls, 1);
	(void)rsp_hdr(&r, 2, &pl);
	CHECK(pl != NULL && pl[32] == 110 && pl[32 + 5] == 115);
	/* other screens still use the default */
	rig_advance(&r, 250);
	put_frame(&r, 3, 0, 0, 4000);
	rig_tick(&r);
	mcpprobe_core_frame_end(&r.core);
	rig_tick(&r);
	CHECK_EQ(calls, 1);
	(void)rsp_hdr(&r, 3, &pl);
	CHECK(pl != NULL && memcmp(pl + 32, r.g_pix, 400u * 240u * 2u) == 0);
	rig_free(&r);
}

void run_frame(void)
{
	RUN(test_frame_ok);
	RUN(test_frame_results);
	RUN(test_frame_shape_is_checked);
	RUN(test_frame_too_big_leaves_the_section);
	RUN(test_frame_no_frame_in_window);
	RUN(test_frame_cancelled_by_wake_and_compiled_out);
	RUN(test_frame_custom_getter);
}
