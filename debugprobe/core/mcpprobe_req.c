/* SPDX-License-Identifier: GPL-3.0-or-later */
/* debugprobe core: the poll, the choice of a request, the answer file and the five commands
   (plan v3 3.2-3.6). Every step is guarded by the check-to-act rule: check `now < exp`, then (a test hook point,
   nothing in production) act with no FS call and no wait in between; every state change's extent is an absolute
   probe-clock time fixed at its check. */
#include <string.h>

#include "mcpprobe_core_int.h"
#include "mcpprobe_crc.h"
#include "mcpprobe_v2.h"

enum { ANS_OK = 0, ANS_EXPIRED, ANS_ABORT, ANS_SKIPPED, ANS_FSERR };
enum { H_REJECT = 0, H_DONE = 1 };
enum { CK_OK = 0, CK_EXPIRED = 1, CK_ABORT = 2 };

/* ---------------------------------------------------------------- bookkeeping */

static int rem_index(const mcpprobe_core *c, uint32_t s, uint32_t q)
{
	uint32_t i;
	for (i = 0; i < c->rem_n; i++) {
		if (c->rem[i][0] == s && c->rem[i][1] == q) {
			return (int)i;
		}
	}
	return -1;
}

static int is_remembered(const mcpprobe_core *c, uint32_t s, uint32_t q)
{
	return rem_index(c, s, q) >= 0;
}

/* Is a request of (s, q) still listed (the latest listing)? */
static int listed(const mcpprobe_core *c, uint32_t s, uint32_t q)
{
	uint32_t i;
	for (i = 0; i < c->scan_n; i++) {
		if (!c->scan[i].deleted && c->scan[i].session == s && c->scan[i].seq == q &&
		    (c->scan[i].kind == MCPPROBE_NAME_REQ || c->scan[i].kind == MCPPROBE_NAME_GO)) {
			return 1;
		}
	}
	return 0;
}

/* Remember a name so it is never reconsidered. A free slot, else a slot whose files are gone; with 16 names all
   still listed there is no room: names_overflow is counted and 0 is returned, so the caller counts nothing else
   (a request is counted in req_rejected / req_expired / req_superseded only once, when it is remembered). */
static int remember(mcpprobe_core *c, uint32_t s, uint32_t q)
{
	uint32_t i;
	if (is_remembered(c, s, q)) {
		return 1;
	}
	if (c->rem_n < MCPPROBE_REMEMBER_MAX) {
		c->rem[c->rem_n][0] = s;
		c->rem[c->rem_n][1] = q;
		c->rem_n++;
		return 1;
	}
	for (i = 0; i < MCPPROBE_REMEMBER_MAX; i++) {
		uint32_t k = (c->rem_next + i) % MCPPROBE_REMEMBER_MAX;
		if (!listed(c, c->rem[k][0], c->rem[k][1]) && !c->rem_pin[k]) {
			c->rem[k][0] = s;
			c->rem[k][1] = q;
			c->rem_next = (k + 1u) % MCPPROBE_REMEMBER_MAX;
			return 1;
		}
	}
	MP_ADD(&c->hdr->names_overflow, 1u);
	return 0;
}

static void forget(mcpprobe_core *c, uint32_t s, uint32_t q)
{
	uint32_t i;
	for (i = 0; i < c->rem_n; i++) {
		if (c->rem[i][0] == s && c->rem[i][1] == q) {
			for (; i + 1u < c->rem_n; i++) {
				c->rem[i][0] = c->rem[i + 1u][0];
				c->rem[i][1] = c->rem[i + 1u][1];
			}
			c->rem_n--;
			if (c->rem_next >= c->rem_n) {
				c->rem_next = 0;
			}
			return;
		}
	}
}

static void reject(mcpprobe_core *c, uint32_t s, uint32_t q)
{
	if (!c->cur.counted && remember(c, s, q)) {
		MP_ADD(&c->hdr->req_rejected, 1u);
	}
	c->cur.counted = 1;
}

static void count_expired(mcpprobe_core *c)
{
	if (!c->cur.counted) {
		MP_ADD(&c->hdr->req_expired, 1u);
		c->cur.counted = 1;
	}
}

static void count_abort(mcpprobe_core *c)
{
	if (!c->cur.counted) {
		MP_ADD(&c->hdr->req_rejected, 1u);
		c->cur.counted = 1;
	}
}

/* the check of 3.4: 0 ok, 1 expired, 2 aborted (suspended or asleep, a wake not yet handled, or stopping). exp == 0 never
   expires. */
static int check(mcpprobe_core *c, uint32_t exp, uint32_t *t_out)
{
	uint32_t now;
	if (mcpprobe_i_halted(c)) {
		return CK_ABORT;
	}
	now = mcpprobe_core_now_ms(c);
	if (t_out != NULL) {
		*t_out = now;
	}
	if (exp != 0u && !mcpprobe_before(now, exp)) {
		return CK_EXPIRED;
	}
	return CK_OK;
}

/* The request was taken but its answer was cut short by the busy / suspend rule: take it back, so the next poll finds
   it again (m7). A hello of another session is forgotten; a request of the current session gets its old sequence
   floor back. Its expiry checks apply again when it is handled. */
static void unaccept(mcpprobe_core *c)
{
	if (c->cur.other_session) {
		forget(c, c->cur.session, c->cur.seq);
	} else if (c->cur.session == c->cur_session) {
		c->last_acc_seq = c->cur.prev_acc;
	}
}

static void account(mcpprobe_core *c, int ans)
{
	if (ans == ANS_EXPIRED) {
		count_expired(c);
	} else if (ans == ANS_ABORT) {
		count_abort(c);
	} else if (ans == ANS_SKIPPED) {
		MP_ADD(&c->hdr->answers_skipped, 1u);
		unaccept(c);
	}
}

/* ---------------------------------------------------------------- paths of listed names */

static int ent_path(const mcpprobe_core *c, const mcpprobe_scan_ent *e, char *out, size_t cap)
{
	char name[MCPPROBE_NAME_MAX + 1];
	if (mcpprobe_name_format(name, sizeof name, e->kind, e->session, e->seq, e->exp, e->crc) < 0) {
		return -1;
	}
	return mcpprobe_path_file(out, cap, c->p.proc8, name);
}

static int seq_path(const mcpprobe_core *c, int kind, uint32_t s, uint32_t q, char *out, size_t cap)
{
	char name[MCPPROBE_NAME_MAX + 1];
	if (mcpprobe_name_format(name, sizeof name, kind, s, q, 0, 0) < 0) {
		return -1;
	}
	return mcpprobe_path_file(out, cap, c->p.proc8, name);
}

/* ---------------------------------------------------------------- setup (folder chain, boot block) */

/* Create a folder, or accept that it exists: each is its own wrapped FS request (the busy bound is per request, M3). */
static int ensure_dir(mcpprobe_core *c, const char *path)
{
	int rc = mcpprobe_i_fs_mkdir(c, path);
	if (rc == MCPPROBE_FS_OK || rc == MCPPROBE_FS_SKIPPED) {
		return rc;
	}
	if (mcpprobe_i_fs_isdir(c, path) == MCPPROBE_FS_OK) {
		return MCPPROBE_FS_OK; /* "already exists" is success when the folder can be opened */
	}
	return rc;
}

int mcpprobe_i_setup(mcpprobe_core *c)
{
	char path[MCPPROBE_PATH_MAX], text[400];
	int rc;
	rc = ensure_dir(c, "sdmc:/3ds-mcp");
	if (rc == MCPPROBE_FS_OK) {
		rc = ensure_dir(c, "sdmc:/3ds-mcp/probe");
	}
	if (rc == MCPPROBE_FS_OK) {
		rc = ensure_dir(c, c->dir);
	}
	if (rc != MCPPROBE_FS_OK) {
		return 0;
	}
	if (MP_LD_ACQ(&c->boot_fields_used) == 0u && !c->boot_written) {
		int n = mcpprobe_boot_text(text, (int)sizeof text, 1, c->hdr->build_id, c->p.build_id_addr, c->p.mailbox_addr,
		                           c->hdr->boot_nonce, c->p.poll_ms, 1);
		if (n < 0 || mcpprobe_name_format(path, sizeof path, MCPPROBE_NAME_BOOT, 0, 0, 0, 0) < 0 ||
		    mcpprobe_path_file(path, sizeof path, c->p.proc8, "boot.txt") < 0) {
			return 0;
		}
		rc = mcpprobe_i_fs_append(c, path, text, (uint32_t)n); /* append only, never truncated */
		if (rc != MCPPROBE_FS_OK) {
			return 0;
		}
		c->boot_written = 1;
	}
	c->setup_done = 1;
	return 1;
}

