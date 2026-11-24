/* SPDX-License-Identifier: GPL-3.0-or-later */
/* The state machine: setup, hello/state, candidate choice, supersede, reject-once, expiry before every step,
   clean-up, stale hellos. */
#include "rig.h"

#define S1 0x11111111u
#define S2 0x22222222u

static void new_rig(rig *r, const rig_opts *o_in)
{
	rig_opts o;
	if (o_in != NULL) {
		o = *o_in;
	} else {
		rig_opts_default(&o);
	}
	CHECK_EQ(rig_init(r, &o), 0);
	rig_set_ms(r, 100);
}

/* ------------------------------------------------------------------ setup and boot block */

static void test_setup_and_boot_block(void)
{
	rig r;
	char expect[400];
	int n;
	ffile *b;
	FILE *fp;

	new_rig(&r, NULL);
	CHECK_EQ(rig_hdr(&r)->state & MCPPROBE_ST_READY, 0);
	rig_tick(&r);
	CHECK_EQ(r.f.calls_total, 0); /* not started: no FS call, no listing */
	rig_start(&r);
	CHECK(rig_hdr(&r)->state & MCPPROBE_ST_READY);
	CHECK_EQ(r.f.ndirs, 3); /* the chain: /3ds-mcp, /3ds-mcp/probe, /3ds-mcp/probe/<proc8> */
	rig_tick(&r);
	CHECK(rig_hdr(&r)->state & MCPPROBE_ST_FILES_OK);
	b = fake_find(&r.f, "boot.txt");
	CHECK(b != NULL);
	n = mcpprobe_boot_text(expect, sizeof expect, 1, "0123456789ab+probe", 0x00300000u, 0x00310000u,
	                       rig_hdr(&r)->boot_nonce, 250, 1);
	CHECK(n > 0);
	if (b != NULL) {
		CHECK_EQ(b->len, n);
		CHECK(b->len == (uint32_t)n && memcmp(b->data, expect, (size_t)n) == 0);
		fp = fopen("build/boot_block.txt", "wb");
		if (fp != NULL) {
			fwrite(b->data, 1, b->len, fp);
			fclose(fp);
		}
		CHECK(strstr((char *)b->data, "build_id=0123456789ab+probe\n") == (char *)b->data);
		CHECK(strstr((char *)b->data, "mcpprobe_abi=1.1\n") != NULL);
		CHECK_EQ(b->data[b->len - 1], '\n');
		CHECK_EQ(b->data[b->len - 2], '\n'); /* the blank line that closes a block */
	}
	CHECK_EQ(rig_hdr(&r)->boot_nonce == 0, 0);
	CHECK_CLEAN(&r.f);
	/* a second start does not append again */
	rig_tick(&r);
	CHECK_EQ(fake_count_ops(&r.f, OP_APPEND), 1);
	rig_free(&r);

	/* an app with its own boot block asks for the fields; the probe then appends nothing */
	new_rig(&r, NULL);
	{
		char buf[300];
		int len = mcpprobe_core_boot_fields(&r.core, buf, sizeof buf);
		CHECK(len > 0);
		CHECK(strncmp(buf, "build_id=", 9) != 0); /* the app writes its own build_id line */
		CHECK(strstr(buf, "mcpprobe_mailbox_addr=0x00310000\n") != NULL);
		CHECK(strstr(buf, "mcpprobe_build_id_addr=0x00300000\n") != NULL);
		CHECK(mcpprobe_core_boot_fields(&r.core, buf, 20) < 0); /* too small */
	}
	rig_start(&r);
	rig_tick(&r);
	CHECK(fake_find(&r.f, "boot.txt") == NULL);
	CHECK_EQ(fake_count_ops(&r.f, OP_APPEND), 0);
	rig_free(&r);
}

/* ------------------------------------------------------------------ hello and state */

static void test_hello_and_state(void)
{
	rig r;
	ffile *f;
	mcpprobe_resp_hdr h;
	int i;
	uint32_t from, to, lines;

	new_rig(&r, NULL);
	rig_start(&r);
	rig_tick(&r);
	{
		uint32_t polls0 = rig_hdr(&r)->polls;
		rig_tick(&r);
		CHECK_EQ(rig_hdr(&r)->polls, polls0 + 1);
	}
	rig_hello(&r, S1, 1);
	rig_tick(&r);
	f = rig_rsp(&r, S1, 1);
	CHECK(f != NULL);
	CHECK(f != NULL && mcpprobe_resp_check(f->data, f->len, &h) == 0);
	CHECK_EQ(h.cmd, MCPPROBE_CMD_HELLO);
	CHECK_EQ(h.result, MCPPROBE_RES_OK);
	CHECK_EQ(h.nonce, rig_hdr(&r)->boot_nonce);
	CHECK_EQ(h.payload_bytes, 0x920);
	CHECK_EQ(rig_hdr(&r)->req_session, S1);
	CHECK_EQ(rig_hdr(&r)->req_seq, 1);
	CHECK_EQ(rig_hdr(&r)->req_result, MCPPROBE_RES_OK);
	CHECK_EQ(r.core.cur_session, S1);
	/* the hello's payload is a stable pub: done == begin, and the header copy shows the boot nonce and poll_ms */
	{
		mcpprobe_header hc;
		memcpy(&hc, f->data + 32 + 0x10, sizeof hc);
		CHECK_EQ(mcpprobe_get_u32(f->data + 32), mcpprobe_get_u32(f->data + 32 + 0x910)); /* pub_done == pub_begin */
		CHECK_EQ(hc.boot_nonce, rig_hdr(&r)->boot_nonce);
		CHECK_EQ(hc.poll_ms, 250);
		CHECK(memcmp(hc.magic, "MCPB", 4) == 0);
	}
	/* no .tmp left over; every answer was a tmp + rename */
	CHECK_EQ(fake_count_prefix(&r.f, "rsp-"), 1);
	CHECK_EQ(fake_count_ops(&r.f, OP_RENAME), 1);

	/* log lines, then a state request */
	for (i = 0; i < 5; i++) {
		char t[40];
		snprintf(t, sizeof t, "line number %d", i);
		rig_advance(&r, 10);
		CHECK_EQ(mcpprobe_core_log(&r.core, t), 0);
	}
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 3000);
	rig_advance(&r, 250);
	rig_tick(&r);
	f = rig_rsp(&r, S1, 2);
	CHECK(f != NULL);
	if (f != NULL) {
		const uint8_t *pl = f->data + 32;
		CHECK_EQ(mcpprobe_resp_check(f->data, f->len, &h), 0);
		from = mcpprobe_get_u32(pl + 0x920);
		to = mcpprobe_get_u32(pl + 0x924);
		lines = mcpprobe_get_u32(pl + 0x928);
		CHECK_EQ(from, 0);
		CHECK_EQ(lines, 5);
		CHECK_EQ(mcpprobe_get_u32(pl + 0x92C), 0);
		CHECK_EQ(h.payload_bytes, 0x930 + to - from);
		CHECK(memcmp(pl + 0x930, "1", 1) == 0 || pl[0x930] >= '0');
		CHECK(strstr((char *)(pl + 0x930), " line number 0\n") != NULL);
		CHECK(strstr((char *)(pl + 0x930), " line number 4\n") != NULL);
	}
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* ------------------------------------------------------------------ candidate choice, supersede */

