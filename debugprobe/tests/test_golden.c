/* SPDX-License-Identifier: GPL-3.0-or-later */
/* Every golden file (plan v3 4) round-trips byte for byte: parsed, rebuilt from its field values, and - for the
   answers - produced by the core itself. */
#include "rig.h"

#define GOLDEN_DIR "golden/"

static uint8_t *read_hex(const char *name, size_t *len)
{
	char path[128];
	FILE *fp;
	uint8_t *out;
	size_t n = 0;
	int hi = -1, c;
	snprintf(path, sizeof path, GOLDEN_DIR "%s", name);
	fp = fopen(path, "rb");
	if (fp == NULL) {
		printf("  cannot open %s\n", path);
		g_fails++;
		*len = 0;
		return calloc(1, 1);
	}
	out = malloc(1 << 20);
	while ((c = fgetc(fp)) != EOF) {
		int v;
		if (c == '\n' || c == '\r' || c == ' ') {
			continue;
		}
		v = (c >= '0' && c <= '9') ? c - '0' : (c >= 'a' && c <= 'f') ? c - 'a' + 10 : -1;
		CHECK(v >= 0);
		if (hi < 0) {
			hi = v;
		} else {
			out[n++] = (uint8_t)(hi * 16 + v);
			hi = -1;
		}
	}
	CHECK(hi < 0);
	fclose(fp);
	*len = n;
	return out;
}

#define LOG_SIZE 16384u
#define FRAME_CAP 288000u

static void golden_header(mcpprobe_header *h, const mcpprobe_layout *lay)
{
	const char *bid = "0123456789ab+probe";
	memset(h, 0, sizeof *h);
	memcpy(h->magic, "MCPB", 4);
	h->abi_major = 1;
	h->abi_minor = 0;
	h->header_bytes = 0x100;
	h->total_bytes = lay->total_bytes;
	h->boot_nonce = 0x5EED1234;
	h->state = 0x0D;
	h->poll_ms = 250;
	h->uptime_ms = 123456;
	h->polls = 480;
	h->poll_errors = 0;
	h->poll_wall_ms_total = 9600;
	h->poll_us_max = 2100;
	h->fs_calls = 1440;
	h->req_session = 0xA1B2C3D4;
	h->req_seq = 7;
	h->req_result = 0;
	h->req_rejected = 1;
	h->req_expired = 0;
	h->req_superseded = 2;
	h->names_overflow = 0;
	h->hush_until_ms = 120000;
	h->hush_polls_at_start = 400;
	h->hush_polls_at_end = 400;
	h->hush_fs_calls_at_start = 1200;
	h->hush_fs_calls_at_end = 1200;
	h->hush_count = 1;
	h->clock_epoch = 0;
	h->chunk_us_max = 3100;
	h->op_us_max = 1800;
	h->frame_copy_us_max = 900;
	h->hush_started_ms = 110000;
	h->foreign_files = 0;
	memcpy(h->build_id, bid, strlen(bid));
	memcpy(h->proc8, "0MCPTEST", 8);
	h->counters_off = lay->counters_off;
	h->counters_bytes = 0x800;
	h->pub_off = lay->pub_off;
	h->pub_bytes = 0x920;
	h->log_off = lay->log_off;
	h->log_bytes = lay->log_bytes;
	h->frame_off = lay->frame_off;
	h->frame_bytes = lay->frame_bytes;
	h->pub_ms = 1000;
}

static void golden_counters(mcpprobe_counters *c)
{
	uint32_t hist[7] = {0, 7300, 60, 12, 6, 1, 1};
	memset(c, 0, sizeof *c);
	c->n_counters = 2;
	c->n_spans = 1;
	c->frames = 7380;
	c->frame_us_last = 16650;
	c->frame_us_max = 49900;
	c->max_epoch = 0;
	memcpy(c->hist, hist, sizeof hist);
	memcpy(c->counters[0].name, "frames", 6);
	c->counters[0].value = 7380;
	memcpy(c->counters[1].name, "edges", 5);
	c->counters[1].value = 1234;
	memcpy(c->spans[0].name, "render", 6);
	c->spans[0].busy_ticks = 0x0000000123456789ull;
	c->spans[0].count = 7380;
	c->spans[0].max_us = 16000;
}