/* ---------------------------------------------------------------- the listing */

/* Give up the scan slot at *e for a new name. A remembered name that loses its slot is still in the folder: pin its
   remembered-name slot for this poll, or the slot would be reused as if the files were gone and the name counted again. */
static void pin_if_remembered(mcpprobe_core *c, const mcpprobe_scan_ent *e)
{
	int k = (e->kind == MCPPROBE_NAME_REQ || e->kind == MCPPROBE_NAME_GO) ? rem_index(c, e->session, e->seq) : -1;
	if (k >= 0) {
		c->rem_pin[k] = 1;
	}
}

/* A scan slot that may be given up when the table is full: a .tmp, an answer of another session, or a request of another
   session that was already handled. Never the current session's names, never a pending request. */
static int evictable(const mcpprobe_core *c, const mcpprobe_scan_ent *e)
{
	if (e->kind == MCPPROBE_NAME_TMP) {
		return 1;
	}
	if (c->cur_session != 0u && e->session == c->cur_session) {
		return 0;
	}
	return e->kind == MCPPROBE_NAME_RSP || is_remembered(c, e->session, e->seq);
}

static int scan_cb(const char *name, void *ctx)
{
	mcpprobe_core *c = (mcpprobe_core *)ctx;
	mcpprobe_name n;
	int kind;
	if (MP_LD(&c->busy) != 0u || mcpprobe_i_halted(c)) {
		c->scan_cut = 1; /* stop reading batches the moment the app saves / the probe halts (M3) */
		return 1;
	}
	if (name[0] == '.' && (name[1] == '\0' || (name[1] == '.' && name[2] == '\0'))) {
		return 0;
	}
	kind = mcpprobe_name_parse(name, &n);
	if (kind == MCPPROBE_NAME_BOOT || kind == MCPPROBE_NAME_SCR || kind == MCPPROBE_NAME_REC || kind == MCPPROBE_NAME_MIC || kind == MCPPROBE_NAME_CAM) {
		return 0; /* a script, a recording or a feed's file is the probe's own file, never a request: not listed, not foreign */
	}
	if (kind == MCPPROBE_NAME_FOREIGN && mcpprobe_snd_name_parse(name, NULL, NULL, NULL, NULL)) {
		return 0; /* ABI 1.4: a sound chunk (snd-<s>-<q>-<n>.bin or .tmp) is the probe's own file too */
	}
	if (kind == MCPPROBE_NAME_FOREIGN) {
		c->scan_foreign++;
		return 0;
	}
	{
		mcpprobe_scan_ent *slot;
		if (c->scan_n < MCPPROBE_SCAN_MAX) {
			slot = &c->scan[c->scan_n++];
		} else {
			/* Full. A name that could be the live server's request must find a slot (m13): the current session's names
			   (any non-current slot will do, as before) and a not yet handled request of another session, which may be
			   a hello (only .tmp, answers and handled names of other sessions give way). Junk of a dead session can
			   never hide the live server. */
			uint32_t i;
			int cur_name = c->cur_session != 0u && n.session == c->cur_session;
			int maybe_hello = (kind == MCPPROBE_NAME_REQ || kind == MCPPROBE_NAME_GO) && !cur_name &&
			                  !is_remembered(c, n.session, n.seq);
			slot = NULL;
			if (cur_name || maybe_hello) {
				for (i = 0; i < c->scan_n && slot == NULL; i++) {
					if (evictable(c, &c->scan[i])) {
						slot = &c->scan[i];
					}
				}
			}
			if (slot == NULL && cur_name) {
				for (i = 0; i < c->scan_n && slot == NULL; i++) {
					if (c->scan[i].session != c->cur_session) {
						slot = &c->scan[i];
					}
				}
			}
			if (slot == NULL) {
				c->scan_over = 1;
				return 0;
			}
			pin_if_remembered(c, slot);
		}
		slot->kind = (uint8_t)kind;
		slot->done = 0;
		slot->deleted = 0;
		slot->flags = 0;
		slot->session = n.session;
		slot->seq = n.seq;
		slot->exp = n.exp;
		slot->crc = n.crc;
	}
	return 0;
}

static void classify(mcpprobe_core *c)
{
	uint32_t i, j;
	for (i = 0; i < c->scan_n; i++) {
		mcpprobe_scan_ent *e = &c->scan[i];
		if (e->kind != MCPPROBE_NAME_REQ && e->kind != MCPPROBE_NAME_GO) {
			continue;
		}
		for (j = 0; j < c->scan_n; j++) {
			const mcpprobe_scan_ent *o = &c->scan[j];
			if (o->session != e->session || o->seq != e->seq) {
				continue;
			}
			if ((e->kind == MCPPROBE_NAME_REQ && o->kind == MCPPROBE_NAME_GO) ||
			    (e->kind == MCPPROBE_NAME_GO && o->kind == MCPPROBE_NAME_REQ)) {
				e->flags |= MCPPROBE_SF_PAIR;
			}
			if (o->kind == MCPPROBE_NAME_RSP) {
				e->flags |= MCPPROBE_SF_ANSWERED;
			}
		}
	}
}

/* ---------------------------------------------------------------- clean-up (3.2) */

/* Stray .tmp files (only the app creates them): at most `max` per call. Returns 0 if one was skipped (busy). */
static int sweep_tmps(mcpprobe_core *c, int max)
{
	uint32_t i;
	int dels = 0;
	char path[MCPPROBE_PATH_MAX];
	for (i = 0; i < c->scan_n && dels < max; i++) {
		mcpprobe_scan_ent *e = &c->scan[i];
		if (e->kind != MCPPROBE_NAME_TMP || e->deleted) {
			continue;
		}
		if (ent_path(c, e, path, sizeof path) < 0) {
			e->deleted = 1;
			continue;
		}
		if (mcpprobe_i_fs_delete(c, path) == MCPPROBE_FS_SKIPPED) {
			return 0;
		}
		e->deleted = 1;
		dels++;
	}
	return 1;
}

/* May the clean-up delete an entry of another session? Only when the live server cannot still be using it (B1):
   - nothing at all until the current session has had a NON-hello request accepted since it became current: only that
     proves its server wrote after the switch, and with one server at a time every other session's server is then dead.
     (After a stale-hello switch to a dead session D, D never gets one, so the live server L's files stay until L's own
     hello and next request bring it back.)
   - then only answers and names already handled (answered, listed with an answer, or remembered).
   - an unanswered, unremembered req- or go- of another session is NEVER deleted, paired or not: it may be a put in
     progress, a hello the app still has to answer (3.2), or the handover of a new server. */
static int other_deletable(const mcpprobe_core *c, const mcpprobe_scan_ent *e)
{
	if (!c->nonhello_acc) {
		return 0;
	}
	if (e->kind == MCPPROBE_NAME_RSP) {
		return 1;
	}
	return (e->flags & MCPPROBE_SF_ANSWERED) != 0u || is_remembered(c, e->session, e->seq);
}

/* After accepting (s, q): delete req-, go- and rsp- of (s, q'') for q'' < q - 1 (the newest two answers stay), and the
   answered files of other sessions once other_deletable allows it. At most MCPPROBE_CLEAN_MAX per call. */
static void cleanup(mcpprobe_core *c)
{
	uint32_t i, s = c->cur.session, q = c->cur.seq;
	int dels = 0;
	char path[MCPPROBE_PATH_MAX];
	for (i = 0; i < c->scan_n && dels < MCPPROBE_CLEAN_MAX; i++) {
		mcpprobe_scan_ent *e = &c->scan[i];
		int del;
		if (e->deleted || e->kind == MCPPROBE_NAME_TMP) {
			continue;
		}
		if (e->session == s) {
			del = q >= 2u && e->seq < q - 1u;
		} else {
			del = other_deletable(c, e);
		}
		if (!del) {
			continue;
		}
		if (ent_path(c, e, path, sizeof path) < 0) {
			e->deleted = 1;
			continue;
		}
		if (mcpprobe_i_fs_delete(c, path) == MCPPROBE_FS_SKIPPED) {
			return;
		}
		e->deleted = 1;
		dels++;
	}
}