static void test_candidate_choice_and_supersede(void)
{
	rig r;
	new_rig(&r, NULL);
	rig_start(&r);
	rig_session(&r, S1);
	CHECK_EQ(r.core.last_acc_seq, 1);
	/* seq 3, 4 and 5 appear together: only 5 is answered; 3 and 4 are superseded, counted once, never acted on */
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 3, 0, 5000);
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 4, 0, 5000);
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 5, 0, 5000);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 5) != NULL);
	CHECK(rig_rsp(&r, S1, 3) == NULL);
	CHECK(rig_rsp(&r, S1, 4) == NULL);
	CHECK_EQ(rig_hdr(&r)->req_superseded, 2);
	CHECK_EQ(rig_hdr(&r)->req_seq, 5);
	CHECK_EQ(r.core.last_acc_seq, 5);
	for (int i = 0; i < 6; i++) {
		rig_tick_adv(&r);
	}
	CHECK_EQ(rig_hdr(&r)->req_superseded, 2); /* never reconsidered or recounted */
	CHECK(rig_rsp(&r, S1, 3) == NULL);
	/* a late request with a lower seq than the last accepted is ignored silently */
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 5000);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 2) == NULL);
	CHECK_EQ(rig_hdr(&r)->req_superseded, 2);
	CHECK_EQ(rig_hdr(&r)->req_rejected, 0);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* ------------------------------------------------------------------ reject once */

/* one bad request at a time (each is then the newest candidate): counted once, however many polls pass */
static uint32_t settle(rig *r)
{
	int i;
	for (i = 0; i < 8; i++) {
		rig_tick_adv(r);
	}
	return rig_hdr(r)->req_rejected;
}