static void test_layout_and_header_counters_pub(void)
{
	mcpprobe_layout lay;
	size_t n;
	uint8_t *gh = read_hex("header.hex", &n), *gc, *gp;
	mcpprobe_header h;
	mcpprobe_counters ct;
	CHECK_EQ(mcpprobe_layout_make(&lay, LOG_SIZE, FRAME_CAP), 0);
	CHECK_EQ(n, 0x100);
	/* the layout equals the golden header's section table */
	CHECK_EQ(lay.counters_off, mcpprobe_get_u32(gh + 0xC8));
	CHECK_EQ(lay.pub_off, mcpprobe_get_u32(gh + 0xD0));
	CHECK_EQ(lay.log_off, mcpprobe_get_u32(gh + 0xD8));
	CHECK_EQ(lay.log_bytes, mcpprobe_get_u32(gh + 0xDC));
	CHECK_EQ(lay.frame_off, mcpprobe_get_u32(gh + 0xE0));
	CHECK_EQ(lay.frame_bytes, mcpprobe_get_u32(gh + 0xE4));
	CHECK_EQ(lay.total_bytes, mcpprobe_get_u32(gh + 0x0C));
	CHECK_EQ(lay.log_off, 0x1220);
	/* built from field values: identical bytes */
	golden_header(&h, &lay);
	CHECK(memcmp(&h, gh, 0x100) == 0);
	/* parsed: a golden header read back through the struct has the documented values */
	memcpy(&h, gh, 0x100);
	CHECK(memcmp(h.magic, "MCPB", 4) == 0);
	CHECK_EQ(h.req_session, 0xA1B2C3D4);
	CHECK_EQ(h.hush_started_ms, 110000);
	CHECK_EQ(h.pub_ms, 1000);
	CHECK(strcmp(h.build_id, "0123456789ab+probe") == 0);

	gc = read_hex("counters.hex", &n);
	CHECK_EQ(n, 0x800);
	golden_counters(&ct);
	CHECK(memcmp(&ct, gc, 0x800) == 0);

	gp = read_hex("pub.hex", &n);
	CHECK_EQ(n, 0x920);
	{
		/* the pub copy of the core, fed the golden header and counters, with pub_done = pub_begin = 42 */
		rig r;
		rig_opts o;
		rig_opts_default(&o);
		o.log_size = LOG_SIZE;
		o.frame_cap = FRAME_CAP;
		CHECK_EQ(rig_init(&r, &o), 0);
		memcpy(r.core.hdr, gh, 0x100);
		memcpy(r.core.ctr, gc, 0x800);
		r.core.pub->pub_done = 41;
		r.core.pub->pub_begin = 41;
		mcpprobe_core_pub_copy(&r.core, 123400);
		CHECK(memcmp(r.core.pub, gp, 0x920) == 0);
		CHECK_EQ(r.core.pub->pub_done, 42);
		CHECK_EQ(r.core.pub->pub_begin, 42);
		rig_free(&r);
	}
	free(gh);
	free(gc);
	free(gp);
}