/* ---------------------------------------------------------------- the answer file (3.3) */

static void abort_handle(mcpprobe_core *c)
{
	if (c->wh_open) {
		if (mcpprobe_i_fs_close(c, c->wh) != MCPPROBE_FS_SKIPPED) {
			c->wh_open = 0; /* a skipped close stays open and is retried by the next tick */
		}
	}
}

static int ck_to_ans(int ck)
{
	return ck == CK_EXPIRED ? ANS_EXPIRED : ANS_ABORT;
}

/* Write rsp-<s>-<q>.tmp in chunks, close, rename to .bin. Each step is preceded by its own check (a test hook point
   sits right after it). A skipped FS call ends the answer (the request is not retried). */
static int answer(mcpprobe_core *c, uint32_t result, const uint8_t *payload, uint32_t plen)
{
	char tmp[MCPPROBE_PATH_MAX], bin[MCPPROBE_PATH_MAX];
	uint8_t head[MCPPROBE_RESP_HDR_BYTES];
	mcpprobe_resp_hdr rh;
	uint32_t done = 0, n;
	int ck, rc, h = -1;

	if (seq_path(c, MCPPROBE_NAME_TMP, c->cur.session, c->cur.seq, tmp, sizeof tmp) < 0 ||
	    seq_path(c, MCPPROBE_NAME_RSP, c->cur.session, c->cur.seq, bin, sizeof bin) < 0) {
		return ANS_FSERR;
	}
	if (!sweep_tmps(c, 4)) { /* before each answer */
		return ANS_SKIPPED;
	}
	rh.version = 1;
	rh.cmd = c->cur.cmd;
	rh.result = (uint16_t)result;
	rh.nonce = c->hdr->boot_nonce;
	rh.session = c->cur.session;
	rh.seq = c->cur.seq;
	rh.payload_bytes = plen;
	rh.payload_crc = mcpprobe_crc32(0, payload, plen);

	ck = check(c, c->cur.exp, NULL);
	if (ck != CK_OK) {
		return ck_to_ans(ck);
	}
	PT(c, MCPPROBE_PT_OPEN);
	rc = mcpprobe_i_fs_open_w(c, tmp, &h);
	if (rc == MCPPROBE_FS_SKIPPED) {
		return ANS_SKIPPED;
	}
	if (rc != MCPPROBE_FS_OK) {
		return ANS_FSERR;
	}
	c->wh = h;
	c->wh_open = 1;

	ck = check(c, c->cur.exp, NULL);
	if (ck != CK_OK) {
		abort_handle(c);
		return ck_to_ans(ck);
	}
	PT(c, MCPPROBE_PT_HEADER);
	rh.app_ms = mcpprobe_core_now_ms(c); /* after the listing that showed the marker, before the rename */
	mcpprobe_resp_hdr_put(head, &rh);
	rc = mcpprobe_i_fs_write(c, h, 0, head, sizeof head);
	if (rc != MCPPROBE_FS_OK) {
		abort_handle(c);
		return rc == MCPPROBE_FS_SKIPPED ? ANS_SKIPPED : ANS_FSERR;
	}
	while (done < plen) {
		n = plen - done;
		if (n > c->p.chunk_bytes) {
			n = c->p.chunk_bytes;
		}
		ck = check(c, c->cur.exp, NULL);
		if (ck != CK_OK) {
			abort_handle(c);
			return ck_to_ans(ck);
		}
		PT(c, MCPPROBE_PT_CHUNK);
		rc = mcpprobe_i_fs_write(c, h, MCPPROBE_RESP_HDR_BYTES + done, payload + done, n);
		if (rc != MCPPROBE_FS_OK) {
			abort_handle(c);
			return rc == MCPPROBE_FS_SKIPPED ? ANS_SKIPPED : ANS_FSERR;
		}
		done += n;
	}
	rc = mcpprobe_i_fs_close(c, h);
	if (rc == MCPPROBE_FS_SKIPPED) {
		return ANS_SKIPPED; /* still open: the next tick closes it */
	}
	c->wh_open = 0;
	if (rc != MCPPROBE_FS_OK) {
		return ANS_FSERR;
	}
	ck = check(c, c->cur.exp, NULL);
	if (ck != CK_OK) {
		return ck_to_ans(ck);
	}
	PT(c, MCPPROBE_PT_RENAME);
	rc = mcpprobe_i_fs_rename(c, tmp, bin);
	if (rc == MCPPROBE_FS_SKIPPED) {
		return ANS_SKIPPED;
	}
	if (rc != MCPPROBE_FS_OK) {
		return ANS_FSERR;
	}
	MP_ST(&c->hdr->req_result, result);
	return ANS_OK;
}

/* ---------------------------------------------------------------- the commands */

static void cmd_hello(mcpprobe_core *c)
{
	int st;
	mcpprobe_i_publish(c);
	memcpy(c->p.staging, c->pub, MCPPROBE_PUB_BYTES);
	st = answer(c, MCPPROBE_RES_OK, c->p.staging, MCPPROBE_PUB_BYTES);
	if (st == ANS_OK) {
		c->cur_session = c->cur.session; /* a session changes only through a hello */
		c->last_acc_seq = c->cur.seq;
		c->wake_pending = 0;
		c->nonhello_acc = 0; /* the other sessions' files wait for this session's next non-hello request (B1) */
		cleanup(c);
	} else {
		account(c, st);
	}
}

static void cmd_state(mcpprobe_core *c)
{
	mcpprobe_ring_win w;
	uint8_t *st_ = c->p.staging;
	uint32_t n;
	int st;
	mcpprobe_v2_mem_ask(c); /* a state request is what asks for the regions: read before the answer is made */
	mcpprobe_i_publish(c);
	memcpy(st_, c->pub, MCPPROBE_PUB_BYTES);
	n = mcpprobe_ring_snapshot(c->ring, st_ + MCPPROBE_PUB_BYTES + MCPPROBE_STATE_EXTRA_BYTES, &w, NULL, NULL);
	mcpprobe_put_u32(st_ + MCPPROBE_PUB_BYTES + 0, w.from);
	mcpprobe_put_u32(st_ + MCPPROBE_PUB_BYTES + 4, w.to);
	mcpprobe_put_u32(st_ + MCPPROBE_PUB_BYTES + 8, w.lines);
	mcpprobe_put_u32(st_ + MCPPROBE_PUB_BYTES + 12, w.dropped);
	st = answer(c, MCPPROBE_RES_OK, st_, MCPPROBE_PUB_BYTES + MCPPROBE_STATE_EXTRA_BYTES + n);
	if (st == ANS_OK) {
		cleanup(c);
	} else {
		account(c, st);
	}
}

static void cmd_reset(mcpprobe_core *c)
{
	uint8_t pl[4];
	uint32_t t, next;
	int ck, st;
	ck = check(c, c->cur.exp, &t);
	if (ck != CK_OK) {
		account(c, ck_to_ans(ck));
		return;
	}
	next = MP_LD(&c->ctr->max_epoch) + 1u;
	mcpprobe_put_u32(pl, next);
	st = answer(c, MCPPROBE_RES_OK, pl, sizeof pl);
	if (st == ANS_OK) {
		/* right after the rename, no FS call between. Late execution is harmless: it touches only the probe's own
		   frame_us_max and always bumps max_epoch, which every counters result reports. */
		PT(c, MCPPROBE_PT_RESET_APPLY);
		MP_ST(&c->ctr->frame_us_max, 0u);
		MP_ADD(&c->ctr->max_epoch, 1u);
		mcpprobe_v2_reset(c);
		cleanup(c);
	} else {
		account(c, st);
	}
}

/* ABI 1.1: cmd 5 idle. arg 1 starts the idle counting (idle_ticks zeroed, idle_since_ticks = ticks since probe start), arg 0
   stops it; the answer is OK {u32 arg, u32 idle threads alive} (the second word is 0 when MCPPROBE_IDLE is 0 or no thread could
   be made). Applied right after the rename, like reset: late execution only moves the idle window. */