static void test_reject_once(void)
{
	rig r;
	reqspec s;
	uint8_t buf[64];
	char name[64];
	uint32_t seq = 2, n0;
	mcpprobe_req rq;
	int i;

	new_rig(&r, NULL);
	rig_start(&r);
	rig_session(&r, S1);
	CHECK_EQ(settle(&r), 0);

#define BAD_BASE(cmd_, sess_, seq_, nonce_, exp_)                                        \
	memset(&s, 0, sizeof s);                                                             \
	s.cmd = (cmd_); s.session = (sess_); s.seq = (seq_); s.nonce = (nonce_); s.exp = (exp_)
	/* 1. the marker's CRC does not match the request */
	BAD_BASE(MCPPROBE_CMD_STATE, S1, seq++, rig_hdr(&r)->boot_nonce, rig_ms(&r) + 600000);
	s.bad_marker_crc = 1;
	rig_put_req(&r, &s);
	CHECK_EQ(settle(&r), 1);
	/* 2. a wrong nonce */
	BAD_BASE(MCPPROBE_CMD_STATE, S1, seq++, rig_hdr(&r)->boot_nonce ^ 1u, rig_ms(&r) + 600000);
	rig_put_req(&r, &s);
	CHECK_EQ(settle(&r), 2);
	/* 3. a non-hello of another session */
	BAD_BASE(MCPPROBE_CMD_STATE, S2, 1, rig_hdr(&r)->boot_nonce, rig_ms(&r) + 600000);
	rig_put_req(&r, &s);
	CHECK_EQ(settle(&r), 3);
	/* 4. a state request with exp 0 (only a hello may carry none) */
	BAD_BASE(MCPPROBE_CMD_STATE, S1, seq++, rig_hdr(&r)->boot_nonce, 0);
	rig_put_req(&r, &s);
	CHECK_EQ(settle(&r), 4);
	/* 5. a hello with an expiry */
	BAD_BASE(MCPPROBE_CMD_HELLO, S1, seq++, 0, rig_ms(&r) + 600000);
	rig_put_req(&r, &s);
	CHECK_EQ(settle(&r), 5);
	/* 6. a request file of 63 bytes */
	memset(&rq, 0, sizeof rq);
	rq.cmd = MCPPROBE_CMD_STATE; rq.session = S1; rq.seq = seq; rq.nonce = rig_hdr(&r)->boot_nonce;
	mcpprobe_req_build(buf, &rq);
	mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_REQ, S1, seq, 0, 0);
	fake_put(&r.f, name, buf, 63);
	mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_GO, S1, seq, rig_ms(&r) + 600000, rq.crc);
	fake_put(&r.f, name, "go\n\0", 4);
	seq++;
	CHECK_EQ(settle(&r), 6);
	/* 7. a nonzero padding byte under a good CRC */
	memset(&rq, 0, sizeof rq);
	rq.cmd = MCPPROBE_CMD_STATE; rq.session = S1; rq.seq = seq; rq.nonce = rig_hdr(&r)->boot_nonce;
	mcpprobe_req_build(buf, &rq);
	buf[0x20] = 1;
	mcpprobe_put_u32(buf + 0x3C, mcpprobe_crc32(0, buf, 0x3C));
	mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_REQ, S1, seq, 0, 0);
	fake_put(&r.f, name, buf, 64);
	mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_GO, S1, seq, rig_ms(&r) + 600000, mcpprobe_get_u32(buf + 0x3C));
	fake_put(&r.f, name, "go\n\0", 4);
	seq++;
	CHECK_EQ(settle(&r), 7);
	/* a marker whose req- is missing is no candidate at all; neither is a req- without a marker */
	BAD_BASE(MCPPROBE_CMD_STATE, S1, seq++, rig_hdr(&r)->boot_nonce, rig_ms(&r) + 600000);
	s.no_req = 1;
	rig_put_req(&r, &s);
	BAD_BASE(MCPPROBE_CMD_STATE, S1, seq++, rig_hdr(&r)->boot_nonce, rig_ms(&r) + 600000);
	s.no_marker = 1;
	rig_put_req(&r, &s);
	CHECK_EQ(settle(&r), 7);
	CHECK_EQ(fake_count_prefix(&r.f, "rsp-"), 1); /* only the hello's */
	CHECK_EQ(r.core.cur_session, S1);
	CHECK_EQ(rig_hdr(&r)->req_expired, 0);
	CHECK_EQ(rig_hdr(&r)->req_superseded, 0);
	CHECK_EQ(rig_hdr(&r)->names_overflow, 0);

	/* more bad requests than the 16 remembered-name slots, all still listed: the overflow is counted, the requests
	   are never acted on, and the rejects already counted are not counted again */
	n0 = rig_hdr(&r)->req_rejected;
	for (i = 0; i < 20; i++) {
		BAD_BASE(MCPPROBE_CMD_STATE, S2, 100 + (uint32_t)i, 1, rig_ms(&r) + 600000);
		rig_put_req(&r, &s);
	}
	for (i = 0; i < 30; i++) {
		rig_tick_adv(&r);
	}
	CHECK(rig_hdr(&r)->names_overflow > 0);
	CHECK(rig_hdr(&r)->req_rejected > n0 && rig_hdr(&r)->req_rejected <= n0 + 16);
	n0 = rig_hdr(&r)->req_rejected;
	for (i = 0; i < 10; i++) {
		rig_tick_adv(&r);
	}
	CHECK_EQ(rig_hdr(&r)->req_rejected, n0);
	CHECK_EQ(fake_count_prefix(&r.f, "rsp-"), 1);
	/* the live session's request is still seen and answered; each accepted request cleans up to
	   MCPPROBE_CLEAN_MAX files of the dead session, which also frees the remembered-name slots */
	for (i = 0; i < 14; i++) {
		rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, seq++, 0, 5000);
		rig_tick_adv(&r);
		CHECK(rig_rsp(&r, S1, seq - 1) != NULL);
		rig_tick_adv(&r); /* names that found no slot are rejected once the freed slots allow it */
	}
	CHECK_EQ(fake_count_prefix(&r.f, "req-22222222"), 0);
	CHECK_EQ(fake_count_prefix(&r.f, "go-22222222"), 0);
#undef BAD_BASE
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* ------------------------------------------------------------------ expiry */

static void test_expired_marker_not_even_read(void)
{
	rig r;
	int mark;
	new_rig(&r, NULL);
	rig_start(&r);
	rig_session(&r, S1);
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 1000);
	rig_advance(&r, 1000); /* the probe thread was starved past <exp> */
	mark = r.f.nlog;
	rig_tick(&r);
	CHECK_EQ(rig_hdr(&r)->req_expired, 1);
	CHECK(rig_rsp(&r, S1, 2) == NULL);
	CHECK_EQ(rig_ops_after(&r, mark, OP_READ), 0); /* it did not even open the request */
	CHECK_EQ(rig_ops_after(&r, mark, OP_OPEN_W), 0);
	rig_tick_adv(&r);
	rig_tick_adv(&r);
	CHECK_EQ(rig_hdr(&r)->req_expired, 1);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

static int g_hit, g_target_pt, g_target_nth, g_mark_log;
static uint32_t g_freeze_to;
static void pt_freeze_once(fake *f, int pt)
{
	rig *r = (rig *)f->user;
	if (pt == g_target_pt && ++g_hit == g_target_nth) {
		g_mark_log = f->nlog;
		rig_set_ms(r, g_freeze_to);
	}
}

static int guarded_ops_after(rig *r, int from)
{
	int i, n = 0;
	for (i = from; i < r->f.nlog; i++) {
		const fop *o = &r->f.log[i];
		if (o->op == OP_OPEN_W || o->op == OP_WRITE || o->op == OP_RENAME || (o->op == OP_READ && strncmp(o->name, "req-", 4) == 0)) {
			n++;
		}
	}
	return n;
}