static void test_requests_markers(void)
{
	size_t n, nm;
	uint8_t *hello = read_hex("request-hello.hex", &n), *hush, buf[64];
	uint8_t *names = read_hex("marker-names.hex", &nm);
	mcpprobe_req rq, rb;
	mcpprobe_name nmx;
	char line[64], out[64];
	size_t pos = 0, len;

	CHECK_EQ(n, 64);
	CHECK_EQ(mcpprobe_req_parse(hello, n, &rq), MCPPROBE_REQ_OK);
	CHECK_EQ(rq.cmd, MCPPROBE_CMD_HELLO);
	CHECK_EQ(rq.nonce, 0);
	CHECK_EQ(rq.session, 0xA1B2C3D4);
	CHECK_EQ(rq.seq, 1);
	rb = rq;
	mcpprobe_req_build(buf, &rb);
	CHECK(memcmp(buf, hello, 64) == 0);
	CHECK_EQ(rb.crc, rq.crc);

	hush = read_hex("request-hush.hex", &n);
	CHECK_EQ(n, 64);
	CHECK_EQ(mcpprobe_req_parse(hush, n, &rq), MCPPROBE_REQ_OK);
	CHECK_EQ(rq.cmd, MCPPROBE_CMD_HUSH);
	CHECK_EQ(rq.nonce, 0x5EED1234);
	CHECK_EQ(rq.seq, 2);
	CHECK_EQ(rq.arg, 30);
	rb = rq;
	mcpprobe_req_build(buf, &rb);
	CHECK(memcmp(buf, hush, 64) == 0);

	/* marker names: one per line; each parses, reformats to itself, and carries its request's CRC */
	{
		int idx = 0;
		while (pos < nm) {
			len = 0;
			while (pos + len < nm && names[pos + len] != '\n') {
				len++;
			}
			CHECK(pos + len < nm); /* newline-terminated */
			memcpy(line, names + pos, len);
			line[len] = '\0';
			CHECK_EQ(mcpprobe_name_parse(line, &nmx), MCPPROBE_NAME_GO);
			CHECK_EQ(mcpprobe_name_format(out, sizeof out, MCPPROBE_NAME_GO, nmx.session, nmx.seq, nmx.exp, nmx.crc), (int)len);
			CHECK(strcmp(out, line) == 0);
			CHECK_EQ(nmx.session, 0xA1B2C3D4);
			CHECK_EQ(nmx.seq, (uint32_t)idx + 1);
			CHECK_EQ(nmx.crc, mcpprobe_get_u32((idx == 0 ? hello : hush) + 0x3C));
			CHECK_EQ(nmx.exp, idx == 0 ? 0u : 0x0001E3A0u);
			pos += len + 1;
			idx++;
		}
		CHECK_EQ(idx, 2);
	}
	free(hello);
	free(hush);
	free(names);
}

/* 1.5: the one new record; the older files stay as they were */
static void test_sense_request_golden(void)
{
	size_t n;
	uint8_t *gold = read_hex("request-sense.hex", &n), buf[64];
	mcpprobe_req rq;
	CHECK_EQ(n, 64);
	CHECK_EQ(mcpprobe_req_parse(gold, n, &rq), MCPPROBE_REQ_OK);
	CHECK_EQ(rq.cmd, MCPPROBE_CMD_SENSE);
	CHECK_EQ(rq.seq, 4);
	CHECK_EQ(rq.arg, 0x0A0A);
	mcpprobe_req_build(buf, &rq);
	CHECK(memcmp(buf, gold, 64) == 0);
	free(gold);
}

/* 1.6: the request and the feed file it names (the server's writer is compared with the same bytes) */
static void test_feed_golden(void)
{
	size_t n, nf;
	uint8_t *gold = read_hex("request-feed.hex", &n), *file = read_hex("feed-mic.hex", &nf), buf[64];
	mcpprobe_req rq;
	CHECK_EQ(n, 64);
	CHECK_EQ(mcpprobe_req_parse(gold, n, &rq), MCPPROBE_REQ_OK);
	CHECK_EQ(rq.cmd, MCPPROBE_CMD_FEED);
	CHECK_EQ(rq.seq, 5);
	CHECK_EQ(rq.arg, 0x40000028u);
	CHECK_EQ(rq.arg & MCPPROBE_FEED_SIZE_MASK, nf);
	CHECK_EQ(mcpprobe_feed_check(file, (uint32_t)nf, (uint32_t)nf, MCPPROBE_FEED_MIC), MCPPROBE_OVR_OK);
	mcpprobe_req_build(buf, &rq);
	CHECK(memcmp(buf, gold, 64) == 0);
	free(gold);
	free(file);
}