static void cmd_idle(mcpprobe_core *c, const mcpprobe_req *rq)
{
	uint8_t pl[8];
	uint32_t t;
	int ck, st;
	ck = check(c, c->cur.exp, &t);
	if (ck != CK_OK) {
		account(c, ck_to_ans(ck));
		return;
	}
	mcpprobe_put_u32(pl, rq->arg);
	mcpprobe_put_u32(pl + 4, MP_LD(&c->v2.idle_threads));
	st = answer(c, MCPPROBE_RES_OK, pl, sizeof pl);
	if (st == ANS_OK) {
		if (rq->arg != 0u) {
			mcpprobe_v2_idle_begin(c, mcpprobe_i_ticks(c));
		} else {
			mcpprobe_v2_idle_end(c, mcpprobe_i_ticks(c));
		}
		cleanup(c);
	} else {
		account(c, st);
	}
}

/* ABI 1.2 answers of cmds 6 to 9: OK {u32 status (MCPPROBE_OVR_*), u32 value}. The change is applied right after the rename,
   like reset: a late application only moves where in the app's run it starts. */
static void ovr_answer(mcpprobe_core *c, uint32_t status, uint32_t value, int *st)
{
	uint8_t pl[8];
	mcpprobe_put_u32(pl, status);
	mcpprobe_put_u32(pl + 4, value);
	*st = answer(c, MCPPROBE_RES_OK, pl, sizeof pl);
}

static uint32_t feeds_in_force(mcpprobe_core *c)
{
	return (c->p.feed != NULL ? mcpprobe_feed_mask(c->p.feed) : 0u) | (c->p.cam != NULL ? mcpprobe_cam_mask(c->p.cam) : 0u);
}

/* the overrides in force, the senses' two bits and the feeds' included (all zero in a build without them) */
static uint32_t ovr_in_force(mcpprobe_core *c)
{
	return mcpprobe_ovr_mask(&c->ovr) | (c->p.sense != NULL ? mcpprobe_sense_mask(c->p.sense, mcpprobe_core_now_ms(c)) : 0u) |
	       feeds_in_force(c);
}

static void cmd_override(mcpprobe_core *c, const mcpprobe_req *rq)
{
	mcpprobe_ovr_vals v;
	uint32_t t, status;
	int ck, st;
	ck = check(c, c->cur.exp, &t);
	if (ck != CK_OK) {
		account(c, ck_to_ans(ck));
		return;
	}
	if (rq->cmd == MCPPROBE_CMD_OVERRIDE) {
		status = (uint32_t)mcpprobe_ovr_fields_parse(rq->fields, &v);
		ovr_answer(c, status, status == 0u ? (ovr_in_force(c) | v.mask) : ovr_in_force(c), &st);
		if (st == ANS_OK) {
			if (status == 0u) {
				mcpprobe_ovr_apply(&c->ovr, &v);
			}
			cleanup(c);
		} else {
			account(c, st);
		}
		return;
	}
	ovr_answer(c, 0u, ovr_in_force(c), &st); /* override_clear: the value is the mask that was active */
	if (st == ANS_OK) {
		(void)mcpprobe_ovr_clear(&c->ovr);
		if (c->p.sense != NULL) {
			mcpprobe_sense_clear(c->p.sense);
		}
		if (c->p.feed != NULL) {
			mcpprobe_feed_clear(c->p.feed);
		}
		if (c->p.cam != NULL) {
			mcpprobe_feed_clear(&c->p.cam->f);
		}
		cleanup(c);
	} else {
		account(c, st);
	}
}

/* ABI 1.5, cmd 14: the answer says the mask that will be in force; the change is applied after the rename, like cmd 6. */
static void cmd_sense(mcpprobe_core *c, const mcpprobe_req *rq)
{
	mcpprobe_sense *s = c->p.sense;
	uint32_t t, status, value;
	int ck, st;
	ck = check(c, c->cur.exp, &t);
	if (ck != CK_OK) {
		account(c, ck_to_ans(ck));
		return;
	}
	status = s == NULL || mcpprobe_sense_refused(s, rq->arg) ? (uint32_t)MCPPROBE_OVR_E_UNSUPPORTED : (uint32_t)MCPPROBE_OVR_OK;
	value = status == 0u ? mcpprobe_ovr_mask(&c->ovr) | feeds_in_force(c) |
	                       mcpprobe_sense_mask_after(s, rq->arg, mcpprobe_core_now_ms(c)) : ovr_in_force(c);
	ovr_answer(c, status, value, &st);
	if (st == ANS_OK) {
		if (status == 0u) {
			mcpprobe_sense_apply(s, rq->arg, mcpprobe_core_now_ms(c));
		}
		cleanup(c);
	} else {
		account(c, st);
	}
}

/* ABI 1.6, cmd 15 (kind 2 since 1.7): the feed's file is carried like a script. Loaded unarmed, checked, armed once the answer is renamed.
   The value is the file's size when OK, the largest size the buffer takes when RANGE, else 0. */
static void cmd_feed(mcpprobe_core *c, const mcpprobe_req *rq)
{
	char path[MCPPROBE_PATH_MAX];
	uint32_t t, got = 0, status = MCPPROBE_OVR_OK, value = 0;
	uint32_t kind = rq->arg >> MCPPROBE_FEED_KIND_SHIFT, size = rq->arg & MCPPROBE_FEED_SIZE_MASK;
	int ck, st, rc;
	mcpprobe_feed *f = kind == MCPPROBE_FEED_MIC ? c->p.feed :
	                   kind == MCPPROBE_FEED_CAM && c->p.cam != NULL ? &c->p.cam->f : NULL;
	path[0] = '\0';
	ck = check(c, c->cur.exp, &t);
	if (ck != CK_OK) {
		account(c, ck_to_ans(ck));
		return;
	}
	if (f == NULL || f->buf == NULL) {
		status = MCPPROBE_OVR_E_UNSUPPORTED;
	} else if (size > mcpprobe_feed_cap(f)) {
		status = MCPPROBE_OVR_E_RANGE;
		value = mcpprobe_feed_cap(f);
	} else if (seq_path(c, kind == MCPPROBE_FEED_CAM ? MCPPROBE_NAME_CAM : MCPPROBE_NAME_MIC, c->cur.session, c->cur.seq, path,
	                    sizeof path) < 0) {
		status = MCPPROBE_OVR_E_READ;
	} else if (!mcpprobe_feed_load_begin(f)) {
		status = MCPPROBE_OVR_E_BUSY;
		mcpprobe_feed_load_end(f, 0u);
	} else {
		rc = mcpprobe_i_fs_read(c, path, f->buf, f->buf_bytes, &got);
		if (rc == MCPPROBE_FS_SKIPPED) {
			mcpprobe_feed_load_end(f, 0u);
			account(c, ANS_SKIPPED);
			return;
		}
		status = rc != MCPPROBE_FS_OK ? (uint32_t)MCPPROBE_OVR_E_READ : (uint32_t)mcpprobe_feed_check(f->buf, got, size, kind);
		value = status == MCPPROBE_OVR_OK ? size : 0u;
		mcpprobe_feed_load_end(f, status == MCPPROBE_OVR_OK ? got : 0u);
	}
	ovr_answer(c, status, value, &st);
	if (st == ANS_OK) {
		if (status == MCPPROBE_OVR_OK) {
			(void)mcpprobe_feed_arm(f); /* right after the rename */
		}
		if (path[0] != '\0') {
			(void)mcpprobe_i_fs_delete(c, path);
		}
		cleanup(c);
	} else {
		if (status == MCPPROBE_OVR_OK) {
			mcpprobe_feed_load_end(f, 0u); /* nobody was told of it: the file is dropped */
		}
		account(c, st);
	}
}