static void test_expiry_checked_before_every_step(void)
{
	/* a state answer of ~4.5 KiB at 1 KiB chunks: read, open, header, 5 chunks, rename */
	struct { int pt, nth; const char *what; } steps[] = {
		{MCPPROBE_PT_READ, 1, "read"},     {MCPPROBE_PT_OPEN, 1, "open"},    {MCPPROBE_PT_HEADER, 1, "header"},
		{MCPPROBE_PT_CHUNK, 1, "chunk 1"}, {MCPPROBE_PT_CHUNK, 3, "chunk 3"}, {MCPPROBE_PT_CHUNK, 5, "chunk 5"},
		{MCPPROBE_PT_RENAME, 1, "rename"},
	};
	size_t i;
	for (i = 0; i < sizeof steps / sizeof steps[0]; i++) {
		rig r;
		int k;
		uint32_t exp;
		new_rig(&r, NULL);
		rig_start(&r);
		rig_session(&r, S1);
		for (k = 0; k < 40; k++) {
			char t[80];
			snprintf(t, sizeof t, "a log line to make the state answer long, number %d", k);
			mcpprobe_core_log(&r.core, t);
		}
		rig_advance(&r, 300);
		rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 3000);
		exp = rig_ms(&r) + 3000;
		g_hit = 0;
		g_target_pt = steps[i].pt;
		g_target_nth = steps[i].nth;
		g_freeze_to = exp + 10; /* the freeze ends past <exp> */
		g_mark_log = -1;
		r.f.user = &r;
		r.f.user_pt = pt_freeze_once;
		rig_tick(&r);
		CHECK(g_mark_log >= 0);
		if (g_mark_log < 0) {
			printf("    (step %s never reached)\n", steps[i].what);
			rig_free(&r);
			continue;
		}
		/* the freeze came right after a passing check: the one guarded op that check covered may run late; the next
		   check sees the time and nothing guarded follows */
		CHECK_EQ(guarded_ops_after(&r, g_mark_log), 1);
		if (steps[i].pt == MCPPROBE_PT_RENAME) {
			CHECK(rig_rsp(&r, S1, 2) != NULL); /* a late but complete answer: a leftover the table allows */
			CHECK_EQ(rig_hdr(&r)->req_expired, 0);
		} else {
			CHECK(rig_rsp(&r, S1, 2) == NULL);
			CHECK_EQ(rig_hdr(&r)->req_expired, 1);
		}
		rig_tick_adv(&r);
		rig_tick_adv(&r);
		CHECK_EQ(rig_hdr(&r)->req_expired, steps[i].pt == MCPPROBE_PT_RENAME ? 0 : 1);
		if (steps[i].pt != MCPPROBE_PT_RENAME && steps[i].pt != MCPPROBE_PT_READ) {
			/* the aborted .tmp is removed before the next answer, and no handle is left open */
			int open_files = 0, tmps;
			for (k = 0; k < F_MAXFILES; k++) {
				open_files += r.f.files[k].used && r.f.files[k].open_w;
			}
			CHECK_EQ(open_files, 0);
			tmps = fake_count_prefix(&r.f, "rsp-11111111-00000002.tmp");
			CHECK_EQ(tmps, 1); /* the abandoned .tmp is still there ... */
			rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 3, 0, 5000);
			rig_tick_adv(&r);
			CHECK(rig_rsp(&r, S1, 3) != NULL);
			CHECK_EQ(fake_count_prefix(&r.f, "rsp-11111111-00000002.tmp"), 0); /* ... until the next answer removes it */
		}
		CHECK_CLEAN(&r.f);
		rig_free(&r);
	}
}

/* ------------------------------------------------------------------ clean-up */

static void test_cleanup_rule(void)
{
	rig r;
	uint32_t q;
	char n[64];
	new_rig(&r, NULL);
	/* leftovers from an earlier run: a .tmp, files of another (old) session that were answered or rejected */
	fake_put(&r.f, "rsp-33333333-00000009.tmp", "x", 1);
	fake_put(&r.f, "rsp-44444444-00000001.bin", "x", 1);
	fake_put(&r.f, "foreign.dat", "x", 1);
	rig_start(&r);
	rig_tick(&r);
	CHECK(fake_find(&r.f, "rsp-33333333-00000009.tmp") == NULL); /* removed at start */
	CHECK_EQ(rig_hdr(&r)->foreign_files, 1);
	CHECK(fake_find(&r.f, "foreign.dat") != NULL);
	rig_session(&r, S1);
	/* B1: another session's files go only after the current session has had a NON-hello request accepted */
	CHECK(fake_find(&r.f, "rsp-44444444-00000001.bin") != NULL);
	CHECK(fake_find(&r.f, "foreign.dat") != NULL);
	CHECK(fake_find(&r.f, "boot.txt") != NULL); /* never touched */
	for (q = 2; q <= 8; q++) {
		rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, q, 0, 5000);
		rig_tick_adv(&r);
		CHECK(rig_rsp(&r, S1, q) != NULL);
		if (q == 2) {
			CHECK(fake_find(&r.f, "rsp-44444444-00000001.bin") == NULL);
		}
	}
	CHECK(fake_find(&r.f, "foreign.dat") != NULL);
	/* after accepting 8: q'' < 7 are gone (req, go, rsp), 7 and 8 stay */
	for (q = 1; q <= 8; q++) {
		int expect_gone = q < 7;
		rig_names(S1, q, n, NULL);
		CHECK_EQ(fake_find(&r.f, n) == NULL, expect_gone);
		rig_names(S1, q, NULL, n);
		CHECK_EQ(fake_find(&r.f, n) == NULL, expect_gone);
	}
	/* the markers go too: nothing named go-<S1>-<q<7> is left */
	{
		int i, left = 0;
		for (i = 0; i < F_MAXFILES; i++) {
			if (r.f.files[i].used && strncmp(r.f.files[i].name, "go-11111111-", 12) == 0) {
				mcpprobe_name nm;
				mcpprobe_name_parse(r.f.files[i].name, &nm);
				left += nm.seq < 7;
			}
		}
		CHECK_EQ(left, 0);
	}
	/* the server never sees a file of (S1, q-1) or (S1, q) vanish: they are the newest two */
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* ------------------------------------------------------------------ stale hellos (3.2) */