/* 1.7: the request and the header of the picture file it names; the data is a frame of one colour, 0xF800 (too big to
   keep as a golden), so the header's CRC pins it */
static void test_feed_cam_golden(void)
{
	static uint8_t file[MCPPROBE_CAM_FILE_BYTES];
	size_t n, nh;
	uint8_t *gold = read_hex("request-feed-cam.hex", &n), *head = read_hex("feed-cam-header.hex", &nh), buf[64];
	uint32_t i;
	mcpprobe_req rq;
	CHECK_EQ(n, 64);
	CHECK_EQ(nh, MCPPROBE_FEED_HDR_BYTES);
	CHECK_EQ(mcpprobe_req_parse(gold, n, &rq), MCPPROBE_REQ_OK);
	CHECK_EQ(rq.cmd, MCPPROBE_CMD_FEED);
	CHECK_EQ(rq.arg >> MCPPROBE_FEED_KIND_SHIFT, MCPPROBE_FEED_CAM);
	CHECK_EQ(rq.arg & MCPPROBE_FEED_SIZE_MASK, MCPPROBE_CAM_FILE_BYTES);
	memcpy(file, head, MCPPROBE_FEED_HDR_BYTES);
	for (i = 0; i < MCPPROBE_CAM_BYTES; i += 2u) {
		mcpprobe_put_u16(file + MCPPROBE_FEED_HDR_BYTES + i, 0xF800u);
	}
	CHECK_EQ(mcpprobe_feed_check(file, sizeof file, sizeof file, MCPPROBE_FEED_CAM), MCPPROBE_OVR_OK);
	mcpprobe_req_build(buf, &rq);
	CHECK(memcmp(buf, gold, 64) == 0);
	free(gold);
	free(head);
}

static void test_responses_built(void)
{
	size_t n;
	uint8_t *gh = read_hex("response-hush.hex", &n), file[64], pl[8];
	uint8_t *gr;
	mcpprobe_resp_hdr h, back;
	size_t nr;

	CHECK_EQ(n, 32 + 8);
	mcpprobe_put_u32(pl, 123456 + 30000);
	mcpprobe_put_u32(pl + 4, 0);
	h.version = 1;
	h.cmd = MCPPROBE_CMD_HUSH;
	h.result = MCPPROBE_RES_HUSH_SET;
	h.nonce = 0x5EED1234;
	h.session = 0xA1B2C3D4;
	h.seq = 2;
	h.payload_bytes = 8;
	h.payload_crc = mcpprobe_crc32(0, pl, 8);
	h.app_ms = 123460;
	mcpprobe_resp_hdr_put(file, &h);
	memcpy(file + 32, pl, 8);
	CHECK(memcmp(file, gh, n) == 0);
	CHECK_EQ(mcpprobe_resp_check(gh, n, &back), 0);
	CHECK_EQ(back.result, MCPPROBE_RES_HUSH_SET);
	CHECK_EQ(back.app_ms, 123460);
	gh[n - 1] ^= 1; /* a flipped payload byte fails the CRC */
	CHECK(mcpprobe_resp_check(gh, n, &back) != 0);

	gr = read_hex("response-reset.hex", &nr);
	CHECK_EQ(nr, 32 + 4);
	CHECK_EQ(mcpprobe_resp_check(gr, nr, &back), 0);
	CHECK_EQ(back.cmd, MCPPROBE_CMD_RESET);
	CHECK_EQ(back.seq, 3);
	CHECK_EQ(mcpprobe_get_u32(gr + 32), 1);
	free(gh);
	free(gr);
}

/* ---- the core produces the golden answers byte for byte ---- */

static uint32_t g_header_ms;
static void pt_header_ms(fake *f, int pt)
{
	if (pt == MCPPROBE_PT_HEADER) {
		rig_set_ms((rig *)f->user, g_header_ms);
	}
}