static void cmd_script(mcpprobe_core *c, const mcpprobe_req *rq)
{
	char path[MCPPROBE_PATH_MAX];
	uint32_t t, got = 0, status = MCPPROBE_OVR_OK;
	int ck, st, rc;
	mcpprobe_ovr *o = &c->ovr;
	path[0] = '\0';
	ck = check(c, c->cur.exp, &t);
	if (ck != CK_OK) {
		account(c, ck_to_ans(ck));
		return;
	}
	if (o->script == NULL) {
		status = MCPPROBE_OVR_E_UNSUPPORTED;
	} else if (rq->arg > o->script_cap) {
		status = MCPPROBE_OVR_E_RANGE;
	} else if (seq_path(c, MCPPROBE_NAME_SCR, c->cur.session, c->cur.seq, path, sizeof path) < 0) {
		status = MCPPROBE_OVR_E_READ;
	} else {
		/* one read of the whole file, one byte more than it may hold so that a long file is seen as long; the buffer is
		   unarmed while it is overwritten, and stays unarmed unless the script checks out */
		mcpprobe_ovr_script_load_begin(o);
		rc = mcpprobe_i_fs_read(c, path, o->script, MCPPROBE_SCR_HDR_V2_BYTES + MCPPROBE_SCR_FRAME_BYTES * o->script_cap + 1u, &got);
		if (rc == MCPPROBE_FS_SKIPPED) {
			mcpprobe_ovr_script_load_end(o, 0u);
			account(c, ANS_SKIPPED);
			return;
		}
		status = rc != MCPPROBE_FS_OK ? (uint32_t)MCPPROBE_OVR_E_READ : (uint32_t)mcpprobe_ovr_script_check(o->script, got, rq->arg);
		mcpprobe_ovr_script_load_end(o, status == MCPPROBE_OVR_OK ? rq->arg : 0u);
	}
	ovr_answer(c, status, status == MCPPROBE_OVR_OK ? rq->arg : (status == MCPPROBE_OVR_E_RANGE ? o->script_cap : 0u), &st);
	if (st == ANS_OK) {
		if (status == MCPPROBE_OVR_OK) {
			(void)mcpprobe_ovr_script_arm(o); /* right after the rename: the next hidScanInput plays frame 0 */
		}
		if (path[0] != '\0' && o->script != NULL) {
			(void)mcpprobe_i_fs_delete(c, path); /* the script has served; a skipped delete leaves it for the server */
		}
		cleanup(c);
	} else {
		account(c, st);
	}
}

static void cmd_record(mcpprobe_core *c, const mcpprobe_req *rq)
{
	uint32_t t, status;
	int ck, st;
	mcpprobe_ovr *o = &c->ovr;
	ck = check(c, c->cur.exp, &t);
	if (ck != CK_OK) {
		account(c, ck_to_ans(ck));
		return;
	}
	/* the buffer is claimed after the rename; the answer says what will be taken (the frames asked for, or why not) */
	if (o->rec == NULL) {
		status = MCPPROBE_OVR_E_UNSUPPORTED;
	} else if (rq->arg > o->rec_cap) {
		status = MCPPROBE_OVR_E_RANGE;
	} else if (MP_LD(&o->rec_on) == 1u || MP_LD(&o->rec_done) == 1u) {
		status = MCPPROBE_OVR_E_BUSY;
	} else {
		status = MCPPROBE_OVR_OK;
	}
	ovr_answer(c, status, status == MCPPROBE_OVR_OK ? rq->arg : o->rec_cap, &st);
	if (st == ANS_OK) {
		if (status == MCPPROBE_OVR_OK) {
			(void)mcpprobe_ovr_rec_start(o, c->cur.session, c->cur.seq, rq->arg);
		}
		cleanup(c);
	} else {
		account(c, st);
	}
}

/* ABI 1.4: cmd 13 sound. The answer says what will happen; the request goes to the drain only after the answer file is renamed. */
static void cmd_sound(mcpprobe_core *c, const mcpprobe_req *rq)
{
	uint32_t t;
	uint8_t pl[MCPPROBE_SND_ANSWER_BYTES];
	mcpprobe_snd_answer a;
	uint64_t tick;
	int ck, st;
	ck = check(c, c->cur.exp, &t);
	if (ck != CK_OK) {
		account(c, ck_to_ans(ck));
		return;
	}
	tick = mcpprobe_i_ticks(c);
	mcpprobe_snd_plan(&c->snd, rq->arg, tick, &a);
	mcpprobe_snd_answer_pack(pl, &a);
	st = answer(c, MCPPROBE_RES_OK, pl, sizeof pl);
	if (st == ANS_OK) {
		if (a.status == MCPPROBE_SND_ST_STARTED || a.status == MCPPROBE_SND_ST_REPLACED || (a.status == MCPPROBE_SND_ST_STOPPED && (rq->arg & 0xFFFFu) == 0u)) {
			mcpprobe_snd_submit(&c->snd, c->cur.session, c->cur.seq, rq->arg, tick);
		}
		cleanup(c);
	} else {
		account(c, st);
	}
}

/* ---------------------------------------------------------------- ABI 1.3: the dumps (cmds 10, 11) and the screen slots (cmd 12) */

/* The answer of a dump: rsp-<s>-<q>.bin, payload = the 64-byte dump header, then the entries oldest first. The head is read
   (h0) before the copy and again (h1) after it, so the header is written last, at offset 32; the response header (offset 0) after
   that, since its payload CRC covers both (the entries' CRC-32 is combined with the header's). Written like answer(): a tmp
   file, a check before every step, the rename last. `ring_ok` says whether this build has the ring (cap 0 in the header if
   not: an empty dump is still an answer). */