static void test_stale_hello_survives_restart(void)
{
	rig r;
	new_rig(&r, NULL);
	/* the previous boot left an unanswered hello of a dead server session; the live server's hello comes later */
	rig_hello(&r, S2, 1);
	rig_start(&r);
	rig_tick(&r);
	CHECK(rig_rsp(&r, S2, 1) != NULL); /* answered once at the next start: the session switches to the dead one */
	CHECK_EQ(r.core.cur_session, S2);
	rig_hello(&r, S1, 1);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 1) != NULL);
	CHECK_EQ(r.core.cur_session, S1); /* the live hello switches back */
	CHECK(rig_rsp(&r, S2, 1) != NULL); /* B1: the old session's files stay until the live session's next non-hello accept */
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 5000);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 2) != NULL);
	CHECK(rig_rsp(&r, S2, 1) == NULL); /* ... and are cleaned then */
	/* each stale hello is answered once: nothing more happens */
	{
		int answers_before = fake_count_ops(&r.f, OP_RENAME), i;
		for (i = 0; i < 6; i++) {
			rig_tick_adv(&r);
		}
		CHECK_EQ(fake_count_ops(&r.f, OP_RENAME), answers_before);
	}
	CHECK_CLEAN(&r.f);
	rig_free(&r);

	/* the live hello is already there when the stale one is found: the stale hello is kept by the clean-up, answered
	   later, and the live session's next request is then rejected until its next hello (3.2) */
	new_rig(&r, NULL);
	rig_hello(&r, S1, 1);
	rig_start(&r);
	rig_tick(&r);
	CHECK_EQ(r.core.cur_session, S1);
	rig_hello(&r, S2, 1); /* appears after */
	rig_tick_adv(&r);
	CHECK_EQ(r.core.cur_session, S2);
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 5000); /* the live session's next request */
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 2) == NULL);
	CHECK_EQ(rig_hdr(&r)->req_rejected, 1);
	rig_hello(&r, S1, 3);
	rig_tick_adv(&r);
	CHECK_EQ(r.core.cur_session, S1);
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 4, 0, 5000);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 4) != NULL);
	CHECK_CLEAN(&r.f);
	rig_free(&r);

	/* a pending hello of another session survives the clean-up of the accepted one's answer */
	new_rig(&r, NULL);
	rig_start(&r);
	rig_hello(&r, S1, 1);
	rig_hello(&r, S2, 1);
	rig_tick(&r); /* S1 (the lower session) is taken first; S2's pair must still be there */
	CHECK_EQ(r.core.cur_session, S1);
	CHECK(fake_count_prefix(&r.f, "req-22222222-00000001.bin") == 1);
	rig_tick_adv(&r);
	CHECK_EQ(r.core.cur_session, S2);
	rig_free(&r);
}

/* ------------------------------------------------------------------ counters, spans, registry */

static void test_counters_and_spans(void)
{
	rig r;
	int a, b, sp, i;
	new_rig(&r, NULL);
	a = mcpprobe_core_counter(&r.core, "edges");
	b = mcpprobe_core_counter(&r.core, "loss");
	CHECK_EQ(a, 0);
	CHECK_EQ(b, 1);
	CHECK_EQ(mcpprobe_core_counter(&r.core, "edges"), a); /* names register once */
	CHECK_EQ(mcpprobe_core_counter(&r.core, "a-name-longer-than-fifteen"), 2);
	CHECK_EQ(mcpprobe_core_counter(&r.core, "a-name-longer-than-fifteen-too"), 2); /* truncated to 15: the same */
	mcpprobe_core_add(&r.core, a, 5);
	mcpprobe_core_add(&r.core, a, 7);
	mcpprobe_core_set(&r.core, b, 99);
	mcpprobe_core_add(&r.core, 31, 1);  /* unregistered index: ignored */
	mcpprobe_core_add(&r.core, -1, 1);
	CHECK_EQ(rig_ctr(&r)->counters[a].value, 12);
	CHECK_EQ(rig_ctr(&r)->counters[b].value, 99);
	for (i = 3; i < 32; i++) {
		char n[16];
		snprintf(n, sizeof n, "c%d", i);
		CHECK_EQ(mcpprobe_core_counter(&r.core, n), i);
	}
	CHECK_EQ(mcpprobe_core_counter(&r.core, "overflow"), -1);
	CHECK_EQ(rig_ctr(&r)->n_counters, 32);

	sp = mcpprobe_core_span(&r.core, "render");
	CHECK_EQ(sp, 0);
	mcpprobe_core_span_begin(&r.core, sp);
	r.f.ticks += r.f.hz / 100; /* 10 ms */
	mcpprobe_core_span_end(&r.core, sp);
	mcpprobe_core_span_begin(&r.core, sp);
	r.f.ticks += r.f.hz / 50; /* 20 ms */
	mcpprobe_core_span_end(&r.core, sp);
	CHECK_EQ(rig_ctr(&r)->spans[0].count, 2);
	CHECK(rig_ctr(&r)->spans[0].max_us >= 19999 && rig_ctr(&r)->spans[0].max_us <= 20000);
	CHECK(rig_ctr(&r)->spans[0].busy_ticks == r.f.hz / 100 + r.f.hz / 50);
	for (i = 1; i < 8; i++) {
		char n[16];
		snprintf(n, sizeof n, "s%d", i);
		CHECK_EQ(mcpprobe_core_span(&r.core, n), i);
	}
	CHECK_EQ(mcpprobe_core_span(&r.core, "nope"), -1);
	rig_free(&r);
}

