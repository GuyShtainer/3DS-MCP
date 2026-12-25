/* SPDX-License-Identifier: GPL-3.0-or-later */
/* ABI 1.2 (KIT-PLAN 2.K9b): the request fields and their bounds, cmds 6 to 9 through the core, the script's checks and
   frame indexing, clear, the recording, the scr-/rec- names, and idle_until_ticks (O2). */
#include "rig.h"
#include "mcpprobe_override.h"
#include "mcpprobe_v2.h"

#define S1 0x11111111u

static void ready(rig *r, uint32_t script_frames, uint32_t rec_frames)
{
	rig_opts o;
	rig_opts_default(&o);
	o.script_frames = script_frames;
	o.rec_frames = rec_frames;
	CHECK_EQ(rig_init(r, &o), 0);
	rig_set_ms(r, 1000);
	rig_start(r);
	rig_session(r, S1);
	rig_advance(r, 250);
}

static void vals0(mcpprobe_ovr_vals *v, uint32_t mask)
{
	memset(v, 0, sizeof *v);
	v->mask = mask;
}

/* one request through the rig: returns the answer's {status, value} or -1 when there is no answer */
static int ask(rig *r, uint32_t seq, int cmd, uint32_t arg, const mcpprobe_ovr_vals *v, uint32_t *status, uint32_t *value)
{
	reqspec s;
	ffile *f;
	mcpprobe_resp_hdr rh;
	memset(&s, 0, sizeof s);
	s.cmd = cmd;
	s.session = S1;
	s.seq = seq;
	s.nonce = rig_hdr(r)->boot_nonce;
	s.arg = arg;
	s.exp = rig_ms(r) + 3000;
	if (v != NULL) {
		mcpprobe_ovr_fields_put(s.fields, v);
	}
	rig_put_req(r, &s);
	rig_tick_adv(r);
	f = rig_rsp(r, S1, seq);
	if (f == NULL || mcpprobe_resp_check(f->data, f->len, &rh) != 0 || rh.payload_bytes != 8) {
		return -1;
	}
	*status = mcpprobe_get_u32(f->data + 32);
	*value = mcpprobe_get_u32(f->data + 36);
	return rh.result == MCPPROBE_RES_OK ? 0 : -1;
}

/* a script of n frames: held = i, touch (i, 2i), circle (-i, i) */
static uint32_t make_script(uint8_t *buf, uint32_t n)
{
	uint32_t i;
	memset(buf, 0, MCPPROBE_SCR_HDR_BYTES + 16u * n); /* the frames' reserved words too (a malloc buffer is not zero under asan) */
	for (i = 0; i < n; i++) {
		uint8_t *p = buf + MCPPROBE_SCR_HDR_BYTES + 16u * i;
		mcpprobe_put_u32(p, i);
		mcpprobe_put_u16(p + 4, (uint16_t)i);
		mcpprobe_put_u16(p + 6, (uint16_t)(2u * i));
		mcpprobe_put_u16(p + 8, (uint16_t)(-(int)i));
		mcpprobe_put_u16(p + 10, (uint16_t)i);
	}
	memcpy(buf, "MCPS", 4);
	mcpprobe_put_u32(buf + 4, 1);
	mcpprobe_put_u32(buf + 8, n);
	mcpprobe_put_u32(buf + 12, mcpprobe_crc32(0, buf + MCPPROBE_SCR_HDR_BYTES, 16u * n));
	return MCPPROBE_SCR_HDR_BYTES + 16u * n;
}

static void put_scr(rig *r, uint32_t seq, const uint8_t *b, uint32_t len)
{
	char name[64];
	mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_SCR, S1, seq, 0, 0);
	fake_put(&r->f, name, b, len);
}