static int answer_dump(mcpprobe_core *c, int touches, uint32_t want, int *was_frozen)
{
	mcpprobe_fring *f = &c->fr;
	char tmp[MCPPROBE_PATH_MAX], bin[MCPPROBE_PATH_MAX];
	uint8_t head[MCPPROBE_RESP_HDR_BYTES], dh[MCPPROBE_DUMP_HDR_BYTES];
	mcpprobe_resp_hdr rh;
	const uint8_t *base = touches ? (const uint8_t *)f->tr : (const uint8_t *)f->fr;
	uint32_t eb = touches ? MCPPROBE_TR_ENTRY_BYTES : MCPPROBE_FR_ENTRY_BYTES;
	uint32_t cap = touches ? f->tr_cap : f->fr_cap;
	uint32_t h0 = 0, h1 = 0, n = 0, first, done = 0, per, ecrc = 0, k;
	const mcpprobe_counters_v2 *v = &c->ctr->v2;
	int ck, rc, h = -1;

	if (seq_path(c, MCPPROBE_NAME_TMP, c->cur.session, c->cur.seq, tmp, sizeof tmp) < 0 ||
	    seq_path(c, MCPPROBE_NAME_RSP, c->cur.session, c->cur.seq, bin, sizeof bin) < 0) {
		return ANS_FSERR;
	}
	if (!sweep_tmps(c, 4)) {
		return ANS_SKIPPED;
	}
	*was_frozen = MP_LD(&f->frozen) == 1u; /* before the head: a freeze that starts during the copy is not in this dump */
	if (cap != 0u) {
		h0 = MP_LD_ACQ(touches ? &f->tr_total : &f->fr_total); /* the snapshot of the head */
		n = want == 0u || want > cap ? cap : want;
		if (n > h0) {
			n = h0;
		}
	}
	first = h0 - n;
	per = c->p.chunk_bytes < c->p.staging_bytes ? c->p.chunk_bytes : c->p.staging_bytes;
	per = (per / eb) * eb;
	if (per == 0u) {
		return ANS_FSERR;
	}
	ck = check(c, c->cur.exp, NULL);
	if (ck != CK_OK) {
		return ck_to_ans(ck);
	}
	PT(c, MCPPROBE_PT_OPEN);
	rc = mcpprobe_i_fs_open_w(c, tmp, &h);
	if (rc == MCPPROBE_FS_SKIPPED) {
		return ANS_SKIPPED;
	}
	if (rc != MCPPROBE_FS_OK) {
		return ANS_FSERR;
	}
	c->wh = h;
	c->wh_open = 1;
	while (done < n) { /* the entries, at 32 + 64 + done x eb: the two headers are filled in below */
		uint32_t m = n - done, i;
		if (m * eb > per) {
			m = per / eb;
		}
		for (i = 0; i < m; i++) {
			memcpy(c->p.staging + (size_t)i * eb, base + (size_t)((first + done + i) & (cap - 1u)) * eb, eb);
		}
		__atomic_thread_fence(__ATOMIC_ACQUIRE);
		ecrc = mcpprobe_crc32(ecrc, c->p.staging, m * eb);
		ck = check(c, c->cur.exp, NULL);
		if (ck != CK_OK) {
			abort_handle(c);
			return ck_to_ans(ck);
		}
		PT(c, MCPPROBE_PT_CHUNK);
		rc = mcpprobe_i_fs_write(c, h, MCPPROBE_RESP_HDR_BYTES + MCPPROBE_DUMP_HDR_BYTES + done * eb, c->p.staging, m * eb);
		if (rc != MCPPROBE_FS_OK) {
			abort_handle(c);
			return rc == MCPPROBE_FS_SKIPPED ? ANS_SKIPPED : ANS_FSERR;
		}
		done += m;
	}
	if (cap != 0u) {
		h1 = MP_LD_ACQ(touches ? &f->tr_total : &f->fr_total); /* the head again, after the copy */
	}
	memset(dh, 0, sizeof dh);
	memcpy(dh, touches ? "MCDT" : "MCDF", 4);
	mcpprobe_put_u32(dh + 4, MCPPROBE_DUMP_VERSION);
	mcpprobe_put_u32(dh + 8, eb);
	mcpprobe_put_u32(dh + 12, n);
	mcpprobe_put_u32(dh + 16, h0);
	mcpprobe_put_u32(dh + 20, h1);
	mcpprobe_put_u32(dh + 24, cap);
	mcpprobe_put_u32(dh + 28, ecrc);
	mcpprobe_put_u32(dh + 32, MP_LD(&v->hash_flags));
	mcpprobe_put_u32(dh + 36, MP_LD(&v->hash_ticks_max));
	for (k = 0; k < 8; k++) {
		dh[40 + k] = (uint8_t)(__atomic_load_n(&v->hash_ticks_sum, __ATOMIC_RELAXED) >> (8 * k));
		dh[56 + k] = (uint8_t)(c->ovr.first_tick >> (8 * k));
	}
	mcpprobe_put_u32(dh + 48, MP_LD(&v->hash_frames));
	mcpprobe_put_u32(dh + 52, c->p.tick_hz);
	rh.version = 1;
	rh.cmd = c->cur.cmd;
	rh.result = MCPPROBE_RES_OK;
	rh.nonce = c->hdr->boot_nonce;
	rh.session = c->cur.session;
	rh.seq = c->cur.seq;
	rh.payload_bytes = MCPPROBE_DUMP_HDR_BYTES + n * eb;
	rh.payload_crc = mcpprobe_crc32_combine(mcpprobe_crc32(0, dh, sizeof dh), ecrc, (uint64_t)n * eb);
	ck = check(c, c->cur.exp, NULL);
	if (ck != CK_OK) {
		abort_handle(c);
		return ck_to_ans(ck);
	}
	PT(c, MCPPROBE_PT_CHUNK); /* the dump header sits after the response header: a write at an offset above 0 */
	rc = mcpprobe_i_fs_write(c, h, MCPPROBE_RESP_HDR_BYTES, dh, sizeof dh);
	if (rc != MCPPROBE_FS_OK) {
		abort_handle(c);
		return rc == MCPPROBE_FS_SKIPPED ? ANS_SKIPPED : ANS_FSERR;
	}
	ck = check(c, c->cur.exp, NULL);
	if (ck != CK_OK) {
		abort_handle(c);
		return ck_to_ans(ck);
	}
	PT(c, MCPPROBE_PT_HEADER); /* the response header last: only now are the payload's length and CRC known */
	rh.app_ms = mcpprobe_core_now_ms(c);
	mcpprobe_resp_hdr_put(head, &rh);
	rc = mcpprobe_i_fs_write(c, h, 0, head, sizeof head);
	if (rc != MCPPROBE_FS_OK) {
		abort_handle(c);
		return rc == MCPPROBE_FS_SKIPPED ? ANS_SKIPPED : ANS_FSERR;
	}
	rc = mcpprobe_i_fs_close(c, h);
	if (rc == MCPPROBE_FS_SKIPPED) {
		return ANS_SKIPPED;
	}
	c->wh_open = 0;
	if (rc != MCPPROBE_FS_OK) {
		return ANS_FSERR;
	}
	ck = check(c, c->cur.exp, NULL);
	if (ck != CK_OK) {
		return ck_to_ans(ck);
	}
	PT(c, MCPPROBE_PT_RENAME);
	rc = mcpprobe_i_fs_rename(c, tmp, bin);
	if (rc == MCPPROBE_FS_SKIPPED) {
		return ANS_SKIPPED;
	}
	if (rc != MCPPROBE_FS_OK) {
		return ANS_FSERR;
	}
	MP_ST(&c->hdr->req_result, MCPPROBE_RES_OK);
	return ANS_OK;
}

static void cmd_dump(mcpprobe_core *c, const mcpprobe_req *rq)
{
	uint32_t t;
	int ck, st, was_frozen = 0, touches = rq->cmd == MCPPROBE_CMD_DUMP_TOUCHES;
	ck = check(c, c->cur.exp, &t);
	if (ck != CK_OK) {
		account(c, ck_to_ans(ck));
		return;
	}
	st = answer_dump(c, touches, rq->arg, &was_frozen);
	if (st == ANS_OK) {
		if (!touches && was_frozen && MP_LD(&c->fr.frozen) == 1u) { /* N5: the dump read the ring already frozen; the freeze ends with it */
			MP_ST(&c->fr.frozen, 0u);
			MP_AND(&c->ctr->v2.hash_flags, ~MCPPROBE_HF_FROZEN);
		}
		cleanup(c);
	} else {
		account(c, st);
	}
}

/* cmd 12: arg 1 the screen slots on, 0 off. Answer OK {u32 status, u32 hash_flags after}; applied right after the rename */
static void cmd_hash_screens(mcpprobe_core *c, const mcpprobe_req *rq)
{
	uint32_t t, status;
	int ck, st;
	ck = check(c, c->cur.exp, &t);
	if (ck != CK_OK) {
		account(c, ck_to_ans(ck));
		return;
	}
	status = c->fr.fr_cap == 0u ? (uint32_t)MCPPROBE_OVR_E_UNSUPPORTED : (uint32_t)MCPPROBE_OVR_OK;
	ovr_answer(c, status, status == 0u ? (MP_LD(&c->ctr->v2.hash_flags) & ~MCPPROBE_HF_SCREENS) | (rq->arg != 0u ? MCPPROBE_HF_SCREENS : 0u) : 0u, &st);
	if (st == ANS_OK) {
		mcpprobe_core_hash_screens(c, rq->arg != 0u ? 1 : 0);
		cleanup(c);
	} else {
		account(c, st);
	}
}

/* The recording's file, written by the probe thread (the app thread only fills the buffer): rec-<s>-<q>.bin gets a zero
   header, the frames, then the real header, so a reader that sees the magic has the whole file. A skipped FS call is retried
   by the next tick; any other failure gives the recording up (the header then never appears: the server reads that as
   "not ready" until it gives up). */
void mcpprobe_i_ovr_publish(mcpprobe_core *c)
{
	mcpprobe_ovr *o = &c->ovr;
	mcpprobe_counters_v2 *v;
	uint32_t state, done, mask;
	if (!c->ok || c->ctr == NULL) {
		return;
	}
	v = &c->ctr->v2;
	done = MP_LD_ACQ(&o->rec_done) & 3u;
	state = (MP_LD(&o->nframes) > 0u ? 1u : 0u) | (mcpprobe_ovr_script_playing(o) ? 2u : 0u) | (MP_LD(&o->finished) == 1u ? 4u : 0u) |
	        (MP_LD(&o->rec_on) == 1u ? 8u : 0u) | (done << 4);
	if (c->p.sense != NULL && mcpprobe_sense_sleep_held(c->p.sense, mcpprobe_core_now_ms(c))) {
		state |= MCPPROBE_OVR_ST_LID_SLEEP;
	}
	mask = ovr_in_force(c);
	if (state == 0u && mask == 0u && (MP_LD(&v->v2_present) & MCPPROBE_V2_G_OVR) == 0u) {
		return; /* nothing was ever set: the group stays absent, as in a 1.1 mailbox (and the frozen golden) */
	}
	MP_ST(&v->ovr_mask, mask);
	MP_ST(&v->ovr_state, state);
	MP_ST(&v->ovr_script_frames, MP_LD(&o->nframes));
	MP_ST(&v->ovr_script_played, MP_LD(&o->played));
	MP_ST(&v->ovr_rec_want, MP_LD(&o->rec_want));
	MP_ST(&v->ovr_rec_n, MP_LD(&o->rec_n));
	MP_OR(&v->v2_present, MCPPROBE_V2_G_OVR);
}