/* ------------------------------------------------------------------ init errors, pub period */

static void test_init_errors_and_pub(void)
{
	rig r;
	rig_opts o;
	uint32_t p0, n;
	mcpprobe_core c;
	mcpprobe_params bad;

	new_rig(&r, NULL);
	CHECK_EQ(rig_hdr(&r)->abi_major, 1);
	CHECK_EQ(rig_hdr(&r)->total_bytes, r.mb_bytes);
	CHECK_EQ(rig_hdr(&r)->pub_ms, 2000);
	CHECK(rig_hdr(&r)->state & MCPPROBE_ST_FRAME_CAPABLE);
	CHECK_EQ((rig_hdr(&r)->state & MCPPROBE_ST_INIT_ERROR), 0);
	CHECK((((uintptr_t)r.core.ctr) & 7u) == 0 && (((uintptr_t)r.core.ring) & 7u) == 0);
	/* pub is republished every pub_ms, not every poll */
	rig_start(&r);
	p0 = r.core.pub->pub_done;
	CHECK(p0 >= 1);
	n = 0;
	while (rig_ms(&r) < 10100) {
		rig_tick_adv(&r);
		n++;
	}
	CHECK(r.core.pub->pub_done - p0 >= 4 && r.core.pub->pub_done - p0 <= 5);
	CHECK_EQ(r.core.pub->pub_done, r.core.pub->pub_begin);
	CHECK(n > 30);
	rig_free(&r);

	/* a bad configuration sets init_error and leaves the core inert */
	rig_opts_default(&o);
	new_rig(&r, &o);
	bad = r.p;
	bad.proc8 = "bad/name";
	CHECK(mcpprobe_core_init(&c, &bad) < 0);
	CHECK(((mcpprobe_header *)bad.mailbox)->state & MCPPROBE_ST_INIT_ERROR);
	CHECK_EQ(mcpprobe_core_tick(&c), 1000);
	mcpprobe_core_frame_end(&c); /* all API calls are harmless on an inert core */
	mcpprobe_core_busy(&c, 1);
	CHECK_EQ(mcpprobe_core_log(&c, "x"), -1);
	CHECK_EQ(mcpprobe_core_counter(&c, "x"), -1);
	bad = r.p;
	bad.log_size = 5000;
	CHECK(mcpprobe_core_init(&c, &bad) < 0);
	bad = r.p;
	bad.mailbox_bytes = 100;
	CHECK(mcpprobe_core_init(&c, &bad) < 0);
	bad = r.p;
	bad.staging_bytes = 100;
	CHECK(mcpprobe_core_init(&c, &bad) < 0);
	bad = r.p;
	bad.frame_cap = 4097;
	CHECK(mcpprobe_core_init(&c, &bad) < 0);
	rig_free(&r);

	/* frames compiled out: no frame section, a frame request is answered NO_FRAME at once */
	rig_opts_default(&o);
	o.frame_cap = 0;
	new_rig(&r, &o);
	CHECK_EQ(rig_hdr(&r)->frame_off, 0);
	CHECK_EQ(rig_hdr(&r)->frame_bytes, 0);
	CHECK_EQ(rig_hdr(&r)->state & MCPPROBE_ST_FRAME_CAPABLE, 0);
	CHECK_EQ(r.mb_bytes, rig_hdr(&r)->log_off + rig_hdr(&r)->log_bytes);
	rig_free(&r);
}

/* ------------------------------------------------------------------ B1: never delete what the live server may open */

/* names of a marker / request put by hand, for the held list */
static void go_name(char *out, uint32_t s, uint32_t q, uint32_t crc)
{
	mcpprobe_name_format(out, 64, MCPPROBE_NAME_GO, s, q, 0, crc);
}