static void place_golden_pair(rig *r, const char *reqhex, const char *marker_line)
{
	size_t n;
	uint8_t *req = read_hex(reqhex, &n);
	char rname[64];
	mcpprobe_req rq;
	CHECK_EQ(mcpprobe_req_parse(req, n, &rq), MCPPROBE_REQ_OK);
	mcpprobe_name_format(rname, sizeof rname, MCPPROBE_NAME_REQ, rq.session, rq.seq, 0, 0);
	fake_put(&r->f, rname, req, 64);
	fake_put(&r->f, marker_line, "go\n\0", 4);
	free(req);
}

static void test_core_makes_golden_answers(void)
{
	rig r;
	rig_opts o;
	size_t nm, ng;
	uint8_t *names = read_hex("marker-names.hex", &nm), *gold;
	char m1[64], m2[64];
	ffile *rsp;

	memcpy(m1, names, 38);
	m1[38] = '\0';
	memcpy(m2, names + 39, 38);
	m2[38] = '\0';

	rig_opts_default(&o);
	CHECK_EQ(rig_init(&r, &o), 0);
	rig_start(&r);
	r.core.hdr->boot_nonce = 0x5EED1234; /* the golden requests name this boot */
	r.f.user = &r;
	r.f.user_pt = pt_header_ms;

	/* hello (seq 1, no expiry) */
	rig_set_ms(&r, 1000);
	g_header_ms = 1004;
	place_golden_pair(&r, "request-hello.hex", m1);
	rig_tick(&r);
	rsp = rig_rsp(&r, 0xA1B2C3D4, 1);
	CHECK(rsp != NULL);
	if (rsp != NULL) {
		mcpprobe_resp_hdr h;
		CHECK_EQ(mcpprobe_resp_check(rsp->data, rsp->len, &h), 0);
		CHECK_EQ(h.cmd, MCPPROBE_CMD_HELLO);
		CHECK_EQ(h.payload_bytes, 0x920);
		CHECK_EQ(h.nonce, 0x5EED1234);
		CHECK_EQ(h.app_ms, 1004);
	}
	CHECK_EQ(r.core.cur_session, 0xA1B2C3D4);

	/* hush (seq 2, exp 0x1e3a0 = 123808): check at 123456, header at 123460 -> the golden bytes */
	rig_set_ms(&r, 123456);
	g_header_ms = 123460;
	place_golden_pair(&r, "request-hush.hex", m2);
	rig_tick(&r);
	rsp = rig_rsp(&r, 0xA1B2C3D4, 2);
	CHECK(rsp != NULL);
	gold = read_hex("response-hush.hex", &ng);
	if (rsp != NULL) {
		CHECK_EQ(rsp->len, ng);
		CHECK(rsp->len == ng && memcmp(rsp->data, gold, ng) == 0);
	}
	CHECK(rig_hdr(&r)->state & MCPPROBE_ST_HUSHED);
	CHECK_EQ(rig_hdr(&r)->hush_until_ms, 153456);
	CHECK_EQ(rig_hdr(&r)->hush_started_ms, 123460);
	free(gold);
	CHECK_CLEAN(&r.f);
	rig_free(&r);

	/* reset (cmd 4, seq 3): app_ms 123900, payload {max_epoch = 1} */
	rig_init(&r, &o);
	rig_start(&r);
	r.core.hdr->boot_nonce = 0x5EED1234;
	r.f.user = &r;
	r.f.user_pt = pt_header_ms;
	rig_set_ms(&r, 1000);
	g_header_ms = 1000;
	place_golden_pair(&r, "request-hello.hex", m1);
	rig_tick(&r);
	{
		reqspec s;
		memset(&s, 0, sizeof s);
		s.cmd = MCPPROBE_CMD_RESET;
		s.session = 0xA1B2C3D4;
		s.seq = 3;
		s.nonce = 0x5EED1234;
		s.exp = 124500;
		rig_put_req(&r, &s);
	}
	rig_set_ms(&r, 123890);
	g_header_ms = 123900;
	rig_tick(&r);
	rsp = rig_rsp(&r, 0xA1B2C3D4, 3);
	gold = read_hex("response-reset.hex", &ng);
	CHECK(rsp != NULL);
	if (rsp != NULL) {
		CHECK_EQ(rsp->len, ng);
		CHECK(rsp->len == ng && memcmp(rsp->data, gold, ng) == 0);
	}
	CHECK_EQ(rig_ctr(&r)->max_epoch, 1);
	free(gold);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
	free(names);
}