void mcpprobe_i_ovr_tick(mcpprobe_core *c)
{
	mcpprobe_ovr *o = &c->ovr;
	char path[MCPPROBE_PATH_MAX];
	uint8_t hdr[MCPPROBE_SCR_HDR_BYTES];
	uint32_t body, done = 0, n;
	int h = -1, rc;
	if (MP_LD_ACQ(&o->rec_done) != 1u) {
		return;
	}
	if (seq_path(c, MCPPROBE_NAME_REC, o->rec_session, o->rec_seq, path, sizeof path) < 0) {
		MP_ST(&o->rec_done, 3u);
		return;
	}
	body = mcpprobe_ovr_rec_header(o, hdr);
	rc = mcpprobe_i_fs_open_w(c, path, &h);
	if (rc == MCPPROBE_FS_SKIPPED) {
		return;
	}
	if (rc != MCPPROBE_FS_OK) {
		MP_ST(&o->rec_done, 3u);
		return;
	}
	c->wh = h;
	c->wh_open = 1;
	{
		uint8_t zero[MCPPROBE_SCR_HDR_BYTES];
		memset(zero, 0, sizeof zero);
		rc = mcpprobe_i_fs_write(c, h, 0, zero, sizeof zero);
	}
	while (rc == MCPPROBE_FS_OK && done < body) {
		n = body - done;
		if (n > c->p.chunk_bytes) {
			n = c->p.chunk_bytes;
		}
		rc = mcpprobe_i_fs_write(c, h, MCPPROBE_SCR_HDR_BYTES + done, o->rec + done, n);
		done += n;
	}
	if (rc == MCPPROBE_FS_OK) {
		rc = mcpprobe_i_fs_write(c, h, 0, hdr, sizeof hdr);
	}
	if (mcpprobe_i_fs_close(c, h) != MCPPROBE_FS_SKIPPED) {
		c->wh_open = 0;
	}
	if (rc == MCPPROBE_FS_OK) {
		MP_ST_REL(&o->rec_done, 2u);
	} else if (rc != MCPPROBE_FS_SKIPPED) {
		MP_ST(&o->rec_done, 3u);
	} /* skipped: rec_done stays 1 and the next tick writes it all again (open_w truncates) */
}

static void cmd_hush(mcpprobe_core *c, const mcpprobe_req *rq)
{
	uint8_t pl[8];
	uint32_t t, until, now;
	int ck, st;

	cleanup(c); /* before the check: no FS call may follow the hush */
	ck = check(c, c->cur.exp, &t);
	if (ck != CK_OK) {
		account(c, ck_to_ans(ck));
		return;
	}
	until = t + rq->arg * 1000u; /* absolute, fixed at the check (review 2 B1) */
	mcpprobe_put_u32(pl, until);
	mcpprobe_put_u32(pl + 4, MP_LD(&c->hdr->clock_epoch));
	st = answer(c, MCPPROBE_RES_HUSH_SET, pl, sizeof pl);
	if (st != ANS_OK) {
		account(c, st);
		return;
	}
	PT(c, MCPPROBE_PT_HUSH_SET); /* between the rename and the set: no FS call, no wait */
	now = mcpprobe_core_now_ms(c);
	if (mcpprobe_before(now, until) && !mcpprobe_i_halted(c)) {
		mcpprobe_header *h = c->hdr;
		MP_ST(&h->hush_started_ms, now);
		MP_ST(&h->hush_until_ms, until);
		MP_ST(&h->hush_polls_at_start, MP_LD(&h->polls));
		MP_ST(&h->hush_fs_calls_at_start, MP_LD(&h->fs_calls));
		c->hush_until = until;
		MP_OR(&h->state, MCPPROBE_ST_HUSHED);
	}
}

static void cmd_frame(mcpprobe_core *c, const mcpprobe_req *rq)
{
	uint32_t t;
	int ck, st;

	if (rq->screen > 1u || rq->eye > 1u) {
		st = answer(c, MCPPROBE_RES_BAD_SCREEN, NULL, 0);
	} else if (c->lay.frame_cap == 0u || MP_LD_ACQ(&c->fstate) != 0u) {
		st = answer(c, MCPPROBE_RES_NO_FRAME, NULL, 0);
	} else {
		ck = check(c, c->cur.exp, &t);
		if (ck != CK_OK) {
			account(c, ck_to_ans(ck));
			return;
		}
		c->freq.screen = rq->screen;
		c->freq.eye = rq->eye;
		c->freq.session = c->cur.session;
		c->freq.seq = c->cur.seq;
		c->freq.exp = c->cur.exp;
		c->freq.result = 0;
		c->wait.active = 1;
		c->wait_abandon = 0;
		c->wait.exp = c->cur.exp;
		c->wait.cap_deadline = t + (c->cur.exp - t) / 2u; /* half the window for the render thread to take it */
		PT(c, MCPPROBE_PT_FRAME_ARM);
		MP_ST_REL(&c->fstate, 1u);
		return;
	}
	if (st == ANS_OK) {
		cleanup(c);
	} else {
		account(c, st);
	}
}

/* ---------------------------------------------------------------- a frame request waiting for the render thread */