static void test_cleanup_spares_the_live_servers_files(void)
{
	rig r;
	uint32_t i;
	char a[64], b[64];

	/* 1. the live server L (S1)'s hello is answered; in the next poll a stale hello of a dead session D (S2) is
	      answered too. Its clean-up must not touch L's three files: L's server is polling for rsp-<S1>-1.bin. */
	new_rig(&r, NULL);
	rig_start(&r);
	rig_session(&r, S1); /* S1 is the live server (rig invariant: its newest group is held) */
	CHECK(rig_rsp(&r, S1, 1) != NULL);
	rig_hello(&r, S2, 1);
	rig_tick_adv(&r);
	CHECK_EQ(r.core.cur_session, S2); /* the switch to the dead session */
	rig_names(S1, 1, a, b);
	CHECK(fake_find(&r.f, a) != NULL); /* req- */
	CHECK(fake_find(&r.f, b) != NULL); /* rsp- */
	CHECK_EQ(fake_count_prefix(&r.f, "go-11111111-00000001"), 1);
	for (i = 0; i < 4; i++) {
		rig_tick_adv(&r);
	}
	CHECK(fake_find(&r.f, b) != NULL);
	CHECK_EQ(fake_count_prefix(&r.f, "go-11111111-00000001"), 1);
	CHECK_EQ(r.f.viol_held, 0);
	/* L's own hello brings its session back; its first non-hello request is what lets the other files go */
	rig_hello(&r, S1, 3);
	rig_tick_adv(&r);
	CHECK_EQ(r.core.cur_session, S1);
	CHECK(rig_rsp(&r, S2, 1) != NULL); /* D's files wait too: no non-hello accepted yet */
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 4, 0, 5000);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 4) != NULL);
	CHECK(rig_rsp(&r, S2, 1) == NULL);
	CHECK_EQ(fake_count_prefix(&r.f, "go-22222222"), 0);
	CHECK(rig_rsp(&r, S1, 1) == NULL); /* L's own old answer goes by the same-session rule */
	CHECK_CLEAN(&r.f);
	CHECK_EQ(r.f.viol_held, 0);
	rig_free(&r);

	/* 2. a go- of another session whose req- is not in the listing (a slot reused behind the cursor, or a put in
	      progress): an accept of the current session must not delete it, paired or not */
	new_rig(&r, NULL);
	rig_start(&r);
	rig_session(&r, S1);
	{
		reqspec s;
		memset(&s, 0, sizeof s);
		s.cmd = MCPPROBE_CMD_HELLO;
		s.session = S2;
		s.seq = 1;
		s.no_req = 1; /* only the go- */
		rig_put_req(&r, &s);
		go_name(a, S2, 1, s.crc_out);
		fake_hold(&r.f, a);
		memset(&s, 0, sizeof s);
		s.cmd = MCPPROBE_CMD_HELLO;
		s.session = 0x33333333u;
		s.seq = 1;
		s.no_marker = 1; /* only the req- */
		rig_put_req(&r, &s);
		rig_names(0x33333333u, 1, a, NULL);
		fake_hold(&r.f, a);
	}
	for (i = 2; i < 7; i++) {
		rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, i, 0, 5000);
		rig_tick_adv(&r);
		CHECK(rig_rsp(&r, S1, i) != NULL);
	}
	CHECK_EQ(fake_count_prefix(&r.f, "go-22222222-00000001"), 1);
	CHECK_EQ(fake_count_prefix(&r.f, "req-33333333-00000001"), 1);
	CHECK_EQ(r.f.viol_held, 0);
	/* the put completes (the missing req- lands): the pair is a hello, answered once, then it is the clean-up's */
	{
		reqspec s;
		memset(&s, 0, sizeof s);
		s.cmd = MCPPROBE_CMD_HELLO;
		s.session = S2;
		s.seq = 1;
		rig_put_req(&r, &s);
	}
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S2, 1) != NULL);
	CHECK_CLEAN(&r.f);
	rig_free(&r);

	/* 3. handover: the current session's pending request is accepted while a new server N's hello req-/go- (paired)
	      and a half-written one (unpaired) are listed: N's files survive, and N's hello is then answered */
	new_rig(&r, NULL);
	rig_start(&r);
	rig_session(&r, S1);
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 5000);
	rig_tick_adv(&r); /* a non-hello is accepted: the other-session rule is now open */
	CHECK(rig_rsp(&r, S1, 2) != NULL);
	{
		reqspec s;
		memset(&s, 0, sizeof s);
		s.cmd = MCPPROBE_CMD_HELLO;
		s.session = S2;
		s.seq = 1;
		rig_put_req(&r, &s); /* N's hello, paired */
		rig_names(S2, 1, a, NULL);
		fake_hold(&r.f, a);
		memset(&s, 0, sizeof s);
		s.cmd = MCPPROBE_CMD_HELLO;
		s.session = 0x44444444u;
		s.seq = 1;
		s.no_marker = 1; /* a put in progress */
		rig_put_req(&r, &s);
		rig_names(0x44444444u, 1, a, NULL);
		fake_hold(&r.f, a);
	}
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 3, 0, 5000); /* the last pending request of the old server */
	r.f.live_session = 0;
	rig_tick(&r); /* this accept's clean-up runs with N's files listed */
	CHECK(rig_rsp(&r, S1, 3) != NULL);
	CHECK_EQ(fake_count_prefix(&r.f, "req-22222222-00000001"), 1);
	CHECK_EQ(fake_count_prefix(&r.f, "go-22222222-00000001"), 1);
	CHECK_EQ(fake_count_prefix(&r.f, "req-44444444-00000001"), 1);
	CHECK_EQ(r.f.viol_held, 0);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S2, 1) != NULL); /* N's hello is answered */
	CHECK_EQ(fake_count_prefix(&r.f, "req-44444444-00000001"), 1); /* the half-written put is still not touched */
	CHECK_EQ(r.f.viol_held, 0);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* m1: the nonce of a hello is 0 (H1's validate_request); any other is rejected and counted once */
static void test_hello_nonce_must_be_zero(void)
{
	rig r;
	reqspec s;
	int i;
	new_rig(&r, NULL);
	rig_start(&r);
	rig_session(&r, S1);
	memset(&s, 0, sizeof s);
	s.cmd = MCPPROBE_CMD_HELLO;
	s.session = S1;
	s.seq = 2;
	s.nonce = 0x1234u;
	rig_put_req(&r, &s);
	for (i = 0; i < 6; i++) {
		rig_tick_adv(&r);
	}
	CHECK(rig_rsp(&r, S1, 2) == NULL);
	CHECK_EQ(rig_hdr(&r)->req_rejected, 1);
	rig_hello(&r, S1, 3);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 3) != NULL);
	CHECK_EQ(rig_hdr(&r)->req_rejected, 1);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* ------------------------------------------------------------------ m13: a live hello finds a scan slot */

static void test_full_scan_table_does_not_hide_a_hello(void)
{
	rig r;
	int i;
	char name[64];
	/* 70 answers of dead sessions (a fresh start: cur_session 0), then the live server's hello */
	new_rig(&r, NULL);
	for (i = 0; i < 70; i++) {
		mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_RSP, 0x50000000u + (uint32_t)i, 1, 0, 0);
		fake_put(&r.f, name, "x", 1);
	}
	rig_start(&r);
	rig_tick(&r);
	CHECK(rig_hdr(&r)->names_overflow > 0); /* the table did overflow */
	rig_hello(&r, S1, 1);
	rig_tick(&r);
	CHECK(rig_rsp(&r, S1, 1) != NULL);
	CHECK_EQ(r.core.cur_session, S1);
	/* the same with a session already current: a NEW server's hello (S2) must be taken as well */
	for (i = 0; i < 70; i++) {
		mcpprobe_name_format(name, sizeof name, MCPPROBE_NAME_RSP, 0x60000000u + (uint32_t)i, 1, 0, 0);
		fake_put(&r.f, name, "x", 1);
	}
	rig_hello(&r, S2, 1);
	rig_tick_adv(&r);
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S2, 1) != NULL);
	CHECK_EQ(r.core.cur_session, S2);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* ------------------------------------------------------------------ M3: a cut listing is a skipped one */