/* ---- the frame goldens (review m8): the core makes the GSP frame and the TOO_BIG answer byte for byte; the row-major RGBA8 frame,
   which the core never writes, is parsed, rebuilt from its field values and its pixels checked ---- */

static void frame_hdr_expect(const mcpprobe_frame_hdr *h, uint32_t seq, uint32_t req_seq, uint8_t screen, uint16_t fmt, uint16_t w,
                             uint16_t layout, uint32_t pixel_bytes, uint32_t app_frame)
{
	CHECK_EQ(h->seq, seq);
	CHECK_EQ(h->req_session, 0xA1B2C3D4);
	CHECK_EQ(h->req_seq, req_seq);
	CHECK_EQ(h->screen, screen);
	CHECK_EQ(h->eye, 0);
	CHECK_EQ(h->format, fmt);
	CHECK_EQ(h->width, w);
	CHECK_EQ(h->height, 240);
	CHECK_EQ(h->layout, layout);
	CHECK_EQ(h->pad, 0);
	CHECK_EQ(h->pixel_bytes, pixel_bytes);
	CHECK_EQ(h->app_frame, app_frame);
}

static void place_hello(rig *r)
{
	size_t nm;
	uint8_t *names = read_hex("marker-names.hex", &nm);
	char m1[64];
	memcpy(m1, names, 38);
	m1[38] = '\0';
	rig_set_ms(r, 1000);
	g_header_ms = 1004;
	place_golden_pair(r, "request-hello.hex", m1);
	rig_tick(r);
	free(names);
}