static void cancel_wait(mcpprobe_core *c)
{
	uint32_t pending = 1u;
	if (!c->wait.active) {
		return;
	}
	if (__atomic_compare_exchange_n(&c->fstate, &pending, 0u, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
		c->wait.active = 0;
	} else {
		c->wait_abandon = 1; /* the render thread has it: it finishes, then the state goes back to idle */
	}
}

void mcpprobe_i_frame_cancel(mcpprobe_core *c)
{
	if (c->wait.active) {
		count_abort(c);
		cancel_wait(c);
	}
}

void mcpprobe_i_frame_wait_step(mcpprobe_core *c)
{
	uint32_t st, t, pending = 1u;
	int ck, ans;
	const uint8_t *payload = NULL;
	uint32_t plen = 0, result;

	st = MP_LD_ACQ(&c->fstate);
	if (c->wait_abandon) {
		if (st == 3u) {
			MP_ST_REL(&c->fstate, 0u);
			c->wait_abandon = 0;
			c->wait.active = 0;
		}
		return;
	}
	if (st == 3u) {
		result = c->freq.result;
		if (result == MCPPROBE_RES_OK) {
			payload = (const uint8_t *)c->fhdr;
			plen = MCPPROBE_FRAME_HDR_BYTES + c->fhdr->pixel_bytes;
		} else if (result == MCPPROBE_RES_TOO_BIG) {
			payload = (const uint8_t *)&c->freq.toobig; /* the frame section was not touched (m4) */
			plen = MCPPROBE_FRAME_HDR_BYTES;
		}
		c->wait.active = 0;
		ans = answer(c, result, payload, plen);
		MP_ST_REL(&c->fstate, 0u);
		if (ans == ANS_OK) {
			cleanup(c);
		} else {
			account(c, ans);
		}
		return;
	}
	ck = check(c, c->wait.exp, &t);
	if (ck != CK_OK) {
		if (ck == CK_EXPIRED) {
			count_expired(c);
		} else {
			count_abort(c);
		}
		cancel_wait(c);
		return;
	}
	if (st == 1u && !mcpprobe_before(t, c->wait.cap_deadline)) {
		if (__atomic_compare_exchange_n(&c->fstate, &pending, 0u, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
			c->wait.active = 0;
			ans = answer(c, MCPPROBE_RES_NO_FRAME, NULL, 0);
			if (ans == ANS_OK) {
				cleanup(c);
			} else {
				account(c, ans);
			}
		}
	}
}

/* ---------------------------------------------------------------- choosing and handling a request */

/* (session, seq) order for the candidates of other sessions */
static int pick_next(mcpprobe_core *c)
{
	uint32_t i;
	int best = -1;
	if (c->cur_session != 0u) {
		for (i = 0; i < c->scan_n; i++) {
			const mcpprobe_scan_ent *e = &c->scan[i];
			if (e->kind == MCPPROBE_NAME_GO && (e->flags & MCPPROBE_SF_PAIR) != 0u && !e->done && !e->deleted &&
			    e->session == c->cur_session && e->seq > c->last_acc_seq && !is_remembered(c, e->session, e->seq)) {
				if (best < 0 || e->seq > c->scan[best].seq) {
					best = (int)i;
				}
			}
		}
		if (best >= 0) {
			for (i = 0; i < c->scan_n; i++) { /* the lower ones are skipped and counted once, never acted on later */
				mcpprobe_scan_ent *e = &c->scan[i];
				if (e->kind == MCPPROBE_NAME_GO && (e->flags & MCPPROBE_SF_PAIR) != 0u && !e->done && !e->deleted &&
				    e->session == c->cur_session && e->seq > c->last_acc_seq && e->seq < c->scan[best].seq &&
				    !is_remembered(c, e->session, e->seq)) {
					if (remember(c, e->session, e->seq)) {
						MP_ADD(&c->hdr->req_superseded, 1u);
					}
					e->done = 1;
				}
			}
			return best;
		}
	}
	for (i = 0; i < c->scan_n; i++) { /* other sessions: only a hello can be taken; lowest (session, seq) first */
		const mcpprobe_scan_ent *e = &c->scan[i];
		if (e->kind == MCPPROBE_NAME_GO && (e->flags & MCPPROBE_SF_PAIR) != 0u &&
		    (e->flags & MCPPROBE_SF_ANSWERED) == 0u && !e->done && !e->deleted && e->session != c->cur_session &&
		    !is_remembered(c, e->session, e->seq)) {
			if (best < 0 || e->session < c->scan[best].session ||
			    (e->session == c->scan[best].session && e->seq < c->scan[best].seq)) {
				best = (int)i;
			}
		}
	}
	return best;
}

static int handle(mcpprobe_core *c, const mcpprobe_scan_ent *e)
{
	char path[MCPPROBE_PATH_MAX];
	mcpprobe_req rq;
	uint32_t got = 0, now;
	int rc, ck;
	const uint32_t s = e->session, q = e->seq, exp = e->exp;

	memset(&c->cur, 0, sizeof c->cur);
	c->cur.session = s;
	c->cur.seq = q;
	c->cur.exp = exp;
	c->cur.crc = e->crc;

	now = mcpprobe_core_now_ms(c);
	if (exp != 0u && !mcpprobe_before(now, exp)) { /* expired before we even open it: counted once, remembered */
		if (remember(c, s, q)) {
			count_expired(c);
		}
		c->cur.counted = 1;
		return H_REJECT;
	}
	if (exp != 0u && c->wake_pending) { /* after a wake only a hello is accepted */
		reject(c, s, q);
		return H_REJECT;
	}
	ck = check(c, exp, NULL);
	if (ck != CK_OK) {
		return H_DONE; /* suspended or a wake not handled yet: leave it for a later poll */
	}
	PT(c, MCPPROBE_PT_READ);
	if (seq_path(c, MCPPROBE_NAME_REQ, s, q, path, sizeof path) < 0) {
		reject(c, s, q);
		return H_REJECT;
	}
	rc = mcpprobe_i_fs_read(c, path, c->reqbuf, MCPPROBE_REQ_BYTES + 1u, &got);
	if (rc == MCPPROBE_FS_SKIPPED) {
		return H_DONE;
	}
	if (rc != MCPPROBE_FS_OK || got != MCPPROBE_REQ_BYTES || mcpprobe_req_parse(c->reqbuf, got, &rq) != MCPPROBE_REQ_OK ||
	    rq.session != s || rq.seq != q || rq.crc != e->crc) {
		reject(c, s, q);
		return H_REJECT;
	}
	if (rq.cmd == MCPPROBE_CMD_HELLO) {
		if (exp != 0u) {
			reject(c, s, q);
			return H_REJECT;
		}
	} else if (exp == 0u || rq.nonce != c->hdr->boot_nonce || s != c->cur_session || c->wake_pending) {
		reject(c, s, q);
		return H_REJECT;
	}

	/* accepted */
	c->cur.cmd = rq.cmd;
	c->cur.nonce = rq.nonce;
	MP_ST(&c->hdr->req_session, s);
	MP_ST(&c->hdr->req_seq, q);
	if (rq.cmd != MCPPROBE_CMD_HELLO) {
		c->nonhello_acc = 1; /* s == cur_session here; its server wrote after the switch (B1) */
	}
	if (s == c->cur_session) {
		c->cur.prev_acc = c->last_acc_seq;
		c->last_acc_seq = q;
	} else {
		c->cur.other_session = 1;
		(void)remember(c, s, q); /* a hello of another session: taken once, unless its answer is cut short (m7) */
	}
	switch (rq.cmd) {
	case MCPPROBE_CMD_HELLO:
		cmd_hello(c);
		break;
	case MCPPROBE_CMD_STATE:
		cmd_state(c);
		break;
	case MCPPROBE_CMD_FRAME:
		cmd_frame(c, &rq);
		break;
	case MCPPROBE_CMD_HUSH:
		cmd_hush(c, &rq);
		break;
	case MCPPROBE_CMD_IDLE:
		cmd_idle(c, &rq);
		break;
	case MCPPROBE_CMD_OVERRIDE:
	case MCPPROBE_CMD_OVERRIDE_CLEAR:
		cmd_override(c, &rq);
		break;
	case MCPPROBE_CMD_SCRIPT:
		cmd_script(c, &rq);
		break;
	case MCPPROBE_CMD_RECORD:
		cmd_record(c, &rq);
		break;
	case MCPPROBE_CMD_DUMP_FRAMES:
	case MCPPROBE_CMD_DUMP_TOUCHES:
		cmd_dump(c, &rq);
		break;
	case MCPPROBE_CMD_HASH_SCREENS:
		cmd_hash_screens(c, &rq);
		break;
	case MCPPROBE_CMD_SENSE:
		cmd_sense(c, &rq);
		break;
	case MCPPROBE_CMD_FEED:
		cmd_feed(c, &rq);
		break;
	case MCPPROBE_CMD_SOUND:
		cmd_sound(c, &rq);
		break;
	default:
		cmd_reset(c);
		break;
	}
	return H_DONE;
}

void mcpprobe_i_poll(mcpprobe_core *c)
{
	uint64_t t0;
	uint32_t us, att, i;
	int rc;

	if (MP_LD(&c->busy) != 0u) {
		return;
	}
	c->scan_n = 0;
	c->scan_foreign = 0;
	c->scan_over = 0;
	c->scan_cut = 0;
	memset(c->rem_pin, 0, sizeof c->rem_pin);
	t0 = mcpprobe_i_ticks(c);
	rc = mcpprobe_i_fs_list(c, c->dir, scan_cb);
	if (rc == MCPPROBE_FS_SKIPPED) {
		return;
	}
	us = mcpprobe_i_elapsed_us(c, t0);
	mcpprobe_i_max32(&c->hdr->poll_us_max, us);
	c->poll_us_acc += us;
	MP_ST(&c->hdr->poll_wall_ms_total, (uint32_t)(c->poll_us_acc / 1000u));
	if (c->scan_cut) { /* a cut listing counts as skipped: no choice and no clean-up from a partial listing (M3) */
		return;
	}
	if (rc == MCPPROBE_FS_ENOENT) { /* the folder vanished: build the chain again */
		MP_AND(&c->hdr->state, ~MCPPROBE_ST_FILES_OK);
		c->setup_done = 0;
		return;
	}
	if (rc != MCPPROBE_FS_OK) {
		return;
	}
	MP_OR(&c->hdr->state, MCPPROBE_ST_FILES_OK);
	MP_ST(&c->hdr->foreign_files, c->scan_foreign);
	if (c->scan_over) {
		MP_ADD(&c->hdr->names_overflow, 1u);
	}
	classify(c);
	if (!c->tmp_swept) { /* the .tmp files of an earlier run, removed once at start */
		(void)sweep_tmps(c, MCPPROBE_CLEAN_MAX);
		for (i = 0, c->tmp_swept = 1; i < c->scan_n; i++) {
			if (c->scan[i].kind == MCPPROBE_NAME_TMP && !c->scan[i].deleted) {
				c->tmp_swept = 0;
			}
		}
	}
	for (att = 0; att < 4u; att++) {
		int idx = pick_next(c);
		if (idx < 0) {
			break;
		}
		c->scan[idx].done = 1;
		if (handle(c, &c->scan[idx]) == H_DONE) {
			break;
		}
		if (c->wait.active || (MP_LD(&c->hdr->state) & MCPPROBE_ST_HUSHED) != 0u) {
			break;
		}
	}
}