static int g_cut_at;
static void cut_hook(fake *f, int idx)
{
	rig *r = (rig *)f->user;
	if (idx == g_cut_at) {
		mcpprobe_core_busy(&r->core, 1); /* the app starts a save while the listing is being read */
		f->busy_called = 1;
	}
}

static void test_listing_stops_when_busy(void)
{
	rig r;
	int i, calls;
	char name[64];
	new_rig(&r, NULL);
	rig_start(&r);
	rig_session(&r, S1);
	for (i = 0; i < 30; i++) { /* a folder that takes several batches */
		snprintf(name, sizeof name, "other%02d.dat", i);
		fake_put(&r.f, name, "x", 1);
	}
	rig_put_cmd(&r, MCPPROBE_CMD_STATE, S1, 2, 0, 60000);
	rig_advance(&r, 250);
	g_cut_at = 5;
	r.f.user = &r;
	r.f.on_list_name = cut_hook;
	r.f.list_delivered = 0;
	calls = r.f.calls_total;
	rig_tick(&r);
	CHECK_EQ(r.f.list_delivered, g_cut_at + 1); /* not one name after the callback saw busy */
	CHECK_EQ(r.f.calls_total, calls + 1);       /* the listing only: no read, no answer, no clean-up from a partial listing */
	CHECK(rig_rsp(&r, S1, 2) == NULL);
	CHECK_EQ(r.f.fs_after_busy, 0);             /* no request started after busy(1) returned */
	for (i = 0; i < 4; i++) {
		rig_tick_adv(&r);
	}
	CHECK_EQ(r.f.calls_total, calls + 1);
	r.f.on_list_name = NULL;
	mcpprobe_core_busy(&r.core, 0);
	r.f.busy_called = 0;
	rig_tick_adv(&r);
	CHECK(rig_rsp(&r, S1, 2) != NULL); /* the next, whole listing finds the request */
	CHECK_EQ(rig_hdr(&r)->foreign_files, 30);
	CHECK_CLEAN(&r.f);
	rig_free(&r);
}

/* M3: "already exists" is its own request: create, then (only then) the open */
static void mkdir_busy_hook(fake *f, int op)
{
	rig *r = (rig *)f->user;
	if (op == OP_MKDIR) {
		mcpprobe_core_busy(&r->core, 1);
		f->busy_called = 1;
	}
}

static void test_mkdir_exists_is_a_separate_request(void)
{
	rig r;
	int i;
	new_rig(&r, NULL);
	/* the folders exist already */
	snprintf(r.f.dirs[0], sizeof r.f.dirs[0], "sdmc:/3ds-mcp");
	snprintf(r.f.dirs[1], sizeof r.f.dirs[1], "sdmc:/3ds-mcp/probe");
	snprintf(r.f.dirs[2], sizeof r.f.dirs[2], "sdmc:/3ds-mcp/probe/" F_PROC8);
	r.f.ndirs = 3;
	r.f.user = &r;
	r.f.on_op = mkdir_busy_hook;
	mcpprobe_core_start(&r.core);
	rig_tick(&r);
	CHECK_EQ(fake_count_ops(&r.f, OP_MKDIR), 1); /* the create was running when busy(1) returned ... */
	CHECK_EQ(fake_count_ops(&r.f, OP_ISDIR), 0); /* ... the open that follows it did not start */
	CHECK_EQ(r.f.fs_after_busy, 0);
	r.f.on_op = NULL;
	mcpprobe_core_busy(&r.core, 0);
	r.f.busy_called = 0;
	for (i = 0; i < 4; i++) {
		rig_tick_adv(&r);
	}
	CHECK(r.core.setup_done);
	CHECK_EQ(fake_count_ops(&r.f, OP_ISDIR), 3);
	CHECK_EQ(rig_hdr(&r)->poll_errors, 0); /* "exists" is not an error */
	CHECK_CLEAN(&r.f);
	rig_free(&r);

	/* a create that fails for another reason (the folder is not there) is not "exists": the setup does not go on */
	new_rig(&r, NULL);
	r.f.fail_op = OP_MKDIR;
	r.f.fail_nth = 1;
	mcpprobe_core_start(&r.core);
	for (i = 0; i < 3; i++) {
		rig_tick_adv(&r);
	}
	CHECK(!r.core.setup_done);
	CHECK(rig_hdr(&r)->poll_errors > 0);
	rig_free(&r);
}

void run_core(void)
{
	RUN(test_setup_and_boot_block);
	RUN(test_hello_and_state);
	RUN(test_candidate_choice_and_supersede);
	RUN(test_reject_once);
	RUN(test_expired_marker_not_even_read);
	RUN(test_expiry_checked_before_every_step);
	RUN(test_cleanup_rule);
	RUN(test_stale_hello_survives_restart);
	RUN(test_cleanup_spares_the_live_servers_files);
	RUN(test_hello_nonce_must_be_zero);
	RUN(test_full_scan_table_does_not_hide_a_hello);
	RUN(test_listing_stops_when_busy);
	RUN(test_mkdir_exists_is_a_separate_request);
	RUN(test_counters_and_spans);
	RUN(test_init_errors_and_pub);
}