static void test_core_makes_golden_frames(void)
{
	rig r;
	rig_opts o;
	size_t n;
	uint8_t *gold;
	ffile *rsp;
	reqspec s;
	mcpprobe_frame_hdr fh;

	/* a bottom 320 x 240 RGB565 frame, the rig's pixel pattern, GSP layout (the layout the core always writes) */
	rig_opts_default(&o);
	o.frame_cap = RIG_FRAME_CAP;
	CHECK_EQ(rig_init(&r, &o), 0);
	rig_start(&r);
	r.core.hdr->boot_nonce = 0x5EED1234;
	r.f.user = &r;
	r.f.user_pt = pt_header_ms;
	place_hello(&r);
	r.g_w = 320;
	mcpprobe_core_frame_end(&r.core); /* frames before the request count too */
	rig_advance(&r, 250);
	memset(&s, 0, sizeof s);
	s.cmd = MCPPROBE_CMD_FRAME;
	s.session = 0xA1B2C3D4;
	s.seq = 2;
	s.nonce = 0x5EED1234;
	s.screen = 1;
	s.exp = rig_ms(&r) + 5000;
	rig_put_req(&r, &s);
	g_header_ms = rig_ms(&r) + 3;
	rig_tick(&r);
	rig_advance(&r, 16);
	mcpprobe_core_frame_end(&r.core);
	rig_tick(&r);
	rsp = rig_rsp(&r, 0xA1B2C3D4, 2);
	gold = read_hex("frame-gsp-rgb565.hex", &n);
	CHECK_EQ(n, 32 + 320 * 240 * 2);
	CHECK(rsp != NULL);
	if (rsp != NULL) {
		mcpprobe_resp_hdr h;
		CHECK_EQ(mcpprobe_resp_check(rsp->data, rsp->len, &h), 0);
		CHECK_EQ(h.result, MCPPROBE_RES_OK);
		CHECK_EQ(h.payload_bytes, n);
		CHECK(rsp->len == 32 + n && memcmp(rsp->data + 32, gold, n) == 0); /* the answer's payload IS the golden frame */
	}
	memcpy(&fh, gold, sizeof fh);
	frame_hdr_expect(&fh, 2, 2, 1, MCPPROBE_FMT_RGB565, 320, MCPPROBE_LAYOUT_GSP, 320 * 240 * 2, 2);
	free(gold);
	CHECK_CLEAN(&r.f);
	rig_free(&r);

	/* TOO_BIG: a top 400 x 240 RGB565 frame (192 000 bytes) in the smallest legal section (153 600): the whole answer file */
	rig_opts_default(&o);
	o.frame_cap = 153600u;
	CHECK_EQ(rig_init(&r, &o), 0);
	rig_start(&r);
	r.core.hdr->boot_nonce = 0x5EED1234;
	r.f.user = &r;
	r.f.user_pt = pt_header_ms;
	place_hello(&r);
	r.g_w = 400;
	mcpprobe_core_frame_end(&r.core);
	rig_advance(&r, 250);
	memset(&s, 0, sizeof s);
	s.cmd = MCPPROBE_CMD_FRAME;
	s.session = 0xA1B2C3D4;
	s.seq = 2;
	s.nonce = 0x5EED1234;
	s.screen = 0;
	s.exp = rig_ms(&r) + 5000;
	rig_put_req(&r, &s);
	g_header_ms = 5004;
	rig_tick(&r);
	mcpprobe_core_frame_end(&r.core);
	rig_tick(&r);
	rsp = rig_rsp(&r, 0xA1B2C3D4, 2);
	gold = read_hex("response-too-big.hex", &n);
	CHECK_EQ(n, 32 + 32);
	CHECK(rsp != NULL);
	if (rsp != NULL) {
		CHECK_EQ(rsp->len, n);
		CHECK(rsp->len == n && memcmp(rsp->data, gold, n) == 0);
	}
	memcpy(&fh, gold + 32, sizeof fh);
	frame_hdr_expect(&fh, 0, 2, 0, MCPPROBE_FMT_RGB565, 400, MCPPROBE_LAYOUT_GSP, 400 * 240 * 2, 2);
	free(gold);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

static void test_row_major_rgba8_golden_is_read_not_made(void)
{
	size_t n, i;
	uint8_t *gold = read_hex("frame-row-rgba8.hex", &n), buf[32];
	mcpprobe_frame_hdr fh, built;
	int bad = 0;

	CHECK_EQ(n, 32 + 320 * 240 * 4);
	memcpy(&fh, gold, sizeof fh);
	frame_hdr_expect(&fh, 4, 5, 1, MCPPROBE_FMT_RGBA8, 320, MCPPROBE_LAYOUT_ROW, 320 * 240 * 4, 9000);
	/* built from the field values: the same 32 bytes */
	memset(&built, 0, sizeof built);
	built.seq = 4;
	built.req_session = 0xA1B2C3D4;
	built.req_seq = 5;
	built.screen = 1;
	built.format = MCPPROBE_FMT_RGBA8;
	built.width = 320;
	built.height = 240;
	built.layout = MCPPROBE_LAYOUT_ROW;
	built.pixel_bytes = 320u * 240u * 4u;
	built.app_frame = 9000;
	memcpy(buf, &built, sizeof buf);
	CHECK(memcmp(buf, gold, 32) == 0);
	for (i = 0; i < 320u * 240u * 4u; i++) {
		if (gold[32 + i] != (uint8_t)(11u * i + 1u)) {
			bad++;
		}
	}
	CHECK_EQ(bad, 0);
	free(gold);
}

void run_golden(void)
{
	RUN(test_core_makes_golden_frames);
	RUN(test_row_major_rgba8_golden_is_read_not_made);
	RUN(test_layout_and_header_counters_pub);
	RUN(test_requests_markers);
	RUN(test_sense_request_golden);
	RUN(test_feed_golden);
	RUN(test_feed_cam_golden);
	RUN(test_responses_built);
	RUN(test_core_makes_golden_answers);
}