/* ---- the fields ---- */
static void test_ovr_fields_bounds(void)
{
	mcpprobe_ovr_vals v, got;
	uint8_t f[MCPPROBE_OVR_FIELD_BYTES];
	int i;
	vals0(&v, MCPPROBE_OVR_M_ALL);
	v.accel[0] = -32768; v.accel[1] = 32767; v.accel[2] = 5;
	v.gyro[0] = 7; v.gyro[1] = -8; v.gyro[2] = 9;
	v.slider = 100; v.volume = 63; v.language = 11; v.region = 6;
	v.time_ms = -86400000LL * 3;
	mcpprobe_ovr_fields_put(f, &v);
	CHECK_EQ(mcpprobe_ovr_fields_parse(f, &got), MCPPROBE_OVR_OK);
	CHECK(memcmp(&got, &v, sizeof v) == 0);
	CHECK_EQ(mcpprobe_get_u32(f), 0x7F);
	CHECK_EQ(f[16], 100); /* slider at 0x28 */
	CHECK_EQ(mcpprobe_get_u16(f + 4), 0x8000); /* accel x at 0x1C */
	/* one past each bound is out of range, but only when its bit is set */
	for (i = 0; i < 5; i++) {
		mcpprobe_ovr_vals w = v;
		uint32_t bit;
		switch (i) {
		case 0: w.slider = 101; bit = MCPPROBE_OVR_M_SLIDER; break;
		case 1: w.volume = 64; bit = MCPPROBE_OVR_M_VOLUME; break;
		case 2: w.language = 12; bit = MCPPROBE_OVR_M_LANGUAGE; break;
		case 3: w.region = 7; bit = MCPPROBE_OVR_M_REGION; break;
		default: w.time_ms = MCPPROBE_OVR_TIME_MAX_MS + 1; bit = MCPPROBE_OVR_M_TIME; break;
		}
		mcpprobe_ovr_fields_put(f, &w);
		CHECK_EQ(mcpprobe_ovr_fields_parse(f, &got), MCPPROBE_OVR_E_RANGE);
		w.mask &= ~bit;
		mcpprobe_ovr_fields_put(f, &w);
		CHECK_EQ(mcpprobe_ovr_fields_parse(f, &got), MCPPROBE_OVR_OK);
	}
	v.time_ms = -MCPPROBE_OVR_TIME_MAX_MS - 1;
	mcpprobe_ovr_fields_put(f, &v);
	CHECK_EQ(mcpprobe_ovr_fields_parse(f, &got), MCPPROBE_OVR_E_RANGE);
	vals0(&v, 0);
	mcpprobe_ovr_fields_put(f, &v);
	CHECK_EQ(mcpprobe_ovr_fields_parse(f, &got), MCPPROBE_OVR_E_RANGE); /* an empty mask */
	vals0(&v, 0x80);
	mcpprobe_ovr_fields_put(f, &v);
	CHECK_EQ(mcpprobe_ovr_fields_parse(f, &got), MCPPROBE_OVR_E_RANGE); /* an unknown bit */
}

/* ---- the request record and the names ---- */
static void test_ovr_request_and_names(void)
{
	uint8_t b[64];
	mcpprobe_req rq, got;
	mcpprobe_ovr_vals v;
	mcpprobe_name n;
	char name[64];
	memset(&rq, 0, sizeof rq);
	rq.cmd = MCPPROBE_CMD_OVERRIDE; rq.session = 5; rq.seq = 6; rq.nonce = 7;
	vals0(&v, MCPPROBE_OVR_M_VOLUME);
	v.volume = 40;
	mcpprobe_ovr_fields_put(rq.fields, &v);
	mcpprobe_req_build(b, &rq);
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_OK);
	CHECK(memcmp(got.fields, rq.fields, 28) == 0);
	b[0x34] = 1; /* past the field block */
	mcpprobe_put_u32(b + 0x3C, mcpprobe_crc32(0, b, 0x3C));
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_PAD);
	/* every other command keeps 0x18..0x3B zero */
	rq.cmd = MCPPROBE_CMD_OVERRIDE_CLEAR;
	mcpprobe_req_build(b, &rq);
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_OK);
	b[0x18] = 1;
	mcpprobe_put_u32(b + 0x3C, mcpprobe_crc32(0, b, 0x3C));
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_PAD);
	/* script and record: arg 1..36000 */
	memset(&rq, 0, sizeof rq);
	rq.cmd = MCPPROBE_CMD_SCRIPT; rq.session = 5; rq.seq = 6; rq.nonce = 7;
	rq.arg = 36000;
	mcpprobe_req_build(b, &rq);
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_OK);
	rq.arg = 36001;
	mcpprobe_req_build(b, &rq);
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_FIELD);
	rq.arg = 0;
	mcpprobe_req_build(b, &rq);
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_FIELD);
	rq.cmd = MCPPROBE_CMD_RECORD; rq.arg = 1;
	mcpprobe_req_build(b, &rq);
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_OK);
	rq.cmd = MCPPROBE_CMD_OVERRIDE_CLEAR; rq.arg = 1; /* clear takes no argument */
	mcpprobe_req_build(b, &rq);
	CHECK_EQ(mcpprobe_req_parse(b, 64, &got), MCPPROBE_REQ_E_FIELD);
	/* names */
	CHECK_EQ(mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_SCR, 0xA, 0xB, 0, 0), 25);
	CHECK(strcmp(name, "scr-0000000a-0000000b.bin") == 0);
	CHECK_EQ(mcpprobe_name_parse(name, &n), MCPPROBE_NAME_SCR);
	CHECK_EQ(n.session, 0xA);
	CHECK_EQ(mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_REC, 0xA, 0xB, 0, 0), 25);
	CHECK_EQ(mcpprobe_name_parse(name, &n), MCPPROBE_NAME_REC);
	CHECK_EQ(mcpprobe_name_parse("scr-0000000a-0000000b.tmp", &n), MCPPROBE_NAME_FOREIGN);
	CHECK_EQ(mcpprobe_name_parse("rec-0000000A-0000000b.bin", &n), MCPPROBE_NAME_FOREIGN);
}

/* ---- cmds 6 and 7 ---- */
static void test_ovr_override_and_clear(void)
{
	rig r;
	mcpprobe_ovr_vals v;
	mcpprobe_ovr *o;
	uint32_t st = 99, val = 99;
	int16_t a[3];
	uint8_t u;
	ready(&r, 0, 0);
	o = &r.core.ovr;
	CHECK(!mcpprobe_ovr_get_accel(o, a) && mcpprobe_ovr_time_offset(o) == 0);
	vals0(&v, MCPPROBE_OVR_M_ACCEL | MCPPROBE_OVR_M_TIME);
	v.accel[0] = 100; v.accel[1] = -200; v.accel[2] = 300;
	v.time_ms = 123456789LL;
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_OVERRIDE, 0, &v, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	CHECK_EQ(val, MCPPROBE_OVR_M_ACCEL | MCPPROBE_OVR_M_TIME);
	CHECK(mcpprobe_ovr_get_accel(o, a) && a[0] == 100 && a[1] == -200 && a[2] == 300);
	CHECK(mcpprobe_ovr_time_offset(o) == 123456789LL);
	CHECK(!mcpprobe_ovr_get_volume(o, &u)); /* not in the mask */
	/* a second override adds a field and keeps the first */
	vals0(&v, MCPPROBE_OVR_M_VOLUME);
	v.volume = 17;
	CHECK_EQ(ask(&r, 3, MCPPROBE_CMD_OVERRIDE, 0, &v, &st, &val), 0);
	CHECK_EQ(val, MCPPROBE_OVR_M_ACCEL | MCPPROBE_OVR_M_TIME | MCPPROBE_OVR_M_VOLUME);
	CHECK(mcpprobe_ovr_get_volume(o, &u) && u == 17 && mcpprobe_ovr_get_accel(o, a));
	/* a value out of range reaches the helper only from a broken server: answered RANGE, nothing changes */
	vals0(&v, MCPPROBE_OVR_M_SLIDER);
	v.slider = 250;
	CHECK_EQ(ask(&r, 4, MCPPROBE_CMD_OVERRIDE, 0, &v, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_RANGE);
	CHECK(!mcpprobe_ovr_get_slider(o, &u));
	/* clear: the real values again, and the old mask is reported */
	CHECK_EQ(ask(&r, 5, MCPPROBE_CMD_OVERRIDE_CLEAR, 0, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	CHECK_EQ(val, MCPPROBE_OVR_M_ACCEL | MCPPROBE_OVR_M_TIME | MCPPROBE_OVR_M_VOLUME);
	CHECK(!mcpprobe_ovr_get_accel(o, a) && !mcpprobe_ovr_get_volume(o, &u) && mcpprobe_ovr_time_offset(o) == 0);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* ---- cmd 8 ---- */
static void test_ovr_script_checks(void)
{
	rig r;
	uint8_t *b = malloc(16 + 16 * 40 + 8);
	uint32_t st, val, len, k;
	char name[64];
	ready(&r, 32, 0);
	len = make_script(b, 20);
	/* a good script is accepted, played from the next scan, and the file is removed */
	put_scr(&r, 2, b, len);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_SCRIPT, 20, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	CHECK_EQ(val, 20);
	CHECK(mcpprobe_ovr_script_playing(&r.core.ovr));
	mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_SCR, S1, 2, 0, 0);
	CHECK(fake_find(&r.f, name) == NULL);
	mcpprobe_ovr_clear(&r.core.ovr);
	/* short: one byte less; long: one byte more; both refused SIZE and the buffer stays unarmed */
	put_scr(&r, 3, b, len - 1);
	CHECK_EQ(ask(&r, 3, MCPPROBE_CMD_SCRIPT, 20, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_SIZE);
	CHECK(!mcpprobe_ovr_script_playing(&r.core.ovr));
	b[len] = 0;
	put_scr(&r, 4, b, len + 1);
	CHECK_EQ(ask(&r, 4, MCPPROBE_CMD_SCRIPT, 20, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_SIZE);
	/* a count that disagrees with the request's: MAGIC */
	put_scr(&r, 5, b, len);
	CHECK_EQ(ask(&r, 5, MCPPROBE_CMD_SCRIPT, 19, NULL, &st, &val), 0);
	CHECK(st == MCPPROBE_OVR_E_SIZE || st == MCPPROBE_OVR_E_MAGIC);
	/* a flipped frame byte: CRC */
	b[MCPPROBE_SCR_HDR_BYTES + 5] ^= 0x40;
	put_scr(&r, 6, b, len);
	CHECK_EQ(ask(&r, 6, MCPPROBE_CMD_SCRIPT, 20, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_CRC);
	b[MCPPROBE_SCR_HDR_BYTES + 5] ^= 0x40;
	/* a wrong magic and a wrong version */
	b[0] = 'X';
	put_scr(&r, 7, b, len);
	CHECK_EQ(ask(&r, 7, MCPPROBE_CMD_SCRIPT, 20, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_MAGIC);
	b[0] = 'M'; b[4] = 3; /* version 3: neither 1 nor 2 (K9c: a version 2 file is a header v2 now) */
	put_scr(&r, 8, b, len);
	CHECK_EQ(ask(&r, 8, MCPPROBE_CMD_SCRIPT, 20, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_MAGIC);
	b[4] = 1;
	/* a missing file */
	CHECK_EQ(ask(&r, 9, MCPPROBE_CMD_SCRIPT, 20, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_READ);
	/* more frames than the buffer holds */
	len = make_script(b, 33 > 32 ? 33 : 33);
	put_scr(&r, 10, b, len);
	CHECK_EQ(ask(&r, 10, MCPPROBE_CMD_SCRIPT, 33, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_RANGE);
	CHECK(!mcpprobe_ovr_script_playing(&r.core.ovr));
	(void)k;
	CHECK_CLEAN(&r.f);
	free(b);
	rig_free(&r);
}

static void test_ovr_script_unsupported_without_buffer(void)
{
	rig r;
	uint32_t st, val;
	ready(&r, 0, 0);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_SCRIPT, 5, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_UNSUPPORTED);
	CHECK_EQ(ask(&r, 3, MCPPROBE_CMD_RECORD, 5, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_UNSUPPORTED);
	rig_free(&r);
}

/* ---- frame indexing, replay and clear ---- */
static uint32_t play(mcpprobe_ovr *o, uint32_t scans, uint32_t real_held)
{
	uint32_t i, acc = 0, h = 0;
	for (i = 0; i < scans; i++) {
		mcpprobe_ovr_scan(o, real_held, 9, 9, 9, 9);
		if (mcpprobe_ovr_get_held(o, &h)) {
			acc = acc * 31u + h;
		}
	}
	return acc;
}

static void test_ovr_frame_indexing(void)
{
	rig r;
	uint8_t *b = malloc(16 + 16 * 10);
	uint32_t st, val, len, h, d, u;
	uint16_t x, y;
	int16_t cx, cy;
	mcpprobe_ovr *o;
	ready(&r, 16, 0);
	o = &r.core.ovr;
	len = make_script(b, 5);
	put_scr(&r, 2, b, len);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_SCRIPT, 5, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	/* a getter before any scan sees the real input */
	CHECK(!mcpprobe_ovr_get_held(o, &h));
	/* frame i is the i-th hidScanInput after the arm */
	mcpprobe_ovr_scan(o, 0xFFFF, 1, 1, 1, 1);
	CHECK(mcpprobe_ovr_get_held(o, &h) && h == 0);
	CHECK(mcpprobe_ovr_get_touch(o, &x, &y) && x == 0 && y == 0);
	mcpprobe_ovr_scan(o, 0xFFFF, 1, 1, 1, 1);
	CHECK(mcpprobe_ovr_get_held(o, &h) && h == 1);
	CHECK(mcpprobe_ovr_get_down(o, &d) && d == 1); /* 0 -> 1 */
	CHECK(mcpprobe_ovr_get_up(o, &u) && u == 0);
	mcpprobe_ovr_scan(o, 0xFFFF, 1, 1, 1, 1);
	CHECK(mcpprobe_ovr_get_held(o, &h) && h == 2);
	CHECK(mcpprobe_ovr_get_down(o, &d) && d == 2);
	CHECK(mcpprobe_ovr_get_up(o, &u) && u == 1); /* 1 -> 2 releases bit 0 */
	CHECK(mcpprobe_ovr_get_touch(o, &x, &y) && x == 2 && y == 4);
	CHECK(mcpprobe_ovr_get_circle(o, &cx, &cy) && cx == -2 && cy == 2);
	mcpprobe_ovr_scan(o, 0xFFFF, 1, 1, 1, 1);
	mcpprobe_ovr_scan(o, 0xFFFF, 1, 1, 1, 1);
	CHECK(mcpprobe_ovr_get_held(o, &h) && h == 4);
	CHECK(!mcpprobe_ovr_script_playing(o)); /* the last frame was played */
	/* after the end the real input is back */
	mcpprobe_ovr_scan(o, 0xFFFF, 1, 1, 1, 1);
	CHECK(!mcpprobe_ovr_get_held(o, &h));
	free(b);
	rig_free(&r);
}

static void test_ovr_replay_twice_same_state(void)
{
	rig r;
	uint8_t *b = malloc(16 + 16 * 300);
	uint32_t st, val, len, a1, a2;
	ready(&r, 300, 0);
	len = make_script(b, 300);
	put_scr(&r, 2, b, len);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_SCRIPT, 300, NULL, &st, &val), 0);
	a1 = play(&r.core.ovr, 320, 0xABCD); /* 300 scripted, 20 real (not counted) */
	put_scr(&r, 3, b, len);
	CHECK_EQ(ask(&r, 3, MCPPROBE_CMD_SCRIPT, 300, NULL, &st, &val), 0);
	a2 = play(&r.core.ovr, 320, 0x1234); /* a different real input changes nothing */
	CHECK_EQ(a1, a2);
	CHECK(a1 != 0);
	CHECK_EQ(r.core.ovr.played, 300);
	free(b);
	rig_free(&r);
}

static void test_ovr_clear_stops_script(void)
{
	rig r;
	uint8_t *b = malloc(16 + 16 * 10);
	uint32_t st, val, len, h;
	ready(&r, 16, 0);
	len = make_script(b, 10);
	put_scr(&r, 2, b, len);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_SCRIPT, 10, NULL, &st, &val), 0);
	mcpprobe_ovr_scan(&r.core.ovr, 7, 0, 0, 0, 0);
	CHECK(mcpprobe_ovr_get_held(&r.core.ovr, &h));
	CHECK_EQ(ask(&r, 3, MCPPROBE_CMD_OVERRIDE_CLEAR, 0, NULL, &st, &val), 0);
	mcpprobe_ovr_scan(&r.core.ovr, 7, 0, 0, 0, 0);
	CHECK(!mcpprobe_ovr_get_held(&r.core.ovr, &h)); /* the real input is back at once */
	free(b);
	rig_free(&r);
}

/* ---- cmd 9 ---- */
static void test_ovr_record(void)
{
	rig r;
	uint32_t st, val, i;
	ffile *f;
	char name[64];
	ready(&r, 0, 8);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_RECORD, 9, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_RANGE); /* more than the buffer holds */
	CHECK_EQ(val, 8);                   /* the answer says how many fit */
	CHECK_EQ(ask(&r, 3, MCPPROBE_CMD_RECORD, 4, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	CHECK_EQ(val, 4);
	mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_REC, S1, 3, 0, 0);
	CHECK(fake_find(&r.f, name) == NULL);
	/* a second one while the first is running: BUSY */
	CHECK_EQ(ask(&r, 4, MCPPROBE_CMD_RECORD, 2, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_BUSY);
	for (i = 0; i < 6; i++) { /* only 4 frames are taken */
		mcpprobe_ovr_scan(&r.core.ovr, 0x100u + i, (uint16_t)i, (uint16_t)(i + 1), (int16_t)i, (int16_t)-(int)i);
	}
	CHECK(fake_find(&r.f, name) == NULL); /* the file is the probe thread's work: the next tick */
	r.f.check_steps = 0;
	rig_tick_adv(&r);
	f = fake_find(&r.f, name);
	CHECK(f != NULL);
	if (f != NULL) {
		CHECK_EQ(f->len, 16 + 4 * 16);
		CHECK(memcmp(f->data, "MCPT", 4) == 0);
		CHECK_EQ(mcpprobe_get_u32(f->data + 8), 4);
		CHECK_EQ(mcpprobe_get_u32(f->data + 12), mcpprobe_crc32(0, f->data + 16, 4 * 16));
		CHECK_EQ(mcpprobe_get_u32(f->data + 16 + 16 * 2), 0x102);
		CHECK_EQ(mcpprobe_get_u16(f->data + 16 + 16 * 2 + 4), 2);
		CHECK_EQ(mcpprobe_get_u16(f->data + 16 + 16 * 3 + 6), 4);
	}
	/* written: a new recording may start */
	CHECK_EQ(ask(&r, 5, MCPPROBE_CMD_RECORD, 2, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* a recording follows a script: the recorded frames are the ones the app saw */
static void test_ovr_record_sees_script(void)
{
	rig r;
	uint8_t *b = malloc(16 + 16 * 4);
	uint32_t st, val, len, i;
	ffile *f;
	char name[64];
	ready(&r, 4, 4);
	len = make_script(b, 4);
	put_scr(&r, 2, b, len);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_SCRIPT, 4, NULL, &st, &val), 0);
	CHECK_EQ(ask(&r, 3, MCPPROBE_CMD_RECORD, 4, NULL, &st, &val), 0);
	for (i = 0; i < 4; i++) {
		mcpprobe_ovr_scan(&r.core.ovr, 0xFFu, 0, 0, 0, 0);
	}
	r.f.check_steps = 0;
	rig_tick_adv(&r);
	mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_REC, S1, 3, 0, 0);
	f = fake_find(&r.f, name);
	CHECK(f != NULL);
	if (f != NULL) {
		CHECK(memcmp(f->data + 16, b + 16, 16 * 4) == 0);
	}
	free(b);
	rig_free(&r);
}

/* ---- O2: idle_until_ticks ---- */
static void test_ovr_idle_until(void)
{
	rig r;
	mcpprobe_counters *c;
	ready(&r, 0, 0);
	c = rig_ctr(&r);
	CHECK_EQ(offsetof(mcpprobe_counters, v2.idle_until_ticks), 0x4F0);
	mcpprobe_v2_idle_begin(&r.core, r.core.t0_ticks + 5000);
	CHECK_EQ(c->v2.idle_until_ticks, 0); /* 0 while counting */
	mcpprobe_v2_idle_end(&r.core, r.core.t0_ticks + 9000);
	CHECK_EQ(c->v2.idle_until_ticks, 9000);
	mcpprobe_v2_idle_end(&r.core, r.core.t0_ticks + 12000); /* a second stop moves nothing */
	CHECK_EQ(c->v2.idle_until_ticks, 9000);
	mcpprobe_v2_idle_begin(&r.core, r.core.t0_ticks + 20000);
	CHECK_EQ(c->v2.idle_until_ticks, 0);
	rig_free(&r);
}


/* ---- B1: the state is published, and the probe's exit clears it ---- */
static const mcpprobe_counters_v2 *pubbed(rig *r)
{
	mcpprobe_core_pub_copy(&r->core, 5000);
	return &((const mcpprobe_counters *)r->core.pub->counters_copy)->v2;
}

static void test_ovr_state_is_published(void)
{
	rig r;
	uint8_t *b = malloc(16 + 16 * 6);
	uint32_t st, val;
	mcpprobe_ovr_vals v;
	const mcpprobe_counters_v2 *p;
	ready(&r, 8, 8);
	CHECK_EQ(offsetof(mcpprobe_counters, v2.ovr_mask), 0x4F8);
	CHECK_EQ(offsetof(mcpprobe_counters, v2.ovr_rec_n), 0x50C);
	p = pubbed(&r);
	CHECK_EQ(p->v2_present & MCPPROBE_V2_G_OVR, 0); /* absent until something was set */
	vals0(&v, MCPPROBE_OVR_M_ACCEL | MCPPROBE_OVR_M_TIME);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_OVERRIDE, 0, &v, &st, &val), 0);
	put_scr(&r, 3, b, make_script(b, 6));
	CHECK_EQ(ask(&r, 3, MCPPROBE_CMD_SCRIPT, 6, NULL, &st, &val), 0);
	CHECK_EQ(ask(&r, 4, MCPPROBE_CMD_RECORD, 4, NULL, &st, &val), 0);
	mcpprobe_ovr_scan(&r.core.ovr, 0, 0, 0, 0, 0);
	p = pubbed(&r);
	CHECK((p->v2_present & MCPPROBE_V2_G_OVR) != 0);
	CHECK_EQ(p->ovr_mask, MCPPROBE_OVR_M_ACCEL | MCPPROBE_OVR_M_TIME);
	CHECK_EQ(p->ovr_state & 15u, 1u | 2u | 8u); /* loaded, playing, recording */
	CHECK_EQ(p->ovr_script_frames, 6);
	CHECK_EQ(p->ovr_script_played, 1);
	CHECK_EQ(p->ovr_rec_want, 4);
	CHECK_EQ(p->ovr_rec_n, 1);
	free(b);
	rig_free(&r);
}

static void test_ovr_exit_clears_values_and_script(void)
{
	rig r;
	uint8_t *b = malloc(16 + 16 * 6);
	uint32_t st, val, h;
	mcpprobe_ovr_vals v;
	uint8_t sl;
	ready(&r, 8, 8);
	vals0(&v, MCPPROBE_OVR_M_SLIDER);
	v.slider = 40;
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_OVERRIDE, 0, &v, &st, &val), 0);
	put_scr(&r, 3, b, make_script(b, 6));
	CHECK_EQ(ask(&r, 3, MCPPROBE_CMD_SCRIPT, 6, NULL, &st, &val), 0);
	CHECK_EQ(ask(&r, 4, MCPPROBE_CMD_RECORD, 4, NULL, &st, &val), 0);
	CHECK(mcpprobe_ovr_get_slider(&r.core.ovr, &sl) && mcpprobe_ovr_script_playing(&r.core.ovr));
	mcpprobe_core_stop(&r.core); /* what mcpprobe_exit calls first */
	CHECK(!mcpprobe_ovr_get_slider(&r.core.ovr, &sl));
	CHECK(!mcpprobe_ovr_script_playing(&r.core.ovr));
	CHECK_EQ(mcpprobe_ovr_mask(&r.core.ovr), 0);
	CHECK_EQ(MP_LD(&r.core.ovr.rec_on), 0);
	mcpprobe_ovr_scan(&r.core.ovr, 0x55, 1, 1, 1, 1);
	CHECK(!mcpprobe_ovr_get_held(&r.core.ovr, &h)); /* the real input shows */
	free(b);
	rig_free(&r);
}

/* ---- S-R1: a request still inside the probe thread when stop came applies nothing, and the exit publishes "none" ---- */
static void test_ovr_late_apply_after_stop_is_ignored_and_finish_publishes_none(void)
{
	rig r;
	uint8_t *b = malloc(16 + 16 * 6);
	uint32_t st, val, h;
	mcpprobe_ovr_vals v;
	uint8_t sl;
	int16_t acc[3];
	ready(&r, 8, 8);
	vals0(&v, MCPPROBE_OVR_M_SLIDER);
	v.slider = 40;
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_OVERRIDE, 0, &v, &st, &val), 0);
	CHECK_EQ(pubbed(&r)->ovr_mask, MCPPROBE_OVR_M_SLIDER);
	mcpprobe_core_stop(&r.core); /* the app thread */
	/* the probe thread was inside answer(): its apply, arm and record start land after the stop's clear */
	vals0(&v, MCPPROBE_OVR_M_SLIDER | MCPPROBE_OVR_M_ACCEL);
	v.slider = 77;
	mcpprobe_ovr_apply(&r.core.ovr, &v);
	put_scr(&r, 3, b, make_script(b, 6));
	mcpprobe_ovr_script_load_begin(&r.core.ovr);
	mcpprobe_ovr_script_load_end(&r.core.ovr, 6);
	CHECK_EQ(mcpprobe_ovr_script_arm(&r.core.ovr), 0);
	CHECK(mcpprobe_ovr_rec_start(&r.core.ovr, 1, 1, 4) != MCPPROBE_OVR_OK);
	CHECK_EQ(mcpprobe_ovr_mask(&r.core.ovr), 0);
	CHECK(!mcpprobe_ovr_get_slider(&r.core.ovr, &sl)); /* the real values show */
	CHECK(!mcpprobe_ovr_get_accel(&r.core.ovr, acc));
	CHECK_EQ(mcpprobe_ovr_time_offset(&r.core.ovr), 0);
	mcpprobe_ovr_scan(&r.core.ovr, 0x55, 1, 1, 1, 1);
	CHECK(!mcpprobe_ovr_get_held(&r.core.ovr, &h));
	CHECK_EQ(MP_LD(&r.core.ovr.rec_on), 0);
	/* N-L1: an arm that passed its check before the stop and stores armed = 1 after the exit's clear: the scan skips it, no getter shows it */
	MP_ST_REL(&r.core.ovr.armed, 1u);
	mcpprobe_ovr_scan(&r.core.ovr, 0x55, 1, 1, 1, 1);
	CHECK(!mcpprobe_ovr_get_held(&r.core.ovr, &h));
	/* an apply that had passed its check before the stop: the values are on, but no getter reads them */
	MP_ST(&r.core.ovr.v.mask, MCPPROBE_OVR_M_SLIDER);
	r.core.ovr.v.slider = 99;
	CHECK(!mcpprobe_ovr_get_slider(&r.core.ovr, &sl));
	/* the thread is joined: finish clears again and republishes, because the tick does not publish after the stop */
	CHECK_EQ(pubbed(&r)->ovr_mask, MCPPROBE_OVR_M_SLIDER);
	mcpprobe_core_finish(&r.core);
	{ /* what a reader of the mailbox sees: read as it is, with no new copy made for it */
		const mcpprobe_counters_v2 *now = &((const mcpprobe_counters *)r.core.pub->counters_copy)->v2;
		CHECK_EQ(now->ovr_mask, 0);
		CHECK_EQ(now->ovr_state & 14u, 0); /* not playing, finished or recording (a loaded script stays loaded) */
	}
	free(b);
	rig_free(&r);
}

/* ---- S3: a script command stops the script before it ---- */
static void test_ovr_bad_script_after_good_leaves_none_playing(void)
{
	rig r;
	uint8_t *b = malloc(16 + 16 * 6);
	uint32_t st, val, len;
	ready(&r, 8, 0);
	len = make_script(b, 6);
	put_scr(&r, 2, b, len);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_SCRIPT, 6, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_OK);
	CHECK(mcpprobe_ovr_script_playing(&r.core.ovr));
	b[20] ^= 0xFFu; /* a bad CRC */
	put_scr(&r, 3, b, len);
	CHECK_EQ(ask(&r, 3, MCPPROBE_CMD_SCRIPT, 6, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_CRC);
	CHECK(!mcpprobe_ovr_script_playing(&r.core.ovr));
	CHECK_EQ(mcpprobe_ovr_script_arm(&r.core.ovr), 0); /* nothing loaded to arm */
	free(b);
	rig_free(&r);
}

/* ---- N7: a script RANGE answer carries the buffer's capacity ---- */
static void test_ovr_script_range_value_is_capacity(void)
{
	rig r;
	uint32_t st, val;
	ready(&r, 8, 0);
	CHECK_EQ(ask(&r, 2, MCPPROBE_CMD_SCRIPT, 9, NULL, &st, &val), 0);
	CHECK_EQ(st, MCPPROBE_OVR_E_RANGE);
	CHECK_EQ(val, 8);
	rig_free(&r);
}

/* ABI 1.5: what cmd 14 accepts. Three it takes and three it refuses, one for each rule. */
static void test_ovr_sense_argument_rules(void)
{
	static const struct {
		uint32_t arg;
		int ok;
	} rows[] = {
		{1u | 10u << 8, 1},             /* lid closed, 10 s */
		{2u | 120u << 8, 1},            /* closed with sleep, the longest */
		{2u << 2, 1},                   /* headset in, alone */
		{0u, 0},                        /* changes nothing */
		{1u, 0},                        /* a closed lid needs seconds */
		{1u | 10u << 8 | 0x10000u, 0},  /* an unknown bit */
	};
	size_t i;
	for (i = 0; i < sizeof rows / sizeof rows[0]; i++) {
		mcpprobe_req q, got;
		uint8_t buf[MCPPROBE_REQ_BYTES];
		memset(&q, 0, sizeof q);
		q.cmd = MCPPROBE_CMD_SENSE;
		q.session = S1;
		q.seq = 2;
		q.nonce = 5;
		q.arg = rows[i].arg;
		mcpprobe_req_build(buf, &q);
		CHECK_EQ(mcpprobe_req_parse(buf, sizeof buf, &got), rows[i].ok ? MCPPROBE_REQ_OK : MCPPROBE_REQ_E_FIELD);
	}
}

void run_override(void)
{
	RUN(test_ovr_sense_argument_rules);
	RUN(test_ovr_fields_bounds);
	RUN(test_ovr_request_and_names);
	RUN(test_ovr_override_and_clear);
	RUN(test_ovr_script_checks);
	RUN(test_ovr_script_unsupported_without_buffer);
	RUN(test_ovr_frame_indexing);
	RUN(test_ovr_replay_twice_same_state);
	RUN(test_ovr_clear_stops_script);
	RUN(test_ovr_record);
	RUN(test_ovr_record_sees_script);
	RUN(test_ovr_idle_until);
	RUN(test_ovr_state_is_published);
	RUN(test_ovr_exit_clears_values_and_script);
	RUN(test_ovr_late_apply_after_stop_is_ignored_and_finish_publishes_none);
	RUN(test_ovr_bad_script_after_good_leaves_none_playing);
	RUN(test_ovr_script_range_value_is_capacity);
}
